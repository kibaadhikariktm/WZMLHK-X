from asyncio import gather, iscoroutinefunction, wait_for
from html import escape, unescape
from pyrogram.enums import ButtonStyle
from re import findall, sub
from time import time

from .resource_stats import resource_snapshot

from ... import (
    DOWNLOAD_DIR,
    LOGGER,
    bot_cache,
    bot_start_time,
    non_queued_dl,
    non_queued_up,
    queued_dl,
    queued_up,
    status_dict,
    task_dict,
    task_dict_lock,
)
from ...core.config_manager import Config
from ..telegram_helper.button_build import ButtonMaker
from ..telegram_helper.panel_theme import render_panel, normalize_theme

SIZE_UNITS = ["B", "KB", "MB", "GB", "TB", "PB"]


class MirrorStatus:
    STATUS_UPLOAD = "Upload"
    STATUS_DOWNLOAD = "Download"
    STATUS_CLONE = "Clone"
    STATUS_QUEUEDL = "QueueDl"
    STATUS_QUEUEUP = "QueueUp"
    STATUS_PAUSED = "Pause"
    STATUS_SELECTION = "Waiting for Selection"
    STATUS_ARCHIVE = "Archive"
    STATUS_EXTRACT = "Extract"
    STATUS_SPLIT = "Split"
    STATUS_CHECK = "CheckUp"
    STATUS_SEED = "Seed"
    STATUS_SAMVID = "SamVid"
    STATUS_CONVERT = "Convert"
    STATUS_FFMPEG = "FFmpeg"
    STATUS_YT = "YouTube"
    STATUS_METADATA = "Metadata"


class EngineStatus:
    def __init__(self):
        ver = bot_cache.get("eng_versions", {})
        self.STATUS_ARIA2 = f"Aria2 v{ver.get('aria2', 'N/A')}"
        self.STATUS_AIOHTTP = f"AioHttp v{ver.get('aiohttp', 'N/A')}"
        self.STATUS_GDAPI = f"Google-API v{ver.get('gapi', 'N/A')}"
        self.STATUS_QBIT = f"qBit v{ver.get('qBittorrent', 'N/A')}"
        self.STATUS_TGRAM = f"Pyro v{ver.get('pyrotgfork', 'N/A')}"
        self.STATUS_MEGA = f"MegaCMD v{ver.get('mega', 'N/A')}"
        self.STATUS_YTDLP = f"yt-dlp v{ver.get('yt-dlp', 'N/A')}"
        self.STATUS_FFMPEG = f"ffmpeg v{ver.get('ffmpeg', 'N/A')}"
        self.STATUS_7Z = f"7z v{ver.get('7z', 'N/A')}"
        self.STATUS_RCLONE = f"RClone v{ver.get('rclone', 'N/A')}"
        self.STATUS_SABNZBD = f"SABnzbd+ v{ver.get('SABnzbd+', 'N/A')}"
        self.STATUS_QUEUE = "QSystem v2"
        self.STATUS_JD = "JDownloader v2"
        self.STATUS_SEEDR = "Seedr"
        self.STATUS_YT = "Youtube-Api"
        self.STATUS_METADATA = "Metadata"
        self.STATUS_UPHOSTER = "Uphoster"


STATUSES = {
    "ALL": "All",
    "DL": MirrorStatus.STATUS_DOWNLOAD,
    "UP": MirrorStatus.STATUS_UPLOAD,
    "QD": MirrorStatus.STATUS_QUEUEDL,
    "QU": MirrorStatus.STATUS_QUEUEUP,
    "AR": MirrorStatus.STATUS_ARCHIVE,
    "EX": MirrorStatus.STATUS_EXTRACT,
    "SD": MirrorStatus.STATUS_SEED,
    "CL": MirrorStatus.STATUS_CLONE,
    "CM": MirrorStatus.STATUS_CONVERT,
    "SP": MirrorStatus.STATUS_SPLIT,
    "SV": MirrorStatus.STATUS_SAMVID,
    "FF": MirrorStatus.STATUS_FFMPEG,
    "PA": MirrorStatus.STATUS_PAUSED,
    "SL": MirrorStatus.STATUS_SELECTION,
    "CK": MirrorStatus.STATUS_CHECK,
}


