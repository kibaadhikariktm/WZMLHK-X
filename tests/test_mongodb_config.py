"""Offline tests of actual configuration and updater paths, with fake MongoDB."""
import ast
import asyncio
import importlib
import importlib.util
import logging
import os
import runpy
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deployment_config import (MODE_KEY, DEPLOYMENT_KEYS, mongo_mode, saved_values,
                               DB_ATTEMPTS, persistable_values)

LOCAL = dict(USE_MONGODB_CONFIG=True, BOT_TOKEN="123:local-secret",
             DATABASE_URL="mongodb://local", BASE_URL="https://new.example/",
             TORRENT_TIMEOUT=1, AUTO_CYCLE_DUMP_CHAT="wrong", UPDATE_PKGS=True,
             UPSTREAM_REPO="https://local.example/unwanted.git", QUEUE_ALL=10,
             TELEGRAM_API=444, KEEPALIVE_ENABLED=True, LOG_ARCHIVE_INTERVAL=60)
SAVED = dict(USE_MONGODB_CONFIG=False, BOT_TOKEN="999:stale-secret",
             DATABASE_URL="mongodb://old", BASE_URL="https://old.example",
             OWNER_ID=123, TELEGRAM_API=456, TELEGRAM_HASH="dummy-hash",
             TORRENT_TIMEOUT=600, AUTO_CYCLE_DUMP_CHAT="-10012|42",
             UPDATE_PKGS=False, UPSTREAM_REPO="", UPSTREAM_BRANCH="saved-branch",
             QUEUE_ALL=3, KEEPALIVE_ENABLED=False, LOG_ARCHIVE_INTERVAL=5,
             WEB_SINGLE_PROCESS=False)


