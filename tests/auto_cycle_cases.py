"""Offline Auto Cycle tests. Run python3 tests/test_auto_cycle.py.

Use small fake DB/qB/Telegram adapters; never contact actual services.
"""
import ast
import sys
import types
import importlib
import importlib.util
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock
from contextlib import asynccontextmanager
from copy import deepcopy

ROOT = Path(__file__).resolve().parents[1]
# Load the pure helpers without importing the application's global startup.
for name, path in {
    "bot": ROOT / "bot",
    "bot.helper": ROOT / "bot/helper",
}.items():
    module = types.ModuleType(name)
    module.__path__ = [str(path)]
    sys.modules[name] = module
from bot.helper.auto_cycle.planner import (
    GIB, plan_batch, normalize_files, safe_path, parse_batch, write_part, part_count,
)
from bot.helper.auto_cycle.qbit import Qbit


class PlannerTests(unittest.TestCase):
    def test_disk_bounds_and_files(self):
        files = [{"index": i, "name": str(i), "size": 10 * GIB} for i in range(100)]
        batch = plan_batch(files, {0, 1}, 80*GIB, 20*GIB, 50*GIB, 64, 4*1024**2, 2*GIB)
        self.assertEqual([f["index"] for f in batch], [2,3,4,5,6])
        self.assertLessEqual(sum(f["size"] for f in batch)+2*GIB+2*4*1024**2*len(batch), 60*GIB)
        self.assertEqual(plan_batch(files, set(), 20*GIB, 20*GIB, 50*GIB, 64, 1024), [])
        self.assertEqual(len(plan_batch(files, set(), 80*GIB, 20*GIB, None, 1, 1024)), 1)

    def test_oversize_file_skipped_until_fits(self):
        files = [{"index": 0, "name": "large", "size": 500*GIB},
                 {"index": 1, "name": "small", "size": 2*GIB}]
        self.assertEqual(plan_batch(files, set(), 10*GIB, 2*GIB, 50*GIB, 64, 1024), [files[1]])
        self.assertEqual(plan_batch(files, {1}, 600*GIB, 2*GIB, 50*GIB, 64, 1024), [files[0]])

    def test_invalid_paths_and_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("../a", "/abc", "a/../../b", "a\\b", "a//b"):
                with self.assertRaises(ValueError):
                    safe_path(d, name)
            Path(d, "link").symlink_to("/tmp")
            with self.assertRaises(ValueError):
                safe_path(d, "link/x")
            self.assertEqual(normalize_files([{"name":"ok/a","size":8,"index":3}],d),
                             [{"name":"ok/a","size":8,"index":3}])
            with self.assertRaises(ValueError):
                normalize_files([{"name":"a","size":1,"index":1},{"name":"b","size":1,"index":1}],d)

    def test_split_reconstruct(self):
        self.assertEqual(parse_batch(True), (50*GIB,64))
        self.assertEqual(parse_batch("1f"),(None,1))
        self.assertEqual(parse_batch("25"),(25*GIB,64))
        with self.assertRaises(ValueError): parse_batch("-1")
        with tempfile.TemporaryDirectory() as d:
            original=Path(d,"original")
            original.write_bytes(b"abcdef"*10000)
            parts=[]
            for i in range(part_count(original.stat().st_size,17000)):
                p=Path(d,str(i))
                write_part(original,p,i*17000,min(17000,original.stat().st_size-i*17000))
                parts.append(p.read_bytes())
            self.assertEqual(b"".join(parts),original.read_bytes())


class FakeQbit(Qbit):
    def __init__(self):
        self.rows=[{"index":i,"priority":1} for i in range(4)]
        self.calls=[]
    async def post(self, route, **kwargs):
        self.calls.append((route,kwargs))
        if route=="torrents/filePrio":
            for row in self.rows:
                if row["index"] in map(int,kwargs["id"].split("|")):
                    row["priority"]=int(kwargs["priority"])
    async def files(self, hash_, indexes=None):
        return deepcopy(self.rows)


class QbitTests(unittest.IsolatedAsyncioTestCase):
    async def test_selection_verified(self):
        q=FakeQbit()
        await q.select("hash", q.rows, [{"index":2}])
        self.assertEqual([r["priority"] for r in q.rows],[0,0,1,0])
        self.assertFalse(any(c[0]=="torrents/start" for c in q.calls))


# Minimal service stubs for upload adapter and controller; no real credentials.
def stub(name, **attrs):
    m=types.ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules[name]=m
    return m


class FloodWait(Exception):
    value=0


class HttpError(Exception):
    pass


class FakeReceipts:
    def __init__(self): self.rows={}
    async def find_one(self, query):
        row=self.rows.get(query["_id"])
        if row and all(row.get(k)==v for k,v in query.items()):
            return deepcopy(row)
    async def update_one(self, query, update, **kwargs):
        self.rows.setdefault(query["_id"],{"_id":query["_id"]}).update(deepcopy(update["$set"]))
        return types.SimpleNamespace(matched_count=1)


stub("pyrogram", __path__=[])
stub("pyrogram.errors", FloodWait=FloodWait, BadRequest=type("BadRequest",(Exception,),{}))
stub("googleapiclient", __path__=[])
stub("googleapiclient.errors", HttpError=HttpError)
stub("googleapiclient.http", MediaFileUpload=object)
stub("bot.core", __path__=[])
stub("bot.core.config_manager", BinConfig=types.SimpleNamespace(RCLONE_NAME="rclone"))
bot=types.SimpleNamespace()
stub("bot.core.tg_client", TgClient=types.SimpleNamespace(bot=bot, ID=12345))
stub("bot.helper.mirror_leech_utils", __path__=[])
stub("bot.helper.mirror_leech_utils.gdrive_utils", __path__=[])
stub("bot.helper.mirror_leech_utils.gdrive_utils.helper", GoogleDriveHelper=object)
from bot.helper.auto_cycle.uploads import Uploads


class UploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_restart_after_first_destination(self):
        receipts=FakeReceipts()
        primary=AsyncMock(return_value=types.SimpleNamespace(id=91))
        secondary=AsyncMock(side_effect=RuntimeError("destination unavailable"))
        bot.send_document=primary
        bot.copy_message=secondary
        job={"_id":"a"*32,"user_id":1,"kind":"telegram","split_size":100,
             "destinations":[{"chat":1,"topic":7},{"chat":2,"topic":8}]}
        with tempfile.TemporaryDirectory() as d:
            source=Path(d,"file")
            source.write_bytes(b"data")
            entry={"index":0,"name":"file","size":4}
            with self.assertRaises(RuntimeError):
                await Uploads(job,receipts,Path(d,"parts")).upload(entry,source)
            self.assertTrue(source.exists())
            self.assertEqual(receipts.rows[job["_id"]+":tg:0:0:0"]["state"],"confirmed")
            self.assertEqual(receipts.rows[job["_id"]+":tg:0:0:1"]["state"],"sending")
            bot.copy_message=AsyncMock(return_value=types.SimpleNamespace(id=92))
            with self.assertRaises(controller.ReviewRequired):
                await Uploads(job,receipts,Path(d,"parts")).upload(entry,source)
            bot.copy_message.assert_not_awaited()
            # Explicit operator reconciliation after checking the dump.
            receipts.rows[job["_id"]+":tg:0:0:1"]["state"]="retry"
            await Uploads(job,receipts,Path(d,"parts")).upload(entry,source)
            primary.assert_awaited_once()
            self.assertEqual(bot.copy_message.await_args.kwargs["message_thread_id"],8)
            self.assertEqual(bot.copy_message.await_args.kwargs["message_id"],91)
            self.assertTrue(source.exists())

    async def test_low_memory_split_and_resume(self):
        receipts=FakeReceipts()
        content=[]
        async def send(**kw):
            content.append(Path(kw["document"]).read_bytes())
            return types.SimpleNamespace(id=len(content))
        bot.send_document=AsyncMock(side_effect=send)
        job={"_id":"b"*32,"user_id":1,"kind":"telegram","split_size":4,
             "destinations":[{"chat":1,"topic":5}]}
        with tempfile.TemporaryDirectory() as d:
            source=Path(d,"file")
            source.write_bytes(b"abcdefghij")
            entry={"index":0,"name":"file","size":10}
            uploader=Uploads(job,receipts,Path(d,"parts"))
            await uploader.upload(entry,source)
            self.assertEqual(content,[b"abcd",b"efgh",b"ij"])
            self.assertEqual(list(Path(d,"parts").iterdir()),[])
            await Uploads(job,receipts,Path(d,"parts")).upload(entry,source)
            self.assertEqual(bot.send_document.await_count,3)
            self.assertEqual(source.read_bytes(),b"abcdefghij")



# Controller orchestration tests use actual run_cycle / checkpoint logic,
# and replace only the network engines and database with deterministic fakes.
import logging
bot_module=sys.modules["bot"]
bot_module.DOWNLOAD_DIR="/tmp/ac-test-unused"
bot_module.LOGGER=logging.getLogger("ac-test")
bot_module.task_dict={}
bot_module.task_dict_lock=asyncio.Lock()
bot_module.queue_dict_lock=asyncio.Lock()
bot_module.queued_dl={}
bot_module.queued_up={}
bot_module.non_queued_dl=set()
bot_module.non_queued_up=set()
bot_module.intervals={"stopAll":False}
bot_module.user_data={}
config=sys.modules["bot.core.config_manager"]
config.Config=types.SimpleNamespace(STORAGE_LIMIT=0, TORRENT_TIMEOUT=0,
                                    QUEUE_FCFS=False, QUEUE_ALL=0, QUEUE_DOWNLOAD=0, QUEUE_UPLOAD=0)
config.Config.AUTO_CYCLE_DUMP_CHAT="-1001234567890|42"
def load_functions(path, names, env):
    nodes = [node for node in ast.parse((ROOT / path).read_text()).body
             if getattr(node, "name", None) in names]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), path, "exec"), env)

from re import fullmatch
config.fullmatch=fullmatch
load_functions("bot/core/config_manager.py", {"parse_links_log_id","auto_cycle_dump"}, vars(config))
stub("pymongo", __path__=[],ReturnDocument=types.SimpleNamespace(AFTER=True))
stub("pymongo.errors", DuplicateKeyError=type("DuplicateKeyError",(Exception,),{}))
stub("pymongo.write_concern", WriteConcern=lambda **kw:kw)
stub("bot.helper.ext_utils", __path__=[str(ROOT / "bot/helper/ext_utils")])
stub("bot.helper.ext_utils.db_handler", database=types.SimpleNamespace())
stub("bot.helper.ext_utils.links_utils", is_gdrive_id=lambda _:False,is_rclone_path=lambda _:False)
manager=stub("bot.helper.ext_utils.task_manager", check_blacklisted_keywords=AsyncMock(return_value=(False,None)),
             Config=config.Config, Event=asyncio.Event, safe_int=int)
for field in ("queue_dict_lock","queued_dl","queued_up","non_queued_dl","non_queued_up"):
    setattr(manager, field, getattr(bot_module,field))
from functools import wraps
manager.wraps=wraps
manager.CancelledError=asyncio.CancelledError
manager._order={}
manager.PIPELINE_ACTIVE=set()
manager.PIPELINE_PREDECESSORS={}
manager.task_dict=bot_module.task_dict
load_functions("bot/helper/ext_utils/task_manager.py",
    {"check_running_tasks","start_from_queued","_prioritize","prioritize_queued","_drain_queues","_drain_fcfs","ordered_task","queue_position","register_pipeline_upload","release_pipeline_tickets"},
    vars(manager))
stub("bot.helper.ext_utils.status_utils", MirrorStatus=types.SimpleNamespace(
    STATUS_METADATA="Metadata",STATUS_PAUSED="Pause",STATUS_QUEUEDL="QueueDl",STATUS_QUEUEUP="QueueUp",
    STATUS_DOWNLOAD="Download",STATUS_UPLOAD="Upload"),get_readable_file_size=str,get_readable_time=str)
stub("bot.helper.telegram_helper", __path__=[])
stub("bot.helper.telegram_helper.filters", CustomFilters=types.SimpleNamespace())
stub("bot.helper.telegram_helper.message_utils", send_message=AsyncMock(),delete_links=AsyncMock())
from bot.helper.auto_cycle import controller
from unittest.mock import patch


class FakeJobs:
    def __init__(self, job):
        self.job=deepcopy(job)
    async def find_one(self, query, *args, **kwargs):
        if query.get("status")=="cancelled" and self.job["status"]!="cancelled":
            return None
        return deepcopy(self.job)
    async def update_one(self, query, update, **kwargs):
        if self.job["status"]=="cancelled":
            return types.SimpleNamespace(matched_count=0)
        if "done" in query and query["done"]["$ne"] in self.job["done"]:
            return types.SimpleNamespace(matched_count=0)
        self.job.update(deepcopy(update.get("$set",{})))
        for key,value in update.get("$addToSet",{}).items():
            if value not in self.job[key]: self.job[key].append(value)
        for key,value in update.get("$inc",{}).items(): self.job[key]+=value
        return types.SimpleNamespace(matched_count=1)


class AutoCyclePMTests(unittest.IsolatedAsyncioTestCase):
    def job(self, enabled=True):
        return {"_id": "d"*32, "user_id": 9876, "kind": "telegram",
                "bot_pm": enabled, "split_size": 4,
                "destinations": [{"chat": -1001234567890, "topic": 42}]}

    async def test_split_copies_and_recovery_do_not_reupload(self):
        job, receipts = self.job(), FakeReceipts()
        bot.send_document = AsyncMock(side_effect=[types.SimpleNamespace(id=10), types.SimpleNamespace(id=11)])
        bot.copy_message = AsyncMock(side_effect=[types.SimpleNamespace(id=20), types.SimpleNamespace(id=21)])
        with tempfile.TemporaryDirectory() as d:
            source = Path(d, "file.bin")
            source.write_bytes(b"123456")
            entry = dict(index=0, name=source.name, size=6)
            uploader = Uploads(job, receipts, Path(d, "scratch"))
            await uploader.upload(entry, source)
            self.assertEqual(bot.send_document.await_count, 2)
            self.assertEqual(bot.copy_message.await_count, 2)
            for call, message_id in zip(bot.copy_message.await_args_list, [10, 11]):
                self.assertEqual(call.kwargs, dict(chat_id=9876, from_chat_id=-1001234567890,
                                                 message_id=message_id, disable_notification=True))
            self.assertTrue(await uploader.delivered(entry))
            await uploader.upload(entry, source)
            self.assertEqual(bot.send_document.await_count, 2)
            self.assertEqual(bot.copy_message.await_count, 2)
            self.assertEqual(sum(r["state"] == "confirmed" for r in receipts.rows.values()), 2)
            self.assertEqual(sum(r["state"] == "pm_confirmed" for r in receipts.rows.values()), 2)

    async def test_disabled_pm_never_copies(self):
        job, receipts = self.job(False), FakeReceipts()
        bot.send_document = AsyncMock(return_value=types.SimpleNamespace(id=10))
        bot.copy_message = AsyncMock()
        with tempfile.TemporaryDirectory() as d:
            source = Path(d, "file.bin")
            source.write_bytes(b"1234")
            uploader = Uploads(job, receipts, Path(d, "scratch"))
            await uploader.upload(dict(index=0, name=source.name, size=4), source)
            bot.copy_message.assert_not_awaited()

    async def test_pm_reconciles_primary_and_does_not_repeat_ambiguous_copy(self):
        job, receipts = self.job(), FakeReceipts()
        entry = dict(index=0, name="file.bin", size=4)
        uploader = Uploads(job, receipts, Path("/tmp"))
        key = uploader.key("tg:0:0:0")
        await uploader.record(key, state="confirmed", chat=job["destinations"][0]["chat"], message_id=42)
        bot.copy_message = AsyncMock(side_effect=TimeoutError("PM unavailable"))
        bot.send_document = AsyncMock()
        with self.assertLogs("ac-test", level="WARNING"):
            self.assertTrue(await uploader.delivered(entry))
        self.assertEqual(receipts.rows[uploader.key("pm:tg:0:0:0")]["state"], "pm_sending")
        self.assertTrue(await Uploads(job, receipts, Path("/tmp")).delivered(entry))
        bot.copy_message.assert_awaited_once()
        bot.send_document.assert_not_awaited()

    async def test_mongo_int64_user_id_and_legacy_album_fallback(self):
        # PyMongo decodes large Telegram IDs using the int subclass Int64.
        class Int64(int):
            pass
        job, receipts = self.job(), FakeReceipts()
        job["user_id"] = Int64(5_000_000_000)
        uploader = Uploads(job, receipts, Path("/tmp"))
        key, album_key = uploader.key("tg:0:0:0"), uploader.key("photo_album:legacy")
        await uploader.record(album_key, state="album_rejected")
        await uploader.record(key, state="confirmed", chat=job["destinations"][0]["chat"],
                              message_id=42, album_key=album_key)
        bot.copy_message = AsyncMock(return_value=types.SimpleNamespace(id=51))
        bot.copy_media_group = AsyncMock()
        self.assertTrue(await uploader.delivered(dict(index=0, name="file.bin", size=4)))
        bot.copy_message.assert_awaited_once_with(chat_id=job["user_id"],
            from_chat_id=job["destinations"][0]["chat"], message_id=42, disable_notification=True)
        bot.copy_media_group.assert_not_awaited()

    async def test_album_copied_once_preserving_group(self):
        from bot.helper.auto_cycle import telegram
        job, receipts = self.job(), FakeReceipts()
        job["split_size"] = 100
        bot.copy_media_group = AsyncMock(return_value=[types.SimpleNamespace(id=20), types.SimpleNamespace(id=21)])
        bot.copy_message = AsyncMock()
        async def send_album(job, items, dest, scratch, status, before_publish=None):
            await before_publish()
            return [types.SimpleNamespace(id=10), types.SimpleNamespace(id=11)]
        with tempfile.TemporaryDirectory() as d:
            items = [(dict(index=i, name=f"{i}.jpg", size=4), Path(d, f"{i}.jpg")) for i in range(2)]
            uploader = Uploads(job, receipts, Path(d, "scratch"))
            with patch.object(telegram, "send_album", AsyncMock(side_effect=send_album)) as send:
                await uploader.telegram_album(items)
                for entry, _ in items:
                    self.assertTrue(await uploader.delivered(entry))
                await uploader.telegram_album(items)
                send.assert_awaited_once()
            bot.copy_media_group.assert_awaited_once_with(chat_id=9876, from_chat_id=-1001234567890,
                                                         message_id=10, disable_notification=True)
            bot.copy_message.assert_not_awaited()
            self.assertEqual(sum(r["state"] == "confirmed" for r in receipts.rows.values()), 2)

class ControllerTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_after_partial_batch(self):
        files=[{"index":0,"name":"folder/a","size":3},{"index":1,"name":"folder/b","size":4}]
        job={"_id":"c"*32,"status":"running","created":0,"user_id":1,"chat":1,
             "message_id":2,"is_leech":True,"name":"test","manifest":"digest",
             "destinations":[{"chat":-1001234567890,"topic":42}],
             "done":[],"skipped":[],"batch":deepcopy(files),"completed_bytes":0,
             "total_bytes":7,"total_files":2,"cap":50*GIB,"max_files":64,"split_size":0}
        jobs=FakeJobs(job)
        q=types.SimpleNamespace(detach=AsyncMock())
        uploaded=[]
        fail=True
        class Sender:
            def __init__(self,*args): pass
            async def upload(self, entry, source):
                self_test.assertTrue(source.exists())
                if entry["index"]==1 and fail:
                    raise RuntimeError("simulated restart/failure")
                uploaded.append(entry["index"])
        self_test=self
        @asynccontextmanager
        async def slot(*args): yield
        with tempfile.TemporaryDirectory() as d, patch.object(controller,"ROOT",Path(d)), \
             patch.object(controller,"metadata",AsyncMock(return_value=({"hash":"h"},files,1024))), \
             patch.object(controller,"download",AsyncMock()),patch.object(controller,"slot",slot), \
             patch.object(controller,"Uploads",Sender),patch.object(controller,"publish_progress",AsyncMock()):
            payload=Path(d,job["_id"],"payload","folder")
            payload.mkdir(parents=True)
            (payload/"a").write_bytes(b"abc")
            (payload/"b").write_bytes(b"1234")
            status=controller.CycleStatus(job,jobs)
            with self.assertRaises(RuntimeError):
                await controller.run_cycle(q,status,None)
            self.assertEqual(jobs.job["done"],[0])
            self.assertEqual(jobs.job["completed_bytes"],3)
            self.assertTrue((payload/"a").exists())
            self.assertTrue((payload/"b").exists())
            self.assertEqual(q.detach.await_count,0)
            fail=False
            status=controller.CycleStatus(deepcopy(jobs.job),jobs)
            self.assertTrue(await controller.run_cycle(q,status,None))
            self.assertEqual(uploaded,[0,1])
            self.assertEqual(jobs.job["done"],[0,1])
            self.assertEqual(jobs.job["status"],"completed")
            self.assertFalse(Path(d,job["_id"]).exists())

    async def test_delete_source_after_completed_cycle_only(self):
        job = {"chat": -100123, "message_id": 99, "status": "running"}
        original = types.SimpleNamespace(empty=False)
        client = types.SimpleNamespace(get_messages=AsyncMock(return_value=original))
        with patch.object(controller.Config, "DELETE_LINKS", True, create=True), \
             patch.object(controller.TgClient, "bot", client), \
             patch.object(controller, "delete_links", AsyncMock()) as remove:
            for status in ("running", "waiting", "cancelled", "failed"):
                await controller.delete_cycle_source(dict(job, status=status))
            client.get_messages.assert_not_awaited()
            remove.assert_not_awaited()
            await controller.delete_cycle_source(dict(job, status="completed"))
            client.get_messages.assert_awaited_once_with(chat_id=-100123, message_ids=99)
            remove.assert_awaited_once_with(original)

    async def test_cancel_is_durable_before_worker_cancel(self):
        job={"_id":"d"*32,"status":"running","created":0,"user_id":1,"chat":1,
             "message_id":2,"is_leech":True,"name":"test","done":[],
             "total_files":1,"total_bytes":1,"completed_bytes":0}
        jobs=FakeJobs(job)
        status=controller.CycleStatus(job,jobs)
        class Runner:
            def cancel(self):
                self_test.assertEqual(jobs.job["status"],"cancelled")
        self_test=self
        status.runner=Runner()
        await status.cancel_task()
        self.assertTrue(status.listener.is_cancelled)
        with self.assertRaises(controller.Cancelled): await controller.check_cancel(status)


import os
from bot.helper.auto_cycle import cycle_args, recover, shutdown


def original_function(filename, name, **environment):
    tree = ast.parse((ROOT / filename).read_text())
    node = next(n for n in tree.body if getattr(n, "name", None) == name)
    exec(compile(ast.Module(body=[node], type_ignores=[]), filename, "exec"), environment)
    return environment[name]


class Compatibility(unittest.IsolatedAsyncioTestCase):
    def test_legacy_parser(self):
        config = types.SimpleNamespace(DISABLE_MULTI=False, DISABLE_SEED=False, DISABLE_BULK=False)
        parser = original_function("bot/helper/ext_utils/bot_utils.py", "arg_parser", Config=config)
        flags = {"link":"", "-up":"", "-sp":0, "-ff":set(), "-s":False, "-d":False}
        for items in [["magnet:?xt=x", "-s"], ["url", "-ff", "ffmpeg", "-ac", "2"],
                      ["url", "-up", "remote:dir"], ["url", "-d", "2:60"]]:
            self.assertIsNone(cycle_args(items,flags))
        for value in (True, "1f", "20"):
            link = "magnet:?xt=urn:btih:"+"a"*40+"&dn=name%20file&tr=udp://x"
            items = [link,"-ac"] + ([] if value is True else [value]) + ["-up","-10012|34"]
            clean, mode = cycle_args(items,flags)
            args = deepcopy(flags)
            parser(clean,args)
            self.assertEqual((args["link"],args["-up"],mode),(link,"-10012|34",value))

    async def test_clean_with_and_without_staging(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)/"downloads"
            manager = types.SimpleNamespace(remove_all=AsyncMock())
            clean = original_function("bot/helper/ext_utils/files_utils.py","clean_all",
                TorrentManager=manager, LOGGER=logging.getLogger("test"), DOWNLOAD_DIR=str(root),
                ospath=os.path, aiopath=types.SimpleNamespace(
                    isdir=AsyncMock(side_effect=os.path.isdir), islink=AsyncMock(side_effect=os.path.islink)),
                aiomakedirs=AsyncMock(side_effect=os.makedirs),listdir=AsyncMock(side_effect=os.listdir),
                create_subprocess_exec=asyncio.create_subprocess_exec)
            root.mkdir()
            (root/"ordinary").touch()
            await clean()
            self.assertEqual(list(root.iterdir()),[])
            stage=root/".auto-cycle"
            stage.mkdir()
            (stage/"checkpoint").write_text("safe")
            (root/"other").mkdir()
            (root/".hidden").touch()
            await clean()
            self.assertEqual(list(root.iterdir()),[stage])
            self.assertEqual((stage/"checkpoint").read_text(),"safe")
            self.assertEqual(manager.remove_all.await_count,2)

    async def test_no_database_no_worker(self):
        with patch.object(controller.Config,"DATABASE_URL","",create=True), patch.object(
                controller,"ensure_worker") as start:
            await recover()
            start.assert_not_called()
            await shutdown()

    async def test_no_global_qbit_writes(self):
        qb=Qbit(None)
        qb.request=AsyncMock(return_value=b"v5.1.0")
        qb.get=AsyncMock(return_value={"preallocate_all": True})
        qb.post=AsyncMock()
        with self.assertRaises(ValueError):
            await qb.check_version()
        qb.post.assert_not_called()
        qb.get.return_value={"preallocate_all":False}
        await qb.check_version()
        qb.post.assert_not_called()

    async def test_unrelated_torrents_untouched(self):
        qb=Qbit(None)
        tag="a"*32
        qb.post=AsyncMock()
        for tags, path in [(tag,"/ordinary"),("other","/cycle"),(tag+", 123","/cycle")]:
            qb.info=AsyncMock(return_value={"tags":tags,"save_path":path,"hash":"abc"})
            with self.assertRaises(RuntimeError):
                await qb.detach(tag,"/cycle")
        qb.post.assert_not_called()
        qb.info=AsyncMock(return_value=None)
        qb.get=AsyncMock(return_value=[{"hash":"a"*40}])
        qb.request=AsyncMock()
        with self.assertRaises(RuntimeError):
            await qb.add({"_id":tag,"source":"magnet:?xt=urn:btih:"+"a"*40},"/cycle")
        qb.request.assert_not_called()

    async def test_unverified_selection_never_starts(self):
        qb=Qbit(None)
        qb.post=AsyncMock()
        qb.files=AsyncMock(return_value=[{"index":0,"priority":1},{"index":1,"priority":1}])
        with patch.object(asyncio,"sleep",AsyncMock()), self.assertRaises(RuntimeError):
            await qb.select("hash",[{"index":0},{"index":1}],[{"index":0}])
        self.assertTrue(all(c.args[0]=="torrents/filePrio" for c in qb.post.await_args_list))

    async def test_late_cancel(self):
        job={"_id":"e"*32,"created":0,"user_id":1,"chat":1,"message_id":2,"is_leech":True,"destinations":[config.auto_cycle_dump()]}
        jobs=types.SimpleNamespace(update_one=AsyncMock(return_value=types.SimpleNamespace(matched_count=0)))
        status=controller.CycleStatus(job,jobs)
        await status.cancel_task()
        self.assertFalse(status.listener.is_cancelled)
        self.assertIn("completed",jobs.update_one.await_args.args[0]["status"]["$nin"])
        stub("bot.helper.telegram_helper.bot_commands",BotCommands=types.SimpleNamespace(CancelTaskCommand=["cancel","c"]))
        self.assertEqual(controller.cancel_command(job),"/c_eeeeeeee")

    async def test_queue_released_on_error(self):
        job={"_id":"d"*32,"status":"running","created":0,"user_id":1,"chat":1,
             "message_id":2,"is_leech":True,"destinations":[config.auto_cycle_dump()]}
        status=controller.CycleStatus(job,FakeJobs(job))
        bot_module.non_queued_dl.add(42)
        try:
            with self.assertRaises(RuntimeError):
                async with controller.slot(status,"dl"):
                    self.assertIn(status.mid,bot_module.non_queued_dl)
                    raise RuntimeError("simulated interruption")
            self.assertEqual(bot_module.non_queued_dl,{42})
        finally:
            bot_module.non_queued_dl.clear()

    async def test_low_disk_releases_slot(self):
        job={"_id":"d"*32,"status":"running","created":0,"user_id":1,"chat":1,
             "message_id":2,"is_leech":True,"destinations":[config.auto_cycle_dump()]}
        status=controller.CycleStatus(job,FakeJobs(job))
        with patch.object(controller,"disk_usage",return_value=types.SimpleNamespace(free=1)):
            with self.assertRaises(RuntimeError):
                async with controller.slot(status,"up"):
                    await controller.wait_space(status,2)
        self.assertNotIn(status.mid,bot_module.non_queued_up)

    async def test_two_batches_with_real_controller_and_uploader(self):
        # Simulate only the service boundaries. Rebuild in-memory state between batches.
        class Server(Qbit):
            def __init__(self):
                self.started=[]
                self.state=None
            async def add(self, job, folder):
                self.folder=folder
                self.state="stoppedDL"
                self.rows=[dict(index=i,size=3,name=str(i),priority=1,progress=0) for i in range(2)]
            async def owned(self, tag, folder):
                return dict(hash="abc",name="demo",state=self.state)
            async def get(self, route, **kwargs):
                assert route=="torrents/properties"
                return {"piece_size":1024}
            async def files(self, h, indexes=None):
                return [f for f in self.rows if indexes is None or f["index"] in indexes]
            async def post(self, route, **kwargs):
                if route=="torrents/filePrio":
                    for i in kwargs["id"].split("|"):
                        self.rows[int(i)]["priority"]=int(kwargs["priority"])
                elif route=="torrents/start":
                    selected=[f for f in self.rows if f["priority"]]
                    assert len(selected)==1
                    row=selected[0]
                    self.started.append(row["index"])
                    (self.folder/row["name"]).write_bytes(b"abc")
                    row["progress"]=1
                    self.state="stalledUP"
                elif route=="torrents/stop":
                    self.state="stoppedUP"
                else:
                    raise AssertionError(route)
            async def detach(self,*args):
                self.state=None
        job=dict(_id="f"*32,status="running",created=0,user_id=1,chat=1,message_id=2,
                 is_leech=True,kind="telegram",torrent=b"demo",sudo=True,blacklist=[],
                 excluded=[],destinations=[config.auto_cycle_dump()],split_size=8,
                 skipped=[],done=[],batch=[],completed_bytes=0,total_bytes=0,total_files=0,
                 max_files=1,cap=None)
        jobs=FakeJobs(job)
        qb=Server()
        receipts=FakeReceipts()
        sent=AsyncMock(return_value=types.SimpleNamespace(id=80))
        with tempfile.TemporaryDirectory() as d, patch.object(controller,"ROOT",Path(d)), \
             patch.object(controller,"publish_progress",AsyncMock()), \
             patch.object(controller,"disk_usage",return_value=types.SimpleNamespace(free=10*GIB)), \
             patch.object(bot,"send_document",sent,create=True):
            for expected in [False,True]:
                cycle=controller.CycleStatus(deepcopy(jobs.job),jobs)
                self.assertEqual(await controller.run_cycle(qb,cycle,receipts),expected)
                self.assertFalse((Path(d)/job["_id"]/"payload").exists())
            self.assertEqual(qb.started,[0,1])
            self.assertEqual(jobs.job["batch_number"],2)
            self.assertEqual(sent.await_count,2)
            self.assertEqual(sent.await_args.kwargs["message_thread_id"],42)
            self.assertEqual(jobs.job["completed_bytes"],6)
            self.assertEqual(jobs.job["status"],"completed")

# Run the repository uploader itself with stubbed Telegram and media services.
def install_uploader():
    import re
    from time import time
    source = ROOT / "bot/helper/mirror_leech_utils/upload_utils/telegram_uploader.py"
    cls = next(n for n in ast.parse(source.read_text()).body if isinstance(n, ast.ClassDef) and n.name=="TelegramUploader")
    for method in cls.body:
        if getattr(method,"name",None)=="_upload_file":
            method.decorator_list=[]  # no retry delays in offline tests
    config.Config.AS_DOCUMENT=False
    config.Config.SMART_AUTORENAME=False
    config.Config.THUMBNAIL_LAYOUT=""
    config.Config.LEECH_FONT=""
    bot_module.user_data={}
    stub("bot.helper.mirror_leech_utils.upload_utils",__path__=[str(source.parent)])
    from bot.helper.mirror_leech_utils.upload_utils import photo_albums
    from pyrogram.errors import BadRequest
    render_panel = __import__("runpy").run_path(str(ROOT / "bot/helper/telegram_helper/panel_theme.py"))["render_panel"]
    env=dict(Config=config.Config,time=time,ospath=os.path,LOGGER=bot_module.LOGGER,
        themed_message=render_panel,
        album_size=photo_albums.album_size, eligible_photo=photo_albums.eligible_photo,
        stage_photo=photo_albums.stage_photo, publish_photos=photo_albums.publish_photos,
        confirmed_group=photo_albums.confirmed_group, check_cancelled=photo_albums.check_cancelled,
        send_photo_with_repair=photo_albums.send_photo_with_repair, PhotoRepairError=photo_albums.PhotoRepairError,
        CancelledError=asyncio.CancelledError, RetryError=type("RetryError",(Exception,),{}),
        html_unescape=__import__("html").unescape,
        re_match=re.match,re_sub=re.sub,rename=AsyncMock(side_effect=os.rename),
        aiopath=types.SimpleNamespace(exists=AsyncMock(return_value=False),isfile=AsyncMock(return_value=False)),
        enums=types.SimpleNamespace(ParseMode=types.SimpleNamespace(HTML="html",DISABLED="off")),
        get_document_type=AsyncMock(return_value=(False,False,False)),is_video_split=lambda _:False,
        get_video_thumbnail=AsyncMock(return_value=None),get_audio_thumbnail=AsyncMock(return_value=None),
        get_poster_thumb=AsyncMock(return_value=None),get_media_info=AsyncMock(return_value=(5,"artist","title")),
        BadRequest=BadRequest,RPCError=Exception,FloodWait=FloodWait,FloodPremiumWait=FloodWait)
    exec(compile(ast.Module(body=[cls],type_ignores=[]),str(source),"exec"),env)
    stub("bot.helper.mirror_leech_utils.upload_utils",__path__=[str(source.parent)])
    stub("bot.helper.mirror_leech_utils.upload_utils.telegram_uploader",TelegramUploader=env["TelegramUploader"])
    return env

uploader_env=install_uploader()


class TelegramFloodTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ns = types.SimpleNamespace
        self.listener = ns(user_id=123, user=ns(mention="@tester"), hybrid_leech=False, user_transmission=False,
                           thumb=None, up_dest=-100123, chat_thread_id=6, leech_dest="",
                           is_cancelled=False, is_super_chat=False, source_url="https://example.org",
                           on_upload_error=AsyncMock(), on_upload_complete=AsyncMock(), name="test.mp4")
        self.u = uploader_env["TelegramUploader"](self.listener, "/tmp")
        self.start = ns(id=5, chat=ns(id=-100123, type=ns(name="SUPERGROUP")), copy=AsyncMock())
        self.client = ns(resolve_peer=AsyncMock(), send_message=AsyncMock(return_value=self.start),
                         copy_message=AsyncMock())
        self.pause = AsyncMock()
        self.enterContext(patch.dict(uploader_env, TgClient=ns(bot=self.client), sleep=self.pause))

    @staticmethod
    def wait(seconds):
        error = FloodWait()
        error.value = seconds
        return error

    async def test_two_waits_then_one_upload(self):
        self.client.send_message.side_effect = [self.wait(38), self.wait(31), self.start]
        self.u._user_settings = AsyncMock()
        self.u._prepare_file = AsyncMock(return_value="caption")
        self.u._upload_file = AsyncMock(return_value=True)
        self.start.link = "https://example.org/5"
        ns = types.SimpleNamespace
        with patch.dict(uploader_env, Config=ns(LEECH_DUMP_CHAT="-100123|6", CLEAN_LOG_MSG=False),
                        natsorted=sorted, sync_to_async=AsyncMock(return_value=[("/tmp",[],["test.mp4"])]),
                        walk=None, aiopath=ns(exists=AsyncMock(side_effect=[True,False]),
                                              getsize=AsyncMock(return_value=42))):
            await self.u.upload()
        self.assertEqual(self.pause.await_count, 39+32+1)
        self.assertEqual(self.client.send_message.await_count, 3)
        for call in self.client.send_message.await_args_list:
            self.assertEqual(call.kwargs["message_thread_id"], 6)
            self.assertNotIn("MONARCH", call.kwargs["text"])
        self.u._upload_file.assert_awaited_once()
        self.listener.on_upload_error.assert_not_awaited()
        self.listener.on_upload_complete.assert_awaited_once()

    async def test_cancel_while_waiting(self):
        self.client.send_message.side_effect = self.wait(38)
        self.pause.side_effect = lambda _: setattr(self.listener, "is_cancelled", True)
        self.assertFalse(await self.u._msg_to_reply())
        self.pause.assert_awaited_once()
        self.client.send_message.assert_awaited_once()
        self.listener.on_upload_error.assert_not_awaited()

    async def test_copy_wait_does_not_resend_start(self):
        self.listener.leech_dest = "-10077|12"
        self.start.copy.side_effect = [self.wait(31), object()]
        self.assertTrue(await self.u._msg_to_reply())
        self.client.send_message.assert_awaited_once()
        self.assertEqual(self.start.copy.await_count, 2)
        self.assertEqual(self.start.copy.await_args.kwargs["message_thread_id"], 12)

    async def test_permanent_error_stops_before_files(self):
        self.client.send_message.side_effect = ValueError("chat unavailable")
        self.u._user_settings = AsyncMock()
        self.u._upload_file = AsyncMock()
        await self.u.upload()
        self.listener.on_upload_error.assert_awaited_once_with("chat unavailable")
        self.u._upload_file.assert_not_awaited()
        self.pause.assert_not_awaited()

    async def test_duplicate_error_cleanup(self):
        from html import escape
        src = ROOT/"bot/helper/listeners/task_listener.py"
        node = next(n for n in ast.walk(ast.parse(src.read_text()))
                    if isinstance(n,ast.AsyncFunctionDef) and n.name=="on_upload_error")
        env = dict(task_dict_lock=asyncio.Lock(), task_dict={1:object()}, queue_dict_lock=asyncio.Lock(),
                   queued_dl={}, queued_up={}, non_queued_dl=set(), non_queued_up={1},
                   start_from_queued=AsyncMock(), sleep=AsyncMock(), clean_download=AsyncMock(),
                   escape=escape, send_message=AsyncMock())
        from functools import wraps
        env["wraps"] = wraps
        load_functions("bot/helper/listeners/task_listener.py", {"_batch_notification"}, env)
        exec(compile(ast.Module([node],[]),str(src),"exec"),env)
        listener = types.SimpleNamespace(mid=1, name="movie.mp4", tag="test", message=object(),
                    dir="/fake", up_dir="", thumb=None, clean=AsyncMock(), is_super_chat=False,
                    batch=object(), batch_result=None)
        await asyncio.gather(*(env["on_upload_error"](listener, reason)
                               for reason in ("first failure", "secondary failure")))
        env["send_message"].assert_awaited_once()
        env["clean_download"].assert_awaited_once()
        env["start_from_queued"].assert_awaited_once()
        self.assertEqual(listener.batch_result,"failed")
        self.assertFalse(env["non_queued_up"])


class OriginalUploaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_media_and_document_preference(self):
        cases=[("movie.mp4",(True,True,False),"video"),("song.mp3",(False,True,False),"audio"),
               ("picture.jpg",(False,False,True),"photo"),("archive.zip",(False,False,False),"document"),
               ("forced.mp4",(True,False,False),"document")]
        for name,kind,method in cases:
            with self.subTest(name=name),tempfile.TemporaryDirectory() as d:
                source=Path(d,name)
                source.write_bytes(b"sample")
                job=dict(_id="a"*32,user_id=1,split_size=100,kind="telegram",as_doc=name.startswith("forced"),
                         destinations=[dict(chat=123,topic=5)])
                sender=AsyncMock(return_value=types.SimpleNamespace(id=22))
                bot_module.user_data[1]={"LEECH_PREFIX":"custom-"}
                try:
                    with patch.dict(uploader_env,get_document_type=AsyncMock(return_value=kind)), \
                         patch.object(bot,"send_"+method,sender,create=True):
                        await Uploads(job,FakeReceipts(),Path(d,"parts")).upload(dict(index=0,name=name,size=6),source)
                    sender.assert_awaited_once()
                    args=sender.await_args.kwargs
                    self.assertEqual(args["caption"],"custom-"+name)
                    self.assertEqual(Path(args[method]).name,"custom-"+name)
                    self.assertEqual(args["message_thread_id"],5)
                    self.assertEqual(source.read_bytes(),b"sample")
                    self.assertFalse(list(Path(d,"parts").iterdir()))
                finally:
                    bot_module.user_data.clear()

class ConversionTests(unittest.IsolatedAsyncioTestCase):
    def test_filters_and_budget(self):
        from bot.helper.auto_cycle.planner import parse_conversion, conversion_target
        from bot.helper.auto_cycle import cycle_args
        flags = {"link":"", "-cv":"", "-up":""}
        parser = original_function("bot/helper/ext_utils/bot_utils.py", "arg_parser",
            Config=types.SimpleNamespace(DISABLE_MULTI=False, DISABLE_SEED=False, DISABLE_BULK=False))
        for cmd in ("link -ac 1f -cv mp4 + mkv avi", "link -cv mp4 + mkv avi -ac 1f"):
            items, mode = cycle_args(cmd.split(), flags)
            args=flags.copy()
            parser(items,args)
            self.assertEqual(mode,"1f")
            rule=parse_conversion(args["-cv"])
            self.assertEqual(conversion_target("sample.MKV",rule),"mp4")
            self.assertIsNone(conversion_target("sample.webm",rule))
        for ext in ("mkv", "vob", "wmv", "mov", "avi", "flv", "webm", "mpeg", "ts", "m2ts"):
            self.assertEqual(conversion_target(f"a.{ext.upper()}",parse_conversion("mp4")), "mp4")
        self.assertIsNone(conversion_target("a.mp4",parse_conversion("mp4")))
        self.assertIsNone(conversion_target("a.mov",parse_conversion("mp4 - mov avi")))
        for bad in ("../mp4","mp4 +","mp4 mkv"):
            with self.assertRaises(ValueError):
                parse_conversion(bad)
        files=[dict(name="a.mkv",index=1,size=10*GIB)]
        self.assertEqual(plan_batch(files,set(),20*GIB,2*GIB,None,1,1024,rule=rule),[])

    async def test_real_video(self):
        import subprocess, shutil
        from time import time
        from bot.helper.auto_cycle.conversion import prepare_video
        from bot.helper.auto_cycle.planner import parse_conversion
        if not all(shutil.which(t) for t in ("ffmpeg","ffprobe","taskset")) or not hasattr(os,"sched_getaffinity"):
            self.skipTest("Requires Linux and FFmpeg")
        src=ROOT/"bot/helper/ext_utils/media_utils.py"
        cls=next(n for n in ast.parse(src.read_text()).body if isinstance(n,ast.ClassDef) and n.name=="FFMpeg")
        from bot.helper.ext_utils.media_runtime import run_media, probe, cpu_capacity, setting, h264_preset, mp4_reencode_enabled
        import re
        env=dict(run_media=run_media, probe=probe, cpu_capacity=cpu_capacity, setting=setting, h264_preset=h264_preset, mp4_reencode_enabled=mp4_reencode_enabled,
            re=re, is_video_split=lambda _:False, _duration=lambda val:round(float(val or 0)),
            ospath=os.path, time=time, get_media_info=AsyncMock(return_value=(2,None,None)),
            cores=min(os.sched_getaffinity(0)), threads=1, BinConfig=types.SimpleNamespace(FFMPEG_NAME="ffmpeg"),
            create_subprocess_exec=asyncio.create_subprocess_exec, PIPE=asyncio.subprocess.PIPE,
            sleep=asyncio.sleep, wait_for=asyncio.wait_for, time_to_seconds=lambda t: float(t.split(":")[-1]),
            aiopath=types.SimpleNamespace(exists=AsyncMock(side_effect=os.path.exists)),remove=AsyncMock(side_effect=os.remove),
            LOGGER=bot_module.LOGGER)
        exec(compile(ast.Module(body=[cls],type_ignores=[]),str(src),"exec"),env)
        mod=types.ModuleType("bot.helper.ext_utils.media_utils")
        mod.FFMpeg=env["FFMpeg"]
        mod.get_document_type=AsyncMock(return_value=(True,False,False))
        with tempfile.TemporaryDirectory() as d, patch.dict(sys.modules,{mod.__name__:mod}), \
                patch.object(bot_module,"cpu_eater_lock",asyncio.Lock(),create=True), \
                patch.object(controller.MirrorStatus,"STATUS_CONVERT","Convert",create=True):
            source=Path(d,"clip.mkv")
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=s=160x120:d=2","-c:v","mpeg4",str(source)],check=True)
            original=source.read_bytes()
            entry=dict(name="dir/clip.mkv",index=2,size=len(original))
            status=types.SimpleNamespace()
            scratch=Path(d,"scratch")
            for attempt in (1,2):
                try:
                    async with prepare_video(entry,source,scratch,parse_conversion("mp4"),set(),0,status) as (result,path):
                        self.assertEqual(result["name"],"dir/clip.mp4")
                        self.assertEqual(result["size"],path.stat().st_size)
                        self.assertEqual(status.phase,"Convert")
                        self.assertIn(b"mp4",subprocess.check_output(["ffprobe","-v","error","-show_entries","format=format_name",str(path)]))
                        if attempt==1:
                            raise ConnectionError("interrupted upload")
                except ConnectionError:
                    self.assertEqual(attempt,1)
                self.assertEqual(source.read_bytes(),original)
                self.assertEqual(list(scratch.iterdir()),[])
            # Real WMV fallback inside the Auto Cycle scratch directory. The
            # torrent payload remains unchanged and retry staging is removed.
            legacy=Path(d,"legacy.wmv")
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=s=160x120:d=2",
                "-f","lavfi","-i","anullsrc=r=44100:cl=stereo","-t","2",
                "-map","1:a","-map","0:v","-c:a","wmav2","-c:v","wmv2","-threads","1",
                str(legacy)],check=True)
            legacy_original=legacy.read_bytes()
            legacy_entry=dict(name="dir/legacy.wmv",index=3,size=len(legacy_original))
            # A frozen fast job stays fast even if the global default is
            # enabled on restart; no output is substituted for the source.
            with patch.object(config.Config,"FFMPEG_MP4_REENCODE",True,create=True):
                async with prepare_video(legacy_entry,legacy,scratch,parse_conversion("mp4"),set(),0,status,reencode=False) as pair:
                    self.assertEqual(pair,(legacy_entry,legacy))
            self.assertEqual(list(scratch.iterdir()),[])
            # A smart job (including a personal opt-in) remains smart even
            # if the global default switches off between batches.
            with patch.object(config.Config,"FFMPEG_MP4_REENCODE",False,create=True):
                async with prepare_video(legacy_entry,legacy,scratch,parse_conversion("mp4"),set(),0,status,reencode=True) as (result,path):
                    self.assertEqual(result["name"],"dir/legacy.mp4")
                    self.assertCountEqual([stream["codec_name"] for stream in (await probe(path))["streams"]],
                                          ["h264","aac"])
            async with prepare_video(legacy_entry,legacy,scratch,parse_conversion("mp4"),set(),0,status) as (result,path):
                self.assertEqual(result["name"],"dir/legacy.mp4")
                self.assertCountEqual([stream["codec_name"] for stream in (await probe(path))["streams"]],
                                      ["h264","aac"])
                self.assertEqual(legacy.read_bytes(),legacy_original)
            self.assertEqual(list(scratch.iterdir()),[])
            vob=Path(d,"dvd.vob")
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=s=160x120:d=2",
                "-f","lavfi","-i","anullsrc=r=48000:cl=stereo","-t","2",
                "-c:v","mpeg2video","-threads","1","-c:a","ac3","-f","dvd",str(vob)],check=True)
            original_vob=vob.read_bytes()
            vob_entry=dict(name="dir/dvd.vob",index=4,size=len(original_vob))
            async with prepare_video(vob_entry,vob,scratch,parse_conversion("mp4"),set(),0,status) as (result,path):
                self.assertEqual(result["name"],"dir/dvd.mp4")
                self.assertCountEqual([stream["codec_name"] for stream in (await probe(path))["streams"]],
                                      ["h264","ac3"])
                self.assertEqual(vob.read_bytes(),original_vob)
            self.assertEqual(list(scratch.iterdir()),[])
            mod.get_document_type.return_value=(False,True,False)
            async with prepare_video(entry,source,scratch,parse_conversion("mp4"),set(),0,status) as pair:
                self.assertEqual(pair,(entry,source))


class UploadCancellationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.job=dict(_id="a"*32, user_id=1,kind="telegram",split_size=100,
                      destinations=[config.auto_cycle_dump()],
                      status="running",created=0,chat=1,message_id=42,is_leech=True,
                      done=[],total_files=1,total_bytes=6,completed_bytes=0)
        self.jobs=FakeJobs(self.job)
        self.status=controller.CycleStatus(self.job,self.jobs)
        self.status.phase=controller.MirrorStatus.STATUS_UPLOAD

    async def test_pyrogram_cancel_during_session_start(self):
        from functools import wraps
        from bot.helper.auto_cycle.telegram import TelegramUploader
        started=asyncio.Event()
        async def broken_session(**kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise AttributeError("'NoneType' object has no attribute 'close'")
        original=TelegramUploader._upload_file
        @wraps(original)
        async def unsafe_retry(*args,**kwargs):
            raise AssertionError("generic retry wrapper should be bypassed")
        with tempfile.TemporaryDirectory() as d, patch.object(TelegramUploader,"_upload_file",unsafe_retry), \
             patch.object(bot,"send_video",AsyncMock(side_effect=broken_session),create=True) as send, \
             patch.object(bot,"copy_message",AsyncMock(),create=True) as copy, \
             patch.dict(uploader_env,get_document_type=AsyncMock(return_value=(True,True,False))):
            source=Path(d,"clip.mp4")
            source.write_bytes(b"sample")
            receipts=FakeReceipts()
            up=Uploads(self.job,receipts,Path(d,"scratch"))
            up.status=self.status
            task=asyncio.create_task(up.upload(dict(index=0,size=6,name=source.name),source))
            self.status.runner=task
            await asyncio.wait_for(started.wait(),2)
            await self.status.cancel_task()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task,2)
            self.assertEqual(self.jobs.job["status"],"cancelled")
            self.assertEqual(send.await_count,1)
            copy.assert_not_awaited()
            self.assertFalse(any(x["state"]=="confirmed" for x in receipts.rows.values()))
            self.assertFalse(list(Path(d,"scratch").iterdir()))

    async def test_speed_from_telegram_and_reset(self):
        clock=[0.]
        with patch.object(controller,"monotonic",side_effect=lambda:clock[0]):
            async def send(**kwargs):
                clock[0]=1.
                await kwargs["progress"](4,6)
                self.assertEqual(self.status.upload_rate,4)
                clock[0]=2.
                await kwargs["progress"](6,6)
                self.assertEqual(self.status.upload_rate,2)
                return types.SimpleNamespace(id=42)
            with tempfile.TemporaryDirectory() as d, patch.object(bot,"send_document",AsyncMock(side_effect=send),create=True):
                path=Path(d,"data.txt")
                path.write_bytes(b"sample")
                from bot.helper.auto_cycle.telegram import send_file
                await send_file(self.job,path,self.job["destinations"][0],d,status=self.status)
            self.assertEqual(self.status.speed(),"2.0/s")
            clock[0]=12.
            self.assertEqual(self.status.speed(),"0/s")
            self.status.reset_upload()
            self.assertEqual(self.status.upload_rate,0)

    async def test_auto_panel_after_registration(self):
        msg=types.SimpleNamespace(text="/qbleech magnet:?xt=abc -ac",reply_to_message=None,
                                  chat=types.SimpleNamespace(id=1),id=42,link=None)
        listener=types.SimpleNamespace(message=msg,is_qbit=True,is_seedr=False,is_leech=True,
            user=types.SimpleNamespace(username="test"),user_id=1,blacklisted_keywords=[],
            excluded_extensions=[],is_cancelled=False,private_output=False,bot_pm=False,
            user_dict={"FFMPEG_MP4_REENCODE":True},
            user_transmission=False,hybrid_leech=False,smart_autorename=False,name_swap=False,
            thumbnail_layout="",equal_splits=False,media_split=False,max_split_size=100,
            leech_dest="",before_start=AsyncMock())
        helper=sys.modules["bot.helper.telegram_helper.message_utils"]
        snapshots=[]
        async def panel(message):
            snapshots.append([task.phase for task in bot_module.task_dict.values()])
        jobs=types.SimpleNamespace(insert_one=AsyncMock(), find_one=AsyncMock(return_value=None))
        with patch.dict(bot_module.task_dict,{},clear=True), patch.object(controller,"ensure_worker"), \
             patch.object(controller,"collections",return_value=(jobs,None)), \
             patch.object(controller.Qbit,"check_version",AsyncMock()), \
             patch.object(controller.CustomFilters,"sudo",AsyncMock(return_value=True),create=True), \
             patch.object(controller.Config,"DISABLE_TORRENTS",False,create=True), \
             patch.object(controller.Config,"LINKS_LOG_ID","",create=True), \
             patch.object(controller.Config,"FFMPEG_MP4_REENCODE",False,create=True), \
             patch.object(bot,"get_chat",AsyncMock(return_value=msg.chat),create=True), \
             patch.object(helper,"send_status_message",AsyncMock(side_effect=panel),create=True) as show:
            await controller.start_cycle(listener,{"link":"magnet:?xt=abc","-ac":True,"-sp":"100"})
            jobs.insert_one.assert_awaited_once()
            self.assertIs(jobs.insert_one.await_args.args[0]["mp4_reencode"],True)
            self.assertEqual(jobs.insert_one.await_args.args[0]["destinations"],
                             [{"chat":-1001234567890,"topic":42}])
            show.assert_awaited_once_with(msg)
            self.assertEqual(snapshots, [["QueueDl"]])
            jobs.find_one.return_value = {"_id":jobs.insert_one.await_args.args[0]["_id"]}
            await controller.start_cycle(listener,{"link":"magnet:?xt=abc","-ac":True,"-sp":"100"})
            jobs.insert_one.assert_awaited_once()

    async def test_cancel_aliases_and_reply(self):
        lookup=AsyncMock(return_value=self.status)
        cancel=original_function("bot/modules/cancel_task.py","cancel",new_task=lambda f:f,
            task_dict={self.status.mid:self.status}, task_dict_lock=asyncio.Lock(),
            BotCommands=types.SimpleNamespace(CancelTaskCommand=["cancel3","c3"]),
            get_task_by_gid=lookup,Config=types.SimpleNamespace(OWNER_ID=1),
            record_cancellation=lambda *a,**k:None)
        self.status.cancel_task=AsyncMock()
        for command in ["/c3_aaaaaaaa","/cancel3 aaaaaaaa","/cancel3_aaaaaaaa","/cancel3"]:
            msg=types.SimpleNamespace(from_user=types.SimpleNamespace(id=1),chat=types.SimpleNamespace(id=1),
                                     text=command,reply_to_message_id=42)
            await cancel(None,msg)
        self.assertEqual(self.status.cancel_task.await_count,4)
        self.assertEqual(lookup.await_count,3)


class SharedQueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        job={"_id":"a"*32,"status":"running","created":0,"user_id":1,"chat":1,
             "message_id":2,"is_leech":True,"destinations":[config.auto_cycle_dump()]}
        self.status=controller.CycleStatus(job,FakeJobs(job))
        for group in (manager.queued_dl,manager.queued_up,manager.non_queued_dl,manager.non_queued_up):
            self.addCleanup(group.clear)
        for field,value in (("QUEUE_UPLOAD",1),("QUEUE_DOWNLOAD",2),("QUEUE_ALL",0)):
            self.enterContext(patch.object(config.Config,field,value))

    def normal(self,mid):
        return types.SimpleNamespace(mid=mid, force_run=False,force_upload=False,force_download=False)

    def enable_fcfs(self):
        self.enterContext(patch.object(config.Config,"QUEUE_FCFS",True))
        self.addCleanup(manager._order.clear)

    async def test_conversion_and_reverse_finish(self):
        self.enable_fcfs()
        a,b,c = map(self.normal, (100,10,1))
        for x in (a,b,c):
            await manager.check_running_tasks(x)
        self.assertEqual(manager.non_queued_dl,{100,10})
        self.assertEqual(manager.queue_position(1),1)
        manager.non_queued_dl.remove(a.mid)  # conversion, still holds turn
        await manager.start_from_queued()
        self.assertIn(1,manager.non_queued_dl)
        _,last=await manager.check_running_tasks(c,"up")
        _,middle=await manager.check_running_tasks(b,"up")
        self.assertEqual(manager.queue_position(c.mid),3)
        self.assertFalse(last.is_set() or middle.is_set())
        self.assertEqual(await manager.check_running_tasks(a,"up"),(False,None))
        manager.non_queued_up.remove(a.mid)
        await manager.start_from_queued()
        self.assertTrue(middle.is_set())
        self.assertFalse(last.is_set())
        manager.non_queued_up.remove(b.mid)
        await manager.start_from_queued()
        self.assertTrue(last.is_set())
        self.assertFalse(manager._order)

    async def test_rejected_preparation_and_force(self):
        self.enable_fcfs()
        a,b=self.normal(10),self.normal(2)
        a.message=types.SimpleNamespace(text="/leech a")
        b.force_run=True
        entered,release=asyncio.Event(),asyncio.Event()
        @manager.ordered_task
        async def reject(_):
            entered.set()
            await release.wait()
        task=asyncio.create_task(reject(a))
        await entered.wait()
        _,event=await manager.check_running_tasks(b)
        self.assertFalse(event.is_set())
        self.assertFalse(await manager.prioritize_queued(b,"dl"))
        release.set()
        await task
        self.assertTrue(event.is_set())
        self.assertEqual(list(manager._order),[2])

    async def test_late_metadata_does_not_invert_downloads(self):
        self.enable_fcfs()
        config.Config.QUEUE_DOWNLOAD=1
        a,b=self.normal(55),self.normal(32)
        a.message=types.SimpleNamespace(text="/leech a")
        @manager.ordered_task
        async def prepare(first):
            _,later=await manager.check_running_tasks(b)
            self.assertFalse(later.is_set())
            await manager.check_running_tasks(first)
            self.assertEqual(manager.non_queued_dl,{first.mid})
            self.assertFalse(later.is_set())
            # Simulate failure before any engine is registered.
        await prepare(a)
        self.assertEqual(manager.non_queued_dl,{b.mid})

    async def test_failed_head_and_merged_group(self):
        self.enable_fcfs()
        a,b=self.normal(1),self.normal(2)
        await manager.check_running_tasks(a)
        await manager.check_running_tasks(b)
        _,waiting=await manager.check_running_tasks(b,"up")
        manager.non_queued_dl.remove(1)
        await manager.start_from_queued(1)
        self.assertTrue(waiting.is_set())
        # The parked -m representative re-enters after assembly.
        _,merged=await manager.check_running_tasks(a,"up")
        self.assertFalse(merged.is_set())
        manager.non_queued_up.clear()
        await manager.start_from_queued()
        self.assertTrue(merged.is_set())

    async def test_combined_limit_and_cycle_handoff(self):
        self.enable_fcfs()
        config.Config.QUEUE_ALL=1
        status=self.status
        async with controller.slot(status,"dl"):
            _,later=await manager.check_running_tasks(self.normal(5))
            status.handoff=True
        self.assertFalse(later.is_set())
        async with controller.slot(status,"up"):
            self.assertEqual(manager.non_queued_up,{status.mid})
            self.assertFalse(later.is_set())
        self.assertTrue(later.is_set())
        self.assertEqual(manager.non_queued_dl,{5})
        self.assertEqual(list(manager._order),[5])

    async def test_cycle_yields_to_normal_and_requeues(self):
        self.enable_fcfs()
        a=self.normal(10)
        status=self.status
        async with controller.slot(status,"dl"):
            await manager.check_running_tasks(a)
        _,next_upload=await manager.check_running_tasks(a,"up")
        async with controller.slot(status,"up"):
            self.assertFalse(next_upload.is_set())
        self.assertTrue(next_upload.is_set())
        await manager.check_running_tasks(self.normal(11))
        async with controller.slot(status,"dl"):
            self.assertEqual(list(manager._order),[11,status.mid])
        with patch.object(controller,"_run_cycle",AsyncMock(side_effect=RuntimeError("disk full"))):
            with self.assertRaises(RuntimeError):
                await controller.run_cycle(None,status,None)
        self.assertEqual(list(manager._order),[11])

    async def test_live_disable_and_backlog(self):
        self.enable_fcfs()
        first=self.normal(1)
        await manager.check_running_tasks(first)
        for n in (2,3):
            await manager.check_running_tasks(self.normal(n))
            await manager.check_running_tasks(self.normal(n),"up")
        _,queued=await manager.check_running_tasks(self.normal(4))
        self.assertFalse(queued.is_set())
        config.Config.QUEUE_FCFS=False
        await manager.start_from_queued()
        self.assertTrue(queued.is_set())
        self.assertEqual(manager.non_queued_up,{2})
        self.assertFalse(manager._order)

    async def test_parallel_upload_starts_and_combined_override(self):
        self.enable_fcfs()
        config.Config.QUEUE_ALL=3
        config.Config.QUEUE_DOWNLOAD=config.Config.QUEUE_UPLOAD=1
        for n in (1,2,3):
            await manager.check_running_tasks(self.normal(n))
        self.assertEqual(manager.non_queued_dl,{1,2,3})
        for n in (3,2,1):
            await manager.check_running_tasks(self.normal(n),"up")
            if n!=1:
                self.assertFalse(manager.non_queued_up)
        self.assertEqual(manager.non_queued_up,{1,2,3})

    async def test_fcfs_cancel_queued_launcher(self):
        self.enable_fcfs()
        config.Config.QUEUE_DOWNLOAD=1
        await manager.check_running_tasks(self.normal(1))
        entered=asyncio.Event()
        @manager.ordered_task
        async def waiting(listener):
            _,event=await manager.check_running_tasks(listener)
            entered.set()
            await event.wait()
        second=self.normal(2)
        second.message=types.SimpleNamespace(text="/leech https://example.org")
        runner=asyncio.create_task(waiting(second))
        await entered.wait()
        _,third=await manager.check_running_tasks(self.normal(3))
        runner.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await runner
        self.assertNotIn(2,manager._order)
        self.assertNotIn(2,manager.queued_dl)
        manager.non_queued_dl.discard(1)
        await manager.start_from_queued(1)
        self.assertTrue(third.is_set())

    async def test_fcfs_batch_stress(self):
        self.enable_fcfs()
        for total in (0,1,4):
            config.Config.QUEUE_ALL=total
            observed=[]
            async def transfer(n):
                item=self.normal(n)
                queued,wait=await manager.check_running_tasks(item)
                if queued:
                    await wait.wait()
                for _ in range((19-n)%7):
                    await asyncio.sleep(0)
                queued,wait=await manager.check_running_tasks(item,"up")
                if queued:
                    await wait.wait()
                if total:
                    self.assertLessEqual(len(manager.non_queued_dl)+len(manager.non_queued_up),total)
                else:
                    self.assertLessEqual(len(manager.non_queued_up),1)
                    self.assertLessEqual(len(manager.non_queued_dl),2)
                observed.append(n)
                await asyncio.sleep(0)
                manager.non_queued_up.remove(n)
                await manager.start_from_queued()
            await asyncio.wait_for(asyncio.gather(*(transfer(n) for n in range(40))),4)
            if not total or total==1:
                self.assertEqual(observed,list(range(40)))
            self.assertEqual(sorted(observed),list(range(40)))
            self.assertFalse(manager._order)

    async def test_bidirectional_handoff(self):
        normal=self.normal(9)
        async with controller.slot(self.status,"up"):
            self.assertEqual(await manager.check_running_tasks(normal),(False,None))
            waiting,event=await manager.check_running_tasks(normal,"up")
            self.assertTrue(waiting)
            self.assertFalse(event.is_set())
            self.assertFalse(manager.non_queued_dl)
        self.assertTrue(event.is_set())
        self.assertEqual(manager.non_queued_up,{9})
        async with controller.slot(self.status,"dl"):
            self.assertEqual(manager.non_queued_up,{9})
        async def cycle():
            async with controller.slot(self.status,"up"):
                self.assertEqual(manager.non_queued_up,{self.status.mid})
        task=asyncio.create_task(cycle())
        await asyncio.sleep(0)
        self.assertIn(self.status.mid,manager.queued_up)
        manager.non_queued_up.remove(9)
        await manager.start_from_queued()
        await asyncio.wait_for(task,1)
        self.assertFalse(manager.non_queued_up)

    async def test_cancel_waiter(self):
        await manager.check_running_tasks(self.normal(3),"up")
        async def queued():
            async with controller.slot(self.status,"up"):
                self.fail("should not get a slot")
        task=asyncio.create_task(queued())
        await asyncio.sleep(0)
        self.assertIn(self.status.mid,manager.queued_up)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(manager.queued_up)
        self.assertEqual(manager.non_queued_up,{3})

    async def test_separate_limits_and_combined_override(self):
        config.Config.QUEUE_UPLOAD=2
        for kind,start in [("dl",1),("up",4)]:
            for n in range(3):
                queued,_=await manager.check_running_tasks(self.normal(start+n),kind)
                self.assertEqual(queued,n==2)
        config.Config.QUEUE_ALL=4
        manager.non_queued_dl.remove(1)
        await manager.start_from_queued()
        self.assertEqual(manager.non_queued_up,{4,5,6})
        self.assertIn(3,manager.queued_dl)
        manager.non_queued_up.clear()
        await manager.start_from_queued()
        for n in (7,8,9):
            queued,_=await manager.check_running_tasks(self.normal(n))
            self.assertEqual(queued,n==9)
        self.assertEqual(len(manager.non_queued_dl),4)

    async def test_force_respects_hard_cap(self):
        await manager.check_running_tasks(self.normal(1),"up")
        _,first=await manager.check_running_tasks(self.normal(2),"up")
        priority=self.normal(3)
        _,last=await manager.check_running_tasks(priority,"up")
        self.assertFalse(await manager.prioritize_queued(priority,"up"))
        self.assertFalse(last.is_set())
        manager.non_queued_up.remove(1)
        await manager.start_from_queued()
        self.assertTrue(last.is_set())
        self.assertFalse(first.is_set())
        self.assertEqual(manager.non_queued_up,{3})

    async def test_changed_dump_while_queued(self):
        await manager.check_running_tasks(self.normal(1),"up")
        async def cycle():
            async with controller.slot(self.status,"up"):
                self.fail("must pause before sending")
        task=asyncio.create_task(cycle())
        await asyncio.sleep(0)
        with patch.object(config.Config,"AUTO_CYCLE_DUMP_CHAT","-1001234567890|88"):
            manager.non_queued_up.clear()
            await manager.start_from_queued()
            with self.assertRaises(controller.DumpChanged):
                await asyncio.wait_for(task,1)
        self.assertFalse(manager.non_queued_up)

    async def test_dump_required(self):
        listener=types.SimpleNamespace(is_qbit=True,is_seedr=False,is_leech=True,message=object())
        with patch.object(config.Config,"DISABLE_TORRENTS",False,create=True), patch.object(
                controller,"collections") as db,patch.object(controller,"send_message",AsyncMock()) as send:
            for value in ("","-100123|0","bad",42):
                with patch.object(config.Config,"AUTO_CYCLE_DUMP_CHAT",value):
                    await controller.start_cycle(listener,{"-ac":True})
                    self.assertIn("AUTO_CYCLE_DUMP_CHAT",send.await_args.args[1])
            await controller.start_cycle(listener,{"-ac":True,"-up":"-10022"})
            db.assert_not_called()
        with self.assertRaises(ValueError):
            controller.check_saved_dump({"is_leech":True,"destinations":[{"chat":-10022}]})

    async def test_420_files(self):
        job=dict(self.status.job,kind="telegram",name="A & B",destinations=[config.auto_cycle_dump()],
                 completed_bytes=456,done=list(range(420)),total_files=420,username="test")
        class Rows:
            def find(self,query): return self
            def sort(self,order): return self
            def batch_size(self,count): return self
            async def __aiter__(self):
                for i in range(420):
                    yield {"_id":f"job:tg:{i}:0:0","name":f"test & <{i}>.mp4",
                           "chat":-1001234567890,"message_id":i+1}
        pages=[page async for page in controller.completion_pages(job,Rows())]
        self.assertTrue(all(len(page.encode())<=3900 for page in pages))
        self.assertIn("420/420",pages[0])
        self.assertIn("A &amp; B",pages[0])
        self.assertIn("1.</b>",pages[0])
        text="".join(pages)
        self.assertEqual(text.count("<a href="),420)
        self.assertIn('420.</b> <a href="https://t.me/c/1234567890/42/420">test &amp; &lt;419&gt;.mp4',text)
        self.assertNotIn("Speed",text)


