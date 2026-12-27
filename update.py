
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
from pathlib import Path
from time import sleep
from pymongo.mongo_client import MongoClient
from pymongo.server_api import ServerApi
from pymongo.errors import PyMongoError
from subprocess import run as srun, CalledProcessError

from deployment_config import (
    DB_ATTEMPTS, DB_RETRY_DELAY, DB_TIMEOUT, MODE_KEY,
    deployment_values, mongo_mode, saved_values,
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
    config_file.update({
        "UPSTREAM_REPO": saved.get("UPSTREAM_REPO", ""),
        "UPSTREAM_BRANCH": saved.get("UPSTREAM_BRANCH", "master"),
        "UPDATE_PKGS": saved.get("UPDATE_PKGS", True),
    })
    log_info("MongoDB startup update settings loaded")
elif DATABASE_URL := config_file.get("DATABASE_URL", "").strip():
    try:
        conn = MongoClient(DATABASE_URL, server_api=ServerApi("1"))
        db = conn.wzmlx

        old_config = db.settings.deployConfig.find_one(
            {"_id": BOT_ID}, {"_id": 0}
        )
        if old_config is not None:
            old_config.pop(MODE_KEY, None)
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
    deployment_file = Path("config.py")
    had_deployment_file = use_mongodb and deployment_file.is_file()
    deployment_bytes = deployment_file.read_bytes() if had_deployment_file else None
    deployment_permissions = deployment_file.stat().st_mode & 0o777 if had_deployment_file else None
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
            # The local restart notification must survive the temporary
            # commit and hard reset, even with an older .gitignore.
            ["git", "rm", "--cached", "--ignore-unmatch", "--",
             ".restartmsg", ".restartmsg.tmp"],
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
                timeout=45,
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

    finally:
        if use_mongodb:
            # git reset --hard can replace even a deployment-supplied config.py.
            if had_deployment_file:
                if not deployment_file.is_file() or deployment_file.read_bytes() != deployment_bytes:
                    deployment_file.write_bytes(deployment_bytes)
                    deployment_file.chmod(deployment_permissions)
            elif deployment_file.exists():
                deployment_file.unlink()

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
            timeout=180,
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
