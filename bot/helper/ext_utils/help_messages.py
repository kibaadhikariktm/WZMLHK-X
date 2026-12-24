"""Telegram HTML help pages. Descriptions follow the actual command parsers."""

from html import escape
from re import sub


def render_help(text):
    """Use the configured command suffix in examples, without touching URLs."""
    from ..telegram_helper.bot_commands import BotCommands

    commands = {}
    for key, names in BotCommands.get_commands().items():
        actual = getattr(BotCommands, f"{key}Command", names)
        for name, value in zip(
            names if isinstance(names, list) else [names],
            actual if isinstance(actual, list) else [actual],
        ):
            commands[name] = value

    return "<b>[ MONARCH // CLOUD ]</b>\n" + sub(
        r"(?<![\w/:<])/(\w+)(?![\w/])",
        lambda match: "/" + escape(commands.get(match[1], match[1])),
        text,
    )


HELP_HOME = """<b>BOT HELP</b>

Choose a category to view command flags, examples and settings.

<b>Quick start</b>
<code>/leech LINK</code> — upload to Telegram
<code>/mirror LINK</code> — upload to cloud
<code>/qbleech MAGNET -ac 20 -cv mp4</code> — download/upload in storage-aware batches

<i>You can also reply to a link or file with the command. Use /help at any time to return here.</i>"""

mirror = """<b>Mirror / Leech</b>

<code>/leech LINK</code> — Telegram
<code>/mirror LINK</code> — cloud
<code>/qbleech MAGNET</code> — qBittorrent
<code>/jdleech LINK</code> — JDownloader
<code>/nzbleech LINK</code> — SABnzbd

Reply to a link/file or put the link before the flags.
Example: <code>/leech LINK -cv mp4 -med</code>

Choose a flag below. Engine and bot settings may restrict individual options."""

yt = """<b>yt-dlp Downloads</b>

<code>/ytdlleech LINK</code> — Telegram
<code>/ytdl LINK</code> — cloud
<code>/ytdlleech LINK -s</code> — choose quality
<code>/ytdlleech LINK -opt {"format":"best"}</code> — custom yt-dlp options

Links or replies are supported. Choose a flag below."""

clone = """<b>Cloud Clone</b>

<code>/clone DRIVE_LINK</code>
<code>/clone remote:source -up remote:destination</code>

Copy files/folders using Google Drive or Rclone. Use the options below to control the destination or create a batch."""

auto_cycle = """<b>Auto Cycle · -ac</b>

For large torrents that exceed local disk space. Download a batch, upload it, remove successful staging files and continue.

<code>/qbleech MAGNET -ac</code> — default 50 GiB
<code>/qbleech MAGNET -ac 20</code> — preferred 20 GiB batch
<code>/qbleech MAGNET -ac 1f</code> — one file at a time
<code>/qbleech MAGNET -ac 20 -cv mp4</code> — smart MP4 conversion

Numeric batch sizes: 1–9999 GiB; at most 64 files per batch (1f limits it to one). Available storage, reserved space and individual file sizes determine the actual batch. Reserve space for conversions/splitting.

Only /qbleech and /qbmirror. Requires MongoDB and AUTO_CYCLE_DUMP_CHAT (chat or chat|topic). Progress appears in /status; completed uploads are tracked for recovery after restart.

Compatible: -fl, -cv; Telegram-only -sp, -doc or -med, -bt, -ut, -hl; -up for mirror only. Do not combine with -b, -i, -s, -d, -e, -z, -j or other unsupported flags."""

file_limit = """<b>File Limit · -fl</b>

<code>/qbleech MAGNET -fl 10</code> — first 10 eligible files
<code>/qbleech MAGNET -fl 10:20</code> — files 11–20
<code>/qbleech MAGNET -fl 20:</code> — from file 21 onward
<code>/qbleech MAGNET -fl 100 -ac 20 -cv mp4</code> — only 100 files in Auto Cycle
<code>/leech FOLDER_LINK -fl 10</code> — supported folder links

Counts after excluded extensions, filename keywords and regex filters, regardless of EXCLUDE_BEFORE_DOWNLOAD for this task. Torrents use file index order; direct/Rclone lists use sorted paths and Google Drive uses sorted depth-first order. End is exclusive and indexes start at zero. An end beyond the list is clipped; an empty range stops safely.

Supported: qBittorrent, aria2 torrents, Auto Cycle, supported multi-file direct links, Google Drive and explicit Rclone paths. Unsupported: ordinary single HTTP URLs, yt-dlp, Clone, Telegram media, JDownloader, SABnzbd, MEGA and Seedr. Not compatible with -s or -d. Rclone custom file filters cannot be combined with -fl. Torrent piece boundaries may fetch a little extra data; only selected files are retained for upload. Counts source files before extraction or splitting."""

