from asyncio import TimeoutError, gather, get_running_loop, open_connection, sleep, wait_for
from contextlib import suppress
from inspect import iscoroutinefunction
from pathlib import Path

from aioaria2 import Aria2WebsocketClient
from aiohttp import ClientError
from aioqbt.client import create_client
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from .. import LOGGER, aria2_options
from .config_manager import Config


def wrap_with_retry(obj, max_retries=3):
    for attr_name in dir(obj):
        if attr_name.startswith("_"):
            continue

        attr = getattr(obj, attr_name)
        if iscoroutinefunction(attr):
            retry_policy = retry(
                stop=stop_after_attempt(max_retries),
                wait=wait_exponential(multiplier=1, min=1, max=5),
                retry=retry_if_exception_type(
                    (ClientError, TimeoutError, RuntimeError)
                ),
            )
            wrapped = retry_policy(attr)
            setattr(obj, attr_name, wrapped)
    return obj


async def connect_engine(name, port, factory, timeout=45):
    """Wait for a local daemon to bind, then verify that its API is usable.

    A successful daemon launcher exit does not guarantee API readiness.
    Check the socket before constructing an API client so connection-refused
    retries do not repeatedly allocate HTTP sessions.
    """
    loop = get_running_loop()
    deadline = loop.time() + timeout
    next_log = loop.time() + 5
    last_error = None
    while (remaining := deadline - loop.time()) > 0:
        try:
            _, writer = await wait_for(
                open_connection("127.0.0.1", port), min(2, remaining)
            )
            writer.close()
            await wait_for(writer.wait_closed(), min(2, max(0.01, deadline - loop.time())))
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            return await wait_for(factory(), min(5, remaining))
        except (OSError, ClientError, TimeoutError) as exc:
            last_error = exc
        if loop.time() >= next_log:
            LOGGER.warning("Waiting for %s API on 127.0.0.1:%s (%s)",
                           name, port, type(last_error).__name__)
            next_log = loop.time() + 5
        remaining = deadline - loop.time()
        if remaining > 0:
            await sleep(min(1, remaining))
    raise RuntimeError(
        f"{name} API on 127.0.0.1:{port} was unavailable after {timeout}s. "
        "Check the daemon startup log, executable, and local API port."
    ) from last_error


class TorrentManager:
    aria2 = None
    qbittorrent = None

    @classmethod
    async def initiate(cls):
        if cls.aria2 and (Config.DISABLE_TORRENTS or cls.qbittorrent):
            return
        try:
            if cls.aria2 is None:
                cls.aria2 = await connect_engine(
                    "Aria2", 6800,
                    lambda: Aria2WebsocketClient.new("http://127.0.0.1:6800/jsonrpc"),
                )
                LOGGER.info("Aria2 initialized successfully.")

            if Config.DISABLE_TORRENTS:
                LOGGER.info("Torrents are disabled.")
                return

            if cls.qbittorrent is None:
                cls.qbittorrent = await connect_engine(
                    "qBittorrent", 8090,
                    lambda: create_client("http://127.0.0.1:8090/api/v2/"),
                )
                cls.qbittorrent = wrap_with_retry(cls.qbittorrent)
                LOGGER.info("qBittorrent initialized successfully.")

        except BaseException:
            LOGGER.exception("Download engine initialization failed")
            # Preserve the original startup error even if cleanup also fails.
            try:
                await wait_for(cls.close_all(), 5)
            except Exception:
                LOGGER.warning("Download engine cleanup failed", exc_info=True)
            raise

    @classmethod
    async def close_all(cls):
        close_tasks = []
        if cls.aria2:
            close_tasks.append(cls.aria2.close())
            cls.aria2 = None
        if cls.qbittorrent:
            close_tasks.append(cls.qbittorrent.close())
            cls.qbittorrent = None
        if close_tasks:
            await gather(*close_tasks)

    @classmethod
    async def aria2_remove(cls, download):
        if download.get("status", "") in ["active", "paused", "waiting"]:
            await cls.aria2.forceRemove(download.get("gid", ""))
        else:
            with suppress(Exception):
                await cls.aria2.removeDownloadResult(download.get("gid", ""))

    @classmethod
    async def remove_all(cls):
        await cls.pause_all()
        if cls.qbittorrent:
            await gather(
                cls.qbittorrent.torrents.delete("all", False),
                cls.aria2.purgeDownloadResult(),
            )
        else:
            await gather(
                cls.aria2.purgeDownloadResult(),
            )
        downloads = []
        results = await gather(cls.aria2.tellActive(), cls.aria2.tellWaiting(0, 1000))
        for res in results:
            downloads.extend(res)
        tasks = []
        tasks.extend(
            cls.aria2.forceRemove(download.get("gid")) for download in downloads
        )
        with suppress(Exception):
            await gather(*tasks)

    @classmethod
    async def overall_speed(cls):
        aria2_speed = await cls.aria2.getGlobalStat()
        download_speed = int(aria2_speed.get("downloadSpeed", "0"))
        upload_speed = int(aria2_speed.get("uploadSpeed", "0"))

        if cls.qbittorrent:
            qb_speed = await cls.qbittorrent.transfer.info()
            download_speed += qb_speed.dl_info_speed
            upload_speed += qb_speed.up_info_speed

        return download_speed, upload_speed

    @classmethod
    async def pause_all(cls):
        pause_tasks = [cls.aria2.forcePauseAll()]
        if cls.qbittorrent:
            pause_tasks.append(cls.qbittorrent.torrents.stop("all"))
        await gather(*pause_tasks)

    @classmethod
    async def change_aria2_option(cls, key, value):
        downloads = []
        results = await gather(cls.aria2.tellActive(), cls.aria2.tellWaiting(0, 1000))
        for res in results:
            downloads.extend(res)
        tasks = [
            cls.aria2.changeOption(download.get("gid"), {key: value})
            for download in downloads
            if download.get("status", "") != "complete"
        ]
        if tasks:
            try:
                await gather(*tasks)
            except Exception as e:
                LOGGER.error(e)
        if key not in ["checksum", "index-out", "out", "pause", "select-file"]:
            await cls.aria2.changeGlobalOption({key: value})
            aria2_options[key] = value


def aria2_name(download_info):
    if "bittorrent" in download_info and download_info["bittorrent"].get("info"):
        return download_info["bittorrent"]["info"]["name"]
    elif download_info.get("files"):
        if download_info["files"][0]["path"].startswith("[METADATA]"):
            return download_info["files"][0]["path"]
        file_path = download_info["files"][0]["path"]
        dir_path = download_info["dir"]
        if file_path.startswith(dir_path):
            return Path(file_path[len(dir_path) + 1 :]).parts[0]
        else:
            return ""
    else:
        return ""


def is_metadata(download_info):
    return any(
        f["path"].startswith("[METADATA]") for f in download_info.get("files", [])
    )
