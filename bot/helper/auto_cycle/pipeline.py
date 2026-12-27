"""Opt-in two-stage Auto Cycle pipeline.

A single leased job, one qB torrent, one uploader, and at most one prefetched
batch. Different local directories and queue tickets isolate the two stages.
No upload-side receipt or completion key changes.
"""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

from . import controller as c
from .planner import plan_batch, reserve_bytes, work_space, safe_path
from .recovery import local_checkpoint, locally_verified
from ..ext_utils import task_manager as queue

SLOTS = ("payload", "payload-next")
# The normal synthetic cycle ID uses at most 60 bits. Keep the second queue
# identity outside that range without registering another Telegram task.
SECOND_OFFSET = 1 << 64


def slot_id(status, name):
    if name not in SLOTS:
        raise ValueError("Invalid Auto Cycle pipeline slot.")
    return status.mid if name == SLOTS[0] else status.mid - SECOND_OFFSET


def stage_dir(job, name):
    if name not in SLOTS:
        raise ValueError("Invalid Auto Cycle pipeline path.")
    return safe_path(c.folder_for(job), name)


async def detach_owned(qb, job):
    """Detach only the one torrent owned by this job in either allowed slot."""
    row = await qb.info(job["_id"])
    if not row:
        return
    actual = Path(row["save_path"]).resolve()
    for name in SLOTS:
        folder = stage_dir(job, name)
        if actual == folder.resolve():
            await qb.detach(job["_id"], folder)
            return
    raise RuntimeError("Unexpected Auto Cycle torrent staging path.")


@asynccontextmanager
async def transfer_slot(status, kind):
    """Use a distinct queue ticket, without adding a second /status task."""
    mid = status.queue_mid
    waiting, active = ((c.queued_dl, c.non_queued_dl) if kind == "dl"
                       else (c.queued_up, c.non_queued_up))
    listener = SimpleNamespace(**vars(status.listener))
    listener.mid = mid
    await c.check_cancel(status)
    status.phase = c.MirrorStatus.STATUS_QUEUEDL if kind == "dl" else c.MirrorStatus.STATUS_QUEUEUP
    status.dlspeed = 0
    try:
        queued, event = await queue.check_running_tasks(listener, kind)
        if queued:
            await event.wait()
        await c.check_cancel(status)
        status.validate_dump()
        yield
    finally:
        async with c.queue_dict_lock:
            waiting.pop(mid, None)
            active.discard(mid)
        await queue.start_from_queued()


def pending(job, batch):
    excluded = set(job["done"]) | set(job.get("skipped", []))
    return [entry for entry in batch if entry["index"] not in excluded]


def choose_batch(status, files, excluded, piece):
    job = status.job
    return plan_batch(files, excluded, c.disk_usage(c.ROOT).free,
                      reserve_bytes(c.Config.STORAGE_LIMIT) + getattr(status, "extra_reserve", 0),
                      job["cap"], job["max_files"], piece, job["split_size"],
                      job.get("media_split"), job.get("convert_video"))


async def promote(status):
    """Move durable next-batch descriptor to the current slot atomically.

    No filesystem rename or receipt migration: the verified files stay in
    their original directory even if the process stops just after the write.
    """
    job = status.job
    next_ = job.get("pipeline_next")
    if not next_:
        return
    if job.get("batch"):
        raise RuntimeError("Cannot promote before the current batch is complete.")
    stage_dir(job, next_["slot"])
    await c.save(status, batch=next_["batch"], batch_number=next_["number"],
                 pipeline_slot=next_["slot"], verified=next_.get("verified"),
                 stage=next_.get("stage", "planned"), pipeline_next=None,
                 retry_count=0)


async def reconcile(status, receipts, scratch):
    job = status.job
    if receipts is None or not job.get("kind"):
        return
    uploader = c.Uploads(job, receipts, scratch)
    uploader.status = status
    for entry in pending(job, job.get("batch", [])):
        if await uploader.delivered(entry):
            await c.commit_entry(status, entry)
            c.record_event(status, "receipt-reconciled")


