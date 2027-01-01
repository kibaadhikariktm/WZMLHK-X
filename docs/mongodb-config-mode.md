# MongoDB-authoritative deployment configuration (opt-in)

For an **existing bot ID** with saved settings in the `wzmlx.settings.config`
collection, add the following to your deployment's `config.py`:

```python
USE_MONGODB_CONFIG = True
BOT_TOKEN = "existing-bot-token"
DATABASE_URL = "existing-mongodb-uri"
BASE_URL = "https://your-new-app.example"
```

Explicit environment overrides for these four keys still take precedence.
All other Config settings—including queue limits, torrent timeout, user
session, Telegram API credentials, owner, auto cycle, log archive, updater
settings and web/keepalive options—come from that bot's saved MongoDB record.
Settings absent in older records use the application's built-in defaults,
not values from the deployment file or environment. An empty/missing BASE_URL
means no public URL rather than restoring the old MongoDB URL.

The flag defaults to False. On False (or absent) the existing configuration
merge and startup updater policies are preserved. The deployment flag is
never taken from MongoDB. Use False to initialize a bot without any saved
record; switching back to False restores the legacy merging rules (which
may apply changes from the deployment file).

With True, startup does not overwrite the saved deployment snapshot and
does not write the four deployment-specific keys back into saved settings.
MongoDB's stored config.py backup is not restored over the supplied file.
Other private files, users, RSS, engine options and task state follow the
existing startup paths. The staged Git update preserves the original config.py (or
its absence for an environment-only deployment).

Config edits through /bsetting still work for ordinary variables and persist.
The mode and the three deployment-specific keys are read-only in /bsetting;
edit the deployment and restart instead. Private config.py changes in the
active mode must be made through deployment, not the bot's file editor.

If no saved record (or required Telegram credentials/owner) exists, startup
stops with a clear message. Transient MongoDB read errors are retried three
times with bounded read time and no local-config fallback. This is deliberate:
starting with defaults could permanently overwrite customized settings.

The Git/package updater also follows the same policy. Every full restart checks
the saved, owner-controlled AUTO_UPDATE setting (default True if absent), and
UPDATE_PKGS separately controls dependency updates. Turn AUTO_UPDATE off in
/bsettings → Web & Deployment to skip both update actions. A connected MongoDB
is required to change this preference; a missing record in legacy mode defaults
to ON. The switch is not taken from deployment environment or config.py in
either mode. If you have automatic updates enabled, ensure the **MongoDB-saved** upstream repository and branch
contain this patch; an older checkout could remove the new feature. As with
any startup dependency, a prolonged MongoDB outage can prevent a Heroku
dyno from becoming ready; this mode does not change Heroku's restart policy.
