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
from uuid import uuid4, uuid5, NAMESPACE_URL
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
from .recovery import (ReviewRequired, LeaseLost, SpaceUnavailable, MetadataUnavailable,
                       local_checkpoint, locally_verified)

ROOT = Path(DOWNLOAD_DIR) / ".auto-cycle"
ACTIVE = {}
WORKER = None
ADMISSION_LOCK = asyncio.Lock()
WAKE = asyncio.Event()
LEASE_SECONDS = 90
RETRY_SECONDS = 60
HEARTBEAT_SECONDS = 20
DB_DEADLINE = 8
LEASE_MARGIN = 5
NOTICE_TIMEOUT = 8
METADATA_ATTEMPTS = 3
PENDING_STATES = ("queued", "running", "waiting", "review", "paused")
RUNNABLE_STATES = ("queued", "running", "waiting")
TERMINAL_STATES = ("cancelled", "completed", "failed")



class Cancelled(Exception):
    pass


class DumpChanged(Exception):
    pass


class PermanentError(Exception):
    pass


class LeaseGuard:
    def __init__(self, jobs, job, token, expires):
        self.jobs, self.job_id, self.token = jobs, job["_id"], token
        self.generation = job["lease_generation"]
        self.expires = expires
        self.deadline = monotonic() + max(0, expires - time())
        self.lost = False

    def local_check(self):
        if self.lost or time() >= self.expires - LEASE_MARGIN or monotonic() >= self.deadline - LEASE_MARGIN:
            raise LeaseLost("Auto Cycle ownership expired or could not be verified")

    def filter(self):
        self.local_check()
        return {"lease_owner": self.token, "lease_generation": self.generation,
                "lease_until": {"$gt": time() + LEASE_MARGIN}}

    async def verify(self):
        query = {"_id": self.job_id, "status": {"$ne": "cancelled"}, **self.filter()}
        budget = min(DB_DEADLINE, self.deadline - monotonic() - LEASE_MARGIN)
        if budget <= 0:
            raise LeaseLost("Auto Cycle ownership deadline reached")
        row = await asyncio.wait_for(self.jobs.find_one(query, {"_id": 1}), budget)
        if not row:
            self.lost = True
            raise LeaseLost("Auto Cycle ownership changed or task was cancelled")
        self.local_check()

    def renewed(self, expires):
        self.expires = expires
        self.deadline = monotonic() + max(0, expires - time())


def owned_filter(status):
    return status.guard.filter() if status.guard else {}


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
        return await asyncio.wait_for(send_message(job["chat"], text, **topic_kwargs(job.get("topic"))), NOTICE_TIMEOUT)
    except Exception:
        LOGGER.warning("Auto Cycle status message failed for %s", job["_id"][:8])


