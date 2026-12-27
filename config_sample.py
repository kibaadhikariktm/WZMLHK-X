# REQUIRED CONFIG
BOT_TOKEN = ""
OWNER_ID = 0
TELEGRAM_API = 0
TELEGRAM_HASH = ""
DATABASE_URL = ""
# Existing bot only: load settings from MongoDB, keep BOT_TOKEN, DATABASE_URL
# and BASE_URL from this deployment (or their explicit environment overrides).
# False retains the original deployment/config merge behavior.
USE_MONGODB_CONFIG = False

# OPTIONAL CONFIG
DEFAULT_LANG = "en"
TG_PROXY = {}  # {"scheme": ”socks5”, "hostname": ””, "port": 1234, "username": ”user”, "password": ”pass”}
USER_SESSION_STRING = ""
CMD_SUFFIX = ""
AUTHORIZED_CHATS = ""
SUDO_USERS = ""
BOT_THEME = "ghost"  # ghost or black_ops; change live in Bot Settings
STATUS_LIMIT = 10
DEFAULT_UPLOAD = "rc"
STATUS_UPDATE_INTERVAL = 15
FILELION_API = ""
STREAMWISH_API = ""
EXCLUDED_EXTENSIONS = ""
# Optional early file filtering. Legacy task blacklist below still blocks tasks.
EXCLUDE_BEFORE_DOWNLOAD = False
# Space/comma-separated literal filename keywords (case-insensitive).
FILE_BLACKLIST_KEYWORDS = ""
# One regex per line, applied to filename and relative path; case-insensitive.
FILE_BLACKLIST_REGEX = ""
BLACKLISTED_KEYWORDS = (
    "hdcam camrip hdtc hdts predvd hc-hd 2160phd 1080phd 720phd hd-cam cam-rip telesync"
)
INCOMPLETE_TASK_NOTIFIER = False
INCOMPLETE_TASK_RESUME = False
YT_DLP_OPTIONS = ""
USE_SERVICE_ACCOUNTS = False
NAME_SWAP = ""
FFMPEG_CMDS = {}
FFMPEG_THREADS = 1
# MP4 video re-encoding only; capped by detected CPU capacity (1-64).
FFMPEG_VIDEO_ENCODER_THREADS = 4
FFMPEG_VIDEO_DECODER_THREADS = 2
# H.264 fallback only; ultrafast = faster encoding, typically larger files.
FFMPEG_VIDEO_PRESET = "superfast"
# False = remux only for -cv mp4; users may override in /usetting.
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
# Incremental application log archive in MongoDB (requires DATABASE_URL).
# Apply these three options on restart. Bounds: 2–60 seconds, 24–168 hours.
LOG_ARCHIVE_ENABLED = True
LOG_ARCHIVE_INTERVAL = 5
LOG_ARCHIVE_RETENTION_HOURS = 72
KEEPALIVE_ENABLED = True
WEB_SINGLE_PROCESS = True
# Optional engine-admin UI: set a unique password of at least 16 characters.
# Blank disables it. Torrent file selection is always independent.
WZ_ADMIN_PASSWORD = ""
UPLOAD_PATHS = {}

# Hyper Tg Downloader
HELPER_TOKENS = ""

# MegaAPI v4.30
MEGA_EMAIL = ""
MEGA_PASSWORD = ""

# Disable Options
DISABLE_TORRENTS = False
DISABLE_LEECH = False
DISABLE_BULK = False
# Maximum items per command. Zero removes the count limit.
MULTI_LIMIT = 100
BULK_LIMIT = 500
DISABLE_MULTI = False
DISABLE_SEED = False
DISABLE_SEEDR = False
DISABLE_FF_MODE = False
DISABLE_PLUGINS = False

# Telegraph
AUTHOR_NAME = "WZML-X"
AUTHOR_URL = "https://t.me/WZML_X"

# Task Limits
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

# Insta video downloader api
INSTADL_API = ""

# Nzb search
HYDRA_IP = ""
HYDRA_API_KEY = ""

# Media Search
IMDB_TEMPLATE = """<b>Title: </b> {title} [{year}]
<b>Also Known As:</b> {aka}
<b>Rating ⭐️:</b> <i>{rating}</i>
<b>Release Info: </b> <a href="{url_releaseinfo}">{release_date}</a>
<b>Genre: </b>{genres}
<b>IMDb URL:</b> {url}
<b>Language: </b>{languages}
<b>Country of Origin : </b> {countries}

<b>Story Line: </b><code>{plot}</code>

<a href="{url_cast}">Read More ...</a>"""

# Task Tools
FORCE_SUB_IDS = ""
MEDIA_STORE = True
# Delete original command/source messages only after successful task completion.
DELETE_LINKS = False
CLEAN_LOG_MSG = False

# Limiters
BOT_MAX_TASKS = 0
USER_MAX_TASKS = 0
USER_TIME_INTERVAL = 0
VERIFY_TIMEOUT = 0
LOGIN_PASS = ""

# Bot Settings
BOT_PM = False
PRIVATE_OUTPUT = False
COLORED_BTNS = True
SET_COMMANDS = True
TIMEZONE = "Asia/Kolkata"

# GDrive Tools
GDRIVE_ID = ""
GD_DESP = "Uploaded with WZ Bot"
IS_TEAM_DRIVE = False
STOP_DUPLICATE = False
STOP_DUPLICATE_MIN_SIZE = 0  # Minimum size in MB to enforce stop duplicate check (0 = check all sizes, e.g. 100 to skip < 100MB)
INDEX_URL = ""

