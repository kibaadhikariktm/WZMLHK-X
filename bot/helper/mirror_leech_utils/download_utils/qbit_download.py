from pathlib import Path
from time import monotonic
from contextlib import suppress
from aiofiles.os import remove, path as aiopath
from aiofiles import open as aiopen
from asyncio import sleep, TimeoutError
from aioqbt.api import AddFormBuilder
from aioqbt.exc import AQError
from aiohttp.client_exceptions import ClientError

from .... import (
    task_dict,
    task_dict_lock,
    LOGGER,
    qb_torrents,
)
from ....core.config_manager import Config
from ....core.torrent_manager import TorrentManager
from ...ext_utils.bot_utils import bt_selection_buttons
from ...ext_utils.file_filters import for_listener
from ...ext_utils.torrent_filters import filter_qbit
from ...ext_utils.task_manager import (
    check_running_tasks,
    stop_duplicate_check,
    check_blacklisted_keywords,
    limit_checker,
)
from ...listeners.qbit_listener import on_download_start
from ...mirror_leech_utils.status_utils.qbit_status import QbittorrentStatus
from ...mirror_leech_utils.status_utils.queue_status import QueueStatus
from ...telegram_helper.message_utils import (
    send_message,
    delete_message,
    send_status_message,
)

"""
Only v1 torrents
#from hashlib import sha1
#from base64 import b16encode, b32decode
#from bencoding import bencode, bdecode
#from re import search as re_search
def _get_hash_magnet(mgt: str):
    hash_ = re_search(r'(?<=xt=urn:btih:)[a-zA-Z0-9]+', mgt).group(0)
    if len(hash_) == 32:
        hash_ = b16encode(b32decode(hash_.upper())).decode()
    return hash_

def _get_hash_file(fpath):
    with open(fpath, "rb") as f:
        decodedDict = bdecode(f.read())
        return sha1(bencode(decodedDict[b'info'])).hexdigest()
"""


