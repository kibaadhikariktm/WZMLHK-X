"""Bridge the normal Telegram uploader to Auto Cycle's durable destinations."""
from asyncio import CancelledError, current_task
from inspect import unwrap
from contextlib import asynccontextmanager, suppress
from mimetypes import guess_type
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from ... import user_data, LOGGER
from ...core.config_manager import Config
from ...core.tg_client import TgClient
from ..mirror_leech_utils.upload_utils.telegram_uploader import TelegramUploader


def check_stopped(status):
    if current_task().cancelling() or (status and status.listener.is_cancelled):
        raise CancelledError()
    guard = getattr(status, "guard", None)
    if guard:
        guard.local_check()


class CycleUploader(TelegramUploader):
    # The ordinary retry decorator also retries cancellation. Use its original
    # method body, including media fallback. The cycle worker owns retries.
    async def _upload_file(self, *args, **kwargs):
        check_stopped(self.cycle)
        return await unwrap(TelegramUploader._upload_file)(self, *args, **kwargs)

    async def _upload_progress(self, current, total):
        check_stopped(self.cycle)
        if self.cycle:
            self.cycle.upload_progress(current)
        await super()._upload_progress(current, total)


class Destination:
    """A reply target which survives deletion of the original command message."""
    def __init__(self, client, target, status=None, before_publish=None):
        self.status = status
        self.before_publish = before_publish
        self.client = client
        self.chat = SimpleNamespace(id=target["chat"])
        self.topic = target.get("topic")

    async def send(self, method, **kwargs):
        kwargs.pop("quote", None)
        if self.topic:
            kwargs["message_thread_id"] = self.topic
        check_stopped(self.status)
        if self.status:
            if callable(getattr(self.status, "validate_dump", None)):
                self.status.validate_dump()
            guard = getattr(self.status, "guard", None)
            if guard:
                await guard.verify()
            self.status.reset_upload()
        if self.before_publish:
            await self.before_publish()
        check_stopped(self.status)
        try:
            result = await getattr(self.client, method)(chat_id=self.chat.id, **kwargs)
        except Exception:
            # Session.stop() may replace CancelledError with an AttributeError.
            # Restore cancellation before the normal uploader handles errors.
            check_stopped(self.status)
            raise
        check_stopped(self.status)
        return result

    async def reply_video(self, **kwargs):
        return await self.send("send_video", **kwargs)

    async def reply_audio(self, **kwargs):
        return await self.send("send_audio", **kwargs)

    async def reply_photo(self, **kwargs):
        return await self.send("send_photo", **kwargs)

    async def reply_document(self, **kwargs):
        return await self.send("send_document", **kwargs)


async def fail(reason):
    raise RuntimeError(reason)


@asynccontextmanager
async def prepared_file(job, payload, target, scratch, binary=False, status=None, before_publish=None):
    check_stopped(status)
    uid = job["user_id"]
    settings = user_data.get(uid, {})
    use_user = job.get("user_transmission", False) and (
        not job.get("hybrid_leech") or payload.stat().st_size > 2097152000
    )
    client = TgClient.user if use_user else TgClient.bot
    if client is None:
        raise RuntimeError("Configured Telegram session is unavailable.")
    listener = SimpleNamespace(
        user_id=uid, user_dict=settings, client=client, thumb=None,
        user_transmission=use_user, hybrid_leech=False, is_cancelled=False,
        as_doc=binary or job.get("as_doc", settings.get("AS_DOCUMENT", Config.AS_DOCUMENT)),
        smart_autorename=job.get("smart_autorename", settings.get("SMART_AUTORENAME", Config.SMART_AUTORENAME)),
        auto_thumbnail=settings.get("AUTO_THUMBNAIL", True),
        thumbnail_layout=job.get("thumbnail_layout", settings.get("THUMBNAIL_LAYOUT", Config.THUMBNAIL_LAYOUT)),
        screen_shots=False, leech_dest=None, on_upload_error=fail,
        file_details={"mime_type": guess_type(payload.name)[0] or "application/octet-stream"},
    )
    # Rename a hard link only. Keep qBittorrent's original path intact until commit.
    with TemporaryDirectory(dir=scratch) as folder:
        path = Path(folder, payload.name)
        path.hardlink_to(payload)
        if listener.smart_autorename and not binary and not job.get("name_swap"):
            from ..ext_utils.smart_autorename import SmartAutoRename
            try:
                renamed, metadata = await SmartAutoRename().rename_get_meta(
                    str(path), prefix=settings.get("LEECH_PREFIX") or Config.LEECH_PREFIX or "",
                    suffix=settings.get("LEECH_SUFFIX") or Config.LEECH_SUFFIX or "")
                path = Path(renamed)
                if path.name != payload.name:
                    listener.file_details["orig_filename"] = payload.name
                if metadata:
                    listener.file_details["smart_metadata"] = {path.name: metadata}
            except Exception as exc:
                LOGGER.warning("Auto Cycle smart rename skipped: %s", type(exc).__name__)
        uploader = CycleUploader(listener, folder)
        uploader.cycle = status
        await uploader._user_settings()
        # The controller owns destination copies and receipts. Never regroup
        # an already checkpointed single upload.
        uploader._bot_pm = uploader._private_output = uploader._media_group = False
        uploader._up_path = str(path)
        uploader._sent_msg = Destination(client, target, status, before_publish)
        caption = await uploader._prepare_file(path.name, folder)
        yield uploader, caption, path


