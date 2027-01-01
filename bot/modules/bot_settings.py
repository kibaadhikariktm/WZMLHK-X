from html import escape
from ast import literal_eval
from copy import deepcopy
from asyncio import (
    Lock,
    create_subprocess_exec,
    create_subprocess_shell,
    gather,
    sleep,
)
from pyrogram.enums import ButtonStyle
from functools import partial
from io import BytesIO
from os import getcwd
from time import time

from aiofiles import open as aiopen
from aiofiles.os import path as aiopath
from aiofiles.os import remove, rename
from aioshutil import rmtree
from pyrogram.filters import create
from pyrogram.handlers import MessageHandler

from .. import (
    LOGGER,
    aria2_options,
    drives_ids,
    drives_names,
    blacklisted_keywords,
    index_urls,
    intervals,
    jd_listener_lock,
    nzb_options,
    qbit_options,
    sabnzbd_client,
    task_dict,
    shortener_dict,
    excluded_extensions,
    auth_chats,
    sudo_users,
)
from ..helper.ext_utils.bot_utils import (
    SetInterval,
    new_task,
)
from ..core.config_manager import CONFIG_DEFAULTS, Config, parse_links_log_id
from ..core.tg_client import TgClient
from ..core.torrent_manager import TorrentManager
from ..core.startup import update_qb_options, update_nzb_options, update_variables
from ..helper.ext_utils.db_handler import database
from ..core.jdownloader_booter import jdownloader
from ..helper.ext_utils.task_manager import start_from_queued
from ..helper.mirror_leech_utils.rclone_utils.serve import rclone_serve_booter
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.bot_commands import BotCommands
from ..helper.telegram_helper.panel_theme import THEMES, normalize_theme
from ..helper.telegram_helper.settings_menu import (
    CATEGORIES, MenuSession, MenuSessions, READ_ONLY, REQUIRED, RESTART_KEYS,
    description, display_value, matching_keys, page_info, panel_key, sensitive,
)
from ..helper.telegram_helper.message_utils import (
    delete_message,
    edit_message,
    send_file,
    send_message,
    update_status_message,
)
from .rss import add_job
from .search import initiate_search_tools

sessions = MenuSessions()
pending_inputs = {}
_admin_password_lock = Lock()
_auto_update_lock = Lock()
DEFAULT_VALUES = {
    "LEECH_SPLIT_SIZE": TgClient.MAX_SPLIT_SIZE,
    "RSS_DELAY": 600,
    "STATUS_UPDATE_INTERVAL": 15,
    "SEARCH_LIMIT": 0,
    "UPSTREAM_BRANCH": "master",
    "DEFAULT_UPLOAD": "rc",
    "BOT_MAX_TASKS": 0,
    "MULTI_LIMIT": 100,
    "BULK_LIMIT": 500,
    "QUEUE_FCFS": False,
    "AUTO_CYCLE_PIPELINE": False,
    "QUEUE_ALL": 0,
    "QUEUE_DOWNLOAD": 0,
    "QUEUE_UPLOAD": 0,
    "USER_MAX_TASKS": 0,
    "BOT_THEME": "ghost",
    "LOG_ARCHIVE_ENABLED": True,
    "LOG_ARCHIVE_INTERVAL": 5,
    "LOG_ARCHIVE_RETENTION_HOURS": 72,
}


def default_value(key):
    return deepcopy(DEFAULT_VALUES.get(key, CONFIG_DEFAULTS.get(key)))


def read_only(key):
    return key in READ_ONLY or Config.deployment_locked(key)


def cancel_input(message):
    panel = panel_key(message)
    for slot, pending in list(pending_inputs.items()):
        if pending[0] == panel:
            pending_inputs.pop(slot, None)


def page_buttons(buttons, section, start, total):
    if start:
        buttons.data_button("‹ Prev", f"botset start {section} {start - 10}", "footer")
    if start + 10 < total:
        buttons.data_button("Next ›", f"botset start {section} {start + 10}", "footer")


def config_detail(buttons, key):
    value = Config.get(key)
    msg = (f"<b>[ MONARCH // CLOUD ]</b>\n<b>SETTING</b>\n<code>{escape(key)}</code>\n\n"
           f"{escape(description(key))}\n\n"
           f"├ <b>Current</b>  <code>{display_value(key, value)}</code>\n"
           f"└ <b>Default</b>  <code>{display_value(key, default_value(key), limit=300)}</code>")
    if read_only(key):
        msg += "\n\n<i>Managed through deployment configuration.</i>"
    else:
        if key == "BOT_THEME":
            buttons.data_button("Choose Theme", "botset appearance")
        elif isinstance(CONFIG_DEFAULTS.get(key), bool):
            buttons.data_button("Turn OFF" if value else "Turn ON", f"botset toggle {key}")
        else:
            buttons.data_button("Change Value", f"botset change {key}")
        if key not in REQUIRED:
            buttons.data_button("Reset to Default", f"botset resetvar {key}")
        if sensitive(key):
            msg += "\n\n<i>Credentials are hidden; edit in the owner's private chat.</i>"
        if key == "AUTO_UPDATE":
            msg += "\n\n<i>Owner only. Requires MongoDB; applies at the next full restart.</i>"
        elif key in RESTART_KEYS:
            msg += "\n\n<i>May require a bot restart to take effect.</i>"
    if not sensitive(key) and len(str(value)) > 850:
        buttons.data_button("Full Value", f"botset full {key}")
    buttons.data_button("Back", "botset var", "footer")
    buttons.data_button("Close", "botset close", "footer", style=ButtonStyle.DANGER)
    return msg


