"""Incremental, low-memory persistence of the shared bot log file.

Only app logs written to log.txt are archived. Heroku platform logs and
fatal signals after process death are outside the app's reach.
"""
import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

LOGGER = logging.getLogger(__name__)
CHUNK_BYTES = 64 * 1024
CHUNKS_PER_FLUSH = 16
EXPORT_PART_BYTES = 16 * 1024 * 1024
ARCHIVE = None
WRITER = None
EXPORT_LOCK = asyncio.Lock()


def utcnow():
    return datetime.now(timezone.utc)


class LogArchive:
    def __init__(self, collection, path="log.txt", interval=5, retention=72):
        self.collection = collection
        self.path = Path(path)
        self.interval = max(2, min(60, int(interval)))
        self.retention = max(24, min(168, int(retention)))
        self.lock = asyncio.Lock()
        self.indexed = False
        self.identity = None
        self.pending = None
        self._new_stream()

    def _new_stream(self):
        self.run_id = uuid4().hex
        self.started = utcnow()
        self.offset = 0

    async def ensure_indexes(self):
        if not self.indexed:
            await self.collection.create_index("expires_at", expireAfterSeconds=0,
                                               name="log_expiry")
            await self.collection.create_index(
                [("started", 1), ("run_id", 1), ("offset", 1)],
                name="log_order")
            self.indexed = True

    def next_chunk(self):
        try:
            with self.path.open("rb") as source:
                st = os.fstat(source.fileno())
                identity = (st.st_dev, st.st_ino)
                if self.identity is not None and (
                    self.identity != identity or st.st_size < self.offset
                ):
                    self._new_stream()
                self.identity = identity
                source.seek(self.offset)
                data = source.read(CHUNK_BYTES)
        except FileNotFoundError:
            return None
        if not data:
            return None
        now = utcnow()
        return {
            "_id": f"{self.run_id}:{self.offset}",
            "run_id": self.run_id,
            "started": self.started,
            "offset": self.offset,
            "data": data,
            "saved_at": now,
            "expires_at": now + timedelta(hours=self.retention),
        }

    async def flush(self):
        """Return True if caught up, False if more batches may remain.

        Keep exactly one pending chunk until acknowledgement. An ambiguous
        network failure after the server commits cannot duplicate or skip bytes.
        """
        async with self.lock:
            async with asyncio.timeout(5):
                await self.ensure_indexes()
            for _ in range(CHUNKS_PER_FLUSH):
                if self.pending is None:
                    self.pending = self.next_chunk()
                if self.pending is None:
                    return True
                row = self.pending
                async with asyncio.timeout(5):
                    await self.collection.update_one(
                        {"_id": row["_id"]}, {"$setOnInsert": row}, upsert=True)
                self.offset = row["offset"] + len(row["data"])
                self.pending = None
            return False

    async def run(self):
        last_warning = None
        while True:
            try:
                done = await self.flush()
                delay = self.interval if done else 0.2
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                now = asyncio.get_running_loop().time()
                if last_warning is None or now - last_warning >= 60:
                    # The normal log file remains intact. Do not print raw DB
                    # errors/connection strings or flood the file during outages.
                    LOGGER.warning("Persistent log sync unavailable (%s); will retry",
                                   type(exc).__name__)
                    last_warning = now
                delay = self.interval
            await asyncio.sleep(delay)


def get_collection():
    from .config_manager import Config
    from ..helper.ext_utils.db_handler import database
    if not Config.DATABASE_URL or database.db is None or database._return:
        return None
    from pymongo.write_concern import WriteConcern
    bot_id = str(Config.BOT_TOKEN).split(":", 1)[0]
    if not bot_id.isdigit():
        return None
    return database.db.bot_log_archive[bot_id].with_options(
        write_concern=WriteConcern(w="majority", wtimeout=4000))


def start_log_archive():
    """Start after load_settings, before Telegram and download engines start."""
    global ARCHIVE, WRITER
    from .config_manager import Config
    if WRITER is not None or not Config.LOG_ARCHIVE_ENABLED:
        return
    try:
        collection = get_collection()
        if collection is None:
            LOGGER.warning("Persistent logs unavailable: MongoDB not configured/connected")
            return
        ARCHIVE = LogArchive(collection, interval=Config.LOG_ARCHIVE_INTERVAL,
                             retention=Config.LOG_ARCHIVE_RETENTION_HOURS)
    except Exception as exc:
        LOGGER.warning("Persistent log setup unavailable (%s)", type(exc).__name__)
        return
    LOGGER.info("Log archive started: run=%s pid=%s python=%s interval=%ss retention=%sh",
                ARCHIVE.run_id[:12], os.getpid(), sys.version.split()[0],
                ARCHIVE.interval, ARCHIVE.retention)
    WRITER = asyncio.create_task(ARCHIVE.run(), name="persistent-log-writer")


async def stop_log_archive(timeout=4):
    """Best-effort drain before an intentional restart or SIGTERM."""
    global WRITER
    if ARCHIVE is None:
        return True
    try:
        async with asyncio.timeout(timeout):
            if WRITER is not None:
                WRITER.cancel()
                await asyncio.gather(WRITER, return_exceptions=True)
                WRITER = None
            while not await ARCHIVE.flush():
                pass
            return True
    except Exception as exc:
        LOGGER.warning("Final log sync incomplete (%s)", type(exc).__name__)
        return False


async def sync_for_export(timeout=8):
    """Try to include up-to-the-minute logs without blocking the bot forever."""
    if ARCHIVE is None:
        return False
    try:
        async with asyncio.timeout(timeout):
            while not await ARCHIVE.flush():
                pass
            return True
    except Exception:
        return False


@asynccontextmanager
async def exported_logs(collection):
    """Yield a streaming iterator of bounded-size temporary text files."""
    with TemporaryDirectory(prefix="wz-saved-logs-") as folder:
        cursor = collection.find(
            {"expires_at": {"$gt": utcnow()}},
            {"data": 1, "run_id": 1, "started": 1, "offset": 1},
        ).sort([("started", 1), ("run_id", 1), ("offset", 1)]).batch_size(16)

        async def parts():
            number = 0
            output = None
            path = None
            written = 0
            current_run = None
            try:
                async for row in cursor:
                    header = b""
                    if current_run != row["run_id"]:
                        start = row["started"].isoformat()
                        header = (f"\n\n===== LOG SESSION {row['run_id']} | START UTC {start} | OFFSET {row['offset']} =====\n").encode()
                        current_run = row["run_id"]
                    payload = row["data"]
                    if output is not None and written + len(header) + len(payload) > EXPORT_PART_BYTES:
                        output.close()
                        output = None
                        yield path
                        path.unlink(missing_ok=True)
                        written = 0
                    if output is None:
                        number += 1
                        path = Path(folder) / f"saved-logs-{number:03d}.txt"
                        output = path.open("wb")
                        if not header:
                            header = (f"\n===== LOG SESSION {row['run_id']} (continued) =====\n").encode()
                    output.write(header)
                    output.write(payload)
                    written += len(header) + len(payload)
                if output is not None:
                    output.close()
                    output = None
                    yield path
            finally:
                if output is not None:
                    output.close()

        iterator = parts()
        try:
            yield iterator
        finally:
            await iterator.aclose()
            await cursor.close()
