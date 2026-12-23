# Torrent Selector V2

Install on top of File-Limit v3.3.4. No requirements or config additions are needed.
Keep BASE_URL and WEB_PINCODE as before. The web child uses an owner-only Unix
socket in a temporary directory to reach the actual bot/task registry; it no
longer creates engine clients solely for the selector. If socket startup fails,
other bot/web services still start; the selector fails closed. Existing proxy
routes are unchanged and are outside this selector's authentication scope.

## Usage
- `/qbleech MAGNET -s` or `/leech MAGNET -s` (known torrent), `/nzbleech LINK -s`.
- Open Select Files, use the random six-digit PIN from Telegram if WEB_PINCODE
  is true, select by budget/range/filters or manually, then **Save selection**.
- Return to Telegram and press **Done Selecting**. Save stages IDs; it does not
  change engine priorities or start the download. Confirmation validates fresh
  metadata, storage, file rules and priorities before resuming. A queued task
  revalidates at admission. NZB file removal is irreversible on confirmation.
- Links expire in one hour or when the task resumes, is cancelled, or the bot
  restarts. Use /select GID (or reply to the task) for a new session. Old V1 links
  and callback buttons will not work with V2. Expiration itself does not cancel
  the paused task: it retains its existing queue reservation until confirmation
  or cancellation, preserving prior queue/FCFS behavior.
- Known torrent URLs/magnets use metadata-first paused selection (qB 5.x for
  remote magnet/URL). Unknown raw URLs cannot use aria2 -s; ordinary downloads
  without the flag are unchanged. -fl/-ac cannot be manually reselected.
- GB means 1024^3 bytes, as in bot config. Range 10:20 means files 11 through 20.
  Size modes replace the selection inside the chosen scope; selection starts
  in original torrent index order unless another method is selected. Browser
  regex uses JavaScript regex syntax; server configured filters use the existing
  Python regex semantics. Filtered folder checkboxes act on matching descendants.
- Storage estimates include current free space, at least 1 GiB reserve (or the
  configured STORAGE_LIMIT), conservative other active task/batch reservations
  and an extra selected-size allowance for processing. Some unknown sizes or
  archive expansion/piece-boundary data cannot be predicted. This is not a hard
  disk quota; actual storage and configured limits are rechecked before start.
- 100,000 entries per session, maximum 32 MiB metadata response, 2 MiB request.
  No permanent file manifests or credentials are stored; the selection is scoped
  to the active listener. No new workers or dependencies.

## Smoke tests on deployment
1. `/qbleech MAGNET -s`, choose 5 GB and verify selected size, no payload starts
   until saved and Telegram-confirmed. Test a nested folder and search filters.
2. Set QUEUE_DOWNLOAD=1, start an ordinary task and submit another torrent with
   -s; ensure the next task stays paused until confirmation. Try /select on an
   already queued torrent and confirm before/after the slot becomes available.
3. Test insufficient disk space, empty selection, refresh and a stale second tab.
4. Use a fresh link for aria2; test NZB if enabled, and qBit rename.
5. Confirm no unexpected files upload; repeat with -cv and ordinary -fl/-ac.

Offline: `python tests/test_selector_v2.py`, `node tests/test_selector_ui.js`.
