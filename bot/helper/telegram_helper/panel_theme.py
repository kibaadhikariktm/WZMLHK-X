"""Presentation-only themes for bot-owned panels.

Never rewrite commands, hyperlinks, file captions or arbitrary user text.
The old heading is a private template marker, consumed at the send boundary.
"""
import re

PANEL_PREFIX = "<b>[ MONARCH // CLOUD ]</b>\n"
THEMES = {"ghost": "Ghost Protocol", "black_ops": "Black Ops"}
DEFAULT_THEME = "ghost"
_SMALL = str.maketrans(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "ᴀʙᴄᴅᴇғɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢ" * 2,
)
# Match complete existing entities before touching any bold span inside them.
_PROTECTED = re.compile(r"<(?P<tag>a|code|pre|blockquote)\b[^>]*>.*?</(?P=tag)>", re.I | re.S)
_SPANS = re.compile(r"<b>([^<>\n]*)</b>")
_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9 /_.&;()\-]{0,54}:?\Z|Σ\Z")
_METRIC_LABELS = {"SIZE", "RUN", "FILES", "FAILED FILES", "DATA", "ETA", "FREE",
                  "UP", "CPU", "RAM", "BATCH", "SEEDS", "LEECHERS", "PAGE", "STEP",
                  "TASKS", "DATE", "TIME", "DELETED", "FAILED", "TOTAL VIDEOS", "Σ"}


def normalize_theme(value):
    value = str(value).strip().lower()
    return value if value in THEMES else DEFAULT_THEME


def theme_label(label, theme, *, heading=False):
    """Style only caller-owned labels, not dynamic values."""
    if normalize_theme(theme) == "black_ops":
        return f"<code>{_case_text(label, str.upper)}</code>" + ("" if heading or label.endswith(":") else " ::")
    # Preserve HTML entities (e.g. &amp;) rather than corrupting their names.
    return "// " + _small_caps(label) if heading else _small_caps(label)


def _case_text(text, transform):
    return re.sub(r"&(?:#[0-9]+|#x[0-9a-fA-F]+|[A-Za-z]+);|[^&]+|&",
                  lambda m: m.group() if m.group().startswith("&") and m.group().endswith(";")
                  else transform(m.group()), text)


def _small_caps(text):
    return _case_text(text, lambda value: value.translate(_SMALL))


def _format_line(line, theme, heading=False):
    def convert(match):
        label = match[1]
        before = line[:match.start()]
        at_label = bool(re.search(r"(?:^[├└]\s*| · | │ | \| )$", before)) or (not before.strip() and label.endswith(":"))
        is_heading = heading and not before.strip()
        is_section = before.strip() in ("//", "⚙", "⚙️") and _LABEL.fullmatch(label)
        if (at_label or is_heading or is_section) and _LABEL.fullmatch(label):
            # For dynamic headings containing lowercase words, keep exact case/text
            # unless the heading is known to be static or fully uppercase.
            if is_heading and not (re.sub(r"&[A-Za-z]+;", "", label).isupper() or label in {
                "Help", "Restarted Successfully!", "Bot Restarted!", "Server Speed Test",
                "Drive Purge Completed", "Drive Cleaned", "Drive Clean Error", "Task Checks :",
                "Task Cancelled", "Session Expired"
            }):
                return label
            return theme_label(label, theme, heading=is_heading or is_section)
        # Dynamic names and free-form text keep their spelling and regular size.
        if is_heading and label in ("Restarted Successfully!", "Bot Restarted!"):
            return ("<code>" + label.upper() + "</code>" if theme == "black_ops"
                    else "// " + _small_caps(label))
        if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?%", label):
            return f"<code>{label}</code>"
        return label
    # Convert numeric metrics after original known labels, not URLs, hashtags or commands.
    def metric(match):
        label = match[1].strip().rstrip(":").upper()
        if label not in _METRIC_LABELS:
            return match[0]
        value = match[3].rstrip()
        return f"<b>{match[1]}</b>{match[2]}<code>{value}</code>" + match[3][len(value):]
    # A numeric field must terminate at a separator or the end of the line.
    # Letters are allowed for durations/units, but not external links.
    line = re.sub(r"<b>([^<>\n]+)</b>(\s+)([0-9][0-9.,% /A-Za-z\[\]:-]{0,64})(?=\s*(?:$|·|│|\|))",
                  metric, line)
    return _SPANS.sub(convert, line)


def render_panel(text, theme=DEFAULT_THEME, *, status=False, fragment=False):
    """Style a marked bot panel, or an explicit status fragment.

    Already-rendered messages and unmarked user/plain messages pass through.
    """
    if not isinstance(text, str):
        return text
    marked = text.startswith(PANEL_PREFIX)
    if not marked and not fragment:
        return text
    theme = normalize_theme(theme)
    body = text[len(PANEL_PREFIX):] if marked else text
    if marked and status:
        if theme == "black_ops":
            body = re.sub(r"^<code>DL (\d+) · UL (\d+) · Q (\d+)</code>",
                          r"<code>:: DL_\1 / UL_\2 / Q_\3</code>", body)
        else:
            body = re.sub(r"^<code>DL (\d+) · UL (\d+) · Q (\d+)</code>",
                          r"<code>DL \1 ┆ UL \2 ┆ Q \3</code>", body)
    if (status or fragment) and theme == "black_ops":
        body = re.sub(r"(?m)^(├ <code>(?:CPU|RAM))  (?=[▰▱])", r"\1 :: ", body)
    # Unwrap the legacy Task By bold container without changing its link.
    body = re.sub(r"(?m)^([├└] )<b>Task By (.*?</a>)</b>",
                  lambda m: m[1] + "<b>Task By</b> " + m[2], body)
    # Shield complete existing HTML entities/links before line-based formatting.
    # Use private placeholders guaranteed absent from the incoming text.
    marker = "\ue000"
    while marker in body:
        marker += "\ue000"
    protected = []
    def protect(match):
        protected.append(match[0])
        return f"{marker}{len(protected)-1}\ue001"
    body = _PROTECTED.sub(protect, body)
    body = re.sub(r"<b>(<i>[^<>\n]*</i>)</b>", r"\1", body)
    lines = body.split("\n")
    result = []
    for i, line in enumerate(lines):
        # Task names, anchor text and code spans remain exactly as supplied.
        result.append(_format_line(line, theme, heading=marked and i == 0))
    body = "\n".join(result)
    if protected:
        body = re.sub(re.escape(marker) + r"([0-9]+)\ue001",
                      lambda m: protected[int(m[1])], body)
    if marked and status:
        logo = "<code>// M O N A R C H</code>" if theme == "ghost" else "<code>⟦ MONARCH.CLOUD ⟧</code>"
        return logo + "\n" + body
    return body


def themed_message(text):
    # Import lazily: the pure renderer also runs in offline tests.
    from ...core.config_manager import Config
    theme = getattr(Config, "BOT_THEME", DEFAULT_THEME)
    if not isinstance(text, str):
        return text
    if text.startswith(PANEL_PREFIX):
        return render_panel(text, theme)
    # Legacy unbranded notices can still use oversized bold text. Compact only
    # their HTML emphasis; preserve plain messages, protected links and code.
    if "<b>" in text:
        if text.startswith(("<b>Task Cancelled</b>", "<b>Session Expired</b>")):
            return render_panel(PANEL_PREFIX + text, theme)
        return render_panel(text, theme, fragment=True)
    return text


def markdown_label(label, theme):
    """For bot-owned labels in the separate Markdown rclone search renderer."""
    return _small_caps(label) if normalize_theme(theme) == "ghost" else "`" + label.upper() + "`"
