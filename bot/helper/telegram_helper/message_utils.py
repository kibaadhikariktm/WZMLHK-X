from asyncio import sleep, gather, Lock, timeout
from weakref import WeakValueDictionary

_panel_locks = WeakValueDictionary()

def panel_lock(sid):
    return _panel_locks.setdefault(sid, Lock())
from re import match as re_match
from time import time

from pyrogram.types import Message
from pyrogram.enums import ParseMode
from pyrogram.errors import (
    FloodWait,
    MessageNotModified,
    MessageEmpty,
    ReplyMarkupInvalid,
    PhotoInvalidDimensions,
    WebpageCurlFailed,
    MediaEmpty,
    MediaCaptionTooLong,
    EntityBoundsInvalid,
    PeerIdInvalid,
)

try:
    from pyrogram.errors import FloodPremiumWait
except ImportError:
    FloodPremiumWait = FloodWait

from ... import LOGGER, intervals, status_dict, task_dict_lock
from ...core.config_manager import Config
from ...core.tg_client import TgClient
from ..ext_utils.bot_utils import SetInterval
from ..ext_utils.exceptions import TgLinkException
from ..ext_utils.status_utils import get_readable_message
from .panel_theme import themed_message


async def send_message(message, text, buttons=None, block=True, photo=None, **kwargs):
    if kwargs.get("parse_mode", ParseMode.HTML) == ParseMode.HTML:
        text = themed_message(text)
    if getattr(message, "_batch_topic", None):
        kwargs.setdefault("message_thread_id", message._batch_topic)
        if getattr(message, "_batch_child", False):
            kwargs.setdefault("reply_to_message_id", message.id)
        message = message.chat.id
    try:
        if photo:
            try:
                if isinstance(message, int):
                    return await TgClient.bot.send_photo(
                        chat_id=message,
                        photo=photo,
                        caption=text,
                        reply_markup=buttons,
                        disable_notification=True,
                        **kwargs,
                    )
                return await message.reply_photo(
                    photo=photo,
                    reply_to_message_id=message.id,
                    caption=text,
                    quote=True,
                    reply_markup=buttons,
                    disable_notification=True,
                    **kwargs,
                )
            except FloodWait as f:
                LOGGER.warning(str(f))
                if not block:
                    return str(f)
                await sleep(f.value * 1.2)
                return await send_message(
                    message, text, buttons, block, photo, **kwargs
                )
            except MediaCaptionTooLong:
                return await send_message(
                    message,
                    text[:1024],
                    buttons,
                    block,
                    photo,
                )
            except (PhotoInvalidDimensions, WebpageCurlFailed, MediaEmpty):
                LOGGER.error("Invalid photo dimensions or empty media", exc_info=True)
                return
            except Exception:
                LOGGER.error("Error while sending photo", exc_info=True)
                return
        if isinstance(message, int):
            return await TgClient.bot.send_message(
                chat_id=message,
                text=text,
                disable_web_page_preview=True,
                disable_notification=True,
                reply_markup=buttons,
                **kwargs,
            )
        return await message.reply(
            text=text,
            quote=True,
            disable_web_page_preview=True,
            disable_notification=True,
            reply_markup=buttons,
            **kwargs,
        )
    except FloodWait as f:
        LOGGER.warning(str(f))
        if not block:
            return str(f)
        await sleep(f.value * 1.2)
        return await send_message(
            message, text, buttons, block, photo, **kwargs
        )
    except ReplyMarkupInvalid as rmi:
        LOGGER.warning(str(rmi))
        return await send_message(message, text, None, **kwargs)
    except MessageEmpty:
        LOGGER.warning("Skipped sending an empty Telegram message")
        return None
    except EntityBoundsInvalid:
        kwargs["parse_mode"] = ParseMode.DISABLED
        return await send_message(message, text, **kwargs)
    except PeerIdInvalid:
        if isinstance(message, int):
            await TgClient.bot.resolve_peer(message)
            return await send_message(message, text, buttons, block, photo, **kwargs)
        raise
    except Exception as e:
        LOGGER.error(str(e), exc_info=True)
        return str(e)


