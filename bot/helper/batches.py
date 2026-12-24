"""Bounded Multi/Bulk dispatch. Each child uses its normal transfer engine."""
import asyncio
from contextlib import suppress
from copy import copy
from html import escape
from io import BytesIO
from secrets import token_hex
from time import monotonic, time

from .. import (LOGGER, intervals, task_dict, task_dict_lock, non_queued_dl, non_queued_up,
                queue_dict_lock, queued_dl, user_data)
from ..core.config_manager import Config
from ..core.tg_client import TgClient
from .leech_routes import normal_dumps, upload_path
from .ext_utils.bulk_links import extract_bulk_links
from .ext_utils.db_handler import database
from .ext_utils.task_manager import start_from_queued
from .telegram_helper.bot_commands import BotCommands
from .telegram_helper.filters import CustomFilters
from .telegram_helper.message_utils import send_message, edit_message, delete_links

COMMAND_DELAY = 3
ACTIVE = {}
# Keep retry data separate from live jobs and never retain complete listener graphs.
RETRIES = {}
RETRY_BUDGET = 4 * 1024 * 1024


def remember_failures(batch, indexes):
    items = [batch.items[i] for i in sorted(indexes)]
    job = dict(batch.doc, items=items, results={}, duplicates=0)
    size = sum(64 + len(str(x).encode()) for x in items)
    if size > RETRY_BUDGET:
        return False
    while RETRIES and (len(RETRIES) >= 16 or sum(r[0] for r in RETRIES.values()) + size > RETRY_BUDGET):
        RETRIES.pop(next(iter(RETRIES)))
    RETRIES[batch.id] = (size, job, batch.handler)
    asyncio.get_running_loop().call_later(3600, RETRIES.pop, batch.id, None)
    return True


async def retry_failed(client, message):
    from .ext_utils.task_manager import pre_task_check
    fields = message.text.split()
    tag = fields[1] if len(fields)==2 else ""
    thread = topic(message)
    kwargs = {"message_thread_id":thread} if thread else {}
    entry = RETRIES.get(tag)
    if not entry:
        return await send_message(message.chat.id,"No saved failures for this ID. Retry within one hour of completion.",**kwargs)
    _, doc, handler = entry
    if (doc["owner"],doc["chat"],doc["thread"]) != (author(message),message.chat.id,thread):
        return await send_message(message.chat.id,"Retry from the original account and topic.",**kwargs)
    error, buttons = await pre_task_check(message)
    if error:
        return await send_message(message.chat.id,error,buttons,**kwargs)
    try:
        check_limit(doc["kind"],len(doc["items"]))
        if RETRIES.pop(tag,None) is None:
            return
        try:
            await launch(client,message,handler,dict(doc,_id="batch"+token_hex(6),origin=message.id,created=time()))
        except Exception:
            RETRIES[tag] = entry
            raise
    except ValueError as exc:
        await send_message(message.chat.id,escape(str(exc)),**kwargs)
    except Exception:
        LOGGER.exception("Could not retry batch")
        await send_message(message.chat.id,"Unable to save retry. Try again later.",**kwargs)

MODES = ("is_leech", "is_qbit", "is_jd", "is_nzb", "is_seedr", "is_uphoster")


def topic(msg):
    if getattr(msg, "is_topic_message", False):
        return (getattr(msg, "message_thread_id", None)
                or getattr(msg, "reply_to_top_message_id", None)
                or getattr(getattr(msg, "reply_to_message", None), "message_thread_id", None))
    return getattr(msg, "message_thread_id", None)


def author(msg):
    return getattr(msg.from_user or getattr(msg, "sender_chat", None), "id", None)


def collection():
    if Config.DATABASE_URL:
        if database._return or database.db is None:
            raise ValueError("Batch storage is temporarily unavailable.")
        return database.db.download_batches[str(TgClient.ID)]


