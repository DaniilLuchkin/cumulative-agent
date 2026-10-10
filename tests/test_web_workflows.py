import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import httpx

from cumulative_agent.api import create_app
from cumulative_agent.domain import TaskCreate, Project
from cumulative_agent.service import Service
from test_system import settings, MockProvider


class WebWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg=settings()
        self.s=Service(self.cfg,providers={'mock':MockProvider()})
        self.app=create_app(self.cfg,self.s,start_worker=False)
        self.life=self.app.router.lifespan_context(self.app);await self.life.__aenter__()
        self.c=httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),base_url='http://test',headers={'Authorization':'Bearer '+self.cfg.api_token})

    async def asyncTearDown(self):
        await self.c.aclose();await self.life.__aexit__(None,None,None)

    async def test_discovery_rolls_back_when_evaluation_task_cannot_be_created(self):
        self.s.repo.execute("CREATE TRIGGER reject_evaluation BEFORE INSERT ON tasks BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            await self.c.post('/api/discoveries',json={'provider':'example','resource':'Free API','conditions':'Free tier',
                'limits':'100 requests','estimated_value':5,'source':'https://example.test/free'})
        self.assertEqual(self.s.repo.all('SELECT id FROM discoveries'),[])

    async def test_chat_runs_in_queue_and_keeps_original_result_and_idempotency(self):
        parent=self.s.tasks.create(TaskCreate(title='Original',status='inbox',description='Original context'))
        request={'content':'Исправь формулировку','mode':'work','client_key':'chat-test-12345'}
        first=await self.c.post('/api/tasks/'+parent.id+'/chat',json=request)
        self.assertEqual(first.status_code,201,first.text)
        again=await self.c.post('/api/tasks/'+parent.id+'/chat',json=request)
        self.assertEqual(first.json()['id'],again.json()['id'])
        selection=self.s.scheduler.next();self.assertEqual(selection.task.parent_task,parent.id)
        self.assertIn('Original context',selection.prompt);self.assertIn('Исправь формулировку',selection.prompt)
        run=self.s.worker.claim(selection);await self.s.worker.execute(selection,run)
        messages=(await self.c.get('/api/tasks/'+parent.id+'/chat')).json()['messages']
        self.assertEqual([m['role'] for m in messages],['user','assistant'])
        self.assertEqual(messages[1]['content'],'Verified mock report')
        self.assertEqual(self.s.repo.task(parent.id).status,'inbox')
        self.assertEqual(len(self.s.repo.tasks()),2)

    async def test_note_does_not_call_model_and_cannot_rewrite_running_task(self):
        parent=self.s.tasks.create(TaskCreate(title='Original',status='inbox'))
        response=await self.c.post('/api/tasks/'+parent.id+'/chat',json={'content':'Уточнение','mode':'note','client_key':'note-test-12345'})
        self.assertEqual(response.status_code,201,response.text)
        self.assertIn('Уточнение',self.s.repo.task(parent.id).description)
        self.assertEqual(len(self.s.repo.tasks()),1)
        self.s.repo.execute("UPDATE tasks SET status='running' WHERE id=?",(parent.id,))
        response=await self.c.post('/api/tasks/'+parent.id+'/chat',json={'content':'Новая версия','mode':'note','client_key':'note-test-67890'})
        self.assertEqual(response.status_code,409)
        self.assertEqual(len(self.s.conversations.messages(parent.id)),1)

    async def test_discussion_stays_in_chat_until_subtask_is_explicit(self):
        parent=self.s.tasks.create(TaskCreate(title='Original',status='inbox',description='Context'))
        body={'content':'Что нужно уточнить?','client_key':'discussion-test-12345'}
        response=await self.c.post('/api/tasks/'+parent.id+'/chat',json=body)
        self.assertEqual(response.status_code,201,response.text)
        self.assertEqual(response.json()['status'],'queued')
        self.assertEqual(len(self.s.repo.tasks()),1)
        repeated=await self.c.post('/api/tasks/'+parent.id+'/chat',json=body)
        self.assertEqual(repeated.json()['id'],response.json()['id'])
        messages=(await self.c.get('/api/tasks/'+parent.id+'/chat')).json()['messages']
        self.assertEqual(messages[0]['content'],'Что нужно уточнить?')

    async def test_general_chat_is_shared_with_telegram_without_creating_a_task(self):
        self.cfg.telegram_owner_ids=[123]
        self.s.telegram.send=lambda *args: None
        update={'update_id':755,'message':{'from':{'id':123},'chat':{'id':123,'type':'private'},'text':'Как работает приложение?'}}
        self.assertTrue(await self.s.telegram.handle(update))
        self.assertTrue(await self.s.telegram.handle(update))
        messages=(await self.c.get('/api/chat')).json()['messages']
        self.assertEqual(len(messages),1)
        self.assertEqual(messages[0]['source'],'telegram')
        self.assertEqual(len(self.s.repo.tasks()),0)

    async def test_subtasks_are_attached_and_approval_is_still_needed_for_chat(self):
        with tempfile.TemporaryDirectory() as d:
            self.cfg.project_roots=[d];self.cfg.project_confirmation_required=True
            self.s.projects.register(Project(id='external',path=d))
            parent=self.s.tasks.create(TaskCreate(title='Original',status='inbox',project='external'))
            child=await self.c.post('/api/tasks/'+parent.id+'/subtasks',json={'title':'Child','status':'inbox'})
            self.assertEqual(child.status_code,201,child.text)
            self.assertEqual(child.json()['parent_task'],parent.id);self.assertEqual(child.json()['project'],'external')
            await self.c.post('/api/tasks/'+parent.id+'/chat',json={'content':'Разбери задачу','mode':'work','client_key':'project-chat-12345'})
            self.assertIsNone(self.s.scheduler.next())
            self.assertEqual(self.s.repo.one("SELECT COUNT(*) n FROM approvals WHERE action='project_use' AND status='pending'")['n'],1)

    async def test_settings_validate_revision_and_apply_without_restart(self):
        revision=(await self.c.get('/api/resources')).json()['settings']['revision']
        response=await self.c.patch('/api/resources/settings',json={'revision':revision,'limits':{'daily_cost_limit':0},'codex_allocation_percent':15,'telegram_notifications':False})
        self.assertEqual(response.status_code,200,response.text);self.assertEqual(self.cfg.limits.daily_cost_limit,0)
        stale=await self.c.patch('/api/resources/settings',json={'revision':revision,'limits':{'daily_cost_limit':100}})
        self.assertEqual(stale.status_code,409);self.assertEqual(self.cfg.limits.daily_cost_limit,0)
        invalid=await self.c.patch('/api/resources/settings',json={'revision':revision+1,'limits':{'daily_cost_limit':-1}})
        self.assertEqual(invalid.status_code,400)
        disabled=await self.c.patch('/api/resources/models/mock/cheap',json={'revision':revision+1,'enabled':False})
        self.assertEqual(disabled.status_code,200,disabled.text)
        self.s.tasks.create(TaskCreate(title='No model'))
        self.assertIsNone(self.s.scheduler.next())

    async def test_manual_launch_endpoint_queues_a_waiting_task_first(self):
        task=self.s.tasks.create(TaskCreate(title='Start from Mini App',status='inbox'))
        response=await self.c.post('/api/tasks/'+task.id+'/control',json={'action':'run_next'})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['status'],'ready')
        self.assertTrue(response.json()['run_next_requested_at'])
        self.assertEqual(self.s.scheduler.next().task.id,task.id)

    async def test_authentication_and_secret_validation_do_not_expose_inputs(self):
        self.c.headers.pop('Authorization')
        response=await self.c.patch('/api/resources/settings',json={'revision':0,'limits':{'daily_cost_limit':10}})
        self.assertEqual(response.status_code,401)
        self.c.headers['Authorization']='Bearer '+self.cfg.api_token
        response=await self.c.post('/api/integrations/google',json={'client_id':'client-id','client_secret':'abcd','refresh_token':'long-refresh-token','services':['gmail']})
        self.assertEqual(response.status_code,422)
        self.assertNotIn('abcd',response.text);self.assertNotIn('long-refresh-token',response.text)

    async def test_nested_transaction_rolls_back_child_creation(self):
        parent=self.s.tasks.create(TaskCreate(title='Original',status='inbox'))
        with self.assertRaises(RuntimeError):
            with self.s.repo.transaction():
                self.s.conversations.send(parent.id,'hello',client_key='rollback-test-12345')
                raise RuntimeError('rollback')
        self.assertEqual(len(self.s.repo.tasks()),1);self.assertEqual(self.s.conversations.messages(parent.id),[])

    async def test_model_removal_keeps_history_and_blocks_stale_selection(self):
        from cumulative_agent.domain import Blocked
        task=self.s.tasks.create(TaskCreate(title='Completed report'))
        selection=self.s.scheduler.next();run=self.s.worker.claim(selection)
        await self.s.worker.execute(selection,run)
        self.s.tasks.create(TaskCreate(title='Next task'))
        stale=self.s.scheduler.next()
        response=await self.c.delete('/api/resources/models/mock/cheap?revision=0')
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(self.s.repo.models(),[])
        self.assertEqual(self.s.repo.one('SELECT result FROM task_runs WHERE id=?',(run,))['result'],'Verified mock report')
        with self.assertRaises(Blocked):self.s.worker.claim(stale)
        self.assertEqual(self.s.repo.task(task.id).status,'done')

    async def test_active_model_and_stale_revision_cannot_be_deleted(self):
        self.s.tasks.create(TaskCreate(title='Active report'))
        selection=self.s.scheduler.next();run=self.s.worker.claim(selection)
        response=await self.c.delete('/api/resources/models/mock/cheap?revision=0')
        self.assertEqual(response.status_code,409)
        self.assertEqual(len(self.s.repo.models()),1)
        await self.s.worker.execute(selection,run)
        response=await self.c.delete('/api/resources/models/mock/cheap?revision=99')
        self.assertEqual(response.status_code,409)
        self.assertEqual(len(self.s.repo.models()),1)


