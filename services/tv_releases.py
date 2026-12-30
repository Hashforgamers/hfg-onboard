"""PS TV app releases (super admin console: Platform > TV app releases).

The Hash PS TV app runs on the Android TV next to each PS5 / PS4 / Xbox station.
The team publishes a new build here instead of setting server variables:

* **Save a draft**: version, APK download link, release notes, "required" and
  "auto update". The server downloads the file once, checks it is really an
  Android app (an APK with AndroidManifest.xml) and fills in its SHA-256 and size.
  The app can also be on Google Play: paste its Play Store link instead. Google
  Play then installs and updates it, so there is no file or checksum to check and
  TVs are never sent the update themselves. Keep adding each version that goes
  live there, so the console can show which TVs are behind.
* **Publish**: the file is downloaded again and must still match that checksum;
  then this version becomes the current one. hash-dashboard's "Get the TV app"
  and the TVs' own updates (UPDATE_APP, sent by hfg-dashboard-service) use it.
* **Roll back**: publish an older version again. New TVs get it and TVs stop being
  offered the newer one. Android never installs an older build over a newer one,
  so TVs that already updated keep it until a fixed build with a higher version
  is published (the console says so).
* **Withdraw**: pull a bad version. If it was current, the previous published
  version becomes current again.

Storage: ``console_tv_releases`` (sql/20261215_console_tv_releases.sql). The
dashboard service reads it from the same database.
"""
from __future__ import annotations

import hashlib
import re
import tempfile
import zipfile
from urllib.parse import parse_qs, urlsplit

import requests
from sqlalchemy import text

from db.extensions import db

MAX_APK_BYTES = 300 * 1024 * 1024
FETCH_TIMEOUT = 30
VERSION_RE = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,4}(?:[-+][A-Za-z0-9.]{1,20})?$")
OFFLINE_AFTER_SECONDS = 45


class ReleaseError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def version_key(value):
    """1.10.0 > 1.9.3; a suffix like -beta sorts before the plain version."""
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)(.*)$", str(value or ""))
    if not match:
        return (0, 0, 0, 0)
    major, minor, patch, rest = match.groups()
    return (int(major), int(minor), int(patch), 0 if rest else 1)


def play_store_url(url: str):
    """The app's plain Play Store page for any link to it, or None when it is not a Play link."""
    parts = urlsplit(url)
    if parts.netloc.lower() != "play.google.com":
        return None
    package = (parse_qs(parts.query).get("id") or [""])[0]
    if parts.path.rstrip("/") != "/store/apps/details" or not re.fullmatch(r"[A-Za-z]\w*(?:\.[A-Za-z]\w*)+", package, re.A):
        raise ReleaseError("Paste the app's Google Play page link (https://play.google.com/store/apps/details?id=...).")
    return f"https://play.google.com/store/apps/details?id={package}"


def _inspector(url, inspect):
    """How to check this link: a Play Store page has no file to download."""
    return (lambda _url: {"sha256": None, "size_bytes": None}) if play_store_url(url) else (inspect or inspect_apk)


def validate(data) -> dict:
    if not isinstance(data, dict):
        raise ReleaseError("Send the release as a JSON object.")
    version = str(data.get("version") or "").strip()
    if not VERSION_RE.match(version):
        raise ReleaseError("Enter the version like 1.2.0 (the same versionName as the APK).")
    url = str(data.get("download_url") or "").strip()
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc or parts.username or parts.password or parts.fragment:
        raise ReleaseError("The APK link must be a direct https download link.")
    url = play_store_url(url) or url
    if parts.netloc in ("drive.google.com", "docs.google.com"):
        raise ReleaseError("Google Drive links can't be installed by a TV. Use a GitHub Release asset or another direct download link.")
    if parts.netloc == "github.com" and not re.fullmatch(r"/[^/]+/[^/]+/releases/download/[^/]+/[^/]+\.apk", parts.path, re.I):
        raise ReleaseError("For GitHub, use the .apk file attached to a Release (…/releases/download/<tag>/<file>.apk).")
    notes = str(data.get("notes") or "").strip()
    if len(notes) > 5000:
        raise ReleaseError("Release notes must be under 5,000 characters.")
    flags = {}
    for name, default in (("required", False), ("auto_update", True)):
        value = data.get(name, default)
        if type(value) is not bool:
            raise ReleaseError(f"{name} must be true or false.")
        flags[name] = value
    return {"version": version, "download_url": url, "notes": notes, **flags}


