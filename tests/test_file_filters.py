"""Offline regression tests; fake bot modules are isolated in a subprocess."""
import asyncio
import ast
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]


def test_file_filters():
    subprocess.run([sys.executable, str(__file__)], check=True)


if __name__ == "__main__":
    for name in ("bot", "bot.helper", "bot.helper.ext_utils"):
        mod = types.ModuleType(name)
        mod.__path__ = [str(ROOT.joinpath(*name.split(".")))]
        sys.modules[name] = mod

    from bot.helper.ext_utils.file_filters import (
        FileFilter, filter_contents, keyword_match, task_keyword_match, NO_ELIGIBLE,
        words, patterns,
    )
    from bot.helper.ext_utils import torrent_filters as tf

    def listener(**kwargs):
        return types.SimpleNamespace(file_filter=FileFilter("txt", "sample.mp4",
            r"^trailer[-_].*\.mp4$", True), is_cancelled=False, **kwargs)

    class FilterTests(unittest.TestCase):
        def test_extension_suffix(self):
            f = FileFilter(".txt, NFO tar.gz", early=True)
            for name in ("file.TXT", "f.nfo", "a.tar.gz"):
                self.assertTrue(f.match(name, early=True))
            for name in ("text", "notxt", "file.txt.mp4", "a.gz"):
                self.assertFalse(f.match(name, early=True))

        def test_keyword_is_literal_and_scoped_to_file(self):
            f = listener().file_filter
            self.assertTrue(f.match("show/SAMPLE.MP4", early=True))
            self.assertFalse(f.match("sample.mp4/full.mp4", early=True))
            self.assertFalse(f.match("show/not-samplexmp4", early=True))
            self.assertTrue(keyword_match("movie.[sample].mp4", "[sample]"))
            self.assertFalse(keyword_match("movie.sample.mp4", "[sample]"))

        def test_legacy_keyword_normalization(self):
            self.assertEqual(words(["foo", None, " "]), ["foo"])
            self.assertEqual(task_keyword_match("https://x/HD%20CAMRIP.mp4", "camrip"), "camrip")
            self.assertIsNone(task_keyword_match("https://x/scamrip.mp4", "camrip"))

        def test_regex_basename_and_relative_path(self):
            f = FileFilter(regexes=r"^sample(?:[-_ .].*)?\.mp4$" + "\n" + r"^extras/.*\.mkv$", early=True)
            self.assertTrue(f.match("dir/Sample-01.MP4", early=True))
            self.assertTrue(f.match("extras/video.mkv", early=True))
            self.assertFalse(f.match("dir/video.mp4", early=True))
            self.assertEqual(len(patterns("one\ntwo\n")), 2)

        def test_invalid_and_excessive_regex(self):
            with self.assertRaisesRegex(ValueError, "Invalid"):
                FileFilter(regexes="[")
            with self.assertRaisesRegex(ValueError, "at most"):
                FileFilter(regexes="x" * 513)

        def test_regex_timeout_fails_safe(self):
            f = FileFilter(regexes=r"(a+)+$", early=True)
            with self.assertRaisesRegex(ValueError, "time limit"):
                f.match("a" * 10000 + "!", early=True)

        def test_disabled_keeps_early_download_and_post_filter(self):
            f = FileFilter("txt", "sample", early=False)
            self.assertFalse(f.match("sample.txt", early=True))
            self.assertTrue(f.match("sample.txt"))

        def test_internal_extensions_do_not_activate_network_filtering(self):
            f = FileFilter("aria2 !qB", early=True)
            self.assertFalse(f.active)
            self.assertTrue(f.match("unfinished.mp4.!qB"))

        def test_archive_preservation(self):
            f = FileFilter("rar 001 mp4", "sample", early=True, preserve=True)
            self.assertFalse(f.match("sample.part01.rar", early=True))
            self.assertFalse(f.match("sample.mp4.001", early=True))
            self.assertTrue(f.match("sample.mp4", early=True))
            self.assertTrue(f.match("sample.part01.rar", preserve=False))

        def test_direct_manifest_size(self):
            rows = [{"path": "dir", "filename": "sample.mp4", "size": 12},
                    {"path": "dir", "filename": "video.mp4", "size": 30}]
            self.assertEqual(filter_contents(listener(), rows, 42), ([rows[1]], 30))
            del rows[1]["size"]
            self.assertEqual(filter_contents(listener(), rows, 42), ([rows[1]], 42))
            self.assertEqual(filter_contents(listener(), rows[:1], 12), ([], 0))

    class Qb:
        def __init__(self, rows, apply=True):
            self.rows = rows
            self.calls = []
            self.apply = apply
        async def files(self, hash_):
            return self.rows
        async def file_prio(self, *, hash, id, priority):
            self.calls.append((id, priority))
            if self.apply:
                for row in self.rows:
                    if row.index in id:
                        row.priority = priority

    def qb_row(i, name, priority=1, size=50):
        return types.SimpleNamespace(index=i, name=name, priority=priority, size=size)

    class Aria:
        def __init__(self, rows, apply=True):
            self.rows = rows
            self.calls = []
            self.apply = apply
        async def getFiles(self, gid):
            return self.rows
        async def changeOption(self, gid, opts):
            self.calls.append(opts)
            if self.apply:
                wanted = opts["select-file"].split(",")
                for row in self.rows:
                    row["selected"] = str(row["index"] in wanted).lower()

    def aria_row(i, name, selected="true", size=50):
        return {"index": str(i), "path": "/downloads/t/" + name,
                "selected": selected, "length": str(size)}

    class TorrentTests(unittest.IsolatedAsyncioTestCase):
        async def test_qbit_automatic_and_manual_selection(self):
            q = Qb([qb_row(0, "dir/sample.mp4"), qb_row(1, "dir/movie.mp4", size=333),
                    qb_row(2, "extras.txt"), qb_row(3, "other.mp4", priority=0)])
            l = listener()
            await tf.filter_qbit(q, "hash", l)
            self.assertEqual(q.calls, [([0, 2], 0)])
            self.assertEqual(l.size, 333)
            self.assertTrue(l.auto_filtered)
            # User reselects a prohibited file; confirmation reapplies the rule.
            q.rows[0].priority = 1
            await tf.filter_qbit(q, "hash", l)
            self.assertEqual([r.priority for r in q.rows], [0, 1, 0, 0])

        async def test_qbit_all_excluded_never_changes_priority(self):
            q = Qb([qb_row(0, "SAMPLE.mp4"), qb_row(1, "readme.txt")])
            with self.assertRaisesRegex(ValueError, NO_ELIGIBLE):
                await tf.filter_qbit(q, "hash", listener())
            self.assertEqual(q.calls, [])

        async def test_qbit_verification_fails_closed(self):
            q = Qb([qb_row(0, "sample.mp4"), qb_row(1, "movie.mp4")], apply=False)
            with patch.object(tf, "sleep", AsyncMock()):
                with self.assertRaisesRegex(ValueError, "left stopped"):
                    await tf.filter_qbit(q, "hash", listener())

        async def test_qbit_large_manifest_chunking(self):
            q = Qb([qb_row(i, "sample.mp4") for i in range(1100)] + [qb_row(1100, "keep.mp4")])
            await tf.filter_qbit(q, "hash", listener())
            self.assertEqual([len(ids) for ids, _ in q.calls], [500, 500, 100])

        async def test_aria_selected_ids(self):
            a = Aria([aria_row(1, "dir/sample.mp4"), aria_row(2, "movie.mp4", size=99),
                      aria_row(3, "other.txt"), aria_row(4, "ignored.mp4", "false")])
            l = listener()
            await tf.filter_aria(a, "gid", l, "/downloads/t")
            self.assertEqual(a.calls, [{"select-file": "2"}])
            self.assertEqual(l.size, 99)
            self.assertEqual([r["selected"] for r in a.rows], ["false", "true", "false", "false"])

        async def test_aria_all_excluded(self):
            a = Aria([aria_row(1, "sample.mp4")])
            with self.assertRaisesRegex(ValueError, NO_ELIGIBLE):
                await tf.filter_aria(a, "gid", listener(), "/downloads/t")
            self.assertEqual(a.calls, [])

        async def test_aria_verification_fails_closed(self):
            a = Aria([aria_row(1, "sample.mp4"), aria_row(2, "movie.mp4")], apply=False)
            with patch.object(tf, "sleep", AsyncMock()):
                with self.assertRaisesRegex(ValueError, "left paused"):
                    await tf.filter_aria(a, "gid", listener(), "/downloads/t")

        async def test_cancelled_verification(self):
            q = Qb([qb_row(0, "sample.mp4"), qb_row(1, "movie.mp4")])
            l = listener()
            l.is_cancelled = True
            self.assertEqual(await tf.filter_qbit(q, "hash", l), [])

        async def test_inactive_rules_do_not_modify_priority(self):
            l = listener()
            l.file_filter = FileFilter("txt", early=False)
            q = Qb([qb_row(0, "readme.txt")])
            await tf.filter_qbit(q, "hash", l)
            self.assertEqual(q.calls, [])

        async def test_qbit_metadata_pipeline_never_starts_before_verified_filter(self):
            from contextlib import suppress
            from time import monotonic

            async def simulate(all_excluded=False, manual=False, queued=False):
                calls = []
                q = Qb([qb_row(0, "sample.mp4"), qb_row(1, "readme.txt" if all_excluded else "keep.mp4")])
                q.add = AsyncMock(side_effect=lambda form: calls.append(("add", dict(form))))
                q.info = AsyncMock(return_value=[types.SimpleNamespace(tags=["123"],
                    save_path="/tmp/filter-test", hash="hash", state="stoppedDL", name="pack")])
                async def start(hashes):
                    calls.append(("start", [r.priority for r in q.rows]))
                q.start = start
                q.stop = AsyncMock()
                q.delete = AsyncMock()
                q.delete_tags = AsyncMock()
                class Form:
                    @classmethod
                    def with_client(cls, _):
                        return cls()
                    def __init__(self):
                        self.data = {}
                    def __getattr__(self, name):
                        def setter(value):
                            self.data[name] = value
                            return self
                        return setter
                    def build(self):
                        return self.data
                class Event(asyncio.Event):
                    async def wait(self):
                        calls.append(("slot", None))
                        self.set()
                        return await super().wait()

                class QueueStatus:
                    def __init__(self, listener, gid, state):
                        self.listener, self._gid = listener, gid
                l = listener(mid=123, name="", link="magnet:test", message=None, multi=1,
                             is_rss=False, select=manual, custom_name="", on_download_start=AsyncMock(),
                             on_download_error=AsyncMock())
                p = ROOT / "bot/helper/mirror_leech_utils/download_utils/qbit_download.py"
                # Exercise the real registration/cleanup helpers alongside the
                # filtered path. Only the external services and queue are faked.
                names = {"PendingQbitStatus", "QbitRegistrationTimeout", "_pending_status",
                         "_add_and_find_torrent", "_remove_owned_registration",
                         "_abort_registration", "_add_filtered_qb"}
                constants = {"QB_REGISTRATION_TIMEOUT", "QB_CLEANUP_TIMEOUT"}
                nodes = [node for node in ast.parse(p.read_text()).body
                         if getattr(node, "name", None) in names
                         or (isinstance(node, ast.Assign) and any(
                             isinstance(target, ast.Name) and target.id in constants
                             for target in node.targets))]
                env = dict(TorrentManager=types.SimpleNamespace(qbittorrent=types.SimpleNamespace(
                    torrents=q, app=types.SimpleNamespace(version=AsyncMock(return_value="v5.1.0")))),
                    AddFormBuilder=Form, aiopath=types.SimpleNamespace(exists=AsyncMock(return_value=False)),
                    check_running_tasks=AsyncMock(return_value=(queued, Event() if queued else None)),
                    task_dict_lock=asyncio.Lock(), task_dict={}, QbittorrentStatus=lambda *a, **k: object(),
                    QueueStatus=QueueStatus, send_status_message=AsyncMock(), monotonic=monotonic,
                    current_task=asyncio.current_task, timeout=asyncio.timeout,
                    TimeoutError=TimeoutError, CancelledError=asyncio.CancelledError,
                    LOGGER=logging.getLogger("qbit-filter-test"),
                    release_download_reservation=AsyncMock(),
                    Path=Path, suppress=suppress, Config=types.SimpleNamespace(BASE_URL="mock", TORRENT_TIMEOUT=120),
                    filter_qbit=tf.filter_qbit, check_blacklisted_keywords=AsyncMock(return_value=(False, None)),
                    stop_duplicate_check=AsyncMock(return_value=(None, None)), limit_checker=AsyncMock(return_value=None),
                    on_download_start=AsyncMock(), send_message=AsyncMock(), bt_selection_buttons=lambda *a: None,
                    qb_torrents={}, sleep=AsyncMock(), AQError=RuntimeError)
                exec(compile(ast.Module(body=nodes, type_ignores=[]), str(p), "exec"), env)
                await env["_add_filtered_qb"](l, "/tmp/filter-test", None, None)
                return q, l, calls, env

            q, l, calls, _ = await simulate(queued=True)
            self.assertEqual(calls[0], ("slot", None))
            self.assertEqual(calls[1][1]["stop_condition"], "MetadataReceived")
            self.assertEqual(calls[-1], ("start", [0, 1]))
            self.assertEqual([c for c in calls if c[0] == "start"], [("start", [0, 1])])
            l.on_download_error.assert_not_awaited()
            q, l, calls, _ = await simulate(all_excluded=True)
            self.assertFalse(any(c[0] == "start" for c in calls))
            l.on_download_error.assert_awaited_once()
            q.delete.assert_awaited_once_with(["hash"], True)
            q, l, calls, env = await simulate(manual=True)
            self.assertFalse(any(c[0] == "start" for c in calls))
            env["send_message"].assert_awaited_once()
            l.on_download_error.assert_not_awaited()

        async def test_post_cleanup_symlink_keeps_seed_file(self):
            # Execute actual cleanup function in isolation, with real local IO.
            path = ROOT / "bot/helper/ext_utils/files_utils.py"
            tree = ast.parse(path.read_text())
            fn = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
                      and node.name == "remove_excluded_files")
            async def sync(fn, *args, **kwargs):
                return list(fn(*args, **kwargs))
            async def remove(path):
                os.unlink(path)
            ns = {"__name__": "bot.helper.ext_utils.files_utils", "__package__": "bot.helper.ext_utils",
                  "sync_to_async": sync, "remove": remove, "walk": os.walk, "ospath": os.path}
            exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), ns)
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                source = root / "sample.mp4"
                source.write_text("seed")
                target = root / "upload"
                target.mkdir()
                (target / "sample.mp4").symlink_to(source)
                (target / "movie.mp4").write_text("keep")
                self.assertEqual(await ns["remove_excluded_files"](target, listener().file_filter), 1)
                self.assertTrue(source.exists())
                self.assertFalse((target / "sample.mp4").exists())
                self.assertTrue((target / "movie.mp4").exists())

    unittest.main()