# YT Tools
YT_DESP = "Uploaded to YouTube by WZML-X bot"
YT_TAGS = ["telegram", "bot", "youtube"]  # or as a comma-separated string
YT_CATEGORY_ID = 22
YT_PRIVACY_STATUS = "unlisted"

# Rclone
RCLONE_PATH = ""
RCLONE_FLAGS = ""
RCLONE_SERVE_URL = ""
RCLONE_USE_REMOTE_PREFIX = True
SHOW_CLOUD_LINK = True
RCLONE_SERVE_PORT = 0
RCLONE_SERVE_USER = ""
RCLONE_SERVE_PASS = ""

# For rclone list module
RCLONE_REMOTE = ""
REMOTE_BASE_PATH = ""

# JDownloader
JD_EMAIL = ""
JD_PASS = ""

# Seedr (magnet mirroring via seedr.cc)
SEEDR_EMAIL = ""
SEEDR_PASSWORD = ""
# Delete the folder from Seedr after the files are downloaded locally. Default: False
SEEDR_DELETE_FOLDER = False

# Sabnzbd
USENET_SERVERS = [
    {
        "name": "main",
        "host": "",
        "port": 563,
        "timeout": 60,
        "username": "",
        "password": "",
        "connections": 8,
        "ssl": 1,
        "ssl_verify": 2,
        "ssl_ciphers": "",
        "enable": 1,
        "required": 0,
        "optional": 0,
        "retention": 0,
        "send_group": 0,
        "priority": 0,
    }
]

# Update
UPSTREAM_REPO = ""
UPSTREAM_BRANCH = "master"
UPDATE_PKGS = True

# Leech
LEECH_SPLIT_SIZE = 0
AS_DOCUMENT = False
AUTO_LEECH = False
AUTO_LEECH_CHATS = ""
AUTO_LEECH_MAX_LINKS = 10
EQUAL_SPLITS = False
MEDIA_SPLIT = True
MEDIA_GROUP = False
PHOTO_ALBUM_SIZE = 0  # 0 = off; 2-10 = photos per album (independent of MEDIA_GROUP)
USER_TRANSMISSION = True
HYBRID_LEECH = True
LEECH_PREFIX = ""
LEECH_SUFFIX = ""
LEECH_FONT = ""
LEECH_CAPTION = ""
SMART_AUTORENAME = False
THUMBNAIL_LAYOUT = ""
TMDB_ACCESS_TOKEN = ""

# Log Channels
LEECH_DUMP_CHAT = ""
# Dedicated Auto Cycle group/channel, optionally "-1001234567890|123". Empty disables -ac.
AUTO_CYCLE_DUMP_CHAT = ""
# Optional overlapping batches; ready-time FIFO and all queue caps.
AUTO_CYCLE_PIPELINE = False
ENFORCE_GLOBAL_DUMP = True
LINKS_LOG_ID = ""
MIRROR_LOG_ID = ""

# qBittorrent/Aria2c
TORRENT_TIMEOUT = 0
BASE_URL = ""
BASE_URL_PORT = 0
WEB_PINCODE = True

# Queueing system
# A positive QUEUE_ALL overrides both separate limits. Zero means unlimited for that queue.
# Preserve submission order through conversion and upload. Use QUEUE_UPLOAD = 1
# and QUEUE_ALL = 0 for sequential uploads with parallel downloads.
QUEUE_FCFS = False
QUEUE_ALL = 0
QUEUE_DOWNLOAD = 0
QUEUE_UPLOAD = 0

# RSS
RSS_DELAY = 600
RSS_CHAT = ""
RSS_SIZE_LIMIT = 0

# Torrent Search
SEARCH_API_LINK = ""
SEARCH_LIMIT = 0
SEARCH_PLUGINS = [
    "https://raw.githubusercontent.com/qbittorrent/search-plugins/master/nova3/engines/piratebay.py",
    "https://raw.githubusercontent.com/qbittorrent/search-plugins/master/nova3/engines/limetorrents.py",
    "https://raw.githubusercontent.com/qbittorrent/search-plugins/master/nova3/engines/torlock.py",
    "https://raw.githubusercontent.com/qbittorrent/search-plugins/master/nova3/engines/torrentscsv.py",
    "https://raw.githubusercontent.com/qbittorrent/search-plugins/master/nova3/engines/eztv.py",
    "https://raw.githubusercontent.com/qbittorrent/search-plugins/master/nova3/engines/torrentproject.py",
    "https://raw.githubusercontent.com/MaurizioRicci/qBittorrent_search_engines/master/kickass_torrent.py",
    "https://raw.githubusercontent.com/MaurizioRicci/qBittorrent_search_engines/master/yts_am.py",
    "https://raw.githubusercontent.com/MadeOfMagicAndWires/qBit-plugins/master/engines/linuxtracker.py",
    "https://raw.githubusercontent.com/MadeOfMagicAndWires/qBit-plugins/master/engines/nyaasi.py",
    "https://raw.githubusercontent.com/LightDestory/qBittorrent-Search-Plugins/master/src/engines/ettv.py",
    "https://raw.githubusercontent.com/LightDestory/qBittorrent-Search-Plugins/master/src/engines/glotorrents.py",
    "https://raw.githubusercontent.com/LightDestory/qBittorrent-Search-Plugins/master/src/engines/thepiratebay.py",
    "https://raw.githubusercontent.com/v1k45/1337x-qBittorrent-search-plugin/master/leetx.py",
    "https://raw.githubusercontent.com/nindogo/qbtSearchScripts/master/magnetdl.py",
    "https://raw.githubusercontent.com/msagca/qbittorrent_plugins/main/uniondht.py",
    "https://raw.githubusercontent.com/khensolomon/leyts/master/yts.py",
]