async def start_cycle(listener, args):
    """Called before the legacy Mirror handler starts any downloader."""
    msg = listener.message
    try:
        if not listener.is_qbit or listener.is_seedr or Config.DISABLE_TORRENTS:
            raise ValueError("Auto Cycle is available only with /qbleech and /qbmirror.")
        dump = auto_cycle_dump() if listener.is_leech else None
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
            "_id": uuid5(NAMESPACE_URL, f"wz-auto-cycle:{TgClient.ID}:{msg.chat.id}:{msg.id}").hex,
            "status": "queued", "created": time(), "stage": "planned",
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
                       bot_pm=bool(getattr(Config, "BOT_PM", False) or listener.user_dict.get("BOT_PM")),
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
            existing = await asyncio.wait_for(jobs.find_one({"chat": job["chat"], "message_id": job["message_id"]}, {"_id": 1}), DB_DEADLINE)
            if existing:
                await notice(job, f"Auto Cycle request already recorded: <code>{existing['_id'][:8]}</code>")
                return
            if not job["sudo"]:
                query = {"status": {"$in": list(PENDING_STATES)}}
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
            try:
                await jobs.insert_one(job)
            except DuplicateKeyError:
                await notice(job, f"Auto Cycle request already recorded: <code>{job['_id'][:8]}</code>")
                return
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

    def __init__(self, job, jobs, guard=None):
        self.job, self.jobs, self.guard = job, jobs, guard
        self.refresh_task = None
        self.refresh_at = 0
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
    def status(self):
        view = getattr(self, "prefetch_status", None)
        return view.status() if view is not None and not self.job.get("batch") else self.phase

    def status_queue_mid(self):
        view = getattr(self, "prefetch_status", None)
        if view is not None and not self.job.get("batch"):
            return view.queue_mid
        return getattr(self, "queue_mid", self.mid)

    def name(self):
        return self.job.get("name", "Torrent")

    def cycle_files(self):
        return f"{len(self.job['done'])}/{self.job['total_files'] or '?'}"

    def batch_values(self):
        batch = self.job.get("batch", [])
        total = sum(f["size"] for f in batch)
        if self.phase == MirrorStatus.STATUS_DOWNLOAD:
            already = sum(f["size"] for f in batch if f["index"] in self.job["done"])
            return min(total, already + self.batch_downloaded), total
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
            return "Paused" if self.job.get("status") == "paused" else "—"
        current, total = self.batch_values()
        return (f"#{self.job.get('batch_number', 1)} · "
                f"{get_readable_file_size(current)} / {get_readable_file_size(total)}"
                + (" · Pause requested" if self.job.get("pause_requested") else ""))

    def pipeline_status_snapshot(self):
        """Describe both independent stages using their *actual* queue tickets.

        A prefetched UP ticket is not an active upload until promotion. Never
        infer an active transfer just from a persisted batch or stale phase.
        These are display-only reads; no MongoDB/qB calls per status refresh.
        """
        next_ = self.job.get("pipeline_next")
        child = getattr(self, "prefetch_status", None)
        if not (getattr(self, "pipeline_queue_ids", ()) or next_ or child):
            return None

        def mid_of(view):
            return getattr(view, "queue_mid", view.mid)

        def position(mid, waiting):
            return next((i for i, key in enumerate(waiting, 1) if key == mid), None)

        def batch_line(view, kind, state, *, ready=False):
            batch = view.job.get("batch", [])
            number = view.job.get("batch_number", 0)
            if not batch and view is self:
                number += 1
            label = f"#{number or 1} · {state}"
            if not batch:
                return label
            total = sum(f["size"] for f in batch)
            if kind == "dl" and ready:
                current = total
            else:
                confirmed = set(view.job.get("done", []))
                current = sum(f["size"] for f in batch if f["index"] in confirmed)
            percent = f" · {100 * current / total:.1f}%" if total else ""
            return f"{label} · {get_readable_file_size(current)} / {get_readable_file_size(total)}{percent}"

        def transfer(view, *, final=False):
            current, total = view.batch_values()
            progress = f"{100 * current / total:.1f}%" if total else "—"
            return {
                "batch": view.job.get("batch_number") or 1,
                "final": final,
                "progress": progress,
                "data": f"{get_readable_file_size(current)} / {get_readable_file_size(total)}",
                "speed": view.speed(),
                "eta": view.eta(),
            }

        def saved_text(doc):
            total = sum(f["size"] for f in doc.get("batch", []))
            return f"#{doc['number']} · Saved ({doc.get('stage', 'planned')}) · {get_readable_file_size(total)}"

        # batch_number is persisted when the current batch is planned or
        # promoted. Count it only after all of its entries are confirmed
        # delivered; an empty current batch means the previous one finished.
        batch = self.job.get("batch", [])
        number = self.job.get("batch_number") or int(bool(batch))
        confirmed = set(self.job.get("done", []))
        batch_finished = bool(batch) and all(f["index"] in confirmed for f in batch)
        completed = max(0, number - int(bool(batch) and not batch_finished))
        rows = []
        # Only the verified eligible-file count can establish that this is
        # the final upload. A dynamic batch size or byte estimate cannot.
        total_files = self.job.get("total_files") or 0
        final_upload = bool(
            batch and not batch_finished and self.job.get("manifest")
            and total_files and not next_ and child is None
            and len(confirmed | {f["index"] for f in batch}) == total_files
        )

        mid = mid_of(self)
        phase = self.phase
        # Only display the actual live transfer metrics. Pending stages still
        # get a short queue/preparation label instead of an idle speed row.
        if mid in non_queued_up and batch:
            if not batch_finished:
                if phase == MirrorStatus.STATUS_UPLOAD:
                    rows.append(("UPLOAD", transfer(self, final=final_upload)))
                else:
                    rows.append(("UL STATE", batch_line(self, "up", f"Preparing ({phase})")))
        elif mid in queued_up and batch and not batch_finished:
            rows.append(("UL QUEUE", batch_line(self, "up", f"Queued · #{position(mid, queued_up)}")))
        elif mid in non_queued_dl:
            if phase == MirrorStatus.STATUS_DOWNLOAD:
                rows.append(("DOWNLOAD", transfer(self)))
            else:
                rows.append(("DL STATE", batch_line(self, "dl", f"Preparing ({phase})")))
        elif mid in queued_dl:
            rows.append(("DL QUEUE", batch_line(self, "dl", f"Queued · #{position(mid, queued_dl)}")))
        elif batch and not batch_finished:
            kind = "up" if self.job.get("stage") in ("downloaded", "uploading") else "dl"
            rows.append(("BATCH STATE", batch_line(self, kind, "Saved checkpoint")))

        if child is not None:
            mid = mid_of(child)
            if mid in non_queued_dl:
                if child.phase == MirrorStatus.STATUS_DOWNLOAD:
                    rows.append(("DOWNLOAD", transfer(child)))
                else:
                    rows.append(("DL STATE", batch_line(child, "dl", f"Preparing ({child.phase})")))
            elif mid in queued_dl:
                rows.append(("DL QUEUE", batch_line(child, "dl", f"Queued · #{position(mid, queued_dl)}")))
            elif mid in queued_up or mid in non_queued_up:
                pos = position(mid, queued_up)
                ready = f"Ready · UL queue #{pos}" if pos is not None else "Ready · starting"
                rows.append(("NEXT BATCH", batch_line(child, "dl", ready, ready=True)))
            elif next_:
                rows.append(("NEXT BATCH", saved_text(next_)))
        elif next_:
            rows.append(("NEXT BATCH", saved_text(next_)))

        if self.job.get("pause_requested"):
            rows.append(("STATE", "Pause requested"))
        return {"completed_batches": completed, "rows": rows}

    def pipeline_status_rows(self):
        """Compact text rows for the private AutoCycle details panel."""
        snapshot = self.pipeline_status_snapshot()
        if snapshot is None:
            return None
        rows = [("BATCHES", f"{snapshot['completed_batches']} uploaded")]
        for label, value in snapshot["rows"]:
            if isinstance(value, dict):
                direction = "UL" if label == "UPLOAD" else "DL"
                state = "Uploading" if label == "UPLOAD" else "Downloading"
                final = " · Final" if value["final"] else ""
                rows.append((f"{direction} BATCH",
                             f"#{value['batch']} · {state}{final} · {value['data']} · {value['progress']}"))
                rows.append((label, f"{value['speed']} · ETA {value['eta']}"))
            else:
                rows.append((label, value))
        return rows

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
        schedule_progress(self)

    def speed(self):
        view = getattr(self, "prefetch_status", None)
        if view is not None and not self.job.get("batch"):
            return view.speed()
        if self.phase == MirrorStatus.STATUS_UPLOAD:
            rate = self.upload_rate if monotonic() - self.last_update < 8 else 0
            return f"{get_readable_file_size(rate)}/s"
        return f"{get_readable_file_size(self.dlspeed)}/s"

    def eta(self):
        view = getattr(self, "prefetch_status", None)
        if view is not None and not self.job.get("batch"):
            return view.eta()
        current, total = self.batch_values()
        if self.phase == MirrorStatus.STATUS_DOWNLOAD:
            rate = self.dlspeed
        elif self.phase == MirrorStatus.STATUS_UPLOAD and monotonic() - self.last_update < 8:
            rate = self.upload_rate * self.source_size / max(1, self.payload_size)
        else:
            return "—"
        if not total or (not rate and current < total):
            return "—"
        return get_readable_time(max(0, total - current) / rate) if rate else get_readable_time(0)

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
    if status.listener.is_cancelled:
        raise Cancelled()
    if status.guard:
        await status.guard.verify()
    elif await status.jobs.find_one({"_id": status.gid(), "status": "cancelled"}, {"_id": 1}):
        raise Cancelled()


