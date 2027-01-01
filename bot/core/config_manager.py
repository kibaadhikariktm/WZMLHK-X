from copy import deepcopy
from importlib import import_module
from os import getenv
from re import fullmatch

from deployment_config import (
    MODE_KEY, auto_update_enabled, deployment_values, editable_key, mongo_mode,
    persistable_values, read_local_config,
)


def parse_links_log_id(value):
    """Return (chat_id, topic_id); an empty destination disables logging."""
    if value is None or value is False:
        return None, None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("LINKS_LOG_ID must be CHAT_ID or CHAT_ID|TOPIC_ID")

    value = str(value).strip()
    if not value:
        return None, None
    chat, separator, topic = value.partition("|")
    chat, topic = chat.strip(), topic.strip()
    if not fullmatch(r"-?[0-9]+", chat):
        raise ValueError("LINKS_LOG_ID must contain a valid integer chat ID")
    chat_id = int(chat)
    if not separator:
        return chat_id or None, None
    if not chat_id or not fullmatch(r"[0-9]+", topic) or int(topic) <= 0:
        raise ValueError("LINKS_LOG_ID must contain a positive integer topic ID")
    return chat_id, int(topic)


def auto_cycle_dump():
    try:
        chat, topic = parse_links_log_id(Config.AUTO_CYCLE_DUMP_CHAT)
    except ValueError as exc:
        raise ValueError("Use AUTO_CYCLE_DUMP_CHAT = CHAT_ID or CHAT_ID|TOPIC_ID.") from exc
    if not chat or chat >= 0:
        raise ValueError("Set AUTO_CYCLE_DUMP_CHAT to a group or channel ID before using -ac.")
    return {"chat": chat, "topic": topic}


