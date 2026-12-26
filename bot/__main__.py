# ruff: noqa: E402

from .core.config_manager import Config

Config.load()

from datetime import datetime
from logging import Formatter
from time import localtime

from pytz import timezone

from . import LOGGER, bot_loop
from .core.tg_client import TgClient


async def main():
    from asyncio import gather

    from .core.startup import (
        load_configurations,
        load_settings,
        save_settings,
        update_aria2_options,
        update_nzb_options,
        update_qb_options,
        update_variables,
    )

    from .core.web_service import start_web
    from os import getenv
    # Bind the web port while MongoDB and Telegram are starting.
    if getenv("PORT"):
        await start_web(early=True)
    await load_settings()
    from .core.log_archive import start_log_archive

    start_log_archive()
    if getenv("PORT"):
        await start_web()
    from .core.loop_monitor import monitor_loop
    bot_loop.create_task(monitor_loop(), name="loop-lag-monitor")

    try:
        tz = timezone(Config.TIMEZONE)
    except Exception:
        from pytz import utc

        tz = utc

    def changetz(*args):
        try:
            return datetime.now(tz).timetuple()
        except Exception:
            return localtime()

    Formatter.converter = changetz

    import asyncio
    async def start_client(name, operation):
        started = bot_loop.time()
        task = asyncio.create_task(operation())
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=30)
                if not task.done():
                    LOGGER.warning("Still starting %s after %.0fs", name, bot_loop.time() - started)
            await task
        finally:
            if not task.done():
                task.cancel()
    await gather(start_client("bot", TgClient.start_bot),
                 start_client("user", TgClient.start_user),
                 start_client("helpers", TgClient.start_helper_bots))
    await gather(load_configurations(), update_variables())

    from .core.torrent_manager import TorrentManager

    await TorrentManager.initiate()
    await gather(
        update_qb_options(),
        update_aria2_options(),
        update_nzb_options(),
    )
    from .core.jdownloader_booter import jdownloader
    from .helper.ext_utils.files_utils import clean_all
    from .helper.mirror_leech_utils.rclone_utils.serve import rclone_serve_booter
    from .modules import (
        get_packages_version,
        initiate_search_tools,
    )

    await gather(
        save_settings(),
        jdownloader.boot(),
        clean_all(),
        initiate_search_tools(),
        get_packages_version(),
        rclone_serve_booter(),
    )


# Heroku normally sends SIGTERM before replacing a dyno. Spend at most a few
# seconds recording the signal and syncing logs, then stop with exit code 143.
# This does not restart the process or change ordinary task handling.
from signal import SIGTERM
from .core import log_archive

_shutdown_task = None


async def _record_shutdown():
    LOGGER.warning("SIGTERM received; Heroku/platform or administrator requested shutdown")
    try:
        from . import intervals
        from .helper.auto_cycle import shutdown
        intervals["stopAll"] = True
        await shutdown(timeout=6)
        await log_archive.stop_log_archive()
    finally:
        bot_loop.stop()


def _on_sigterm():
    global _shutdown_task
    if _shutdown_task is None:
        _shutdown_task = bot_loop.create_task(_record_shutdown())


try:
    bot_loop.add_signal_handler(SIGTERM, _on_sigterm)
except (NotImplementedError, RuntimeError, ValueError):
    LOGGER.warning("SIGTERM log flush handler is unavailable")

try:
    bot_loop.run_until_complete(main())
except Exception:
    if _shutdown_task is not None:
        raise SystemExit(143)
    LOGGER.exception("Bot startup failed")
    from .core.log_archive import stop_log_archive

    async def cleanup_failed_start():
        from asyncio import wait_for
        from .core.web_service import stop_web
        from .core.torrent_manager import TorrentManager
        from .helper.ext_utils.db_handler import database
        for operation in (TgClient.stop, TorrentManager.close_all, stop_web,
                          stop_log_archive, database.disconnect):
            try:
                await wait_for(operation(), 5)
            except Exception:
                LOGGER.warning("Startup cleanup failed for %s", operation.__name__,
                               exc_info=True)

    bot_loop.run_until_complete(cleanup_failed_start())
    raise

from .core.handlers import add_handlers
from .helper.ext_utils.bot_utils import create_help_buttons
from .helper.listeners.aria2_listener import add_aria2_callbacks

add_aria2_callbacks()
create_help_buttons()
add_handlers()

from .modules import restart_notification

bot_loop.create_task(restart_notification())
from .helper.auto_cycle import recover

bot_loop.create_task(recover())
from .helper.batches import recover_batches

bot_loop.create_task(recover_batches())

if not Config.DISABLE_PLUGINS:
    from .core.plugin_manager import get_plugin_manager
    from .modules.plugin_manager import register_plugin_commands

    plugin_manager = get_plugin_manager()
    plugin_manager.bot = TgClient.bot
    register_plugin_commands()
    bot_loop.create_task(plugin_manager.load_saved_plugins())

from pyrogram.filters import regex
from pyrogram.handlers import CallbackQueryHandler

from .core.handlers import add_handlers
from .helper.ext_utils.bot_utils import new_task
from .helper.telegram_helper.filters import CustomFilters
from .helper.telegram_helper.message_utils import (
    delete_message,
    edit_message,
    send_message,
)


@new_task
async def restart_sessions_confirm(_, query):
    data = query.data.split()
    message = query.message
    if data[1] == "confirm":
        reply_to = message.reply_to_message
        restart_message = await send_message(reply_to, "Restarting Session(s)...")
        await delete_message(message)
        await TgClient.reload()
        add_handlers()
        TgClient.bot.add_handler(
            CallbackQueryHandler(
                restart_sessions_confirm,
                filters=regex("^sessionrestart") & CustomFilters.sudo,
            )
        )
        await edit_message(restart_message, "Session(s) Restarted Successfully!")
    else:
        await delete_message(message)


TgClient.bot.add_handler(
    CallbackQueryHandler(
        restart_sessions_confirm,
        filters=regex("^sessionrestart") & CustomFilters.sudo,
    )
)

LOGGER.info("WZ Client(s) & Services Started !")

bot_loop.run_forever()
if _shutdown_task is not None:
    raise SystemExit(143)

