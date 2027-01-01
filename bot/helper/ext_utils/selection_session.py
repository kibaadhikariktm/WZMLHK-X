"""Task-owned selector sessions. Web requests never directly address download engines."""
import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path, PurePosixPath
from secrets import compare_digest, randbelow, token_urlsafe
from shutil import disk_usage
from time import monotonic
import json

from ... import DOWNLOAD_DIR, LOGGER, task_dict, task_dict_lock, non_queued_dl, non_queued_up, sabnzbd_client
from ...core.config_manager import Config
from ...core.torrent_manager import TorrentManager
from ..telegram_helper.filters import CustomFilters
from .file_filters import for_listener
from .task_manager import limit_checker
from web.selector_protocol import receive, send, REQUEST_LIMIT, RESPONSE_LIMIT

GIB = 1024**3
TTL = 3600
MAX_FILES = 100_000
MAX_BULK_RENAMES = 25
_commit_lock = asyncio.Lock()


@dataclass
class Session:
    gid: str
    token: str = field(default_factory=lambda: token_urlsafe(32))
    pin: str = field(default_factory=lambda: f'{randbelow(1_000_000):06d}')
    expiry: float = field(default_factory=lambda: monotonic() + TTL)
    require_pin: bool = True
    wanted: set | None = None
    revision: str | None = None
    confirmed: bool = False
    version: int = 0
    saved_size: int = 0
    invalid_attempts: int = 0


def lock_for(listener):
    if not hasattr(listener, 'selection_lock'):
        listener.selection_lock = asyncio.Lock()
    return listener.selection_lock


def open_session(listener, gid):
    session = Session(str(gid), require_pin=bool(Config.WEB_PINCODE))
    listener.selection_session = session
    listener.selection_pending = True
    listener.selection_committed = False
    return session


def current(listener):
    if listener.is_cancelled or not getattr(listener, 'selection_pending', False):
        raise ValueError('Selection is no longer active. Use /select to open a new session.')
    session = getattr(listener, 'selection_session', None)
    if session is None or monotonic() >= session.expiry or session.confirmed:
        raise ValueError('Selection link expired. Use /select to open a new one.')
    if getattr(listener, 'file_limit', None) is not None or getattr(listener, 'filter_preparing', False):
        raise ValueError('File range is fixed or metadata is not ready.')
    return session


def normalized_path(path, base=None):
    if base is not None:
        try:
            path = Path(path).relative_to(base).as_posix()
        except ValueError as exc:
            raise ValueError('Torrent file is outside its download directory.') from exc
    p = PurePosixPath(str(path))
    if p.is_absolute() or not p.parts or '..' in p.parts or '\\' in str(path) or '\x00' in str(path):
        raise ValueError('Unsupported path in file list.')
    return p.as_posix()


def row(id_, path, size, selected, completed, blocked=False):
    size = max(0, int(size))
    return {'id': str(id_), 'path': path, 'size': size, 'selected': bool(selected),
            'completed': max(0, min(size, int(completed))), 'blocked': bool(blocked)}


async def manifest(task, gid):
    listener = task.listener
    filt = for_listener(listener)
    if listener.is_cancelled:
        raise ValueError('Task cancelled.')
    if listener.is_qbit:
        api = TorrentManager.qbittorrent.torrents
        infos = await api.info(hashes=[gid])
        if len(infos) != 1 or str(infos[0].hash) != gid or list(infos[0].tags) != [str(listener.mid)]:
            raise ValueError('Torrent is no longer owned by this task.')
        info = infos[0]
        if info.state not in ('stoppedDL', 'stoppedUP', 'pausedDL', 'pausedUP'):
            raise ValueError('Torrent must remain paused during selection.')
        base = Path(info.save_path).resolve()
        if not base.is_relative_to(Path(listener.dir).resolve()):
            raise ValueError("Torrent save path is outside this task.")
        listener.selection_payload_base = str(base)
        files = await api.files(gid)
        engine = 'qbittorrent'
        rows = [row(f.index, normalized_path(f.name), f.size, f.priority > 0,
                    int(f.size * f.progress), filt.match(f.name, early=True)) for f in files]
    elif listener.is_nzb:
        job = await sabnzbd_client.get_downloads(nzo_ids=gid)
        slots = job['queue']['slots']
        if len(slots) != 1 or slots[0].get('nzo_id') != gid or str(slots[0].get('status')).lower() != 'paused':
            raise ValueError('NZB must remain paused during selection.')
        engine = 'sabnzbd'
        rows = []
        for f in (await sabnzbd_client.get_files(gid))['files']:
            name = normalized_path(f['filename'])
            size = int(float(f.get('bytes') or float(f['mb']) * 1048576))
            completed = size - int(float(f['mbleft']) * 1048576)
            rows.append(row(f['nzf_id'], name, size, True, completed))
    else:
        api = TorrentManager.aria2
        status = await api.tellStatus(gid)
        if status.get('status') != 'paused' or not status.get('bittorrent', {}).get('info') or status.get('followedBy'):
            raise ValueError('Torrent metadata is not ready or torrent is not paused.')
        if str(status.get('gid', gid)) != gid:
            raise ValueError('Torrent ID changed.')
        base = Path(status["dir"]).resolve()
        if not base.is_relative_to(Path(listener.dir).resolve()):
            raise ValueError("Torrent save path is outside this task.")
        listener.selection_payload_base = str(base)
        rows = []
        for f in await api.getFiles(gid):
            name = normalized_path(f['path'], status['dir'])
            rows.append(row(f['index'], name, f['length'], f['selected'] == 'true',
                            f['completedLength'], filt.match(name, early=True)))
        engine = 'aria2'
    if not rows or len(rows) > MAX_FILES or len({r['id'] for r in rows}) != len(rows):
        raise ValueError('File list is empty, too large, or has duplicate IDs.')
    if engine != 'sabnzbd':
        rows.sort(key=lambda r: int(r['id']))
    return engine, rows, manifest_revision(rows)


