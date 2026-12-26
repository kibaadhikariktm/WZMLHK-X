# Stability release

Deploy the entire release, including start.sh. The original Auto Cycle worker, MongoDB deployment mode and status layout are retained.

## Deployment settings

- On Heroku (DYNO set), start.sh uses the built release by default. To use your existing UPSTREAM_REPO and UPDATE_PKGS policy at startup and /restart, explicitly set WZ_RUNTIME_UPDATES=1 in the deployment environment. Make sure the upstream branch contains these fixes. Other hosts keep the old updater behavior. Package versions can still change at image build time.
- The qBittorrent and SABnzbd admin proxies are disabled unless WZ_ADMIN_PASSWORD is set in the deployment environment to at least 16 characters. Use HTTPS, username admin, and a new random password. Credentials in URLs and old proxy cookies are no longer accepted. The landing page and torrent selector do not require that password.
- Port binding starts before Telegram on PORT deployments. The landing page being online does not mean the bot is ready. Wait for the clients and services started log. The monitor logs slow startup and event loop delays without restarting anything.
- Normal incomplete task records are retained through dispatch. Notification-only mode removes acknowledged records by revision. A lost acknowledgement or a failed MongoDB cleanup can leave an old record, so normal task recovery remains best effort. Auto Cycle uses its own checkpoints.
- A new deployment interrupts in-flight work. Let active tests finish first. Keep a backup of your old release. Test on one bot with a small download, upload, cancellation and manual restart. Check that the web page loads, Telegram responds, and queue counters return to zero. Compare Heroku platform events with the application's archived logs for unexplained restarts.