new_name = """<b>Rename · -n</b>

<code>/leech LINK -n My File.mp4</code>

Sets a custom download name where supported. Does not rename individual torrent contents. For yt-dlp, omit the extension. For Rclone clone, a custom name can name a destination folder; Google Drive clone may use the original name."""

multi_link = """<b>Multi · -i COUNT</b>

Reply to the first link/file:
<code>/leech -i 10 -cv mp4</code>

Selects 10 eligible source messages from the same sender and topic, before the command. DISABLE_MULTI and MULTI_LIMIT apply.
Do not combine with -b or -ac. Failed items can be retried with /bretry BATCH_ID in the same topic."""

bulk = """<b>Bulk · -b [range]</b>

Reply to a message or UTF-8 .txt file (up to 4 MiB), one link per line.

<code>/leech -b</code> — all links
<code>/leech -b :10</code> — first 10
<code>/leech -b 10</code> — skip first 10
<code>/leech -b 5:10</code> — links 6–10
<code>/leech -b -cv mp4</code> — apply MP4 conversion to all

Indexes start at 0; end is exclusive; blank lines are ignored. Exact duplicate lines are skipped. Per-line flags are supported; command-wide options are applied to every item. Avoid specifying conflicting values for the same flag.

DISABLE_BULK and BULK_LIMIT apply before duplicate removal. Do not combine with -i or -ac. Retry failed items with /bretry BATCH_ID."""

same_dir = """<b>Same Directory · -m</b>

<code>/leech LINK -m Collection</code>
<code>/leech -i 3 -m Collection</code>
<code>/leech -b -m Collection</code>

Group downloaded files into a named directory, including items in a batch. Separate bulk lines may use different folder names. Items grouped in the same folder should have the same destination and compatible processing options; keep enough disk space."""

thumb = """<b>Thumbnail · -t</b>

<code>/leech LINK -t IMAGE_URL</code>
<code>/leech LINK -t TELEGRAM_MESSAGE_LINK</code>
<code>/leech LINK -t none</code>

Use a custom thumbnail from an image URL or Telegram photo/document, or disable the custom thumbnail for this task."""

split_size = """<b>Split Size · -sp</b>

<code>/leech LINK -sp 500mb</code>
<code>/leech LINK -sp 2gb</code>
<code>/leech LINK -sp 4000000000</code>

Set the desired split size in MB, GB or bytes, capped by the active upload session's maximum. Media splitting may require additional temporary storage."""

upload = """<b>Upload Destination · -up</b>

Telegram:
<code>/leech LINK -up pm</code> — private message
<code>/leech LINK -up @channel</code>
<code>/leech LINK -up -1001234567890|42</code> — topic
Prefixes: b: (bot), u: (user), h: (hybrid), e.g. <code>-up b:pm</code>.

Cloud:
<code>/mirror LINK -up gd</code> — default Drive
<code>/mirror LINK -up rc</code> — default Rclone
<code>/mirror LINK -up gdl</code> — select Drive
<code>/mirror LINK -up rcl</code> — select Rclone
<code>/mirror LINK -up remote:folder</code>
<code>/mirror LINK -up DRIVE_ID</code>

Dump enforcement, permissions and session configuration still apply. Auto Cycle leech uses AUTO_CYCLE_DUMP_CHAT instead of -up."""

user_download = """<b>Cloud Credentials</b>

Choose the configured credentials for Drive sources/destinations:
<code>tp:DRIVE_ID</code> — owner token
<code>sa:DRIVE_ID</code> — service account
<code>mtp:DRIVE_ID</code> — user's uploaded token
<code>mrcc:remote:folder</code> — user's Rclone config

Example: <code>/mirror mtp:DRIVE_LINK -up mrcc:remote:folder</code>
Credentials must exist and be authorized. Do not post tokens or passwords in chats."""

rcf = """<b>Rclone Flags · -rcf</b>

<code>/mirror LINK -up remote:folder -rcf --buffer-size:8M|--transfers:2</code>

Separate flags with |; use key:value for flags with values. For Rclone operations only. Exclusion rules still apply. Large buffers and more transfers can increase RAM.
<a href="https://rclone.org/flags/">Rclone flag reference</a>"""

rlone_dl = """<b>Rclone Download</b>

<code>/leech remote:folder/file.mp4</code>
<code>/leech rcl</code> — choose a remote/path
<code>/leech mrcc:remote:folder</code> — use your uploaded Rclone config

Rclone paths are treated as sources."""

