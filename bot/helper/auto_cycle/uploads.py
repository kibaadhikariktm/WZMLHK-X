"""Stream files individually, including the staging phase of photo albums."""
import asyncio
import hashlib
import json
from tempfile import TemporaryDirectory
from pathlib import Path, PurePosixPath
from threading import Event
from contextlib import suppress

from pyrogram.errors import FloodWait
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from ...core.config_manager import BinConfig
from ...core.tg_client import TgClient
from ..mirror_leech_utils.gdrive_utils.helper import GoogleDriveHelper
from .planner import part_count, write_part


async def flood_retry(fn, **kwargs):
    while True:
        try:
            return await fn(**kwargs)
        except FloodWait as exc:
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

    async def record(self, key, **fields):
        await self.receipts.update_one(
            {"_id": key}, {"$set": {"job": self.job["_id"], **fields}}, upsert=True
        )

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
                    await self.record(key, **fields)
                    return fields
            if journal and journal.get("state") == "album_sending":
                raise ValueError("Album delivery was interrupted before confirmation. Check the dump before retrying; source retained.")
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
                pending.append((entry, source))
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
        async def before_publish():
            await self.record(album_key, state="album_sending")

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
        confirmed_group(sent, len(pending))
        records = [
            dict(key=self.key(f"tg:{entry['index']}:0:0"), state="confirmed",
                 chat=dest["chat"], message_id=message.id, name=source.name,
                 link=getattr(message, "link", None), file_index=entry["index"], part=0)
            for (entry, source), message in zip(pending, sent)
        ]
        # Atomically checkpoint all IDs, then materialize ordinary file receipts.
        # Journal state differs from "confirmed" so completion lists count only files.
        await self.record(album_key, state="album_confirmed", items=records)
        for data in records:
            await self.record(data["key"], **{k: v for k, v in data.items() if k != "key"})

    async def telegram(self, entry, source):
        size, index = entry["size"], entry["index"]
        split = self.job["split_size"]
        if not size:
            raise ValueError("Telegram cannot upload a zero-byte file; use -ac with mirror.")
        count = part_count(size, split)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        if count > 1 and self.job.get("equal_splits"):
            split = size // count + size % count
            count = part_count(size, split)
        with TemporaryDirectory(dir=self.temp_dir) as folder:
            parts = []
            if count > 1 and self.job.get("media_split") and not self.job.get("as_doc"):
                from .telegram import video_parts
                parts = await video_parts(self.job, source, folder, split, count)
            await self._deliver(source, index, size, split, len(parts) or count, parts)

    async def _deliver(self, source, index, size, split, count, parts):
        from .telegram import send_file
        offset = 0
        if parts and self.status:
            self.status.payload_size = sum(part.stat().st_size for part in parts)
        for part in range(count):
            primary = None
            payload = parts[part] if parts else source
            if count > 1 and not parts:
                # Isolated scratch path, only one split part on disk at a time.
                part_name = f"{source.name}.{part+1:0{max(3, len(str(count)))}d}"
                payload = self.temp_dir / part_name
            if self.status:
                self.status.part_offset = offset
                self.status.reset_upload()
                offset += payload.stat().st_size if parts else min(split, size - part * split)
            try:
                for n, dest in enumerate(self.job["destinations"]):
                    if asyncio.current_task().cancelling() or (self.status and self.status.listener.is_cancelled):
                        raise asyncio.CancelledError()
                    key = self.key(f"tg:{index}:{part}:{n}")
                    receipt = await self.telegram_receipt(key)
                    if receipt and receipt.get("state") == "confirmed":
                        if n == 0:
                            primary = receipt
                        continue
                    await self.record(key, state="sending")
                    kwargs = {"chat_id": dest["chat"], "disable_notification": True}
                    if dest.get("topic"):
                        kwargs["message_thread_id"] = dest["topic"]
                    if primary is not None:
                        # Prefer server-side copy; no second local-file upload.
                        sent = await flood_retry(
                            TgClient.bot.copy_message, from_chat_id=primary["chat"],
                            message_id=primary["message_id"], **kwargs,
                        )
                    else:
                        if count > 1 and not payload.exists():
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
                        sent = await send_file(self.job, payload, dest, self.temp_dir,
                                               binary=count > 1 and not parts, status=self.status)
                    if not sent or not getattr(sent, "id", None):
                        raise RuntimeError("Telegram did not confirm delivery")
                    media = (getattr(sent, "video", None) or getattr(sent, "document", None)
                             or getattr(sent, "audio", None) or getattr(sent, "animation", None))
                    primary_data = {
                        "chat": dest["chat"], "message_id": sent.id, "state": "confirmed",
                        "name": getattr(media, "file_name", None) or payload.name,
                        "link": getattr(sent, "link", None), "file_index": index, "part": part,
                    }
                    await self.record(key, **primary_data)
                    if n == 0:
                        primary = primary_data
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
