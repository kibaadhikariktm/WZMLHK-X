"""Own the web child process and optional keepalive, without a second Python master."""
import asyncio
import os
import sys
from contextlib import suppress

from .. import LOGGER
from .config_manager import Config

_lock = asyncio.Lock()
_process = None
_monitor = None
_keepalive = None


async def _serve(port):
    global _process
    env = dict(os.environ, WZ_DISABLE_TORRENTS="1" if Config.DISABLE_TORRENTS else "0")
    if Config.WEB_SINGLE_PROCESS:
        command = [sys.executable, "-m", "uvicorn", "web.wserver:app",
                   "--host", "0.0.0.0", "--port", str(port), "--workers", "1"]
    else:
        command = [sys.executable, "-m", "gunicorn", "-k", "uvicorn.workers.UvicornWorker",
                   "-w", "1", "web.wserver:app", "--bind", f"0.0.0.0:{port}"]
    while True:
        try:
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(*command, env=env))
            try:
                _process = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                _process = await spawn
                raise
            code = await _process.wait()
            LOGGER.warning(f"Web server exited ({code}); restarting in 5 seconds")
        except OSError as exc:
            LOGGER.error(f"Cannot start web server: {exc}")
        await asyncio.sleep(5)


async def _ping():
    from httpx import AsyncClient
    async with AsyncClient(timeout=10, follow_redirects=True) as client:
        while True:
            url = Config.BASE_URL or os.getenv("BASE_URL")
            delay = 600
            if Config.KEEPALIVE_ENABLED and url and os.getenv("PORT"):
                try:
                    await client.get(url.rstrip("/"))
                except Exception as exc:
                    LOGGER.warning(f"Keepalive: {exc}")
                    delay = 30
            await asyncio.sleep(delay)


async def _stop_unlocked():
    global _monitor, _keepalive, _process
    for task in (_monitor, _keepalive):
        if task is not None:
            task.cancel()
    await asyncio.gather(*(t for t in (_monitor, _keepalive) if t), return_exceptions=True)
    _monitor = _keepalive = None
    if _process is not None and _process.returncode is None:
        with suppress(ProcessLookupError):
            _process.terminate()
        try:
            await asyncio.wait_for(_process.wait(), 8)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                _process.kill()
            await _process.wait()
    _process = None


async def stop_web():
    async with _lock:
        await _stop_unlocked()


async def start_web():
    global _monitor, _keepalive
    async with _lock:
        await _stop_unlocked()
        port = os.getenv("PORT") or Config.BASE_URL_PORT
        if port:
            _monitor = asyncio.create_task(_serve(port))
        if Config.KEEPALIVE_ENABLED and os.getenv("PORT") and (Config.BASE_URL or os.getenv("BASE_URL")):
            _keepalive = asyncio.create_task(_ping())
