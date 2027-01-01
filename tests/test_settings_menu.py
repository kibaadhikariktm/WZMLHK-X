"""Regression coverage without starting Telegram, MongoDB or download engines."""
import ast
import asyncio
import runpy
import unittest
from copy import deepcopy
from functools import partial
from html import escape
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

ROOT = Path(__file__).resolve().parents[1]
MENU = runpy.run_path(str(ROOT / "bot/helper/telegram_helper/settings_menu.py"))
CFG = runpy.run_path(str(ROOT / "bot/core/config_manager.py"))
DEFAULTS = CFG["CONFIG_DEFAULTS"]


class Buttons:
    def __init__(self):
        self.rows = []
    def data_button(self, name, data, *args, **kwargs):
        self.rows.append((name, data))
    def build_menu(self, *args, **kwargs):
        return self.rows


def panel(chat=123, mid=1):
    return NS(chat=NS(id=chat), id=mid)


def environment():
    cfg = type("MockConfig", (), deepcopy(DEFAULTS))
    cfg.get_all = classmethod(lambda cls: {k: getattr(cls, k) for k in DEFAULTS})
    cfg.get = classmethod(lambda cls, key: getattr(cls, key))
    cfg.set = classmethod(lambda cls, key, value: setattr(cls, key, value))
    cfg.reset_value = cfg.set
    cfg.deployment_locked = classmethod(lambda cls, key: key == "USE_MONGODB_CONFIG")
    cfg.OWNER_ID = 123
    env = dict(MENU, Config=cfg, CONFIG_DEFAULTS=DEFAULTS, DEFAULT_VALUES={},
               sessions=MENU["MenuSessions"](), pending_inputs={}, deepcopy=deepcopy,
               _auto_update_lock=asyncio.Lock(), ButtonMaker=Buttons, ButtonStyle=NS(DANGER=1, PRIMARY=2), escape=escape,
               partial=partial, literal_eval=ast.literal_eval,
               THEMES={"ghost":"Ghost Protocol","black_ops":"Black Ops"},
               normalize_theme=lambda t:t, LOGGER=Mock(), update_buttons=AsyncMock(),
               send_message=AsyncMock(), delete_message=AsyncMock(),
               database=NS(update_config=AsyncMock(), update_aria2=AsyncMock(), _return=False),
               start_from_queued=AsyncMock(), TorrentManager=NS(change_aria2_option=AsyncMock()),
               parse_links_log_id=CFG["parse_links_log_id"], event_handler=AsyncMock(),
               task_dict={}, intervals={"status":{}}, TgClient=NS(MAX_SPLIT_SIZE=2097152000),
               sabnzbd_client=NS(), aria2_options={}, qbit_options={}, nzb_options={})
    names = {"default_value", "read_only", "config_detail", "page_buttons", "get_buttons",
             "cancel_input", "edit_bot_settings", "apply_variable", "admin_password_owner",
             "search_settings", "is_bot_command", "change_auto_update"}
    tree = ast.parse((ROOT/"bot/modules/bot_settings.py").read_text())
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    for n in nodes:
        n.decorator_list = []
    exec(compile(ast.Module(nodes, []), "bot_settings.py", "exec"), env)
    return cfg, env


