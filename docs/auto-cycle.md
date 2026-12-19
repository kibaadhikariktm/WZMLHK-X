# Auto Cycle (`-ac`)

An opt-in qBittorrent workflow for torrents larger than available disk space.
Normal mirror/leech commands are unchanged. Auto Cycle is independent of
INCOMPLETE_TASK_RESUME.

## Setup

- Use qBittorrent 5.x and a working DATABASE_URL (MongoDB).
- In /bsettings → Qbit Settings, set `preallocate_all` to false. The original config
  enables preallocation. The patch leaves it untouched. This setting is shared
  with ordinary qBittorrent downloads. Auto Cycle refuses to start while it is
  enabled and never writes global qBittorrent preferences.
- Keep the same bot identity and database after a restart. Keep credentials for
  the Telegram destination, Drive or rclone remote available.
- For minimum RAM, start with one Auto Cycle job and limit concurrent ordinary
  tasks using the existing queue settings. qBittorrent's own cache/peer usage
  and OS cache are not capped by Auto Cycle.

## Commands

```
/qbleech <magnet-or-torrent-url> -ac
/qbleech <magnet-or-torrent-url> -ac 20
/qbleech <magnet-or-torrent-url> -ac 1f
/qbmirror <magnet-or-torrent-url> -ac
/qbmirror <magnet-or-torrent-url> -ac -up remote:folder
```

Replying to a .torrent file works with just the command and flag.
Default: up to 50 GiB of selected payload and 64 selected files per batch,
adjusted downward to current available disk. A numeric argument is a preferred
batch size in GiB; a single larger file may exceed that size if it fits.
`1f` selects exactly one pending file at a time. Files too large to fit are
deferred, not silently omitted. A single file still needs to fit locally.
The reserve is the greater of 2 GiB and STORAGE_LIMIT, plus estimated boundary
pieces and one temporary Telegram split part. Other disk users can still
consume space while the torrent is running; the controller checks periodically
and stops/waits when the reserve is threatened.

Only one Auto Cycle job per bot is active at once. The controller uses MongoDB
checkpoints and receipts, verifies selected priorities before starting, waits for
qBittorrent completion and checks local file sizes, uploads sequentially, then
detaches and cleans the entire confirmed batch. If the container loses local
storage, it downloads unfinished files again. Successfully recorded uploads are
not repeated; if Telegram accepts a message but the process dies before MongoDB
confirms the receipt, that part may be duplicated. Remote files/messages already
recorded as confirmed are not automatically revalidated if manually deleted.

Use /status for the active job, and /c_<eight-character-ID> (default alias) for queued or
active jobs (use the actual ID from the queued notification). Cancelling does
not delete already delivered messages or remote objects. Retryable failures
wait 60 seconds. Invalid metadata/destinations may stop a job; cancel failed
jobs to clear their local staging. Pending jobs are in MongoDB, not in the usual
in-memory task list. Keep the database backed up.

## Scope and resource use

- Bot-only Telegram document uploads; existing destination/topic and dump
  routing is resolved. Large files are binary-split sequentially (at most
  one temporary part, with a 1 MiB copying buffer).
- Drive uploads use 8 MiB resumable chunks and persisted remote IDs; files
  inherit the destination's permissions. Rclone uses one transfer/checker,
  a 4 MiB buffer, and deterministic immutable paths. Cloud folders have a
  unique job suffix to avoid conflicts.
- No media conversion, custom filename processing, premium/user upload,
  thumbnail or metadata manipulation, seeding, archive extraction/compression,
  bulk/multi, or custom rclone flags. Use the ordinary commands for these.
- Limit: 10,000 torrent files; downloaded .torrent metadata up to 8 MiB.
  Telegram cannot upload empty files. Existing excluded extensions,
  blacklists and configured size limits are applied.
- Normal startup cleanup preserves only the Auto Cycle staging directory;
  the durable controller takes care of it. Do not manually clear it unless
  willing to redownload unfinished payload.
- No new third-party dependencies. This is not a total RAM limit for the
  bot or qBittorrent. Other simultaneous tasks and system caches consume RAM.

## Verification

`python3 tests/test_auto_cycle.py` runs offline tests with fake services:
disk budgets, path safety, splitting, verified priorities, destination receipts,
restart after partial upload, and durable cancellation. Python sources have
also been syntax-compiled. A live qBittorrent/Telegram/MongoDB/cloud integration
test is still required before using this on large production torrents. Begin
with a small multi-file torrent and deliberately restart during download and
upload to validate your deployment.