extract_zip = """<b>Extract / Compress · -e / -z</b>

<code>/leech LINK -e</code> — extract
<code>/leech LINK -e password</code> — extract with password
<code>/leech LINK -z</code> — create ZIP
<code>/leech LINK -z password</code> — password-protected ZIP
<code>/leech LINK -e -z</code> — extract first, then ZIP

May need substantial temporary storage. Not supported by Auto Cycle."""

join = """<b>Join Parts · -j</b>

<code>/leech LINK -j</code>
<code>/leech -i 3 -j -m Collection</code>
<code>/leech -b -j -m Collection</code>

Join supported split-file parts before extraction/compression. Use the same folder when parts arrive separately. Not supported by Auto Cycle."""

tg_links = """<b>Telegram Sources</b>

<code>/leech https://t.me/channel/123</code>
<code>/leech https://t.me/c/1234567890/123</code>
<code>/leech tg://openmessage?user_id=123&amp;message_id=42</code>

The bot/user session must have access. A message range, e.g. <code>https://t.me/channel/100-150</code>, can be replied to with the command for a multi-item task. Batch limits apply."""

sample_video = """<b>Sample Video · -sv</b>

<code>/leech LINK -sv</code> — 60s sample, 4s parts
<code>/leech LINK -sv 30:3</code> — 30s sample, 3s parts

Create a preview from portions of each video. Uses FFmpeg and additional CPU, RAM and disk space."""

screenshot = """<b>Screenshots · -ss</b>

<code>/leech LINK -ss</code> — 10 screenshots
<code>/leech LINK -ss 5</code> — 5 screenshots

MAX_SCREENSHOTS limits the count. These are separate generated screenshots, not a thumbnail grid."""

seed = """<b>Torrent Seeding · -d</b>

<code>/qbleech MAGNET -d</code>
<code>/qbleech MAGNET -d 1</code> — ratio
<code>/qbleech MAGNET -d :30</code> — minutes
<code>/qbleech MAGNET -d 1:30</code> — ratio and time

Requires DISABLE_SEED=False and a supported torrent engine. Keeps torrent data for seeding. Not supported by Auto Cycle."""

zip_arg = """<b>ZIP · -z</b>

<code>/ytdlleech LINK -z</code>
<code>/ytdlleech LINK -z password</code>

Compress downloaded files into ZIP, optionally password-protected. Requires additional disk space."""

qual = """<b>Quality Selection · -s</b>

<code>/ytdlleech LINK -s</code>

Show the quality selector for this task instead of using a saved format preference."""

yt_opt = """<b>yt-dlp Options · -opt</b>

Pass a Python dictionary literal, not colon-separated CLI options.
<code>/ytdlleech LINK -opt {"format":"best"}</code>
<code>/ytdlleech LINK -opt {"format":"bestvideo[height&lt;=720]+bestaudio/best[height&lt;=720]"}</code>
<code>/ytdlleech LINK -opt {"writesubtitles":True}</code>

Use valid Python literal values: True, False, None, strings, numbers, lists and dictionaries. Invalid options may fall back to configured defaults. Use -s for manual quality selection.
<a href="https://github.com/yt-dlp/yt-dlp">yt-dlp reference</a>"""

convert_media = """<b>Convert Media · -cv / -ca</b>

<code>/leech LINK -cv mp4</code> — convert all non-MP4 videos to MP4 (remux first)
<code>/leech LINK -cv mp4 + mkv mov</code> — only MKV/MOV
<code>/leech LINK -cv mp4 - webm flv</code> — except WEBM/FLV
<code>/leech LINK -ca mp3</code> — convert audio
<code>/leech LINK -ca mp3 + flac ogg</code> — only FLAC/OGG

-cv tries stream copy first. MP4 re-encoding is optional (FFMPEG_MP4_REENCODE; personal override in /usetting > FF Media Settings). Fast mode remuxes only and keeps the original if unsupported. Smart mode automatically repairs incompatible codecs for every input video format: incompatible audio is encoded to AAC and incompatible or known legacy video to H.264 using the configurable FFMPEG_VIDEO_PRESET (superfast by default; ultrafast for speed). Video encoding/decoding defaults to 4/2 threads, tunable via FFMPEG_VIDEO_ENCODER_THREADS and FFMPEG_VIDEO_DECODER_THREADS, limited by detected CPU capacity. Audio-only conversion and filters remain single-threaded. No extra settings are required. Other target containers remain remux-only. Failed conversions retain the original; supported tracks are copied. DVD navigation packets are omitted when necessary for MP4; other unsupported tracks cause the original to be retained. MP4 alone does not guarantee playback. -ca may encode audio. Use -cv with Auto Cycle; -ca is not supported there."""

