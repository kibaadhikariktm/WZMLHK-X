"""Small qBittorrent 5.x API adapter for metadata-only and paused additions."""
import asyncio
import base64
from urllib.parse import parse_qs, urlsplit
import json
from pathlib import Path
from aiohttp import ClientSession, ClientTimeout, FormData
from .planner import MAX_METADATA

BASE = "http://localhost:8090/api/v2/"
MAX_JSON = 16 * 1024 ** 2
STOPPED = {"stoppedDL", "stoppedUP", "pausedDL", "pausedUP"}


class Qbit:
    def __init__(self, session):
        self.session = session

    @classmethod
    def session_context(cls):
        return ClientSession(timeout=ClientTimeout(total=60))

    async def request(self, method, route, *, params=None, data=None, limit=MAX_JSON):
        async with self.session.request(method, BASE + route, params=params, data=data) as res:
            res.raise_for_status()
            result = bytearray()
            async for chunk in res.content.iter_chunked(65536):
                result.extend(chunk)
                if len(result) > limit:
                    raise ValueError("qBittorrent response too large for Auto Cycle")
            return bytes(result)

    async def get(self, route, **params):
        return json.loads(await self.request("GET", route, params=params))

    async def post(self, route, **data):
        return await self.request("POST", route, data=data)

    async def check_version(self):
        version = (await self.request("GET", "app/version", limit=100)).decode().strip()
        if not version.startswith("v5.") and not version.startswith("5."):
            raise ValueError("Auto Cycle requires qBittorrent 5.x (metadata stop condition).")
        prefs = await self.get("app/preferences")
        if prefs.get("preallocate_all") is not False:
            raise ValueError("Set qBittorrent preallocate_all to false before using Auto Cycle.")

    async def info(self, tag):
        rows = await self.get("torrents/info", tag=tag)
        if len(rows) > 1:
            raise RuntimeError("Multiple torrents have the same Auto Cycle tag")
        return rows[0] if rows else None

    async def owned(self, tag, folder):
        row = await self.info(tag)
        if row is not None:
            if [s.strip() for s in row["tags"].split(",")] != [tag]:
                raise RuntimeError("Torrent tag mismatch")
            if Path(row["save_path"]).resolve() != Path(folder).resolve():
                raise RuntimeError("Torrent save path mismatch; refusing to modify it")
        return row

    async def stop(self, row):
        if row:
            await self.post("torrents/stop", hashes=row["hash"])

    async def detach(self, tag, folder):
        row = await self.owned(tag, folder)
        if row:
            await self.stop(row)
            await self.post("torrents/delete", hashes=row["hash"], deleteFiles="false")
            for _ in range(20):
                if not await self.info(tag):
                    return
                await asyncio.sleep(1)
            raise RuntimeError("qBittorrent did not detach the cycle torrent")

    async def add(self, job, folder):
        tag = job["_id"]
        row = await self.owned(tag, folder)
        if row:
            if job.get("hash") and row["hash"] != job["hash"]:
                raise ValueError("Auto Cycle torrent identity changed")
            await self.stop(row)
            return
        # Known hashes must not attach to an ordinary task's existing torrent.
        known = job.get("hash")
        if not known and job["source"].lower().startswith("magnet:?"):
            for xt in parse_qs(urlsplit(job["source"]).query).get("xt", []):
                if xt.lower().startswith("urn:btih:"):
                    candidate = xt[9:]
                    try:
                        known = (bytes.fromhex(candidate).hex() if len(candidate) == 40
                                 else base64.b32decode(candidate.upper()).hex() if len(candidate) == 32 else None)
                    except ValueError:
                        known = None
                    if known:
                        break
        if known and await self.get("torrents/info", hashes=known):
            raise RuntimeError("This torrent is already active; waiting for the existing task.")
        form = FormData()
        options = {
            "savepath": str(folder), "tags": tag, "autoTMM": "false",
            "useDownloadPath": "false", "contentLayout": "Original",
            "stopCondition": "None" if job.get("torrent") else "MetadataReceived",
            "stopped": "true" if job.get("torrent") else "false",
            "ratioLimit": "-1", "seedingTimeLimit": "-1",
            "skip_checking": "false", "seedMode": "false",
        }
        for key, value in options.items():
            form.add_field(key, value)
        if job.get("torrent"):
            form.add_field("torrents", bytes(job["torrent"]), filename="source.torrent",
                           content_type="application/x-bittorrent")
        else:
            form.add_field("urls", job["source"], content_type="text/plain")
        response = await self.request("POST", "torrents/add", data=form)
        if response.strip() not in (b"", b"Ok."):
            raise RuntimeError("qBittorrent rejected the Auto Cycle torrent")

    async def files(self, hash_, indexes=None):
        opts = {"hash": hash_}
        if indexes is not None:
            opts["indexes"] = "|".join(map(str, indexes))
        return await self.get("torrents/files", **opts)

    async def select(self, hash_, files, batch):
        wanted = {f["index"] for f in batch}
        for selected, priority in ((True, 1), (False, 0)):
            ids = [f["index"] for f in files if (f["index"] in wanted) == selected]
            for i in range(0, len(ids), 500):
                await self.post("torrents/filePrio", hash=hash_,
                                id="|".join(map(str, ids[i:i+500])), priority=str(priority))
        await self.verify(hash_, files, batch)

    async def verify(self, hash_, files, batch):
        wanted = {f["index"] for f in batch}
        for _ in range(15):
            rows = await self.files(hash_)
            if {int(f["index"]) for f in rows} == {f["index"] for f in files} and all(
                (int(f["priority"]) > 0) == (int(f["index"]) in wanted) for f in rows
            ):
                return
            await asyncio.sleep(1)
        raise RuntimeError("File priority verification failed; no download started")
