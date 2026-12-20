"""Bounded HTTPS throughput test from the bot's own network."""
import asyncio
from statistics import median
from time import monotonic

from aiohttp import ClientSession, ClientTimeout

from .. import LOGGER
from ..helper.ext_utils.bot_utils import new_task
from ..helper.telegram_helper.message_utils import edit_message, send_message

_TARGET = "https://speed.cloudflare.com"
_CHUNK = 64 * 1024
_DOWN = 16 * 1024 * 1024
_UP = 8 * 1024 * 1024
_lock = asyncio.Lock()
_next_run = 0.0


async def _payload(size):
    block = bytes(_CHUNK)
    for offset in range(0, size, _CHUNK):
        yield block[:min(size - offset, _CHUNK)]


async def _transfer(session, upload, size):
    start = monotonic()
    if upload:
        request = session.post(
            _TARGET + "/__up", data=_payload(size), allow_redirects=False,
            headers={"Content-Length": str(size), "Content-Type": "application/octet-stream"},
        )
    else:
        request = session.get(
            _TARGET + "/__down", params={"bytes": size}, allow_redirects=False,
        )
    async with request as response:
        if not 200 <= response.status < 300:
            raise RuntimeError(f"HTTP {response.status}")
        received = 0
        async for chunk in response.content.iter_chunked(_CHUNK):
            received += len(chunk)
            if received > (_CHUNK if upload else size):
                raise RuntimeError("Unexpected response length")
        if not upload and received != size:
            raise RuntimeError("Incomplete download")
    return max(monotonic() - start, 0.000001)


def _rate(size, seconds):
    mb = size / seconds / 1_000_000
    return f"{8 * mb:.2f} Mbps ({mb:.2f} MB/s)"


async def measure():
    async with ClientSession(
        timeout=ClientTimeout(total=20, connect=6), auto_decompress=False,
        headers={"Accept-Encoding": "identity", "Cache-Control": "no-cache"},
    ) as session:
        await _transfer(session, False, 1)  # warm DNS, TCP and TLS
        samples = [await _transfer(session, False, 1) for _ in range(3)]
        down = await _transfer(session, False, _DOWN)
        up = await _transfer(session, True, _UP)
    return (
        "<b>Server Speed Test · Cloudflare</b>\n"
        f"┟ <b>Download</b> → {_rate(_DOWN, down)}\n"
        f"┠ <b>Upload</b> → {_rate(_UP, up)}\n"
        f"┖ <b>HTTPS latency</b> → {1000 * median(samples):.1f} ms"
    )


@new_task
async def speedtest(_, message):
    global _next_run
    if _lock.locked():
        return await send_message(message, "A speed test is already running.")
    if monotonic() < _next_run:
        return await send_message(message, "Please wait a minute between speed tests.")
    async with _lock:
        panel = await send_message(message, "<i>Testing server download and upload speed…</i>")
        if not panel or isinstance(panel, str):
            return
        try:
            result = await asyncio.wait_for(measure(), timeout=45)
        except Exception as exc:
            LOGGER.warning("Server speed test failed: %s", type(exc).__name__)
            result = "Speed test failed or timed out. Check connectivity to speed.cloudflare.com and retry."
        finally:
            _next_run = monotonic() + 60
        await edit_message(panel, result)
