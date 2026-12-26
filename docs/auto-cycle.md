# Auto Cycle (`-ac`)

An opt-in qBittorrent workflow for torrents larger than available disk space.
Auto Cycle is independent of INCOMPLETE_TASK_RESUME.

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

## Dedicated dump and queues

Set `AUTO_CYCLE_DUMP_CHAT = "-1001234567890|42"` to your own Telegram
group and topic, or omit `|42` for a whole group or channel. Grant the bot
permission to post there. An empty value disables new Auto Cycle commands.
To share a destination, set LEECH_DUMP_CHAT and AUTO_CYCLE_DUMP_CHAT to
the same chat and topic (or the same chat without a topic on both).
ENFORCE_GLOBAL_DUMP can stay enabled. Different topics remain separate.
When the defaults differ, normal leeches cannot use the Auto Cycle destination.
A bare Auto Cycle chat ID reserves the entire chat in that case. Auto Cycle leech ignores personal dump and
PM copy settings and rejects `-up`. Mirror jobs still use Drive or rclone.

Finish active jobs before upgrading if their saved destinations differ. A
saved leech resumes only if its single destination matches the configured
dump. An incompatible job pauses and retries every minute. Restore its
original destination or cancel it. Old receipts may show numbered links
instead of filenames. Already finished jobs do not get a second message.

With `QUEUE_ALL = 0`, set `QUEUE_DOWNLOAD = 2` and `QUEUE_UPLOAD = 1`
for two downloads and one upload. Zero for a direction removes that limit.
A positive `QUEUE_ALL` replaces both limits. For example, 4 permits four
downloads, four uploads or any mix of four. Existing transfers finish when
limits are lowered. With QUEUE_FCFS disabled, force-start gives priority within a queue and respects
the cap. When both directions wait for a combined slot, uploads go first.

Set `QUEUE_FCFS = True` for ordered starts. It defaults to False and can
be changed through bot settings. Use two downloads, one upload and zero
QUEUE_ALL for parallel downloading with strictly serial uploads. With more
upload slots, uploads start in order and may finish in a different order.
Preparation, conversion and slow sources can hold up later uploads. Force
flags and force-start cannot jump the line. Cancel a stalled job to advance.
With FCFS, new downloads pause when the upload backlog reaches the combined
limit or the download limit (two if both are unlimited). This counts tasks,
not bytes. Existing work may still finish and use more disk.

Each dispatched Multi/Bulk item joins individually. A merged -m folder
joins for upload once assembled. Auto Cycle joins when its worker requests
each batch. Clones use an upload slot. FCFS positions are per bot, in memory,
and exclude active uploads. Recovered work enters in recovery order. Enable
when idle for a clean ordering boundary. Live changes leave active work
running, and disabling FCFS restores normal priority rules.

Each Auto Cycle batch releases its download slot and waits in the regular
upload queue with qBittorrent stopped. After uploading the batch it releases
the slot before requesting another download. One Auto Cycle worker per bot
keeps only one batch in progress while ordinary jobs use available slots.

The completion message in the command chat includes confirmed source size,
elapsed time, mode, source file count and requester. The numbered list
continues across Telegram messages. Each split part gets its own entry.
Telegram and Drive entries link to the uploads. Rclone entries show names.
Access to a link depends on the destination's permissions.

## Commands

```
/qbleech <magnet-or-torrent-url> -ac
/qbleech <magnet-or-torrent-url> -ac 20
/qbleech <magnet-or-torrent-url> -ac 1f
/qbmirror <magnet-or-torrent-url> -ac
/qbmirror <magnet-or-torrent-url> -ac -up remote:folder
/qbleech <magnet-or-torrent-url> -ac 1f -cv mp4
/qbmirror <magnet-or-torrent-url> -cv mp4 + mkv avi -ac
/qbleech <magnet-or-torrent-url> -ac -cv mkv - webm flv
```

