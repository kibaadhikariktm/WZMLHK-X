from asyncio import create_subprocess_exec, create_subprocess_shell, sleep, wait_for
from importlib import import_module
from os import environ, getcwd, path as ospath

from aiofiles import open as aiopen
from aiofiles.os import makedirs, remove, path as aiopath
from aioshutil import rmtree
from pymongo.errors import PyMongoError

from deployment_config import (
    DB_ATTEMPTS, DB_RETRY_DELAY, DB_TIMEOUT, MODE_KEY, saved_values,
)


from .. import (
    LOGGER,
    aria2_options,
    auth_chats,
    drives_ids,
    drives_names,
    index_urls,
    shortener_dict,
    var_list,
    user_data,
    excluded_extensions,
    blacklisted_keywords,
    nzb_options,
    qbit_options,
    rss_dict,
    sabnzbd_client,
    sudo_users,
)
from ..helper.ext_utils.db_handler import database
from .config_manager import Config, BinConfig
from .tg_client import TgClient
from .torrent_manager import TorrentManager


async def update_qb_options():
    LOGGER.info("Get qBittorrent options from server")
    if not TorrentManager.qbittorrent:
        return
    if not qbit_options:
        opt = await TorrentManager.qbittorrent.app.preferences()
        qbit_options.update(opt)
        qbit_options.pop("listen_port", None)
        for k in list(qbit_options.keys()):
            if k.startswith("rss"):
                del qbit_options[k]
        qbit_options["web_ui_password"] = "admin1"
        await TorrentManager.qbittorrent.app.set_preferences(
            {"web_ui_password": "admin1"}
        )
    else:
        if qbit_options.get("web_ui_password") == "admin":
            qbit_options["web_ui_password"] = "admin1"
        await TorrentManager.qbittorrent.app.set_preferences(qbit_options)


async def update_aria2_options():
    LOGGER.info("Get aria2 options from server")
    if not aria2_options:
        op = await TorrentManager.aria2.getGlobalOption()
        aria2_options.update(op)
    else:
        await TorrentManager.aria2.changeGlobalOption(aria2_options)


async def update_nzb_options():
    if Config.USENET_SERVERS:
        LOGGER.info("Get SABnzbd options from server")
        for attempt in range(5):
            try:
                no = (await wait_for(sabnzbd_client.get_config(), 5))["config"]["misc"]
                nzb_options.update(no)
            except Exception:
                if attempt == 4:
                    LOGGER.warning("SABnzbd unavailable, continuing startup")
                    return
                await sleep(0.5)
                continue
            break


async def _load_mongodb_config(bot_id):
    """Bound configuration reads; never start with sample settings on failure."""
    for attempt in range(1, DB_ATTEMPTS + 1):
        try:
            await wait_for(database.connect(), DB_TIMEOUT)
            if database.db is None:
                raise ConnectionError("MongoDB connection unavailable")
            document = await wait_for(
                database.db.settings.config.find_one({"_id": bot_id}, {"_id": 0}),
                DB_TIMEOUT,
            )
        except (PyMongoError, TimeoutError, ConnectionError, OSError) as exc:
            LOGGER.warning(
                "MongoDB config read failed (%s/%s): %s",
                attempt, DB_ATTEMPTS, type(exc).__name__,
            )
            if attempt == DB_ATTEMPTS:
                raise RuntimeError("USE_MONGODB_CONFIG: unable to read saved configuration") from None
            await sleep(DB_RETRY_DELAY)
        else:
            Config.load_dict(saved_values(document))
            LOGGER.info("MongoDB configuration loaded; deployment identity and BASE_URL retained")
            return


async def _load_legacy_config(BOT_ID):
    try:
        settings = import_module("config")
        config_file = {
            key: value.strip() if isinstance(value, str) else value
            for key, value in vars(settings).items()
            if not key.startswith("__")
        }
    except ModuleNotFoundError:
        config_file = {}
    config_file.update(
        {
            key: value.strip() if isinstance(value, str) else value
            for key, value in environ.items()
            if key in var_list
        }
    )

    config_file.pop(MODE_KEY, None)
    config_file.pop("AUTO_UPDATE", None)
    old_config = await database.db.settings.deployConfig.find_one(
        {"_id": BOT_ID}, {"_id": 0}
    )
    if old_config is not None:
        old_config.pop(MODE_KEY, None)
        old_config.pop("AUTO_UPDATE", None)
    if old_config is None:
        await database.db.settings.deployConfig.replace_one(
            {"_id": BOT_ID}, config_file, upsert=True
        )
    if old_config and old_config != config_file:
        LOGGER.info("Saving.. Deploy Config imported from Bot")
        await database.db.settings.deployConfig.replace_one(
            {"_id": BOT_ID}, config_file, upsert=True
        )
        config_dict = (
            await database.db.settings.config.find_one({"_id": BOT_ID}, {"_id": 0})
            or {}
        )
        config_dict.update(config_file)
        if config_dict:
            Config.load_dict(config_dict)
    else:
        LOGGER.info("Updating.. Saved Config imported from MongoDB")
        config_dict = await database.db.settings.config.find_one(
            {"_id": BOT_ID}, {"_id": 0}
        )
        if config_dict:
            Config.load_dict(config_dict)


