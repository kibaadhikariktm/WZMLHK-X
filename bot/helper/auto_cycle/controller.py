"""Durable Auto Cycle controller. One active cycle globally per bot.

No normal torrent listener callbacks: per-batch completion must never terminate
the logical task or remove its durable state.
"""
import asyncio
from datetime import datetime, timezone
from hashlib import sha256
from html import escape
from pathlib import Path, PurePosixPath
from shutil import disk_usage, rmtree
from time import time, monotonic
from types import SimpleNamespace
from uuid import uuid4
from contextlib import asynccontextmanager, suppress
import json

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from pymongo.write_concern import WriteConcern

from ... import (DOWNLOAD_DIR, LOGGER, task_dict, task_dict_lock, queue_dict_lock,
                 non_queued_dl, non_queued_up, queued_dl, queued_up, intervals)
from ...core.config_manager import Config, parse_links_log_id, auto_cycle_dump
from ...core.tg_client import TgClient
from ..ext_utils.db_handler import database
from ..ext_utils.links_utils import is_gdrive_id, is_rclone_path
from ..ext_utils.media_runtime import mp4_reencode_enabled
from ..ext_utils.task_manager import check_blacklisted_keywords, check_running_tasks, start_from_queued
from ..ext_utils.status_utils import MirrorStatus, get_readable_file_size, get_readable_time
from ..telegram_helper.filters import CustomFilters
from ..telegram_helper.message_utils import send_message, delete_links
from .planner import (GIB, MAX_METADATA, normalize_files, parse_batch, plan_batch,
                      reserve_bytes, safe_path, split_space, work_space, parse_conversion, conversion_target)
from .conversion import prepare_video
from .qbit import Qbit, STOPPED
from .uploads import Uploads
from .completion import completion_pages, summary

ROOT = Path(DOWNLOAD_DIR) / ".auto-cycle"
ACTIVE = {}
WORKER = None
ADMISSION_LOCK = asyncio.Lock()
WAKE = asyncio.Event()
LEASE_SECONDS = 90
RETRY_SECONDS = 60


class Cancelled(Exception):
    pass


class DumpChanged(Exception):
    pass


class PermanentError(Exception):
    pass


def collections():
    if not Config.DATABASE_URL or database.db is None or database._return:
        raise RuntimeError("Auto Cycle requires an active MongoDB connection.")
    wc = WriteConcern(w="majority")
    return (
        database.db.auto_cycle[str(TgClient.ID)].with_options(write_concern=wc),
        database.db.auto_cycle_receipts[str(TgClient.ID)].with_options(write_concern=wc),
    )


def folder_for(job):
    if ROOT.is_symlink():
        raise ValueError("Invalid Auto Cycle staging directory")
    if len(job["_id"]) != 32 or any(c not in "0123456789abcdef" for c in job["_id"]):
        raise ValueError("Invalid Auto Cycle job identity")
    return safe_path(ROOT, job["_id"])


def topic_kwargs(topic):
    return {"message_thread_id": topic} if topic else {}


def cancel_command(job):
    from ..telegram_helper.bot_commands import BotCommands
    return f"/{BotCommands.CancelTaskCommand[1]}_{job['_id'][:8]}"


async def notice(job, text):
    try:
        return await send_message(job["chat"], text, **topic_kwargs(job.get("topic")))
    except Exception:
        LOGGER.warning("Auto Cycle status message failed for %s", job["_id"][:8])