class Config:
    USE_MONGODB_CONFIG = False
    AS_DOCUMENT = False
    AUTHORIZED_CHATS = ""
    BASE_URL = ""
    BASE_URL_PORT = 80
    BOT_TOKEN = ""
    HELPER_TOKENS = ""
    BOT_MAX_TASKS = 0
    BOT_PM = False
    PRIVATE_OUTPUT = False
    CMD_SUFFIX = ""
    COLORED_BTNS = False
    BOT_THEME = "ghost"
    DEFAULT_LANG = "en"
    DATABASE_URL = ""
    DEFAULT_UPLOAD = "rc"
    DELETE_LINKS = False
    DEBRID_LINK_API = ""
    DISABLE_TORRENTS = False
    DISABLE_LEECH = False
    DISABLE_BULK = False
    # Maximum items per command. Zero removes the count limit.
    MULTI_LIMIT = 100
    BULK_LIMIT = 500
    DISABLE_MULTI = True
    DISABLE_SEED = True
    DISABLE_SEEDR = True
    DISABLE_FF_MODE = False
    DISABLE_PLUGINS = True
    EQUAL_SPLITS = False
    MEDIA_SPLIT = True
    EXCLUDED_EXTENSIONS = ""
    EXCLUDE_BEFORE_DOWNLOAD = False
    FILE_BLACKLIST_KEYWORDS = ""
    FILE_BLACKLIST_REGEX = ""
    BLACKLISTED_KEYWORDS = ""
    FFMPEG_CMDS = {}
    FFMPEG_THREADS = 1
    FFMPEG_VIDEO_ENCODER_THREADS = 4
    FFMPEG_VIDEO_DECODER_THREADS = 2
    FFMPEG_VIDEO_PRESET = "superfast"
    FFMPEG_MP4_REENCODE = True
    FFMPEG_FILTER_THREADS = 1
    FFMPEG_MAX_PARALLEL = 1
    FFPROBE_CACHE_SIZE = 32
    FFPROBE_MAX_PARALLEL = 1
    MAX_SCREENSHOTS = 64
    THUMBNAIL_MAX_MB = 16
    THUMBNAIL_MAX_PIXELS = 16000000
    GD_TRANSFER_CHUNK_MB = 16
    RCLONE_CACHE_MAX_RESULTS = 50000
    RCLONE_BUFFER_MB = 8
    RCLONE_CACHE_TTL = 600
    RCLONE_CACHE_MAX_SEARCHES = 32
    SYNC_WORKERS = 8
    LOG_ARCHIVE_ENABLED = True
    LOG_ARCHIVE_INTERVAL = 5
    LOG_ARCHIVE_RETENTION_HOURS = 72
    KEEPALIVE_ENABLED = True
    WEB_SINGLE_PROCESS = True
    WZ_ADMIN_PASSWORD = ""  # Empty disables the optional engine administration UI.
    FILELION_API = ""
    MEDIA_STORE = False
    FORCE_SUB_IDS = ""
    GOFILE_API = ""
    GOFILE_FOLDER_ID = ""
    PIXELDRAIN_KEY = ""
    PROTECTED_API = ""
    BUZZHEAVIER_API = ""
    DEVUPLOADS_KEY = ""
    DEVUPLOADS_FOLDER = ""
    VIKINGFILE_HASH = ""
    VIKINGFILE_FOLDER = ""
    GDRIVE_ID = ""
    GD_DESP = "Uploaded with WZ Bot"
    AUTHOR_NAME = "WZML-X"
    AUTHOR_URL = "https://t.me/WZML_X"
    INSTADL_API = ""
    IMDB_TEMPLATE = ""
    INCOMPLETE_TASK_NOTIFIER = False
    INCOMPLETE_TASK_RESUME = False
    INDEX_URL = ""
    IS_TEAM_DRIVE = False
    JD_EMAIL = ""
    JD_PASS = ""
    SEEDR_EMAIL = ""
    SEEDR_PASSWORD = ""
    SEEDR_DELETE_FOLDER = False
    MEGA_EMAIL = ""
    MEGA_PASSWORD = ""
    DIRECT_LIMIT = 0
    MEGA_LIMIT = 0
    TORRENT_LIMIT = 0
    GD_DL_LIMIT = 0
    RC_DL_LIMIT = 0
    CLONE_LIMIT = 0
    JD_LIMIT = 0
    NZB_LIMIT = 0
    SEEDR_LIMIT = 0
    YTDLP_LIMIT = 0
    PLAYLIST_LIMIT = 0
    LEECH_LIMIT = 0
    EXTRACT_LIMIT = 0
    ARCHIVE_LIMIT = 0
    STORAGE_LIMIT = 0
    LEECH_DUMP_CHAT = ""
    # Dedicated Auto Cycle group/channel, optionally "-1001234567890|123". Empty disables -ac.
    AUTO_CYCLE_DUMP_CHAT = ""
    # Optional overlapping batches; ready-time FIFO and all queue caps.
    AUTO_CYCLE_PIPELINE = False
    ENFORCE_GLOBAL_DUMP = True
    LINKS_LOG_ID = ""
    MIRROR_LOG_ID = ""
    CLEAN_LOG_MSG = False
    LEECH_PREFIX = ""
    LEECH_CAPTION = ""
    LEECH_SUFFIX = ""
    LEECH_FONT = ""
    LEECH_SPLIT_SIZE = 2097152000
    MEDIA_GROUP = False
    PHOTO_ALBUM_SIZE = 0  # 0 = off; 2-10 = photos per album (independent of MEDIA_GROUP)
    HYBRID_LEECH = True
    HYPER_THREADS = 0
    HYDRA_IP = ""
    HYDRA_API_KEY = ""
    NAME_SWAP = ""
    OWNER_ID = 0
    QUEUE_FCFS = False
    QUEUE_ALL = 0
    QUEUE_DOWNLOAD = 0
    QUEUE_UPLOAD = 0
    RCLONE_FLAGS = ""
    RCLONE_PATH = ""
    RCLONE_SERVE_URL = ""
    RCLONE_USE_REMOTE_PREFIX = True
    SHOW_CLOUD_LINK = True
    RCLONE_SERVE_USER = ""
    RCLONE_SERVE_PASS = ""
    RCLONE_SERVE_PORT = 8080
    RCLONE_REMOTE = ""
    REMOTE_BASE_PATH = ""
    RSS_CHAT = ""
    RSS_DELAY = 600
    RSS_SIZE_LIMIT = 0
    SEARCH_API_LINK = ""
    SEARCH_LIMIT = 0
    SEARCH_PLUGINS = []
    SET_COMMANDS = True
    STATUS_LIMIT = 10
    STATUS_UPDATE_INTERVAL = 20
    STOP_DUPLICATE = False
    STOP_DUPLICATE_MIN_SIZE = 0
    STREAMWISH_API = ""
    SUDO_USERS = ""
    TELEGRAM_API = 0
    TELEGRAM_HASH = ""
    TG_PROXY = None
    THUMBNAIL_LAYOUT = ""
    VERIFY_TIMEOUT = 0
    LOGIN_PASS = ""
    TORRENT_TIMEOUT = 0
    TIMEZONE = "Asia/Kolkata"
    USER_MAX_TASKS = 0
    USER_TIME_INTERVAL = 0
    UPLOAD_PATHS = {}
    UPSTREAM_REPO = ""
    UPSTREAM_BRANCH = "master"
    AUTO_UPDATE = True  # Bot-managed; saved in MongoDB, not deployment config.
    UPDATE_PKGS = True
    USENET_SERVERS = []
    USER_SESSION_STRING = ""
    USER_TRANSMISSION = True
    USE_SERVICE_ACCOUNTS = False
    WEB_PINCODE = True
    YT_DLP_OPTIONS = {}
    YT_DESP = "Uploaded with WZML-X bot"
    YT_TAGS = ["telegram", "bot", "youtube"]
    YT_CATEGORY_ID = 22
    YT_PRIVACY_STATUS = "unlisted"
    SMART_AUTORENAME = False
    TMDB_ACCESS_TOKEN = ""
    AUTO_LEECH = False
    AUTO_LEECH_CHATS = ""
    AUTO_LEECH_MAX_LINKS = 10

    @classmethod
    def get(cls, key):
        return getattr(cls, key) if hasattr(cls, key) else None

    @classmethod
    def set(cls, key, value):
        if cls.deployment_locked(key):
            raise ValueError(f"{key} is controlled by deployment configuration.")
        if hasattr(cls, key):
            value = cls._convert_env_type(key, value)
            setattr(cls, key, value)
        else:
            raise KeyError(f"{key} is not a valid configuration key.")

    @classmethod
    def reset_value(cls, key, value):
        """Apply a validated, typed settings default; do not coerce by old type."""
        if cls.deployment_locked(key):
            raise ValueError(f"{key} is controlled by deployment configuration.")
        if key not in CONFIG_DEFAULTS:
            raise KeyError(key)
        setattr(cls, key, deepcopy(value))

    @classmethod
    def get_all(cls):
        return {
            key: getattr(cls, key)
            for key in cls.__dict__.keys()
            if not key.startswith("__") and not callable(getattr(cls, key))
        }

    @classmethod
    def load(cls, *, deployment=True):
        local = read_local_config()
        enabled = mongo_mode(local)
        if not deployment and (enabled or cls.USE_MONGODB_CONFIG):
            raise ValueError("MongoDB config mode must be changed through deployment.")
        cls.USE_MONGODB_CONFIG = enabled
        if enabled:
            for key, value in deployment_values(local).items():
                setattr(cls, key, value)
            # MongoDB supplies the remaining required fields; defer validation.
            return
        cls.load_config()
        cls.load_env()

    @classmethod
    def deployment_locked(cls, key):
        return not editable_key(key, cls.USE_MONGODB_CONFIG)

    @classmethod
    def persisted_values(cls):
        return persistable_values(cls.get_all(), cls.USE_MONGODB_CONFIG)

    @classmethod
    def load_config(cls):
        try:
            settings = import_module("config")
        except ModuleNotFoundError:
            return
        for attr in dir(settings):
            if attr not in (MODE_KEY, "AUTO_UPDATE") and hasattr(cls, attr):
                value = getattr(settings, attr)
                if attr == "WZ_ADMIN_PASSWORD":
                    setattr(cls, attr, cls._convert_env_type(attr, value))
                    continue
                if not value and not isinstance(value, (bool, int, float)):
                    continue
                if isinstance(value, str):
                    value = value.strip()
                if attr == "DEFAULT_UPLOAD" and value != "gd":
                    value = "rc"
                elif attr in [
                    "BASE_URL",
                    "RCLONE_SERVE_URL",
                    "INDEX_URL",
                    "SEARCH_API_LINK",
                ]:
                    if value:
                        value = value.strip("/")
                elif attr == "USENET_SERVERS":
                    try:
                        if not value[0].get("host"):
                            continue
                    except Exception:
                        continue
                if attr == "BOT_THEME":
                    value = cls._convert_env_type(attr, value)
                setattr(cls, attr, value)
        for key in ["BOT_TOKEN", "OWNER_ID", "TELEGRAM_API", "TELEGRAM_HASH"]:
            value = getattr(cls, key)
            if isinstance(value, str):
                value = value.strip()
            if not value:
                raise ValueError(f"{key} variable is missing!")

    @classmethod
    def load_env(cls):
        config_vars = cls.get_all()
        for key in config_vars:
            if key in (MODE_KEY, "WZ_ADMIN_PASSWORD", "AUTO_UPDATE"):
                continue  # These settings are not controlled by environment variables.
            env_value = getenv(key)
            if env_value is not None:
                converted_value = cls._convert_env_type(key, env_value)
                cls.set(key, converted_value)

    @classmethod
    def _convert_env_type(cls, key, value):
        if key == "AUTO_UPDATE":
            return auto_update_enabled(value)
        if key == "WZ_ADMIN_PASSWORD":
            value = value.strip() if isinstance(value, str) else ""
            return value if len(value) >= 16 else ""
        if key == "BOT_THEME":
            value = str(value).strip().lower()
            return value if value in ("ghost", "black_ops") else "ghost"
        # This setting accepts both an integer and a chat|topic string.
        # Do not coerce it to the type of the previously loaded value.
        if key in ("LINKS_LOG_ID", "AUTO_CYCLE_DUMP_CHAT", "RSS_CHAT", "LEECH_DUMP_CHAT", "MIRROR_LOG_ID"):
            return value
        original_value = getattr(cls, key, None)
        if original_value is None:
            return value
        elif isinstance(original_value, bool):
            if isinstance(value, bool):
                return value
            return str(value).lower() in ("true", "1", "yes")
        elif isinstance(original_value, int):
            if isinstance(value, int):
                return value
            try:
                return int(value)
            except (ValueError, TypeError):
                return original_value
        elif isinstance(original_value, float):
            if isinstance(value, float):
                return value
            try:
                return float(value)
            except (ValueError, TypeError):
                return original_value
        return value

    @classmethod
    def load_dict(cls, config_dict):
        for key, value in config_dict.items():
            if not cls.deployment_locked(key) and hasattr(cls, key):
                if key == "DEFAULT_UPLOAD" and value != "gd":
                    value = "rc"
                elif key in [
                    "BASE_URL",
                    "RCLONE_SERVE_URL",
                    "INDEX_URL",
                    "SEARCH_API_LINK",
                ]:
                    if value:
                        value = value.strip("/")
                elif key == "USENET_SERVERS":
                    try:
                        if not value[0].get("host"):
                            value = []
                    except Exception:
                        value = []
                value = cls._convert_env_type(key, value)
                setattr(cls, key, value)
        for key in ["BOT_TOKEN", "OWNER_ID", "TELEGRAM_API", "TELEGRAM_HASH"]:
            value = getattr(cls, key)
            if isinstance(value, str):
                value = value.strip()
            if not value:
                raise ValueError(f"{key} variable is missing!")


# Preserve declared defaults before loading deployment or saved configuration.
CONFIG_DEFAULTS = deepcopy(Config.get_all())


class BinConfig:
    ARIA2_NAME = "blitzfetcher"
    QBIT_NAME = "stormtorrent"
    FFMPEG_NAME = "mediaforge"
    RCLONE_NAME = "ghostdrive"
    SABNZBD_NAME = "newsripper"
