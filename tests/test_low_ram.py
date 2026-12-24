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

        def test_mp4_reencode_precedence(self):
            self.assertTrue(mrt.mp4_reencode_enabled())
            for default in (True, False):
                with patch.dict(config.Config.__dict__, FFMPEG_MP4_REENCODE=default):
                    self.assertIs(mrt.mp4_reencode_enabled({}), default)
                    self.assertIs(mrt.mp4_reencode_enabled({"FFMPEG_MP4_REENCODE": None}), default)
                    for personal in (True, False):
                        self.assertIs(mrt.mp4_reencode_enabled({"FFMPEG_MP4_REENCODE": personal}), personal)

        async def test_mp4_user_settings(self):
            path = ROOT / "bot/modules/users_settings.py"
            nodes = [n for n in ast.parse(path.read_text()).body
                     if getattr(n, "name", None) in ("get_user_settings", "edit_user_settings")]
            for node in nodes:
                node.decorator_list = []
            data = {123: {}, 456: {"FFMPEG_MP4_REENCODE": False}}
            class Buttons:
                def __init__(self):
                    self.items = []
                def data_button(self, title, callback, *a, **kw):
                    self.items.append((title, callback))
                def build_menu(self, *a):
                    return self.items
            env = dict(user_data=data, Config=types.SimpleNamespace(FFMPEG_CMDS={}),
                       ButtonMaker=Buttons, ButtonStyle=types.SimpleNamespace(DANGER="danger"),
                       handler_dict={}, mp4_reencode_enabled=mrt.mp4_reencode_enabled,
                       update_user_ldata=lambda uid, key, value: data.setdefault(uid, {}).__setitem__(key, value),
                       database=types.SimpleNamespace(update_user_data=AsyncMock()),
                       update_user_settings=AsyncMock())
            exec(compile(ast.Module(body=nodes,type_ignores=[]),str(path),"exec"), env)
            person = types.SimpleNamespace(id=123, mention=lambda **kw:"Test")
            query = types.SimpleNamespace(from_user=person, message=None, answer=AsyncMock())
            with patch.dict(config.Config.__dict__, FFMPEG_MP4_REENCODE=False):
                text, buttons = await env["get_user_settings"](person, "ffset")
                self.assertIn("Fast (remux only) · Bot default", text)
                self.assertIn(("Enable Smart MP4","userset 123 mp4mode smart"), buttons)
                self.assertIn(("Use Fast Remux","userset 123 mp4mode fast"), buttons)
                for action, expected in (("smart",True),("fast",False),("default",None)):
                    query.data = f"userset 123 mp4mode {action}"
                    await env["edit_user_settings"](None, query)
                    self.assertIs(data[123].get("FFMPEG_MP4_REENCODE"), expected)
                    env["database"].update_user_data.assert_awaited_with(123)
                    env["update_user_settings"].assert_awaited_with(query,stype="ffset")
                    text, buttons = await env["get_user_settings"](person, "ffset")
                    self.assertIn("Personal" if expected is not None else "Bot default",text)
                    if expected is not None:
                        self.assertIn(("Use Bot Default","userset 123 mp4mode default"),buttons)
                query.data = "userset 456 mp4mode smart"
                await env["edit_user_settings"](None, query)
                query.answer.assert_awaited_with("Not Yours!",show_alert=True)
                self.assertFalse(data[456]["FFMPEG_MP4_REENCODE"])
                query.data = "userset 123 mp4mode invalid"
                await env["edit_user_settings"](None, query)
                self.assertNotIn("FFMPEG_MP4_REENCODE",data[123])

        def test_h264_preset(self):
            self.assertEqual(mrt.h264_preset(), "superfast")
            for value in ("ultrafast", "superfast", "veryfast", "faster", "fast",
                          "medium", "slow", "slower", "veryslow", "placebo"):
                with patch.dict(config.Config.__dict__, FFMPEG_VIDEO_PRESET=value):
                    self.assertEqual(mrt.h264_preset(), value)
            for value, expected in [(" ULTRAFAST ", "ultrafast"), ("", "superfast"),
                                    ("-c:v", "superfast"), (None, "superfast"),
                                    (True, "superfast")]:
                with patch.dict(config.Config.__dict__, FFMPEG_VIDEO_PRESET=value):
                    self.assertEqual(mrt.h264_preset(), expected)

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

        async def test_smart_mp4_conversion(self):
            if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
                self.skipTest("FFmpeg unavailable")
            src=ROOT/"bot/helper/ext_utils/media_utils.py"
            cls=next(n for n in ast.parse(src.read_text()).body
                     if isinstance(n,ast.ClassDef) and n.name=="FFMpeg")
            async def info(path):
                data=await mrt.probe(path)
                return (round(float(data["format"]["duration"])),None,None)
            env=dict(run_media=mrt.run_media,ospath=os.path,time=time,
                     get_media_info=info, probe=mrt.probe, setting=mrt.setting, cpu_capacity=mrt.cpu_capacity, h264_preset=mrt.h264_preset, mp4_reencode_enabled=mrt.mp4_reencode_enabled, re=__import__("re"),
                     is_video_split=lambda _:False, _duration=lambda val:round(float(val or 0)), BinConfig=types.SimpleNamespace(FFMPEG_NAME="ffmpeg"),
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
                with patch.dict(config.Config.__dict__, FFMPEG_VIDEO_PRESET="ultrafast", FFMPEG_MP4_REENCODE=False), patch.object(ffmpeg,"_run",wraps=ffmpeg._run) as runner:
                    result=await ffmpeg.convert_video(str(source),"mp4")
                    self.assertEqual(runner.await_count,1)
                    cmd=runner.call_args.args[0]
                    self.assertEqual(cmd[cmd.index("-c")+1],"copy")
                    self.assertFalse(any(v.startswith("-preset:") for v in cmd))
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
                # H.264 + WMA: repair only the audio, and keep the video stream.
                mixed = Path(d, "mixed.mkv")
                subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=160x120:d=2",
                                "-f","lavfi","-i","anullsrc=r=44100:cl=stereo","-t","2",
                                "-c:v","libx264","-threads","1","-c:a","wmav2",str(mixed)],check=True)
                mixed_original = mixed.read_bytes()
                # An incompatible audio track must not trigger encoding in
                # fast mode; a personal opt-in overrides a disabled global.
                with patch.dict(config.Config.__dict__, FFMPEG_MP4_REENCODE=False), patch.object(ffmpeg,"_run",wraps=ffmpeg._run) as runner:
                    self.assertFalse(await ffmpeg.convert_video(str(mixed),"mp4"))
                    self.assertEqual(runner.await_count,1)
                    self.assertFalse(any(v.startswith("-c:") for v in runner.call_args.args[0]))
                self.assertEqual(mixed.read_bytes(),mixed_original)
                self.assertFalse(mixed.with_suffix(".mp4").exists())
                listener.user_dict = {"FFMPEG_MP4_REENCODE":True}
                with patch.dict(config.Config.__dict__, FFMPEG_VIDEO_PRESET="ultrafast", FFMPEG_MP4_REENCODE=False), patch.object(ffmpeg,"_run",wraps=ffmpeg._run) as runner:
                    audio_fixed = await ffmpeg.convert_video(str(mixed),"mp4")
                    self.assertEqual(runner.await_count,2)
                    fallback=runner.call_args.args[0]
                    self.assertIn("aac",fallback)
                    self.assertNotIn("libx264",fallback)
                    self.assertFalse(any(v.startswith("-preset:") for v in fallback))
                    self.assertFalse(any(v.startswith("-threads:") for v in fallback))
                    self.assertTrue(runner.call_args.kwargs["custom"])
                    self.assertEqual([fallback[i+1] for i,v in enumerate(fallback) if v=="-threads"],["1","1"])
                self.assertEqual(audio_fixed,str(mixed.with_suffix(".mp4")))
                self.assertEqual([x["codec_name"] for x in (await mrt.probe(audio_fixed))["streams"]],["h264","aac"])
                self.assertEqual(mixed.read_bytes(),mixed_original)
                # Mixed tracks: the pre-existing AAC and H.264 streams must still
                # use packet copy even when another audio track needs conversion.
                multi = Path(d, "multi.mkv")
                subprocess.run(["ffmpeg","-v","error","-i",str(source),"-i",str(mixed),
                                "-map","0:v","-map","0:a","-map","1:a","-c","copy",str(multi)],check=True)
                with patch.object(config.Config,"FFMPEG_THREADS",8):
                    with patch.object(ffmpeg,"_run",wraps=ffmpeg._run) as runner:
                        mult_fixed=await ffmpeg.convert_video(str(multi),"mp4")
                        fallback=runner.call_args.args[0]
                        self.assertIn("-c:2",fallback)
                        self.assertNotIn("-c:0",fallback)
                        self.assertNotIn("-c:1",fallback)
                        actual=mrt.command_for_media(fallback,custom=True)
                        self.assertEqual([actual[i+1] for i,a in enumerate(actual) if a=="-threads"],["1","1"])
                self.assertTrue(mult_fixed)
                self.assertEqual([x["codec_name"] for x in (await mrt.probe(mult_fixed))["streams"]],["h264","aac","aac"])

                # Real WMV: verify the H.264/AAC fallback and original preservation.
                legacy=Path(d,"legacy.wmv")
                subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=160x120:d=2",
                                "-f","lavfi","-i","anullsrc=r=44100:cl=stereo","-t","2",
                                "-map","1:a","-map","0:v","-c:v","wmv2","-threads","1","-c:a","wmav2",str(legacy)],check=True)
                legacy_original=legacy.read_bytes()
                listener.user_dict = {"FFMPEG_MP4_REENCODE":False}
                with patch.dict(config.Config.__dict__, FFMPEG_MP4_REENCODE=True), patch.object(ffmpeg,"_run",wraps=ffmpeg._run) as runner:
                    self.assertFalse(await ffmpeg.convert_video(str(legacy),"mp4"))
                    self.assertEqual(runner.await_count,1)
                    self.assertFalse(any(v.startswith("-c:") for v in runner.call_args.args[0]))
                self.assertEqual(legacy.read_bytes(), legacy_original)
                self.assertFalse(legacy.with_suffix(".mp4").exists())
                listener.user_dict = {}
                thread_cases = [
                    (1, {}, 1, 1), (2, {}, 2, 2), (3, {}, 3, 2),
                    (4, {}, 4, 2), (8, {}, 4, 2),
                    (8, {"FFMPEG_VIDEO_ENCODER_THREADS": 6, "FFMPEG_VIDEO_DECODER_THREADS": 3, "FFMPEG_VIDEO_PRESET": "ultrafast"}, 6, 3),
                    (8, {"FFMPEG_VIDEO_ENCODER_THREADS": 16, "FFMPEG_VIDEO_DECODER_THREADS": 16}, 8, 8),
                    (8, {"FFMPEG_VIDEO_ENCODER_THREADS": 0, "FFMPEG_VIDEO_DECODER_THREADS": -2}, 1, 1),
                    (8, {"FFMPEG_VIDEO_ENCODER_THREADS": "invalid", "FFMPEG_VIDEO_DECODER_THREADS": None, "FFMPEG_VIDEO_PRESET": "invalid"}, 4, 2),
                    (16, {}, 4, 2),
                ]
                for case_idx, (capacity, settings, expected_enc, expected_dec) in enumerate(thread_cases):
                    with patch.dict(config.Config.__dict__, settings), patch.dict(env,cpu_capacity=lambda:capacity), patch.object(ffmpeg,"_run",wraps=ffmpeg._run) as runner:
                        video_fixed=await ffmpeg.convert_video(str(legacy),"mp4")
                        self.assertTrue(video_fixed)
                        self.assertEqual(runner.await_count,2)
                        fallback=runner.call_args.args[0]
                        self.assertIn("libx264",fallback)
                        self.assertIn("aac",fallback)
                        expected_preset = "ultrafast" if settings.get("FFMPEG_VIDEO_PRESET") == "ultrafast" else "superfast"
                        self.assertEqual(fallback[fallback.index("-preset:1")+1],expected_preset)
                        self.assertEqual([fallback[i+1] for i,v in enumerate(fallback) if v=="-threads"],["1","1"])
                        actual=mrt.command_for_media(fallback,custom=True)
                        input_opts=actual[:actual.index("-i")]
                        output_opts=actual[actual.index("-i")+2:]
                        # Input and output index 1 here is video, 0 is audio.
                        if expected_dec==1:
                            self.assertNotIn("-threads:1",input_opts)
                        else:
                            self.assertEqual(input_opts[input_opts.index("-threads:1")+1],str(expected_dec))
                            self.assertLess(input_opts.index("-threads"),input_opts.index("-threads:1"))
                        self.assertNotIn("-threads:0",actual)
                        self.assertEqual(output_opts[output_opts.index("-threads:1")+1],str(expected_enc))
                        self.assertLess(output_opts.index("-threads"),output_opts.index("-threads:1"))
                    if case_idx!=len(thread_cases)-1:
                        Path(video_fixed).unlink()
                self.assertEqual(video_fixed,str(legacy.with_suffix(".mp4")))
                self.assertCountEqual([x["codec_name"] for x in (await mrt.probe(video_fixed))["streams"]],["h264","aac"])
                self.assertEqual(legacy.read_bytes(),legacy_original)

                # Actual DVD VOB: DVD navigation data must not prevent MP4
                # conversion, and MPEG-2 video becomes H.264 even though the
                # MP4 muxer accepts it. Retain audio and the source VOB.
                vob=Path(d,"dvd.vob")
                subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=160x120:d=2",
                                "-f","lavfi","-i","anullsrc=r=48000:cl=stereo","-t","2",
                                "-c:v","mpeg2video","-threads","1","-c:a","ac3","-f","dvd",str(vob)],check=True)
                vob_original=vob.read_bytes()
                self.assertIn("dvd_nav_packet",[x["codec_name"] for x in (await mrt.probe(vob))["streams"]])
                with patch.object(ffmpeg,"_run",wraps=ffmpeg._run) as runner:
                    self.assertFalse(await ffmpeg.convert_video(str(vob),"mp4",reencode=False))
                    self.assertEqual(runner.await_count,1)
                self.assertEqual(vob.read_bytes(),vob_original)
                self.assertFalse(vob.with_suffix(".mp4").exists())
                with patch.dict(env,cpu_capacity=lambda:8), patch.object(ffmpeg,"_run",wraps=ffmpeg._run) as runner:
                    vob_fixed=await ffmpeg.convert_video(str(vob),"mp4")
                    self.assertEqual(runner.await_count,2)
                    fallback=runner.call_args.args[0]
                    self.assertIn("-0:0",fallback)
                    self.assertIn("-c:0",fallback)
                    self.assertIn("libx264",fallback)
                    input_opts=fallback[:fallback.index("-i")]
                    output_opts=fallback[fallback.index("-i")+2:]
                    self.assertEqual(input_opts[input_opts.index("-threads:1")+1],"2")
                    self.assertEqual(output_opts[output_opts.index("-threads:0")+1],"4")
                    self.assertNotIn("-threads:0",input_opts)
                    self.assertNotIn("-threads:1",output_opts)
                self.assertEqual(vob_fixed,str(vob.with_suffix(".mp4")))
                self.assertCountEqual([x["codec_name"] for x in (await mrt.probe(vob_fixed))["streams"]],["h264","ac3"])
                self.assertEqual(vob.read_bytes(),vob_original)

                # Compatible MOV and incompatible FLV demonstrate that the
                # behavior depends on codecs, not the source extension.
                mov=Path(d,"clip-mov.mov")
                subprocess.run(["ffmpeg","-v","error","-i",str(source),"-map","0","-c","copy",str(mov)],check=True)
                with patch.object(ffmpeg,"_run",wraps=ffmpeg._run) as runner:
                    mov_fixed=await ffmpeg.convert_video(str(mov),"mp4")
                    self.assertEqual(runner.await_count,1)
                self.assertTrue(mov_fixed)
                flv=Path(d,"flash.flv")
                subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=160x120:d=2",
                                "-f","lavfi","-i","anullsrc=r=44100:cl=stereo","-t","2",
                                "-c:v","flv1","-threads","1","-c:a","mp3",str(flv)],check=True)
                with patch.object(ffmpeg,"_run",wraps=ffmpeg._run) as runner:
                    flv_fixed=await ffmpeg.convert_video(str(flv),"mp4")
                    self.assertEqual(runner.await_count,2)
                    self.assertIn("libx264",runner.call_args.args[0])
                self.assertTrue(flv_fixed)
                self.assertCountEqual([x["codec_name"] for x in (await mrt.probe(flv_fixed))["streams"]],["h264","mp3"])

                # Exercise the actual normal-task conversion selector with
                # real FFprobe data (even for files identified as generic binary
                # by libmagic). All non-MP4 video formats must be considered,
                # not only the old WMV extension; existing MP4s are skipped.
                async def call(func,*args,**kwargs):
                    return func(*args,**kwargs)
                media_tree=ast.parse(src.read_text())
                document_type=next(n for n in media_tree.body
                                   if isinstance(n,ast.AsyncFunctionDef) and n.name=="get_document_type")
                env.update(is_archive=lambda _:False,is_archive_split=lambda _:False,
                           re_search=__import__("re").search, sync_to_async=call,
                           get_mime_type=lambda _:"application/octet-stream")
                exec(compile(ast.Module(body=[document_type],type_ignores=[]),str(src),"exec"),env)
                common=ROOT/"bot/helper/common.py"
                convert_media=next(n for n in ast.walk(ast.parse(common.read_text()))
                                   if isinstance(n,ast.AsyncFunctionDef) and n.name=="convert_media")
                selected=AsyncMock(return_value=False)
                selector_env=dict(ospath=os.path,walk=os.walk,sync_to_async=call,
                                  get_document_type=env["get_document_type"],
                                  FFMpeg=lambda _:types.SimpleNamespace(convert_video=selected),
                                  task_dict={},task_dict_lock=asyncio.Lock(),cpu_eater_lock=asyncio.Lock(),
                                  FFmpegStatus=lambda *args:None,LOGGER=env["LOGGER"],
                                  get_path_size=AsyncMock(return_value=1),
                                  mp4_reencode_enabled=mrt.mp4_reencode_enabled,
                                  user_data={1:{"FFMPEG_MP4_REENCODE":False}})
                exec(compile(ast.Module(body=[convert_media],type_ignores=[]),str(common),"exec"),selector_env)
                normal=types.SimpleNamespace(convert_video="mp4",convert_audio=False,is_file=False,
                                             mid=1,proceed_count=0,size=1,user_id=1,user_dict={})
                await selector_env["convert_media"](normal,d,"test")
                self.assertCountEqual([Path(c.args[0]).suffix for c in selected.call_args_list],
                                      [".mkv",".mkv",".mkv",".mkv",".wmv",".vob",".mov",".flv"])
                self.assertTrue(all(c.args[1]=="mp4" and c.kwargs["reencode"] is False for c in selected.call_args_list))
                selected.reset_mock()
                normal.convert_video="mp4 + vob"
                selector_env["user_data"][1]["FFMPEG_MP4_REENCODE"]=True
                with patch.dict(config.Config.__dict__, FFMPEG_MP4_REENCODE=False):
                    await selector_env["convert_media"](normal,d,"test")
                selected.assert_awaited_once_with(str(vob),"mp4",reencode=True)

                # FFmpeg 7.1 WMV fixture with one damaged packet, audio first.
                import random
                from copy import deepcopy
                damaged=Path(d,"damaged.wmv")
                subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=320x240:d=6",
                                "-f","lavfi","-i","anullsrc=r=44100:cl=stereo","-t","6",
                                "-map","1:a","-map","0:v","-c:a","wmav2","-c:v","wmv2",
                                "-threads","1",str(damaged)],check=True)
                packet_positions=subprocess.check_output(["ffprobe","-v","error","-select_streams","v",
                    "-show_entries","packet=pos","-of","csv=p=0",str(damaged)],text=True).splitlines()
                with damaged.open("r+b") as f:
                    f.seek(int(packet_positions[1])+900)
                    f.write(random.Random(0).randbytes(600))
                before=damaged.read_bytes()
                with patch.dict(env,cpu_capacity=lambda:8), patch.object(ffmpeg,"_run",wraps=ffmpeg._run) as runner:
                    recovered=await ffmpeg.convert_video(str(damaged),"mp4")
                    self.assertTrue(recovered)
                    self.assertEqual(runner.await_count,3)
                    cmd=runner.call_args.args[0]
                    self.assertNotIn("-xerror",cmd)
                    self.assertIn("-max_error_rate",cmd)
                    input_opts=cmd[:cmd.index("-i")]
                    output_opts=cmd[cmd.index("-i")+2:]
                    self.assertEqual(input_opts[input_opts.index("-threads:1")+1],"2")
                    self.assertEqual(output_opts[output_opts.index("-threads:1")+1],"4")
                    self.assertEqual(cmd[cmd.index("-preset:1")+1],"superfast")
                    self.assertIn("aresample=async=1:min_hard_comp=0.01",cmd)
                self.assertEqual(damaged.read_bytes(),before)
                subprocess.run(["ffmpeg","-v","error","-xerror","-i",recovered,"-f","null","-"],check=True)
                old=await mrt.probe(damaged)
                new=await mrt.probe(recovered)
                check=ffmpeg._recovered_mp4_valid
                self.assertTrue(check(old,new,old["streams"],"corrupt decoded frame"))
                self.assertFalse(check(old,new,old["streams"],"corrupt decoded frame\n"*4))
                for index,key,value in [(0,"duration","3.0"),(1,"duration","2.5"),
                                         (0,"start_time","1.2"),(1,"nb_frames","0")]:
                    altered=deepcopy(new)
                    altered["streams"][index][key]=value
                    self.assertFalse(check(old,altered,old["streams"],""))
                Path(recovered).unlink()
                # Production WMV3 log order: codec, audio time, video decode.
                failures=[(1,b"Could not find tag for codec wmav2 in stream #0"),
                          (1,b"[aost#0:0/aac @ 0x1] Non-monotonic DTS; previous: 7173, current: 6130"),
                          (183,b"[vist#0:1/wmv3 @ 0x1] [dec:wmv3 @ 0x2] corrupt decoded frame")]
                async def staged_errors(cmd, **kwargs):
                    if failures:
                        return failures.pop(0)
                    return await real_convert(cmd,**kwargs)
                real_convert=ffmpeg._run
                with patch.object(ffmpeg,"_run",side_effect=staged_errors) as runner:
                    recovered=await ffmpeg.convert_video(str(damaged),"mp4")
                    self.assertTrue(recovered)
                    self.assertEqual(runner.await_count,4)
                    self.assertIn("aresample=async=1:min_hard_comp=0.01",runner.call_args.args[0])
                Path(recovered).unlink()
                for failure in [(69,b"Decode error rate exceeded"),(-9,b"Cancelled")]:
                    listener.is_cancelled=False
                    with patch.object(ffmpeg,"_run",side_effect=[
                            (1,b"Could not find tag for codec wmav2 in stream #0"),
                            (183,b"[vist#0:1/wmv3 @ 0x1] [dec:wmv3 @ 0x2] corrupt decoded frame"),
                            failure]) as runner:
                        self.assertFalse(await ffmpeg.convert_video(str(damaged),"mp4"))
                        self.assertEqual(runner.await_count,3)
                        self.assertEqual(damaged.read_bytes(),before)
                        self.assertFalse(damaged.with_suffix(".mp4").exists())
                listener.is_cancelled=False

                # Multiple encoded video streams remain single threaded each,
                # even when the dyno exposes eight logical CPUs.
                multiple_video=Path(d,"multiple-video.mkv")
                subprocess.run(["ffmpeg","-v","error","-i",str(legacy),
                                "-map","0:v","-map","0:v","-map","0:a","-c","copy",str(multiple_video)],check=True)
                with patch.dict(config.Config.__dict__, FFMPEG_VIDEO_ENCODER_THREADS=8, FFMPEG_VIDEO_DECODER_THREADS=8), patch.dict(env,cpu_capacity=lambda:8), patch.object(ffmpeg,"_run",wraps=ffmpeg._run) as runner:
                    multiple_fixed=await ffmpeg.convert_video(str(multiple_video),"mp4")
                    self.assertTrue(multiple_fixed)
                    cmd=runner.call_args.args[0]
                    input_opts=cmd[:cmd.index("-i")]
                    output_opts=cmd[cmd.index("-i")+2:]
                    self.assertFalse(any(v.startswith("-threads:") for v in input_opts))
                    for i in (0,1):
                        self.assertEqual(output_opts[output_opts.index(f"-threads:{i}")+1],"1")
                    self.assertNotIn("-threads:2",output_opts)

                # Real overlapping WMV audio timestamps: the old AAC/H.264
                # fallback aborts with the same FFmpeg 7.x non-monotonic DTS
                # error reported in production. The third attempt repairs only
                # that encoded audio stream, keeping strict error handling.
                jitter=Path(d,"jitter.wmv")
                subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=160x120:d=3",
                                "-f","lavfi","-i","anullsrc=r=44100:cl=stereo","-t","3",
                                "-map","1:a","-map","0:v","-af","asetpts=PTS*0.5",
                                "-c:a","wmav2","-c:v","wmv2","-threads","1",str(jitter)],check=True)
                jitter_original=jitter.read_bytes()
                real_run=ffmpeg._run
                outcomes=[]
                async def capture(cmd,**kwargs):
                    result=await real_run(cmd,**kwargs)
                    outcomes.append(result)
                    return result
                with patch.object(ffmpeg,"_run",side_effect=capture) as runner:
                    jitter_fixed=await ffmpeg.convert_video(str(jitter),"mp4")
                    self.assertTrue(jitter_fixed,outcomes)
                    self.assertEqual(runner.await_count,3)
                    self.assertIn(b"Non-monotonic DTS",outcomes[1][1] if isinstance(outcomes[1][1],bytes) else outcomes[1][1].encode())
                    retry=runner.call_args.args[0]
                    self.assertIn("-filter:0",retry)
                    self.assertIn("aresample=async=1:min_hard_comp=0.01",retry)
                    self.assertIn("-xerror",retry)
                    self.assertEqual([retry[i+1] for i,v in enumerate(retry) if v=="-threads"],["1","1"])
                self.assertCountEqual([x["codec_name"] for x in (await mrt.probe(jitter_fixed))["streams"]],["aac","h264"])
                self.assertEqual(jitter.read_bytes(),jitter_original)
                packet_dts=subprocess.check_output(["ffprobe","-v","error","-select_streams","a:0",
                    "-show_entries","packet=dts","-of","csv=p=0",jitter_fixed],text=True)
                timestamps=[int(t) for t in packet_dts.splitlines() if t.strip()]
                self.assertGreater(len(timestamps),50)
                self.assertTrue(all(a<b for a,b in zip(timestamps,timestamps[1:])))
                meta=await mrt.probe(jitter_fixed)
                track_durations=[float(x["duration"]) for x in meta["streams"]]
                self.assertLess(max(track_durations)-min(track_durations),0.25)
                self.assertGreater(min(track_durations),2.8)

                Path(audio_fixed).unlink()

                # Exact production-style message, with audio at output #1:
                # preserve H.264 copy and avoid retrying any other stream.
                codec_error=b"Could not find tag for codec wmav2 in stream #1, codec not currently supported in container"
                timestamp_error=b"[aost#0:1/aac @ 0x123] Non-monotonic DTS; previous: 15365, current: 14818; Error submitting a packet to the muxer: Invalid argument"
                async def force_timestamp(cmd,**kwargs):
                    if "aresample=async=1:min_hard_comp=0.01" in cmd:
                        return await real_run(cmd,**kwargs)
                    if "aac" in cmd:
                        return 1,timestamp_error
                    return 1,codec_error
                with patch.object(ffmpeg,"_run",side_effect=force_timestamp) as runner:
                    audio_repaired=await ffmpeg.convert_video(str(mixed),"mp4")
                    self.assertEqual(runner.await_count,3)
                    self.assertTrue(audio_repaired)
                    retry=runner.call_args.args[0]
                    self.assertIn("-filter:1",retry)
                    self.assertNotIn("-filter:0",retry)
                    self.assertNotIn("libx264",retry)
                Path(audio_repaired).unlink()

                # Failed repair is bounded; preserve source and remove staging.
                with patch.object(ffmpeg,"_run",side_effect=[(1,codec_error),(1,timestamp_error),(1,timestamp_error)]) as runner:
                    self.assertFalse(await ffmpeg.convert_video(str(mixed),"mp4"))
                    self.assertEqual(runner.await_count,3)
                self.assertEqual(mixed.read_bytes(),mixed_original)
                self.assertFalse(mixed.with_suffix(".mp4").exists())
                self.assertFalse(any(p.name.startswith(".remux-") for p in Path(d).iterdir()))
                # If the same failed process also reports an environmental I/O
                # error, don't try to encode again.
                with patch.object(ffmpeg,"_run",side_effect=[(1,codec_error),(1,timestamp_error+b"\nNo space left on device")]) as runner:
                    self.assertFalse(await ffmpeg.convert_video(str(mixed),"mp4"))
                    self.assertEqual(runner.await_count,2)

                # Never trigger fallback for disk errors or a cancelled command.
                for message,code in [(b"No space left on device",1),(b"Cancelled",-9)]:
                    listener.is_cancelled=False
                    with patch.object(ffmpeg,"_run",new=AsyncMock(return_value=(code,message))) as runner:
                        self.assertFalse(await ffmpeg.convert_video(str(mixed),"mp4"))
                        self.assertEqual(runner.await_count,1)
                    self.assertFalse(mixed.with_suffix(".mp4").exists())
                    self.assertEqual(mixed.read_bytes(),mixed_original)
                self.assertTrue(listener.is_cancelled)
                # Cancel during fallback, even when it has written a partial staged file.
                listener.is_cancelled=False
                def failed_then_cancel():
                    count=0
                    async def run(cmd, **kwargs):
                        nonlocal count
                        count+=1
                        if count==1:
                            return 1,b"Could not find tag for codec wmav2 in stream #1, codec not currently supported in container"
                        Path(cmd[-1]).write_bytes(b"partial")
                        listener.is_cancelled=True
                        return -9,b"Cancelled"
                    return run
                with patch.object(ffmpeg,"_run",new=AsyncMock(side_effect=failed_then_cancel())) as runner:
                    self.assertFalse(await ffmpeg.convert_video(str(mixed),"mp4"))
                    self.assertEqual(runner.await_count,2)
                self.assertFalse(mixed.with_suffix(".mp4").exists())
                self.assertEqual(mixed.read_bytes(),mixed_original)
                listener.is_cancelled=False
                # A supposedly successful but unreadable/truncated MP4 cannot replace the source.
                async def fake_success(cmd, **kwargs):
                    Path(cmd[-1]).write_bytes(b"not an mp4")
                    return 0,b""
                with patch.object(ffmpeg,"_run",new=AsyncMock(side_effect=fake_success)):
                    self.assertFalse(await ffmpeg.convert_video(str(mixed),"mp4"))
                self.assertFalse(mixed.with_suffix(".mp4").exists())
                self.assertEqual(mixed.read_bytes(),mixed_original)
                # Other containers keep the original stream-copy-only behavior.
                with patch.object(ffmpeg,"_run",wraps=ffmpeg._run) as runner:
                    non_mp4=await ffmpeg.convert_video(str(legacy),"mkv")
                    self.assertEqual(runner.await_count,1)
                    self.assertEqual(runner.call_args.args[0][runner.call_args.args[0].index("-c")+1],"copy")
                self.assertTrue(non_mp4)
                self.assertCountEqual([x["codec_name"] for x in (await mrt.probe(non_mp4))["streams"]],["wmv2","wmav2"])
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
