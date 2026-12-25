# Persistent application log history

This patch keeps the existing `log.txt` and writes its newly appended bytes to
MongoDB in the background, using the bot's existing database connection.
Previous runs are preserved when Heroku replaces a dyno or the updater clears
the local log. Each distinct bot token ID has its own collection:
`wzmlx.bot_log_archive.<bot-id>`. Do not run multiple independent installations
with the same bot token if you need completely separate histories.

## Setup

Deploy this version to the same repository/branch your bot actually uses.
The existing startup updater can overwrite local code with `UPSTREAM_REPO` /
`UPSTREAM_BRANCH`; push the changes to that branch before deployment or
configure the existing updater to skip the Git update. The existing
`DATABASE_URL` must be reachable with permissions to insert, read, and create
indexes in the log collection. No extra service, database library, or worker
is required.

Optional environment/config.py values (restart to apply):

| Setting | Default | Accepted range |
| --- | --- | --- |
| LOG_ARCHIVE_ENABLED | True | True / False |
| LOG_ARCHIVE_INTERVAL | 5 | 2–60 seconds |
| LOG_ARCHIVE_RETENTION_HOURS | 72 | 24–168 hours |

Values outside the numeric ranges are clamped. MongoDB TTL automatically
expires chunks after the configured retention period (deletion is asynchronous).
Retention changes apply to newly saved chunks. Storage depends on the volume
of application logs, so monitor your database quota when enabling this on
several bots. Logs can contain sensitive URLs, identifiers or other information
already printed by the application; restrict access to MongoDB and Telegram sudo users.

## Retrieve logs

Use `/log`, then tap **Saved Logs**, or use `/log saved` directly.
Only owner/sudo users can export. The files are delivered to the requesting
user's private chat, even when requested in a group; start the bot privately
once before requesting them. The existing local log, display and web options
are unchanged (the web option is not used during history export).

An export includes available, unexpired bytes from previous and current runs.
Each session has a UTC start header and byte offset; if older data expired, its
first offset may be nonzero. Large exports are divided into ~16 MiB documents
and assembled on disk, not in a single memory buffer. A warning in the caption
means a latest sync could not be confirmed. An interrupted export can be retried.

## How restart diagnosis works

- Each background writer uses 64 KiB chunks, with up to 16 chunks per batch
  before yielding. Idle polls do not insert log documents.
- A chunk is marked sent only after MongoDB acknowledges it. Retries use
  deterministic IDs within the session (no duplicate chunk on an ambiguous
  acknowledgement).
- Each process run has its own ID and a startup marker containing PID and
  Python version. The normal manual restart and an observed SIGTERM attempt
  a bounded final sync before the local file is lost.
- If the database is temporarily unavailable, the bot logs a rate-limited
  warning and retries from its last acknowledged offset. If the process
  dies before recovery, those unsaved bytes may be lost.

This is best-effort application logging, not Heroku platform log retention.
It cannot recover logs that disappeared before installation, capture
Heroku-only lifecycle events or guarantee the last few seconds of logs after
a hard kill/native crash. Startup failures before the database is connected
also cannot be guaranteed. Python fault handling emits its diagnostic output
to stderr for platform logging, not necessarily to MongoDB. For explicit
platform restart reasons, retain Heroku logs separately if needed.

## Offline regression test

`python tests/test_log_archive.py` tests incremental reads, bounded batches,
retry after ambiguous database acknowledgement, rollover, retention filtering,
export splitting, final sync, and timeout behaviour with a simulated database.
