"""Private Auto Cycle controls reached only from the existing status panel."""
import asyncio
from datetime import datetime, timezone
from html import escape
from time import time

from ... import LOGGER, task_dict, task_dict_lock
from ...core.config_manager import Config
from ...core.tg_client import TgClient
from ..ext_utils.db_handler import database
from ..ext_utils.status_utils import get_readable_file_size
from ..telegram_helper.button_build import ButtonMaker
from ..telegram_helper.message_utils import send_message, edit_message, delete_message
from . import controller as cycle
from .manifest_details import file_page

PREFIX = "<b>[ MONARCH // CLOUD ]</b>\n"
ACTIONS = {"open", "refresh", "pause", "resume", "delivered", "remaining",
           "recovery", "cancel", "confirm", "close"}


def can_control(job, uid):
    return bool(job and uid > 0 and uid in (Config.OWNER_ID, job.get("user_id")))


def parse_callback(data):
    parts = (data or "").split()
    if len(parts) not in (3, 4) or parts[0] != "acctl":
        return None
    _, action, gid = parts[:3]
    if action not in ACTIONS or len(gid) != 32 or any(c not in "0123456789abcdef" for c in gid):
        return None
    if len(parts) == 4:
        if action not in ("delivered", "remaining") or not parts[3].isascii() or not parts[3].isdigit() or len(parts[3]) > 6:
            return None
        return action, gid, int(parts[3])
    return action, gid, 0


def stamp(value):
    if not value:
        return "Not recorded"
    return datetime.fromtimestamp(value, timezone.utc).strftime("%d %b %H:%M UTC")


def safe(value, limit=200):
    return escape(str(value).replace("\n", " ").replace("\r", " ")[:limit])


def size(value):
    return get_readable_file_size(value or 0)


def heading(job):
    return PREFIX + "<b>AUTO CYCLE</b>\n" + safe(job.get("name", "Torrent"), 250) + "\n"


def menu(job, view="refresh", page=0, total=0):
    buttons = ButtonMaker()
    gid = job["_id"]
    def add(label, action, suffix=""):
        buttons.data_button(label, f"acctl {action} {gid}{suffix}")
    pending = job.get("status") in cycle.PENDING_STATES
    if view == "cancel":
        if pending:
            add("Confirm cancel", "confirm")
        add("Back", "refresh")
    elif view in ("delivered", "remaining"):
        if page:
            add("‹ Previous", view, f" {page - 1}")
        if (page + 1) * 10 < total:
            add("Next ›", view, f" {page + 1}")
        add("Back", "refresh")
        add("Close", "close")
    elif view == "recovery":
        add("Back", "refresh")
        add("Close", "close")
    else:
        if job.get("status") == "paused" or (job.get("status") in cycle.RUNNABLE_STATES and job.get("pause_requested")):
            add("Resume" if job.get("status") == "paused" else "Withdraw pause", "resume")
        elif job.get("status") in cycle.RUNNABLE_STATES:
            add("Pause after batch", "pause")
        if pending:
            add("Cancel", "cancel")
        add("Delivered files", "delivered")
        add("Remaining files", "remaining")
        add("Recovery", "recovery")
        add("Refresh", "refresh")
        add("Close", "close")
    return buttons.build_menu(2)


