from asyncio import CancelledError, sleep
from logging import getLogger
from os import path as ospath, walk
from re import match as re_match, sub as re_sub
from time import time

from aioshutil import rmtree
from natsort import natsorted
from PIL import Image
from html import unescape as html_unescape
from pyrogram import enums
from pyrogram.errors import BadRequest, FloodWait, RPCError

try:
    from pyrogram.errors import FloodPremiumWait
except ImportError:
    FloodPremiumWait = FloodWait
from aiofiles.os import (
    path as aiopath,
    remove,
    rename,
)
from pyrogram.types import (
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
)
from tenacity import (
    RetryError,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from ....core.config_manager import Config
from ....core.tg_client import TgClient
from ...ext_utils.bot_utils import sync_to_async
from ...ext_utils.files_utils import get_base_name, is_archive
from ...ext_utils.status_utils import get_readable_file_size, get_readable_time
from ...telegram_helper.message_utils import send_message
from ...telegram_helper.panel_theme import themed_message
from ...ext_utils.media_utils import (
    get_audio_thumbnail,
    get_document_type,
    get_media_info,
    get_multiple_frames_thumbnail,
    get_video_thumbnail,
    get_md5_hash,
    is_video_split,
)
from ...ext_utils.tmdb_utils import get_poster_thumb
from ...telegram_helper.message_utils import delete_message

from .photo_albums import album_size, eligible_photo, stage_photo, publish_photos, confirmed_group, check_cancelled, send_photo_with_repair, PhotoRepairError

LOGGER = getLogger(__name__)


def _should_retry(error):
    if isinstance(error, BadRequest):
        if "ENTITY_BOUNDS_INVALID" in str(error):
            return False
    return True


class TelegramUploader:
    def __init__(self, listener, path):
        self._last_uploaded = 0
        self._processed_bytes = 0
        self._listener = listener
        self._path = path
        self._client = None
        self._start_time = time()
        self._total_files = 0
        self._thumb = self._listener.thumb or f"thumbnails/{listener.user_id}.jpg"
        self._msgs_dict = {}
        self._pm_msgs_dict = {}
        self._pm_copy_failures = 0
        self._dual_dump_pm = False
        self._custom_msgs_dict = {}
        self._custom_log_msg = None
        self._custom_chat_id = None
        self._custom_thread_id = None
        self._corrupted = 0
        self._is_corrupted = False
        self._media_dict = {"videos": {}, "documents": {}}
        self._up_path = ""
        self._lprefix = ""
        self._lsuffix = ""
        self._lcaption = ""
        self._lfont = ""
        self._bot_pm = False
        self._media_group = False
        self._photo_album_size = 0
        self._is_private = False
        self._sent_msg = None
        self._log_msg = None
        self._user_session = self._listener.user_transmission
        self._error = ""

    @staticmethod
    def _is_entity_bounds_error(error):
        return "ENTITY_BOUNDS_INVALID" in str(error)

    @staticmethod
    def _plain_caption(caption):
        if not caption:
            return ""
        text = re_sub(r"<[^>]+>", "", caption)
        return html_unescape(text)

    async def _send_with_caption_fallback(self, sender, **kwargs):
        try:
            kwargs["parse_mode"] = enums.ParseMode.HTML
            return await self._flood_retry(sender, **kwargs)
        except BadRequest as err:
            if not self._is_entity_bounds_error(err):
                raise

            LOGGER.warning(
                "ENTITY_BOUNDS_INVALID for %s; retrying with plain-text caption",
                self._up_path,
            )

            kwargs["caption"] = self._plain_caption(kwargs.get("caption", ""))
            kwargs["parse_mode"] = enums.ParseMode.DISABLED

            return await self._flood_retry(sender, **kwargs)

    async def _upload_progress(self, current, _):
        if self._listener.is_cancelled:
            if self._user_session:
                TgClient.user.stop_transmission()
            else:
                self._listener.client.stop_transmission()
        chunk_size = current - self._last_uploaded
        self._last_uploaded = current
        self._processed_bytes += chunk_size

    async def _user_settings(self):
        settings_map = {
            "MEDIA_GROUP": ("_media_group", False),
            "BOT_PM": ("_bot_pm", False),
            "PRIVATE_OUTPUT": ("_private_output", False),
            "LEECH_PREFIX": ("_lprefix", ""),
            "LEECH_SUFFIX": ("_lsuffix", ""),
            "LEECH_CAPTION": ("_lcaption", ""),
            "LEECH_FONT": ("_lfont", ""),
        }

        self._smart_autorename = getattr(self._listener, "smart_autorename", False)
        self._auto_thumbnail = getattr(self._listener, "auto_thumbnail", True)

        for key, (attr, default) in settings_map.items():
            setattr(
                self,
                attr,
                (self._listener.user_dict.get(key, getattr(Config, key, default))
                 if key == "MEDIA_GROUP" else
                 self._listener.user_dict.get(key) or getattr(Config, key, default)),
            )

        self._photo_album_size = album_size(self._listener.user_dict.get(
            "PHOTO_ALBUM_SIZE", getattr(Config, "PHOTO_ALBUM_SIZE", 0)))

        if self._thumb != "none" and not await aiopath.exists(self._thumb):
            self._thumb = None

    async def _flood_retry(self, operation, *args, **kwargs):
        # Only repeat the RPC Telegram explicitly rejected. Retain the task's
        # queue slot and any messages already delivered to other destinations.
        while not self._listener.is_cancelled:
            try:
                return await operation(*args, **kwargs)
            except (FloodWait, FloodPremiumWait) as exc:
                seconds = max(1, int(exc.value) + 1)
                LOGGER.warning("Telegram upload %s delayed for %ds",
                               getattr(operation, "__name__", "request"), seconds)
                for _ in range(seconds):
                    if self._listener.is_cancelled:
                        return None
                    await sleep(1)
        return None

    async def _msg_to_reply(self):
        try:
            await self._initialize_reply()
            if self._listener.is_cancelled:
                return False
            if self._sent_msg is None or not getattr(self._sent_msg, "chat", None):
                raise RuntimeError("Telegram did not return a valid upload reply target.")
            return True
        except Exception as exc:
            if not self._listener.is_cancelled:
                await self._listener.on_upload_error(str(exc) or type(exc).__name__)
            return False

    async def _initialize_reply(self):
        if self._listener.up_dest:
            msg_link = (
                self._listener.message.link if self._listener.is_super_chat else ""
            )
            msg = f"""<b>[ MONARCH // CLOUD ]</b>\n<b>LEECH STARTED</b>
├ <b>User :</b> {self._listener.user.mention} ( #ID{self._listener.user_id} ){f"\n├ <b>Message Link :</b> <a href='{msg_link}'>Click Here</a>" if msg_link else ""}
└ <b>Source :</b> <a href='{self._listener.source_url}'>Click Here</a>"""
            await self._flood_retry(TgClient.bot.resolve_peer, self._listener.up_dest)
            self._log_msg = await self._flood_retry(TgClient.bot.send_message,
                chat_id=self._listener.up_dest,
                text=themed_message(msg),
                disable_web_page_preview=True,
                message_thread_id=self._listener.chat_thread_id,
                disable_notification=True,
            )
            if self._listener.is_cancelled:
                return
            if self._log_msg is None:
                raise RuntimeError("Telegram did not return the leech start message.")
            self._sent_msg = self._log_msg
            if self._user_session:
                self._sent_msg = await self._flood_retry(TgClient.user.get_messages,
                    chat_id=self._sent_msg.chat.id,
                    message_ids=self._sent_msg.id,
                )
            else:
                self._is_private = self._sent_msg.chat.type.name == "PRIVATE"
            if self._listener.leech_dest:
                try:
                    leech_dest = str(self._listener.leech_dest)
                    thread_id = None
                    if leech_dest.startswith(("b:", "u:", "h:")):
                        leech_dest = leech_dest[2:]
                    if "|" in leech_dest:
                        leech_dest, thread_id = leech_dest.split("|", 1)
                        thread_id = int(thread_id)
                    if leech_dest.lower() == "pm":
                        leech_dest = self._listener.user_id
                    elif leech_dest.lstrip("-").isdigit():
                        leech_dest = int(leech_dest)
                    self._custom_chat_id = leech_dest
                    self._custom_thread_id = thread_id
                    self._custom_log_msg = await self._flood_retry(self._log_msg.copy,
                        chat_id=leech_dest,
                        message_thread_id=thread_id,
                    )
                except Exception as e:
                    if not self._listener.is_cancelled:
                        LOGGER.error(
                            f"Failed to copy 'Leech Started' message to {self._listener.leech_dest}: {e}"
                        )
                        await send_message(
                            self._listener.user_id,
                            f"Failed to send 'Leech Started' message to {self._listener.leech_dest}\n{e}",
                        )

        elif self._user_session:
            self._sent_msg = await self._flood_retry(TgClient.user.get_messages,
                chat_id=self._listener.message.chat.id,
                message_ids=(self._listener.message.id if hasattr(self._listener, "batch")
                             else self._listener.mid)
            )
            if self._sent_msg is None:
                self._sent_msg = await self._flood_retry(TgClient.user.send_message,
                    chat_id=self._listener.message.chat.id,
                    text="Deleted Cmd Message! Don't delete the cmd message again!",
                    disable_web_page_preview=True,
                    disable_notification=True,
                )
        else:
            self._sent_msg = self._listener.message

    async def _prepare_file(self, pre_file_, dirpath):
        orig_filenames = self._listener.file_details.get("orig_filenames", {})
        orig_filename = orig_filenames.get(
            pre_file_
        ) or self._listener.file_details.get("orig_filename")
        cap_file_ = (
            orig_filename if (orig_filename and self._smart_autorename) else pre_file_
        )
        file_ = pre_file_

        if self._lprefix:
            cap_file_ = self._lprefix.replace(r"\s", " ") + file_
            self._lprefix = re_sub(r"<.*?>", "", self._lprefix).replace(r"\s", " ")
            if not file_.startswith(self._lprefix):
                file_ = f"{self._lprefix}{file_}"

        if self._lsuffix:
            split_match = re_match(
                r"(?i)(?P<stem>.*?)(?P<ext>\.(?:mkv|mp4|webm|avi|flv|mov|m4v|3gp|ts|m2ts|wmv|asf))(?P<split>\.0*\d+)$",
                cap_file_,
            )
            if split_match:
                cap_file_ = f"{split_match.group('stem')}{self._lsuffix.replace(r'\\s', ' ')}{split_match.group('ext')}{split_match.group('split')}"
            else:
                name, ext = ospath.splitext(cap_file_)
                cap_file_ = name + self._lsuffix.replace(r"\s", " ") + ext
            self._lsuffix = re_sub(r"<.*?>", "", self._lsuffix).replace(r"\s", " ")

        cap_mono = (
            f"<{Config.LEECH_FONT}>{cap_file_}</{Config.LEECH_FONT}>"
            if Config.LEECH_FONT
            else cap_file_
        )
        if self._smart_autorename:
            cap_mono = f"<blockquote>{cap_mono}</blockquote>"
        if self._lcaption:
            self._lcaption = re_sub(
                r"(\\\||\\\{|\\\}|\\s)",
                lambda m: {r"\|": "%%", r"\{": "&%&", r"\}": "$%$", r"\s": " "}[
                    m.group(0)
                ],
                self._lcaption,
            )

            parts = self._lcaption.split("|")
            parts[0] = re_sub(
                r"\{([^}]+)\}", lambda m: f"{{{m.group(1).lower()}}}", parts[0]
            )
            up_path = ospath.join(dirpath, pre_file_)

            # Use original metadata if preserved during split
            base_name_match = re_match(
                r"^(.+?)(?:\.[0-9]+|\.part[0-9]+\..+)$", pre_file_
            )
            orig_name = base_name_match.group(1) if base_name_match else pre_file_

            if orig_name in self._listener.file_details.get("media_info", {}):
                dur, qual, lang, subs = self._listener.file_details["media_info"][
                    orig_name
                ]
            else:
                dur, qual, lang, subs = await get_media_info(up_path, True)
            display_orig = (
                orig_filename
                or self._listener.file_details.get("orig_filename")
                or pre_file_
            )
            display_filename = file_ if self._smart_autorename else cap_file_
            smart_meta = (
                self._listener.file_details.get("smart_metadata", {}).get(pre_file_)
                or self._listener.file_details.get("smart_metadata", {}).get(orig_name)
                or {}
            )
            if not smart_meta and (self._smart_autorename or orig_filename):
                try:
                    from ...ext_utils.smart_autorename import parse_smart_filename

                    ctx = parse_smart_filename(display_orig)
                    smart_meta = {
                        "show_name": ctx.title or "",
                        "season": f"{ctx.season:02d}" if ctx.season is not None else "",
                        "episode": f"{ctx.episode_start:02d}"
                        if ctx.episode_start is not None
                        else "",
                        "title": "",
                        "year": str(ctx.year or ""),
                        "source": ctx.ott or "",
                        "codec": ctx.filename_codec or "",
                    }
                except Exception:
                    smart_meta = {}

            def _html_safe(value):
                from html import escape

                return escape(str(value or ""))

            md5_value = ""

            if "{md5_hash}" in parts[0]:
                md5_value = await sync_to_async(
                    get_md5_hash, up_path
                )

            cap_mono = parts[0].format(
                filename=_html_safe(display_filename),
                orig_filename=_html_safe(display_orig),
                smart_filename=_html_safe(pre_file_),
                size=_html_safe(get_readable_file_size(await aiopath.getsize(up_path))),
                duration=_html_safe(get_readable_time(dur)),
                quality=_html_safe(qual),
                languages=_html_safe(lang),
                subtitles=_html_safe(subs),
                md5_hash=_html_safe(md5_value),
                mime_type=_html_safe(
                    self._listener.file_details.get("mime_type", "text/plain")
                ),
                prefilename=_html_safe(display_orig),
                precaption=self._listener.file_details.get("caption", ""),
                show_name=_html_safe(smart_meta.get("show_name", "")),
                season=_html_safe(smart_meta.get("season", "")),
                episode=_html_safe(smart_meta.get("episode", "")),
                title=_html_safe(smart_meta.get("title", "")),
                year=_html_safe(smart_meta.get("year", "")),
                source=_html_safe(smart_meta.get("source", "")),
                codec=_html_safe(smart_meta.get("codec", "")),
            )

            for part in parts[1:]:
                if not part:
                    continue
                args = part.split(":")
                if len(args) > 2 and args[-1].isdigit():
                    count = int(args[-1])
                    search_str = ":".join(args[:-2])
                    replace_str = args[-2]
                elif len(args) >= 2:
                    count = -1
                    search_str = ":".join(args[:-1])
                    replace_str = args[-1]
                else:
                    count = -1
                    search_str = args[0]
                    replace_str = ""
                cap_mono = cap_mono.replace(search_str, replace_str, count)
            cap_mono = re_sub(
                r"%%|&%&|\$%\$",
                lambda m: {"%%": "|", "&%&": "{", "$%$": "}"}[m.group()],
                cap_mono,
            )

        if len(file_) > 255:
            if is_archive(file_):
                name = get_base_name(file_)
                ext = file_.split(name, 1)[1]
            elif match := re_match(r".+(?=\..+\.0*\d+$)|.+(?=\.part\d+\..+$)", file_):
                name = match.group(0)
                ext = file_.split(name, 1)[1]
            elif len(fsplit := ospath.splitext(file_)) > 1:
                name = fsplit[0]
                ext = fsplit[1]
            else:
                name = file_
                ext = ""
            if self._lsuffix:
                ext = f"{self._lsuffix}{ext}"
            name = name[: 255 - len(ext)]
            file_ = f"{name}{ext}"
        elif self._lsuffix:
            name, ext = ospath.splitext(file_)
            file_ = f"{name}{self._lsuffix}{ext}"

        if pre_file_ != file_:
            new_path = ospath.join(dirpath, file_)
            await rename(self._up_path, new_path)
            self._up_path = new_path

        return cap_mono

    def _album_topic(self):
        if self._listener.up_dest:
            return self._listener.chat_thread_id
        msg = self._listener.message
        return (getattr(msg, "_batch_topic", None)
                or getattr(msg, "message_thread_id", None)
                or getattr(msg, "reply_to_top_message_id", None))

    def _album_client(self):
        return TgClient.user if self._user_session else self._listener.client

    async def _send_screenshots(self, dirpath, outputs):
        for i in range(0, len(outputs), 10):
            if self._listener.is_cancelled:
                return
            batch = outputs[i:i + 10]
            inputs = [
                InputMediaPhoto(ospath.join(dirpath, p), p.rsplit("/", 1)[-1])
                for p in batch
            ]
            if len(batch) == 1:
                async def send_single(sender, **kwargs):
                    return [await self._flood_retry(
                        sender, photo=inputs[0].media, caption=inputs[0].caption,
                        disable_notification=True, **kwargs)]
                if Config.BOT_PM and not self._listener.leech_dest:
                    await send_single(TgClient.bot.send_photo, chat_id=self._listener.user_id)
                screenshot_msgs = await send_single(self._sent_msg.reply_photo, quote=True)
            else:
                if Config.BOT_PM and not self._listener.leech_dest:
                    await self._flood_retry(TgClient.bot.send_media_group,
                        chat_id=self._listener.user_id, media=inputs, disable_notification=True)
                screenshot_msgs = await self._flood_retry(self._sent_msg.reply_media_group,
                    media=inputs, quote=True, disable_notification=True)
            if self._listener.is_cancelled:
                return
            screenshot_msgs = confirmed_group(screenshot_msgs, len(batch))
            self._sent_msg = screenshot_msgs[-1]
            if self._listener.leech_dest and self._custom_chat_id is not None:
                for screenshot_msg in screenshot_msgs:
                    try:
                        await self._flood_retry(TgClient.bot.copy_message,
                            chat_id=self._custom_chat_id,
                            from_chat_id=screenshot_msg.chat.id,
                            message_id=screenshot_msg.id,
                            message_thread_id=self._custom_thread_id,
                        )
                    except Exception as e:
                        if not self._listener.is_cancelled:
                            LOGGER.error(f"Failed to copy screenshot to {self._listener.leech_dest}: {e}")

    async def _send_media_group(self, subkey, key, refs):
        # Never depend on the old reply anchor (CLEAN_LOG_MSG can delete it).
        # Keep original messages and link mappings unless the full group exists.
        self._media_dict[key].pop(subkey, None)
        client = self._listener.client if self._listener.hybrid_leech else self._album_client()
        messages = []
        for chat_id, msg_id in refs:
            message = await self._flood_retry(client.get_messages,
                chat_id=chat_id, message_ids=msg_id)
            if not message or not getattr(message, "id", None):
                return
            messages.append(message)
        cls = InputMediaVideo if key == "videos" else InputMediaDocument
        field = "video" if key == "videos" else "document"
        media = [cls(media=getattr(m, field).file_id, caption=m.caption or "",
                     caption_entities=m.caption_entities, parse_mode=enums.ParseMode.DISABLED)
                 for m in messages]
        sent = await self._flood_retry(client.send_media_group,
            chat_id=messages[0].chat.id, message_thread_id=self._album_topic(),
            media=media, disable_notification=True)
        if self._listener.is_cancelled:
            return
        sent = confirmed_group(sent, len(messages))
        for old, new in zip(messages, sent):
            if old.link in self._msgs_dict:
                self._msgs_dict[new.link] = self._msgs_dict.pop(old.link)
        self._sent_msg = sent[-1]
        for old in messages:
            try:
                await delete_message(old)
            except Exception as exc:
                LOGGER.warning("Could not delete original split message: %s", exc)

    async def _flush_split_groups(self, next_path=None):
        match = re_match(r".+(?=\.0*\d+$)|.+(?=\.part\d+\..+$)", next_path or "")
        for key, value in self._media_dict.items():
            for stem, refs in list(value.items()):
                if match and match.group(0) == stem and len(refs) < 10:
                    continue
                value.pop(stem, None)
                if len(refs) >= 2:
                    try:
                        await self._send_media_group(stem, key, refs)
                    except Exception as exc:
                        LOGGER.warning("Split regrouping skipped; original messages retained: %s", exc)

    async def _queue_split_message(self, original):
        if not self._media_group or self._private_output or self._listener.is_cancelled:
            return
        msg = self._sent_msg
        key = "documents" if getattr(msg, "document", None) else "videos" if getattr(msg, "video", None) else None
        match = re_match(r".+(?=\.0*\d+$)|.+(?=\.part\d+\..+$)", original)
        if key and match:
            refs = self._media_dict[key].setdefault(match.group(0), [])
            refs.append((msg.chat.id, msg.id))
            if len(refs) == 10:
                await self._flush_split_groups()

    async def _select_upload_session(self, size):
        if self._listener.hybrid_leech and self._listener.user_transmission:
            self._user_session = size > 2097152000
            msg = await self._flood_retry(self._album_client().get_messages,
                chat_id=self._sent_msg.chat.id, message_ids=self._sent_msg.id)
            if not msg or not getattr(msg, "chat", None):
                if not self._listener.is_cancelled:
                    raise RuntimeError("Telegram upload reply target is unavailable.")
            else:
                self._sent_msg = msg

    async def _after_upload(self, path):
        if self._log_msg and not self._log_deleted and Config.CLEAN_LOG_MSG:
            await delete_message(self._log_msg, self._custom_log_msg)
            self._log_deleted = True
        try:
            if await aiopath.exists(path):
                await remove(path)
        except OSError as exc:
            LOGGER.warning("Uploaded file cleanup failed: %s", exc)

    async def _upload_one(self, item):
        path, name, caption, original, size = item
        self._up_path = path
        self._last_uploaded = 0
        anchor = self._sent_msg
        try:
            await self._flush_split_groups(original)
            await self._select_upload_session(size)
            anchor = self._sent_msg
            if self._listener.is_cancelled:
                return
            uploaded = await self._upload_file(caption, name, original)
            if self._listener.is_cancelled:
                return
            if not uploaded:
                raise RuntimeError("Telegram did not confirm upload.")
            if (not self._dual_dump_pm and not self._is_corrupted
                    and (self._listener.is_super_chat or self._listener.up_dest)
                    and not self._is_private):
                self._msgs_dict[self._sent_msg.link] = name
            await self._queue_split_message(original)
            if (getattr(self, "_private_output", False) and not self._is_private
                    and self._sent_msg.chat.id == self._listener.message.chat.id):
                self._sent_msg = anchor
            await sleep(1)
            if not self._listener.is_cancelled:
                await self._after_upload(path)
        except Exception as err:
            if not self._sent_msg or not getattr(self._sent_msg, "id", None):
                self._sent_msg = anchor
            self._upload_failed(err)

    def _upload_failed(self, err, count=1):
        if isinstance(err, RetryError):
            LOGGER.info("Total Attempts: %s", err.last_attempt.attempt_number)
            err = err.last_attempt.exception()
        LOGGER.error("%s. Path: %s", err, self._up_path, exc_info=True)
        self._error = str(err) or type(err).__name__
        self._corrupted += count

    async def _copy_photo_album(self, sent, names):
        custom = self._listener.leech_dest and self._custom_chat_id is not None
        pm = (self._bot_pm or self._private_output) and not self._listener.leech_dest
        if not (custom or pm):
            return
        dest = self._custom_chat_id if custom else self._listener.user_id
        try:
            copied = await self._flood_retry(TgClient.bot.copy_media_group,
                chat_id=dest, from_chat_id=sent[0].chat.id, message_id=sent[0].id,
                message_thread_id=self._custom_thread_id if custom else None,
                reply_to_message_id=None if custom else getattr(self._listener.pm_msg, "id", None),
                disable_notification=True)
            if self._listener.is_cancelled:
                return
            copied = confirmed_group(copied, len(sent))
            for msg, name in zip(copied, names):
                if custom and msg.link:
                    self._custom_msgs_dict[msg.link] = name
                elif self._dual_dump_pm:
                    self._pm_msgs_dict[msg.id] = name
            if (pm and self._private_output and not self._is_private
                    and sent[0].chat.id == self._listener.message.chat.id):
                await TgClient.bot.delete_messages(chat_id=sent[0].chat.id,
                    message_ids=[msg.id for msg in sent])
        except BadRequest:
            # Explicit RPC rejection: use the original individual copy route.
            for msg, name in zip(sent, names):
                self._sent_msg = msg
                if custom:
                    try:
                        copied = await self._flood_retry(TgClient.bot.copy_message,
                            chat_id=dest, from_chat_id=msg.chat.id, message_id=msg.id,
                            message_thread_id=self._custom_thread_id)
                        if copied and copied.link:
                            self._custom_msgs_dict[copied.link] = name
                    except Exception:
                        LOGGER.exception("Could not copy photo to custom destination")
                else:
                    await self._copy_media(name)
        except Exception as exc:
            if self._dual_dump_pm:
                self._pm_copy_failures += len(sent)
            LOGGER.warning("Photo album destination copy failed: %s", exc)
        finally:
            self._sent_msg = sent[-1]

    async def _upload_photos(self, items):
        if len(items) == 1:
            await self._upload_one(items[0])
            return
        await self._flush_split_groups()
        before = self._processed_bytes
        try:
            await self._select_upload_session(items[0][4])
            check_cancelled(self._listener)
            client = self._album_client()
            anchor = self._sent_msg
            chat, topic = self._sent_msg.chat.id, self._album_topic()
            staged = []
            for path, name, caption, original, size in items:
                self._up_path = path
                self._last_uploaded = 0
                file_id = await stage_photo(client, chat, path, self._upload_progress,
                    self._flood_retry, lambda: check_cancelled(self._listener))
                self._processed_bytes += size - self._last_uploaded
                staged.append((file_id, caption))
            check_cancelled(self._listener)
            sent = await publish_photos(client, chat, topic, staged,
                self._flood_retry, self._plain_caption)
        except (BadRequest, PhotoRepairError):
            # Telegram explicitly refused the album or local photo preparation failed; retain the normal photo/
            # document fallback and do not double count staged bytes.
            self._processed_bytes = before
            for item in items:
                if self._listener.is_cancelled:
                    break
                await self._upload_one(item)
            return
        except Exception as exc:
            self._processed_bytes = before
            self._upload_failed(exc, len(items))
            return
        if self._listener.is_cancelled:
            return
        self._sent_msg = sent[-1]
        names = [item[1] for item in items]
        if ((self._listener.is_super_chat or self._listener.up_dest) and not self._is_private):
            for msg, name in zip(sent, names):
                self._msgs_dict[msg.link] = name
        await self._copy_photo_album(sent, names)
        if (self._private_output and not self._is_private
                and chat == self._listener.message.chat.id):
            self._sent_msg = anchor
        if self._listener.is_cancelled:
            return
        for item in items:
            if self._listener.is_cancelled:
                return
            await self._after_upload(item[0])
        await sleep(1)

    async def _copy_media(self, file_name=None):
        try:
            if (self._bot_pm or self._private_output) and not self._listener.leech_dest:
                copied = await self._flood_retry(TgClient.bot.copy_message,
                    chat_id=self._listener.user_id,
                    from_chat_id=self._sent_msg.chat.id,
                    message_id=self._sent_msg.id,
                    reply_to_message_id=(
                        getattr(self._listener.pm_msg, "id", None)
                    ),
                )
                if self._dual_dump_pm:
                    if copied and getattr(copied, "id", None):
                        self._pm_msgs_dict[copied.id] = file_name
                    else:
                        self._pm_copy_failures += 1
                if (
                    copied and getattr(copied, "id", None)
                    and self._private_output
                    and self._sent_msg.chat.id == self._listener.message.chat.id
                    and not self._is_private
                ):
                    try:
                        await TgClient.bot.delete_messages(
                            chat_id=self._sent_msg.chat.id,
                            message_ids=self._sent_msg.id,
                        )
                    except Exception:
                        pass
        except Exception as err:
            if self._dual_dump_pm:
                self._pm_copy_failures += 1
            if not self._listener.is_cancelled:
                LOGGER.error(f"Failed To Send in BotPM:\n{str(err)}")

    async def upload(self):
        await self._user_settings()
        res = await self._msg_to_reply()
        if not res:
            return
        # Limit the new routing to dump + Bot PM, leaving custom and private-only
        # delivery policies untouched.
        self._dual_dump_pm = bool(
            Config.LEECH_DUMP_CHAT and self._listener.up_dest
            and self._bot_pm and not self._private_output
            and not self._listener.leech_dest
            and self._sent_msg.chat.type.name in ("SUPERGROUP", "CHANNEL", "FORUM")
        )
        self._log_deleted = False
        photos = []
        try:
            for dirpath, _, files in natsorted(await sync_to_async(walk, self._path)):
                if self._listener.is_cancelled:
                    return
                if dirpath.strip().endswith("/yt-dlp-thumb"):
                    continue
                if dirpath.strip().endswith("_mltbss"):
                    if photos:
                        await self._upload_photos(photos)
                        photos = []
                    await self._flush_split_groups()
                    await self._send_screenshots(dirpath, files)
                    if not self._listener.is_cancelled:
                        await rmtree(dirpath, ignore_errors=True)
                    continue
                for file_ in natsorted(files):
                    if self._listener.is_cancelled:
                        return
                    self._error = ""
                    self._up_path = original = ospath.join(dirpath, file_)
                    if not await aiopath.exists(original):
                        LOGGER.error("%s not exists! Continue uploading!", original)
                        continue
                    self._total_files += 1
                    try:
                        size = await aiopath.getsize(original)
                        if not size:
                            raise ValueError("The output file is empty (0 bytes).")
                        grouped = (self._photo_album_size
                            and not getattr(self._listener, "as_doc", False)
                            and await sync_to_async(eligible_photo, original, size))
                        if not grouped and photos:
                            await self._upload_photos(photos)
                            photos = []
                        if self._listener.is_cancelled:
                            return
                        self._up_path = original
                        caption = await self._prepare_file(file_, dirpath)
                        item = (self._up_path, file_, caption, original, size)
                    except Exception as exc:
                        self._upload_failed(exc)
                        continue
                    if grouped:
                        photos.append(item)
                        if len(photos) == self._photo_album_size:
                            await self._upload_photos(photos)
                            photos = []
                    else:
                        await self._upload_one(item)
            if photos and not self._listener.is_cancelled:
                await self._upload_photos(photos)
            await self._flush_split_groups()
        except CancelledError:
            if self._listener.is_cancelled:
                return
            raise
        if self._listener.is_cancelled:
            return
        if self._total_files == 0:
            global_exts = " • ".join(
                f".{ext.lstrip('.')}"
                for ext in Config.EXCLUDED_EXTENSIONS.split()
            ) or "None"

            user_exts = " • ".join(
                f".{ext.lstrip('.')}"
                for ext in (
                    self._listener.user_dict.get("EXCLUDED_EXTENSIONS") or []
                )
            ) or "None"

            await self._listener.on_upload_error(
                "🚫 No Eligible Files Found\n\n"
                "Your files may contain restricted extensions.\n\n"
                "├ Global Exclusions\n"
                f"├ {global_exts}\n"
                "└ Restricted by administrator\n\n"
                "├ Your Exclusions\n"
                f"└ {user_exts}\n\n"
                "💡 Please submit files with permitted extensions."
            )
            return
        if self._total_files <= self._corrupted:
            await self._listener.on_upload_error(
                "No files were uploaded successfully.\n\n"
                "├ Upload Summary\n"
                f"├ Total Files → {self._total_files}\n"
                f"└ Failed Files → {self._corrupted}\n\n"
                "├ Failure Reason\n"
                f"└ {self._error or 'Telegram did not confirm the upload.'}\n\n"
                "Check the bot log before retrying."
            )
            return
        LOGGER.info(f"Leech Completed: {self._listener.name}")
        self._listener.dual_dump_pm = self._dual_dump_pm
        self._listener.pm_msgs_dict = self._pm_msgs_dict
        self._listener.pm_copy_failures = self._pm_copy_failures
        self._listener.custom_msgs_dict = self._custom_msgs_dict
        self._listener.custom_chat_id = self._custom_chat_id
        self._listener.custom_thread_id = self._custom_thread_id
        await self._listener.on_upload_complete(
            None, self._msgs_dict, self._total_files, self._corrupted
        )
        return

    @retry(
        wait=wait_exponential(multiplier=2, min=4, max=8),
        stop=stop_after_attempt(3),
        retry=retry_if_exception(_should_retry),
    )
    async def _upload_file(self, cap_mono, file, o_path, force_document=False):
        if self._sent_msg is None:
            LOGGER.error("Cannot upload: _sent_msg is None")
            await self._listener.on_upload_error(
                "Upload failed: Message not initialized"
            )
            return

        if not hasattr(self._sent_msg, "chat") or self._sent_msg.chat is None:
            LOGGER.error("Cannot upload: _sent_msg.chat is None")
            await self._listener.on_upload_error(
                "Upload failed: Invalid message object"
            )
            return

        if (
            self._thumb is not None
            and not await aiopath.exists(self._thumb)
            and self._thumb != "none"
        ):
            self._thumb = None
        thumb = self._thumb
        self._is_corrupted = False
        key = None
        try:
            is_vsplit = is_video_split(self._up_path)
            base_name_match = re_match(r"^(.+?)(?:\.[0-9]+|\.part[0-9]+\..+)$", file)
            orig_name = base_name_match.group(1) if base_name_match else file

            if orig_name in self._listener.file_details.get("document_type", {}):
                is_video, is_audio, is_image = self._listener.file_details[
                    "document_type"
                ][orig_name]
            else:
                is_video, is_audio, is_image = await get_document_type(self._up_path)

            if not is_image and thumb is None:
                file_name = ospath.splitext(file)[0]
                thumb_path = f"{self._path}/yt-dlp-thumb/{file_name}.jpg"
                if await aiopath.isfile(thumb_path):
                    thumb = thumb_path
                elif await aiopath.isfile(thumb_path.replace("/yt-dlp-thumb", "")):
                    thumb = thumb_path.replace("/yt-dlp-thumb", "")
                elif is_audio and not is_video:
                    thumb = await get_audio_thumbnail(self._up_path)
                elif (is_video or is_vsplit) and self._auto_thumbnail:
                    auto_thumb = await get_poster_thumb(
                        file, getattr(self._listener, "as_doc", False) or is_vsplit
                    )
                    if auto_thumb and await aiopath.isfile(auto_thumb):
                        thumb = auto_thumb

            LOGGER.debug(
                "Telegram upload caption: path=%s caption_length=%d",
                self._up_path,
                len(cap_mono or ""),
            )

            if (
                self._listener.as_doc
                or force_document
                or (not is_video and not is_audio and not is_image)
            ):
                key = "documents"
                if is_video and not is_vsplit and thumb is None:
                    thumb = await get_video_thumbnail(self._up_path, None)

                if self._listener.is_cancelled:
                    return
                if thumb == "none":
                    thumb = None
                self._sent_msg = await self._send_with_caption_fallback(
                    self._sent_msg.reply_document,
                    document=self._up_path,
                    quote=True,
                    thumb=thumb,
                    caption=cap_mono,
                    disable_content_type_detection=True,
                    disable_notification=True,
                    progress=self._upload_progress,
                )
            elif is_video:
                key = "videos"
                duration = (await get_media_info(self._up_path))[0]
                if thumb is None and self._listener.thumbnail_layout:
                    thumb = await get_multiple_frames_thumbnail(
                        self._up_path,
                        self._listener.thumbnail_layout,
                        self._listener.screen_shots,
                    )
                if thumb is None:
                    thumb = await get_video_thumbnail(self._up_path, duration)
                if thumb is not None and thumb != "none":
                    with Image.open(thumb) as img:
                        width, height = img.size
                else:
                    width = 480
                    height = 320
                if self._listener.is_cancelled:
                    return
                if thumb == "none":
                    thumb = None
                self._sent_msg = await self._send_with_caption_fallback(
                    self._sent_msg.reply_video,
                    video=self._up_path,
                    quote=True,
                    caption=cap_mono,
                    duration=duration,
                    width=width,
                    height=height,
                    thumb=thumb,
                    supports_streaming=True,
                    disable_notification=True,
                    progress=self._upload_progress,
                )
            elif is_audio:
                key = "audios"
                duration, artist, title = await get_media_info(self._up_path)
                if self._listener.is_cancelled:
                    return
                if thumb == "none":
                    thumb = None
                self._sent_msg = await self._send_with_caption_fallback(
                    self._sent_msg.reply_audio,
                    audio=self._up_path,
                    quote=True,
                    caption=cap_mono,
                    duration=duration,
                    performer=artist,
                    title=title,
                    thumb=thumb,
                    disable_notification=True,
                    progress=self._upload_progress,
                )
            else:
                key = "photos"
                if self._listener.is_cancelled:
                    return
                async def send_photo(path, progress):
                    return await self._send_with_caption_fallback(
                        self._sent_msg.reply_photo,
                        photo=path,
                        quote=True,
                        caption=cap_mono,
                        disable_notification=True,
                        progress=progress,
                    )
                self._sent_msg = await send_photo_with_repair(
                    self._up_path, send_photo, self._upload_progress,
                    lambda: check_cancelled(self._listener))


            if not self._sent_msg or not getattr(self._sent_msg, "id", None):
                if self._listener.is_cancelled:
                    return False
                raise RuntimeError("Telegram did not confirm upload.")

            if self._sent_msg and self._listener.leech_dest:
                try:
                    leech_dest = str(self._listener.leech_dest)
                    thread_id = None

                    if leech_dest.startswith(("b:", "u:", "h:")):
                        leech_dest = leech_dest[2:]

                    if "|" in leech_dest:
                        leech_dest, thread_id = leech_dest.split("|", 1)
                        thread_id = int(thread_id)

                    if leech_dest.lower() == "pm":
                        leech_dest = self._listener.user_id
                    elif leech_dest.lstrip("-").isdigit():
                        leech_dest = int(leech_dest)

                    self._custom_chat_id = leech_dest
                    self._custom_thread_id = thread_id
                    copied_msg = await self._flood_retry(TgClient.bot.copy_message,
                        chat_id=leech_dest,
                        from_chat_id=self._sent_msg.chat.id,
                        message_id=self._sent_msg.id,
                        message_thread_id=thread_id,
                    )
                    if copied_msg and copied_msg.link:
                        self._custom_msgs_dict[copied_msg.link] = file
                except Exception as e:
                    if not self._listener.is_cancelled:
                        LOGGER.error(
                            f"Failed to forward to {self._listener.leech_dest}: {e}"
                        )
                        try:
                            await send_message(
                                self._listener.user_id,
                                f"Failed to forward to {self._listener.leech_dest}\n{e}",
                            )
                        except Exception as notify_error:
                            LOGGER.warning("Could not notify user of copy failure: %s", notify_error)

            if self._dual_dump_pm and not self._listener.is_cancelled:
                self._msgs_dict[self._sent_msg.link] = file
                await self._copy_media(file)

            if self._sent_msg and not self._dual_dump_pm:
                await self._copy_media()

            if (
                self._thumb is None
                and thumb is not None
                and await aiopath.exists(thumb)
            ):
                try:
                    await remove(thumb)
                except OSError as exc:
                    LOGGER.warning("Could not remove upload thumbnail: %s", exc)
            return True
        except (FloodWait, FloodPremiumWait) as f:
            LOGGER.warning(str(f))
            for _ in range(max(1, int(f.value) + 1)):
                if self._listener.is_cancelled:
                    return False
                await sleep(1)
            if (
                self._thumb is None
                and thumb is not None
                and await aiopath.exists(thumb)
            ):
                await remove(thumb)
            return await self._upload_file(cap_mono, file, o_path, force_document)
        except Exception as err:
            if (
                self._thumb is None
                and thumb is not None
                and await aiopath.exists(thumb)
            ):
                await remove(thumb)
            if isinstance(err, PhotoRepairError) and key == "photos":
                # The photo was definitely rejected or never sent. A document
                # is a normal, lossless fallback, not a failed upload.
                LOGGER.warning("Sending original as document (photo preparation): %s. Path: %s",
                               err, self._up_path)
                return await self._upload_file(cap_mono, file, o_path, True)
            err_type = "RPCError: " if isinstance(err, RPCError) else ""
            LOGGER.error(f"{err_type}{err}. Path: {self._up_path}", exc_info=True)
            if isinstance(err, BadRequest) and key in ("photos", "videos", "audios"):
                LOGGER.error(f"Retrying As Document. Path: {self._up_path}")
                return await self._upload_file(cap_mono, file, o_path, True)
            raise err

    @property
    def speed(self):
        try:
            return self._processed_bytes / (time() - self._start_time)
        except ZeroDivisionError:
            return 0

    @property
    def processed_bytes(self):
        return self._processed_bytes

    async def cancel_task(self):
        self._listener.is_cancelled = True

        details = getattr(self._listener, "cancellation_info", None)

        LOGGER.info(
            "Cancelling Upload: %s | Requested by: %s | Method: %s",
            self._listener.name,
            details.get("actor", "Unknown") if details else "Unknown",
            details.get("method", "Not recorded") if details else "Not recorded",
        )

        await self._listener.on_upload_error("your upload has been stopped!")
