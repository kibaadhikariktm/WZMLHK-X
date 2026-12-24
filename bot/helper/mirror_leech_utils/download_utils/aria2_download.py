from asyncio import sleep
from time import monotonic
from contextlib import suppress
from urllib.parse import urlsplit
from aiofiles.os import remove, path as aiopath
from aiofiles import open as aiopen
from base64 import b64encode
from aiohttp.client_exceptions import ClientError
from asyncio import TimeoutError

from .... import task_dict_lock, task_dict, LOGGER
from ....core.config_manager import Config
from ....core.torrent_manager import TorrentManager, is_metadata, aria2_name
from ...ext_utils.bot_utils import bt_selection_buttons
from ...ext_utils.file_filters import for_listener, NO_ELIGIBLE
from ...ext_utils.torrent_filters import filter_aria
from ...ext_utils.task_manager import (
    check_running_tasks,
    stop_duplicate_check,
    check_blacklisted_keywords,
    limit_checker,
)
from ...mirror_leech_utils.status_utils.aria2_status import Aria2Status
from ...telegram_helper.message_utils import send_status_message, send_message


async def add_aria2_download(listener, dpath, header, ratio, seed_time):
    if Config.DISABLE_TORRENTS and (
        listener.link.startswith("magnet:") or listener.link.endswith(".torrent")
    ):
        await listener.on_download_error("Torrent and magnet downloads are disabled.")
        return
    is_bl, bl_kw = await check_blacklisted_keywords(
        listener, listener.name or listener.link
    )
    if is_bl:
        await listener.on_download_error(
            f"Task cancelled! Name/Link contains blacklisted keyword: <code>{bl_kw}</code>"
        )
        return
    if listener.name:
        msg, button = await stop_duplicate_check(listener)
        if msg:
            await listener.on_download_error(msg, button)
            return
    a2c_opt = {"dir": dpath}
    if listener.name:
        a2c_opt["out"] = listener.name
    if header:
        a2c_opt["header"] = header
    if ratio:
        a2c_opt["seed-ratio"] = ratio
    if seed_time:
        a2c_opt["seed-time"] = seed_time
    if TORRENT_TIMEOUT := Config.TORRENT_TIMEOUT:
        a2c_opt["bt-stop-timeout"] = f"{TORRENT_TIMEOUT}"

    filt = for_listener(listener)
    file_limit = getattr(listener, "file_limit", None)
    if filt.active or file_limit is not None or (Config.BASE_URL and listener.select):
        # A known torrent can be safely paused through the metadata hand-off.
        is_torrent = (listener.link.lower().startswith("magnet:")
                      or urlsplit(listener.link).path.lower().endswith(".torrent")
                      or getattr(listener, "file_limit_torrent_url", False)
                      or await aiopath.exists(listener.link))
        if is_torrent:
            await _add_filtered_torrent(listener, dpath, a2c_opt)
            return
        if file_limit is not None:
            await listener.on_download_error(
                "-fl cannot select files from this URL; use a torrent or a supported multi-file source."
            )
            return
        if Config.BASE_URL and listener.select:
            await listener.on_download_error("Use a magnet, .torrent file, or recognized torrent URL with -s.")
            return
        if listener.name and filt.match(listener.name, early=True):
            await listener.on_download_error(NO_ELIGIBLE)
            return
        # Also pause torrents discovered through a URL with no .torrent suffix.
        a2c_opt["pause-metadata"] = "true"
    add_to_queue, event = await check_running_tasks(listener)
    if add_to_queue:
        if listener.link.startswith("magnet:"):
            a2c_opt["pause-metadata"] = "true"
        else:
            a2c_opt["pause"] = "true"

    try:
        if await aiopath.exists(listener.link):
            async with aiopen(listener.link, "rb") as tf:
                torrent = await tf.read()
            encoded = b64encode(torrent).decode()
            params = [encoded, [], a2c_opt]
            gid = await TorrentManager.aria2.jsonrpc("addTorrent", params)
            """gid = await TorrentManager.aria2.add_torrent(path=listener.link, options=a2c_opt)"""
        else:
            gid = await TorrentManager.aria2.addUri(
                uris=[listener.link], options=a2c_opt
            )
    except (TimeoutError, ClientError, Exception) as e:
        LOGGER.info(f"Aria2c Download Error: {e}")
        await listener.on_download_error(f"{e}")
        return
    download = await TorrentManager.aria2.tellStatus(gid)
    if download.get("errorMessage"):
        error = str(download["errorMessage"]).replace("<", " ").replace(">", " ")
        LOGGER.info(f"Aria2c Download Error: {error}")
        await TorrentManager.aria2_remove(download)
        await listener.on_download_error(error)
        return
    if await aiopath.exists(listener.link):
        await remove(listener.link)

    name = aria2_name(download)
    if not is_metadata(download):
        listener.name = listener.name or name
        msg, button = await stop_duplicate_check(listener)
        if msg:
            await TorrentManager.aria2_remove(download)
            await listener.on_download_error(msg, button)
            return
    async with task_dict_lock:
        task_dict[listener.mid] = Aria2Status(listener, gid, queued=add_to_queue)
    if add_to_queue:
        LOGGER.info(f"Added to Queue/Download: {name}. Gid: {gid}")
        if (
            (not listener.select or "bittorrent" not in download)
            and listener.multi <= 1
            and not listener.is_rss
        ):
            await send_status_message(listener.message)
    else:
        LOGGER.info(f"Aria2Download started: {name}. Gid: {gid}")

    await listener.on_download_start()

    if (
        not add_to_queue
        and (not listener.select or not Config.BASE_URL)
        and listener.multi <= 1
        and not listener.is_rss
    ):
        await send_status_message(listener.message)
    elif listener.select and "bittorrent" in download and not is_metadata(download):
        if not add_to_queue:
            await TorrentManager.aria2.forcePause(gid)
        SBUTTONS = bt_selection_buttons(gid, listener)
        msg = "<b>[ MONARCH // CLOUD ]</b>\n<b>FILE SELECTION</b>\nYour download paused. Choose files then press Done Selecting button to start downloading."
        await send_message(listener.message, msg, SBUTTONS)

    if add_to_queue:
        await event.wait()
        if listener.is_cancelled:
            return
        async with task_dict_lock:
            task = task_dict[listener.mid]
            await task.update()
            new_gid = task.gid()

        from ...ext_utils.selection_session import queued_resume
        await queued_resume(listener, lambda: TorrentManager.aria2.unpause(new_gid))
        LOGGER.info(f"Start Queued Download from Aria2c: {name}. Gid: {new_gid}")