async def prepare_current(qb, status, root, directory):
    """Prepare a primary batch, reusing verified local files on recovery."""
    job = status.job
    stored = job.get("batch", [])
    if stored and "batch_number" not in job:
        await c.save(status, batch_number=1)
    batch = pending(job, stored)
    verified = locally_verified(root, directory, batch, job.get("verified"))
    files = getattr(status, "pipeline_files", [])
    directory.mkdir(exist_ok=True)
    if not verified or (job.get("convert_video") and not files):
        # A previous ready ticket is invalid if its payload disappeared or
        # needs metadata again. Rejoin upload only after verification.
        await queue.release_pipeline_tickets(status.queue_mid)
        async with transfer_slot(status, "dl"):
            await c.check_cancel(status)
            await detach_owned(qb, job)
            status.phase = c.MirrorStatus.STATUS_METADATA
            status.batch_downloaded = 0
            row, files, piece = await c.metadata(qb, status, directory)
            status.pipeline_files = files
            if not stored:
                if await c.pause_at_boundary(status):
                    return None, files
                batch = choose_batch(status, files, set(job["done"]) | set(job.get("skipped", [])), piece)
                if not batch:
                    raise c.SpaceUnavailable("No pending file fits currently available disk space.")
                await c.save(status, batch=batch, batch_number=job.get("batch_number", 0) + 1,
                             verified=None, stage="planned")
            elif not verified:
                batch = c.fit_pending_batch(status, pending(job, stored), directory, piece)
                if not batch:
                    raise c.SpaceUnavailable("No pending file fits currently available disk space.")
                await c.save(status, batch=batch, verified=None, stage="planned")
            if not verified:
                await c.save(status, stage="downloading")
                c.record_event(status, "download-start")
                await c.download(qb, status, row, files, batch, directory, piece)
                # Detach before checkpointing immutable files or running a
                # second batch from a different qB save path.
                await c.check_cancel(status)
                await detach_owned(qb, job)
                await c.save(status, stage="downloaded", verified=local_checkpoint(root, directory, batch))
                c.record_event(status, "download-verified")
            else:
                await c.check_cancel(status)
                await detach_owned(qb, job)
            await queue.register_pipeline_upload(status.queue_mid, None)
    else:
        await c.check_cancel(status)
        await detach_owned(qb, job)
        await queue.register_pipeline_upload(status.queue_mid, None)
    return batch, files


