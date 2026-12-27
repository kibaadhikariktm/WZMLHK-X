"""Bounded photo albums. Stage one file at a time, then publish only file IDs."""
from asyncio import CancelledError, Lock, create_task, shield, to_thread
from contextlib import suppress
from logging import getLogger
from tempfile import TemporaryDirectory
from pathlib import Path
from shutil import copyfile

from PIL import Image, ImageOps


def album_size(value):
    try:
        size = int(value)
    except (ValueError, TypeError, OverflowError):
        return 0
    return min(size, 10) if size >= 2 else 0


# Only repair photos that can be decoded within a bounded memory budget.
_PHOTO_BYTES = 10 * 1024**2
_MAX_REPAIR_BYTES = 64 * 1024**2
_MAX_PIXELS = 16_000_000
_MAX_EDGE = 2048
_resize_lock = Lock()
LOGGER = getLogger(__name__)


class PhotoRepairError(Exception):
    """Safe local preparation failure: no visible message was sent."""


_PHOTO_EXTENSIONS = {"JPEG": (".jpg", ".jpeg"), "PNG": (".png",), "WEBP": (".webp",)}


def _inspect_photo(path):
    """Return (info, reason, blocked); inspect content without loading pixels."""
    try:
        source = Path(path)
        size = source.stat().st_size
        if size <= 0:
            return None, "Image file is empty", True
        # In particular Pillow's WebP reader can buffer the compressed
        # file while opening its header. Bound that input before opening.
        if size > _MAX_REPAIR_BYTES:
            return (None, f"Image input {size / 1024**2:.2f} MiB exceeds the local repair limit "
                    f"of {_MAX_REPAIR_BYTES / 1024**2:.0f} MiB", True)
        with source.open("rb") as stream:
            signature = stream.read(12)
            # Cheap rejection of other media (including video and archives).
            # Restrict Pillow's format plugins even for suffixless files.
            if signature.startswith(b"\xff\xd8\xff"):
                kind = "JPEG"
            elif signature.startswith(b"\x89PNG\r\n\x1a\n"):
                kind = "PNG"
            elif signature[:4] == b"RIFF" and signature[8:12] == b"WEBP":
                kind = "WEBP"
            else:
                return None, "Unsupported or unrecognized image format (JPEG/PNG/WebP supported)", False
            stream.seek(0)
            with Image.open(stream, formats=(kind,)) as img:
                w, h = img.size
                if getattr(img, "is_animated", False):
                    return None, "Animated image; preserving original file", False
                if min(w, h) <= 0:
                    return None, "Invalid image dimensions", False
                return (size, w, h, kind), None, False
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        return None, f"Image decoder safety limit: {exc}", True
    except (OSError, ValueError, SyntaxError, OverflowError) as exc:
        return None, f"Cannot read image header ({type(exc).__name__}): {exc}", False


def _photo_info(path):
    return _inspect_photo(path)[0]


def _fits_photo(info):
    size, w, h, _ = info
    return size <= _PHOTO_BYTES and w + h <= 10000 and max(w, h) <= 20 * min(w, h)


def _repair_limit_reason(info):
    size, w, h, kind = info
    if size > _MAX_REPAIR_BYTES:
        return (f"{kind} input {size / 1024**2:.1f} MiB exceeds the local repair limit "
                f"of {_MAX_REPAIR_BYTES / 1024**2:.0f} MiB")
    # JPEG can downsample natively before decoding; PNG and WebP cannot.
    limit = 100_000_000 if kind == "JPEG" else _MAX_PIXELS
    if w * h > limit:
        return (f"{kind} {w}x{h} ({w * h / 1_000_000:.1f} MP) exceeds the local "
                f"repair limit of {limit / 1_000_000:.0f} MP")
    return None


def _repairable(info):
    return _repair_limit_reason(info) is None


def eligible_photo(path, size):
    # Include static oversized photos if they can be prepared safely, so they
    # do not break otherwise valid photo albums. Never group animations.
    info = _photo_info(path)
    return bool(info and info[0] == size and (_fits_photo(info) or _repairable(info)))


