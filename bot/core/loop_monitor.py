"""Log long event loop delays without restarting or cancelling transfers."""
import asyncio
from .. import LOGGER, intervals


async def monitor_loop():
    loop = asyncio.get_running_loop()
    while not intervals.get("stopAll"):
        due = loop.time() + 5
        await asyncio.sleep(5)
        lag = loop.time() - due
        if lag >= 5:
            LOGGER.warning("Event loop delayed %.1fs, pending tasks=%d", lag, len(asyncio.all_tasks()))