async def start_cycle(listener, args):
    """Called before the legacy Mirror handler starts any downloader."""
    msg = listener.message
    try:
        if not listener.is_qbit or listener.is_seedr or Config.DISABLE_TORRENTS:
            raise ValueError("Auto Cycle is available only with /qbleech and /qbmirror.")
        dump = auto_cycle_dump()
        if listener.is_leech and args.get("-up"):
            raise ValueError("Auto Cycle leech uses AUTO_CYCLE_DUMP_CHAT. Remove -up.")
        listener.is_auto_cycle = True
        allowed = {"link", "-ac", "-cv", "-up", "-sp", "-bt", "-doc", "-med", "-ut", "-hl", "-fl"}
        unsupported = [key for key, value in args.items() if key not in allowed and value]
        if unsupported:
            raise ValueError("Auto Cycle does not support these flags: " + ", ".join(unsupported))
        if not listener.is_leech and any(args.get(k) for k in ("-sp", "-bt", "-doc", "-med", "-ut", "-hl")):
            raise ValueError("Leech-only flags cannot be used with /qbmirror -ac.")
        if args.get("-med") and args.get("-doc"):
            raise ValueError("Choose either -med or -doc.")
        cap, max_files = parse_batch(args["-ac"])
        from ..ext_utils.file_limit import option_file_limit
        listener.file_limit = option_file_limit(args, (msg.text or "").partition("\n")[0].split())
        rule = parse_conversion(args.get("-cv"))
        if not rule and "-cv" in (msg.text or "").partition("\n")[0].split():
            raise ValueError("Specify a video format, for example -cv mp4.")
        jobs, _ = collections()
        async with Qbit.session_context() as session:
            await Qbit(session).check_version()
        source = args["link"].strip()
        reply = msg.reply_to_message
        data = None
        if not source and reply:
            if reply.document and (reply.document.file_name or "").lower().endswith(".torrent"):
                if reply.document.file_size > MAX_METADATA:
                    raise ValueError("Torrent metadata file is larger than 8 MiB.")
                stream = await listener.client.download_media(reply, in_memory=True)
                if stream is None:
                    raise ValueError("Unable to download .torrent metadata.")
                with stream:
                    stream.seek(0)
                    data = stream.read(MAX_METADATA + 1)
                if not data or len(data) > MAX_METADATA:
                    raise ValueError("Invalid or oversized torrent metadata.")
                source = reply.link or reply.document.file_name
            elif reply.text:
                source = reply.text.splitlines()[0].strip()
        if not data and not source.lower().startswith(("magnet:?", "http://", "https://")):
            raise ValueError("Provide a magnet, torrent URL, or reply to a .torrent file.")
        if "\n" in source or "\r" in source:
            raise ValueError("Auto Cycle accepts exactly one torrent source.")
        if len(source.encode()) > 65536:
            raise ValueError("Torrent source is too long.")
        # Reuse normal permission, split and media settings with the dedicated dump.
        listener.link = source
        listener.original_source = source
        listener.up_dest = args.get("-up") or ""
        listener.split_size = args.get("-sp") or 0
        listener.as_doc = bool(args.get("-doc"))
        listener.as_med = bool(args.get("-med"))
        listener.bot_trans = bool(args.get("-bt"))
        listener.user_trans = bool(args.get("-ut"))
        listener.hybrid_leech = bool(args.get("-hl"))
        await listener.before_start()
        if listener.is_cancelled:
            return
        blocked, _ = await check_blacklisted_keywords(listener, source)
        if blocked:
            raise ValueError("The torrent source contains a blocked keyword.")
        user = listener.user
        topic = getattr(msg, "message_thread_id", None)
        job = {
            "_id": uuid4().hex, "status": "queued", "created": time(),
            "source": source, "convert_video": rule, "user_id": listener.user_id, "chat": msg.chat.id,
            # Freeze the effective mode so restart receipts remain consistent.
            "mp4_reencode": mp4_reencode_enabled(listener.user_dict),
            "topic": topic, "message_id": msg.id, "message_link": msg.link,
            "username": getattr(user, "username", None),
            "name": "Torrent metadata", "cap": cap, "max_files": max_files,
            "done": [], "skipped": [], "batch": [], "completed_bytes": 0,
            "file_limit": list(listener.file_limit) if listener.file_limit is not None else None,
            "total_bytes": 0, "total_files": 0,
            "is_leech": listener.is_leech,
            "sudo": bool(await CustomFilters.sudo("", msg)),
            "blacklist": list(listener.blacklisted_keywords or []),
            "excluded": list(listener.excluded_extensions or []),
            "file_blacklist_keywords": list(getattr(listener, "file_blacklist_keywords", ()) or ()),
            "file_blacklist_regex": list(getattr(listener, "file_blacklist_regex", ()) or ()),
        }
        if data:
            job["torrent"] = data
        if listener.is_leech:
            if dump != auto_cycle_dump():
                raise ValueError("Auto Cycle dump changed. Submit the command again.")
            await TgClient.bot.get_chat(dump["chat"])
            destinations = [dump]
            from ..mirror_leech_utils.upload_utils.photo_albums import album_size
            job.update(kind="telegram", destinations=destinations, as_doc=bool(listener.as_doc),
                       photo_album_size=album_size(getattr(listener, "user_dict", {}).get(
                           "PHOTO_ALBUM_SIZE", getattr(Config, "PHOTO_ALBUM_SIZE", 0))),
                       user_transmission=bool(listener.user_transmission),
                       hybrid_leech=bool(listener.hybrid_leech),
                       smart_autorename=bool(listener.smart_autorename),
                       name_swap=bool(listener.name_swap),
                       thumbnail_layout=listener.thumbnail_layout,
                       equal_splits=bool(listener.equal_splits),
                       media_split=bool(listener.media_split and not listener.as_doc),
                       max_split_size=int(listener.max_split_size),
                       split_size=int(listener.split_size))
            if job["split_size"] <= 0:
                raise ValueError("Invalid Telegram split size.")
        elif is_gdrive_id(listener.up_dest):
            job.update(kind="gdrive", drive_id=listener.up_dest, split_size=0)
        elif is_rclone_path(listener.up_dest):
            remote = listener.up_dest
            config = listener.get_config_path(remote)
            if remote.startswith("mrcc:"):
                remote = remote[5:]
            job.update(kind="rclone", remote=remote, rclone_config=config, split_size=0)
        else:
            raise ValueError("Unsupported Auto Cycle upload destination.")
        # Durable command accepted before any payload download or message deletion.
        async with ADMISSION_LOCK:
            if not job["sudo"]:
                query = {"status": {"$in": ["queued", "running", "waiting"]}}
                async with task_dict_lock:
                    normal = [t for t in task_dict.values() if not isinstance(t, CycleStatus)]
                for key, default, selector, count in (
                    ("bmax_tasks", Config.BOT_MAX_TASKS, {}, len(normal)),
                    ("maxtask", Config.USER_MAX_TASKS, {"user_id": job["user_id"]},
                     sum(t.listener.user_id == job["user_id"] for t in normal)),
                ):
                    limit = int(listener.user_dict.get(key, default) or 0)
                    if limit > 0 and count + await jobs.count_documents({**query, **selector}) >= limit:
                        raise ValueError("Concurrent task limit exceeded (including queued Auto Cycle jobs).")
            await jobs.insert_one(job)
    except Exception as exc:
        LOGGER.warning("Auto Cycle admission failed: %s", type(exc).__name__)
        await send_message(msg, f"<b>[ MONARCH // CLOUD ]</b>\n<b>AUTO CYCLE NOT STARTED</b>\n{escape(str(exc)[:350])}")
        return
    # Keep queued IDs accessible in /status without holding torrent bytes.
    async with task_dict_lock:
        if job["_id"] not in ACTIVE and job["status"] == "queued":
            queued = CycleStatus({k: v for k, v in job.items() if k != "torrent"}, jobs)
            queued.phase = MirrorStatus.STATUS_QUEUEDL
            task_dict[queued.mid] = queued
    ensure_worker()
    if not getattr(listener, "is_rss", False):
        try:
            from ..telegram_helper.message_utils import send_status_message
            await send_status_message(msg)
        except Exception:
            LOGGER.exception("Could not open Auto Cycle status panel")
    if Config.LINKS_LOG_ID:
        try:
            chat, log_topic = parse_links_log_id(Config.LINKS_LOG_ID)
            if chat is not None:
                await listener._send_links_log(chat, "Leech" if listener.is_leech else "Mirror",
                                               **topic_kwargs(log_topic))
        except Exception:
            LOGGER.warning("Auto Cycle link log failed")


