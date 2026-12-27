from asyncio import CancelledError, Event
from functools import wraps
from time import time

from ... import (
    LOGGER,
    bot_cache,
    task_dict,
    non_queued_dl,
    non_queued_up,
    queue_dict_lock,
    queued_dl,
    queued_up,
    user_data,
)
from ...core.config_manager import Config
from ..mirror_leech_utils.gdrive_utils.search import GoogleDriveSearch
from ..telegram_helper.filters import CustomFilters
from ..telegram_helper.tg_utils import check_botpm, forcesub, verify_token
from .bot_utils import get_telegraph_list, sync_to_async, safe_int
from .files_utils import get_base_name, check_storage_threshold
from .links_utils import is_gdrive_id, is_rclone_path
from .status_utils import get_readable_time, get_readable_file_size, get_specific_tasks


async def stop_duplicate_check(listener):
    if (
        isinstance(listener.up_dest, int)
        or listener.is_leech
        or listener.select
        or not listener.stop_duplicate
        or listener.same_dir
    ):
        return False, None

    min_size = (
        listener.user_dict.get("STOP_DUPLICATE_MIN_SIZE")
        or (
            "STOP_DUPLICATE_MIN_SIZE" not in listener.user_dict
            and Config.STOP_DUPLICATE_MIN_SIZE
        )
        or 0
    )
    if min_size and getattr(listener, "size", 0):
        min_size_bytes = min_size * 1024 * 1024
        if listener.size < min_size_bytes:
            LOGGER.info(
                f"Skipping stop duplicate check for '{listener.name}' because file size ({get_readable_file_size(listener.size)}) is less than minimum limit ({min_size}MB)"
            )
            return False, None

    name = listener.name

    if listener.compress:
        name = f"{name}.zip"
    elif listener.extract:
        try:
            name = get_base_name(name)
        except Exception:
            name = None

    if not name:
        return False, None

    # GDrive stop duplicate check
    if is_gdrive_id(listener.up_dest):
        if listener.up_dest.startswith("mtp:"):
            return False, None
        LOGGER.info(f"Checking File/Folder if already in Drive: {name}")
        telegraph_content, contents_no = await sync_to_async(
            GoogleDriveSearch(stop_dup=True, no_multi=listener.is_clone).drive_list,
            name,
            listener.up_dest,
            listener.user_id,
        )
        if telegraph_content:
            msg = f"File/Folder is already available in Drive.\nHere are {contents_no} list results:"
            button = await get_telegraph_list(telegraph_content)
            return msg, button

    # Rclone stop duplicate check using rc_search cached index
    elif is_rclone_path(listener.up_dest):
        LOGGER.info(f"Checking File/Folder if already in Rclone Dest: {name}")
        msg, button = await _rclone_stop_duplicate_check(name)
        if msg:
            return msg, button

    return False, None


