"""Offline tests for explicit filename extension preservation."""
import ast
import asyncio
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT / "bot/helper/ext_utils/filename_extension.py"))
preserve = HELPERS["preserve_extension"]
restore = HELPERS["restore_download_extension"]


class ExtensionTests(unittest.TestCase):
    def test_source_name_and_mime(self):
        for original, renamed, expected in (
            ("original.JPG", "My Photo", "My Photo.JPG"),
            ("original.mkv", "My Video", "My Video.mkv"),
            ("original.tar.gz", "Collection", "Collection.tar.gz"),
            ("original.part01.rar", "Collection", "Collection.part01.rar"),
            ("original.7z.001", "Collection", "Collection.7z.001"),
            ("original.pdf", "My File.pdf", "My File.pdf"),
            ("original.mkv", "My File.mp4", "My File.mp4"),
            ("../folder/image.png", "My Photo", "My Photo.png"),
            ("C:\\folder\\image.png", "My Photo", "My Photo.png"),
        ):
            self.assertEqual(preserve(renamed, original), expected)
        self.assertEqual(preserve("Photo", mime_type="IMAGE/JPEG; charset=binary"), "Photo.jpg")
        self.assertEqual(preserve("Movie", mime_type="video/x-matroska"), "Movie.mkv")
        self.assertEqual(preserve("Archive", mime_type="application/zip"), "Archive.zip")
        self.assertEqual(preserve("Unknown", mime_type="application/octet-stream"), "Unknown")
        self.assertEqual(preserve("Unknown", mime_type="text/html"), "Unknown")
        self.assertEqual(preserve("Unknown", "../noextension"), "Unknown")

    def test_completed_file_rename_without_mutating_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory, "My Photo")
            original.write_bytes(b"original bytes")
            detector = Mock(return_value="image/jpeg")
            restored = Path(restore(original, detector))
            self.assertEqual(restored.name, "My Photo.jpg")
            self.assertEqual(restored.read_bytes(), b"original bytes")
            self.assertFalse(original.exists())
            self.assertEqual(restore(restored, detector), str(restored))
            detector.assert_called_once()

    def test_no_overwrite_and_no_folders_or_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory, "File")
            source.write_bytes(b"source")
            dest = source.with_suffix(".jpg")
            dest.write_bytes(b"existing")
            detector = Mock(return_value="image/jpeg")
            self.assertEqual(restore(source, detector), str(source))
            self.assertEqual(source.read_bytes(), b"source")
            self.assertEqual(dest.read_bytes(), b"existing")
            folder = Path(directory, "Folder")
            folder.mkdir()
            symlink = Path(directory, "Link")
            symlink.symlink_to(source)
            detector.reset_mock()
            self.assertEqual(restore(folder, detector), str(folder))
            self.assertEqual(restore(symlink, detector), str(symlink))
            detector.assert_not_called()

    def test_unknown_content_is_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory, "Unknown")
            source.write_bytes(b"data")
            self.assertEqual(restore(source, lambda _: "application/octet-stream"), str(source))
            self.assertTrue(source.exists())


class CompletionTests(unittest.IsolatedAsyncioTestCase):
    async def test_completed_rename_before_merge_and_skip_torrents(self):
        # Execute the exact extension-restoration block from the listener.
        tree = ast.parse((ROOT / "bot/helper/listeners/task_listener.py").read_text())
        func = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)
                    and n.name == "on_download_complete")
        start = next(i for i, n in enumerate(func.body)
                     if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "restored_name")
        end = next(i for i, n in enumerate(func.body)
                   if i > start and isinstance(n, ast.If) and "hasattr(self, 'batch')" in ast.unparse(n.test))
        node = ast.parse("async def run(self):\n    pass\n").body[0]
        node.body = func.body[start:end] + ast.parse("return restored_name").body
        env = dict(ospath=os.path, missing_extension=HELPERS["missing_extension"],
                   restore_download_extension=restore, get_mime_type=Mock(return_value="image/jpeg"),
                   aiopath=NS(isfile=AsyncMock(side_effect=os.path.isfile)),
                   sync_to_async=AsyncMock(side_effect=lambda f,*args:f(*args)), LOGGER=Mock())
        exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), "<listener>", "exec"), env)
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory, "Collection")
            folder.mkdir()
            source = folder / "Photo"
            source.write_bytes(b"photo")
            child = NS(dir=directory, folder_name="/Collection", custom_name="Photo",
                       name="Photo", seed=False, is_torrent=True, is_qbit=False, is_cancelled=False)
            self.assertIsNone(await env["run"](child))
            self.assertTrue(source.exists())
            child.is_torrent = False
            child.seed = True
            self.assertIsNone(await env["run"](child))
            child.seed = False
            self.assertEqual(await env["run"](child), "Photo.jpg")
            self.assertEqual(child.name, "Photo.jpg")
            self.assertEqual((folder / "Photo.jpg").read_bytes(), b"photo")

class DirectMetadataTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_http_probe_and_torrent_metadata(self):
        tree = ast.parse((ROOT / "bot/modules/mirror_leech.py").read_text())
        block = next(n.body for n in ast.walk(tree) if isinstance(n, ast.If)
                     and any(isinstance(item, ast.Assign)
                             and ast.unparse(item.targets[0]) == "source_name"
                             for item in n.body))
        start = next(i for i, n in enumerate(block) if isinstance(n, ast.Assign)
                     and ast.unparse(n.targets[0]) == "source_name")
        end = next(i for i, n in enumerate(block) if i > start and isinstance(n, ast.If)
                   and "file_limit_torrent_url" in ast.unparse(n))
        node = ast.parse("async def run(self, filt):\n    pass").body[0]
        node.body = block[start:end]
        env = dict(missing_extension=HELPERS["missing_extension"], preserve_extension=preserve,
                   get_content_type=AsyncMock(), NO_ELIGIBLE="filtered")
        exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), "<direct>", "exec"), env)
        filt = NS(active=False)
        for content_type, filename, expected in (
            ("image/jpeg", "original.jpg", "New name.jpg"),
            ("video/x-matroska", None, "New name.mkv"),
            ("application/octet-stream", "original.tar.gz", "New name.tar.gz"),
            ("application/x-bittorrent", "original.torrent", "New name"),
            ("text/html", "landing.html", "New name"),
        ):
            listener = NS(custom_name="New name", name="New name", link="https://example.invalid")
            env["get_content_type"].reset_mock(return_value=True)
            env["get_content_type"].return_value = (content_type, filename)
            await env["run"](listener, filt)
            self.assertEqual(listener.name, expected)
            env["get_content_type"].assert_awaited_once_with(listener.link, include_filename=True)
