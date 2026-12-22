"""Apply and verify priority changes while torrents are paused."""
from asyncio import sleep
from pathlib import Path
from .file_filters import for_listener, NO_ELIGIBLE


async def filter_qbit(api, hash_, listener):
    filt = for_listener(listener)
    rows = await api.files(hash_)
    if not rows:
        raise ValueError("Torrent file list is unavailable.")
    if not filt.active:
        return rows
    wanted = {int(f.index) for f in rows if int(f.priority) > 0
              and not filt.match(f.name, early=True)}
    if not wanted:
        raise ValueError(NO_ELIGIBLE)
    rejected = [int(f.index) for f in rows if int(f.priority) > 0 and int(f.index) not in wanted]
    for i in range(0, len(rejected), 500):
        await api.file_prio(hash=hash_, id=rejected[i:i+500], priority=0)
    for _ in range(10):
        if listener.is_cancelled:
            return []
        fresh = await api.files(hash_)
        if ({int(f.index) for f in fresh} == {int(f.index) for f in rows}
                and {int(f.index) for f in fresh if int(f.priority) > 0} == wanted):
            listener.auto_filtered = bool(rejected) or getattr(listener, "auto_filtered", False)
            listener.excluded_torrent_paths = {str(f.name).replace("\\", "/") for f in fresh if int(f.index) not in wanted}
            listener.size = sum(int(f.size) for f in fresh if int(f.index) in wanted)
            return fresh
        await sleep(0.5)
    raise ValueError("Could not verify qBittorrent exclusion priorities; torrent left stopped.")


def relative_name(name, directory):
    try:
        return Path(name).relative_to(directory).as_posix() if directory else Path(name).name
    except ValueError:
        return Path(name).name


async def filter_aria(api, gid, listener, directory):
    filt = for_listener(listener)
    rows = await api.getFiles(gid)
    if not rows:
        raise ValueError("Torrent file list is unavailable.")
    if not filt.active:
        return rows
    wanted = {int(f["index"]) for f in rows if str(f["selected"]).lower() == "true"
              and not filt.match(relative_name(f["path"], directory), early=True)}
    if not wanted:
        raise ValueError(NO_ELIGIBLE)
    rejected = {int(f["index"]) for f in rows if str(f["selected"]).lower() == "true"} - wanted
    if rejected:
        await api.changeOption(gid, {"select-file": ",".join(map(str, sorted(wanted)))})
    for _ in range(10):
        if listener.is_cancelled:
            return []
        fresh = await api.getFiles(gid)
        if ({int(f["index"]) for f in fresh} == {int(f["index"]) for f in rows}
                and {int(f["index"]) for f in fresh if str(f["selected"]).lower() == "true"} == wanted):
            listener.auto_filtered = bool(rejected) or getattr(listener, "auto_filtered", False)
            listener.excluded_torrent_paths = {relative_name(f["path"], directory) for f in fresh if int(f["index"]) not in wanted}
            listener.size = sum(int(f.get("length", 0)) for f in fresh if int(f["index"]) in wanted)
            return fresh
        await sleep(0.5)
    raise ValueError("Could not verify aria2 exclusion priorities; torrent left paused.")