async def get_buttons(key=None, edit_type=None, edit_mode=False, session=None):
    session = session or MenuSession()
    start, state = session.engine_start, session.mode
    buttons = ButtonMaker()
    if key is None:
        buttons.data_button("Search Settings", "botset search", "header")
        for category, title in CATEGORIES.items():
            if category not in ("all", "search"):
                buttons.data_button(title, f"botset cat {category}")
        buttons.data_button("Engine Settings", "botset engines")
        buttons.data_button("Private Files", "botset private open")
        buttons.data_button("All Variables", "botset cat all")
        buttons.data_button("Close", "botset close", "footer", style=ButtonStyle.DANGER)
        msg = (f"<b>[ MONARCH // CLOUD ]</b>\n<b>BOT SETTINGS</b>\n"
               f"<code>{len(Config.get_all())} settings</code> · Select a category or search.")
    elif key == "engines":
        for label, action in (
            ("qBittorrent", "qbit"), ("Aria2c", "aria"),
            ("SABnzbd", "nzb"), ("JDownloader Sync", "syncjd"),
        ):
            buttons.data_button(label, f"botset {action}")
        buttons.data_button("Back", "botset back")
        buttons.data_button("Close", "botset close", style=ButtonStyle.DANGER)
        msg = "<b>[ MONARCH // CLOUD ]</b>\n<b>ENGINE SETTINGS</b>"
    elif key == "search":
        buttons.data_button("Back", "botset var")
        buttons.data_button("Close", "botset close", style=ButtonStyle.DANGER)
        msg = ("<b>[ MONARCH // CLOUD ]</b>\n<b>SEARCH SETTINGS</b>\n"
               "Send a variable name or keyword, e.g. <code>torrent timeout</code> or "
               "<code>auto cycle</code>.\n<i>Timeout: 60 seconds.</i>")
    elif edit_type == "detail":
        msg = config_detail(buttons, key)
    elif key == "appearance":
        current = normalize_theme(Config.BOT_THEME)
        for name, title in THEMES.items():
            buttons.data_button(("✓ " if current == name else "") + title, f"botset theme {name}")
        buttons.data_button("Back", "botset var")
        buttons.data_button("Close", "botset close", style=ButtonStyle.DANGER)
        msg = (f"<b>[ MONARCH // CLOUD ]</b>\n<b>APPEARANCE</b>\n"
               f"├ <b>Theme</b>  {THEMES[current]}\n"
               "└ Choose a theme. Changes apply without restarting.")
    elif edit_type is not None:
        if edit_type == "botvar":
            buttons.data_button("Back", f"botset botvar {key}")
            buttons.data_button("Close", "botset close", style=ButtonStyle.DANGER)
            msg = f"Send a valid value for <code>{escape(key)}</code>.\n"
            if key == "WZ_ADMIN_PASSWORD":
                msg += "Use at least 16 characters. Reset to Default disables admin access. Only the web service reloads.\n"
            elif not sensitive(key):
                msg += f"Current: <code>{display_value(key, Config.get(key))}</code>\n"
            else:
                msg += "Current value is hidden.\n"
            if key in RESTART_KEYS:
                msg += "May require a restart to take effect.\n"
            msg += "<i>Timeout: 60 seconds.</i>"
        elif edit_type == "ariavar":
            buttons.data_button("Back", "botset aria")
            if key != "newkey":
                buttons.data_button("Empty String", f"botset emptyaria {key}")
            buttons.data_button("Close", "botset close", style=ButtonStyle.DANGER)
            msg = (
                "Send a key with value. Example: https-proxy-user:value. Timeout: 60 sec"
                if key == "newkey"
                else f"Send a valid value for {key}. Current value is '{display_value(key, aria2_options[key])}'. Timeout: 60 sec"
            )
        elif edit_type == "qbitvar":
            buttons.data_button("Back", "botset qbit")
            buttons.data_button("Empty String", f"botset emptyqbit {key}")
            buttons.data_button("Close", "botset close", style=ButtonStyle.DANGER)
            msg = f"Send a valid value for {key}. Current value is '{display_value(key, qbit_options[key])}'. Timeout: 60 sec"
        elif edit_type == "nzbvar":
            buttons.data_button("Back", "botset nzb")
            buttons.data_button("Default", f"botset resetnzb {key}")
            buttons.data_button("Empty String", f"botset emptynzb {key}")
            buttons.data_button("Close", "botset close", style=ButtonStyle.DANGER)
            msg = f"Send a valid value for {key}. Current value is '{display_value(key, nzb_options[key])}'.\nIf the value is list then seperate them by space or ,\nExample: .exe,info or .exe .info\nTimeout: 60 sec"
        elif edit_type.startswith("nzbsevar"):
            index = 0 if key == "newser" else int(edit_type.replace("nzbsevar", ""))
            buttons.data_button("Back", "botset nzbserver" if key == "newser" else f"botset nzbser{index}")
            if key != "newser":
                buttons.data_button("Empty", f"botset emptyserkey {index} {key}")
            buttons.data_button("Close", "botset close", style=ButtonStyle.DANGER)
            if key == "newser":
                msg = "Send one server as dictionary {}, like in config.py without []. Timeout: 60 sec"
            else:
                msg = f"Send a valid value for {key} in server {escape(str(Config.USENET_SERVERS[index]['name']))}. Current value is {display_value(key, Config.USENET_SERVERS[index][key])}. Timeout: 60 sec"
    elif key == "var":
        conf_dict = matching_keys(Config.get_all(), session.category, session.query)
        session.start, page, pages = page_info(len(conf_dict), session.start)
        for k in conf_dict[session.start:session.start + 10]:
            buttons.data_button(k, f"botset botvar {k}")
        buttons.data_button("Search Settings", "botset search", "l_body")
        buttons.data_button("Back", "botset back", "l_body")
        buttons.data_button("Close", "botset close", "l_body", style=ButtonStyle.DANGER)
        page_buttons(buttons, "var", session.start, len(conf_dict))
        title = CATEGORIES.get(session.category, "All Variables").upper()
        msg = (f"<b>[ MONARCH // CLOUD ]</b>\n<b>{escape(title)}</b>\n"
               f"<code>{len(conf_dict)} settings · Page {page}/{pages}</code>")
        if session.category == "search":
            msg += f"\nSearch: <code>{escape(session.query)}</code>"
        if not conf_dict:
            msg += "\n\nNo matching settings. Try another keyword."
    elif key == "private":
        if edit_mode:
            buttons.data_button("Stop Invoke File", "botset private stop", "header")
        else:
            buttons.data_button("Create New File", "botset private new")
            buttons.data_button("Add/Delete File", "botset private edit")
        buttons.data_button("Back", "botset back", position="footer")
        buttons.data_button(
            "Close", "botset close", position="footer", style=ButtonStyle.DANGER
        )
        txt = "\n├ ".join(
            [
                f"<code>{fn}</code> → <b>{'Exists' if await aiopath.isfile(fn) else 'Not Exists'}</b>"
                for fn in [
                    "config.py",
                    "token.pickle",
                    "rclone.conf",
                    "accounts.zip",
                    "list_drives.txt",
                    "shortener.txt",
                    "cookies.txt",
                    "terabox.txt",
                    ".netrc",
                ]
            ]
        )
        msg = f"""<b>[ MONARCH // CLOUD ]</b>\n<b>PRIVATE FILE SETTINGS</b>
├ <b>Dashboard :</b> 
├ {txt}
├ <b>Delete File</b>  Send the file name as text message, Like <code>rclone.conf</code>.
└ <b>Note:</b> Changing .netrc will not take effect for aria2c until restart."""
        if edit_mode:
            msg += "\n\n<i>Send the file name to delete the file, file to save the file & for new file create, follow below format.</i> \n\n<b>Format:</b> \nfile_name\n\ncontents of file</i>\n\n<b>Time Left :</b> <code>60 sec</code>"
    elif key == "aria":
        session.engine_start, page, pages = page_info(len(aria2_options), start)
        start = session.engine_start
        for k in list(aria2_options.keys())[start : 10 + start]:
            if k not in ["checksum", "index-out", "out", "pause", "select-file"]:
                buttons.data_button(k, f"botset ariavar {k}")
        if state == "view":
            buttons.data_button("Edit", "botset edit aria")
        else:
            buttons.data_button("View", "botset view aria")
        buttons.data_button("Add new key", "botset ariavar newkey")
        buttons.data_button("Back", "botset engines")
        buttons.data_button("Close", "botset close", style=ButtonStyle.DANGER)
        page_buttons(buttons, "aria", start, len(aria2_options))
        msg = f"<b>[ MONARCH // CLOUD ]</b>\n<b>ARIA2C OPTIONS</b>\n├ <b>Page</b>  {page}/{pages}\n└ <b>State</b>  {state}"
    elif key == "qbit":
        session.engine_start, page, pages = page_info(len(qbit_options), start)
        start = session.engine_start
        for k in list(qbit_options.keys())[start : 10 + start]:
            buttons.data_button(k, f"botset qbitvar {k}")
        if state == "view":
            buttons.data_button("Edit", "botset edit qbit")
        else:
            buttons.data_button("View", "botset view qbit")
        buttons.data_button("Sync Qbittorrent", "botset syncqbit")
        buttons.data_button("Back", "botset engines")
        buttons.data_button("Close", "botset close", style=ButtonStyle.DANGER)
        page_buttons(buttons, "qbit", start, len(qbit_options))
        msg = f"<b>[ MONARCH // CLOUD ]</b>\n<b>QBITTORRENT OPTIONS</b>\n├ <b>Page</b>  {page}/{pages}\n└ <b>State</b>  {state}"
    elif key == "nzb":
        session.engine_start, page, pages = page_info(len(nzb_options), start)
        start = session.engine_start
        for k in list(nzb_options.keys())[start : 10 + start]:
            buttons.data_button(k, f"botset nzbvar {k}")
        if state == "view":
            buttons.data_button("Edit", "botset edit nzb")
        else:
            buttons.data_button("View", "botset view nzb")
        buttons.data_button("Servers", "botset nzbserver")
        buttons.data_button("Sync Sabnzbd", "botset syncnzb")
        buttons.data_button("Back", "botset engines")
        buttons.data_button("Close", "botset close", style=ButtonStyle.DANGER)
        page_buttons(buttons, "nzb", start, len(nzb_options))
        msg = f"<b>[ MONARCH // CLOUD ]</b>\n<b>SABNZBD OPTIONS</b>\n├ <b>Page</b>  {page}/{pages}\n└ <b>State</b>  {state}"
    elif key == "nzbserver":
        session.engine_start, page, pages = page_info(len(Config.USENET_SERVERS), start)
        start = session.engine_start
        if len(Config.USENET_SERVERS) > 0:
            for index, k in enumerate(Config.USENET_SERVERS[start : 10 + start], start):
                buttons.data_button(str(k.get("name", f"Server {index + 1}")), f"botset nzbser{index}")
        buttons.data_button("Add New", "botset nzbsevar newser")
        buttons.data_button("Back", "botset nzb")
        buttons.data_button("Close", "botset close", style=ButtonStyle.DANGER)
        page_buttons(buttons, "nzbserver", start, len(Config.USENET_SERVERS))
        msg = f"<b>[ MONARCH // CLOUD ]</b>\n<b>USENET SERVERS</b>\n├ <b>Page</b>  {page}/{pages}\n└ <b>State</b>  {state}"
    elif key.startswith("nzbser") and key.removeprefix("nzbser").isdigit():
        index = int(key.replace("nzbser", ""))
        LOGGER.info(f"Data: {key}, {index}")
        if index < 0 or index >= len(Config.USENET_SERVERS):
            return await get_buttons("nzbserver", session=session)
        session.engine_start, page, pages = page_info(len(Config.USENET_SERVERS[index]), start)
        start = session.engine_start
        for k in list(Config.USENET_SERVERS[index].keys())[start : 10 + start]:
            buttons.data_button(k, f"botset nzbsevar{index} {k}")
        if state == "view":
            buttons.data_button("Edit", f"botset edit {key}")
        else:
            buttons.data_button("View", f"botset view {key}")
        buttons.data_button("Remove Server", f"botset remser {index}")
        buttons.data_button("Back", "botset nzbserver")
        buttons.data_button("Close", "botset close", style=ButtonStyle.DANGER)
        page_buttons(buttons, key, start, len(Config.USENET_SERVERS[index]))
        msg = f"<b>[ MONARCH // CLOUD ]</b>\n<b>SERVER KEYS</b>\n├ <b>Page</b>  {page}/{pages}\n└ <b>State</b>  {state}"

    else:
        return await get_buttons(session=session)
    if edit_type is not None and edit_type != "detail":
        msg = "<b>[ MONARCH // CLOUD ]</b>\n<b>EDIT SETTING</b>\n" + msg
    return msg, buttons.build_menu(1 if key == "var" else 2, h_cols=1, lb_cols=2, f_cols=2)