async def _add_filtered_torrent(listener, dpath, options):
    api = TorrentManager.aria2
    current = None
    started = False
    listener.filter_metadata_managed = True
    listener.filter_preparing = True
    try:
        queued, event = await check_running_tasks(listener)
        options = dict(options, pause="true", **{"pause-metadata": "true"})
        if await aiopath.exists(listener.link):
            async with aiopen(listener.link, "rb") as tf:
                encoded = b64encode(await tf.read()).decode()
            current = await api.jsonrpc("addTorrent", [encoded, [], options])
        else:
            current = await api.addUri(uris=[listener.link], options=options)
        download = await api.tellStatus(current)
        if download.get("errorMessage"):
            raise ValueError(download["errorMessage"])
        async with task_dict_lock:
            task_dict[listener.mid] = Aria2Status(listener, current, queued=queued)
        await listener.on_download_start()
        if listener.multi <= 1 and not listener.is_rss:
            await send_status_message(listener.message)
        if queued:
            await event.wait()
            if listener.is_cancelled:
                return
            async with task_dict_lock:
                task_dict[listener.mid].queued = False
        def has_manifest(row):
            return bool(row.get("bittorrent", {}).get("info") and not is_metadata(row)
                        and row.get("files") and all(f.get("path") for f in row["files"]))
        if not has_manifest(download):
            if await aiopath.exists(listener.link):
                raise ValueError("aria2 did not expose a paused torrent file list.")
            await api.unpause(current)
            deadline = monotonic() + max(120, int(Config.TORRENT_TIMEOUT or 600))
            while monotonic() < deadline and not listener.is_cancelled:
                download = await api.tellStatus(current)
                if new := download.get("followedBy", []):
                    current = new[0]
                    download = await api.tellStatus(current)
                if download.get("status") in ("error", "removed"):
                    raise ValueError(download.get("errorMessage") or "Torrent metadata failed.")
                if has_manifest(download) and download.get("status") == "paused":
                    break
                if "bittorrent" in download and not is_metadata(download) and download.get("status") == "active":
                    await api.forcePause(current)
                    raise ValueError("aria2 did not honor pause-metadata; torrent stopped.")
                await sleep(0.5)
            else:
                if listener.is_cancelled:
                    return
                raise ValueError("Torrent metadata timed out.")
        if listener.is_cancelled:
            return
        if download.get("status") != "paused":
            await api.forcePause(current)
            raise ValueError("aria2 torrent was not paused before file selection.")
        listener.is_torrent = True
        listener.name = listener.name or aria2_name(download)
        await filter_aria(api, current, listener, download.get("dir", dpath))
        if getattr(listener, "file_limit", None) is not None:
            listener.file_limit_base = download.get("dir", dpath)
        if listener.is_cancelled:
            return
        blocked, _ = await check_blacklisted_keywords(listener, aria2_name(download))
        if blocked:
            raise ValueError("Torrent name contains a blacklisted keyword.")
        msg, button = await stop_duplicate_check(listener)
        if msg:
            await listener.on_download_error(msg, button)
            return
        if not (Config.BASE_URL and listener.select):
            if error := await limit_checker(listener):
                await listener.on_download_error(error, is_limit=True)
                return
        # The status adapter otherwise follows the metadata GID itself.
        async with task_dict_lock:
            task = task_dict.get(listener.mid)
            if task is None:
                return
            task._gid = current
        listener.filter_preparing = False
        if Config.BASE_URL and listener.select:
            await send_message(listener.message,
                "<b>[ MONARCH // CLOUD ]</b>\n<b>FILE SELECTION</b>\nChoose and save files in the web selector, then press Done Selecting.",
                bt_selection_buttons(current, listener))
        else:
            await api.unpause(current)
        started = True
    except Exception as exc:
        if not listener.is_cancelled:
            await listener.on_download_error(str(exc))
    finally:
        listener.filter_preparing = False
        if not started and current:
            with suppress(Exception):
                await TorrentManager.aria2_remove(await api.tellStatus(current))
        if await aiopath.exists(listener.link):
            await remove(listener.link)
