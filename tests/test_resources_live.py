import json
import unittest
from datetime import datetime, timedelta, timezone

import httpx

from cumulative_agent.domain import TaskCreate
from cumulative_agent.providers import OpenRouter, ProviderFailure
from cumulative_agent.service import Service
from test_system import settings, MockProvider


class ResourceObservationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        cfg=settings(openrouter_api_key='synthetic-key-never-store')
        cfg.models[0].provider='openrouter'
        self.price='.0000001'
        self.fail=False
        self.fail_status=503
        self.null_top_provider=False
        self.rate_limit={'requests':20,'interval':'1m'}
        async def handle(request):
            if self.fail:return httpx.Response(self.fail_status,json={'error':'synthetic-key-never-store'})
            if request.url.path.endswith('/key'):
                return httpx.Response(200,json={'data':{'limit_remaining':.01,'limit':1,'label':'synthetic-key-never-store','rate_limit':self.rate_limit}})
            return httpx.Response(200,json={'data':[{'id':'mock/cheap','pricing':{'prompt':self.price,'completion':'.0000002'},'context_length':8192,'top_provider':None if self.null_top_provider else {'max_completion_tokens':512}},
                {'id':'unapproved/new','pricing':{'prompt':'0','completion':'0'},'context_length':4096},
                {'id':'sample/broken:free','pricing':{'prompt':'NaN','completion':'0'},'context_length':4096},
                {'id':'sample/good:free','pricing':{'prompt':'0','completion':'0'},'context_length':8192}]})
        self.client=httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.s=Service(cfg,providers={'openrouter':MockProvider()},client=self.client)
    async def asyncTearDown(self):await self.s.stop()

    async def test_observed_metadata_does_not_enable_new_models_or_store_credentials(self):
        result=await self.s.observer.refresh()
        self.assertNotIn('synthetic-key-never-store',result);self.assertNotIn('unapproved/new',json.loads(result)['models'])
        self.assertEqual(len(self.s.repo.models()),1)
        task=self.s.tasks.create(TaskCreate(title='Allowed'))
        selection=self.s.scheduler.next();self.assertIsNotNone(selection);self.assertLessEqual(selection.decision.output_limit,512)

    async def test_incomplete_catalog_entry_does_not_abort_valid_observation_or_discovery(self):
        self.null_top_provider=True
        self.s.settings.limits.max_background_backlog=3
        result=json.loads(await self.s.observer.refresh())
        self.assertEqual(result['status'],'observed')
        self.assertIsNone(result['models']['mock/cheap']['max_output_tokens'])
        self.assertEqual([r['resource'] for r in self.s.repo.all('SELECT resource FROM discoveries')],['sample/good:free'])
        self.assertEqual(len(self.s.repo.models()),1)

    async def test_price_change_blocks_calls_and_failed_refresh_keeps_prior_observation(self):
        self.price='.0000003';await self.s.observer.refresh()
        task=self.s.tasks.create(TaskCreate(title='Changed price'))
        self.assertIsNone(self.s.scheduler.next());self.assertEqual(self.s.repo.task(task.id).status,'blocked')
        prior=self.s.resources.snapshot()['observations']['openrouter']['observed_at']
        self.fail=True;result=await self.s.observer.refresh()
        self.assertNotIn('synthetic-key-never-store',result)
        self.assertEqual(self.s.resources.snapshot()['observations']['openrouter']['observed_at'],prior)

    async def test_deprecated_negative_rate_does_not_block_metadata_sync(self):
        self.rate_limit={'requests':-1,'interval':'10s','note':'Deprecated'}
        result=json.loads(await self.s.observer.refresh())
        self.assertEqual(result['status'],'observed')
        self.assertIsNone(result['rate_limit'])
        self.assertIn('mock/cheap',result['models'])
        self.assertEqual(result['key_limit_remaining'],.01)
        self.s.tasks.create(TaskCreate(title='Valid after sync'))
        self.assertIsNotNone(self.s.scheduler.next())

    async def test_429_honors_provider_cooldown_and_retry_after(self):
        async def limited(request):return httpx.Response(429,headers={'Retry-After':'120'},json={'error':'synthetic-key-never-store'})
        client=httpx.AsyncClient(transport=httpx.MockTransport(limited))
        self.s.providers['openrouter']=OpenRouter('synthetic-key-never-store',client)
        task=self.s.tasks.create(TaskCreate(title='Rate limited'))
        selection=self.s.scheduler.next();run=self.s.worker.claim(selection);await self.s.worker.execute(selection,run)
        retry=datetime.fromisoformat(self.s.repo.task(task.id).next_run_at)
        self.assertGreater(retry,datetime.now(timezone.utc)+timedelta(seconds=110))
        self.s.tasks.create(TaskCreate(title='Another same provider'))
        self.assertIsNone(self.s.scheduler.next())
        self.assertNotIn('synthetic-key-never-store',self.s.repo.one('SELECT error FROM task_runs WHERE id=?',(run,))['error'])
        await client.aclose()

    async def test_single_attempt_429_gets_two_bounded_delayed_retries(self):
        async def limited(request):return httpx.Response(429,headers={'Retry-After':'120'})
        client=httpx.AsyncClient(transport=httpx.MockTransport(limited))
        self.s.providers['openrouter']=OpenRouter('synthetic-key-never-store',client)
        task=self.s.tasks.create(TaskCreate(title='One attempt, rate limited',max_attempts=1))
        try:
            for count in (1,2,3):
                if count>1:
                    self.s.repo.execute('UPDATE tasks SET next_run_at=NULL WHERE id=?',(task.id,))
                    self.s.repo.set_setting('provider_cooldown:openrouter',None)
                selection=self.s.scheduler.next();self.assertIsNotNone(selection)
                run=self.s.worker.claim(selection);await self.s.worker.execute(selection,run)
                current=self.s.repo.task(task.id)
                if count<3:
                    self.assertEqual(current.status,'ready')
                    self.assertEqual(current.attempts,0)
                    self.assertEqual(current.transient_retries,count)
                    self.assertGreater(datetime.fromisoformat(current.next_run_at),datetime.now(timezone.utc)+timedelta(seconds=110))
                else:
                    self.assertEqual(current.status,'failed')
                    self.assertEqual(current.attempts,1)
        finally:await client.aclose()

    async def test_metadata_sync_retries_transport_errors_but_not_invalid_key(self):
        for code,expected in ((503,'ready'),(401,'failed')):
            self.fail=True;self.fail_status=code
            task=self.s.tasks.create(TaskCreate(title=f'Metadata {code}',handler='resource_sync',required_capabilities=[],max_attempts=1))
            selection=self.s.scheduler.next();self.assertEqual(selection.task.id,task.id)
            run=self.s.worker.claim(selection);await self.s.worker.execute(selection,run)
            self.assertEqual(self.s.repo.task(task.id).status,expected)
            if code==503:self.assertEqual(self.s.repo.task(task.id).transient_retries,1)
            self.s.repo.execute("UPDATE tasks SET status='done' WHERE id=?",(task.id,))
