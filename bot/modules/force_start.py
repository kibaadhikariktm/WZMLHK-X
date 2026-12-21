from .. import (
    task_dict,
    task_dict_lock,
    user_data,
)
from ..core.config_manager import Config
from ..helper.ext_utils.bot_utils import new_task
from ..helper.ext_utils.status_utils import get_task_by_gid
from ..helper.telegram_helper.bot_commands import BotCommands
from ..helper.telegram_helper.message_utils import send_message
from ..helper.ext_utils.task_manager import prioritize_queued


@new_task
async def remove_from_queue(_, message):
    user_id = (message.from_user or message.sender_chat).id
    msg = message.text.split()
    status = msg[1] if len(msg) > 1 and msg[1] in ["fd", "fu"] else ""
    if status and len(msg) > 2 or not status and len(msg) > 1:
        gid = msg[2] if status else msg[1]
        task = await get_task_by_gid(gid)
        if task is None:
            await send_message(message, f"GID: <code>{gid}</code> Not Found.")
            return
    elif reply_to_id := message.reply_to_message_id:
        async with task_dict_lock:
            task = task_dict.get(reply_to_id)
        if task is None:
            await send_message(message, "This is not an active task!")
            return
    elif len(msg) in {1, 2}:
        msg = (
            f"Reply to the command or use <code>/{BotCommands.ForceStartCommand[0]} [fd|fu] GID</code>. "
            "Give priority to downloads (fd), uploads (fu), or both. Queue limits still apply."
        )
        await send_message(message, msg)
        return
    if (
        Config.OWNER_ID != user_id
        and task.listener.user_id != user_id
        and (user_id not in user_data or not user_data[user_id].get("SUDO"))
    ):
        await send_message(message, "This task is not for you!")
        return
    if Config.QUEUE_FCFS:
        return await send_message(message, "Priority overrides are disabled while QUEUE_FCFS is enabled.")
    state = {"fu": "up", "fd": "dl"}.get(status, "")
    started = await prioritize_queued(task.listener, state)
    await send_message(message, "Task started." if started else "Priority enabled. Queue limits still apply.")
