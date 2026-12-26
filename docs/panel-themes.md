# Bot appearance themes

Both themes are included in the startup-hotfix release lineage. Open the
administrator-only **Bot Settings → Appearance** menu and select either:

- **Ghost Protocol** (default), compact small-cap labels with monospace metrics.
- **Black Ops**, uppercase terminal labels, monospace metrics and console separators.

The selected theme is stored through the existing MongoDB bot configuration
(BOT_THEME = "ghost" or "black_ops"), and applies without restarting or stopping
tasks. Without a configured database, the in-memory choice lasts for the running
process; use the config variable for the deployment default. Active auto-refreshing
status panels display the selection on their next refresh; manually refreshed
panels display it when refreshed. Already-sent completion notices are not edited.

The MONARCH heading is rendered only for status and its task overview.
The web file selector and gateway have neutral titles; their existing controls
and security model are unchanged. Theme formatting is applied to bot-owned message
panels, not forwarded messages, RSS payloads, user-defined uploaded-file captions,
actual filenames, usernames, commands, hyperlinks or protected code/HTML blocks.

The rendered status text (including the new separators) is measured before
pagination. Theme-specific cached page ranges are invalidated automatically.
No changes to Auto Cycle state or recovery, transfer logic, queue scheduling,
service startup, keepalive, or logging are made by this appearance update.

Telegram controls the actual font size and glyph rendering. Small-cap Unicode
characters may look slightly different on different clients.