class MenuData(unittest.TestCase):
    def test_every_key_categorized_once_and_callback_lengths(self):
        entries = [k for keys in MENU["CATEGORY_KEYS"].values() for k in keys]
        self.assertEqual(len(entries), len(set(entries)))
        self.assertEqual(set(entries), set(DEFAULTS))
        self.assertTrue(all(len(f"botset resetvar {key}".encode()) <= 64 for key in entries))

    def test_search_and_new_unknown_keys(self):
        match = MENU["matching_keys"]
        self.assertIn("TORRENT_TIMEOUT", match(DEFAULTS, "search", "torrent timeout"))
        self.assertIn("AUTO_CYCLE_DUMP_CHAT", match(DEFAULTS, "search", "autocycle"))
        self.assertIn("BOT_THEME", match(DEFAULTS, "search", "ghost"))
        self.assertEqual(match(DEFAULTS, "search", "no such setting"), [])
        self.assertIn("FUTURE_KEY", match(dict(DEFAULTS, FUTURE_KEY=1), "all"))
        self.assertIn("FUTURE_KEY", match(dict(DEFAULTS, FUTURE_KEY=1), "search", "future"))

    def test_secrets_hidden_and_html_escaped(self):
        for key in ("BOT_TOKEN", "DATABASE_URL", "USER_SESSION_STRING", "HYDRA_API_KEY",
                    "WZ_ADMIN_PASSWORD", "USENET_SERVERS", "UPSTREAM_REPO", "proxy-passwd"):
            self.assertNotIn("secret", MENU["display_value"](key, "secret"))
        self.assertEqual(MENU["display_value"]("LEECH_PREFIX", "<x>&"), "&lt;x&gt;&amp;")
        self.assertEqual(MENU["display_value"]("QUEUE_FCFS", True), "ON")

    def test_page_bounds_and_session_independence(self):
        self.assertEqual(MENU["page_info"](0, 100), (0, 1, 1))
        self.assertEqual(MENU["page_info"](179, 999), (170, 18, 18))
        store = MENU["MenuSessions"](maximum=2)
        a, b = panel(mid=1), panel(mid=2)
        sa, sb = store.get(a, 123), store.get(b, 456)
        sa.category, sa.start, sa.mode = "queue", 10, "edit"
        self.assertEqual((sb.category, sb.start, sb.mode), ("all", 0, "view"))
        self.assertEqual(store.get(a, 999).owner, 123)
        store.get(panel(mid=3), 123)
        self.assertEqual(len(store.sessions), 2)

    def test_reset_ignores_previous_type(self):
        cfg = CFG["Config"]
        old = cfg.MIRROR_LOG_ID
        try:
            cfg.MIRROR_LOG_ID = -100123
            cfg.reset_value("MIRROR_LOG_ID", DEFAULTS["MIRROR_LOG_ID"])
            self.assertEqual(cfg.MIRROR_LOG_ID, "")
            with self.assertRaises(ValueError):
                cfg.reset_value("USE_MONGODB_CONFIG", False)
        finally:
            cfg.MIRROR_LOG_ID = old