def check_limit(kind, count):
    if getattr(Config, "DISABLE_" + kind):
        raise ValueError(f"{kind.title()} downloads are disabled.")
    limit = int(getattr(Config, kind + "_LIMIT") or 0)
    if limit < 0:
        raise ValueError(f"{kind}_LIMIT must be zero or positive.")
    if limit and count > limit:
        raise ValueError(f"{kind.title()} limit is {limit}. Requested {count}.")


async def multi_ids(client, message, count):
    first = message.reply_to_message
    if first.id >= message.id or topic(first) != topic(message):
        raise ValueError("Reply to the first source in this topic.")
    ids = []
    if not author(first):
        raise ValueError("Cannot verify the sender of the first message.")
    # Only look backwards from the command. Exclude other senders and topics.
    for start in range(first.id, message.id, 100):
        rows = await client.get_messages(message.chat.id, list(range(start, min(start+100, message.id))))
        for row in sorted(rows, key=lambda x: x.id):
            if (row.empty or row.service or topic(row) != topic(message)
                    or author(row) != author(first) or not (row.text or row.media)):
                continue
            ids.append(row.id)
            if len(ids) == count:
                return ids
    raise ValueError(f"Found {len(ids)} of {count} items from the same sender in this topic. "
                     "Reduce -i or reply to an earlier source.")


async def dispatch(parent, tokens, args, links=None):
    """Return True when this is a batch command, including rejected batches."""
    flags = [x for x in tokens[1:] if x in ("-b", "-i")]
    if not flags and links is None:
        return False
    msg = parent.message
    thread = topic(msg)
    if getattr(msg, "is_topic_message", False) and not thread:
        LOGGER.warning("Cannot determine batch topic for message %s", msg.id)
        await msg.reply("Could not identify this topic. Please resend the command here.", quote=True)
        return True
    kwargs = {"message_thread_id": thread} if thread else {}
    try:
        if getattr(parent, "batch", None) or len(flags) > 1:
            raise ValueError("Use one batch flag only. Nested batches are unsupported.")
        if "-ac" in tokens:
            raise ValueError("Auto Cycle accepts a single torrent. Remove -ac for a batch.")
        duplicates = 0
        source_sender = None
        if links is not None:
            kind = "MULTI"
            check_limit(kind, len(links))
            items = links
            options = tokens[2:] if args["link"] else tokens[1:]
        else:
            if args["link"] or not msg.reply_to_message or msg.reply_to_message.empty:
                raise ValueError("Reply to the first message with -i COUNT or a list with -b.")
            flag = flags[0]
            kind = "BULK" if flag == "-b" else "MULTI"
            check_limit(kind, 0)
            value = args[flag]
            if kind == "BULK":
                items, duplicates = await extract_bulk_links(msg.reply_to_message, value, int(Config.BULK_LIMIT or 0))
            else:
                if not str(value).isdecimal() or int(value) < 1:
                    raise ValueError("Use -i followed by a positive whole number.")
                check_limit(kind, int(value))
                source_sender = author(msg.reply_to_message)
                items = await multi_ids(parent.client, msg, int(value))
            index = tokens.index(flag)
            options = tokens[1:index] + tokens[index + (1 if value is True else 2):]
        doc = dict(_id="batch"+token_hex(6), kind=kind, chat=msg.chat.id, thread=thread,
                   origin=msg.id, owner=author(msg), sender=source_sender, command=tokens[0],
                   handler=type(parent).__name__, modes={k:getattr(parent,k,False) for k in MODES},
                   items=items, options=" ".join(options), duplicates=duplicates,
                   results={}, created=time(), state="running")
        if doc["modes"]["is_leech"]:
            doc["shared_up"] = args.get("-up", "")
        await launch(parent.client, msg, type(parent), doc)
    except ValueError as exc:
        await send_message(msg.chat.id, escape(str(exc)), **kwargs)
    except Exception:
        LOGGER.exception("Batch admission failed")
        await send_message(msg.chat.id, "Unable to read or save this batch. Check the bot log.", **kwargs)
    return True