def overview(job):
    active = cycle.ACTIVE.get(job["_id"])
    state = job.get("status", "unknown")
    phase = active.status() if active and state == "running" else state.title()
    done, total = job.get("completed_bytes", 0), job.get("total_bytes", 0)
    progress = f"{min(100, done * 100 / total):.1f}%" if total else "—"
    batch = job.get("batch", [])
    batch_label = "None"
    if batch:
        batch_total = sum(f["size"] for f in batch)
        confirmed = set(job.get("done", []))
        batch_done = sum(f["size"] for f in batch if f["index"] in confirmed)
        if active and active.job.get("batch_number") == job.get("batch_number") and state == "running":
            batch_done, batch_total = active.batch_values()
        batch_label = f"#{job.get('batch_number', 1)} · {size(batch_done)} / {size(batch_total)}"
    elif job.get("batch_number"):
        batch_label = f"#{job['batch_number']} finished"
    msg = (heading(job) + f"├ <b>STATE</b> {safe(phase)}\n"
           f"├ <b>DATA</b> <code>{size(done)} / {size(total)} · {progress}</code>\n"
           f"├ <b>FILES</b> <code>{len(job.get('done', []))}/{job.get('total_files') or '?'}</code>\n")
    pipeline = active.pipeline_status_rows() if active else None
    if pipeline:
        # Share the /status stage snapshot rather than show one active batch.
        for label, value in pipeline:
            msg += f"├ <b>{safe(label)}</b> <code>{safe(value, 300)}</code>\n"
    else:
        msg += f"├ <b>BATCH</b> <code>{batch_label}</code>\n"
    msg += (f"├ <b>RETRIES</b> <code>{job.get('retry_count', 0)}</code>\n"
            f"└ <b>CHECKPOINT</b> <code>{stamp(job.get('checkpoint_at'))}</code>")
    if not pipeline and job.get("pipeline_next"):
        next_ = job["pipeline_next"]
        msg += f"\n\n<b>NEXT BATCH:</b> <code>#{next_['number']} · {safe(next_.get('stage', 'planned'))}</code>"
    if state in cycle.RUNNABLE_STATES and job.get("pause_requested"):
        msg += "\n\nPause requested. The current batch will finish safely."
    return msg


async def render(job, action, page=0):
    if action in ("delivered", "remaining"):
        rows, page, count, complete = await asyncio.wait_for(
            file_page(database, TgClient.ID, job, action == "delivered", page), cycle.DB_DEADLINE)
        msg = heading(job) + f"\n<b>{action.upper()} FILES</b>\n"
        if not complete:
            msg += "Only current-batch metadata is available. Full list will appear after metadata verification.\n"
        if not rows:
            msg += "No files to show.\n"
        for entry in rows:
            msg += f"├ {safe(entry['name'], 180)}\n│ <code>{size(entry['size'])}</code>\n"
        msg += f"└ <code>Page {page + 1}/{max(1, (count + 9) // 10)}</code>"
        return msg, menu(job, action, page, count)
    if action == "recovery":
        msg = (heading(job) + "\n<b>RECOVERY</b>\n"
               f"├ <b>STATE</b> {safe(job.get('status', 'unknown'))}\n"
               f"├ <b>STAGE</b> {safe(job.get('stage', 'unknown'))}\n"
               f"├ <b>CHECKPOINT</b> <code>{stamp(job.get('checkpoint_at'))}</code>\n"
               f"├ <b>LAST ERROR TYPE</b> {safe(job.get('error_type', 'Not recorded'))}\n"
               f"└ <b>RETRY</b> <code>{stamp(job.get('retry_at')) if job.get('status') == 'waiting' else '—'}</code>")
        if job.get("status") == "review":
            msg += "\n\nManual receipt review required. Follow the existing recovery notice; Resume cannot bypass it."
        return msg, menu(job, action)
    if action == "cancel":
        return (heading(job) + "\nCancel this task permanently? Already delivered files will not be removed.",
                menu(job, action))
    return overview(job), menu(job)


async def request_pause(jobs, job):
    base = {"_id": job["_id"], "user_id": job["user_id"],
            "status": {"$in": list(cycle.RUNNABLE_STATES)}}
    # An idle job has no transfer to interrupt. An owned job can only pause
    # itself at its durable batch boundary; never cancel its runner here.
    now = time()
    result = await jobs.update_one(
        {**base, "$or": [{"lease_until": {"$exists": False}}, {"lease_until": {"$lte": now}}]},
        {"$set": {"status": "paused", "pause_requested": False, "checkpoint_at": now}})
    if result.matched_count:
        cycle.WAKE.set()
        return "Paused."
    result = await jobs.update_one(base, {"$set": {"pause_requested": True}})
    if result.matched_count:
        active = cycle.ACTIVE.get(job["_id"])
        if active:
            active.job["pause_requested"] = True
        cycle.WAKE.set()
        return "Pause requested after current batch."
    return "Task state changed. Refresh to see the latest state."