Video conversion runs sequentially before splitting and upload. Use + to include
only listed extensions or - to exclude them. Non-video files and matching target
formats pass through unchanged. The regular FFmpeg helper tries stream copy first.
For an MP4 target, automatic fallback applies to all input video formats (MKV,
VOB, WMV, AVI, MOV, etc.) when FFMPEG_MP4_REENCODE is enabled (default): incompatible audio is
converted to AAC and incompatible/known legacy video to H.264 using the
configurable FFMPEG_VIDEO_PRESET (superfast by default; ultrafast may encode
faster but typically produces larger files). Video encoding and decoding default
to four and two threads;
set FFMPEG_VIDEO_ENCODER_THREADS and FFMPEG_VIDEO_DECODER_THREADS to adjust
these limits (1–64, capped by detected CPU capacity). Audio and filter thread
limits stay at one. Multiple video streams use one encoding/decoding thread each. If FFmpeg
rejects backward timestamps during AAC encoding,
retry with audio timestamp compensation on the affected stream only. DVD
navigation packets are omitted to allow standalone
MP4; no audio, video or subtitle streams are silently dropped. Other target
containers remain remux-only. If conversion or validation fails, the original
is used as in normal leech.
Only single-file video targets are supported. Conversion requires additional
disk space, and re-encoding can increase CPU and RAM use. Progress counts
confirmed source bytes. Interrupted conversions can run again on restart.
Set FFMPEG_MP4_REENCODE=False to use fast stream copy only, keeping the original
if conversion fails or known legacy video needs encoding. Each user may choose
Smart, Fast or Bot Default in /usetting > FF Media Settings. Only -cv mp4 is
affected, not -ca or custom FFmpeg commands. Auto Cycle saves the effective mode
when admitted; an interrupted job resumes with that mode. Older jobs without the
saved field retain their historical smart-mode behavior. Settings changes affect
new Auto Cycle jobs; ordinary tasks resolve the mode when conversion starts.
Jobs created without -cv continue with their original settings.

Replying to a .torrent file works with just the command and flag.
Default: up to 50 GiB of selected payload and 64 selected files per batch,
adjusted downward to current available disk. A numeric argument is a preferred
batch size from 1 to 9999 GiB. A single larger file may exceed that size if it fits.
`1f` selects exactly one pending file at a time. Files too large to fit are
deferred, not silently omitted. A single file still needs to fit locally.
The reserve is the greater of 2 GiB and STORAGE_LIMIT, plus estimated boundary
pieces and temporary split storage. Other disk users can still
consume space while the torrent is running; the controller checks periodically
and stops/waits when the reserve is threatened.

Only one Auto Cycle job per bot is active at once. The controller uses MongoDB
checkpoints and receipts, verifies selected priorities before starting, waits for
qBittorrent completion and checks local file sizes, uploads sequentially, then
detaches and cleans the entire confirmed batch. If the container loses local
storage, it downloads unfinished files again. Confirmed upload receipts are reconciled before downloading a batch. A verified local payload on the same filesystem is reused without another download. If the filesystem was replaced, unfinished files may need downloading again. An uncertain Telegram delivery is paused for manual review rather than replayed blindly. Remote files/messages already recorded as confirmed are not automatically revalidated if manually deleted.

Use /status for the active job, and /c_<eight-character-ID> (default alias) for queued or
active jobs (use the stop command displayed in /status). Cancelling does
not delete already delivered messages or remote objects. Retryable failures
retry after 60 seconds while other jobs can run. Invalid metadata/destinations may stop a job; failed staging is cleaned when safely detached. Existing job IDs and receipts remain in MongoDB. MongoDB stores pending jobs across restarts. Keep the database backed up.

## Scope and resource use

- Telegram uses the normal uploader's settings, caption preparation, thumbnails,
  file detection, media send and document fallback. New tasks resolve the normal
  transmission and split preferences. Existing tasks retain their saved settings.
  Use -med to request media or -doc to force documents. Auto Cycle saves a receipt
  for each upload. It does not regroup sent messages into albums.
  Binary splitting uses one temporary part. With media splitting enabled the
  planner conservatively budgets one additional source file plus a split part
  for FFmpeg segments. This can reduce the maximum individual file size.
- Drive uploads use 8 MiB resumable chunks and persisted remote IDs; files
  inherit the destination's permissions. Rclone uses one transfer/checker,
  a 4 MiB buffer, and deterministic immutable paths. Cloud folders have a
  unique job suffix to avoid conflicts.