async def get_task_by_gid(gid: str):
    async with task_dict_lock:
        snapshot = list(task_dict.items())
    for mid, tk in snapshot:
        try:
            if hasattr(tk, "seeding"):
                await wait_for(tk.update(), 5)
            if task_dict.get(mid) is tk and tk.gid().startswith(gid):
                return tk
        except Exception:
            LOGGER.warning("Task lookup failed for %s", mid)
    return None


async def get_specific_tasks(status, user_id):
    if status == "All":
        if user_id:
            return [tk for tk in task_dict.values() if tk.listener.user_id == user_id]
        else:
            return list(task_dict.values())
    tasks_to_check = (
        [tk for tk in task_dict.values() if tk.listener.user_id == user_id]
        if user_id
        else list(task_dict.values())
    )
    coro_tasks = []
    coro_tasks.extend(tk for tk in tasks_to_check if iscoroutinefunction(tk.status))
    coro_statuses = await gather(*[tk.status() for tk in coro_tasks])
    result = []
    coro_index = 0
    for tk in tasks_to_check:
        if tk in coro_tasks:
            st = coro_statuses[coro_index]
            coro_index += 1
        else:
            st = tk.status()
        view = getattr(tk, "prefetch_status", None)
        if (st == status) or (view is not None and view.status() == status) or (
            status == MirrorStatus.STATUS_DOWNLOAD and st not in STATUSES.values()
        ):
            result.append(tk)
    return result


async def get_all_tasks(req_status: str, user_id):
    return await get_specific_tasks(req_status, user_id)


def get_raw_file_size(size):
    num, unit = size.split()
    return int(float(num) * (1024 ** SIZE_UNITS.index(unit)))


def get_readable_file_size(size_in_bytes):
    if not size_in_bytes:
        return "0B"

    index = 0
    while size_in_bytes >= 1024 and index < len(SIZE_UNITS) - 1:
        size_in_bytes /= 1024
        index += 1

    return f"{size_in_bytes:.2f}{SIZE_UNITS[index]}"


def get_readable_time(seconds: int):
    periods = [("d", 86400), ("h", 3600), ("m", 60), ("s", 1)]
    result = ""
    for period_name, period_seconds in periods:
        if seconds >= period_seconds:
            period_value, seconds = divmod(seconds, period_seconds)
            result += f"{int(period_value)}{period_name}"
    return result or "0s"


def get_raw_time(time_str: str) -> int:
    time_units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(
        int(value) * time_units[unit]
        for value, unit in findall(r"(\d+)([dhms])", time_str)
    )


def status_time_seconds(value):
    """Parse an engine's displayed duration, preserving unknown ETAs."""
    value = str(value).strip()
    units = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}
    parts = findall(r"(\d+)([wdhms])", value)
    if not parts or "".join(n + u for n, u in parts) != value or len(value) > 40:
        return None
    return sum(int(n) * units[u] for n, u in parts)


def status_duration(seconds):
    """Compact task time for /status only; leave other bot messages unchanged."""
    seconds = max(0, int(seconds))
    if 60 <= seconds < 3600:
        minutes, remainder = divmod(seconds, 60)
        return f"{minutes}m{remainder}s"
    # Long durations omit seconds without rounding the underlying time upward.
    if seconds >= 3600:
        seconds -= seconds % 60
    return get_readable_time(seconds)