async def edit_message(
    message, text, buttons=None, block=True, disable_web_page_preview=True
):
    text = themed_message(text)
    try:
        return await message.edit(
            text=text,
            disable_web_page_preview=disable_web_page_preview,
            reply_markup=buttons,
        )
    except (MessageNotModified, MessageEmpty):
        pass
    except ReplyMarkupInvalid as rmi:
        LOGGER.warning(str(rmi))
        return await edit_message(
            message,
            text,
            None,
            block=block,
            disable_web_page_preview=disable_web_page_preview,
        )
    except FloodWait as f:
        LOGGER.warning(str(f))
        if not block:
            return str(f)
        await sleep(f.value * 1.2)
        return await edit_message(
            message,
            text,
            buttons,
            block=block,
            disable_web_page_preview=disable_web_page_preview,
        )
    except Exception as e:
        LOGGER.error(str(e), exc_info=True)
        return str(e)


async def edit_reply_markup(message, buttons):
    try:
        return await message.edit_reply_markup(reply_markup=buttons)
    except MessageNotModified:
        pass
    except FloodWait as f:
        LOGGER.warning(str(f))
        await sleep(f.value * 1.2)
        return await edit_reply_markup(message, buttons)
    except Exception as e:
        LOGGER.error(str(e), exc_info=True)
        return str(e)


async def send_file(message, file, caption="", buttons=None):
    caption = themed_message(caption)
    try:
        return await message.reply_document(
            document=file,
            quote=True,
            caption=caption,
            disable_notification=True,
            reply_markup=buttons,
        )
    except FloodWait as f:
        LOGGER.warning(str(f))
        await sleep(f.value * 1.2)
        return await send_file(message, file, caption)
    except Exception as e:
        LOGGER.error(str(e), exc_info=True)
        return str(e)


async def send_rss(text, chat_id, thread_id):
    try:
        return await TgClient.bot.send_message(
            chat_id=chat_id,
            text=text,
            disable_web_page_preview=True,
            message_thread_id=thread_id,
            disable_notification=True,
        )
    except (FloodWait, FloodPremiumWait) as f:
        LOGGER.warning(str(f))
        await sleep(f.value * 1.2)
        return await send_rss(text, chat_id, thread_id)
    except Exception as e:
        LOGGER.error(str(e), exc_info=True)
        return str(e)


async def delete_message(*args):
    messages = [msg for msg in args if isinstance(msg, Message)]
    if not messages:
        return

    results = await gather(
        *(msg.delete() for msg in messages),
        return_exceptions=True,
    )

    for msg, result in zip(messages, results):
        if isinstance(result, Exception):
            LOGGER.error(
                f"Delete failed | "
                f"Chat: {msg.chat.id if msg.chat else 'Unknown'} | "
                f"Message ID: {msg.id} | "
                f"Service: {bool(msg.service)} | "
                f"Error: {result}"
            )


async def delete_links(message, *, extra_ids=()):
    """Delete original inputs only after a caller confirms successful completion."""
    if not Config.DELETE_LINKS or not isinstance(message, Message):
        return
    if getattr(message, "_batch_child", False):
        return
    # Auto-leech may create several independent tasks from one shared message.
    # An individual child's success must never remove that common source.
    if getattr(message, "task_id", message.id) != message.id:
        return
    reply = message.reply_to_message
    if reply and getattr(reply, "service", None):
        reply = None
    await delete_message(message, reply)
    # Multi uses validated source message IDs from the same chat/topic.
    seen = {message.id, getattr(reply, "id", None)}
    chunk = []
    for mid in extra_ids:
        if mid in seen:
            continue
        seen.add(mid)
        chunk.append(mid)
        if len(chunk) == 100:
            try:
                await TgClient.bot.delete_messages(message.chat.id, chunk)
            except Exception:
                LOGGER.warning("Could not delete completed multi sources", exc_info=True)
            chunk = []
    if chunk:
        try:
            await TgClient.bot.delete_messages(message.chat.id, chunk)
        except Exception:
            LOGGER.warning("Could not delete completed multi sources", exc_info=True)


async def auto_delete_message(*args, stime=90):
    await sleep(stime)
    await delete_message(*args)


async def delete_status():
    for key, data in list(status_dict.items()):
        async with panel_lock(key):
            if status_dict.get(key) is not data:
                continue
            status_dict.pop(key, None)
            try:
                async with timeout(10):
                    await delete_message(data["message"])
            except Exception as exc:
                LOGGER.warning("Panel deletion failed (%s)", type(exc).__name__)


