"""Read selected lines without loading an entire Telegram text file."""
from pathlib import Path
from tempfile import TemporaryDirectory
from asyncio import to_thread
from re import fullmatch

MAX_FILE = 4 * 1024 * 1024


def parse_range(value):
    if value is True:
        return 0, None
    value = str(value).strip()
    if not fullmatch(r"(?:[0-9]+(?::[0-9]*)?|:[0-9]+)", value):
        raise ValueError("Use -b, -b START, -b :END or -b START:END.")
    start, _, end = value.partition(":")
    start, end = int(start or 0), int(end) if end else None
    if end is not None and end <= start:
        raise ValueError("Bulk end must be greater than start. The first index is 0.")
    return start, end


def select_lines(lines, start, end, limit):
    selected = {}
    offset = duplicates = 0
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if end is not None and offset >= end:
            break
        offset += 1
        if offset <= start:
            continue
        if limit and offset - start > limit:
            raise ValueError(f"Bulk limit is {limit}. Select a smaller range with -b START:END.")
        if len(line) > 4096:
            raise ValueError(f"Bulk line {offset} exceeds 4096 characters.")
        if {"-i", "-b", "-ac"} & set(line.split()):
            raise ValueError(f"Remove nested batch or Auto Cycle flags from line {offset}.")
        if line in selected:
            duplicates += 1
        selected[line] = None
    if not selected:
        raise ValueError("No links in the selected range.")
    return list(selected), duplicates


def _read(path, start, end, limit):
    if Path(path).stat().st_size > MAX_FILE:
        raise ValueError("Bulk text files must be at most 4 MiB.")
    try:
        with open(path, encoding="utf-8-sig") as source:
            return select_lines(source, start, end, limit)
    except UnicodeDecodeError:
        raise ValueError("Save the bulk text file as UTF-8.") from None


async def extract_bulk_links(reply, value, limit):
    start, end = parse_range(value)
    if reply.text:
        return select_lines(reply.text.lstrip("\ufeff").splitlines(), start, end, limit)
    doc = reply.document
    if not doc or not ((doc.file_name or "").lower().endswith(".txt")
                       or (doc.mime_type or "").split(";")[0] == "text/plain"):
        raise ValueError("Reply to a text message or .txt file with one link per line.")
    if not doc.file_size or doc.file_size > MAX_FILE:
        raise ValueError("Use a nonempty text file up to 4 MiB.")
    with TemporaryDirectory() as folder:
        path = await reply.download(file_name=str(Path(folder) / "links.txt"))
        if not path:
            raise ValueError("Could not download the bulk file.")
        return await to_thread(_read, path, start, end, limit)
