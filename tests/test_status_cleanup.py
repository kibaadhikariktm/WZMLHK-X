"""Offline coverage for deferred source deletion and bounded /status pages."""
import ast
import asyncio
import html
import logging
import re
import runpy
import sys
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from time import time

ROOT = Path(__file__).resolve().parents[1]
NS = types.SimpleNamespace


def functions(path, names, env):
    tree = ast.parse((ROOT / path).read_text())
    nodes = [n for n in ast.walk(tree) if getattr(n, "name", None) in names
             and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node.decorator_list = []
    exec(compile(ast.Module(nodes, []), path, "exec"), env)
    return env


STATUS_UTILS = "bot/helper/ext_utils/status_utils.py"
MESSAGE_UTILS = "bot/helper/telegram_helper/message_utils.py"
LISTENER = "bot/helper/listeners/task_listener.py"
ERROR = "Telegram says: [400 MESSAGE_TOO_LONG]"


class Buttons:
    def __init__(self): self.buttons = []
    def data_button(self, key, data, **kw): self.buttons.append((key, data))
    def build_menu(self, *_): return self.buttons


class Task:
    engine = "qBittorrent"
    def __init__(self, index, name):
        self.index, self.title = index, name
        self.listener = NS(
            subname="", message=NS(date=datetime.now(timezone.utc),
                from_user=NS(id=99, mention=lambda **kw:"<a href='tg://user?id=99'>A &amp; B</a>"),
                link="https://t.me/c/123/42/999"),
            user_id=99, is_super_chat=True, progress=True, is_torrent=True,
            is_qbit=True, mode=("#qBit", "#Leech"), mid=index,
        )
        self.status = AsyncMock(return_value="Download")
    def name(self): return self.title
    def progress(self): return "50%"
    def processed_bytes(self): return "200MB"
    def size(self): return "400MB"
    def speed(self): return "10MB/s"
    def eta(self): return "20s"
    def gid(self): return f"{self.index:08d}"
    def seeders_num(self): return 10
    def leechers_num(self): return 20


class StatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(sys.modules))
        for name in ("bot", "bot.helper", "bot.helper.telegram_helper", "bot.helper.ext_utils"):
            mod = types.ModuleType(name)
            mod.__path__ = []
            sys.modules[name] = mod
        command = types.ModuleType("bot.helper.telegram_helper.bot_commands")
        command.BotCommands = NS(CancelTaskCommand=["cancel3", "c3"])
        sys.modules[command.__name__] = command
        self.tasks = [Task(i, "Example & <file> " + "🎬"*110) for i in range(1, 11)]
        self.state = {1:{}}
        self.env = functions(STATUS_UTILS,
            {"MirrorStatus", "get_readable_message", "render_status_task", "compact_status_task",
             "short_status_text", "status_units", "get_progress_bar_string", "get_readable_time",
             "get_raw_time", "get_readable_file_size", "stats_footer",
             "status_time_seconds", "status_duration", "status_timing_line",
             "status_header", "status_monitor", "status_queue_line"},
            dict(__package__="bot.helper.ext_utils", normalize_theme=lambda x:x, render_panel=lambda text,*a,**kw:text, get_specific_tasks=AsyncMock(return_value=self.tasks),
                 Config=NS(STATUS_LIMIT=10, QUEUE_FCFS=False), status_dict=self.state,
                 task_dict={t.listener.mid:t for t in self.tasks},
                 queued_dl={}, queued_up={}, non_queued_dl=set(), non_queued_up=set(),
                 ButtonMaker=Buttons, ButtonStyle=NS(PRIMARY=1), LOGGER=logging.getLogger("status-test"),
                 escape=html.escape, unescape=html.unescape, sub=re.sub, findall=re.findall,
                 iscoroutinefunction=asyncio.iscoroutinefunction, time=time, DOWNLOAD_DIR=".",
                 bot_start_time=time(), SIZE_UNITS=["B","KB","MB","GB","TB","PB"],
                 resource_snapshot=AsyncMock(return_value=(20,40,1024**3,25)), STATUSES={"ALL":"All","UP":"Upload"}))
        self.render = self.env["get_readable_message"]
        self.units = self.env["status_units"]

    def ids(self, text):
        self.assertLessEqual(self.units(text), 3900)
        self.assertIn("SYSTEM MONITOR", text)
        self.assertNotIn("Bot Stats", text)
        self.assertIn("Task By", text)
        return [int(mid) for mid in re.findall(r"/c3_(\d{8})", text)]

    async def test_real_themes_preserve_pagination_and_switch_live(self):
        theme = runpy.run_path(str(ROOT / "bot/helper/telegram_helper/panel_theme.py"))
        self.env["render_panel"] = theme["render_panel"]
        self.env["normalize_theme"] = theme["normalize_theme"]
        seen = {}
        for name in ("ghost", "black_ops"):
            self.env["Config"].BOT_THEME = name
            text, _ = await self.render(1, False, 1)
            self.assertIn("// M O N A R C H" if name == "ghost" else "MONARCH.CLOUD", text)
            pages = len(self.state[1]["status_layout"][1])
            ids = []
            for page in range(1, pages + 1):
                panel, _ = await self.render(1, False, page)
                self.assertLessEqual(self.units(panel), 3900)
                self.assertIn("Example &amp; &lt;file&gt;", panel)
                self.assertIn("tg://user?id=99", panel)
                ids.extend(int(mid) for mid in re.findall(r"/c3_(\d{8})", panel))
            self.assertEqual(ids, list(range(1, 11)))
            seen[name] = text
        self.assertNotEqual(seen["ghost"], seen["black_ops"])

    def test_status_time_precision_and_unknown_eta(self):
        fmt = self.env["status_duration"]
        for seconds, expected in [
            (0, "0s"), (59, "59s"), (60, "1m0s"), (3599, "59m59s"),
            (3600, "1h"), (3661, "1h1m"), (86399, "23h59m"),
            (90061, "1d1h1m"),
        ]:
            self.assertEqual(fmt(seconds), expected)
        # Keep original duration helpers (used beyond /status) unchanged.
        self.assertEqual(self.env["get_readable_time"](3661), "1h1m1s")
        parse = self.env["status_time_seconds"]
        self.assertEqual(parse("1w2d3h4m5s"), 788645)
        for value in ("-", "—", "N/A", None, "infinite", "1hbroken", "-1s"):
            self.assertIsNone(parse(value))
        line = self.env["status_timing_line"]("—", 3661)
        self.assertIn("<b>ETA</b> <code>—</code>", line)
        self.assertIn("<b>Σ</b> <code>—</code>", line)
        self.assertIn("<b>RUN</b> <code>1h1m</code>", line)

    async def test_single_task_timing_line_and_original_fields(self):
        task = self.tasks[0]
        task.title = "Ubuntu.iso"
        task.eta = lambda: "11m16s"
        self.env["time"] = lambda: task.listener.message.date.timestamp() + 1122
        text = await self.env["render_status_task"](task, 1, "Download")
        self.assertTrue(text.startswith("<code>01</code> ┃"))
        self.assertNotIn("🟢", text)
        self.assertIn("<code>" + "▰" * 5 + "▱" * 5 + "</code> <b>50%</b>", text)
        self.assertEqual(self.env["get_progress_bar_string"]("50%"), "[" + "⬢"*6 + "⬡"*6 + "]")
        lines = [line for line in text.splitlines() if "<b>ETA</b>" in line]
        self.assertEqual(lines, [
            "├ <b>ETA</b> <code>11m16s</code> · <b>RUN</b> <code>18m42s</code> · <b>Σ</b> <code>29m58s</code>"
        ])
        self.assertNotIn("<b>TOTAL</b>", text)
        self.assertNotIn("<b>ENGINE</b>", text)
        self.assertIn("#qBit → #Leech", text)
        self.assertIn("SEEDS", text)
        self.assertIn("https://t.me/c/123/42/999", text)
        self.assertIn("/c3_00000001", text)
        self.env["time"] = lambda: task.listener.message.date.timestamp() + 3599
        task.eta = lambda: "2s"
        text = await self.env["render_status_task"](task, 1, "Download")
        self.assertIn("<b>RUN</b> <code>59m59s</code> · <b>Σ</b> <code>1h</code>", text)

    async def test_autocycle_queue_selection_and_seed_timing(self):
        task = self.tasks[0]
        self.env["time"] = lambda: task.listener.message.date.timestamp() + 3723
        task.cycle_files = lambda: "4/10"
        task.batch_text = lambda: "2GB"
        task.eta = lambda: "2h15m45s"
        render = self.env["render_status_task"]
        text = await render(task, 1, "Upload")
        self.assertIn("<b>ETA</b> <code>2h15m</code> · <b>RUN</b> <code>1h2m</code> · <b>Σ</b> <code>3h17m</code>", text)
        self.assertIn("4/10", text)
        self.assertIn("2GB", text)
        task.eta = lambda: "—"
        text = await render(task, 1, "QueueUp")
        self.assertIn("<b>Σ</b> <code>—</code>", text)
        del task.cycle_files
        del task.batch_text
        for status in ("QueueUp", "Waiting for Selection"):
            text = await render(task, 1, status)
            self.assertIn("<b>RUN</b>  <code>1h2m</code>", text)
            self.assertNotIn("<b>ETA</b>", text)
        task.uploaded_bytes = lambda: "200MB"
        task.seed_speed = lambda: "1MB/s"
        task.ratio = lambda: "0.5"
        task.seeding_time = lambda: "1h15m9s"
        text = await render(task, 1, "Seed")
        self.assertIn("<b>Time</b>  <code>1h15m</code> │ <b>RUN</b>  <code>1h2m</code>", text)

    async def test_header_counters_are_global_across_pages_and_user_scoped(self):
        self.env["non_queued_dl"].update((1, 3))
        self.env["non_queued_up"].add(2)
        self.env["queued_dl"][4] = object()
        self.env["queued_up"][5] = object()
        self.tasks[2].listener.user_id = 100
        self.tasks[4].listener.user_id = 100
        self.env["Config"].STATUS_LIMIT = 1
        text, _ = await self.render(1, False, 2)
        self.assertTrue(text.startswith("<b>[ MONARCH // CLOUD ]</b>\n<code>DL 02 · UL 01 · Q 02</code>\n\n"))
        self.assertNotIn("SYSTEM ONLINE", text)
        self.assertEqual(self.env["status_header"](99),
                         "<b>[ MONARCH // CLOUD ]</b>\n<code>DL 01 · UL 01 · Q 01</code>\n\n")
        self.assertEqual(self.env["status_header"](123),
                         "<b>[ MONARCH // CLOUD ]</b>\n<code>DL 00 · UL 00 · Q 00</code>\n\n")

    async def test_queue_positions_follow_scheduler_for_normal_and_auto_cycle(self):
        task = self.tasks[0]
        waiting = self.env["queued_up"]
        waiting.update({7: object(), 1: object()})
        render = self.env["render_status_task"]
        text = await render(task, 1, "QueueUp")
        self.assertIn("<b>QUEUED UL</b> │ Position 2", text)
        self.assertIn("<b>SIZE</b>", text)
        self.assertNotIn("0B/s", text)
        waiting[7] = waiting.pop(7)
        text = await render(task, 1, "QueueUp")
        self.assertIn("Position 1", text)
        # The real FCFS position can differ from the upload-waiting map order.
        manager = types.ModuleType("bot.helper.ext_utils.task_manager")
        order = {3:"preparing", 7:"up", 1:"up"}
        manager.queue_position = functions("bot/helper/ext_utils/task_manager.py",
            {"queue_position"}, dict(Config=self.env["Config"],
                queued_up=waiting, queued_dl=self.env["queued_dl"], _order=order))["queue_position"]
        sys.modules[manager.__name__] = manager
        self.env["Config"].QUEUE_FCFS = True
        task.cycle_files = lambda: "4/10"
        task.batch_text = lambda: "2GB"
        task.eta = lambda: "—"
        text = await render(task, 1, "QueueUp")
        self.assertIn("<b>QUEUED UL</b> │ Position 3", text)
        self.assertIn("4/10", text)
        self.assertNotIn("FCFS position", text)
        waiting.pop(1)
        text = await render(task, 1, "QueueUp")
        self.assertIn("<b>QUEUED UL</b>", text)
        self.assertNotIn("Position", text)
        self.env["queued_dl"][1] = object()
        order[1] = "dl"
        text = await render(task, 1, "QueueDl")
        self.assertIn("<b>QUEUED DL</b> │ Position 2", text)
        self.env["Config"].QUEUE_FCFS = False
        del task.cycle_files
        task.progress = lambda: "0%"
        text = await render(task, 1, "QueueDl")
        self.assertIn("<b>QUEUED DL</b> │ Position 1", text)
        self.assertIn("<b>SIZE</b>", text)
        self.assertNotIn("<b>DATA</b>", text)

    async def test_ten_long_tasks_fit_across_pages_without_loss(self):
        text, buttons = await self.render(1,False)
        pages = int(re.search(r"Page:</b> 1/(\d+)",text)[1])
        self.assertGreater(pages,1)
        self.assertLess(len(self.ids(text)),10)
        self.assertIn((">>","status 1 nex"),buttons)
        all_ids = []
        for page in range(1,pages+1):
            text,_=await self.render(1,False,page)
            all_ids += self.ids(text)
        self.assertEqual(all_ids, list(range(1,11)))
        text,_=await self.render(1,False,0)
        self.assertEqual(self.state[1]["page_no"],pages)
        self.assertIn(f"Page:</b> {pages}/{pages}",text)
        text,_=await self.render(1,False,pages+1)
        self.assertEqual(self.state[1]["page_no"],1)

    async def test_refresh_only_polls_visible_tasks_and_growing_page_reflows(self):
        for task in self.tasks: task.title = "short"
        text,_=await self.render(1,False)
        initial = self.ids(text)
        for task in self.tasks: task.status.reset_mock()
        text,_=await self.render(1,False)
        self.assertEqual(sum(task.status.await_count for task in self.tasks),len(initial))
        for task in self.tasks: task.title = "<>&🎬"*1000
        text,_=await self.render(1,False)
        self.assertLess(len(self.ids(text)),len(initial))
        pages = len(self.state[1]["status_layout"][1])
        all_ids=[]
        for p in range(1,pages+1):
            text,_=await self.render(1,False,p)
            all_ids += self.ids(text)
        self.assertEqual(all_ids,list(range(1,11)))
        self.assertIn("…",text)

    async def test_task_limit_config_changes_and_user_pages(self):
        self.env["Config"].STATUS_LIMIT=2
        text,_=await self.render(1,True)
        self.assertEqual(self.ids(text),[1,2])
        text,_=await self.render(1,True,3)
        self.assertEqual(self.ids(text),[5,6])
        del self.tasks[0]
        text,_=await self.render(1,True,1)
        self.assertEqual(self.ids(text),[2,3])
        self.env["Config"].STATUS_LIMIT=0
        text,_=await self.render(1,True,1)
        self.assertEqual(self.ids(text),[2])

    async def test_compact_fallback_is_bounded(self):
        for task in self.tasks: task.title="🎬"*2000
        text,_=await self.render(1,False,compact=True)
        self.assertLessEqual(self.units(text),3900)
        self.assertIn("SYSTEM MONITOR",text)
        self.assertIn("/c3_",text)
        self.assertIn("…",text)

    async def test_no_tasks_and_filters(self):
        self.tasks.clear()
        self.assertEqual(await self.render(1,False), (None,None))
        text,_=await self.render(1,False,status="Upload")
        self.assertIn("No Active Upload Tasks!", text)


