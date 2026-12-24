"""One isolated FFmpeg conversion per eligible Auto Cycle file."""
import asyncio
from contextlib import asynccontextmanager, suppress
from pathlib import Path, PurePosixPath
from shutil import disk_usage
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from .planner import conversion_target


async def convert(source, target, reserve, *, reencode=None):
    from ... import cpu_eater_lock
    from ..ext_utils.media_utils import FFMpeg

    listener = SimpleNamespace(is_cancelled=False, subproc=None, subsize=source.stat().st_size)
    async with cpu_eater_lock:
        task = asyncio.create_task(FFMpeg(listener).convert_video(str(source), target, reencode=reencode))
        try:
            while not task.done():
                if disk_usage(source.parent).free < reserve:
                    raise RuntimeError("Disk reserve reached during video conversion.")
                await asyncio.wait({task}, timeout=1)
            return await task
        finally:
            listener.is_cancelled = True
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
            proc = listener.subproc
            if proc and proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.communicate()


@asynccontextmanager
async def prepare_video(entry, source, scratch, rule, names, reserve, status, *, reencode=None):
    target = conversion_target(entry["name"], rule)
    if not target:
        yield entry, source
        return
    from ..ext_utils.media_utils import get_document_type
    from ..ext_utils.status_utils import MirrorStatus
    if not (await get_document_type(str(source)))[0]:
        yield entry, source
        return
    status.phase = MirrorStatus.STATUS_CONVERT
    scratch.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=scratch) as work:
        # Keep the original in place for torrent checking and interrupted retries.
        link = Path(work, source.name)
        link.hardlink_to(source)
        converted = await convert(link, target, reserve, reencode=reencode)
        if not converted:
            # Match ordinary -cv: preserve the original if conversion is unavailable or fails.
            yield entry, source
            return
        output = Path(converted)
        if output != link.with_suffix("." + target) or not output.is_file() or not output.stat().st_size:
            raise RuntimeError("Invalid FFmpeg output. Source retained.")
        path = PurePosixPath(entry["name"]).with_suffix("." + target)
        if str(path).casefold() in names:
            path = path.with_name(f"{path.stem} [{entry['index']}].{target}")
            while str(path).casefold() in names:
                path = path.with_name(f"{path.stem}_.{target}")
            output = output.rename(output.with_name(path.name))
        yield dict(entry, name=str(path), size=output.stat().st_size), output
