# qBittorrent registration and queue recovery

For /qbleech and /qbmirror, a URL that fails to produce a torrent
previously left a download reservation behind an unbounded polling loop.
The command could show DL 01 without a registered download.

- Torrent registration (add request and polling combined) has a 60-second
  deadline. Cleanup has a separate eight-second budget.
- Pending registration is visible through normal task status and can be
  cancelled by replying to the original command. Queued filtered jobs
  still wait normally for their queue slot before registration begins.
- Failed or cancelled registration removes its reservation and drains the
  queue before attempting Telegram error notification.
- Engine cleanup only deletes a torrent with this task's exclusive tag and
  matching save path. If the engine is unavailable or asynchronously creates
  a torrent after the cleanup window, engine cleanup cannot be guaranteed.
- Magnet links, torrent files and remote torrent URLs (including URLs
  without a .torrent suffix) still use qBittorrent. Ordinary direct file
  links should use /leech or /mirror. No automatic cross-engine fallback.

The MongoDB logging patch is retained. Auto Cycle, restart logic, and other
download engines are unchanged.

Run python tests/test_qbit_registration.py for offline simulated coverage.
Live Telegram and qBittorrent testing is still required.
