import asyncio
import os
import json
from pathlib import Path
from asyncio import create_subprocess_exec, gather
from datetime import datetime
from html import escape
from os import execl as osexecl
from sys import executable

from aiofiles import open as aiopen
from aiofiles.os import path as aiopath, remove
from pytz import timezone

from .. import LOGGER, intervals, sabnzbd_client, scheduler
from ..core.config_manager import Config, BinConfig
from ..core.jdownloader_booter import jdownloader
from ..core.tg_client import TgClient
from ..core.torrent_manager import TorrentManager
from ..helper.ext_utils.bot_utils import cmd_exec, new_task
from ..helper.ext_utils.db_handler import database
from ..helper.ext_utils.files_utils import clean_all
from ..helper.listeners.mega_listener import mega_cleanup
from ..helper.telegram_helper import button_build
from ..helper.telegram_helper.panel_theme import themed_message
from ..helper.telegram_helper.message_utils import (
    delete_message,
    send_message,
)


@new_task
async def restart_bot(_, message):
    buttons = button_build.ButtonMaker()
    buttons.data_button("Yes!", "botrestart confirm")
    buttons.data_button("No!", "botrestart cancel")
    button = buttons.build_menu(2)
    await send_message(
        message, "<i>Are you really sure you want to restart the bot ?</i>", button
    )


@new_task
async def restart_sessions(_, message):
    buttons = button_build.ButtonMaker()
    buttons.data_button("Yes!", "sessionrestart confirm")
    buttons.data_button("No!", "sessionrestart cancel")
    button = buttons.build_menu(2)
    await send_message(
        message,
        "<i>Are you really sure you want to restart the session(s) ?!</>",
        button,
    )


async def send_incomplete_task_message(cid, msg_id, msg):
    try:
        if msg.startswith("<b>[ MONARCH // CLOUD ]</b>\n<b>Restarted Successfully!</b>"):
            await TgClient.bot.edit_message_text(
                chat_id=cid,
                message_id=msg_id,
                text=themed_message(msg),
                disable_web_page_preview=True,
            )
            await remove(".restartmsg")
        else:
            await TgClient.bot.send_message(
                chat_id=cid,
                text=themed_message(msg),
                disable_web_page_preview=True,
                disable_notification=True,
            )
        return True
    except Exception as e:
        LOGGER.error(e)
        return False


async def restart_notification():
    if await aiopath.isfile(".restartmsg"):
        try:
            with open(".restartmsg") as f:
                chat_id, msg_id = map(int, f)
        except (OSError, ValueError):
            LOGGER.warning("Restart notification marker unreadable", exc_info=True)
            chat_id, msg_id = 0, 0
    else:
        chat_id, msg_id = 0, 0

    now = datetime.now(timezone("Asia/Kolkata"))

    target_branch = escape(str(Config.UPSTREAM_BRANCH or "").strip() or "wzv3")
    branch_name, commit_hash = "Unavailable", "N/A"
    if await aiopath.exists(".git"):
        try:
            branch, _, code = await asyncio.wait_for(
                cmd_exec(["git", "symbolic-ref", "--short", "HEAD"]), 5)
            if code == 0 and branch:
                branch_name = escape(branch)
            commit, _, code = await asyncio.wait_for(
                cmd_exec(["git", "rev-parse", "--short=7", "HEAD"]), 5)
            if code == 0 and commit:
                commit_hash = escape(commit)
        except (OSError, TimeoutError):
            pass

    # The configured target is not proof that this version was fetched.
    revision_line = f"├ <b>Branch:</b> {branch_name} (<code>{commit_hash}</code>)"
    if branch_name != target_branch:
        revision_line += f"\n├ <b>Target:</b> {target_branch}"
    run = os.getenv("WZ_RESTART_UPDATE", "")
    update_line = "└ <b>Update:</b> Not verified"
    if run == "failed":
        update_line = "└ <b>Update:</b> Failed; previous release retained"
    elif run == "disabled":
        update_line = "└ <b>Update:</b> Disabled in Bot Settings"
    elif run == "completed":
        try:
            result = json.loads(Path(".runtime-update/result.json").read_text())
            git = {"applied": "Applied", "skipped": "Skipped"}.get(result.get("git"))
            packages = {"installed": "Installed", "skipped": "Skipped"}.get(result.get("packages"))
            if git and packages and result.get("status") in ("applied", "skipped"):
                update_line = f"├ <b>Git:</b> {git}\n└ <b>Packages:</b> {packages}"
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    heading = "Restarted — Update Failed" if run == "failed" else "Restarted Successfully!"

    if msg_id:
        try:
            await asyncio.wait_for(TgClient.bot.edit_message_text(
                chat_id=chat_id,
                message_id=msg_id,
                text=themed_message(f"""<b>[ MONARCH // CLOUD ]</b>\n<b>{heading}</b>
├ <b>Date:</b> {now.strftime("%d/%m/%y")}
├ <b>Time:</b> {now.strftime("%I:%M:%S %p")}
├ <b>TimeZone:</b> Asia/Kolkata
{revision_line}
{update_line}"""),
            ), 10)
        except Exception as e:
            LOGGER.warning("Restart confirmation could not be edited (%s); marker retained",
                           type(e).__name__, exc_info=True)
        else:
            LOGGER.info("Restart confirmation delivered")
            try:
                await remove(".restartmsg")
            except OSError:
                LOGGER.warning("Could not remove delivered restart notification marker", exc_info=True)

    chat_id, msg_id = 0, 0
    if (
        Config.INCOMPLETE_TASK_NOTIFIER or Config.INCOMPLETE_TASK_RESUME
    ) and Config.DATABASE_URL:
        notifier_dict, task_docs = await database.get_incomplete_tasks()
        if Config.INCOMPLETE_TASK_NOTIFIER and notifier_dict:
            for cid, data in notifier_dict.items():
                delivered = True
                msg = f"""<b>[ MONARCH // CLOUD ]</b>\n<b>{"Restarted Successfully!" if cid == chat_id else "Bot Restarted!"}</b>
├ <b>Date:</b> {now.strftime("%d/%m/%y")}
├ <b>Time:</b> {now.strftime("%I:%M:%S %p")}
├ <b>TimeZone:</b> Asia/Kolkata
{revision_line}
{update_line}"""
                for tag, links in data.items():
                    msg += f"\n\n{tag}: "
                    for index, link in enumerate(links, start=1):
                        msg += f" <a href='{link}'>{index}</a> |"
                        if len(msg.encode()) > 4000:
                            delivered = await send_incomplete_task_message(cid, msg_id, msg) and delivered
                            msg = ""
                if msg:
                    delivered = await send_incomplete_task_message(cid, msg_id, msg) and delivered

                if delivered and not Config.INCOMPLETE_TASK_RESUME:
                    for row in task_docs:
                        if row["cid"] == cid:
                            await database.acknowledge_notification(row)

        if Config.INCOMPLETE_TASK_RESUME and task_docs:
            for doc in task_docs:
                try:
                    cid = doc["cid"]
                    m_id = doc.get("msg_id") or int(doc["_id"].rsplit("/", 1)[-1])
                    message = await TgClient.bot.get_messages(
                        chat_id=cid, message_ids=m_id
                    )
                    if message and not getattr(message, "empty", False):
                        handled = False
                        for group in TgClient.bot.dispatcher.groups.values():
                            for handler in group:
                                try:
                                    res = handler.check(TgClient.bot, message)
                                    if hasattr(res, "__await__"):
                                        res = await res
                                    if res:
                                        handled = True
                                        await handler.callback(TgClient.bot, message)
                                        break
                                except Exception as err:
                                    LOGGER.error(
                                        f"Error checking handler for auto-resume: {err}"
                                    )
                                if handled:
                                    break
                            if handled:
                                break
                except Exception as e:
                    LOGGER.error(
                        f"Failed to auto-resume incomplete task ({doc.get('_id')}): {e}"
                    )

