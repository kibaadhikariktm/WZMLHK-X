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


def plan_batch(files, done, free, reserve, cap, max_files, piece_size, split_size=0):
    """Budget payload + boundary pieces + at most one temporary upload part."""
    available = max(0, free - reserve)
    chosen, payload, overhead, scratch = [], 0, 0, 0
    for f in files:
        if f["index"] in done:
            continue
        size = f["size"]
        extra = 2 * piece_size
        part_space = split_size if split_size and size > split_size else 0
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
