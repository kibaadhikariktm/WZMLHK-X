# Download-engine startup hotfix

This patch builds on the previous stability release. A startup log showed
qBittorrent refused a connection at 127.0.0.1:8090 and the bot exited with code 1.

- Each enabled local engine is given up to 45 seconds to become available.
  A local TCP probe precedes API client creation; temporary connection/API
  transport failures are retried approximately once per second.
- Launcher exit status and readiness progress are logged. A missing or crashed
  engine still fails startup explicitly instead of pretending to support downloads.
- Partially initialized clients are closed after a failed start, and the startup
  failure path attempts bounded cleanup of other initialized services and the log archive.
- This readiness timeout is independent of the configurable torrent download
  timeout. Existing configuration, Auto Cycle, and the status UI are unchanged.

Expected log sequence:
```
Launching Aria2 and configured auxiliary services
Launching qBittorrent (stormtorrent)
qBittorrent launcher finished; waiting for local API readiness
Aria2 initialized successfully.
qBittorrent initialized successfully.
```

If qBittorrent still fails to bind, retain logs beginning at the launcher message,
including any launcher exit status and the final exception. The readiness retry
addresses a delayed service; it cannot repair a failing executable, inaccessible
profile, or incorrect API binding. Do not disable torrents simply to hide a startup
error if torrent functionality is required.