- No audio conversion or arbitrary FFmpeg commands, metadata manipulation, seeding, archive extraction/compression,
  bulk/multi, or custom rclone flags. Use the ordinary commands for these.
- Limit: 10,000 torrent files; downloaded .torrent metadata up to 8 MiB.
  Telegram cannot upload empty files. Existing excluded extensions,
  blacklists and configured size limits are applied.
- Normal startup cleanup preserves only the Auto Cycle staging directory;
  the durable controller takes care of it. Do not manually clear it unless
  willing to redownload unfinished payload.
- No new third-party dependencies. This is not a total RAM limit for the
  bot or qBittorrent. Other simultaneous tasks and system caches consume RAM.

## Status and network measurements

In `/status`, Processed and Files count confirmed source files. Batch shows
current-stage progress against the selected source bytes. During upload,
converted and split payloads are scaled to their source size. ETA estimates
the current batch stage at the live rate and is unavailable when queued.
Batch numbering persists across restarts. For tasks created before this
update, numbering starts at the first batch observed after upgrading.

CPU and RAM use readable Linux cgroup quotas and memory limits when available.
Memory usage includes charged cache. Metrics without a usable limit fall back
to OS readings. F is available space on the download filesystem and its share
of total capacity. UP is bot uptime.

The built-in owner/sudo command `/speedtest` (alias `/stest`) follows
`CMD_SUFFIX`. It measures HTTPS throughput from the running bot to Cloudflare.
Each direction starts with a 1 MiB warmup, then up to three sequential,
adaptively sized samples of 1–32 MiB. The reported throughput is the
median of valid samples, with warnings for short, variable or incomplete
sampling. Each provider uses at most 97 MiB per direction, with 64 KiB
streaming chunks and a 15-second stage deadline. Unavailable readings
are retried via LibreSpeed in Amsterdam. Each result identifies its server.
Latency is the median warm HTTPS request time, not ICMP ping.
No IP or share link is displayed. Results depend on current traffic and
the network path; test when no transfers are active for the best comparison.
One test runs at a time with a one-minute cooldown (remaining seconds shown).

## Verification

`python3 tests/test_auto_cycle.py` runs offline tests with fake services:
disk budgets, path safety, splitting, verified priorities, destination receipts,
restart after partial upload, cancellation, queue handoffs, dump changes,
and a 420-file completion list. Python sources have
also been syntax-compiled. A live qBittorrent/Telegram/MongoDB/cloud integration
test is still required before using this on large production torrents. Begin
with a small multi-file torrent and deliberately restart during download and
upload to validate your deployment.

## Recovery and uncertain Telegram deliveries

- The worker logs the job ID, batch, stage and confirmed file count. It renews its MongoDB lease every 20 seconds and retries transient renewal errors while the existing 90-second lease remains valid. A lost lease stops work.
- If a Telegram upload might have succeeded without a recorded response, the job pauses in review. Check the saved dump. Use the command shown in the notice: `/acresolve JOB_ID FILE_INDEX PART MESSAGE_ID [DEST_INDEX]` to confirm a specific existing media message, or replace MESSAGE_ID with `retry` **only after verifying that no message was delivered**. Command suffixes apply. More than one uncertain part may require review. A changed legacy multipart layout may be impossible to reconcile safely; do not mix old and new parts.
- Completion notifications resume from the last recorded page if interrupted. Like any Telegram send, an acknowledgement lost immediately after sending a page can result in that page appearing twice.
- No status layout, styling, commands or normal torrent/transfer defaults have been changed. The Auto Cycle backend rate/ETA calculation and refresh have been corrected.
- New jobs deduplicate submissions by bot, chat and command message ID. A new command message is a new job.
- Torrent metadata timeout uses the effective TORRENT_TIMEOUT value; if unset, metadata uses 600 seconds and a stalled download uses 1800 seconds. Three unsuccessful initial metadata timeouts stop a job rather than retry forever. A plain HTTP URL which fails to register a torrent within 60 seconds (or the configured shorter timeout) is rejected, not retried as a torrent.