async def _rclone_stop_duplicate_check(name):
    """Check if a file/folder with the same name exists on the rclone remote
    using the global cached index from rc_search. Returns inline results
    styled like /list output. Uses plain text since callers may escape HTML."""
    from ...modules.rc_search import (
        search_files,
        format_size,
        RCLONE_SERVE_URL,
        REMOTE_BASE_PATH,
        RCLONE_REMOTE,
    )
    from ...core.config_manager import BinConfig
    from .bot_utils import cmd_exec

    files = await sync_to_async(search_files)
    if not files:
        return False, None

    matched = [f for f in files if f["Name"].lower() == name.lower()]

    if not matched:
        return False, None

    msg = "File/Folder is already available in Rclone Destination.\n"
    msg += f"├ <b>Duplicates Found:</b> {len(matched)}"

    for i, f in enumerate(matched[:10], 1):
        is_dir = f.get("IsDir", False)
        path = f["Path"]
        if is_dir:
            size = "Folder"
        else:
            size = format_size(f.get("Size", 0))

        msg += f"\n├ <b>{i}.</b> {f['Name']}\n"
        msg += f"├ <b>Size:</b> {size}"

        links = []
        if RCLONE_SERVE_URL:
            remote = ""
            if RCLONE_REMOTE and ":" in RCLONE_REMOTE:
                remote = RCLONE_REMOTE.split(":", 1)[0]

            url_path = path
            if REMOTE_BASE_PATH:
                if url_path.startswith(f"{REMOTE_BASE_PATH}/"):
                    url_path = url_path[len(REMOTE_BASE_PATH) + 1 :]
                rpath = f"{REMOTE_BASE_PATH}/{url_path}"
            else:
                rpath = url_path

            from requests import utils as rutils

            url_path_quoted = rutils.quote(f"{rpath}")

            from ...core.config_manager import Config

            if getattr(Config, "RCLONE_USE_REMOTE_PREFIX", False):
                public_link = f"{RCLONE_SERVE_URL}/{remote}/{url_path_quoted}"
            else:
                public_link = f"{RCLONE_SERVE_URL}/{url_path_quoted}"

            if is_dir:
                public_link += "/"
            links.append(f'<a href="{public_link}">Rclone Link</a>')

        # Get native cloud link via rclone link (best effort)
        if RCLONE_REMOTE:
            try:
                full_path = f"{RCLONE_REMOTE}{path}"
                cmd = [
                    BinConfig.RCLONE_NAME,
                    "link",
                    "--config",
                    "rclone.conf",
                    full_path,
                ]
                res, _, code = await cmd_exec(cmd)
                if code == 0 and res.strip():
                    links.append(f'<a href="{res.strip()}">Cloud Link</a>')
            except Exception:
                pass

        if links:
            msg += f"\n├ <b>Links:</b> {' | '.join(links)}"

    if len(matched) > 10:
        msg += f"\n├ ... and {len(matched) - 10} more."

    return msg, None


# Insertion order, independent of Telegram chat IDs. Never retain listeners or files.
# A ticket survives download and conversion until the upload slot is granted.
_order = {}

# Only the opt-in pipeline (or its in-flight recovery) changes the original
# scheduler. A prefetched upload can queue while the previous batch uploads.
PIPELINE_ACTIVE = set()
PIPELINE_PREDECESSORS = {}


async def register_pipeline_upload(mid, predecessor):
    """Record the ready-time ticket even if its predecessor is still uploading."""
    async with queue_dict_lock:
        PIPELINE_PREDECESSORS[mid] = predecessor
        non_queued_dl.discard(mid)
        queued_dl.pop(mid, None)
        if mid not in non_queued_up:
            queued_up.setdefault(mid, Event())
        _drain_queues()


async def release_pipeline_tickets(*mids):
    async with queue_dict_lock:
        for mid in mids:
            queued_dl.pop(mid, None)
            queued_up.pop(mid, None)
            non_queued_dl.discard(mid)
            non_queued_up.discard(mid)
            PIPELINE_PREDECESSORS.pop(mid, None)
            _order.pop(mid, None)
        _drain_queues()



def ordered_task(handler):
    @wraps(handler)
    async def admit(listener):
        if not Config.QUEUE_FCFS:
            return await handler(listener)
        # Batch parents and Auto Cycle commands launch their own transfer units.
        flags = listener.message.text.split("\n", 1)[0].split()[1:]
        if any(flag in flags for flag in ("-i", "-b", "-ac")):
            return await handler(listener)
        mid = listener.mid
        async with queue_dict_lock:
            _order.setdefault(mid, "preparing")
        try:
            return await handler(listener)
        except (CancelledError, Exception):
            # No coroutine will consume a queued reservation after its
            # launcher exits exceptionally.
            async with queue_dict_lock:
                if mid in queued_dl or mid in queued_up or mid not in task_dict:
                    queued_dl.pop(mid, None)
                    queued_up.pop(mid, None)
                    non_queued_dl.discard(mid)
                    non_queued_up.discard(mid)
                    _order.pop(mid, None)
                    _drain_queues()
            raise
        finally:
            # Validation failures never reach an engine. Background engines
            # retain their registered task after the command handler returns.
            async with queue_dict_lock:
                if _order.get(mid) == "preparing" or (
                    mid in _order and mid not in task_dict and mid not in queued_up
                    and mid not in queued_dl and not getattr(listener, "batch_staged", False)
                ):
                    _order.pop(mid, None)
                    non_queued_dl.discard(mid)
                    _drain_queues()
    return admit