async def load_settings():
    if not Config.DATABASE_URL:
        return
    BOT_ID = Config.BOT_TOKEN.split(":", 1)[0]
    if Config.USE_MONGODB_CONFIG:
        await _load_mongodb_config(BOT_ID)
    else:
        for p in ["thumbnails", "tokens", "rclone"]:
            if await aiopath.exists(p):
                await rmtree(p, ignore_errors=True)
        await database.connect()
        if database.db is not None:
            await _load_legacy_config(BOT_ID)
    if database.db is not None:
        if Config.USE_MONGODB_CONFIG:
            for p in ["thumbnails", "tokens", "rclone"]:
                if await aiopath.exists(p):
                    await rmtree(p, ignore_errors=True)

        if pf_dict := await database.db.settings.files.find_one(
            {"_id": BOT_ID}, {"_id": 0}
        ):
            for key, value in pf_dict.items():
                if value:
                    file_ = key.replace("__", ".")
                    if Config.USE_MONGODB_CONFIG and ospath.abspath(file_) == ospath.abspath("config.py"):
                        continue  # Keep the actual deployment file on disk.
                    async with aiopen(file_, "wb+") as f:
                        await f.write(value)

        if a2c_options := await database.db.settings.aria2c.find_one(
            {"_id": BOT_ID}, {"_id": 0}
        ):
            aria2_options.update(a2c_options)

        if not Config.DISABLE_TORRENTS:
            if qbit_opt := await database.db.settings.qbittorrent.find_one(
                {"_id": BOT_ID}, {"_id": 0}
            ):
                qbit_options.update(qbit_opt)

        if nzb_opt := await database.db.settings.nzb.find_one(
            {"_id": BOT_ID}, {"_id": 0}
        ):
            if await aiopath.exists("sabnzbd/SABnzbd.ini.bak"):
                await remove("sabnzbd/SABnzbd.ini.bak")
            ((key, value),) = nzb_opt.items()
            file_ = key.replace("__", ".")
            async with aiopen(f"sabnzbd/{file_}", "wb+") as f:
                await f.write(value)
            LOGGER.info("Loaded.. Sabnzbd Data from MongoDB")

        if await database.db.users[BOT_ID].find_one():
            rows = database.db.users[BOT_ID].find({})
            async for row in rows:
                uid = row["_id"]
                del row["_id"]
                paths = {
                    "THUMBNAIL": f"thumbnails/{uid}.jpg",
                    "RCLONE_CONFIG": f"rclone/{uid}.conf",
                    "TOKEN_PICKLE": f"tokens/{uid}.pickle",
                    "USER_COOKIE_FILE": f"cookies/{uid}/cookies.txt",
                }

                async def save_file(file_path, content):
                    dir_path = ospath.dirname(file_path)
                    if not await aiopath.exists(dir_path):
                        await makedirs(dir_path)
                    if file_path.startswith("cookies/") and file_path.endswith(".txt"):
                        async with aiopen(file_path, "wb") as f:
                            if isinstance(content, str):
                                content = content.encode("utf-8")
                            await f.write(content)
                    else:
                        async with aiopen(file_path, "wb+") as f:
                            if isinstance(content, str):
                                content = content.encode("utf-8")
                            await f.write(content)

                for key, path in paths.items():
                    if row.get(key):
                        await save_file(path, row[key])
                        row[key] = path
                user_data[uid] = row
            LOGGER.info("Users Data has been imported from MongoDB")

        if await database.db.rss[BOT_ID].find_one():
            rows = database.db.rss[BOT_ID].find({})
            async for row in rows:
                user_id = row["_id"]
                del row["_id"]
                rss_dict[user_id] = row
            LOGGER.info("RSS data has been imported from MongoDB")


async def save_settings():
    if database.db is None:
        return
    config_file = Config.persisted_values()
    await database.db.settings.config.update_one(
        {"_id": TgClient.ID}, {"$set": config_file}, upsert=True
    )
    if await database.db.settings.aria2c.find_one({"_id": TgClient.ID}) is None:
        await database.db.settings.aria2c.update_one(
            {"_id": TgClient.ID}, {"$set": aria2_options}, upsert=True
        )
    if await database.db.settings.qbittorrent.find_one({"_id": TgClient.ID}) is None:
        await database.save_qbit_settings()
    if await database.db.settings.nzb.find_one({"_id": TgClient.ID}) is None:
        async with aiopen("sabnzbd/SABnzbd.ini", "rb+") as pf:
            nzb_conf = await pf.read()
        await database.db.settings.nzb.update_one(
            {"_id": TgClient.ID}, {"$set": {"SABnzbd__ini": nzb_conf}}, upsert=True
        )


