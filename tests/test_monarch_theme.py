"""Offline regression checks for the presentation-only Monarch Cloud theme."""
import ast
import html
import io
import re
import runpy
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
NS = types.SimpleNamespace
BRAND = "<b>[ MONARCH // CLOUD ]</b>"
RENDER = runpy.run_path(str(ROOT / "bot/helper/telegram_helper/panel_theme.py"))["render_panel"]


def load_functions(path, names, env):
    tree = ast.parse((ROOT / path).read_text())
    nodes = [n for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
             and n.name in names]
    for node in nodes:
        node.decorator_list = []
    exec(compile(ast.Module(nodes, []), path, "exec"), env)
    return env


class ThemeTests(unittest.IsolatedAsyncioTestCase):
    async def test_link_log_does_not_rewrite_magnets_or_topic(self):
        send = AsyncMock()
        attached = []
        async def send_document(**kw):
            attached.append((kw["document"].read(), kw["caption"], kw["message_thread_id"]))
        env = load_functions("bot/helper/listeners/task_listener.py", {"_send_links_log"},
                              dict(escape=html.escape, send_message=send, BytesIO=io.BytesIO, themed_message=RENDER,
                                   TgClient=NS(bot=NS(send_document=send_document))))
        source = "magnet:?xt=urn:btih:" + "a"*40 + "&dn=Test%20%5Bfile%5D&tr=udp://example.org:80/announce"
        task = NS(user=NS(username="example"), user_id=123,
                  message=NS(link="https://t.me/c/111/22/333"), original_source=source)
        render = env["_send_links_log"]
        await render(task, -100111, "Leech", message_thread_id=22)
        args, kwargs = send.await_args
        self.assertEqual(args[0], -100111)
        self.assertEqual(kwargs["message_thread_id"], 22)
        self.assertTrue(args[1].startswith(BRAND))
        self.assertIn("https://t.me/c/111/22/333", args[1])
        self.assertEqual(html.unescape(re.findall(r"<code>(.*?)</code>", args[1])[-1]), source)
        # A magnet longer than Telegram's text limit is attached unchanged.
        task.original_source = source + "&tr=" + "x"*5000
        await render(task, -100111, "Leech", message_thread_id=22)
        self.assertEqual(attached[0][0], task.original_source.encode())
        self.assertNotIn("MONARCH", attached[0][1])
        self.assertEqual(attached[0][2], 22)

    async def test_restart_delivery_still_edits_the_original_restart_panel(self):
        bot = NS(edit_message_text=AsyncMock(), send_message=AsyncMock())
        remove = AsyncMock()
        env = load_functions("bot/modules/restart.py", {"send_incomplete_task_message"},
                             dict(TgClient=NS(bot=bot), remove=remove, themed_message=RENDER))
        text = BRAND + "\n<b>Restarted Successfully!</b>\n├ <b>Date:</b> 23/12/26"
        await env["send_incomplete_task_message"](-10011, 23, text)
        bot.edit_message_text.assert_awaited_once_with(chat_id=-10011, message_id=23,
                                                      text=RENDER(text), disable_web_page_preview=True)
        remove.assert_awaited_once_with(".restartmsg")
        bot.send_message.assert_not_awaited()
        other = BRAND + "\n<b>Bot Restarted!</b>"
        await env["send_incomplete_task_message"](-10012, 23, other)
        bot.send_message.assert_awaited_once_with(chat_id=-10012, text=RENDER(other),
            disable_web_page_preview=True, disable_notification=True)

    def test_help_uses_brand_without_changing_command_suffix_or_urls(self):
        command = types.ModuleType("bot.helper.telegram_helper.bot_commands")
        command.BotCommands = NS(get_commands=lambda: {"Leech": "leech"},
                                 LeechCommand="leech3")
        with patch.dict(sys.modules, {command.__name__:command}):
            env = load_functions("bot/helper/ext_utils/help_messages.py", {"render_help"},
                                 dict(__package__="bot.helper.ext_utils", escape=html.escape, sub=re.sub))
            page = env["render_help"]("<b>Help</b>\n<code>/leech LINK -ac 20</code>\nhttps://example.test/leech")
        self.assertEqual(page, BRAND + "\n<b>Help</b>\n<code>/leech3 LINK -ac 20</code>\nhttps://example.test/leech")

    def test_web_templates_avoid_template_comment_delimiters(self):
        for file in ("page.html", "landing.html"):
            text = (ROOT/"web/templates"/file).read_text()
            self.assertNotIn("[ MONARCH // CLOUD ]", text)
            self.assertNotIn("{#", text)
            self.assertNotIn("{{", text)
            self.assertNotIn("{%", text)
        # Both light and dark selectors and their original mobile layout stay available.
        page = (ROOT/"web/templates/page.html").read_text()
        self.assertIn('data-theme="dark"', page)
        self.assertIn(':root[data-theme=light]',page)
        self.assertIn('@media(max-width:560px)',page)


if __name__ == "__main__":
    unittest.main(verbosity=2)
