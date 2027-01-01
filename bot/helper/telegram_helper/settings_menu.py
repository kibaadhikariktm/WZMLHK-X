"""Pure navigation and presentation helpers for the bot settings panel."""
from collections import OrderedDict
from dataclasses import dataclass
from html import escape
from time import monotonic

# Keep stable, short category IDs for Telegram's 64-byte callback limit.
# Unknown future settings remain accessible in All Variables and Search.
_GROUPS = {
    "general": ("General & Access", """
AUTHORIZED_CHATS|Chats and optional topic IDs allowed to use the bot.
BOT_PM|Send results in private messages.
PRIVATE_OUTPUT|Keep task output private.
CMD_SUFFIX|Suffix appended to bot commands.
DEFAULT_LANG|Default language.
DELETE_LINKS|Remove submitted link messages.
FORCE_SUB_IDS|Required subscription chat IDs.
OWNER_ID|Bot owner Telegram user ID.
SUDO_USERS|Users with elevated bot permissions.
SET_COMMANDS|Register Telegram bot commands.
VERIFY_TIMEOUT|Access token validity in seconds.
LOGIN_PASS|Password for bot access.
TELEGRAM_API|Telegram application API ID.
TELEGRAM_HASH|Telegram application API hash.
BOT_TOKEN|Telegram bot authentication token.
USER_SESSION_STRING|Telegram user session credential.
HELPER_TOKENS|Additional Telegram bot tokens.
TG_PROXY|Telegram proxy configuration.
TIMEZONE|Bot timezone.
"""),
    "download": ("Downloads & Torrents", """
DISABLE_TORRENTS|Disable torrent downloads.
DISABLE_SEED|Disable torrent seeding.
DISABLE_SEEDR|Disable Seedr downloads.
DISABLE_FF_MODE|Disable FF mode.
DISABLE_PLUGINS|Disable search plugins.
TORRENT_TIMEOUT|Aria2 BitTorrent inactivity timeout in seconds; zero disables it.
EXCLUDED_EXTENSIONS|File extensions excluded from output.
EXCLUDE_BEFORE_DOWNLOAD|Apply file exclusions before downloading where supported.
FILE_BLACKLIST_KEYWORDS|Filename keywords to exclude.
FILE_BLACKLIST_REGEX|Regular expressions for filename exclusions.
BLACKLISTED_KEYWORDS|Blocked task keywords.
STOP_DUPLICATE|Check for duplicate cloud files.
STOP_DUPLICATE_MIN_SIZE|Minimum size for duplicate checking.
YT_DLP_OPTIONS|Custom yt-dlp options dictionary.
"""),
    "leech": ("Leech & Upload", """
AS_DOCUMENT|Upload Telegram files as documents.
DEFAULT_UPLOAD|Default cloud upload destination type.
DISABLE_LEECH|Disable Telegram leeching.
EQUAL_SPLITS|Use equal-sized file parts.
MEDIA_SPLIT|Enable media-aware splitting.
LEECH_DUMP_CHAT|Default Telegram leech destination.
ENFORCE_GLOBAL_DUMP|Enforce the global dump destination.
LEECH_PREFIX|Prefix for leeched filenames.
LEECH_CAPTION|Custom leech caption.
LEECH_SUFFIX|Suffix for leeched filenames.
LEECH_FONT|Leech caption font option.
LEECH_SPLIT_SIZE|Maximum Telegram file part size in bytes.
MEDIA_GROUP|Enable supported Telegram media groups.
PHOTO_ALBUM_SIZE|Photos per album (2–10; zero disables).
HYBRID_LEECH|Enable hybrid Telegram leeching.
USER_TRANSMISSION|Use Telegram user session for supported transfers.
NAME_SWAP|Custom filename replacements.
SMART_AUTORENAME|Enable smart media renaming.
MEDIA_STORE|Media storage option.
YT_DESP|YouTube upload description.
YT_TAGS|YouTube upload tags.
YT_CATEGORY_ID|YouTube upload category ID.
YT_PRIVACY_STATUS|YouTube upload visibility.
"""),
    "cycle": ("Auto Cycle & Batch", """
AUTO_CYCLE_DUMP_CHAT|Dedicated Auto Cycle group/channel, optionally CHAT_ID|TOPIC_ID. Empty disables Auto Cycle.
AUTO_CYCLE_PIPELINE|Overlap one download and one upload; queue batches in ready order and enforce all queue caps.
DISABLE_BULK|Disable bulk tasks.
DISABLE_MULTI|Disable multi-link tasks.
MULTI_LIMIT|Maximum items per multi command; zero removes the limit.
BULK_LIMIT|Maximum items per bulk command; zero removes the limit.
AUTO_LEECH|Enable automatic leeching.
AUTO_LEECH_CHATS|Chats monitored by automatic leeching.
AUTO_LEECH_MAX_LINKS|Maximum links accepted per automatic leech message.
"""),
    "queue": ("Queue & Limits", """
BOT_MAX_TASKS|Maximum bot tasks.
USER_MAX_TASKS|Maximum tasks per user.
USER_TIME_INTERVAL|Minimum interval between user tasks in seconds.
QUEUE_FCFS|Use first-come, first-served queue scheduling.
QUEUE_ALL|Overall concurrent transfer limit.
QUEUE_DOWNLOAD|Concurrent download limit.
QUEUE_UPLOAD|Concurrent upload limit.
DIRECT_LIMIT|Direct-download size limit.
MEGA_LIMIT|MEGA download size limit.
TORRENT_LIMIT|Torrent download size limit.
GD_DL_LIMIT|Google Drive download size limit.
RC_DL_LIMIT|Rclone download size limit.
CLONE_LIMIT|Cloud clone size limit.
JD_LIMIT|JDownloader download size limit.
NZB_LIMIT|Usenet download size limit.
SEEDR_LIMIT|Seedr download size limit.
YTDLP_LIMIT|yt-dlp download size limit.
PLAYLIST_LIMIT|Playlist item limit.
LEECH_LIMIT|Telegram leech size limit.
EXTRACT_LIMIT|Extraction size limit.
ARCHIVE_LIMIT|Archiving size limit.
STORAGE_LIMIT|Minimum free storage threshold.
"""),
    "cloud": ("Cloud & Storage", """
GDRIVE_ID|Main Google Drive destination ID.
GD_DESP|Google Drive upload description.
INDEX_URL|Google Drive index URL.
IS_TEAM_DRIVE|Use a shared Google Drive.
USE_SERVICE_ACCOUNTS|Use Google service accounts.
UPLOAD_PATHS|Named upload destinations.
RCLONE_FLAGS|Additional rclone flags.
RCLONE_PATH|Default rclone path.
RCLONE_REMOTE|Default rclone remote.
REMOTE_BASE_PATH|Base remote path.
RCLONE_USE_REMOTE_PREFIX|Use remote prefix for rclone paths.
SHOW_CLOUD_LINK|Display cloud links in completion messages.
RCLONE_SERVE_URL|Rclone serve base URL.
RCLONE_SERVE_USER|Rclone serve username.
RCLONE_SERVE_PASS|Rclone serve password.
RCLONE_SERVE_PORT|Rclone serve port.
"""),
    "media": ("Media & Performance", """
FFMPEG_CMDS|Named custom FFmpeg commands.
FFMPEG_THREADS|General FFmpeg thread limit.
FFMPEG_VIDEO_ENCODER_THREADS|FFmpeg video encoder threads.
FFMPEG_VIDEO_DECODER_THREADS|FFmpeg video decoder threads.
FFMPEG_VIDEO_PRESET|FFmpeg video encoder preset.
FFMPEG_MP4_REENCODE|Allow MP4 re-encoding.
FFMPEG_FILTER_THREADS|FFmpeg filter thread limit.
FFMPEG_MAX_PARALLEL|Maximum concurrent FFmpeg operations.
FFPROBE_CACHE_SIZE|FFprobe cache capacity.
FFPROBE_MAX_PARALLEL|Maximum concurrent FFprobe operations.
MAX_SCREENSHOTS|Maximum screenshots.
THUMBNAIL_MAX_MB|Maximum thumbnail size in MB.
THUMBNAIL_MAX_PIXELS|Maximum thumbnail pixel count.
THUMBNAIL_LAYOUT|Thumbnail layout.
GD_TRANSFER_CHUNK_MB|Google Drive transfer chunk size in MB.
RCLONE_CACHE_MAX_RESULTS|Maximum cached rclone results.
RCLONE_BUFFER_MB|Rclone buffer size in MB.
RCLONE_CACHE_TTL|Rclone cache lifetime in seconds.
RCLONE_CACHE_MAX_SEARCHES|Maximum cached rclone searches.
SYNC_WORKERS|Worker count for synchronous operations.
HYPER_THREADS|Parallel segments for supported Telegram downloads.
"""),
    "logs": ("Logs & Recovery", """
LOG_ARCHIVE_ENABLED|Archive logs in MongoDB.
LOG_ARCHIVE_INTERVAL|MongoDB log flush interval in seconds.
LOG_ARCHIVE_RETENTION_HOURS|Archived log retention in hours.
LINKS_LOG_ID|Link log destination, optionally CHAT_ID|TOPIC_ID.
MIRROR_LOG_ID|Mirror log chat ID.
CLEAN_LOG_MSG|Clean up log messages.
INCOMPLETE_TASK_NOTIFIER|Notify users about interrupted tasks.
INCOMPLETE_TASK_RESUME|Enable supported incomplete-task recovery.
"""),
    "web": ("Web & Deployment", """
USE_MONGODB_CONFIG|Load saved settings from MongoDB while retaining deployment identity.
DATABASE_URL|MongoDB connection URI; managed through deployment.
BASE_URL|Public bot web URL.
BASE_URL_PORT|Web service port.
KEEPALIVE_ENABLED|Enable the configured keep-alive service.
WEB_SINGLE_PROCESS|Use the single-process web service.
WZ_ADMIN_PASSWORD|Web admin password (minimum 16 characters); empty disables admin access.
WEB_PINCODE|Require PIN for file selection where supported.
UPSTREAM_REPO|Repository URL used for updates.
UPSTREAM_BRANCH|Repository branch used for updates.
AUTO_UPDATE|Fetch the latest repository on every full restart. OFF skips Git and package updates. Saved in MongoDB; owner only.
UPDATE_PKGS|Refresh dependencies when AUTO_UPDATE is ON; OFF still allows repository updates.
"""),
    "integrations": ("Integrations", """
DEBRID_LINK_API|Debrid-Link API credential.
FILELION_API|FileLion API credential.
GOFILE_API|GoFile API credential.
GOFILE_FOLDER_ID|GoFile destination folder ID.
PIXELDRAIN_KEY|Pixeldrain API key.
PROTECTED_API|Protected links API credential.
BUZZHEAVIER_API|Buzzheavier API credential.
DEVUPLOADS_KEY|DevUploads API key.
DEVUPLOADS_FOLDER|DevUploads folder.
VIKINGFILE_HASH|VikingFile authentication hash.
VIKINGFILE_FOLDER|VikingFile destination folder.
INSTADL_API|Instagram download API credential.
STREAMWISH_API|StreamWish API credential.
JD_EMAIL|JDownloader account email.
JD_PASS|JDownloader account password.
SEEDR_EMAIL|Seedr account email.
SEEDR_PASSWORD|Seedr account password.
SEEDR_DELETE_FOLDER|Delete Seedr folder after use.
MEGA_EMAIL|MEGA account email.
MEGA_PASSWORD|MEGA account password.
HYDRA_IP|Hydra service address.
HYDRA_API_KEY|Hydra API key.
RSS_CHAT|Default RSS destination.
RSS_DELAY|RSS polling interval in seconds.
RSS_SIZE_LIMIT|RSS download size limit.
SEARCH_API_LINK|Torrent search API URL.
SEARCH_LIMIT|Torrent search result limit.
SEARCH_PLUGINS|Torrent search plugin list.
USENET_SERVERS|Usenet server definitions including credentials.
TMDB_ACCESS_TOKEN|TMDB API access token.
"""),
    "appearance": ("Appearance", """
BOT_THEME|Ghost Protocol or Black Ops panel appearance.
COLORED_BTNS|Enable supported colored Telegram buttons.
STATUS_LIMIT|Number of tasks displayed per status page.
STATUS_UPDATE_INTERVAL|Status refresh interval in seconds.
AUTHOR_NAME|Author name used in supported templates.
AUTHOR_URL|Author link used in supported templates.
IMDB_TEMPLATE|Custom IMDb result template.
"""),
}
CATEGORIES = {key: title for key, (title, _) in _GROUPS.items()}
CATEGORY_KEYS = {}
DESCRIPTIONS = {}
for category, (_, entries) in _GROUPS.items():
    CATEGORY_KEYS[category] = []
    for line in entries.strip().splitlines():
        key, description = line.split("|", 1)
        CATEGORY_KEYS[category].append(key)
        DESCRIPTIONS[key] = description