async def get_tg_link_message(link):
    message = None
    links = []
    if link.startswith(
        (
            "https://t.me/",
            "https://telegram.me/",
            "https://telegram.dog/",
            "https://telegram.space/",
        )
    ):
        private = False
        msg = re_match(
            r"https:\/\/(t\.me|telegram\.me|telegram\.dog|telegram\.space)\/(?:c\/)?([^\/]+)(?:\/[^\/]+)?\/([0-9-]+)",
            link,
        )
    else:
        private = True
        msg = re_match(
            r"tg:\/\/(openmessage)\?user_id=([0-9]+)&message_id=([0-9-]+)", link
        )
        if not TgClient.user:
            raise TgLinkException("USER_SESSION_STRING required for this private link!")            

    if msg is None:
        raise TgLinkException(
            "Invalid Telegram message link! Please provide a valid message URL."
        )
    chat = msg[2]
    msg_id = msg[3]
    if "-" in msg_id:
        start_id, end_id = msg_id.split("-")
        msg_id = start_id = int(start_id)
        end_id = int(end_id)
        btw = end_id - start_id
        if btw < 0:
            raise TgLinkException("The end message must follow the start message.")
        if Config.DISABLE_MULTI or (Config.MULTI_LIMIT and btw+1 > int(Config.MULTI_LIMIT)):
            raise TgLinkException("Telegram range disabled or above MULTI_LIMIT.")
        if private:
            link = link.split("&message_id=")[0]
            links.append(f"{link}&message_id={start_id}")
            for _ in range(btw):
                start_id += 1
                links.append(f"{link}&message_id={start_id}")
        else:
            link = link.rsplit("/", 1)[0]
            links.append(f"{link}/{start_id}")
            for _ in range(btw):
                start_id += 1
                links.append(f"{link}/{start_id}")
    else:
        msg_id = int(msg_id)

    if chat.isdigit():
        chat = int(chat) if private else int(f"-100{chat}")

    if not private:
        try:
            message = await TgClient.bot.get_messages(chat_id=chat, message_ids=msg_id)
            if message.empty:
                private = True
        except Exception as e:
            private = True
            if not TgClient.user:
                raise e

    if not private:
        return (links, "bot") if links else (message, "bot")
    elif TgClient.user:
        try:
            user_message = await TgClient.user.get_messages(
                chat_id=chat, message_ids=msg_id
            )
        except Exception as e:
            raise TgLinkException(
                f"You don't have access to this chat!. ERROR: {e}"
            ) from e
        if not user_message.empty:
            return (links, "user") if links else (user_message, "user")
    else:
        raise TgLinkException("Private: Please report!")


def status_too_long(result):
    return isinstance(result, str) and "MESSAGE_TOO_LONG" in result.upper()


async def send_status_page(msg, sid, is_user, page_no=1, status="All", page_step=1):
    text, buttons = await get_readable_message(sid, is_user, page_no, status, page_step)
    if text is None:
        return None, None, False
    message = await send_message(msg, text, buttons, block=False)
    compact = status_too_long(message)
    if compact:
        text, buttons = await get_readable_message(
            sid, is_user, page_no, status, page_step, compact=True
        )
        if text is not None:
            message = await send_message(msg, text, buttons, block=False)
    return message, text, compact


async def update_status_message(sid, force=False):
    if intervals["stopAll"]:
        return
    try:
        async with panel_lock(sid), timeout(15):
            if not status_dict.get(sid):
                if obj := intervals["status"].get(sid):
                    obj.cancel()
                    del intervals["status"][sid]
                return
            if not force and time() - status_dict[sid]["time"] < 3:
                return
            status_dict[sid]["time"] = time()
            page_no = status_dict[sid]["page_no"]
            status = status_dict[sid]["status"]
            is_user = status_dict[sid]["is_user"]
            page_step = status_dict[sid]["page_step"]
            text, buttons = await get_readable_message(
                sid, is_user, page_no, status, page_step,
                compact=status_dict[sid].get("status_compact", False),
            )
            if text is None:
                del status_dict[sid]
                if obj := intervals["status"].get(sid):
                    obj.cancel()
                    del intervals["status"][sid]
                return
            if text != status_dict[sid]["message"].text:
                message = await edit_message(
                    status_dict[sid]["message"], text, buttons, block=False
                )
                if status_too_long(message):
                    status_dict[sid]["status_compact"] = True
                    page_no = status_dict[sid]["page_no"]
                    text, buttons = await get_readable_message(
                        sid, is_user, page_no, status, page_step, compact=True
                    )
                    if text is not None:
                        message = await edit_message(
                            status_dict[sid]["message"], text, buttons, block=False
                        )
                    if text is None or status_too_long(message):
                        # Keep the current panel and its timer alive for a later refresh.
                        LOGGER.warning("Status %s exceeded Telegram's text limit", sid)
                        return
                if isinstance(message, str):
                    if message.startswith("Telegram says: [40"):
                        del status_dict[sid]
                        if obj := intervals["status"].get(sid):
                            obj.cancel()
                            del intervals["status"][sid]
                    else:
                        LOGGER.error(
                            f"Status with id: {sid} haven't been updated. Error: {message}"
                        )
                    return
                status_dict[sid]["message"].text = text
                status_dict[sid]["time"] = time()
    except TimeoutError:
        LOGGER.warning("Status refresh timed out for %s", sid)
    except Exception:
        LOGGER.exception("Status panel unavailable for %s", sid)


