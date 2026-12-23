"""Task-local, bounded filename filters shared by download and cleanup engines."""
import re
from pathlib import PurePosixPath
from urllib.parse import unquote

# These are cleanup sidecars, not a reason to make every torrent wait for metadata.
INTERNAL_EXTENSIONS = ("aria2", "!qb")
NO_ELIGIBLE = "No eligible files after extension and filename filters."


def words(value, *, commas=False):
    if isinstance(value, str):
        value = (value.replace(",", " ") if commas else value).split()
    if not isinstance(value, (tuple, list, set)):
        return []
    return list(dict.fromkeys(str(v).strip() for v in value if v is not None and str(v).strip()))


def extensions(value):
    return list(dict.fromkeys(
        v.lstrip(".").casefold() for v in words(value, commas=True)
        if v.lstrip(".")
    ))


def patterns(value):
    if isinstance(value, str):
        value = value.splitlines()
    if not isinstance(value, (list, tuple)):
        return []
    return list(dict.fromkeys(str(v).strip() for v in value if v is not None and str(v).strip()))


def keyword_match(text, keywords):
    # Preserve the legacy whole-word/punctuation-separated keyword behavior;
    # never interpret plain keywords as regular expressions.
    text = str(text).casefold()
    for word in words(keywords):
        word = word.casefold()
        if re.search(r"(?<![^\s_.\-+=!\[\]()/\\])" + re.escape(word)
                     + r"(?![^\s_.\-+=!\[\]()/\\])", text):
            return word
    return None


def task_keyword_match(text, keywords):
    return keyword_match(unquote(str(text)).replace("+", " "), keywords)


def archive_container(name):
    # Keep extraction/join inputs (including numbered volumes) intact when
    # explicitly requested; filters are reapplied to extracted output.
    return bool(re.search(
        r"\.(?:rar|7z|zip|tar|tgz|tbz2|txz|gz|bz2|xz|zst|iso|cab|cbz|"
        r"r\d{2,}|z\d{2,}|\d{3,})$",
        name, re.IGNORECASE,
    ))


class FileFilter:
    def __init__(self, excluded=(), keywords=(), regexes=(), early=False, preserve=False):
        self.extensions = extensions(excluded)
        self.keywords = words(keywords, commas=True)
        self.regexes = patterns(regexes)
        self.early = bool(early)
        self.preserve = bool(preserve)
        self._suffixes = tuple("." + ext for ext in self.extensions)
        self._compiled = []
        if len(self.regexes) > 32 or any(len(p) > 512 for p in self.regexes):
            raise ValueError("Use at most 32 filename regexes, each at most 512 characters.")
        if self.regexes:
            import regex
            for p in self.regexes:
                try:
                    self._compiled.append(regex.compile(p, regex.IGNORECASE))
                except regex.error as exc:
                    raise ValueError("Invalid FILE_BLACKLIST_REGEX: " + str(exc)) from exc

    @property
    def active(self):
        return self.early and bool(self.keywords or self.regexes or
            any(ext not in INTERNAL_EXTENSIONS for ext in self.extensions))

    def match(self, name, *, early=False, preserve=None):
        if not name or (early and not self.active):
            return False
        path = str(name).replace("\\", "/")
        basename = PurePosixPath(path).name.strip()
        if not basename:
            return False
        low = basename.casefold()
        # Sidecar cleanup is always allowed, even when preserving archives.
        if low.endswith((".aria2", ".!qb")) and not early:
            return True
        if (self.preserve if preserve is None else preserve) and archive_container(basename):
            return False
        if self._suffixes and low.endswith(self._suffixes):
            return True
        if keyword_match(basename, self.keywords):
            return True
        for rx in self._compiled:
            try:
                if rx.search(basename, timeout=0.02) or (
                    path != basename and rx.search(path, timeout=0.02)
                ):
                    return True
            except TimeoutError as exc:
                raise ValueError("A filename regex exceeded its time limit. Simplify FILE_BLACKLIST_REGEX.") from exc
        return False


def for_listener(listener):
    existing = getattr(listener, "file_filter", None)
    if existing is not None:
        return existing
    return FileFilter(getattr(listener, "excluded_extensions", ()),
                      getattr(listener, "file_blacklist_keywords", ()),
                      getattr(listener, "file_blacklist_regex", ()),
                      getattr(listener, "exclude_before_download", False),
                      getattr(listener, "extract", False) or getattr(listener, "join", False))


def filter_contents(listener, contents, total):
    """Filter manifest entries without inventing sizes for providers lacking them."""
    filt = for_listener(listener)
    from .file_limit import choose_files, file_order
    window = getattr(listener, "file_limit", None)
    if not filt.active and window is None:
        return contents, total
    kept = []
    def name_for(item):
        return "/".join(str(item.get(k) or "") for k in ("path", "filename")).lstrip("/")
    for item in contents:
        if not filt.match(name_for(item), early=window is None):
            kept.append(item)
    if window is not None:
        if not kept:
            raise ValueError(NO_ELIGIBLE)
        kept = choose_files(sorted(kept, key=lambda item: file_order(name_for(item))), window)
    size = 0
    known = True
    for item in kept:
        try:
            n = int(item["size"])
            if n < 0:
                raise ValueError()
            size += n
        except (KeyError, ValueError, TypeError):
            known = False
    return kept, size if known else total
