from asyncio import (
    create_subprocess_exec,
    create_subprocess_shell,
    run_coroutine_threadsafe,
    sleep,
)
from pyrogram.enums import ButtonStyle
from asyncio.subprocess import PIPE
from concurrent.futures import ThreadPoolExecutor
from functools import partial, wraps

from httpx import AsyncClient

from ... import bot_loop, user_data
from ...core.config_manager import Config
from ..telegram_helper.button_build import ButtonMaker
from .help_messages import (
    HELP_SECTIONS,
    HELP_TOPIC_LABELS,
    render_help,
)
from .telegraph_helper import telegraph
from .media_runtime import setting

COMMAND_USAGE = {}

THREAD_POOL = ThreadPoolExecutor(max_workers=setting("SYNC_WORKERS", 8, high=32))


class SetInterval:
    def __init__(self, interval, action, *args, **kwargs):
        self.interval = interval
        self.action = action
        self.task = bot_loop.create_task(self._set_interval(*args, **kwargs))

    async def _set_interval(self, *args, **kwargs):
        while True:
            await sleep(self.interval)
            await self.action(*args, **kwargs)

    def cancel(self):
        self.task.cancel()


def _build_command_usage(help_dict, command_key):
    cmd_list = [key for key in help_dict if key != "main"]
    cmd_pages = [cmd_list[i : i + 10] for i in range(0, len(cmd_list), 10)]
    temp_store = []

    for i, page in enumerate(cmd_pages):
        buttons = ButtonMaker()
        for name in page:
            buttons.data_button(
                HELP_TOPIC_LABELS.get(name, name.replace("-", " ")),
                f"help {command_key} {name} {i}",
            )
        if len(cmd_pages) > 1:
            if i > 0:
                buttons.data_button("‹ Previous", f"help section {command_key} {i - 1}", "l_body")
            if i < len(cmd_pages) - 1:
                buttons.data_button("Next ›", f"help section {command_key} {i + 1}", "l_body")
        buttons.data_button("Help Home", "help home", "footer")
        buttons.data_button("Close", "help close", "footer", style=ButtonStyle.DANGER)
        temp_store.append(buttons.build_menu(2, f_cols=2))

    COMMAND_USAGE[command_key] = [render_help(help_dict["main"]), *temp_store]


def create_help_buttons():
    for command_key, help_dict in HELP_SECTIONS.items():
        _build_command_usage(help_dict, command_key)


def compare_versions(v1, v2):
    v1, v2 = (list(map(int, v.split("-")[0].lstrip("v").split("."))) for v in (v1, v2))
    return (
        "New Version Update is Available! Check Now!"
        if v1 < v2
        else (
            "More Updated! Kindly Contribute in Official"
            if v1 > v2
            else "Already up to date with latest version"
        )
    )


def bt_selection_buttons(id_, listener):
    from .selection_session import open_session

    session = open_session(listener, id_)
    gid = id_[:12] if len(id_) > 25 else id_
    buttons = ButtonMaker()
    # The token lives in the URL fragment, not web server access logs.
    buttons.url_button("Select Files", f"{Config.BASE_URL.rstrip('/')}/app/files#token={session.token}&pin_required={int(session.require_pin)}",
                       style=ButtonStyle.PRIMARY)
    if session.require_pin:
        buttons.data_button("Pincode", f"sel pin {gid} {session.token[:12]}")
    buttons.data_button("Done Selecting", f"sel done {gid} {session.token[:12]}", style=ButtonStyle.SUCCESS)
    buttons.data_button("Cancel", f"sel cancel {gid} {session.token[:12]}", style=ButtonStyle.DANGER)
    return buttons.build_menu(2)


async def get_telegraph_list(telegraph_content):
    path = [
        (
            await telegraph.create_page(
                title="Mirror-Leech-Bot Drive Search", content=content
            )
        )["path"]
        for content in telegraph_content
    ]
    if len(path) > 1:
        await telegraph.edit_telegraph(path, telegraph_content)
    buttons = ButtonMaker()
    buttons.url_button("🔎 VIEW", f"https://telegra.ph/{path[0]}")
    return buttons.build_menu(1)