async def save(cycle, **fields):
    fields["checkpoint_at"] = time()
    if cycle.guard:
        await cycle.guard.verify()
    result = await cycle.jobs.update_one(
        {"_id": cycle.gid(), "status": {"$ne": "cancelled"}, **owned_filter(cycle)},
        {"$set": fields},
    )
    if not result.matched_count:
        if cycle.guard:
            raise LeaseLost("Auto Cycle checkpoint rejected")
        raise Cancelled()
    cycle.job.update(fields)


async def pause_at_boundary(status):
    """Pause only before a new batch, never cancel a live upload or download."""
    if status.job.get("batch") or (status.job.get("manifest") and
                                   len(status.job["done"]) == status.job["total_files"]):
        return False
    await check_cancel(status)
    row = await asyncio.wait_for(status.jobs.find_one({"_id": status.gid()}, {"pause_requested": 1}), DB_DEADLINE)
    if not row or not row.get("pause_requested"):
        status.job["pause_requested"] = False
        return False
    now = time()
    result = await status.jobs.update_one(
        {"_id": status.gid(), "status": {"$in": list(RUNNABLE_STATES)},
         "pause_requested": True, **owned_filter(status)},
        {"$set": {"status": "paused", "pause_requested": False,
                  "checkpoint_at": now}},
    )
    if not result.matched_count:
        # A simultaneous resume may have withdrawn the request. Never pause
        # based on a stale read; a lost lease is handled by check_cancel.
        await check_cancel(status)
        return False
    status.job.update(status="paused", pause_requested=False, checkpoint_at=now)
    status.phase = MirrorStatus.STATUS_PAUSED
    await publish_progress(status)
    return True


async def commit_entry(status, entry):
    job = status.job
    if entry["index"] in job["done"]:
        return
    await check_cancel(status)
    checkpoint_at = time()
    result = await status.jobs.update_one(
        {"_id": job["_id"], "status": {"$ne": "cancelled"},
         "done": {"$ne": entry["index"]}, **owned_filter(status)},
        {"$addToSet": {"done": entry["index"]}, "$inc": {"completed_bytes": entry["size"]},
         "$set": {"checkpoint_at": checkpoint_at}},
    )
    if not result.matched_count:
        if status.guard:
            await status.guard.verify()
        fresh = await status.jobs.find_one({"_id": job["_id"]})
        if not fresh or fresh.get("status") == "cancelled" or entry["index"] not in fresh.get("done", []):
            raise LeaseLost("Auto Cycle file checkpoint rejected") if status.guard else Cancelled()
        job["done"], job["completed_bytes"] = fresh["done"], fresh["completed_bytes"]
        if "checkpoint_at" in fresh:
            job["checkpoint_at"] = fresh["checkpoint_at"]
    else:
        job["done"].append(entry["index"])
        job["completed_bytes"] += entry["size"]
        job["checkpoint_at"] = checkpoint_at
    status.source_size = status.payload_size = status.part_offset = 0
    await publish_progress(status)


def record_event(status, event):
    job = status.job
    LOGGER.info("Auto Cycle %s job=%s batch=%s stage=%s confirmed=%s/%s bytes=%s",
                event, job["_id"][:8], job.get("batch_number", 0),
                job.get("stage", "unknown"), len(job.get("done", [])),
                job.get("total_files", 0), job.get("completed_bytes", 0))


async def metadata(qb, status, batch_dir):
    job = status.job
    await check_cancel(status)
    status.validate_dump()
    timeout = max(1, int(Config.TORRENT_TIMEOUT or 600))
    registration_deadline = monotonic() + min(60, timeout)
    await qb.add(job, batch_dir)
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        await check_cancel(status)
        status.validate_dump()
        row = await qb.owned(job["_id"], batch_dir)
        if not row and monotonic() >= registration_deadline and not job.get("manifest"):
            if job.get("source", "").lower().startswith(("http://", "https://")) and not job.get("torrent"):
                raise PermanentError("qBittorrent did not register a torrent. Use /leech for ordinary HTTP file links.")
            raise MetadataUnavailable("qBittorrent did not register the cycle torrent.")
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
                               total_files=len(eligible), skipped=skipped, metadata_attempts=0)
                    # Export is optional on qB versions which provide this endpoint.
                    if not job.get("torrent"):
                        try:
                            blob = await qb.request("GET", "torrents/export",
                                                    params={"hash": row["hash"]}, limit=MAX_METADATA)
                            if blob.startswith(b"d") and len(blob) <= MAX_METADATA:
                                await save(status, torrent=blob)
                        except (LeaseLost, Cancelled, asyncio.CancelledError):
                            raise
                        except Exception:
                            LOGGER.info("Auto Cycle will reuse the original torrent source")
                # Private UI convenience only. Index failure never prevents a transfer.
                try:
                    from .manifest_details import remember_manifest
                    await remember_manifest(database, getattr(TgClient, "ID", None), job, files)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOGGER.debug("Auto Cycle details index unavailable (%s)", type(exc).__name__)
                return row, files, piece
        elif row and row.get("state") in ("error", "missingFiles"):
            raise RuntimeError("qBittorrent metadata failed")
        # If an old/incorrect qB build ignored metadata-only mode, stop immediately.
        elif row and row.get("state") in ("downloading", "forcedDL", "stalledDL"):
            await qb.stop(row)
            raise PermanentError("qBittorrent did not stop after metadata; download not allowed.")
        await asyncio.sleep(2)
    raise MetadataUnavailable("Timed out obtaining stopped torrent metadata.")


async def wait_space(status, minimum):
    if disk_usage(ROOT).free < minimum:
        status.phase = MirrorStatus.STATUS_PAUSED
        # Unwind the slot before retrying so ordinary uploads can free space.
        raise SpaceUnavailable("Insufficient free space for the pending batch.")