async def add_qb_torrent(listener, path, ratio, seed_time):
    if Config.DISABLE_TORRENTS:
        await listener.on_download_error("Torrents are disabled in the configuration.")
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
    if (for_listener(listener).active or getattr(listener, "file_limit", None) is not None
            or (Config.BASE_URL and listener.select)):
        await _add_filtered_qb(listener, path, ratio, seed_time)
        return
    try:
        form = AddFormBuilder.with_client(TorrentManager.qbittorrent)
        if await aiopath.exists(listener.link):
            async with aiopen(listener.link, "rb") as f:
                data = await f.read()
                form = form.include_file(data)
        else:
            form = form.include_url(listener.link)
        form = form.savepath(path).tags([f"{listener.mid}"])
        add_to_queue, event = await check_running_tasks(listener)
        if add_to_queue:
            form = form.stopped(add_to_queue)
        if ratio:
            form = form.ratio_limit(ratio)
        if seed_time:
            form = form.seeding_time_limit(int(seed_time))
        try:
            await TorrentManager.qbittorrent.torrents.add(form.build())
        except (ClientError, TimeoutError, Exception, AQError) as e:
            LOGGER.error(
                f"{e}. {listener.mid}. Already added torrent or unsupported link/file type!"
            )
            await listener.on_download_error(
                f"{e}. {listener.mid}. Already added torrent or unsupported link/file type!"
            )
            return
        tor_info = await TorrentManager.qbittorrent.torrents.info(tag=f"{listener.mid}")
        if len(tor_info) == 0:
            while True:
                if add_to_queue and event.is_set():
                    add_to_queue = False
                tor_info = await TorrentManager.qbittorrent.torrents.info(
                    tag=f"{listener.mid}"
                )
                if len(tor_info) > 0:
                    break
                await sleep(1)
        tor_info = tor_info[0]
        listener.name = listener.name or tor_info.name
        ext_hash = tor_info.hash

        if tor_info.state != "metaDL":
            msg, button = await stop_duplicate_check(listener)
            if msg:
                await TorrentManager.qbittorrent.torrents.stop([ext_hash])
                await sleep(0.3)
                await TorrentManager.qbittorrent.torrents.delete([ext_hash], True)
                await TorrentManager.qbittorrent.torrents.delete_tags(
                    [f"{listener.mid}"]
                )
                await listener.on_download_error(msg, button)
                return

        async with task_dict_lock:
            task_dict[listener.mid] = QbittorrentStatus(listener, queued=add_to_queue)
        await on_download_start(f"{listener.mid}")

        if add_to_queue:
            LOGGER.info(f"Added to Queue/Download: {tor_info.name} - Hash: {ext_hash}")
        else:
            LOGGER.info(f"QbitDownload started: {tor_info.name} - Hash: {ext_hash}")

        await listener.on_download_start()

        if Config.BASE_URL and listener.select:
            if listener.link.startswith("magnet:"):
                metamsg = "Downloading Metadata, wait then you can select files. Use torrent file to avoid this wait."
                meta = await send_message(listener.message, metamsg)
                while True:
                    tor_info = await TorrentManager.qbittorrent.torrents.info(
                        tag=f"{listener.mid}"
                    )
                    if len(tor_info) == 0:
                        await delete_message(meta)
                        return
                    try:
                        tor_info = tor_info[0]
                        if tor_info.state not in [
                            "metaDL",
                            "checkingResumeData",
                            "stoppedDL",
                        ]:
                            await delete_message(meta)
                            break
                    except Exception:
                        await delete_message(meta)
                        return

            ext_hash = tor_info.hash
            if not add_to_queue:
                await TorrentManager.qbittorrent.torrents.stop([ext_hash])
            SBUTTONS = bt_selection_buttons(ext_hash, listener)
            msg = "<b>[ MONARCH // CLOUD ]</b>\n<b>FILE SELECTION</b>\nYour download paused. Choose files then press Done Selecting button to start downloading."
            await send_message(listener.message, msg, SBUTTONS)
        elif listener.multi <= 1 and not listener.is_rss:
            await send_status_message(listener.message)

        if event is not None:
            if not event.is_set():
                await event.wait()
                if listener.is_cancelled:
                    return
                LOGGER.info(
                    f"Start Queued Download from Qbittorrent: {tor_info.name} - Hash: {ext_hash}"
                )
            await on_download_start(f"{listener.mid}")
            from ...ext_utils.selection_session import queued_resume
            await queued_resume(listener, lambda: TorrentManager.qbittorrent.torrents.start([ext_hash]))
    except (ClientError, TimeoutError, Exception, AQError) as e:
        if f"{listener.mid}" in qb_torrents:
            del qb_torrents[f"{listener.mid}"]
        await listener.on_download_error(f"{e}")
    finally:
        if await aiopath.exists(listener.link):
            await remove(listener.link)