def queue_position(mid):
    if getattr(Config, "AUTO_CYCLE_PIPELINE", False) or globals().get("PIPELINE_ACTIVE"):
        waiting = queued_up if mid in queued_up else queued_dl
        return next((i for i, key in enumerate(waiting, 1) if key == mid), None)
    if not Config.QUEUE_FCFS:
        return None
    if mid in queued_up:
        return next((i for i, key in enumerate(_order, 1) if key == mid), None)
    if mid in queued_dl:
        waiting = (key for key, phase in _order.items()
                   if phase == "preparing" or key in queued_dl)
        return next((i for i, key in enumerate(waiting, 1) if key == mid), None)
    return None


def _drain_fcfs(total):
    # On live enable, keep existing waiters in their current per-stage order.
    for mid in queued_up:
        _order.setdefault(mid, "up")
    for mid in queued_dl:
        _order.setdefault(mid, "dl")
    dl, up = safe_int(Config.QUEUE_DOWNLOAD), safe_int(Config.QUEUE_UPLOAD)

    def room(active, cap):
        if total > 0:
            return len(non_queued_dl) + len(non_queued_up) < total
        return cap <= 0 or len(active) < cap

    while queued_up and room(non_queued_up, up):
        mid = next(iter(_order))
        if mid not in queued_up:
            break
        _order.pop(mid)
        non_queued_up.add(mid)
        queued_up.pop(mid).set()

    # Limit the backlog on disk. Always admit the earliest unfinished
    # download even if later files already occupy the waiting queue.
    backlog = total if total > 0 else max(1, dl or 2)
    for mid, phase in _order.items():
        if not queued_dl or not room(non_queued_dl, dl) or phase == "preparing":
            break
        if mid not in queued_dl:
            continue
        if len(queued_up) >= backlog and mid != next(iter(_order)):
            break
        non_queued_dl.add(mid)
        queued_dl.pop(mid).set()


def _prioritize(waiting, mid):
    # Keep existing Event objects so every waiting coroutine retains its signal.
    event = waiting.pop(mid)
    others = waiting.copy()
    waiting.clear()
    waiting[mid] = event
    waiting.update(others)


def _drain_queues():
    """Called with queue_dict_lock held. Reserve each slot before waking its waiter."""
    total = safe_int(Config.QUEUE_ALL)
    if getattr(Config, "AUTO_CYCLE_PIPELINE", False) or PIPELINE_ACTIVE:
        # Upload order is time of admission to queued_up, not command time.
        # An ineligible same-job successor must not reserve a spare UL slot.
        _order.clear()
        for waiting, active, cap in (
            (queued_up, non_queued_up, safe_int(Config.QUEUE_UPLOAD)),
            (queued_dl, non_queued_dl, safe_int(Config.QUEUE_DOWNLOAD)),
        ):
            for mid in list(waiting):
                if total > 0 and len(non_queued_dl) + len(non_queued_up) >= total:
                    return
                if cap > 0 and len(active) >= cap:
                    break
                if waiting is queued_up and PIPELINE_PREDECESSORS.get(mid) in non_queued_up:
                    continue
                active.add(mid)
                waiting.pop(mid).set()
        return
    if Config.QUEUE_FCFS:
        return _drain_fcfs(total)
    _order.clear()
    for waiting, active, limit in (
        (queued_up, non_queued_up, Config.QUEUE_UPLOAD),
        (queued_dl, non_queued_dl, Config.QUEUE_DOWNLOAD),
    ):
        limit = safe_int(limit)
        while waiting:
            if total > 0:
                if len(non_queued_dl) + len(non_queued_up) >= total:
                    return
            elif limit > 0 and len(active) >= limit:
                break
            mid = next(iter(waiting))
            active.add(mid)
            waiting.pop(mid).set()