class MenuFlow(unittest.IsolatedAsyncioTestCase):
    def setup_flow(self):
        return environment()

    def query(self, data, msg=None, user=123):
        return NS(data="botset "+data, message=msg or panel(), from_user=NS(id=user), answer=AsyncMock())

    async def test_root_and_category_pagination(self):
        cfg, env = self.setup_flow()
        msg, buttons = await env["get_buttons"]()
        actions = [v for _,v in buttons]
        self.assertIn("botset search", actions)
        self.assertIn("botset cat cycle", actions)
        self.assertIn("botset engines", actions)
        session = MENU["MenuSession"](category="queue")
        msg, buttons = await env["get_buttons"]("var", session=session)
        self.assertIn("Page 1/3", msg)
        self.assertIn("botset start var 10", [v for _,v in buttons])
        self.assertNotIn("botset edit var", [v for _,v in buttons])
        session.start = 20
        msg, buttons = await env["get_buttons"]("var", session=session)
        self.assertIn("Page 3/3", msg)
        self.assertIn("botset start var 10", [v for _,v in buttons])
        self.assertNotIn("botset start var 30", [v for _,v in buttons])

    async def test_detail_mask_and_read_only_controls(self):
        cfg, env = self.setup_flow()
        cfg.BOT_TOKEN = "never-disclose-me"
        msg, buttons = await env["get_buttons"]("BOT_TOKEN", "detail")
        self.assertNotIn(cfg.BOT_TOKEN, msg)
        self.assertNotIn("botset resetvar BOT_TOKEN", [v for _,v in buttons])
        msg, buttons = await env["get_buttons"]("DATABASE_URL", "detail")
        self.assertNotIn("botset change DATABASE_URL", [v for _,v in buttons])
        msg, buttons = await env["get_buttons"]("QUEUE_FCFS", "detail")
        self.assertIn("botset toggle QUEUE_FCFS", [v for _,v in buttons])

    async def test_toggle_persists_and_dispatches_queue(self):
        cfg, env = self.setup_flow()
        q = self.query("toggle QUEUE_FCFS")
        await env["edit_bot_settings"](None, q)
        self.assertTrue(cfg.QUEUE_FCFS)
        env["database"].update_config.assert_awaited_once_with({"QUEUE_FCFS":True})
        env["start_from_queued"].assert_awaited_once()
        env["update_buttons"].assert_awaited_once_with(q.message, "QUEUE_FCFS", "detail")
        await env["edit_bot_settings"](None, q)
        self.assertFalse(cfg.QUEUE_FCFS)

    async def test_pipeline_defaults_off_and_toggle_persists(self):
        cfg, env = self.setup_flow()
        self.assertFalse(cfg.AUTO_CYCLE_PIPELINE)
        await env["edit_bot_settings"](None, self.query("toggle AUTO_CYCLE_PIPELINE"))
        self.assertTrue(cfg.AUTO_CYCLE_PIPELINE)
        env["database"].update_config.assert_awaited_once_with({"AUTO_CYCLE_PIPELINE": True})
        env["start_from_queued"].assert_awaited_once()
        await env["edit_bot_settings"](None, self.query("resetvar AUTO_CYCLE_PIPELINE"))
        self.assertFalse(cfg.AUTO_CYCLE_PIPELINE)
        self.assertEqual(env["database"].update_config.await_args.args[0], {"AUTO_CYCLE_PIPELINE": False})

    async def test_auto_update_switch_saves_before_activation_and_reset(self):
        cfg, env = self.setup_flow()
        cfg.DATABASE_URL = "mongodb://test"
        self.assertTrue(cfg.AUTO_UPDATE)
        msg, buttons = await env["get_buttons"]("AUTO_UPDATE", "detail")
        self.assertIn("Owner only", msg)
        self.assertIn(("Turn OFF", "botset toggle AUTO_UPDATE"), buttons)
        async def save(values):
            self.assertNotEqual(cfg.AUTO_UPDATE, values["AUTO_UPDATE"])
        env["database"].update_config.side_effect = save
        await env["edit_bot_settings"](None, self.query("toggle AUTO_UPDATE"))
        self.assertFalse(cfg.AUTO_UPDATE)
        env["database"].update_config.assert_awaited_once_with({"AUTO_UPDATE": False})
        await env["edit_bot_settings"](None, self.query("resetvar AUTO_UPDATE"))
        self.assertTrue(cfg.AUTO_UPDATE)
        self.assertEqual(env["database"].update_config.await_args.args[0], {"AUTO_UPDATE": True})

    async def test_auto_update_write_failure_keeps_old_value(self):
        cfg, env = self.setup_flow()
        cfg.DATABASE_URL = "mongodb://test"
        env["database"].update_config.side_effect = OSError("offline")
        q = self.query("toggle AUTO_UPDATE")
        await env["edit_bot_settings"](None, q)
        self.assertTrue(cfg.AUTO_UPDATE)
        self.assertIn("Could not save", q.answer.await_args.args[0])

    async def test_auto_update_requires_db_and_owner(self):
        cfg, env = self.setup_flow()
        q = self.query("toggle AUTO_UPDATE")
        await env["edit_bot_settings"](None, q)
        self.assertIn("MongoDB required", q.answer.await_args.args[0])
        cfg.DATABASE_URL = "mongodb://test"
        q = self.query("toggle AUTO_UPDATE", msg=panel(mid=2), user=456)
        await env["edit_bot_settings"](None, q)
        self.assertIn("owner", q.answer.await_args.args[0])
        self.assertTrue(cfg.AUTO_UPDATE)
        env["database"].update_config.assert_not_awaited()

    async def test_reset_restores_boolean_and_queue(self):
        cfg, env = self.setup_flow()
        cfg.QUEUE_FCFS = True
        await env["edit_bot_settings"](None, self.query("resetvar QUEUE_FCFS"))
        self.assertFalse(cfg.QUEUE_FCFS)
        env["database"].update_config.assert_awaited_once_with({"QUEUE_FCFS":False})
        env["start_from_queued"].assert_awaited_once()

    async def test_torrent_timeout_and_validation(self):
        cfg, env = self.setup_flow()
        await env["apply_variable"](panel(), "TORRENT_TIMEOUT", "600")
        self.assertEqual(cfg.TORRENT_TIMEOUT, 600)
        env["TorrentManager"].change_aria2_option.assert_awaited_once_with("bt-stop-timeout","600")
        with self.assertRaises(ValueError):
            await env["apply_variable"](panel(), "TORRENT_TIMEOUT", "-1")
        self.assertEqual(cfg.TORRENT_TIMEOUT, 600)

    async def test_search_and_panel_owner(self):
        cfg, env = self.setup_flow()
        msg = panel()
        await env["edit_bot_settings"](None, self.query("cat cycle", msg))
        session = env["sessions"].get(msg)
        self.assertEqual(session.category, "cycle")
        other = self.query("cat queue", msg, user=456)
        await env["edit_bot_settings"](None, other)
        self.assertTrue(other.answer.await_args.kwargs["show_alert"])
        self.assertEqual(session.category, "cycle")
        second = panel(mid=2)
        await env["edit_bot_settings"](None, self.query("cat queue", second, user=456))
        await env["search_settings"](None, NS(text="torrent timeout"), msg)
        self.assertEqual(session.category, "search")
        self.assertEqual(session.query, "torrent timeout")
        self.assertEqual(env["sessions"].get(second).category, "queue")

    async def test_block_group_secret_edits_and_deployment_keys(self):
        cfg, env = self.setup_flow()
        for data, msg in (("change BOT_TOKEN", panel(-100)), ("resetvar DATABASE_URL", panel()),
                          ("resetvar BOT_TOKEN", panel()), ("full WZ_ADMIN_PASSWORD", panel())):
            q = self.query(data, msg)
            await env["edit_bot_settings"](None, q)
            self.assertTrue(q.answer.await_args.kwargs["show_alert"])
        env["database"].update_config.assert_not_awaited()
        env["event_handler"].assert_not_awaited()

    async def test_command_input_is_not_captured(self):
        cfg, env = self.setup_flow()
        env["BotCommands"] = NS(BotSetCommand=["bs","bsetting"], StatusCommand=["status"])
        for value in ("/bsetting", "/bs@bot", "/status", "/c1_abcd"):
            self.assertTrue(env["is_bot_command"](value))
        for value in ("/home/downloads/", "torrent timeout", "600"):
            self.assertFalse(env["is_bot_command"](value))

    async def test_cancel_only_own_panel_input(self):
        cfg, env = self.setup_flow()
        first, second = panel(mid=1), panel(mid=2)
        env["pending_inputs"][(123,123)] = (MENU["panel_key"](first), object(), AsyncMock())
        env["pending_inputs"][(123,456)] = (MENU["panel_key"](second), object(), AsyncMock())
        env["cancel_input"](first)
        self.assertNotIn((123,123), env["pending_inputs"])
        self.assertIn((123,456), env["pending_inputs"])

    async def test_engine_server_second_page_has_correct_indices(self):
        cfg, env = self.setup_flow()
        cfg.USENET_SERVERS = [{"name":f"Server {i}"} for i in range(12)]
        session = MENU["MenuSession"](engine_start=10)
        _, buttons = await env["get_buttons"]("nzbserver", session=session)
        self.assertIn(("Server 10","botset nzbser10"), buttons)
        self.assertNotIn(("Server 10","botset nzbser0"), buttons)


if __name__ == "__main__":
    unittest.main()
