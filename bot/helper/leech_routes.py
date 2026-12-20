"""Resolve normal leech destinations for both batch admission and individual tasks."""
from ..core.config_manager import Config, auto_cycle_dump


def upload_path(value, prefs):
    paths = prefs.get("UPLOAD_PATHS", Config.UPLOAD_PATHS) or {}
    return paths.get(value, value)


async def destination(client, value):
    raw = str(value).strip()
    if raw.startswith(("b:", "u:", "h:")):
        raw = raw[2:]
    chat, _, thread = raw.partition("|")
    if chat.startswith("@"):
        chat = str((await client.get_chat(chat)).id)
    if chat.removeprefix("-").isdecimal():
        chat = int(chat)
    return chat, int(thread) if thread.isdecimal() else thread or None


async def normal_dumps(client, prefs, requested, chat, thread):
    """Keep transport prefixes intact for the actual uploader."""
    default = Config.LEECH_DUMP_CHAT
    personal = prefs.get("LEECH_DUMP_CHAT")
    if Config.ENFORCE_GLOBAL_DUMP and default:
        primary, extra = default, requested or personal
    elif requested:
        primary, extra = requested, ""
    elif default:
        primary, extra = default, personal
    else:
        primary, extra = personal, ""
    if primary == extra:
        extra = ""

    if not Config.AUTO_CYCLE_DUMP_CHAT:
        return primary, extra
    try:
        reserved = auto_cycle_dump()
    except ValueError:
        # Invalid Auto Cycle settings disable -ac without blocking normal leech.
        return primary, extra

    # Only the admin-configured global dump opts into sharing. An explicit
    # -up, personal override or command in the reserved topic cannot opt in.
    shared = (reserved["chat"], reserved["topic"])
    main = await destination(client, primary) if primary else (chat, thread)
    targets = [main]
    if extra:
        secondary = await destination(client, extra)
        if secondary == main:
            extra = ""
        else:
            targets.append(secondary)
    if any(group == shared[0] and (shared[1] is None or topic == shared[1])
           for group, topic in targets):
        default_key = main if primary == default and default else (
            await destination(client, default) if default else None
        )
        if default_key != shared:
            raise ValueError("This upload destination is reserved for Auto Cycle. "
                             "Check the leech dump, personal destination or -up.")
    return primary, extra