async def update_buttons(message, key=None, edit_type=None, edit_mode=False):
    msg, button = await get_buttons(key, edit_type, edit_mode, sessions.get(message))
    await edit_message(message, msg, button)


def admin_password_owner(user, chat):
    return (getattr(user, "id", None) == Config.OWNER_ID
            and getattr(chat, "id", None) == Config.OWNER_ID
            and Config.OWNER_ID > 0)


async def change_auto_update(action):
    """Keep the previous setting on an unsuccessful database write."""
    async with _auto_update_lock:
        if not Config.DATABASE_URL or getattr(database, "_return", True):
            return "Connected MongoDB required. Setting not changed."
        value = True if action == "resetvar" else not Config.AUTO_UPDATE
        try:
            await database.update_config({"AUTO_UPDATE": value})
        except Exception:
            LOGGER.warning("Could not save automatic update preference")
            return "Could not save update preference. Try again."
        Config.set("AUTO_UPDATE", value)
        return None


async def change_admin_password(value):
    """Persist before activation; only reload the web child, not the bot."""
    if not isinstance(value, str) or (value and len(value.strip()) < 16):
        return "Use at least 16 characters, or Default to disable."
    value = value.strip()
    async with _admin_password_lock:
        if Config.DATABASE_URL and getattr(database, "_return", False):
            return "Database unavailable. Password not changed."
        try:
            await database.update_config({"WZ_ADMIN_PASSWORD": value})
        except Exception:
            LOGGER.warning("Could not save web admin password")
            return "Could not save the password. Try again."
        Config.set("WZ_ADMIN_PASSWORD", value)
        try:
            from ..core.web_service import start_web
            await start_web()
        except Exception:
            LOGGER.warning("Could not reload web service after admin password change")
            return "Password saved, but web service reload failed. Apply at next startup."
        return ("Web admin password set. Web service reloading." if value
                else "Web admin disabled. Web service reloading.") + (
                    "" if Config.DATABASE_URL else " Change lasts until restart."
                )


@new_task
async def edit_variable(_, message, pre_message, key):
    # Never quote credentials in error notices or leave them visible unnecessarily.
    if sensitive(key):
        if not admin_password_owner(message.from_user, message.chat):
            await delete_message(message)
            return await update_buttons(pre_message, key, "detail")
        await delete_message(message)
    try:
        await apply_variable(pre_message, key, message.text)
    except (ValueError, TypeError, SyntaxError, KeyError, OverflowError):
        await send_message(pre_message, "Invalid value. Check the expected type and try again.")
        await update_buttons(pre_message, key, "detail")
    except Exception as exc:
        LOGGER.warning("Settings edit failed for %s (%s)", key, type(exc).__name__)
        await send_message(pre_message, "Update could not finish. Check the current setting and logs.")
        await update_buttons(pre_message, key, "detail")
    finally:
        if not sensitive(key):
            await delete_message(message)


