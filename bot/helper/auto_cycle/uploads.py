"""Stream files individually, including the staging phase of photo albums."""
import asyncio
import hashlib
import json
from tempfile import TemporaryDirectory
from pathlib import Path, PurePosixPath
from threading import Event
from contextlib import suppress

from pyrogram.errors import FloodWait, BadRequest
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from ...core.config_manager import BinConfig
from ...core.tg_client import TgClient
from ..mirror_leech_utils.gdrive_utils.helper import GoogleDriveHelper
from .planner import part_count, write_part, conversion_target
from .recovery import ReviewRequired, LeaseLost, split_layout, digest_file


async def flood_retry(fn, before_attempt=None, rejected=None, **kwargs):
    while True:
        if before_attempt:
            await before_attempt()
        try:
            return await fn(**kwargs)
        except FloodWait as exc:
            if rejected:
                await rejected()
            await asyncio.sleep(exc.value + 1)


class Uploads:
    def __init__(self, job, receipts, temp_dir):
        self.job = job
        self.receipts = receipts
        self.temp_dir = temp_dir
        self.drive = None
        self.status = None

    def key(self, suffix):
        return f'{self.job["_id"]}:{suffix}'

    async def owned(self):
        guard = getattr(self.status, "guard", None)
        if guard is not None:
            await guard.verify()
        if self.status and getattr(getattr(self.status, "listener", None), "is_cancelled", False):
            raise asyncio.CancelledError()

    async def record(self, key, **fields):
        await self.owned()
        guard = getattr(self.status, "guard", None)
        query = {"_id": key}
        if guard is not None:
            # Do not let a superseded worker overwrite newer receipts. A
            # previously confirmed delivery is immutable across later attempts.
            query["$or"] = [
                {"generation": {"$exists": False}},
                {"generation": {"$lte": guard.generation}},
            ]
            if fields.get("state") != "confirmed":
                query["state"] = {"$ne": "confirmed"}
            fields["generation"] = guard.generation
        try:
            await self.receipts.update_one(
                query, {"$set": {"job": self.job["_id"], **fields}}, upsert=True
            )
        except Exception as exc:
            # A conflicting unique _id means a different owner/state won.
            if type(exc).__name__ == "DuplicateKeyError":
                raise LeaseLost("Auto Cycle receipt ownership changed") from exc
            raise

    async def copy_to_pm(self, key, receipt):
        """Copy an already-confirmed dump delivery, without reuploading bytes.

        PM is optional, so its journal states deliberately do not participate
        in the primary delivery, completion list, or review/retry decisions.
        Never replay an ambiguous PM RPC after a restart.
        """
        if not self.job.get("bot_pm") or self.job.get("kind") != "telegram":
            return
        user_id = self.job.get("user_id")
        destinations = self.job.get("destinations", [])
        if (not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0
                or len(destinations) != 1
                or receipt.get("state") != "confirmed"
                or receipt.get("chat") != destinations[0]["chat"]
                or not receipt.get("message_id")):
            return
        from ... import LOGGER

        album_key = receipt.get("album_key")
        try:
            await self.owned()
            if self.status:
                self.status.validate_dump()
            source = receipt
            count = 1
            if album_key:
                journal = await asyncio.wait_for(self.receipts.find_one({"_id": album_key}), 8)
                if journal and journal.get("state") == "album_rejected":
                    # Legacy single-file fallback kept the pending album_key.
                    album_key = None
                else:
                    items = journal.get("items", []) if journal and journal.get("state") == "album_confirmed" else []
                    if (len(items) < 2 or not any(item.get("key") == key and
                            item.get("message_id") == receipt["message_id"] for item in items)
                            or any(item.get("chat") != receipt["chat"] or
                                   item.get("state") != "confirmed" or not item.get("message_id")
                                   for item in items)):
                        LOGGER.warning("Auto Cycle PM album receipt unavailable job=%s", self.job["_id"][:8])
                        return
                    source, count = items[0], len(items)
            pm_key = self.key("pm:" + (album_key or key).split(":", 1)[1])
            old = await asyncio.wait_for(self.receipts.find_one({"_id": pm_key}), 8)
            if old:
                return

            # Durable intent before any RPC: a crash cannot produce a second copy.
            await asyncio.wait_for(self.record(pm_key, state="pm_sending",
                chat=user_id, source_chat=source["chat"], source_message_id=source["message_id"]), 8)
            kwargs = dict(chat_id=user_id, from_chat_id=source["chat"],
                          message_id=source["message_id"], disable_notification=True)
            if count > 1:
                from ..mirror_leech_utils.upload_utils.photo_albums import confirmed_group
                sent = await asyncio.wait_for(flood_retry(TgClient.bot.copy_media_group,
                    before_attempt=self.owned, **kwargs), 20)
                ids = [msg.id for msg in confirmed_group(sent, count)]
            else:
                sent = await asyncio.wait_for(flood_retry(TgClient.bot.copy_message,
                    before_attempt=self.owned, **kwargs), 20)
                if not sent or not getattr(sent, "id", None):
                    raise RuntimeError("Telegram did not confirm PM copy")
                ids = [sent.id]
            await asyncio.wait_for(self.record(pm_key, state="pm_confirmed", message_ids=ids), 8)
        except (LeaseLost, asyncio.CancelledError):
            raise
        except Exception as exc:
            # Keep an uncertain send intent intact. A blocked bot, PM FloodWait,
            # or a failed copy must not pause/re-download the successful dump.
            LOGGER.warning("Auto Cycle Bot PM copy unavailable job=%s (%s); dump remains confirmed",
                           self.job["_id"][:8], type(exc).__name__)

    async def ensure_plan(self, index, plan):
        key = self.key(f"plan:{index}")
        old = await self.receipts.find_one({"_id": key})
        if old and old.get("plan") != plan:
            raise ReviewRequired(key, "Upload layout changed; existing receipts cannot be mixed")
        if not old:
            await self.record(key, state="delivery_plan", plan=plan)

    async def delivered(self, entry):
        """Reconcile *all* expected receipts before allocating download bytes."""
        index = entry["index"]
        kind = self.job.get("kind")
        if kind in ("rclone", "gdrive"):
            prefix = "rc" if kind == "rclone" else "gd"
            row = await self.receipts.find_one({"_id": self.key(f"{prefix}:{index}")})
            return bool(row and row.get("state") == "confirmed")
        if kind != "telegram":
            return False
        plan = await self.receipts.find_one({"_id": self.key(f"plan:{index}")})
        if plan:
            count = plan["plan"]["count"]
        else:
            # Older jobs lack a part manifest. Infer only a provably fixed
            # layout; conversion and media segmentation may change the count.
            size = entry["size"]
            identity = self.job.get("upload_identity")
            if conversion_target(entry["name"], self.job.get("convert_video")):
                if not identity or identity[0] != index:
                    return False
                size = identity[2]
            split, count = split_layout(size, self.job["split_size"], self.job.get("equal_splits"))
            if count > 1 and self.job.get("media_split") and not self.job.get("as_doc"):
                return False
            # The legacy binary equal-split formula is deterministic. If all
            # of those old parts were confirmed, no newer layout is needed.
            old_count = part_count(size, self.job["split_size"])
            if old_count > 1 and self.job.get("equal_splits"):
                old_split = size // old_count + size % old_count
                count = part_count(size, old_split)
        # Don't stop at the first missing part: another part may be ambiguous.
        # Bound the list to the actual (usually small) part count.
        complete = True
        for part in range(count):
            for n, dest in enumerate(self.job["destinations"]):
                row = await self.telegram_receipt(self.key(f"tg:{index}:{part}:{n}"))
                if not row or row.get("state") != "confirmed":
                    complete = False
                    # Sequential recipients/parts cannot legitimately be complete
                    # beyond a never-started part; avoid giant missing scans.
                    if row is None:
                        return False
                elif row.get("chat") != dest["chat"] or not row.get("message_id"):
                    raise ReviewRequired(self.key(f"tg:{index}:{part}:{n}"), "Receipt destination mismatch")
                elif n == 0:
                    await self.copy_to_pm(self.key(f"tg:{index}:{part}:{n}"), row)
        return complete

    async def upload(self, entry, source):
        if self.job["kind"] == "telegram":
            await self.telegram(entry, source)
        elif self.job["kind"] == "rclone":
            await self.rclone(entry, source)
        else:
            await self.gdrive(entry, source)

    async def telegram_receipt(self, key):
        receipt = await self.receipts.find_one({"_id": key})
        # Resolve partial DB writes after a confirmed album. A single durable
        # journal contains every message ID before any file can be marked done.
        if receipt and receipt.get("state") == "album_pending":
            journal = await self.receipts.find_one({"_id": receipt["album_key"]})
            if journal and journal.get("state") == "album_confirmed":
                data = next((r for r in journal["items"] if r["key"] == key), None)
                if data:
                    fields = {k: v for k, v in data.items() if k != "key"}
                    fields["album_key"] = receipt["album_key"]
                    await self.record(key, **fields)
                    return fields
            if journal and journal.get("state") == "album_sending":
                raise ReviewRequired(key, "Album delivery was interrupted before confirmation")
        if receipt and receipt.get("state") == "sending":
            raise ReviewRequired(key)
        return receipt

    async def telegram_album(self, items):
        from pyrogram.errors import BadRequest
        from .telegram import send_album
        from ..mirror_leech_utils.upload_utils.photo_albums import confirmed_group, PhotoRepairError

        pending = []
        for entry, source in items:
            key = self.key(f"tg:{entry['index']}:0:0")
            receipt = await self.telegram_receipt(key)
            if not receipt or receipt.get("state") != "confirmed":
                split, count = split_layout(entry["size"], self.job["split_size"], self.job.get("equal_splits"))
                if count != 1:
                    raise ValueError("Photo album entry exceeds its upload split limit")
                await self.ensure_plan(entry["index"], {
                    "name": entry["name"], "size": entry["size"],
                    "split": split, "count": 1, "media_parts": [],
                })
                pending.append((entry, source))
            else:
                await self.copy_to_pm(key, receipt)
        if not pending:
            return
        if len(pending) == 1:
            if self.status:
                self.status.source_size = self.status.payload_size = pending[0][0]["size"]
                self.status.part_offset = 0
                self.status.reset_upload()
            await self.telegram(*pending[0])
            return
        digest = hashlib.sha256(",".join(str(e["index"]) for e, _ in pending).encode()).hexdigest()
        album_key = self.key("photo_album:" + digest)
        for entry, _ in pending:
            await self.record(self.key(f"tg:{entry['index']}:0:0"),
                              state="album_pending", album_key=album_key)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        if self.status:
            self.status.validate_dump()
            self.status.source_size = self.status.payload_size = sum(e["size"] for e, _ in pending)
            self.status.part_offset = 0
            self.status.reset_upload()
        dest = self.job["destinations"][0]
        publish_started = False
        async def before_publish():
            nonlocal publish_started
            if self.status:
                self.status.validate_dump()
            await self.record(album_key, state="album_sending")
            publish_started = True

        try:
            sent = await send_album(self.job, pending, dest, self.temp_dir, self.status,
                                    before_publish=before_publish)
        except (BadRequest, PhotoRepairError):
            await self.record(album_key, state="album_rejected")
            # Explicit rejection, so normal per-file fallback is safe.
            for entry, source in pending:
                if self.status:
                    self.status.source_size = self.status.payload_size = entry["size"]
                    self.status.part_offset = 0
                    self.status.reset_upload()
                await self.telegram(entry, source)
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if publish_started:
                raise ReviewRequired(self.key(f"tg:{pending[0][0]['index']}:0:0"), "Album delivery was interrupted before confirmation") from exc
            raise
        try:
            confirmed_group(sent, len(pending))
        except Exception as exc:
            raise ReviewRequired(self.key(f"tg:{pending[0][0]['index']}:0:0"), "Album response could not be confirmed") from exc
        records = [
            dict(key=self.key(f"tg:{entry['index']}:0:0"), state="confirmed",
                 chat=dest["chat"], message_id=message.id, name=source.name, album_key=album_key,
                 link=getattr(message, "link", None), file_index=entry["index"], part=0)
            for (entry, source), message in zip(pending, sent)
        ]
        # Atomically checkpoint all IDs, then materialize ordinary file receipts.
        # Journal state differs from "confirmed" so completion lists count only files.
        await self.record(album_key, state="album_confirmed", items=records)
        for data in records:
            await self.record(data["key"], **{k: v for k, v in data.items() if k != "key"})
        await self.copy_to_pm(records[0]["key"], records[0])

    async def telegram(self, entry, source):
        size, index = entry["size"], entry["index"]
        split, count = split_layout(size, self.job["split_size"], self.job.get("equal_splits"))
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self.temp_dir) as folder:
            parts = []
            if count > 1 and self.job.get("media_split") and not self.job.get("as_doc"):
                from .telegram import video_parts
                parts = await video_parts(self.job, source, folder, split, count)
            if parts and any(part.stat().st_size > self.job["split_size"] for part in parts):
                raise ValueError("Video segment exceeds the requested split limit; source retained.")
            layout = {"name": entry["name"], "size": size, "split": split,
                      "count": len(parts) or count, "media_parts": []}
            if parts:
                # Segment boundaries/content can differ on a later FFmpeg run.
                # Fingerprint before transmitting; never mix incompatible parts.
                for part in parts:
                    layout["media_parts"].append([part.name, part.stat().st_size,
                                                 await self._digest(part)])
            identity = self.job.get("upload_identity")
            if identity and identity[0] == index:
                layout["payload_digest"] = await self._digest(source)
            previous = await self.receipts.find_one({"_id": self.key(f"plan:{index}")})
            if not previous and count > 1:
                legacy = await self.receipts.find_one({"_id": self.key(f"tg:{index}:0:0")})
                original_count = part_count(size, self.job["split_size"])
                original_split = size // original_count + size % original_count if self.job.get("equal_splits") else self.job["split_size"]
                if legacy and (parts or original_split != split):
                    raise ReviewRequired(self.key(f"plan:{index}"), "Legacy split layout cannot be verified")
            await self.ensure_plan(index, layout)
            await self._deliver(source, index, size, split, len(parts) or count, parts)

    async def _digest(self, path):
        work = asyncio.create_task(asyncio.to_thread(digest_file, path))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            with suppress(Exception):
                await work
            raise

    async def _deliver(self, source, index, size, split, count, parts):
        from .telegram import send_file
        offset = 0
        if parts and self.status:
            self.status.payload_size = sum(part.stat().st_size for part in parts)
        for part in range(count):
            primary = None
            payload = parts[part] if parts else source
            if count > 1 and not parts:
                part_name = f"{source.name}.{part+1:0{max(3, len(str(count)))}d}"
                payload = self.temp_dir / part_name
            if self.status:
                self.status.part_offset = offset
                self.status.reset_upload()
                offset += payload.stat().st_size if parts else min(split, size - part * split)
            try:
                for n, dest in enumerate(self.job["destinations"]):
                    await self.owned()
                    key = self.key(f"tg:{index}:{part}:{n}")
                    receipt = await self.telegram_receipt(key)
                    if receipt and receipt.get("state") == "confirmed":
                        if n == 0:
                            primary = receipt
                            await self.copy_to_pm(key, receipt)
                        continue
                    kwargs = {"chat_id": dest["chat"], "disable_notification": True}
                    if dest.get("topic"):
                        kwargs["message_thread_id"] = dest["topic"]
                    # Prepare locally *before* creating an uncertain send intent.
                    if primary is None and count > 1 and not parts and not payload.exists():
                        writing = asyncio.create_task(asyncio.to_thread(
                            write_part, source, payload, part * split,
                            min(split, size - part * split),
                        ))
                        try:
                            await asyncio.shield(writing)
                        except asyncio.CancelledError:
                            with suppress(Exception):
                                await writing
                            raise
                    if self.status:
                        self.status.validate_dump()
                    intent_written = False
                    async def intent():
                        nonlocal intent_written
                        if self.status:
                            self.status.validate_dump()
                        await self.record(key, state="sending", chat=dest["chat"],
                                          file_index=index, part=part, name=payload.name)
                        intent_written = True
                    try:
                        if primary is not None:
                            async def rejected():
                                nonlocal intent_written
                                await self.record(key, state="rejected")
                                intent_written = False
                            sent = await flood_retry(
                                TgClient.bot.copy_message, before_attempt=intent, rejected=rejected,
                                from_chat_id=primary["chat"],
                                message_id=primary["message_id"], **kwargs,
                            )
                        else:
                            sent = await send_file(self.job, payload, dest, self.temp_dir,
                                                   binary=count > 1 and not parts, status=self.status,
                                                   before_publish=intent)
                    except BadRequest:
                        # An explicit Telegram rejection proves this RPC was not
                        # accepted. Other failures can be ambiguous.
                        if intent_written:
                            await self.record(key, state="rejected")
                        raise
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        if intent_written:
                            raise ReviewRequired(key, f"Telegram delivery uncertain ({type(exc).__name__})") from exc
                        raise
                    if not sent or not getattr(sent, "id", None):
                        raise ReviewRequired(key)
                    media = (getattr(sent, "video", None) or getattr(sent, "document", None)
                             or getattr(sent, "audio", None) or getattr(sent, "animation", None))
                    primary_data = {
                        "chat": dest["chat"], "message_id": sent.id, "state": "confirmed",
                        "name": getattr(media, "file_name", None) or payload.name,
                        "link": getattr(sent, "link", None), "file_index": index, "part": part,
                        "album_key": None,
                    }
                    await self.record(key, **primary_data)
                    if n == 0:
                        primary = primary_data
                        await self.copy_to_pm(key, primary_data)
            finally:
                if payload != source:
                    payload.unlink(missing_ok=True)

    async def rclone(self, entry, source):
        key = self.key(f"rc:{entry['index']}")
        if (await self.receipts.find_one({"_id": key, "state": "confirmed"})):
            return
        dest = self.job["remote"].rstrip("/") + "/" + self.job["folder"] + "/" + entry["name"]
        # remote: needs no leading slash (different backends interpret it differently).
        if self.job["remote"].endswith(":"):
            dest = self.job["remote"] + self.job["folder"] + "/" + entry["name"]
        await self.record(key, state="sending", destination=dest)
        await self.owned()
        proc = await asyncio.create_subprocess_exec(
            BinConfig.RCLONE_NAME, "copyto", str(source), dest,
            "--config", self.job["rclone_config"], "--immutable",
            "--transfers", "1", "--checkers", "1", "--buffer-size", "4M",
            "--multi-thread-streams", "0", "--drive-chunk-size", "8M",
            "--s3-upload-concurrency", "1", "--log-level", "ERROR",
            "--stats", "1s", "--stats-log-level", "ERROR", "--use-json-log",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        try:
            # Read bounded chunks so an unusually long log line cannot block the child.
            pending = b""
            while chunk := await proc.stderr.read(16384):
                *lines, pending = (pending + chunk).split(b"\n")
                if len(pending) > 65536:
                    pending = b""
                for line in lines:
                    if self.status:
                        with suppress(ValueError, KeyError, TypeError):
                            self.status.upload_progress(int(json.loads(line)["stats"]["bytes"]))
            code = await proc.wait()
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.communicate(), 5)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.communicate()
            raise
        if code:
            raise RuntimeError(f"Rclone transfer failed (exit {code}); local file retained.")
        await self.record(key, state="confirmed", destination=dest,
                          name=source.name, file_index=entry["index"])

    def drive_service(self):
        helper = GoogleDriveHelper()
        target = self.job["drive_id"]
        if target.startswith("mtp:"):
            helper.token_path = f'tokens/{self.job["user_id"]}.pickle'
            helper.use_sa = False
            target = target[4:]
        elif target.startswith("tp:"):
            helper.use_sa = False
            target = target[3:]
        elif target.startswith("sa:"):
            helper.use_sa = True
            target = target[3:]
        service = helper.authorize()
        if target == "root":
            target = service.files().get(fileId="root", fields="id").execute()["id"]
        return service, target

    async def drive_id(self, key):
        receipt = await self.receipts.find_one({"_id": key})
        if receipt and receipt.get("remote_id"):
            return receipt["remote_id"]
        service, _ = self.drive
        ids = await asyncio.to_thread(
            lambda: service.files().generateIds(count=1, space="drive").execute()
        )
        remote_id = ids["ids"][0]
        await self.record(key, remote_id=remote_id, state="sending")
        return remote_id

    def drive_get(self, remote_id):
        service, _ = self.drive
        try:
            return service.files().get(
                fileId=remote_id, fields="id,size,name,parents,mimeType,trashed",
                supportsAllDrives=True,
            ).execute()
        except HttpError as exc:
            if exc.resp.status == 404:
                return None
            raise

    async def gdrive(self, entry, source):
        if self.drive is None:
            self.drive = await asyncio.to_thread(self.drive_service)
        service, parent = self.drive
        prefix = ""
        for component in (self.job["folder"], *PurePosixPath(entry["name"]).parts[:-1]):
            prefix += "/" + component
            key = self.key("dir:" + hashlib.sha256(prefix.encode()).hexdigest())
            remote_id = await self.drive_id(key)
            found = await asyncio.to_thread(self.drive_get, remote_id)
            if found is None:
                await self.owned()
                found = await asyncio.to_thread(
                    lambda: service.files().create(
                        body={"id": remote_id, "name": component, "parents": [parent],
                              "mimeType": "application/vnd.google-apps.folder"},
                        supportsAllDrives=True, fields="id,name,parents,mimeType,trashed",
                    ).execute()
                )
            if (found.get("trashed") or found.get("name") != component
                    or parent not in found.get("parents", [])
                    or found.get("mimeType") != "application/vnd.google-apps.folder"):
                raise RuntimeError("Drive folder reconciliation failed")
            await self.record(key, state="confirmed", remote_id=remote_id)
            parent = remote_id
        key = self.key(f"gd:{entry['index']}")
        remote_id = await self.drive_id(key)
        found = await asyncio.to_thread(self.drive_get, remote_id)
        if found is None:
            await self.owned()
            stopped = Event()
            loop = asyncio.get_running_loop()
            def transfer():
                media = MediaFileUpload(str(source), resumable=bool(entry["size"]),
                                        chunksize=8 * 1024 ** 2)
                request = service.files().create(
                    body={"id": remote_id, "name": source.name, "parents": [parent]},
                    media_body=media, supportsAllDrives=True,
                    fields="id,size,name,parents,mimeType,trashed",
                )
                try:
                    if not entry["size"]:
                        return request.execute()
                    response = None
                    while response is None:
                        if stopped.is_set():
                            raise RuntimeError("Drive transfer stopped")
                        progress, response = request.next_chunk(num_retries=3)
                        if progress and self.status:
                            loop.call_soon_threadsafe(self.status.upload_progress, progress.resumable_progress)
                    return response
                finally:
                    # MediaFileUpload holds an open handle.
                    stream = media.stream()
                    if stream:
                        stream.close()
            task = asyncio.create_task(asyncio.to_thread(transfer))
            try:
                found = await asyncio.shield(task)
            except asyncio.CancelledError:
                stopped.set()
                try:
                    await task
                except Exception:
                    pass
                raise
        if (found.get("trashed") or found.get("name") != source.name
                or parent not in found.get("parents", [])
                or int(found.get("size", -1)) != entry["size"]):
            raise RuntimeError("Drive file reconciliation failed; local file retained")
        await self.record(key, state="confirmed", remote_id=remote_id,
                          name=source.name, file_index=entry["index"])