force_start = """<b>Queue Priority · -f / -fd / -fu</b>

<code>/leech LINK -f</code> — both stages
<code>/leech LINK -fd</code> — download only
<code>/leech LINK -fu</code> — upload only

Existing task: <code>/fs GID</code>, <code>/fs fd GID</code> or <code>/fs fu GID</code>.

Queue limits still apply. QUEUE_FCFS disables priority overrides. Auto Cycle does not accept these flags."""

gdrive = """<b>Google Drive</b>

<code>/clone DRIVE_LINK -up DRIVE_ID</code>
<code>/clone DRIVE_LINK -up gdl</code>
<code>/clone tp:DRIVE_LINK -up sa:DRIVE_ID</code>

gd uses the configured default Drive destination; gdl opens destination selection. Prefixes tp:, sa: and mtp: select owner token, service account and user token respectively. Credentials must be configured."""

rclone_cl = """<b>Rclone Clone · -sync</b>

<code>/clone remote:source -up remote:destination</code>
<code>/clone remote:source -up remote:destination -rcf --buffer-size:8M</code>
<code>/clone remote:source -up remote:destination -sync</code>

Normal clone copies. <b>Warning:</b> sync may delete destination files that are absent from the source. Only use -sync when you intend this. Rclone options and user config prefix mrcc: are supported."""

name_swap = r"""<b>Name Substitution · -ns</b>

Format: pattern:replacement:count:flag
<code>/leech LINK -ns old:new</code>
<code>/leech LINK -ns sample:</code> — remove sample
<code>/leech LINK -ns old:new:1</code> — first occurrence
<code>/leech LINK -ns old:new:0:I</code> — ignore case
<code>/leech LINK -ns old:new|abc:xyz</code> — multiple rules

Regex patterns are supported; count 0 means all matches. Default matching is case-sensitive. Do not put spaces around rule separators. Changes the filename stem, not its extension. Not a download exclusion flag."""

transmission = """<b>Upload Session · -bt / -ut / -hl</b>

<code>/leech LINK -bt</code> — bot session
<code>/leech LINK -ut</code> — user session
<code>/leech LINK -hl</code> — hybrid, based on file size

User/hybrid modes require an eligible Premium user session and chat access. Usually up to 2 GB via bot and up to 4 GB via Premium user; configured split sizes still apply. Hybrid does not combine sessions to upload a single file faster."""

thumbnail_layout = """<b>Thumbnail Grid · -tl</b>

<code>/leech LINK -tl 3x3</code>

Generate a video thumbnail with three rows and three columns of frames. Not a photo album."""

leech_as = """<b>Upload Type · -doc / -med</b>

<code>/leech LINK -doc</code> — original documents/files
<code>/leech LINK -med</code> — prefer playable videos, photos and audio

Media upload may fall back to a document when required. Photos may be repaired/resized for Telegram if needed. PHOTO_ALBUM_SIZE=2–10 groups compatible photos; 0 disables automatic photo albums. This setting is independent of MEDIA_GROUP. -doc preserves original file delivery."""

ffmpeg_cmds = """<b>Custom FFmpeg · -ff</b>

<code>/leech LINK -ff preset_name</code>
<code>/leech LINK -ff ["-i mltb.mkv -map 0 -c copy mltb.mp4"]</code>

Use a configured FFMPEG_CMDS preset or list of command strings without the leading ffmpeg executable. mltb.mkv selects MKV inputs, mltb.video selects videos and mltb.audio selects audio. The output mltb.extension sets the output type.

The internal -del option requests original-file removal after successful processing. Custom encoding can consume CPU, RAM and disk. Prefer -cv for light remuxing. Requires DISABLE_FF_MODE=False; not supported by Auto Cycle."""

metadata = r"""<b>Metadata · -meta</b>

<code>/leech LINK -meta title=My Video|artist=My Channel</code>
<code>/leech LINK -meta title={basename}|year={year}</code>

Separate key=value pairs with |; escape a literal pipe with \|.
Variables: {filename}, {basename}, {extension}, {audiolang}, {sublang}, {year}.
Per-stream metadata can be configured in User Settings → FFmpeg Settings. Not supported by Auto Cycle."""

seedr_arg = """<b>Seedr · -sd / -seedr</b>

<code>/leech MAGNET -sd</code>
<code>/mirror MAGNET -seedr</code>

Use Seedr for torrent downloading. Requires DISABLE_SEEDR=False and configured Seedr credentials. Not compatible with Auto Cycle."""