async def send_file(job, payload, target, scratch, binary=False, status=None, before_publish=None):
    async with prepared_file(job, payload, target, scratch, binary, status, before_publish) as (uploader, caption, path):
        if not await uploader._upload_file(caption, path.name, str(path)):
            raise RuntimeError("Telegram upload was interrupted.")
        return uploader._sent_msg


async def send_album(job, items, target, scratch, status=None, before_publish=None):
    from ..mirror_leech_utils.upload_utils.photo_albums import stage_photo, publish_photos

    staged = []
    offset = 0
    for entry, source in items:
        check_stopped(status)
        if status:
            status.part_offset = offset
            status.reset_upload()
        async with prepared_file(job, source, target, scratch, status=status) as (uploader, caption, _):
            client = uploader._sent_msg.client
            file_id = await stage_photo(client, target["chat"], uploader._up_path,
                uploader._upload_progress, uploader._flood_retry, lambda: check_stopped(status))
            staged.append((file_id, caption))
        if status:
            status.upload_progress(entry["size"])
        offset += entry["size"]
    check_stopped(status)
    if status:
        status.validate_dump()
    if before_publish:
        await before_publish()
    check_stopped(status)
    return await publish_photos(client, target["chat"], target.get("topic"), staged,
        uploader._flood_retry, uploader._plain_caption)


async def video_parts(job, source, folder, split, count):
    from ..ext_utils.media_utils import FFMpeg, get_document_type, get_media_info
    if not (await get_document_type(str(source)))[0]:
        return []
    if split <= 16 * 1024**2:
        raise ValueError("Choose a larger video split size or use -doc.")
    listener = SimpleNamespace(is_cancelled=False, subproc=None, subsize=source.stat().st_size,
                               max_split_size=job["max_split_size"])
    staging = Path(folder, source.name)
    staging.hardlink_to(source)
    splitter = FFMpeg(listener)
    try:
        ok = await splitter.split(str(staging), staging.name, count, split)
    except CancelledError:
        if listener.subproc and listener.subproc.returncode is None:
            with suppress(ProcessLookupError):
                listener.subproc.kill()
            await listener.subproc.wait()
        raise
    staging.unlink()
    parts = sorted(Path(folder).iterdir())
    if not ok or not parts or any(not p.stat().st_size or p.stat().st_size > listener.max_split_size for p in parts):
        raise RuntimeError("Video splitting failed. Original file retained.")
    duration = (await get_media_info(str(source)))[0]
    covered = 0
    for part in parts:
        seconds = (await get_media_info(str(part)))[0]
        if seconds <= 0:
            raise RuntimeError("Unreadable video split.")
        covered += seconds
    if not duration or covered - 3 * (len(parts)-1) < duration - 4:
        raise RuntimeError("Incomplete video split. Original file retained.")
    return parts
