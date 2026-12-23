"""Task-local source file ranges. No engine imports or background state."""
from itertools import islice
from re import fullmatch

USAGE = "Use -fl 10 (first ten), -fl 10:20 (files 11–20), or -fl 20: (from file 21)."
NO_RANGE_FILES = "No eligible files in the requested -fl range."


def parse_file_limit(value):
    if not isinstance(value, str) or not fullmatch(r"(?:[0-9]{1,9}:[0-9]{0,9}|:[0-9]{1,9}|[0-9]{1,9})", value):
        raise ValueError(USAGE)
    if ":" in value:
        a, b = value.split(":")
        start, stop = int(a or 0), int(b) if b else None
    else:
        start, stop = 0, int(value)
    if stop is not None and stop <= start:
        raise ValueError(USAGE)
    return start, stop


def option_file_limit(args, tokens):
    """Distinguish an omitted flag from a flag missing its value."""
    value = args.get("-fl")
    return parse_file_limit(value) if value or "-fl" in tokens else None


def choose_files(items, window):
    if window is None:
        return list(items)
    start, stop = window
    result = list(islice(items, start, stop))
    if not result:
        raise ValueError(NO_RANGE_FILES)
    return result


def file_order(name):
    """Deterministic lexicographic path order for manifests without file indexes."""
    name = str(name).replace("\\", "/")
    return name.casefold(), name


def prune_torrent_payload(task_dir, base_dir, names):
    """Remove piece-boundary leftovers before upload/merge; never touch outside the task."""
    from os import walk
    from pathlib import Path, PurePosixPath

    root, base = Path(task_dir).resolve(), Path(base_dir).resolve()
    if not base.is_relative_to(root) or not root.is_dir() or not names:
        raise ValueError("Cannot verify the fixed torrent file range.")
    expected = set()
    for name in names:
        rel = PurePosixPath(name)
        if rel.is_absolute() or not rel.parts or ".." in rel.parts or "\\" in name or "\x00" in name:
            raise ValueError("Unsafe path in selected torrent files.")
        target = base.joinpath(*rel.parts)
        if target.resolve() != target or not target.is_file():
            raise ValueError("A selected torrent file is missing or unsafe; refusing to upload.")
        expected.add(target)
    # Only regular files under this task's download directory may be pruned.
    def fail_walk(error):
        raise error
    for directory, dirs, files in walk(root, topdown=False, onerror=fail_walk, followlinks=False):
        current = Path(directory)
        for name in files:
            path = current / name
            if path.is_symlink():
                raise ValueError("Unexpected symlink in torrent payload.")
            if path not in expected:
                path.unlink()
        for name in dirs:
            path = current / name
            if path.is_symlink():
                raise ValueError("Unexpected symlink in torrent payload.")
            if path != base and not any(path.iterdir()):
                path.rmdir()
