from asyncio import iscoroutinefunction
from html import escape
from time import monotonic

from .. import task_dict, task_dict_lock, user_data, LOGGER, sabnzbd_client
from ..core.config_manager import Config
from ..core.torrent_manager import TorrentManager
from ..helper.ext_utils.bot_utils import bt_selection_buttons, new_task
from ..helper.ext_utils.status_utils import get_task_by_gid, MirrorStatus, get_readable_file_size
from ..helper.ext_utils.selection_session import confirm, lock_for
from ..helper.telegram_helper.message_utils import send_message, send_status_message, delete_message


def allowed(task, user_id):
    return (task.listener.user_id == user_id or Config.OWNER_ID == user_id
            or user_data.get(user_id, {}).get('SUDO', False))


@new_task
async def select(_, message):
    if not Config.BASE_URL:
        return await send_message(message, 'Base URL not defined!')
    user_id = message.from_user.id
    parts = message.text.split()
    if len(parts) > 1:
        task = await get_task_by_gid(parts[1])
    elif reply := message.reply_to_message_id:
        async with task_dict_lock:
            task = task_dict.get(reply)
    else:
        return await send_message(message, 'Reply to an active torrent/NZB task or use /select GID.')
    if task is None:
        return await send_message(message, 'This is not an active task!')
    if not allowed(task, user_id):
        return await send_message(message, 'This task is not for you!')
    listener = task.listener
    if getattr(listener, 'file_limit', None) is not None or getattr(listener, 'is_auto_cycle', False):
        return await send_message(message, 'Fixed file-range and Auto Cycle tasks cannot be changed here.')
    if not iscoroutinefunction(task.status) or not (listener.is_qbit or listener.is_torrent or listener.is_nzb):
        return await send_message(message, 'Only active torrents and NZB downloads support selection.')
    if await task.status() not in (MirrorStatus.STATUS_DOWNLOAD, MirrorStatus.STATUS_PAUSED, MirrorStatus.STATUS_QUEUEDL, MirrorStatus.STATUS_SELECTION):
        return await send_message(message, 'Task is not in a selectable download stage.')
    if getattr(listener, 'filter_preparing', False) or task.name().startswith(('[METADATA]', 'Trying')):
        return await send_message(message, 'Wait for torrent metadata to finish.')
    async with lock_for(listener):
        try:
            await task.update()
            gid = str(task.hash() if listener.is_qbit else task.gid())
            if listener.is_cancelled or task_dict.get(listener.mid) is not task:
                raise ValueError('Task no longer active.')
            if listener.is_nzb:
                await sabnzbd_client.pause_job(gid)
            elif listener.is_qbit:
                await TorrentManager.qbittorrent.torrents.stop([gid])
            else:
                await TorrentManager.aria2.forcePause(gid)
            # Mark pending before releasing the same lock used by queued_resume.
            listener.select = True
            listener.selection_pending = True
            listener.selection_committed = False
            buttons = bt_selection_buttons(gid, listener)
        except Exception:
            LOGGER.exception('Could not pause torrent for selection')
            return await send_message(message, 'Could not pause this task. Retry after metadata is ready.')
    await send_message(message, '<b>[ MONARCH // CLOUD ]</b>\n<b>FILE SELECTION</b>\nDownload paused. Open the selector, save files, then press Done Selecting.', buttons)
    await send_status_message(message)


@new_task
async def confirm_selection(_, query):
    data = query.data.split()
    if len(data) < 3:
        return await query.answer('Invalid selection button.', show_alert=True)
    task = await get_task_by_gid(data[2])
    message = query.message
    if task is None:
        await query.answer('This task is no longer active.', show_alert=True)
        return await delete_message(message)
    if not allowed(task, query.from_user.id):
        return await query.answer('This task is not for you!', show_alert=True)
    listener = task.listener
    session = getattr(listener, 'selection_session', None)
    if (not session or len(data) != 4 or data[3] != session.token[:12]
            or session.confirmed or not getattr(listener, 'selection_pending', False)):
        return await query.answer('Selection expired. Use /select.', show_alert=True)
    if data[1] == 'pin':
        if monotonic() >= session.expiry:
            return await query.answer('Selection expired. Use /select.', show_alert=True)
        return await query.answer(session.pin, show_alert=True)
    if data[1] == 'cancel':
        if not getattr(listener, 'selection_pending', False):
            return await query.answer('Selection already closed.', show_alert=True)
        await query.answer()
        async with lock_for(listener):
            if getattr(listener, 'selection_pending', False) and getattr(listener, 'selection_session', None) is session:
                await task.cancel_task()
        return await delete_message(message)
    if data[1] != 'done' or len(data) != 4:
        return await query.answer('Invalid selection button.', show_alert=True)
    await query.answer('Checking selection…')
    try:
        count, size = await confirm(task, session.gid, nonce=data[3])
    except ValueError as exc:
        LOGGER.warning('Selector confirmation failed: %s', exc)
        return await send_message(message, 'Selection not started: ' + escape(str(exc)))
    except Exception:
        LOGGER.exception('Selector engine operation failed')
        return await send_message(message, 'Could not verify or resume the selection. Check the task before retrying.')
    confirmation = await send_message(message, f'<b>[ MONARCH // CLOUD ]</b>\n<b>SELECTION SAVED</b>\nSelected {count} files · {get_readable_file_size(size)}. ' +
                                      ('Waiting in download queue.' if task.queued else 'Download resumed.'))
    try:
        await send_status_message(message)
    finally:
        # The live status panel replaces the success notice. Do not delete
        # confirmation errors: those return earlier and remain visible.
        await delete_message(message, confirmation)
