# ruff: noqa: E402
from uvloop import install

install()

from asyncio import new_event_loop, set_event_loop

bot_loop = new_event_loop()
set_event_loop(bot_loop)

from asyncio import TimeoutError
from base64 import b64decode
from hmac import compare_digest
from os import getenv
from urllib.parse import urlparse
from logging import INFO, WARNING, FileHandler, StreamHandler, basicConfig, getLogger
import json

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from aiohttp import ClientSession
from web.selector_protocol import request as selector_request, REQUEST_LIMIT

getLogger("httpx").setLevel(WARNING)
getLogger("aiohttp").setLevel(WARNING)

SERVICES = {
    "nzb": {"url": "http://localhost:8070/"},
    "qbit": {"url": "http://localhost:8090"},
}
app = FastAPI()
templates = Jinja2Templates(directory="web/templates/")
basicConfig(format="[%(asctime)s] [%(levelname)s] - %(message)s", handlers=[FileHandler("log.txt"), StreamHandler()], level=INFO)
LOGGER = getLogger(__name__)
SELECTOR_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
                    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"}


@app.get("/app/files", response_class=HTMLResponse)
async def files(request: Request):
    return templates.TemplateResponse(request, "page.html", headers=SELECTOR_HEADERS)


@app.post("/app/files/torrent")
async def handle_torrent(request: Request):
    try:
        if not request.headers.get("content-type", "").startswith("application/json"):
            return JSONResponse({"ok":False,"error":"JSON required."}, status_code=415, headers=SELECTOR_HEADERS)
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > REQUEST_LIMIT:
                return JSONResponse({"ok":False,"error":"Selection request too large."}, status_code=413, headers=SELECTOR_HEADERS)
            raw.extend(chunk)
        data = json.loads(raw)
        socket = getenv("WZ_SELECTOR_SOCKET")
        if not socket:
            raise OSError("Selector bridge unavailable")
        response = await selector_request(socket, data)
        return JSONResponse(response, status_code=200 if response.get("ok") else 400, headers=SELECTOR_HEADERS)
    except (ValueError, TypeError):
        return JSONResponse({"ok":False,"error":"Invalid selector request."}, status_code=400, headers=SELECTOR_HEADERS)
    except (OSError, TimeoutError, EOFError):
        return JSONResponse({"ok":False,"error":"Bot selector unavailable. Retry shortly."}, status_code=503, headers=SELECTOR_HEADERS)
    except Exception:
        LOGGER.exception("Selector bridge error")
        return JSONResponse({"ok":False,"error":"Selector unavailable. Retry shortly."}, status_code=503, headers=SELECTOR_HEADERS)


@app.get("/", response_class=HTMLResponse)
async def homepage(request: Request):
    return templates.TemplateResponse(request, "landing.html")


def rewrite_location(location: str, proxy_prefix: str) -> str:
    parsed = urlparse(location)
    if not parsed.netloc:
        return proxy_prefix + location
    if parsed.hostname in ["localhost", "127.0.0.1"]:
        return proxy_prefix + parsed.path
    return location


async def proxy_fetch(
    method: str, url: str, headers: dict, params: dict, body: bytes, proxy_prefix: str
):
    async with ClientSession(auto_decompress=True) as session:
        async with session.request(
            method,
            url,
            headers=headers,
            params=params,
            data=body,
            allow_redirects=False,
        ) as upstream:
            if upstream.status in (301, 302, 303, 307, 308) and upstream.headers.get(
                "Location"
            ):
                loc = upstream.headers["Location"]
                new_loc = rewrite_location(loc, proxy_prefix)
                return HTMLResponse(
                    status_code=upstream.status, headers={"Location": new_loc}
                )
            content = await upstream.read()
            media_type = upstream.headers.get("Content-Type", "text/html")
            resp_headers = {
                k: v
                for k, v in upstream.headers.items()
                if k.lower() not in ["content-length", "content-encoding"]
            }
            return HTMLResponse(
                content=content,
                status_code=upstream.status,
                headers=resp_headers,
                media_type=media_type,
            )


def require_admin(request):
    secret = getenv("WZ_ADMIN_PASSWORD", "")
    if len(secret) < 16:
        raise HTTPException(status_code=404, detail="Service disabled")
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    try:
        supplied = b64decode(value, validate=True) if scheme.lower() == "basic" else b""
    except ValueError:
        supplied = b""
    if not compare_digest(supplied, ("admin:" + secret).encode()):
        raise HTTPException(status_code=401, detail="Authentication required",
                            headers={"WWW-Authenticate": 'Basic realm="Engine admin"'})
    origin = request.headers.get("origin")
    if (request.headers.get("sec-fetch-site") == "cross-site"
            or (origin and urlparse(origin).netloc != request.headers.get("host"))):
        raise HTTPException(status_code=403, detail="Cross-site request refused")


async def protected_proxy(service: str, path: str, request: Request):
    require_admin(request)
    if service == "qbit" and getenv("WZ_DISABLE_TORRENTS") == "1":
        raise HTTPException(status_code=404, detail="Service disabled")
    service_info = SERVICES[service]
    base = service_info["url"]
    url = f"{base.rstrip('/')}/{path}" if path else base
    headers = {k: v for k, v in request.headers.items() if k.lower() not in {"host", "authorization", "proxy-authorization", "content-length"}}
    body = await request.body()
    return await proxy_fetch(
        request.method, url, headers, dict(request.query_params), body, f"/{service}"
    )


@app.api_route("/nzb/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
async def sabnzbd_proxy(path: str = "", request: Request = None):
    return await protected_proxy("nzb", path, request)


@app.api_route("/qbit/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
async def qbittorrent_proxy(path: str = "", request: Request = None):
    return await protected_proxy("qbit", path, request)


@app.exception_handler(Exception)
async def page_not_found(_, exc):
    return HTMLResponse(
        "<h1>Request could not be completed.</h1>",
        status_code=404,
    )