class CycleStatus:
    engine = "Auto Cycle · qBittorrent"

    def __init__(self, job, jobs):
        self.job, self.jobs = job, jobs
        self.mid = -int(job["_id"][:15], 16)
        self.phase = MirrorStatus.STATUS_PAUSED
        self.dlspeed = self.batch_downloaded = 0
        self.source_size = self.payload_size = self.part_offset = 0
        self.reset_upload()
        name = escape(job.get("username") or str(job["user_id"]))
        user = SimpleNamespace(id=job["user_id"], mention=lambda **_: name)
        message = SimpleNamespace(
            chat=SimpleNamespace(id=job["chat"]), from_user=user,
            date=datetime.fromtimestamp(job["created"], timezone.utc),
            link=job.get("message_link"), id=job["message_id"],
        )
        self.listener = SimpleNamespace(
            mid=self.mid, user_id=job["user_id"], message=message, is_cancelled=False,
            is_super_chat=bool(job.get("message_link")), is_qbit=True, is_torrent=True,
            subname="", progress=True, select=False, force_run=False,
            force_download=False, force_upload=False,
            mode=("#qBit", "#Leech" if job["is_leech"] else "#Mirror"),
        )
        self.runner = None

    def validate_dump(self):
        try:
            check_saved_dump(self.job)
        except ValueError as exc:
            raise DumpChanged(str(exc)) from exc

    def gid(self): return self.job["_id"]
    def task(self): return self
    def status(self): return self.phase
    def name(self):
        return self.job.get("name", "Torrent")

    def cycle_files(self):
        return f"{len(self.job['done'])}/{self.job['total_files'] or '?'}"

    def batch_values(self):
        batch = self.job.get("batch", [])
        total = sum(f["size"] for f in batch)
        if self.phase == MirrorStatus.STATUS_DOWNLOAD:
            return min(total, self.batch_downloaded), total
        if self.phase == MirrorStatus.STATUS_QUEUEUP:
            return total, total
        pending = {f["index"] for f in batch}
        pending.difference_update(self.job["done"])
        completed = sum(f["size"] for f in batch if f["index"] not in pending)
        if self.phase == MirrorStatus.STATUS_UPLOAD and self.payload_size:
            # Use source-equivalent bytes for converted and split files.
            fraction = min(1, (self.part_offset + self.current_bytes) / self.payload_size)
            completed += int(self.source_size * fraction)
        return min(completed, total), total

    def batch_text(self):
        if not self.job.get("batch"):
            return "—"
        current, total = self.batch_values()
        return (f"#{self.job.get('batch_number', 1)} · "
                f"{get_readable_file_size(current)} / {get_readable_file_size(total)}")

    def progress(self):
        return f"{100 * self.job['completed_bytes'] / max(1, self.job['total_bytes']):.1f}%"
    def processed_bytes(self): return get_readable_file_size(self.job["completed_bytes"])
    def size(self): return get_readable_file_size(self.job["total_bytes"])
    def reset_upload(self):
        self.upload_time = self.last_update = monotonic()
        self.current_bytes = self.upload_bytes = self.upload_rate = 0

    def upload_progress(self, current):
        now = monotonic()
        if current < self.upload_bytes:
            self.reset_upload()
            return
        self.current_bytes = current
        delta = now - self.upload_time
        if delta >= 0.4 or (not self.upload_rate and delta >= 0.05):
            self.upload_rate = (current - self.upload_bytes) / delta
            self.upload_time, self.upload_bytes = now, current
        self.last_update = now

    def speed(self):
        if self.phase == MirrorStatus.STATUS_UPLOAD:
            rate = self.upload_rate if monotonic() - self.last_update < 8 else 0
            return f"{get_readable_file_size(rate)}/s"
        return f"{get_readable_file_size(self.dlspeed)}/s"

    def eta(self):
        current, total = self.batch_values()
        if self.phase == MirrorStatus.STATUS_DOWNLOAD:
            rate = self.dlspeed
        elif self.phase == MirrorStatus.STATUS_UPLOAD and monotonic() - self.last_update < 8:
            rate = self.upload_rate * self.source_size / max(1, self.payload_size)
        else:
            return "—"
        if not rate or not total:
            return "—"
        return get_readable_time(max(0, total - current) / rate)

    async def cancel_task(self):
        # Persist cancellation before stopping any active operation.
        result = await self.jobs.update_one(
            {"_id": self.gid(), "status": {"$nin": ["completed", "cancelled"]}},
            {"$set": {"status": "cancelled"}},
        )
        if not result.matched_count:
            return
        self.listener.is_cancelled = True
        # A queued placeholder may have become an active runner during the DB write.
        active = ACTIVE.get(self.gid(), self)
        active.listener.is_cancelled = True
        if active.runner:
            active.runner.cancel()
        else:
            async with task_dict_lock:
                if task_dict.get(self.mid) is self:
                    task_dict.pop(self.mid, None)
            await notice(self.job, f"<b>[ MONARCH // CLOUD ]</b>\n<b>AUTO CYCLE CANCELLED</b>\n<code>{self.gid()[:8]}</code>")


