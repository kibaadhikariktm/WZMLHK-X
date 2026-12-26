"""Offline regression coverage for failed qB registration and ghost queue slots."""
import ast
import asyncio
import logging
from pathlib import Path
from time import monotonic
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]


def load_nodes(file, names, env):
    nodes = [n for n in ast.parse((ROOT / file).read_text()).body
             if getattr(n, "name", None) in names]
    exec(compile(ast.Module(nodes, []), file, "exec"), env)


class Form:
    @classmethod
    def with_client(cls, client):
        return cls()

    def __getattr__(self, name):
        return lambda *args: self

    def build(self):
        return self


class QueueStatus:
    def __init__(self, listener, gid, state):
        self.listener, self._gid = listener, gid


class RegistrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tasks = {}
        self.active = set()
        self.waiting = {}
        self.order = {}
        self.drained = []
        self.api = NS(add=AsyncMock(), info=AsyncMock(return_value=[]),
                      stop=AsyncMock(), delete=AsyncMock(), delete_tags=AsyncMock())
        self.listener = NS(mid=42, name="", link="https://example.test/video.mp4",
                           is_cancelled=False, select=False, is_rss=False, multi=1,
                           on_download_error=AsyncMock(side_effect=self.error),
                           on_download_start=AsyncMock(), message=object())
        self.env = dict(
            QueueStatus=QueueStatus, task_dict=self.tasks, task_dict_lock=asyncio.Lock(),
            qb_torrents={}, LOGGER=logging.getLogger("qb-registration-test"),
            MirrorStatus=NS(STATUS_QUEUEDL="QueueDl", STATUS_METADATA="Metadata"),
            current_task=asyncio.current_task, timeout=asyncio.timeout, sleep=self.fast_sleep,
            TimeoutError=TimeoutError, CancelledError=asyncio.CancelledError, Path=Path,
            QB_REGISTRATION_TIMEOUT=.04, QB_CLEANUP_TIMEOUT=.04,
            Config=NS(DISABLE_TORRENTS=False, BASE_URL=""),
            check_blacklisted_keywords=AsyncMock(return_value=(False,None)),
            stop_duplicate_check=AsyncMock(return_value=(None,None)),
            for_listener=lambda listener:NS(active=False), AddFormBuilder=Form,
            TorrentManager=NS(qbittorrent=NS(torrents=self.api, app=NS(version=AsyncMock(return_value="5.1")))),
            aiopath=NS(exists=AsyncMock(return_value=False)),
            check_running_tasks=self.admit, QbittorrentStatus=lambda l, **kw:NS(listener=l, **kw),
            on_download_start=AsyncMock(), send_status_message=AsyncMock(),
            queue_dict_lock=asyncio.Lock(), queued_dl=self.waiting, non_queued_dl=self.active,
            _order=self.order, _drain_queues=self.drain,
        )
        load_nodes("bot/helper/ext_utils/task_manager.py", {"release_download_reservation"}, self.env)
        load_nodes("bot/helper/mirror_leech_utils/download_utils/qbit_download.py",
                   {"PendingQbitStatus", "QbitRegistrationTimeout", "_pending_status",
                    "_add_and_find_torrent", "_remove_owned_registration", "_abort_registration",
                    "add_qb_torrent", "_add_filtered_qb"}, self.env)
        self.run_add=self.env["add_qb_torrent"]

    async def fast_sleep(self, seconds):
        await asyncio.sleep(min(seconds,.001))

    async def admit(self, listener):
        self.active.add(listener.mid)
        self.order[listener.mid]="dl"
        return False,None

    def drain(self):
        self.drained.append(set(self.active))
        if self.waiting and not self.active:
            mid,event=self.waiting.popitem()
            self.active.add(mid)
            event.set()

    async def error(self, *a, **kw):
        # Release happens even when the real error callback could block.
        self.assertNotIn(42,self.active)
        self.assertNotIn(42,self.tasks)

    def row(self, tag="42", path="/tmp/download/42"):
        return NS(tags=[tag], save_path=path, hash="ownedhash", name="torrent", state="metaDL")

    async def test_missing_torrent_releases_slot_and_resumes_next(self):
        event=asyncio.Event()
        self.waiting[43]=event
        await self.run_add(self.listener,"/tmp/download/42",None,None)
        self.assertTrue(event.is_set())
        self.assertEqual(self.active,{43})
        self.listener.on_download_error.assert_awaited_once()
        self.assertIn("/leech", self.listener.on_download_error.call_args.args[0])
        self.api.delete.assert_not_awaited()

    async def test_add_api_hang_is_bounded(self):
        async def stuck(*a, **kw): await asyncio.sleep(5)
        self.api.add.side_effect=stuck
        await asyncio.wait_for(self.run_add(self.listener,"/tmp/download/42",None,None),.3)
        self.assertFalse(self.active)

    async def test_info_api_hang_is_bounded_even_during_cleanup(self):
        async def stuck(*a, **kw): await asyncio.sleep(5)
        self.api.info.side_effect=stuck
        await asyncio.wait_for(self.run_add(self.listener,"/tmp/download/42",None,None),.3)
        self.assertFalse(self.active)

    async def test_rejected_add_releases_slot(self):
        self.api.add.side_effect=OSError("rejected")
        await self.run_add(self.listener,"/tmp/download/42",None,None)
        self.assertFalse(self.active)
        self.listener.on_download_error.assert_awaited_once()

    async def test_pending_visible_and_cancelable(self):
        task=asyncio.create_task(self.run_add(self.listener,"/tmp/download/42",None,None))
        while 42 not in self.tasks:
            await asyncio.sleep(0)
        pending=self.tasks[42]
        self.assertEqual(pending.status(),"Metadata")
        await pending.cancel_task()
        await task
        self.assertFalse(self.active)
        self.assertTrue(self.listener.is_cancelled)
        self.listener.on_download_error.assert_awaited_once()

    async def test_late_owned_torrent_removed_but_other_path_never_deleted(self):
        self.api.add.side_effect=OSError("ambiguous add")
        self.api.info.return_value=[self.row()]
        await self.run_add(self.listener,"/tmp/download/42",None,None)
        self.api.delete.assert_awaited_once_with(["ownedhash"],True)
        self.api.delete.reset_mock()
        self.api.info.return_value=[self.row(path="/tmp/other")]
        await self.run_add(self.listener,"/tmp/download/42",None,None)
        self.api.delete.assert_not_awaited()

    async def test_valid_torrent_handoff(self):
        # Valid HTTP torrent URLs do not need a .torrent suffix.
        self.api.info.return_value=[self.row()]
        await self.run_add(self.listener,"/tmp/download/42",None,None)
        self.assertEqual(self.active,{42})
        self.assertIs(self.tasks[42].listener,self.listener)
        self.listener.on_download_error.assert_not_awaited()
        self.listener.on_download_start.assert_awaited_once()

    async def test_filtered_path_missing_torrent(self):
        self.env["for_listener"]=lambda listener:NS(active=True)
        await self.run_add(self.listener,"/tmp/download/42",None,None)
        self.assertFalse(self.active)
        self.assertFalse(self.listener.filter_preparing)

    async def test_filtered_queue_wait_cancel_does_not_add_torrent(self):
        self.env["for_listener"]=lambda listener:NS(active=True)
        async def admit_queued(listener):
            event=asyncio.Event()
            self.waiting[listener.mid]=event
            self.order[listener.mid]="dl"
            return True,event
        self.env["check_running_tasks"]=admit_queued
        task=asyncio.create_task(self.run_add(self.listener,"/tmp/download/42",None,None))
        while 42 not in self.tasks:
            await asyncio.sleep(0)
        self.assertEqual(self.tasks[42].status(),"QueueDl")
        await self.tasks[42].cancel_task()
        await task
        self.assertFalse(self.waiting)
        self.assertFalse(self.order)
        self.api.add.assert_not_awaited()
        self.api.delete.assert_not_awaited()

    async def test_filtered_valid_torrent_handoff(self):
        self.env["for_listener"]=lambda listener:NS(active=True)
        self.env["monotonic"]=monotonic
        self.env["Config"].TORRENT_TIMEOUT=600
        self.env["filter_qbit"]=AsyncMock()
        self.env["limit_checker"]=AsyncMock(return_value=None)
        self.api.files=AsyncMock(return_value=[object()])
        self.api.start=AsyncMock()
        torrent=self.row()
        torrent.state="stoppedDL"
        self.api.info.return_value=[torrent]
        await self.run_add(self.listener,"/tmp/download/42",None,None)
        self.assertEqual(self.active,{42})
        self.assertIn(42,self.tasks)
        self.api.start.assert_awaited_once_with(["ownedhash"])
        self.listener.on_download_error.assert_not_awaited()

    async def test_external_cancellation_cleans_slot(self):
        task=asyncio.create_task(self.run_add(self.listener,"/tmp/download/42",None,None))
        while 42 not in self.tasks:
            await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.active)
        self.assertFalse(self.tasks)
        self.listener.on_download_error.assert_not_awaited()


if __name__=="__main__":
    unittest.main()
