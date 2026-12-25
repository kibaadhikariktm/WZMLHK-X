"""Offline regression tests; no credentials, Telegram, or MongoDB needed."""
import asyncio
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("log_archive", ROOT / "bot/core/log_archive.py")
archive = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive)


class FakeCursor:
    def __init__(self, rows):
        self.rows = list(rows)
        self.closed = False

    def sort(self, keys):
        self.rows.sort(key=lambda row: tuple(row[key] for key, _ in keys))
        return self

    def batch_size(self, size):
        self.batch = size
        return self

    async def close(self):
        self.closed = True

    async def __aiter__(self):
        for row in self.rows:
            yield row


class FakeCollection:
    def __init__(self):
        self.rows = {}
        self.indexes = {}
        self.writes = 0
        self.fail_after_write = False

    async def create_index(self, keys, **options):
        self.indexes[options["name"]] = (keys, options)

    async def update_one(self, query, changes, upsert=False):
        assert upsert
        self.writes += 1
        self.rows.setdefault(query["_id"], changes["$setOnInsert"].copy())
        if self.fail_after_write:
            self.fail_after_write = False
            raise OSError("acknowledgement lost")

    def find(self, query, projection):
        self.cursor = FakeCursor(row for row in self.rows.values()
                                 if row["expires_at"] > query["expires_at"]["$gt"])
        return self.cursor

    def stream(self, run_id):
        return b"".join(row["data"] for row in
                        sorted(self.rows.values(), key=lambda row: row["offset"])
                        if row["run_id"] == run_id)


class ArchiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.file = Path(self.tmp.name) / "log.txt"
        self.db = FakeCollection()
        self.writer = archive.LogArchive(self.db, self.file)

    def append(self, data):
        with self.file.open("ab") as f:
            f.write(data)

    async def drain(self, writer=None):
        while not await (writer or self.writer).flush():
            pass

    async def test_appends_and_empty_poll(self):
        original = b"x" * (archive.CHUNK_BYTES + 19)
        self.append(original)
        await self.drain()
        self.assertEqual(self.db.stream(self.writer.run_id), original)
        self.assertEqual(self.db.writes, 2)
        await self.drain()
        self.assertEqual(self.db.writes, 2)
        self.append(b"new log\n")
        await self.drain()
        self.assertEqual(self.db.stream(self.writer.run_id), original + b"new log\n")
        self.assertEqual(self.db.writes, 3)
        self.assertEqual(self.db.indexes["log_expiry"][1]["expireAfterSeconds"], 0)
        for row in self.db.rows.values():
            self.assertEqual((row["expires_at"] - row["saved_at"]).total_seconds(), 72*3600)

    async def test_acknowledgement_loss_does_not_duplicate_or_skip(self):
        self.append(b"old\n")
        self.db.fail_after_write = True
        with self.assertRaises(OSError):
            await self.writer.flush()
        pending_id = self.writer.pending["_id"]
        self.assertEqual(self.writer.offset, 0)
        self.append(b"new\n")
        await self.drain()
        self.assertIn(pending_id, self.db.rows)
        self.assertEqual(len(self.db.rows), 2)
        self.assertEqual(self.db.stream(self.writer.run_id), b"old\nnew\n")

    async def test_reads_are_bounded_per_flush(self):
        data = b"a" * (archive.CHUNK_BYTES * (archive.CHUNKS_PER_FLUSH + 1))
        self.append(data)
        self.assertFalse(await self.writer.flush())
        self.assertEqual(self.db.writes, archive.CHUNKS_PER_FLUSH)
        self.assertEqual(self.writer.offset, archive.CHUNK_BYTES * archive.CHUNKS_PER_FLUSH)
        await self.drain()
        self.assertEqual(self.db.stream(self.writer.run_id), data)

    async def test_restart_keeps_separate_sessions(self):
        self.append(b"before restart\n")
        await self.drain()
        self.file.write_bytes(b"after restart\n")
        other = archive.LogArchive(self.db, self.file)
        await self.drain(other)
        self.assertNotEqual(other.run_id, self.writer.run_id)
        result = []
        async with archive.exported_logs(self.db) as parts:
            async for path in parts:
                result.append(path.read_bytes())
                saved_path = path
        contents = b"".join(result)
        self.assertLess(contents.index(b"before restart"), contents.index(b"after restart"))
        self.assertIn(self.writer.run_id.encode(), contents)
        self.assertIn(other.run_id.encode(), contents)
        self.assertFalse(saved_path.exists())
        self.assertTrue(self.db.cursor.closed)

    async def test_truncate_and_replace_file(self):
        self.append(b"x" * 100)
        await self.drain()
        old_id = self.writer.run_id
        self.file.write_bytes(b"short\n")
        await self.drain()
        new_id = self.writer.run_id
        self.assertNotEqual(old_id, new_id)
        self.assertEqual(self.db.stream(old_id), b"x" * 100)
        self.assertEqual(self.db.stream(new_id), b"short\n")
        renamed = self.file.with_suffix(".old")
        self.file.rename(renamed)
        self.append(b"replaced")
        await self.drain()
        self.assertNotEqual(new_id, self.writer.run_id)
        self.assertEqual(self.db.stream(self.writer.run_id), b"replaced")

    async def test_expired_rows_excluded_and_parts_bounded(self):
        with patch.object(archive, "CHUNK_BYTES", 200), patch.object(archive, "EXPORT_PART_BYTES", 550):
            self.append(b"e" * 200 + b"a" * 200 + b"b" * 200 + b"c" * 200)
            await self.drain()
            first = min(self.db.rows.values(), key=lambda row: row["offset"])
            first["expires_at"] = archive.utcnow() - archive.timedelta(seconds=1)
            all_bytes = []
            async with archive.exported_logs(self.db) as parts:
                async for path in parts:
                    data = path.read_bytes()
                    self.assertLessEqual(len(data), 550)
                    all_bytes.append(data)
            self.assertGreater(len(all_bytes), 1)
            recovered = b"".join(all_bytes)
            self.assertNotIn(b"e" * 200, recovered)
            for char in b"abc":
                self.assertEqual(recovered.count(bytes([char]) * 200), 1)

    async def test_no_rows_produces_no_document(self):
        async with archive.exported_logs(self.db) as parts:
            self.assertEqual([path async for path in parts], [])
        self.assertTrue(self.db.cursor.closed)

    async def test_final_flush_cancels_background_writer(self):
        self.append(b"last line\n")
        with patch.object(archive, "ARCHIVE", self.writer), patch.object(archive, "WRITER", asyncio.create_task(asyncio.sleep(100))):
            self.assertTrue(await archive.stop_log_archive())
            self.assertEqual(self.db.stream(self.writer.run_id), b"last line\n")

    async def test_final_flush_times_out(self):
        self.append(b"last line\n")
        async def hang(*args, **kwargs):
            await asyncio.sleep(100)
        with patch.object(self.db, "update_one", hang), patch.object(archive, "ARCHIVE", self.writer), patch.object(archive, "WRITER", None):
            self.assertFalse(await archive.stop_log_archive(timeout=0.01))
            self.assertIsNotNone(self.writer.pending)

    def test_config_bounds(self):
        low = archive.LogArchive(self.db, self.file, interval=0, retention=0)
        high = archive.LogArchive(self.db, self.file, interval=999, retention=999)
        self.assertEqual((low.interval, low.retention), (2, 24))
        self.assertEqual((high.interval, high.retention), (60, 168))


if __name__ == "__main__":
    unittest.main()
