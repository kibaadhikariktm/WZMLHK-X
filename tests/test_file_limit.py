"""Offline tests of the opt-in -fl paths; no Telegram/cloud sessions."""
import ast
import asyncio
import importlib
import json
import logging
import sys
import tempfile
import types
import unittest
from hashlib import sha256
from pathlib import Path
from time import monotonic
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]


def test_file_limit():
    import subprocess
    subprocess.run([sys.executable, str(__file__)], check=True)


if __name__ == "__main__":
    for name in ("bot", "bot.helper", "bot.helper.ext_utils", "bot.helper.auto_cycle",
                 "bot.helper.mirror_leech_utils", "bot.helper.mirror_leech_utils.gdrive_utils",
                 "bot.helper.mirror_leech_utils.download_utils"):
        mod = types.ModuleType(name)
        mod.__path__ = [str(ROOT.joinpath(*name.split(".")))]
        sys.modules[name] = mod

    # Load real source objects without heavy third-party startup imports.
    from bot.helper.ext_utils.file_limit import (
        parse_file_limit, option_file_limit, choose_files, prune_torrent_payload,
        file_order,
    )
    from bot.helper.ext_utils.file_filters import FileFilter, filter_contents
    from bot.helper.ext_utils import torrent_filters as tf
    from bot.helper.auto_cycle.planner import normalize_files, GIB, plan_batch

    def code_from(path, name, env, *, cls=None):
        tree = ast.parse((ROOT / path).read_text())
        body = tree.body
        if cls:
            body = next(n.body for n in body if isinstance(n, ast.ClassDef) and n.name == cls)
        node = next(n for n in body if getattr(n, "name", "") == name)
        exec(compile(ast.Module([node], []), str(path), "exec"), env)
        return env[name]

    def listener(window=None, early=False, **kwargs):
        return NS(file_limit=window, is_cancelled=False,
                  file_filter=FileFilter("txt", "sample", early=early), **kwargs)

    class Qb:
        def __init__(self, rows, apply=True):
            self.rows, self.apply, self.calls = rows, apply, []
        async def files(self, h):
            return self.rows
        async def file_prio(self, *, hash, id, priority):
            self.calls.append((id, priority))
            if self.apply:
                for row in self.rows:
                    if row.index in id:
                        row.priority = priority

    def qb_rows(count):
        return [NS(index=i, name=f"root/{i:03d}.mp4", priority=1, size=i+1)
                for i in reversed(range(count))]

    class Aria:
        def __init__(self, rows, apply=True):
            self.rows, self.apply, self.calls = rows, apply, []
        async def getFiles(self, gid):
            return self.rows
        async def changeOption(self, gid, opts):
            self.calls.append(opts)
            if self.apply:
                wanted = opts["select-file"].split(",")
                for row in self.rows:
                    row["selected"] = str(row["index"] in wanted).lower()

    def aria_rows(count):
        return [{"index": str(i+1), "path": f"/dl/root/{i:03d}.mp4",
                 "selected": "true", "length": str(i+1)}
                for i in reversed(range(count))]

    class FileLimitTests(unittest.TestCase):
        def test_ranges(self):
            rows = range(100)
            for arg, expected in [
                ("10", range(10)), (":10", range(10)), ("0:10", range(10)),
                ("10:20", range(10,20)), ("20:", range(20,100)),
                ("200", rows), ("90:200", range(90,100)),
            ]:
                self.assertEqual(choose_files(rows, parse_file_limit(arg)), list(expected))
            for invalid in ("0", "-1", "1.5", "", ":", "5:5", "5:1", "1:2:3",
                            "10 gb", "10 :20", "9999999999", None, True):
                with self.assertRaises(ValueError):
                    parse_file_limit(invalid)
            with self.assertRaises(ValueError):
                choose_files(rows, parse_file_limit("100:"))
            self.assertIsNone(option_file_limit({"-fl": ""}, []))
            with self.assertRaises(ValueError):
                option_file_limit({"-fl": ""}, ["-fl"])

        def test_real_arg_parser_and_autocycle(self):
            # Existing arg_parser is used unchanged.
            parser = code_from("bot/helper/ext_utils/bot_utils.py", "arg_parser", {
                "Config": NS(DISABLE_SEED=False)
            })
            cycle_args = code_from("bot/helper/auto_cycle/__init__.py", "cycle_args", {})
            for raw in ("MAGNET -ac 20 -fl 10:20 -cv mp4",
                        "MAGNET -fl 10:20 -cv mp4 -ac 20",
                        "MAGNET -ac -fl 10:20 -cv mp4"):
                args = {"link": "", "-fl": "", "-cv": ""}
                tokens, batch = cycle_args(raw.split(), args)
                parser(tokens, args)
                self.assertEqual(args["link"], "MAGNET")
                self.assertEqual(args["-cv"], "mp4")
                self.assertEqual(option_file_limit(args, tokens), (10,20))
                self.assertIn(batch, ("20", True))
            args = {"link": "", "-fl": "", "-b": False}
            parser("-b -fl 10".split(), args)
            self.assertTrue(args["-b"])
            self.assertEqual(option_file_limit(args, ["-fl"]), (0,10))

        def test_direct_manifest_before_download(self):
            rows = [{"filename": n, "path": "folder", "size": i+1}
                    for i,n in enumerate(["z.mp4", "sample.mp4", "d.mp4",
                                          "A.mp4", "b.mp4", "readme.txt"])]
            chosen, size = filter_contents(listener((1,3)), rows, 21)
            self.assertEqual([r["filename"] for r in chosen], ["b.mp4", "d.mp4"])
            self.assertEqual(size, 8)
            self.assertEqual(filter_contents(listener(), rows, 21), (rows,21))
            del rows[4]["size"]
            self.assertEqual(filter_contents(listener((1,3)), rows, 21)[1], 21)
            with self.assertRaises(ValueError):
                filter_contents(listener((20,None)), rows, 21)

        def test_prune_only_selected_payload(self):
            with tempfile.TemporaryDirectory() as d:
                outer = Path(d)
                task = outer / "task"
                base = task / "collection"
                (base / "pack").mkdir(parents=True)
                (base / "pack/keep.mp4").write_bytes(b"keep")
                (base / "pack/skipped.mp4").write_bytes(b"partial")
                (base / "spill.!qB").write_bytes(b"x")
                outside = outer / "outside"
                outside.write_bytes(b"private")
                prune_torrent_payload(task, base, {"pack/keep.mp4"})
                self.assertEqual(list(task.rglob("*.mp4")), [base/"pack/keep.mp4"])
                self.assertFalse((base/"spill.!qB").exists())
                self.assertEqual(outside.read_bytes(), b"private")
                with self.assertRaises(ValueError):
                    prune_torrent_payload(task, base, {"../../outside"})
                with self.assertRaises(ValueError):
                    prune_torrent_payload(task, base, {"pack/missing.mp4"})
                (base/"link").symlink_to(outside)
                with self.assertRaises(ValueError):
                    prune_torrent_payload(task, base, {"link"})
                self.assertEqual(outside.read_bytes(), b"private")

    class TorrentRangeTests(unittest.IsolatedAsyncioTestCase):
        async def test_qbit_paused_queue_pipeline(self):
            from contextlib import suppress
            q = Qb(qb_rows(100))
            q.add = AsyncMock()
            q.info = AsyncMock(return_value=[NS(tags=["123"], save_path="/tmp/test-range",
                hash="hash", state="stoppedDL", name="pack")])
            q.stop = AsyncMock()
            q.delete = AsyncMock()
            q.delete_tags = AsyncMock()
            async def start(hashes):
                self.assertEqual({row.index for row in q.rows if row.priority}, set(range(10,20)))
            q.start = AsyncMock(side_effect=start)
            class Form:
                @classmethod
                def with_client(cls, _): return cls()
                def __init__(self): self.data = {}
                def __getattr__(self, k):
                    def setter(v):
                        self.data[k] = v
                        return self
                    return setter
                def build(self): return self.data
            l = listener((10,20), mid=123, name="", link="magnet:test", message=None,
                         multi=1, is_rss=False, select=False, custom_name="",
                         on_download_start=AsyncMock(), on_download_error=AsyncMock())
            slot = NS(wait=AsyncMock(), is_set=lambda: True)
            class PendingBase:
                def __init__(self, listener, *args):
                    self.listener = listener
            env = dict(TorrentManager=NS(qbittorrent=NS(torrents=q, app=NS(version=AsyncMock(return_value="v5.1.0")))),
                AddFormBuilder=Form, aiopath=NS(exists=AsyncMock(return_value=False)),
                check_running_tasks=AsyncMock(return_value=(True, slot)), task_dict_lock=asyncio.Lock(),
                task_dict={}, QbittorrentStatus=lambda *a,**k:object(), QueueStatus=PendingBase,
                send_status_message=AsyncMock(), monotonic=monotonic, Path=Path, suppress=suppress,
                Config=NS(BASE_URL="mock",TORRENT_TIMEOUT=120), filter_qbit=tf.filter_qbit,
                check_blacklisted_keywords=AsyncMock(return_value=(False,None)),
                stop_duplicate_check=AsyncMock(return_value=(None,None)), limit_checker=AsyncMock(return_value=None),
                on_download_start=AsyncMock(), send_message=AsyncMock(), bt_selection_buttons=lambda *a:None,
                qb_torrents={}, sleep=AsyncMock(), AQError=RuntimeError,
                timeout=asyncio.timeout, TimeoutError=TimeoutError, CancelledError=asyncio.CancelledError,
                current_task=asyncio.current_task, QB_REGISTRATION_TIMEOUT=60, QB_CLEANUP_TIMEOUT=8,
                LOGGER=logging.getLogger("qbit-test"), release_download_reservation=AsyncMock())
            qbit_path="bot/helper/mirror_leech_utils/download_utils/qbit_download.py"
            for symbol in ("PendingQbitStatus", "QbitRegistrationTimeout", "_pending_status",
                           "_add_and_find_torrent", "_remove_owned_registration", "_abort_registration"):
                code_from(qbit_path,symbol,env)
            run = code_from(qbit_path,"_add_filtered_qb",env)
            await run(l,"/tmp/test-range",None,None)
            l.on_download_error.assert_not_awaited()
            slot.wait.assert_awaited_once()
            self.assertEqual(q.add.call_args.args[0]["stop_condition"], "MetadataReceived")
            q.start.assert_awaited_once()
            self.assertEqual(l.file_limit_base,"/tmp/test-range")
            # A failed priority update must never start downloading payload.
            q.rows = qb_rows(100)
            q.apply = False
            q.start.reset_mock()
            l = listener((0,1), mid=123, name="", link="magnet:test", message=None,
                         multi=1,is_rss=False,select=False,custom_name="",
                         on_download_start=AsyncMock(),on_download_error=AsyncMock())
            with patch.object(tf,"sleep",AsyncMock()):
                await run(l,"/tmp/test-range",None,None)
            q.start.assert_not_awaited()
            l.on_download_error.assert_awaited_once()
            q.delete.assert_awaited_once()

        async def test_aria_metadata_handoff_pipeline(self):
            from contextlib import suppress
            api = Aria(aria_rows(100))
            api.addUri = AsyncMock(return_value="metadata")
            metadata = {"status":"paused","files":[]}
            child = {"status":"paused","bittorrent":{"info":{"name":"pack"}},
                     "files":api.rows,"dir":"/dl"}
            async def tell(gid):
                if gid == "metadata":
                    return metadata if not api.unpause.await_count else {"followedBy":["payload"]}
                return child
            api.tellStatus = AsyncMock(side_effect=tell)
            async def unpause(gid):
                if gid == "payload":
                    self.assertEqual({int(row["index"]) for row in api.rows if row["selected"]=="true"},set(range(11,21)))
            api.unpause = AsyncMock(side_effect=unpause)
            api.forcePause = AsyncMock()
            l=listener((10,20),mid=1,name="",link="magnet:test",message=None,multi=1,
                       is_rss=False,select=False,on_download_start=AsyncMock(),on_download_error=AsyncMock())
            env=dict(TorrentManager=NS(aria2=api,aria2_remove=AsyncMock()),
                check_running_tasks=AsyncMock(return_value=(False,None)),
                aiopath=NS(exists=AsyncMock(return_value=False)),
                task_dict_lock=asyncio.Lock(),task_dict={},Aria2Status=lambda *a,**k:NS(),
                send_status_message=AsyncMock(),is_metadata=lambda row:not row.get("bittorrent"),
                Config=NS(TORRENT_TIMEOUT=120,BASE_URL=""),monotonic=monotonic,sleep=AsyncMock(),
                aria2_name=lambda row:"pack",filter_aria=tf.filter_aria,
                check_blacklisted_keywords=AsyncMock(return_value=(False,None)),
                stop_duplicate_check=AsyncMock(return_value=(None,None)),limit_checker=AsyncMock(return_value=None),
                suppress=suppress)
            run=code_from("bot/helper/mirror_leech_utils/download_utils/aria2_download.py","_add_filtered_torrent",env)
            await run(l,"/dl",{})
            l.on_download_error.assert_not_awaited()
            self.assertEqual(api.addUri.call_args.kwargs["options"],{"pause":"true","pause-metadata":"true"})
            self.assertEqual([c.args[0] for c in api.unpause.await_args_list],["metadata","payload"])
            self.assertEqual(l.file_limit_base,"/dl")

        async def test_qbit_first_ten_after_exclusions(self):
            rows = qb_rows(100)
            rows[-1].name = "root/readme.txt"
            rows[-2].name = "root/sample.mp4"
            api = Qb(rows)
            l = listener((0,10))
            await tf.filter_qbit(api, "h", l)
            self.assertEqual({f.index for f in rows if f.priority}, set(range(2,12)))
            self.assertEqual(l.size, sum(range(3,13)))
            self.assertTrue(l.auto_filtered)
            self.assertEqual(l.file_limit_selected_ids, set(range(2,12)))
            self.assertEqual(len(l.file_limit_selected_paths),10)

        async def test_qbit_range_not_resliced(self):
            rows = qb_rows(100)
            api = Qb(rows)
            l = listener((10,20))
            await tf.filter_qbit(api, "h", l)
            # Even if verification is triggered again, retain the exact original IDs.
            rows[0].priority = 1
            await tf.filter_qbit(api, "h", l)
            self.assertEqual({f.index for f in rows if f.priority}, set(range(10,20)))

        async def test_qbit_failures_and_ordinary_task(self):
            api = Qb(qb_rows(10))
            await tf.filter_qbit(api, "h", listener())
            self.assertEqual(api.calls, [])
            with self.assertRaises(ValueError):
                await tf.filter_qbit(api, "h", listener((10,None)))
            self.assertEqual(api.calls, [])
            api = Qb(qb_rows(10), apply=False)
            with patch.object(tf, "sleep", AsyncMock()):
                with self.assertRaisesRegex(ValueError, "left stopped"):
                    await tf.filter_qbit(api, "h", listener((0,1)))

        async def test_aria_range_exclusions_and_verify(self):
            rows = aria_rows(100)
            rows[-1]["path"] = "/dl/root/readme.txt"
            api = Aria(rows)
            l = listener((10,20))
            await tf.filter_aria(api, "g", l, "/dl")
            self.assertEqual(api.calls,[{"select-file": ",".join(map(str, range(12,22)))}])
            self.assertEqual(l.size, sum(range(12,22)))
            self.assertEqual(len(l.file_limit_selected_paths),10)
            await tf.filter_aria(api, "g", l, "/dl")
            self.assertEqual(len(api.calls),1)
            api = Aria(aria_rows(10), apply=False)
            with patch.object(tf, "sleep", AsyncMock()):
                with self.assertRaisesRegex(ValueError, "left paused"):
                    await tf.filter_aria(api, "g", listener((0,1)), "/dl")

    class CycleRangeTests(unittest.IsolatedAsyncioTestCase):
        async def test_snapshot_persisted_and_never_resliced_on_restart(self):
            class PermanentError(Exception): pass
            async def save(status, **fields): status.job.update(fields)
            # The optional manifest index is independent of the transfer plan.
            # Exercise the actual index writer for both success and failure.
            coll = NS(find_one=AsyncMock(return_value=None), update_one=AsyncMock())
            db = NS(db=NS(auto_cycle_details={"123": coll}))
            metadata = code_from("bot/helper/auto_cycle/controller.py", "metadata", {
                "__package__": "bot.helper.auto_cycle",
                "database": db, "TgClient": NS(ID=123),
                "LOGGER": logging.getLogger("cycle-file-limit-test"),
                "Config": NS(TORRENT_TIMEOUT=120, TORRENT_LIMIT=1, DIRECT_LIMIT=0, LEECH_LIMIT=0),
                "monotonic": monotonic, "check_cancel": AsyncMock(), "STOPPED": {"stoppedDL"},
                "normalize_files": normalize_files, "sha256": sha256, "json": json, "GIB": GIB,
                "PermanentError": PermanentError, "SimpleNamespace": NS,
                "save": save, "check_blacklisted_keywords": AsyncMock(return_value=(False,None)),
                "Path": Path, "asyncio": asyncio,
            })
            job = {"_id":"f"*32, "sudo":False, "kind":"telegram", "is_leech":True,
                   "excluded":["txt"], "blacklist":[], "torrent":b"metadata",
                   "file_limit":[0,2]}
            manifest = [{"index":i, "name":f"pack/{i:03d}.mp4", "size":100}
                        for i in range(100)]
            # Total torrent exceeds configured torrent limit; the chosen files do not.
            manifest[0]["name"]="pack/info.txt"
            manifest[10]["size"]=2*GIB
            qb = NS(add=AsyncMock(), owned=AsyncMock(return_value={"state":"stoppedDL","hash":"h","name":"pack"}),
                    files=AsyncMock(return_value=list(reversed(manifest))),
                    get=AsyncMock(return_value={"piece_size":16384}))
            with tempfile.TemporaryDirectory() as d:
                _, files, piece = await metadata(qb,NS(job=job,validate_dump=lambda:None),Path(d))
                self.assertEqual(job["total_files"],2)
                self.assertEqual(job["total_bytes"],200)
                self.assertEqual(set(job["skipped"]),set(range(100))-{1,2})
                key = f"{job['_id']}:{job['manifest']}"
                coll.find_one.assert_awaited_once_with({"_id": key}, {"_id": 1})
                self.assertEqual(coll.update_one.await_count, 2)
                self.assertEqual(coll.update_one.await_args_list[0].args[1]["$setOnInsert"]["files"], files)
                coll.update_one.assert_awaited_with({"_id": key},
                    {"$setOnInsert": {"count": len(files)}}, upsert=True)
                batch = plan_batch(files,set(job["skipped"]),10*GIB,2*GIB,1*GIB,1,piece)
                self.assertEqual([x["index"] for x in batch],[1])
                # JSON-equivalent MongoDB recovered state. Alter filters to prove persisted selection wins.
                restored = dict(job)
                restored["excluded"] = ["mp4"]
                # A failure to refresh the details index must not discard a
                # valid persisted manifest or re-slice the original selection.
                coll.find_one.side_effect = OSError("test database unavailable")
                with self.assertLogs("cycle-file-limit-test", level="DEBUG") as logs:
                    _, files, piece = await metadata(qb,NS(job=restored,validate_dump=lambda:None),Path(d))
                self.assertIn("details index unavailable (OSError)", logs.output[0])
                self.assertEqual(coll.update_one.await_count, 2)
                batch = plan_batch(files,set(restored["skipped"])|{1},10*GIB,2*GIB,1*GIB,1,piece)
                self.assertEqual([x["index"] for x in batch],[2])
                self.assertEqual(restored["total_files"],2)
                self.assertEqual(job["skipped"],restored["skipped"])

    class DriveTests(unittest.TestCase):
        def test_count_exact_cloud_ids_and_download_same_plan(self):
            # Load the real Drive Count class without importing its Google dependencies.
            helper = types.ModuleType("bot.helper.mirror_leech_utils.gdrive_utils.helper")
            class Helper:
                G_DRIVE_DIR_MIME_TYPE = "folder"
                def __init__(self):
                    self.total_folders = self.total_files = self.proc_bytes = 0
            helper.GoogleDriveHelper = Helper
            sys.modules[helper.__name__]=helper
            tenacity=types.ModuleType("tenacity"); tenacity.RetryError=type("RetryError",(Exception,),{})
            sys.modules["tenacity"]=tenacity
            from bot.helper.mirror_leech_utils.gdrive_utils.count import GoogleDriveCount
            drive=GoogleDriveCount(FileFilter("txt","sample"), (1,3))
            rows = {"root":[{"name":"z.mp4","id":"Z","mimeType":"video","size":"5"},
                            {"name":"A","id":"A","mimeType":"folder"},
                            {"name":"b.mp4","id":"B","mimeType":"video","size":"13"},
                            {"name":"c.txt","id":"C","mimeType":"text","size":"99"}],
                    "A":[{"name":"a.mp4","id":"a","mimeType":"video","size":"7"},
                         {"name":"sample.mp4","id":"sample","mimeType":"video","size":"3"}]}
            drive.get_files_by_folder_id=lambda file_id:rows[file_id]
            res=drive._count_range({"id":"root","name":"Pack","mimeType":"folder"})
            self.assertEqual(res[:4],("Pack","Folder",18,2))
            self.assertEqual([r[0] for r in drive.selected_files],["B","Z"])
            env={"ospath": __import__("os").path, "makedirs":lambda *a,**k:None,
                 "NO_ELIGIBLE":"none"}
            download=code_from("bot/helper/mirror_leech_utils/gdrive_utils/download.py","_download_selected",env,cls="GoogleDriveDownload")
            calls=[]
            helper=NS(listener=NS(gdrive_limit_plan=drive.selected_files,gdrive_limit_folder=True,
                                  name="Pack",is_cancelled=False),
                      _path="/download",_download_file=lambda *args:calls.append(args))
            download(helper)
            self.assertEqual(calls,[("B","/download/Pack","b.mp4","video"),
                                    ("Z","/download/Pack","z.mp4","video")])

    class RcloneTests(unittest.IsolatedAsyncioTestCase):
        async def test_explicit_file_list_manifest(self):
            calls=[]
            listing=[{"Path":"z.mp4","Size":3},{"Path":"a.mp4","Size":5},
                     {"Path":"b.mp4","Size":7},{"Path":"sample.mp4","Size":100}]
            async def cmd_exec(cmd):
                if "--stat" in cmd:return json.dumps({"IsDir":True}),"",0
                if "size" in cmd:return json.dumps({"bytes":115}),"",0
                return json.dumps(listing),"",0
            async def download(remote, config, path):
                calls.append(Path(l.rclone_filter_manifest).read_text())
            l=listener((1,2),link="remote:folder",name="",rc_flags="",user_id=1,mid=1,
                       multi=1,message=None,on_download_error=AsyncMock(),on_download_start=AsyncMock())
            async def check_running_tasks(listener): return False,None
            env={"__package__":"bot.helper.mirror_leech_utils.download_utils",
                 "NamedTemporaryFile":tempfile.NamedTemporaryFile, "for_listener":lambda x:x.file_filter,
                 "choose_files":choose_files,"file_order":file_order,"NO_ELIGIBLE":"none",
                 "gather":asyncio.gather,"loads":json.loads,"token_hex":lambda n:"id",
                 "BinConfig":NS(RCLONE_NAME="rclone"),"cmd_exec":cmd_exec,
                 "task_dict":{},"task_dict_lock":asyncio.Lock(),"LOGGER":NS(info=lambda *a:None),
                 "stop_duplicate_check":AsyncMock(return_value=(None,None)),
                 "limit_checker":AsyncMock(return_value=None),"check_running_tasks":check_running_tasks,
                 "RcloneTransferHelper":lambda l:NS(download=download),
                 "RcloneStatus":lambda *args:NS(),"send_status_message":AsyncMock()}
            run=code_from("bot/helper/mirror_leech_utils/download_utils/rclone_download.py","add_rclone_download",env)
            await run(l,"/download/")
            l.on_download_error.assert_not_awaited()
            self.assertEqual(calls,["b.mp4\n"])
            self.assertEqual(l.size,7)
            self.assertIsNone(l.rclone_filter_manifest)

    unittest.main(verbosity=2)
