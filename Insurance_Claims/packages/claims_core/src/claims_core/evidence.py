"""Store photo bytes independently of the database used for claim records."""

import re
from pathlib import Path

from .config import evidence_bucket, evidence_prefix, local_data_dir

_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/heic": ".heic",
}
# Only these types are ever stored or served. SVG and other active formats are excluded
# because browsers execute scripts embedded in them when they are opened directly.
# New uploads are always written with the canonical extension; the aliases only cover
# references created by older code or imported from other systems.
_MEDIA_TYPES = {ext: mime for mime, ext in _EXTENSIONS.items()} | {
    ".jpeg": "image/jpeg",
    ".jpe": "image/jpeg",
}
_HEIC_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"}


def _normalize_mime(mime_type: str) -> str:
    return (mime_type or "").split(";", 1)[0].strip().lower()


def _matches_signature(mime_type: str, data: bytes) -> bool:
    """Check the file's leading bytes; the client-declared MIME type is not trusted."""
    if mime_type == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if mime_type == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if mime_type == "image/webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if mime_type == "image/heic":
        return data[4:8] == b"ftyp" and data[8:12] in _HEIC_BRANDS
    return False


def validate_image(data: bytes, mime_type: str) -> str:
    """Return the normalized MIME type, or raise ValueError for unsupported or forged images."""
    mime_type = _normalize_mime(mime_type)
    if mime_type not in _EXTENSIONS:
        raise ValueError("Evidence must be a JPEG, PNG, WebP, or HEIC image")
    if not _matches_signature(mime_type, data):
        raise ValueError("Image content does not match its declared type")
    return mime_type


def media_type_for(ref: str) -> str:
    """Return the safe response type for a stored photo reference."""
    return _MEDIA_TYPES.get(Path(ref).suffix.lower(), "application/octet-stream")


def save_customer_photo(session_id: str, index: int | str, data: bytes, mime_type: str) -> str:
    """Return a gs:// URI or local absolute path for the stored image."""
    if not re.fullmatch(r"[\w-]+", session_id) or not re.fullmatch(r"[\w-]+", str(index)):
        raise ValueError("Invalid evidence session or image ID")
    mime_type = validate_image(data, mime_type)
    ext = _EXTENSIONS[mime_type]
    relative = f"photos/{session_id}/{index}{ext}"
    bucket = evidence_bucket()
    if bucket:
        from google.cloud import storage

        name = "/".join(part for part in (evidence_prefix(), relative) if part)
        storage.Client().bucket(bucket).blob(name).upload_from_string(data, content_type=mime_type)
        return f"gs://{bucket}/{name}"
    path = local_data_dir() / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return str(path)


def load_photo(ref: str) -> bytes:
    """Read stored evidence from the configured bucket or local photo directory."""
    if ref.startswith("gs://"):
        from google.cloud import storage

        bucket, separator, name = ref[5:].partition("/")
        prefix = "/".join(part for part in (evidence_prefix(), "photos/") if part)
        if not separator or bucket != evidence_bucket() or not name.startswith(prefix):
            raise ValueError("Photo reference is outside the configured evidence bucket/prefix")
        return storage.Client().bucket(bucket).blob(name).download_as_bytes()
    path = Path(ref).resolve()
    if not path.is_relative_to((local_data_dir() / "photos").resolve()):
        raise ValueError("Photo reference is outside the local evidence directory")
    return path.read_bytes()
