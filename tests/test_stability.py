"""Offline failure injection against the actual function bodies."""
import ast
import asyncio
import logging
import sys
import unittest
from functools import wraps
from html import escape
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch
from weakref import WeakValueDictionary

ROOT = Path(__file__).resolve().parents[1]


def load(path, names, **overrides):
    env = dict(asyncio=asyncio, LOGGER=logging.getLogger("stability"), wraps=wraps,
               escape=escape, time=lambda: 100, Lock=asyncio.Lock, timeout=asyncio.timeout)
    env.update(overrides)
    tree = ast.parse((ROOT / path).read_text())
    nodes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
             and n.name in names]
    for node in nodes:
        node.decorator_list = []
    exec(compile(ast.Module(nodes, []), path, "exec"), env)
    return env


class Stability(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_releases_shared_lock(self):
        entered, finish = asyncio.Event(), asyncio.Event()
        lock = asyncio.Lock()
        async def slow(*args, **kwargs):
            entered.set()
            await finish.wait()
            return "same", None
        env = load("bot/helper/telegram_helper/message_utils.py",
                   {"panel_lock", "update_status_message"}, _panel_locks=WeakValueDictionary(),
                   task_dict_lock=lock, intervals={"stopAll":False}, get_readable_message=slow,
                   status_dict={1:dict(time=0, page_no=1, page_step=1, status="All",
                                       is_user=False, message=NS(text="same"))})
        task = asyncio.create_task(env["update_status_message"](1))
        await asyncio.wait_for(entered.wait(), 1)
        self.assertFalse(lock.locked())
        self.assertTrue(env["panel_lock"](1).locked())
        finish.set()
        await task

    async def test_failed_db_cleanup_cannot_hold_slot(self):
        up = {17}
        db = AsyncMock(side_effect=TimeoutError())
        obj = NS(mid=17,name="file",message=NS(link="link"),clean=AsyncMock(),tag="user",
                 dir="test",is_super_chat=True,up_dir="",thumb=None)
        env = load("bot/helper/listeners/task_listener.py", {"on_upload_error","_batch_notification"},
                   task_dict={17:obj},queue_dict_lock=asyncio.Lock(),task_dict_lock=asyncio.Lock(),
                   Config=NS(INCOMPLETE_TASK_NOTIFIER=True,DATABASE_URL="mock"),
                   database=NS(rm_complete_task=db),intervals={},queued_dl={},queued_up={},
                   non_queued_dl=set(),non_queued_up=up,start_from_queued=AsyncMock(),
                   send_message=AsyncMock(),sleep=AsyncMock(),clean_download=AsyncMock())
        await env["_batch_notification"](env["on_upload_error"])(obj,"failed")
        db.assert_awaited_once()
        self.assertFalse(up)
        env["start_from_queued"].assert_awaited_once_with(17)

    async def test_untagged_torrent_does_not_skip_next(self):
        dup = AsyncMock()
        api = NS(info=AsyncMock(return_value=[NS(tags=[]),NS(tags=["42"],state="downloading")]))
        env = load("bot/helper/listeners/qbit_listener.py", {"_qb_listener"},
                   qb_listener_lock=asyncio.Lock(), TorrentManager=NS(qbittorrent=NS(torrents=api)),
                   qb_torrents={"42":dict(stop_dup_check=False,size_check=False)},
                   _stop_duplicate=dup,_size_check=AsyncMock(),sleep=AsyncMock(side_effect=asyncio.CancelledError),
                   ClientError=Exception,AQError=Exception)
        with self.assertRaises(asyncio.CancelledError):
            await env["_qb_listener"]()
        dup.assert_awaited_once()

    async def test_restart_survives_cleanup_error(self):
        execute = Mock()
        archive = AsyncMock()
        modules = {"bot.core.log_archive": NS(stop_log_archive=archive),
                   "bot.core.web_service":NS(stop_web=AsyncMock())}
        env = load("bot/modules/restart.py",{"confirm_restart"},__package__="bot.modules",
                   intervals={"stopAll":False},delete_message=AsyncMock(),send_message=AsyncMock(return_value=None),
                   _shutdown_services=AsyncMock(side_effect=RuntimeError("offline")),
                   BinConfig=NS(ARIA2_NAME="aria",QBIT_NAME="qb",FFMPEG_NAME="ff",RCLONE_NAME="rc",SABNZBD_NAME="sab"),
                   create_subprocess_exec=AsyncMock(return_value=NS(wait=AsyncMock())),osexecl=execute)
        with patch.dict(sys.modules, modules):
            await env["confirm_restart"](None,NS(data="botrestart confirm",answer=AsyncMock(),
                                                  message=NS(reply_to_message=None)))
        execute.assert_called_once_with("/bin/bash","bash","start.sh","--manual-restart")
        archive.assert_awaited_once()

    async def test_no_bulk_delete_and_revision_guard(self):
        rows = NS(find_one=AsyncMock(return_value=None),drop=AsyncMock(),delete_one=AsyncMock())
        db = NS(db=NS(tasks={"1":rows}),_return=False)
        env = load("bot/helper/ext_utils/db_handler.py",{"get_incomplete_tasks","acknowledge_notification"},
                   TgClient=NS(ID="1"))
        await env["get_incomplete_tasks"](db)
        rows.drop.assert_not_awaited()
        await env["acknowledge_notification"](db,{"_id":"a","revision":"old"})
        rows.delete_one.assert_awaited_once_with({"_id":"a","revision":"old"})

    async def test_early_web_start_preserves_single_monitor(self):
        import tempfile
        import os
        started = asyncio.Event()
        async def serve(port):
            self.assertEqual(port, "9000")
            started.set()
            await asyncio.Event().wait()
        env = load("bot/core/web_service.py", {"start_web","stop_web","_stop_unlocked"},
                   _lock=asyncio.Lock(),_monitor=None,_process=None,_selector_dir=None,
                   _selector_server=None,_early_mode=None,_keepalive=None,_serve=serve,
                   Config=NS(WEB_SINGLE_PROCESS=True,DISABLE_TORRENTS=False,KEEPALIVE_ENABLED=False),
                   tempfile=tempfile,os=os)
        with patch.dict(os.environ, PORT="9000"):
            await env["start_web"](early=True)
            await asyncio.wait_for(started.wait(),1)
            monitor = env["_monitor"]
            await env["start_web"]()
            self.assertIs(monitor,env["_monitor"])
            await env["stop_web"]()
            self.assertTrue(monitor.cancelled())
            self.assertIsNone(env["_selector_server"])

    async def test_delayed_loop_logs_without_exit(self):
        clock = Mock(side_effect=[0,15,16])
        log = Mock()
        fake = NS(get_running_loop=lambda:NS(time=clock),all_tasks=lambda:[],
                  sleep=AsyncMock(side_effect=[None,asyncio.CancelledError()]))
        env = load("bot/core/loop_monitor.py",{"monitor_loop"},asyncio=fake,LOGGER=log,intervals={})
        with self.assertRaises(asyncio.CancelledError):
            await env["monitor_loop"]()
        log.warning.assert_called_once()

    async def test_admin_disabled_and_credentials(self):
        from base64 import b64decode, b64encode
        from secrets import compare_digest
        from urllib.parse import urlparse
        class Denied(Exception):
            def __init__(self,**kwargs):
                self.code = kwargs["status_code"]
        secret = "test-only-long-value"
        env = load("web/wserver.py",{"require_admin"},HTTPException=Denied,
                   getenv=lambda *args:"",compare_digest=compare_digest,b64decode=b64decode,urlparse=urlparse)
        req = NS(headers={})
        with self.assertRaises(Denied) as e:
            env["require_admin"](req)
        self.assertEqual(e.exception.code,404)
        env["getenv"] = lambda *args:secret
        with self.assertRaises(Denied):
            env["require_admin"](req)
        req.headers["authorization"] = "Basic "+b64encode(("admin:"+secret).encode()).decode()
        env["require_admin"](req)
        req.headers["sec-fetch-site"] = "cross-site"
        with self.assertRaises(Denied):
            env["require_admin"](req)


if __name__ == "__main__":
    unittest.main()
