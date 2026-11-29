#!/usr/bin/env python3
"""
BEaker is the BE family's OTA server. BEefy is the conversation server.
Robots download BEam and BEnch packages from here. GetUpdateFrom advertises
only content-addressed /packages/<shaHash>/<file> URLs, and shaHash is the
SHA-1 of that body. Backup.New returns immediately and Backup.List answers
from metadata so an install is not stuck waiting on a stored archive.

Speaks enough of the classic Update JSON protocol for jibo-get-update /
jibo-download-update, plus the Backup/Loop bits jibo-system-backup needs
when credentials.endpoint points here:

  POST /  X-Amz-Target: Update_20160301.GetUpdateFrom
  POST /  X-Amz-Target: Loop_20160324.ListLoops
  POST /  X-Amz-Target: Backup_20170222.New | Backup_20170222.List
  PUT  /backups/<id>   (upload body from Backup.New uploadUrl)
  GET  /packages/<shaHash>/<file>

Point the robot at this host via /var/jibo/credentials.json:

  {
    "accessKeyId": "...",
    "secretAccessKey": "...",
    "region": "api",
    "endpoint": "http://<this-host>:8042"
  }
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "config.json"
MANIFEST_PATH = ROOT / "updates" / "manifest.json"
PACKAGES_DIR = ROOT / "updates" / "packages"
BACKUPS_DIR = ROOT / "updates" / "backups"
ROBOTS_DIR = ROOT / "updates" / "robots"
MEDIA_DIR = ROOT / "updates" / "media"
KEYS_DIR = ROOT / "updates" / "keys"
# Same trick as srv-backup-ws: lexicographic latest-first object names.
_BACKUP_MAGIC = 9999999999999
UPLOAD_TOKEN_TTL = 3600  # seconds between Backup.New and the PUT
STREAM_CHUNK = 1024 * 1024
RELOAD_NETWORK = ipaddress.ip_network("192.168.0.0/16")
RELOAD_DENY = ipaddress.ip_address("192.168.7.55")

# SigV4 credential scope service names, taken from endpointPrefix in the
# robot's own jibo-server-client/apis/*.min.json. Loop really is capitalized.
SERVICE_BY_TARGET = {
    "Account_": "account",
    "Backup_": "backup",
    "Collision_": "collision",
    "GQA_": "gqa",
    "IFTTT_": "ifttt",
    "Key_": "key",
    "Log_": "log",
    "Loop_": "Loop",
    "Lps_": "lps",
    "Media_": "media",
    "NLP_": "nlp",
    "Notification_": "notification",
    "OOBE_": "oobe",
    "Person_": "person",
    "Push_": "push",
    "ROM_": "rom",
    "Robot_": "robot",
    "Settings_": "settings",
    "Update_": "update",
}


def target_service(target: str) -> str | None:
    """Map X-Amz-Target (Backup_20170222.New) to its SigV4 service name."""
    if not target:
        return None
    return SERVICE_BY_TARGET.get(target.split("_", 1)[0] + "_")


def log_line(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def load_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def atomic_write_text(path: Path, text: str) -> None:
    """Write text via a same-dir temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique per write: concurrent writers of one file must not share a temp name.
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.partial")
    try:
        tmp.write_text(text, encoding="utf-8")
        with tmp.open("rb") as f:
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def save_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, indent=2) + "\n")


def sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def package_url(public: str, sha_hash: str, pkg_name: str) -> str:
    """Content-addressed URL so CDN caches cannot serve a stale body for a new hash."""
    return f"{public.rstrip('/')}/packages/{sha_hash}/{pkg_name}"


NO_STORE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
}


