"""Small expiring caches and disk-backed pagination for large search results."""
from collections import OrderedDict
from collections.abc import MutableMapping
from array import array
from time import monotonic
from tempfile import TemporaryFile
import json


class DiskRows:
    """Keep the complete search results, with only row offsets in memory."""
    def __init__(self, rows):
        self._file = TemporaryFile(mode="w+b")
        self._offsets = array("Q")
        try:
            for row in rows:
                self._offsets.append(self._file.tell())
                self._file.write(json.dumps(row, ensure_ascii=False).encode() + b"\n")
            self._file.flush()
        except BaseException:
            self.close()
            raise

    def __len__(self):
        return len(self._offsets)

    def __getitem__(self, index):
        self._file.seek(self._offsets[index])
        return json.loads(self._file.readline())

    def close(self):
        self._file.close()


class TTLCache(MutableMapping):
    def __init__(self, loop, max_entries, ttl, *, cleanup=None):
        self._loop = loop
        self._limit = max_entries
        self._ttl = ttl
        self._items = OrderedDict()
        self._cleanup = cleanup
        self._timer = None

    def _expire(self):
        now = monotonic()
        for key, (deadline, _) in list(self._items.items()):
            if deadline <= now:
                self._drop(key)
        self._schedule()

    def _schedule(self):
        if self._timer:
            self._timer.cancel()
        self._timer = None
        if self._items:
            when = min(deadline for deadline, _ in self._items.values())
            self._timer = self._loop.call_later(max(0, when - monotonic()), self._expire)

    def _drop(self, key):
        _, val = self._items.pop(key)
        if self._cleanup:
            self._cleanup(val)

    def __getitem__(self, key):
        self._expire()
        deadline, val = self._items[key]
        self._items.move_to_end(key)
        return val

    def __setitem__(self, key, val):
        if key in self._items:
            self._drop(key)
        self._items[key] = (monotonic() + self._ttl(), val)
        while len(self._items) > self._limit():
            self._drop(next(iter(self._items)))
        self._expire()

    def __delitem__(self, key):
        self._drop(key)
        self._schedule()

    def __iter__(self):
        self._expire()
        return iter(tuple(self._items))

    def __len__(self):
        self._expire()
        return len(self._items)