async def check_running_tasks(listener, state="dl"):
    upload = state == "up"
    waiting, active = (queued_up, non_queued_up) if upload else (queued_dl, non_queued_dl)
    mid = listener.mid
    async with queue_dict_lock:
        if upload:
            non_queued_dl.discard(mid)
        if mid not in active:
            if mid not in waiting:
                waiting[mid] = Event()
            if Config.QUEUE_FCFS:
                _order[mid] = state
            elif listener.force_run or (listener.force_upload if upload else listener.force_download):
                _prioritize(waiting, mid)
        _drain_queues()
        return mid in waiting, waiting.get(mid)


async def prioritize_queued(listener, state):
    async with queue_dict_lock:
        if Config.QUEUE_FCFS:
            return False
        if state != "dl":
            listener.force_upload = True
        if state != "up":
            listener.force_download = True
        for kind, waiting in (("up", queued_up), ("dl", queued_dl)):
            if (not state or state == kind) and listener.mid in waiting:
                _prioritize(waiting, listener.mid)
                _drain_queues()
                return listener.mid not in waiting
        return False


async def release_download_reservation(mid):
    """Release a failed engine admission before any Telegram/network cleanup."""
    async with queue_dict_lock:
        event = queued_dl.pop(mid, None)
        if event is not None:
            event.set()
        non_queued_dl.discard(mid)
        _order.pop(mid, None)
        _drain_queues()


async def start_from_queued(finished=None):
    async with queue_dict_lock:
        if finished is not None:
            _order.pop(finished, None)
        _drain_queues()


async def limit_checker(listener, yt_playlist=0):
    LOGGER.info("Checking Size Limit...")
    if await CustomFilters.sudo("", listener.message):
        LOGGER.info("SUDO User. Skipping Size Limit...")
        return

    size = listener.size

    async def recurr_limits(limits):
        nonlocal yt_playlist, size
        limit_exceeded = ""
        for condition, attr, name in limits:
            if condition and (limit := getattr(Config, attr, 0)):
                if attr == "PLAYLIST_LIMIT":
                    if yt_playlist >= limit:
                        limit_exceeded = f"├ <b>{name} Limit Count</b>  {limit}"
                else:
                    byte_limit = limit * 1024**3
                    if size >= byte_limit:
                        limit_exceeded = f"├ <b>{name} Limit</b>  {get_readable_file_size(byte_limit)}"

                LOGGER.info(
                    f"{name} Limit Breached: {listener.name} & Size: {get_readable_file_size(size)}"
                )
                break
        return limit_exceeded

    limits = [
        (listener.is_torrent or listener.is_qbit, "TORRENT_LIMIT", "Torrent"),
        (listener.is_mega, "MEGA_LIMIT", "Mega"),
        (listener.is_gdrive, "GD_DL_LIMIT", "GDriveDL"),
        (listener.is_clone, "CLONE_LIMIT", "Clone"),
        (listener.is_jd, "JD_LIMIT", "JDownloader"),
        (listener.is_nzb, "NZB_LIMIT", "SABnzbd"),
        (listener.is_seedr, "SEEDR_LIMIT", "Seedr"),
        (listener.is_rclone, "RC_DL_LIMIT", "RCloneDL"),
        (listener.is_ytdlp, "YTDLP_LIMIT", "YT-DLP"),
        (bool(yt_playlist), "PLAYLIST_LIMIT", "Playlist"),
        (True, "DIRECT_LIMIT", "Direct"),
    ]
    limit_exceeded = await recurr_limits(limits)

    if not limit_exceeded:
        extra_limits = [
            (listener.is_leech, "LEECH_LIMIT", "Leech"),
            (listener.compress, "ARCHIVE_LIMIT", "Archive"),
            (listener.extract, "EXTRACT_LIMIT", "Extract"),
        ]
        limit_exceeded = await recurr_limits(extra_limits)

        if Config.STORAGE_LIMIT and not listener.is_clone:
            limit = Config.STORAGE_LIMIT * 1024**3
            if not await check_storage_threshold(
                size, limit, any([listener.compress, listener.extract])
            ):
                limit_exceeded = f"├ <b>Threshold Storage Limit</b>  {get_readable_file_size(limit)}"

    if limit_exceeded:
        return limit_exceeded + f"\n└ <b>Task By</b>  {listener.tag}"