async def apply_variable(pre_message, key, value):
    """One mutation path for typed edits and direct boolean switches."""
    message = pre_message
    if key not in CONFIG_DEFAULTS or read_only(key):
        await send_message(message, "This setting is controlled by deployment configuration.")
        return await update_buttons(pre_message, "var")
    if Config.DATABASE_URL and getattr(database, "_return", False):
        await send_message(pre_message, "Database unavailable. Setting not changed.")
        return await update_buttons(pre_message, key, "detail")
    if key == "AUTO_UPDATE":
        await send_message(message, "Use the owner's ON/OFF button.")
        return await update_buttons(message, key, "detail")
    if key == "WZ_ADMIN_PASSWORD":
        value = value.strip()
        if len(value) < 16:
            await send_message(pre_message, "Use at least 16 characters, or Reset to Default to disable.")
            return await update_buttons(pre_message, key, "detail")
        result = await change_admin_password(value)
        await update_buttons(pre_message, key, "detail")
        return await send_message(pre_message, result)
    # Validate according to the declared type rather than accepting arbitrary truthy strings.
    default = CONFIG_DEFAULTS[key]
    if isinstance(default, bool) and str(value).strip().lower() not in ("true", "false"):
        raise ValueError("Expected boolean")
    numeric = isinstance(default, int) and not isinstance(default, bool)
    fractional = numeric and isinstance(Config.get(key), float)
    if numeric:
        value = str(value).strip()
        number = float(value) if fractional else int(value)
        if fractional and not 0 <= number < float("inf"):
            raise ValueError("Expected finite nonnegative value")
        if number < 0 or (key in ("STATUS_UPDATE_INTERVAL", "RSS_DELAY") and number == 0):
            raise ValueError("Expected valid nonnegative value")
    if key in ("LINKS_LOG_ID", "AUTO_CYCLE_DUMP_CHAT"):
        value = str(value)
    if isinstance(default, (list, dict)):
        parsed = literal_eval(value)
        if not isinstance(parsed, type(default)):
            raise ValueError("Incorrect collection type")
    if key == "BOT_THEME":
        value = value.strip().lower()
        if value not in THEMES:
            await send_message(message, "Choose ghost or black_ops.")
            return await update_buttons(pre_message, "var")
    elif key in ("FILE_BLACKLIST_KEYWORDS", "FILE_BLACKLIST_REGEX"):
        if key == "FILE_BLACKLIST_REGEX":
            from ..helper.ext_utils.file_filters import FileFilter
            try:
                FileFilter(regexes=value)
            except ValueError as exc:
                await send_message(message, escape(str(exc)))
                return await update_buttons(pre_message, "var")
    elif key in ("QUEUE_FCFS", "AUTO_CYCLE_PIPELINE"):
        if value.strip().lower() not in ("true", "false"):
            await send_message(message, f"Enter True or False for {key}.")
            return await update_buttons(pre_message, "var")
        value = value.strip().lower() == "true"
    elif key in ("MULTI_LIMIT", "BULK_LIMIT"):
        if not value.strip().isdecimal():
            await send_message(message, "Enter a non-negative whole number. Zero removes the count limit.")
            return await update_buttons(pre_message, "var")
        value = int(value)
    elif key in ("LINKS_LOG_ID", "AUTO_CYCLE_DUMP_CHAT"):
        try:
            chat_id, topic_id = parse_links_log_id(value)
            if key == "AUTO_CYCLE_DUMP_CHAT" and chat_id and chat_id > 0:
                raise ValueError("Expected a group or channel ID")
        except ValueError:
            await send_message(
                message,
                f"Invalid {key}! Use CHAT_ID or CHAT_ID|TOPIC_ID.",
            )
            return await update_buttons(pre_message, "var")
        value = (
            f"{chat_id}|{topic_id}" if topic_id is not None else chat_id or ""
        )
    elif isinstance(default, bool) and value.strip().lower() == "true":
        value = True
    elif isinstance(default, bool) and value.strip().lower() == "false":
        value = False
        if (
            key in ["INCOMPLETE_TASK_NOTIFIER", "INCOMPLETE_TASK_RESUME"]
            and Config.DATABASE_URL
        ):
            if (
                not Config.INCOMPLETE_TASK_NOTIFIER
                and not Config.INCOMPLETE_TASK_RESUME
            ):
                await database.trunc_table("tasks")
    elif key == "STATUS_UPDATE_INTERVAL":
        value = int(value)
        if len(task_dict) != 0 and (st := intervals["status"]):
            for cid, intvl in list(st.items()):
                intvl.cancel()
                intervals["status"][cid] = SetInterval(
                    value, update_status_message, cid
                )
    elif key == "TORRENT_TIMEOUT":
        await TorrentManager.change_aria2_option("bt-stop-timeout", value)
        value = int(value)
    elif key == "LEECH_SPLIT_SIZE":
        value = min(int(value), TgClient.MAX_SPLIT_SIZE)
    elif key == "BASE_URL_PORT":
        value = int(value)
    elif key == "EXCLUDED_EXTENSIONS":
        from ..helper.ext_utils.file_filters import extensions
        excluded_extensions[:] = extensions(["aria2", "!qB"] + extensions(value))
    elif key == "BLACKLISTED_KEYWORDS":
        from ..helper.ext_utils.file_filters import words
        blacklisted_keywords[:] = words(value)
    elif key == "GDRIVE_ID":
        if drives_names and drives_names[0] == "Main":
            drives_ids[0] = value
        else:
            drives_ids.insert(0, value)
    elif key == "INDEX_URL":
        if drives_names and drives_names[0] == "Main":
            index_urls[0] = value
        else:
            index_urls.insert(0, value)
    elif key == "MIRROR_LOG_ID":
        if value.strip():
            try:
                value = int(value.strip())
            except ValueError:
                await send_message(
                    message,
                    "Invalid value! MIRROR_LOG_ID must be a valid integer chat ID.",
                )
                return await update_buttons(pre_message, "var")
    elif key == "AUTHORIZED_CHATS":
        aid = value.split()
        parsed_chats = {}
        for id_ in aid:
            chat_id, *thread_ids = id_.split("|")
            chat_id = int(chat_id.strip())
            if thread_ids:
                thread_ids = list(map(lambda x: int(x.strip()), thread_ids))
                parsed_chats[chat_id] = thread_ids
            else:
                parsed_chats[chat_id] = []
        auth_chats.clear()
        auth_chats.update(parsed_chats)
    elif key == "SUDO_USERS":
        parsed_users = [int(id_.strip()) for id_ in value.split()]
        sudo_users[:] = parsed_users
    elif key == "LOGIN_PASS":
        value = str(value)
    elif key == "DEBRID_LINK_API":
        value = str(value)
    elif numeric:
        value = number
    elif isinstance(default, (list, dict)):
        value = parsed
    elif default is None:
        value = literal_eval(value) if value.strip().startswith(("{", "None")) else value
    Config.set(key, value)
    if key in ("BASE_URL", "BASE_URL_PORT", "KEEPALIVE_ENABLED", "WEB_SINGLE_PROCESS"):
        from ..core.web_service import start_web
        await start_web()
    await database.update_config({key: Config.get(key)})
    if key in ["SEARCH_PLUGINS", "SEARCH_API_LINK"]:
        await initiate_search_tools()
    elif key in ["QUEUE_ALL", "QUEUE_DOWNLOAD", "QUEUE_UPLOAD", "QUEUE_FCFS", "AUTO_CYCLE_PIPELINE"]:
        await start_from_queued()
    elif key in [
        "RCLONE_SERVE_URL",
        "RCLONE_SERVE_PORT",
        "RCLONE_SERVE_USER",
        "RCLONE_SERVE_PASS",
    ]:
        await rclone_serve_booter()
    elif key in ["JD_EMAIL", "JD_PASS"]:
        await jdownloader.boot()
    elif key == "RSS_DELAY":
        add_job()
    elif key == "USENET_SERVERS":
        for s in value:
            await sabnzbd_client.set_special_config("servers", s)
    await update_buttons(pre_message, key, "detail")