def inspect_apk(url: str, get=requests.get) -> dict:
    """Download the file once: it must be an APK; returns its SHA-256 and size."""
    digest = hashlib.sha256()
    size = 0
    try:
        with get(url, stream=True, timeout=FETCH_TIMEOUT, allow_redirects=True) as response:
            if response.status_code != 200:
                raise ReleaseError(f"The APK link answered {response.status_code}. Check it opens without signing in.")
            if "text/html" in (response.headers.get("Content-Type") or "").lower():
                raise ReleaseError("The link opens a web page, not the APK file. Use the direct download link.")
            with tempfile.TemporaryFile() as handle:
                for chunk in response.iter_content(chunk_size=1024 * 256):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > MAX_APK_BYTES:
                        raise ReleaseError("The APK is larger than 300 MB.")
                    digest.update(chunk)
                    handle.write(chunk)
                handle.seek(0)
                try:
                    with zipfile.ZipFile(handle) as archive:
                        if "AndroidManifest.xml" not in archive.namelist():
                            raise ReleaseError("This file is not an Android app (no AndroidManifest.xml inside).")
                except zipfile.BadZipFile:
                    raise ReleaseError("This file is not an Android app (APK).")
    except ReleaseError:
        raise
    except requests.RequestException:
        raise ReleaseError("Could not download the APK. Check the link and try again.", 502)
    if size == 0:
        raise ReleaseError("The APK link returned an empty file.")
    return {"sha256": digest.hexdigest(), "size_bytes": size}


def _row(release_id):
    row = db.session.execute(text("SELECT * FROM console_tv_releases WHERE id=:id"), {"id": release_id}).mappings().first()
    if not row:
        raise ReleaseError("Release not found.", 404)
    return dict(row)


def _public(row) -> dict:
    out = {k: row.get(k) for k in ("id", "version", "download_url", "sha256", "size_bytes", "notes", "status", "is_current",
                                   "required", "auto_update", "created_by", "published_by", "withdrawn_by")}
    for k in ("checked_at", "created_at", "published_at", "withdrawn_at"):
        out[k] = row[k].isoformat() if row.get(k) else None
    out["store"] = "google_play" if play_store_url(row["download_url"]) else None
    return out


def min_version(rows) -> str | None:
    """Oldest version a TV may run: the newest *required* published release that is not newer than the current one."""
    current = next((r for r in rows if r["is_current"]), None)
    if not current:
        return None
    eligible = [r for r in rows if r["status"] == "published" and r["required"]
                and version_key(r["version"]) <= version_key(current["version"])]
    return max(eligible, key=lambda r: version_key(r["version"]))["version"] if eligible else None


def fleet() -> dict:
    """Which app versions paired TVs run right now (same database as hfg-dashboard-service)."""
    try:
        with db.session.begin_nested():
            if not db.session.execute(text("SELECT to_regclass('device_commands')")).scalar():
                return {"available": False, "versions": [], "total": 0}
            rows = db.session.execute(text(f"""
                SELECT COALESCE(NULLIF(last_heartbeat->>'appVersion', ''), NULLIF(device_metadata->>'appVersion', ''), 'unknown') AS version,
                       count(*) AS tvs,
                       count(*) FILTER (WHERE last_heartbeat_at > now() - interval '{OFFLINE_AFTER_SECONDS} seconds') AS online
                FROM console_link_sessions WHERE status='active' AND device_type='CONSOLE_TV' GROUP BY 1""")).mappings().all()
    except Exception:
        return {"available": False, "versions": [], "total": 0}
    versions = sorted(({"version": r["version"], "tvs": int(r["tvs"]), "online": int(r["online"])} for r in rows),
                      key=lambda v: version_key(v["version"]), reverse=True)
    return {"available": True, "versions": versions, "total": sum(v["tvs"] for v in versions)}


def overview() -> dict:
    rows = [dict(r) for r in db.session.execute(text("SELECT * FROM console_tv_releases ORDER BY id DESC")).mappings().all()]
    rows.sort(key=lambda r: version_key(r["version"]), reverse=True)
    current = next((r for r in rows if r["is_current"]), None)
    return {"releases": [_public(r) for r in rows], "current": _public(current) if current else None,
            "min_version": min_version(rows), "fleet": fleet()}


