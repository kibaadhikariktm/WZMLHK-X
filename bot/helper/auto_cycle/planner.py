"""Pure planning helpers; no Telegram, MongoDB or torrent client imports."""
from pathlib import Path, PurePosixPath
import re

GIB = 1024 ** 3
MAX_FILES = 10000
MAX_METADATA = 8 * 1024 ** 2
MAX_BATCH_FILES = 64
IO_BUFFER = 1024 ** 2
DEFAULT_BATCH = 50 * GIB
MIN_RESERVE = 2 * GIB


def parse_batch(value):
    if value == "1f":
        return None, 1
    if value is True or value == "":
        return DEFAULT_BATCH, MAX_BATCH_FILES
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,3}", value):
        raise ValueError("Use -ac, -ac 50 (GiB), or -ac 1f.")
    return int(value) * GIB, MAX_BATCH_FILES


def safe_path(root, name):
    if not isinstance(name, str) or not name or "\\" in name or "\x00" in name:
        raise ValueError("Unsafe torrent path")
    rel = PurePosixPath(name)
    if rel.is_absolute() or any(part in ("", ".", "..") for part in name.split("/")):
        raise ValueError("Unsafe torrent path")
    root = Path(root).resolve()
    candidate = root.joinpath(*rel.parts)
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("Torrent path contains a symlink")
    if not candidate.resolve().is_relative_to(root):
        raise ValueError("Unsafe torrent path")
    return candidate


def normalize_files(rows, root):
    if not rows or len(rows) > MAX_FILES:
        raise ValueError(f"Auto Cycle supports 1–{MAX_FILES} torrent files.")
    files = []
    ids, names = set(), set()
    for row in rows:
        index, name, size = int(row["index"]), row["name"], int(row["size"])
        if index < 0 or size < 0 or index in ids or name in names or len(name.encode()) > 1024:
            raise ValueError("Invalid or duplicate torrent file entry.")
        safe_path(root, name)
        ids.add(index)
        names.add(name)
        files.append({"index": index, "name": name, "size": size})
    return sorted(files, key=lambda f: f["index"])


def reserve_bytes(config_gib):
    return max(MIN_RESERVE, int(float(config_gib or 0) * GIB))


def split_space(size, split_size, media_split=False):
    if not split_size or size <= split_size:
        return 0
    # The regular FFmpeg splitter creates all segments before delivery.
    return size + split_size if media_split else split_size


def parse_conversion(value):
    if not value:
        return None
    items = value.lower().split()
    if not items or (len(items) != 1 and (len(items) < 3 or items[1] not in ("+", "-"))):
        raise ValueError("Use -cv mp4, -cv mp4 + mkv avi, or -cv mp4 - webm.")
    formats = [item.removeprefix(".") for item in [items[0], *items[2:]]]
    if any(not re.fullmatch("[a-z0-9]{1,16}", fmt) for fmt in formats):
        raise ValueError("Invalid -cv file extension.")
    if formats[0] not in {"mp4","mkv","webm","mov","avi","flv","ts","m2ts","mpeg","mpg","wmv","asf","3gp","ogv","m4v","vob","mts","mxf"}:
        raise ValueError("Choose a single-file video format, e.g. mp4 or mkv.")
    return dict(target=formats[0], mode=items[1] if len(items)>1 else "", filters=formats[1:])


def conversion_target(name, rule):
    if not rule:
        return None
    ext = PurePosixPath(name).suffix.lower().lstrip(".")
    if ext == rule["target"]:
        return None
    if rule["mode"] and (ext in rule["filters"]) != (rule["mode"] == "+"):
        return None
    return rule["target"]


def work_space(entry, split_size, media_split, rule):
    size = entry["size"]
    if not conversion_target(entry["name"], rule):
        return split_space(size, split_size, media_split)
    # Stream copy is typically close to source size. Recheck actual output before splitting.
    estimate = size + max(16 * 1024**2, size // 10)
    return estimate + split_space(estimate, split_size, media_split)


def plan_batch(files, done, free, reserve, cap, max_files, piece_size, split_size=0, media_split=False, rule=None):
    """Budget payload + boundary pieces + temporary split storage."""
    available = max(0, free - reserve)
    chosen, payload, overhead, scratch = [], 0, 0, 0
    for f in files:
        if f["index"] in done:
            continue
        size = f["size"]
        extra = 2 * piece_size
        part_space = work_space(f, split_size, media_split, rule)
        new_scratch = max(scratch, part_space)
        # A single file larger than the requested batch cap is allowed if it fits disk.
        if chosen and cap is not None and payload + size > cap:
            continue
        if payload + size + overhead + extra + new_scratch > available:
            continue
        chosen.append(f)
        payload += size
        overhead += extra
        scratch = new_scratch
        if len(chosen) >= max_files:
            break
    return chosen


def part_count(size, split_size):
    return max(1, (size + split_size - 1) // split_size) if split_size else 1


def write_part(source, output, offset, size):
    """Copy bounded blocks; never read the whole source or whole part into RAM."""
    with open(source, "rb") as src, open(output, "wb") as dst:
        src.seek(offset)
        remaining = size
        while remaining:
            block = src.read(min(IO_BUFFER, remaining))
            if not block:
                raise OSError("Source ended before the expected part size.")
            dst.write(block)
            remaining -= len(block)
