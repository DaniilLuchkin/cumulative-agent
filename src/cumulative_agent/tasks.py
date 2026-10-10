import json
import re
from pathlib import Path
from uuid import uuid4

from .config import Settings
from .domain import Conflict, Project, Task, TaskCreate, TaskPatch, now
from .repository import Repository
from .project_catalog import git_meta, github_url, local_repositories

WORKFLOW_INPUT_FIELDS = ('title', 'description', 'project', 'complexity', 'preferred_model', 'execution_mode', 'handler')


class TaskManager:
    def __init__(self, repo: Repository, wake=lambda: None):
        self.repo, self.wake = repo, wake
        self.cancel_running = lambda task_id: None
        self.project_permissions = None

    def create(self, spec: TaskCreate) -> Task:
        if spec.project is None:
            project='resource_search' if spec.handler=='resource_sync' or spec.type=='resource' else self.infer_project(spec)
            spec = spec.model_copy(update={"project": project})
        with self.repo.transaction() as db:
            if spec.idempotency_key:
                existing = db.execute("SELECT * FROM tasks WHERE idempotency_key=?", (spec.idempotency_key,)).fetchone()
                if existing:
                    return self.repo.decode_task(dict(existing))
            ids = list(spec.dependencies) + ([spec.parent_task] if spec.parent_task else [])
            for task_id in ids:
                if not db.execute("SELECT id FROM tasks WHERE id=?", (task_id,)).fetchone():
                    raise ValueError("Unknown dependency or parent task")
            if spec.project and not db.execute("SELECT id FROM projects WHERE id=?", (spec.project,)).fetchone():
                raise ValueError("Unknown project")
            task = Task(**spec.model_dump())
            if task.execution_mode=='human':task.status='inbox'
            if task.recurrence in ('daily','weekly','monthly') and task.start_after is None:
                task.start_after=task.deadline
            if task.recurrence == "project_changes":
                project_row = db.execute("SELECT payload FROM projects WHERE id=?", (task.project,)).fetchone()
                project = Project.model_validate_json(project_row["payload"]) if project_row else None
                if not project:raise ValueError('Неизвестный проект')
                if not project.path and not project.git_repo:
                    raise ValueError('Для повторения по коммитам подключите репозиторий проекта.')
                head = git_meta(project.path, "rev-parse", "HEAD") if project.path else self.repo.get_setting('github_head:'+project.id) or spec.recurrence_anchor_sha
                if not head or len(head) != 40:
                    raise ValueError("Не удалось определить текущий коммит проекта; подключите GitHub")
                task.recurrence_anchor_sha = head
            if task.proposal_action:
                task.status, task.blocked_reason = "blocked", "approval_required"
            db.execute("INSERT INTO tasks(id,payload,status,type,priority,created_at,updated_at,idempotency_key,blocked_reason) VALUES(?,?,?,?,?,?,?,?,?)",
                       (task.id, task.model_dump_json(), task.status, task.type, task.priority, task.created_at, task.updated_at, task.idempotency_key, task.blocked_reason))
            for dep in set(task.dependencies):
                db.execute("INSERT INTO dependencies VALUES(?,?)", (task.id, dep))
            if task.proposal_action:
                db.execute("INSERT INTO approvals VALUES(?,?,?,?,?,NULL)", (str(uuid4()), task.id, task.proposal_action, "pending", now()))
            self.repo.event("task_created", task.id, type=task.type, handler=task.handler)
            if task.recurrence=='project_changes':
                self.repo.set_setting('github_change_checked:'+task.project,0)
        self.wake()
        return task

    def infer_project(self,spec:TaskCreate)->str:
        text=(spec.title+' '+spec.description[:2000]).lower()
        matches=set()
        for row in self.repo.all('SELECT payload FROM projects'):
            project=Project.model_validate_json(row['payload'])
            if project.id in ('other','resource_search'):continue
            names={project.id.lower(),(project.name or '').lower()}
            if project.git_repo:names.add(project.git_repo.rsplit('/',1)[-1].lower())
            if any(len(name)>=5 and re.search(r'(?<![\w-])'+re.escape(name)+r'(?![\w-])',text) for name in names if name):
                matches.add(project.id)
        if len(matches)==1:return next(iter(matches))
        if not matches and any(word in text for word in ('ресурс','resource','openrouter','бесплатн','модел')):
            return 'resource_search'
        return 'other'

    def control(self, task_id: str, action: str, reason: str = "operator") -> Task:
        if action == "run_next":
            with self.repo.transaction() as db:
                task = self.repo.task(task_id)
                if not task:
                    raise KeyError(task_id)
                if task.type != "user" or task.proposal_action:
                    raise ValueError("Only safe user tasks can be started manually")
                if task.status in ("running", "done", "cancelled"):
                    raise ValueError("Only waiting or failed tasks can be started manually")
                # A finished attempt gets a new task with fresh attempt limits and
                # fresh one-use project permission requirements.
                if task.status == "failed" and task.attempts >= task.max_attempts:
                    task = self.control(task_id, "retry")
                elif task.attempts >= task.max_attempts:
                    raise ValueError("Attempt limit reached; create a new explicit retry")
                task.status = "ready"
                task.execution_mode = "ai"
                task.start_after = None
                task.blocked_reason = None
                task.next_run_at = None
                task.run_next_requested_at = now()
                task.updated_at = now()
                db.execute("UPDATE tasks SET payload=?,status='ready',blocked_reason=NULL,next_run_at=NULL,updated_at=? WHERE id=?",
                           (task.model_dump_json(), task.updated_at, task.id))
                self.repo.event("task_control", task.id, action="run_next", original_task=task_id)
            self.wake()
            return self.repo.task(task.id)
        if action == "retry":
            previous = self.repo.task(task_id)
            if not previous:
                raise KeyError(task_id)
            if previous.status not in ("failed", "cancelled", "done") or previous.proposal_action:
                raise ValueError("Retry requires a finished safe task")
            values = {key: getattr(previous, key) for key in TaskCreate.model_fields}
            values.update(status="ready", parent_task=task_id, parent_relation='retry', recurring_origin=None, recurrence=None,
                          idempotency_key=f"explicit-retry:{task_id}:{previous.updated_at}")
            result = self.create(TaskCreate(**values))
            checkpoint=self.repo.one('SELECT payload FROM workflow_checkpoints WHERE task_id=?',(task_id,))
            if previous.status in ('failed','cancelled') and checkpoint and json.loads(checkpoint['payload']).get('delivery_pending'):
                self.repo.execute('INSERT OR IGNORE INTO workflow_checkpoints VALUES(?,?,?)',(result.id,checkpoint['payload'],now()))
            self.repo.event("task_retried", task_id, new_task=result.id)
            return result
        if action == "cancel":
            with self.repo.transaction() as db:
                task = self.repo.task(task_id)
                if not task:
                    raise KeyError(task_id)
                if task.status in ("done", "cancelled"):
                    raise ValueError("Task is already finished")
                if task.status == "running":
                    self.repo.set_setting("cancel_requested:" + task_id, True)
                else:
                    task.run_next_requested_at = None
                    db.execute("UPDATE tasks SET payload=?,status='cancelled',updated_at=?,next_run_at=NULL WHERE id=?", (task.model_dump_json(), now(), task_id))
                self.repo.event("task_cancel_requested", task_id)
            if task.status == "running":
                self.cancel_running(task_id)
            self.wake()
            return self.repo.task(task_id)
        with self.repo.transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise KeyError(task_id)
            task = self.repo.decode_task(dict(row))
            if task.status == "cancelled":
                raise ValueError("Cancelled tasks require an explicit new retry")
            if action == "complete" and task.status == "done":
                return task
            if task.status == "running":
                raise ValueError("Running or completed task cannot be changed")
            if action in ("complete", "reopen"):
                if task.proposal_action:
                    raise ValueError("Dangerous proposals cannot be completed or reopened through the task list")
                if action == "reopen" and (task.status != "done" or not task.completed_manually):
                    raise ValueError("Only manually completed tasks can be reopened")
                if action == "complete":
                    task.manual_previous_status, task.manual_previous_reason = task.status, task.blocked_reason
                    status, blocked = "done", None
                else:
                    status, blocked = task.manual_previous_status or "inbox", task.manual_previous_reason
                    task.manual_previous_status, task.manual_previous_reason = None, None
                task.completed_manually = action == "complete"
            elif task.status == "done":
                raise ValueError("Running or completed task cannot be changed")
            elif action == "block":
                status, blocked = "blocked", "manual:" + reason[:500]
            elif action == "ready":
                if task.proposal_action:
                    raise ValueError("Dangerous proposals cannot execute in MVP; approval records review only")
                if task.attempts >= task.max_attempts:
                    raise ValueError("Attempt limit reached; create a new explicit task")
                status, blocked = "ready", None
                task.execution_mode = "ai"
            else:
                raise ValueError("Unknown action")
            task.run_next_requested_at = None
            db.execute("UPDATE tasks SET payload=?,status=?,blocked_reason=?,next_run_at=NULL,updated_at=? WHERE id=?", (task.model_dump_json(), status, blocked, now(), task_id))
            if action in ("ready", "reopen"):
                self.repo.set_setting("telegram_notified:" + task_id, False)
            self.repo.event("task_control", task_id, action=action)
        self.wake()
        return self.repo.task(task_id)

    def update(self, task_id: str, patch: TaskPatch) -> Task:
        changes = patch.model_dump(exclude_unset=True)
        expected = changes.pop("expected_updated_at", None)
        if 'project' in changes and changes['project'] is None:
            changes['project']='other'
        if not changes:
            raise ValueError("No changes supplied")
        with self.repo.transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise KeyError(task_id)
            task = self.repo.decode_task(dict(row))
            if expected is not None and task.updated_at != expected:
                raise Conflict("Задача изменилась. Откройте её заново перед сохранением.")
            if task.status in ("running", "done") and any(field in changes and changes[field] != getattr(task, field) for field in WORKFLOW_INPUT_FIELDS):
                raise Conflict("Содержимое выполняемой или завершённой задачи менять нельзя. Дедлайн и приоритет доступны.")
            if task.proposal_action and 'execution_mode' in changes and changes['execution_mode']!=task.execution_mode:
                raise Conflict('Предложение требует отдельного рассмотрения.')
            if changes.get("project") and not db.execute("SELECT id FROM projects WHERE id=?", (changes["project"],)).fetchone():
                raise ValueError("Unknown project")
            updated = Task.model_validate({**task.model_dump(), **changes, "updated_at": now()})
            if updated.execution_mode!=task.execution_mode:
                updated.status='inbox' if updated.execution_mode=='human' else 'ready'
                updated.blocked_reason=None;updated.next_run_at=None;updated.run_next_requested_at=None
                updated.attempts=0;updated.transient_retries=0
                self.repo.set_setting('cancel_requested:'+task_id,False)
                self.repo.set_setting('telegram_notified:'+task_id,False)
            if any(getattr(updated,field)!=getattr(task,field) for field in WORKFLOW_INPUT_FIELDS):
                db.execute('DELETE FROM workflow_checkpoints WHERE task_id=?',(task_id,))
            if updated.handler!=task.handler:
                updated.required_capabilities={'llm':['general'],'coding':['coding'],'project_tests':[]}[updated.handler]
                updated.max_steps=1 if updated.handler=='llm' else 8
                if updated.handler=='coding':updated.max_tokens=max(updated.max_tokens,8192)
            if updated.complexity=='complex':
                updated.timeout_seconds=max(updated.timeout_seconds,600);updated.max_tokens=max(updated.max_tokens,8192)
            if any(getattr(updated,field)!=getattr(task,field) for field in ('deadline','recurrence')):
                if updated.recurrence in ('daily','weekly','monthly'):
                    updated.start_after=updated.deadline
                elif task.recurrence in ('daily','weekly','monthly') and task.start_after==task.deadline:
                    updated.start_after=None
            if any(getattr(updated, field) != getattr(task, field) for field in ('deadline','recurrence','task_timezone')):
                from zoneinfo import ZoneInfo
                updated.recurrence_anchor_day = updated.deadline.astimezone(ZoneInfo(updated.task_timezone)).day if updated.recurrence == 'monthly' else None
            if updated.recurrence == 'project_changes' and any(getattr(updated,field)!=getattr(task,field) for field in ('project','recurrence','recurrence_every_changes')):
                project_row = db.execute("SELECT payload FROM projects WHERE id=?",(updated.project,)).fetchone()
                project = Project.model_validate_json(project_row['payload']) if project_row else None
                if not project:raise ValueError('Неизвестный проект')
                if not project.path and not project.git_repo:
                    raise ValueError('Для повторения по коммитам подключите репозиторий проекта.')
                updated.recurrence_anchor_sha = git_meta(project.path,'rev-parse','HEAD') if project.path else self.repo.get_setting('github_head:'+project.id)
                if not updated.recurrence_anchor_sha:raise ValueError('Не удалось определить текущий коммит проекта')
            db.execute("UPDATE tasks SET payload=?,priority=?,status=?,blocked_reason=?,next_run_at=?,updated_at=? WHERE id=?", (updated.model_dump_json(), updated.priority, updated.status, updated.blocked_reason, updated.next_run_at, updated.updated_at, task_id))
            before = task.model_dump(mode="json"); after = updated.model_dump(mode="json")
            self.repo.event("task_updated", task_id, fields=sorted(changes), changes={k:{"before":before[k], "after":after[k]} for k in changes if k != "description"})
            if updated.recurrence=='project_changes' and updated.recurrence_anchor_sha!=task.recurrence_anchor_sha:
                self.repo.set_setting('github_change_count:'+task_id,None)
                self.repo.set_setting('github_change_checked:'+updated.project,0)
        self.wake()
        return updated

    def add_attachment(self, task_id: str, name: str, uri: str):
        if not self.repo.task(task_id):
            raise KeyError(task_id)
        self.repo.execute("INSERT INTO attachments VALUES(?,?,?,?,?)", (str(uuid4()), task_id, name, uri, now()))

    def decide_approval(self, approval_id: str, approved: bool):
        record=self.repo.one('SELECT action FROM approvals WHERE id=?',(approval_id,))
        if record and record['action']=='project_use':
            if not self.project_permissions:raise ValueError('Project confirmation is not configured')
            self.project_permissions.decide(approval_id,approved)
            self.wake()
            return
        with self.repo.transaction() as db:
            row = db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
            if not row:
                raise KeyError(approval_id)
            if row["status"] != "pending":
                raise ValueError("Approval already decided")
            db.execute("UPDATE approvals SET status=?,decided_at=? WHERE id=?", ("approved" if approved else "rejected", now(), approval_id))
            self.repo.event("approval_reviewed", row["task_id"], approved=approved, execution="not_supported")


