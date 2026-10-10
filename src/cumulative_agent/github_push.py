"""One-use, reviewable pushes of tested agent patches to new GitHub branches."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from .domain import now
from .project_catalog import git_meta, github_url


class GitHubPush:
    def __init__(self, service):
        self.service=service

    def _source(self, task_id):
        s=self.service
        task=s.repo.task(task_id)
        if not task or task.handler!='coding' or task.status!='done' or not task.project:
            raise ValueError('Нужна завершённая задача с проверенным изменением кода')
        project=s.projects.get(task.project)
        if not project or not project.git_repo:
            raise ValueError('Проект должен быть сопоставлен с GitHub')
        source=project.path or str(s.coding.remote_checkout_path(task.id))
        try:root=Path(source).resolve(strict=True)
        except OSError:raise ValueError('Локальная копия проекта недоступна; запустите кодовую задачу заново') from None
        is_remote_cache=not project.path and root==s.coding.remote_checkout_path(task.id).resolve()
        if not is_remote_cache and not any(root==Path(p).resolve() or Path(p).resolve() in root.parents for p in s.settings.project_roots):
            raise ValueError('Путь проекта больше не разрешён')
        remote=github_url(git_meta(str(root),'config','--get','remote.origin.url'))
        if remote and remote!=project.git_repo:raise ValueError('GitHub remote проекта изменился; обновите привязку')
        if not s.integrations.secrets.get('github'):raise ValueError('Подключите GitHub в настройках')
        row=s.repo.one("SELECT r.id, a.path,a.id report_id FROM task_runs r JOIN artifacts a ON a.run_id=r.id AND a.kind='report' WHERE r.task_id=? AND r.status='done' ORDER BY r.finished_at DESC LIMIT 1",(task_id,))
        if not row:raise ValueError('Отчёт о проверенном изменении не найден')
        report_path=Path(row['path']).resolve()
        if s.coding.root.resolve() not in report_path.parents or not report_path.is_file():raise ValueError('Отчёт недоступен')
        report=json.loads(report_path.read_text())
        if not report.get('tests_passed') or not report.get('changed_files') or not report.get('patch_artifact'):
            raise ValueError('Отправлять можно только проверенный patch с изменениями')
        patch_row=s.repo.one("SELECT path FROM artifacts WHERE id=? AND run_id=? AND task_id=? AND kind='patch'",(report['patch_artifact'],row['id'],task_id))
        if not patch_row:raise ValueError('Patch не найден')
        patch=Path(patch_row['path']).resolve()
        if s.coding.root.resolve() not in patch.parents or not patch.is_file() or patch.stat().st_size>s.settings.limits.max_patch_bytes*3:
            raise ValueError('Patch недоступен или превышает лимит')
        stage=s.repo.one("SELECT metadata FROM run_stages WHERE run_id=? AND name='context' ORDER BY id DESC LIMIT 1",(row['id'],))
        head=json.loads(stage['metadata']).get('source_head') if stage else None
        if not head or not re.fullmatch(r'[0-9a-f]{40}',head):raise ValueError('Исходный коммит не найден')
        if git_meta(str(root),'rev-parse','HEAD')!=head:raise ValueError('Проект изменился после проверки patch; запустите кодовую задачу заново')
        return task,project,root,patch,head,report

    def prepare(self, task_id):
        task,project,root,patch,head,report=self._source(task_id)
        ident=str(uuid4());branch=f'agent/task-{task.id[:12]}-{uuid4().hex[:8]}'
        expires=(datetime.now(timezone.utc)+timedelta(minutes=30)).isoformat()
        digest=hashlib.sha256(patch.read_bytes()).hexdigest()
        self.service.repo.execute('INSERT INTO github_push_requests VALUES(?,?,?,?,?,?,?,?,?,NULL)',
                                  (ident,task.id,project.id,head,digest,branch,'pending',now(),expires))
        self.service.repo.event('github_push_prepared',task.id,project=project.id,branch=branch)
        return {'request_id':ident,'project':project.name or project.id,'github_repo':project.git_repo,
                'branch':branch,'files':report['changed_files'],'source_head':head,'expires_at':expires}

    def confirm(self, request_id):
        repo=self.service.repo
        with repo.transaction() as db:
            row=db.execute('SELECT * FROM github_push_requests WHERE id=?',(request_id,)).fetchone()
            if not row or row['status']!='pending' or row['expires_at']<=now():
                raise ValueError('Подтверждение истекло или уже использовано. Откройте новый запрос.')
            changed=db.execute("UPDATE github_push_requests SET status='used' WHERE id=? AND status='pending'",(request_id,)).rowcount
            if changed!=1:raise ValueError('Подтверждение уже использовано')
        try:
            task,project,root,patch,head,report=self._source(row['task_id'])
            if project.id!=row['project_id'] or head!=row['source_head'] or hashlib.sha256(patch.read_bytes()).hexdigest()!=row['patch_hash']:
                raise ValueError('Изменение или проект поменялись. Подготовьте отправку заново.')
            commit=self._push(root,patch,head,project.git_repo,row['branch'],task.id)
        except Exception:
            repo.execute("UPDATE github_push_requests SET status='failed' WHERE id=?",(request_id,))
            repo.event('github_push_failed',row['task_id'],branch=row['branch'])
            raise
        repo.execute("UPDATE github_push_requests SET status='done',pushed_commit=? WHERE id=?",(commit,request_id))
        repo.event('github_push_done',row['task_id'],branch=row['branch'],commit=commit)
        return {'github_repo':project.git_repo,'branch':row['branch'],'commit':commit,
                'url':project.git_repo+'/tree/'+row['branch']}

    def _push(self, root, patch, head, remote, branch, task_id):
        token=self.service.integrations.secrets.get('github')['token']
        with tempfile.TemporaryDirectory(prefix='cumulative-github-') as directory:
            temp=Path(directory);checkout=temp/'checkout'
            env={**os.environ,'GIT_TERMINAL_PROMPT':'0','GIT_CONFIG_NOSYSTEM':'1'}
            def git(*args,timeout=90,extra_env=None):
                result=subprocess.run(['git','-c','core.hooksPath=/dev/null','-c','credential.helper=','-c','http.followRedirects=false',*args],
                                      cwd=checkout if checkout.exists() else temp,env={**env,**(extra_env or {})},
                                      capture_output=True,text=True,timeout=timeout,check=False)
                if result.returncode:
                    raise ValueError(('Git: '+result.stderr.strip())[:500].replace(token,'[redacted]'))
                return result.stdout.strip()
            git('clone','--no-hardlinks','--no-checkout','--quiet','--',str(root),str(checkout))
            git('checkout','--quiet','--detach',head)
            git('switch','--quiet','-c',branch)
            git('apply','--check','--',str(patch))
            git('apply','--',str(patch))
            git('add','--all')
            git('-c','user.name=Cumulative Agent','-c','user.email=agent@localhost','commit','--quiet','-m','Agent patch for task '+task_id)
            commit=git('rev-parse','HEAD')
            askpass=temp/'askpass.sh'
            askpass.write_text('#!/bin/sh\ncase "$1" in *Username*) printf x-access-token;; *) printf %s "$CUMULATIVE_GITHUB_TOKEN";; esac\n')
            askpass.chmod(0o700)
            git('push','--quiet',remote,'HEAD:refs/heads/'+branch,timeout=120,
                extra_env={'GIT_ASKPASS':str(askpass),'CUMULATIVE_GITHUB_TOKEN':token})
            return commit
