"""Offline tests of the actual dispatcher, parser and folder barrier."""
import ast
import asyncio
import importlib.util
import logging
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # Shared deployment policy lives at the project root.


def stub(name, **kwargs):
    obj = ModuleType(name)
    vars(obj).update(kwargs)
    sys.modules[name] = obj
    return obj


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT/path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def row(i, thread=42, sender=10, text="https://a", **fields):
    return NS(id=i, message_thread_id=thread, from_user=NS(id=sender),sender_chat=None,
              chat=NS(id=-100123),text=text,service=None,empty=False,media=None,**fields)


class BatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(sys.modules))
        stub("bot",__path__=[],LOGGER=logging.getLogger("batchtest"),task_dict={},
             task_dict_lock=asyncio.Lock(),intervals={"stopAll":False},user_data={},
             non_queued_dl=set(),non_queued_up=set(),queued_dl={},queue_dict_lock=asyncio.Lock())
        for name in ("core","helper","helper.ext_utils","helper.telegram_helper"):
            stub("bot."+name,__path__=[])
        self.config=NS(DISABLE_BULK=False,DISABLE_MULTI=False,BULK_LIMIT=3,MULTI_LIMIT=3,
                       DATABASE_URL="",QUEUE_ALL=0,QUEUE_DOWNLOAD=1,QUEUE_UPLOAD=1,
                       USER_MAX_TASKS=0,BOT_MAX_TASKS=0,DISABLE_SEED=False)
        cfg=load("bot.core.config_manager","bot/core/config_manager.py")
        cfg.Config=self.config
        self.config.UPLOAD_PATHS={}
        self.config.AUTO_CYCLE_DUMP_CHAT=""
        self.config.LEECH_DUMP_CHAT=""
        self.config.ENFORCE_GLOBAL_DUMP=True
        self.routes=load("bot.helper.leech_routes","bot/helper/leech_routes.py")
        stub("bot.core.tg_client",TgClient=NS(ID=123))
        stub("bot.helper.ext_utils.db_handler",database=NS())
        stub("bot.helper.ext_utils.task_manager",start_from_queued=AsyncMock(),pre_task_check=AsyncMock(return_value=(None,None)))
        self.files=stub("bot.helper.ext_utils.files_utils",move_and_merge=AsyncMock())
        stub("bot.helper.telegram_helper.bot_commands",BotCommands=NS(BatchRetryCommand="bretry3",CancelTaskCommand=["cancel3","c3"]))
        stub("bot.helper.telegram_helper.filters",CustomFilters=NS(sudo=AsyncMock(return_value=False)))
        self.posts=[]
        self.messages=[]
        self.delays=[]
        async def post(chat,text,**kw):
            self.posts.append((chat,text,kw))
            msg=row(100+len(self.posts),text=text,delete=AsyncMock())
            self.messages.append(msg)
            return msg
        self.delete_links = AsyncMock()
        stub("bot.helper.telegram_helper.message_utils",send_message=post,edit_message=AsyncMock(),delete_links=self.delete_links)
        self.links=load("bot.helper.ext_utils.bulk_links","bot/helper/ext_utils/bulk_links.py")
        self.b=load("bot.helper.batches","bot/helper/batches.py")
        async def tick(_):
            self.delays.append(_)
            await asyncio.sleep(0)
        self.b.asyncio=NS(gather=asyncio.gather,get_running_loop=asyncio.get_running_loop,create_task=asyncio.create_task,Lock=asyncio.Lock,Event=asyncio.Event,
                          sleep=tick,CancelledError=asyncio.CancelledError)
        self.sent=[]
        sent=self.sent
        class Mirror:
            def __init__(self,client,message,**kwargs):
                self.client,self.message,self.mid=client,message,message.id
            async def new_event(self):
                sent.append(self.message)
                self.batch_result="failed" if "bad" in self.message.text else "done"
        self.cls=Mirror
        self.client=NS(get_messages=AsyncMock(),send_document=AsyncMock())
        self.msg=row(20,reply_to_message=row(1,text="a\nb\nc"))
        self.parent=Mirror(self.client,self.msg)
        tree=ast.parse((ROOT/"bot/helper/ext_utils/bot_utils.py").read_text())
        parser=next(n for n in tree.body if getattr(n,"name","")=="arg_parser")
        env={"Config":self.config}
        exec(compile(ast.Module([parser],[]),"parser","exec"),env)
        self.parser=env["arg_parser"]

    async def issue(self, command):
        tokens=command.split()
        args={"link":"","-cv":"","-i":0,"-b":False,"-m":"","-up":""}
        self.parser(tokens[1:],args)
        self.assertTrue(await self.b.dispatch(self.parent,tokens,args))
        if self.b.ACTIVE:
            batch=next(iter(self.b.ACTIVE.values()))
            await asyncio.wait_for(batch.runner,2)
            return batch

    async def test_bulk_delay_cleanup_and_mention(self):
        self.msg.from_user.username="example"
        self.msg.reply_to_message.text="a\nbad\nc"
        self.msg.delete=AsyncMock()
        self.msg.reply_to_message.delete=AsyncMock()
        batch=await self.issue("/l3 -b")
        self.assertEqual(self.delays.count(3),2)
        self.assertEqual(len(self.messages),5)
        for msg in self.messages[:-1]:
            msg.delete.assert_awaited_once()
        self.messages[-1].delete.assert_not_awaited()
        self.assertIn("Bulk · Finished",self.posts[-1][1])
        self.assertIn("Task By · @example",self.posts[-1][1])
        self.assertIn("Completed 2/3 · Failed 1",self.posts[-1][1])
        self.assertIn("/bretry3 "+batch.id,self.posts[-1][1])
        self.assertEqual(self.posts[-1][2],{"message_thread_id":42})
        self.msg.delete.assert_not_awaited()
        self.msg.reply_to_message.delete.assert_not_awaited()
        self.delete_links.assert_not_awaited()

    async def test_delete_only_after_complete_batch(self):
        async def child_run(child):
            self.delete_links.assert_not_awaited()
            child.batch_result = "done"
        self.cls.new_event = child_run
        batch = await self.issue("/l3 -b")
        self.assertEqual(batch.doc["results"], {"0":"done","1":"done","2":"done"})
        self.delete_links.assert_awaited_once()
        self.assertIs(self.delete_links.await_args.args[0], self.msg)
        self.assertEqual(list(self.delete_links.await_args.kwargs["extra_ids"]), [])

    async def test_partial_upload_keeps_batch_source(self):
        async def child_run(child):
            child.batch_result = "done"
            child.batch_keep_sources = True
        self.cls.new_event = child_run
        batch = await self.issue("/l3 -b")
        self.assertTrue(batch.doc["keep_sources"])
        self.delete_links.assert_not_awaited()

    async def test_multi_start_and_final_notification(self):
        self.msg.from_user.first_name="A & B"
        self.client.get_messages.side_effect=[[row(1),row(2)],row(1),row(2)]
        observed=[]
        async def child_run(child):
            generated=child.message
            await child.batch.started(child)
            observed.append((generated.delete.await_count,child.message.id,child.mid,
                             child.message.reply_to_message.id))
            child.batch_result="done"
        self.cls.new_event=child_run
        await self.issue("/l3 -i 2")
        self.assertEqual(observed,[(1,20,102,1),(1,20,103,2)])
        self.assertEqual(self.delays.count(3),1)
        self.assertIn("Multi · Finished",self.posts[-1][1])
        self.assertIn('tg://user?id=10">A &amp; B</a>',self.posts[-1][1])
        self.messages[0].delete.assert_awaited_once()
        self.assertEqual(self.messages[-1].id,104)
        self.delete_links.assert_awaited_once()
        self.assertEqual(list(self.delete_links.await_args.kwargs["extra_ids"]), [1,2])

    async def test_wait_for_queue_and_notification(self):
        batch=await self.issue("/l3 -b")
        anchor=row(702,delete=AsyncMock())
        child=NS(mid=702,message=anchor,batch_result=None,batch_staged=False)
        batch.commands[702]=anchor
        self.b.queued_dl[702]=object()
        await batch.started(child)
        anchor.delete.assert_not_awaited()
        self.b.queued_dl.clear()
        child.batch_reporting=1
        child.batch_result="done"
        task=asyncio.create_task(asyncio.sleep(0))
        batch.running[5]=(child,task)
        await batch.reap()
        anchor.delete.assert_awaited_once()
        self.assertIn(5,batch.running)
        child.batch_reporting=0
        await task
        await batch.reap()
        self.assertFalse(batch.running)
        anchor.delete.assert_awaited_once()

    async def test_single_final_when_private_list_fails(self):
        self.client.send_document.side_effect=ValueError("no PM")
        self.msg.reply_to_message.text="bad"
        await self.issue("/l3 -b")
        self.assertEqual(len(self.posts),3)
        self.assertIn("Failed item numbers: 1",self.posts[-1][1])
        self.assertIn("Bulk · Finished",self.posts[-1][1])

    async def test_final_post_failure_keeps_panel(self):
        batch=await self.issue("/l3 -b")
        panel=batch.panel
        batch.post=AsyncMock(side_effect=RuntimeError("unavailable"))
        batch.last_text=""
        with self.assertLogs("batchtest",level="WARNING"):
            await batch.progress(True)
        panel.delete.assert_not_awaited()
        self.assertIs(self.b.edit_message.await_args.args[0],panel)
        self.assertIn("Bulk · Finished",self.b.edit_message.await_args.args[1])

    async def test_shared_bulk_conversion(self):
        self.parent.is_leech=True
        self.config.BULK_LIMIT=5
        self.config.LEECH_DUMP_CHAT=self.config.AUTO_CYCLE_DUMP_CHAT="-10099|42"
        self.msg.reply_to_message.text="a\nb\nc\nd\ne"
        batch=await self.issue("/leech3@mcmcns3bot -cv mp4 -b")
        self.assertEqual(len(self.sent),5)
        self.assertTrue(all(m.text.endswith(" -cv mp4") for m in self.sent))
        self.assertEqual(list(batch.doc["results"].values()),["done"]*5)

    async def test_reserved_personal_dump_once(self):
        self.parent.is_leech=True
        self.config.LEECH_DUMP_CHAT="-10099|6"
        self.config.AUTO_CYCLE_DUMP_CHAT="-10099|42"
        self.b.user_data[10]={"LEECH_DUMP_CHAT":"u:-10099|42"}
        self.assertIsNone(await self.issue("/leech3 -cv mp4 -b"))
        self.assertFalse(self.sent)
        self.assertEqual(len(self.posts),1)
        self.assertIn("reserved",self.posts[0][1])
        self.assertEqual(self.posts[0][2],{"message_thread_id":42})

    async def test_same_group_routing(self):
        resolve=self.routes.normal_dumps
        cfg=self.config
        cfg.LEECH_DUMP_CHAT=-10099
        cfg.AUTO_CYCLE_DUMP_CHAT="-10099"
        self.assertEqual(await resolve(self.client,{},"",1,None),(-10099,None))
        self.assertEqual(await resolve(self.client,{"LEECH_DUMP_CHAT":"b:-10099"},"",1,None),
                         (-10099,""))
        cfg.LEECH_DUMP_CHAT="b:-10099|6"
        with self.assertRaisesRegex(ValueError,"reserved"):
            await resolve(self.client,{},"",1,None)
        cfg.AUTO_CYCLE_DUMP_CHAT="-10099|42"
        self.assertEqual((await resolve(self.client,{},"",1,None))[0],cfg.LEECH_DUMP_CHAT)
        for enforce in (True,False):
            cfg.ENFORCE_GLOBAL_DUMP=enforce
            with self.assertRaisesRegex(ValueError,"reserved"):
                await resolve(self.client,{},"-10099|42",1,None)
        cfg.LEECH_DUMP_CHAT="b:-10099|42"
        self.assertEqual((await resolve(self.client,{},"",1,None))[0],cfg.LEECH_DUMP_CHAT)
        cfg.LEECH_DUMP_CHAT=""
        with self.assertRaisesRegex(ValueError,"reserved"):
            await resolve(self.client,{},"",-10099,42)
        cfg.AUTO_CYCLE_DUMP_CHAT=""
        self.assertEqual(await resolve(self.client,{},"",-10099,42),(None,""))

    async def test_multi_shared_and_alias_conflict(self):
        self.parent.is_leech=True
        self.config.LEECH_DUMP_CHAT=self.config.AUTO_CYCLE_DUMP_CHAT=-10099
        self.client.get_messages.side_effect=[[row(1)],row(1)]
        await self.issue("/leech -i 1")
        self.assertEqual(len(self.sent),1)
        self.config.LEECH_DUMP_CHAT=-10055
        self.config.UPLOAD_PATHS={"other":"-10099"}
        self.posts.clear()
        self.assertIsNone(await self.issue("/leech -up other -b"))
        self.assertEqual(len(self.posts),1)
        self.assertIn("reserved",self.posts[0][1])

    async def test_bulk_is_independent_and_topic_bound(self):
        self.config.DISABLE_MULTI=True
        self.msg.reply_to_message.text="a\n  \na\nb"
        batch=await self.issue("/clone -b -up remote:")
        self.assertEqual([m.text for m in self.sent],["/clone a -up remote:","/clone b -up remote:"])
        self.assertEqual(batch.doc["duplicates"],1)
        self.assertTrue(all(c==-100123 and k=={"message_thread_id":42} for c,t,k in self.posts))
        self.assertEqual(len(batch.doc["results"]),2)

    async def test_multi_skips_gaps_and_other_topics(self):
        values=[row(1),row(2,thread=45),row(3,sender=99),row(7)]
        async def fetch(chat,ids):
            return values if isinstance(ids,list) else next(r for r in values if r.id==ids)
        self.client.get_messages=fetch
        self.config.DISABLE_BULK=True
        await self.issue("/leech -i 2")
        self.assertEqual([m.reply_to_message_id for m in self.sent],[1,7])
        self.assertTrue(all(k["message_thread_id"]==42 for c,t,k in self.posts))

    async def test_bad_flags_and_limits(self):
        for cmd in ("-i 4","-i -1","-i bad","-b -i 3","-b 3:1","-b :0","-b abc","-b -b"):
            self.assertIsNone(await self.issue("/leech "+cmd))
        self.config.BULK_LIMIT=2
        self.assertIsNone(await self.issue("/leech -b"))
        self.assertFalse(self.sent)
        self.client.get_messages.assert_not_awaited()
        await self.issue("/leech -b 1:")
        self.assertEqual([m.text for m in self.sent],["/leech b","/leech c"])

    async def test_range_and_failed_item(self):
        self.msg.reply_to_message.text="bad\nb\nc"
        batch=await self.issue("/ytdlleech -b :2")
        self.assertEqual(batch.doc["results"],{"0":"failed","1":"done"})
        self.client.send_document.assert_awaited_once()
        self.assertEqual(self.client.send_document.await_args.args[0],10)

    async def test_unlimited_and_file_cleanup(self):
        self.config.BULK_LIMIT=0
        paths=[]
        async def download(file_name):
            path=Path(file_name)
            paths.append(path)
            path.write_bytes(b"\xef\xbb\xbfa\n\nb\nc\nd\n")
            return path
        self.msg.reply_to_message=row(1,text=None,document=NS(file_size=20,file_name="A.TXT",mime_type=None),download=download)
        batch=await self.issue("/qbleech -b")
        self.assertEqual(batch.items,list("abcd"))
        self.assertFalse(paths[0].exists())

    async def test_permission_and_capacity(self):
        batch=await self.issue("/leech -b")
        self.b.ACTIVE[batch.id]=batch
        self.b.non_queued_dl.add(1)
        self.assertFalse(batch.room())
        await self.b.cancel_batch(batch.id,row(22,sender=20))
        self.assertFalse(batch.stopped)
        await self.b.cancel_batch(batch.id,self.msg)
        self.assertTrue(batch.stopped)

    async def test_recovery_skips_confirmed(self):
        batch=await self.issue("/leech -b")
        batch.doc["results"]={"0":"done"}
        self.sent.clear()
        self.b.TgClient.bot=self.client
        self.client.get_messages.return_value=self.msg
        self.b.CustomFilters.authorized=AsyncMock(return_value=True)
        async def docs():
            yield batch.doc
        db=NS(find=lambda _:NS(batch_size=lambda _:docs()),update_one=AsyncMock(),delete_one=AsyncMock())
        self.b.collection=lambda:db
        self.config.DATABASE_URL="enabled"
        for module,cls in (("mirror_leech","Mirror"),("clone","Clone"),("ytdlp","YtDlp")):
            stub("bot.modules."+module,**{cls:self.cls})
        await self.b.recover_batches()
        await asyncio.wait_for(self.b.ACTIVE[batch.id].runner,2)
        self.assertEqual([m.text for m in self.sent],["/leech b","/leech c"])
        db.delete_one.assert_awaited_once()

    async def test_retry_is_owner_and_topic_bound(self):
        self.msg.reply_to_message.text="a\nbad\nc"
        batch=await self.issue("/leech -b")
        cmd="/bretry3 "+batch.id
        for msg in (row(31,thread=999,text=cmd),row(32,sender=555,text=cmd)):
            await self.b.retry_failed(self.client,msg)
            self.assertFalse(self.b.ACTIVE)
        self.sent.clear()
        await self.b.retry_failed(self.client,row(33,text=cmd))
        retry=next(iter(self.b.ACTIVE.values()))
        await asyncio.wait_for(retry.runner,2)
        self.assertEqual([m.text for m in self.sent],["/leech bad"])
        self.assertNotIn(batch.id,self.b.RETRIES)

    async def test_empty_items_and_nested_flags(self):
        for text in ("a -b","a -ac 50","a -i 3","   "):
            self.msg.reply_to_message.text=text
            self.assertIsNone(await self.issue("/qbleech -b"))
        self.assertFalse(self.sent)

    async def test_both_disable_switches(self):
        self.config.DISABLE_MULTI=True
        self.config.DISABLE_BULK=True
        self.assertIsNone(await self.issue("/leech -i 2"))
        self.assertIsNone(await self.issue("/leech -b"))
        self.assertFalse(self.sent)

    async def test_normal_chat_no_topic_argument(self):
        self.msg.message_thread_id=None
        await self.issue("/leech -b")
        self.assertTrue(all(not kw for c,t,kw in self.posts))

    async def test_cancel_preparing_and_active(self):
        batch=await self.issue("/leech -b")
        child=NS(mid=5,batch_staged=False,batch_result=None)
        engine=NS(cancel_task=AsyncMock())
        self.b.task_dict[5]=NS(listener=child,task=lambda:engine)
        pending=asyncio.create_task(asyncio.sleep(10))
        batch.running={0:(child,None),1:(NS(mid=6,batch_result=None,batch_staged=False),pending)}
        self.b.non_queued_dl.add(6)
        await batch.cancel()
        self.assertTrue(pending.cancelled())
        self.assertNotIn(6,self.b.non_queued_dl)
        engine.cancel_task.assert_awaited_once()

    async def test_topic_reply_route(self):
        client=NS(send_message=AsyncMock())
        env={"TgClient":NS(bot=client), "ParseMode":NS(HTML="html"), "themed_message":lambda x:x}
        nodes=ast.parse((ROOT/"bot/helper/telegram_helper/message_utils.py").read_text()).body
        send=next(node for node in nodes if getattr(node,"name","")=="send_message")
        exec(compile(ast.Module([send],[]),"message_utils","exec"),env)
        await self.issue("/leech -b")
        await env["send_message"](self.sent[0],"Status")
        kwargs=client.send_message.await_args.kwargs
        self.assertEqual(kwargs["message_thread_id"],42)
        self.assertEqual(kwargs["chat_id"],-100123)
        self.assertEqual(kwargs["reply_to_message_id"],self.sent[0].id)

    async def test_batch_parser_in_all_handlers(self):
        for filename, name in (("clone","Clone"),("mirror_leech","Mirror"),("ytdlp","YtDlp")):
            tree=ast.parse((ROOT/f"bot/modules/{filename}.py").read_text())
            cls=next(n for n in tree.body if getattr(n,"name","")==name)
            method=next(n for n in cls.body if getattr(n,"name","")=="new_event")
            env=dict(__package__="bot.modules",ordered_task=lambda fn:fn,arg_parser=self.parser,
                     pre_task_check=AsyncMock(return_value=(None,None)))
            exec(compile(ast.Module([method],[]),"handler","exec"),env)
            self.msg.text="/leech -b :2"
            self.parent.is_qbit=False
            await env["new_event"](self.parent)
            batch=next(iter(self.b.ACTIVE.values()))
            await asyncio.wait_for(batch.runner,2)
            self.assertEqual(batch.items,["a","b"])
            self.assertEqual([m.text for m in self.sent],["/leech a","/leech b"])
            self.sent.clear()

    async def test_folder_releases_slot(self):
        batch=await self.issue("/leech -b")
        a=NS(mid=3,dir="/a",folder_name="/group",batch_index=0)
        b=NS(mid=4,dir="/b",folder_name="/group",batch_index=1)
        self.b.task_dict[3]=a
        self.b.non_queued_dl.add(3)
        pending=asyncio.create_task(batch.collect(a))
        await asyncio.sleep(0)
        self.assertFalse(self.b.non_queued_dl)
        self.assertNotIn(3,self.b.task_dict)
        self.assertFalse(await batch.collect(b))
        self.files.move_and_merge.assert_awaited_once_with("/b/group","/a/group",4)
        batch.groups["/group"][1].set()
        self.assertTrue(await asyncio.wait_for(pending,1))
        self.assertIs(self.b.task_dict[3],a)


if __name__ == "__main__":
    unittest.main()
