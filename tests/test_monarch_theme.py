"""Offline regression checks for the presentation-only Monarch Cloud theme."""
import ast
import html
import io
import json
import os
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

    async def restart_panel(self, update, branch, commit, *, has_git=True, outcome=None):
        import asyncio
        import logging
        from datetime import datetime, timezone
        bot = NS(edit_message_text=AsyncMock())
        remove = AsyncMock()
        cmd = AsyncMock(side_effect=[(branch, "", 0), (commit, "", 0)])
        env = load_functions("bot/modules/restart.py", {"restart_notification"},
            dict(aiopath=NS(isfile=AsyncMock(return_value=True), exists=AsyncMock(return_value=has_git)),
                 open=lambda *_: io.StringIO("-10011\n23\n"), datetime=datetime,
                 timezone=lambda _: timezone.utc, escape=html.escape, asyncio=asyncio,
                 Config=NS(UPSTREAM_BRANCH="wzv3.1.7", INCOMPLETE_TASK_NOTIFIER=False,
                           INCOMPLETE_TASK_RESUME=False, DATABASE_URL=""),
                 cmd_exec=cmd, TgClient=NS(bot=bot), os=os, json=json,
                 Path=lambda *_: NS(read_text=lambda: json.dumps(outcome)),
                 remove=remove, themed_message=lambda text: text, LOGGER=logging.getLogger("test")))
        with patch.dict(os.environ, {"WZ_RESTART_UPDATE": update}):
            await env["restart_notification"]()
        remove.assert_awaited_once_with(".restartmsg")
        return bot.edit_message_text.await_args.kwargs["text"], cmd

    async def test_restart_shows_actual_branch_and_commit(self):
        message, cmd = await self.restart_panel("completed", "wzv3.1.7", "6d64fe1",
            outcome={"status":"applied", "git":"applied", "packages":"skipped"})
        self.assertIn("wzv3.1.7 (<code>6d64fe1</code>)", message)
        self.assertIn("<b>Git:</b> Applied", message)
        self.assertIn("<b>Packages:</b> Skipped", message)
        self.assertEqual([c.args[0] for c in cmd.await_args_list],
                         [["git", "symbolic-ref", "--short", "HEAD"], ["git", "rev-parse", "--short=7", "HEAD"]])

    async def test_restart_failed_update_shows_old_branch_and_target(self):
        message, _ = await self.restart_panel("failed", "previous", "abc1234")
        self.assertIn("Restarted — Update Failed", message)
        self.assertIn("previous (<code>abc1234</code>)", message)
        self.assertIn("<b>Target:</b> wzv3.1.7", message)
        self.assertIn("previous release retained", message)

    async def test_restart_shows_disabled_update_setting(self):
        message, _ = await self.restart_panel("disabled", "candidate", "abc1234")
        self.assertIn("Disabled in Bot Settings", message)
        self.assertIn("Restarted Successfully!", message)

    async def test_restart_without_git_does_not_invent_branch(self):
        message, cmd = await self.restart_panel("", "", "", has_git=False)
        self.assertIn("Unavailable (<code>N/A</code>)", message)
        self.assertIn("<b>Target:</b> wzv3.1.7", message)
        self.assertIn("Not verified", message)
        cmd.assert_not_awaited()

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
