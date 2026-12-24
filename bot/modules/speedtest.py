"""Bounded server-side HTTPS speed test with independent stage recovery."""
import asyncio
from math import ceil
from os import urandom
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
# Bounded sequential probes. No entire test payload is kept in memory.
_WARMUP_SIZE = _MIB
_MAX_SAMPLE_SIZE = 32 * _MIB
_SAMPLE_COUNT = 3
_STAGE_TIMEOUT = 15
_REQUEST_TIMEOUT = 6
_TARGET_SECONDS = 1.5
_MIN_SAMPLE_SECONDS = 0.5
_lock = asyncio.Lock()
_next_run = 0.0


class ProbeError(Exception):
    pass


async def _payload(size, counter):
    block = urandom(_CHUNK)
    for offset in range(0, size, _CHUNK):
        chunk = block[:min(size - offset, _CHUNK)]
        counter[0] += len(chunk)
        yield chunk


async def _transfer(session, backup, stage, size):
    base = _BACKUP if backup else _TARGET
    upload = stage == "Upload"
    sent = [0]
    if upload:
        request = session.post(
            base + ("/empty.php" if backup else "/__up"),
            data=_payload(size, sent), allow_redirects=False,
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
        if upload and sent[0] != size:
            raise ProbeError("incomplete upload")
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


def _sample_size(size, seconds):
    # Round to whole MiB for LibreSpeed's ckSize parameter.
    predicted = int(size / seconds * _TARGET_SECONDS / _MIB)
    return min(_MAX_SAMPLE_SIZE, max(_MIB, predicted * _MIB))


async def _throughput(session, backup, stage):
    deadline = monotonic() + _STAGE_TIMEOUT

    async def transfer(size):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError()
        return await asyncio.wait_for(
            _transfer(session, backup, stage, size),
            min(remaining, _REQUEST_TIMEOUT),
        )

    # Warm up the path, also get a sizing estimate. Only report it if
    # no longer sample succeeds (for example on a very slow connection).
    warmup = await transfer(_WARMUP_SIZE)
    size = _sample_size(_WARMUP_SIZE, warmup)
    samples = []
    sample_cap = _MAX_SAMPLE_SIZE
    for _ in range(_SAMPLE_COUNT):
        try:
            elapsed = await transfer(size)
        except Exception as exc:
            if isinstance(exc, ClientConnectorError) or (
                isinstance(exc, ProbeError) and str(exc) == "HTTP 429"
            ):
                raise
            LOGGER.warning("Speed test %s sample (%s MiB): %s",
                           stage, size // _MIB, _reason(exc))
            if monotonic() >= deadline:
                break
            # Some servers reject larger requests or the connection slows.
            # Try a smaller payload with the remaining time.
            sample_cap = max(_MIB, (size // _MIB // 4) * _MIB)
            size = sample_cap
            continue
        samples.append((size, elapsed))
        size = min(sample_cap, _sample_size(size, elapsed))
    count = len(samples)
    if not samples:
        samples = [(_WARMUP_SIZE, warmup)]

    rates = [n / elapsed for n, elapsed in samples]
    value = _rate(median(rates), 1)
    notes = []
    if not count:
        notes.append("warmup only")
    elif count < _SAMPLE_COUNT:
        notes.append(f"{count}/{_SAMPLE_COUNT} samples")
    if median([elapsed for _, elapsed in samples]) < _MIN_SAMPLE_SECONDS:
        notes.append("short samples")
    if len(rates) > 1 and max(rates) > min(rates) * 1.5:
        notes.append(f"variable: {min(rates)*8/1e6:.0f}–{max(rates)*8/1e6:.0f} Mbps")
    return value, ", ".join(notes)


async def _probe(session, backup, stage, size):
    if size:
        return await _throughput(session, backup, stage)
    await _transfer(session, backup, stage, 0)
    samples = [await _transfer(session, backup, stage, 0) for _ in range(3)]
    return f"{1000 * median(samples):.1f} ms", ""


async def measure():
    stages = {"HTTPS latency": 0, "Download": _WARMUP_SIZE, "Upload": _WARMUP_SIZE}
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
                    value, note = await asyncio.wait_for(
                        _probe(session, backup, stage, size),
                        _STAGE_TIMEOUT + 1 if size else 5,
                    )
                    results[stage] = f"{value} · {name}" + (f" ({note})" if note else "")
                except Exception as exc:
                    reason = _reason(exc)
                    LOGGER.warning("Speed test %s %s: %s", name, stage, reason)
                    errors.append(f"{name} · {stage} · {reason}")
                    if isinstance(exc, ClientConnectorError) or (
                        isinstance(exc, ProbeError) and reason == "HTTP 429"
                    ):
                        break
    lines = ["<b>[ MONARCH // CLOUD ]</b>\n<b>Server Speed Test</b>"]
    for label, stage in zip("├├└", ("Download", "Upload", "HTTPS latency")):
        lines.append(f"{label} <b>{stage}</b>  {results.get(stage, 'Unavailable')}")
    if len(results) < len(stages):
        lines.extend(["", *errors])
    return "\n".join(lines)


@new_task
async def speedtest(_, message):
    global _next_run
    if _lock.locked():
        return await send_message(message, "A speed test is already running.")
    remaining = ceil(_next_run - monotonic())
    if remaining > 0:
        return await send_message(message, f"Please wait {remaining}s before the next speed test.")
    async with _lock:
        panel = await send_message(message, "<b>[ MONARCH // CLOUD ]</b>\n<b>SPEED TEST</b>\n<i>Testing server download and upload speed (multiple samples)…</i>")
        if not panel or isinstance(panel, str):
            return
        try:
            result = await asyncio.wait_for(measure(), timeout=80)
        except Exception as exc:
            LOGGER.exception("Server speed test failed")
            result = f"Speed test failed · {_reason(exc)}"
        finally:
            _next_run = monotonic() + 60
        await edit_message(panel, result)
