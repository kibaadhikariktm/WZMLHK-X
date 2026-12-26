"""Presentation-only theme regressions and live settings flow."""
import ast
import html
import re
import runpy
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

ROOT = Path(__file__).resolve().parents[1]
MENU = runpy.run_path(str(ROOT / "bot/helper/telegram_helper/settings_menu.py"))
THEME = runpy.run_path(str(ROOT / "bot/helper/telegram_helper/panel_theme.py"))
render = THEME["render_panel"]
prefix = THEME["PANEL_PREFIX"]


def load(path, function, env):
    node = next(n for n in ast.parse((ROOT/path).read_text()).body
                if isinstance(n, ast.AsyncFunctionDef) and n.name == function)
    node.decorator_list = []
    exec(compile(ast.Module([node], []), path, "exec"), env)
    return env[function]


def visible(text):
    return html.unescape(re.sub(r"<[^>]*>", "", text))


class ThemeRendering(unittest.TestCase):
    def test_two_status_styles_preserve_original_data(self):
        msg = (prefix + "<code>DL 00 · UL 01 · Q 00</code>\n\n"
               "<code>01</code> ┃ <b>Aften Opal &amp; MegaPACK.mkv</b>\n"
               "├ <code>▰▰▰▰▰▱▱▱▱▱</code> <b>56.31%</b>\n"
               "├ <b>DATA</b>  <code>75.67GB / 134.38GB</code>\n"
               "├ <b>UPLOAD</b> │ <code>15.76MB/s</code>\n"
               "├ <b>ETA</b> <code>1h3m</code> · <b>RUN</b> <code>2h27m</code> · <b>Σ</b> <code>3h31m</code>\n"
               "├ <b>MODE</b>  #qBit → #Leech\n"
               "├ <b>Task By <a href='tg://user?id=123'>𖤍 ULTRON 𖤍</a></b> · #ID123 <a href='https://t.me/c/222/6/44'>Link</a>\n"
               "└ <b>STOP</b> /c1_185fa048\n"
               "⚙ <b>SYSTEM MONITOR</b>\n"
               "├ <code>CPU  ▰▱▱▱▱▱▱▱▱▱  10.6%</code>\n"
               "├ <code>RAM  ▰▰▰▰▱▱▱▱▱▱  42.9%</code>")
        ghost, black = [render(msg,t,status=True) for t in THEME["THEMES"]]
        self.assertIn("// M O N A R C H",ghost)
        self.assertIn("MONARCH.CLOUD",black)
        self.assertIn("ᴅᴀᴛᴀ",ghost)
        self.assertIn("<code>DATA</code> ::",black)
        self.assertIn("CPU ::",black)
        for data in (ghost,black):
            for required in ("Aften Opal &amp; MegaPACK.mkv","<code>56.31%</code>",
                             "<code>75.67GB / 134.38GB</code>", "#qBit → #Leech",
                             "tg://user?id=123", "𖤍 ULTRON 𖤍",
                             "https://t.me/c/222/6/44", "/c1_185fa048"):
                self.assertIn(required, data)
            self.assertNotIn("<b>Aften",data)
            self.assertEqual(render(data),data)
            self.assertNotIn("<b>[ MONARCH",data)

    def test_completion_never_has_brand(self):
        msg=prefix+"EXAMPLE.mkv\n├ <b>SIZE</b>  134.38GB\n└ <b>RUN</b>  3h31m"
        for name in THEME["THEMES"]:
            result=render(msg,name)
            self.assertNotIn("MONARCH",result)
            self.assertEqual(result.splitlines()[0],"EXAMPLE.mkv")
            self.assertIn("<code>134.38GB</code>",result)
            self.assertIn("<code>3h31m</code>",result)

    def test_protected_multiline_links_and_markup(self):
        protected="<pre>first\n<b>literal</b>\nlast</pre>\n<a href='https://x.test/?a=1&amp;b=2'><b>Original</b></a>\n<code>magnet:?xt=abc&amp;dn=Movie</code>"
        text=prefix+"<b>BOT &amp; OS STATISTICS</b>\n"+protected
        for name in THEME["THEMES"]:
            self.assertIn(protected,render(text,name))
            self.assertNotIn("&AMP;",render(text,name))
        self.assertEqual(render(protected),protected)
        self.assertEqual(render("plain /c1_1234 #qBit"),"plain /c1_1234 #qBit")

    def test_invalid_theme_defaults_safely(self):
        self.assertEqual(THEME["normalize_theme"]("bad"),"ghost")
        self.assertEqual(THEME["normalize_theme"](None),"ghost")
        self.assertEqual(THEME["normalize_theme"](" BLACK_OPS "),"black_ops")