CATEGORIES["all"] = "All Variables"
CATEGORIES["search"] = "Search Results"
ALIASES = {
    "TORRENT_TIMEOUT": "qb qbit aria2 stall inactivity",
    "AUTO_CYCLE_DUMP_CHAT": "autocycle ac batch destination",
    "LOG_ARCHIVE_ENABLED": "restart logs mongodb archive",
    "BOT_THEME": "font style ghost black ops",
    "KEEPALIVE_ENABLED": "keep alive heroku ping",
    "AUTO_UPDATE": "automatic upstream github git repo restart dyno fetch update",
    "LEECH_SPLIT_SIZE": "split filesize telegram",
}
REQUIRED = frozenset({"BOT_TOKEN", "OWNER_ID", "TELEGRAM_API", "TELEGRAM_HASH"})
READ_ONLY = frozenset({"DATABASE_URL", "USE_MONGODB_CONFIG"})
RESTART_KEYS = frozenset({
    "CMD_SUFFIX", "OWNER_ID", "USER_SESSION_STRING", "TELEGRAM_HASH",
    "TELEGRAM_API", "BOT_TOKEN", "TG_PROXY", "HELPER_TOKENS", "TIMEZONE",
    "SET_COMMANDS", "LOG_ARCHIVE_ENABLED", "LOG_ARCHIVE_INTERVAL",
    "LOG_ARCHIVE_RETENTION_HOURS", "AUTO_UPDATE", "UPDATE_PKGS", "SYNC_WORKERS",
})
_SECRET_PARTS = {"TOKEN", "TOKENS", "PASSWORD", "PASS", "HASH", "KEY", "API", "SECRET", "SESSION", "USERNAME", "EMAIL", "PROXY", "AUTH", "CREDENTIAL", "CREDENTIALS"}
_SECRET_KEYS = {"DATABASE_URL", "UPSTREAM_REPO", "USENET_SERVERS", "RCLONE_FLAGS", "SEARCH_API_LINK", "SEARCH_PLUGINS", "RCLONE_SERVE_USER", "YT_DLP_OPTIONS", "UPLOAD_PATHS", "FFMPEG_CMDS"}