async def _add_filtered_qb(listener, path, ratio, seed_time):
    """Metadata first; join ordinary task registry and queue without starting payload."""
    api = TorrentManager.qbittorrent.torrents
    tag = str(listener.mid)
    hash_ = None
    started = False
    listener.filter_preparing = True
    try:
        form = AddFormBuilder.with_client(TorrentManager.qbittorrent)
        local = await aiopath.exists(listener.link)
        if local:
            async with aiopen(listener.link, "rb") as f:
                form = form.include_file(await f.read())
        else:
            version = await TorrentManager.qbittorrent.app.version()
            if not str(version).lstrip("v").startswith("5.") or not hasattr(form, "stop_condition"):
                raise ValueError("Pre-download filters need qBittorrent 5.x and current aioqbt.")
            form = form.include_url(listener.link).stop_condition("MetadataReceived")
        form = form.savepath(path).tags([tag]).auto_tmm(False).stopped(local)
        if ratio:
            form = form.ratio_limit(ratio)
        if seed_time:
            form = form.seeding_time_limit(int(seed_time))

        queued, event = await check_running_tasks(listener)
        if queued:
            listener.name = listener.name or "Torrent metadata"
            async with task_dict_lock:
                task_dict[listener.mid] = QueueStatus(listener, tag, "dl")
            await listener.on_download_start()
            if listener.multi <= 1 and not listener.is_rss:
                await send_status_message(listener.message)
            await event.wait()
            if listener.is_cancelled:
                return
        # Remote/magnet additions use the same metadata stop condition as
        # Auto Cycle. Do not start then stop a paused magnet (which can clear
        # the stop condition in some qB versions).
        await api.add(form.build())

        async def owned():
            info = await api.info(tag=tag)
            if not info:
                return None
            if (len(info) != 1 or list(info[0].tags) != [tag]
                    or Path(info[0].save_path).resolve() != Path(path).resolve()):
                raise ValueError("Torrent ownership mismatch; refusing to modify another task.")
            return info[0]

        deadline = monotonic() + 60
        while not listener.is_cancelled and monotonic() < deadline:
            tor = await owned()
            if tor:
                hash_ = tor.hash
                break
            await sleep(0.5)
        if not hash_:
            if listener.is_cancelled:
                return
            raise ValueError("qBittorrent did not return the new torrent.")
        listener.name = listener.name or tor.name
        async with task_dict_lock:
            task_dict[listener.mid] = QbittorrentStatus(listener, queued=False)
        if not queued:
            await listener.on_download_start()
        if listener.multi <= 1 and not listener.is_rss:
            await send_status_message(listener.message)

        # A local torrent already has metadata. Magnet and remote URLs can be
        # started only to obtain metadata; qB 5 stops before downloading pieces.
        stopped_states = ("stoppedDL", "stoppedUP", "pausedDL", "pausedUP")
        deadline = monotonic() + max(120, int(Config.TORRENT_TIMEOUT or 600))
        while monotonic() < deadline and not listener.is_cancelled:
            tor = await owned()
            if not tor:
                raise ValueError("Torrent disappeared during metadata retrieval.")
            if tor.state in stopped_states:
                try:
                    rows = await api.files(hash_)
                except AQError:
                    rows = []
                if rows:
                    break
                # MetadataReceived should either be stopped with a list,
                # or still fetching metadata. Never manually start it here.
            elif tor.state in ("downloading", "stalledDL", "forcedDL", "uploading", "stalledUP"):
                await api.stop([hash_])
                raise ValueError("qBittorrent did not honor the metadata stop condition.")
            elif tor.state in ("error", "missingFiles"):
                raise ValueError("Torrent metadata could not be retrieved.")
            await sleep(0.5)
        else:
            if listener.is_cancelled:
                return
            raise ValueError("Torrent metadata timed out.")
        if listener.is_cancelled:
            return
        # Freeze priorities and validate against the same file list.
        await filter_qbit(api, hash_, listener)
        if getattr(listener, "file_limit", None) is not None:
            listener.file_limit_base = path
        if listener.is_cancelled:
            return
        listener.name = getattr(listener, "custom_name", None) or tor.name
        blocked, keyword = await check_blacklisted_keywords(listener, tor.name)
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
        listener.filter_preparing = False
        await on_download_start(tag)
        if Config.BASE_URL and listener.select:
            await send_message(listener.message,
                "<b>[ MONARCH // CLOUD ]</b>\n<b>FILE SELECTION</b>\nChoose and save files in the web selector, then press Done Selecting.",
                bt_selection_buttons(hash_, listener))
        else:
            await api.start([hash_])
        started = True
    except Exception as exc:
        if not listener.is_cancelled:
            await listener.on_download_error(str(exc))
    finally:
        listener.filter_preparing = False
        if not started:
            # Only remove our own verified torrent, never an unrelated duplicate.
            with suppress(Exception):
                owned_rows = await api.info(tag=tag)
                if (len(owned_rows) == 1 and list(owned_rows[0].tags) == [tag]
                        and Path(owned_rows[0].save_path).resolve() == Path(path).resolve()
                        and (not hash_ or owned_rows[0].hash == hash_)):
                    owned_hash = owned_rows[0].hash
                    await api.stop([owned_hash])
                    await api.delete([owned_hash], True)
                    await api.delete_tags([tag])
            qb_torrents.pop(tag, None)
        if await aiopath.exists(listener.link):
            await remove(listener.link)
