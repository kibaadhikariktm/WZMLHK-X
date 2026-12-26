"""Test config-driven admin authentication and owner-only live settings."""
import ast
import asyncio
import logging
import runpy
import os
import sys
import tempfile
from contextlib import suppress
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "test-only-password-2026"
MENU = runpy.run_path(str(ROOT / "bot/helper/telegram_helper/settings_menu.py"))


def load(path, names, **env):
    tree = ast.parse((ROOT / path).read_text())
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
             and n.name in names]
    for n in nodes:
        n.decorator_list = []
    exec(compile(ast.Module(nodes, []), path, "exec"), env)
    return env


class AdminConfig(unittest.IsolatedAsyncioTestCase):
    def settings(self, *, db_error=None, configured=True, connected=True):
        cfg = NS(WZ_ADMIN_PASSWORD="", OWNER_ID=123, DATABASE_URL="mock" if configured else "",
                 deployment_locked=lambda key:False)
        cfg.set = lambda k,v:setattr(cfg,k,v)
        cfg.get_all = lambda: {"WZ_ADMIN_PASSWORD": cfg.WZ_ADMIN_PASSWORD}
        db = NS(update_config=AsyncMock(side_effect=db_error), _return=not connected)
        env = load("bot/modules/bot_settings.py",
                   {"change_admin_password", "admin_password_owner", "edit_bot_settings"},
                   __package__="bot.modules", Config=cfg, database=db, LOGGER=Mock(),
                   _admin_password_lock=asyncio.Lock(), sessions=MENU["MenuSessions"](),
                   cancel_input=Mock(), sensitive=MENU["sensitive"], REQUIRED=MENU["REQUIRED"],
                   read_only=lambda key: False,
                   update_buttons=AsyncMock(), send_message=AsyncMock())
        return cfg, db, env

    async def test_saved_setting_reloads_only_web(self):
        cfg,db,env=self.settings()
        start_web=AsyncMock()
        with patch.dict(sys.modules, {"bot.core.web_service":NS(start_web=start_web)}):
            result=await env["change_admin_password"](PASSWORD)
            self.assertNotIn(PASSWORD,result)
            db.update_config.assert_awaited_once_with({"WZ_ADMIN_PASSWORD":PASSWORD})
            self.assertEqual(cfg.WZ_ADMIN_PASSWORD,PASSWORD)
            start_web.assert_awaited_once()
            await env["change_admin_password"]("")
            self.assertEqual(cfg.WZ_ADMIN_PASSWORD,"")
            self.assertEqual(start_web.await_count,2)

    async def test_database_failure_never_activates_password(self):
        cfg,db,env=self.settings(db_error=RuntimeError("mock failure"))
        start_web=AsyncMock()
        with patch.dict(sys.modules, {"bot.core.web_service":NS(start_web=start_web)}):
            result=await env["change_admin_password"](PASSWORD)
        self.assertIn("Could not save",result)
        self.assertEqual(cfg.WZ_ADMIN_PASSWORD,"")
        start_web.assert_not_awaited()

    async def test_short_password_never_saved(self):
        cfg,db,env=self.settings()
        self.assertIn("at least 16",await env["change_admin_password"]("short"))
        db.update_config.assert_not_awaited()

    async def test_group_and_other_users_are_denied(self):
        cfg,db,env=self.settings()
        for user,chat in ((123,-100987),(999,999),(999,123)):
            q=NS(data="botset resetvar WZ_ADMIN_PASSWORD",from_user=NS(id=user),
                 message=NS(id=1,chat=NS(id=chat)),answer=AsyncMock())
            await env["edit_bot_settings"](None,q)
            self.assertTrue(q.answer.await_args.kwargs["show_alert"])
        db.update_config.assert_not_awaited()

    async def test_owner_view_never_discloses_password(self):
        cfg,db,env=self.settings()
        cfg.WZ_ADMIN_PASSWORD=PASSWORD
        q=NS(data="botset botvar WZ_ADMIN_PASSWORD",from_user=NS(id=123),
             message=NS(id=1,chat=NS(id=123)),answer=AsyncMock())
        await env["edit_bot_settings"](None,q)
        env["update_buttons"].assert_awaited_once_with(q.message,"WZ_ADMIN_PASSWORD","detail")
        self.assertNotIn(PASSWORD,str(q.answer.await_args))

    async def test_child_secret_comes_from_config_not_inherited_environment(self):
        for early in (True,False):
            cfg=NS(WEB_SINGLE_PROCESS=True,DISABLE_TORRENTS=False,WZ_ADMIN_PASSWORD=PASSWORD)
            process=NS(wait=AsyncMock(side_effect=asyncio.CancelledError))
            spawn=AsyncMock(return_value=process)
            fake=NS(create_task=asyncio.create_task,shield=asyncio.shield,
                    create_subprocess_exec=spawn,CancelledError=asyncio.CancelledError)
            env=load("bot/core/web_service.py",{"_serve"},Config=cfg,os=os,sys=sys,
                     asyncio=fake,_process=None,_selector_dir=None,
                     _early_mode=(True,False,"") if early else None,LOGGER=Mock())
            with patch.dict(os.environ, {"WZ_ADMIN_PASSWORD":"inherited-not-authoritative"}):
                with self.assertRaises(asyncio.CancelledError):
                    await env["_serve"]("8000")
            self.assertEqual(spawn.await_args.kwargs["env"]["WZ_ADMIN_PASSWORD"], "" if early else PASSWORD)

    async def test_early_web_rebinds_when_saved_password_is_enabled(self):
        cfg=NS(WEB_SINGLE_PROCESS=True,DISABLE_TORRENTS=False,KEEPALIVE_ENABLED=False,
               WZ_ADMIN_PASSWORD="")
        async def serve(port):
            await asyncio.Event().wait()
        env=load("bot/core/web_service.py",{"start_web","stop_web","_stop_unlocked"},
                 _lock=asyncio.Lock(), _monitor=None,_keepalive=None,_process=None,
                 _selector_server=None,_selector_dir=None,_early_mode=None,Config=cfg,
                 asyncio=asyncio,os=os,tempfile=tempfile,suppress=suppress,
                 _serve=serve,LOGGER=Mock())
        with patch.dict(os.environ,{"PORT":"8000"}):
            await env["start_web"](early=True)
            first=env["_monitor"]
            cfg.WZ_ADMIN_PASSWORD=PASSWORD
            await env["start_web"]()
            self.assertTrue(first.cancelled())
            self.assertIsNot(env["_monitor"],first)
            self.assertIsNone(env["_early_mode"])
            await env["stop_web"]()

    def test_secret_is_optional_in_config_and_mongodb(self):
        import importlib.util
        # Existing test module adds repo root for deployment_config.
        with patch.object(sys,"path",[str(ROOT),*sys.path]):
            spec=importlib.util.spec_from_file_location("admin_config_under_test",ROOT/"bot/core/config_manager.py")
            module=importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        conf=module.Config
        self.assertEqual(conf.WZ_ADMIN_PASSWORD,"")
        conf.set("WZ_ADMIN_PASSWORD",PASSWORD)
        self.assertEqual(conf.WZ_ADMIN_PASSWORD,PASSWORD)
        conf.set("WZ_ADMIN_PASSWORD","short")
        self.assertEqual(conf.WZ_ADMIN_PASSWORD,"")
        conf.set("WZ_ADMIN_PASSWORD",PASSWORD)
        local=ModuleType("config")
        local.__dict__.update(WZ_ADMIN_PASSWORD="",BOT_TOKEN="123:fake",
                              OWNER_ID=123,TELEGRAM_API=123,TELEGRAM_HASH="fake")
        with patch.dict(sys.modules,{"config":local}):
            conf.load_config()
        self.assertEqual(conf.WZ_ADMIN_PASSWORD,"")
        with patch.dict(os.environ,{"WZ_ADMIN_PASSWORD":PASSWORD}):
            conf.load_env()
        self.assertEqual(conf.WZ_ADMIN_PASSWORD,"")
        conf.USE_MONGODB_CONFIG=True
        conf.set("WZ_ADMIN_PASSWORD",PASSWORD)
        self.assertEqual(conf.persisted_values()["WZ_ADMIN_PASSWORD"],PASSWORD)


if __name__ == "__main__":
    unittest.main()