def sensitive(key):
    return key.upper() in _SECRET_KEYS or bool(
        _SECRET_PARTS.intersection(key.upper().replace("-", "_").split("_"))
    )


def display_value(key, value, limit=850):
    if sensitive(key):
        return "Configured (hidden)" if value else "Not configured"
    if isinstance(value, bool):
        return "ON" if value else "OFF"
    if value is None or value == "":
        return "Not set"
    value = str(value)
    return escape(value[:limit]) + ("… (use Full Value)" if len(value) > limit else "")


def description(key):
    return DESCRIPTIONS.get(key, key.replace("_", " ").capitalize() + " configuration value.")


def matching_keys(values, category, query=""):
    keys = sorted(values)
    if category == "search":
        terms = query.lower().replace("_", " ").replace("-", " ").split()
        def matches(key):
            group = next((CATEGORIES[c] for c, members in CATEGORY_KEYS.items() if key in members), "")
            haystack = (key.replace("_", " ") + " " + description(key) + " " + group + " " + ALIASES.get(key, "")).lower()
            return all(term in haystack for term in terms)
        return [key for key in keys if matches(key)] if terms else []
    if category == "all":
        return keys
    return sorted(set(CATEGORY_KEYS.get(category, ())).intersection(values))


def page_info(total, start, size=10):
    last = max(0, (total - 1) // size * size)
    start = min(last, max(0, start // size * size))
    return start, start // size + 1, last // size + 1


@dataclass
class MenuSession:
    owner: int | None = None
    category: str = "all"
    query: str = ""
    start: int = 0
    engine_start: int = 0
    mode: str = "view"
    engine: str = ""
    touched: float = 0


def panel_key(message):
    return message.chat.id, message.id


class MenuSessions:
    """Bounded process-local navigation state, never persisted to configuration."""
    def __init__(self, ttl=3600, maximum=512):
        self.ttl = ttl
        self.maximum = maximum
        self.sessions = OrderedDict()

    def get(self, message, owner=None):
        now = monotonic()
        key = panel_key(message)
        while self.sessions:
            first = next(iter(self.sessions))
            if now - self.sessions[first].touched <= self.ttl:
                break
            self.sessions.popitem(last=False)
        session = self.sessions.pop(key, None) or MenuSession(owner=owner)
        if session.owner is None and owner is not None:
            session.owner = owner
        session.touched = now
        self.sessions[key] = session
        while len(self.sessions) > self.maximum:
            self.sessions.popitem(last=False)
        return session

    def discard(self, message):
        self.sessions.pop(panel_key(message), None)