@new_task
async def edit_aria(_, message, pre_message, key):
    value = message.text
    if key == "newkey":
        key, value = [x.strip() for x in value.split(":", 1)]
    elif value.lower() == "true":
        value = "true"
    elif value.lower() == "false":
        value = "false"
    await TorrentManager.change_aria2_option(key, value)
    await update_buttons(pre_message, "aria")
    await delete_message(message)
    await database.update_aria2(key, value)


@new_task
async def edit_qbit(_, message, pre_message, key):
    value = message.text
    if value.lower() == "true":
        value = True
    elif value.lower() == "false":
        value = False
    elif key == "max_ratio":
        value = float(value)
    elif value.isdigit():
        value = int(value)
    await TorrentManager.qbittorrent.app.set_preferences({key: value})
    qbit_options[key] = value
    await update_buttons(pre_message, "qbit")
    await delete_message(message)
    await database.update_qbittorrent(key, value)


@new_task
async def edit_nzb(_, message, pre_message, key):
    value = message.text
    if value.isdigit():
        value = int(value)
    elif value.startswith("[") and value.endswith("]"):
        try:
            value = ",".join(literal_eval(value))
        except Exception as e:
            LOGGER.error(e)
            await update_buttons(pre_message, "nzb")
            return
    res = await sabnzbd_client.set_config("misc", key, value)
    nzb_options[key] = res["config"]["misc"][key]
    await update_buttons(pre_message, "nzb")
    await delete_message(message)
    await database.update_nzb_config()


@new_task
async def edit_nzb_server(_, message, pre_message, key, index=0):
    value = message.text
    if key == "newser":
        if value.startswith("{") and value.endswith("}"):
            try:
                value = literal_eval(value)
            except Exception:
                await send_message(message, "Invalid dict format!")
                await update_buttons(pre_message, "nzbserver")
                return
            res = await sabnzbd_client.add_server(value)
            if not res["config"]["servers"][0]["host"]:
                await send_message(message, "Invalid server!")
                await update_buttons(pre_message, "nzbserver")
                return
            Config.USENET_SERVERS.append(value)
            await update_buttons(pre_message, "nzbserver")
        else:
            await send_message(message, "Invalid dict format!")
            await update_buttons(pre_message, "nzbserver")
            return
    else:
        if value.isdigit():
            value = int(value)
        res = await sabnzbd_client.add_server(
            {"name": Config.USENET_SERVERS[index]["name"], key: value}
        )
        if res["config"]["servers"][0][key] == "":
            await send_message(message, "Invalid value")
            return
        Config.USENET_SERVERS[index][key] = value
        await update_buttons(pre_message, f"nzbser{index}")
    await delete_message(message)
    await database.update_config({"USENET_SERVERS": Config.USENET_SERVERS})


async def sync_jdownloader():
    async with jd_listener_lock:
        if not Config.DATABASE_URL or not jdownloader.is_connected:
            return
        await jdownloader.device.system.exit_jd()
    if await aiopath.exists("cfg.zip"):
        await remove("cfg.zip")
    await (
        await create_subprocess_exec("7z", "a", "cfg.zip", "/JDownloader/cfg")
    ).wait()
    await database.update_private_file("cfg.zip")


@new_task
async def update_private_file(_, message, pre_message, key, new_file=False):
    if Config.USE_MONGODB_CONFIG:
        candidate = (message.text or "").split("\n", 1)[0].strip() if not message.media else getattr(message.document, "file_name", "")
        if candidate and candidate.rsplit("/", 1)[-1] == "config.py":
            await send_message(message, "MongoDB config mode: change config.py in the deployment and restart.")
            return await update_buttons(pre_message, key)
    if not message.media and (file_name := message.text):
        if new_file:
            file_name, content = file_name.split("\n", 1)
            file_name = file_name.strip()
            async with aiopen(file_name, "w") as f:
                await f.write(content.strip())
        else:
            if await aiopath.isfile(file_name) and file_name != "config.py":
                await remove(file_name)
            if file_name == "accounts.zip":
                if await aiopath.exists("accounts"):
                    await rmtree("accounts", ignore_errors=True)
                if await aiopath.exists("rclone_sa"):
                    await rmtree("rclone_sa", ignore_errors=True)
                Config.USE_SERVICE_ACCOUNTS = False
                await database.update_config({"USE_SERVICE_ACCOUNTS": False})
            elif file_name in [".netrc", "netrc"]:
                await (await create_subprocess_exec("touch", ".netrc")).wait()
                await (await create_subprocess_exec("chmod", "600", ".netrc")).wait()
                await (
                    await create_subprocess_exec("cp", ".netrc", "/root/.netrc")
                ).wait()
        await delete_message(message)
    elif doc := message.document:
        file_name = doc.file_name
        fpath = f"{getcwd()}/{file_name}"
        if await aiopath.exists(fpath):
            await remove(fpath)
        await message.download(file_name=fpath)
        if file_name == "accounts.zip":
            if await aiopath.exists("accounts"):
                await rmtree("accounts", ignore_errors=True)
            if await aiopath.exists("rclone_sa"):
                await rmtree("rclone_sa", ignore_errors=True)
            await (
                await create_subprocess_exec(
                    "7z", "x", "-o.", "-aoa", "accounts.zip", "accounts/*.json"
                )
            ).wait()
            await (
                await create_subprocess_exec("chmod", "-R", "777", "accounts")
            ).wait()
        elif file_name in [".netrc", "netrc"]:
            if file_name == "netrc":
                await rename("netrc", ".netrc")
                file_name = ".netrc"
            await (await create_subprocess_exec("chmod", "600", ".netrc")).wait()
            await (await create_subprocess_exec("cp", ".netrc", "/root/.netrc")).wait()
        elif file_name == "config.py":
            try:
                await load_config()
            except ValueError as exc:
                await send_message(message, escape(str(exc)))
                return await update_buttons(pre_message, key)
        if "@github.com" in Config.UPSTREAM_REPO:
            buttons = ButtonMaker()
            msg = "Push to UPSTREAM_REPO ?"
            buttons.data_button("Yes!", f"botset push {file_name}")
            buttons.data_button("No", "botset close", style=ButtonStyle.DANGER)
            await send_message(message, msg, buttons.build_menu(2))
        else:
            await delete_message(message)
    if file_name == "rclone.conf":
        await rclone_serve_booter()
    elif file_name == "list_drives.txt" and await aiopath.exists("list_drives.txt"):
        drives_ids.clear()
        drives_names.clear()
        index_urls.clear()
        if Config.GDRIVE_ID:
            drives_names.append("Main")
            drives_ids.append(Config.GDRIVE_ID)
            index_urls.append(Config.INDEX_URL)
        async with aiopen("list_drives.txt", "r+") as f:
            lines = await f.readlines()
            for line in lines:
                temp = line.strip().split()
                drives_ids.append(temp[1])
                drives_names.append(temp[0].replace("_", " "))
                if len(temp) > 2:
                    index_urls.append(temp[2])
                else:
                    index_urls.append("")
    elif file_name == "shortener.txt" and await aiopath.exists("shortener.txt"):
        async with aiopen("shortener.txt", "r+") as f:
            lines = await f.readlines()
            for line in lines:
                temp = line.strip().split()
                if len(temp) == 2:
                    shortener_dict[temp[0]] = temp[1]
    await update_buttons(pre_message, key)
    await database.update_private_file(file_name)


