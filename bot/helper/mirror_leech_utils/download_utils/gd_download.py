from ...ext_utils.file_filters import for_listener, NO_ELIGIBLE
from secrets import token_hex

from .... import task_dict, task_dict_lock, LOGGER
from ...ext_utils.bot_utils import sync_to_async
from ...ext_utils.filename_extension import preserve_extension
from ...ext_utils.task_manager import (
    check_running_tasks,
    stop_duplicate_check,
    limit_checker,
)
from ...mirror_leech_utils.gdrive_utils.count import GoogleDriveCount
from ...mirror_leech_utils.gdrive_utils.download import GoogleDriveDownload
from ...mirror_leech_utils.status_utils.gdrive_status import GoogleDriveStatus
from ...mirror_leech_utils.status_utils.queue_status import QueueStatus
from ...telegram_helper.message_utils import send_status_message


async def add_gd_download(listener, path):
    filt = for_listener(listener)
    window = getattr(listener, "file_limit", None)
    drive = (GoogleDriveCount(filt, window) if window is not None
             else GoogleDriveCount(filt if filt.active else None))
    name, mime_type, listener.size, file_count, _ = await sync_to_async(
        drive.count, listener.link, listener.user_id
    )
    if mime_type is None:
        await listener.on_download_error(name)
        return

    if (getattr(listener, "custom_name", "") and mime_type != "Folder"
            and not mime_type.startswith("application/vnd.google-apps.")):
        listener.name = preserve_extension(listener.name, name, mime_type)
    if filt.active and (not file_count or (mime_type != "Folder" and filt.match(listener.name or name, early=True))):
        await listener.on_download_error(NO_ELIGIBLE)
        return
    listener.name = listener.name or name
    if window is not None:
        listener.gdrive_limit_plan = drive.selected_files
        listener.gdrive_limit_folder = mime_type == "Folder"
        if not listener.gdrive_limit_plan:
            await listener.on_download_error(NO_ELIGIBLE)
            return
    gid = token_hex(5)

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

    drive = GoogleDriveDownload(listener, path)
    async with task_dict_lock:
        task_dict[listener.mid] = GoogleDriveStatus(listener, drive, gid, "dl")

    if add_to_queue:
        LOGGER.info(f"Start Queued Download from GDrive: {listener.name}")
    else:
        LOGGER.info(f"Download from GDrive: {listener.name}")
        await listener.on_download_start()
        if listener.multi <= 1:
            await send_status_message(listener.message)

    await sync_to_async(drive.download)