"""
class UsageChecks: # TODO: Dynamic Check for All Task

class DailyUsageChecks:
"""


async def user_interval_check(user_id):
    bot_cache.setdefault("time_interval", {})
    if (time_interval := bot_cache["time_interval"].get(user_id, False)) and (
        time() - time_interval
    ) < (UTI := Config.USER_TIME_INTERVAL):
        return UTI - (time() - time_interval)
    bot_cache["time_interval"][user_id] = time()
    return None


async def pre_task_check(message, *, batch_child=False):
    LOGGER.info("Running Pre Task Checks ...")
    msg = []
    button = None
    if await CustomFilters.sudo("", message):
        return msg, button
    user_id = (message.from_user or message.sender_chat).id
    if Config.RSS_CHAT and user_id == int(Config.RSS_CHAT):
        return msg, button
    user_dict = user_data.get(user_id, {})
    if message.chat.type != message.chat.type.BOT:
        if ids := Config.FORCE_SUB_IDS:
            _msg, button = await forcesub(message, ids, button)
            if _msg:
                msg.append(_msg)
        if (
            Config.BOT_PM
            or user_dict.get("BOT_PM")
            or Config.PRIVATE_OUTPUT
            or user_dict.get("PRIVATE_OUTPUT")
        ):
            _msg, button = await check_botpm(message, button)
            if _msg:
                msg.append(_msg)
    if not batch_child and (uti := Config.USER_TIME_INTERVAL) and (
        ut := await user_interval_check(user_id)
    ):
        msg.append(
            f"├ <b>Waiting Time</b>  {get_readable_time(ut)}\n├ <i>User's Time Interval Restrictions</i> → {get_readable_time(uti)}"
        )
    bmax_tasks = safe_int(user_dict.get("bmax_tasks", Config.BOT_MAX_TASKS))
    if bmax_tasks > 0 and len(await get_specific_tasks("All", False)) >= bmax_tasks:
        msg.append(
            f"├ Max Concurrent Bot's Tasks Limit exceeded.\n├ Bot Tasks Limit : {bmax_tasks} task"
        )

    maxtask = safe_int(user_dict.get("maxtask", Config.USER_MAX_TASKS))
    if maxtask > 0 and len(await get_specific_tasks("All", user_id)) >= maxtask:
        msg.append(
            f"├ Max Concurrent User's Task(s) Limit exceeded! \n├ User Task Limit : {maxtask} tasks"
        )

    token_msg, button = await verify_token(user_id, button)
    if token_msg is not None:
        msg.append(token_msg)

    if msg:
        # An admission error can leave a temporary notice up for 90 seconds.
        # It should never occupy a place during the auto-delete delay.
        if Config.QUEUE_FCFS:
            mid = getattr(message, "task_id", message.id)
            async with queue_dict_lock:
                if _order.get(mid) == "preparing":
                    _order.pop(mid)
                    _drain_queues()
        username = message.from_user.mention
        final_msg = f"<b>[ MONARCH // CLOUD ]</b>\n<b>Task Checks :</b>\n├ <b>Name</b>  {username}\n"
        for i, m_part in enumerate(msg, 1):
            final_msg += f"{m_part}\n"
        if button is not None:
            button = button.build_menu(2)
        return final_msg, button

    return None, None


async def check_blacklisted_keywords(listener, name_or_link=None):
    from .file_filters import task_keyword_match
    from html import escape

    if not name_or_link:
        name_or_link = getattr(listener, "name", None) or getattr(listener, "link", None)
    if not name_or_link:
        return False, None
    matched = task_keyword_match(name_or_link, getattr(listener, "blacklisted_keywords", ()))
    return bool(matched), escape(matched) if matched else None

