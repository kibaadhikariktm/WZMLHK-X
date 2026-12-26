"""Offline fault injection for daemon readiness and partial initialization."""
import ast
import asyncio
import logging
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

SOURCE = Path(__file__).resolve().parents[1] / "bot/core/torrent_manager.py"


class ClientError(Exception):
    pass


def load(**overrides):
    env = dict(get_running_loop=asyncio.get_running_loop,
               open_connection=AsyncMock(),
               wait_for=asyncio.wait_for, sleep=asyncio.sleep,
               TimeoutError=TimeoutError, ClientError=ClientError,
               LOGGER=Mock(), gather=asyncio.gather,
               Config=NS(DISABLE_TORRENTS=False),
               Aria2WebsocketClient=NS(new=AsyncMock()),
               create_client=AsyncMock(), wrap_with_retry=lambda c: c)
    env.update(overrides)
    nodes = [n for n in ast.parse(SOURCE.read_text()).body
             if isinstance(n, (ast.AsyncFunctionDef, ast.ClassDef))
             and n.name in {"connect_engine", "TorrentManager"}]
    exec(compile(ast.Module(nodes, []), str(SOURCE), "exec"), env)
    return env


def connection():
    return None, NS(close=Mock(), wait_closed=AsyncMock())


class EngineStartup(unittest.IsolatedAsyncioTestCase):
    async def test_refused_then_ready(self):
        conn = connection()
        probe = AsyncMock(side_effect=[ConnectionRefusedError(), conn])
        factory = AsyncMock(return_value="client")
        env = load(open_connection=probe, sleep=AsyncMock())
        result = await env["connect_engine"]("qBittorrent", 8090, factory)
        self.assertEqual(result, "client")
        self.assertEqual(probe.await_count, 2)
        factory.assert_awaited_once()
        conn[1].close.assert_called_once()
        conn[1].wait_closed.assert_awaited_once()

    async def test_api_failure_then_ready(self):
        env = load(open_connection=AsyncMock(return_value=connection()),
                   sleep=AsyncMock())
        factory = AsyncMock(side_effect=[ClientError(), "client"])
        self.assertEqual(await env["connect_engine"]("qBittorrent", 8090, factory), "client")
        self.assertEqual(factory.await_count, 2)

    async def test_missing_engine_is_bounded(self):
        env = load(open_connection=AsyncMock(side_effect=ConnectionRefusedError()))
        factory = AsyncMock()
        with self.assertRaisesRegex(RuntimeError, "qBittorrent API.*8090.*unavailable") as caught:
            await env["connect_engine"]("qBittorrent", 8090, factory, timeout=.03)
        self.assertIsInstance(caught.exception.__cause__, ConnectionRefusedError)
        factory.assert_not_awaited()

    async def test_cancel_propagates(self):
        env = load(open_connection=AsyncMock(side_effect=asyncio.CancelledError))
        with self.assertRaises(asyncio.CancelledError):
            await env["connect_engine"]("qBittorrent", 8090, AsyncMock())

    async def test_disabled_torrents(self):
        env = load(Config=NS(DISABLE_TORRENTS=True))
        aria = NS(close=AsyncMock())
        env["connect_engine"] = AsyncMock(return_value=aria)
        manager = env["TorrentManager"]
        await manager.initiate()
        await manager.initiate()
        self.assertEqual(env["connect_engine"].await_count, 1)
        self.assertIs(manager.aria2, aria)
        self.assertIsNone(manager.qbittorrent)

    async def test_api_addresses_and_idempotence(self):
        aria = NS(close=AsyncMock())
        qb = NS(close=AsyncMock())
        env = load(Aria2WebsocketClient=NS(new=AsyncMock(return_value=aria)),
                   create_client=AsyncMock(return_value=qb))
        async def connect(name, port, factory):
            return await factory()
        env["connect_engine"] = AsyncMock(side_effect=connect)
        manager = env["TorrentManager"]
        await manager.initiate()
        await manager.initiate()
        env["Aria2WebsocketClient"].new.assert_awaited_once_with("http://127.0.0.1:6800/jsonrpc")
        env["create_client"].assert_awaited_once_with("http://127.0.0.1:8090/api/v2/")
        self.assertIs(manager.qbittorrent, qb)
        await manager.close_all()
        aria.close.assert_awaited_once()
        qb.close.assert_awaited_once()

    async def test_partial_start_rollback(self):
        aria = NS(close=AsyncMock())
        env = load()
        env["connect_engine"] = AsyncMock(side_effect=[aria, RuntimeError("qbit missing")])
        manager = env["TorrentManager"]
        with self.assertRaisesRegex(RuntimeError, "qbit missing"):
            await manager.initiate()
        aria.close.assert_awaited_once()
        self.assertIsNone(manager.aria2)
        self.assertIsNone(manager.qbittorrent)

    async def test_existing_aria_does_not_skip_missing_qbit(self):
        env = load()
        manager = env["TorrentManager"]
        manager.aria2 = NS(close=AsyncMock())
        qb = NS(close=AsyncMock())
        env["connect_engine"] = AsyncMock(return_value=qb)
        await manager.initiate()
        self.assertIs(manager.qbittorrent, qb)
        self.assertEqual(env["connect_engine"].await_args.args[:2], ("qBittorrent", 8090))


if __name__ == "__main__":
    unittest.main()
