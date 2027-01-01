"""Offline HTTP tests of the real web routes, isolated from bot startup."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_engine_admin_routes(tmp_path):
    # wserver installs an event-loop policy and creates log.txt on import.
    # Keep those effects out of the parent test process and repository.
    subprocess.run([sys.executable, str(__file__)], cwd=tmp_path, check=True)


if __name__ == "__main__":
    import os
    import unittest
    from base64 import b64encode
    from unittest.mock import AsyncMock, patch

    from httpx import ASGITransport, AsyncClient
    from fastapi.responses import JSONResponse

    sys.path.insert(0, str(ROOT))
    from web import wserver

    PASSWORD = "test-only-admin-password"
    HOST = "https://bot.example.test"

    def credentials(secret=PASSWORD, user="admin"):
        return "Basic " + b64encode(f"{user}:{secret}".encode()).decode()

    class AdminRoutes(unittest.IsolatedAsyncioTestCase):
        async def test_authentication_and_forwarding(self):
            upstream = AsyncMock(return_value=JSONResponse({"ok": True}))
            cases = [
                ("disabled", "", {}, 404),
                ("too short", "short", {"Authorization": credentials("short")}, 404),
                ("missing", PASSWORD, {}, 401),
                ("wrong password", PASSWORD, {"Authorization": credentials("wrong")}, 401),
                ("wrong user", PASSWORD, {"Authorization": credentials(user="other")}, 401),
                ("invalid encoding", PASSWORD, {"Authorization": "Basic !!!"}, 401),
                ("wrong scheme", PASSWORD, {"Authorization": "Bearer ignored"}, 401),
                ("cross-site origin", PASSWORD, {"Authorization": credentials(),
                    "Origin": "https://other.example.test"}, 403),
                ("cross-site fetch", PASSWORD, {"Authorization": credentials(),
                    "Sec-Fetch-Site": "cross-site"}, 403),
                ("valid", PASSWORD, {"Authorization": credentials(), "Origin": HOST}, 200),
            ]
            async with AsyncClient(transport=ASGITransport(app=wserver.app),
                                   base_url=HOST) as client:
                for service in ("qbit", "nzb"):
                    for label, secret, headers, expected in cases:
                        with self.subTest(service=service, case=label):
                            upstream.reset_mock()
                            with patch.dict(os.environ, {"WZ_ADMIN_PASSWORD": secret,
                                                        "WZ_DISABLE_TORRENTS": "0"}), \
                                 patch.object(wserver, "proxy_fetch", upstream):
                                response = await client.post(
                                    f"/{service}/api/test?x=1", headers=headers, content=b"test"
                                )
                            self.assertEqual(response.status_code, expected)
                            if expected == 401:
                                self.assertIn("Basic", response.headers["WWW-Authenticate"])
                            if expected == 200:
                                upstream.assert_awaited_once()
                                method, url, forwarded, params, body, prefix = upstream.call_args.args
                                self.assertEqual((method, params, body, prefix),
                                                 ("POST", {"x": "1"}, b"test", f"/{service}"))
                                port = {"nzb": 8070, "qbit": 8090}[service]
                                self.assertEqual(url, f"http://localhost:{port}/api/test")
                                self.assertNotIn("authorization", forwarded)
                            else:
                                upstream.assert_not_awaited()

        async def test_torrents_disabled_blocks_only_qbit(self):
            upstream = AsyncMock(return_value=JSONResponse({"ok": True}))
            with patch.dict(os.environ, {"WZ_ADMIN_PASSWORD": PASSWORD,
                                        "WZ_DISABLE_TORRENTS": "1"}), \
                 patch.object(wserver, "proxy_fetch", upstream):
                async with AsyncClient(transport=ASGITransport(app=wserver.app),
                                       base_url=HOST, headers={"Authorization": credentials()}) as client:
                    self.assertEqual((await client.get("/qbit/api/test")).status_code, 404)
                    upstream.assert_not_awaited()
                    self.assertEqual((await client.get("/nzb/api/test")).status_code, 200)
                    upstream.assert_awaited_once()

    unittest.main()