def fit_pending_batch(status, batch, batch_dir, piece):
    job = status.job
    available = max(0, disk_usage(ROOT).free - reserve_bytes(Config.STORAGE_LIMIT)
                    - getattr(status, "extra_reserve", 0))
    chosen, needed, overhead, scratch = [], 0, 0, 0
    for entry in batch:
        path = safe_path(batch_dir, entry["name"])
        allocated = path.stat().st_blocks * 512 if path.is_file() else 0
        remaining = max(0, entry["size"] - allocated)
        extra = 2 * piece
        workspace = max(scratch, work_space(entry, job["split_size"], job.get("media_split"),
                                            job.get("convert_video")))
        if needed + remaining + overhead + extra + workspace <= available:
            chosen.append(entry)
            needed += remaining
            overhead += extra
            scratch = workspace
    return chosen


async def download(qb, status, row, files, batch, batch_dir, piece):
    job = status.job
    await check_cancel(status)
    status.validate_dump()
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
    await wait_space(status, reserve_bytes(Config.STORAGE_LIMIT) + getattr(status, "extra_reserve", 0) + remaining
                     + 2 * piece * len(batch) + scratch)
    # A wait for disk space can outlive the original torrent or its selection.
    current = await qb.owned(job["_id"], batch_dir)
    if not current or current["hash"] != row["hash"] or current["state"] not in STOPPED:
        raise RuntimeError("Torrent ownership or state changed before download")
    await qb.verify(row["hash"], files, batch)
    await check_cancel(status)
    status.validate_dump()
    await qb.post("torrents/start", hashes=row["hash"])
    indexes = [f["index"] for f in batch]
    started = monotonic()
    last_progress = -1
    previous_bytes = None
    previous_time = monotonic()
    while True:
        await check_cancel(status)
        status.validate_dump()
        status.phase = MirrorStatus.STATUS_DOWNLOAD
        current = await qb.owned(job["_id"], batch_dir)
        if not current or current["hash"] != row["hash"]:
            raise RuntimeError("Auto Cycle torrent disappeared or changed")
        if current.get("state") in ("error", "missingFiles"):
            raise RuntimeError("qBittorrent reported a disk/download error.")
        # Use actual qB transfer counters when a rate sample is zero, not
        # file recheck progress (which can move without network downloads).
        now = monotonic()
        network_bytes = current.get("downloaded_session", current.get("downloaded"))
        rate = max(0, int(current.get("dlspeed", 0) or 0))
        if not rate and network_bytes is not None and previous_bytes is not None and now > previous_time:
            rate = max(0, int((int(network_bytes) - previous_bytes) / (now - previous_time)))
        previous_bytes = int(network_bytes) if network_bytes is not None else None
        previous_time = now
        status.dlspeed = rate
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
            await check_cancel(status)
            for entry in batch:
                path = safe_path(batch_dir, entry["name"])
                if entry["size"] == 0 and not path.exists():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch(exist_ok=True)
                if not path.is_file() or path.stat().st_size != entry["size"]:
                    raise RuntimeError("Selected file missing or wrong size.")
            status.batch_downloaded = sum(f["size"] for f in batch)
            status.dlspeed = 0
            return
        # Stop before the disk reserve is exhausted. qB may have outstanding pieces.
        if disk_usage(ROOT).free < reserve_bytes(Config.STORAGE_LIMIT) + getattr(status, "extra_reserve", 0) + 2 * piece:
            await qb.stop(current)
            raise SpaceUnavailable("Disk reserve reached. Replanning unfinished work.")
        progress = sum(int(float(f["progress"]) * int(f["size"])) for f in rows)
        status.batch_downloaded = progress
        if progress > last_progress:
            started, last_progress = monotonic(), progress
        if monotonic() - started > max(1, int(Config.TORRENT_TIMEOUT or 1800)):
            raise RuntimeError("Torrent batch stalled; will retry.")
        await publish_progress(status)
        await asyncio.sleep(5)


async def publish_progress(status):
    schedule_progress(status)


def schedule_progress(status):
    status = getattr(status, "pipeline_parent", status)
    # Refresh only Auto Cycle panels, and never block a checkpoint or transfer.
    now = monotonic()
    if now - status.refresh_at < 3 or (status.refresh_task and not status.refresh_task.done()):
        return
    status.refresh_at = now
    async def refresh():
        from ... import status_dict
        from ..telegram_helper.message_utils import update_status_message
        for sid in {status.job["chat"], status.job["user_id"]}:
            if sid in status_dict:
                with suppress(Exception):
                    await asyncio.wait_for(update_status_message(sid), NOTICE_TIMEOUT)
    status.refresh_task = asyncio.create_task(refresh())
    def consume(task):
        if not task.cancelled():
            with suppress(Exception):
                task.result()
    status.refresh_task.add_done_callback(consume)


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


async def clear_payload(qb, status, batch_dir):
    if status.guard:
        await status.guard.verify()
    await qb.detach(status.gid(), batch_dir)
    if batch_dir.exists():
        await asyncio.to_thread(rmtree, batch_dir)