async def update_variables():
    if (
        Config.LEECH_SPLIT_SIZE > TgClient.MAX_SPLIT_SIZE
        or Config.LEECH_SPLIT_SIZE == 2097152000
        or not Config.LEECH_SPLIT_SIZE
    ):
        Config.LEECH_SPLIT_SIZE = TgClient.MAX_SPLIT_SIZE

    Config.HYBRID_LEECH = bool(Config.HYBRID_LEECH and TgClient.IS_PREMIUM_USER)
    Config.USER_TRANSMISSION = bool(
        Config.USER_TRANSMISSION and TgClient.IS_PREMIUM_USER
    )

    if Config.AUTHORIZED_CHATS:
        aid = Config.AUTHORIZED_CHATS.split()
        for id_ in aid:
            chat_id, *thread_ids = id_.split("|")
            chat_id = int(chat_id.strip())
            if thread_ids:
                thread_ids = list(map(lambda x: int(x.strip()), thread_ids))
                auth_chats[chat_id] = thread_ids
            else:
                auth_chats[chat_id] = []

    if Config.SUDO_USERS:
        aid = Config.SUDO_USERS.split()
        for id_ in aid:
            sudo_users.append(int(id_.strip()))

    from ..helper.ext_utils.file_filters import extensions, words
    excluded_extensions[:] = extensions(["aria2", "!qB"] + extensions(Config.EXCLUDED_EXTENSIONS))
    blacklisted_keywords[:] = words(Config.BLACKLISTED_KEYWORDS)


    if Config.GDRIVE_ID:
        drives_names.append("Main")
        drives_ids.append(Config.GDRIVE_ID)
        index_urls.append(Config.INDEX_URL)

    if not Config.IMDB_TEMPLATE:
        Config.IMDB_TEMPLATE = """
<b>Title: </b> {title} [{year}]
<b>Also Known As:</b> {aka}
<b>Rating ⭐️:</b> <i>{rating}</i>
<b>Release Info: </b> <a href="{url_releaseinfo}">{release_date}</a>
<b>Genre: </b>{genres}
<b>IMDb URL:</b> {url}
<b>Language: </b>{languages}
<b>Country of Origin : </b> {countries}

<b>Story Line: </b><code>{plot}</code>

<a href="{url_cast}">Read More ...</a>"""

    if await aiopath.exists("list_drives.txt"):
        async with aiopen("list_drives.txt", "r+") as f:
            lines = await f.readlines()
            for line in lines:
                temp = line.split()
                drives_ids.append(temp[1])
                drives_names.append(temp[0].replace("_", " "))
                if len(temp) > 2:
                    index_urls.append(temp[2])
                else:
                    index_urls.append("")

    if await aiopath.exists("shortener.txt"):
        async with aiopen("shortener.txt", "r+") as f:
            lines = await f.readlines()
            for line in lines:
                temp = line.strip().split()
                if len(temp) == 2:
                    shortener_dict[temp[0]] = temp[1]


async def load_configurations():
    if not await aiopath.exists(".netrc"):
        async with aiopen(".netrc", "w"):
            pass

    LOGGER.info("Launching Aria2 and configured auxiliary services")
    launch_status = await (
        await create_subprocess_shell(
            f"chmod 600 .netrc && cp .netrc /root/.netrc && chmod +x setpkgs.sh && ./setpkgs.sh {BinConfig.ARIA2_NAME} {BinConfig.SABNZBD_NAME}"
        )
    ).wait()
    if launch_status:
        LOGGER.warning("Download service launcher exited with status %s; checking API readiness", launch_status)

    if not Config.DISABLE_TORRENTS:
        LOGGER.info("Launching qBittorrent (%s)", BinConfig.QBIT_NAME)
        process = await create_subprocess_exec(BinConfig.QBIT_NAME, "-d", f"--profile={getcwd()}")
        exit_code = await process.wait()
        if exit_code:
            LOGGER.warning("qBittorrent launcher exited with status %s; checking API readiness", exit_code)
        else:
            LOGGER.info("qBittorrent launcher finished; waiting for local API readiness")
    from .web_service import start_web
    if not environ.get("PORT"):
        await start_web()

    if await aiopath.exists("cfg.zip"):
        if await aiopath.exists("/JDownloader/cfg"):
            await rmtree("/JDownloader/cfg", ignore_errors=True)
        await (
            await create_subprocess_exec("7z", "x", "cfg.zip", "-o/JDownloader")
        ).wait()

    if await aiopath.exists("accounts.zip"):
        if await aiopath.exists("accounts"):
            await rmtree("accounts")
        await (
            await create_subprocess_exec(
                "7z", "x", "-o.", "-aoa", "accounts.zip", "accounts/*.json"
            )
        ).wait()
        await (await create_subprocess_exec("chmod", "-R", "777", "accounts")).wait()
        await remove("accounts.zip")

    if not await aiopath.exists("accounts"):
        Config.USE_SERVICE_ACCOUNTS = False

    await TorrentManager.initiate()

    if Config.DISABLE_TORRENTS:
        LOGGER.info("Torrents are disabled. Skipping qBittorrent initialization.")
    else:
        try:
            await TorrentManager.qbittorrent.app.set_preferences(qbit_options)
        except Exception as e:
            LOGGER.error(f"Failed to configure qBittorrent: {e}")