class PersistentResources(unittest.IsolatedAsyncioTestCase):
    async def test_model_update_rolls_back_settings_when_model_write_fails(self):
        from cumulative_agent.api import ModelSettingsPatch
        s=Service(settings(),providers={})
        try:
            original=s.repo.models()[0]
            s.repo.execute("CREATE TRIGGER reject_model_change BEFORE UPDATE ON models BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
            with self.assertRaises(sqlite3.IntegrityError):
                s.resource_controls.model(original.id,ModelSettingsPatch(revision=0,max_output_tokens=512))
            self.assertEqual(s.repo.get_setting('resource_revision',0),0)
            self.assertEqual(s.repo.models()[0].max_output_tokens,original.max_output_tokens)
            self.assertEqual(s.settings.models[0].max_output_tokens,original.max_output_tokens)
            self.assertEqual(s.repo.get_setting('model_config:'+original.id)['max_output_tokens'],original.max_output_tokens)
        finally:
            await s.stop()

    async def test_removed_yaml_model_stays_removed_and_can_be_readded(self):
        async def catalog(request):return httpx.Response(200,json={'data':[{'id':'mock/cheap','pricing':{'prompt':'0','completion':'0'},'context_length':8192,'top_provider':None},
            {'id':'broken/model','pricing':{'prompt':'NaN','completion':'0'},'context_length':8192}]})
        with tempfile.TemporaryDirectory() as directory:
            cfg=settings(database=str(Path(directory)/'agent.sqlite3'));original=cfg.model_copy(deep=True)
            s=Service(cfg,providers={})
            s.resource_controls.remove_model('mock/cheap',0)
            await s.stop()
            restored=Service(original.model_copy(deep=True),providers={},client=httpx.AsyncClient(transport=httpx.MockTransport(catalog)))
            self.assertEqual(restored.repo.models(),[])
            model=await restored.resource_controls.add_model('mock/cheap',1)
            self.assertFalse(model.enabled)
            self.assertEqual(restored.repo.get_setting('resource_settings')['deleted_models'],[])
            await restored.stop()
            again=Service(original.model_copy(deep=True),providers={})
            try:
                self.assertEqual([m.id for m in again.repo.models()],['mock/cheap'])
                self.assertFalse(again.repo.models()[0].enabled)
            finally:await again.stop()

    async def test_restart_preserves_limits_models_and_consumed_provider_balance(self):
        from cumulative_agent.api import ModelSettingsPatch,ProviderSettingsPatch,ResourceSettingsPatch
        with tempfile.TemporaryDirectory() as directory:
            cfg=settings(database=str(Path(directory)/'agent.sqlite3'));original=cfg.model_copy(deep=True)
            s=Service(cfg,providers={})
            s.resource_controls.update(ResourceSettingsPatch(revision=0,limits={'max_tokens':12345},codex_allocation_percent=12))
            s.resource_controls.model('mock/cheap',ModelSettingsPatch(revision=1,requests_per_minute=3,quota_remaining=10000,quota_limit=10000))
            s.resource_controls.provider('mock',ProviderSettingsPatch(revision=2,requests_per_minute=4,balance=2))
            model=s.repo.models()[0];model.quota_remaining=8000
            s.repo.execute('UPDATE models SET payload=? WHERE id=?',(model.model_dump_json(),model.id))
            provider=json.loads(s.repo.one("SELECT payload FROM providers WHERE id='mock'")['payload']);provider['balance']=1.5
            s.repo.execute("UPDATE providers SET payload=? WHERE id='mock'",(json.dumps(provider),))
            s.resource_controls.provider('mock',ProviderSettingsPatch(revision=3,requests_per_minute=7))
            self.assertEqual(json.loads(s.repo.one("SELECT payload FROM providers WHERE id='mock'")['payload'])['balance'],1.5)
            await s.stop()
            restored=Service(original,providers={})
            try:
                self.assertEqual(restored.settings.limits.max_tokens,12345);self.assertEqual(restored.settings.codex_allocation_percent,12)
                self.assertEqual(restored.repo.models()[0].requests_per_minute,3);self.assertEqual(restored.repo.models()[0].quota_remaining,8000)
                restored_provider=json.loads(restored.repo.one("SELECT payload FROM providers WHERE id='mock'")['payload'])
                self.assertEqual(restored_provider['balance'],1.5)
                self.assertEqual(restored_provider['requests_per_minute'],7)
            finally:await restored.stop()


class GoogleConnections(unittest.IsolatedAsyncioTestCase):
    async def test_encrypted_credentials_read_services_and_disconnect(self):
        requests=[]
        async def handle(request):
            requests.append(request)
            if request.url.path.endswith('/token'):return httpx.Response(200,json={'access_token':'sensitive-access-token','expires_in':3600,'scope':'https://www.googleapis.com/auth/documents.readonly https://www.googleapis.com/auth/gmail.readonly'})
            if request.url.path.endswith('/profile'):return httpx.Response(200,json={'emailAddress':'owner@example.test'})
            if request.url.path.endswith('/messages'):return httpx.Response(200,json={'messages':[{'id':'abc123'}]})
            if '/messages/' in request.url.path:return httpx.Response(200,json={'snippet':'Email body','payload':{'headers':[{'name':'Subject','value':'Test subject'}]}})
            return httpx.Response(200,json={'title':'Test doc','tabs':[{'documentTab':{'body':{'content':[{'paragraph':{'elements':[{'textRun':{'content':'Document body'}}]}}]}}}]})
        client=httpx.AsyncClient(transport=httpx.MockTransport(handle));cfg=settings();s=Service(cfg,providers={},client=client)
        try:
            await s.integrations.connect_google('test-client-id','sensitive-client-secret','sensitive-refresh-token',['gmail','docs'])
            raw=s.repo.one("SELECT payload FROM integration_secrets WHERE id='google'")['payload']
            self.assertNotIn('sensitive-refresh-token',raw);self.assertNotIn('sensitive-client-secret',raw)
            self.assertNotIn('sensitive',json.dumps(s.integrations.snapshot()))
            self.assertEqual((await s.integrations.gmail('is:unread'))['messages'][0]['text'],'Email body')
            self.assertEqual((await s.integrations.document('doc12345'))['text'],'Document body')
            self.assertTrue(all(r.method=='GET' or r.url.path.endswith('/token') for r in requests))
            s.integrations.disconnect_google()
            with self.assertRaises(ValueError):await s.integrations.gmail('')
            self.assertFalse(s.integrations.snapshot()['google']['connected'])
        finally:await s.stop()