async def finish_job(qb, status, root, batch_dir):
    # Durable completion precedes cleanup and notification.
    await save(status, status="completed", stage="completed", batch=[], verified=None,
               finished_at=time(), completion_pending=True, completion_next_page=0,
               retry_at=0)
    record_event(status, "completed")
    await clear_payload(qb, status, batch_dir)
    if root.exists():
        await asyncio.to_thread(rmtree, root)
    return True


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
    await check_cancel(status)
    if await pause_at_boundary(status):
        return True
    status.validate_dump()
    # Reconcile before metadata or a DL queue slot. A crash after remote
    # confirmation but before the separate job checkpoint must not redownload.
    if receipts is not None and job.get("kind"):
        reconciler = Uploads(job, receipts, scratch)
        reconciler.status = status
        for entry in job.get("batch", []):
            if entry["index"] not in job["done"] and await reconciler.delivered(entry):
                await commit_entry(status, entry)
                record_event(status, "receipt-reconciled")
    if job.get("manifest") and len(job["done"]) == job["total_files"]:
        return await finish_job(qb, status, root, batch_dir)
    done = set(job["done"]) | set(job.get("skipped", []))
    stored_batch = job.get("batch", [])
    batch = [f for f in stored_batch if f["index"] not in done]
    if stored_batch and not batch:
        await clear_payload(qb, status, batch_dir)
        await save(status, batch=[], verified=None, stage="planned")
        return False
    verified = locally_verified(root, batch_dir, batch, job.get("verified"))
    status.phase = MirrorStatus.STATUS_PAUSED
    files = []
    # Conversion needs the torrent manifest for filename collision handling.
    if not verified or job.get("convert_video"):
        async with slot(status, "dl"):
            status.phase = MirrorStatus.STATUS_METADATA
            status.batch_downloaded = 0
            row, files, piece = await metadata(qb, status, batch_dir)
            done = set(job["done"]) | set(job["skipped"])
            if len(done) == len(files):
                return await finish_job(qb, status, root, batch_dir)
            if stored_batch:
                if "batch_number" not in job:
                    await save(status, batch_number=1)
                batch = [f for f in stored_batch if f["index"] not in done]
                if not verified:
                    fitted = fit_pending_batch(status, batch, batch_dir, piece)
                    if not fitted:
                        raise SpaceUnavailable("No pending file fits currently available disk space.")
                    if fitted != batch:
                        batch = fitted
                        await save(status, batch=batch, verified=None, stage="planned")
                        record_event(status, "replanned")
            else:
                if await pause_at_boundary(status):
                    return True
                batch = plan_batch(files, done, disk_usage(ROOT).free,
                                   reserve_bytes(Config.STORAGE_LIMIT), job["cap"],
                                   job["max_files"], piece, job["split_size"],
                                   job.get("media_split"), job.get("convert_video"))
                if not batch:
                    raise SpaceUnavailable("No pending file fits currently available disk space.")
                await save(status, batch=batch, batch_number=job.get("batch_number", 0) + 1,
                           verified=None, stage="planned")
            if not verified:
                await save(status, stage="downloading")
                record_event(status, "download-start")
                await download(qb, status, row, files, batch, batch_dir, piece)
                await save(status, stage="downloaded", verified=local_checkpoint(root, batch_dir, batch))
                record_event(status, "download-verified")
            status.handoff = Config.QUEUE_FCFS and Config.QUEUE_ALL > 0
    else:
        LOGGER.info("Auto Cycle job=%s batch=%s reusing verified local payload",
                    job["_id"][:8], job.get("batch_number", 1))
    async with slot(status, "up"):
        await upload_batch(status, receipts, batch_dir, scratch, batch, files)
    if len(job["done"]) == job["total_files"]:
        return await finish_job(qb, status, root, batch_dir)
    await clear_payload(qb, status, batch_dir)
    await save(status, batch=[], verified=None, stage="planned", retry_count=0)
    record_event(status, "batch-completed")
    return False


async def upload_batch(status, receipts, batch_dir, scratch, batch, files):
    """Existing batch delivery, shared by sequential and pipeline runners."""
    job = status.job
    await save(status, stage="uploading")
    record_event(status, "upload-start")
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
    async def upload_single(entry):
        await check_cancel(status)
        status.validate_dump()
        path = safe_path(batch_dir, entry["name"])
        reserve = reserve_bytes(Config.STORAGE_LIMIT)
        if rule:
            await wait_space(status, reserve + work_space(
                entry, job["split_size"], job.get("media_split"), rule))
        # Existing jobs predate the option and used smart conversion.
        async with prepare_video(entry, path, scratch, rule, names, reserve, status,
                                 reencode=job.get("mp4_reencode", True)) as (item, payload):
            await check_cancel(status)
            status.validate_dump()
            if rule and disk_usage(ROOT).free < reserve:
                raise RuntimeError("Insufficient free space after conversion.")
            if rule:
                # Do not mix receipts for converted and original files after a retry.
                identity = [entry["index"], item["name"], item["size"]]
                previous = job.get("upload_identity")
                if previous and previous[0] == entry["index"] and previous != identity:
                    raise ReviewRequired(f"{job['_id']}:plan:{entry['index']}", "Conversion output changed during recovery; existing receipts cannot be mixed")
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
            await commit_entry(status, entry)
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
        await commit_entry(status, entry)
    await flush_photos()


def check_saved_dump(job):
    if job["is_leech"] and job.get("destinations") != [auto_cycle_dump()]:
        raise ValueError("Saved dump differs from AUTO_CYCLE_DUMP_CHAT. Restore the original single dump or cancel this job.")


