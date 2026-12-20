"""Bounded server-side HTTPS speed test with independent stage recovery."""
import asyncio
from socket import gaierror
from statistics import median
from time import monotonic

from aiohttp import ClientSession, ClientTimeout, ClientConnectorError, ClientSSLError

from .. import LOGGER
from ..helper.ext_utils.bot_utils import new_task
from ..helper.telegram_helper.message_utils import edit_message, send_message

_TARGET = "https://speed.cloudflare.com"
_BACKUP = "https://ams.speedtest.clouvider.net/backend"
_CHUNK = 65536
_MIB = 1024 * 1024
_lock = asyncio.Lock()
_next_run = 0.0


class ProbeError(Exception):
    pass


async def _payload(size):
    block = bytes(_CHUNK)
    for offset in range(0, size, _CHUNK):
        yield block[:min(size - offset, _CHUNK)]


async def _transfer(session, backup, stage, size):
    base = _BACKUP if backup else _TARGET
    upload = stage == "Upload"
    if upload:
        request = session.post(
            base + ("/empty.php" if backup else "/__up"),
            data=_payload(size), allow_redirects=False,
            headers={"Content-Length": str(size), "Content-Type": "application/octet-stream"},
        )
    elif backup:
        request = session.get(base + ("/garbage.php" if size else "/empty.php"),
                              params={"ckSize": size // _MIB} if size else {},
                              allow_redirects=False)
    else:
        request = session.get(base + "/__down", params={"bytes": size or 1},
                              allow_redirects=False)
    start = monotonic()
    async with request as response:
        if not 200 <= response.status < 300:
            raise ProbeError(f"HTTP {response.status}")
        if response.content_type == "text/html" and size and not upload:
            raise ProbeError("HTML instead of test data")
        received = 0
        async for chunk in response.content.iter_chunked(_CHUNK):
            received += len(chunk)
            if received > (_CHUNK if upload or not size else size):
                raise ProbeError("unexpected response size")
        if size and not upload and received != size:
            raise ProbeError("incomplete download")
        if (upload or not size) and received > 0 and response.content_type == "text/html":
            raise ProbeError("unexpected HTML response")
    return max(monotonic() - start, 0.000001)


def _rate(size, seconds):
    mb = size / seconds / 1_000_000
    return f"{8 * mb:.2f} Mbps ({mb:.2f} MB/s)"


def _reason(exc):
    if isinstance(exc, ProbeError):
        return str(exc)
    if isinstance(exc, TimeoutError):
        return "timed out"
    if isinstance(exc, ClientSSLError):
        return "TLS error"
    if isinstance(exc, ClientConnectorError):
        return "DNS error" if isinstance(exc.os_error, gaierror) else "connection failed"
    return type(exc).__name__


async def _probe(session, backup, stage, size):
    if size:
        return _rate(size, await _transfer(session, backup, stage, size))
    await _transfer(session, backup, stage, 0)
    samples = [await _transfer(session, backup, stage, 0) for _ in range(3)]
    return f"{1000 * median(samples):.1f} ms"


async def measure():
    stages = {"HTTPS latency": 0, "Download": 8 * _MIB, "Upload": 4 * _MIB}
    results = {}
    errors = []
    async with ClientSession(
        timeout=ClientTimeout(total=10, connect=4), auto_decompress=False,
        headers={"Accept-Encoding": "identity", "Cache-Control": "no-cache"},
    ) as session:
        for backup, name in enumerate(("Cloudflare", "LibreSpeed AMS")):
            for stage, size in stages.items():
                if stage in results:
                    continue
                try:
                    value = await asyncio.wait_for(
                        _probe(session, backup, stage, size), 8 if size else 5
                    )
                    results[stage] = f"{value} · {name}"
                except Exception as exc:
                    reason = _reason(exc)
                    LOGGER.warning("Speed test %s %s: %s", name, stage, reason)
                    errors.append(f"{name} · {stage} · {reason}")
                    if isinstance(exc, ClientConnectorError) or (
                        isinstance(exc, ProbeError) and reason == "HTTP 429"
                    ):
                        break
    lines = ["<b>Server Speed Test</b>"]
    for label, stage in zip("┟┠┖", ("Download", "Upload", "HTTPS latency")):
        lines.append(f"{label} <b>{stage}</b> → {results.get(stage, 'Unavailable')}")
    if len(results) < len(stages):
        lines.extend(["", *errors])
    return "\n".join(lines)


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
            result = await asyncio.wait_for(measure(), timeout=50)
        except Exception as exc:
            LOGGER.exception("Server speed test failed")
            result = f"Speed test failed · {_reason(exc)}"
        finally:
            _next_run = monotonic() + 60
        await edit_message(panel, result)