def status_timing_line(eta, elapsed):
    elapsed = max(0, int(elapsed))
    remaining = status_time_seconds(eta)
    eta_text = status_duration(remaining) if remaining is not None else "—"
    total_text = status_duration(elapsed + remaining) if remaining is not None else "—"
    return (
        f"\n├ <b>ETA</b> <code>{eta_text}</code> · "
        f"<b>RUN</b> <code>{status_duration(elapsed)}</code> · "
        f"<b>Σ</b> <code>{total_text}</code>"
    )


def time_to_seconds(time_duration):
    try:
        parts = time_duration.split(":")
        if len(parts) == 3:
            hours, minutes, seconds = map(float, parts)
        elif len(parts) == 2:
            hours = 0
            minutes, seconds = map(float, parts)
        elif len(parts) == 1:
            hours = 0
            minutes = 0
            seconds = float(parts[0])
        else:
            return 0
        return hours * 3600 + minutes * 60 + seconds
    except Exception:
        return 0


def speed_string_to_bytes(size_text: str):
    size = 0
    size_text = size_text.lower()
    if "k" in size_text:
        size += float(size_text.split("k")[0]) * 1024
    elif "m" in size_text:
        size += float(size_text.split("m")[0]) * 1048576
    elif "g" in size_text:
        size += float(size_text.split("g")[0]) * 1073741824
    elif "t" in size_text:
        size += float(size_text.split("t")[0]) * 1099511627776
    elif "b" in size_text:
        size += float(size_text.split("b")[0])
    return size


def get_progress_bar_string(pct, tile=None):
    if tile:
        try:
            filled = max(0, min(10, int(float(str(pct).strip("%")) / 10)))
        except (ValueError, OverflowError):
            filled = 0
        return tile * filled + ("▱" if tile == "▰" else "⬛") * (10 - filled)
    pct = float(str(pct).strip("%"))
    p = min(max(pct, 0), 100)
    cFull = min(12, int(p * 12 / 100))
    p_str = "⬢" * cFull
    p_str += "⬡" * (12 - cFull)
    return f"[{p_str}]"


def status_units(text):
    """Count displayed UTF-16 units after the generated HTML is parsed."""
    return len(unescape(sub(r"<[^>]*>", "", text)).encode("utf-16-le")) // 2


def short_status_text(value, limit):
    # Slice before encoding to avoid allocating a huge buffer from an unusual title.
    value = str(value)
    head = value[:limit]
    units = head.encode("utf-16-le")
    if len(value) <= limit and len(units) <= limit * 2:
        return head
    return units[:(limit - 1) * 2].decode("utf-16-le", errors="ignore") + "…"


def compact_status_task(task, index, tstatus):
    from ..telegram_helper.bot_commands import BotCommands

    try:
        name = task.name()
    except Exception:
        name = getattr(task.listener, "name", "Task")
    title = escape(short_status_text(name, 320))
    status = escape(short_status_text(tstatus, 64))
    try:
        gid = escape(str(task.gid())[:8])
        stop = f"└ <b>STOP</b>  /{BotCommands.CancelTaskCommand[1]}_{gid}"
    except Exception:
        stop = "└ Task details temporarily unavailable"
    return (
        f"<code>{index:02d}</code> ┃ <b>{title}</b>\n"
        f"├ <b>STATUS</b>  {status}\n"
        f"{stop}\n\n"
    )


def status_header(user_id=None):
    """Queue-slot counters; no additional engine requests on refresh."""
    def count(mids):
        if user_id is None:
            return len(mids)
        own = {mid for mid, task in task_dict.items() if task.listener.user_id == user_id}
        for mid in list(own):
            aliases = getattr(task_dict[mid], "pipeline_queue_ids", ())
            if isinstance(aliases, (tuple, list)):
                own.update(aliases)
        return sum(1 for mid in mids if mid in own)

    dl, ul = count(non_queued_dl), count(non_queued_up)
    waiting = count(queued_dl) + count(queued_up)
    return (f"<b>[ MONARCH // CLOUD ]</b>\n"
            f"<code>DL {dl:02d} · UL {ul:02d} · Q {waiting:02d}</code>\n\n")


