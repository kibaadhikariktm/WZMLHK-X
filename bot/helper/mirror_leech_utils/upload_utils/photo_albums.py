"""Bounded photo albums. Stage one file at a time, then publish only file IDs."""
from asyncio import CancelledError
from pathlib import Path

from PIL import Image


def album_size(value):
    try:
        size = int(value)
    except (ValueError, TypeError, OverflowError):
        return 0
    return min(size, 10) if size >= 2 else 0


def eligible_photo(path, size):
    # Keep animations, split parts, oversized and unsupported images on the
    # original single-file upload path. Inspect headers without decoding pixels.
    if not 0 < size <= 10 * 1024**2:
        return False
    if Path(path).suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
        return False
    try:
        with Image.open(path) as img:
            w, h = img.size
            return (
                img.format in ("JPEG", "PNG", "WEBP")
                and not getattr(img, "is_animated", False)
                and 0 < min(w, h)
                and w + h <= 10000
                and max(w, h) <= 20 * min(w, h)
            )
    except (OSError, ValueError, Image.DecompressionBombError):
        return False


def check_cancelled(listener):
    if listener.is_cancelled:
        raise CancelledError()


async def stage_photo(client, chat, path, progress, retry, cancelled):
    # These are the same MTProto operations PyroTGfork uses inside
    # send_media_group. UploadMedia does not create a visible chat message.
    from pyrogram import raw, types

    cancelled()
    uploaded = await retry(client.save_file, path, progress=progress)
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