async def process(job, jobs, receipts, guard=None):
    status = CycleStatus(job, jobs, guard)
    async with task_dict_lock:
        ACTIVE[job["_id"]] = status
        task_dict[status.mid] = status
    status.runner = asyncio.current_task()
    retry = None
    try:
        async with Qbit.session_context() as session:
            qb = Qbit(session)
            if await pause_at_boundary(status):
                return
            status.validate_dump()
            try:
                await qb.check_version()
            except ValueError as exc:
                raise DumpChanged(str(exc)) from exc
            # Jobs admitted before PM support did not have a saved preference.
            # Snapshot their current effective setting once, before recovery.
            pm_upgrade = {}
            if job.get("kind") == "telegram" and "bot_pm" not in job:
                from ... import user_data
                pm_upgrade["bot_pm"] = bool(getattr(Config, "BOT_PM", False)
                    or user_data.get(job["user_id"], {}).get("BOT_PM"))
            await save(status, status="running", retry_at=0, retry_dump_at=0, **pm_upgrade)
            while True:
                await check_cancel(status)
                if (getattr(Config, "AUTO_CYCLE_PIPELINE", False)
                        or job.get("pipeline_next") or job.get("pipeline_slot") == "payload-next"):
                    from .pipeline import run_pipeline
                    finished = await run_pipeline(qb, status, receipts)
                else:
                    finished = await run_cycle(qb, status, receipts)
                if finished:
                    break
                await save(status, retry_count=0)
    except (Cancelled, asyncio.CancelledError):
        if not status.listener.is_cancelled:
            raise
    except LeaseLost:
        raise
    except Exception as exc:
        # A DB write might have succeeded even if its response was lost.
        if guard:
            await guard.verify()
        fresh = await jobs.find_one({"_id": job["_id"]})
        if not fresh or fresh.get("status") == "cancelled":
            status.listener.is_cancelled = True
        elif fresh.get("status") == "completed":
            job.update(fresh)
        else:
            job.update(fresh)
            detail = str(exc)[:500]
            fields = {"error": detail, "error_type": type(exc).__name__, "retry_at": time() + RETRY_SECONDS,
                      "last_warning": detail, "status": "waiting",
                      "retry_count": job.get("retry_count", 0) + 1}
            if isinstance(exc, ReviewRequired):
                fields.update(status="review", review_key=exc.key)
            elif isinstance(exc, MetadataUnavailable):
                attempts = job.get("metadata_attempts", 0) + 1
                fields["metadata_attempts"] = attempts
                if not job.get("manifest") and attempts >= METADATA_ATTEMPTS:
                    fields["status"] = "failed"
            elif isinstance(exc, (PermanentError, ValueError)):
                fields["status"] = "failed"
            previous = job.get("last_warning")
            await save(status, **fields)
            record_event(status, fields["status"])
            LOGGER.warning("Auto Cycle job=%s stage=%s error=%s",
                           job["_id"][:8], job.get("stage"), type(exc).__name__)
            if previous != detail or fields["status"] != "waiting":
                label = {"waiting": "WAITING", "review": "REVIEW REQUIRED", "failed": "STOPPED"}[fields["status"]]
                extra = ("\nRetrying in 60 seconds." if fields["status"] == "waiting" else "")
                if fields["status"] == "review":
                    from ..telegram_helper.bot_commands import BotCommands
                    parts = exc.key.split(":")
                    if len(parts) == 5 and parts[1] == "tg":
                        extra = (f"\nCheck the dump first. Then use <code>/{BotCommands.AutoCycleResolveCommand} "
                                 f"{job['_id'][:8]} {parts[2]} {parts[3]} MESSAGE_ID|retry {parts[4]}</code>."
                                 "\nUse retry only if you have verified that no message was delivered.")
                    else:
                        extra = "\nExisting receipt layout cannot be safely replayed. Review the saved uploads before cancelling."
                retry = (f"<b>[ MONARCH // CLOUD ]</b>\n<b>AUTO CYCLE {label}</b>\n"
                         f"<code>{job['_id'][:8]}</code>\n{escape(detail[:300])}{extra}")
    finally:
        if status.refresh_task:
            status.refresh_task.cancel()
        # Never touch payloads or the torrent after losing ownership.
        async def cleanup():
            if guard:
                query = {"_id": job["_id"], **guard.filter()}
                if not await jobs.find_one(query, {"_id": 1}):
                    return
            async with Qbit.session_context() as session:
                qb = Qbit(session)
                folder = folder_for(job) / "payload"
                if job.get("pipeline_slot") or job.get("pipeline_next"):
                    from .pipeline import detach_owned
                    await detach_owned(qb, job)
                else:
                    await qb.detach(job["_id"], folder)
                if status.listener.is_cancelled or job.get("status") in TERMINAL_STATES:
                    if folder.parent.exists():
                        await asyncio.to_thread(rmtree, folder.parent)
        try:
            await asyncio.wait_for(cleanup(), 8)
        except Exception:
            LOGGER.warning("Auto Cycle deferred cleanup job=%s", job["_id"][:8])
        status.phase = MirrorStatus.STATUS_PAUSED
        async with task_dict_lock:
            ACTIVE.pop(job["_id"], None)
            if status.listener.is_cancelled or job.get("status") in TERMINAL_STATES:
                if task_dict.get(status.mid) is status:
                    task_dict.pop(status.mid, None)
            empty = not task_dict
        if empty and not intervals.get("stopAll") and intervals.get("status"):
            from ..telegram_helper.message_utils import delete_status
            for timer in list(intervals["status"].values()):
                timer.cancel()
            intervals["status"].clear()
            with suppress(Exception):
                await asyncio.wait_for(delete_status(), NOTICE_TIMEOUT)
        if status.listener.is_cancelled:
            await notice(job, f"<b>[ MONARCH // CLOUD ]</b>\n<b>AUTO CYCLE CANCELLED</b>\n<code>{job['_id'][:8]}</code>")
    if retry:
        await notice(job, retry)


async def deliver_completion(job, jobs, receipts, guard):
    status = CycleStatus(job, jobs, guard)
    try:
        async for i, page in enumerate_async(completion_pages(job, receipts)):
            if i < job.get("completion_next_page", 0):
                continue
            await guard.verify()
            result = await notice(job, page)
            if result is None or isinstance(result, str):
                raise RuntimeError("Telegram did not confirm completion notification")
            await save(status, completion_next_page=i + 1)
        await save(status, completion_pending=False, retry_at=0)
        await asyncio.wait_for(delete_cycle_source(job), NOTICE_TIMEOUT)
    except (LeaseLost, asyncio.CancelledError):
        raise
    except Exception:
        LOGGER.warning("Auto Cycle completion notification deferred job=%s", job["_id"][:8])
        if job.get("completion_pending"):
            await save(status, retry_at=time() + RETRY_SECONDS)


async def enumerate_async(iterator):
    i = 0
    async for item in iterator:
        yield i, item
        i += 1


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



async def heartbeat(jobs, token, task, guard):
    delay = HEARTBEAT_SECONDS
    while not task.done():
        await asyncio.sleep(delay)
        if task.done():
            return
        try:
            guard.local_check()
            expires = time() + LEASE_SECONDS
            budget = min(DB_DEADLINE, guard.deadline - monotonic() - LEASE_MARGIN)
            if budget <= 0:
                raise LeaseLost("lease renewal deadline")
            result = await asyncio.wait_for(jobs.update_one(
                {"_id": "lease", "owner": token, "expires": {"$gt": time()}},
                {"$set": {"expires": expires}}), budget)
            if not result.matched_count:
                raise LeaseLost("global lease replaced")
            result = await asyncio.wait_for(jobs.update_one(
                {"_id": guard.job_id, **guard.filter()},
                {"$set": {"lease_until": expires}}), budget)
            if not result.matched_count:
                raise LeaseLost("job lease replaced")
            guard.renewed(expires)
            delay = HEARTBEAT_SECONDS
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            remaining = min(guard.expires - time(), guard.deadline - monotonic())
            if isinstance(exc, LeaseLost) or remaining <= LEASE_MARGIN + 1:
                guard.lost = True
                LOGGER.warning("Auto Cycle lease lost job=%s reason=%s", guard.job_id[:8], str(exc)[:200])
                task.cancel()
                return
            LOGGER.warning("Auto Cycle lease heartbeat retry job=%s reason=%s remaining=%.1fs",
                           guard.job_id[:8], type(exc).__name__, remaining)
            delay = min(2, max(.1, remaining - LEASE_MARGIN - .5))


