"""Own the web child process and optional keepalive, without a second Python master."""
import asyncio
import os
import sys
import tempfile
from contextlib import suppress

from .. import LOGGER
from .config_manager import Config

_lock = asyncio.Lock()
_process = None
_monitor = None
_keepalive = None
_selector_server = None
_selector_dir = None


async def _serve(port):
    global _process
    env = dict(os.environ, WZ_DISABLE_TORRENTS="1" if Config.DISABLE_TORRENTS else "0",
               WZ_SELECTOR_SOCKET=os.path.join(_selector_dir.name, "selector.sock") if _selector_dir else "",
               WZ_ADMIN_PASSWORD="" if _early_mode is not None else getattr(Config, "WZ_ADMIN_PASSWORD", ""))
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
    global _monitor, _keepalive, _process, _selector_server, _selector_dir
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
    if _selector_server is not None:
        _selector_server.close()
        await _selector_server.wait_closed()
        _selector_server = None
    if _selector_dir is not None:
        _selector_dir.cleanup()
        _selector_dir = None


async def stop_web():
    async with _lock:
        await _stop_unlocked()


_early_mode = None


async def start_web(early=False):
    global _monitor, _keepalive, _selector_server, _selector_dir
    global _early_mode
    async with _lock:
        # Never expose the admin proxy using pre-MongoDB or stale settings.
        # Early web startup uses an empty password; rebind only if final config differs.
        mode = (Config.WEB_SINGLE_PROCESS, Config.DISABLE_TORRENTS,
                "" if early else getattr(Config, "WZ_ADMIN_PASSWORD", ""))
        if not early and _early_mode == mode and _monitor and not _monitor.done():
            _early_mode = None
            if Config.KEEPALIVE_ENABLED and os.getenv("PORT") and (Config.BASE_URL or os.getenv("BASE_URL")):
                _keepalive = asyncio.create_task(_ping())
            return
        _early_mode = mode if early else None
        await _stop_unlocked()
        port = os.getenv("PORT") or Config.BASE_URL_PORT
        if port:
            async def socket_handler(reader, writer):
                # Delay bot imports until deployed settings have been loaded.
                if _early_mode is not None:
                    writer.close()
                    return
                from ..helper.ext_utils.selection_session import socket_handler as handle
                await handle(reader, writer)
            _selector_dir = tempfile.TemporaryDirectory(prefix="wz-selector-")
            try:
                _selector_server = await asyncio.start_unix_server(
                    socket_handler, path=os.path.join(_selector_dir.name, "selector.sock"))
            except OSError as exc:
                LOGGER.error(f"File selector socket unavailable; other services will still start: {exc}")
                _selector_dir.cleanup()
                _selector_dir = None
            _monitor = asyncio.create_task(_serve(port))
        if not early and Config.KEEPALIVE_ENABLED and os.getenv("PORT") and (Config.BASE_URL or os.getenv("BASE_URL")):
            _keepalive = asyncio.create_task(_ping())
