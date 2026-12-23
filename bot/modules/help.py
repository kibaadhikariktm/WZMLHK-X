"""Stateless, paginated help menus; no download or upload task state."""
from pyrogram.enums import ButtonStyle

from ..helper.ext_utils.bot_utils import COMMAND_USAGE, new_task
from ..helper.ext_utils.help_messages import (
    HELP_HOME,
    HELP_SECTIONS,
    HELP_SECTION_LABELS,
    render_help,
)
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.message_utils import (
    edit_message,
    delete_message,
    send_message,
)


def _home_buttons():
    buttons = ButtonMaker()
    for section, label in HELP_SECTION_LABELS.items():
        buttons.data_button(label, f"help section {section} 0")
    buttons.data_button("Close", "help close", "footer", style=ButtonStyle.DANGER)
    return buttons.build_menu(2)


def _section_page(section, page=0):
    pages = COMMAND_USAGE.get(section)
    if not pages or len(pages) < 2:
        return render_help(HELP_HOME), _home_buttons()
    # Reject malformed/outdated page numbers rather than indexing arbitrary entries.
    if not 0 <= page < len(pages) - 1:
        page = 0
    return render_help(HELP_SECTIONS[section]["main"]), pages[page + 1]


def _topic_page(section, topic, page):
    help_dict = HELP_SECTIONS.get(section, {})
    if topic == "main" or topic not in help_dict:
        return _section_page(section, page)
    buttons = ButtonMaker()
    buttons.data_button("‹ Back", f"help section {section} {page}")
    buttons.data_button("Help Home", "help home", "footer")
    buttons.data_button("Close", "help close", "footer", style=ButtonStyle.DANGER)
    return render_help(help_dict[topic]), buttons.build_menu(1, f_cols=2)


@new_task
async def arg_usage(_, query):
    data = (query.data or "").split()
    await query.answer()
    message = query.message
    if not message or len(data) < 2 or data[0] != "help":
        return

    action = data[1]
    if action == "close":
        # Close only the bot's help panel, never the source link/command.
        return await delete_message(message)
    if action == "home":
        return await edit_message(message, render_help(HELP_HOME), _home_buttons())
    if len(data) != 4:
        return
    try:
        page = int(data[3])
    except (ValueError, OverflowError):
        return

    if action == "section":
        result = _section_page(data[2], page)
    elif action in ("nex", "pre"):
        # Accept callbacks from messages created before this update.
        result = _section_page(data[2], page)
    elif action == "back":
        section = {"m": "mirror", "y": "yt", "c": "clone"}.get(data[2])
        if section is None:
            return
        result = _section_page(section, page)
    elif action in HELP_SECTIONS:
        result = _topic_page(action, data[2], page)
    else:
        return
    await edit_message(message, *result)


@new_task
async def bot_help(_, message):
    parts = (message.text or "").split(maxsplit=1)
    aliases = {
        "leech": "mirror",
        "mirror": "mirror",
        "yt": "yt",
        "ytdl": "yt",
        "clone": "clone",
        "config": "config",
        "settings": "config",
        "other": "other",
        "commands": "reference",
    }
    section = aliases.get(parts[1].strip().lower()) if len(parts) > 1 else None
    if section:
        await send_message(message, *_section_page(section))
    else:
        await send_message(message, render_help(HELP_HOME), _home_buttons())
