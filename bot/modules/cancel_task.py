from asyncio import sleep
from pyrogram.enums import ButtonStyle

from .. import task_dict, task_dict_lock
from ..core.tg_client import Config
from ..helper.ext_utils.bot_utils import new_task
from ..helper.ext_utils.status_utils import (
    get_task_by_gid,
    get_all_tasks,
    MirrorStatus,
)
from ..core.tg_client import TgClient
from ..helper.telegram_helper import button_build
from ..helper.telegram_helper.bot_commands import BotCommands
from ..helper.telegram_helper.filters import CustomFilters
from ..helper.telegram_helper.message_utils import (
    send_message,
    auto_delete_message,
    delete_message,
    edit_message,
)


def record_cancellation(task, actor, method, is_sudo=False):
    listener = task.listener

    if actor is None:
        listener.cancellation_info = {
            "actor": "Unknown",
            "method": method,
        }
        return

    actor_id = actor.id
    username = getattr(actor, "username", None)
    actor_name = f"@{username}" if username else f"User ID: {actor_id}"

    if actor_id == Config.OWNER_ID:
        role = "Bot owner"
    elif actor_id == listener.user_id:
        role = "Task owner"
    elif is_sudo:
        role = "Sudo/admin"
    else:
        role = "User"

    listener.cancellation_info = {
        "actor": f"{actor_name} ({role})",
        "actor_id": actor_id,
        "method": method,
    }


@new_task
async def cancel(_, message):
    user_id = (message.from_user or message.sender_chat).id
    words = message.text.strip().split()
    cmd, _, username = words[0].partition("@")
    if username and username.lower() != TgClient.BNAME.lower():
        return
    gid = next((cmd[len(alias)+2:] for alias in BotCommands.CancelTaskCommand
                if cmd.startswith(f"/{alias}_")), "")
    if not gid and len(words) == 2:
        gid = words[1]
    if gid and all(c.isalnum() or c in "_-" for c in gid):
        if gid.startswith("batch") and len(gid) == 17:
            from ..helper.batches import cancel_batch, topic
            result = await cancel_batch(gid, message)
            thread = topic(message)
            await send_message(message.chat.id, result, **({"message_thread_id": thread} if thread else {}))
            return
        task = await get_task_by_gid(gid)
        if task is None:
            if Config.DATABASE_URL and len(gid) in (8, 32):
                try:
                    from ..helper.auto_cycle.controller import cancel_persisted
                    if await cancel_persisted(gid, message):
                        return
                except ImportError:
                    pass
            await send_message(message, f"GID: <code>{gid}</code> Not Found.")
            return
    elif len(words) == 1 and (reply_to_id := message.reply_to_message_id):
        async with task_dict_lock:
            task = next((item for item in task_dict.values()
                         if callable(getattr(item, "cycle_files", None))
                         and item.listener.message.id == reply_to_id
                         and item.listener.message.chat.id == message.chat.id), None)
            if task is None:
                task = task_dict.get(reply_to_id)
                if task and task.listener.message.chat.id != message.chat.id:
                    task = None
        if task is None:
            from ..helper.batches import ACTIVE, cancel_batch, topic
            for tag, batch in list(ACTIVE.items()):
                if (batch.doc["chat"] == message.chat.id and
                        reply_to_id in (batch.doc["origin"], getattr(batch.panel, "id", None))):
                    result = await cancel_batch(tag, message)
                    thread = topic(message)
                    await send_message(message.chat.id, result, **({"message_thread_id": thread} if thread else {}))
                    return
            await send_message(message, "This is not an active task!")
            return
    else:
        msg = (
            "Reply to an active Command message which was used to start the download"
            f" or send <code>/{BotCommands.CancelTaskCommand[0]} GID</code> to cancel it!"
        )
        await send_message(message, msg)
        return
    if (
        user_id != Config.OWNER_ID
        and task.listener.user_id != user_id
        and not await CustomFilters.sudo("", message)
    ):
        await send_message(message, "This task is not for you!")
        return

    actor = message.from_user or message.sender_chat
    record_cancellation(
        task,
        actor,
        "/cancel",
        is_sudo=(
            user_id != Config.OWNER_ID
            and user_id != task.listener.user_id
        ),
    )

    obj = task.task()
    await obj.cancel_task()


@new_task
async def cancel_multi(_, query):
    data = query.data.split()
    user_id = query.from_user.id
    if user_id != int(data[1]) and not await CustomFilters.sudo("", query):
        await query.answer("Not Yours!", show_alert=True)
        return
    from ..helper.batches import cancel_batch
    msg = await cancel_batch(data[2], query)
    await query.answer(msg, show_alert=True)


async def cancel_all(status, user_id, actor=None, is_sudo=False):
    stopped_batches = False
    if status.strip() == "All":
        from ..helper.batches import ACTIVE
        for batch in list(ACTIVE.values()):
            if not user_id or batch.doc["owner"] == int(user_id):
                await batch.cancel()
                stopped_batches = True
    matches = await get_all_tasks(status.strip(), user_id)
    if not matches:
        return stopped_batches
    for task in matches:
        if getattr(getattr(task.listener, "batch", None), "stopped", False):
            continue
        record_cancellation(
            task,
            actor,
            "/cancelall",
            is_sudo=is_sudo,
        )
        obj = task.task()
        await obj.cancel_task()
        await sleep(2)
    return True