class Message:
    def __init__(self, mid=10, reply=None):
        self.id, self.reply_to_message = mid, reply
        self.chat=NS(id=-100123)
        self.service=None
        self.text="old"
        self.delete=AsyncMock()


class CleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_completed_source_and_skip_shared_or_disabled(self):
        cfg=NS(DELETE_LINKS=False)
        delete=AsyncMock()
        extra=AsyncMock()
        env = functions(MESSAGE_UTILS,{"delete_links"},dict(
            Config=cfg,Message=Message,delete_message=delete,TgClient=NS(bot=NS(delete_messages=extra)),
            LOGGER=logging.getLogger("delete-test")))
        reply=Message(11)
        msg=Message(reply=reply)
        await env["delete_links"](msg)
        delete.assert_not_awaited()
        cfg.DELETE_LINKS=True
        msg._batch_child=True
        await env["delete_links"](msg)
        delete.assert_not_awaited()
        msg._batch_child=False
        msg.task_id=1001
        await env["delete_links"](msg)
        delete.assert_not_awaited()
        msg.task_id=msg.id
        await env["delete_links"](msg,extra_ids=[10,11,12,13,13])
        delete.assert_awaited_once_with(msg,reply)
        extra.assert_awaited_once_with(msg.chat.id,[12,13])
        reply.service=True
        delete.reset_mock()
        await env["delete_links"](msg)
        delete.assert_awaited_once_with(msg,None)

    async def test_normal_completion_and_partial_upload(self):
        delete=AsyncMock()
        cfg=NS(INCOMPLETE_TASK_NOTIFIER=False,INCOMPLETE_TASK_RESUME=False,DATABASE_URL="",
               DELETE_LINKS=True,CLEAN_LOG_MSG=False)
        env=functions(LISTENER,{"on_upload_complete"},dict(
            Config=cfg, intervals={"stopAll":False}, delete_links=delete,
            LOGGER=logging.getLogger("completion-test"), escape=html.escape,time=time,
            get_readable_file_size=str,get_readable_time=str,send_message=AsyncMock(),
            clean_target=AsyncMock(),clean_download=AsyncMock(),queue_dict_lock=asyncio.Lock(),
            task_dict_lock=asyncio.Lock(),non_queued_up=set(),task_dict={},start_from_queued=AsyncMock()))
        def listener(**kw):
            values=dict(is_super_chat=False,is_leech=True,is_yt=False,private_output=False,
                        bot_pm=False, name="EXAMPLE & <MEDIA>",size=100,message=NS(date=datetime.now(timezone.utc),chat=NS(id=1)),
                        tag="@example",mode=("#qBit","#Leech"),is_cancelled=False,
                        seed=False,up_dir="",dir="",mid=1,pm_msg=None,clean=AsyncMock())
            values.update(kw)
            return NS(**values)
        for item,failed,expected in [(listener(),0,True), (listener(),1,False),
             (listener(is_cancelled=True),0,False),(listener(pm_copy_failures=1),0,False),
             (listener(batch=NS()),0,False),(listener(batch=NS()),1,False),
             (listener(seed=True),0,True)]:
            delete.reset_mock()
            env["send_message"].reset_mock()
            await env["on_upload_complete"](item,None,{},1,failed)
            self.assertEqual(delete.await_count, int(expected))
            raw=env["send_message"].await_args.args[1]
            formatter=runpy.run_path(str(ROOT/"bot/helper/telegram_helper/panel_theme.py"))
            for theme in ("ghost","black_ops"):
                rendered=formatter["render_panel"](raw,theme)
                self.assertEqual(rendered.splitlines()[0],"EXAMPLE &amp; &lt;MEDIA&gt;")
                self.assertNotIn("TRANSFER COMPLETE",rendered)
                self.assertNotIn("TRANSFER FINISHED",rendered)
                self.assertEqual("Incomplete delivery" in rendered, bool(
                    failed or item.is_cancelled or getattr(item,"pm_copy_failures",0)))
            if hasattr(item,"batch"):
                self.assertEqual(item.batch_keep_sources,bool(failed))

    async def test_status_edit_recovers_or_preserves_timer_on_rejection(self):
        for second in (Message(),ERROR):
            panel, timer=Message(),Mock()
            state={1:dict(page_no=1,page_step=1,status="All",is_user=False,time=0,message=panel)}
            intervals={"stopAll":False,"status":{1:timer}}
            edit=AsyncMock(side_effect=[ERROR,second])
            env=functions(MESSAGE_UTILS,{"update_status_message","status_too_long"},dict(
                intervals=intervals,status_dict=state,task_dict_lock=asyncio.Lock(),time=time,
                panel_lock=lambda sid:asyncio.Lock(),timeout=asyncio.timeout,
                get_readable_message=AsyncMock(side_effect=[("full",None),("compact",None)]),
                edit_message=edit,LOGGER=logging.getLogger("edit-test")))
            await env["update_status_message"](1,force=True)
            self.assertIn(1,state)
            self.assertIn(1,intervals["status"])
            timer.cancel.assert_not_called()
            self.assertTrue(state[1]["status_compact"])
            self.assertEqual(edit.await_count,2)

    async def test_status_first_send_fallback(self):
        send=AsyncMock(side_effect=[ERROR,Message()])
        env=functions(MESSAGE_UTILS,{"send_status_page","status_too_long"},dict(
            get_readable_message=AsyncMock(side_effect=[("full",None),("compact",None)]),
            send_message=send))
        result,text,compact=await env["send_status_page"](Message(),1,False)
        self.assertIsInstance(result,Message)
        self.assertEqual(text,"compact")
        self.assertTrue(compact)


if __name__ == "__main__":
    unittest.main(verbosity=2)