def manifest_revision(rows):
    return sha256(json.dumps([(r['id'], r['path'], r['size'], r['blocked']) for r in rows],
                             ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def selected_rows(rows, wanted):
    if not isinstance(wanted, (set, list)) or not wanted or len(wanted) > len(rows):
        raise ValueError('Select at least one valid file.')
    if any(not isinstance(i, str) or len(i) > 100 for i in wanted):
        raise ValueError('Invalid file IDs.')
    requested = set(wanted)
    result = [r for r in rows if r['id'] in requested]
    if len(result) != len(requested) or any(r['blocked'] for r in result):
        raise ValueError('Selection contains unavailable or excluded files. Refresh the list.')
    return result


def scratch_factor(listener):
    return 1 if any(getattr(listener, f, False) for f in ('extract', 'compress', 'convert_video', 'convert_audio', 'ffmpeg_cmds', 'sample_video', 'join')) else 0


async def capacity(listener):
    free = (await asyncio.to_thread(disk_usage, DOWNLOAD_DIR)).free
    reserve = max(GIB, int((Config.STORAGE_LIMIT or 0) * GIB))
    # Deliberately conservative. Do not poll every other download engine or retain their files.
    async with task_dict_lock:
        others = [t for mid, t in task_dict.items() if mid != listener.mid and
                  (mid in non_queued_dl or mid in non_queued_up or getattr(t.listener, 'selection_committed', False))]
    committed = unknown = 0
    for t in others:
        l = t.listener
        if getattr(l, 'is_cancelled', False):
            continue
        if callable(getattr(t, 'cycle_files', None)):
            # Reserve the current cycle batch, never the entire huge torrent.
            job = t.job
            size = sum(int(f['size']) for f in job.get('batch', ())) or int(job.get('cap') or 0)
            committed += size * (2 if job.get('convert_video') else 1)
        else:
            try:
                size = max(0, int(getattr(l, 'size', 0) or 0))
            except (ValueError, TypeError):
                size = 0
            committed += size * (1 + scratch_factor(l))
        unknown += not size
    budget = max(0, free - reserve - committed)
    factor = scratch_factor(listener)
    cap = None
    if not await CustomFilters.sudo('', listener.message):
        primary = ('NZB_LIMIT' if listener.is_nzb else 'TORRENT_LIMIT')
        limits = [getattr(Config, primary, 0) or getattr(Config, 'DIRECT_LIMIT', 0)]
        for enabled, key in ((listener.is_leech,'LEECH_LIMIT'), (listener.compress,'ARCHIVE_LIMIT'), (listener.extract,'EXTRACT_LIMIT')):
            if enabled:
                limits.append(getattr(Config, key, 0))
        vals = [int(v * GIB) - 1 for v in limits if v]
        cap = min(vals) if vals else None
    return {'free': free, 'reserve': reserve, 'other': committed, 'unknown': unknown,
            'available': budget, 'safe_size': min(budget // (1 + factor), cap) if cap is not None else budget // (1 + factor),
            'task_limit': cap, 'scratch': factor}


async def validate_size(listener, chosen):
    size = sum(r['size'] for r in chosen)
    remaining = sum(r['size'] - r['completed'] for r in chosen)
    caps = await capacity(listener)
    if caps['task_limit'] is not None and size > caps['task_limit']:
        raise ValueError('Selected size exceeds the configured task size limit.')
    if remaining + size * caps['scratch'] > caps['available']:
        raise ValueError('Not enough estimated free storage. Select fewer files or wait for other tasks.')
    # Keep the original task limit rules (including owner/sudo behavior).
    old = listener.size
    try:
        listener.size = size
        error = await limit_checker(listener)
    finally:
        listener.size = old
    if error:
        raise ValueError('Selected files exceed the configured task or storage limits.')
    return size


async def apply_selection(task, session, engine, rows, chosen):
    gid = session.gid
    wanted = {r['id'] for r in chosen}
    if engine == 'qbittorrent':
        api = TorrentManager.qbittorrent.torrents
        for priority, ids in ((0, [int(r['id']) for r in rows if r['selected'] and r['id'] not in wanted]),
                              (1, [int(r['id']) for r in rows if not r['selected'] and r['id'] in wanted])):
            for start in range(0, len(ids), 500):
                await api.file_prio(hash=gid, id=ids[start:start+500], priority=priority)
    elif engine == 'aria2':
        if await TorrentManager.aria2.changeOption(gid, {'select-file': ','.join(sorted(wanted, key=int))}) != 'OK':
            raise ValueError('aria2 rejected the file selection.')
    else:
        # NZB deselection is irreversible: only apply on Telegram confirmation.
        rejected = [r['id'] for r in rows if r['id'] not in wanted]
        for start in range(0, len(rejected), 500):
            await sabnzbd_client.remove_file(gid, rejected[start:start+500])
    for _ in range(8):
        if task.listener.is_cancelled:
            raise ValueError('Task cancelled.')
        _, fresh, _ = await manifest(task, gid)
        if {r['id'] for r in fresh if r['selected']} == wanted and all(not r['blocked'] for r in fresh if r['selected']):
            if engine != 'sabnzbd' and {(r['id'],r['path'],r['size']) for r in fresh} != {(r['id'],r['path'],r['size']) for r in rows}:
                raise ValueError('Torrent manifest changed while selecting files.')
            return fresh
        await asyncio.sleep(.25)
    raise ValueError('Engine did not verify the complete selection. Task remains paused.')


async def resume_engine(task, gid):
    listener = task.listener
    if listener.is_qbit:
        await TorrentManager.qbittorrent.torrents.start([gid])
    elif listener.is_nzb:
        await sabnzbd_client.resume_job(gid)
    else:
        await TorrentManager.aria2.unpause(gid)


async def confirm(task, gid, nonce=None):
    listener = task.listener
    async with lock_for(listener), _commit_lock:
        session = current(listener)
        if session.gid != gid or (nonce is not None and nonce != session.token[:12]) or session.wanted is None:
            raise ValueError('Open the selector and save your selection first.')
        engine, rows, revision = await manifest(task, gid)
        if revision != session.revision:
            raise ValueError('File list changed. Refresh and save your selection again.')
        chosen = selected_rows(rows, session.wanted)
        size = await validate_size(listener, chosen)
        fresh = await apply_selection(task, session, engine, rows, chosen)
        listener.size = size
        session.revision = manifest_revision(fresh)
        listener.auto_filtered = len(chosen) != len(rows) or getattr(listener, 'auto_filtered', False)
        if engine != 'sabnzbd':
            base = Path(listener.selection_payload_base)
            root = Path(listener.dir).resolve()
            listener.excluded_torrent_paths = {(base / r['path']).relative_to(root).as_posix()
                                               for r in rows if r['id'] not in session.wanted}
            if not listener.seed:
                listener.manual_selected_paths = {r['path'] for r in chosen}
                listener.manual_selected_base = str(base)
        if listener.is_cancelled or task_dict.get(listener.mid) is not task:
            raise ValueError('Task is no longer active.')
        # For a queued task the queue coroutine resumes only after it owns a slot.
        if not task.queued:
            await validate_size(listener, selected_rows(fresh, session.wanted))
            if listener.is_cancelled or task_dict.get(listener.mid) is not task:
                raise ValueError("Task cancelled.")
            await resume_engine(task, gid)
        else:
            listener.selection_committed = True
        session.confirmed = True
        listener.selection_pending = False
        # Keep a compact set only until queue admission; nothing survives task removal.
        if not task.queued:
            listener.selection_session = None
        return len(chosen), size


async def queued_resume(listener, starter):
    """Queue admission and confirmation serialize on the same per-task lock."""
    async with lock_for(listener):
        task = task_dict.get(listener.mid)
        if not task or listener.is_cancelled:
            return False
        task.queued = False
        if getattr(listener, 'selection_pending', False):
            return False
        if not getattr(listener, 'selection_committed', False):
            await starter()
            return True
        async with _commit_lock:
            session = listener.selection_session
            try:
                _, rows, revision = await manifest(task, session.gid)
                if revision != session.revision:
                    raise ValueError('Queued manifest changed.')
                chosen = selected_rows(rows, session.wanted)
                if {r['id'] for r in rows if r['selected']} != session.wanted:
                    raise ValueError('Queued selection changed.')
                await validate_size(listener, chosen)
                if listener.is_cancelled or task_dict.get(listener.mid) is not task:
                    raise ValueError("Task cancelled.")
                await resume_engine(task, session.gid)
            except Exception as exc:
                if listener.is_cancelled or task_dict.get(listener.mid) is not task:
                    return False
                # Do not let a stale budget or changed manifest start a full torrent.
                listener.selection_committed = False
                listener.selection_pending = True
                session.confirmed = False
                session.wanted = None
                from ..telegram_helper.message_utils import send_message
                from html import escape
                await send_message(listener.message, 'Selection remains paused: ' + escape(str(exc)) + '. Use /select to reopen.')
                return False
            listener.selection_committed = False
            listener.selection_session = None
            return True


def valid_rename_name(name):
    if (not isinstance(name, str) or not name.strip() or len(name.encode()) > 255
            or name.strip() in ('.', '..') or any(c in name for c in ('/', '\\', '\x00', '\n', '\r'))):
        raise ValueError('Enter a valid filename or folder name.')
    return name.strip()


async def rename(task, session, rows, data, bulk=False):
    """Plan every destination before mutation. Never overwrite or swap paths.

    qBittorrent renames are not transactional: a failed batch may be partially
    applied. Invalidate staged selection before the first write, then return
    the actual verified manifest for review. The UI retains eligible file IDs.
    """
    listener = task.listener
    if not listener.is_qbit:
        raise ValueError('Renaming is supported only by qBittorrent.')
    paths = {r['path'] for r in rows}
    if len(paths) != len(rows):
        raise ValueError('Duplicate source paths; renaming is unsafe.')
    plan = []
    targets = set()

    def add(path, name, folder=False):
        name = valid_rename_name(name)
        if not isinstance(path, str) or normalized_path(path) != path:
            raise ValueError('Invalid source path.')
        if (folder and not any(p.startswith(path + '/') for p in paths)) or (not folder and path not in paths):
            raise ValueError('Path is no longer present.')
        new = str(PurePosixPath(path).with_name(name))
        if new == path:
            return
        if (new in paths or new in targets or any(p.startswith(new + '/') for p in paths)):
            raise ValueError('A file or folder with that name already exists. No renames started.')
        targets.add(new)
        plan.append((path, new, folder))

    if bulk:
        entries = data.get('renames')
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_BULK_RENAMES:
            raise ValueError(f'Bulk rename accepts 1–{MAX_BULK_RENAMES} files per operation.')
        by_id = {r['id']: r for r in rows}
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get('id'), str):
                raise ValueError('Invalid rename entry.')
            id_ = entry['id']
            if id_ in seen or id_ not in by_id or by_id[id_]['blocked']:
                raise ValueError('Rename includes a duplicate, unavailable or excluded file.')
            seen.add(id_)
            add(by_id[id_]['path'], entry.get('name'))
        del by_id
    else:
        if data.get('kind', 'file') not in ('file', 'folder'):
            raise ValueError('Invalid rename target.')
        add(data.get('path'), data.get('name'), data.get('kind') == 'folder')

    if not plan:
        return {'requested': 0, 'renamed': 0, 'warning': ''}, None
    # The path lookup is no longer needed while verifying the engine.
    del add
    paths.clear()
    # Precompute expected manifest in one pass for file-only batches.
    if plan[0][2]:
        old, new, _ = plan[0]
        expected = {r['id']: new + r['path'][len(old):] if r['path'].startswith(old + '/') else r['path']
                    for r in rows}
    else:
        destinations = {old: new for old, new, _ in plan}
        expected = {r['id']: destinations.get(r['path'], r['path']) for r in rows}

    # Even a timeout may leave engine paths changed. Never confirm an old
    # staged selection after a rename attempt.
    session.wanted = None
    session.revision = None
    session.saved_size = 0
    session.version += 1
    api = TorrentManager.qbittorrent.torrents
    warning = ''
    try:
        # Keep batch operations comfortably below the web request deadline.
        async with asyncio.timeout(18):
            for old, new, folder in plan:
                if listener.is_cancelled or task_dict.get(listener.mid) is not task:
                    raise ValueError('Task cancelled.')
                current(listener)
                operation = api.rename_folder if folder else api.rename_file
                await operation(hash=session.gid, old_path=old, new_path=new)
    except Exception:
        LOGGER.warning('Selector rename interrupted; verifying actual paths before returning.')
        warning = 'Rename stopped early. Review the actual filenames; some changes may have succeeded.'

    # A successful call is insufficient; verify against the live engine.
    updated = None
    for _ in range(8):
        updated = await manifest(task, session.gid)
        _, fresh, _ = updated
        actual = {r['id']: r['path'] for r in fresh}
        if actual == expected:
            return {'requested': len(plan), 'renamed': len(plan), 'warning': ''}, updated
        if warning:
            break
        await asyncio.sleep(.25)
    actual = {r['id']: r['path'] for r in fresh}
    if plan[0][2]:
        count = int(actual == expected)
    else:
        changed_ids = [r['id'] for r in rows if r['path'] != expected[r['id']]]
        count = sum(actual.get(id_) == expected[id_] for id_ in changed_ids)
    return {'requested': len(plan), 'renamed': count,
            'warning': warning or 'Not all renames were verified. Review the actual filenames.'}, updated


async def handle(data):
    if not isinstance(data, dict):
        raise ValueError('Invalid request.')
    token, pin = data.get('token'), data.get('pin', '')
    if not isinstance(token, str) or len(token) != 43 or not isinstance(pin, str) or len(pin) > 6:
        raise ValueError('Invalid or expired selection link.')
    async with task_dict_lock:
        # Token lookup never contacts an engine and only scans active tasks.
        task = next((t for t in task_dict.values() if (s := getattr(t.listener, 'selection_session', None)) and compare_digest(s.token, token)), None)
    if task is None:
        raise ValueError('Invalid or expired selection link. Use /select to reopen.')
    listener = task.listener
    if lock_for(listener).locked():
        raise ValueError('Another selection operation is in progress. Retry shortly.')
    async with lock_for(listener):
        session = current(listener)
        if not compare_digest(session.token, token):
            raise ValueError('Selection link superseded.')
        if session.require_pin and not compare_digest(session.pin, pin):
            session.invalid_attempts += 1
            if session.invalid_attempts >= 10:
                session.expiry = 0
            raise ValueError('Incorrect PIN or expired link.')
        session.invalid_attempts = 0
        engine, rows, revision = await manifest(task, session.gid)
        op = data.get('op')
        if op in ('save', 'rename', 'rename_many') and (data.get('revision') != revision or data.get('version') != session.version):
            raise ValueError('Selection changed in another tab. Refresh the list.')
        if op == 'save':
            chosen = selected_rows(rows, data.get('ids'))
            size = await validate_size(listener, chosen)
            session.wanted = {r['id'] for r in chosen}
            session.revision = revision
            session.saved_size = size
            session.version += 1
            return {'ok': True, 'count': len(chosen), 'size': size, 'version': session.version}
        result = None
        if op in ('rename', 'rename_many'):
            result, updated = await rename(task, session, rows, data, bulk=op == 'rename_many')
            if updated is not None:
                engine, rows, revision = updated
        elif op != 'get':
            raise ValueError('Unsupported operation.')
        if session.wanted is not None and session.revision == revision:
            for r in rows:
                r['selected'] = r['id'] in session.wanted
        for r in rows:
            if r['blocked']:
                r['selected'] = False
        return {'ok': True, 'engine': engine, 'name': listener.name, 'files': rows, 'revision': revision,
                'version': session.version, 'saved': session.wanted is not None and session.revision == revision,
                'capacity': await capacity(listener), 'expires': max(0,int(session.expiry-monotonic())),
                **({'rename_result': result} if result is not None else {})}


# Limit simultaneous large metadata responses. No per-file server cache or polling.
_rpc_slots = asyncio.Semaphore(3)


async def socket_handler(reader, writer):
    try:
        if _rpc_slots.locked():
            await send(writer, {'ok':False,'error':'Selector busy. Please retry.'}, RESPONSE_LIMIT)
            return
        async with _rpc_slots:
            async with asyncio.timeout(40):
                data = await receive(reader, REQUEST_LIMIT)
                try:
                    response = await handle(data)
                except ValueError as exc:
                    response = {'ok':False, 'error':str(exc)}
                except Exception:
                    LOGGER.exception('Selector request failed')
                    response = {'ok':False, 'error':'Could not complete selector request. Task remains paused.'}
                await send(writer, response, RESPONSE_LIMIT)
    except (Exception, asyncio.CancelledError):
        pass
    finally:
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()
