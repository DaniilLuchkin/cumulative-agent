"""Human reminders and AI work remain independent, including on subtasks."""
import unittest
from datetime import datetime, timedelta, timezone

import httpx

from cumulative_agent.api import create_app
from cumulative_agent.domain import Task, TaskCreate, now
from cumulative_agent.scheduler import Selection
from cumulative_agent.service import Service
from test_system import MockProvider, settings


class TaskExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg = settings()
        self.service = Service(self.cfg, providers={'mock': MockProvider()})
        self.app = create_app(self.cfg, self.service, start_worker=False)
        self.life = self.app.router.lifespan_context(self.app)
        await self.life.__aenter__()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test',
                                       headers={'Authorization': 'Bearer ' + self.cfg.api_token})

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.life.__aexit__(None, None, None)

    async def test_human_mode_overrides_ready_and_never_enters_scheduler(self):
        response = await self.client.post('/api/tasks', json={'title': 'Buy materials', 'execution_mode': 'human',
            'status': 'ready', 'deadline': (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['status'], 'inbox')
        self.assertEqual(response.json()['execution_mode'], 'human')
        self.assertIsNone(self.service.scheduler.next())
        # The execution flag also protects against an inconsistent legacy status.
        self.service.repo.execute("UPDATE tasks SET status='ready' WHERE id=?", (response.json()['id'],))
        self.assertIsNone(self.service.scheduler.next())
        manual=self.service.repo.task(response.json()['id'])
        self.assertIsNone(self.service.worker.claim(Selection(manual,None,'',0)))

    async def test_toggle_existing_task_updates_mode_and_status_atomically(self):
        task = self.service.tasks.create(TaskCreate(title='Review', execution_mode='human'))
        enabled = await self.client.patch('/api/tasks/' + task.id, json={'execution_mode': 'ai',
            'expected_updated_at': task.updated_at, 'handler': 'coding', 'complexity': 'complex'})
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertEqual((enabled.json()['execution_mode'], enabled.json()['status']), ('ai', 'ready'))
        self.assertEqual(enabled.json()['required_capabilities'], ['coding'])
        self.assertEqual(enabled.json()['max_steps'], 8)
        stale = await self.client.patch('/api/tasks/' + task.id,
            json={'execution_mode': 'human', 'expected_updated_at': task.updated_at})
        self.assertEqual(stale.status_code, 409)
        self.service.repo.execute('INSERT INTO workflow_checkpoints VALUES(?,?,?)',(task.id,'{}',now()))
        disabled = await self.client.patch('/api/tasks/' + task.id,
            json={'execution_mode': 'human', 'expected_updated_at': enabled.json()['updated_at']})
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertEqual(disabled.json()['status'], 'inbox')
        self.assertIsNone(self.service.repo.one('SELECT * FROM workflow_checkpoints WHERE task_id=?',(task.id,)))
        self.assertIsNone(self.service.scheduler.next())

    async def test_subtasks_choose_executor_independently_of_parent(self):
        human = self.service.tasks.create(TaskCreate(title='Human project step', execution_mode='human'))
        response = await self.client.post('/api/tasks/' + human.id + '/subtasks',
            json={'title': 'AI subtask', 'execution_mode': 'ai'})
        self.assertEqual(response.status_code, 201, response.text)
        child = response.json()
        self.assertEqual((child['parent_task'], child['execution_mode'], child['status']), (human.id, 'ai', 'ready'))
        self.assertEqual(self.service.scheduler.next().task.id, child['id'])
        response = await self.client.post('/api/tasks/' + child['id'] + '/subtasks',
            json={'title': 'Manual follow-up', 'execution_mode': 'human'})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['status'], 'inbox')

    async def test_human_completion_reopening_and_chat_do_not_enable_ai(self):
        task = self.service.tasks.create(TaskCreate(title='Call supplier', execution_mode='human'))
        finished = self.service.tasks.control(task.id, 'complete')
        self.assertEqual((finished.status, finished.execution_mode), ('done', 'human'))
        reopened = self.service.tasks.control(task.id, 'reopen')
        self.assertEqual((reopened.status, reopened.execution_mode), ('inbox', 'human'))
        self.service.tasks.control(task.id, 'complete')
        response = await self.client.post('/api/tasks/' + task.id + '/chat',
            json={'content': 'Also ask about delivery', 'mode': 'revise', 'client_key': 'manual-revision-123'})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(self.service.repo.task(task.id).status, 'inbox')
        self.assertEqual(self.service.repo.task(task.id).execution_mode, 'human')
        self.assertIsNone(self.service.scheduler.next())

    async def test_recurrence_keeps_selected_executor(self):
        current = datetime.now(timezone.utc)
        for mode in ('human', 'ai'):
            task = self.service.tasks.create(TaskCreate(title='Repeat ' + mode, execution_mode=mode,
                deadline=current - timedelta(days=2), recurrence='daily'))
            self.service.tasks.control(task.id, 'complete')
            self.service.reminders.tick(current)
            child = self.service.repo.task(self.service.repo.get_setting('recurrence_created:' + task.id))
            self.assertEqual(child.execution_mode, mode)
            self.assertEqual(child.status, 'inbox' if mode == 'human' else 'ready')

    async def test_running_task_cannot_change_executor_and_explicit_launch_can(self):
        task = self.service.tasks.create(TaskCreate(title='Manual task', execution_mode='human'))
        queued = self.service.tasks.control(task.id, 'run_next')
        self.assertEqual((queued.execution_mode, queued.status), ('ai', 'ready'))
        self.service.worker.claim(self.service.scheduler.next())
        response = await self.client.patch('/api/tasks/' + task.id, json={'execution_mode': 'human'})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.service.repo.task(task.id).execution_mode, 'ai')

    def test_legacy_tasks_infer_executor_without_rewriting_data(self):
        self.assertEqual(Task(title='Reminder', status='inbox').execution_mode, 'human')
        self.assertEqual(Task(title='Queue', status='ready').execution_mode, 'ai')
        self.assertEqual(Task(title='Done reminder', status='done', completed_manually=True,
                              manual_previous_status='inbox').execution_mode, 'human')
