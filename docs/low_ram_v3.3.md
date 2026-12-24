# Low-RAM v3.3

Apply the combined replacement archive over v3.1 (Photo Albums) or v3.2
(File Filters), preserving paths. Do not replace your actual config.py, tokens,
MongoDB settings, or sessions. New config variables have internal defaults.
Rebuild once so requirements.txt is installed; existing UPDATE_PKGS preference
is preserved. On subsequent redeploys, UPDATE_PKGS=False prevents routine
dependency upgrades, but install new requirements when updating the code.

## New tuning options

- FFMPEG_THREADS=1, FFMPEG_FILTER_THREADS=1: regular FFmpeg commands use
  low thread counts. Explicit custom FFmpeg thread arguments keep their meaning.
  Increase to 2 if conversions are too slow and the dyno has CPU/RAM headroom.
- FFMPEG_VIDEO_ENCODER_THREADS=4, FFMPEG_VIDEO_DECODER_THREADS=2: explicit MP4
  conversion uses these only when H.264 video encoding is necessary. Both are
  bounded to 1–64 and detected CPU capacity; multiple encoded video streams
  remain single-threaded per stream. Try 6/2 or 8/2 only with RAM headroom.
  Remux and audio-only conversion are unaffected.
- FFMPEG_MP4_REENCODE=True: enables automatic MP4 codec fallback (including audio
  repair). False attempts only stream copy and retains unsupported originals.
  Users can override independently in /usetting > FF Media Settings and reset
  to the bot default. Auto Cycle persists the effective mode for restart safety.
- FFMPEG_VIDEO_PRESET="superfast": only for automatic H.264 fallback in MP4
  conversion. Set "ultrafast" to prioritize encoding speed over compression;
  invalid values fall back to superfast. CRF 23 and zerolatency stay unchanged.
  Remux and audio-only conversion are unaffected.
- FFMPEG_MAX_PARALLEL=1: shared FFmpeg worker limit for built-in media
  operations, not for unrelated torrent or Telegram transfers.
- FFPROBE_MAX_PARALLEL=1, FFPROBE_CACHE_SIZE=32: independent probe lane and
  bounded cache. Yt-dlp has per-process thread defaults; it does not use the
  shared subprocess gate.
- MAX_SCREENSHOTS=64; THUMBNAIL_MAX_MB=16; THUMBNAIL_MAX_PIXELS=16000000.
  Screenshots are sequential; only contact-sheet input previews are scaled.
- GD_TRANSFER_CHUNK_MB=16: ordinary Drive transfers use smaller chunks.
- RCLONE_BUFFER_MB=8: streaming buffer per transfer (explicit -rc flags win);
  RCLONE_CACHE_MAX_RESULTS=50000, RCLONE_CACHE_TTL=600,
  RCLONE_CACHE_MAX_SEARCHES=32. Large search result lists spill to local
  temporary files to keep pagination complete. Initial remote directory
  listings may still use significant transient memory.
- SYNC_WORKERS=8: bounded blocking executor; restart after changing this
  setting. Increase if many cloud/metadata requests run concurrently.
- WEB_SINGLE_PROCESS=True: use a supervised Uvicorn worker directly. False
  restores Gunicorn plus its Uvicorn worker. Heroku PORT takes priority.
- KEEPALIVE_ENABLED=True: keepalive is now an async task, only when PORT
  and BASE_URL are configured.
- DISABLE_TORRENTS=True now also avoids starting the unused qBittorrent
  daemon. Leave False if using qBittorrent or Auto Cycle.

## Rollback / testing
Set WEB_SINGLE_PROCESS=False if your platform requires Gunicorn and
restart. Set FFMPEG_THREADS=2, FFMPEG_MAX_PARALLEL=2 only with sufficient
RAM. Set GD_TRANSFER_CHUNK_MB=100 and RCLONE_BUFFER_MB=16 for the old
larger buffer behavior. Back up the current repo before overlaying.
Tests are offline, including real FFmpeg conversion and sample generation.
Telegram, MongoDB, live Heroku, and external cloud credentials are not
available to the local test environment. FFmpeg and Docker base image are
unchanged: verify both ffmpeg and mediaforge/ffprobe codec coverage and
runtime compatibility before upgrading the base. No installed native
modules are forcibly uninstalled.