def create_cancel_buttons(is_sudo, user_id=""):
    buttons = button_build.ButtonMaker()
    buttons.data_button(
        "Downloading", f"canall ms {MirrorStatus.STATUS_DOWNLOAD} {user_id}"
    )
    buttons.data_button(
        "Uploading", f"canall ms {MirrorStatus.STATUS_UPLOAD} {user_id}"
    )
    buttons.data_button("Seeding", f"canall ms {MirrorStatus.STATUS_SEED} {user_id}")
    buttons.data_button("Spltting", f"canall ms {MirrorStatus.STATUS_SPLIT} {user_id}")
    buttons.data_button("Cloning", f"canall ms {MirrorStatus.STATUS_CLONE} {user_id}")
    buttons.data_button(
        "Extracting", f"canall ms {MirrorStatus.STATUS_EXTRACT} {user_id}"
    )
    buttons.data_button(
        "Archiving", f"canall ms {MirrorStatus.STATUS_ARCHIVE} {user_id}"
    )
    buttons.data_button("QueuedDl", f"canall ms {MirrorStatus.STATUS_QUEUEDL} {user_id}")
    buttons.data_button("QueuedUp", f"canall ms {MirrorStatus.STATUS_QUEUEUP} {user_id}")
    buttons.data_button(
        "SampleVideo", f"canall ms {MirrorStatus.STATUS_SAMVID} {user_id}"
    )
    buttons.data_button("ConvertMedia", f"canall ms {MirrorStatus.STATUS_CONVERT} {user_id}")
    buttons.data_button("FFmpeg", f"canall ms {MirrorStatus.STATUS_FFMPEG} {user_id}")
    buttons.data_button("Paused", f"canall ms {MirrorStatus.STATUS_PAUSED} {user_id}")
    buttons.data_button("All", f"canall ms All {user_id}")
    if is_sudo:
        if user_id:
            buttons.data_button("All Added Tasks", f"canall bot ms {user_id}")
        else:
            buttons.data_button("My Tasks", f"canall user ms {user_id}")
    buttons.data_button("Close", f"canall close ms {user_id}", style=ButtonStyle.DANGER)
    return buttons.build_menu(2)


@new_task
async def cancel_all_buttons(_, message):
    async with task_dict_lock:
        count = len(task_dict)
    if count == 0:
        await send_message(message, "No active tasks!")
        return
    is_sudo = (
        message.from_user.id == Config.OWNER_ID
        or await CustomFilters.sudo("", message)
    )
    button = create_cancel_buttons(is_sudo, message.from_user.id)
    can_msg = await send_message(message, "<b>[ MONARCH // CLOUD ]</b>\n<b>TASK CONTROL</b>\nChoose tasks to cancel!", button)
    await auto_delete_message(message, can_msg)


@new_task
async def cancel_all_update(_, query):
    data = query.data.split()
    message = query.message
    reply_to = message.reply_to_message
    user_id = int(data[3]) if len(data) > 3 else ""
    is_sudo = (
        query.from_user.id == Config.OWNER_ID
        or await CustomFilters.sudo("", query)
    )
    if not is_sudo and user_id != query.from_user.id:
        await query.answer("Not Yours!", show_alert=True)
        return
    else:
        await query.answer()
    if data[1] == "close":
        await delete_message(reply_to, message)
    elif data[1] == "back":
        button = create_cancel_buttons(is_sudo, user_id)
        await edit_message(message, "<b>[ MONARCH // CLOUD ]</b>\n<b>TASK CONTROL</b>\nChoose tasks to cancel!", button)
    elif data[1] == "bot":
        button = create_cancel_buttons(is_sudo, "")
        await edit_message(message, "<b>[ MONARCH // CLOUD ]</b>\n<b>TASK CONTROL</b>\nChoose tasks to cancel!", button)
    elif data[1] == "user":
        button = create_cancel_buttons(is_sudo, query.from_user.id)
        await edit_message(message, "<b>[ MONARCH // CLOUD ]</b>\n<b>TASK CONTROL</b>\nChoose tasks to cancel!", button)
    elif data[1] == "ms":
        buttons = button_build.ButtonMaker()
        buttons.data_button("Yes!", f"canall {data[2]} confirm {user_id}")
        buttons.data_button("Back", f"canall back confirm {user_id}")
        buttons.data_button(
            "Close", f"canall close confirm {user_id}", style=ButtonStyle.DANGER
        )
        button = buttons.build_menu(2)
        await edit_message(
            message, f"Are you sure you want to cancel all {data[2]} tasks", button
        )
    else:
        button = create_cancel_buttons(is_sudo, user_id)
        await edit_message(message, "<b>[ MONARCH // CLOUD ]</b>\n<b>TASK CONTROL</b>\nChoose tasks to cancel.", button)
        res = await cancel_all(
            data[1],
            user_id,
            actor=query.from_user,
            is_sudo=is_sudo,
        )
        if not res:
            await send_message(reply_to, f"No matching tasks for {data[1]}!")