class ProjectRegistry:
    def __init__(self, repo: Repository, settings: Settings):
        self.repo, self.settings = repo, settings
        self.ensure_defaults()

    def ensure_defaults(self):
        for project in (Project(id='other',name='Другие'), Project(id='resource_search',name='Поиск ресурсов')):
            self.repo.execute('INSERT OR IGNORE INTO projects(id,payload) VALUES(?,?)',(project.id,project.model_dump_json()))
        if not self.repo.get_setting('project_assignment_migrated',False):
            for row in self.repo.all("SELECT * FROM tasks WHERE json_extract(payload,'$.project') IS NULL"):
                task=self.repo.decode_task(row)
                text=task.title.lower()
                task.project='resource_search' if task.type=='resource' or task.handler=='resource_sync' or any(word in text for word in ('ресурс','resource','openrouter','бесплатн','модел')) else 'other'
                self.repo.execute('UPDATE tasks SET payload=? WHERE id=?',(task.model_dump_json(),task.id))
            self.repo.set_setting('project_assignment_migrated',True)

    def discover(self):
        roots=['/home/ubuntu','/opt','/srv']
        roots += [root for root in self.settings.project_roots if root != '/']
        added=[]
        for path in local_repositories(roots):
            if not any(path == Path(root).resolve() or Path(root).resolve() in path.parents for root in self.settings.project_roots):
                continue
            path_text=str(path)
            if self.repo.one("SELECT id FROM projects WHERE json_extract(payload,'$.path')=?",(path_text,)):
                continue
            remote=github_url(git_meta(path_text,'config','--get','remote.origin.url'))
            display=remote.rsplit('/',1)[-1] if remote and path.name.lower() in ('app','repo','source') else path.name
            base=''.join(char if char.isalnum() or char in '_-' else '-' for char in display).strip('-')[:70] or 'project'
            ident=base;counter=2
            while self.get(ident):ident=f'{base}-{counter}';counter+=1
            project=Project(id=ident,name=display,path=path_text,git_repo=remote,
                            last_activity=git_meta(path_text,'log','-1','--format=%cI'))
            self.register(project);added.append(project)
        return added

    def import_github(self, repositories):
        added=[]
        existing=self.list()
        for item in repositories:
            url=github_url(item.get('url'))
            if not url:continue
            match=next((p for p in existing if p.git_repo and p.git_repo.lower()==url.lower()),None)
            if match:
                if item.get('default_branch') and match.git_default_branch!=item['default_branch']:
                    match.git_default_branch=item['default_branch'];self.register(match)
                if item.get('pushed_at') and (not match.last_activity or item['pushed_at']>match.last_activity):
                    match.last_activity=item['pushed_at'];self.register(match)
                continue
            owner,name=item['full_name'].split('/',1)
            base=''.join(ch if ch.isalnum() or ch in '_-' else '-' for ch in name).strip('-')[:65] or 'github'
            ident=base;counter=2
            while self.get(ident):ident=f'{base}-{counter}';counter+=1
            project=Project(id=ident,name=name,git_repo=url,description=item.get('description') or '',
                            git_default_branch=item.get('default_branch'),last_activity=item.get('pushed_at'))
            self.register(project);existing.append(project);added.append(project)
        return added

    def register(self, project: Project) -> Project:
        if project.id in ('other','resource_search'):
            if project.path or project.git_repo or project.allowed_actions or project.deploy_commands:raise ValueError('Builtin project cannot access a repository')
        elif project.path:
            path = Path(project.path).resolve(strict=True)
            roots = [Path(r).resolve(strict=True) for r in self.settings.project_roots]
            if not path.is_dir() or not any(path == root or root in path.parents for root in roots):
                raise ValueError("Project path must be inside a configured project_roots directory")
            project.path = str(path)
        elif not project.git_repo and (project.allowed_actions or project.share_code_with_llm
                                       or project.test_commands or project.test_runtime
                                       or project.deploy_commands or project.local_deploy_target):
            raise ValueError('Для работы с кодом подключите репозиторий проекта.')
        if project.git_repo:
            project.git_repo=github_url(project.git_repo)
            if not project.git_repo:raise ValueError('Поддерживаются только ссылки на репозитории github.com')
        if project.test_runtime:
            runtime=Path(project.test_runtime).resolve(strict=True)
            runtime_roots=[Path(p).resolve(strict=True) for p in self.settings.test_runtime_roots]
            if not runtime.is_dir() or not any(runtime==p or p in runtime.parents for p in runtime_roots):
                raise ValueError('Test runtime must be inside explicit test_runtime_roots')
            project.test_runtime=str(runtime)
        self.repo.execute("INSERT INTO projects VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload", (project.id, project.model_dump_json()))
        self.repo.event("project_registered", project_id=project.id)
        return project

    def get(self, project_id: str) -> Project | None:
        row = self.repo.one("SELECT payload FROM projects WHERE id=?", (project_id,))
        return Project.model_validate_json(row["payload"]) if row else None

    def list(self) -> list[Project]:
        return [Project.model_validate_json(r["payload"]) for r in self.repo.all("SELECT payload FROM projects")]