class CompletionPages(unittest.IsolatedAsyncioTestCase):
    async def test_autocycle_title_and_links_on_all_pages(self):
        path=ROOT/"bot/helper/auto_cycle/completion.py"
        nodes=[n for n in ast.parse(path.read_text()).body
               if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))]
        env=dict(escape=html.escape,time=lambda:123,get_readable_file_size=str,
                 get_readable_time=lambda seconds:f"{seconds}s")
        exec(compile(ast.Module(nodes,[]),str(path),"exec"),env)
        job={"_id":"job","kind":"telegram","name":"MEGAPACK & <VIDEO>",
             "user_id":123,"username":"test","completed_bytes":12345,
             "created":3,"done":list(range(80)),"total_files":80,
             "destinations":[{"chat":-1001234567890,"topic":42}]}
        class Rows:
            def find(self,query): return self
            def sort(self,order): return self
            def batch_size(self,count): return self
            async def __aiter__(self):
                for i in range(80):
                    yield {"_id":f"job:tg:{i}:0:0","name":f"file & <{i}>.mkv",
                           "chat":-1001234567890,"message_id":i+1}
        pages=[page async for page in env["completion_pages"](job,Rows())]
        self.assertGreater(len(pages),1)
        for theme in THEME["THEMES"]:
            rendered=[render(page,theme) for page in pages]
            for page in rendered:
                self.assertEqual(page.splitlines()[0],"MEGAPACK &amp; &lt;VIDEO&gt;")
                self.assertNotIn("MONARCH",page)
                self.assertNotIn("AUTO CYCLE COMPLETE",page)
                self.assertNotIn("FILES LIST · CONTINUED",page)
            self.assertEqual(sum(page.count("<a href=") for page in rendered),80)
            self.assertIn("80/80",rendered[0])
            self.assertIn('https://t.me/c/1234567890/42/80',"".join(rendered))


class SettingsFlow(unittest.IsolatedAsyncioTestCase):
    def environment(self, fail=False, database_available=True, configured=True):
        cfg=NS(BOT_THEME="ghost",DATABASE_URL="mock" if configured else "",
               deployment_locked=lambda key:False)
        cfg.set=lambda k,v:setattr(cfg,k,v)
        db=NS(update_config=AsyncMock(side_effect=RuntimeError("db down") if fail else None),
              _return=not database_available)
        query=NS(data="botset theme black_ops", message=NS(id=1,chat=NS(id=1)), from_user=NS(id=1),
                 answer=AsyncMock())
        env=dict(Config=cfg, database=db, THEMES=THEME["THEMES"], sessions=MENU["MenuSessions"](), cancel_input=Mock(),
                 LOGGER=Mock(), update_buttons=AsyncMock())
        edit=load("bot/modules/bot_settings.py","edit_bot_settings",env)
        return cfg,db,query,env,edit

    async def test_switch_persists_and_updates_settings(self):
        cfg,db,query,env,edit=self.environment()
        await edit(None,query)
        self.assertEqual(cfg.BOT_THEME,"black_ops")
        db.update_config.assert_awaited_once_with({"BOT_THEME":"black_ops"})
        env["update_buttons"].assert_awaited_once_with(query.message,"appearance")
        query.data="botset theme ghost"
        await edit(None,query)
        self.assertEqual(cfg.BOT_THEME,"ghost")

    async def test_failed_save_leaves_active_theme(self):
        cfg,db,query,env,edit=self.environment(fail=True)
        await edit(None,query)
        self.assertEqual(cfg.BOT_THEME,"ghost")
        env["update_buttons"].assert_not_awaited()
        self.assertTrue(query.answer.await_args.kwargs["show_alert"])

    async def test_missing_database_and_invalid_callback(self):
        cfg,db,query,env,edit=self.environment(database_available=False)
        await edit(None,query)
        self.assertEqual(cfg.BOT_THEME,"ghost")
        query.data="botset theme invalid"
        await edit(None,query)
        db.update_config.assert_not_awaited()

    async def test_memory_only_when_no_database_configured(self):
        cfg,db,query,env,edit=self.environment(configured=False,database_available=False)
        await edit(None,query)
        self.assertEqual(cfg.BOT_THEME,"black_ops")
        self.assertIn("until restart",query.answer.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