def due_query(now):
    return {"$and": [
        {"$or": [{"status": {"$in": list(RUNNABLE_STATES)}},
                 {"status": "completed", "completion_pending": True}]},
        *[{"$or": [{field: {"$exists": False}}, {field: {"$lte": now}}]}
          for field in ("retry_at", "retry_dump_at", "lease_until")],
    ]}


async def sync_placeholders(jobs):
    known = set()
    async for row in jobs.find({"status": {"$in": list(PENDING_STATES)}}, {"torrent": 0}):
        known.add(row["_id"])
        if row["_id"] in ACTIVE:
            continue
        queued = CycleStatus(row, jobs)
        queued.phase = MirrorStatus.STATUS_QUEUEDL if row["status"] == "queued" else MirrorStatus.STATUS_PAUSED
        async with task_dict_lock:
            if row["_id"] not in ACTIVE:
                task_dict[queued.mid] = queued
    async with task_dict_lock:
        for mid, status in list(task_dict.items()):
            if isinstance(status, CycleStatus) and status.gid() not in ACTIVE and status.gid() not in known:
                task_dict.pop(mid, None)


async def terminal_cleanup(jobs):
    if ROOT.exists() and not ROOT.is_symlink():
        for path in ROOT.iterdir():
            if not path.is_dir() or path.is_symlink():
                continue
            row = await jobs.find_one({"_id": path.name, "status": {"$in": list(TERMINAL_STATES)},
                                       "$or": [{"lease_until": {"$exists": False}}, {"lease_until": {"$lte": time()}}]})
            if row:
                async with Qbit.session_context() as session:
                    qb = Qbit(session)
                    if row.get("pipeline_slot") or row.get("pipeline_next"):
                        from .pipeline import detach_owned
                        await detach_owned(qb, row)
                    else:
                        await qb.detach(path.name, path / "payload")
                await asyncio.to_thread(rmtree, path)
                return


async def worker():
    token = uuid4().hex
    while not intervals.get("stopAll"):
        jobs = job = guard = child = pulse = None
        acquired = False
        try:
            jobs, receipts = collections()
            WAKE.clear()
            await asyncio.wait_for(sync_placeholders(jobs), DB_DEADLINE)
            try:
                lease = await asyncio.wait_for(jobs.find_one_and_update(
                    {"_id": "lease", "$or": [{"expires": {"$lte": time()}}, {"owner": token}]},
                    {"$set": {"owner": token, "expires": time() + LEASE_SECONDS}},
                    upsert=True, return_document=ReturnDocument.AFTER), DB_DEADLINE)
                acquired = bool(lease and lease.get("owner") == token)
            except DuplicateKeyError:
                acquired = False
            if acquired:
                with suppress(Exception):
                    await asyncio.wait_for(terminal_cleanup(jobs), 8)
                if lease["expires"] <= time() + LEASE_MARGIN:
                    raise LeaseLost("Global lease expired before claim")
                # Atomic claim; delayed jobs do not monopolize the worker.
                job = await asyncio.wait_for(jobs.find_one_and_update(
                    due_query(time()), {"$set": {"lease_owner": token, "lease_until": lease["expires"]},
                                        "$inc": {"lease_generation": 1}},
                    sort=[("created", 1)], return_document=ReturnDocument.AFTER), DB_DEADLINE)
                if job:
                    guard = LeaseGuard(jobs, job, token, lease["expires"])
                    handler = deliver_completion if job["status"] == "completed" else process
                    child = asyncio.create_task(handler(job, jobs, receipts, guard))
                    pulse = asyncio.create_task(heartbeat(jobs, token, child, guard))
                    try:
                        await child
                    except asyncio.CancelledError:
                        if asyncio.current_task().cancelling() or intervals.get("stopAll"):
                            raise
                        LOGGER.warning("Auto Cycle interrupted job=%s stage=%s batch=%s confirmed=%s; checkpoints retained",
                                       job["_id"][:8], job.get("stage"), job.get("batch_number"), len(job.get("done", [])))
                    except Exception:
                        LOGGER.exception("Auto Cycle interrupted job=%s stage=%s; checkpoints retained",
                                         job["_id"][:8], job.get("stage"))
                        if not guard.lost:
                            with suppress(Exception):
                                await asyncio.wait_for(jobs.update_one(
                                    {"_id": job["_id"], **guard.filter()},
                                    {"$set": {"retry_at": time() + RETRY_SECONDS}}), DB_DEADLINE)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning("Auto Cycle worker unavailable: %s", type(exc).__name__)
        finally:
            if child and not child.done():
                child.cancel()
                await asyncio.wait({child}, timeout=8)
            if pulse:
                pulse.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await pulse
            # If a child did not finish cancellation, let leases expire instead.
            if acquired and jobs is not None and (not child or child.done()):
                if guard and not guard.lost:
                    with suppress(Exception):
                        await asyncio.wait_for(jobs.update_one(
                            {"_id": guard.job_id, "lease_owner": token, "lease_generation": guard.generation},
                            {"$unset": {"lease_owner": "", "lease_until": ""}}), DB_DEADLINE)
                with suppress(Exception):
                    await asyncio.wait_for(jobs.delete_one({"_id": "lease", "owner": token}), DB_DEADLINE)
        if child and not child.done():
            # A non-cooperative child must not overlap new work in this process.
            await asyncio.wait({child})
        if not job:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(WAKE.wait(), 10)
        else:
            await asyncio.sleep(1)


def ensure_worker():
    global WORKER
    WAKE.set()
    if Config.DATABASE_URL and not Config.DISABLE_TORRENTS and (
        WORKER is None or WORKER.done()
    ):
        WORKER = asyncio.create_task(worker())


async def stop_worker(timeout=10):
    global WORKER
    if WORKER:
        WORKER.cancel()
        done, _ = await asyncio.wait({WORKER}, timeout=timeout)
        if done:
            with suppress(asyncio.CancelledError, Exception):
                WORKER.result()
            WORKER = None
        else:
            LOGGER.warning("Auto Cycle shutdown deadline reached; leases will expire")