def _repair_photo(source, dest):
    info, reason, _ = _inspect_photo(source)
    if info is None:
        raise PhotoRepairError(reason)
    if (reason := _repair_limit_reason(info)):
        raise PhotoRepairError(reason)
    try:
        with Image.open(source, formats=(info[3],)) as img:
            source_width, source_height = img.size
            if img.format == "JPEG":
                # JPEG draft chooses its reduction from the SMALLER of the
                # width and height ratios. A square 2048x2048 request may
                # leave a 4000x6000 JPEG at full resolution (24 MP).
                # Request proportional dimensions using a native 1/2, 1/4
                # or 1/8 decode scale, before any pixels are loaded.
                factor = 1
                while factor < 8 and max(source_width, source_height) >= 2 * factor * _MAX_EDGE:
                    factor *= 2
                while factor < 8 and (
                    ((source_width + factor - 1) // factor)
                    * ((source_height + factor - 1) // factor) > _MAX_PIXELS
                ):
                    factor *= 2
                img.draft("RGB", (max(1, source_width // factor),
                                  max(1, source_height // factor)))
            if img.width * img.height > _MAX_PIXELS:
                raise PhotoRepairError(
                    f"Photo exceeds the safe image decode budget: "
                    f"{source_width}x{source_height} -> {img.width}x{img.height} "
                    f"(limit {_MAX_PIXELS:,} pixels)"
                )
            img.thumbnail((_MAX_EDGE, _MAX_EDGE), Image.Resampling.LANCZOS, reducing_gap=2.0)
            oriented = ImageOps.exif_transpose(img)
            # Convert after downscaling. Preserve visible content and avoid
            # cropping unusually narrow/wide photographs; pad only if needed.
            if "A" in oriented.getbands() or "transparency" in oriented.info:
                rgba = oriented.convert("RGBA")
                rgb = Image.new("RGB", rgba.size, "white")
                rgb.paste(rgba, mask=rgba.getchannel("A"))
            else:
                rgb = oriented.convert("RGB")
            w, h = rgb.size
            padded_w, padded_h = max(w, (h + 19) // 20, 32), max(h, (w + 19) // 20, 32)
            if (padded_w, padded_h) != rgb.size:
                canvas = Image.new("RGB", (padded_w, padded_h), "white")
                canvas.paste(rgb, ((padded_w - w) // 2, (padded_h - h) // 2))
                rgb = canvas
            rgb.save(dest, "JPEG", quality=90)
        repaired = _photo_info(dest)
        if not repaired or not _fits_photo(repaired):
            raise PhotoRepairError("Prepared photo still exceeds Telegram limits")
    except (OSError, ValueError, SyntaxError, OverflowError,
            Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise PhotoRepairError(f"Could not decode/prepare image: {exc}") from exc


def _is_photo_rejection(error):
    # Only retry a definitely rejected photo RPC, never uncertain delivery.
    text = str(error)
    return any(code in text for code in (
        "PHOTO_INVALID_DIMENSIONS", "PHOTO_INVALID", "PHOTO_EXT_INVALID", "PHOTO_FILE_TOO_BIG"
    ))


async def _temp_work(function, *args):
    # Do not remove the temporary directory while a thread is still writing.
    task = create_task(to_thread(function, *args))
    try:
        return await shield(task)
    except CancelledError:
        with suppress(Exception):
            await task
        raise


async def send_photo_with_repair(path, sender, progress, cancelled):
    """Send original bytes if possible, then one bounded temporary JPEG."""
    from pyrogram.errors import BadRequest
    cancelled()
    info, reason, blocked = await to_thread(_inspect_photo, path)
    cancelled()
    if blocked:
        raise PhotoRepairError(reason)
    needs_extension = bool(info and Path(path).suffix.lower() not in _PHOTO_EXTENSIONS[info[3]])
    if info is None or (_fits_photo(info) and not needs_extension):
        try:
            return await sender(path, progress)
        except BadRequest as exc:
            if not _is_photo_rejection(exc):
                raise
            if info is None:
                raise PhotoRepairError(f"Telegram rejected photo; {reason}") from exc
            LOGGER.warning("Telegram rejected image; retrying with a temporary photo: %s (%s)", path, exc)

    # A wrong or missing suffix does not require decoding or recompression.
    # If the content fits the photo limits, use a correctly named byte-for-byte
    # copy first (at most 10 MiB), then repair only on explicit rejection.
    rename_only = needs_extension and _fits_photo(info)
    if not rename_only and (reason := _repair_limit_reason(info)):
        raise PhotoRepairError(reason)
    with TemporaryDirectory(prefix="tg-photo-") as temp:
        if rename_only:
            corrected = str(Path(temp, "original" + _PHOTO_EXTENSIONS[info[3]][0]))
            LOGGER.info("Correcting temporary photo extension to %s without re-encoding: %s",
                        _PHOTO_EXTENSIONS[info[3]][0], path)
            cancelled()
            try:
                await _temp_work(copyfile, path, corrected)
            except OSError as exc:
                raise PhotoRepairError(f"Could not prepare temporary photo filename: {exc}") from exc
            cancelled()
            try:
                return await sender(corrected, progress)
            except BadRequest as exc:
                if not _is_photo_rejection(exc):
                    raise
                LOGGER.warning("Telegram rejected correctly named photo; trying bounded JPEG repair: %s (%s)",
                               path, exc)
        if (reason := _repair_limit_reason(info)):
            raise PhotoRepairError(reason)
        repaired = str(Path(temp, "photo.jpg"))
        # One bounded decode at a time, even with multiple upload slots.
        async with _resize_lock:
            cancelled()
            await _temp_work(_repair_photo, path, repaired)
        cancelled()

        async def mapped_progress(current, total, *args):
            if progress:
                source_size = info[0]
                await progress(min(source_size, int(current * source_size / max(1, total))), source_size, *args)
        try:
            return await sender(repaired, mapped_progress if progress else None)
        except BadRequest as exc:
            if not _is_photo_rejection(exc):
                raise
            raise PhotoRepairError(f"Telegram rejected prepared JPEG: {exc}") from exc


def check_cancelled(listener):
    if listener.is_cancelled:
        raise CancelledError()


async def stage_photo(client, chat, path, progress, retry, cancelled):
    # These are the same MTProto operations PyroTGfork uses inside
    # send_media_group. UploadMedia does not create a visible chat message.
    from pyrogram import raw, types

    async def stage(path_, progress_):
        cancelled()
        uploaded = await retry(client.save_file, path_, progress=progress_)
        cancelled()
        if not uploaded:
            raise RuntimeError("Telegram did not stage the photo.")
        peer = await retry(client.resolve_peer, chat)
        media = await retry(
            client.invoke,
            raw.functions.messages.UploadMedia(
                peer=peer, media=raw.types.InputMediaUploadedPhoto(file=uploaded)
            ),
        )
        cancelled()
        photo = types.Photo._parse(client, media.photo)
        if not photo:
            raise RuntimeError("Telegram did not return a staged photo.")
        sizes = getattr(photo, "sizes", None)
        file_id = sizes[-1].file_id if sizes else photo.file_id
        if not file_id:
            raise RuntimeError("Telegram did not return a photo file ID.")
        return file_id

    return await send_photo_with_repair(path, stage, progress, cancelled)


def confirmed_group(messages, count):
    if (not messages or len(messages) != count
            or any(not getattr(m, "id", None) for m in messages)
            or len({m.id for m in messages}) != count):
        raise RuntimeError("Telegram did not confirm every album item; not resending automatically.")
    return messages


async def publish_photos(client, chat, topic, staged, retry, plain_caption):
    from pyrogram import enums
    from pyrogram.errors import BadRequest
    from pyrogram.types import InputMediaPhoto

    def media(plain=False):
        return [
            InputMediaPhoto(
                media=file_id, caption=plain_caption(caption) if plain else caption,
                parse_mode=enums.ParseMode.DISABLED if plain else enums.ParseMode.HTML,
            )
            for file_id, caption in staged
        ]

    kwargs = dict(chat_id=chat, message_thread_id=topic, disable_notification=True)
    try:
        sent = await retry(client.send_media_group, media=media(), **kwargs)
    except BadRequest as exc:
        if "ENTITY_BOUNDS_INVALID" not in str(exc):
            raise
        sent = await retry(client.send_media_group, media=media(True), **kwargs)
    return confirmed_group(sent, len(staged))
