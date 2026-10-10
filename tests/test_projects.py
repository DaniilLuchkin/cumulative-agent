import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from subprocess import run
from unittest.mock import AsyncMock, patch

from cumulative_agent.config import Settings
from cumulative_agent.domain import Project, TaskCreate
from cumulative_agent.project_catalog import github_url
from cumulative_agent.service import Service


def git(path,*args):
    result=run(['git','-C',str(path),*args],capture_output=True,text=True,check=True)
    return result.stdout.strip()


class ProjectTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.source=self.root/'demo';self.source.mkdir()
        git(self.source,'init','-q')
        git(self.source,'config','user.name','Tester');git(self.source,'config','user.email','test@example.com')
        (self.source/'a.txt').write_text('0')
        git(self.source,'add','.');git(self.source,'commit','-qm','initial')
        git(self.source,'remote','add','origin','git@github.com:owner/demo.git')
        self.service=Service(Settings(database=str(self.root/'agent.sqlite3'),project_roots=[str(self.root)]),providers={})

    async def asyncTearDown(self):
        await self.service.stop();self.tmp.cleanup()

    def commit(self,value):
        (self.source/'a.txt').write_text(value)
        git(self.source,'add','.');git(self.source,'commit','-qm',value)

    def test_local_discovery_defaults_and_github_mapping(self):
        ids={p.id for p in self.service.projects.list()}
        self.assertTrue({'other','resource_search','demo'}<=ids)
        project=self.service.projects.get('demo')
        self.assertEqual(project.git_repo,'https://github.com/owner/demo')
        self.service.projects.import_github([{'full_name':'owner/demo','url':'https://github.com/owner/demo','pushed_at':'2026-10-01T00:00:00Z'},
                                             {'full_name':'owner/remote','url':'https://github.com/owner/remote','pushed_at':'2026-10-02T00:00:00Z'}])
        self.assertEqual(len([p for p in self.service.projects.list() if p.git_repo=='https://github.com/owner/demo']),1)
        self.assertIsNone(self.service.projects.get('remote').path)
        task=self.service.tasks.create(TaskCreate(title='Uncategorized',status='inbox'))
        self.assertEqual(task.project,'other')
        with self.assertRaises(ValueError):self.service.projects.register(Project(id='other',path=str(self.source)))

    def test_project_change_rule_waits_for_commits_and_reanchors(self):
        task=self.service.tasks.create(TaskCreate(title='Review after two changes',project='demo',handler='system_report',
                                                  required_capabilities=[],recurrence='project_changes',recurrence_every_changes=2))
        self.assertIsNone(self.service.scheduler.next())
        self.commit('1');self.assertIsNone(self.service.scheduler.next())
        self.commit('2');self.assertEqual(self.service.scheduler.next().task.id,task.id)
        self.service.tasks.control(task.id,'complete')
        self.service.reminders.tick(datetime.now(timezone.utc))
        child=self.service.repo.decode_task(self.service.repo.one("SELECT * FROM tasks WHERE json_extract(payload,'$.parent_task')=?",(task.id,)))
        self.assertEqual(child.recurrence_anchor_sha,git(self.source,'rev-parse','HEAD'))
        self.assertIsNone(self.service.scheduler.next())
        self.service.reminders.tick(datetime.now(timezone.utc))
        self.assertEqual(self.service.repo.one("SELECT COUNT(*) n FROM tasks WHERE json_extract(payload,'$.parent_task')=?",(task.id,))['n'],1)

    def test_github_push_confirmation_is_one_use(self):
        task=self.service.tasks.create(TaskCreate(title='Code review',project='demo',handler='coding'))
        project=self.service.projects.get('demo')
        patch_file=self.root/'changes.patch';patch_file.write_text('patch')
        head=git(self.source,'rev-parse','HEAD')
        source=(task,project,self.source,patch_file,head,{'changed_files':['a.txt']})
        with patch.object(self.service.github_push,'_source',return_value=source),patch.object(self.service.github_push,'_push',return_value='a'*40) as push:
            preview=self.service.github_push.prepare(task.id)
            push.assert_not_called()
            result=self.service.github_push.confirm(preview['request_id'])
            self.assertEqual(result['commit'],'a'*40)
            push.assert_called_once()
            with self.assertRaises(ValueError):self.service.github_push.confirm(preview['request_id'])

    def test_push_creates_only_new_branch_and_leaves_source_unchanged(self):
        target=self.root/'target.git';run(['git','init','--bare','-q',str(target)],check=True)
        head=git(self.source,'rev-parse','HEAD')
        (self.source/'a.txt').write_text('changed')
        result=run(['git','-C',str(self.source),'diff','--binary'],capture_output=True,check=True)
        patch_file=self.root/'changes.patch';patch_file.write_bytes(result.stdout)
        git(self.source,'checkout','--','a.txt')
        self.service.integrations.secrets.set('github',{'token':'test-token'})
        branch='agent/task-safe-test'
        commit=self.service.github_push._push(self.source,patch_file,head,str(target),branch,'task-id')
        self.assertEqual(git(self.source,'rev-parse','HEAD'),head)
        self.assertEqual((self.source/'a.txt').read_text(),'0')
        self.assertEqual(git(target,'rev-parse','refs/heads/'+branch),commit)

    async def test_github_connection_imports_selected_remote_projects(self):
        metadata={'full_name':'owner/remote','html_url':'https://github.com/owner/remote','permissions':{'push':True},'pushed_at':'2026-10-02T00:00:00Z'}
        with patch.object(self.service.integrations,'request',new=AsyncMock(side_effect=[{'login':'owner'},[],[metadata]])):
            status=await self.service.integrations.connect_github('github_pat_test_token')
            repos=await self.service.integrations.github_repositories()
        self.assertTrue(status['connected']);self.assertEqual(repos[0]['full_name'],'owner/remote')
        self.service.projects.import_github(repos)
        self.assertIsNone(self.service.projects.get('remote').path)
        self.service.integrations.disconnect_github()
        self.assertFalse(self.service.integrations.snapshot()['github']['connected'])

    async def test_remote_change_rule_uses_github_comparison(self):
        self.service.projects.register(Project(id='remote',name='Remote',git_repo='https://github.com/owner/remote',git_default_branch='main'))
        self.service.integrations.secrets.set('github',{'token':'github_pat_test_token'})
        task=self.service.tasks.create(TaskCreate(title='Review remote changes',project='remote',handler='system_report',
                                                  required_capabilities=[],recurrence='project_changes',recurrence_every_changes=2,
                                                  recurrence_anchor_sha='a'*40))
        self.assertIsNone(self.service.scheduler.next())
        with patch.object(self.service.integrations,'github_head',new=AsyncMock(return_value='b'*40)),\
             patch.object(self.service.integrations,'github_changes',new=AsyncMock(return_value=2)) as compare:
            await self.service.integrations.refresh_github_recurrences(self.service.projects)
        compare.assert_awaited_once()
        self.assertEqual(self.service.scheduler.next().task.id,task.id)


class GitHubUrlTests(unittest.TestCase):
    def test_only_canonical_github_remotes_are_accepted(self):
        self.assertEqual(github_url('git@github.com:owner/repo.git'),'https://github.com/owner/repo')
        self.assertIsNone(github_url('https://github.com.evil.example/owner/repo'))
        self.assertIsNone(github_url('https://github.com/owner/repo?token=secret'))
