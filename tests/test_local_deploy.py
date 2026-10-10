import asyncio
import importlib.util
import json
from pathlib import Path
import pwd
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from cumulative_agent.coding import git
from cumulative_agent.config import Settings
from cumulative_agent.domain import BackgroundYield, Blocked, Project, TaskCreate
from cumulative_agent.local_deploy import LocalDeployment
from cumulative_agent.service import Service

spec=importlib.util.spec_from_file_location('host_deploy_worker',Path(__file__).parents[1]/'deploy/host_deploy_worker.py')
host=importlib.util.module_from_spec(spec);spec.loader.exec_module(host)


class LocalDeployTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.source=self.root/'source';self.source.mkdir()
        (self.source/'code.py').write_text('before\n')
        git(self.source,'init','-b','main');git(self.source,'add','--all')
        git(self.source,'-c','user.name=Test','-c','user.email=test@localhost','commit','-m','base')
        self.base=git(self.source,'rev-parse','HEAD').decode().strip()
        self.s=Service(Settings(database=str(self.root/'agent.sqlite3'),project_roots=[str(self.root)]),providers={})
        self.project=self.s.projects.register(Project(id='demo',path=str(self.source),local_deploy_target='demo'))
        self.task=self.s.tasks.create(TaskCreate(title='Rewrite',project='demo',handler='coding'))
        checkout=self.root/'checkout'
        git(self.source,'clone','--quiet',str(self.source),str(checkout))
        (checkout/'code.py').write_text('after\n');git(checkout,'add','--all')
        git(checkout,'-c','user.name=Test','-c','user.email=test@localhost','commit','-m','change')
        self.commit=git(checkout,'rev-parse','HEAD').decode().strip()
        directory=self.root/'artifacts/delivery-bundles';directory.mkdir(parents=True)
        self.bundle=directory/'change.bundle'
        git(checkout,'bundle','create',str(self.bundle),'HEAD','^'+self.base)
        self.state={'base':self.base,'commit':self.commit,'branch':'main','root':str(self.source),'bundle':str(self.bundle)}
        self.s.delivery.save('patch',self.task,'fixture',self.state)
        self.manifest=self.root/'targets.json'
        self.entry={'path':str(self.source),'owner':pwd.getpwuid(os.geteuid()).pw_name,'kind':'cumulative','unit':'example.service'}
        self.write_manifest()
        self.client=LocalDeployment(self.s.repo,str(self.manifest))
        self.s.delivery.local=self.client
        self.worker=host.HostWorker(self.s.settings.database,str(self.manifest))

    def write_manifest(self):
        self.manifest.write_text(json.dumps({'targets':{'demo':self.entry}}))

    async def asyncTearDown(self):
        self.worker.close();await self.s.stop();self.temp.cleanup()

    async def test_broker_imports_commit_as_owner_and_fast_forwards_exact_branch(self):
        job=self.client.submit(self.project,'promote',self.state)
        self.worker.tick()
        await self.client.wait(job,1)
        self.assertEqual(git(self.source,'rev-parse','HEAD').decode().strip(),self.commit)
        self.assertEqual((self.source/'code.py').read_text(),'after\n')
        self.assertEqual(git(self.source,'status','--porcelain'),b'')

    def test_warnings_are_not_parsed_as_command_results(self):
        output=self.worker.command(['/usr/bin/python3','-c','import sys; sys.stderr.write("warning\\n"); sys.stdout.write("container-id\\n")'],self.entry)
        self.assertEqual(output.decode().strip(),'container-id')

    async def test_broker_rejects_source_changes_without_overwriting(self):
        (self.source/'code.py').write_text('uncommitted\n')
        job=self.client.submit(self.project,'promote',self.state)
        self.worker.tick()
        with self.assertRaises(Blocked):await self.client.wait(job,1)
        self.assertEqual((self.source/'code.py').read_text(),'uncommitted\n')
        self.assertEqual(git(self.source,'rev-parse','HEAD').decode().strip(),self.base)

    async def test_job_cannot_supply_a_different_commit_or_source_path(self):
        payload=self.state|{'commit':'f'*40,'path':'/etc'}
        job=self.client.submit(self.project,'promote',payload)
        self.worker.tick()
        with self.assertRaises(Blocked):await self.client.wait(job,1)
        self.assertEqual(git(self.source,'rev-parse','HEAD').decode().strip(),self.base)

    async def test_missing_or_mismatched_target_is_rejected_before_submission(self):
        self.project.path=str(self.root)
        with self.assertRaises(Blocked):self.client.submit(self.project,'deploy',self.state)
        self.assertEqual(self.s.repo.all('SELECT * FROM host_deploy_jobs'),[])

    async def test_bundle_outside_shared_artifacts_is_rejected(self):
        job=self.client.submit(self.project,'promote',self.state|{'bundle':str(self.root/'checkout/code.py')})
        self.worker.tick()
        with self.assertRaises(Blocked):await self.client.wait(job,1)
        self.assertEqual(git(self.source,'rev-parse','HEAD').decode().strip(),self.base)

    async def test_self_restart_yields_without_cancelling_deployment_job(self):
        async def restart(identifier,timeout):
            self.s.repo.execute("UPDATE host_deploy_jobs SET status='running' WHERE id=?",(identifier,))
            raise asyncio.CancelledError()
        with patch.object(self.client,'wait',side_effect=restart):
            with self.assertRaises(BackgroundYield):
                await self.s.delivery.host_action('deploy',self.project,'patch',self.task,'fixture',self.state)
        self.assertEqual(self.s.repo.one('SELECT status FROM host_deploy_jobs')['status'],'running')
        with patch.object(self.worker,'deploy') as deploy:
            self.worker.tick()
        deploy.assert_called_once()
        # After startup the same request is consumed, without another restart.
        await self.s.delivery.host_action('deploy',self.project,'patch',self.task,'fixture',self.state)
        self.assertEqual(self.s.repo.one('SELECT COUNT(*) n FROM host_deploy_jobs')['n'],1)

    async def test_user_cancellation_cancels_pending_host_job(self):
        self.s.repo.set_setting('cancel_requested:'+self.task.id,True)
        with patch.object(self.client,'wait',new=AsyncMock(side_effect=asyncio.CancelledError())):
            with self.assertRaises(asyncio.CancelledError):
                await self.s.delivery.host_action('deploy',self.project,'patch',self.task,'fixture',self.state)
        self.assertEqual(self.s.repo.one('SELECT status FROM host_deploy_jobs')['status'],'cancelled')

    async def test_failed_host_job_gets_one_new_job_on_explicit_retry(self):
        with patch.object(self.worker,'promote',side_effect=host.DeploymentError('Failed')):
            first=self.client.submit(self.project,'promote',self.state);self.worker.tick()
        self.state['promote_job']=first
        original=LocalDeployment.wait
        async def complete(identifier,timeout):
            self.worker.tick();await original(self.client,identifier,timeout)
        with patch.object(self.client,'wait',side_effect=complete):
            await self.s.delivery.host_action('promote',self.project,'patch',self.task,'fixture',self.state)
        self.assertEqual(self.s.repo.one('SELECT COUNT(*) n FROM host_deploy_jobs')['n'],2)
        self.assertEqual(git(self.source,'rev-parse','HEAD').decode().strip(),self.commit)
