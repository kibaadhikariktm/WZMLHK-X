import re
from contextlib import suppress
from PIL import Image
from hashlib import md5
from aiofiles import open as aiopen
from aiofiles.os import remove, path as aiopath, makedirs
from asyncio import CancelledError
from os import path as ospath
from re import search as re_search, escape
from time import time
from aioshutil import rmtree
from langcodes import Language

from ... import LOGGER, DOWNLOAD_DIR, threads, cores
from ...core.config_manager import BinConfig
from .bot_utils import sync_to_async
from .media_runtime import run_media, probe, setting
from .files_utils import get_mime_type, is_archive, is_archive_split
from .status_utils import time_to_seconds


def get_md5_hash(up_path):
    md5_hash = md5()
    with open(up_path, "rb") as f:
        for byte_block in iter(lambda: f.read(4096), b""):
            md5_hash.update(byte_block)
        return md5_hash.hexdigest()


def _convert_thumb(src, dst):
    with Image.open(src) as im:
        if im.width * im.height > setting("THUMBNAIL_MAX_PIXELS", 16000000, high=100000000):
            raise ValueError("Thumbnail image is too large")
        im.convert("RGB").save(dst, "JPEG", quality=95)


async def create_thumb(msg, _id=""):
    if not _id:
        _id = time()
        path = f"{DOWNLOAD_DIR}thumbnails"
    else:
        path = "thumbnails"
    await makedirs(path, exist_ok=True)
    photo_dir = await msg.download()
    output = ospath.join(path, f"{_id}.jpg")
    try:
        await sync_to_async(_convert_thumb, photo_dir, output)
        return output
    finally:
        with suppress(Exception):
            await remove(photo_dir)