@asynccontextmanager
async def slot(status, kind):
    target, waiting = (non_queued_dl, queued_dl) if kind == "dl" else (non_queued_up, queued_up)
    await check_cancel(status)
    status.phase = MirrorStatus.STATUS_QUEUEDL if kind == "dl" else MirrorStatus.STATUS_QUEUEUP
    status.dlspeed = 0
    try:
        queued, event = await check_running_tasks(status.listener, kind)
        if queued:
            await event.wait()
            await check_cancel(status)
        status.validate_dump()
        yield
    finally:
        async with queue_dict_lock:
            waiting.pop(status.mid, None)
            # During a successful handoff, keep the combined slot reserved
            # until check_running_tasks atomically switches DL to UL.
            if not (kind == "dl" and getattr(status, "handoff", False)):
                target.discard(status.mid)
        await start_from_queued()


async def check_cancel(status):
    if intervals.get("stopAll"):
        raise asyncio.CancelledError()
    if status.listener.is_cancelled or await status.jobs.find_one(
        {"_id": status.gid(), "status": "cancelled"}, {"_id": 1}
    ):
        raise Cancelled()


async def save(cycle, **fields):
    result = await cycle.jobs.update_one(
        {"_id": cycle.gid(), "status": {"$ne": "cancelled"}}, {"$set": fields}
    )
    if not result.matched_count:
        raise Cancelled()
    cycle.job.update(fields)