def safe_id(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", value).strip("_") or "unknown"


def reload_allowed(peer_ip: str) -> bool:
    """Allow LAN reloads except the tunnel peer."""
    try:
        address = ipaddress.ip_address(peer_ip)
    except ValueError:
        return False
    return address in RELOAD_NETWORK and address != RELOAD_DENY


def extract_access_key(headers: dict[str, str]) -> str | None:
    """Pull the robot account id from SigV4 Authorization Credential=..., or BEacon's AWS3 AWSAccessKeyId=..."""
    auth = headers.get("authorization", "")
    if auth.startswith("AWS3 "):
        found = re.search(r"AWSAccessKeyId=([^,\s]+)", auth)
        return found.group(1) if found else None
    if not auth.startswith("AWS4-HMAC-SHA256 "):
        return None
    for piece in auth[len("AWS4-HMAC-SHA256 ") :].split(","):
        piece = piece.strip()
        if piece.startswith("Credential="):
            cred = piece.split("=", 1)[1].strip()
            return cred.split("/", 1)[0] or None
    return None


def normalize_filters(update_filter: Any) -> list[str]:
    """Accept a string, comma-separated string, or list of OTA filter flags."""
    if update_filter is None:
        return [""]
    if isinstance(update_filter, (list, tuple)):
        parts = [str(x).strip() for x in update_filter]
        return [p for p in parts if p] or [""]
    text = str(update_filter).strip()
    if not text:
        return [""]
    if "," in text:
        parts = [p.strip() for p in text.split(",")]
        return [p for p in parts if p] or [""]
    return [text]


def filter_matches(update_filter: Any, request_filter: str) -> bool:
    """Prefix match like update-ws; empty request filter matches all.

    Manifest filters may be a single flag (eau), several flags (eau,fcs),
    or a JSON list. A request for fcs matches an update that lists fcs.
    """
    if not request_filter:
        return True
    return any(f.startswith(request_filter) for f in normalize_filters(update_filter))


def public_update(record: dict[str, Any]) -> dict[str, Any]:
    """Drop internal keys; keep Mongo-style `_id`."""
    return {k: v for k, v in record.items() if k == "_id" or not k.startswith("_")}


class RobotRegistry:
    """Per-robot identity learned from the robot's own signed requests."""

    def __init__(self) -> None:
        ROBOTS_DIR.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()  # touch is a read-modify-write of the profile

    def _path(self, robot_id: str) -> Path:
        return ROBOTS_DIR / f"{safe_id(robot_id)}.json"

    def get(self, robot_id: str) -> dict[str, Any] | None:
        path = self._path(robot_id)
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    @staticmethod
    def _synthetic_loop_id(robot_id: str) -> str:
        # Same shape as a real Jibo loopId (24 hex chars) and stable per account,
        # so it survives wiping updates/robots/.
        return hashlib.sha1(robot_id.encode("utf-8")).hexdigest()[:24]

    def touch(self, robot_id: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            return self._touch(robot_id, **fields)

    def _touch(self, robot_id: str, **fields: Any) -> dict[str, Any]:
        now = int(time.time() * 1000)
        data = self.get(robot_id) or {
            "robotId": robot_id,
            "loopId": self._synthetic_loop_id(robot_id),
            "loopIdPinned": False,
            "firstSeen": now,
        }
        # loopId names the robot's local symmetric key (keys/symmetric-<loopId>),
        # so it must never move once anything on the robot has used it: STS and
        # jibo-system-backup both take it from our Loop.ListLoops answer. Adopt a
        # robot-supplied id once (it may have one cached in KB), then freeze.
        loop_id = fields.pop("loopId", None)
        if loop_id and str(loop_id) != data.get("loopId"):
            if data.get("loopIdPinned"):
                log_line(
                    f"keeping pinned loopId={data['loopId']!r} for robot={robot_id!r} "
                    f"(request said {loop_id!r})"
                )
            else:
                log_line(f"robot={robot_id!r} loopId {data['loopId']!r} -> {loop_id!r}")
                data["loopId"] = str(loop_id)
        if loop_id:
            data["loopIdPinned"] = True
        for key, value in fields.items():
            if value is None or value == "":
                continue
            data[key] = value
        data["robotId"] = robot_id
        data["lastSeen"] = now
        if not data.get("loopId"):
            data["loopId"] = self._synthetic_loop_id(robot_id)
        save_json(self._path(robot_id), data)
        return data

    def by_loop(self, loop_id: str) -> dict[str, Any] | None:
        for path in ROBOTS_DIR.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if data.get("loopId") == loop_id:
                return data
        return None


class IncompleteUpload(Exception):
    """Fewer bytes arrived than Content-Length promised."""


class BackupStore:
    """Protocol-compatible backup stand-in that discards uploaded blobs.

    Metadata is kept on disk under updates/backups/<robot>/<name>.meta.json so a
    mid-Install restart still answers Backup.List. The archive bytes are never
    written.
    """

    def __init__(self, config: dict[str, Any], robots: RobotRegistry) -> None:
        self.config = config
        self.robots = robots
        self._uploads: dict[tuple[str, str], dict[str, Any]] = {}
        # (robot, name) -> (token, expiry). In memory only: a restart between
        # Backup.New and the PUT fails that one backup and the robot retries.
        self._tokens: dict[tuple[str, str], tuple[str, float]] = {}
        self._lock = threading.Lock()
        BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
        self._load_persisted()

    def _meta_path(self, robot_id: str, name: str) -> Path:
        return BACKUPS_DIR / safe_id(robot_id) / f"{safe_id(name)}.meta.json"

    def _load_persisted(self) -> None:
        if not BACKUPS_DIR.is_dir():
            return
        for path in BACKUPS_DIR.glob("*/*.meta.json"):
            try:
                meta = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            robot_id = str(meta.get("robotId") or path.parent.name)
            name = str(meta.get("name") or "")
            if not name:
                continue
            self._uploads[(robot_id, name)] = meta
        if self._uploads:
            log_line(f"restored {len(self._uploads)} backup metadata record(s)")

    def _public(self) -> str:
        return self.config["public_base_url"].rstrip("/")

    def new_upload(self, *, robot_id: str, loop_id: str) -> dict[str, str]:
        rid = safe_id(robot_id)
        name = f"{_BACKUP_MAGIC - int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
        # loopId query param survives into PUT meta even if the robot registry
        # was wiped between Backup.New and the upload (jibo-system-backup
        # never sends loopId on the PUT itself).
        token = secrets.token_urlsafe(24)
        now = time.time()
        with self._lock:
            self._tokens = {k: v for k, v in self._tokens.items() if v[1] > now}
            self._tokens[(rid, name)] = (token, now + UPLOAD_TOKEN_TTL)
        q = urlencode({"loopId": str(loop_id), "token": token})
        url = f"{self._public()}/backups/{rid}/{name}?{q}"
        log_line(f"Backup.New robot={rid!r} loopId={loop_id!r} name={name}")
        return {"uploadUrl": url}

    def claim_upload(self, robot_id: str, name: str, token: str | None) -> bool:
        """Consume the single-use token Backup.New issued for this robot/name."""
        with self._lock:
            entry = self._tokens.pop((robot_id, name), None)
        return bool(
            entry and token and entry[1] > time.time()
            and hmac.compare_digest(entry[0], token)
        )

    def save_upload(
        self,
        robot_id: str,
        name: str,
        body: bytes | None = None,
        *,
        stream: Any | None = None,
        length: int | None = None,
        loop_id: str | None = None,
    ) -> str:
        """Consume and checksum a backup blob without storing its contents."""
        if "/" in name or name.startswith(".") or not name:
            raise ValueError("bad backup name")
        if "/" in robot_id or robot_id.startswith(".") or not robot_id:
            raise ValueError("bad robot id")
        md5 = hashlib.md5()
        size = 0
        if stream is not None and length is not None:
            remaining = max(0, int(length))
            while remaining > 0:
                chunk = stream.read(min(STREAM_CHUNK, remaining))
                if not chunk:
                    break
                md5.update(chunk)
                size += len(chunk)
                remaining -= len(chunk)
        else:
            data = body or b""
            md5.update(data)
            size = len(data)
        if length is not None and size != int(length):
            raise IncompleteUpload(
                f"got {size} of {length} bytes for {robot_id}/{name}"
            )
        quoted = f'"{md5.hexdigest()}"'
        profile = self.robots.get(robot_id) or {}
        meta = {
            "name": name,
            "robotId": robot_id,
            "loopId": loop_id or profile.get("loopId"),
            "serial": profile.get("serial"),
            "friendlyId": profile.get("friendlyId"),
            "etag": quoted,
            "size": size,
            "modified": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        }
        with self._lock:
            # Only the newest backup per loop is ever listed; drop the rest so
            # metadata cannot grow without bound (and same-second uploads can't tie).
            for key, old in list(self._uploads.items()):
                if key[0] == robot_id and old.get("loopId") == meta["loopId"]:
                    del self._uploads[key]
                    self._meta_path(*key).unlink(missing_ok=True)
            self._uploads[(robot_id, name)] = meta
            try:
                save_json(self._meta_path(robot_id, name), meta)
            except OSError as exc:
                log_line(f"warning: could not persist backup meta: {exc}")
        log_line(
            f"Backup PUT robot={robot_id!r} name={name} bytes={size} "
            f"etag={quoted} (discarded)"
        )
        return quoted

    def list_for_robot(self, *, robot_id: str, loop_id: str) -> list[dict[str, Any]]:
        """Newest backup for this loop, as a one-element list.

        jibo-system-backup and jibo-system-restore both do
        `response.reduce((a, b) => Math.max(new Date(a.modified), ...))`, which
        returns a number as soon as there are two entries and then blows up on
        `entry.etag`. Stock keeps one backup per loop, so return only the newest;
        entries from another loopId are skipped because they were encrypted with
        a different symmetric key.
        """
        with self._lock:
            all_for_robot = [
                meta for (stored_robot, _), meta in self._uploads.items()
                if stored_robot == robot_id
            ]
        candidates = [
            meta
            for meta in all_for_robot
            if not meta.get("loopId") or str(meta["loopId"]) == str(loop_id)
        ]
        skipped = len(all_for_robot) - len(candidates)
        items: list[dict[str, Any]] = []
        if candidates:
            # ISO-8601 UTC strings sort chronologically; newest wins.
            meta = max(candidates, key=lambda item: str(item.get("modified") or ""))
            name = meta.get("name")
            items.append(
                {
                    "modified": meta.get("modified"),
                    "etag": meta.get("etag"),
                    "size": str(meta.get("size", 0)),
                    "location": {
                        "expires": str(int(time.time() * 1000) + 24 * 60 * 60 * 1000),
                        "url": f"{self._public()}/backups/{safe_id(robot_id)}/{name}",
                    },
                }
            )
        log_line(
            f"Backup.List robot={safe_id(robot_id)!r} loopId={loop_id!r} "
            f"count={len(items)} otherLoop={skipped}"
        )
        return items

    def locate(self, robot_id: str, name: str) -> tuple[Path, dict[str, Any]] | None:
        # No-op uploads have no downloadable backup payload.
        return None


class KeyStore:
    """Minimal Key_20160201 stubs for STS / hasKeyBackup / backup encrypt path."""

    def __init__(self) -> None:
        KEYS_DIR.mkdir(parents=True, exist_ok=True)
        (KEYS_DIR / "requests").mkdir(parents=True, exist_ok=True)
        (KEYS_DIR / "backups").mkdir(parents=True, exist_ok=True)

    def create_request(
        self, *, robot_id: str, loop_id: str, public_key: str
    ) -> dict[str, Any]:
        req_id = uuid.uuid4().hex
        rec = {
            "id": req_id,
            "accountId": robot_id,
            "loopId": loop_id,
            "publicKey": public_key,
        }
        save_json(KEYS_DIR / "requests" / f"{req_id}.json", rec)
        return rec

    def get_request(self, req_id: str) -> dict[str, Any] | None:
        path = KEYS_DIR / "requests" / f"{safe_id(req_id)}.json"
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def share(self, req_id: str, encrypted_key: str) -> dict[str, Any] | None:
        rec = self.get_request(req_id)
        if not rec:
            return None
        rec["encryptedKey"] = encrypted_key
        save_json(KEYS_DIR / "requests" / f"{safe_id(req_id)}.json", rec)
        return rec

    def list_incoming(self, loop_id: str) -> list[dict[str, Any]]:
        out = []
        for path in (KEYS_DIR / "requests").glob("*.json"):
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if rec.get("loopId") == loop_id and not rec.get("encryptedKey"):
                out.append(rec)
        return out

    def backup_key(
        self,
        *,
        robot_id: str,
        loop_id: str,
        encrypted_key: str,
        password_hash: str | None,
    ) -> dict[str, Any]:
        rec = {
            "loopId": loop_id,
            "accountId": robot_id,
            "encryptedKey": encrypted_key,
            "passwordHash": password_hash,
        }
        save_json(KEYS_DIR / "backups" / f"{safe_id(loop_id)}.json", rec)
        return {
            "loopId": loop_id,
            "accountId": robot_id,
            "encryptedKey": encrypted_key,
        }

    def restore_key(self, loop_id: str) -> dict[str, Any] | None:
        path = KEYS_DIR / "backups" / f"{safe_id(loop_id)}.json"
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None


class MediaStore:
    """Media_20160725 compatibility responses without file storage."""

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config

    def _public(self) -> str:
        return self.config["public_base_url"].rstrip("/")

    def create(
        self,
        *,
        robot_id: str,
        loop_id: str,
        path: str,
        body: bytes,
        media_type: str | None,
        reference: str | None,
        encrypted: bool,
        meta: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        name = safe_id(path) or uuid.uuid4().hex
        rec = {
            "path": path or name,
            "type": media_type or "application/octet-stream",
            "reference": reference or "",
            "accountId": robot_id,
            "loopId": loop_id,
            "url": f"{self._public()}/media/{safe_id(robot_id)}/{name}",
            "isEncrypted": encrypted,
            "isDeleted": False,
            "created": int(time.time() * 1000),
        }
        if meta:
            rec["meta"] = meta
        return rec

    def list(
        self,
        *,
        robot_id: str,
        loop_ids: list[str],
        after: int | None = None,
        before: int | None = None,
    ) -> list[dict[str, Any]]:
        return []

    def get(self, *, robot_id: str, paths: list[str]) -> list[dict[str, Any]]:
        return []

    def remove(self, *, robot_id: str, paths: list[str]) -> list[dict[str, Any]]:
        return []


def version_key(v: str) -> tuple:
    parts = re.split(r"[^0-9A-Za-z]+", v)
    out = []
    for p in parts:
        if not p:
            continue
        out.append((0, int(p)) if p.isdigit() else (1, p.lower()))
    return tuple(out)


# --- Store mirror ---
# Copy of GitHub's answers for everything in the 5x1 Store, so BEacon's Store needs no GitHub sign-in.
#
# Every 15 minutes: read the Store's list (manifest.json), and for each GitHub repository in it look up the
# latest release tag from github.com (a redirect, not the rate-limited API). The API itself (repository +
# latest release) is only asked when a repository is new, its tag changed, or its copy is a day old, which
# keeps BEaker under GitHub's logged-out limit of 60 API requests an hour.
#
# Served at /store/repos/<owner>/<repo> and /store/repos/<owner>/<repo>/releases/latest, in GitHub's shape.
STORE_MANIFEST_URL = "https://store.5x1.com/manifest.json"
STORE_INTERVAL = 15 * 60
STORE_FULL_REFRESH = 24 * 3600  # shortcut: a release edited under the same tag shows up within a day, not 15 minutes
STORE_RAW_TTL = 15 * 60
STORE_MAX_FILE = 8 * 1024 * 1024  # biggest README/banner/manifest BEaker passes on
STORE_RAW_CACHE = 64 * 1024 * 1024  # bytes of README/banner/manifest copies kept in memory
STORE_REPO_URL = re.compile(r"^https?://github\.com/([A-Za-z0-9-]{1,39})/([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?$", re.I)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


# eBay's Marketplace Account Deletion endpoint, required for buy.jiborevival.com's eBay API keys. We keep no eBay
# user data, so notifications are only acknowledged. The token is the one entered in eBay's developer portal.
EBAY_DELETION_PATH = "/ebay/account-deletion"
EBAY_DELETION_URL = "https://joap.5x1.com" + EBAY_DELETION_PATH  # must equal the URL registered with eBay


def ebay_challenge_response(code: str, token: str, endpoint: str = EBAY_DELETION_URL) -> str:
    return hashlib.sha256((code + token + endpoint).encode("utf-8")).hexdigest()


def store_headers(url: str, token_file: Path | None = None) -> dict[str, str]:
    """GitHub's API gets the token in updates/keys/github-token when there is one (5,000 requests an hour
    instead of 60). Nothing else does: github.com and the Store's own list never see it."""
    headers = {"User-Agent": "BEaker-Store", "Accept": "application/json, */*"}
    if url.startswith("https://api.github.com/"):
        try:
            token = (token_file or ROOT / "updates" / "keys" / "github-token").read_text().strip()
        except OSError:
            token = ""
        if token:
            headers["Authorization"] = "Bearer " + token
    return headers


def store_fetch(url: str, follow: bool = True) -> tuple[int, dict[str, str], bytes]:
    """GET url; returns (status, headers, body) for any status."""
    opener = build_opener() if follow else build_opener(_NoRedirect)
    req = Request(url, headers=store_headers(url))
    try:
        with opener.open(req, timeout=30) as res:
            return res.status, dict(res.headers), res.read(STORE_MAX_FILE + 1)
    except HTTPError as err:
        return err.code, dict(err.headers or {}), b""


def store_repositories(manifest: Any) -> list[str]:
    """The "owner/repo" of every GitHub entry in a Store manifest (themes, skills, voices)."""
    found: list[str] = []
    for section in ("themes", "skills", "voices"):
        for item in (manifest.get(section) or []) if isinstance(manifest, dict) else []:
            match = STORE_REPO_URL.match(item.get("url", "")) if isinstance(item, dict) and isinstance(item.get("url"), str) else None
            if match and (match.group(1) + "/" + match.group(2)).lower() not in found:
                found.append((match.group(1) + "/" + match.group(2)).lower())
    return found


def _trim_repo(data: dict[str, Any]) -> dict[str, Any]:
    return {"owner": {"login": (data.get("owner") or {}).get("login")}, "stargazers_count": data.get("stargazers_count")}


def _trim_release(data: dict[str, Any]) -> dict[str, Any]:
    keep = ("id", "tag_name", "name", "html_url", "published_at", "draft", "prerelease", "zipball_url")
    out = {key: data.get(key) for key in keep}
    out["assets"] = [{"name": a.get("name"), "state": a.get("state"), "browser_download_url": a.get("browser_download_url")}
                     for a in data.get("assets") or [] if isinstance(a, dict)]
    return out


# A Store star counts only from a robot that behaves like one here: BEaker has its serial (robots send it),
# first saw it a week ago, and saw it in the last two days (robots check in many times a day). Its first star
# pins its name, so one key can't star as different robots.
STORE_VOTER_MIN_AGE_MS = 7 * 24 * 3600 * 1000
STORE_VOTER_MAX_IDLE_MS = 2 * 24 * 3600 * 1000


def store_voter_problem(profile: dict[str, Any] | None, name: str, now_ms: int) -> str | None:
    """Why this robot may not star (None = it may, if BEefy also agrees)."""
    if not name:
        return "no robot name"
    if not profile or not profile.get("serial"):
        return "no serial seen from this robot"
    if now_ms - int(profile.get("firstSeen") or now_ms) < STORE_VOTER_MIN_AGE_MS:
        return "first seen less than 7 days ago"
    if now_ms - int(profile.get("lastSeen") or 0) > STORE_VOTER_MAX_IDLE_MS:
        return "not seen in the last 2 days"
    if profile.get("storeName") and profile["storeName"] != name:
        return f"name changed from {profile['storeName']!r}"
    return None


class StoreMirror:
    def __init__(self, path: Path, fetcher: Callable[..., tuple[int, dict[str, str], bytes]] = store_fetch,
                 manifest_url: str = STORE_MANIFEST_URL) -> None:
        self.path, self.fetch, self.manifest_url = path, fetcher, manifest_url
        self.votes_path = path.with_name("store-votes.json")
        self.lock = threading.Lock()
        try:
            saved = json.loads(path.read_text())
            self.repos: dict[str, dict[str, Any]] = saved["repos"]
        except (OSError, ValueError, KeyError, TypeError):
            saved, self.repos = {}, {}
        # The Store's list itself, and every repository on it (with or without a release), for /store/raw.
        self.manifest: str | None = saved.get("manifest") if isinstance(saved.get("manifest"), str) else None
        self.listed: set[str] = set(store_repositories(json.loads(self.manifest))) if self.manifest else set()
        self.raw_cache: dict[str, tuple[float, int, bytes]] = {}
        # BEacon stars ("votes"): repo -> hashed robot access keys. Kept apart from the copy, which refresh rewrites.
        try:
            self.votes: dict[str, list[str]] = json.loads(self.votes_path.read_text())
        except (OSError, ValueError):
            self.votes = {}

    def get(self, owner: str, repo: str, release: bool) -> dict[str, Any] | None:
        name = (owner + "/" + repo).lower()
        with self.lock:
            entry = self.repos.get(name)
            data = (entry or {}).get("release" if release else "repo")
            if data is None or release:
                return data
            # Every client reads stargazers_count, so BEacon votes count as stars there (old robots included).
            return dict(data, stargazers_count=(data.get("stargazers_count") or 0) + len(self.votes.get(name, [])))

    def vote(self, robot: str, repo: str, starred: bool) -> int | None:
        """One star per robot (its name, as BEefy knows it); returns the new count, or None outside the Store."""
        name, voter = repo.lower(), hashlib.sha256(robot.encode("utf-8")).hexdigest()
        with self.lock:
            if name not in self.repos:
                return None
            voters = [v for v in self.votes.get(name, []) if v != voter] + ([voter] if starred else [])
            self.votes[name] = voters
            text = json.dumps(self.votes)
            tmp = self.votes_path.with_suffix(".tmp")
            tmp.write_text(text)
            tmp.replace(self.votes_path)
        owner, _, short = name.partition("/")
        return self.get(owner, short, False)["stargazers_count"]

    def raw(self, owner: str, repo: str, ref: str, file: str, now: float | None = None) -> tuple[int, bytes] | None:
        """A file from a Store repository (README, manifest, banner, README images), cached for STORE_RAW_TTL.
        None for repositories outside the Store. Packages are not fetched through here."""
        name = (owner + "/" + repo).lower()
        if name not in self.listed:
            return None
        now = time.time() if now is None else now
        url = f"https://raw.githubusercontent.com/{quote(owner)}/{quote(repo)}/{quote(ref)}/{quote(file)}"
        key = f"{name}/{ref}/{file}"  # GitHub ignores owner/repo case
        with self.lock:
            hit = self.raw_cache.get(key)
        if hit and now - hit[0] < STORE_RAW_TTL:
            return hit[1], hit[2]
        status, _, body = self.fetch(url)
        if status == 200 and len(body) > STORE_MAX_FILE:
            return 413, b""
        if status not in (200, 404):
            return (hit[1], hit[2]) if hit else (502, b"")  # GitHub trouble: serve the old copy if there is one
        body = body if status == 200 else b""
        with self.lock:
            self.raw_cache.pop(key, None)
            self.raw_cache[key] = (now, status, body)
            # Bounded: drop the oldest copies past STORE_RAW_CACHE bytes.
            while sum(len(v[2]) for v in self.raw_cache.values()) > STORE_RAW_CACHE and len(self.raw_cache) > 1:
                self.raw_cache.pop(next(iter(self.raw_cache)))
        return status, body

    def refresh(self, now: float | None = None) -> dict[str, int]:
        """One pass. Keeps the old copy of anything it cannot refresh."""
        now = time.time() if now is None else now
        stats = {"listed": 0, "updated": 0, "failed": 0}
        status, _, body = self.fetch(self.manifest_url)
        if status != 200:
            raise RuntimeError(f"store manifest returned HTTP {status}")
        manifest = body.decode("utf-8")
        names = store_repositories(json.loads(manifest))
        stats["listed"] = len(names)
        limited = False
        for name in names:
            with self.lock:
                old = self.repos.get(name)
            status, headers, _ = self.fetch(f"https://github.com/{name}/releases/latest", follow=False)
            location = {k.lower(): v for k, v in headers.items()}.get("location", "")
            tag = location.split("/releases/tag/", 1)[1] if status in (301, 302) and "/releases/tag/" in location else None
            if old and old.get("tag") == tag and now - old.get("checked", 0) < STORE_FULL_REFRESH:
                continue
            if tag is None or limited:
                stats["failed"] += 1
                continue
            api = "https://api.github.com/repos/" + name
            repo_status, _, repo_body = self.fetch(api)
            release_status, _, release_body = self.fetch(api + "/releases/latest")
            if repo_status != 200 or release_status != 200:
                # Out of logged-out API requests for this hour: stop asking, try again next pass.
                limited = limited or repo_status in (403, 429) or release_status in (403, 429)
                stats["failed"] += 1
                continue
            entry = {"tag": tag, "checked": now, "repo": _trim_repo(json.loads(repo_body)),
                     "release": _trim_release(json.loads(release_body))}
            with self.lock:
                self.repos[name] = entry
            stats["updated"] += 1
        with self.lock:
            # Repositories taken off the Store's list stop being served.
            self.repos = {name: self.repos[name] for name in names if name in self.repos}
            self.manifest, self.listed = manifest, set(names)
            text = json.dumps({"repos": self.repos, "manifest": manifest}, indent=1)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(text)
        tmp.replace(self.path)
        return stats

    def run_forever(self, log: Callable[[str], None]) -> None:
        while True:
            try:
                log(f"store mirror: {self.refresh()}")
            except Exception as exc:  # keep serving the last good copy
                log(f"store mirror refresh failed: {exc}")
            time.sleep(STORE_INTERVAL)

    def start(self, log: Callable[[str], None]) -> None:
        threading.Thread(target=self.run_forever, args=(log,), daemon=True).start()


class Catalog:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.updates: list[dict[str, Any]] = []
        self.reload()

    def reload(self) -> None:
        raw = load_json(MANIFEST_PATH)
        built: list[dict[str, Any]] = []
        public = self.config["public_base_url"].rstrip("/")
        # Hash each distinct package file once (eau/fcs rows share one tar).
        hash_cache: dict[str, tuple[str, int]] = {}
        for entry in raw:
            pkg_name = entry["package"]
            pkg_path = PACKAGES_DIR / pkg_name
            if not pkg_path.is_file():
                print(f"warning: missing package {pkg_path}", file=sys.stderr)
                continue
            if pkg_name not in hash_cache:
                digest = sha1_file(pkg_path)
                length = pkg_path.stat().st_size
                hash_cache[pkg_name] = (digest, length)
            digest, length = hash_cache[pkg_name]
            # The robot's system manager keeps offers by id and never refreshes a known one, so a
            # republished package needs a new id or robots keep its old URL/shaHash until reboot.
            uid = f'{entry.get("_id") or pkg_path.stem}-{digest[:12]}'
            record = {
                "_id": uid,
                "created": entry.get("created", int(time.time() * 1000)),
                "accountId": entry.get("accountId", self.config.get("account_id", "local")),
                "fromVersion": entry["fromVersion"],
                "toVersion": entry["toVersion"],
                "changes": entry.get("changes", ""),
                "url": package_url(public, digest, pkg_name),
                "shaHash": digest,
                "length": length,
                "subsystem": entry["subsystem"],
                # Keep multi-flag filters as a comma string for matching + responses.
                "filter": ",".join(normalize_filters(entry.get("filter", ""))),
                "dependencies": entry.get("dependencies") or {},
                "_package_path": str(pkg_path),
                "_package_name": pkg_name,
            }
            built.append(record)
        # Swap atomically so concurrent GetUpdateFrom never sees a cleared list
        # while large packages are still being hashed.
        self.updates = built
        print(f"loaded {len(self.updates)} update(s) from {MANIFEST_PATH}")

    def package_by_name(self, pkg_name: str) -> dict[str, Any] | None:
        for u in self.updates:
            if u.get("_package_name") == pkg_name:
                return u
        return None

    def integrity(self, *, verify_hash: bool = False) -> list[dict[str, Any]]:
        """Per distinct package: on-disk size vs catalog; optionally re-hash.

        Default is size-only so /health stays cheap for multi-hundred-MB
        packages. Pass verify_hash=True after reload when a full check is wanted.
        """
        seen: set[str] = set()
        rows: list[dict[str, Any]] = []
        for u in self.updates:
            name = u.get("_package_name") or Path(u.get("_package_path", "")).name
            if not name or name in seen:
                continue
            seen.add(name)
            path = Path(u["_package_path"])
            row: dict[str, Any] = {
                "package": name,
                "shaHash": u["shaHash"],
                "length": u["length"],
                "exists": path.is_file(),
                "sizeMatch": False,
                "hashMatch": None,
            }
            if path.is_file():
                size = path.stat().st_size
                row["sizeMatch"] = size == u["length"]
                if not row["sizeMatch"]:
                    row["onDiskLength"] = size
                    row["hashMatch"] = False
                elif verify_hash:
                    row["hashMatch"] = sha1_file(path) == u["shaHash"]
                else:
                    # Catalog shaHash was computed from this size at last reload.
                    row["hashMatch"] = True
            else:
                row["hashMatch"] = False
            rows.append(row)
        return rows

    def list_from(
        self, *, subsystem: str, from_version: str, filt: str
    ) -> list[dict[str, Any]]:
        """Offer the latest package for subsystem/filter from any installed version.

        Exact fromVersion rows are preferred when present, but any other
        installed version is also eligible for the highest toVersion. Skip only
        when the robot already reports that latest toVersion.
        """
        matches = [
            u
            for u in self.updates
            if u["subsystem"] == subsystem
            and filter_matches(u.get("filter", ""), filt)
        ]
        if not matches:
            return []
        latest = max(matches, key=lambda u: version_key(u["toVersion"]))["toVersion"]
        if from_version == latest:
            return []
        candidates = [u for u in matches if u["toVersion"] == latest]
        exact = [u for u in candidates if u["fromVersion"] == from_version]
        chosen = exact or candidates
        # System Manager expects fromVersion to be the version currently on disk.
        out: list[dict[str, Any]] = []
        for u in chosen:
            rewritten = dict(u)
            rewritten["fromVersion"] = from_version
            out.append(rewritten)
        out.sort(key=lambda u: version_key(u["toVersion"]), reverse=True)
        return out

    def get_from(
        self, *, subsystem: str, from_version: str, filt: str
    ) -> dict[str, Any] | None:
        updates = self.list_from(
            subsystem=subsystem, from_version=from_version, filt=filt
        )
        if not updates:
            return None
        best = updates[0]["toVersion"]
        candidates = [u for u in updates if u["toVersion"] == best]
        # Stable pick so retries never flip url/shaHash among equal toVersions.
        chosen = sorted(candidates, key=lambda u: str(u.get("_id") or ""))[0]
        out = public_update(chosen)
        # Echo the robot's request filter when it matched a multi-flag package.
        if filt:
            for flag in normalize_filters(chosen.get("filter", "")):
                if flag.startswith(filt):
                    out["filter"] = flag
                    break
        return out


def hmac_sha256(key: bytes, msg: str | bytes) -> bytes:
    if isinstance(msg, str):
        msg = msg.encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).digest()


def sign_string(key: bytes, msg: str) -> str:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_sig_v4(
    *,
    method: str,
    path: str,
    headers: dict[str, str],
    body: bytes,
    accounts: dict[str, str],
    skew_seconds: int = 900,
) -> tuple[bool, str, tuple[str, str] | None]:
    """Check a JSC SigV4 signature.

    The credential scope (region/service) is taken from the request itself: the
    signing key is derived from it, so a wrong scope cannot produce a valid
    signature. Returns (ok, detail, (region, service)).
    """
    auth = headers.get("authorization", "")
    if not auth.startswith("AWS4-HMAC-SHA256 "):
        return False, "missing AWS4 authorization", None

    # Credential=AKID/date/region/service/aws4_request, SignedHeaders=..., Signature=...
    parts = {}
    for piece in auth[len("AWS4-HMAC-SHA256 ") :].split(","):
        piece = piece.strip()
        if "=" in piece:
            k, v = piece.split("=", 1)
            parts[k.strip()] = v.strip()

    try:
        cred = parts["Credential"]
        signed_headers = parts["SignedHeaders"]
        signature = parts["Signature"]
        access_key, date_stamp, region, service, _term = cred.split("/")
    except (KeyError, ValueError):
        return False, "malformed authorization", None

    scope = (region, service)

    secret = accounts.get(access_key)
    if secret is None:
        return False, "unknown access key", scope

    amz_date = headers.get("x-amz-date", "")
    if not amz_date:
        return False, "missing x-amz-date", scope
    try:
        req_time = datetime.strptime(amz_date, "%Y%m%dT%H%M%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return False, "bad x-amz-date", scope
    if abs(time.time() - req_time.timestamp()) > skew_seconds:
        return False, "clock skew too large", scope

    # Canonical request
    hdr_names = [h.strip().lower() for h in signed_headers.split(";")]
    canonical_headers = ""
    for name in hdr_names:
        # Host may include port; header keys are lowercased by our handler.
        value = headers.get(name, "")
        canonical_headers += f"{name}:{value.strip()}\n"
    payload_hash = hashlib.sha256(body).hexdigest()
    canonical_request = "\n".join(
        [
            method.upper(),
            path if path.startswith("/") else "/" + path,
            "",  # query string
            canonical_headers,
            ";".join(hdr_names),
            payload_hash,
        ]
    )
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            f"{date_stamp}/{region}/{service}/aws4_request",
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    k_date = hmac_sha256(("AWS4" + secret).encode("utf-8"), date_stamp)
    k_region = hmac_sha256(k_date, region)
    k_service = hmac_sha256(k_region, service)
    k_signing = hmac_sha256(k_service, "aws4_request")
    expected = sign_string(k_signing, string_to_sign)
    if not hmac.compare_digest(expected, signature):
        return False, "signature mismatch", scope
    return True, access_key, scope


class BodyTooLarge(Exception):
    pass


# Largest POST body accepted. Robot calls are small JSON or a photo for Media.Create; backups stream through PUT.
MAX_BODY = 32 * 1024 * 1024


class Handler(BaseHTTPRequestHandler):
    server_version = "jibo-ota-server/1.0"
    # Drop a connection that sends or reads nothing for this long, so slow clients can't hold every thread.
    # Robots give up on an idle download after 120 s themselves.
    timeout = 180
    catalog: Catalog
    config: dict[str, Any]
    backups: BackupStore
    robots: RobotRegistry
    keys: KeyStore
    media: MediaStore

    def log_message(self, fmt: str, *args: Any) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        sys.stderr.write("[%s] %s - %s\n" % (ts, self.address_string(), fmt % args))

    def _headers_lower(self) -> dict[str, str]:
        return {k.lower(): v for k, v in self.headers.items()}

    def _read_body(self) -> bytes:
        """The request body, or BodyTooLarge (a 413) when it is bigger than any robot call sends."""
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            raise BodyTooLarge("bad Content-Length") from None
        if length < 0 or length > MAX_BODY:
            raise BodyTooLarge(f"Content-Length {length}")
        if length > 0:
            return self.rfile.read(length)
        # Chunked / unknown length: drain until EOF (rare for classic JSC).
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            total = 0
            while True:
                line = self.rfile.readline(1024)
                if not line:
                    break
                try:
                    size = int(line.strip().split(b";")[0], 16)
                except ValueError:
                    break
                if size == 0:
                    # trailer
                    while True:
                        trailer = self.rfile.readline()
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                total += size
                if total > MAX_BODY:
                    raise BodyTooLarge("chunked body")
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)  # CRLF
            return b"".join(chunks)
        return b""

    def _caller_robot_id(self) -> str | None:
        return extract_access_key(self._headers_lower())

    def _require_robot(self, *, loop_id: str | None = None) -> dict[str, Any] | None:
        robot_id = self._caller_robot_id()
        if not robot_id:
            self._send_error_json(
                401,
                "AuthFailure",
                "missing robot access key in Authorization Credential=",
            )
            return None
        # Prefer the loopId the robot already knows (KB / STS cache) over our
        # synthetic sha1, so Backup.New/List and Media stay consistent.
        extras: dict[str, Any] = {}
        if loop_id:
            extras["loopId"] = str(loop_id)
        return self.robots.touch(robot_id, **extras)

    def _send_bytes(self, status: int, data: bytes, content_type: str, extra_headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _send_file(
        self,
        path: Path,
        *,
        content_type: str = "application/octet-stream",
        extra_headers: dict | None = None,
        etag: str | None = None,
        no_store: bool = False,
        head_only: bool = False,
    ) -> None:
        """Stream a file out; OTA packages and backups are hundreds of MB.

        Open first, then fstat that fd so Content-Length matches the inode we
        actually stream (safe across os.replace of the path). head_only sends
        the same headers with an empty body (HTTP HEAD).
        """
        started = time.monotonic()
        sent = 0
        try:
            with path.open("rb") as f:
                size = os.fstat(f.fileno()).st_size
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(size))
                if no_store:
                    for k, v in NO_STORE_HEADERS.items():
                        self.send_header(k, v)
                if etag:
                    self.send_header("ETag", f'"{etag}"')
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                if head_only:
                    return
                try:
                    for chunk in iter(lambda: f.read(STREAM_CHUNK), b""):
                        self.wfile.write(chunk)
                        sent += len(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    # jibo-download-update aborts on its own 120 s socket timeout.
                    log_line(
                        f"client hung up during {path.name} "
                        f"sent={sent}/{size} peer={self.client_address[0]}"
                    )
                    return
        except FileNotFoundError:
            self.send_error(404, "not found")
            return
        elapsed = time.monotonic() - started
        log_line(
            f"served {path.name} bytes={sent}/{size} "
            f"{elapsed:.1f}s peer={self.client_address[0]}"
        )

    def _send_json(
        self,
        status: int,
        payload: Any,
        extra_headers: dict | None = None,
        *,
        head_only: bool = False,
        content_type: str = "application/x-amz-json-1.1",
    ) -> None:
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def _health_payload(self, *, verify_hash: bool = False) -> dict[str, Any]:
        robot_count = len(list(ROBOTS_DIR.glob("*.json"))) if ROBOTS_DIR.is_dir() else 0
        packages = self.catalog.integrity(verify_hash=verify_hash)
        ok = all(
            p.get("exists") and p.get("sizeMatch") and p.get("hashMatch")
            for p in packages
        ) if packages else True
        return {
            "ok": ok,
            "updates": len(self.catalog.updates),
            "robots": robot_count,
            "public_base_url": self.config["public_base_url"],
            "packages": packages,
        }

    def _resolve_package(
        self, path: str
    ) -> tuple[Path, str | None] | None:
        """Parse /packages/... into (pkg_path, etag) or send an error and return None."""
        rest = path[len("/packages/") :]
        parts = [p for p in rest.split("/") if p]
        if not parts or any(p.startswith(".") for p in parts):
            self.send_error(400, "bad package path")
            return None
        if len(parts) == 2:
            want_hash, name = parts
            if not re.fullmatch(r"[0-9a-fA-F]{40}", want_hash):
                self.send_error(400, "bad package hash")
                return None
        elif len(parts) == 1:
            # Unhashed /packages/<name> allowed robots to keep a stale shaHash
            # while downloading the current file (checksum A != B). Only
            # content-addressed URLs from GetUpdateFrom are accepted.
            log_line(f"rejected legacy package path /packages/{parts[0]}")
            self.send_error(404, "use content-addressed /packages/<shaHash>/<file>")
            return None
        else:
            self.send_error(400, "bad package path")
            return None
        if "/" in name or name.startswith(".") or not name:
            self.send_error(400, "bad package name")
            return None
        pkg = PACKAGES_DIR / name
        if not pkg.is_file():
            self.send_error(404, "package not found")
            return None
        record = self.catalog.package_by_name(name)
        if record:
            digest = record["shaHash"]
        else:
            digest = sha1_file(pkg)
        if want_hash.lower() != digest.lower():
            log_line(
                f"package hash mismatch path={want_hash} catalog={digest} "
                f"name={name}"
            )
            self.send_error(404, "package hash mismatch")
            return None
        return pkg, digest

    def _serve_package(self, path: str, *, head_only: bool = False) -> None:
        resolved = self._resolve_package(path)
        if resolved is None:
            return
        pkg, digest = resolved
        self._send_file(pkg, etag=digest, no_store=True, head_only=head_only)

    def _discard_upload(self) -> None:
        """A robot log upload (see Log_ above): read it to the end and drop it."""
        try:
            left = int(self.headers.get("Content-Length") or "")
        except ValueError:
            self.close_connection = True
            self.send_error(411, "length required")
            return
        if left < 0 or left > 256 * 1024 * 1024:
            self.close_connection = True
            self.send_error(413, "too large")
            return
        while left > 0:
            chunk = self.rfile.read(min(left, 65536))
            if not chunk:
                break
            left -= len(chunk)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _post_beefy(self, body: bytes) -> tuple[int, bytes] | None:
        """This robot request, passed on to BEefy unchanged; None when BEefy can't be reached."""
        headers = self._headers_lower()
        keep = {k: headers[k] for k in ("x-amz-target", "x-amz-date", "authorization", "x-jibo-robotid", "content-type") if headers.get(k)}
        url = os.environ.get("BEAKER_BEEFY_URL", "https://api.5x1.com/")
        try:
            with urlopen(Request(url, data=body, headers=keep, method="POST"), timeout=25) as res:
                status, data = res.status, res.read()
        except HTTPError as err:
            status, data = err.code, err.read()
        except (URLError, OSError) as err:
            log_line(f"BEefy forward of {keep.get('x-amz-target')} failed: {err}")
            return None
        log_line(f"forwarded {keep.get('x-amz-target')} to BEefy -> {status}")
        return status, data

    def _forward_to_beefy(self, body: bytes) -> None:
        """BEacon's personal-report calendar settings live in BEefy; robots only know this endpoint."""
        got = self._post_beefy(body)
        if got is None:
            self._send_json(502, {"error": "Could not reach the 5x1 calendar service."})
            return
        status, data = got
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_error_json(self, status: int, code: str, message: str) -> None:
        self._send_json(
            status,
            {"__type": code, "code": code, "message": message},
            {"x-amzn-errortype": code},
        )

    def _check_auth(self, body: bytes) -> bool:
        if not self.config.get("require_auth", False):
            return True
        headers = self._headers_lower()
        ok, detail, scope = verify_sig_v4(
            method=self.command,
            path=urlparse(self.path).path or "/",
            headers=headers,
            body=body,
            accounts=self.config.get("accounts") or {},
        )
        if not ok:
            self._send_error_json(401, "AuthFailure", detail)
            return False
        # Signed fine; just note when the scope is not the one this target uses,
        # so a new service showing up here is visible in the log.
        target = headers.get("x-amz-target", "")
        want = target_service(target)
        if scope and want and scope[1] != want:
            log_line(f"note: {target} signed as service={scope[1]!r} (models say {want!r})")
        return True

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)

        if path in ("/", "/health"):
            self._send_json(200, self._health_payload(verify_hash=False))
            return

        if path == "/reload":
            peer_ip = self.client_address[0]
            if not reload_allowed(peer_ip):
                log_line(f"reload denied for peer={peer_ip!r}")
                self._send_error_json(
                    403,
                    "AccessDenied",
                    "reload is limited to 192.168.0.0/16 except 192.168.7.55",
                )
                return
            # Re-read config so public_base_url (and similar) take effect without
            # a full process restart.
            try:
                fresh = load_json(DEFAULT_CONFIG)
                for key in (
                    "public_base_url",
                    "require_auth",
                    "region",
                    "service",
                    "account_id",
                    "accounts",
                ):
                    if key in fresh:
                        self.config[key] = fresh[key]
            except Exception as exc:
                self._send_json(500, {"error": f"config reload failed: {exc}"})
                return
            self.catalog.reload()
            packages = self.catalog.integrity(verify_hash=True)
            for row in packages:
                if not row.get("exists"):
                    log_line(f"integrity FAIL missing package={row.get('package')}")
                elif not row.get("sizeMatch"):
                    log_line(
                        f"integrity FAIL size drift package={row.get('package')} "
                        f"catalog={row.get('length')} disk={row.get('onDiskLength')}"
                    )
                elif not row.get("hashMatch"):
                    log_line(
                        f"integrity FAIL hash drift package={row.get('package')} "
                        f"catalog={row.get('shaHash')}"
                    )
            self._send_json(
                200,
                {
                    "reloaded": True,
                    "updates": len(self.catalog.updates),
                    "public_base_url": self.config["public_base_url"],
                    "packages": packages,
                },
            )
            return

        if path == EBAY_DELETION_PATH:
            code = parse_qs(parsed.query).get("challenge_code", [""])[0]
            try:
                token = (ROOT / "updates" / "keys" / "ebay-verification-token").read_text().strip()
            except OSError:
                token = ""
            if not code or not token:
                self._send_error_json(404, "NotFound", "no challenge_code or no token")
                return
            log_line("eBay account-deletion endpoint verified")
            self._send_json(200, {"challengeResponse": ebay_challenge_response(code, token)}, content_type="application/json")
            return

        # Everything the Store shows except packages: its list, and files from the repositories on it.
        cors = {"Access-Control-Allow-Origin": "*"}  # public data; the web store reads it from the browser
        if path == "/store/manifest.json":
            if self.store.manifest is None:
                self._send_json(503, {"__type": "Unavailable", "message": "the Store list has not been fetched yet"}, cors)
            else:
                self._send_bytes(200, self.store.manifest.encode("utf-8"), "application/json", cors)
            return
        raw = re.fullmatch(r"/store/raw/([A-Za-z0-9-]{1,39})/([A-Za-z0-9._-]{1,100})/([A-Za-z0-9._-]{1,100})/((?:[A-Za-z0-9._ ()-]+/)*[A-Za-z0-9._ ()-]+)", path)
        if raw and ".." not in raw.group(4).split("/"):
            got = self.store.raw(*raw.groups())
            if got is None:
                self._send_json(404, {"__type": "NotFound", "message": "not in the 5x1 Store"}, cors)
            else:
                kind = mimetypes.guess_type(raw.group(4))[0] or "text/plain"
                # Files come from anyone's repository: never let one run as a page on this origin.
                self._send_bytes(got[0], got[1], "text/plain; charset=utf-8" if kind.startswith("text/") or kind.endswith("json") else kind,
                                 dict(cors, **{"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox; default-src 'none'"}))
            return
        # The Store's repository / latest-release answers (with BEacon votes), for BEacon and store.5x1.com's pages.
        store = re.fullmatch(r"/store/repos/([^/]+)/([^/]+)(/releases/latest)?", path)
        if store:
            data = self.store.get(store.group(1), store.group(2), bool(store.group(3)))
            if data is None:
                self._send_json(404, {"__type": "NotFound", "code": "NotFound", "message": "not in the 5x1 Store"},
                                dict(cors, **{"x-amzn-errortype": "NotFound"}))
            else:
                self._send_json(200, data, cors)
            return

        if path.startswith("/packages/"):
            self._serve_package(path, head_only=False)
            return

        if path.startswith("/backups/"):
            rest = path[len("/backups/") :]
            parts = [p for p in rest.split("/") if p]
            if len(parts) != 2 or any(p.startswith(".") for p in parts):
                self.send_error(400, "bad backup path")
                return
            robot_id, name = parts
            got = self.backups.locate(robot_id, name)
            if not got:
                self.send_error(404, "backup not found")
                return
            data_path, meta = got
            extra = {"ETag": str(meta["etag"])} if meta.get("etag") else None
            self._send_file(data_path, extra_headers=extra, no_store=True)
            return

        if path.startswith("/media/"):
            rest = path[len("/media/") :]
            parts = [p for p in rest.split("/") if p]
            if len(parts) != 2 or any(p.startswith(".") for p in parts):
                self.send_error(400, "bad media path")
                return
            robot_id, name = parts
            data_path = MEDIA_DIR / safe_id(robot_id) / safe_id(name)
            meta_path = MEDIA_DIR / safe_id(robot_id) / f"{safe_id(name)}.json"
            if not data_path.is_file():
                self.send_error(404, "media not found")
                return
            ctype = "application/octet-stream"
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    # x-type carries Jibo's own labels (thumb/photo), not MIME.
                    if "/" in str(meta.get("type") or ""):
                        ctype = meta["type"]
                except (OSError, json.JSONDecodeError):
                    pass
            self._send_file(data_path, content_type=ctype)
            return

        self.send_error(404, "not found")

    def do_HEAD(self) -> None:  # noqa: N802
        """Same headers as GET for health/packages so CF/probes never see 501."""
        parsed = urlparse(self.path)
        path = unquote(parsed.path)

        if path in ("/", "/health"):
            self._send_json(200, self._health_payload(verify_hash=False), head_only=True)
            return

        if path.startswith("/packages/"):
            self._serve_package(path, head_only=True)
            return

        self.send_error(404, "not found")

    def do_PUT(self) -> None:  # noqa: N802
        # Backup.New returns an uploadUrl; robot PUTs the blob here (unsigned).
        # Body is MD5'd then discarded — never written to disk.
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if path == "/logs/discard":
            self._discard_upload()
            return
        if not path.startswith("/backups/"):
            self.send_error(404, "not found")
            return
        rest = path[len("/backups/") :]
        parts = [p for p in rest.split("/") if p]
        if len(parts) != 2 or any(p.startswith(".") for p in parts):
            self.send_error(400, "bad backup path")
            return
        robot_id, name = parts
        qs = parse_qs(parsed.query)
        loop_id = (qs.get("loopId") or [None])[0]
        if not self.backups.claim_upload(robot_id, name, (qs.get("token") or [None])[0]):
            log_line(f"Backup PUT refused robot={robot_id!r} name={name}: no valid upload token")
            self.close_connection = True  # body is left unread
            self.send_error(403, "upload URL not issued by Backup.New, expired or used")
            return
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            # S3 requires it, and jibo-system-backup always sets it; without it
            # we would happily store an empty "backup".
            self.send_error(411, "length required")
            return
        length = int(raw_length or 0)
        try:
            # Drain + MD5 the body; payload is discarded (metadata only).
            etag = self.backups.save_upload(
                robot_id,
                name,
                stream=self.rfile,
                length=length,
                loop_id=str(loop_id) if loop_id else None,
            )
        except ValueError:
            self.send_error(400, "bad backup path")
            return
        except IncompleteUpload as exc:
            log_line(f"Backup PUT incomplete robot={robot_id!r} name={name}: {exc}")
            try:
                self.send_error(400, "incomplete body")
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        # S3 answers a completed PUT with 200 + ETag; jibo-system-backup reads
        # only the ETag header, then verifies it through Backup.List.
        self.send_response(200)
        self.send_header("ETag", etag)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        try:
            body = self._read_body()
        except BodyTooLarge as exc:
            log_line(f"POST refused from {self.client_address[0]}: {exc}")
            self.close_connection = True  # the body is left unread
            self._send_error_json(413, "RequestEntityTooLarge", "request body too large")
            return
        if urlparse(self.path).path == EBAY_DELETION_PATH:  # eBay's signed notice, not a robot call
            log_line(f"eBay account-deletion notice bytes={len(body)}")
            self.send_response(204)
            self.end_headers()
            return
        if not self._check_auth(body):
            return

        headers = self._headers_lower()
        target = headers.get("x-amz-target", "")
        op = target.split(".")[-1] if target else ""
        prefix = target.split(".")[0] if "." in target else ""
        robot_id = self._caller_robot_id()
        clen = headers.get("content-length", "0")
        log_line(
            f"POST target={target or '(none)'} robot={robot_id!r} "
            f"contentLength={clen} bytes_read={len(body)}"
        )

        # Media.Create sends a raw binary payload (not JSON). Handle before json.loads.
        if prefix.startswith("Media_"):
            payload: dict[str, Any] = {}
            if op != "Create":
                try:
                    payload = json.loads(body.decode("utf-8") or "{}")
                except (json.JSONDecodeError, UnicodeDecodeError):
                    payload = {}
                if not isinstance(payload, dict):
                    self._send_error_json(400, "SerializationException", "body must be a JSON object")
                    return
            self._media_op(op, payload, body)
            return

        # Key.ShareBinary is the other streaming-payload op (id in x-id).
        if prefix.startswith("Key_") and op == "ShareBinary":
            self._key_op(op, {"id": headers.get("x-id")}, body)
            return

        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            self._send_error_json(400, "SerializationException", "invalid JSON")
            return
        if not isinstance(payload, dict):
            self._send_error_json(400, "SerializationException", "body must be a JSON object")
            return

        # Learn serial / friendly id from whatever the robot sends. loopId is
        # adopted by the individual handlers, which also see the x-loop-id header.
        if robot_id:
            extras: dict[str, Any] = {}
            if payload.get("serial"):
                extras["serial"] = payload["serial"]
            if payload.get("serialNumber"):
                extras["serial"] = payload["serialNumber"]
            if payload.get("friendlyId"):
                extras["friendlyId"] = payload["friendlyId"]
            if payload.get("robotFriendlyId"):
                extras["friendlyId"] = payload["robotFriendlyId"]
            if extras:
                self.robots.touch(robot_id, **extras)

        if prefix.startswith("Backup_"):
            self._backup_op(op, payload)
            return
        if prefix.startswith("Loop_"):
            if op in ("GetCalendarFeeds", "SetCalendarFeed", "ClearCalendarFeed", "TestCalendarFeed",
                      "GetCommuteAddresses", "SetCommuteAddress", "ClearCommuteAddress", "SetPhoneBattery",
                      "GetNewsTopics", "SetNewsTopics", "TranslateSpeech"):
                self._forward_to_beefy(body)
                return
            if op in ("List", "ListLoops"):
                self._loop_list(payload)
                return
            if op == "GetRobot":
                self._loop_get_robot(payload)
                return
            if op == "SuspendLoop":
                # Factory reset (WipeUtil) suspends the loop first and gives up, back in normal mode, on any error.
                # Jibo's loop lives on the robot and BEefy, so there is nothing to suspend here; answer like BEefy.
                log_line(f"Loop.SuspendLoop robot={robot_id!r} (factory reset)")
                self._send_json(200, {"result": "ok"})
                return
        if prefix.startswith("Robot_") and op == "GetRobot":
            self._robot_get(payload)
            return
        if prefix.startswith("Key_"):
            self._key_op(op, payload)
            return
        if prefix.startswith("Notification_"):
            self._notification_op(op, payload)
            return
        if prefix.startswith("Log_") and op in (
            "PutEvents",
            "PutEventsAsync",
            "PutBinary",
            "PutBinaryAsync",
            "PutAsrBinary",
        ):
            log_line(f"Log.{op} robot={robot_id!r} keys={list(payload.keys())}")
            # The robot's log client crashes without an uploadUrl for the *Async calls, and that crash made logrotate skip
            # every rotation until /tmp (64 MB RAM) filled and Jibo stopped. Give it one that accepts and discards the
            # upload (no robot logs are kept). It always uploads over https to the URL's host:port, so no :80 here.
            host = urlparse(self.config["public_base_url"]).hostname or "joap.5x1.com"
            self._send_json(200, {"uploadUrl": f"https://{host}/logs/discard"} if op.endswith("Async") or op == "PutAsrBinary" else {})
            return
        if op == "StoreVote":
            # BEacon's Store star. Counted only for a robot that acts like one here (store_voter_problem) and that
            # BEefy agrees has really been talking to 5x1 (it forwards this same request); one star per robot name.
            repo, starred = payload.get("repo"), payload.get("starred")
            name = self._headers_lower().get("x-jibo-robotid", "").strip()
            if not robot_id:
                self._send_error_json(401, "AuthFailure", "missing robot access key in Authorization Credential=")
            elif not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}", repo) or not isinstance(starred, bool):
                self._send_error_json(400, "ValidationException", "repo (owner/name) and starred (true/false) required")
            elif self.store.get(*repo.split("/"), False) is None:
                self._send_error_json(404, "NotFound", "not in the 5x1 Store")
            else:
                problem = store_voter_problem(self.robots.get(robot_id), name, int(time.time() * 1000))
                if problem is None:
                    got = self._post_beefy(body)
                    verified = got is not None and got[0] == 200 and (json.loads(got[1] or b"{}") or {}).get("verified") is True
                    problem = None if verified else "BEefy did not verify it" + (f" (HTTP {got[0]})" if got else " (unreachable)")
                if problem:
                    log_line(f"Store vote refused robot={robot_id!r} name={name!r} repo={repo!r}: {problem}")
                    self._send_json(403, {"__type": "Forbidden", "error": "Unable to star", "message": "Unable to star"})
                else:
                    self.robots.touch(robot_id, storeName=name)
                    stars = self.store.vote(name, repo, starred)
                    log_line(f"Store vote robot={robot_id!r} name={name!r} repo={repo!r} starred={starred} -> {stars}")
                    self._send_json(200, {"repo": repo.lower(), "starred": starred, "stars": stars})
            return
        if op == "GetUpdateFrom":
            self._get_update_from(payload)
        elif op == "ListUpdatesFrom":
            self._list_updates_from(payload)
        elif op == "ListUpdates":
            self._list_updates(payload)
        else:
            log_line(f"unsupported target={target!r} payload_keys={list(payload.keys())}")
            self._send_error_json(
                400,
                "UnknownOperationException",
                f"unsupported target: {target or '(missing X-Amz-Target)'}",
            )

    def _key_op(self, op: str, payload: dict[str, Any], body: bytes = b"") -> None:
        req_loop = payload.get("loopId")
        profile = self._require_robot(loop_id=str(req_loop) if req_loop else None)
        if not profile:
            return
        robot_id = profile["robotId"]
        loop_id = req_loop or profile.get("loopId")

        if op == "ShouldCreate":
            # True => robot may create a local UGC key (STS keyRequired=false).
            log_line(f"Key.ShouldCreate robot={robot_id!r} loopId={loop_id!r} -> true")
            self._send_json(200, {"shouldCreate": True})
            return
        if op == "CreateRequest":
            public_key = payload.get("publicKey") or ""
            if not loop_id:
                self._send_error_json(400, "ValidationException", "loopId required")
                return
            rec = self.keys.create_request(
                robot_id=robot_id, loop_id=str(loop_id), public_key=str(public_key)
            )
            log_line(f"Key.CreateRequest id={rec['id']!r} loopId={loop_id!r}")
            self._send_json(200, rec)
            return
        if op == "GetRequest":
            req_id = payload.get("id")
            if not req_id:
                self._send_error_json(400, "ValidationException", "id required")
                return
            rec = self.keys.get_request(str(req_id))
            if not rec:
                self._send_error_json(404, "NotFound", "request not found")
                return
            self._send_json(200, rec)
            return
        if op == "Share":
            req_id = payload.get("id")
            encrypted = payload.get("encryptedKey")
            if not req_id or encrypted is None:
                self._send_error_json(
                    400, "ValidationException", "id and encryptedKey required"
                )
                return
            rec = self.keys.share(str(req_id), str(encrypted))
            if not rec:
                self._send_error_json(404, "NotFound", "request not found")
                return
            log_line(f"Key.Share id={req_id!r}")
            self._send_json(200, rec)
            return
        if op == "ListIncomingRequests":
            self._send_json(200, self.keys.list_incoming(str(loop_id or "")))
            return
        if op == "ListBinaryRequests":
            self._send_json(200, [])
            return
        if op == "ShareBinary":
            # No binary escrow here; answer in the model's shape so STS logs a
            # record instead of a parse error.
            req_id = str(payload.get("id") or uuid.uuid4().hex)
            log_line(f"Key.ShareBinary id={req_id!r} bytes={len(body)} (not stored)")
            self._send_json(
                200,
                {
                    "id": req_id,
                    "accountId": robot_id,
                    "loopId": str(loop_id or ""),
                    "encryptedUrl": "",
                },
            )
            return
        if op == "Backup":
            if not loop_id or payload.get("encryptedKey") is None:
                self._send_error_json(
                    400, "ValidationException", "loopId and encryptedKey required"
                )
                return
            if not self._owns_key_loop(profile, str(loop_id)):
                return
            rec = self.keys.backup_key(
                robot_id=robot_id,
                loop_id=str(loop_id),
                encrypted_key=str(payload["encryptedKey"]),
                password_hash=payload.get("passwordHash"),
            )
            log_line(f"Key.Backup loopId={loop_id!r}")
            self._send_json(200, rec)
            return
        if op == "Restore":
            if not loop_id:
                self._send_error_json(400, "ValidationException", "loopId required")
                return
            rec = self.keys.restore_key(str(loop_id))
            if not rec:
                # SSM hasKeyBackup treats this as "no key backup".
                self._send_error_json(404, "BACKUP_NOT_FOUND", "no key backup")
                return
            if not self._owns_key_loop(profile, str(loop_id)):
                return
            # Probe with passwordHash "X" from SSM — wrong password means backup exists.
            # A missing hash is a wrong one; otherwise anyone could skip the check.
            given, stored = payload.get("passwordHash"), rec.get("passwordHash")
            if not given or not stored or not hmac.compare_digest(str(given), str(stored)):
                self._send_error_json(403, "BACKUP_PASSWORD_WRONG", "wrong password")
                return
            self._send_json(
                200,
                {
                    "loopId": rec["loopId"],
                    "accountId": rec.get("accountId", robot_id),
                    "encryptedKey": rec["encryptedKey"],
                },
            )
            return

        log_line(f"unsupported Key op={op!r}")
        self._send_error_json(
            400, "UnknownOperationException", f"unsupported key op: {op}"
        )

    def _owns_key_loop(self, profile: dict[str, Any], loop_id: str) -> bool:
        """Only the robot whose loop this is may back up / restore its key."""
        rec = self.keys.restore_key(loop_id)
        # The profile check alone is not enough: a fresh access key adopts any
        # loopId it is sent first, so an existing backup must also be the caller's.
        if profile.get("loopId") == loop_id and (not rec or rec.get("accountId") == profile["robotId"]):
            return True
        log_line(f"Key: robot={profile['robotId']!r} denied loopId={loop_id!r}")
        self._send_error_json(403, "AccessDeniedException", "loop belongs to another robot")
        return False

    def _media_op(self, op: str, payload: dict[str, Any], body: bytes) -> None:
        headers = self._headers_lower()
        hdr_loop = headers.get("x-loop-id") or payload.get("loopId")
        profile = self._require_robot(loop_id=str(hdr_loop) if hdr_loop else None)
        if not profile:
            return
        robot_id = profile["robotId"]

        if op == "Create":
            # Media API: metadata in headers; body is the raw blob (may be empty
            # when MMS lacks a UGC key — still accept so photo sync does not block).
            loop_id = hdr_loop or profile["loopId"]
            path = headers.get("x-path") or payload.get("path") or f"media-{uuid.uuid4().hex[:8]}"
            media_type = headers.get("x-type") or payload.get("type")
            reference = headers.get("x-reference") or payload.get("reference")
            enc_hdr = headers.get("x-encrypted", "").lower()
            encrypted = enc_hdr in ("1", "true", "yes") or bool(payload.get("isEncrypted"))
            meta = {
                k[len("x-meta-") :]: v
                for k, v in headers.items()
                if k.startswith("x-meta-")
            }
            blob = body
            if blob.strip() in (b"", b"{}", b"null"):
                blob = b""
            rec = self.media.create(
                robot_id=robot_id,
                loop_id=str(loop_id),
                path=str(path),
                body=blob,
                media_type=media_type,
                reference=reference,
                encrypted=encrypted,
                meta=meta or None,
            )
            log_line(
                f"Media.Create robot={robot_id!r} loopId={loop_id!r} "
                f"path={rec['path']!r} bytes={len(blob)} type={media_type!r}"
            )
            self._send_json(200, rec)
            return
        # List/Get/Remove all answer with a list of media records.
        if op == "List":
            loop_ids = [str(x) for x in (payload.get("loopIds") or []) if x]
            self._send_json(
                200,
                self.media.list(
                    robot_id=robot_id,
                    loop_ids=loop_ids,
                    after=payload.get("after"),
                    before=payload.get("before"),
                ),
            )
            return
        if op == "Get":
            paths = [str(x) for x in (payload.get("paths") or []) if x]
            self._send_json(200, self.media.get(robot_id=robot_id, paths=paths))
            return
        if op == "Remove":
            paths = [str(x) for x in (payload.get("paths") or []) if x]
            recs = self.media.remove(robot_id=robot_id, paths=paths)
            log_line(f"Media.Remove robot={robot_id!r} removed={len(recs)}")
            self._send_json(200, recs)
            return

        log_line(f"unsupported Media op={op!r}")
        self._send_error_json(
            400, "UnknownOperationException", f"unsupported media op: {op}"
        )

    def _notification_op(self, op: str, payload: dict[str, Any]) -> None:
        robot_id = self._caller_robot_id()
        if op in ("NewRobotToken", "NewToken", "CreateToken"):
            token = hashlib.sha1(
                f"notify-{robot_id or 'anon'}".encode("utf-8")
            ).hexdigest()
            log_line(f"Notification.{op} robot={robot_id!r}")
            self._send_json(200, {"token": token})
            return
        if op in ("GetStatus", "Status"):
            self._send_json(200, {"connected": True})
            return
        if op in ("Subscribe", "Unsubscribe", "Publish"):
            self._send_json(200, {})
            return
        log_line(f"Notification.{op} robot={robot_id!r} (noop)")
        self._send_json(200, {})

    def _backup_op(self, op: str, payload: dict[str, Any]) -> None:
        loop_id = payload.get("loopId")
        if not loop_id:
            self._send_error_json(400, "ValidationException", "loopId required")
            return
        # Adopt the robot's loopId (from STS/KB) instead of rejecting a mismatch
        # against our synthetic sha1 — stock Backup.New requires loop.robot match
        # only, which we enforce by binding loopId to this access key.
        profile = self._require_robot(loop_id=str(loop_id))
        if not profile:
            return
        robot_id = profile["robotId"]
        if op == "New":
            self._send_json(
                200, self.backups.new_upload(robot_id=robot_id, loop_id=str(loop_id))
            )
            return
        if op == "List":
            self._send_json(
                200,
                self.backups.list_for_robot(robot_id=robot_id, loop_id=str(loop_id)),
            )
            return
        self._send_error_json(
            400,
            "UnknownOperationException",
            f"unsupported backup op: {op}",
        )

    def _loop_list(self, _payload: dict[str, Any]) -> None:
        # jibo-system-backup requires exactly one loop owned by this robot.
        profile = self._require_robot()
        if not profile:
            return
        now = int(time.time() * 1000)
        robot_id = profile["robotId"]
        loop_id = profile["loopId"]
        friendly = profile.get("friendlyId") or profile.get("serial") or robot_id[:12]
        log_line(
            f"Loop.ListLoops robot={robot_id!r} loopId={loop_id!r} "
            f"serial={profile.get('serial')!r} friendly={friendly!r}"
        )
        self._send_json(
            200,
            [
                {
                    "id": loop_id,
                    "name": friendly,
                    "owner": robot_id,
                    "robot": robot_id,
                    "robotFriendlyId": friendly,
                    "members": [],
                    "isSuspended": False,
                    "created": profile.get("firstSeen", now),
                    "updated": now,
                }
            ],
        )

    def _loop_get_robot(self, payload: dict[str, Any]) -> None:
        # Loop.GetRobot hands out the robot account key pair (pairing/OOBE uses
        # it, and System Manager writes the result back to credentials.json —
        # dropping our endpoint override). Only answer when the secret is really
        # configured; inventing one would lock the robot out of its own account.
        profile = self._require_robot()
        if not profile:
            return
        robot_id = profile["robotId"]
        secret = (self.config.get("accounts") or {}).get(robot_id)
        if not secret:
            log_line(
                f"Loop.GetRobot refused for robot={robot_id!r}: no secret in "
                "config.accounts (would overwrite /var/jibo/credentials.json)"
            )
            self._send_error_json(
                403, "AccessDenied", "robot credentials are not managed by this server"
            )
            return
        self._send_json(
            200,
            {
                "accessKeyId": robot_id,
                "secretAccessKey": secret,
                "friendlyId": profile.get("friendlyId") or profile.get("serial") or "",
            },
        )

    def _robot_get(self, payload: dict[str, Any]) -> None:
        profile = self._require_robot()
        if not profile:
            return
        req_id = payload.get("id") or profile["robotId"]
        if str(req_id) != str(profile["robotId"]):
            # Only serve this robot's own record when pointed at the local OTA host.
            self._send_error_json(404, "NotFound", "robot not found")
            return
        if payload.get("serialNumber"):
            profile = self.robots.touch(
                profile["robotId"], serial=payload.get("serialNumber")
            )
        now = int(time.time() * 1000)
        self._send_json(
            200,
            {
                "id": profile["robotId"],
                "payload": {
                    "friendlyId": profile.get("friendlyId"),
                    "serial": profile.get("serial"),
                    "loopId": profile.get("loopId"),
                },
                "created": profile.get("firstSeen", now),
                "updated": profile.get("lastSeen", now),
            },
        )

    def _get_update_from(self, payload: dict[str, Any]) -> None:
        from_version = payload.get("fromVersion")
        if not from_version:
            self._send_error_json(400, "ValidationException", "fromVersion required")
            return
        subsystem = payload.get("subsystem") or "main"
        filt = payload.get("filter") or ""
        update = self.catalog.get_from(
            subsystem=subsystem, from_version=from_version, filt=filt
        )
        if not update:
            log_line(
                f"GetUpdateFrom miss subsystem={subsystem!r} "
                f"from={from_version!r} filter={filt!r}"
            )
            # System Manager only treats this exact code as "no update";
            # any other code aborts the entire multi-subsystem check.
            self._send_error_json(404, "UPDATE_NOT_FOUND", "Update not found")
            return
        log_line(
            f"GetUpdateFrom hit subsystem={subsystem!r} "
            f"from={from_version!r} -> {update.get('toVersion')!r}"
        )
        self._send_json(200, update)

    def _list_updates_from(self, payload: dict[str, Any]) -> None:
        from_version = payload.get("fromVersion")
        if not from_version:
            self._send_error_json(400, "ValidationException", "fromVersion required")
            return
        subsystem = payload.get("subsystem") or "main"
        filt = payload.get("filter") or ""
        updates = self.catalog.list_from(
            subsystem=subsystem, from_version=from_version, filt=filt
        )
        self._send_json(200, [public_update(u) for u in updates])

    def _list_updates(self, payload: dict[str, Any]) -> None:
        subsystem = payload.get("subsystem") or "main"
        filt = payload.get("filter") or ""
        updates = [
            public_update(u)
            for u in self.catalog.updates
            if u["subsystem"] == subsystem and filter_matches(u.get("filter", ""), filt)
        ]
        self._send_json(200, updates)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--host", help="override config host")
    ap.add_argument("--port", type=int, help="override config port")
    ap.add_argument(
        "--no-auth",
        action="store_true",
        help="accept unsigned requests (local debugging only)",
    )
    args = ap.parse_args()

    config = load_json(args.config)
    if args.host:
        config["host"] = args.host
    if args.port:
        config["port"] = args.port
    if args.no_auth:
        config["require_auth"] = False

    catalog = Catalog(config)
    robots = RobotRegistry()
    backups = BackupStore(config, robots)
    keys = KeyStore()
    media = MediaStore(config)
    Handler.catalog = catalog
    Handler.config = config
    Handler.backups = backups
    Handler.robots = robots
    Handler.keys = keys
    Handler.media = media
    Handler.store = StoreMirror(ROOT / "updates" / "store-mirror.json")
    # On in the shipped config.json; tests with their own config stay off the network.
    if config.get("store_mirror"):
        Handler.store.start(log_line)

    host = config.get("host", "0.0.0.0")
    port = int(config.get("port", 8042))
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"listening on http://{host}:{port}", flush=True)
    print(f"public package URLs use {config['public_base_url']}", flush=True)
    print(f"auth {'ON' if config.get('require_auth', False) else 'OFF'}", flush=True)
    print("robot credentials endpoint should be:", config["public_base_url"], flush=True)
    print(f"backup metadata under {BACKUPS_DIR}/ (payloads discarded)", flush=True)
    print(f"robot profiles under {ROBOTS_DIR}/", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