def arg_parser(items, arg_base):
    if not items:
        return

    arg_start = -1
    i = 0
    total = len(items)

    bool_arg_set = {
        "-b",
        "-e",
        "-z",
        "-s",
        "-j",
        "-d",
        "-sv",
        "-ss",
        "-f",
        "-fd",
        "-fu",
        "-sync",
        "-hl",
        "-doc",
        "-med",
        "-ut",
        "-bt",
        "-yt",
        "-sd",
        "-seedr",
        "-all",
        "-purge",
    }
    # Batch enablement and per-command limits are checked by the dispatcher.
    if Config.DISABLE_SEED and "-d" in items:
        arg_base["-d"] = False

    while i < total:
        part = items[i]

        if part in arg_base:
            if arg_start == -1:
                arg_start = i

            if (
                i + 1 == total
                and part in bool_arg_set
                or part
                in [
                    "-s",
                    "-j",
                    "-f",
                    "-fd",
                    "-fu",
                    "-sync",
                    "-hl",
                    "-doc",
                    "-med",
                    "-ut",
                    "-bt",
                    "-yt",
                    "-all",
                    "-purge",
                ]
            ):
                arg_base[part] = True
            else:
                sub_list = []
                for j in range(i + 1, total):
                    if items[j] in arg_base:
                        if part == "-c" and items[j] == "-c":
                            sub_list.append(items[j])
                            continue
                        if part in bool_arg_set and not sub_list:
                            arg_base[part] = True
                            break
                        if not sub_list:
                            break
                        check = " ".join(sub_list).strip()
                        if check.startswith("[") and check.endswith("]"):
                            break
                        elif not check.startswith("["):
                            break
                    sub_list.append(items[j])
                if sub_list:
                    value = " ".join(sub_list)
                    if part == "-ff" and not value.strip().startswith("["):
                        arg_base[part].add(value)
                    else:
                        arg_base[part] = value
                    i += len(sub_list)

        i += 1

    if "link" in arg_base:
        link_items = items[:arg_start] if arg_start != -1 else items
        if link_items:
            arg_base["link"] = " ".join(link_items)


def get_size_bytes(size):
    size = size.lower()
    if "k" in size:
        size = int(float(size.split("k")[0]) * 1024)
    elif "m" in size:
        size = int(float(size.split("m")[0]) * 1048576)
    elif "g" in size:
        size = int(float(size.split("g")[0]) * 1073741824)
    elif "t" in size:
        size = int(float(size.split("t")[0]) * 1099511627776)
    else:
        size = 0
    return size


async def get_content_type(url, include_filename=False):
    from email.message import Message
    from mimetypes import guess_type
    from urllib.parse import unquote, urlsplit

    try:
        async with AsyncClient(follow_redirects=True, timeout=10) as client:
            async with client.stream("GET", url) as response:
                content_type = response.headers.get("Content-Type")
                if not include_filename:
                    return content_type
                filename = None
                if response.is_success:
                    header = response.headers.get("Content-Disposition")
                    if header:
                        message = Message()
                        message["Content-Disposition"] = header
                        filename = message.get_filename()
                    elif content_type:
                        name = unquote(urlsplit(str(response.url)).path.rsplit("/", 1)[-1])
                        if guess_type(name)[0] == content_type.split(";", 1)[0].strip().lower():
                            filename = name
                return content_type, filename
    except Exception:
        return (None, None) if include_filename else None


def update_user_ldata(id_, key, value):
    user_data.setdefault(id_, {})
    user_data[id_][key] = value


def fetch_drive_cat(user_id, force=False):
    user_dict = user_data.get(user_id, {})
    if (
        getattr(Config, "DRIVE_CATEGORY_MODE", False)
        and user_dict.get("drive_cat_mode", False)
    ) or force:
        return user_dict.get("DRIVE_CAT", {})
    return {}


async def cmd_exec(cmd, shell=False):
    if shell:
        proc = await create_subprocess_shell(cmd, stdout=PIPE, stderr=PIPE)
    else:
        proc = await create_subprocess_exec(*cmd, stdout=PIPE, stderr=PIPE)
    stdout, stderr = await proc.communicate()
    try:
        stdout = stdout.decode().strip()
    except Exception:
        stdout = "Unable to decode the response!"
    try:
        stderr = stderr.decode().strip()
    except Exception:
        stderr = "Unable to decode the error!"
    return stdout, stderr, proc.returncode


def new_task(func):
    @wraps(func)
    async def wrapper(*args, **kwargs):
        task = bot_loop.create_task(func(*args, **kwargs))
        return task

    return wrapper


async def sync_to_async(func, *args, wait=True, **kwargs):
    pfunc = partial(func, *args, **kwargs)
    future = bot_loop.run_in_executor(THREAD_POOL, pfunc)
    return await future if wait else future


def async_to_sync(func, *args, wait=True, **kwargs):
    future = run_coroutine_threadsafe(func(*args, **kwargs), bot_loop)
    return future.result() if wait else future


def loop_thread(func):
    @wraps(func)
    def wrapper(*args, wait=False, **kwargs):
        future = run_coroutine_threadsafe(func(*args, **kwargs), bot_loop)
        return future.result() if wait else future

    return wrapper


def safe_int(value, default=0):
    try:
        return int(value)
    except (ValueError, TypeError):
        return default