@new_task
async def search_settings(_, message, pre_message):
    session = sessions.get(pre_message)
    session.category = "search"
    session.query = (message.text or "").strip()[:120]
    session.start = 0
    await delete_message(message)
    await update_buttons(pre_message, "var")


def is_bot_command(text):
    if not text or not text.startswith("/"):
        return False
    command = text.split(None, 1)[0][1:].split("@", 1)[0]
    for name in dir(BotCommands):
        if not name.endswith("Command"):
            continue
        commands = getattr(BotCommands, name)
        if command in (commands if isinstance(commands, list) else [commands]):
            return True
    # Individual task cancel shortcuts are dynamically generated.
    return command.startswith("c") and "_" in command and command[1:].split("_", 1)[0].isdigit()


async def event_handler(client, query, pfunc, rfunc, document=False):
    chat_id = query.message.chat.id
    slot = (chat_id, query.from_user.id)
    token = (panel_key(query.message), object(), rfunc)
    previous = pending_inputs.get(slot)
    # Opening another prompt for the same administrator in this chat supersedes
    # the old one, but cannot consume another administrator's input.
    pending_inputs[slot] = token
    start_time = update_time = time()

    async def event_filter(_, __, event):
        user = event.from_user or event.sender_chat
        return bool(
            pending_inputs.get(slot) == token
            and user and user.id == slot[1] and event.chat.id == chat_id
            and (event.text and not is_bot_command(event.text) or event.document and document)
        )

    async def receive(client_, event):
        if pending_inputs.get(slot) != token:
            return
        pending_inputs.pop(slot, None)
        await pfunc(client_, event)

    handler = client.add_handler(
        MessageHandler(receive, filters=create(event_filter)), group=-1
    )
    try:
        if previous and previous[0] != token[0]:
            await previous[2]()
        while pending_inputs.get(slot) == token:
            await sleep(0.5)
            if pending_inputs.get(slot) != token:
                break
            if time() - start_time > 60:
                pending_inputs.pop(slot, None)
                await rfunc()
            elif document and time() - update_time > 6:
                update_time = time()
                msg = await client.get_messages(chat_id, query.message.id)
                if pending_inputs.get(slot) != token:
                    break
                text = getattr(msg.text, "html", msg.text).split("\n")
                text[-1] = (
                    f"<b>Time Left :</b> <code>{round(60 - (time() - start_time), 2)} sec</code>"
                )
                await edit_message(msg, "\n".join(text), msg.reply_markup)
    finally:
        if pending_inputs.get(slot) == token:
            pending_inputs.pop(slot, None)
        client.remove_handler(*handler)