def status_monitor():
    return "━━━━━━━━━━━━━━━━━━\n⚙ <b>SYSTEM MONITOR</b>"


def status_queue_line(mid, status):
    if status == MirrorStatus.STATUS_QUEUEDL:
        label, waiting = "QUEUED DL", queued_dl
    elif status == MirrorStatus.STATUS_QUEUEUP:
        label, waiting = "QUEUED UL", queued_up
    else:
        return ""

    position = None
    if mid in waiting:
        if getattr(Config, "QUEUE_FCFS", False):
            from .task_manager import queue_position
            position = queue_position(mid)
        else:
            # Normal dispatch uses the insertion order of each waiting map.
            position = next((i for i, key in enumerate(waiting, 1) if key == mid), None)
    suffix = f" │ Position {position}" if position is not None else ""
    return f"\n├ <b>{label}</b>{suffix}"


async def render_status_task(task, index, status, compact=False):
    msg = ""
    if status != "All" and getattr(task, "prefetch_status", None) is None:
        tstatus = status
    elif iscoroutinefunction(task.status):
        tstatus = await task.status()
    else:
        tstatus = task.status()
    if compact:
        return compact_status_task(task, index, tstatus)
    msg = f"<code>{index:02d}</code> ┃ <b>{escape(short_status_text(task.name(), 512))}</b>"
    if task.listener.subname:
        msg += f"\n├ <b>Sub Name</b>  <code>{escape(short_status_text(task.listener.subname, 256))}</code>"
    elapsed = time() - task.listener.message.date.timestamp()

    is_cycle = callable(getattr(task, "cycle_files", None))
    pipeline_snapshot = getattr(task, "pipeline_status_snapshot", None) if is_cycle else None
    pipeline = pipeline_snapshot() if callable(pipeline_snapshot) else None

    queue_mid = task.listener.mid
    if callable(getattr(task, "status_queue_mid", None)):
        queue_mid = task.status_queue_mid()
    queue_line = status_queue_line(queue_mid, tstatus)
    if pipeline is None and not queue_line and getattr(Config, "QUEUE_FCFS", False):
        from .task_manager import queue_position
        position = queue_position(queue_mid)
        if position:
            msg += f"\n├ <b>FCFS position</b>  #{position}"
    batch = getattr(task.listener, "batch", None)
    if batch is not None:
        msg += f"\n├ <b>{batch.doc['kind'].title()}</b>  {len(batch.doc['results'])}/{len(batch.items)} processed"
    if is_cycle:
        progress = task.progress()
        msg += f"\n├ <code>{get_progress_bar_string(progress, '▰')}</code> <b>{escape(str(progress))}</b>"
        data = f"{escape(str(task.processed_bytes()))} / {escape(str(task.size()))}"
        files = escape(str(task.cycle_files()))
        if pipeline is not None:
            msg += f"\n├ <b>DELIVERED</b> <code>{data}</code>"
            msg += (f"\n├ <b>FILES</b> <code>{files}</code> · <b>BATCHES</b> "
                    f"<code>{pipeline['completed_batches']} done</code>")
            previous_live = False
            for label, value in pipeline["rows"]:
                live = isinstance(value, dict)
                if live or previous_live:
                    msg += "\n│"
                if live:
                    final = " · Final" if value["final"] else ""
                    pct = escape(str(value["progress"]))
                    bar = get_progress_bar_string(value["progress"], "▰")
                    msg += (f"\n├ <b>{escape(label)}</b> · <code>Batch #{value['batch']}{final}</code>"
                            f"\n│ <code>{bar}</code> <code>{pct}</code>"
                            f"\n│ <code>{escape(str(value['data']))}</code>"
                            f"\n│ <code>{escape(str(value['speed']))}</code> · <b>ETA</b> "
                            f"<code>{escape(str(value['eta']))}</code>")
                else:
                    msg += f"\n├ <b>{escape(label)}</b>  <code>{escape(str(value))}</code>"
                previous_live = live
            if previous_live:
                msg += "\n│"
            # Each live stage has its own ETA, never an estimated job ETA.
            msg += f"\n├ <b>RUN</b> <code>{status_duration(elapsed)}</code>"
        else:
            msg += f"\n├ <b>DATA</b>  <code>{data}</code>"
            msg += f"\n├ <b>FILES</b>  <code>{files}</code>"
            msg += f"\n├ <b>BATCH</b>  <code>{escape(str(task.batch_text()))}</code>"
            active = tstatus in (MirrorStatus.STATUS_DOWNLOAD, MirrorStatus.STATUS_UPLOAD)
            msg += queue_line or f"\n├ <b>{escape(str(tstatus).upper())}</b> │ <code>{escape(str(task.speed() if active else '—'))}</code>"
            msg += status_timing_line(task.eta(), elapsed)
    elif tstatus == MirrorStatus.STATUS_SELECTION:
        selection = getattr(task.listener, "selection_session", None)
        msg += f"\n├ <b>Status</b>  <b>{tstatus}</b>"
        if selection and selection.wanted is not None:
            msg += f"\n├ <b>Selected files</b>  {len(selection.wanted)} · {get_readable_file_size(selection.saved_size)} (saved)"
        msg += f"\n├ <b>RUN</b>  <code>{status_duration(elapsed)}</code>"
    elif (
        tstatus not in [MirrorStatus.STATUS_SEED, MirrorStatus.STATUS_QUEUEUP]
        and task.listener.progress
        and (tstatus != MirrorStatus.STATUS_QUEUEDL or str(task.progress()).strip("%") not in ("0", "0.0", "0.00"))
    ):
        progress = task.progress()
        msg += f"\n├ <code>{get_progress_bar_string(progress, '▰')}</code> <b>{escape(str(progress))}</b>"
        if task.listener.subname:
            subsize = f" / {get_readable_file_size(task.listener.subsize)}"
            ac = len(task.listener.files_to_proceed)
            count = f"( {task.listener.proceed_count} / {ac or '?'} )"
        else:
            subsize = ""
            count = ""
        msg += f"\n├ <b>DATA</b>  <code>{escape(str(task.processed_bytes()))}{subsize} / {escape(str(task.size()))}</code>"
        if count:
            msg += f"\n├ <b>FILES</b>  <b>{count}</b>"
        msg += queue_line or f"\n├ <b>{escape(str(tstatus).upper())}</b> │ <code>{escape(str(task.speed()))}</code>"
        if queue_line:
            msg += f"\n├ <b>RUN</b>  <code>{status_duration(elapsed)}</code>"
        else:
            msg += status_timing_line(task.eta(), elapsed)
        if tstatus == MirrorStatus.STATUS_DOWNLOAD and (
            task.listener.is_torrent or task.listener.is_qbit
        ):
            try:
                msg += f"\n├ <b>SEEDS</b>  {escape(str(task.seeders_num()))} │ <b>LEECHERS</b>  {escape(str(task.leechers_num()))}"
            except Exception:
                pass
        # TODO: Add Connected Peers
    elif tstatus == MirrorStatus.STATUS_SEED:
        msg += f"\n├ <b>SIZE</b>  <code>{escape(str(task.size()))}</code> │ <b>Uploaded</b>   <code>{escape(str(task.uploaded_bytes()))}</code>"
        msg += f"\n├ <b>{escape(str(tstatus).upper())}</b> │ <code>{escape(str(task.seed_speed()))}</code>"
        msg += f"\n├ <b>Ratio</b>  <code>{escape(str(task.ratio()))}</code>"
        seed_seconds = status_time_seconds(task.seeding_time())
        seed_time = status_duration(seed_seconds) if seed_seconds is not None else "—"
        msg += f"\n├ <b>Time</b>  <code>{seed_time}</code> │ <b>RUN</b>  <code>{status_duration(elapsed)}</code>"
    else:
        if queue_line:
            msg += queue_line
        msg += f"\n├ <b>SIZE</b>  <code>{escape(str(task.size()))}</code>"
        if not queue_line:
            msg += f"\n├ <b>Status</b>  <b>{escape(str(tstatus))}</b>"
        msg += f"\n├ <b>RUN</b>  <code>{status_duration(elapsed)}</code>"
    msg += f"\n├ <b>MODE</b>  {escape(str(task.listener.mode[0]))} → {escape(str(task.listener.mode[1]))}"
    if is_cycle:
        msg += " · #Pipeline" if pipeline is not None else " · #AutoCycle"
    msg += f"\n├ <b>Task By {task.listener.message.from_user.mention(style='html')}</b> · #ID{task.listener.message.from_user.id}"
    if task.listener.is_super_chat:
        msg += f" [<a href='{task.listener.message.link}'>Link</a>]"
    from ..telegram_helper.bot_commands import BotCommands

    msg += f"\n└ <b>STOP</b>  /{BotCommands.CancelTaskCommand[1]}_{escape(str(task.gid())[:8])}\n\n"

    return msg