async def metadata(qb, status, batch_dir):
    job = status.job
    await qb.add(job, batch_dir)
    deadline = monotonic() + max(120, int(Config.TORRENT_TIMEOUT or 600))
    while monotonic() < deadline:
        await check_cancel(status)
        row = await qb.owned(job["_id"], batch_dir)
        if row and row.get("state") in STOPPED:
            try:
                rows = await qb.files(row["hash"])
            except Exception:
                rows = []
            if rows:
                props = await qb.get("torrents/properties", hash=row["hash"])
                piece = int(props["piece_size"])
                if piece <= 0 or piece > 128 * 1024 ** 2:
                    raise PermanentError("Unsupported torrent piece size.")
                files = normalize_files(rows, batch_dir)
                digest = sha256(json.dumps(files, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
                if job.get("manifest") and (digest != job["manifest"] or row["hash"] != job["hash"]):
                    raise PermanentError("Torrent metadata changed; refusing to resume.")
                total = sum(f["size"] for f in files)
                if job.get("file_limit") is not None and job.get("manifest"):
                    total = job["total_bytes"]
                if not job["sudo"] and (job.get("file_limit") is None or job.get("manifest")):
                    primary_limit = "TORRENT_LIMIT" if Config.TORRENT_LIMIT else "DIRECT_LIMIT"
                    for key in (primary_limit, "LEECH_LIMIT" if job["is_leech"] else ""):
                        if key and (cap := float(getattr(Config, key, 0) or 0)) and total >= cap * GIB:
                            raise PermanentError(f"{key} exceeded by total torrent size.")
                if not job.get("manifest"):
                    from ..ext_utils.file_filters import FileFilter
                    filt = FileFilter(job.get("excluded", ()), job.get("file_blacklist_keywords", ()),
                                      job.get("file_blacklist_regex", ()))
                    skipped = []
                    blacklist = SimpleNamespace(blacklisted_keywords=job["blacklist"])
                    for f in files:
                        blocked, _ = await check_blacklisted_keywords(blacklist, f["name"])
                        if blocked:
                            raise PermanentError("Torrent contains a blocked filename.")
                        if filt.match(f["name"]):
                            skipped.append(f["index"])
                    if len(skipped) == len(files):
                        raise PermanentError("No eligible files after extension and filename filters.")
                    skipped_ids = set(skipped)
                    eligible = [f for f in files if f["index"] not in skipped_ids]
                    if job.get("file_limit") is not None:
                        from ..ext_utils.file_limit import choose_files
                        try:
                            eligible = choose_files(eligible, job["file_limit"])
                        except ValueError as exc:
                            raise PermanentError(str(exc)) from exc
                        selected_ids = {f["index"] for f in eligible}
                        skipped = [f["index"] for f in files if f["index"] not in selected_ids]
                        if not job["sudo"]:
                            total = sum(f["size"] for f in eligible)
                            primary_limit = "TORRENT_LIMIT" if Config.TORRENT_LIMIT else "DIRECT_LIMIT"
                            for key in (primary_limit, "LEECH_LIMIT" if job["is_leech"] else ""):
                                if key and (cap := float(getattr(Config, key, 0) or 0)) and total >= cap * GIB:
                                    raise PermanentError(f"{key} exceeded by selected torrent files.")
                    if job["kind"] == "telegram" and any(not f["size"] for f in eligible):
                        raise PermanentError("Torrent contains an eligible zero-byte file; use mirror mode.")
                    safe_name = Path(row["name"]).name[:100] or "Torrent"
                    if safe_name in (".", ".."):
                        safe_name = "Torrent"
                    await save(status, manifest=digest, hash=row["hash"], name=row["name"],
                               folder=f"{safe_name} [AC-{job['_id'][:8]}]",
                               total_bytes=sum(f["size"] for f in eligible),
                               total_files=len(eligible), skipped=skipped)
                    # Export is optional on qB versions which provide this endpoint.
                    if not job.get("torrent"):
                        try:
                            blob = await qb.request("GET", "torrents/export",
                                                    params={"hash": row["hash"]}, limit=MAX_METADATA)
                            if blob.startswith(b"d") and len(blob) <= MAX_METADATA:
                                await save(status, torrent=blob)
                        except Exception:
                            LOGGER.info("Auto Cycle will reuse the original torrent source")
                return row, files, piece
        elif row and row.get("state") in ("error", "missingFiles"):
            raise RuntimeError("qBittorrent metadata failed")
        # If an old/incorrect qB build ignored metadata-only mode, stop immediately.
        elif row and row.get("state") in ("downloading", "forcedDL", "stalledDL"):
            await qb.stop(row)
            raise PermanentError("qBittorrent did not stop after metadata; download not allowed.")
        await asyncio.sleep(2)
    raise RuntimeError("Timed out obtaining stopped torrent metadata.")


async def wait_space(status, minimum):
    if disk_usage(ROOT).free < minimum:
        status.phase = MirrorStatus.STATUS_PAUSED
        # Unwind the slot before retrying so ordinary uploads can free space.
        raise RuntimeError("Insufficient free space for the pending batch.")


async def download(qb, status, row, files, batch, batch_dir, piece):
    job = status.job
    await qb.select(row["hash"], files, batch)
    # Existing payload from the interrupted batch is retained and checked by qB.
    # Reserve the unallocated part of each selected file, boundary pieces
    # and one temporary split part. Existing sparse files count only their
    # actual allocated blocks, not their logical size.
    remaining = 0
    for entry in batch:
        path = safe_path(batch_dir, entry["name"])
        allocated = path.stat().st_blocks * 512 if path.is_file() else 0
        remaining += max(0, entry["size"] - allocated)
    scratch = max(work_space(f, job["split_size"], job.get("media_split"), job.get("convert_video")) for f in batch)
    await wait_space(status, reserve_bytes(Config.STORAGE_LIMIT) + remaining
                     + 2 * piece * len(batch) + scratch)
    # A wait for disk space can outlive the original torrent or its selection.
    current = await qb.owned(job["_id"], batch_dir)
    if not current or current["hash"] != row["hash"] or current["state"] not in STOPPED:
        raise RuntimeError("Torrent ownership or state changed before download")
    await qb.verify(row["hash"], files, batch)
    await qb.post("torrents/start", hashes=row["hash"])
    indexes = [f["index"] for f in batch]
    started = monotonic()
    last_progress = -1
    while True:
        await check_cancel(status)
        status.phase = MirrorStatus.STATUS_DOWNLOAD
        current = await qb.owned(job["_id"], batch_dir)
        if not current or current["hash"] != row["hash"]:
            raise RuntimeError("Auto Cycle torrent disappeared or changed")
        if current.get("state") in ("error", "missingFiles"):
            raise RuntimeError("qBittorrent reported a disk/download error.")
        status.dlspeed = int(current.get("dlspeed", 0))
        rows = await qb.files(row["hash"], indexes)
        if {int(f["index"]) for f in rows} != set(indexes):
            raise RuntimeError("qBittorrent returned an incomplete selection.")
        if (current["state"] in ("uploading", "stalledUP", "queuedUP", "forcedUP", "stoppedUP", "pausedUP")
                and all(float(f["progress"]) == 1.0 for f in rows)):
            await qb.stop(current)
            for _ in range(30):
                check = await qb.owned(job["_id"], batch_dir)
                if check and check["state"] in STOPPED:
                    break
                await asyncio.sleep(1)
            else:
                raise RuntimeError("Torrent did not stop after batch completion.")
            for entry in batch:
                path = safe_path(batch_dir, entry["name"])
                if entry["size"] == 0 and not path.exists():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch(exist_ok=True)
                if not path.is_file() or path.stat().st_size != entry["size"]:
                    raise RuntimeError("Selected file missing or wrong size.")
            return
        # Stop before the disk reserve is exhausted. qB may have outstanding pieces.
        if disk_usage(ROOT).free < reserve_bytes(Config.STORAGE_LIMIT) + 2 * piece:
            await qb.stop(current)
            raise RuntimeError("Disk reserve reached. Replanning unfinished work.")
        progress = sum(int(float(f["progress"]) * int(f["size"])) for f in rows)
        status.batch_downloaded = progress
        if progress != last_progress:
            started, last_progress = monotonic(), progress
        if monotonic() - started > max(120, int(Config.TORRENT_TIMEOUT or 1800)):
            raise RuntimeError("Torrent batch stalled; will retry.")
        await asyncio.sleep(5)


async def publish_progress(status):
    # Refresh only an already-open status panel, using its normal rate limit.
    from ... import status_dict
    from ..telegram_helper.message_utils import update_status_message
    for sid in {status.job["chat"], status.job["user_id"]}:
        if sid in status_dict:
            with suppress(Exception):
                await update_status_message(sid)


async def run_cycle(qb, status, receipts):
    status.handoff = False
    try:
        return await _run_cycle(qb, status, receipts)
    finally:
        if status.handoff:
            async with queue_dict_lock:
                non_queued_dl.discard(status.mid)
            status.handoff = False
        # Each partial batch gets a new place. Also release on metadata
        # failures, cancellation, disk waits and empty selections.
        await start_from_queued(status.mid)


async def _run_cycle(qb, status, receipts):
    job = status.job
    root = folder_for(job)
    batch_dir, scratch = root / "payload", root / "scratch"
    if batch_dir.is_symlink() or scratch.is_symlink():
        raise ValueError("Invalid batch directory")
    root.mkdir(parents=True, exist_ok=True)
    batch_dir.mkdir(exist_ok=True)
    if scratch.exists():
        await asyncio.to_thread(rmtree, scratch)
    if job.get("manifest") and len(job["done"]) == job["total_files"]:
        await qb.detach(job["_id"], batch_dir)
        await asyncio.to_thread(rmtree, root)
        await save(status, status="completed", batch=[])
        return True
    status.phase = MirrorStatus.STATUS_PAUSED
    async with slot(status, "dl"):
        status.phase = MirrorStatus.STATUS_METADATA
        status.batch_downloaded = 0
        row, files, piece = await metadata(qb, status, batch_dir)
        done = set(job["done"]) | set(job["skipped"])
        if len(done) == len(files):
            await qb.detach(job["_id"], batch_dir)
            await asyncio.to_thread(rmtree, root)
            await save(status, status="completed", batch=[])
            return True
        stored_batch = job["batch"]
        if stored_batch:
            if "batch_number" not in job:
                await save(status, batch_number=1)
            batch = [f for f in stored_batch if f["index"] not in done]
            if not batch:
                await qb.detach(job["_id"], batch_dir)
                await asyncio.to_thread(rmtree, batch_dir)
                await save(status, batch=[])
                return False
        else:
            batch = plan_batch(files, done, disk_usage(ROOT).free,
                               reserve_bytes(Config.STORAGE_LIMIT), job["cap"],
                               job["max_files"], piece, job["split_size"], job.get("media_split"), job.get("convert_video"))
            if not batch:
                await qb.detach(job["_id"], batch_dir)
                raise RuntimeError("No pending file fits currently available disk space.")
            await save(status, batch=batch, batch_number=job.get("batch_number", 0) + 1)
        await download(qb, status, row, files, batch, batch_dir, piece)
        status.handoff = Config.QUEUE_FCFS and Config.QUEUE_ALL > 0
    async with slot(status, "up"):
        status.phase = MirrorStatus.STATUS_UPLOAD
        status.dlspeed = 0
        uploader = Uploads(job, receipts, scratch)
        uploader.status = status
        rule = job.get("convert_video")
        names = set()
        if rule:
            names = {f["name"].casefold() for f in files}
            seen = set()
            for f in files:
                target = conversion_target(f["name"], rule)
                if target:
                    candidate = str(PurePosixPath(f["name"]).with_suffix("." + target)).casefold()
                    if candidate in seen:
                        names.add(candidate)
                    seen.add(candidate)
        async def commit_entry(entry):
            # Persist completion *before* deleting local file. Keep existing payload
            # until the entire batch has detached (pieces can span file boundaries).
            result = await status.jobs.update_one(
                {"_id": job["_id"], "status": {"$ne": "cancelled"}, "done": {"$ne": entry["index"]}},
                {"$addToSet": {"done": entry["index"]}, "$inc": {"completed_bytes": entry["size"]}},
            )
            if not result.matched_count:
                raise Cancelled()
            status.source_size = status.payload_size = status.part_offset = 0
            job["done"].append(entry["index"])
            job["completed_bytes"] += entry["size"]
            await publish_progress(status)
        async def upload_single(entry):
            await check_cancel(status)
            path = safe_path(batch_dir, entry["name"])
            reserve = reserve_bytes(Config.STORAGE_LIMIT)
            if rule:
                await wait_space(status, reserve + work_space(
                    entry, job["split_size"], job.get("media_split"), rule))
            # Existing jobs predate the option and used smart conversion.
            async with prepare_video(entry, path, scratch, rule, names, reserve, status,
                                     reencode=job.get("mp4_reencode", True)) as (item, payload):
                await check_cancel(status)
                if rule and disk_usage(ROOT).free < reserve:
                    raise RuntimeError("Insufficient free space after conversion.")
                if rule:
                    # Do not mix receipts for converted and original files after a retry.
                    identity = [entry["index"], item["name"], item["size"]]
                    previous = job.get("upload_identity")
                    if previous and previous[0] == entry["index"] and previous != identity:
                        raise PermanentError("Conversion output changed during recovery. Source retained.")
                    if previous != identity:
                        await save(status, upload_identity=identity)
                if job["split_size"] and item["size"] > job["split_size"]:
                    await wait_space(status, reserve + split_space(
                        item["size"], job["split_size"], job.get("media_split")))
                status.phase = MirrorStatus.STATUS_UPLOAD
                status.reset_upload()
                status.source_size, status.payload_size = entry["size"], item["size"]
                status.part_offset = 0
                await uploader.upload(item, payload)
                await check_cancel(status)

        # Albums do not increase the selected torrent batch or storage budget.
        limit = job.get("photo_album_size", 0) if (job.get("kind") == "telegram"
            and not job.get("as_doc") and len(job["destinations"]) == 1) else 0
        if limit:
            from ..mirror_leech_utils.upload_utils.photo_albums import album_size, eligible_photo
            limit = album_size(limit)
        photos = []

        async def flush_photos():
            if not photos:
                return
            if len(photos) == 1:
                await upload_single(photos[0][0])
            else:
                await check_cancel(status)
                status.phase = MirrorStatus.STATUS_UPLOAD
                await uploader.telegram_album(photos)
            for entry, _ in photos:
                await check_cancel(status)
                await commit_entry(entry)
            photos.clear()

        for entry in batch:
            await check_cancel(status)
            path = safe_path(batch_dir, entry["name"])
            if limit and entry["size"] <= job["split_size"]:
                if await asyncio.to_thread(eligible_photo, path, entry["size"]):
                    photos.append((entry, path))
                    if len(photos) >= limit:
                        await flush_photos()
                    continue
            await flush_photos()
            await upload_single(entry)
            await commit_entry(entry)
        await flush_photos()
    await qb.detach(job["_id"], batch_dir)
    await asyncio.to_thread(rmtree, batch_dir)
    if len(job["done"]) == job["total_files"]:
        await asyncio.to_thread(rmtree, root)
        await save(status, status="completed", batch=[])
        return True
    await save(status, batch=[])
    return False


def check_saved_dump(job):
    dump = auto_cycle_dump()
    if job["is_leech"] and job.get("destinations") != [dump]:
        raise ValueError("Saved dump differs from AUTO_CYCLE_DUMP_CHAT. Restore the original single dump or cancel this job.")


async def process(job, jobs, receipts):
    status = CycleStatus(job, jobs)
    async with task_dict_lock:
        ACTIVE[job["_id"]] = status
        task_dict[status.mid] = status
    status.runner = asyncio.current_task()
    success = False
    try:
        async with Qbit.session_context() as session:
            qb = Qbit(session)
            try:
                status.validate_dump()
                await qb.check_version()
            except ValueError as exc:
                await save(status, status="waiting", error=str(exc)[:500])
                if job.get("last_warning") != str(exc)[:500]:
                    await notice(job, f"<b>[ MONARCH // CLOUD ]</b>\n<b>AUTO CYCLE WAITING</b>\n{escape(str(exc)[:300])}")
                    await save(status, last_warning=str(exc)[:500])
                await asyncio.sleep(RETRY_SECONDS)
                return
            await save(status, status="running", last_warning="")
            while True:
                try:
                    await check_cancel(status)
                    status.validate_dump()
                    if await run_cycle(qb, status, receipts):
                        success = True
                        break
                except (Cancelled, asyncio.CancelledError, DumpChanged):
                    raise
                except (PermanentError, ValueError) as exc:
                    await save(status, status="failed", error=str(exc)[:500])
                    await notice(job, f"<b>[ MONARCH // CLOUD ]</b>\n<b>AUTO CYCLE STOPPED</b>\n{escape(str(exc)[:300])}")
                    return
                except Exception as exc:
                    if status.listener.is_cancelled or asyncio.current_task().cancelling():
                        raise asyncio.CancelledError() from exc
                    with suppress(Exception):
                        await qb.detach(job["_id"], folder_for(job) / "payload")
                    # A network failure may happen after MongoDB commits an update.
                    # Reload authoritative file checkpoints before any retry.
                    fresh = await jobs.find_one({"_id": job["_id"]})
                    if fresh is None or fresh["status"] == "cancelled":
                        raise Cancelled()
                    if fresh["status"] == "completed":
                        job.update(fresh)
                        success = True
                        break
                    job.update(fresh)
                    await save(status, status="waiting", error=str(exc)[:500])
                    status.phase = MirrorStatus.STATUS_PAUSED
                    await notice(job, f"<b>[ MONARCH // CLOUD ]</b>\n<b>AUTO CYCLE WAITING</b>\n<code>{job['_id'][:8]}</code>\n"
                                      f"{escape(str(exc)[:240])}\nRetrying in {RETRY_SECONDS} seconds.")
                    await asyncio.sleep(RETRY_SECONDS)
                    await save(status, status="running")
    except DumpChanged as exc:
        status.phase = MirrorStatus.STATUS_PAUSED
        previous_warning = job.get("last_warning")
        await save(status, status="waiting", retry_dump_at=time() + RETRY_SECONDS, last_warning=str(exc))
        if previous_warning != str(exc):
            await notice(job, f"<b>[ MONARCH // CLOUD ]</b>\n<b>AUTO CYCLE PAUSED</b>\n<code>{job['_id'][:8]}</code>\n{escape(str(exc))}")
    except Cancelled:
        status.listener.is_cancelled = True
    except asyncio.CancelledError:
        # A manual cancellation is distinguished from shutdown by its DB state.
        if not status.listener.is_cancelled:
            raise
    finally:
        # Detach only the torrent carrying our unique tag; never delete other jobs.
        detached = False
        try:
            async with Qbit.session_context() as session:
                await Qbit(session).detach(job["_id"], folder_for(job) / "payload")
            detached = True
        except Exception:
            LOGGER.warning("Auto Cycle torrent could not be detached; staging retained")
        if detached and (status.listener.is_cancelled or success):
            with suppress(OSError):
                await asyncio.to_thread(rmtree, folder_for(job))
        if status.listener.is_cancelled:
            await notice(job, f"<b>[ MONARCH // CLOUD ]</b>\n<b>AUTO CYCLE CANCELLED</b>\n<code>{job['_id'][:8]}</code>")
        async with task_dict_lock:
            task_dict.pop(status.mid, None)
            last_task = not task_dict
        ACTIVE.pop(job["_id"], None)
        if last_task and intervals.get("status") and not intervals.get("stopAll"):
            from ..telegram_helper.message_utils import delete_status
            for timer in list(intervals["status"].values()):
                timer.cancel()
            intervals["status"].clear()
            with suppress(Exception):
                await delete_status()
    if success:
        sent = False
        try:
            async for page in completion_pages(job, receipts):
                result = await notice(job, page)
                if result is None or isinstance(result, str):
                    raise RuntimeError("Telegram rejected the completion page")
                sent = True
        except Exception:
            LOGGER.exception("Could not deliver Auto Cycle file list")
            await notice(job, ("" if sent else summary(job)) + "\n⚠️ File list incomplete.")
        await delete_cycle_source(job)


async def delete_cycle_source(job):
    # The submission may predate a restart. Do not depend on an in-memory listener.
    if not getattr(Config, "DELETE_LINKS", False) or job.get("status") != "completed":
        return
    try:
        original = await TgClient.bot.get_messages(
            chat_id=job["chat"], message_ids=job["message_id"]
        )
        if original and not original.empty:
            await delete_links(original)
    except Exception:
        LOGGER.warning("Could not remove completed Auto Cycle source", exc_info=True)



async def heartbeat(jobs, token, task):
    try:
        while not task.done():
            await asyncio.sleep(20)
            result = await jobs.update_one(
                {"_id": "lease", "owner": token, "expires": {"$gt": time()}},
                {"$set": {"expires": time() + LEASE_SECONDS}},
            )
            if not result.matched_count:
                raise RuntimeError("Auto Cycle lease lost")
    except asyncio.CancelledError:
        raise
    except Exception:
        # Stop if MongoDB cannot confirm exclusive ownership.
        task.cancel()
        raise


async def worker():
    token = uuid4().hex
    while not intervals.get("stopAll"):
        jobs = job = None
        acquired = False
        child = pulse = None
        try:
            jobs, receipts = collections()
            WAKE.clear()
            pending = await jobs.find_one({"status": {"$in": ["queued", "running", "waiting"]}}, {"_id": 1})
            if not pending:
                stale = False
                if ROOT.exists() and not ROOT.is_symlink():
                    for path in ROOT.iterdir():
                        if path.is_dir() and not path.is_symlink() and await jobs.find_one(
                            {"_id": path.name, "status": {"$in": ["cancelled", "completed"]}}, {"_id": 1}
                        ):
                            stale = True
                            break
                if not stale:
                    await WAKE.wait()
                    continue
            # Atomic per-bot lease prevents a second instance of this worker
            # processing a job at the same time.
            try:
                lease = await jobs.find_one_and_update(
                    {"_id": "lease", "$or": [{"expires": {"$lte": time()}}, {"owner": token}]},
                    {"$set": {"owner": token, "expires": time() + LEASE_SECONDS}},
                    upsert=True, return_document=ReturnDocument.AFTER,
                )
                acquired = bool(lease and lease.get("owner") == token)
            except DuplicateKeyError:
                acquired = False
            if not acquired:
                await asyncio.sleep(10)
                continue
            if ROOT.exists() and not ROOT.is_symlink():
                for child_path in ROOT.iterdir():
                    if not child_path.is_dir() or child_path.is_symlink():
                        continue
                    terminal = await jobs.find_one(
                        {"_id": child_path.name, "status": {"$in": ["cancelled", "completed"]}},
                        {"_id": 1},
                    )
                    if terminal:
                        try:
                            async with Qbit.session_context() as session:
                                await Qbit(session).detach(child_path.name, child_path / "payload")
                            await asyncio.to_thread(rmtree, child_path)
                        except Exception:
                            LOGGER.warning("Deferred Auto Cycle staging cleanup for %s", child_path.name[:8])
                        break
            # Resume in-progress work before queued jobs, keeping at most one
            # working batch alive at a time.
            job = await jobs.find_one(
                {"status": {"$in": ["running", "waiting"]},
                 "$or": [{"retry_dump_at": {"$exists": False}}, {"retry_dump_at": {"$lte": time()}}]},
                sort=[("created", 1)],
            )
            if not job:
                job = await jobs.find_one({"status": "queued"}, sort=[("created", 1)])
            if job:
                child = asyncio.create_task(process(job, jobs, receipts))
                pulse = asyncio.create_task(heartbeat(jobs, token, child))
                try:
                    await child
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling() or intervals.get("stopAll"):
                        raise
                    # Lease failure or explicitly cancelled child: do not discard checkpoints.
                    LOGGER.warning("Auto Cycle worker interrupted; retaining persisted state")
                except Exception:
                    LOGGER.exception("Auto Cycle worker failed; task remains recoverable")
                    with suppress(Exception):
                        await jobs.update_one(
                            {"_id": job["_id"], "status": {"$nin": ["cancelled", "completed", "failed"]}},
                            {"$set": {"status": "waiting"}},
                        )
                    await asyncio.sleep(10)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning("Auto Cycle worker unavailable: %s", type(exc).__name__)
            await asyncio.sleep(10)
        finally:
            if child and not child.done():
                child.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await child
            if pulse:
                pulse.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await pulse
            if acquired and jobs is not None:
                with suppress(Exception):
                    await jobs.delete_one({"_id": "lease", "owner": token})
        await asyncio.sleep(5)


def ensure_worker():
    global WORKER
    WAKE.set()
    if Config.DATABASE_URL and not Config.DISABLE_TORRENTS and (
        WORKER is None or WORKER.done()
    ):
        WORKER = asyncio.create_task(worker())


async def stop_worker():
    global WORKER
    if WORKER:
        WORKER.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await WORKER
        WORKER = None


async def cancel_persisted(gid, message):
    """Cancel a queued/waiting job even if it has no in-memory status yet."""
    if len(gid) < 8 or len(gid) > 32 or any(c not in "0123456789abcdef" for c in gid):
        return False
    try:
        jobs, _ = collections()
        matches = [row async for row in jobs.find(
            {"_id": {"$regex": "^" + gid}, "status": {"$in": ["queued", "running", "waiting", "failed"]}}
        ).limit(2)]
    except Exception:
        return False
    if len(matches) != 1:
        return False
    job = matches[0]
    user_id = (message.from_user or message.sender_chat).id
    if user_id != job["user_id"] and user_id != Config.OWNER_ID and not await CustomFilters.sudo("", message):
        await send_message(message, "This task is not for you!")
        return True
    if job["_id"] in ACTIVE:
        await ACTIVE[job["_id"]].cancel_task()
    else:
        result = await jobs.update_one(
            {"_id": job["_id"], "status": {"$nin": ["completed", "cancelled"]}},
            {"$set": {"status": "cancelled"}},
        )
        if not result.matched_count:
            return False
        ensure_worker()
        # A previous instance may own the torrent. Let it observe cancellation
        # instead of deleting a directory that might still be in use.
        await send_message(message, f"Auto Cycle cancelled: <code>{gid}</code>")
    return True