async def launch(client, msg, handler, doc, restored=False):
    # Older saved jobs lack parsed options. They retain per-child validation.
    if "shared_up" in doc and Config.AUTO_CYCLE_DUMP_CHAT:
        prefs = user_data.get(doc["owner"], {})
        # Individual bulk lines may override their destination independently.
        has_custom = any(isinstance(item, str) and "-up" in item.split()
                         for item in doc["items"])
        if not has_custom:
            await normal_dumps(client, prefs, upload_path(doc["shared_up"], prefs),
                               doc["chat"], doc["thread"])
    batch = Batch(client, msg, handler, doc)
    if batch.db is not None and not restored:
        await batch.db.insert_one(doc.copy())
    ACTIVE[doc["_id"]] = batch
    batch.runner = asyncio.create_task(batch.run())


class Batch:
    def __init__(self, client, msg, handler, doc):
        self.client, self.msg, self.handler = client, msg, handler
        self.doc, self.db = doc, collection()
        self.id, self.items = doc["_id"], doc["items"]
        self.kwargs = {"message_thread_id": doc["thread"]} if doc["thread"] else {}
        self.running, self.groups = {}, {}
        self.panel = None
        self.stopped = False
        self.lock = asyncio.Lock()
        self.last_edit = -100
        self.last_text = ""
        self.retry_available = False
        self.failed_note = ""
        self.commands = {}

    async def remove_command(self, child):
        """Only delete messages that this batch generated."""
        anchor = self.commands.pop(child.mid, None)
        if anchor is None:
            return
        try:
            await anchor.delete()
        except Exception:
            LOGGER.warning("Could not remove batch command %s", child.mid, exc_info=True)
            self.commands[child.mid] = anchor

    async def started(self, child):
        """Keep the unique task ID but route later replies to the original command."""
        if not getattr(child, "batch_started", False):
            reply = copy(child.message)
            reply.id = self.doc["origin"]
            reply.task_id = child.mid
            child.message = reply
            child.batch_started = True
        if child.mid not in queued_dl and not getattr(child, "batch_cleanup_attempted", False):
            child.batch_cleanup_attempted = True
            await self.remove_command(child)

    def requester(self):
        user = self.msg.from_user
        sender = user or self.msg.sender_chat
        username = getattr(sender, "username", None)
        if username:
            return "@" + escape(username)
        name = escape(getattr(sender, "first_name", None) or
                      getattr(sender, "title", None) or str(self.doc["owner"]))
        if user and self.doc["owner"] > 0:
            return f'<a href="tg://user?id={self.doc["owner"]}">{name}</a>'
        return name

    async def post(self, text, **kwargs):
        panel = await send_message(self.doc["chat"], text, **self.kwargs, **kwargs)
        if not getattr(panel, "id", None):
            raise RuntimeError("Telegram did not accept the batch message")
        return panel

    async def progress(self, final=False):
        if not final and monotonic() - self.last_edit < 8:
            return
        results = self.doc["results"]
        ok = sum(v == "done" for v in results.values())
        failed = len(results) - ok
        state = "Cancelled" if self.stopped else "Finished" if final else "Running"
        text = (f"<b>[ MONARCH // CLOUD ]</b>\n<b>{self.doc['kind'].title()} · {state}</b> · <code>{self.id}</code>\n"
                f"├ Completed {ok}/{len(self.items)} · Failed {failed} · Duplicates {self.doc['duplicates']}")
        if not final:
            text += (f"\n├ Active {len(self.running)} · Remaining {len(self.items)-len(results)}"
                     f"\n└ <b>STOP</b>  /{BotCommands.CancelTaskCommand[1]}_{self.id}")
        if final and self.retry_available:
            text += f"\n├ Retry failed items · <code>/{BotCommands.BatchRetryCommand} {self.id}</code>"
        if final:
            text += self.failed_note + f"\n└ Task By · {self.requester()}"
        if text != self.last_text:
            if final and self.panel is not None:
                old = self.panel
                try:
                    self.panel = await self.post(text)
                except Exception:
                    # Preserve the result if Telegram refuses a fresh message.
                    LOGGER.warning("Could not post batch result %s", self.id, exc_info=True)
                    await edit_message(old, text)
                else:
                    try:
                        await old.delete()
                    except Exception:
                        LOGGER.warning("Could not remove progress panel %s", self.id)
            elif self.panel is None:
                self.panel = await self.post(text)
            else:
                await edit_message(self.panel, text)
            self.last_text = text
        self.last_edit = monotonic()

    async def record(self, indexes, value, keep_sources=False):
        fields = {str(i):value for i in indexes}
        updates = {f"results.{k}":v for k,v in fields.items()}
        if keep_sources:
            updates["keep_sources"] = True
        if self.db is not None:
            for attempt in range(3):
                try:
                    await self.db.update_one({"_id":self.id}, {"$set":updates})
                    break
                except Exception:
                    if attempt == 2:
                        raise
                    await asyncio.sleep(2 ** attempt)
        self.doc["results"].update(fields)
        if keep_sources:
            self.doc["keep_sources"] = True

    def room(self):
        # Bound preprocessing and queued children even with unlimited engine slots.
        total = int(Config.QUEUE_ALL or 0)
        dl = int(Config.QUEUE_DOWNLOAD or 0)
        up = int(Config.QUEUE_UPLOAD or 0)
        window = total or ((dl or 2) + (up or 2))
        if self.doc["handler"] == "Clone":
            return len(self.running) < max(1, min(total or up or 2, 16)) and self.within_limits()
        if len(self.running) >= max(1, min(window, 16)) or queued_dl:
            return False
        if total > 0 and len(non_queued_dl) + len(non_queued_up) >= total:
            return False
        if total <= 0 and dl > 0 and len(non_queued_dl) >= dl:
            return False
        return self.within_limits()

    def within_limits(self):
        if self.sudo:
            return True
        uid = self.doc["owner"]
        prefs = user_data.get(uid, {})
        preparing = [batch.doc["owner"] for batch in ACTIVE.values()
                     for child, task in batch.running.values()
                     if child.mid not in task_dict and not task.done() and not child.batch_staged]
        for limit, count in (
            (prefs.get("bmax_tasks",Config.BOT_MAX_TASKS), len(task_dict) + len(preparing)),
            (prefs.get("maxtask",Config.USER_MAX_TASKS), preparing.count(uid)
             + sum(t.listener.user_id==uid for t in task_dict.values())),
        ):
            if int(limit or 0) > 0 and count >= int(limit):
                return False
        return True

    async def start_item(self, i):
        value = self.items[i]
        source = None
        if isinstance(value, int):
            source = await self.client.get_messages(self.doc["chat"],value)
            if (not source or source.empty or topic(source)!=self.doc["thread"]
                    or author(source)!=self.doc["sender"]):
                raise ValueError("Missing source or changed topic/sender")
            value = ""
        # A real message gives the normal engines a unique task ID and reply target.
        # Do not repost credentials, raw magnet links or per-item options in chat.
        msg = await self.post(f"<b>{escape(self.doc['command'])}</b> · {i+1}/{len(self.items)}"
                              f" · <code>{self.id}</code>")
        if self.stopped or intervals["stopAll"]:
            with suppress(Exception):
                await msg.delete()
            return
        msg.text = " ".join(x for x in (self.doc["command"],value,self.doc["options"]) if x)
        msg.from_user, msg.sender_chat = self.msg.from_user, self.msg.sender_chat
        msg.reply_to_message = source
        msg.reply_to_message_id = source.id if source else None
        msg._batch_child = True
        msg._batch_topic = self.doc["thread"]
        msg.message_thread_id = self.doc["thread"]
        msg.is_topic_message = bool(self.doc["thread"])
        child = self.handler(client=self.client, message=msg, **self.doc["modes"])
        self.commands[child.mid] = msg
        child.batch, child.batch_index = self, i
        child.batch_result = None
        child.batch_staged = False
        task = asyncio.create_task(child.new_event())
        self.running[i] = child, task
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())

    async def collect(self, child):
        """Park one completed download per -m folder outside transfer slots."""
        from .ext_utils.files_utils import move_and_merge
        child.seed = False
        async with queue_dict_lock:
            non_queued_dl.discard(child.mid)
        await start_from_queued(child.mid)
        async with self.lock:
            if self.stopped:
                raise RuntimeError("Batch stopped")
            folder = child.folder_name
            if folder not in self.groups:
                async with task_dict_lock:
                    saved = task_dict.pop(child.mid)
                event = asyncio.Event()
                self.groups[folder] = (child, event, [child.batch_index])
                child.batch_restored = asyncio.Event()
                child.batch_staged = True
            else:
                owner, _, indexes = self.groups[folder]
                await move_and_merge(child.dir+folder, owner.dir+folder, child.mid)
                indexes.append(child.batch_index)
                child.batch_merged = True
                return False
        await event.wait()
        async with task_dict_lock:
            task_dict[child.mid] = saved
        child.batch_restored.set()
        if self.stopped:
            await child.on_upload_error("Batch cancelled")
            return False
        return True

    async def reap(self):
        for i,(child,task) in list(self.running.items()):
            if (getattr(child, "batch_started", False)
                    and not getattr(child, "batch_cleanup_attempted", False)
                    and child.mid not in queued_dl):
                await self.started(child)
            if getattr(child, "batch_reporting", 0):
                continue
            if child.batch_staged:
                self.running.pop(i)
                continue
            if task.done() and not task.cancelled() and task.exception():
                exc = task.exception()
                LOGGER.error("Batch %s item %d: %s",self.id,i+1,type(exc).__name__)
                if child.batch_result is None:
                    await child.on_download_error("Batch item failed")
            if child.batch_result is None and (not task.done() or child.mid in task_dict):
                continue
            self.running.pop(i)
            await self.remove_command(child)
            if not getattr(child,"batch_merged",False):
                await self.record([i],child.batch_result or "failed",
                                  getattr(child, "batch_keep_sources", False))

    async def run(self):
        try:
            self.sudo = await CustomFilters.sudo("",self.msg)
            await self.progress()
            dispatched = False
            for i in range(len(self.items)):
                if str(i) in self.doc["results"]:
                    continue
                if dispatched:
                    await asyncio.sleep(COMMAND_DELAY)
                dispatched = True
                while not self.stopped and not intervals["stopAll"]:
                    await self.reap()
                    await self.progress()
                    if self.room():
                        break
                    await asyncio.sleep(1)
                if self.stopped or intervals["stopAll"]:
                    break
                try:
                    for attempt in range(3):
                        try:
                            await self.start_item(i)
                            break
                        except (TimeoutError, ConnectionError):
                            if self.stopped or attempt == 2:
                                raise
                            await asyncio.sleep(2 ** attempt)
                except Exception as exc:
                    LOGGER.warning("Batch %s item %d: %s",self.id,i+1,type(exc).__name__)
                    await self.record([i],"failed")
            while self.running and not self.stopped and not intervals["stopAll"]:
                await self.reap()
                await self.progress()
                await asyncio.sleep(1)
            if intervals["stopAll"]:
                return
            for child,event,indexes in list(self.groups.values()):
                event.set()
                if self.stopped:
                    continue
                await child.batch_restored.wait()
                while (not child.batch_result or getattr(child, "batch_reporting", 0)) and not self.stopped and not intervals["stopAll"]:
                    if not getattr(child, "batch_reporting", 0) and (child.is_cancelled or child.mid not in task_dict):
                        child.batch_result = "failed"
                        break
                    await asyncio.sleep(1)
                if intervals["stopAll"]:
                    return
                if child.batch_result:
                    await self.record(indexes,child.batch_result,
                                      getattr(child, "batch_keep_sources", False))
                    await self.remove_command(child)
            if self.db is not None:
                await self.db.delete_one({"_id":self.id})
            failed = [int(i) for i,v in self.doc["results"].items() if v=="failed"]
            if failed and not self.stopped:
                self.retry_available = remember_failures(self, failed)
                data = BytesIO()
                data.name = "failed_links.txt"
                for index in sorted(failed):
                    item = self.items[index]
                    if isinstance(item,int):
                        item = f"Telegram message ID {item}"
                    data.write((item+"\n").encode())
                data.seek(0)
                # Original options can contain secrets. Only deliver to the owner privately.
                if self.msg.from_user:
                    try:
                        await self.client.send_document(self.doc["owner"],data,caption=f"Failed items · {self.id}")
                    except Exception:
                        self.failed_note = "\nCould not send the failed list privately."
                if self.failed_note or not self.msg.from_user:
                    self.failed_note += "\nFailed item numbers: " + ", ".join(
                        str(i+1) for i in sorted(failed)[:50])
            await self.progress(True)
            if (
                not self.stopped and not intervals["stopAll"]
                and not self.doc.get("keep_sources")
                and len(self.doc["results"]) == len(self.items)
                and all(value == "done" for value in self.doc["results"].values())
            ):
                # Delete only after every child has reached a durable successful result.
                extra = (i for i in self.items if isinstance(i, int))
                await delete_links(self.msg, extra_ids=extra)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.stopped = True
            LOGGER.exception("Batch %s interrupted",self.id)
            with suppress(Exception):
                await self.post(f"Batch {self.id} interrupted. Check the bot log.")
        finally:
            if intervals["stopAll"]:
                self.stopped = True
            for _,event,_ in self.groups.values():
                event.set()
            ACTIVE.pop(self.id,None)
            for anchor in list(self.commands.values()):
                with suppress(Exception):
                    await anchor.delete()
            self.commands.clear()


    async def cancel(self):
        self.stopped = True
        if self.db is not None:
            try:
                await self.db.delete_one({"_id": self.id})
            except Exception:
                LOGGER.exception("Could not persist batch cancellation")
                with suppress(Exception):
                    await self.post("Could not save cancellation. Pending items may resume after restart.")
        children = list(self.running.values())
        for child,event,_ in list(self.groups.values()):
            event.set()
            children.append((child,None))
        for child,task in children:
            if child.batch_result:
                continue
            try:
                status = task_dict.get(child.mid)
                if status and status.listener is child:
                    await status.task().cancel_task()
                elif task and not task.done() and not child.batch_staged:
                    child.is_cancelled = True
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    async with queue_dict_lock:
                        non_queued_dl.discard(child.mid)
                        non_queued_up.discard(child.mid)
                        queued_dl.pop(child.mid, None)
                    await start_from_queued(child.mid)
            except Exception:
                LOGGER.exception("Batch cancellation failed for %s",child.mid)


