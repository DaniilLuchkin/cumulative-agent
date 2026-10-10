"""Human reminders and AI work remain independent, including on subtasks."""
import unittest
from datetime import datetime, timedelta, timezone

import httpx

from cumulative_agent.api import create_app
from cumulative_agent.domain import Task, TaskCreate, TaskPatch, now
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

    async def test_personal_project_supports_human_and_ai_without_repository(self):
        response=await self.client.post('/api/projects',json={'id':'personal','name':'Домашние дела'})
        self.assertEqual(response.status_code,201,response.text)
        self.assertIsNone(response.json()['path']);self.assertIsNone(response.json()['git_repo'])
        human=await self.client.post('/api/tasks',json={'title':'Buy groceries','project':'personal','execution_mode':'human'})
        ai=await self.client.post('/api/tasks',json={'title':'Plan meals','project':'personal','execution_mode':'ai'})
        self.assertEqual(human.status_code,201,human.text);self.assertEqual(ai.status_code,201,ai.text)
        self.assertEqual(self.service.scheduler.next().task.id,ai.json()['id'])
        recurrence=await self.client.post('/api/tasks',json={'title':'After commits','project':'personal',
            'recurrence':'project_changes','recurrence_every_changes':2})
        self.assertEqual(recurrence.status_code,400,recurrence.text)
        self.assertIn('репозиторий',recurrence.json()['detail'])

    async def test_hierarchy_pages_keep_high_priority_descendants_with_parent(self):
        parent=self.service.tasks.create(TaskCreate(title='Parent',execution_mode='human',priority=1))
        child=self.service.tasks.create(TaskCreate(title='Child',execution_mode='ai',priority=100,parent_task=parent.id))
        grandchild=self.service.tasks.create(TaskCreate(title='Grandchild',execution_mode='human',priority=120,parent_task=child.id))
        other=self.service.tasks.create(TaskCreate(title='Other family',execution_mode='human',priority=10))
        params={'hierarchical':'true','status':'all','limit':1,'project':'other'}
        first=(await self.client.get('/api/task-list',params=params)).json()
        self.assertEqual(first['total'],2)
        self.assertEqual([t['id'] for t in first['items']],[other.id])
        self.assertEqual(first['next_offset'],1)
        second=(await self.client.get('/api/task-list',params={**params,'offset':1})).json()
        self.assertEqual([t['id'] for t in second['items']],[parent.id,child.id,grandchild.id])
        self.assertEqual(second['depths'],{parent.id:0,child.id:1,grandchild.id:2})
        self.assertIsNone(second['next_offset'])
        filtered=(await self.client.get('/api/task-list',params={**params,'search':'Grandchild'})).json()
        self.assertEqual(filtered['depths'],{grandchild.id:0})

    async def test_related_runs_and_legacy_chat_replies_are_not_subtasks(self):
        parent=self.service.tasks.create(TaskCreate(title='Parent',execution_mode='human'))
        child=self.service.tasks.create(TaskCreate(title='Real subtask',execution_mode='human',parent_task=parent.id))
        self.service.tasks.control(parent.id,'complete')
        retry=self.service.tasks.control(parent.id,'retry')
        message=self.service.conversations.send(parent.id,'Discuss the report')
        chat_id=message['reply_task_id']
        repeat=self.service.tasks.create(TaskCreate(title='Repeat',execution_mode='human',parent_task=parent.id,recurring_origin=parent.id))
        review=self.service.tasks.create(TaskCreate(title='Review patch',parent_task=parent.id,proposal_action='merge'))
        # Old stored tasks predate the relationship field, including chat replies
        # created without a client key. They must retain the same distinction.
        for task_id in (child.id,retry.id,chat_id,repeat.id,review.id):
            self.service.repo.execute("UPDATE tasks SET payload=json_remove(payload,'$.parent_relation') WHERE id=?",(task_id,))
        self.service.tasks.update(chat_id,TaskPatch(description='An updated legacy chat reply'))
        self.assertEqual(self.service.repo.task(chat_id).parent_relation,'chat')
        page=(await self.client.get('/api/task-list',params={'hierarchical':'true','status':'all'})).json()
        self.assertEqual(page['depths'][child.id],1)
        for task_id in (retry.id,chat_id,repeat.id,review.id):self.assertEqual(page['depths'][task_id],0)
        detail=(await self.client.get('/api/tasks/'+parent.id)).json()
        self.assertEqual([t['id'] for t in detail['subtasks']],[child.id])
        self.assertEqual({t['parent_relation'] for t in detail['related_tasks']},{'retry','chat','recurrence','review'})

    async def test_editing_request_discards_checkpoint_but_metadata_keeps_it(self):
        for change in ({'description':'New request'},{'title':'New title'},
                       {'project':'resource_search'},{'preferred_model':'mock/cheap'},
                       {'complexity':'complex'}):
            with self.subTest(change=change):
                task=self.service.tasks.create(TaskCreate(title='Original request',handler='coding',max_steps=8))
                self.service.repo.execute('INSERT INTO workflow_checkpoints VALUES(?,?,?)',(task.id,'{}',now()))
                self.service.tasks.update(task.id,TaskPatch(priority=20,deadline=datetime.now(timezone.utc)))
                self.assertIsNotNone(self.service.repo.one('SELECT * FROM workflow_checkpoints WHERE task_id=?',(task.id,)))
                self.service.tasks.update(task.id,TaskPatch(**change))
                self.assertIsNone(self.service.repo.one('SELECT * FROM workflow_checkpoints WHERE task_id=?',(task.id,)))

    async def test_claim_rejects_request_edited_after_selection(self):
        task=self.service.tasks.create(TaskCreate(title='Original request'))
        stale=self.service.scheduler.next()
        self.service.tasks.update(task.id,TaskPatch(description='A different requirement'))
        self.assertIsNone(self.service.worker.claim(stale))
        fresh=self.service.scheduler.next()
        self.assertIn('A different requirement',fresh.prompt)
        self.assertIsNotNone(self.service.worker.claim(fresh))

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