class StatusAndNetworkTests(unittest.IsolatedAsyncioTestCase):
    def module(self, name, path):
        spec = importlib.util.spec_from_file_location(name, ROOT / path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    async def test_render_and_eta(self):
        from time import time
        job = dict(_id="c"*32, user_id=12, chat=1, message_id=10, created=time()-90,
                   done=[0], total_files=5, completed_bytes=100, total_bytes=500,
                   name="A < B", is_leech=True, batch_number=2,
                   batch=[dict(index=0,size=100),dict(index=1,size=200)])
        cycle=controller.CycleStatus(job,FakeJobs(job))
        cycle.phase="Download"
        cycle.dlspeed=10
        cycle.batch_downloaded=120
        self.assertEqual(float(cycle.eta()),8)
        cycle.phase="Upload"
        cycle.source_size=200
        cycle.payload_size=400
        cycle.part_offset=100
        cycle.current_bytes=100
        cycle.upload_rate=20
        self.assertEqual(cycle.batch_values(),(200,300))
        self.assertEqual(float(cycle.eta()),10)
        with patch.dict(sys.modules):
            stub("bot.helper.telegram_helper.bot_commands",
                 BotCommands=types.SimpleNamespace(CancelTaskCommand=["cancel3","c3"]))
            from html import unescape
            from re import sub, findall
            env=dict(__package__="bot.helper.ext_utils",normalize_theme=lambda x:x,render_panel=lambda text,*a,**kw:text,get_specific_tasks=AsyncMock(return_value=[cycle]),
                     status_dict={}, unescape=unescape, sub=sub, findall=findall, LOGGER=logging.getLogger("test"),
                     task_dict={cycle.mid: cycle}, non_queued_dl=set(), non_queued_up={cycle.mid},
                     queued_dl={}, queued_up={},
                     Config=types.SimpleNamespace(STATUS_LIMIT=5),ButtonMaker=lambda:unittest.mock.Mock(),
                     ButtonStyle=types.SimpleNamespace(PRIMARY=1),time=time,escape=controller.escape,
                     iscoroutinefunction=asyncio.iscoroutinefunction,MirrorStatus=controller.MirrorStatus,
                     resource_snapshot=AsyncMock(return_value=(20,40,1024,25)),DOWNLOAD_DIR=".",
                     bot_start_time=time()-60, SIZE_UNITS=["B","KB"])
            load_functions("bot/helper/ext_utils/status_utils.py",
                {"MirrorStatus","get_readable_message","stats_footer","get_readable_time","get_readable_file_size",
                 "get_progress_bar_string","status_units","short_status_text","compact_status_task",
                 "render_status_task", "status_header", "status_monitor", "status_queue_line",
                 "status_time_seconds", "status_duration", "status_timing_line"},env)
            buttons = unittest.mock.Mock()
            env["ButtonMaker"] = lambda: buttons
            with patch.object(controller, "get_readable_time", env["get_readable_time"]):
                msg,_=await env["get_readable_message"](1,False)
            buttons.data_button.assert_any_call("AC 01 · Details", f"acctl open {cycle.gid()}", position="l_body")
            self.assertIn("#AutoCycle", msg)
            self.assertIn("A &lt; B",msg)
            self.assertIn("#2 · 200 / 300",msg)
            self.assertIn("<b>UPLOAD</b> │ <code>20/s</code>",msg)
            self.assertRegex(msg,r"ETA.*10s.*RUN.*Σ")
            self.assertIn("DL 00 · UL 01 · Q 00",msg)
            self.assertIn("/c3_cccccccc",msg)
            self.assertIn("1.00KB [25%]",msg)
            cycle.phase="QueueUp"
            env["non_queued_up"].clear()
            env["queued_up"][cycle.mid] = object()
            msg,_=await env["get_readable_message"](1,False)
            self.assertNotIn("20/s",msg)
            self.assertIn("DL 00 · UL 00 · Q 01",msg)
            self.assertIn("<b>QUEUED UL</b> │ Position 1",msg)

            # An Auto Cycle transfer has two separate tickets but one task card.
            child = controller.CycleStatus(dict(job, batch=[dict(index=2, size=100)],
                                                batch_number=3), FakeJobs(job))
            cycle.queue_mid = cycle.mid - (1 << 64)
            child.queue_mid = cycle.mid - (2 << 64)
            cycle.pipeline_queue_ids = (cycle.queue_mid, child.queue_mid)
            cycle.prefetch_status = child
            cycle.phase = "Upload"
            cycle.last_update = controller.monotonic()
            child.phase = "Download"
            child.dlspeed = 10
            child.batch_downloaded = 40
            env["queued_up"].clear()
            env["non_queued_up"].add(cycle.queue_mid)
            env["non_queued_dl"].add(child.queue_mid)

            with patch.multiple(controller, get_readable_time=env["get_readable_time"],
                                non_queued_up=env["non_queued_up"], non_queued_dl=env["non_queued_dl"],
                                queued_up=env["queued_up"], queued_dl=env["queued_dl"]):
                msg, _ = await env["get_readable_message"](1, False)
                self.assertIn("DL 01 · UL 01 · Q 00", msg)
                self.assertIn("DL 01 · UL 01 · Q 00", env["status_header"](12))
                self.assertIn("<b>FILES</b> <code>1/5</code> · <b>BATCHES</b> <code>1 done</code>", msg)
                self.assertIn("<b>DELIVERED</b> <code>100 / 500</code>", msg)
                self.assertIn("<b>UPLOAD</b> · <code>Batch #2</code>\n│ <code>▰▰▰▰▰▰▱▱▱▱</code> <code>66.7%</code>\n│ <code>200 / 300</code>", msg)
                self.assertIn("<b>DOWNLOAD</b> · <code>Batch #3</code>\n│ <code>▰▰▰▰▱▱▱▱▱▱</code> <code>40.0%</code>\n│ <code>40 / 100</code>", msg)
                self.assertIn("<code>20/s</code> · <b>ETA</b> <code>10s</code>", msg)
                self.assertIn("<code>10/s</code> · <b>ETA</b> <code>6s</code>", msg)
                self.assertIn("#Pipeline", msg)
                self.assertNotIn("#AutoCycle", msg)
                self.assertNotIn("Final", msg)

                # Ensure both themes style the real expanded card, without
                # changing its dynamic data or introducing another logo.
                import runpy
                panel = runpy.run_path(str(ROOT / "bot/helper/telegram_helper/panel_theme.py"))
                for theme in ("ghost", "black_ops"):
                    with patch.dict(env, render_panel=panel["render_panel"],
                                    normalize_theme=panel["normalize_theme"]):
                        env["Config"].BOT_THEME = theme
                        styled, _ = await env["get_readable_message"](1, False)
                    self.assertIn("<code>Batch #2</code>", styled)
                    self.assertIn("<code>Batch #3</code>", styled)
                    self.assertIn("<code>66.7%</code>", styled)
                    self.assertIn("<code>40.0%</code>", styled)
                    self.assertIn("<code>20/s</code>", styled)
                    self.assertIn("<code>10/s</code>", styled)
                    self.assertIn("ᴜᴘʟᴏᴀᴅ" if theme == "ghost" else "<code>UPLOAD</code> ::", styled)
                    self.assertIn("ᴇᴛᴀ" if theme == "ghost" else "<code>ETA</code> ::", styled)
                    self.assertLess(env["status_units"](styled), 3900)
                self.assertIn(("UL BATCH", "#2 · Uploading · 200 / 300 · 66.7%"),
                              cycle.pipeline_status_rows())
                self.assertNotIn("NEXT BATCH", msg)

                # Mixed /status: one pipeline card plus ordinary download
                # and upload queue cards, with actual slot counters.
                def ordinary(mid, title, status):
                    listener = types.SimpleNamespace(
                        mid=mid, user_id=99, subname="", is_super_chat=False,
                        message=types.SimpleNamespace(date=cycle.listener.message.date,
                            from_user=types.SimpleNamespace(id=99, mention=lambda **_: "Other")),
                        progress=True, is_torrent=True, is_qbit=True, mode=("#qBit", "#Leech"))
                    return types.SimpleNamespace(
                        name=lambda: title, status=lambda: status, listener=listener,
                        progress=lambda: "50%", processed_bytes=lambda: "2GB",
                        size=lambda: "4GB", speed=lambda: "10MB/s", eta=lambda: "20s",
                        seeders_num=lambda: 10, leechers_num=lambda: 5,
                        gid=lambda: str(mid).zfill(8))
                normal_dl = ordinary(101, "Ordinary download", "Download")
                normal_up = ordinary(102, "Waiting upload", "QueueUp")
                env["task_dict"].update({101: normal_dl, 102: normal_up})
                env["non_queued_dl"].add(101)
                env["queued_up"][102] = object()
                env["get_specific_tasks"].return_value = [cycle, normal_dl, normal_up]
                mixed, _ = await env["get_readable_message"](1, False)
                self.assertIn("DL 02 · UL 01 · Q 01", mixed)
                self.assertIn("Ordinary download", mixed)
                self.assertIn("Waiting upload", mixed)
                self.assertIn("<b>DATA</b>  <code>2GB / 4GB</code>", mixed)
                self.assertIn("<b>QUEUED UL</b> │ Position 1", mixed)
                self.assertEqual(mixed.count("#Pipeline"), 1)
                self.assertEqual(mixed.count("<b>DELIVERED</b>"), 1)
                self.assertLess(env["status_units"](mixed), 3900)
                env["non_queued_dl"].discard(101)
                env["queued_up"].pop(102)
                env["task_dict"].pop(101)
                env["task_dict"].pop(102)
                env["get_specific_tasks"].return_value = [cycle]

                # A downloaded successor waits in the upload queue, not a second UL.
                child.phase = "QueueUp"
                env["non_queued_dl"].clear()
                env["queued_up"][child.queue_mid] = object()
                msg, _ = await env["get_readable_message"](1, False)
                self.assertIn("DL 00 · UL 01 · Q 01", msg)
                self.assertIn("<b>NEXT BATCH</b>  <code>#3 · Ready · UL queue #1 · 100 / 100 · 100.0%</code>", msg)
                self.assertNotIn("<b>DOWNLOAD</b>", msg)
                self.assertNotIn("<b>DL BATCH</b>", msg)
                self.assertIn("<b>FILES</b> <code>1/5</code> · <b>BATCHES</b> <code>1 done</code>", msg)
                self.assertNotIn("10/s", msg)

                # The reported case: the first upload has finished while the
                # successor is still downloading. No phantom upload.
                env["queued_up"].clear()
                env["non_queued_up"].clear()
                env["non_queued_dl"].add(child.queue_mid)
                cycle.job["batch"] = []
                cycle.phase = controller.MirrorStatus.STATUS_PAUSED
                child.phase = "Download"
                msg, _ = await env["get_readable_message"](1, False)
                self.assertIn("DL 01 · UL 00 · Q 00", msg)
                self.assertIn("<b>BATCHES</b> <code>2 done</code>", msg)
                self.assertNotIn("<b>UL BATCH</b>", msg)
                self.assertNotIn("<b>UPLOAD</b>", msg)
                self.assertIn("<b>DOWNLOAD</b> · <code>Batch #3</code>\n│ <code>▰▰▰▰▱▱▱▱▱▱</code> <code>40.0%</code>\n│ <code>40 / 100</code>", msg)
                self.assertEqual(msg.count("10/s"), 1)
                self.assertNotIn("20/s", msg)

                # Last upload was committed, but its ticket may still be
                # active during cleanup. Do not display stale upload metrics.
                cycle.job["batch"] = [dict(index=1, size=200)]
                cycle.job["done"] = [0, 1]
                cycle.phase = "Upload"
                env["non_queued_up"].add(cycle.queue_mid)
                msg, _ = await env["get_readable_message"](1, False)
                self.assertIn("<b>BATCHES</b> <code>2 done</code>", msg)
                self.assertNotIn("<b>UPLOAD</b>", msg)
                self.assertNotIn("<b>UL BATCH</b>", msg)

                # After promotion or restart, don't count a planned batch as
                # complete. Keep its queue state visible without a speed row.
                cycle.prefetch_status = None
                cycle.job["batch"] = [dict(index=2, size=100)]
                cycle.job["batch_number"] = 3
                cycle.queue_mid = child.queue_mid
                cycle.phase = "QueueUp"
                env["non_queued_dl"].clear()
                env["non_queued_up"].clear()
                env["queued_up"][cycle.queue_mid] = object()
                msg, _ = await env["get_readable_message"](1, False)
                self.assertIn("<b>BATCHES</b> <code>2 done</code>", msg)
                self.assertIn("<b>UL QUEUE</b>  <code>#3 · Queued · #1", msg)
                self.assertNotIn("<b>UPLOAD</b>", msg)
                self.assertNotIn("<b>DOWNLOAD</b>", msg)

                # First batch not yet selected or delivered.
                cycle.job["batch"] = []
                cycle.job.pop("batch_number")
                cycle.job["done"] = []
                cycle.phase = controller.MirrorStatus.STATUS_METADATA
                env["queued_up"].clear()
                env["non_queued_dl"].add(cycle.queue_mid)
                msg, _ = await env["get_readable_message"](1, False)
                self.assertIn("<b>BATCHES</b> <code>0 done</code>", msg)
                self.assertIn("<b>DL STATE</b>  <code>#1 · Preparing (Metadata)</code>", msg)
                self.assertNotIn("<b>UPLOAD</b>", msg)
                self.assertNotIn("<b>DOWNLOAD</b>", msg)

                # The final upload is proven by the verified manifest's
                # eligible file count, not by guessing from the batch number.
                cycle.job.update(batch=[dict(index=4, size=100)], batch_number=5,
                                 done=[0, 1, 2, 3], completed_bytes=400, total_files=5,
                                 manifest="verified")
                cycle.phase = "Upload"
                cycle.source_size = cycle.payload_size = 100
                cycle.part_offset = 0
                cycle.current_bytes = 30
                cycle.upload_rate = 20
                cycle.last_update = controller.monotonic()
                env["non_queued_dl"].clear()
                env["non_queued_up"].add(cycle.queue_mid)
                msg, _ = await env["get_readable_message"](1, False)
                self.assertIn("DL 00 · UL 01 · Q 00", msg)
                self.assertIn("<b>DELIVERED</b> <code>400 / 500</code>", msg)
                self.assertIn("<b>FILES</b> <code>4/5</code> · <b>BATCHES</b> <code>4 done</code>", msg)
                self.assertIn("<b>UPLOAD</b> · <code>Batch #5 · Final</code>\n│ <code>▰▰▰▱▱▱▱▱▱▱</code> <code>30.0%</code>", msg)
                self.assertNotIn("<b>DOWNLOAD</b>", msg)
                self.assertTrue(any("Final" in value for _, value in cycle.pipeline_status_rows()))
                cycle.job.pop("manifest")
                msg, _ = await env["get_readable_message"](1, False)
                self.assertIn("<b>UPLOAD</b> · <code>Batch #5</code>", msg)
                self.assertNotIn("Final", msg)
                cycle.job["manifest"] = "verified"
                cycle.job["total_files"] = 6
                msg, _ = await env["get_readable_message"](1, False)
                self.assertNotIn("Final", msg)

    async def test_cgroup_v1_and_v2(self):
        mod=self.module("resources","bot/helper/ext_utils/resource_stats.py")
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            mod._groups=lambda _: [root]
            for v2 in (False,True):
                for path in root.iterdir(): path.unlink()
                if v2:
                    (root/"cpu.max").write_text("50000 100000")
                    (root/"cpu.stat").write_text("usage_usec 100000")
                    (root/"memory.current").write_text("250")
                    (root/"memory.max").write_text("1000")
                else:
                    (root/"cpu.cfs_quota_us").write_text("50000")
                    (root/"cpu.cfs_period_us").write_text("100000")
                    (root/"cpuacct.usage").write_text("100000000")
                    (root/"memory.usage_in_bytes").write_text("250")
                    (root/"memory.limit_in_bytes").write_text("1000")
                def advance(_):
                    if v2: (root/"cpu.stat").write_text("usage_usec 350000")
                    else: (root/"cpuacct.usage").write_text("350000000")
                mod.sleep=advance
                mod.monotonic=unittest.mock.Mock(side_effect=[1,2])
                with patch.object(mod.psutil,"disk_usage",return_value=types.SimpleNamespace(free=200,total=800)) as disk:
                    self.assertEqual(mod._sample("."),(50,25,200,25))
                    disk.assert_called_once()

    async def test_speedtest_local_http(self):
        from aiohttp import web
        with patch.dict(sys.modules), patch.object(sys.modules["bot.helper.telegram_helper.message_utils"],
                                                   "edit_message",AsyncMock(),create=True):
            stub("bot.helper.ext_utils.bot_utils",new_task=lambda f:f)
            mod=self.module("bot.modules.speedtest","bot/modules/speedtest.py")
            counts=[]
            # Use small deterministic payloads for the loopback integration.
            mod._sample_size=lambda *_: 2*mod._MIB
            expected=[mod._MIB,2*mod._MIB,2*mod._MIB,2*mod._MIB]
            async def download(request):
                return web.Response(body=bytes(int(request.query["bytes"])))
            async def upload(request):
                counts.append(sum([len(block) async for block in request.content.iter_chunked(65536)]))
                return web.Response(text="OK")
            async def failed(request):
                return web.Response(status=403)
            async def backup(request):
                return web.Response(body=bytes(int(request.query.get("ckSize",0))*1024**2))
            app=web.Application()
            app.router.add_get("/backup/garbage.php",backup)
            app.router.add_get("/backup/empty.php",backup)
            app.router.add_post("/backup/empty.php",upload)
            app.router.add_route("*","/failed/{path}",failed)
            app.router.add_get("/__down",download)
            app.router.add_post("/__up",upload)
            runner=web.AppRunner(app)
            await runner.setup()
            try:
                site=web.TCPSite(runner,"127.0.0.1",0)
                await site.start()
                mod._TARGET=f"http://127.0.0.1:{runner.addresses[0][1]}"
                mod.send_message=AsyncMock(return_value=object())
                await mod.speedtest(None,object())
                self.assertEqual(counts,expected)
                self.assertIn("Mbps",mod.edit_message.await_args.args[1])
                self.assertEqual(mod._rate(1000000,1),"8.00 Mbps (1.00 MB/s)")
                await mod.speedtest(None,object())
                self.assertEqual(counts,expected)
                self.assertRegex(mod.send_message.await_args.args[1], r"Please wait [0-9]+s")
                mod._next_run=0
                original=mod._TARGET
                mod._BACKUP=original+"/backup"
                mod._TARGET=original+"/failed"
                report=await mod.measure()
                self.assertEqual(report.count("LibreSpeed AMS"),3)
                self.assertEqual(counts,expected*2)
                mod._BACKUP=mod._TARGET
                report=await mod.measure()
                self.assertIn("Download · HTTP 403",report)
                self.assertEqual(report.count("Unavailable"),3)
                mod._TARGET=original
                original_probe=mod._probe
                async def fail_upload(session, backup, stage, size):
                    if stage=="Upload":
                        raise TimeoutError()
                    return await original_probe(session,backup,stage,size)
                mod._probe=fail_upload
                report=await mod.measure()
                self.assertIn("Mbps",report)
                self.assertIn("Upload · timed out",report)
                self.assertEqual(report.count("Unavailable"),1)
                mod.measure=AsyncMock(side_effect=TimeoutError())
                await mod.speedtest(None,object())
                self.assertIn("timed out",mod.edit_message.await_args.args[1])
            finally:
                await runner.cleanup()

    async def test_speedtest_adaptive_median_and_bounds(self):
        with patch.dict(sys.modules), patch.object(sys.modules["bot.helper.telegram_helper.message_utils"],
                                                   "edit_message",AsyncMock(),create=True):
            stub("bot.helper.ext_utils.bot_utils",new_task=lambda f:f)
            mod=self.module("bot.modules.speedtest","bot/modules/speedtest.py")
            self.assertEqual(mod._sample_size(mod._MIB,0.001),32*mod._MIB)
            self.assertEqual(mod._sample_size(mod._MIB,5),mod._MIB)
            # A deliberately unrealistic fast warmup and an outlier sample
            # must not dominate the median of the three larger samples.
            sizes=[]
            rates=iter([2e9,10e6,100e6,12e6])
            async def transfer(_,backup,stage,size):
                sizes.append(size)
                return size/next(rates)
            mod._transfer=transfer
            result,note=await mod._throughput(None,False,"Download")
            self.assertEqual(result,"96.00 Mbps (12.00 MB/s)")
            self.assertIn("variable",note)
            self.assertEqual(sizes[0],mod._MIB)
            self.assertLessEqual(sum(sizes),97*mod._MIB)
            # A rejected larger upload reduces the subsequent size and
            # doesn't treat the rejected request as a successful sample.
            sizes.clear()
            async def reject(_,backup,stage,size):
                sizes.append(size)
                if size>8*mod._MIB:
                    raise mod.ProbeError("HTTP 413")
                return size/100e6
            mod._transfer=reject
            result,note=await mod._throughput(None,False,"Upload")
            self.assertEqual(result,"800.00 Mbps (100.00 MB/s)")
            self.assertEqual(sizes,[mod._MIB,32*mod._MIB,8*mod._MIB,8*mod._MIB])
            self.assertIn("2/3 samples",note)
            # Stream exact bytes with no giant allocation.
            counter=[0]
            chunks=[len(block) async for block in mod._payload(2*mod._CHUNK+5,counter)]
            self.assertEqual(chunks,[mod._CHUNK,mod._CHUNK,5])
            self.assertEqual(counter[0],sum(chunks))

    def test_command_suffix(self):
        with patch.object(config.Config,"CMD_SUFFIX","3",create=True):
            mod=self.module("bot.helper.telegram_helper.bot_commands","bot/helper/telegram_helper/bot_commands.py")
            self.assertEqual(mod.BotCommands.SpeedTestCommand,["speedtest3","stest3"])


class PhotoAlbumTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from bot.helper.mirror_leech_utils.upload_utils import photo_albums
        self.helpers = photo_albums
        self.ns = types.SimpleNamespace
        self.seq = 100
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.chat = self.ns(id=-100123, type=self.ns(name="SUPERGROUP"))
        self.client = self.ns()
        self.listener = self.ns(user_id=1, user_dict={}, thumb=None, client=self.client,
            up_dest=self.chat.id, chat_thread_id=42, user_transmission=False, hybrid_leech=False,
            is_cancelled=False, is_super_chat=True, as_doc=False, leech_dest=None,
            message=self.ns(chat=self.chat, message_thread_id=12), pm_msg=None,
            on_upload_error=AsyncMock(), on_upload_complete=AsyncMock(), name="photos")
        self.u = uploader_env["TelegramUploader"](self.listener, self.folder)
        self.u._sent_msg = self.message()
        self.u._private_output = False
        self.u._photo_album_size = 10
        self.u._user_settings = AsyncMock()
        self.u._msg_to_reply = AsyncMock(return_value=True)
        self.u._prepare_file = AsyncMock(side_effect=lambda name, _: "<b>" + name + "</b>")
        self.sizes = []
        self.staged = []
        self.singles = []

        async def stage(client, chat, path, progress, retry, cancelled):
            cancelled()
            self.assertTrue(Path(path).exists())
            size = Path(path).stat().st_size
            await progress(size, size)
            self.staged.append(Path(path).name)
            return "id-" + Path(path).name

        async def publish(client, chat, topic, staged, retry, plain_caption):
            self.assertEqual(topic, 42)
            self.assertEqual(chat, self.chat.id)
            self.sizes.append(len(staged))
            return [self.message() for _ in staged]

        async def individual(caption, name, original):
            self.singles.append(name)
            self.u._sent_msg = self.message()
            return True

        async def sync(fn, *args):
            return fn(*args)

        self.u._upload_file = AsyncMock(side_effect=individual)
        self.stage = AsyncMock(side_effect=stage)
        self.publish = AsyncMock(side_effect=publish)
        self.enterContext(patch.dict(uploader_env, Config=self.ns(LEECH_DUMP_CHAT="-100123|42",
                CLEAN_LOG_MSG=False, BOT_PM=False), TgClient=self.ns(bot=self.client),
            natsorted=sorted, sync_to_async=sync, walk=os.walk, sleep=AsyncMock(),
            aiopath=self.ns(exists=AsyncMock(side_effect=os.path.exists),
                            getsize=AsyncMock(side_effect=os.path.getsize)),
            remove=AsyncMock(side_effect=os.remove),
            stage_photo=self.stage, publish_photos=self.publish,
            delete_message=AsyncMock(), InputMediaPhoto=lambda media, caption="", **kw: self.ns(media=media, caption=caption, **kw),
            InputMediaDocument=lambda **kw: self.ns(**kw), InputMediaVideo=lambda **kw: self.ns(**kw)))

    def message(self, **kwargs):
        self.seq += 1
        return self.ns(id=self.seq, chat=self.chat, link=f"https://t.me/c/123/42/{self.seq}", **kwargs)

    def photo(self, name):
        from PIL import Image
        path = Path(self.folder, name)
        path.parent.mkdir(parents=True,exist_ok=True)
        Image.new("RGB", (120, 120)).save(path)
        return path

    async def test_100_photos_ten_albums_and_100_links(self):
        files = [self.photo(f"{i:03}.jpg") for i in range(100)]
        size = sum(p.stat().st_size for p in files)
        await self.u.upload()
        self.assertEqual(self.sizes, [10]*10)
        self.assertEqual(self.singles, [])
        self.assertEqual(len(self.u._msgs_dict), 100)
        self.assertEqual(self.u.processed_bytes, size)
        self.assertFalse(list(Path(self.folder).iterdir()))
        self.listener.on_upload_complete.assert_awaited_once()
        self.assertEqual(self.listener.on_upload_complete.await_args.args[2:], (100,0))

    async def test_mixed_files_and_singleton_across_directories(self):
        for i in range(11):
            self.photo(f"one/{i:02}.jpg")
        Path(self.folder, "one/11.mp4").write_bytes(b"video")
        for i in range(5):
            self.photo(f"two/{i:02}.png")
        for i in range(5):
            self.photo(f"three/{i:02}.jpeg")
        await self.u.upload()
        self.assertEqual(self.sizes, [10,10])
        self.assertEqual(self.singles, ["10.jpg","11.mp4"])
        self.assertEqual(len(self.u._msgs_dict),22)

    async def test_disabled_and_force_document(self):
        for disabled in (True, False):
            self.u._photo_album_size = 0 if disabled else 10
            self.listener.as_doc = not disabled
            for i in range(3):
                self.photo(f"{i}.jpg")
            await self.u.upload()
        self.stage.assert_not_awaited()
        self.assertEqual(len(self.singles),6)

    async def test_rejected_album_retries_only_as_singles(self):
        from pyrogram.errors import BadRequest
        for i in range(3):
            self.photo(f"{i}.jpg")
        self.publish.side_effect = BadRequest("PHOTO_INVALID")
        await self.u.upload()
        self.assertEqual(self.singles,["0.jpg","1.jpg","2.jpg"])
        self.assertEqual(self.u.processed_bytes,0)
        self.assertEqual(len(self.u._msgs_dict),3)
        self.assertEqual(self.u._corrupted,0)

    async def test_uncertain_album_does_not_resend(self):
        for i in range(3):
            self.photo(f"{i}.jpg")
        self.publish.side_effect = TimeoutError("uncertain delivery")
        await self.u.upload()
        self.assertEqual(self.singles,[])
        self.assertEqual(self.u._corrupted,3)
        self.assertEqual(len(list(Path(self.folder).iterdir())),3)
        self.listener.on_upload_error.assert_awaited_once()

    async def test_cancel_before_album_publish(self):
        for i in range(3):
            self.photo(f"{i}.jpg")
        async def stage(*args):
            self.listener.is_cancelled = True
            return "id"
        self.stage.side_effect = stage
        await self.u.upload()
        self.publish.assert_not_awaited()
        self.assertFalse(self.singles)
        self.listener.on_upload_complete.assert_not_awaited()

    async def test_pm_and_custom_album_copy(self):
        self.u._bot_pm = True
        self.client.copy_media_group = AsyncMock(side_effect=lambda **_: [self.message() for i in range(3)])
        for i in range(3):
            self.photo(f"{i}.jpg")
        await self.u.upload()
        self.assertEqual(len(self.u._pm_msgs_dict),3)
        self.assertEqual(self.client.copy_media_group.await_count,1)
        self.assertEqual(len(self.u._msgs_dict),3)
        self.u._custom_chat_id = -10077
        self.u._custom_thread_id = 8
        self.listener.leech_dest = "-10077|8"
        for i in range(3):
            self.photo(f"custom{i}.jpg")
        await self.u.upload()
        self.assertEqual(len(self.u._custom_msgs_dict),3)
        self.assertEqual(self.client.copy_media_group.await_args.kwargs["message_thread_id"],8)

    async def test_split_regroup_keeps_names_and_originals_on_partial_reply(self):
        self.u._media_group = True
        old = [self.message(document=self.ns(file_id="file"+str(i)),
                caption="original", caption_entities=[], reply_to_message=None) for i in range(2)]
        self.u._msgs_dict = {old[0].link:"part1", old[1].link:"part2"}
        refs = [(m.chat.id,m.id) for m in old]
        self.client.get_messages = AsyncMock(side_effect=old+old)
        self.client.send_media_group = AsyncMock(return_value=[self.message()])
        self.u._media_dict["documents"]["split"] = refs
        await self.u._flush_split_groups()
        uploader_env["delete_message"].assert_not_awaited()
        self.assertEqual(self.u._msgs_dict, {old[0].link:"part1", old[1].link:"part2"})
        new = [self.message(),self.message()]
        self.client.send_media_group.return_value = new
        self.u._media_dict["documents"]["split"] = refs
        await self.u._flush_split_groups()
        self.assertEqual(self.u._msgs_dict, {new[0].link:"part1", new[1].link:"part2"})
        self.assertEqual(uploader_env["delete_message"].await_count,2)
        self.assertEqual(self.client.send_media_group.await_args.kwargs["message_thread_id"],42)

    async def test_single_screenshot_remainder(self):
        first = self.u._sent_msg
        group = [self.message() for _ in range(10)]
        last = self.message()
        first.reply_media_group = AsyncMock(return_value=group)
        group[-1].reply_photo = AsyncMock(return_value=last)
        await self.u._send_screenshots(self.folder, [f"{i}.jpg" for i in range(11)])
        first.reply_media_group.assert_awaited_once()
        group[-1].reply_photo.assert_awaited_once()
        self.assertIs(self.u._sent_msg,last)

    async def test_stage_and_publish_use_file_ids_and_caption_fallback(self):
        from pyrogram.errors import BadRequest
        import pyrogram
        ns = self.ns
        raw = ns(functions=ns(messages=ns(UploadMedia=lambda **kw: ns(**kw))),
                 types=ns(InputMediaUploadedPhoto=lambda **kw: ns(**kw)))
        types_stub = ns(Photo=ns(_parse=lambda client, photo: ns(sizes=[ns(file_id="telegram-photo-id")])))
        media_cls = lambda **kw: ns(**kw)
        types_mod = ns(InputMediaPhoto=media_cls)
        enums = uploader_env["enums"]
        progress = AsyncMock()
        client = ns(save_file=AsyncMock(return_value="input-file"),
                    resolve_peer=AsyncMock(return_value="peer"),
                    invoke=AsyncMock(return_value=ns(photo="raw-photo")),
                    send_media_group=AsyncMock(side_effect=[
                        BadRequest("ENTITY_BOUNDS_INVALID"),[self.message(),self.message()]]))
        async def retry(fn,*args,**kwargs):
            return await fn(*args,**kwargs)
        with patch.object(pyrogram,"raw",raw,create=True), \
             patch.object(pyrogram,"types",types_stub,create=True), \
             patch.object(pyrogram,"enums",enums,create=True), \
             patch.dict(sys.modules,{"pyrogram.types":types_mod}):
            file_id = await self.helpers.stage_photo(client,123,"file.jpg",progress,retry,lambda:None)
            self.assertEqual(file_id,"telegram-photo-id")
            client.save_file.assert_awaited_once_with("file.jpg",progress=progress)
            self.assertEqual(client.invoke.await_args.args[0].media.file,"input-file")
            await self.helpers.publish_photos(client,123,42,[(file_id,"<b>A</b>"),(file_id,"B")],
                                            retry,self.u._plain_caption)
            first,second = client.send_media_group.await_args_list
            self.assertEqual(first.kwargs["media"][0].media,"telegram-photo-id")
            self.assertEqual(first.kwargs["media"][0].parse_mode,"html")
            self.assertEqual(second.kwargs["media"][0].caption,"A")
            self.assertEqual(second.kwargs["media"][0].parse_mode,"off")
            self.assertEqual(second.kwargs["message_thread_id"],42)

    async def test_user_can_disable_legacy_media_group_independently(self):
        self.listener.user_dict = {"MEDIA_GROUP":False,"PHOTO_ALBUM_SIZE":10}
        with patch.dict(uploader_env, Config=self.ns(MEDIA_GROUP=True, PHOTO_ALBUM_SIZE=0)):
            await uploader_env["TelegramUploader"]._user_settings(self.u)
        self.assertFalse(self.u._media_group)
        self.assertEqual(self.u._photo_album_size,10)

    async def test_oversized_photo_is_prepared_for_album(self):
        from PIL import Image
        path = Path(self.folder, "wide.jpg")
        Image.new("RGB", (10001, 32), "blue").save(path)
        original = path.read_bytes()
        self.assertTrue(self.helpers.eligible_photo(str(path), len(original)))
        seen = []
        progress = AsyncMock()
        async def sender(candidate, callback):
            self.assertNotEqual(candidate, str(path))
            self.assertTrue(Path(candidate).is_file())
            with Image.open(candidate) as image:
                w, h = image.size
                self.assertEqual(image.format, "JPEG")
                self.assertLessEqual(max(w, h), 2048)
                self.assertLessEqual(max(w, h), 20 * min(w, h))
            actual = Path(candidate).stat().st_size
            await callback(actual, actual)
            seen.append(candidate)
            return "photo-id"
        self.assertEqual(await self.helpers.send_photo_with_repair(
            str(path), sender, progress, lambda: None), "photo-id")
        self.assertEqual(len(seen), 1)
        progress.assert_awaited_once_with(len(original), len(original))
        self.assertFalse(Path(seen[0]).exists())
        self.assertEqual(path.read_bytes(), original)

    async def test_large_portrait_and_landscape_native_jpeg_downsampling(self):
        from PIL import Image
        from pyrogram.errors import BadRequest
        # The old square draft target did not reduce these JPEGs, causing
        # the 16 MP safety limit to reject them. Exercise preflight AND the
        # Telegram-rejected-but-formally-valid path.
        for name, size, reject_first in (
            ("portrait.jpg", (4000, 6000), True),
            ("landscape.jpg", (6001, 4001), False),
            ("progressive.jpg", (3500, 5000), True),
        ):
            with self.subTest(size=size):
                path = Path(self.folder, name)
                with Image.new("RGB", size, "blue") as img:
                    img.save(path, "JPEG", progressive=name.startswith("progressive"))
                original = path.read_bytes()
                self.assertTrue(self.helpers.eligible_photo(str(path), len(original)))
                attempts = []
                async def sender(candidate, callback):
                    attempts.append(candidate)
                    if reject_first and len(attempts) == 1:
                        self.assertEqual(candidate, str(path))
                        raise BadRequest("PHOTO_INVALID_DIMENSIONS")
                    self.assertNotEqual(candidate, str(path))
                    with Image.open(candidate) as img:
                        w, h = img.size
                        self.assertLessEqual(max(w, h), 2048)
                        self.assertAlmostEqual(w / h, size[0] / size[1], delta=0.003)
                        self.assertEqual(img.format, "JPEG")
                    return "photo-id"
                self.assertEqual(await self.helpers.send_photo_with_repair(
                    str(path), sender, None, lambda: None), "photo-id")
                self.assertEqual(len(attempts), 2 if reject_first else 1)
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse(Path(attempts[-1]).exists())

    async def test_repair_after_explicit_photo_dimension_rejection(self):
        from pyrogram.errors import BadRequest
        path = self.photo("photo.jpg")
        original = path.read_bytes()
        paths = []
        async def sender(candidate, callback):
            paths.append(candidate)
            if len(paths) == 1:
                raise BadRequest("PHOTO_INVALID_DIMENSIONS")
            self.assertTrue(Path(candidate).is_file())
            self.assertNotEqual(candidate, str(path))
            return "photo-id"
        self.assertEqual(await self.helpers.send_photo_with_repair(
            str(path), sender, None, lambda: None), "photo-id")
        self.assertEqual(paths[0], str(path))
        self.assertEqual(len(paths), 2)
        self.assertFalse(Path(paths[-1]).exists())
        self.assertEqual(path.read_bytes(), original)

    async def test_correct_extension_from_content_without_reencoding(self):
        from PIL import Image, features
        cases = [("No image extension (2017)", "JPEG", ".jpg"),
                 ("PNG mislabeled.jpg", "PNG", ".png"),
                 ("JPEG mislabeled.png", "JPEG", ".jpg")]
        if features.check("webp"):
            cases.append(("WebP without extension", "WEBP", ".webp"))
        for name, image_format, suffix in cases:
            with self.subTest(name=name):
                path = Path(self.folder, name)
                Image.new("RGB", (120, 80), "blue").save(path, format=image_format)
                original = path.read_bytes()
                self.assertTrue(self.helpers.eligible_photo(str(path), len(original)))
                seen = []
                progress = AsyncMock()
                async def sender(candidate, callback):
                    seen.append(candidate)
                    self.assertNotEqual(candidate, str(path))
                    self.assertEqual(Path(candidate).suffix, suffix)
                    self.assertEqual(Path(candidate).read_bytes(), original)
                    self.assertIs(callback, progress)
                    await callback(len(original), len(original))
                    return "photo-id"
                with patch.object(self.helpers, "_repair_photo", side_effect=AssertionError("unnecessary decode")):
                    result = await self.helpers.send_photo_with_repair(
                        str(path), sender, progress, lambda: None)
                self.assertEqual(result, "photo-id")
                self.assertEqual(len(seen), 1)
                self.assertFalse(Path(seen[0]).exists())
                self.assertEqual(path.read_bytes(), original)
                progress.assert_awaited_once_with(len(original), len(original))

    async def test_extensionless_rejected_photo_repairs_then_preserves_original(self):
        from PIL import Image
        from pyrogram.errors import BadRequest
        path = Path(self.folder, "Image without extension")
        Image.new("RGB", (120, 80), "blue").save(path, format="PNG")
        original = path.read_bytes()
        attempts = []
        async def sender(candidate, callback):
            attempts.append(candidate)
            if len(attempts) == 1:
                self.assertEqual(Path(candidate).suffix, ".png")
                self.assertEqual(Path(candidate).read_bytes(), original)
                raise BadRequest("PHOTO_INVALID_DIMENSIONS")
            self.assertEqual(Path(candidate).suffix, ".jpg")
            with Image.open(candidate) as img:
                self.assertEqual(img.format, "JPEG")
            return "photo-id"
        result = await self.helpers.send_photo_with_repair(str(path), sender, None, lambda: None)
        self.assertEqual(result, "photo-id")
        self.assertEqual(len(attempts), 2)
        self.assertTrue(all(not Path(candidate).exists() for candidate in attempts))
        self.assertEqual(path.read_bytes(), original)
        # A transport timeout is not a definite photo rejection.
        uncertain = AsyncMock(side_effect=TimeoutError("unknown delivery"))
        with self.assertRaises(TimeoutError):
            await self.helpers.send_photo_with_repair(str(path), uncertain, None, lambda: None)
        uncertain.assert_awaited_once()

    async def test_real_input_limit_prevents_decoder_and_photo_upload(self):
        from PIL import Image
        path = self.photo("too-big.jpg")
        with path.open("r+b") as stream:
            stream.truncate(self.helpers._MAX_REPAIR_BYTES + 1024**2)
        send = AsyncMock()
        with patch.object(Image, "open", side_effect=AssertionError("unsafe header read")):
            self.assertFalse(self.helpers.eligible_photo(str(path), path.stat().st_size))
            with self.assertRaisesRegex(self.helpers.PhotoRepairError, r"65.00 MiB.*64 MiB"):
                await self.helpers.send_photo_with_repair(str(path), send, None, lambda: None)
        send.assert_not_awaited()

    async def test_actual_pixel_budget_and_unsupported_format_reasons(self):
        from pyrogram.errors import BadRequest
        send = AsyncMock(side_effect=BadRequest("PHOTO_INVALID_DIMENSIONS"))
        with patch.object(self.helpers, "_inspect_photo",
                          return_value=((100, 5000, 4000, "PNG"), None, False)), \
             patch.object(self.helpers, "_repair_photo", side_effect=AssertionError("over-limit decode")):
            with self.assertRaisesRegex(self.helpers.PhotoRepairError, r"PNG 5000x4000.*20.0 MP.*16 MP"):
                await self.helpers.send_photo_with_repair("large.png", send, None, lambda: None)
        send.assert_awaited_once()
        fake = Path(self.folder, "unrecognized")
        fake.write_bytes(b"not a supported image")
        send.reset_mock()
        with self.assertRaisesRegex(self.helpers.PhotoRepairError, "Unsupported or unrecognized image format"):
            await self.helpers.send_photo_with_repair(str(fake), send, None, lambda: None)
        send.assert_awaited_once()

    async def test_suffixless_photos_group_with_ordinary_photos(self):
        file = self.photo("1.jpg")
        file.rename(file.with_suffix(""))
        self.photo("2.jpg")
        await self.u.upload()
        self.assertEqual(self.sizes, [2])
        self.assertEqual(self.singles, [])
        self.assertEqual(self.staged, ["1", "2.jpg"])

    async def test_single_upload_retries_photo_then_document_if_needed(self):
        from pyrogram.errors import BadRequest
        path = self.photo("single.jpg")
        original = path.read_bytes()
        self.listener.file_details = {}
        self.u._up_path = str(path)
        self.u._thumb = None
        self.u._copy_media = AsyncMock()
        self.u._sent_msg.reply_photo = AsyncMock(side_effect=[
            BadRequest("PHOTO_INVALID_DIMENSIONS"), BadRequest("PHOTO_INVALID_DIMENSIONS")])
        self.u._sent_msg.reply_document = AsyncMock(return_value=self.message())
        anchor = self.u._sent_msg
        self.u._upload_file = uploader_env["TelegramUploader"]._upload_file.__get__(self.u)
        with patch.dict(uploader_env, get_document_type=AsyncMock(return_value=(False, False, True))):
            result = await uploader_env["TelegramUploader"]._upload_file(
                self.u, "caption", path.name, str(path))
        self.assertTrue(result)
        self.assertEqual(anchor.reply_photo.await_count, 2)
        self.assertEqual(anchor.reply_photo.await_args_list[0].kwargs["photo"], str(path))
        repaired = anchor.reply_photo.await_args_list[1].kwargs["photo"]
        self.assertNotEqual(repaired, str(path))
        self.assertFalse(Path(repaired).exists())
        anchor.reply_document.assert_awaited_once()
        self.assertEqual(anchor.reply_document.await_args.kwargs["document"], str(path))
        self.assertEqual(path.read_bytes(), original)

    async def test_photo_repair_does_not_retry_uncertain_delivery(self):
        path = self.photo("photo.jpg")
        send = AsyncMock(side_effect=TimeoutError("unknown delivery"))
        with self.assertRaises(TimeoutError):
            await self.helpers.send_photo_with_repair(str(path), send, None, lambda: None)
        send.assert_awaited_once()

    async def test_album_repair_failure_uses_singles(self):
        for i in range(3):
            self.photo(f"{i}.jpg")
        self.stage.side_effect = self.helpers.PhotoRepairError("Image safety limit")
        await self.u.upload()
        self.assertEqual(self.singles, ["0.jpg", "1.jpg", "2.jpg"])
        self.assertEqual(self.u._corrupted, 0)

    def test_photo_header_limit_and_animation(self):
        from PIL import Image
        self.assertEqual([self.helpers.album_size(v) for v in (0,1,2,10,15,"bad")],[0,0,2,10,10,0])
        photo = self.photo("ok.png")
        self.assertTrue(self.helpers.eligible_photo(str(photo),photo.stat().st_size))
        self.assertFalse(self.helpers.eligible_photo(str(photo),11*1024**2))
        fake = Path(self.folder,"fake.jpg")
        fake.write_bytes(b"not a photo")
        self.assertFalse(self.helpers.eligible_photo(str(fake),fake.stat().st_size))
        gif = Path(self.folder,"animated.webp")
        Image.new("RGB",(120,120),"red").save(gif,save_all=True,append_images=[Image.new("RGB",(120,120),"blue")],duration=50)
        self.assertFalse(self.helpers.eligible_photo(str(gif),gif.stat().st_size))


class CyclePhotoAlbumTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_from_album_journal_without_resending(self):
        from bot.helper.auto_cycle import telegram
        ns = types.SimpleNamespace
        job = dict(_id="a"*32, kind="telegram", split_size=100,
                   destinations=[dict(chat=123,topic=42)], user_id=1)
        receipts = FakeReceipts()
        with tempfile.TemporaryDirectory() as folder:
            items = []
            for i in range(3):
                path = Path(folder,f"{i}.jpg")
                path.write_bytes(b"image")
                items.append((dict(index=i,name=path.name,size=5),path))
            uploader = Uploads(job,receipts,Path(folder,"scratch"))
            async def send_album(job, items, dest, scratch, status, before_publish=None):
                self.assertEqual(dest["topic"],42)
                await before_publish()
                return [ns(id=10+entry["index"],link=f"https://t.me/c/123/42/{10+entry['index']}") for entry,_ in items]
            sender = AsyncMock(side_effect=send_album)
            real_record = uploader.record
            async def record(key, **fields):
                if key.endswith("tg:1:0:0") and fields["state"]=="confirmed":
                    raise RuntimeError("restart between journal and file receipt")
                await real_record(key,**fields)
            with patch.object(telegram,"send_album",sender),patch.object(uploader,"record",record):
                with self.assertRaises(RuntimeError):
                    await uploader.telegram_album(items)
            resumed = Uploads(job,receipts,Path(folder,"scratch"))
            with patch.object(telegram,"send_album",sender):
                await resumed.telegram_album(items[1:])
                # Same receipt lookup also protects a singleton after restart.
                await resumed.telegram(*items[2])
            sender.assert_awaited_once()
            self.assertEqual([receipts.rows[resumed.key(f"tg:{i}:0:0")]["message_id"] for i in range(3)],[10,11,12])
            self.assertTrue(all(path.exists() for _,path in items))

    async def test_interrupted_publish_not_blindly_replayed(self):
        from bot.helper.auto_cycle import telegram
        job = dict(_id="b"*32, kind="telegram", split_size=100,
                   destinations=[dict(chat=123,topic=42)], user_id=1)
        receipts = FakeReceipts()
        with tempfile.TemporaryDirectory() as folder:
            items = [(dict(index=i,name=f"{i}.jpg",size=5),Path(folder,f"{i}.jpg")) for i in range(2)]
            uploader = Uploads(job,receipts,Path(folder,"scratch"))
            async def send_album(*args, before_publish=None):
                await before_publish()
                raise TimeoutError("unknown outcome")
            sender = AsyncMock(side_effect=send_album)
            with patch.object(telegram,"send_album",sender):
                with self.assertRaises(controller.ReviewRequired):
                    await uploader.telegram_album(items)
                with self.assertRaisesRegex(controller.ReviewRequired,"interrupted before confirmation"):
                    await uploader.telegram_album(items)
            sender.assert_awaited_once()

    async def test_cycle_groups_only_existing_batch_and_commits_each_item(self):
        from PIL import Image
        from bot.helper.auto_cycle import telegram
        ns = types.SimpleNamespace
        with tempfile.TemporaryDirectory() as folder:
            job_id="c"*32
            payload=Path(folder,job_id,"payload")
            payload.mkdir(parents=True)
            entries=[]
            for i in range(13):
                path=payload/f"{i:02}.jpg"
                Image.new("RGB",(120,120)).save(path)
                entries.append(dict(index=i,name=path.name,size=path.stat().st_size))
            job = dict(_id=job_id,status="running",created=0,user_id=1,chat=1,message_id=2,
                       is_leech=True,kind="telegram",name="photos",manifest="digest",
                       done=[],skipped=[],batch=deepcopy(entries),completed_bytes=0,
                       total_bytes=sum(e["size"] for e in entries),total_files=13,
                       cap=None,max_files=64,split_size=1024**2,photo_album_size=10,
                       destinations=[config.auto_cycle_dump()])
            jobs=FakeJobs(job)
            receipts=FakeReceipts()
            qb=ns(detach=AsyncMock())
            lengths=[]
            async def send_album(job, items, dest, scratch, status, before_publish=None):
                self.assertEqual(len(items),10 if not lengths else 3)
                lengths.append(len(items))
                await before_publish()
                return [ns(id=100+entry["index"],link=f"link-{entry['index']}") for entry,_ in items]
            @asynccontextmanager
            async def slot(*args): yield
            with patch.object(controller,"ROOT",Path(folder)),                  patch.object(controller,"metadata",AsyncMock(return_value=({"hash":"h"},entries,1024))),                  patch.object(controller,"download",AsyncMock()),patch.object(controller,"slot",slot),                  patch.object(controller,"publish_progress",AsyncMock()),                  patch.object(telegram,"send_album",AsyncMock(side_effect=send_album)):
                self.assertTrue(await controller.run_cycle(qb,controller.CycleStatus(job,jobs),receipts))
            self.assertEqual(lengths,[10,3])
            self.assertEqual(jobs.job["done"],list(range(13)))
            self.assertEqual(jobs.job["completed_bytes"],job["total_bytes"])
            self.assertFalse(payload.exists())


class CycleFilenameFilterTests(unittest.IsolatedAsyncioTestCase):
    async def test_metadata_excludes_only_matching_files_and_persists_manifest(self):
        job = {"_id": "f"*32, "sudo": True, "kind": "telegram", "excluded": ["txt"],
               "file_blacklist_keywords": ["sample.mp4"], "file_blacklist_regex": [r"^trailer.*\.mp4$"],
               "blacklist": [], "torrent": b"test"}
        status = types.SimpleNamespace(job=job, validate_dump=lambda: None)
        files = [{"index": 0, "name": "folder/sample.mp4", "size": 11},
                 {"index": 1, "name": "folder/trailer01.mp4", "size": 12},
                 {"index": 2, "name": "folder/info.txt", "size": 13},
                 {"index": 3, "name": "folder/movie.mp4", "size": 99}]
        qb = types.SimpleNamespace(add=AsyncMock(), owned=AsyncMock(return_value={
            "state": "stoppedDL", "hash": "h", "name": "pack"}), files=AsyncMock(return_value=files),
            get=AsyncMock(return_value={"piece_size": 16384}))
        async def save(st, **fields):
            st.job.update(fields)
        with tempfile.TemporaryDirectory() as d, patch.object(controller, "check_cancel", AsyncMock()), \
                patch.object(controller, "save", save), patch.object(controller, "check_blacklisted_keywords",
                AsyncMock(return_value=(False, None))):
            await controller.metadata(qb, status, Path(d))
            self.assertEqual(job["skipped"], [0, 1, 2])
            self.assertEqual(job["total_files"], 1)
            self.assertEqual(job["total_bytes"], 99)
            self.assertTrue(job["manifest"])
            # A restart must retain the original manifest and skip list.
            job["file_blacklist_keywords"] = ["movie.mp4"]
            await controller.metadata(qb, status, Path(d))
            self.assertEqual(job["skipped"], [0, 1, 2])



class DurableRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def job(self, files):
        return {"_id": "9"*32, "status": "running", "created": 0, "chat": 1,
                "user_id": 1, "message_id": 12, "name": "pack", "kind": "telegram",
                "is_leech": True, "destinations": [{"chat": -1001234567890, "topic": 42}],
                "manifest": "digest", "done": [], "skipped": [], "batch": deepcopy(files),
                "total_files": len(files), "total_bytes": sum(f["size"] for f in files),
                "completed_bytes": 0, "split_size": 100, "cap": 50*GIB, "max_files": 64}

    async def test_confirmed_receipts_reconciled_without_downloading(self):
        files = [{"index": i, "name": f"{i}.bin", "size": 4} for i in range(2)]
        job = self.job(files)
        receipts, jobs = FakeReceipts(), FakeJobs(job)
        for f in files:
            key = f"{job['_id']}:tg:{f['index']}:0:0"
            receipts.rows[key] = {
                "_id": key, "state": "confirmed", "chat": job["destinations"][0]["chat"], "message_id": 100+f["index"]}
        qb = types.SimpleNamespace(detach=AsyncMock())
        with tempfile.TemporaryDirectory() as d, patch.object(controller, "ROOT", Path(d)), \
             patch.object(controller, "metadata", AsyncMock()) as metadata, \
             patch.object(controller, "download", AsyncMock()) as download, \
             patch.object(controller, "publish_progress", AsyncMock()):
            self.assertTrue(await controller.run_cycle(qb, controller.CycleStatus(job, jobs), receipts))
            metadata.assert_not_awaited()
            download.assert_not_awaited()
            self.assertEqual(jobs.job["done"], [0, 1])
            self.assertEqual(jobs.job["completed_bytes"], 8)
            self.assertTrue(jobs.job["completion_pending"])

    async def test_legacy_equal_split_confirmed_parts_do_not_redownload(self):
        files = [{"index": 0, "name": "legacy.bin", "size": 49}]
        job = dict(self.job(files), split_size=10, equal_splits=True)
        receipts = FakeReceipts()
        # Prior release used 13-byte parts (four total) for 49 bytes / limit 10.
        for part in range(4):
            key = f"{job['_id']}:tg:0:{part}:0"
            receipts.rows[key] = {"_id":key,"state":"confirmed","chat":job["destinations"][0]["chat"],"message_id":50+part}
        self.assertTrue(await Uploads(job,receipts,Path("/tmp")).delivered(files[0]))

    async def test_verified_payload_reused_and_changed_payload_not_reused(self):
        from bot.helper.auto_cycle.recovery import local_checkpoint, locally_verified
        files = [{"index": 0, "name": "file.bin", "size": 4}]
        job = self.job(files)
        with tempfile.TemporaryDirectory() as d, patch.object(controller, "ROOT", Path(d)):
            root = Path(d, job["_id"])
            payload = root/"payload"
            payload.mkdir(parents=True)
            (payload/"file.bin").write_bytes(b"test")
            job["verified"] = local_checkpoint(root, payload, files)
            self.assertTrue(locally_verified(root, payload, files, job["verified"]))
            (payload/"file.bin").write_bytes(b"xxxx")
            self.assertFalse(locally_verified(root, payload, files, job["verified"]))
            job["verified"] = local_checkpoint(root, payload, files)
            jobs = FakeJobs(job)
            receipts = FakeReceipts()
            qb = types.SimpleNamespace(detach=AsyncMock())
            upload = AsyncMock()
            @asynccontextmanager
            async def slot(*args): yield
            with patch.object(controller, "metadata", AsyncMock()) as metadata, \
                 patch.object(controller, "download", AsyncMock()) as download, \
                 patch.object(controller, "slot", slot), patch.object(Uploads, "upload", upload), \
                 patch.object(controller, "publish_progress", AsyncMock()):
                self.assertTrue(await controller.run_cycle(qb, controller.CycleStatus(job,jobs), receipts))
                metadata.assert_not_awaited()
                download.assert_not_awaited()
                upload.assert_awaited_once()

    async def test_uncertain_receipt_pauses_before_download(self):
        files = [{"index": 0, "name": "file.bin", "size": 4}]
        job = self.job(files)
        jobs, receipts = FakeJobs(job), FakeReceipts()
        key = job["_id"]+":tg:0:0:0"
        receipts.rows[key] = {"_id": key, "state": "sending", "chat": job["destinations"][0]["chat"]}
        with tempfile.TemporaryDirectory() as d, patch.object(controller, "ROOT", Path(d)), \
             patch.object(controller, "metadata", AsyncMock()) as metadata, \
             patch.object(controller, "download", AsyncMock()) as download:
            with self.assertRaises(controller.ReviewRequired):
                await controller.run_cycle(types.SimpleNamespace(), controller.CycleStatus(job,jobs), receipts)
            metadata.assert_not_awaited()
            download.assert_not_awaited()
            self.assertEqual(jobs.job["done"], [])

    async def test_pending_batch_can_shrink(self):
        files = [{"index": i, "name": f"{i}.bin", "size": 500} for i in range(2)]
        job = self.job(files)
        job["split_size"] = 1000
        status = controller.CycleStatus(job, FakeJobs(job))
        with tempfile.TemporaryDirectory() as d, patch.object(controller, "disk_usage",
                return_value=types.SimpleNamespace(free=controller.reserve_bytes(controller.Config.STORAGE_LIMIT)+700)):
            self.assertEqual(controller.fit_pending_batch(status,files,Path(d),10), files[:1])

    async def test_heartbeat_transient_error_then_recovery(self):
        now = controller.time()
        job = dict(self.job([]), lease_generation=1)
        good = types.SimpleNamespace(matched_count=1)
        jobs = types.SimpleNamespace(update_one=AsyncMock(side_effect=[TimeoutError(),good,good,good,good]))
        guard = controller.LeaseGuard(jobs,job,"token",now+90)
        child = asyncio.create_task(asyncio.sleep(10))
        with patch.object(controller,"HEARTBEAT_SECONDS",.001):
            pulse = asyncio.create_task(controller.heartbeat(jobs,"token",child,guard))
            try:
                # Retry delay is two seconds, so a brief outage cannot kill a job.
                await asyncio.sleep(2.05)
                self.assertFalse(child.done())
                self.assertFalse(guard.lost)
                self.assertGreaterEqual(jobs.update_one.await_count,3)
            finally:
                pulse.cancel(); child.cancel()
                await asyncio.gather(pulse,child,return_exceptions=True)

    async def test_heartbeat_real_lease_loss_cancels(self):
        job = dict(self.job([]), lease_generation=7)
        jobs = types.SimpleNamespace(update_one=AsyncMock(return_value=types.SimpleNamespace(matched_count=0)))
        guard = controller.LeaseGuard(jobs,job,"token",controller.time()+90)
        child = asyncio.create_task(asyncio.sleep(10))
        with patch.object(controller,"HEARTBEAT_SECONDS",.001):
            await controller.heartbeat(jobs,"token",child,guard)
        await asyncio.gather(child,return_exceptions=True)
        self.assertTrue(child.cancelled())
        self.assertTrue(guard.lost)
        with self.assertRaises(controller.LeaseLost):
            guard.filter()

    async def test_checkpoint_requires_current_lease(self):
        job = dict(self.job([]), lease_generation=1)
        jobs = types.SimpleNamespace(find_one=AsyncMock(return_value=None),update_one=AsyncMock())
        guard = controller.LeaseGuard(jobs,job,"token",controller.time()+90)
        with self.assertRaises(controller.LeaseLost):
            await controller.save(controller.CycleStatus(job,jobs,guard),stage="uploading")
        jobs.update_one.assert_not_awaited()

    async def test_retry_leaves_worker_available_and_checkpoint_intact(self):
        job = self.job([{"index":0,"name":"file","size":4}])
        jobs, receipts = FakeJobs(job), FakeReceipts()
        @asynccontextmanager
        async def session(): yield None
        with tempfile.TemporaryDirectory() as d, patch.object(controller,"ROOT",Path(d)), \
             patch.object(controller.Qbit,"session_context",session), \
             patch.object(controller.Qbit,"check_version",AsyncMock()), \
             patch.object(controller.Qbit,"detach",AsyncMock()), \
             patch.object(controller,"run_cycle",AsyncMock(side_effect=controller.SpaceUnavailable("disk"))), \
             patch.object(controller,"notice",AsyncMock()), patch.dict(bot_module.task_dict,{},clear=True):
            await asyncio.wait_for(controller.process(job,jobs,receipts),1)
            self.assertEqual(jobs.job["status"],"waiting")
            self.assertGreater(jobs.job["retry_at"],controller.time())
            self.assertEqual(jobs.job["batch"],job["batch"])
            self.assertEqual(len(bot_module.task_dict),1)

    async def test_completion_page_checkpoint_resumes(self):
        job = dict(self.job([]),status="completed",kind="telegram",completion_pending=True,completion_next_page=1)
        jobs, receipts = FakeJobs(job), FakeReceipts()
        guard = types.SimpleNamespace(verify=AsyncMock(),filter=lambda:{})
        async def pages(*args):
            for page in ("first","second","third"):
                yield page
        with patch.object(controller,"completion_pages",pages), \
             patch.object(controller,"notice",AsyncMock(side_effect=[object(),None])) as notice, \
             patch.object(controller,"delete_cycle_source",AsyncMock()):
            await controller.deliver_completion(job,jobs,receipts,guard)
            self.assertEqual([call.args[1] for call in notice.await_args_list],["second","third"])
            self.assertEqual(jobs.job["completion_next_page"],2)
            self.assertTrue(jobs.job["completion_pending"])
        with patch.object(controller,"completion_pages",pages), \
             patch.object(controller,"notice",AsyncMock(return_value=object())) as notice, \
             patch.object(controller,"delete_cycle_source",AsyncMock()) as delete:
            await controller.deliver_completion(deepcopy(jobs.job),jobs,receipts,guard)
            notice.assert_awaited_once()
            self.assertEqual(notice.await_args.args[1],"third")
            self.assertFalse(jobs.job["completion_pending"])
            delete.assert_awaited_once()

    def test_equal_split_never_exceeds_limit(self):
        from bot.helper.auto_cycle.recovery import split_layout
        for size in range(1,300):
            for limit in range(1,30):
                split, count = split_layout(size,limit,True)
                self.assertLessEqual(split,limit)
                self.assertEqual(count,part_count(size,split))
        self.assertEqual(split_layout(49,10,True),(10,5))

    async def test_autocycle_speed_reaches_overview(self):
        from inspect import iscoroutinefunction
        get_status = original_function("bot/modules/status.py","get_download_status",
                                       iscoroutinefunction=iscoroutinefunction)
        cycle = controller.CycleStatus(self.job([]),FakeJobs(self.job([])))
        cycle.phase = controller.MirrorStatus.STATUS_DOWNLOAD
        cycle.dlspeed = 7 * 1024 * 1024
        phase, speed, engine = await get_status(cycle)
        self.assertEqual(phase,controller.MirrorStatus.STATUS_DOWNLOAD)
        self.assertEqual(speed,cycle.speed())
        self.assertTrue(engine.startswith("Auto Cycle"))



class AutoCycleControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from unittest.mock import Mock
        config.Config.OWNER_ID = 1
        config.Config.DISABLE_TORRENTS = False
        stub("bot.helper.telegram_helper.button_build", ButtonMaker=Mock)
        msg = sys.modules["bot.helper.telegram_helper.message_utils"]
        msg.edit_message = AsyncMock()
        msg.delete_message = AsyncMock()
        self.controls = importlib.import_module("bot.helper.auto_cycle.controls")
        self.job = DurableRecoveryTests().job([{"index": 0, "name": "a", "size": 8}])
        self.job.update(user_id=40, done=[], batch=[], total_files=2, total_bytes=16, pause_requested=False)

    async def test_owner_and_submitter_only_and_private(self):
        c = self.controls
        self.assertTrue(c.can_control(self.job, 1))
        self.assertTrue(c.can_control(self.job, 40))
        self.assertFalse(c.can_control(self.job, 41))
        self.assertFalse(c.can_control(self.job, -1))
        q = types.SimpleNamespace(data=f"acctl pause {self.job['_id']}",
                from_user=types.SimpleNamespace(id=41),
                message=types.SimpleNamespace(chat=types.SimpleNamespace(id=41)),
                answer=AsyncMock())
        jobs = types.SimpleNamespace(find_one=AsyncMock(return_value=self.job),
                                     update_one=AsyncMock())
        with patch.object(controller, "collections", return_value=(jobs, None)):
            await c.handle_callback(None, q)
            jobs.update_one.assert_not_awaited()
            q.answer.assert_awaited_once_with("Task unavailable or not yours.", show_alert=True)
            q.from_user.id = 40
            q.message.chat.id = -100
            q.answer.reset_mock()
            await c.handle_callback(None, q)
            jobs.update_one.assert_not_awaited()
            q.answer.assert_awaited_once_with("Open the private details first.", show_alert=True)

    async def test_open_authorized_sends_private_not_group(self):
        c = self.controls
        for uid in (1, 40):
            q = types.SimpleNamespace(data=f"acctl open {self.job['_id']}",
                from_user=types.SimpleNamespace(id=uid),
                message=types.SimpleNamespace(chat=types.SimpleNamespace(id=-100)),
                answer=AsyncMock())
            jobs = types.SimpleNamespace(find_one=AsyncMock(return_value=self.job))
            with patch.object(controller, "collections", return_value=(jobs, None)), \
                 patch.object(c, "send_message", AsyncMock(return_value=object())) as send, \
                 patch.object(c, "edit_message", AsyncMock()) as edit:
                await c.handle_callback(None, q)
                self.assertEqual(send.await_args.args[0], uid)
                edit.assert_not_awaited()

    async def test_pause_boundary_and_resume_preserve_checkpoint(self):
        c = self.controls
        job = dict(self.job, done=[0], completed_bytes=8, pause_requested=True,
                   batch=[{"index": 1, "name": "b", "size": 8}])
        jobs = FakeJobs(job)
        status = controller.CycleStatus(job, jobs)
        self.assertFalse(await controller.pause_at_boundary(status))
        self.assertEqual(jobs.job["status"], "running")
        jobs.job["batch"] = status.job["batch"] = []
        with patch.object(controller, "publish_progress", AsyncMock()):
            self.assertTrue(await controller.pause_at_boundary(status))
        self.assertEqual(jobs.job["status"], "paused")
        self.assertEqual(jobs.job["done"], [0])
        self.assertEqual(jobs.job["completed_bytes"], 8)
        self.assertNotIn("paused", controller.RUNNABLE_STATES)
        self.assertIn("paused", controller.PENDING_STATES)
        with patch.object(controller, "ensure_worker"):
            self.assertEqual(await c.request_resume(jobs, jobs.job), "Resume queued.")
        self.assertEqual(jobs.job["status"], "queued")
        self.assertEqual(jobs.job["done"], [0])
        self.assertEqual(jobs.job["completed_bytes"], 8)

    async def test_leased_pause_sets_flag_not_state(self):
        jobs = types.SimpleNamespace(update_one=AsyncMock(side_effect=[
            types.SimpleNamespace(matched_count=0), types.SimpleNamespace(matched_count=1)]))
        self.assertEqual(await self.controls.request_pause(jobs, self.job),
                         "Pause requested after current batch.")
        first, second = jobs.update_one.await_args_list
        self.assertIn("$or", first.args[0])
        self.assertEqual(second.args[1], {"$set": {"pause_requested": True}})
        self.assertNotIn("review", second.args[0]["status"]["$in"])

    def test_callback_validation(self):
        c = self.controls
        gid = self.job["_id"]
        self.assertEqual(c.parse_callback(f"acctl remaining {gid} 2"), ("remaining", gid, 2))
        for data in (f"acctl confirm {gid} 1", f"acctl pause {gid[:8]}",
                     f"acctl delivered {gid} -1", f"acctl delete {gid}"):
            self.assertIsNone(c.parse_callback(data))

    async def test_legacy_file_list_reports_incomplete(self):
        from bot.helper.auto_cycle.manifest_details import file_page
        job = dict(self.job, batch=[{"index":0,"name":"a","size":8}])
        rows, page, count, complete = await file_page(types.SimpleNamespace(), 123, job, False, 10)
        self.assertEqual((len(rows), page, count, complete), (1, 0, 1, False))



class PipelineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.p = importlib.import_module("bot.helper.auto_cycle.pipeline")
        for group in (manager.queued_dl, manager.queued_up, manager.non_queued_dl,
                      manager.non_queued_up, manager._order, manager.PIPELINE_ACTIVE,
                      manager.PIPELINE_PREDECESSORS):
            group.clear()
            self.addCleanup(group.clear)
        for key, value in (("QUEUE_ALL", 3), ("QUEUE_UPLOAD", 1), ("QUEUE_DOWNLOAD", 2),
                           ("QUEUE_FCFS", True), ("AUTO_CYCLE_PIPELINE", True)):
            self.enterContext(patch.object(config.Config, key, value, create=True))
        self.files = [{"index": i, "name": f"{i}.bin", "size": 8} for i in range(3)]
        self.job = DurableRecoveryTests().job(self.files)
        self.job.update(batch=[], cap=8, max_files=1, split_size=0)
        self.jobs = FakeJobs(self.job)
        self.status = controller.CycleStatus(self.job, self.jobs)
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(controller, "ROOT", self.directory))
        self.enterContext(patch.object(controller, "disk_usage", return_value=types.SimpleNamespace(free=100*GIB)))
        self.enterContext(patch.object(controller, "publish_progress", AsyncMock()))
        self.row = None
        self.downloads = []
        self.uploads = []
        async def info(tag):
            return self.row
        async def detach(tag, folder):
            if self.row:
                self.assertEqual(Path(self.row["save_path"]), folder)
                self.row = None
        self.qb = types.SimpleNamespace(info=info, detach=detach)
        async def metadata(qb, status, folder):
            self.assertIsNone(self.row, "two qB registrations at the same time")
            self.row = {"hash": "h", "save_path": str(folder)}
            return self.row, self.files, 1
        self.enterContext(patch.object(controller, "metadata", side_effect=metadata))
        self.enterContext(patch.object(controller, "download", side_effect=self.write_files))

    def normal(self, mid):
        return types.SimpleNamespace(mid=mid, force_run=False, force_upload=False, force_download=False)

    async def write_files(self, qb, status, row, files, batch, folder, piece):
        for f in batch:
            self.downloads.append(f["index"])
            path = folder / f["name"]
            path.write_bytes(b"x" * f["size"])
        status.batch_downloaded = sum(f["size"] for f in batch)

    async def upload(self, status, receipts, folder, scratch, batch, files):
        for f in batch:
            self.assertEqual((folder / f["name"]).read_bytes(), b"x" * f["size"])
            self.uploads.append(f["index"])
            await controller.commit_entry(status, f)

    def assert_empty(self):
        self.assertFalse(manager.non_queued_dl)
        self.assertFalse(manager.non_queued_up)
        self.assertFalse(manager.queued_dl)
        self.assertFalse(manager.queued_up)
        self.assertFalse(manager.PIPELINE_ACTIVE)
        self.assertFalse(manager.PIPELINE_PREDECESSORS)

    async def test_ready_order_and_individual_caps(self):
        await manager.register_pipeline_upload(-1, None)
        self.assertEqual(manager.non_queued_up, {-1})
        await manager.check_running_tasks(self.normal(9), "dl")
        await manager.check_running_tasks(self.normal(8), "dl")
        waiting, event = await manager.check_running_tasks(self.normal(7), "dl")
        self.assertTrue(waiting)
        self.assertFalse(event.is_set())
        # User B finishes before batch 2, despite Auto Cycle starting first.
        _, b = await manager.check_running_tasks(self.normal(9), "up")
        await manager.register_pipeline_upload(-2, -1)
        _, a = await manager.check_running_tasks(self.normal(8), "up")
        self.assertEqual(list(manager.queued_up), [9, -2, 8])
        self.assertLessEqual(len(manager.non_queued_up), 1)
        await manager.release_pipeline_tickets(-1)
        self.assertTrue(b.is_set())
        self.assertFalse(a.is_set())
        await manager.release_pipeline_tickets(9)
        self.assertIn(-2, manager.non_queued_up)
        await manager.release_pipeline_tickets(-2)
        self.assertTrue(a.is_set())
        await manager.release_pipeline_tickets(8, 7)
        self.assert_empty()

    async def test_prefetch_with_two_upload_slots_does_not_block_normal_task(self):
        config.Config.QUEUE_UPLOAD = 2
        await manager.register_pipeline_upload(-1, None)
        await manager.register_pipeline_upload(-2, -1)
        self.assertIn(-2, manager.queued_up)
        self.assertEqual(await manager.check_running_tasks(self.normal(9), "up"), (False, None))
        self.assertEqual(manager.non_queued_up, {-1, 9})
        await manager.release_pipeline_tickets(-1)
        self.assertEqual(manager.non_queued_up, {-2, 9})
        await manager.release_pipeline_tickets(-2, 9)
        self.assert_empty()

    async def test_full_pipeline_overlap_order_and_exactly_once(self):
        order, waiters = [], []
        async def normal(mid, event):
            await event.wait()
            order.append(mid)
            await manager.release_pipeline_tickets(mid)

        async def upload(status, receipts, folder, scratch, batch, files):
            idx = batch[0]["index"]
            order.append(idx)
            if idx == 0:
                _, first = await manager.check_running_tasks(self.normal(91), "up")
                waiters.append(asyncio.create_task(normal(91, first)))
                second = self.p.slot_id(status, "payload-next")
                async def ready():
                    while second not in manager.queued_up:
                        await asyncio.sleep(0.001)
                await asyncio.wait_for(ready(), 2)
                self.assertEqual(self.downloads, [0, 1])
                self.assertEqual(list(manager.queued_up), [91, second])
                self.assertEqual(self.job["pipeline_next"]["batch"][0]["index"], 1)
                self.assertEqual(self.job["pipeline_next"]["stage"], "downloaded")
                _, later = await manager.check_running_tasks(self.normal(92), "up")
                waiters.append(asyncio.create_task(normal(92, later)))
                self.assertEqual(list(manager.queued_up), [91, second, 92])
            await self.upload(status, receipts, folder, scratch, batch, files)

        with patch.object(controller, "upload_batch", side_effect=upload):
            try:
                self.assertTrue(await asyncio.wait_for(self.p.run_pipeline(self.qb, self.status, None), 5))
            finally:
                await asyncio.gather(*waiters, return_exceptions=True)
        self.assertEqual(order, [0, 91, 1, 92, 2])
        self.assertEqual(self.downloads, [0, 1, 2])
        self.assertEqual(self.uploads, [0, 1, 2])
        self.assertEqual(self.jobs.job["done"], [0, 1, 2])
        self.assertEqual(self.jobs.job["completed_bytes"], 24)
        self.assertEqual(self.jobs.job["status"], "completed")
        self.assertIsNone(self.row)
        self.assert_empty()

    async def test_saved_next_recovered_even_after_opt_out(self):
        from bot.helper.auto_cycle.recovery import local_checkpoint
        config.Config.AUTO_CYCLE_PIPELINE = False
        root = controller.folder_for(self.job)
        folder = root / "payload-next"
        folder.mkdir(parents=True)
        entry = self.files[1]
        (folder / entry["name"]).write_bytes(b"x"*8)
        next_ = {"slot": "payload-next", "number": 2, "batch": [entry],
                 "stage": "downloaded", "verified": local_checkpoint(root, folder, [entry])}
        self.job.update(done=[0], completed_bytes=8, batch_number=1, pipeline_slot="payload", pipeline_next=next_)
        self.jobs.job = deepcopy(self.job)
        with patch.object(controller, "upload_batch", side_effect=self.upload):
            self.assertFalse(await asyncio.wait_for(self.p.run_pipeline(self.qb, self.status, None), 3))
        self.assertEqual(self.downloads, [])
        self.assertEqual(self.uploads, [1])
        self.assertEqual(self.jobs.job["done"], [0, 1])
        self.assertEqual(self.jobs.job["pipeline_slot"], "payload")
        self.assertIsNone(self.jobs.job["pipeline_next"])
        self.assert_empty()

    async def test_missing_prefetched_volume_redownloads_only_unfinished_file(self):
        config.Config.AUTO_CYCLE_PIPELINE = False
        next_ = {"slot": "payload-next", "number": 2, "batch": [self.files[1]],
                 "stage": "downloaded", "verified": {"volume": "gone", "files": {}}}
        self.job.update(done=[0], completed_bytes=8, batch_number=1,
                        pipeline_slot="payload", pipeline_next=next_)
        self.jobs.job = deepcopy(self.job)
        with patch.object(controller, "upload_batch", side_effect=self.upload):
            self.assertFalse(await asyncio.wait_for(self.p.run_pipeline(self.qb, self.status, None), 3))
        self.assertEqual(self.downloads, [1])
        self.assertEqual(self.uploads, [1])
        self.assertEqual(self.jobs.job["done"], [0, 1])
        self.assert_empty()

    async def test_combined_slot_one_degrades_to_sequential(self):
        config.Config.QUEUE_ALL = 1
        async def upload(status, receipts, folder, scratch, batch, files):
            await asyncio.sleep(0.001)
            self.assertEqual(len(manager.non_queued_dl), 0)
            self.assertEqual(len(manager.non_queued_up), 1)
            await self.upload(status, receipts, folder, scratch, batch, files)
        with patch.object(controller, "upload_batch", side_effect=upload):
            self.assertTrue(await asyncio.wait_for(self.p.run_pipeline(self.qb, self.status, None), 4))
        self.assertEqual(self.downloads, [0, 1, 2])
        self.assertEqual(self.uploads, [0, 1, 2])
        self.assert_empty()

    async def test_prefetch_space_failure_does_not_cancel_current_upload(self):
        original = self.p.choose_batch
        def choose(status, files, excluded, piece):
            if getattr(status, "pipeline_parent", None):
                return []
            return original(status, files, excluded, piece)
        async def upload(status, receipts, folder, scratch, batch, files):
            await asyncio.sleep(0.002)
            await self.upload(status, receipts, folder, scratch, batch, files)
        with patch.object(self.p, "choose_batch", side_effect=choose), \
             patch.object(controller, "upload_batch", side_effect=upload):
            self.assertTrue(await asyncio.wait_for(self.p.run_pipeline(self.qb, self.status, None), 4))
        self.assertEqual(self.downloads, [0, 1, 2])
        self.assertEqual(self.uploads, [0, 1, 2])
        self.assert_empty()

    async def test_pause_retains_partial_successor(self):
        started = asyncio.Event()
        async def download(qb, status, row, files, batch, folder, piece):
            if batch[0]["index"] == 1:
                (folder / batch[0]["name"]).write_bytes(b"x")
                started.set()
                await asyncio.Event().wait()
            await self.write_files(qb, status, row, files, batch, folder, piece)

        async def upload(status, receipts, folder, scratch, batch, files):
            await asyncio.wait_for(started.wait(), 2)
            self.jobs.job["pause_requested"] = True
            await self.upload(status, receipts, folder, scratch, batch, files)

        with patch.object(controller, "download", side_effect=download), \
             patch.object(controller, "upload_batch", side_effect=upload):
            self.assertTrue(await asyncio.wait_for(self.p.run_pipeline(self.qb, self.status, None), 4))
        self.assertEqual(self.jobs.job["status"], "paused")
        self.assertEqual(self.jobs.job["done"], [0])
        next_ = self.jobs.job["pipeline_next"]
        self.assertEqual(next_["batch"][0]["index"], 1)
        self.assertIsNone(next_["verified"])
        self.assertTrue((controller.folder_for(self.job) / "payload-next" / "1.bin").exists())
        self.assertIsNone(self.row)
        self.assert_empty()

    async def test_upload_failure_cancels_prefetch_and_keeps_both_checkpoints(self):
        started = asyncio.Event()
        async def download(qb, status, row, files, batch, folder, piece):
            if batch[0]["index"] == 1:
                started.set()
                await asyncio.Event().wait()
            await self.write_files(qb, status, row, files, batch, folder, piece)
        async def upload(*args):
            await asyncio.wait_for(started.wait(), 2)
            raise RuntimeError("injected uploader failure")
        with patch.object(controller, "download", side_effect=download), \
             patch.object(controller, "upload_batch", side_effect=upload):
            with self.assertRaisesRegex(RuntimeError, "injected uploader failure"):
                await asyncio.wait_for(self.p.run_pipeline(self.qb, self.status, None), 4)
        self.assertEqual(self.jobs.job["batch"][0]["index"], 0)
        self.assertTrue(self.jobs.job["verified"])
        self.assertEqual(self.jobs.job["pipeline_next"]["batch"][0]["index"], 1)
        self.assertEqual(self.jobs.job["done"], [])
        self.assertIsNone(self.row)
        self.assert_empty()


if __name__=="__main__":
    unittest.main(verbosity=2)
