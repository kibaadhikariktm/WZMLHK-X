"""Offline selector tests against mock engines, real task state, and private socket."""
import asyncio
import importlib
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]


def test_selector_v2():
    import subprocess
    subprocess.run([sys.executable,str(__file__)], check=True)


if __name__ == '__main__':
    sys.path.insert(0,str(ROOT))
    for name in ('bot','bot.helper','bot.helper.ext_utils','bot.core','bot.helper.telegram_helper'):
        mod=types.ModuleType(name)
        mod.__path__=[str(ROOT.joinpath(*name.split('.')))]
        sys.modules[name]=mod
    bot=sys.modules['bot']
    bot.LOGGER=logging.getLogger('selector-test')
    bot.DOWNLOAD_DIR=tempfile.gettempdir()
    bot.task_dict={};bot.task_dict_lock=asyncio.Lock();bot.non_queued_dl=set();bot.non_queued_up=set()
    bot.sabnzbd_client=NS()
    def stub(name,**values):
        m=types.ModuleType(name);m.__dict__.update(values);sys.modules[name]=m
    config=NS(WEB_PINCODE=True,STORAGE_LIMIT=1,TORRENT_LIMIT=0,LEECH_LIMIT=0,DIRECT_LIMIT=0,NZB_LIMIT=0)
    stub('bot.core.config_manager',Config=config)
    manager=NS(qbittorrent=NS(),aria2=None)
    stub('bot.core.torrent_manager',TorrentManager=manager)
    stub('bot.helper.telegram_helper.filters',CustomFilters=NS(sudo=AsyncMock(return_value=False)))
    stub('bot.helper.ext_utils.task_manager',limit_checker=AsyncMock(return_value=None))
    stub('bot.helper.telegram_helper.message_utils',send_message=AsyncMock())
    from bot.helper.ext_utils import selection_session as sel
    from bot.helper.ext_utils.file_filters import FileFilter
    from web.selector_protocol import request

    class QB:
        def __init__(self):
            self.rows=[NS(index=i,name=f'pack/{i}.mp4',size=sel.GIB,progress=0,priority=1) for i in range(10)]
            self.rows[0].name='pack/sample.mp4'
            self.state='stoppedDL';self.start=AsyncMock();self.apply=True;self.calls=[]
        async def info(self,hashes):return [NS(hash=hashes[0],tags=['1'],state=self.state,save_path=bot.DOWNLOAD_DIR)]
        async def files(self,gid):return self.rows
        async def file_prio(self,hash,id,priority):
            self.calls.append((list(id),priority))
            if self.apply:
                for r in self.rows:
                    if r.index in id:r.priority=priority
        async def rename_file(self,hash,old_path,new_path):
            for r in self.rows:
                if r.name==old_path:r.name=new_path
        async def rename_folder(self,hash,old_path,new_path):
            for r in self.rows:
                if r.name.startswith(old_path+'/'):r.name=new_path+r.name[len(old_path):]

    class Cases(unittest.IsolatedAsyncioTestCase):
        async def asyncSetUp(self):
            bot.task_dict.clear();bot.non_queued_dl.clear();bot.non_queued_up.clear()
            config.WEB_PINCODE=True;config.TORRENT_LIMIT=0; config.STORAGE_LIMIT=1
            # Asyncio locks can bind to a loop during contention; keep each case isolated.
            sel._commit_lock=asyncio.Lock()
            sel._rpc_slots=asyncio.Semaphore(3)
            self.q=QB();manager.qbittorrent.torrents=self.q
            self.l=NS(mid=1,dir=bot.DOWNLOAD_DIR,name='pack',size=0,is_cancelled=False,is_qbit=True,is_nzb=False,is_torrent=True,is_leech=True,seed=False,compress=False,extract=False,message=None,file_filter=FileFilter('', 'sample',early=True))
            self.task=NS(listener=self.l,queued=False);bot.task_dict[1]=self.task
            self.session=sel.open_session(self.l,'a'*40)
            self.patch=patch.object(sel,'disk_usage',return_value=NS(free=100*sel.GIB));self.patch.start();self.addCleanup(self.patch.stop)
        async def rpc(self,op='get',**more):
            return await sel.handle(dict(token=self.session.token,pin=self.session.pin,op=op,**more))
        async def save(self,ids):
            d=await self.rpc();return await self.rpc('save',ids=ids,revision=d['revision'],version=d['version'])
        async def test_staged_save_confirm_and_invalidate(self):
            d=await self.rpc();self.assertTrue(d['files'][0]['blocked']);self.assertFalse(d['files'][0]['selected'])
            self.assertEqual((await self.save(['1','2']))['size'],2*sel.GIB)
            self.assertFalse(self.q.calls) # No file priorities changed by web save.
            self.q.start.assert_not_awaited()
            self.assertEqual((await self.rpc())['files'][2]['selected'],True)
            self.assertEqual(await sel.confirm(self.task,self.session.gid),(2,2*sel.GIB))
            self.assertEqual({r.index for r in self.q.rows if r.priority},{1,2})
            self.assertEqual(self.l.manual_selected_paths,{'pack/1.mp4','pack/2.mp4'})
            self.assertFalse(self.l.selection_pending);self.q.start.assert_awaited_once()
            with self.assertRaises(ValueError):await self.rpc()
        async def test_invalid_ids_empty_blocked_stale_and_pin(self):
            for ids in ([],['0'],['bad'],[1]):
                with self.assertRaises(ValueError):await self.save(ids)
            with self.assertRaises(ValueError):await sel.handle({'token':self.session.token,'pin':'000000' if self.session.pin!='000000' else '111111','op':'get'})
            d=await self.rpc();await self.save(['1'])
            with self.assertRaises(ValueError):await self.rpc('save',ids=['2'],revision=d['revision'],version=d['version'])
            with self.assertRaises(ValueError):await sel.confirm(self.task,self.session.gid,nonce='wrong')
            self.q.start.assert_not_awaited()
        async def test_storage_and_task_limits(self):
            config.TORRENT_LIMIT=2
            with self.assertRaises(ValueError):await self.save(['1','2'])
            config.TORRENT_LIMIT=0
            with patch.object(sel,'disk_usage',return_value=NS(free=2*sel.GIB)):
                with self.assertRaises(ValueError):await self.save(['1','2'])
            await self.save(['1','2'])
            with patch.object(sel,'disk_usage',return_value=NS(free=2*sel.GIB)):
                with self.assertRaises(ValueError):await sel.confirm(self.task,self.session.gid)
            self.q.start.assert_not_awaited()
        async def test_priority_failure_never_resume(self):
            await self.save(['1']);self.q.apply=False
            with patch.object(sel.asyncio,'sleep',AsyncMock()):
                with self.assertRaisesRegex(ValueError,'verify'):await sel.confirm(self.task,self.session.gid)
            self.q.start.assert_not_awaited();self.assertTrue(self.l.selection_pending)
        async def test_queue_slot_before_confirmation(self):
            self.task.queued=True;starter=AsyncMock()
            self.assertFalse(await sel.queued_resume(self.l,starter));starter.assert_not_awaited()
            self.assertFalse(self.task.queued);await self.save(['1'])
            await sel.confirm(self.task,self.session.gid);self.q.start.assert_awaited_once()
        async def test_confirmation_before_queue_slot(self):
            self.task.queued=True;await self.save(['1']);await sel.confirm(self.task,self.session.gid)
            self.q.start.assert_not_awaited();self.assertTrue(self.l.selection_committed)
            self.assertTrue(await sel.queued_resume(self.l,AsyncMock()));self.q.start.assert_awaited_once()
        async def test_queue_capacity_changed(self):
            self.task.queued=True;await self.save(['1','2']);await sel.confirm(self.task,self.session.gid)
            with patch.object(sel,'disk_usage',return_value=NS(free=2*sel.GIB)):
                self.assertFalse(await sel.queued_resume(self.l,AsyncMock()))
            self.assertTrue(self.l.selection_pending);self.q.start.assert_not_awaited()
        async def test_rename_expiry_and_wrong_state(self):
            d=await self.rpc()
            result=await self.rpc('rename',path='pack/1.mp4',kind='file',name='renamed.mp4',revision=d['revision'],version=d['version'])
            self.assertTrue(any(r['path']=='pack/renamed.mp4' for r in result['files']))
            self.q.state='downloading'
            with self.assertRaisesRegex(ValueError,'paused'):await self.rpc()
            self.q.state='stoppedDL';self.session.expiry=0
            with self.assertRaisesRegex(ValueError,'expired'):await self.rpc()
        async def test_bulk_rename_preserves_ids_and_requires_resave(self):
            await self.save(['1','2'])
            d=await self.rpc()
            result=await self.rpc('rename_many',renames=[{'id':'1','name':'one.mp4'},{'id':'2','name':'two.mp4'}],revision=d['revision'],version=d['version'])
            self.assertEqual(result['rename_result'],{'requested':2,'renamed':2,'warning':''})
            self.assertFalse(result['saved'])
            self.assertEqual({r['id']:r['path'] for r in result['files']}['1'],'pack/one.mp4')
            self.assertIsNone(self.session.wanted)
            with self.assertRaisesRegex(ValueError,'save'):await sel.confirm(self.task,self.session.gid)
            self.q.start.assert_not_awaited()
            await self.save(['1','2'])
            await sel.confirm(self.task,self.session.gid)
            self.q.start.assert_awaited_once()

        async def test_bulk_rename_validates_all_before_writing(self):
            await self.save(['1','2'])
            d=await self.rpc()
            old=[r.name for r in self.q.rows]
            for entries in (
                [{'id':'1','name':'valid.mp4'},{'id':'2','name':'3.mp4'}],
                [{'id':'1','name':'same.mp4'},{'id':'2','name':'same.mp4'}],
                [{'id':'1','name':'valid.mp4'},{'id':'0','name':'blocked.mp4'}],
                [{'id':'1','name':'valid.mp4'},{'id':'2','name':'../escape'}],
                [{'id':'1','name':'valid.mp4'}]*26,
                [{'id':'1','name':'valid.mp4'},{'id':'1','name':'duplicate.mp4'}],
            ):
                with self.assertRaises(ValueError):await self.rpc('rename_many',renames=entries,revision=d['revision'],version=d['version'])
                self.assertEqual([r.name for r in self.q.rows],old)
                self.assertEqual(self.session.wanted,{'1','2'})
            with self.assertRaisesRegex(ValueError,'another tab'):
                await self.rpc('rename_many',renames=[{'id':'1','name':'valid.mp4'}],revision=d['revision'],version=d['version']-1)

        async def test_partial_rename_invalidates_saved_selection(self):
            await self.save(['1','2'])
            d=await self.rpc()
            real=self.q.rename_file
            async def rename_file(hash,old_path,new_path):
                if old_path=='pack/2.mp4':raise RuntimeError('engine failure')
                await real(hash,old_path,new_path)
            self.q.rename_file=rename_file
            result=await self.rpc('rename_many',renames=[{'id':'1','name':'one.mp4'},{'id':'2','name':'two.mp4'}],revision=d['revision'],version=d['version'])
            self.assertEqual(result['rename_result']['renamed'],1)
            self.assertTrue(result['rename_result']['warning'])
            self.assertFalse(result['saved'])
            self.assertIsNone(self.session.wanted)
            with self.assertRaisesRegex(ValueError,'save'):await sel.confirm(self.task,self.session.gid)
            self.q.start.assert_not_awaited()

        async def test_folder_rename_verifies_paths_and_noop_keeps_stage(self):
            await self.save(['1','2'])
            d=await self.rpc()
            unchanged=await self.rpc('rename',path='pack',kind='folder',name='pack',revision=d['revision'],version=d['version'])
            self.assertTrue(unchanged['saved'])
            self.assertEqual(unchanged['rename_result']['renamed'],0)
            result=await self.rpc('rename',path='pack',kind='folder',name='newpack',revision=d['revision'],version=d['version'])
            self.assertEqual(result['rename_result']['renamed'],1)
            self.assertTrue(all(r['path'].startswith('newpack/') for r in result['files']))
            self.assertFalse(result['saved'])

        async def test_aria_exact_selection(self):
            self.l.is_qbit=False
            files=[dict(index=str(i+1),path=f'{bot.DOWNLOAD_DIR}/pack/{i}.mp4',length=str(sel.GIB),selected='true',completedLength='0') for i in range(3)]
            async def change(gid,opts):
                for f in files:f['selected']=str(f['index'] in opts['select-file'].split(',')).lower()
                return 'OK'
            manager.aria2=NS(tellStatus=AsyncMock(return_value={'status':'paused','bittorrent':{'info':{'name':'pack'}},'dir':bot.DOWNLOAD_DIR}),getFiles=AsyncMock(return_value=files),changeOption=AsyncMock(side_effect=change),unpause=AsyncMock())
            self.session=sel.open_session(self.l,'a'*16)
            await self.save(['2']);await sel.confirm(self.task,self.session.gid)
            self.assertEqual([f['selected'] for f in files],['false','true','false']);manager.aria2.unpause.assert_awaited_once()
        async def test_nzb_deselection_only_on_confirm(self):
            self.l.is_qbit=False;self.l.is_nzb=True
            files=[{'nzf_id':str(i),'filename':f'{i}.rar','mb':'1024','mbleft':'1024'} for i in range(3)]
            gid='SABnzbd_nzo_example';self.session=sel.open_session(self.l,gid)
            async def remove(gid,ids):files[:]=[f for f in files if f['nzf_id'] not in ids]
            bot.sabnzbd_client.get_downloads=AsyncMock(return_value={'queue':{'slots':[{'nzo_id':gid,'status':'Paused'}]}})
            bot.sabnzbd_client.get_files=AsyncMock(side_effect=lambda g:{'files':files})
            bot.sabnzbd_client.remove_file=AsyncMock(side_effect=remove);bot.sabnzbd_client.resume_job=AsyncMock()
            await self.save(['1']);bot.sabnzbd_client.remove_file.assert_not_awaited()
            await sel.confirm(self.task,gid);self.assertEqual([f['nzf_id'] for f in files],['1']);bot.sabnzbd_client.resume_job.assert_awaited_once()
        async def test_protocol_framing_without_socket(self):
            from web.selector_protocol import send, receive, REQUEST_LIMIT
            class Writer:
                def __init__(self):self.data=bytearray()
                def write(self,v):self.data.extend(v)
                async def drain(self):pass
            w=Writer();data={'op':'get','token':self.session.token,'pin':self.session.pin}
            await send(w,data,REQUEST_LIMIT)
            reader=asyncio.StreamReader();reader.feed_data(w.data);reader.feed_eof()
            self.assertEqual(await receive(reader,REQUEST_LIMIT),data)
            response=await sel.handle(data);self.assertTrue(response['ok'])
            with self.assertRaises(ValueError):await send(w,data,1)

        async def test_socket_protocol_uses_task_token(self):
            with tempfile.TemporaryDirectory() as d:
                path=str(Path(d)/'sock')
                try:
                    server=await asyncio.start_unix_server(sel.socket_handler,path=path)
                except PermissionError:
                    self.skipTest('Execution sandbox does not permit Unix sockets')
                async with server:
                    result=await request(path,{'op':'get','token':self.session.token,'pin':self.session.pin})
                    self.assertTrue(result['ok']);self.assertEqual(len(result['files']),10)
                    result=await request(path,{'op':'get','token':'x'*43,'pin':self.session.pin})
                    self.assertFalse(result['ok'])
                server.close();await server.wait_closed()

    unittest.main(verbosity=2)
