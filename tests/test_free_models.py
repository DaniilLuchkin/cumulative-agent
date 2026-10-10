import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from cumulative_agent.api import ModelSettingsPatch, ResourceSettingsPatch
from cumulative_agent.domain import Model, TaskCreate
from cumulative_agent.free_models import FALLBACK, RANKING_URL
from cumulative_agent.providers import OpenRouter
from cumulative_agent.service import Service
from test_system import settings


PRIMARY = 'example/top:free'
NEXT = 'example/next:free'


def entry(identifier):
    return {'id': identifier, 'pricing': {'prompt': '0', 'completion': '0'}, 'context_length': 32768,
            'architecture': {'output_modalities': ['text']}, 'supported_parameters': ['reasoning'],
            'top_provider': {'max_completion_tokens': 4096}}


class DailyFreeModelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.database = str(Path(self.directory.name) / 'agent.sqlite3')
        self.ranking = {'updatedAt': datetime.now(timezone.utc).isoformat(), 'models': [{'id': PRIMARY}, {'id': NEXT}],
                        'baseUrl': 'https://untrusted.example', 'fallback': {'id': 'paid/model'}}
        self.catalog = [entry(PRIMARY), entry(NEXT), entry(FALLBACK)]
        self.fail = False
        self.calls = []
        self.primary_http = 200

        async def handle(request):
            self.calls.append(request)
            if request.url.host == 'shir-man.com':
                if self.fail: return httpx.Response(503)
                return httpx.Response(200, json=self.ranking)
            if request.url.path.endswith('/models'):
                return httpx.Response(200, json={'data': self.catalog})
            if request.url.path.endswith('/chat/completions'):
                body = json.loads(request.content)
                if body['model'] == PRIMARY and self.primary_http != 200:
                    return httpx.Response(self.primary_http)
                return httpx.Response(200, json={'usage': {'prompt_tokens': 10, 'completion_tokens': 15, 'cost': 0},
                    'choices': [{'message': {'content': 'A useful answer'}}]})
            raise AssertionError('Unexpected URL')

        self.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.cfg = settings(database=self.database, models=[], openrouter_daily_ranking=True, openrouter_api_key='private-test-key')
        self.s = Service(self.cfg, providers={'openrouter': OpenRouter('private-test-key', self.client)}, client=self.client)

    async def asyncTearDown(self):
        await self.s.stop()
        self.directory.cleanup()

    async def test_first_ranked_model_is_selected_and_no_secrets_leave_openrouter(self):
        result = await self.s.free_models.refresh()
        self.assertEqual(result['primary'], PRIMARY)
        self.assertEqual(result['fallback'], FALLBACK)
        self.assertEqual({m.id for m in self.s.repo.models()}, {PRIMARY, FALLBACK})
        for request in self.calls:
            self.assertNotIn('authorization', request.headers)
            self.assertEqual(request.method, 'GET')
        self.s.tasks.create(TaskCreate(title='Ordinary task'))
        decision = self.s.scheduler.next().decision
        self.assertEqual(decision.model, PRIMARY)
        self.assertEqual(decision.evidence['daily_ranking_source'], RANKING_URL)
        self.assertEqual(decision.reserved_cost, 0)

    async def test_site_failure_keeps_selection_and_never_clears_configuration(self):
        await self.s.free_models.refresh()
        before = self.s.repo.models()
        self.fail = True
        result = await self.s.free_models.refresh()
        self.assertEqual(result['status'], 'refresh_failed')
        self.assertEqual(result['primary'], PRIMARY)
        self.assertEqual(before, self.s.repo.models())
        self.s.tasks.create(TaskCreate(title='Cached selection'))
        self.assertEqual(self.s.scheduler.next().decision.model, PRIMARY)

    async def test_paid_missing_expired_nontext_and_stale_recommendations_are_rejected(self):
        original = copy.deepcopy(self.catalog)
        changes = [lambda e: e['pricing'].update(prompt='.000001'),
                   lambda e: e['pricing'].update(request='0.001'),
                   lambda e: e.update(expiration_date='2020-01-01'),
                   lambda e: e.update(architecture={'output_modalities': ['image']}),
                   lambda e: e.update(context_length=4000)]
        for change in changes:
            self.catalog = copy.deepcopy(original)
            change(self.catalog[0])
            result = await self.s.free_models.refresh()
            self.assertEqual(result['status'], 'refresh_failed')
            self.assertEqual(self.s.repo.models(), [])
        self.catalog = original[1:]
        self.assertEqual((await self.s.free_models.refresh())['status'], 'refresh_failed')
        self.catalog = original
        self.ranking['updatedAt'] = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
        self.assertEqual((await self.s.free_models.refresh())['status'], 'refresh_failed')
        self.assertEqual(self.s.repo.models(), [])

    async def test_manual_disable_and_delete_survive_daily_refresh_and_restart(self):
        await self.s.free_models.refresh()
        revision = self.s.resource_controls.snapshot()['revision']
        self.s.resource_controls.model(PRIMARY, ModelSettingsPatch(revision=revision, enabled=False))
        revision = self.s.resource_controls.snapshot()['revision']
        self.s.resource_controls.remove_model(FALLBACK, revision)
        await self.s.free_models.refresh()
        self.assertEqual([(m.id, m.enabled) for m in self.s.repo.models()], [(PRIMARY, False)])
        from cumulative_agent.config import Settings
        from cumulative_agent.repository import Repository
        from cumulative_agent.resources import ResourceManager
        other = Repository(self.database)
        cfg = Settings(database=self.database)
        ResourceManager(other, cfg)
        self.assertEqual([(m.id, m.enabled) for m in other.models()], [(PRIMARY, False)])
        other.close()

    async def test_user_limits_and_consumed_quotas_are_preserved(self):
        await self.s.free_models.refresh()
        revision = self.s.resource_controls.snapshot()['revision']
        self.s.resource_controls.model(PRIMARY, ModelSettingsPatch(revision=revision, max_output_tokens=300, requests_per_minute=1,
            quota_limit=10000, quota_remaining=7777))
        await self.s.free_models.refresh()
        model = next(m for m in self.s.repo.models() if m.id == PRIMARY)
        self.assertEqual((model.max_output_tokens, model.requests_per_minute, model.quota_remaining), (300, 1, 7777))

    async def test_ranking_changes_next_day_and_refresh_is_bounded_once_a_day(self):
        await self.s.free_models.refresh()
        self.s.free_models.schedule()
        self.assertIsNone(self.s.free_models.pending)
        self.ranking['models'] = [{'id': NEXT}]
        saved = self.s.repo.get_setting('openrouter_daily_selection')
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        saved.update(checked_at=yesterday, attempted_at=yesterday)
        self.s.repo.set_setting('openrouter_daily_selection', saved)
        self.s.free_models.schedule()
        self.s.free_models.schedule()
        await self.s.free_models.pending
        self.assertEqual(len(self.calls), 4)
        self.s.tasks.create(TaskCreate(title='New model'))
        self.assertEqual(self.s.scheduler.next().decision.model, NEXT)

    async def test_model_failure_uses_fallback_on_retry_with_zero_price_guard(self):
        await self.s.free_models.refresh()
        self.primary_http = 503
        task = self.s.tasks.create(TaskCreate(title='Recover from model outage'))
        chosen = self.s.scheduler.next()
        run = self.s.worker.claim(chosen)
        await self.s.worker.execute(chosen, run)
        self.assertTrue(self.s.repo.get_setting('model_cooldown:' + PRIMARY))
        self.assertIsNone(self.s.repo.get_setting('provider_cooldown:openrouter'))
        self.s.repo.execute('UPDATE tasks SET next_run_at=NULL WHERE id=?', (task.id,))
        retry = self.s.scheduler.next()
        self.assertEqual(retry.decision.model, FALLBACK)
        run = self.s.worker.claim(retry)
        await self.s.worker.execute(retry, run)
        self.assertEqual(self.s.repo.task(task.id).status, 'done')
        self.assertEqual(self.s.metrics.snapshot()['cost'], 0)
        for request in self.calls:
            if request.method == 'POST':
                self.assertEqual(json.loads(request.content)['provider']['max_price'], {'prompt': 0, 'completion': 0})

    async def test_account_429_keeps_provider_cooldown_instead_of_bypassing_rate_limit(self):
        await self.s.free_models.refresh()
        self.primary_http = 429
        self.s.tasks.create(TaskCreate(title='Respect rate limit'))
        chosen = self.s.scheduler.next()
        run = self.s.worker.claim(chosen)
        await self.s.worker.execute(chosen, run)
        self.assertTrue(self.s.repo.get_setting('provider_cooldown:openrouter'))
        self.assertIsNone(self.s.repo.get_setting('model_cooldown:' + PRIMARY))
        self.s.tasks.create(TaskCreate(title='Do not bypass rate limit'))
        self.assertIsNone(self.s.scheduler.next())

    async def test_fallback_still_respects_capabilities_and_quota(self):
        await self.s.free_models.refresh()
        self.s.repo.set_setting('model_cooldown:' + PRIMARY, (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat())
        self.s.tasks.create(TaskCreate(title='Unsupported vision', required_capabilities=['vision']))
        self.assertIsNone(self.s.scheduler.next())
        self.s.repo.execute("UPDATE tasks SET status='done'")
        revision = self.s.resource_controls.snapshot()['revision']
        self.s.resource_controls.model(FALLBACK, ModelSettingsPatch(revision=revision, quota_remaining=0))
        self.s.tasks.create(TaskCreate(title='Exhausted fallback'))
        self.assertIsNone(self.s.scheduler.next())

    async def test_pinned_model_is_respected_and_daily_choice_does_not_replace_heavy_codex(self):
        await self.s.free_models.refresh()
        self.s.tasks.create(TaskCreate(title='Pinned', preferred_model=FALLBACK))
        self.assertEqual(self.s.scheduler.next().decision.model, FALLBACK)
        self.s.repo.execute("UPDATE tasks SET status='done'")
        model = Model(id='gpt-6.1-sol', provider='chatgpt_codex', enabled=True, capabilities=['general'], context_size=128000)
        self.s.repo.execute('INSERT INTO models VALUES(?,?)', (model.id, model.model_dump_json()))
        self.s.router.supported.add('chatgpt_codex')
        observation = {'status': 'observed', 'observed_at': datetime.now(timezone.utc).isoformat(), 'policy': {'allowed': True}}
        self.s.repo.execute('INSERT INTO resource_observations VALUES(?,?,?)', ('chatgpt_codex', json.dumps(observation), observation['observed_at']))
        self.s.tasks.create(TaskCreate(title='Heavy', complexity='complex'))
        self.assertEqual(self.s.scheduler.next().decision.model, 'gpt-6.1-sol')

    async def test_enabling_setting_is_persistent_and_disable_stops_network_calls(self):
        self.s.resource_controls.update(ResourceSettingsPatch(revision=0, openrouter_daily_ranking=False))
        self.assertEqual((await self.s.free_models.refresh())['status'], 'disabled')
        self.s.free_models.schedule()
        self.assertFalse(self.calls)
        self.assertFalse(self.s.repo.get_setting('resource_settings')['openrouter_daily_ranking'])

    async def test_failure_does_not_create_busy_poll_or_unhandled_task(self):
        self.fail = True
        self.s.free_models.schedule()
        await self.s.free_models.pending
        self.s.free_models.pending = None
        self.s.free_models.schedule()
        self.assertIsNone(self.s.free_models.pending)
        self.assertEqual(len(self.calls), 2)
