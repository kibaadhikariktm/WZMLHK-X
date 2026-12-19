"""Offline Auto Cycle tests. Run python3 tests/test_auto_cycle.py.

Use small fake DB/qB/Telegram adapters; never contact actual services.
"""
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
stub("pyrogram.errors", FloodWait=FloodWait)
stub("googleapiclient", __path__=[])
stub("googleapiclient.errors", HttpError=HttpError)
stub("googleapiclient.http", MediaFileUpload=object)
stub("bot.core", __path__=[])
stub("bot.core.config_manager", BinConfig=types.SimpleNamespace(RCLONE_NAME="rclone"))
bot=types.SimpleNamespace()
stub("bot.core.tg_client", TgClient=types.SimpleNamespace(bot=bot))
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
bot_module.non_queued_dl=set()
bot_module.non_queued_up=set()
bot_module.intervals={"stopAll":False}
config=sys.modules["bot.core.config_manager"]
config.Config=types.SimpleNamespace(STORAGE_LIMIT=0, TORRENT_TIMEOUT=0,
                                    QUEUE_ALL=0, QUEUE_DOWNLOAD=0, QUEUE_UPLOAD=0)
config.parse_links_log_id=lambda x: (None,None)
stub("pymongo", __path__=[],ReturnDocument=types.SimpleNamespace(AFTER=True))
stub("pymongo.errors", DuplicateKeyError=type("DuplicateKeyError",(Exception,),{}))
stub("pymongo.write_concern", WriteConcern=lambda **kw:kw)
stub("bot.helper.ext_utils", __path__=[])
stub("bot.helper.ext_utils.db_handler", database=types.SimpleNamespace())
stub("bot.helper.ext_utils.links_utils", is_gdrive_id=lambda _:False,is_rclone_path=lambda _:False)
stub("bot.helper.ext_utils.task_manager", check_blacklisted_keywords=AsyncMock(return_value=(False,None)),
     start_from_queued=AsyncMock())
stub("bot.helper.ext_utils.status_utils", MirrorStatus=types.SimpleNamespace(
    STATUS_PAUSED="Pause",STATUS_QUEUEDL="QueueDl",STATUS_QUEUEUP="QueueUp",
    STATUS_DOWNLOAD="Download",STATUS_UPLOAD="Upload"),get_readable_file_size=str)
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


class ControllerTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_after_partial_batch(self):
        files=[{"index":0,"name":"folder/a","size":3},{"index":1,"name":"folder/b","size":4}]
        job={"_id":"c"*32,"status":"running","created":0,"user_id":1,"chat":1,
             "message_id":2,"is_leech":True,"name":"test","manifest":"digest",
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


import ast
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
        job={"_id":"e"*32,"created":0,"user_id":1,"chat":1,"message_id":2,"is_leech":True}
        jobs=types.SimpleNamespace(update_one=AsyncMock(return_value=types.SimpleNamespace(matched_count=0)))
        status=controller.CycleStatus(job,jobs)
        await status.cancel_task()
        self.assertFalse(status.listener.is_cancelled)
        self.assertIn("completed",jobs.update_one.await_args.args[0]["status"]["$nin"])
        stub("bot.helper.telegram_helper.bot_commands",BotCommands=types.SimpleNamespace(CancelTaskCommand=["cancel","c"]))
        self.assertEqual(controller.cancel_command(job),"/c_eeeeeeee")

    async def test_queue_released_on_error(self):
        job={"_id":"d"*32,"status":"running","created":0,"user_id":1,"chat":1,
             "message_id":2,"is_leech":True}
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
             "message_id":2,"is_leech":True}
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
                 excluded=[],destinations=[{"chat":1,"topic":5}],split_size=8,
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
            self.assertEqual(sent.await_count,2)
            self.assertEqual(sent.await_args.kwargs["message_thread_id"],5)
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
    env=dict(Config=config.Config,time=time,ospath=os.path,LOGGER=bot_module.LOGGER,
        re_match=re.match,re_sub=re.sub,rename=AsyncMock(side_effect=os.rename),
        aiopath=types.SimpleNamespace(exists=AsyncMock(return_value=False),isfile=AsyncMock(return_value=False)),
        enums=types.SimpleNamespace(ParseMode=types.SimpleNamespace(HTML="html",DISABLED="off")),
        get_document_type=AsyncMock(return_value=(False,False,False)),is_video_split=lambda _:False,
        get_video_thumbnail=AsyncMock(return_value=None),get_audio_thumbnail=AsyncMock(return_value=None),
        get_poster_thumb=AsyncMock(return_value=None),get_media_info=AsyncMock(return_value=(5,"artist","title")),
        BadRequest=type("BadRequest",(Exception,),{}),RPCError=Exception,FloodWait=FloodWait,FloodPremiumWait=FloodWait)
    exec(compile(ast.Module(body=[cls],type_ignores=[]),str(source),"exec"),env)
    stub("bot.helper.mirror_leech_utils.upload_utils",__path__=[])
    stub("bot.helper.mirror_leech_utils.upload_utils.telegram_uploader",TelegramUploader=env["TelegramUploader"])
    return env

uploader_env=install_uploader()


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
        env=dict(ospath=os.path, time=time, get_media_info=AsyncMock(return_value=(2,None,None)),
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
            mod.get_document_type.return_value=(False,True,False)
            async with prepare_video(entry,source,scratch,parse_conversion("mp4"),set(),0,status) as pair:
                self.assertEqual(pair,(entry,source))


class UploadCancellationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.job=dict(_id="a"*32, user_id=1,kind="telegram",split_size=100,
                      destinations=[dict(chat=1,topic=7),dict(chat=2,topic=8)],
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
            user_transmission=False,hybrid_leech=False,smart_autorename=False,name_swap=False,
            thumbnail_layout="",equal_splits=False,media_split=False,max_split_size=100,
            leech_dest="",before_start=AsyncMock())
        helper=sys.modules["bot.helper.telegram_helper.message_utils"]
        snapshots=[]
        async def panel(message):
            snapshots.append([task.phase for task in bot_module.task_dict.values()])
        jobs=types.SimpleNamespace(insert_one=AsyncMock())
        with patch.dict(bot_module.task_dict,{},clear=True), patch.object(controller,"ensure_worker"), \
             patch.object(controller,"collections",return_value=(jobs,None)), \
             patch.object(controller.Qbit,"check_version",AsyncMock()), \
             patch.object(controller.CustomFilters,"sudo",AsyncMock(return_value=True),create=True), \
             patch.object(controller.Config,"DISABLE_TORRENTS",False,create=True), \
             patch.object(controller.Config,"LINKS_LOG_ID","",create=True), \
             patch.object(bot,"get_chat",AsyncMock(return_value=msg.chat),create=True), \
             patch.object(helper,"send_status_message",AsyncMock(side_effect=panel),create=True) as show:
            await controller.start_cycle(listener,{"link":"magnet:?xt=abc","-ac":True,"-sp":"100"})
            jobs.insert_one.assert_awaited_once()
            show.assert_awaited_once_with(msg)
            self.assertEqual(snapshots, [["QueueDl"]])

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


if __name__=="__main__":
    unittest.main(verbosity=2)
