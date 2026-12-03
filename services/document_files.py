"""Cafe document files: upload checks and a safe way to show stored files.

Owners upload four onboarding documents. They used to be shown straight from the
stored Cloudinary link, which breaks in several ways: Cloudinary blocks PDF
delivery on accounts without "Allow delivery of PDF and ZIP files", Word files
were stored without an extension, and old rows can hold Google Drive links. Every
screen now asks the backend for the file instead; the backend downloads it with
a signed Cloudinary API link and returns it with the right type.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import parse_qs, quote, unquote, urlsplit

import requests

MAX_DOCUMENT_BYTES = 8 * 1024 * 1024
DOCUMENT_EXTENSIONS = {"pdf", "jpg", "jpeg", "png", "webp", "doc", "docx"}
MIME_BY_EXT = {
    "pdf": "application/pdf",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "gif": "image/gif",
    "heic": "image/heic",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
RAW_EXTENSIONS = {"doc", "docx"}
FETCH_TIMEOUT = 25


class DocumentFileError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def file_extension(filename: str | None) -> str:
    name = (filename or "").strip().lower()
    return name.rsplit(".", 1)[1] if "." in name else ""


def _sniff(head: bytes) -> Optional[str]:
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head.startswith(b"PK\x03\x04"):
        return "docx"
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "doc"
    return None


def validate_document_file(file_obj) -> str:
    """Check one uploaded document and return its extension (pdf, jpg, ...)."""
    if not file_obj or not getattr(file_obj, "filename", ""):
        raise DocumentFileError("Choose a file to upload.")
    ext = file_extension(file_obj.filename)
    if ext not in DOCUMENT_EXTENSIONS:
        raise DocumentFileError("Upload a PDF, JPG, PNG, WEBP, DOC or DOCX file.")
    stream = file_obj.stream
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(0)
    if size == 0:
        raise DocumentFileError("The file is empty. Choose the document again.")
    if size > MAX_DOCUMENT_BYTES:
        raise DocumentFileError("The file is larger than 8 MB. Upload a smaller copy or a photo of it.", 413)
    head = stream.read(16)
    stream.seek(0)
    sniffed = _sniff(head)
    same_family = {"jpg": {"jpg", "jpeg"}, "jpeg": {"jpg", "jpeg"}}
    if sniffed is None or (sniffed != ext and ext not in same_family.get(sniffed, set())):
        raise DocumentFileError("The file does not look like a real %s. Export it again and retry." % ext.upper())
    return "jpg" if ext == "jpeg" else ext


def cloudinary_upload_options(ext: str, document_type: str, folder: str, unique: str) -> dict:
    """Upload options per file type. Word files go up as raw files with their extension."""
    base = f"{document_type}_{unique}"
    if ext in RAW_EXTENSIONS:
        return {"folder": folder, "public_id": f"{base}.{ext}", "resource_type": "raw", "overwrite": False}
    # Images and PDFs stay "image" resources so Cloudinary can make thumbnails. No
    # quality transformation: KYC documents must be kept exactly as uploaded.
    return {"folder": folder, "public_id": base, "resource_type": "image", "overwrite": False}


@dataclass
class StoredFile:
    provider: str  # cloudinary | drive | url
    url: str
    cloud_name: str = ""
    resource_type: str = "image"
    delivery_type: str = "upload"
    public_id: str = ""
    ext: str = ""
    drive_id: str = ""


_CLOUDINARY_RE = re.compile(
    r"^/(?P<cloud>[^/]+)/(?P<rtype>image|raw|video)/(?P<dtype>upload|private|authenticated)/(?P<rest>.+)$"
)


def parse_stored_url(url: str, public_id: Optional[str] = None) -> StoredFile:
    url = (url or "").strip()
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if host.endswith("res.cloudinary.com"):
        match = _CLOUDINARY_RE.match(parts.path)
        if match:
            segments = [unquote(s) for s in match.group("rest").split("/") if s]
            # Stored links are plain secure_urls: an optional version, then the public id.
            if segments and re.match(r"^v\d+$", segments[0]) and len(segments) > 1:
                segments.pop(0)
            path_id = "/".join(segments)
            rtype = match.group("rtype")
            ext = file_extension(path_id.rsplit("/", 1)[-1])
            if rtype == "raw":
                pid = path_id  # raw public ids keep their extension
            else:
                pid = path_id[: -(len(ext) + 1)] if ext else path_id
            return StoredFile("cloudinary", url, match.group("cloud"), rtype, match.group("dtype"),
                              public_id or pid, ext)
    if host in {"drive.google.com", "docs.google.com"}:
        found = re.search(r"/d/([A-Za-z0-9_-]{10,})", parts.path)
        file_id = found.group(1) if found else (parse_qs(parts.query).get("id") or [""])[0]
        return StoredFile("drive", url, drive_id=file_id)
    return StoredFile("url", url, ext=file_extension(parts.path))


def _cloudinary_download_url(stored: StoredFile) -> Optional[str]:
    try:
        import cloudinary
        import cloudinary.utils
    except Exception:
        return None
    config = cloudinary.config()
    if not (config.api_key and config.api_secret):
        name = os.getenv("CLOUDINARY_CLOUD_NAME")
        key = os.getenv("CLOUDINARY_API_KEY")
        secret = os.getenv("CLOUDINARY_API_SECRET")
        if not (name and key and secret):
            return None
        cloudinary.config(cloud_name=name, api_key=key, api_secret=secret, secure=True)
    fmt = "" if stored.resource_type == "raw" else (stored.ext or "")
    return cloudinary.utils.private_download_url(
        stored.public_id, fmt,
        resource_type=stored.resource_type, type=stored.delivery_type,
        expires_at=int(time.time()) + 300, attachment=False,
    )


def _get(url: str) -> Optional[requests.Response]:
    try:
        response = requests.get(url, timeout=FETCH_TIMEOUT, allow_redirects=True)
    except requests.RequestException:
        return None
    if response.status_code != 200 or not response.content:
        return None
    if len(response.content) > 4 * MAX_DOCUMENT_BYTES:
        return None
    return response


def _mime_for(ext: str, content: bytes, header_type: str) -> tuple[str, str]:
    sniffed = _sniff(content[:16])
    ext = sniffed or ext
    if ext in MIME_BY_EXT:
        return MIME_BY_EXT[ext], ext
    header_type = (header_type or "").split(";")[0].strip().lower()
    if header_type in MIME_BY_EXT.values():
        for key, value in MIME_BY_EXT.items():
            if value == header_type:
                return value, key
    return "application/octet-stream", ext or "bin"


def fetch_document(document) -> tuple[bytes, str, str]:
    """Return (content, mime type, filename) for a Document row."""
    url = getattr(document, "document_url", None) or ""
    if not url:
        raise DocumentFileError("No file has been uploaded for this document.", 404)
    stored = parse_stored_url(url, getattr(document, "public_id", None))
    attempts: list[str] = []
    if stored.provider == "cloudinary":
        signed = _cloudinary_download_url(stored)
        if signed:
            attempts.append(signed)
        attempts.append(stored.url)
    elif stored.provider == "drive" and stored.drive_id:
        attempts.append(f"https://drive.google.com/uc?export=download&id={quote(stored.drive_id)}")
    elif stored.url.startswith("https://"):
        attempts.append(stored.url)
    for attempt in attempts:
        response = _get(attempt)
        if response is None:
            continue
        mime, ext = _mime_for(stored.ext, response.content, response.headers.get("Content-Type", ""))
        if mime == "text/html" or response.content[:15].lower().startswith(b"<!doctype html"):
            continue
        name = (getattr(document, "document_type", None) or "document").strip().lower()
        return response.content, mime, f"{name}_{getattr(document, 'id', '')}.{ext}"
    raise DocumentFileError("The stored file could not be opened. Ask the cafe to upload it again.", 502)


def preview_kind(document) -> str:
    """pdf | image | file, from the stored link, for screens that pick a viewer."""
    url = getattr(document, "document_url", None) or ""
    if not url:
        return "none"
    stored = parse_stored_url(url)
    if stored.ext == "pdf":
        return "pdf"
    if stored.ext in {"jpg", "jpeg", "png", "webp", "gif"}:
        return "image"
    if stored.provider == "cloudinary" and stored.resource_type == "image" and not stored.ext:
        return "image"
    return "file"


def file_response(document, download: bool = False):
    from flask import Response

    content, mime, filename = fetch_document(document)
    inline_ok = mime == "application/pdf" or mime.startswith("image/")
    disposition = "attachment" if download or not inline_ok else "inline"
    response = Response(content, mimetype=mime)
    response.headers["Content-Disposition"] = f'{disposition}; filename="{filename}"'
    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Length"] = str(len(content))
    return response
