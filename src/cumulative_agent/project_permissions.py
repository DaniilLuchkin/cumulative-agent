"""Task-scoped project access grants, consumed atomically for one execution."""
import hashlib
from contextlib import nullcontext
import json
import os
import time
from uuid import uuid4

from .domain import Blocked, now


class ProjectPermissions:
    def __init__(self, repo, settings, projects):
        self.repo, self.settings, self.projects = repo, settings, projects

    def required(self, task):
        if not self.settings.project_confirmation_required or not task.project:
            return False
        project = self.projects.get(task.project)
        # Metadata only; do not open a project's files to determine access.
        if project and project.id in ('other','resource_search'):
            return False
        return not project or not project.path or os.path.abspath(project.path) not in [os.path.abspath(p) for p in self.settings.owned_project_paths]

    def fingerprint(self, task):
        project=self.projects.get(task.project)
        fields=('title','description','project','handler','code_paths','complexity','required_capabilities',
                'preferred_model','max_steps','max_tokens','timeout_seconds','max_cost')
        value={'task':{k:getattr(task,k) for k in fields},'project':project.model_dump(mode='json') if project else None}
        return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

    def latest(self, task):
        return self.repo.one('SELECT a.*,p.fingerprint,p.expires_at,p.run_id FROM approvals a JOIN project_permissions p ON p.approval_id=a.id WHERE a.task_id=? AND p.fingerprint=? ORDER BY a.rowid DESC LIMIT 1',
                             (task.id,self.fingerprint(task)))

    def request(self, task):
        if not self.required(task):return None
        with self.repo.lock, (nullcontext(self.repo.conn) if self.repo.conn.in_transaction else self.repo.transaction()) as db:
            record=self.latest(task)
            if record and record['status']=='approved' and record['expires_at']<=time.time():
                db.execute("UPDATE approvals SET status='expired' WHERE id=?",(record['id'],));record['status']='expired'
            if record and record['status'] in ('pending','approved','rejected'):return record
            ident=str(uuid4())
            db.execute('INSERT INTO approvals VALUES(?,?,?,?,?,NULL)',(ident,task.id,'project_use','pending',now()))
            db.execute('INSERT INTO project_permissions VALUES(?,?,NULL,NULL)',(ident,self.fingerprint(task)))
            self.repo.event('project_confirmation_requested',task.id,approval_id=ident,project=task.project,handler=task.handler)
        return self.latest(task)

    def check(self, task):
        if not self.required(task):return
        record=self.request(task)
        if record['status']!='approved':
            raise Blocked('project_confirmation_rejected' if record['status']=='rejected' else 'project_confirmation_required')

    def consume(self, task, run_id, db):
        if not self.required(task):return
        record=self.latest(task)
        if not record or record['status']!='approved' or record['expires_at']<=time.time():
            raise Blocked('project_confirmation_required')
        changed=db.execute("UPDATE approvals SET status='consumed',decided_at=? WHERE id=? AND status='approved'",(now(),record['id'])).rowcount
        if changed!=1:raise Blocked('project_confirmation_required')
        db.execute('UPDATE project_permissions SET run_id=? WHERE approval_id=?',(run_id,record['id']))
        self.repo.event('project_permission_consumed',task.id,approval_id=record['id'],run_id=run_id)

    def decide(self, approval_id, approved):
        with self.repo.transaction() as db:
            row=self.repo.one('SELECT a.*,p.fingerprint FROM approvals a JOIN project_permissions p ON p.approval_id=a.id WHERE a.id=?',(approval_id,))
            if not row:raise KeyError(approval_id)
            if row['status']!='pending':raise ValueError('Это разрешение уже использовано или рассмотрено')
            task=self.repo.task(row['task_id'])
            if not task or task.status in ('running','done','cancelled') or self.fingerprint(task)!=row['fingerprint']:
                raise ValueError('Задача или настройки проекта изменились. Откройте новый запрос разрешения.')
            db.execute('UPDATE approvals SET status=?,decided_at=? WHERE id=?',('approved' if approved else 'rejected',now(),approval_id))
            db.execute('UPDATE project_permissions SET expires_at=? WHERE approval_id=?',(time.time()+1800,approval_id))
            self.repo.event('project_permission_decided',task.id,approved=approved,approval_id=approval_id)