async def prefetch(qb, parent, root, current_batch, current_slot):
    """Download a successor, then enter the shared UL queue immediately.

    The child never uploads or commits receipts. Its DB writes target only
    pipeline_next; the current uploader owns all delivery-side checkpoint fields.
    """
    job = parent.job
    name = SLOTS[1] if current_slot == SLOTS[0] else SLOTS[0]
    saved = job.get("pipeline_next")
    if saved and saved["slot"] != name:
        raise RuntimeError("Auto Cycle pipeline directories overlap.")
    directory = stage_dir(job, name)
    directory.mkdir(exist_ok=True)
    number = saved["number"] if saved else job.get("batch_number", 1) + 1
    view = c.CycleStatus(dict(job, batch=(saved or {}).get("batch", []),
                              batch_number=number, verified=(saved or {}).get("verified")),
                         parent.jobs, parent.guard)
    view.pipeline_parent = parent
    view.queue_mid = slot_id(parent, name)
    # A single uploader can allocate split/conversion workspace while qB
    # downloads. Budget that separately from the proposed next batch's own
    # workspace. This is conservative if scratch is already allocated.
    view.extra_reserve = max((work_space(f, job["split_size"], job.get("media_split"),
                                        job.get("convert_video")) for f in current_batch), default=0)
    parent.prefetch_status = view
    batch = view.job["batch"]
    excluded = (set(job["done"]) | set(job.get("skipped", []))
                | {f["index"] for f in current_batch})
    if batch and any(f["index"] in excluded for f in batch):
        raise RuntimeError("Auto Cycle pipeline selected overlapping files.")
    if not job.get("manifest"):
        raise RuntimeError("Pipeline requires verified torrent metadata.")
    ready = False
    try:
        await c.check_cancel(view)
        if not locally_verified(root, directory, batch, view.job.get("verified")):
            async with transfer_slot(view, "dl"):
                await c.check_cancel(view)
                await detach_owned(qb, job)
                view.phase = c.MirrorStatus.STATUS_METADATA
                row, files, piece = await c.metadata(qb, view, directory)
                batch = (c.fit_pending_batch(view, batch, directory, piece) if batch else
                         choose_batch(view, files, excluded, piece))
                if not batch:
                    raise c.SpaceUnavailable("No successor fits while the current batch is on disk.")
                view.job["batch"] = batch
                next_ = {"slot": name, "number": number, "batch": batch,
                         "stage": "downloading", "verified": None}
                await c.save(parent, pipeline_next=next_)
                c.record_event(view, "pipeline-download-start")
                await c.download(qb, view, row, files, batch, directory, piece)
                await c.check_cancel(view)
                await detach_owned(qb, job)
                next_ = dict(next_, stage="downloaded", verified=local_checkpoint(root, directory, batch))
                view.job["verified"] = next_["verified"]
                await c.save(parent, pipeline_next=next_)
                parent.pipeline_files = files
                await queue.register_pipeline_upload(view.queue_mid, parent.queue_mid)
        else:
            await c.check_cancel(view)
            await detach_owned(qb, job)
            await queue.register_pipeline_upload(view.queue_mid, parent.queue_mid)
        ready = True
        view.phase = c.MirrorStatus.STATUS_QUEUEUP
        view.batch_downloaded = sum(f["size"] for f in batch)
        c.record_event(view, "pipeline-ready")
        await c.publish_progress(parent)
    finally:
        # A failed/cancelled prefetch cannot continue writing to disk while
        # the main runner moves to the next batch. Retain all saved metadata.
        if not ready:
            try:
                if view.guard:
                    # Cleanup is allowed for a cancelled job if we still
                    # own its lease. verify() rejects cancelled jobs and
                    # would unnecessarily mark the guard lost here.
                    query = {"_id": job["_id"], **view.guard.filter()}
                    if not await asyncio.wait_for(view.jobs.find_one(query, {"_id": 1}), c.DB_DEADLINE):
                        raise c.LeaseLost("Prefetch cleanup ownership changed.")
                    view.guard.local_check()
                await asyncio.wait_for(detach_owned(qb, job), c.DB_DEADLINE)
            except Exception:
                c.LOGGER.warning("Auto Cycle prefetch detach deferred job=%s", job["_id"][:8])
            finally:
                await queue.release_pipeline_tickets(view.queue_mid)


async def settle_prefetch(task, *, cancel=False):
    if task is None:
        return
    if cancel and not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling() or not cancel:
            raise
    except (c.LeaseLost, c.Cancelled):
        raise
    except (c.PermanentError, c.DumpChanged, ValueError):
        if not cancel:
            raise
        c.LOGGER.warning("Auto Cycle prefetch stopped at pause boundary")
    except Exception as exc:
        # Temporary lack of space or an engine error cannot undo the current
        # successful upload. Next iteration retries any persisted selection.
        c.LOGGER.warning("Auto Cycle prefetch deferred (%s)", type(exc).__name__)


async def delete_current(status, directory):
    await c.check_cancel(status)
    if directory.exists():
        await asyncio.to_thread(c.rmtree, directory)
    await c.save(status, batch=[], verified=None, stage="planned", retry_count=0)
    c.record_event(status, "batch-completed")


