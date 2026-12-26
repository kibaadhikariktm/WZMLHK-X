"""Durable recovery primitives; independent of Telegram and MongoDB drivers."""
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from .planner import part_count, safe_path


class ReviewRequired(RuntimeError):
    """A delivery may already have happened. A human must reconcile it."""

    def __init__(self, key, reason="Telegram delivery is unconfirmed"):
        self.key = key
        super().__init__(f"{reason}: {key}")


class LeaseLost(RuntimeError):
    pass


class SpaceUnavailable(RuntimeError):
    pass


class MetadataUnavailable(RuntimeError):
    pass


def split_layout(size, limit, equal=False):
    if size <= 0 or limit <= 0:
        raise ValueError("Invalid upload size or split limit")
    count = part_count(size, limit)
    split = (size + count - 1) // count if equal and count > 1 else limit
    return split, part_count(size, split)


def digest_file(path):
    digest = sha256()
    with open(path, "rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def fingerprint(path, size):
    if path.is_symlink() or not path.is_file():
        return None
    stat = path.stat()
    if stat.st_size != size:
        return None
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def local_checkpoint(root, batch_dir, batch):
    marker = root / ".verified-volume"
    if marker.is_symlink():
        raise ValueError("Invalid Auto Cycle volume marker")
    if not marker.exists():
        marker.write_text(uuid4().hex, encoding="ascii")
    token = marker.read_text(encoding="ascii").strip()
    if len(token) != 32:
        raise ValueError("Invalid Auto Cycle volume marker")
    verified = {}
    for entry in batch:
        value = fingerprint(safe_path(batch_dir, entry["name"]), entry["size"])
        if value is None:
            raise RuntimeError("Verified batch file disappeared before checkpoint")
        verified[str(entry["index"])] = value
    return {"volume": token, "files": verified}


def locally_verified(root, batch_dir, batch, checkpoint):
    if not checkpoint or not batch:
        return False
    marker = root / ".verified-volume"
    try:
        if marker.is_symlink() or not marker.is_file():
            return False
        if marker.read_text(encoding="ascii").strip() != checkpoint.get("volume"):
            return False
        for entry in batch:
            expected = checkpoint.get("files", {}).get(str(entry["index"]))
            if not expected or fingerprint(safe_path(batch_dir, entry["name"]), entry["size"]) != expected:
                return False
        return True
    except (OSError, ValueError):
        return False
