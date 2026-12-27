"""Optional private details index. It is not used for transfer/recovery decisions."""
import asyncio

CHUNK_SIZE = 200


def manifest_collection(database, bot_id):
    db = getattr(database, "db", None)
    if db is None or not bot_id:
        return None
    return db.auto_cycle_details[str(bot_id)]


def manifest_key(job):
    return f"{job['_id']}:{job['manifest']}"


async def remember_manifest(database, bot_id, job, files):
    """Index only already-validated immutable metadata, with a bounded budget.

    A header is written last. Interrupted writes are invisible to readers and
    may be retried at the next metadata verification without duplicate rows.
    """
    coll = manifest_collection(database, bot_id)
    if coll is None or not job.get("manifest"):
        return False
    key = manifest_key(job)
    async with asyncio.timeout(4):
        if await coll.find_one({"_id": key}, {"_id": 1}):
            return True
        for chunk, offset in enumerate(range(0, len(files), CHUNK_SIZE)):
            await coll.update_one({"_id": f"{key}:{chunk:08d}"},
                                  {"$setOnInsert": {"key": key, "chunk": chunk,
                                                    "files": files[offset:offset + CHUNK_SIZE]}},
                                  upsert=True)
        await coll.update_one({"_id": key}, {"$setOnInsert": {"count": len(files)}},
                              upsert=True)
    return True


async def file_page(database, bot_id, job, delivered, page, page_size=10):
    """Return a bounded page, never fetching the torrent or changing its state."""
    coll = manifest_collection(database, bot_id)
    done, skipped = set(job.get("done", [])), set(job.get("skipped", []))
    total = len(done) if delivered else max(0, job.get("total_files", 0) - len(done))
    page = max(0, min(page, max(0, (total - 1) // page_size)))
    rows, matched = [], 0
    if coll is not None and job.get("manifest"):
        key = manifest_key(job)
        if await coll.find_one({"_id": key}, {"_id": 1}):
            # Explicit ID range uses MongoDB's built-in _id index. Fixed-width
            # chunk IDs preserve manifest order without an additional index.
            cursor = coll.find({"_id": {"$gte": key + ":", "$lt": key + ";"}},
                               {"files": 1}).sort("_id", 1).batch_size(4)
            try:
                async for chunk in cursor:
                    for entry in chunk.get("files", []):
                        idx = entry["index"]
                        if idx in skipped or (idx in done) != delivered:
                            continue
                        if matched >= page * page_size:
                            rows.append(entry)
                        matched += 1
                        if len(rows) >= page_size:
                            return rows, page, total, True
            finally:
                await cursor.close()
            return rows, page, total, True
    # Older jobs may not have an index until their next metadata verification.
    # Show known current-batch files only, and clearly identify the limitation.
    known = [entry for entry in job.get("batch", [])
             if entry["index"] not in skipped and (entry["index"] in done) == delivered]
    page = max(0, min(page, max(0, (len(known) - 1) // page_size)))
    return known[page * page_size:(page + 1) * page_size], page, len(known), False