async def run_pipeline(qb, status, receipts):
    """Drain pending pipeline state even if the setting is turned off.

    Return False to the original runner once an opt-out has no staged batch.
    """
    job = status.job
    root = c.folder_for(job)
    scratch = safe_path(root, "scratch")
    root.mkdir(parents=True, exist_ok=True)
    ids = tuple(slot_id(status, name) for name in SLOTS)
    queue.PIPELINE_ACTIVE.add(status.mid)
    status.pipeline_queue_ids = ids
    child = None
    try:
        # Persist our use of the two-path staging layout before any prefetch.
        if not job.get("pipeline_slot"):
            await c.save(status, pipeline_slot="payload")
        while True:
            await c.check_cancel(status)
            status.validate_dump()
            if await c.pause_at_boundary(status):
                return True
            if not job.get("batch"):
                await promote(status)
            if not job.get("batch") and not getattr(c.Config, "AUTO_CYCLE_PIPELINE", False):
                await detach_owned(qb, job)
                await c.save(status, pipeline_slot="payload")
                return False

            name = job["pipeline_slot"]
            directory = stage_dir(job, name)
            status.queue_mid = slot_id(status, name)
            if scratch.exists():
                await asyncio.to_thread(c.rmtree, scratch)
            await reconcile(status, receipts, scratch)
            if job.get("manifest") and len(job["done"]) == job["total_files"]:
                await c.check_cancel(status)
                await detach_owned(qb, job)
                return await c.finish_job(qb, status, root, directory)
            if job.get("batch") and not pending(job, job["batch"]):
                await c.check_cancel(status)
                await detach_owned(qb, job)
                await delete_current(status, directory)
                continue

            batch, files = await prepare_current(qb, status, root, directory)
            if batch is None:  # Pause before planning the next batch.
                return True
            if not batch:
                raise RuntimeError("Auto Cycle primary batch is empty.")
            async with transfer_slot(status, "up"):
                await c.check_cancel(status)
                # Claim the next download only after the current upload slot
                # really opens. No speculative upload reservation.
                remaining = job["total_files"] - len(set(job["done"]) | {f["index"] for f in batch})
                pause = await asyncio.wait_for(
                    status.jobs.find_one({"_id": job["_id"]}, {"pause_requested": 1}), c.DB_DEADLINE)
                if (getattr(c.Config, "AUTO_CYCLE_PIPELINE", False) and remaining > 0
                        and not (pause or {}).get("pause_requested")):
                    child = asyncio.create_task(prefetch(qb, status, root, batch, name))
                await c.upload_batch(status, receipts, directory, scratch, batch, files)

            # Current files are immutable and detached; a concurrent qB
            # operation can only touch the other directory.
            await delete_current(status, directory)
            status.phase = c.MirrorStatus.STATUS_PAUSED
            if await c.pause_at_boundary(status):
                await settle_prefetch(child, cancel=True)
                child = None
                return True
            # The upload can finish before its prefetch. A pause then stops
            # that download at the next safe checkpoint, rather than waiting
            # through another potentially long torrent transfer.
            while child is not None and not child.done():
                await asyncio.wait({child}, timeout=3)
                if not child.done():
                    await c.check_cancel(status)
                    if await c.pause_at_boundary(status):
                        await settle_prefetch(child, cancel=True)
                        child = None
                        return True
            await settle_prefetch(child)
            child = None
            status.prefetch_status = None
            if job.get("manifest") and len(job["done"]) == job["total_files"]:
                await c.check_cancel(status)
                await detach_owned(qb, job)
                return await c.finish_job(qb, status, root, directory)
            # Promote at the top of the loop, after checking a pause request
            # again. The ready ticket (if any) survives this handoff.
    finally:
        if child is not None:
            if not child.done():
                child.cancel()
            # Never release the global worker lease with a live download.
            await asyncio.gather(child, return_exceptions=True)
        status.prefetch_status = None
        status.pipeline_files = []
        status.pipeline_queue_ids = ()
        status.queue_mid = status.mid
        queue.PIPELINE_ACTIVE.discard(status.mid)
        await queue.release_pipeline_tickets(*ids)