async def get_readable_message(sid, is_user, page_no=1, status="All", page_step=1, compact=False):
    tasks = await get_specific_tasks(status, sid if is_user else None)
    tasks_no = len(tasks)
    if not tasks and status == "All":
        return None, None

    # STATUS_LIMIT is the maximum task count. The actual page length is bounded
    # independently, including the footer and navigation text.
    limit = max(1, int(Config.STATUS_LIMIT or 1))
    theme = normalize_theme(getattr(Config, "BOT_THEME", "ghost"))
    footer = render_panel(await stats_footer(), theme, fragment=True)
    nav_reserve = (f"\n<b>Page:</b> {tasks_no}/{tasks_no} | <b>Tasks:</b> {tasks_no} | "
                   f"<b>Step:</b> {page_step}\n")
    nav_reserve = render_panel(nav_reserve, theme, fragment=True)
    header = render_panel(status_header(sid if is_user else None), theme, status=True)
    monitor = render_panel(status_monitor(), theme, fragment=True)
    budget = 3900 - max(256, status_units(header + monitor + nav_reserve + footer))
    state = status_dict.get(sid)
    key = (status, limit, compact, budget, theme, tuple(id(task) for task in tasks))
    layout = state.get("status_layout") if state is not None else None
    if layout and layout[0] == key:
        boundaries = layout[1]
    else:
        boundaries = None
    rendered = {}

    async def block(index):
        if index not in rendered:
            task = tasks[index]
            try:
                item = await render_status_task(task, index + 1, status, compact=compact)
                item = render_panel(item, theme, fragment=True)
                if status_units(item) > budget:
                    # Defensive escape hatch for an extreme engine/user-provided field.
                    if status == "All":
                        tstatus = await task.status() if iscoroutinefunction(task.status) else task.status()
                    else:
                        tstatus = status
                    item = render_panel(compact_status_task(task, index + 1, tstatus), theme, fragment=True)
            except Exception:
                # A failure in one engine must not hide all other tasks, especially
                # while calculating the first set of page ranges.
                LOGGER.warning("Could not render status for task %s", index + 1, exc_info=True)
                item = render_panel(compact_status_task(task, index + 1, "Temporarily unavailable"), theme, fragment=True)
            rendered[index] = item
        return rendered[index]

    msg = ""
    if boundaries:
        page_no = (page_no - 1) % len(boundaries) + 1
        start, stop = boundaries[page_no - 1]
        msg = "".join([await block(i) for i in range(start, stop)])
        if status_units(msg) > budget:
            # A task acquired new details. Recalculate immediately so no task
            # disappears from the page or causes Telegram to reject the message.
            boundaries = None

    if boundaries is None:
        # Only cache page ranges, not every formatted task. A refresh reuses the
        # ranges and polls just the visible engines until the layout needs rebuilding.
        requested = page_no
        boundaries = []
        start = used = 0
        selected = []
        current = []
        # If the requested page wraps, keep the temporary pages long enough to
        # choose it without polling the same engines again. Nothing is cached
        # except the index ranges. The common first-page case keeps just one page.
        wrap_pages = [] if requested != 1 else None
        for i in range(tasks_no):
            item = await block(i)
            units = status_units(item)
            if i > start and (i - start >= limit or used + units > budget):
                boundaries.append((start, i))
                if wrap_pages is not None:
                    wrap_pages.append("".join(current))
                    current.clear()
                start, used = i, 0
            if wrap_pages is not None:
                current.append(item)
            elif len(boundaries) + 1 == requested:
                selected.append(item)
            used += units
            rendered.pop(i, None)
        boundaries.append((start, tasks_no))
        if wrap_pages is not None:
            wrap_pages.append("".join(current))
        page_no = (requested - 1) % len(boundaries) + 1
        msg = "".join(selected) if wrap_pages is None else wrap_pages[page_no - 1]
        if state is not None:
            state["status_layout"] = (key, boundaries)

    if state is not None:
        state["page_no"] = page_no
    pages = len(boundaries)
    if len(msg) == 0:
        if status == "All":
            return None, None
        else:
            msg = f"No Active {status} Tasks!\n\n"

    msg = header + msg + monitor
    buttons = ButtonMaker()
    # Use the same visible page's task numbers and full, durable job IDs.
    # Authorization happens at the callback, since /status is often shared.
    first, last = boundaries[page_no - 1]
    for index in range(first, last):
        task = tasks[index]
        if callable(getattr(task, "cycle_files", None)):
            gid = str(task.gid())
            if len(gid) == 32 and all(c in "0123456789abcdef" for c in gid):
                buttons.data_button(f"AC {index + 1:02d} · Details",
                                    f"acctl open {gid}", position="l_body")
    if not is_user:
        buttons.data_button(
            "📜 TStats",
            f"status {sid} ov",
            position="header",
            style=ButtonStyle.PRIMARY,
        )
    if pages > 1:
        msg += render_panel(f"\n<b>Page:</b> {page_no}/{pages} | <b>Tasks:</b> {tasks_no} | <b>Step:</b> {page_step}\n", theme, fragment=True)
        buttons.data_button("<<", f"status {sid} pre", position="header")
        buttons.data_button(">>", f"status {sid} nex", position="header")
        if tasks_no > 30:
            for i in [1, 2, 4, 6, 8, 10, 15]:
                buttons.data_button(i, f"status {sid} ps {i}", position="footer")
    if status != "All" or tasks_no > 20:
        for label, status_value in list(STATUSES.items()):
            if status_value != status:
                buttons.data_button(label, f"status {sid} st {status_value}")
    buttons.data_button(
        "♻️ Refresh", f"status {sid} ref", position="header", style=ButtonStyle.PRIMARY
    )
    button = buttons.build_menu(8)
    msg += footer
    return msg, button


async def stats_footer():
    cpu, ram, free, percentage = await resource_snapshot(DOWNLOAD_DIR)
    uptime = get_readable_time(max(0, time() - bot_start_time))
    def meter(value):
        count = max(0, min(10, int(float(value) / 10 + 0.5)))
        return "▰" * count + "▱" * (10 - count)

    return (
        f"\n├ <code>CPU  {meter(cpu)}  {cpu}%</code>"
        f"\n├ <code>RAM  {meter(ram)}  {ram}%</code>"
        f"\n├ <b>FREE</b>  <code>{get_readable_file_size(free)} [{percentage}%]</code>"
        f"\n└ <b>UP</b>  <code>{uptime}</code>"
    )
