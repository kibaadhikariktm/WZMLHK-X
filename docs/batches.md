# Multi and Bulk

Set these values in config.py or the bot configuration settings.

```python
DISABLE_MULTI = False
DISABLE_BULK = False
MULTI_LIMIT = 100
BULK_LIMIT = 500
```

Zero removes the corresponding count limit. Oversized requests are rejected
before any transfer, including for sudo users.

- Reply to the first message with `/leech -i 5`. Five existing text or media
  messages from that sender in this topic are required before the command.
  Deleted messages and other senders or topics are skipped during selection.
- Reply to a list or a UTF-8 text file up to 4 MiB with `/qbleech -b`.
  Use one source per nonblank line. `/leech -b 10:20` selects lines 11 to 20.
  The limit applies to the selection before identical lines are dropped.
- Use one batch flag at a time. Auto Cycle is a separate single-torrent mode.
  For -m use matching upload settings for the whole folder. The first completed
  member supplies these settings. The folder must fit on disk.
- The bot spaces generated commands three seconds apart within each batch.
  It removes each generated command at download start or when it leaves
  the queue. Original commands and source messages are retained.
  The running panel is replaced by a fresh summary in the same topic,
  mentioning the requester and including a retry command for saved failures.
  Existing upload destinations and log chats still apply.
  Reply to the summary with the cancel command or use its displayed stop ID.
- Use `/bretry batchID` with your command suffix in the same topic as the
  same requester. Failed items are cached for up to one hour, bounded by 16
  recent entries and about 4 MiB, and expire on restart. The bot attempts to
  send a private failed list. Multi sources are recorded as message IDs.
- With MongoDB, running batches store sources, options and outcomes. Protect
  this database as options may include credentials. Keep the original command
  and sources available. Use one worker instance per bot. After restart the
  bot checks authorization, original topic and limits and skips saved outcomes.
  Unfinished transfers and incomplete groups may restart from scratch. A
  crash after delivery but before checkpointing may repeat that item.
  Without MongoDB, batches are memory-only.
- Each batch has a bounded dispatch window of up to 16 tasks, subject to
  queue and task limits. Server-side batch clones use upload slots. The user
  cooldown applies to the original command.

Run python3 tests/test_batches.py and python3 tests/test_auto_cycle.py for
offline verification. Test with a small private topic before a large batch.
