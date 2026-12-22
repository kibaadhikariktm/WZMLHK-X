"""Offline regression tests for media process bounds and expiring caches."""
import asyncio
import ast
import os
import sys
import tempfile
import types
import unittest
import subprocess
import shutil
from pathlib import Path
from time import time
from contextlib import suppress
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]

def test_low_ram():
    subprocess.run([sys.executable, str(__file__)], check=True)

if __name__ == "__main__":
    for name in ("bot", "bot.helper", "bot.helper.ext_utils", "bot.core"):
        mod = types.ModuleType(name)
        mod.__path__ = [str(ROOT.joinpath(*name.split(".")))]
        sys.modules[name] = mod
    config = types.ModuleType("bot.core.config_manager")
    config.Config = types.SimpleNamespace(FFMPEG_THREADS=1, FFMPEG_MAX_PARALLEL=1)
    sys.modules[config.__name__] = config
    from bot.helper.ext_utils import media_runtime as mrt
    from bot.helper.ext_utils.bounded_cache import TTLCache, DiskRows

    class MediaTests(unittest.IsolatedAsyncioTestCase):
        def test_thread_groups(self):
            cmd = mrt.command_for_media(["taskset","-c","0-4","ffmpeg","-i","x","-threads","16","y"])
            self.assertEqual(cmd[0], "ffmpeg")
            self.assertIn("-nostdin", cmd)
            self.assertEqual([cmd[i+1] for i,a in enumerate(cmd) if a=="-threads"], ["1","1"])
            custom = mrt.command_for_media(["ffmpeg","-i","x","-threads","3","y"],custom=True)
            self.assertEqual(custom[-2], "3")

        async def test_timeout_and_cancel(self):
            with patch.object(mrt, "command_for_media", side_effect=lambda c, **kw:c):
                with self.assertRaises(asyncio.TimeoutError):
                    await mrt.run_media([sys.executable,"-c","import time; time.sleep(10)"],timeout=.15,custom=True)
            listener=types.SimpleNamespace(is_cancelled=False)
            with patch.object(mrt, "command_for_media", side_effect=lambda c, **kw:c):
                task=asyncio.create_task(mrt.run_media([sys.executable,"-c","import time; time.sleep(10)"],listener=listener,custom=True))
                await asyncio.sleep(.05)
            for _ in range(100):
                if getattr(listener,"subproc",None):
                    break
                await asyncio.sleep(.01)
            listener.is_cancelled=True
            self.assertEqual((await asyncio.wait_for(task,3))[2],-9)
            self.assertIsNotNone(listener.subproc.returncode)

        async def test_parallel_gate(self):
            loop=asyncio.get_running_loop()
            gate=mrt._Gate()
            active=0
            peak=0
            async def job():
                nonlocal active,peak
                async with gate.slot(None):
                    active+=1
                    peak=max(peak,active)
                    await asyncio.sleep(.02)
                    active-=1
            await asyncio.gather(*(job() for _ in range(6)))
            self.assertEqual(peak,1)
            self.assertEqual(gate.active,0)

        async def test_output_limit(self):
            with patch.object(mrt, "command_for_media", side_effect=lambda c, **kw:c):
                with self.assertRaises(ValueError):
                    await asyncio.wait_for(mrt.run_media(
                        [sys.executable,"-c","import sys; sys.stdout.write('x'*5000000)"]),3)

        def test_download_ranges(self):
            src=ROOT/"bot/helper/ext_utils/hyperdl_utils.py"
            node=next(n for n in ast.parse(src.read_text()).body if isinstance(n,ast.FunctionDef) and n.name=="download_ranges")
            env={}
            exec(compile(ast.Module(body=[node],type_ignores=[]),str(src),"exec"),env)
            ranges=env["download_ranges"]
            for size,parts in ((1,8),(10000003,8),(1048576,1),(2147483649,9)):
                result=ranges(size,parts)
                self.assertEqual(result[0][0],0)
                self.assertEqual(result[-1][1],size-1)
                self.assertEqual(sum(b-a+1 for a,b in result),size)
                self.assertTrue(all(result[i][1]+1==result[i+1][0] for i in range(len(result)-1)))

        async def test_probe_and_sample(self):
            if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
                self.skipTest("FFmpeg unavailable")
            with tempfile.TemporaryDirectory() as d:
                p=Path(d,"test.mp4")
                subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=160x120:d=5","-c:v","mpeg4",str(p)],check=True)
                data=await mrt.probe(p)
                self.assertEqual(data["streams"][0]["codec_type"],"video")
                self.assertIs(await mrt.probe(p),data)
                # Load the real FFMpeg class without initializing Telegram.
                src=ROOT/"bot/helper/ext_utils/media_utils.py"
                cls=next(n for n in ast.parse(src.read_text()).body if isinstance(n,ast.ClassDef) and n.name=="FFMpeg")
                async def info(path):
                    data=await mrt.probe(path)
                    return (round(float(data["format"]["duration"])),None,None)
                async def streams(path):
                    return (await mrt.probe(path))["streams"]
                env=dict(run_media=mrt.run_media,setting=mrt.setting,ospath=os.path,time=time,
                         get_media_info=info,get_streams=streams,
                         BinConfig=types.SimpleNamespace(FFMPEG_NAME="ffmpeg"),
                         LOGGER=__import__("logging").getLogger(__name__),
                         time_to_seconds=lambda t:float(t.split(":")[-1]),
                         suppress=suppress,remove=AsyncMock(side_effect=os.remove))
                exec(compile(ast.Module(body=[cls],type_ignores=[]),str(src),"exec"),env)
                listener=types.SimpleNamespace(is_cancelled=False,subsize=p.stat().st_size)
                result=await env["FFMpeg"](listener).sample_video(str(p),3,1)
                self.assertTrue(result)
                self.assertEqual((await info(result))[0],3)
                self.assertTrue(p.is_file())
                self.assertFalse(any(x.name.startswith(".sample-") for x in Path(d).iterdir()))

        async def test_remux_only(self):
            if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
                self.skipTest("FFmpeg unavailable")
            src=ROOT/"bot/helper/ext_utils/media_utils.py"
            cls=next(n for n in ast.parse(src.read_text()).body
                     if isinstance(n,ast.ClassDef) and n.name=="FFMpeg")
            async def info(path):
                data=await mrt.probe(path)
                return (round(float(data["format"]["duration"])),None,None)
            env=dict(run_media=mrt.run_media,ospath=os.path,time=time,
                     get_media_info=info, BinConfig=types.SimpleNamespace(FFMPEG_NAME="ffmpeg"),
                     LOGGER=__import__("logging").getLogger(__name__),
                     aiopath=types.SimpleNamespace(exists=AsyncMock(side_effect=os.path.exists)),
                     time_to_seconds=lambda t:float(t.split(":")[-1]))
            exec(compile(ast.Module(body=[cls],type_ignores=[]),str(src),"exec"),env)
            with tempfile.TemporaryDirectory() as d:
                source=Path(d,"clip.mkv")
                subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=160x120:d=2",
                                "-f","lavfi","-i","sine=frequency=1000:duration=2",
                                "-c:v","libx264","-threads","1","-c:a","aac",str(source)],check=True)
                original=source.read_bytes()
                listener=types.SimpleNamespace(is_cancelled=False,subsize=len(original))
                ffmpeg=env["FFMpeg"](listener)
                with patch.object(ffmpeg,"_run",wraps=ffmpeg._run) as runner:
                    result=await ffmpeg.convert_video(str(source),"mp4")
                    self.assertEqual(runner.await_count,1)
                    cmd=runner.call_args.args[0]
                    self.assertEqual(cmd[cmd.index("-c")+1],"copy")
                    self.assertIn("+faststart",cmd)
                self.assertEqual(result,str(source.with_suffix(".mp4")))
                old_meta=await mrt.probe(source)
                new_meta=await mrt.probe(result)
                self.assertEqual([x["codec_name"] for x in old_meta["streams"]],
                                 [x["codec_name"] for x in new_meta["streams"]])
                self.assertEqual(source.read_bytes(),original)
                saved=Path(result).read_bytes()
                self.assertFalse(await ffmpeg.convert_video(str(source),"mp4"))
                self.assertEqual(Path(result).read_bytes(),saved)
                subtitle=Path(d,"subtitle.srt")
                subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\nTest subtitle\n")
                unsupported=Path(d,"subtitled.mkv")
                subprocess.run(["ffmpeg","-v","error","-i",str(source),"-i",str(subtitle),
                                "-map","0","-map","1:s","-c","copy",str(unsupported)],check=True)
                data=unsupported.read_bytes()
                with patch.object(ffmpeg,"_run",wraps=ffmpeg._run) as runner:
                    self.assertFalse(await ffmpeg.convert_video(str(unsupported),"mp4"))
                    self.assertEqual(runner.await_count,1)
                self.assertEqual(unsupported.read_bytes(),data)
                self.assertFalse(unsupported.with_suffix(".mp4").exists())
                self.assertFalse(any(p.name.startswith(".remux-") for p in Path(d).iterdir()))

    class CacheTests(unittest.IsolatedAsyncioTestCase):
        async def test_ttl_and_lru(self):
            closed=[]
            cache=TTLCache(asyncio.get_running_loop(),lambda:2,lambda:.07,cleanup=closed.append)
            cache["a"]=1;cache["b"]=2
            self.assertEqual(cache["a"],1)
            cache["c"]=3
            self.assertNotIn("b",cache)
            self.assertEqual(closed,[2])
            await asyncio.sleep(.1)
            self.assertEqual(len(cache),0)
            self.assertCountEqual(closed,[1,2,3])

        def test_disk_rows(self):
            data=[{"Name":f"file {i}"} for i in range(3000)]
            rows=DiskRows(data)
            try:
                self.assertEqual(len(rows),len(data))
                self.assertEqual(rows[2999],data[-1])
                self.assertEqual(rows[12],data[12])
            finally:
                rows.close()

    unittest.main(verbosity=2)