class Memory:
    def __init__(self, repo: Repository):
        self.repo = repo

    def add(self, scope: str, scope_id: str | None, content: str, tags: list[str], share: bool = False) -> str:
        if scope not in ("global", "project", "task"):
            raise ValueError("Invalid memory scope")
        if scope != "global" and not scope_id:
            raise ValueError("Scope id is required")
        mid = str(uuid4())
        self.repo.execute("INSERT INTO memory VALUES(?,?,?,?,?,?,?)", (mid, scope, scope_id, content, json.dumps(tags), int(share), now()))
        return mid

    def retrieve(self, task: Task, max_bytes: int = 3000) -> list[str]:
        rows = self.repo.all("SELECT content,tags FROM memory WHERE share_with_llm=1 AND (scope='global' OR (scope='task' AND scope_id=?) OR (scope='project' AND scope_id=?)) ORDER BY created_at DESC LIMIT 100", (task.id, task.project))
        words = set((task.title + " " + task.description).lower().split())
        rows.sort(key=lambda r: len(words & set((r["content"] + " " + r["tags"]).lower().split())), reverse=True)
        results, used = [], 0
        for r in rows:
            content = r["content"]
            if used + len(content.encode()) <= max_bytes:
                results.append(content)
                used += len(content.encode())
            if len(results) >= 5:
                break
        return results
