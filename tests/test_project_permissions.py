import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from cumulative_agent.config import Settings
from cumulative_agent.domain import Blocked, Project, TaskCreate, TaskPatch
from cumulative_agent.service import Service


class ProjectPermissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.service=Service(Settings(database=str(self.root/'agent.db'),project_roots=[str(self.root)],project_confirmation_required=True),providers={})
        self.project=self.service.projects.register(Project(id='external',path=str(self.root),allowed_actions=['file_index','todo_scan']))
        self.task=self.service.tasks.create(TaskCreate(title='Index external project',project='external',handler='file_index',required_capabilities=[],max_attempts=1))
        self.gate=self.service.project_permissions
    async def asyncTearDown(self):
        await self.service.stop();self.tmp.cleanup()
    def approve(self,task=None):
        task=task or self.task
        record=self.gate.request(task)
        self.service.tasks.decide_approval(record['id'],True)
        return record
    def test_no_read_preparation_without_approval(self):
        self.task=self.service.tasks.create(TaskCreate(title='Inspect code',project='external',handler='coding',max_steps=8))
        with patch.object(self.service.coding,'prepare',side_effect=AssertionError('project files touched')):
            self.assertIsNone(self.service.scheduler.next())
        self.assertEqual('wait:project_confirmation_required',self.service.repo.task(self.task.id).blocked_reason)
    def test_one_grant_is_consumed_and_cannot_be_reused(self):
        record=self.approve()
        selection=self.service.scheduler.next()
        rid=self.service.worker.claim(selection)
        self.assertIsNotNone(rid)
        state=self.service.repo.one('SELECT status FROM approvals WHERE id=?',(record['id'],))
        self.assertEqual('consumed',state['status'])
        with self.assertRaises(Blocked):
            with self.service.repo.transaction() as db:self.gate.consume(self.task,'second-run',db)
        self.assertEqual(rid,self.gate.latest(self.task)['run_id'])
    def test_changed_task_invalidates_grant(self):
        self.approve()
        task=self.service.tasks.update(self.task.id,TaskPatch(description='Different scope'))
        with self.assertRaises(Blocked):self.gate.check(task)
    def test_changed_project_invalidates_pending_approval(self):
        record=self.gate.request(self.task)
        self.project.instructions='New scope';self.service.projects.register(self.project)
        with self.assertRaises(ValueError):self.gate.decide(record['id'],True)
    def test_expired_grant_does_not_execute(self):
        record=self.approve()
        self.service.repo.execute('UPDATE project_permissions SET expires_at=? WHERE approval_id=?',(time.time()-1,record['id']))
        self.assertIsNone(self.service.scheduler.next())
    def test_rejection_does_not_create_repeated_requests(self):
        record=self.gate.request(self.task);self.gate.decide(record['id'],False)
        for _ in range(3):self.assertIsNone(self.service.scheduler.next())
        self.assertEqual(1,self.service.repo.one('SELECT COUNT(*) n FROM project_permissions')['n'])
    def test_retry_requires_a_new_grant(self):
        self.approve()
        rid=self.service.worker.claim(self.service.scheduler.next())
        self.service.worker.finish(rid,None,'Failed attempt',None,0)
        retry=self.service.tasks.control(self.task.id,'retry')
        with self.assertRaises(Blocked):self.gate.check(retry)

    def test_manual_run_cannot_skip_one_use_confirmation(self):
        self.service.tasks.control(self.task.id,'run_next')
        self.assertIsNone(self.service.scheduler.next())
        pending=self.gate.latest(self.service.repo.task(self.task.id))
        self.assertEqual(pending['status'],'pending')
        self.service.tasks.decide_approval(pending['id'],True)
        selection=self.service.scheduler.next()
        run=self.service.worker.claim(selection)
        self.assertIsNotNone(run)
        self.assertEqual(self.gate.latest(self.task)['status'],'consumed')
        self.service.worker.finish(run,None,'Synthetic failure',None,0)
        retry=self.service.tasks.control(self.task.id,'run_next')
        self.assertNotEqual(retry.id,self.task.id)
        self.assertIsNone(self.service.scheduler.next())
        self.assertEqual(self.gate.latest(retry)['status'],'pending')
    def test_claim_with_multiple_pending_background_projects_has_no_nested_transaction(self):
        self.service.repo.execute("UPDATE tasks SET type='maintenance' WHERE id=?",(self.task.id,))
        other=self.service.tasks.create(TaskCreate(title='TODO scan',project='external',handler='todo_scan',required_capabilities=[],type='maintenance'))
        self.approve()
        selection=self.service.scheduler.next()
        self.assertIsNotNone(self.service.worker.claim(selection))
    def test_self_project_exemption_is_exact(self):
        self.service.settings.owned_project_paths=[str(self.root)]
        self.assertFalse(self.gate.required(self.task))
        nested=self.root/'another';nested.mkdir()
        self.service.projects.register(Project(id='nested',path=str(nested)))
        task=self.service.tasks.create(TaskCreate(title='Read nested project',project='nested'))
        self.assertTrue(self.gate.required(task))

class HeavyRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_light_task_cannot_call_codex_provider(self):
        from cumulative_agent.codex_provider import CodexProvider
        from cumulative_agent.domain import Model
        from cumulative_agent.repository import Repository
        from cumulative_agent.providers import ProviderFailure
        repo=Repository(':memory:');p=CodexProvider(repo,Settings())
        try:
            with self.assertRaises(ProviderFailure):await p.complete(Model(id='gpt-6.1-sol'),'light',128,5)
            self.assertIsNone(p.process)
        finally:repo.close()
    async def test_router_only_sends_complex_tasks_to_codex(self):
        from cumulative_agent.domain import Model
        from cumulative_agent.routing import Router
        from cumulative_agent.codex_provider import CodexProvider
        from cumulative_agent.repository import Repository
        repo=Repository(':memory:');cfg=Settings()
        model=Model(id='gpt-6.1-sol',provider='chatgpt_codex',enabled=True)
        repo.execute('INSERT INTO models VALUES(?,?)',(model.id,model.model_dump_json()))
        p=CodexProvider(repo,cfg)
        p._observe({'rateLimits':{'primary':{'usedPercent':0,'resetsAt':time.time()+3600,'windowDurationMins':300},'secondary':{'usedPercent':0,'resetsAt':time.time()+86400,'windowDurationMins':10080}}})
        router=Router(repo,cfg,{'chatgpt_codex'})
        from cumulative_agent.domain import Task
        try:
            with self.assertRaises(Blocked):router.choose(Task(title='Simple request'), 'simple')
            self.assertEqual('chatgpt_codex',router.choose(Task(title='Complex analysis',complexity='complex'), 'hard').provider)
        finally:repo.close()
    async def test_explicit_heavy_intake_is_preserved(self):
        from cumulative_agent.intake import parse_task
        spec,_,_=parse_task('Тяжёлая задача: проанализируй архитектуру',[])
        self.assertEqual('complex',spec.complexity)
        self.assertEqual(600,spec.timeout_seconds)
        normal,_,_=parse_task('Составь список',[])
        self.assertEqual('normal',normal.complexity)
