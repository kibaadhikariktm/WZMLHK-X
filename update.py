
from sys import exit
from importlib import import_module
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
from pymongo.mongo_client import MongoClient
from pymongo.server_api import ServerApi
from subprocess import run as srun, CalledProcessError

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
    settings = import_module("config")
    config_file = {
        key: value.strip() if isinstance(value, str) else value
        for key, value in vars(settings).items()
        if not key.startswith("__")
    }
except ModuleNotFoundError:
    log_info("Config.py file is not Added! Checking ENVs..")
    config_file = {}

env_updates = {
    key: value.strip() if isinstance(value, str) else value
    for key, value in environ.items()
    if key in var_list
}

if env_updates:
    log_info("Config data is updated with ENVs!")
    config_file.update(env_updates)

BOT_TOKEN = config_file.get("BOT_TOKEN", "")

if not BOT_TOKEN:
    log_error("BOT_TOKEN variable is missing! Exiting now")
    exit(1)

BOT_ID = BOT_TOKEN.split(":", 1)[0]

if DATABASE_URL := config_file.get("DATABASE_URL", "").strip():
    try:
        conn = MongoClient(DATABASE_URL, server_api=ServerApi("1"))
        db = conn.wzmlx

        old_config = db.settings.deployConfig.find_one(
            {"_id": BOT_ID}, {"_id": 0}
        )
        config_dict = db.settings.config.find_one({"_id": BOT_ID})

        if (
            old_config is not None and old_config == config_file
            or old_config is None
        ) and config_dict is not None:
            config_file["UPSTREAM_REPO"] = config_dict["UPSTREAM_REPO"]
            config_file["UPSTREAM_BRANCH"] = config_dict.get(
                "UPSTREAM_BRANCH", "wzv3"
            )
            config_file["UPDATE_PKGS"] = config_dict.get(
                "UPDATE_PKGS", True
            )

        conn.close()

    except Exception as e:
        log_error(f"Database ERROR: {e}")

UPSTREAM_REPO = config_file.get("UPSTREAM_REPO", "").strip()
UPSTREAM_BRANCH = (
    config_file.get("UPSTREAM_BRANCH", "").strip() or "wzv3"
)

if UPSTREAM_REPO:
    try:
        log_info("Starting Git repository update...")

        if path.exists(".git"):
            srun(["rm", "-rf", ".git"], check=True)

        commands = [
            ["git", "init", "-q"],
            [
                "git", "config", "--global", "user.email",
                "105407900+SilentDemonSD@users.noreply.github.com",
            ],
            [
                "git", "config", "--global", "user.name",
                "SilentDemonSD",
            ],
            ["git", "add", "."],
            ["git", "commit", "-sm", "update", "-q"],
            ["git", "remote", "add", "origin", UPSTREAM_REPO],
            ["git", "fetch", "origin", "-q"],
            [
                "git", "reset", "--hard", "-q",
                f"origin/{UPSTREAM_BRANCH}",
            ],
        ]

        for command in commands:
            srun(
                command,
                check=True,
                capture_output=True,
                text=True,
            )

        repo = UPSTREAM_REPO.rstrip("/").split("/")
        if len(repo) >= 2:
            UPSTREAM_REPO = (
                f"https://github.com/{repo[-2]}/"
                f"{repo[-1].removesuffix('.git')}"
            )

        log_info("Successfully updated with Latest Updates !")

    except CalledProcessError as e:
        log_error(f"Git update failed! Exit code: {e.returncode}")

        if e.stderr:
            log_error(e.stderr.strip())

    except Exception as e:
        log_error(f"Git update ERROR: {e}")

    log_info(
        f"UPSTREAM_REPO: {UPSTREAM_REPO} | "
        f"UPSTREAM_BRANCH: {UPSTREAM_BRANCH}"
    )

else:
    log_info("UPSTREAM_REPO is empty. Skipping Git fetch/update.")

UPDATE_PKGS = config_file.get("UPDATE_PKGS", True)

if isinstance(UPDATE_PKGS, str):
    UPDATE_PKGS = UPDATE_PKGS.strip().lower() in (
        "true", "1", "yes", "on"
    )

if UPDATE_PKGS:
    try:
        srun(
            ["uv", "pip", "install", "-U", "-r", "requirements.txt"],
            check=True,
        )
        log_info("Successfully Updated all the Packages !")

    except CalledProcessError as e:
        log_error(
            f"Package update failed! Exit code: {e.returncode}"
        )

    except Exception as e:
        log_error(f"Package update ERROR: {e}")

else:
    log_info("UPDATE_PKGS is False. Skipping package updates.")