async def download_image_thumb(url):
    """Stream remote thumbnails with a bounded byte and pixel budget."""
    from httpx import AsyncClient
    from uuid import uuid4

    non_image = ("text/", "application/json", "application/xml",
                 "application/javascript", "video/", "audio/")
    limit = setting("THUMBNAIL_MAX_MB", 16, high=128) * 1024**2
    path = f"{DOWNLOAD_DIR}thumbnails"
    await makedirs(path, exist_ok=True)
    tmp_path = ospath.join(path, f"{uuid4().hex}_tmp")
    output = tmp_path + ".jpg"
    success = False
    try:
        async with AsyncClient(verify=False, follow_redirects=True, timeout=30) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code != 200 or resp.headers.get("content-type", "").lower().startswith(non_image):
                    return ""
                length = resp.headers.get("content-length", "")
                if length.isdigit() and int(length) > limit:
                    return ""
                total = 0
                async with aiopen(tmp_path, "wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        total += len(chunk)
                        if total > limit:
                            return ""
                        await f.write(chunk)
        await sync_to_async(_convert_thumb, tmp_path, output)
        success = True
        return output
    except Exception as e:
        LOGGER.error(f"Error downloading thumb from URL: {e}")
        return ""
    finally:
        with suppress(Exception):
            await remove(tmp_path)
        if not success:
            with suppress(Exception):
                await remove(output)


VIDEO_SPLIT_REGEX = r"\.(mkv|mp4|avi|webm|flv|mov|m4v|3gp|ts|m2ts|wmv|asf|divx|ogv|vob|mpg|mpeg)\.0*\d+$"
FIRST_VIDEO_SPLIT_REGEX = (
    r"\.(mkv|mp4|avi|webm|flv|mov|m4v|3gp|ts|m2ts|wmv|asf|divx|ogv|vob|mpg|mpeg)\.0*1$"
)


def is_video_split(file_path):
    return bool(re_search(VIDEO_SPLIT_REGEX, file_path.lower()))


def is_first_video_split(file_path):
    return bool(re_search(FIRST_VIDEO_SPLIT_REGEX, file_path.lower()))


def _duration(value):
    try:
        return max(0, round(float(value)))
    except (TypeError, ValueError, OverflowError):
        return 0


async def get_media_info(path, extra_info=False):
    ffresult = await probe(path)
    if ffresult:
        fields = ffresult.get("format")
        if fields is None:
            LOGGER.error(f"get_media_info: no format metadata for {path}")
            return (0, "", "", "") if extra_info else (0, None, None)
        duration = (
            0 if is_video_split(path) else _duration(fields.get("duration", 0))
        )
        if extra_info:
            lang, qual, stitles = "", "", ""
            if streams := ffresult.get("streams"):
                v_stream = next(
                    (s for s in streams if s.get("codec_type") == "video"), None
                )
                if v_stream and (h := v_stream.get("height")):
                    qual = int(h)
                    qual = f"{480 if qual <= 480 else 540 if qual <= 540 else 576 if qual <= 576 else 720 if qual <= 720 else 1080 if qual <= 1080 else 2160 if qual <= 2160 else 4320 if qual <= 4320 else 8640}p"
                for stream in streams:
                    if stream.get("codec_type") == "audio" and (
                        lc := stream.get("tags", {}).get("language")
                    ):
                        with suppress(Exception):
                            lc = Language.get(lc).display_name()
                        if lc not in lang:
                            lang += f"{lc}, "
                    if stream.get("codec_type") == "subtitle" and (
                        st := stream.get("tags", {}).get("language")
                    ):
                        with suppress(Exception):
                            st = Language.get(st).display_name()
                        if st not in stitles:
                            stitles += f"{st}, "
            return duration, qual, lang[:-2], stitles[:-2]
        tags = fields.get("tags", {})
        artist = tags.get("artist") or tags.get("ARTIST") or tags.get("Artist")
        title = tags.get("title") or tags.get("TITLE") or tags.get("Title")
        return duration, artist, title
    return (0, "", "", "") if extra_info else (0, None, None)


async def get_document_type(path):
    if (is_archive(path) or is_archive_split(path) or is_video_split(path)
            or re_search(r".+(\.|_)(rar|7z|zip|bin)(\.0*\d+)?$", path)):
        return False, False, False
    mime_type = await sync_to_async(get_mime_type, path)
    if mime_type.startswith("image"):
        return False, False, True
    data = await probe(path)
    if not data or not isinstance(data.get("streams"), list):
        return mime_type.startswith("video"), mime_type.startswith("audio"), False
    is_video = is_audio = False
    for stream in data["streams"]:
        if stream.get("codec_type") == "video":
            if not stream.get("disposition", {}).get("attached_pic"):
                if stream.get("codec_name", "").lower() not in {"mjpeg", "png", "bmp"} or mime_type.startswith("video"):
                    is_video = True
        elif stream.get("codec_type") == "audio":
            is_audio = True
    return is_video, is_audio, False


async def get_streams(file):
    data = await probe(file)
    return data.get("streams") if data else None


async def take_ss(video_file, ss_nb, *, thumbnail=False) -> bool:
    if not 1 <= ss_nb <= setting("MAX_SCREENSHOTS", 64, high=256):
        LOGGER.error("Invalid screenshot count")
        return False
    duration = (await get_media_info(video_file))[0]
    if duration != 0:
        dirpath, name = video_file.rsplit("/", 1)
        name, _ = ospath.splitext(name)
        dirpath = f"{dirpath}/{name}_mltbss"
        await makedirs(dirpath, exist_ok=True)
        interval = duration / (ss_nb + 1)
        cap_time = interval
        for i in range(ss_nb):
            output = f"{dirpath}/SS.{name}_{i:02}.png"
            cmd = [
                "taskset",
                "-c",
                f"{cores}",
                BinConfig.FFMPEG_NAME,
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{cap_time}",
                "-i",
                video_file,
                "-q:v",
                "1",
                "-frames:v",
                "1",
                "-threads",
                f"{threads}",
                output,
            ]
            cap_time += interval
            if thumbnail:
                cmd[-1:-1] = ["-vf", "scale=640:-2"]
            try:
                _, err, code = await run_media(cmd, timeout=60)
                if code != 0 or not await aiopath.exists(output):
                    raise RuntimeError(err or "Screenshot was not created")
            except CancelledError:
                await rmtree(dirpath, ignore_errors=True)
                raise
            except Exception as exc:
                LOGGER.error(f"Error while creating screenshot: {video_file}: {exc}")
                await rmtree(dirpath, ignore_errors=True)
                return False
        return dirpath
    else:
        LOGGER.error("take_ss: Can't get the duration of video")
        return False


async def get_audio_thumbnail(audio_file):
    output_dir = f"{DOWNLOAD_DIR}thumbnails"
    await makedirs(output_dir, exist_ok=True)
    output = ospath.join(output_dir, f"{time()}.jpg")
    cmd = [
        "taskset",
        "-c",
        f"{cores}",
        BinConfig.FFMPEG_NAME,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        audio_file,
        "-an",
        "-vcodec",
        "copy",
        "-threads",
        f"{threads}",
        output,
    ]
    try:
        _, err, code = await run_media(cmd, timeout=60)
        if code != 0 or not await aiopath.exists(output):
            LOGGER.error(
                f"Error while extracting thumbnail from audio. Name: {audio_file} stderr: {err}"
            )
            return None
    except Exception:
        LOGGER.error(
            f"Error while extracting thumbnail from audio. Name: {audio_file}. Error: Timeout some issues with ffmpeg with specific arch!"
        )
        return None
    return output


async def get_video_thumbnail(video_file, duration):
    output_dir = f"{DOWNLOAD_DIR}thumbnails"
    await makedirs(output_dir, exist_ok=True)
    output = ospath.join(output_dir, f"{time()}.jpg")
    if is_video_split(video_file):
        cmd = [
            "taskset",
            "-c",
            f"{cores}",
            BinConfig.FFMPEG_NAME,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            video_file,
            "-vf",
            "scale=640:-2",
            "-frames:v",
            "1",
            "-q:v",
            "3",
            "-threads",
            "1",
            output,
        ]
        try:
            _, err, code = await run_media(cmd, timeout=60)
            if code == 0 and await aiopath.exists(output):
                return output
        except Exception:
            pass
        return None
    if duration is None:
        duration = (await get_media_info(video_file))[0]
    if duration == 0:
        duration = 3
    duration = duration // 2
    cmd = [
        "taskset",
        "-c",
        f"{cores}",
        BinConfig.FFMPEG_NAME,
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{duration}",
        "-i",
        video_file,
        "-vf",
        "scale=640:-2",
        "-q:v",
        "3",
        "-frames:v",
        "1",
        "-threads",
        "1",
        output,
    ]
    try:
        _, err, code = await run_media(cmd, timeout=60)
        if code != 0 or not await aiopath.exists(output):
            cmd_fallback = [
                "taskset",
                "-c",
                f"{cores}",
                BinConfig.FFMPEG_NAME,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                video_file,
                "-vf",
                "scale=640:-2,format=yuv420p",
                "-q:v",
                "3",
                "-frames:v",
                "1",
                "-threads",
                "1",
                output,
            ]
            _, err, code = await run_media(cmd_fallback, timeout=60)
            if code != 0 or not await aiopath.exists(output):
                LOGGER.error(
                    f"Error while extracting thumbnail from video. Name: {video_file} stderr: {err}"
                )
                return None
    except Exception:
        LOGGER.error(
            f"Error while extracting thumbnail from video. Name: {video_file}. Error: Timeout some issues with ffmpeg with specific arch!"
        )
        return None
    return output


async def get_multiple_frames_thumbnail(video_file, layout, keep_screenshots):
    layout = re.sub(r"(\d+)\D+(\d+)", r"\1x\2", layout)
    ss_nb = layout.split("x")
    if len(ss_nb) != 2 or not ss_nb[0].isdigit() or not ss_nb[1].isdigit():
        LOGGER.error(f"Invalid layout value: {layout}")
        return None
    ss_nb = int(ss_nb[0]) * int(ss_nb[1])
    if ss_nb == 0:
        LOGGER.error(f"Invalid layout value: {layout}")
        return None
    dirpath = await take_ss(video_file, ss_nb, thumbnail=not keep_screenshots)
    if not dirpath:
        return None
    output_dir = f"{DOWNLOAD_DIR}thumbnails"
    await makedirs(output_dir, exist_ok=True)
    output = ospath.join(output_dir, f"{time()}.jpg")
    cmd = [
        "taskset",
        "-c",
        f"{cores}",
        BinConfig.FFMPEG_NAME,
        "-hide_banner",
        "-loglevel",
        "error",
        "-pattern_type",
        "glob",
        "-i",
        f"{escape(dirpath)}/*.png",
        "-vf",
        f"scale=640:-2,tile={layout},thumbnail,scale=1280:-2",
        "-q:v",
        "1",
        "-frames:v",
        "1",
        "-f",
        "mjpeg",
        "-threads",
        f"{threads}",
        output,
    ]
    try:
        _, err, code = await run_media(cmd, timeout=60)
        if code != 0 or not await aiopath.exists(output):
            LOGGER.error(
                f"Error while combining thumbnails for video. Name: {video_file} stderr: {err}"
            )
            return None
    except Exception:
        LOGGER.error(
            f"Error while combining thumbnails from video. Name: {video_file}. Error: Timeout some issues with ffmpeg with specific arch!"
        )
        return None
    finally:
        if not keep_screenshots:
            await rmtree(dirpath, ignore_errors=True)
    return output


class FFMpeg:
    def __init__(self, listener):
        self._listener = listener
        self._processed_bytes = 0
        self._last_processed_bytes = 0
        self._processed_time = 0
        self._last_processed_time = 0
        self._speed_raw = 0
        self._progress_raw = 0
        self._total_time = 0
        self._eta_raw = 0
        self._time_rate = 0.1
        self._start_time = 0

    @property
    def processed_bytes(self):
        return self._processed_bytes

    @property
    def speed_raw(self):
        return self._speed_raw

    @property
    def progress_raw(self):
        return self._progress_raw

    @property
    def eta_raw(self):
        return self._eta_raw

    def clear(self):
        self._start_time = time()
        self._processed_bytes = 0
        self._processed_time = 0
        self._speed_raw = 0
        self._progress_raw = 0
        self._eta_raw = 0
        self._time_rate = 0.1
        self._last_processed_time = 0
        self._last_processed_bytes = 0

    def _progress_line(self, line):
        if "=" not in line:
            return
        key, value = line.strip().split("=", 1)
        if value == "N/A":
            return
        elapsed = max(0.001, time() - self._start_time)
        if key == "total_size":
            self._processed_bytes = int(value) + self._last_processed_bytes
            self._speed_raw = self._processed_bytes / elapsed
        elif key == "speed":
            self._time_rate = max(0.1, float(value.rstrip("x")))
        elif key == "out_time":
            self._processed_time = time_to_seconds(value) + self._last_processed_time
            self._progress_raw = min(100, max(0, self._processed_time * 100 / self._total_time)) if self._total_time else 0
            if getattr(self._listener, "subsize", 0) and self._progress_raw > 0:
                self._processed_bytes = int(self._listener.subsize * self._progress_raw / 100)
            self._speed_raw = self._processed_bytes / elapsed
            self._eta_raw = max(0, self._total_time - self._processed_time) / self._time_rate

    async def _run(self, command, *, custom=False):
        try:
            _, stderr, code = await run_media(command, listener=self._listener,
                                              progress=self._progress_line, custom=custom)
            return code, stderr.encode()
        except (OSError, ValueError) as exc:
            return 1, str(exc).encode()

    async def ffmpeg_cmds(self, ffmpeg, f_path):
        self.clear()
        self._total_time = (await get_media_info(f_path))[0]
        base_name, ext = ospath.splitext(f_path)
        dir, base_name = base_name.rsplit("/", 1)
        indices = [
            index
            for index, item in enumerate(ffmpeg)
            if item.startswith("mltb") or item == "mltb"
        ]
        outputs = []
        for index in indices:
            output_file = ffmpeg[index]
            if output_file != "mltb" and output_file.startswith("mltb"):
                bo, oext = ospath.splitext(output_file)
                if oext:
                    if ext == oext:
                        prefix = f"ffmpeg{index}." if bo == "mltb" else ""
                    else:
                        prefix = ""
                    ext = ""
                else:
                    prefix = ""
            else:
                prefix = f"ffmpeg{index}."
            output = f"{dir}/{prefix}{output_file.replace('mltb', base_name)}{ext}"
            outputs.append(output)
            ffmpeg[index] = output
        if self._listener.is_cancelled:
            return False
        # Each placeholder is a known output position. Do not override user
        # thread arguments in custom commands that already specify them.
        if not any(arg == "-threads" or arg.startswith("-threads:") for arg in ffmpeg):
            chosen = str(setting("FFMPEG_THREADS", 1))
            for index in reversed(indices):
                ffmpeg[index:index] = ["-threads", chosen]
        code, stderr = await self._run(ffmpeg, custom=True)
        if self._listener.is_cancelled:
            return False
        if code == 0:
            return outputs
        elif code == -9:
            self._listener.is_cancelled = True
            return False
        else:
            try:
                stderr = stderr.decode().strip()
            except Exception:
                stderr = "Unable to decode the error!"
            LOGGER.error(
                f"{stderr}. Something went wrong while running ffmpeg cmd, mostly file requires different/specific arguments. Path: {f_path}"
            )
            for op in outputs:
                if await aiopath.exists(op):
                    await remove(op)
            return False

    async def convert_video(self, video_file, ext, retry=False):
        self.clear()
        self._total_time = (await get_media_info(video_file))[0]
        base_name = ospath.splitext(video_file)[0]
        output = f"{base_name}.{ext}"
        if retry:
            cmd = [
                "taskset",
                "-c",
                f"{cores}",
                BinConfig.FFMPEG_NAME,
                "-hide_banner",
                "-loglevel",
                "error",
                "-progress",
                "pipe:1",
                "-i",
                video_file,
                "-map",
                "0",
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                "-threads",
                f"{threads}",
                output,
            ]
            if ext == "mp4":
                cmd[17:17] = ["-c:s", "mov_text"]
            elif ext == "mkv":
                cmd[17:17] = ["-c:s", "ass"]
            else:
                cmd[17:17] = ["-c:s", "copy"]
        else:
            cmd = [
                "taskset",
                "-c",
                f"{cores}",
                BinConfig.FFMPEG_NAME,
                "-hide_banner",
                "-loglevel",
                "error",
                "-progress",
                "pipe:1",
                "-i",
                video_file,
                "-map",
                "0",
                "-c",
                "copy",
                "-threads",
                f"{threads}",
                output,
            ]
        if self._listener.is_cancelled:
            return False
        code, stderr = await self._run(cmd)
        if self._listener.is_cancelled:
            return False
        if code == 0:
            return output
        elif code == -9:
            self._listener.is_cancelled = True
            return False
        else:
            if await aiopath.exists(output):
                await remove(output)
            if not retry:
                return await self.convert_video(video_file, ext, True)
            try:
                stderr = stderr.decode().strip()
            except Exception:
                stderr = "Unable to decode the error!"
            LOGGER.error(
                f"{stderr}. Something went wrong while converting video, mostly file need specific codec. Path: {video_file}"
            )
        return False

    async def convert_audio(self, audio_file, ext):
        self.clear()
        self._total_time = (await get_media_info(audio_file))[0]
        base_name = ospath.splitext(audio_file)[0]
        output = f"{base_name}.{ext}"
        cmd = [
            "taskset",
            "-c",
            f"{cores}",
            BinConfig.FFMPEG_NAME,
            "-hide_banner",
            "-loglevel",
            "error",
            "-progress",
            "pipe:1",
            "-i",
            audio_file,
            "-threads",
            f"{threads}",
            output,
        ]
        if self._listener.is_cancelled:
            return False
        code, stderr = await self._run(cmd)
        if self._listener.is_cancelled:
            return False
        if code == 0:
            return output
        elif code == -9:
            self._listener.is_cancelled = True
            return False
        else:
            try:
                stderr = stderr.decode().strip()
            except Exception:
                stderr = "Unable to decode the error!"
            LOGGER.error(
                f"{stderr}. Something went wrong while converting audio, mostly file need specific codec. Path: {audio_file}"
            )
            if await aiopath.exists(output):
                await remove(output)
        return False

    async def sample_video(self, video_file, sample_duration, part_duration):
        self.clear()
        self._total_time = sample_duration
        dir, name = video_file.rsplit("/", 1)
        output_file = f"{dir}/SAMPLE.{name}"
        duration = (await get_media_info(video_file))[0]
        if duration <= 0 or sample_duration <= 0 or part_duration <= 0:
            return False
        sample_duration = min(sample_duration, duration)
        self._total_time = sample_duration
        count = max(1, min(64, (sample_duration + part_duration - 1) // part_duration))
        segment_len = sample_duration / count
        segments = [(i * (duration - segment_len) / max(1, count - 1),
                     i * (duration - segment_len) / max(1, count - 1) + segment_len)
                    for i in range(count)]
        has_audio = any(row.get("codec_type") == "audio" for row in (await get_streams(video_file) or []))
        # Decode one segment at a time. A trim/concat filter graph with many
        # distant cuts can buffer decoded frames for every branch in RAM.
        from tempfile import TemporaryDirectory
        from pathlib import Path
        success = False
        try:
            with TemporaryDirectory(prefix=".sample-", dir=dir) as temp:
                manifest = Path(temp, "concat.txt")
                names = []
                for i, (begin, end) in enumerate(segments):
                    if self._listener.is_cancelled:
                        return False
                    name = f"segment-{i:03}.mkv"
                    output = str(Path(temp, name))
                    cmd = [BinConfig.FFMPEG_NAME, "-hide_banner", "-loglevel", "error",
                           "-progress", "pipe:1", "-ss", str(begin), "-i", video_file,
                           "-t", str(end - begin), "-map", "0:v:0",
                           *(["-map", "0:a:0", "-c:a", "aac"] if has_audio else ["-an"]),
                           "-c:v", "libx264", output]
                    code, stderr = await self._run(cmd)
                    if code != 0 or self._listener.is_cancelled:
                        LOGGER.warning(f"Sample segment failed: {stderr.decode(errors='replace')}")
                        return False
                    names.append(f"file '{name}'")
                    self._last_processed_time += end - begin
                manifest.write_text("\n".join(names) + "\n")
                # Segment files share codecs; concatenation is a low-RAM remux.
                code, stderr = await self._run([BinConfig.FFMPEG_NAME, "-hide_banner",
                    "-loglevel", "error", "-f", "concat", "-safe", "1", "-i",
                    str(manifest), "-c", "copy", output_file])
                success = code == 0 and not self._listener.is_cancelled
                if not success:
                    LOGGER.warning(f"Sample concatenation failed: {stderr.decode(errors='replace')}")
                return output_file if success else False
        finally:
            if not success:
                with suppress(OSError):
                    await remove(output_file)

    async def split(self, f_path, file_, parts, split_size):
        self.clear()
        multi_streams = True
        self._total_time = duration = (await get_media_info(f_path))[0]
        base_name, extension = ospath.splitext(file_)
        split_size -= min(16 * 1024 * 1024, max(1, split_size // 10))
        if split_size <= 0:
            return False
        start_time = 0
        i = 1
        created = []
        async def failed():
            for path in created:
                with suppress(OSError):
                    await remove(path)
            return False
        while i <= parts or start_time < duration - 4:
            out_path = ospath.join(ospath.dirname(f_path), f"{base_name}.part{i:03}{extension}")
            cmd = [
                "taskset",
                "-c",
                f"{cores}",
                BinConfig.FFMPEG_NAME,
                "-hide_banner",
                "-loglevel",
                "error",
                "-progress",
                "pipe:1",
                "-ss",
                str(start_time),
                "-i",
                f_path,
                "-fs",
                str(split_size),
                "-map",
                "0",
                "-map_chapters",
                "-1",
                "-strict",
                "-2",
                "-c",
                "copy",
                "-threads",
                f"{threads}",
                out_path,
            ]
            if not multi_streams:
                map_pos = cmd.index("-map")
                del cmd[map_pos:map_pos+2]
            if self._listener.is_cancelled:
                return await failed()
            code, stderr = await self._run(cmd)
            if self._listener.is_cancelled:
                return await failed()
            if code == -9:
                self._listener.is_cancelled = True
                return await failed()
            elif code != 0:
                try:
                    stderr = stderr.decode().strip()
                except Exception:
                    stderr = "Unable to decode the error!"
                with suppress(Exception):
                    await remove(out_path)
                if multi_streams:
                    LOGGER.warning(
                        f"{stderr}. Retrying without map, -map 0 not working in all situations. Path: {f_path}"
                    )
                    multi_streams = False
                    continue
                else:
                    LOGGER.warning(
                        f"{stderr}. Unable to split this video, if it's size less than {self._listener.max_split_size} will be uploaded as it is. Path: {f_path}"
                    )
                return await failed()
            created.append(out_path)
            out_size = await aiopath.getsize(out_path)
            if out_size > self._listener.max_split_size:
                split_size -= (out_size - self._listener.max_split_size) + 5000000
                if split_size <= 0:
                    await remove(out_path)
                    return await failed()
                LOGGER.warning(
                    f"Part size is {out_size}. Trying again with lower split size!. Path: {f_path}"
                )
                await remove(out_path)
                created.remove(out_path)
                continue
            lpd = (await get_media_info(out_path))[0]
            if lpd == 0:
                LOGGER.error(
                    f"Something went wrong while splitting, mostly file is corrupted. Path: {f_path}"
                )
                return await failed()
            elif duration == lpd:
                LOGGER.warning(
                    f"This file has been splitted with default stream and audio, so you will only see one part with less size from orginal one because it doesn't have all streams and audios. This happens mostly with MKV videos. Path: {f_path}"
                )
                break
            elif lpd <= 3:
                await remove(out_path)
                created.remove(out_path)
                if not created or start_time < duration - 4:
                    return await failed()
                break
            self._last_processed_time += lpd
            self._last_processed_bytes += out_size
            start_time += lpd - 3
            i += 1
        return bool(created)