async def cancel_persisted(gid, message):
    """Cancel a queued/waiting job even if it has no in-memory status yet."""
    if len(gid) < 8 or len(gid) > 32 or any(c not in "0123456789abcdef" for c in gid):
        return False
    try:
        jobs, _ = collections()
        matches = [row async for row in jobs.find(
            {"_id": {"$regex": "^" + gid}, "status": {"$in": [*PENDING_STATES, "failed"]}}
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


async def resolve_review(_, message):
    """Explicit operator reconciliation; never automatically replay an uncertain RPC."""
    args = (message.text or "").split()
    from ..telegram_helper.bot_commands import BotCommands
    usage = f"/{BotCommands.AutoCycleResolveCommand} JOB_ID FILE_INDEX PART MESSAGE_ID|retry [DEST_INDEX]"
    if len(args) not in (5, 6):
        await send_message(message, f"<code>{usage}</code>\nUse retry only after checking the dump for an existing delivery.")
        return
    gid = args[1].lower()
    if not 8 <= len(gid) <= 32 or any(c not in "0123456789abcdef" for c in gid):
        await send_message(message, "Invalid Auto Cycle job ID.")
        return
    try:
        index, part = int(args[2]), int(args[3])
        dest_index = int(args[5]) if len(args) == 6 else 0
        action = args[4].lower()
        message_id = None if action == "retry" else int(action)
        if min(index, part, dest_index) < 0 or (message_id is not None and message_id <= 0):
            raise ValueError
    except ValueError:
        await send_message(message, f"<code>{usage}</code>")
        return
    jobs = receipts = job = None
    token = uuid4().hex
    claimed = False
    try:
        jobs, receipts = collections()
        rows = [row async for row in jobs.find(
            {"_id": {"$regex": "^" + gid}, "status": "review"}).limit(2)]
        if len(rows) != 1:
            raise ValueError("No unique Auto Cycle job awaiting review.")
        job = rows[0]
        uid = (message.from_user or message.sender_chat).id
        if uid != job["user_id"] and uid != Config.OWNER_ID and not await CustomFilters.sudo("", message):
            raise ValueError("This task is not for you.")
        key = f"{job['_id']}:tg:{index}:{part}:{dest_index}"
        if job.get("review_key") != key or job["kind"] != "telegram":
            raise ValueError("Use the exact receipt shown in the review notification.")
        if dest_index >= len(job["destinations"]):
            raise ValueError("Invalid saved destination.")
        claim = await jobs.find_one_and_update(
            {"_id": job["_id"], "status": "review", "review_key": key,
             "$or": [{"lease_until": {"$exists": False}}, {"lease_until": {"$lte": time()}}]},
            {"$set": {"lease_owner": token, "lease_until": time() + LEASE_SECONDS},
             "$inc": {"lease_generation": 1}}, return_document=ReturnDocument.AFTER)
        if not claim:
            raise ValueError("Job is still releasing its previous lease. Try again shortly.")
        claimed = True
        row = await receipts.find_one({"_id": key})
        if row and row.get("state") in ("confirmed", "retry") and row.get("resolved_by") == uid:
            result = await jobs.update_one({"_id": job["_id"], "status": "review", "lease_owner": token},
                {"$set": {"status": "queued", "retry_at": 0, "retry_dump_at": 0, "review_key": None}})
            ensure_worker()
            await send_message(message, "Previously reconciled receipt; Auto Cycle queued.")
            return
        if not row or row.get("state") not in ("sending", "album_pending"):
            raise ValueError("Receipt is no longer awaiting reconciliation.")
        if row["state"] == "album_pending":
            journal = await receipts.find_one({"_id": row.get("album_key")})
            if not journal or journal.get("state") != "album_sending":
                raise ValueError("Album no longer has an uncertain delivery.")
        fields = {"state": "retry", "generation": claim["lease_generation"],
                  "resolved_by": uid, "resolved_at": time()}
        if message_id is not None:
            dest = job["destinations"][dest_index]
            remote = await asyncio.wait_for(TgClient.bot.get_messages(dest["chat"], message_id), NOTICE_TIMEOUT)
            if not remote or getattr(remote, "empty", True) or not getattr(remote, "media", None):
                raise ValueError("The specified media message was not found in the saved dump.")
            if dest.get("topic") and getattr(remote, "message_thread_id", None) != dest["topic"]:
                raise ValueError("Message does not belong to the saved dump topic.")
            duplicate = await receipts.find_one({"job": job["_id"], "state": "confirmed",
                                                 "chat": dest["chat"], "message_id": message_id,
                                                 "_id": {"$ne": key}})
            if duplicate:
                raise ValueError("That message ID is already confirmed for another part.")
            media = (getattr(remote, "document", None) or getattr(remote, "video", None)
                     or getattr(remote, "audio", None) or getattr(remote, "animation", None))
            fields.update(state="confirmed", chat=dest["chat"], message_id=message_id,
                          name=getattr(media, "file_name", None) or row.get("name"),
                          link=getattr(remote, "link", None), file_index=index, part=part)
        if not await jobs.find_one({"_id": job["_id"], "status": "review", "lease_owner": token,
                                    "lease_until": {"$gt": time() + LEASE_MARGIN}}, {"_id": 1}):
            raise ValueError("Review lease expired; please try again.")
        result = await receipts.update_one({"_id": key, "state": row["state"]}, {"$set": fields})
        if not result.matched_count:
            raise ValueError("Receipt changed during review.")
        result = await jobs.update_one({"_id": job["_id"], "status": "review", "lease_owner": token},
                                       {"$set": {"status": "queued", "retry_at": 0, "retry_dump_at": 0,
                                                 "last_warning": "", "review_key": None}})
        if result.matched_count:
            ensure_worker()
            await send_message(message, f"Receipt reconciled. Auto Cycle queued: <code>{job['_id'][:8]}</code>")
    except ValueError as exc:
        await send_message(message, escape(str(exc)))
    except Exception:
        LOGGER.exception("Auto Cycle receipt reconciliation failed")
        await send_message(message, "Receipt reconciliation failed; check logs before retrying.")
    finally:
        if claimed:
            with suppress(Exception):
                await asyncio.wait_for(jobs.update_one({"_id": job["_id"], "lease_owner": token},
                    {"$unset": {"lease_owner": "", "lease_until": ""}}), DB_DEADLINE)
            WAKE.set()