@new_task
async def edit_bot_settings(client, query):
    data = query.data.split()
    message = query.message
    if len(data) < 2:
        return await query.answer()
    session = sessions.get(message, query.from_user.id)
    if session.owner is not None and session.owner != query.from_user.id:
        return await query.answer("Open your own /bsetting panel.", show_alert=True)
    cancel_input(message)
    state = session.mode
    action = data[1]
    if action.startswith("nzbsevar") and len(data) >= 3 and data[2] != "newser":
        index = action.removeprefix("nzbsevar")
        if not index.isdigit() or int(index) >= len(Config.USENET_SERVERS) or data[2] not in Config.USENET_SERVERS[int(index)]:
            return await query.answer("Server changed. Open the server list again.", show_alert=True)
    if action in ("ariavar", "qbitvar", "nzbvar", "emptyaria", "emptyqbit", "emptynzb", "resetnzb", "emptyserkey") or action.startswith("nzbsevar"):
        option = data[-1]
        if (sensitive(option) or option in ("newser", "newkey")) and (
            state == "edit" or action.startswith("empty") or action == "resetnzb"
            or option in ("newser", "newkey")
        ) and not admin_password_owner(query.from_user, message.chat):
            return await query.answer("Edit credentials in the bot owner's private chat.", show_alert=True)
    if action in ("botvar", "change", "toggle", "resetvar", "full"):
        if len(data) != 3 or data[2] not in Config.get_all():
            return await query.answer("Unknown setting.", show_alert=True)
        key = data[2]
        if action in ("change", "toggle", "resetvar"):
            if read_only(key):
                return await query.answer("Change this setting through deployment configuration.", show_alert=True)
            if sensitive(key) and not admin_password_owner(query.from_user, message.chat):
                return await query.answer("Change credentials in the bot owner's private chat.", show_alert=True)
        if key == "AUTO_UPDATE" and action in ("change", "toggle", "resetvar"):
            if query.from_user.id != Config.OWNER_ID:
                return await query.answer("Only the bot owner can change automatic updates.", show_alert=True)
            if action == "change":
                return await query.answer("Use the ON/OFF button.", show_alert=True)
            error = await change_auto_update(action)
            if error:
                return await query.answer(error, show_alert=True)
            await query.answer("Saved. Applies at the next full restart.")
            return await update_buttons(message, key, "detail")
        if action == "resetvar" and Config.DATABASE_URL and getattr(database, "_return", False):
            return await query.answer("Database unavailable. Setting not changed.", show_alert=True)
        if action == "resetvar" and key in REQUIRED:
            return await query.answer("This required setting cannot be reset.", show_alert=True)
        if action == "resetvar" and key == "WZ_ADMIN_PASSWORD":
            await query.answer()
            result = await change_admin_password("")
            await update_buttons(message, key, "detail")
            return await send_message(message, result)
        if action == "botvar":
            await query.answer()
            return await update_buttons(message, key, "detail")
        if action == "full":
            if sensitive(key):
                return await query.answer("Credential hidden.", show_alert=True)
            await query.answer()
            with BytesIO(str(Config.get(key)).encode()) as out_file:
                out_file.name = f"{key}.txt"
                return await send_file(message, out_file)
        if action == "change":
            await query.answer()
            await update_buttons(message, key, "botvar")
            await event_handler(client, query, partial(edit_variable, pre_message=message, key=key),
                                partial(update_buttons, message, key, "detail"))
            return
        if action == "toggle":
            if not isinstance(CONFIG_DEFAULTS.get(key), bool):
                return await query.answer("Not a boolean setting.", show_alert=True)
            await query.answer()
            try:
                return await apply_variable(message, key, "false" if Config.get(key) else "true")
            except Exception as exc:
                LOGGER.warning("Settings toggle failed for %s (%s)", key, type(exc).__name__)
                await send_message(message, "Update could not finish. Check the current setting and logs.")
                return await update_buttons(message, key, "detail")
    if action == "cat":
        if len(data) != 3 or data[2] not in CATEGORIES or data[2] == "search":
            return await query.answer("Unknown category.", show_alert=True)
        session.category, session.start = data[2], 0
        await query.answer()
        return await update_buttons(message, "var")
    if action == "search":
        await query.answer()
        await update_buttons(message, "search")
        return await event_handler(client, query, partial(search_settings, pre_message=message),
                                   partial(update_buttons, message, "var"))
    if data[1] == "close":
        await query.answer()
        sessions.discard(message)
        await delete_message(message.reply_to_message)
        await delete_message(message)
    elif data[1] == "back":
        await query.answer()
        session.start = session.engine_start = 0
        session.mode, session.engine = "view", ""
        await update_buttons(message, None)
    elif data[1] == "engines":
        await query.answer()
        await update_buttons(message, "engines")
    elif data[1] == "appearance":
        await query.answer()
        await update_buttons(message, "appearance")
    elif data[1] == "theme":
        if len(data) != 3 or data[2] not in THEMES:
            return await query.answer("Unknown theme.", show_alert=True)
        if Config.deployment_locked("BOT_THEME"):
            return await query.answer("Theme controlled by deployment configuration.", show_alert=True)
        theme = data[2]
        if Config.DATABASE_URL and getattr(database, "_return", False):
            return await query.answer("Database unavailable. Try again later.", show_alert=True)
        # Save before applying so a failed database write does not misreport success.
        try:
            await database.update_config({"BOT_THEME": theme})
        except Exception:
            LOGGER.warning("Unable to save bot theme", exc_info=True)
            return await query.answer("Could not save theme. Try again.", show_alert=True)
        Config.set("BOT_THEME", theme)
        await query.answer(f"{THEMES[theme]} selected" + ("" if Config.DATABASE_URL else " (until restart)"))
        await update_buttons(message, "appearance")
    elif data[1] == "syncjd":
        if not Config.JD_EMAIL or not Config.JD_PASS:
            await query.answer(
                "No Email or Password provided!",
                show_alert=True,
            )
            return
        await query.answer(
            "Syncronization Started. JDownloader will get restarted. It takes up to 10 sec!",
            show_alert=True,
        )
        await sync_jdownloader()
    elif data[1] in ["var", "aria", "qbit", "nzb", "nzbserver"] or data[1].startswith(
        "nzbser"
    ):
        if data[1] != "var" and session.engine != data[1]:
            session.engine, session.engine_start = data[1], 0
            session.mode = "view"
        await query.answer()
        await update_buttons(message, data[1])
    elif data[1] == "resetvar":
        if Config.deployment_locked(data[2]):
            return await query.answer("Change this setting in the deployment configuration.", show_alert=True)
        await query.answer()
        value = default_value(data[2])
        if data[2] in DEFAULT_VALUES:
            if (
                data[2] == "STATUS_UPDATE_INTERVAL"
                and len(task_dict) != 0
                and (st := intervals["status"])
            ):
                for key, intvl in list(st.items()):
                    intvl.cancel()
                    intervals["status"][key] = SetInterval(
                        value, update_status_message, key
                    )
        elif data[2] == "RSS_SIZE_LIMIT":
            value = 0
        elif data[2] == "BLACKLISTED_KEYWORDS":
            blacklisted_keywords.clear()
        elif data[2] == "EXCLUDED_EXTENSIONS":
            excluded_extensions.clear()
            excluded_extensions.extend(["aria2", "!qB"])
        elif data[2] == "TORRENT_TIMEOUT":
            await TorrentManager.change_aria2_option("bt-stop-timeout", "0")
            await database.update_aria2("bt-stop-timeout", "0")
        elif data[2] == "BASE_URL_PORT":
            value = 80
        elif data[2] == "GDRIVE_ID":
            if drives_names and drives_names[0] == "Main":
                drives_names.pop(0)
                drives_ids.pop(0)
                index_urls.pop(0)
        elif data[2] == "INDEX_URL":
            if drives_names and drives_names[0] == "Main":
                index_urls[0] = ""
        elif data[2] in ["INCOMPLETE_TASK_NOTIFIER", "INCOMPLETE_TASK_RESUME"]:
            if (
                not Config.INCOMPLETE_TASK_NOTIFIER
                and not Config.INCOMPLETE_TASK_RESUME
            ):
                await database.trunc_table("tasks")
        elif data[2] in ["JD_EMAIL", "JD_PASS"]:
            await create_subprocess_exec("pkill", "-9", "-f", "java")
        elif data[2] == "USENET_SERVERS":
            for s in Config.USENET_SERVERS:
                await sabnzbd_client.delete_config("servers", s["name"])
        elif data[2] == "AUTHORIZED_CHATS":
            auth_chats.clear()
        elif data[2] == "SUDO_USERS":
            sudo_users.clear()
        if data[2] == "BLACKLISTED_KEYWORDS":
            from ..helper.ext_utils.file_filters import words
            blacklisted_keywords[:] = words(value)
        elif data[2] == "EXCLUDED_EXTENSIONS":
            from ..helper.ext_utils.file_filters import extensions
            excluded_extensions[:] = extensions(["aria2", "!qB"] + extensions(value))
        Config.reset_value(data[2], value)
        if data[2] in ("BASE_URL", "BASE_URL_PORT", "KEEPALIVE_ENABLED", "WEB_SINGLE_PROCESS"):
            from ..core.web_service import start_web
            await start_web()
        await database.update_config({data[2]: value})
        await update_buttons(message, data[2], "detail")
        if data[2] in ["SEARCH_PLUGINS", "SEARCH_API_LINK"]:
            await initiate_search_tools()
        elif data[2] in ["QUEUE_ALL", "QUEUE_DOWNLOAD", "QUEUE_UPLOAD", "QUEUE_FCFS", "AUTO_CYCLE_PIPELINE"]:
            await start_from_queued()
        elif data[2] == "RSS_DELAY":
            add_job()
        elif data[2] in [
            "RCLONE_SERVE_URL",
            "RCLONE_SERVE_PORT",
            "RCLONE_SERVE_USER",
            "RCLONE_SERVE_PASS",
        ]:
            await rclone_serve_booter()
    elif data[1] == "resetnzb":
        await query.answer()
        res = await sabnzbd_client.set_config_default(data[2])
        nzb_options[data[2]] = res["config"]["misc"][data[2]]
        await update_buttons(message, "nzb")
        await database.update_nzb_config()
    elif data[1] == "syncnzb":
        if not Config.USENET_SERVERS:
            return await query.answer(
                "Syncronization Paused. No USENET_SERVERS is provided !"
            )
        await query.answer(
            "Syncronization Started. It takes up to 2 sec!", show_alert=True
        )
        nzb_options.clear()
        await update_nzb_options()
        await database.update_nzb_config()
    elif data[1] == "syncqbit":
        await query.answer(
            "Syncronization Started. It takes up to 2 sec!", show_alert=True
        )
        qbit_options.clear()
        await update_qb_options()
        await database.save_qbit_settings()
    elif data[1] == "emptyaria":
        await query.answer()
        aria2_options[data[2]] = ""
        await update_buttons(message, "aria")
        await TorrentManager.change_aria2_option(data[2], "")
        await database.update_aria2(data[2], "")
    elif data[1] == "emptyqbit":
        await query.answer()
        await TorrentManager.qbittorrent.app.set_preferences({data[2]: ""})
        qbit_options[data[2]] = ""
        await update_buttons(message, "qbit")
        await database.update_qbittorrent(data[2], "")
    elif data[1] == "emptynzb":
        await query.answer()
        res = await sabnzbd_client.set_config("misc", data[2], "")
        nzb_options[data[2]] = res["config"]["misc"][data[2]]
        await update_buttons(message, "nzb")
        await database.update_nzb_config()
    elif data[1] == "remser":
        index = int(data[2])
        await sabnzbd_client.delete_config(
            "servers", Config.USENET_SERVERS[index]["name"]
        )
        del Config.USENET_SERVERS[index]
        await update_buttons(message, "nzbserver")
        await database.update_config({"USENET_SERVERS": Config.USENET_SERVERS})
    elif data[1] == "private":
        await query.answer()
        if data[2] in ("open", "stop"):
            await update_buttons(message, data[1])
        elif data[2] in ("edit", "new"):
            await update_buttons(message, data[1], edit_mode=True)
            pfunc = partial(
                update_private_file,
                pre_message=message,
                key=data[1],
                new_file=data[2] == "new",
            )
            rfunc = partial(update_buttons, message, data[1])
            await event_handler(client, query, pfunc, rfunc, True)
    elif data[1] == "ariavar" and (state == "edit" or data[2] == "newkey"):
        await query.answer()
        await update_buttons(message, data[2], data[1])
        pfunc = partial(edit_aria, pre_message=message, key=data[2])
        rfunc = partial(update_buttons, message, "aria")
        await event_handler(client, query, pfunc, rfunc)
    elif data[1] == "ariavar" and state == "view":
        if sensitive(data[2]):
            return await query.answer("Credential hidden.", show_alert=True)
        value = f"{aria2_options[data[2]]}"
        if len(value) > 200:
            await query.answer()
            with BytesIO(str.encode(value)) as out_file:
                out_file.name = f"{data[2]}.txt"
                await send_file(message, out_file)
            return
        elif value == "":
            value = None
        await query.answer(f"{value}", show_alert=True)
    elif data[1] == "qbitvar" and state == "edit":
        await query.answer()
        await update_buttons(message, data[2], data[1])
        pfunc = partial(edit_qbit, pre_message=message, key=data[2])
        rfunc = partial(update_buttons, message, "qbit")
        await event_handler(client, query, pfunc, rfunc)
    elif data[1] == "qbitvar" and state == "view":
        if sensitive(data[2]):
            return await query.answer("Credential hidden.", show_alert=True)
        value = f"{qbit_options[data[2]]}"
        if len(value) > 200:
            await query.answer()
            with BytesIO(str.encode(value)) as out_file:
                out_file.name = f"{data[2]}.txt"
                await send_file(message, out_file)
            return
        elif value == "":
            value = None
        await query.answer(f"{value}", show_alert=True)
    elif data[1] == "nzbvar" and state == "edit":
        await query.answer()
        await update_buttons(message, data[2], data[1])
        pfunc = partial(edit_nzb, pre_message=message, key=data[2])
        rfunc = partial(update_buttons, message, "nzb")
        await event_handler(client, query, pfunc, rfunc)
    elif data[1] == "nzbvar" and state == "view":
        if sensitive(data[2]):
            return await query.answer("Credential hidden.", show_alert=True)
        value = f"{nzb_options[data[2]]}"
        if len(value) > 200:
            await query.answer()
            with BytesIO(str.encode(value)) as out_file:
                out_file.name = f"{data[2]}.txt"
                await send_file(message, out_file)
            return
        elif value == "":
            value = None
        await query.answer(f"{value}", show_alert=True)
    elif data[1] == "emptyserkey":
        await query.answer()
        await update_buttons(message, f"nzbser{data[2]}")
        index = int(data[2])
        res = await sabnzbd_client.add_server(
            {"name": Config.USENET_SERVERS[index]["name"], data[3]: ""}
        )
        Config.USENET_SERVERS[index][data[3]] = res["config"]["servers"][0][data[3]]
        await database.update_config({"USENET_SERVERS": Config.USENET_SERVERS})
    elif data[1].startswith("nzbsevar") and (state == "edit" or data[2] == "newser"):
        index = 0 if data[2] == "newser" else int(data[1].replace("nzbsevar", ""))
        await query.answer()
        await update_buttons(message, data[2], data[1])
        pfunc = partial(edit_nzb_server, pre_message=message, key=data[2], index=index)
        LOGGER.info(f"Query Data: {data[1]}")
        rfunc = partial(update_buttons, message, "nzbserver" if data[2] == "newser" else f"nzbser{index}")
        await event_handler(client, query, pfunc, rfunc)
    elif data[1].startswith("nzbsevar") and state == "view":
        index = int(data[1].replace("nzbsevar", ""))
        if sensitive(data[2]):
            return await query.answer("Credential hidden.", show_alert=True)
        value = f"{Config.USENET_SERVERS[index][data[2]]}"
        if len(value) > 200:
            await query.answer()
            with BytesIO(str.encode(value)) as out_file:
                out_file.name = f"{data[2]}.txt"
                await send_file(message, out_file)
            return
        elif value == "":
            value = None
        await query.answer(f"{value}", show_alert=True)
    elif data[1] == "edit":
        await query.answer()
        if data[2] != "var":
            session.mode = "edit"
        await update_buttons(message, data[2])
    elif data[1] == "view":
        await query.answer()
        if data[2] != "var":
            session.mode = "view"
        await update_buttons(message, data[2])
    elif data[1] == "start":
        await query.answer()
        if len(data) != 4 or not data[3].isdigit():
            return
        section, offset = data[2], int(data[3])
        if section == "var":
            session.start = offset
        else:
            session.engine_start = offset
            session.engine = section
        await update_buttons(message, section)
    elif data[1] == "push":
        await query.answer()
        filename = data[2].rsplit(".zip", 1)[0]
        if await aiopath.exists(filename):
            await (
                await create_subprocess_shell(
                    f"git add -f {filename} \
                    && git commit -sm botsettings -q \
                    && git push origin {Config.UPSTREAM_BRANCH} -qf"
                )
            ).wait()
        else:
            await (
                await create_subprocess_shell(
                    f"git rm -r --cached {filename} \
                    && git commit -sm botsettings -q \
                    && git push origin {Config.UPSTREAM_BRANCH} -qf"
                )
            ).wait()
        await delete_message(message.reply_to_message)
        await delete_message(message)