async def request_resume(jobs, job):
    if Config.DISABLE_TORRENTS:
        return "Torrents are disabled."
    base = {"_id": job["_id"], "user_id": job["user_id"]}
    # Retry once if the worker commits a requested pause between the two CASes.
    for _ in range(2):
        result = await jobs.update_one({**base, "status": "paused"},
            {"$set": {"status": "queued", "pause_requested": False, "retry_at": 0, "retry_dump_at": 0}})
        if result.matched_count:
            cycle.ensure_worker()
            return "Resume queued."
        result = await jobs.update_one(
            {**base, "status": {"$in": list(cycle.RUNNABLE_STATES)}, "pause_requested": True},
            {"$set": {"pause_requested": False}})
        if result.matched_count:
            active = cycle.ACTIVE.get(job["_id"])
            if active:
                active.job["pause_requested"] = False
            cycle.ensure_worker()
            return "Pause request withdrawn."
    return "Task state changed. Refresh to see the latest state."


async def cancel_job(jobs, job):
    # Atomic authorization/state check, including against a stale Cancel panel.
    result = await jobs.update_one(
        {"_id": job["_id"], "user_id": job["user_id"], "status": {"$in": list(cycle.PENDING_STATES)}},
        {"$set": {"status": "cancelled", "pause_requested": False}})
    if not result.matched_count:
        return "Task is no longer cancellable."
    gid = job["_id"]
    async with task_dict_lock:
        active = cycle.ACTIVE.get(gid)
        if active:
            active.listener.is_cancelled = True
            if active.runner:
                active.runner.cancel()
        else:
            mid = -int(gid[:15], 16)
            status = task_dict.get(mid)
            if status is not None and status.gid() == gid:
                task_dict.pop(mid, None)
    cycle.ensure_worker()
    return "Cancelled. Delivered files are retained."


async def handle_callback(client, query):
    parsed = parse_callback(query.data)
    uid = getattr(query.from_user, "id", 0)
    if not parsed or not uid or not getattr(query, "message", None):
        return await query.answer("Invalid control.", show_alert=True)
    action, gid, page = parsed
    private = query.message.chat.id == uid
    if action != "open" and not private:
        return await query.answer("Open the private details first.", show_alert=True)
    answered = False
    try:
        jobs, _ = cycle.collections()
        async def fetch():
            return await asyncio.wait_for(jobs.find_one({"_id": gid}, {"torrent": 0}), cycle.DB_DEADLINE)
        job = await fetch()
        if not can_control(job, uid):
            return await query.answer("Task unavailable or not yours.", show_alert=True)
        if action == "close":
            await query.answer()
            return await delete_message(query.message)
        if action in ("pause", "resume", "confirm"):
            operation = {"pause": request_pause, "resume": request_resume, "confirm": cancel_job}[action]
            result = await asyncio.wait_for(operation(jobs, job), cycle.DB_DEADLINE)
            await query.answer(result, show_alert=True)
            answered = True
            job = await fetch()
            if not can_control(job, uid):
                return
            action = "refresh"
        text, buttons = await render(job, action, page)
        if action == "open":
            # Always preserve the original /status message. No task details in groups.
            sent = await asyncio.wait_for(send_message(uid, text, buttons, block=False), cycle.NOTICE_TIMEOUT)
            if not sent or isinstance(sent, str):
                return await query.answer("Start the bot in private chat, then try again.", show_alert=True)
            return await query.answer("Details sent privately.")
        if not answered:
            await query.answer()
            answered = True
        await asyncio.wait_for(edit_message(query.message, text, buttons, block=False), cycle.NOTICE_TIMEOUT)
    except Exception as exc:
        LOGGER.warning("Auto Cycle control %s failed (%s)", action, type(exc).__name__)
        if not answered:
            await query.answer("Control unavailable. Try again shortly.", show_alert=True)
