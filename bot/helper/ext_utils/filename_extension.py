"""Preserve file extensions for explicit -n renames, never for directories."""
from pathlib import Path
from re import search, fullmatch

# Conservative MIME fallback. Never invent an extension for application/octet-
# stream, HTML landing pages, generic text, or an unrecognized media type.
_MIME_EXTENSIONS = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
    "image/gif": ".gif", "image/bmp": ".bmp", "image/tiff": ".tiff",
    "image/avif": ".avif", "image/heic": ".heic", "image/heif": ".heif",
    "image/svg+xml": ".svg", "image/x-icon": ".ico",
    "video/mp4": ".mp4", "video/x-matroska": ".mkv", "video/webm": ".webm",
    "video/quicktime": ".mov", "video/x-msvideo": ".avi", "video/mpeg": ".mpeg",
    "video/mp2t": ".ts", "video/x-flv": ".flv", "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a", "audio/aac": ".aac", "audio/x-m4a": ".m4a",
    "audio/flac": ".flac", "audio/x-flac": ".flac", "audio/wav": ".wav",
    "audio/x-wav": ".wav", "audio/ogg": ".ogg", "application/ogg": ".ogg",
    "audio/opus": ".opus", "audio/webm": ".webm", "audio/x-matroska": ".mka",
    "application/pdf": ".pdf", "application/zip": ".zip",
    "application/x-zip-compressed": ".zip", "application/x-7z-compressed": ".7z",
    "application/vnd.rar": ".rar", "application/x-rar-compressed": ".rar",
    "application/x-rar": ".rar", "application/x-tar": ".tar",
    "application/gzip": ".gz", "application/x-gzip": ".gz",
    "application/x-bzip2": ".bz2", "application/x-xz": ".xz",
    "application/zstd": ".zst", "application/x-iso9660-image": ".iso",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.android.package-archive": ".apk", "application/x-msdownload": ".exe",
    "application/epub+zip": ".epub",
}
_COMPOUND = r"(?i)(?:\.tar\.(?:gz|bz2|xz|zst|lzma)|\.part\d+\.rar|\.(?:zip|7z)\.\d+)$"


def missing_extension(name):
    return bool(name and not Path(str(name)).suffix)


def source_extension(filename):
    if not filename:
        return ""
    # The server-supplied filename is only used as an extension, never a path.
    basename = str(filename).replace("\\", "/").rsplit("/", 1)[-1]
    match = search(_COMPOUND, basename)
    extension = match.group(0) if match else Path(basename).suffix
    if match or fullmatch(r"\.[A-Za-z0-9][A-Za-z0-9_+\-]{0,15}", extension):
        return extension
    return ""


def mime_extension(mime_type):
    return _MIME_EXTENSIONS.get(str(mime_type or "").split(";", 1)[0].strip().lower(), "")


def preserve_extension(name, filename=None, mime_type=None):
    if not missing_extension(name):
        return name
    extension = source_extension(filename) or mime_extension(mime_type)
    return f"{name}{extension}" if extension else name


def restore_download_extension(path, detect_mime):
    """Fallback for an already downloaded regular file with an unknown name.

    Caller must only use this for an explicit rename of a completed non-torrent
    file. Use a sibling hardlink + unlink so an existing file is never replaced.
    Unknown formats and non-regular files are left untouched.
    """
    source = Path(path)
    if not missing_extension(source.name) or source.is_symlink() or not source.is_file():
        return str(source)
    name = preserve_extension(source.name, mime_type=detect_mime(str(source)))
    if name == source.name:
        return str(source)
    dest = source.with_name(name)
    # link() fails atomically if the destination exists. Both paths are on the
    # same filesystem. No file data is copied or held in memory.
    try:
        dest.hardlink_to(source)
    except FileExistsError:
        return str(source)
    try:
        source.unlink()
    except OSError:
        dest.unlink()
        raise
    return str(dest)
