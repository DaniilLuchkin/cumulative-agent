"""Corrections reactivate the original task and preserve completed run history."""
import unittest

import httpx

from cumulative_agent.api import create_app
from cumulative_agent.domain import TaskCreate, now
from cumulative_agent.service import Service
from test_system import MockProvider, settings


class TaskRevisionTests(unittest.IsolatedAsyncioTestCase):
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

    async def finish(self):
        selection = self.service.scheduler.next()
        run = self.service.worker.claim(selection)
        await self.service.worker.execute(selection, run)
        return run

    async def test_revision_keeps_task_id_and_history_and_runs_again(self):
        task = self.service.tasks.create(TaskCreate(title='Prepare report', description='Original instructions'))
        first_run = await self.finish()
        self.assertEqual(self.service.repo.task(task.id).status, 'done')
        self.service.repo.execute('INSERT INTO workflow_checkpoints VALUES(?,?,?)', (task.id, '{}', now()))
        body = {'content': 'Add conclusions', 'mode': 'revise', 'client_key': 'revision-test-12345'}
        response = await self.client.post('/api/tasks/' + task.id + '/chat', json=body)
        self.assertEqual(response.status_code, 201, response.text)
        revised = self.service.repo.task(task.id)
        self.assertEqual(revised.id, task.id)
        self.assertEqual(revised.status, 'ready')
        self.assertIn('Original instructions', revised.description)
        self.assertIn('Verified mock report', revised.description)
        self.assertIn('Add conclusions', revised.description)
        self.assertEqual(len(self.service.repo.tasks()), 1)
        self.assertIsNone(self.service.repo.one('SELECT * FROM workflow_checkpoints WHERE task_id=?', (task.id,)))
        duplicate = await self.client.post('/api/tasks/' + task.id + '/chat', json=body)
        self.assertEqual(duplicate.json()['id'], response.json()['id'])
        second_run = await self.finish()
        self.assertNotEqual(first_run, second_run)
        detail = (await self.client.get('/api/tasks/' + task.id)).json()
        self.assertEqual(detail['task']['status'], 'done')
        self.assertEqual(len(detail['runs']), 2)
        self.assertTrue(all(run['result'] == 'Verified mock report' for run in detail['runs']))
        duplicate = await self.client.post('/api/tasks/' + task.id + '/chat', json=body)
        self.assertEqual(duplicate.json()['id'], response.json()['id'])
        self.assertEqual(self.service.repo.task(task.id).status, 'done')
        self.assertEqual(len(self.service.conversations.messages(task.id)), 2)
        page = (await self.client.get('/api/task-list?status=all&project=other')).json()
        self.assertEqual([row['id'] for row in page['items']], [task.id])

    async def test_running_and_proposal_tasks_cannot_be_revised(self):
        task = self.service.tasks.create(TaskCreate(title='Running'))
        self.service.worker.claim(self.service.scheduler.next())
        response = await self.client.post('/api/tasks/' + task.id + '/chat',
            json={'content': 'Change', 'mode': 'revise', 'client_key': 'running-revision-123'})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.service.repo.task(task.id).status, 'running')
        self.assertEqual(self.service.conversations.messages(task.id), [])
        proposal = self.service.tasks.create(TaskCreate(title='Approval', proposal_action='payment'))
        response = await self.client.post('/api/tasks/' + proposal.id + '/chat',
            json={'content': 'Change', 'mode': 'revise', 'client_key': 'proposal-revision-123'})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.service.repo.task(proposal.id).status, 'blocked')

    async def test_revision_rolls_back_if_message_cannot_be_stored(self):
        task = self.service.tasks.create(TaskCreate(title='Original', status='inbox'))
        self.service.tasks.control(task.id, 'complete')
        self.service.repo.execute('INSERT INTO workflow_checkpoints VALUES(?,?,?)', (task.id, '{}', now()))
        self.service.repo.execute("CREATE TRIGGER reject_revision BEFORE INSERT ON task_messages BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
        with self.assertRaises(Exception):
            await self.client.post('/api/tasks/' + task.id + '/chat',
                json={'content': 'Change', 'mode': 'revise', 'client_key': 'rollback-revision-123'})
        self.assertEqual(self.service.repo.task(task.id).status, 'done')
        self.assertEqual(self.service.repo.task(task.id).description, '')
        self.assertIsNotNone(self.service.repo.one('SELECT * FROM workflow_checkpoints WHERE task_id=?', (task.id,)))
