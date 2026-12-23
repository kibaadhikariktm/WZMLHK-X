from tempfile import NamedTemporaryFile
from ...ext_utils.file_filters import for_listener, NO_ELIGIBLE
from ...ext_utils.file_limit import choose_files, file_order
from asyncio import gather
from json import loads
from secrets import token_hex
from aiofiles.os import remove

from .... import task_dict, task_dict_lock, LOGGER
from ....core.config_manager import BinConfig
from ...ext_utils.bot_utils import cmd_exec
from ...ext_utils.task_manager import (
    check_running_tasks,
    stop_duplicate_check,
    limit_checker,
)
from ...mirror_leech_utils.rclone_utils.transfer import RcloneTransferHelper
from ...mirror_leech_utils.status_utils.queue_status import QueueStatus
from ...mirror_leech_utils.status_utils.rclone_status import RcloneStatus
from ...telegram_helper.message_utils import send_status_message


async def add_rclone_download(listener, path):
    if listener.link.startswith("mrcc:"):
        listener.link = listener.link.split("mrcc:", 1)[1]
        config_path = f"rclone/{listener.user_id}.conf"
    else:
        config_path = "rclone.conf"

    remote, listener.link = listener.link.split(":", 1)
    listener.link = listener.link.strip("/")
    window = getattr(listener, "file_limit", None)
    rclone_select = False
    if listener.link.startswith("rclone_select"):
        rclone_select = True
        if window is not None:
            await listener.on_download_error("Use -fl with a specific Rclone remote path, not a manual file selection.")
            return
        rpath = ""
    else:
        rpath = listener.link

    cmd1 = [
        BinConfig.RCLONE_NAME,
        "lsjson",
        "--fast-list",
        "--stat",
        "--no-mimetype",
        "--no-modtime",
        "--config",
        config_path,
        f"{remote}:{rpath}",
    ]
    cmd2 = [
        BinConfig.RCLONE_NAME,
        "size",
        "--fast-list",
        "--json",
        "--config",
        config_path,
        f"{remote}:{rpath}",
    ]
    if rclone_select:
        cmd2.extend(("--files-from", listener.link))
        res = await cmd_exec(cmd2)
        if res[2] != 0:
            if res[2] != -9:
                msg = f"Error: While getting rclone stat/size. Path: {remote}:{listener.link}. Stderr: {res[1][:4000]}"
                await listener.on_download_error(msg)
            return
        try:
            rsize = loads(res[0])
        except Exception as err:
            await listener.on_download_error(f"RcloneDownload JsonLoad: {err}")
            return
        if not listener.name:
            listener.name = listener.link
        path += listener.name
    else:
        res1, res2 = await gather(cmd_exec(cmd1), cmd_exec(cmd2))
        if res1[2] != 0 or res2[2] != 0:
            if res1[2] != -9:
                err = res1[1] or res2[1]
                msg = f"Error: While getting rclone stat/size. Path: {remote}:{listener.link}. Stderr: {err[:4000]}"
                await listener.on_download_error(msg)
            return
        try:
            rstat = loads(res1[0])
            rsize = loads(res2[0])
        except Exception as err:
            await listener.on_download_error(f"RcloneDownload JsonLoad: {err}")
            return
        if rstat["IsDir"]:
            if not listener.name:
                listener.name = (
                    listener.link.rsplit("/", 1)[-1] if listener.link else remote
                )
            path += listener.name
        else:
            listener.name = listener.link.rsplit("/", 1)[-1]
    listener.size = rsize["bytes"]
    filt = for_listener(listener)
    allowed_paths = None
    if filt.active or window is not None:
        try:
            if not rclone_select and not rstat["IsDir"]:
                if filt.match(rstat.get("Name") or listener.name, early=window is None):
                    await listener.on_download_error(NO_ELIGIBLE)
                    return
                if window is not None:
                    choose_files((rstat,), window)
            else:
                # List metadata only; use an exact allowlist so regex semantics
                # (including Python-only features) stay consistent across engines.
                # Do not override custom rclone selection/filter flags.
                custom = listener.rc_flags or ""
                custom_keys = {flag.split(":", 1)[0].split("=", 1)[0].strip()
                               for flag in custom.split("|")}
                if window is not None and custom_keys.intersection({"-f", "--ignore-case"}):
                    raise ValueError("Remove custom Rclone file-filter flags when using -fl.")
                if any(flag in custom for flag in ("--filter", "--include", "--exclude", "--files-from")):
                    if window is not None:
                        raise ValueError("Remove custom Rclone file-filter flags when using -fl.")
                    LOGGER.info("Custom rclone filters present; retaining post-download filename filtering.")
                else:
                    cmd = [BinConfig.RCLONE_NAME, "lsjson", "--recursive", "--files-only",
                           "--fast-list", "-L", "--no-mimetype", "--no-modtime", "--config",
                           config_path, f"{remote}:{rpath}"]
                    if rclone_select:
                        cmd.extend(("--files-from", listener.link))
                    out, err, code = await cmd_exec(cmd)
                    if code:
                        raise ValueError(f"Could not list rclone files for filtering: {err[:500]}")
                    rows = loads(out)
                    def eligible_rows():
                        for row in rows:
                            name = row["Path"]
                            if not name or "\n" in name or "\r" in name:
                                raise ValueError("Cannot safely represent this rclone filename in a filter list.")
                            if not filt.match(name, early=window is None):
                                yield row
                    if window is not None:
                        rows.sort(key=lambda row: file_order(row["Path"]))
                        selected = choose_files(eligible_rows(), window)
                    else:
                        selected = eligible_rows()
                    allowed_paths = []
                    size = 0
                    known_sizes = True
                    for row in selected:
                        allowed_paths.append(row["Path"])
                        n = int(row.get("Size", -1))
                        known_sizes &= n >= 0
                        size += max(0, n)
                    del selected
                    if not allowed_paths:
                        await listener.on_download_error(NO_ELIGIBLE)
                        return
                    if known_sizes:
                        listener.size = size
                    del rows, out
        except Exception as exc:
            await listener.on_download_error(str(exc))
            return
    gid = token_hex(5)

    if not rclone_select:
        msg, button = await stop_duplicate_check(listener)
        if msg:
            await listener.on_download_error(msg, button)
            return
        if limit_exceeded := await limit_checker(listener):
            await listener.on_download_error(limit_exceeded, is_limit=True)
            return

    add_to_queue, event = await check_running_tasks(listener)
    if add_to_queue:
        LOGGER.info(f"Added to Queue/Download: {listener.name}")
        async with task_dict_lock:
            task_dict[listener.mid] = QueueStatus(listener, gid, "dl")
        await listener.on_download_start()
        if listener.multi <= 1:
            await send_status_message(listener.message)
        await event.wait()
        if listener.is_cancelled:
            return

    RCTransfer = RcloneTransferHelper(listener)
    async with task_dict_lock:
        task_dict[listener.mid] = RcloneStatus(listener, RCTransfer, gid, "dl")

    if add_to_queue:
        LOGGER.info(f"Start Queued Download with rclone: {listener.link}")
    else:
        await listener.on_download_start()
        if listener.multi <= 1:
            await send_status_message(listener.message)
        LOGGER.info(f"Download with rclone: {listener.link}")

    try:
        if allowed_paths is None:
            await RCTransfer.download(remote, config_path, path)
        else:
            with NamedTemporaryFile(mode="w", encoding="utf-8", prefix="rclone-filter-") as manifest:
                manifest.write("\n".join(allowed_paths) + "\n")
                manifest.flush()
                listener.rclone_filter_manifest = manifest.name
                del allowed_paths
                try:
                    await RCTransfer.download(remote, config_path, path)
                finally:
                    listener.rclone_filter_manifest = None
    finally:
        if rclone_select:
            await remove(listener.link)