youtube_upload = """<b>YouTube Upload · -yt</b>

<code>/mirror LINK -yt</code>

Upload the downloaded video to YouTube instead of the usual destination. Requires a valid YouTube OAuth token. This is not the /ytdl download command."""

dl_auth = """<b>HTTP Basic Authentication · -au / -ap</b>

<code>/leech LINK -au username -ap password</code>

For direct URLs requiring HTTP Basic authentication. Never post actual credentials in shared chats; command logging may expose them."""

headers = """<b>HTTP Header · -h</b>

<code>/leech LINK -h Referer: https://example.com</code>

Send a custom HTTP header for a supported direct-link download. Never post private authorization tokens in shared chats."""

select_files = """<b>File Selection · -s</b>

<code>/qbleech MAGNET -s</code>
<code>/leech MAGNET -s</code>
<code>/nzbleech LINK -s</code>

Open Select Files to search, filter, select folders, choose a file range or fit a GB budget. Save your selection, then press Done Selecting in Telegram. The bot validates storage, priorities and queue admission before downloading. The link expires after one hour; use /select GID to reopen. Requires BASE_URL. NZB deselection is permanent after confirmation. Not compatible with -ac or -fl."""

YT_HELP_DICT = {
    "main": yt,
    "Quality": qual,
    "Options": yt_opt,
    "Multi-Link": multi_link,
    "Bulk": bulk,
    "Convert-Media": convert_media,
    "New-Name": new_name,
    "Same-Directory": same_dir,
    "Leech-Type": leech_as,
    "TG-Transmission": transmission,
    "Upload-Destination": upload,
    "Split-Size": split_size,
    "Thumb": thumb,
    "Thumb-Layout": thumbnail_layout,
    "Screenshot": screenshot,
    "Sample-Video": sample_video,
    "Zip": zip_arg,
    "Force-Start": force_start,
    "Name-Swap": name_swap,
    "Metadata": metadata,
    "FFmpeg-Cmds": ffmpeg_cmds,
    "Rclone-Flags": rcf,
}

MIRROR_HELP_DICT = {
    "main": mirror,
    "Auto-Cycle": auto_cycle,
    "File-Limit": file_limit,
    "Bulk": bulk,
    "Multi-Link": multi_link,
    "Select-Files": select_files,
    "Convert-Media": convert_media,
    "Leech-Type": leech_as,
    "TG-Transmission": transmission,
    "Upload-Destination": upload,
    "New-Name": new_name,
    "Same-Directory": same_dir,
    "Split-Size": split_size,
    "Thumb": thumb,
    "Thumb-Layout": thumbnail_layout,
    "Screenshot": screenshot,
    "Sample-Video": sample_video,
    "Extract/Zip": extract_zip,
    "Join": join,
    "Force-Start": force_start,
    "Torrent-Seed": seed,
    "Name-Swap": name_swap,
    "Metadata": metadata,
    "FFmpeg-Cmds": ffmpeg_cmds,
    "Seedr-DL": seedr_arg,
    "YouTube-Upload": youtube_upload,
    "DL-Auth": dl_auth,
    "Headers": headers,
    "Rclone-Flags": rcf,
    "Rclone-DL": rlone_dl,
    "Tg-Links": tg_links,
    "User-Download": user_download,
}

CLONE_HELP_DICT = {
    "main": clone,
    "Multi-Link": multi_link,
    "Bulk": bulk,
    "New-Name": new_name,
    "Upload-Destination": upload,
    "Gdrive": gdrive,
    "Rclone": rclone_cl,
    "Rclone-Flags": rcf,
}

# Shared task pages use examples appropriate for their own command family.
for _key, _value in tuple(YT_HELP_DICT.items()):
    YT_HELP_DICT[_key] = _value.replace("/leech ", "/ytdlleech ").replace("/mirror ", "/ytdl ")
YT_HELP_DICT["New-Name"] = """<b>Rename · -n</b>

<code>/ytdlleech LINK -n My Video</code>

Choose a custom filename without the file extension."""

CLONE_HELP_DICT["Multi-Link"] = multi_link.replace(
    "/leech -i 10 -cv mp4", "/clone -i 10"
)
CLONE_HELP_DICT["Bulk"] = bulk.replace("/leech ", "/clone ").replace(
    "<code>/clone -b -cv mp4</code> — apply MP4 conversion to all\n", ""
)
CLONE_HELP_DICT["New-Name"] = """<b>Clone Name · -n</b>

<code>/clone remote:source_folder -up remote:destination -n New Folder</code>

Rclone folder cloning can use a custom destination folder name. Google Drive clone and individual Rclone files retain their original names."""
CLONE_HELP_DICT["Upload-Destination"] = """<b>Clone Destination · -up</b>

<code>/clone DRIVE_LINK -up DRIVE_ID</code>
<code>/clone DRIVE_LINK -up gdl</code>
<code>/clone remote:source -up remote:destination</code>
<code>/clone remote:source -up rcl</code>

gd/rc use configured cloud defaults. gdl/rcl open cloud destination selection. Telegram upload destinations are not supported by /clone."""
CLONE_HELP_DICT["Rclone-Flags"] = rcf.replace(
    "/mirror LINK -up", "/clone remote:source -up"
)