async def send_status_message(msg, user_id=0):
    if intervals["stopAll"]:
        return
    sid = user_id or msg.chat.id
    is_user = bool(user_id)
    try:
        async with panel_lock(sid), timeout(15):
            if sid in status_dict:
                page_no = status_dict[sid]["page_no"]
                status = status_dict[sid]["status"]
                page_step = status_dict[sid]["page_step"]
                message, text, compact = await send_status_page(
                    msg, sid, is_user, page_no, status, page_step
                )
                if text is None:
                    del status_dict[sid]
                    if obj := intervals["status"].get(sid):
                        obj.cancel()
                        del intervals["status"][sid]
                    return
                old_message = status_dict[sid]["message"]
                if not isinstance(message, Message):
                    LOGGER.error(
                        f"Status with id: {sid} haven't been sent. Error: {message}"
                    )
                    return
                await delete_message(old_message)
                message.text = text
                status_dict[sid].update({"message": message, "time": time(), "status_compact": compact})
            else:
                message, text, compact = await send_status_page(msg, sid, is_user)
                if text is None:
                    return
                if not isinstance(message, Message):
                    LOGGER.error(
                        f"Status with id: {sid} haven't been sent. Error: {message}"
                    )
                    return
                message.text = text
                status_dict[sid] = {
                    "message": message,
                    "time": time(),
                    "page_no": 1,
                    "page_step": 1,
                    "status": "All",
                    "is_user": is_user,
                    "status_compact": compact,
                }
            if not intervals["status"].get(sid) and not is_user:
                intervals["status"][sid] = SetInterval(
                    Config.STATUS_UPDATE_INTERVAL, update_status_message, sid
                )
    except TimeoutError:
        LOGGER.warning("Status refresh timed out for %s", sid)
    except Exception:
        LOGGER.exception("Status panel unavailable for %s", sid)


async def open_drive_clean(message):
    from ... import bot_cache, categories_dict, user_data
    from ..ext_utils.bot_utils import fetch_drive_cat
    from .button_build import ButtonMaker
    from pyrogram.enums import ButtonStyle

    user_id = message.from_user.id
    msg_id = message.id
    buttons = ButtonMaker()
    dcats = fetch_drive_cat(user_id)
    default_id = user_data.get(user_id, {}).get("GDRIVE_ID") or Config.GDRIVE_ID
    default_index = user_data.get(user_id, {}).get("INDEX_URL") or Config.INDEX_URL
    merged = {
        "Default": {"drive_id": default_id, "index_link": default_index},
        **dcats,
        **categories_dict,
    }
    first_cat = None
    for i, name in enumerate(merged):
        if i == 0:
            first_cat = name
        buttons.data_button(
            f"{'✓️' if i == 0 else ''} {name}",
            f"gdccat {user_id} {msg_id} {name.replace(' ', '_')}",
        )
    buttons.data_button(
        "Cancel",
        f"gdccat {user_id} {msg_id} ccancel",
        position="footer",
        style=ButtonStyle.DANGER,
    )
    prompt = await send_message(
        message,
        f"<b>Select Drive Category to Clean</b>\n\n"
        f"<b>Category:</b> <code>{first_cat or 'None'}</code>\n\n"
        f"<b>Timeout:</b> 60 sec",
        buttons.build_menu(3),
    )
    start_time = time()
    first_id = merged.get(first_cat, {}).get("drive_id") if first_cat else None
    bot_cache[msg_id] = [first_id, False, False, start_time, first_cat]
    while time() - start_time <= 60:
        await sleep(0.5)
        if bot_cache[msg_id][1] or bot_cache[msg_id][2]:
            break
    drive_id = bot_cache[msg_id][0]
    is_cancelled = bot_cache[msg_id][1]
    cat_name = bot_cache[msg_id][4]
    if not is_cancelled:
        await delete_message(prompt)
    else:
        await edit_message(prompt, "<b>Task Cancelled</b>")
    del bot_cache[msg_id]
    return drive_id, is_cancelled, cat_name
