from .bot_settings import send_bot_settings, edit_bot_settings
from .cancel_task import cancel, cancel_multi, cancel_all_buttons, cancel_all_update
from .chat_permission import authorize, unauthorize, add_sudo, remove_sudo
from .clone import clone_node
from .exec import aioexecute, execute, clear
from .file_selector import select, confirm_selection
from .force_start import remove_from_queue
from .gd_count import count_node
from .gd_delete import delete_file
from .gd_clean import drive_clean, confirm_drive_clean_cb
from .gd_search import gdrive_search, select_type, select_dest
from .rc_search import (
    recent_searches,
    latest_uploads,
    rclstorage_command,
    rcldelete_command,
    rcrefreshindex_command,
    handle_pagination,
    confirm_delete_callback,
    cancel_delete_callback,
    run_rclone_search,
)
from .help import arg_usage, bot_help
from .mediainfo import mediainfo
from .broadcast import broadcast
from .mirror_leech import (
    mirror,
    leech,
    qb_leech,
    qb_mirror,
    jd_leech,
    jd_mirror,
    nzb_leech,
    nzb_mirror,
    seedr_link,
    seedr_clean,
    seedr_clean_cb,
    seedr_del_cb,
    seedrsync_cb,
    seedrcancel_cb,
    uphoster,
)
from .restart import (
    restart_bot,
    restart_notification,
    confirm_restart,
    restart_sessions,
)
from .auto_leech import auto_leech_listener
from .rss import get_rss_menu, rss_listener
from .search import torrent_search, torrent_search_update, initiate_search_tools
from .nzb_search import hydra_search
from .services import start, start_cb, login, ping, log, log_cb
from .shell import run_shell
from .stats import bot_stats, stats_pages, get_packages_version
from .status import task_status, status_pages
from .users_settings import get_users_settings, edit_user_settings, send_user_settings

__all__ = [
    "send_bot_settings",
    "edit_bot_settings",
    "cancel",
    "cancel_multi",
    "cancel_all_buttons",
    "cancel_all_update",
    "authorize",
    "unauthorize",
    "add_sudo",
    "remove_sudo",
    "clone_node",
    "aioexecute",
    "execute",
    "hydra_search",
    "clear",
    "select",
    "confirm_selection",
    "remove_from_queue",
    "count_node",
    "delete_file",
    "drive_clean",
    "confirm_drive_clean_cb",
    "gdrive_search",
    "select_type",
    "select_dest",
    "rcrefreshindex_command",
    "recent_searches",
    "latest_uploads",
    "rclstorage_command",
    "rcldelete_command",
    "handle_pagination",
    "confirm_delete_callback",
    "cancel_delete_callback",
    "run_rclone_search",
    "arg_usage",
    "uphoster",
    "mirror",
    "leech",
    "qb_leech",
    "qb_mirror",
    "jd_leech",
    "jd_mirror",
    "nzb_leech",
    "nzb_mirror",
    "seedr_link",
    "seedr_clean",
    "seedr_clean_cb",
    "seedr_del_cb",
    "seedrsync_cb",
    "seedrcancel_cb",
    "restart_bot",
    "restart_notification",
    "confirm_restart",
    "restart_sessions",
    "imdb_search",
    "imdb_callback",
    "get_rss_menu",
    "rss_listener",
    "torrent_search",
    "torrent_search_update",
    "initiate_search_tools",
    "start",
    "start_cb",
    "login",
    "bot_help",
    "mediainfo",
    "broadcast",
    "ping",
    "log",
    "log_cb",
    "run_shell",
    "bot_stats",
    "stats_pages",
    "get_packages_version",
    "task_status",
    "status_pages",
    "get_users_settings",
    "edit_user_settings",
    "send_user_settings",
    "ytdl",
    "ytdl_leech",
    "auto_leech_listener",
]

# Heavy optional feature modules are imported at first use, not on startup.
def _lazy(module, name):
    async def call(*args, **kwargs):
        from importlib import import_module
        return await getattr(import_module(module, __name__), name)(*args, **kwargs)
    call.__name__ = name
    return call

imdb_search = _lazy(".imdb", "imdb_search")
imdb_callback = _lazy(".imdb", "imdb_callback")
ytdl = _lazy(".ytdlp", "ytdl")
ytdl_leech = _lazy(".ytdlp", "ytdl_leech")