@new_task
async def send_bot_settings(_, message):
    owner = (message.from_user or message.sender_chat).id
    previous = pending_inputs.pop((message.chat.id, owner), None)
    if previous:
        await previous[2]()
    msg, button = await get_buttons()
    panel = await send_message(message, msg, button)
    if getattr(panel, "id", None) is not None:
        sessions.get(panel, owner)


async def load_config():
    Config.load(deployment=False)
    drives_ids.clear()
    drives_names.clear()
    index_urls.clear()
    await update_variables()

    if not await aiopath.exists("accounts"):
        Config.USE_SERVICE_ACCOUNTS = False

    if len(task_dict) != 0 and (st := intervals["status"]):
        for key, intvl in list(st.items()):
            intvl.cancel()
            intervals["status"][key] = SetInterval(
                Config.STATUS_UPDATE_INTERVAL, update_status_message, key
            )

    if Config.TORRENT_TIMEOUT:
        await TorrentManager.change_aria2_option(
            "bt-stop-timeout", f"{Config.TORRENT_TIMEOUT}"
        )
        await database.update_aria2("bt-stop-timeout", f"{Config.TORRENT_TIMEOUT}")

    if not Config.INCOMPLETE_TASK_NOTIFIER and not Config.INCOMPLETE_TASK_RESUME:
        await database.trunc_table("tasks")

    from ..core.web_service import start_web
    await start_web()

    if Config.DATABASE_URL:
        await database.connect()
        config_dict = Config.get_all()
        await database.update_config(config_dict)
    else:
        await database.disconnect()
    await gather(initiate_search_tools(), start_from_queued(), rclone_serve_booter())
    add_job()
