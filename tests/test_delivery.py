import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from cumulative_agent.api import create_app
from cumulative_agent.coding import git
from cumulative_agent.domain import Blocked, Completion, Project, TaskCreate, TaskPatch
from cumulative_agent.service import Service
from test_system import settings


class Model:
    def __init__(self):
        self.calls = 0

    async def complete(self, *args):
        self.calls += 1
        return Completion(text=json.dumps({'summary':'Fix addition', 'changes':[
            {'path':'calc.py', 'content':'def add(a, b):\n    return a + b\n'}]}),
            input_tokens=100, output_tokens=100, cost=.00003)


class Tests:
    async def run(self, tree, commands, timeout):
        assert 'return a + b' in (tree/'calc.py').read_text()
        return [{'command':commands[0], 'status':'passed'}]


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root/'source'
        self.source.mkdir()
        (self.source/'calc.py').write_text('def add(a, b):\n    return a - b\n')
        git(self.source, 'init', '-b', 'main')
        git(self.source, 'add', '--all')
        git(self.source, '-c', 'user.name=Test', '-c', 'user.email=test@localhost', 'commit', '-m', 'base')
        self.head = git(self.source, 'rev-parse', 'HEAD')
        self.remote = self.root/'remote.git'
        subprocess.run(['git','init','--bare','--quiet',str(self.remote)], check=True)
        git(self.source, 'remote', 'add', 'origin', str(self.remote))
        self.model = Model()
        self.cfg = settings(str(self.root/'agent.sqlite3'), project_roots=[str(self.root)])
        self.s = Service(self.cfg, providers={'mock':self.model})
        self.marker = self.root/'deployed'
        deploy=['/usr/bin/python3', '-c',
                'import os,pathlib; p=pathlib.Path('+repr(str(self.marker))+'); p.write_text(p.read_text()+os.environ["CUMULATIVE_COMMIT"]+"\\n" if p.exists() else os.environ["CUMULATIVE_COMMIT"]+"\\n")']
        self.s.projects.register(Project(id='demo',path=str(self.source),
            allowed_actions=['read_code','worktree','code_patch','run_tests'], share_code_with_llm=True,
            context_paths=['calc.py'],editable_paths=['calc.py'],test_commands=[['python3','-m','unittest']],
            deploy_commands=[deploy]))
        self.s.coding.sandbox = Tests()

    async def asyncTearDown(self):
        await self.s.stop()
        self.temp.cleanup()

    async def execute(self, task=None):
        task = task or self.s.tasks.create(TaskCreate(title='Rewrite code', project='demo', handler='coding',
            max_steps=8, required_capabilities=['coding'], max_attempts=1))
        selection = self.s.scheduler.next()
        self.assertIsNotNone(selection)
        run_id = self.s.worker.claim(selection)
        await self.s.worker.execute(selection, run_id)
        return self.s.repo.task(task.id), self.s.repo.one('SELECT * FROM task_runs WHERE id=?', (run_id,))

    def update(self, **values):
        project=self.s.projects.get('demo')
        self.s.projects.register(Project.model_validate(project.model_dump() | values))

    async def test_tested_patch_is_committed_pushed_and_deployed(self):
        task,run=await self.execute()
        self.assertEqual(task.status,'done',run['error'])
        result=json.loads(run['result'])
        self.assertFalse(result['review_required'])
        self.assertTrue(result['production_modified'])
        commit=result['delivery']['commit']
        self.assertEqual(git(self.source,'rev-parse','HEAD').decode().strip(),commit)
        self.assertEqual(git(self.remote,'rev-parse','refs/heads/main').decode().strip(),commit)
        self.assertEqual(self.marker.read_text(),commit+'\n')
        self.assertIn('return a + b',(self.source/'calc.py').read_text())
        self.assertEqual(git(self.source,'status','--porcelain'),b'')
        stages=self.s.repo.all('SELECT name FROM run_stages WHERE run_id=? ORDER BY id',(run['id'],))
        names=[row['name'] for row in stages]
        self.assertLess(names.index('tests'),names.index('commit'))
        self.assertLess(names.index('push'),names.index('deploy'))

    async def test_read_only_agent_delivers_via_host_broker(self):
        from test_local_deploy import host
        from cumulative_agent.local_deploy import LocalDeployment
        import os
        import pwd
        manifest=self.root/'local-targets.json'
        manifest.write_text(json.dumps({'targets':{'demo':{'path':str(self.source),
            'owner':pwd.getpwuid(os.geteuid()).pw_name,'kind':'compose'}}}))
        self.update(local_deploy_target='demo',deploy_commands=[])
        client=LocalDeployment(self.s.repo,str(manifest));self.s.delivery.local=client
        broker=host.HostWorker(self.cfg.database,str(manifest))
        original_wait=LocalDeployment.wait
        original_git=self.s.delivery.git
        async def wait(identifier,timeout):
            broker.tick();await original_wait(client,identifier,timeout)
        async def read_only(root,*args,**kwargs):
            if root==self.source and args[0] in ('fetch','merge'):
                raise AssertionError('The agent must not write into the source repository')
            return await original_git(root,*args,**kwargs)
        def deploy(target,payload):
            broker.validate(target,payload)
            self.marker.write_text(payload['commit'])
        try:
            with patch.object(client,'wait',side_effect=wait),patch.object(broker,'deploy',side_effect=deploy),patch.object(self.s.delivery,'git',side_effect=read_only):
                task,run=await self.execute()
            self.assertEqual(task.status,'done',run['error'])
            self.assertEqual(self.model.calls,1)
            state=json.loads(run['result'])['delivery']
            self.assertEqual(self.marker.read_text(),state['commit'])
            self.assertEqual(git(self.source,'rev-parse','HEAD').decode().strip(),state['commit'])
            self.assertEqual([r['action'] for r in self.s.repo.all('SELECT action FROM host_deploy_jobs ORDER BY created_at')],['promote','deploy'])
        finally:
            broker.close()

    async def test_deploy_failure_retries_without_model_or_duplicate_commit(self):
        self.update(deploy_commands=[['/usr/bin/false']])
        task,run=await self.execute()
        self.assertEqual(task.status,'failed')
        commit=git(self.source,'rev-parse','HEAD')
        self.assertNotEqual(commit,self.head)
        self.assertEqual(self.model.calls,1)
        self.update(deploy_commands=[['/usr/bin/touch',str(self.marker)]])
        retry=self.s.tasks.control(task.id,'retry')
        task,run=await self.execute(retry)
        self.assertEqual(task.status,'done',run['error'])
        self.assertEqual(self.model.calls,1)
        self.assertEqual(git(self.source,'rev-parse','HEAD'),commit)
        self.assertTrue(self.marker.exists())

    async def test_changed_request_after_failed_deploy_calls_model_and_delivers_new_patch(self):
        self.update(deploy_commands=[['/usr/bin/false']])
        task,run=await self.execute()
        self.assertEqual(task.status,'failed')
        self.s.tasks.update(task.id,TaskPatch(description='Implement multiplication instead of addition'))

        async def multiplication(model,prompt,*args):
            self.assertIn('Implement multiplication instead of addition',prompt)
            self.model.calls+=1
            return Completion(text=json.dumps({'summary':'Implement multiplication','changes':[
                {'path':'calc.py','content':'def add(a, b):\n    return a * b\n'}]}),
                input_tokens=100,output_tokens=100,cost=.00003)
        self.model.complete=multiplication

        async def verify_multiplication(tree,commands,timeout):
            self.assertIn('return a * b',(tree/'calc.py').read_text())
            return [{'command':commands[0],'status':'passed'}]
        self.s.coding.sandbox.run=verify_multiplication
        self.update(deploy_commands=[['/usr/bin/touch',str(self.marker)]])
        retry=self.s.tasks.control(task.id,'run_next')
        finished,run=await self.execute(retry)
        self.assertEqual(finished.status,'done',run['error'])
        self.assertEqual(self.model.calls,2)
        self.assertIn('return a * b',(self.source/'calc.py').read_text())
        self.assertEqual(json.loads(run['result'])['summary'],'Implement multiplication')

    async def test_github_push_waits_for_connection_then_flushes(self):
        git(self.source,'remote','set-url','origin','https://github.com/owner/demo')
        self.update(git_repo='https://github.com/owner/demo')
        task,run=await self.execute()
        self.assertEqual(task.status,'done',run['error'])
        self.assertEqual(json.loads(run['result'])['delivery']['push_status'],'awaiting_github')
        self.assertTrue(self.marker.exists())
        before=self.marker.read_text()
        self.s.integrations.secrets.set('github',{'token':'synthetic-token'})
        real_git=self.s.delivery.git
        async def redirected(root,*args,**kwargs):
            if 'push' in args:
                self.assertEqual(kwargs['env']['CUMULATIVE_GITHUB_TOKEN'],'synthetic-token')
                args=('push','--quiet',str(self.remote),args[-1])
            return await real_git(root,*args,**kwargs)
        with patch.object(self.s.delivery,'git',side_effect=redirected):
            await self.s.delivery.flush_pending()
        state=json.loads(self.s.repo.one('SELECT payload FROM code_deliveries')['payload'])
        self.assertEqual(state['push_status'],'pushed')
        self.assertEqual(git(self.remote,'rev-parse','refs/heads/main').decode().strip(),state['commit'])
        self.assertEqual(self.marker.read_text(),before)

    async def test_credential_bearing_github_remote_is_deferred_without_exposure(self):
        git(self.source,'remote','set-url','origin','https://synthetic-secret@github.com/owner/demo.git')
        task,run=await self.execute()
        self.assertEqual(task.status,'done',run['error'])
        self.assertEqual(json.loads(run['result'])['delivery']['push_status'],'awaiting_github')
        self.assertNotIn('synthetic-secret',run['result'])
        self.assertNotIn('synthetic-secret',self.s.repo.one('SELECT payload FROM code_deliveries')['payload'])

    async def test_remote_rejection_stops_deployment_and_retry_keeps_commit(self):
        with patch.object(self.s.delivery,'push',new=AsyncMock(side_effect=Blocked('Rejected'))):
            task,run=await self.execute()
        self.assertEqual(task.status,'failed')
        self.assertFalse(self.marker.exists())
        commit=git(self.source,'rev-parse','HEAD')
        task,run=await self.execute(self.s.tasks.control(task.id,'retry'))
        self.assertEqual(task.status,'done',run['error'])
        self.assertEqual(self.model.calls,1)
        self.assertEqual(git(self.source,'rev-parse','HEAD'),commit)

    async def test_dirty_source_is_preserved(self):
        (self.source/'calc.py').write_text('my unfinished changes')
        task,run=await self.execute()
        self.assertEqual(task.status,'failed')
        self.assertEqual((self.source/'calc.py').read_text(),'my unfinished changes')
        self.assertEqual(git(self.source,'rev-parse','HEAD'),self.head)
        self.assertFalse(self.marker.exists())

    async def test_failed_tests_never_update_push_or_deploy(self):
        self.s.coding.sandbox.run=AsyncMock(return_value=[{'status':'failed'}])
        task,run=await self.execute()
        self.assertEqual(task.status,'failed')
        self.assertEqual(git(self.source,'rev-parse','HEAD'),self.head)
        self.assertEqual(self.s.repo.all('SELECT * FROM code_deliveries'),[])
        self.assertFalse(self.marker.exists())

    async def test_missing_deploy_config_is_actionable_and_resume_uses_patch(self):
        self.update(deploy_commands=[])
        task,run=await self.execute()
        self.assertEqual(task.status,'failed')
        self.assertIn('команду редеплоя',run['error'])
        self.assertEqual(git(self.source,'rev-parse','HEAD'),self.head)
        self.update(deploy_commands=[['/usr/bin/touch',str(self.marker)]])
        task,run=await self.execute(self.s.tasks.control(task.id,'retry'))
        self.assertEqual(task.status,'done',run['error'])
        self.assertEqual(self.model.calls,1)

    async def test_completed_delivery_is_not_repeated_after_interrupted_report(self):
        original=self.s.coding.artifact
        def fail_report(task,run,kind,path,**meta):
            if kind=='report':raise RuntimeError('Simulated crash after deployment')
            return original(task,run,kind,path,**meta)
        with patch.object(self.s.coding,'artifact',side_effect=fail_report):
            task,run=await self.execute()
        self.assertEqual(task.status,'failed')
        before=self.marker.read_text()
        task,run=await self.execute(self.s.tasks.control(task.id,'retry'))
        self.assertEqual(task.status,'done',run['error'])
        self.assertEqual(self.marker.read_text(),before)
        self.assertEqual(self.model.calls,1)

    async def test_setup_endpoint_preserves_quoted_command_and_validates_it(self):
        app=create_app(self.cfg,self.s,start_worker=False)
        app.state.service=self.s
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test',headers={'Authorization':'Bearer '+self.cfg.api_token}) as client:
            body={'allow_coding':True,'context_paths':['calc.py'],'editable_paths':['calc.py'],
                  'test_command':'python3 -m unittest','deploy_command':'/usr/bin/touch "file with spaces"',
                  'automatic_delivery':True,'git_remote':'origin','deploy_timeout_seconds':90}
            response=await client.patch('/api/projects/demo/setup',json=body)
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()['deploy_commands'],[['/usr/bin/touch','file with spaces']])
            body['deploy_command']='"unterminated'
            response=await client.patch('/api/projects/demo/setup',json=body)
            self.assertEqual(response.status_code,400)
            self.assertEqual(self.s.projects.get('demo').deploy_timeout_seconds,90)