RSS_HELP_MESSAGE = """<b>RSS Subscription Flags</b>

Enter a title and feed URL in the RSS subscription menu.
<code>Videos RSS_URL -c qbleech -cv mp4 -inf 1080p or 720p|mkv or mp4 -exf sample or trailer -stv true</code>

-c: command and its supported task flags (the link is inserted automatically)
-inf: require matching words; | joins required groups, " or " joins alternatives
-exf: skip titles matching ANY excluded word
-stv true: case-insensitive; false: case-sensitive

Filters operate on RSS item titles, not downloaded files. Spaces in filter terms are significant. For editing an existing feed, use its title and the options to change; none clears the inclusion/exclusion filters.
"""

OTHER_HELP_DICT = {
    "main": "<b>Other Commands</b>\n\nChoose a command for its options and examples.",
    "RSS": RSS_HELP_MESSAGE,
    "Search-Filters": """<b>Rclone Search · /list</b>

<code>/list video --type mp4 --min 500MB --max 5GB --date 7d</code>

--type: file extension
--min / --max: size with unit B, KB, MB, GB or TB
--date: modified within the given period (d, w, m, y)
These filters apply to Rclone searches.""",
    "Broadcast": """<b>Broadcast · /broadcast</b>

Reply to a message: <code>/bc -f -q</code>
-f / -forward: forward with source attribution
-q / -quiet: send silently
-e / -edit: reply to replacement message with <code>/bc BROADCAST_ID -e</code>
-d / -delete: <code>/bc BROADCAST_ID -d</code>

Admin command; requires MongoDB. Editing/deleting tracked broadcasts is limited to the current runtime. Forwarded messages cannot be edited.""",
    "Drive-Cleanup": """<b>Drive Cleanup · /gdclean</b>

<code>/gdclean DRIVE_LINK</code>
<code>/gdclean -gc Category_Name</code>
<code>/gdclean -gc Category_Name -all</code>

-gc selects a category. -all and -purge are destructive aliases; full purge requires SUDO permission. Verify the destination before confirming deletion.""",
    "Task-Control": """<b>Task Control</b>

<code>/status</code> — all active tasks
<code>/status me</code> — your tasks
<code>/status USER_ID</code> — filter by user
<code>/cancel GID</code> — cancel task
<code>/cancelall</code> — task cancellation menu
<code>/select GID</code> — select supported download files
<code>/fs GID</code> — prioritize task (limits apply)
<code>/fs fd GID</code> / <code>/fs fu GID</code> — stage priority
<code>/bretry BATCH_ID</code> — retry failed items in the same topic

Task ownership, permissions and queue rules apply.""",
}