def save_draft(data, by: str, inspect=None) -> dict:
    values = validate(data)
    inspect = _inspector(values["download_url"], inspect)
    existing = db.session.execute(text("SELECT * FROM console_tv_releases WHERE version=:v FOR UPDATE"),
                                  {"v": values["version"]}).mappings().first()
    if existing and existing["status"] != "draft":
        if existing["download_url"] != values["download_url"]:
            raise ReleaseError("This version is already published. Its file can't change; save a new version.", 409)
        # Notes and flags of a published version can still be corrected.
        db.session.execute(text("""UPDATE console_tv_releases SET notes=:notes, required=:required, auto_update=:auto_update
            WHERE id=:id"""), {**values, "id": existing["id"]})
        return _public(_row(existing["id"]))
    checked = inspect(values["download_url"])
    params = {**values, **checked, "by": by}
    if existing:
        db.session.execute(text("""UPDATE console_tv_releases SET download_url=:download_url, notes=:notes, required=:required,
            auto_update=:auto_update, sha256=:sha256, size_bytes=:size_bytes, checked_at=now() WHERE id=:id"""),
            {**params, "id": existing["id"]})
        return _public(_row(existing["id"]))
    release_id = db.session.execute(text("""INSERT INTO console_tv_releases
        (version, download_url, notes, required, auto_update, sha256, size_bytes, checked_at, created_by)
        VALUES (:version, :download_url, :notes, :required, :auto_update, :sha256, :size_bytes, now(), :by) RETURNING id"""),
        params).scalar()
    return _public(_row(release_id))


def recheck(release_id, inspect=None) -> dict:
    row = _row(release_id)
    inspect = _inspector(row["download_url"], inspect)
    checked = inspect(row["download_url"])
    if row["status"] != "draft" and row["sha256"] and checked["sha256"] != row["sha256"]:
        raise ReleaseError("The file at this link has changed since it was published. Publish it as a new version.", 409)
    db.session.execute(text("UPDATE console_tv_releases SET sha256=:sha256, size_bytes=:size_bytes, checked_at=now() WHERE id=:id"),
                       {**checked, "id": release_id})
    return _public(_row(release_id))


def publish(release_id, by: str, inspect=None) -> dict:
    """Make this version current (also how a roll back is done)."""
    db.session.execute(text("LOCK TABLE console_tv_releases IN SHARE ROW EXCLUSIVE MODE"))
    row = _row(release_id)
    if row["is_current"]:
        raise ReleaseError("This version is already the current one.", 409)
    inspect = _inspector(row["download_url"], inspect)
    if not row["sha256"] and not play_store_url(row["download_url"]):
        raise ReleaseError("Check the APK link first.", 409)
    checked = inspect(row["download_url"])
    if checked["sha256"] != row["sha256"]:
        raise ReleaseError("The file at this link changed after it was checked. Check it again before publishing.", 409)
    previous = db.session.execute(text("SELECT version FROM console_tv_releases WHERE is_current")).scalar()
    db.session.execute(text("UPDATE console_tv_releases SET is_current=false WHERE is_current"))
    db.session.execute(text("""UPDATE console_tv_releases SET is_current=true, status='published', checked_at=now(),
        published_by=COALESCE(published_by, :by), published_at=COALESCE(published_at, now()), withdrawn_at=NULL, withdrawn_by=NULL
        WHERE id=:id"""), {"id": release_id, "by": by})
    rollback = bool(previous and version_key(row["version"]) < version_key(previous))
    return {"release": _public(_row(release_id)), "previous": previous, "rollback": rollback}


def withdraw(release_id, by: str) -> dict:
    db.session.execute(text("LOCK TABLE console_tv_releases IN SHARE ROW EXCLUSIVE MODE"))
    row = _row(release_id)
    if row["status"] == "withdrawn":
        raise ReleaseError("This version is already withdrawn.", 409)
    db.session.execute(text("""UPDATE console_tv_releases SET status='withdrawn', is_current=false, withdrawn_by=:by,
        withdrawn_at=now() WHERE id=:id"""), {"id": release_id, "by": by})
    replacement = None
    if row["is_current"]:
        candidates = [dict(r) for r in db.session.execute(text(
            "SELECT * FROM console_tv_releases WHERE status='published' AND id<>:id"), {"id": release_id}).mappings().all()]
        if candidates:
            best = max(candidates, key=lambda r: version_key(r["version"]))
            db.session.execute(text("UPDATE console_tv_releases SET is_current=true WHERE id=:id"), {"id": best["id"]})
            replacement = best["version"]
    return {"release": _public(_row(release_id)), "current": replacement}