@new_task
async def confirm_restart(_, query):
    await query.answer()
    data = query.data.split()
    message = query.message
    reply_to = message.reply_to_message
    await delete_message(message)
    if data[1] == "confirm":
        if intervals.get("stopAll"):
            return
        intervals["stopAll"] = True
        from ..core.log_archive import stop_log_archive
        LOGGER.info("Manual bot restart requested")
        try:
            async with asyncio.timeout(8):
                result = await send_message(reply_to, "<b>[ MONARCH // CLOUD ]</b>\n<b>RESTART</b>\n<i>Restarting…</i>", block=False)
                if getattr(result, "id", None):
                    async with aiopen(".restartmsg.tmp", "w") as f:
                        await f.write(f"{result.chat.id}\n{result.id}\n")
                    os.replace(".restartmsg.tmp", ".restartmsg")
        except Exception:
            LOGGER.warning("Could not persist restart notification", exc_info=True)
        try:
            async with asyncio.timeout(35):
                await _shutdown_services()
        except Exception:
            LOGGER.exception("Restart cleanup incomplete, continuing restart")
        try:
            from ..core.web_service import stop_web
            await asyncio.wait_for(stop_web(), 12)
        except Exception:
            LOGGER.exception("Web shutdown incomplete")
        try:
            # Limit cleanup to this container's engine processes.
            proc = await create_subprocess_exec(
                "pkill", "-9", "-f",
                f"gunicorn|{BinConfig.ARIA2_NAME}|{BinConfig.QBIT_NAME}|{BinConfig.FFMPEG_NAME}|{BinConfig.RCLONE_NAME}|java|{BinConfig.SABNZBD_NAME}|7z|split",
            )
            await asyncio.wait_for(proc.wait(), 5)
        except Exception:
            LOGGER.exception("Engine shutdown incomplete")
        try:
            await stop_log_archive()
        finally:
            try:
                osexecl("/bin/bash", "bash", "start.sh", "--manual-restart")
            except OSError:
                LOGGER.exception("Restart exec failed, retrying directly")
                os.environ.pop("WZ_RESTART_UPDATE", None)
                osexecl(executable, executable, "-m", "bot")
    else:
        await delete_message(message, reply_to)


async def _shutdown_services():
    from ..helper.auto_cycle import shutdown
    await shutdown()
    await TgClient.stop()
    if scheduler.running:
        scheduler.shutdown(wait=False)
    if qb := intervals["qb"]:
        qb.cancel()
    if jd := intervals["jd"]:
        jd.cancel()
    if nzb := intervals["nzb"]:
        nzb.cancel()
    if st := intervals["status"]:
        for intvl in list(st.values()):
            intvl.cancel()
    await mega_cleanup()
    await clean_all()
    await TorrentManager.close_all()
    if sabnzbd_client.LOGGED_IN:
        await gather(
            sabnzbd_client.pause_all(),
            sabnzbd_client.delete_job("all", True),
            sabnzbd_client.purge_all(True),
            sabnzbd_client.delete_history("all", delete_files=True),
        )
        await sabnzbd_client.close()
    if jdownloader.is_connected:
        await gather(
            jdownloader.device.downloadcontroller.stop_downloads(),
            jdownloader.device.linkgrabber.clear_list(),
            jdownloader.device.downloads.cleanup(
                "DELETE_ALL",
                "REMOVE_LINKS_AND_DELETE_FILES",
                "ALL",
            ),
        )
        await jdownloader.close()