CONFIG_HELP_DICT = {
    "main": "<b>Settings &amp; Features</b>\n\nThese are settings, not additional command flags. Use /usetting or /bsetting where permitted.",
    "Photo-Albums": """<b>Photo Albums</b>

PHOTO_ALBUM_SIZE=0 — disable automatic albums
PHOTO_ALBUM_SIZE=2–10 — group photos in batches of that size

Independent of MEDIA_GROUP. Use -med for media delivery, -doc for original documents. Oversized/invalid photos may be resized/repaired, or sent as documents if needed. PHOTO_ALBUM_SIZE=0 sends photos individually in media mode (subject to existing upload rules).""",
    "File-Filters": r"""<b>Download / Upload Filters</b>

EXCLUDED_EXTENSIONS — e.g. nfo txt
FILE_BLACKLIST_KEYWORDS — words separated by spaces or commas
FILE_BLACKLIST_REGEX — one regex per line, case insensitive, e.g. <code>^sample\.mp4$</code>
EXCLUDE_BEFORE_DOWNLOAD=True — skip matching files before downloading when the engine exposes filenames; upload cleanup still applies.

Global rules remain active. Archive contents may be filtered only after extraction. Torrent piece boundaries can still require some excluded data. Up to 32 regex patterns, 512 characters per pattern.""",
    "Queues": """<b>Queue Settings</b>

QUEUE_DOWNLOAD / QUEUE_UPLOAD — separate stage limits
QUEUE_ALL — combined limit, overrides separate limits when positive
0 — no limit for that setting
QUEUE_FCFS=True — first-come, first-served stage order and no priority overrides

Auto Cycle shares the normal download/upload queue between batches. Priority flags cannot bypass the limits.""",
    "Batch-Limits": """<b>Bulk / Multi Settings</b>

DISABLE_BULK / DISABLE_MULTI — enable or disable modes
BULK_LIMIT / MULTI_LIMIT — item count limit (0 removes count cap)
Batches remain in their originating topic. Exact duplicate bulk lines are skipped; failed items can be retried with /bretry BATCH_ID.""",
    "Auto-Cycle": auto_cycle,
    "File-Limit": file_limit,
    "Dumps-Resume": """<b>Dumps, Logging &amp; Recovery</b>

LEECH_DUMP_CHAT — ordinary leech destination
AUTO_CYCLE_DUMP_CHAT — Auto Cycle destination (required)
LINKS_LOG_ID — submitted source logging destination
Use chat|topic for a specific topic.
ENFORCE_GLOBAL_DUMP controls destination overrides.

DELETE_LINKS=True — delete source commands after successful completion, subject to message permissions and available message history.
INCOMPLETE_TASK_RESUME=True with MongoDB — attempt to resume supported incomplete normal tasks. Auto Cycle persists its own batch/file state in MongoDB. Recovery is not a guarantee of resuming every byte after an ephemeral disk reset.""",
    "Low-RAM": """<b>Low RAM Tips</b>

Prefer -cv mp4 for remux-first conversion. Disable the MP4 video fallback if CPU/RAM is tight. Avoid unnecessary -sv, -ss, custom encoding, extraction or large ZIP tasks. Keep queues and FFmpeg concurrency bounded. Use -ac for large torrents to reduce disk usage, not to increase upload speed. Photo albums use the configured bounded group size.""",
}

REFERENCE_HELP_DICT = {
    "main": "<b>Command Reference</b>\n\nSelect a group. Availability depends on bot settings and permissions.",
    "Downloads": """<b>Download / Upload</b>
/mirror /m — cloud mirror
/leech /l — Telegram leech
/qbmirror /qm · /qbleech /ql — torrents
/jdmirror /jm · /jdleech /jl — JDownloader
/nzbmirror /nm · /nzbleech /nl — SABnzbd
/ytdl /y · /ytdlleech /yl — yt-dlp
/clone /cl — cloud clone
/uphoster /up — direct-link hosts
/seedrlink /slink /srlink — Seedr direct links
/seedrclean /sclean /seedrdel — Seedr cleanup""",
    "Tasks": """<b>Tasks &amp; Utilities</b>
/status /s /statusall — task status
/cancel /c · /cancelall /call — cancel tasks
/forcestart /fs — prioritize queued tasks
/select /sel — file selection
/bretry — retry failed batch items
/mediainfo /mi — media information
/ping — bot response latency
/stats /st — system information
/speedtest /stest — server network speed (SUDO)
/rss — RSS menu
/imdb — title information
/help /h — help menu""",
    "Cloud-Search": """<b>Cloud &amp; Search</b>
/list — Drive/Rclone search
/count — Drive file/folder count
/del — Drive delete
/gdclean /gdc — Drive cleanup
/search — torrent search
/nzbsearch /ns — NZB search
/rcrefreshindex — refresh Rclone index
/recent — recent searches
/latest — recent Rclone uploads
/rclstorage — Rclone storage
/rcldelete — Rclone deletion""",
    "Admin": """<b>Settings &amp; Administration</b>
/usetting /us — user settings
/bsetting /bs — bot settings
/users — user information
/authorize /a · /unauthorize /ua — authorization
/addsudo /as · /rmsudo /rs — SUDO access
/restart /r /restartall — restart
/restartses /rses — restart sessions
/broadcast /bc — broadcast
/log — logs
/shell · /exec · /aexec · /clearlocals — owner tools
/plugins — plugin management
/login — login when enabled

Commands are subject to their existing authorization checks.""",
}

HELP_SECTIONS = {
    "mirror": MIRROR_HELP_DICT,
    "yt": YT_HELP_DICT,
    "clone": CLONE_HELP_DICT,
    "other": OTHER_HELP_DICT,
    "config": CONFIG_HELP_DICT,
    "reference": REFERENCE_HELP_DICT,
}

HELP_SECTION_LABELS = {
    "mirror": "Mirror / Leech",
    "yt": "yt-dlp",
    "clone": "Cloud Clone",
    "other": "Other Commands",
    "config": "Settings & Features",
    "reference": "Command Reference",
}

