
from sys import exit
from logging import (
    FileHandler,
    INFO,
    basicConfig,
    error as log_error,
    info as log_info,
    getLogger,
    ERROR,
)
from os import path, remove, environ
from pathlib import Path
from time import sleep
from pymongo.mongo_client import MongoClient
from pymongo.server_api import ServerApi
from pymongo.errors import PyMongoError
from runtime_update import update_release, RECOVERABLE, DISABLED

from deployment_config import (
    DB_ATTEMPTS, DB_RETRY_DELAY, DB_TIMEOUT, MODE_KEY,
    auto_update_enabled, deployment_values, mongo_mode, saved_values, read_local_config,
)

getLogger("pymongo").setLevel(ERROR)

var_list = [
    "BOT_TOKEN",
    "TELEGRAM_API",
    "TELEGRAM_HASH",
    "OWNER_ID",
    "DATABASE_URL",
    "BASE_URL",
    "UPSTREAM_REPO",
    "UPSTREAM_BRANCH",
    "UPDATE_PKGS",
    "LOG_ARCHIVE_ENABLED",
    "LOG_ARCHIVE_INTERVAL",
    "LOG_ARCHIVE_RETENTION_HOURS",
]

if path.exists("log.txt"):
    with open("log.txt", "r+") as f:
        f.truncate(0)

if path.exists("rlog.txt"):
    remove("rlog.txt")

basicConfig(
    format="[%(asctime)s] [%(levelname)s] - %(message)s",
    datefmt="%d-%b-%y %I:%M:%S %p",
    handlers=[FileHandler("log.txt"), __import__("logging").StreamHandler()],
    level=INFO,
)

try:
    config_file = read_local_config()
except Exception as exc:
    log_error("Cannot read deployment configuration (%s)", type(exc).__name__)
    exit(1)
config_file.pop("AUTO_UPDATE", None)  # Only the saved bot setting controls this switch.
if not config_file:
    log_info("Config.py file is not added; checking environment.")

env_updates = {
    key: value.strip() if isinstance(value, str) else value
    for key, value in environ.items()
    if key in var_list
}

try:
    use_mongodb = mongo_mode(config_file)
except ValueError as exc:
    log_error(str(exc))
    exit(1)
if use_mongodb:
    try:
        config_file = deployment_values(config_file)
    except ValueError as exc:
        log_error(str(exc))
        exit(1)
else:
    config_file.pop(MODE_KEY, None)

if env_updates and not use_mongodb:
    log_info("Config data is updated with ENVs!")
    config_file.update(env_updates)

BOT_TOKEN = config_file.get("BOT_TOKEN", "")

if not BOT_TOKEN:
    log_error("BOT_TOKEN variable is missing! Exiting now")
    exit(1)

BOT_ID = BOT_TOKEN.split(":", 1)[0]
auto_update = True

def read_mongodb_update_config(database_url, bot_id):
    for attempt in range(1, DB_ATTEMPTS + 1):
        try:
            with MongoClient(
                database_url, server_api=ServerApi("1"),
                serverSelectionTimeoutMS=DB_TIMEOUT * 1000,
                timeoutMS=DB_TIMEOUT * 1000,
            ) as conn:
                document = conn.wzmlx.settings.config.find_one(
                    {"_id": bot_id}, {"_id": 0}
                )
        except (PyMongoError, TimeoutError, ConnectionError, OSError) as exc:
            log_error(
                f"MongoDB config read failed ({attempt}/{DB_ATTEMPTS}): {type(exc).__name__}"
            )
            if attempt == DB_ATTEMPTS:
                raise RuntimeError("USE_MONGODB_CONFIG: unable to read saved configuration") from None
            sleep(DB_RETRY_DELAY)
        else:
            return saved_values(document)


if use_mongodb:
    try:
        saved = read_mongodb_update_config(config_file["DATABASE_URL"], BOT_ID)
    except (ValueError, RuntimeError) as exc:
        log_error(str(exc))
        exit(1)
    auto_update = auto_update_enabled(saved.get("AUTO_UPDATE", True))
    config_file.update({
        "UPSTREAM_REPO": saved.get("UPSTREAM_REPO", ""),
        "UPSTREAM_BRANCH": saved.get("UPSTREAM_BRANCH", "master"),
        "UPDATE_PKGS": saved.get("UPDATE_PKGS", True),
    })
    log_info("MongoDB startup update settings loaded")
elif DATABASE_URL := config_file.get("DATABASE_URL", "").strip():
    try:
        with MongoClient(DATABASE_URL, server_api=ServerApi("1"),
                         serverSelectionTimeoutMS=DB_TIMEOUT * 1000,
                         timeoutMS=DB_TIMEOUT * 1000) as conn:
            db = conn.wzmlx
            old_config = db.settings.deployConfig.find_one(
                {"_id": BOT_ID}, {"_id": 0}
            )
            if old_config is not None:
                old_config.pop(MODE_KEY, None)
                old_config.pop("AUTO_UPDATE", None)
            config_dict = db.settings.config.find_one({"_id": BOT_ID})
            if config_dict is not None:
                # Preserve the bot-managed switch even when other deployment config changes.
                auto_update = auto_update_enabled(config_dict.get("AUTO_UPDATE", True))
            if (not old_config or old_config == config_file) and config_dict is not None:
                for key in ("UPSTREAM_REPO", "UPSTREAM_BRANCH", "UPDATE_PKGS"):
                    if key in config_dict:
                        config_file[key] = config_dict[key]
    except Exception as exc:
        # Do not fall back to possibly stale local upstream credentials.
        log_error("Database update settings unavailable (%s); retaining release", type(exc).__name__)
        exit(RECOVERABLE)

if not auto_update:
    log_info("Runtime updates disabled by bot settings (AUTO_UPDATE=False)")
    exit(DISABLED)

UPSTREAM_REPO = config_file.get("UPSTREAM_REPO", "").strip()
UPSTREAM_BRANCH = (
    config_file.get("UPSTREAM_BRANCH", "").strip() or "wzv3"
)

UPDATE_PKGS = config_file.get("UPDATE_PKGS", True)
if isinstance(UPDATE_PKGS, str):
    UPDATE_PKGS = UPDATE_PKGS.strip().lower() in ("true", "1", "yes", "on")

exit(update_release(Path.cwd(), UPSTREAM_REPO, UPSTREAM_BRANCH, UPDATE_PKGS, use_mongodb))