async def cancel_batch(tag, message):
    batch = ACTIVE.get(tag)
    if not batch:
        return "Batch not found or already finished."
    if author(message) != batch.doc["owner"] and not await CustomFilters.sudo("",message):
        return "Only the batch owner or a sudo user can cancel this batch."
    await batch.cancel()
    return "Batch cancellation requested."


async def recover_batches():
    if not Config.DATABASE_URL:
        return
    from ..modules.mirror_leech import Mirror
    from ..modules.clone import Clone
    from ..modules.ytdlp import YtDlp
    handlers = {cls.__name__:cls for cls in (Mirror, Clone, YtDlp)}
    try:
        db = collection()
        async for doc in db.find({"state":"running"}).batch_size(1):
            try:
                msg = await TgClient.bot.get_messages(doc["chat"],doc["origin"])
                if (msg.empty or author(msg)!=doc["owner"] or topic(msg)!=doc["thread"]
                        or not await CustomFilters.authorized("",msg)):
                    raise ValueError("Original command or authorization unavailable")
                check_limit(doc["kind"],len(doc["items"])+doc["duplicates"])
                if doc["_id"] not in ACTIVE:
                    await launch(TgClient.bot,msg,handlers[doc["handler"]],doc,True)
            except Exception as exc:
                LOGGER.warning("Cannot resume batch %s: %s",doc["_id"],type(exc).__name__)
                kwargs={"message_thread_id":doc["thread"]} if doc["thread"] else {}
                await send_message(doc["chat"],f"Batch {doc['_id']} paused. Check the original command, permissions and limits.",**kwargs)
    except Exception:
        LOGGER.exception("Batch recovery failed")