def fresh_config():
    spec = importlib.util.spec_from_file_location("test_config", ROOT / "bot/core/config_manager.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Config


def source_functions(path, names, env):
    tree = ast.parse((ROOT / path).read_text())
    nodes = [node for node in tree.body if getattr(node, "name", None) in names]
    exec(compile(ast.Module(nodes, []), str(ROOT / path), "exec"), env)
    return env


def config_module(values):
    module = types.ModuleType("config")
    vars(module).update(values)
    return module


def load_config(values, overrides=None):
    c = fresh_config()
    with patch.dict(sys.modules, {"config": config_module(values)}), \
         patch.dict(os.environ, overrides or {}, clear=True):
        c.load()
    return c


class ConfigTests(unittest.TestCase):
    def test_mongo_values_win_except_identity(self):
        c = load_config(LOCAL, {"TORRENT_TIMEOUT": "12", "QUEUE_ALL": "99",
                                "TELEGRAM_API": "777"})
        c.load_dict(saved_values(SAVED))
        self.assertTrue(c.USE_MONGODB_CONFIG)
        self.assertEqual(c.BOT_TOKEN, LOCAL["BOT_TOKEN"])
        self.assertEqual(c.DATABASE_URL, LOCAL["DATABASE_URL"])
        self.assertEqual(c.BASE_URL, "https://new.example")
        for key in set(SAVED) - DEPLOYMENT_KEYS:
            self.assertEqual(c.get(key), SAVED[key], key)
        self.assertEqual(c.TORRENT_TIMEOUT, 600)
        self.assertEqual(c.get("WEB_SINGLE_PROCESS"), False)

    def test_auto_update_defaults_to_on_and_bot_saved_setting_wins(self):
        local = LOCAL | {MODE_KEY: False, "OWNER_ID": 123, "TELEGRAM_HASH": "hash", "AUTO_UPDATE": False}
        for source in (LOCAL, local):
            with self.subTest(mode=source[MODE_KEY]):
                c = load_config(source, {"AUTO_UPDATE": "false"})
                self.assertTrue(c.AUTO_UPDATE)
                c.load_dict(SAVED | {"AUTO_UPDATE": False})
                self.assertFalse(c.AUTO_UPDATE)
                self.assertFalse(c.persisted_values()["AUTO_UPDATE"])
                c.load_dict(SAVED | {"AUTO_UPDATE": "on"})
                self.assertTrue(c.AUTO_UPDATE)

    def test_env_precedence_only_for_deployment_keys(self):
        c = load_config(LOCAL, {"BASE_URL": "https://env.example/", "BOT_TOKEN": "321:another",
                                "DATABASE_URL": "mongodb://env", "LOG_ARCHIVE_INTERVAL": "10"})
        c.load_dict(SAVED)
        self.assertEqual(c.BOT_TOKEN, "321:another")
        self.assertEqual(c.DATABASE_URL, "mongodb://env")
        self.assertEqual(c.BASE_URL, "https://env.example")
        self.assertEqual(c.LOG_ARCHIVE_INTERVAL, 5)

    def test_minimal_config_and_blank_url(self):
        c = load_config({"BOT_TOKEN": "123:secret", "DATABASE_URL": "mongodb://local",
                         MODE_KEY: True})
        c.load_dict(SAVED)
        self.assertEqual(c.BASE_URL, "")
        self.assertEqual(c.TELEGRAM_API, 456)

    def test_new_optional_keys_use_class_defaults_not_local(self):
        c = load_config(LOCAL | {"QUEUE_DOWNLOAD": 99}, {"QUEUE_DOWNLOAD": "10"})
        c.load_dict(SAVED)
        self.assertEqual(c.QUEUE_DOWNLOAD, fresh_config().QUEUE_DOWNLOAD)

    def test_mode_off_and_db_cannot_activate(self):
        local = LOCAL | {"USE_MONGODB_CONFIG": False, "OWNER_ID": 1, "TELEGRAM_HASH": "abc"}
        c = load_config(local, {"TORRENT_TIMEOUT": "600"})
        self.assertFalse(c.USE_MONGODB_CONFIG)
        self.assertEqual(c.TORRENT_TIMEOUT, 600)
        c.load_dict(SAVED | {MODE_KEY: True})
        self.assertFalse(c.USE_MONGODB_CONFIG)
        self.assertEqual(c.BASE_URL, SAVED["BASE_URL"])

    def test_env_switch_and_boolean_validation(self):
        self.assertTrue(mongo_mode({}, {MODE_KEY: "true"}))
        self.assertFalse(mongo_mode(LOCAL, {MODE_KEY: "false"}))
        with self.assertRaisesRegex(ValueError, MODE_KEY):
            mongo_mode({MODE_KEY: "typo"}, {})

    def test_missing_bootstrap_credentials(self):
        for key in ("BOT_TOKEN", "DATABASE_URL"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                load_config(LOCAL | {key: ""})

    def test_missing_saved_config_or_credentials_fail(self):
        for document in (None, {}, {"OWNER_ID": 100}, SAVED | {"TELEGRAM_API": "0"}):
            with self.subTest(document=document is None), self.assertRaises(ValueError):
                saved_values(document)

    def test_serialization_and_deployment_read_only(self):
        c = load_config(LOCAL)
        c.load_dict(SAVED)
        c.set("TORRENT_TIMEOUT", "720")
        result = c.persisted_values()
        self.assertEqual(result["TORRENT_TIMEOUT"], 720)
        self.assertTrue(DEPLOYMENT_KEYS.isdisjoint(result))
        self.assertTrue(all(c.deployment_locked(k) for k in DEPLOYMENT_KEYS))
        self.assertEqual(persistable_values({"QUEUE_ALL": 5, "BASE_URL": "stale", MODE_KEY: False}, True),
                         {"QUEUE_ALL": 5})
        self.assertFalse(c.deployment_locked("TORRENT_TIMEOUT"))
        for key in DEPLOYMENT_KEYS:
            with self.assertRaisesRegex(ValueError, "deployment"):
                c.set(key, "wrong")

    def test_hot_reload_cannot_change_mode(self):
        c = load_config(LOCAL)
        c.load_dict(SAVED)
        with patch.dict(sys.modules, {"config": config_module(LOCAL)}), \
             patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "deployment"):
                c.load(deployment=False)
        self.assertEqual(c.TORRENT_TIMEOUT, 600)


class FakePyMongoError(Exception):
    pass


class Collection:
    def __init__(self, row=None):
        self.find_one = AsyncMock(return_value=row.copy() if isinstance(row, dict) else row)
        self.replace_one = AsyncMock()
        self.update_one = AsyncMock()


class StartupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.c = load_config(LOCAL)
        self.config = Collection(SAVED)
        self.deploy = Collection({"old": True})
        self.file = Collection({"config__py": b"old settings", "token__pickle": b"token"})
        self.empty = Collection()
        self.db = types.SimpleNamespace(settings=types.SimpleNamespace(
            config=self.config, deployConfig=self.deploy, files=self.file,
            aria2c=self.empty, qbittorrent=self.empty, nzb=self.empty),
            users={"123": self.empty}, rss={"123": self.empty})
        self.manager = types.SimpleNamespace(connect=AsyncMock(), db=self.db)
        self.written = {}
        owner = self
        class File:
            def __init__(self, name, mode): self.name = name
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def write(self, content): owner.written[self.name] = content
        self.env = source_functions("bot/core/startup.py",
            {"_load_mongodb_config", "_load_legacy_config", "load_settings", "save_settings"},
            dict(Config=self.c, database=self.manager, LOGGER=logging.getLogger("test-start"),
                 DB_ATTEMPTS=DB_ATTEMPTS, DB_TIMEOUT=.05, DB_RETRY_DELAY=0,
                 saved_values=saved_values, MODE_KEY=MODE_KEY, PyMongoError=FakePyMongoError,
                 wait_for=asyncio.wait_for, sleep=asyncio.sleep, ospath=os.path,
                 aiopath=types.SimpleNamespace(exists=AsyncMock(return_value=False)),
                 rmtree=AsyncMock(), aiopen=File, aria2_options={}, qbit_options={}, user_data={},
                 rss_dict={}, var_list=[], import_module=importlib.import_module, environ={}))
        self.env["TgClient"] = types.SimpleNamespace(ID="123")
        self.manager.save_qbit_settings = AsyncMock()

    async def test_startup_loads_only_correct_bot_and_keeps_files(self):
        await self.env["load_settings"]()
        self.config.find_one.assert_awaited_once_with({"_id": "123"}, {"_id": 0})
        self.deploy.find_one.assert_not_awaited()
        self.deploy.replace_one.assert_not_awaited()
        self.assertEqual(self.c.TORRENT_TIMEOUT, 600)
        self.assertEqual(self.written, {"token.pickle": b"token"})

    async def test_bounded_retries_then_success(self):
        self.config.find_one.side_effect = [FakePyMongoError(), FakePyMongoError(), SAVED]
        await self.env["_load_mongodb_config"]("123")
        self.assertEqual(self.config.find_one.await_count, 3)
        self.assertEqual(self.c.TORRENT_TIMEOUT, 600)

    async def test_read_timeout_fails_closed(self):
        async def never(*args):
            await asyncio.sleep(10)
        self.config.find_one.side_effect = never
        with self.assertRaisesRegex(RuntimeError, "unable to read"):
            await self.env["load_settings"]()
        self.assertEqual(self.config.find_one.await_count, 3)
        self.config.update_one.assert_not_awaited()
        self.deploy.replace_one.assert_not_awaited()
        self.file.find_one.assert_not_awaited()

    async def test_missing_record_stops_immediately(self):
        self.config.find_one.return_value = None
        with self.assertRaisesRegex(ValueError, "no saved configuration"):
            await self.env["load_settings"]()
        self.config.find_one.assert_awaited_once()
        self.file.find_one.assert_not_awaited()

    async def test_save_does_not_write_bootstrap_keys(self):
        await self.env["_load_mongodb_config"]("123")
        self.empty.find_one.return_value = {"existing": True}
        await self.env["save_settings"]()
        args, kwargs = self.config.update_one.call_args
        self.assertEqual(args[0], {"_id":"123"})
        self.assertTrue(DEPLOYMENT_KEYS.isdisjoint(args[1]["$set"]))
        self.assertEqual(args[1]["$set"]["TORRENT_TIMEOUT"], 600)
        self.assertTrue(kwargs["upsert"])

    async def test_legacy_change_merge(self):
        local = LOCAL | {MODE_KEY: False, "OWNER_ID": 123, "TELEGRAM_HASH": "hash"}
        self.env["Config"] = load_config(local)
        with patch.dict(sys.modules, {"config": config_module(local)}):
            await self.env["_load_legacy_config"]("123")
        self.assertEqual(self.env["Config"].TORRENT_TIMEOUT, 1)
        self.deploy.replace_one.assert_awaited_once()
        self.assertNotIn(MODE_KEY, self.deploy.replace_one.call_args.args[1])

    async def test_legacy_deployment_change_does_not_reset_auto_update(self):
        local = LOCAL | {MODE_KEY: False, "OWNER_ID": 123, "TELEGRAM_HASH": "hash",
                         "AUTO_UPDATE": True}
        self.config.find_one.return_value = SAVED | {"AUTO_UPDATE": False}
        self.env["Config"] = load_config(local)
        with patch.dict(sys.modules, {"config": config_module(local)}):
            await self.env["_load_legacy_config"]("123")
        self.assertFalse(self.env["Config"].AUTO_UPDATE)
        self.assertNotIn("AUTO_UPDATE", self.deploy.replace_one.call_args.args[1])

    async def test_legacy_unchanged_uses_saved_values(self):
        local = LOCAL | {MODE_KEY: False, "OWNER_ID": 123, "TELEGRAM_HASH": "hash"}
        self.env["Config"] = load_config(local)
        self.deploy.find_one.return_value = local.copy()  # Older snapshots may include the flag.
        with patch.dict(sys.modules, {"config": config_module(local)}):
            await self.env["_load_legacy_config"]("123")
        self.assertEqual(self.env["Config"].TORRENT_TIMEOUT, 600)
        self.deploy.replace_one.assert_not_awaited()


class PersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_db_manager_filters_deployment_keys(self):
        c = load_config(LOCAL)
        c.load_dict(SAVED)
        collection = Collection()
        env = source_functions("bot/helper/ext_utils/db_handler.py", {"DbManager"},
            dict(Config=c, TgClient=types.SimpleNamespace(ID="123"),
                 persistable_values=persistable_values, MODE_KEY=MODE_KEY))
        manager = env["DbManager"]()
        manager._return = False
        manager.db = types.SimpleNamespace(settings=types.SimpleNamespace(
            config=collection, deployConfig=collection, files=collection))
        await manager.update_config({"TORRENT_TIMEOUT": 600, MODE_KEY: False,
                                     "BASE_URL": "wrong", "BOT_TOKEN": "wrong"})
        collection.update_one.assert_awaited_once_with(
            {"_id":"123"}, {"$set":{"TORRENT_TIMEOUT":600}}, upsert=True)
        await manager.update_config({"DATABASE_URL":"wrong"})
        collection.update_one.assert_awaited_once()
        await manager.update_private_file("config.py")
        await manager.update_deploy_config()
        collection.replace_one.assert_not_awaited()
        collection.update_one.assert_awaited_once()

    async def test_db_manager_keeps_legacy_mutable_settings(self):
        c = load_config(LOCAL | {MODE_KEY: False, "OWNER_ID": 123, "TELEGRAM_HASH": "hash"})
        collection = Collection()
        env = source_functions("bot/helper/ext_utils/db_handler.py", {"DbManager"},
            dict(Config=c, TgClient=types.SimpleNamespace(ID="123"),
                 persistable_values=persistable_values, MODE_KEY=MODE_KEY))
        manager = env["DbManager"]()
        manager._return = False
        manager.db = types.SimpleNamespace(settings=types.SimpleNamespace(config=collection))
        await manager.update_config({"BASE_URL":"new", "TORRENT_TIMEOUT":600, MODE_KEY:True})
        collection.update_one.assert_awaited_once_with(
            {"_id":"123"}, {"$set":{"BASE_URL":"new", "TORRENT_TIMEOUT":600}}, upsert=True)


class UpdaterTests(unittest.TestCase):
    def run_updater(self, *, local=LOCAL, saved=SAVED, env=None,
                    config_exists=True, expected_exit=0, transient=0, snapshot=None):
        with tempfile.TemporaryDirectory() as directory:
            cwd = os.getcwd()
            os.chdir(directory)
            try:
                fp = Path("config.py")
                original = b"# deployment config\n"
                if config_exists:
                    fp.write_bytes(original)
                db_config = Mock()
                if transient:
                    db_config.find_one.side_effect = [FakePyMongoError()] * transient + [saved]
                else:
                    db_config.find_one.return_value = saved
                db = types.SimpleNamespace(settings=types.SimpleNamespace(
                    config=db_config, deployConfig=Mock()))
                db.settings.deployConfig.find_one.return_value = snapshot
                conn = Mock(wzmlx=db)
                conn.__enter__ = Mock(return_value=conn)
                conn.__exit__ = Mock(return_value=False)
                client = Mock(return_value=conn)
                # The transaction itself is exercised against real local Git
                # repositories in test_restart_update_policy.py.
                runner = Mock(return_value=0)
                modules = {"config":config_module(local),
                           "pymongo":types.ModuleType("pymongo"),
                           "pymongo.mongo_client":types.SimpleNamespace(MongoClient=client),
                           "pymongo.server_api":types.SimpleNamespace(ServerApi=Mock()),
                           "pymongo.errors":types.SimpleNamespace(PyMongoError=FakePyMongoError)}
                with patch.dict(sys.modules, modules), patch.dict(os.environ, env or {}, clear=True), \
                     patch("runtime_update.update_release", runner), patch("time.sleep"), \
                     patch("logging.basicConfig"), patch("logging.FileHandler", return_value=logging.NullHandler()):
                    with self.assertRaises(SystemExit) as cm:
                        runpy.run_path(str(ROOT / "update.py"))
                    self.assertEqual(cm.exception.code, expected_exit)
                if config_exists:
                    self.assertEqual(fp.read_bytes(), original)
                else:
                    self.assertFalse(fp.exists())
                return runner, db_config, db.settings.deployConfig, client
            finally:
                os.chdir(cwd)

    def test_db_disables_local_git_and_package_update(self):
        runner, config, deploy, client = self.run_updater()
        runner.assert_called_once()
        self.assertEqual(runner.call_args.args[1:], ("", "saved-branch", False, True))
        config.find_one.assert_called_once_with({"_id":"123"}, {"_id":0})
        deploy.find_one.assert_not_called()
        self.assertEqual(client.call_args.args[0], "mongodb://local")

    def test_disabled_saved_setting_skips_both_git_and_packages(self):
        for mode in (True, False):
            for snapshot in (None, {"changed": True}):
                with self.subTest(mode=mode, snapshot=snapshot):
                    saved = SAVED | {"AUTO_UPDATE": False, "UPSTREAM_REPO": "repo", "UPDATE_PKGS": True}
                    runner, *_ = self.run_updater(local=LOCAL | {MODE_KEY: mode, "AUTO_UPDATE": True},
                        saved=saved, env={"AUTO_UPDATE": "true", "WZ_RUNTIME_UPDATES": "1"},
                        expected_exit=11, snapshot=snapshot)
                    runner.assert_not_called()

    def test_reenabled_saved_setting_resumes_updates(self):
        saved = SAVED | {"AUTO_UPDATE": True, "UPSTREAM_REPO": "repo", "UPDATE_PKGS": False}
        runner, *_ = self.run_updater(local=LOCAL | {"AUTO_UPDATE": False}, saved=saved,
                                     env={"AUTO_UPDATE": "false"})
        self.assertEqual(runner.call_args.args[1:], ("repo", "saved-branch", False, True))

    def test_missing_auto_update_defaults_to_on(self):
        saved = SAVED | {"UPSTREAM_REPO": "repo", "UPDATE_PKGS": False}
        runner, *_ = self.run_updater(saved=saved)
        self.assertEqual(runner.call_args.args[1:], ("repo", "saved-branch", False, True))

    def test_invalid_saved_auto_update_never_enables_updates(self):
        runner, *_ = self.run_updater(saved=SAVED | {"AUTO_UPDATE": "invalid"}, expected_exit=11)
        runner.assert_not_called()

    def test_saved_upstream_and_package_policy(self):
        saved = SAVED | {"UPSTREAM_REPO":"https://db.example/repo.git","UPDATE_PKGS":True}
        runner, *_ = self.run_updater(saved=saved)
        self.assertEqual(runner.call_args.args[1:],
                         ("https://db.example/repo.git", "saved-branch", True, True))

    def test_repository_update_does_not_enable_package_updates(self):
        saved = SAVED | {"UPSTREAM_REPO": "https://db.example/repo.git", "UPDATE_PKGS": False}
        runner, *_ = self.run_updater(saved=saved)
        self.assertEqual(runner.call_args.args[1:],
                         ("https://db.example/repo.git", "saved-branch", False, True))

    def test_env_only_uses_mongodb_transaction(self):
        saved = SAVED | {"UPSTREAM_REPO":"https://db.example/repo.git"}
        runner, *_ = self.run_updater(local={}, saved=saved, config_exists=False,
                         env={"BOT_TOKEN":"123:local", "DATABASE_URL":"mongodb://env",
                              "USE_MONGODB_CONFIG":"true"})
        self.assertEqual(runner.call_args.args[1:],
                         ("https://db.example/repo.git", "saved-branch", False, True))

    def test_missing_document_no_command(self):
        runner, *_ = self.run_updater(saved=None, expected_exit=1)
        runner.assert_not_called()

    def test_retry(self):
        runner, config, *_ = self.run_updater(transient=2)
        self.assertEqual(config.find_one.call_count, 3)
        runner.assert_called_once()

    def test_unavailable_db_no_command(self):
        runner, config, *_ = self.run_updater(transient=3, expected_exit=1)
        self.assertEqual(config.find_one.call_count, 3)
        runner.assert_not_called()

    def test_legacy_uses_deploy_snapshot(self):
        runner, config, deploy, _ = self.run_updater(local=LOCAL | {MODE_KEY:False})
        deploy.find_one.assert_called_once()
        self.assertEqual(config.find_one.call_args.args[0], {"_id":"123"})
        self.assertEqual(runner.call_args.args[1:], ("", "saved-branch", False, False))


if __name__ == "__main__":
    unittest.main()