# Stable topic IDs stay separate from the visible button labels.
HELP_TOPIC_LABELS = {
    "Auto-Cycle": "Auto Cycle (-ac)",
    "File-Limit": "File Limit (-fl)",
    "Bulk": "Bulk (-b)",
    "Multi-Link": "Multi (-i)",
    "Select-Files": "Select Files (-s)",
    "Quality": "Quality (-s)",
    "Options": "Options (-opt)",
    "Convert-Media": "Remux / Audio",
    "Leech-Type": "Media / Document",
    "TG-Transmission": "Upload Session",
    "Upload-Destination": "Destination (-up)",
    "New-Name": "Rename (-n)",
    "Same-Directory": "Folder (-m)",
    "Split-Size": "Split (-sp)",
    "Thumb": "Thumbnail (-t)",
    "Thumb-Layout": "Thumb Grid (-tl)",
    "Screenshot": "Screenshots (-ss)",
    "Sample-Video": "Sample (-sv)",
    "Extract/Zip": "Extract / ZIP",
    "Join": "Join (-j)",
    "Force-Start": "Queue Priority",
    "Torrent-Seed": "Seed (-d)",
    "Name-Swap": "Name Swap (-ns)",
    "Metadata": "Metadata (-meta)",
    "FFmpeg-Cmds": "FFmpeg (-ff)",
    "Seedr-DL": "Seedr (-sd)",
    "YouTube-Upload": "YouTube (-yt)",
    "DL-Auth": "HTTP Auth",
    "Headers": "HTTP Header (-h)",
    "Rclone-Flags": "Rclone (-rcf)",
    "Rclone-DL": "Rclone Source",
    "Tg-Links": "Telegram Links",
    "User-Download": "Cloud Credentials",
    "Rclone": "Rclone / Sync",
    "Zip": "ZIP (-z)",
}


PASSWORD_ERROR_MESSAGE = """
<b>This link requires a password!</b>
- Insert <b>::</b> after the link and write the password after the sign.

<b>Example:</b> link::my password
"""


def get_bot_commands():
    static_commands = {
        "Mirror": "[link/file] Mirror to Upload Destination",
        "QbMirror": "[magnet/torrent] Mirror to Upload Destination using qbit",
        "SeedrLink": "[magnet] Get direct Seedr HTTP download links",
        "Ytdl": "[link] Mirror YouTube, m3u8, Social Media and yt-dlp supported urls",
        "UpHoster": "[link/file] Upload to DDL Servers",
        "Leech": "[link/file] Leech files to Upload to Telegram",
        "QbLeech": "[magnet/torrent] Leech files to Upload to Telegram using qbit",
        "YtdlLeech": "[link] Leech YouTube, m3u8, Social Media and yt-dlp supported urls",
        "Clone": "[link] Clone files/folders to GDrive",
        "UserSet": "User personal settings",
        "BatchRetry": "[batch ID] Retry failed items in this topic",
        "ForceStart": "[gid/reply] Prioritize a queued task",
        "Count": "[link] Count no. of files/folders in GDrive",
        "List": "[query] Search any Text which is available in GDrive or Rclone Remotes",
        "RcRefreshIndex": "[SUDO] Refresh Rclone Remote Index",
        "Recent": "Get recent files/folders from Rclone Remotes",
        "Latest": "Get latest files/folders from Rclone Remotes",
        "RclStorage": "Get rclone storage info",
        "RclDelete": "[query] Delete files/folders from rclone",
        "Search": "[query] Search torrents via Qbit Plugins",
        "MediaInfo": "[reply/link] Get MediaInfo of the Target Media",
        "Select": "[gid/reply] Select files for NZB, Aria2, Qbit Tasks",
        "Ping": "Ping Bot to test Response Speed",
        "Status": "[id/me] Tasks Status of Bot",
        "Stats": "Bot, OS, Repo & System full Statistics",
        "SpeedTest": "[SUDO] Test server download, upload and HTTPS latency",
        "Rss": "User RSS Management Settings",
        "IMDB": "[query] or ttxxxxxx Get IMDB info",
        "CancelAll": "Cancel all Tasks on the Bot",
        "Help": "Detailed help usage of the WZ Bot",
        "BotSet": "[SUDO] Bot Management Settings",
        "Log": "[SUDO] Get Bot Logs for Internal Working",
        "Restart": "[SUDO] Reboot bot",
        "RestartSessions": "[SUDO] Reboot User Sessions",
    }

    return static_commands


BOT_COMMANDS = get_bot_commands()


def get_help_string():
    return render_help(HELP_HOME)


help_string = get_help_string()
