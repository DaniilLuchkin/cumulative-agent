import asyncio
import unittest
from datetime import datetime, timedelta, timezone

from cumulative_agent.domain import TaskCreate
from cumulative_agent.providers import ProviderFailure
from cumulative_agent.service import Service
from test_system import MockProvider, settings


class ControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_next_promotes_waiting_user_task_without_bypassing_pause(self):
        service=Service(settings(),providers={'mock':MockProvider()})
        try:
            first=service.tasks.create(TaskCreate(title='Higher priority',priority=30))
            later=service.tasks.create(TaskCreate(title='Scheduled later',status='inbox',priority=0,
                start_after=datetime.now(timezone.utc)+timedelta(days=1)))
            self.assertEqual(service.scheduler.next().task.id,first.id)
            queued=service.tasks.control(later.id,'run_next')
            self.assertEqual(queued.status,'ready')
            self.assertIsNone(queued.start_after)
            self.assertIsNotNone(queued.run_next_requested_at)
            self.assertEqual(service.scheduler.next().task.id,later.id)
            service.repo.set_setting('paused',True)
            self.assertIsNone(service.scheduler.next())
            service.repo.set_setting('paused',False)
            selection=service.scheduler.next();self.assertEqual(selection.task.id,later.id)
            self.assertIsNotNone(service.worker.claim(selection))
            self.assertIsNone(service.repo.task(later.id).run_next_requested_at)
        finally:await service.stop()

    async def test_run_next_of_failed_task_creates_bounded_retry(self):
        service=Service(settings(),providers={})
        try:
            task=service.tasks.create(TaskCreate(title='Failed',max_attempts=1))
            service.repo.execute("UPDATE tasks SET status='failed',attempts=1 WHERE id=?",(task.id,))
            queued=service.tasks.control(task.id,'run_next')
            self.assertNotEqual(queued.id,task.id)
            self.assertEqual(queued.parent_task,task.id)
            self.assertEqual(queued.status,'ready')
            self.assertIsNotNone(queued.run_next_requested_at)
            self.assertEqual(service.repo.task(task.id).status,'failed')
            self.assertEqual(service.tasks.control(task.id,'run_next').id,queued.id)
            background=service.tasks.create(TaskCreate(title='Background',type='maintenance'))
            with self.assertRaises(ValueError):service.tasks.control(background.id,'run_next')
        finally:await service.stop()

    async def test_cancel_remote_run_settles_reservation_and_never_retries(self):
        entered=asyncio.Event()
        class Slow:
            async def complete(self,*args):
                entered.set();await asyncio.Event().wait()
        service=Service(settings(),providers={'mock':Slow()})
        try:
            task=service.tasks.create(TaskCreate(title='Long task'))
            service.worker.start();await asyncio.wait_for(entered.wait(),2)
            running=list(service.worker.running.values())
            service.tasks.control(task.id,'cancel')
            await asyncio.wait_for(asyncio.gather(*running),2)
            run=service.repo.one('SELECT * FROM task_runs WHERE task_id=?',(task.id,))
            self.assertEqual(run['status'],'cancelled');self.assertEqual(service.repo.task(task.id).status,'cancelled')
            self.assertEqual(run['charged_cost'],run['reserved_cost']);self.assertIsNone(service.repo.task(task.id).next_run_at)
        finally:await service.stop()

    async def test_explicit_retry_creates_one_new_task_without_resetting_old_attempts(self):
        service=Service(settings(),providers={})
        try:
            task=service.tasks.create(TaskCreate(title='Failed'))
            service.repo.execute("UPDATE tasks SET status='failed',attempts=3 WHERE id=?",(task.id,))
            first=service.tasks.control(task.id,'retry');second=service.tasks.control(task.id,'retry')
            self.assertEqual(first.id,second.id);self.assertNotEqual(task.id,first.id)
            self.assertEqual(first.parent_task,task.id);self.assertEqual(first.attempts,0);self.assertEqual(service.repo.task(task.id).attempts,3)
        finally:await service.stop()
