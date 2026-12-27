"""Lightweight entry points. Ordinary bot startup does not import upload engines."""


def cycle_args(items, flags):
    """Strip the opt-in flag before the original parser sees the command."""
    if "-ac" not in items:
        return None
    i = items.index("-ac")
    # FFmpeg uses -ac for audio channel count. Preserve its entire argument.
    if "-ff" in items[:i]:
        return None
    end = i + 1
    value = True
    if end < len(items) and items[end] not in flags:
        value = items[end]
        end += 1
    return items[:i] + items[end:], value


async def recover():
    from ... import LOGGER, intervals
    from ...core.config_manager import Config
    if not Config.DATABASE_URL or Config.DISABLE_TORRENTS:
        return
    try:
        from .controller import ensure_worker
        if not intervals.get("stopAll"):
            ensure_worker()
    except Exception:
        LOGGER.exception("Auto Cycle recovery unavailable")


async def shutdown(timeout=10):
    import sys
    controller = sys.modules.get(__name__ + ".controller")
    if controller is not None and getattr(controller, "WORKER", None):
        await controller.stop_worker(timeout)


async def resolve_review(client, message):
    from .controller import resolve_review as resolve
    await resolve(client, message)


async def control_callback(client, query):
    from .controls import handle_callback
    await handle_callback(client, query)
