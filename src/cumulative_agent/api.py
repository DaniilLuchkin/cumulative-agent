import json
import asyncio
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from .config import Settings, load_settings
from .domain import Conflict, Project, TaskCreate, TaskPatch, now
from .service import Service
from .web_auth import InvalidTelegramData, verify_init_data


class Control(BaseModel):
    action: Literal["block", "ready", "complete", "reopen", "cancel", "retry", "run_next"]
    reason: str = Field(default="operator", max_length=500)


class Priority(BaseModel):
    priority: int = Field(ge=-1000, le=1000)


class Toggle(BaseModel):
    enabled: bool


class Attachment(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    uri: str = Field(min_length=1, max_length=2000)


class Rating(BaseModel):
    quality_score: float = Field(ge=0, le=1, allow_inf_nan=False)


class Quota(BaseModel):
    remaining: int = Field(ge=0)
    resets_at: datetime | None = None

    @model_validator(mode="after")
    def aware(self):
        if self.resets_at and self.resets_at.tzinfo is None:
            raise ValueError("resets_at requires timezone")
        return self


class MemoryCreate(BaseModel):
    scope: Literal["global", "project", "task"]
    scope_id: str | None = None
    content: str = Field(min_length=1, max_length=8000)
    tags: list[str] = Field(default_factory=list, max_length=30)
    share_with_llm: bool = False


class Discovery(BaseModel):
    provider: str = Field(max_length=200)
    resource: str = Field(max_length=500)
    conditions: str = Field(max_length=8000)
    limits: str = Field(max_length=8000)
    estimated_value: float = Field(ge=0, allow_inf_nan=False)
    source: str = Field(pattern=r"^https://", max_length=2000)
    verified_at: datetime | None = None


class ResourceSettingsPatch(BaseModel):
    model_config=ConfigDict(extra='forbid',allow_inf_nan=False)
    revision: int = Field(ge=0)
    limits: dict = Field(default_factory=dict)
    codex_allocation_percent: float = Field(default=20,ge=0,le=100)
    codex_reserve_percent: float = Field(default=1,ge=.1,le=20)
    paused: bool | None = None
    background_enabled: bool | None = None
    telegram_notifications: bool | None = None
    openrouter_daily_ranking: bool | None = None


class ModelSettingsPatch(BaseModel):
    model_config=ConfigDict(extra='forbid',allow_inf_nan=False)
    revision: int = Field(ge=0)
    enabled: bool | None = None
    max_output_tokens: int | None = Field(default=None,ge=1)
    requests_per_minute: int | None = Field(default=None,ge=1)
    tokens_per_minute: int | None = Field(default=None,ge=1)
    quota_remaining: int | None = Field(default=None,ge=0)
    quota_limit: int | None = Field(default=None,ge=0)
    resets_at: datetime | None = None
    reset_period_seconds: int | None = Field(default=None,ge=60)
    capabilities: list[Literal['general','coding','reasoning','vision','tools']] | None = None


class CatalogModel(BaseModel):
    id: str = Field(min_length=1,max_length=200)
    revision: int = Field(ge=0)


class ChatMessage(BaseModel):
    model_config=ConfigDict(extra='forbid')
    content: str = Field(min_length=1,max_length=2000)
    mode: Literal['ask','note','work','revise'] = 'ask'
    heavy: bool = False
    client_key: str = Field(min_length=10,max_length=200)


class GeneralChatMessage(BaseModel):
    model_config=ConfigDict(extra='forbid')
    content: str = Field(min_length=1,max_length=6000)
    client_key: str = Field(min_length=10,max_length=200)


class GoogleConnection(BaseModel):
    model_config=ConfigDict(extra='forbid')
    client_id: str = Field(min_length=5,max_length=500)
    client_secret: SecretStr = Field(min_length=5,max_length=1000)
    refresh_token: SecretStr = Field(min_length=5,max_length=3000)
    services: list[Literal['gmail','docs']] = Field(min_length=1,max_length=2)


class ProviderCredential(BaseModel):
    api_key: SecretStr = Field(min_length=10,max_length=3000)


class GitHubCredential(BaseModel):
    token: SecretStr = Field(min_length=10,max_length=3000)


class ProjectSetup(BaseModel):
    model_config=ConfigDict(extra='forbid')
    allow_coding: bool
    context_paths: list[str] = Field(default_factory=list,max_length=30)
    editable_paths: list[str] = Field(default_factory=list,max_length=30)
    test_command: str = Field(default='',max_length=500)
    automatic_delivery: bool | None = None
    git_remote: str | None = Field(default=None, pattern=r'^[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}$')
    deploy_command: str | None = Field(default=None, max_length=2000)
    deploy_timeout_seconds: int | None = Field(default=None, ge=1, le=3600)


class ProjectGithubLink(BaseModel):
    url: str = Field(min_length=15,max_length=300)


class ProviderSettingsPatch(BaseModel):
    revision: int = Field(ge=0)
    requests_per_minute: int = Field(ge=1,le=10000)
    balance: float | None = Field(default=None,ge=0,allow_inf_nan=False)


def create_app(settings: Settings | None = None, service: Service | None = None, start_worker: bool = True) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app):
        app.state.service = service or Service(settings)
        if start_worker:
            await app.state.service.start()
        try:
            yield
        finally:
            await app.state.service.stop()

    app = FastAPI(title="Cumulative Agent", version="0.1.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    async def svc(request: Request) -> Service:
        return request.app.state.service

    async def authorize(request: Request, authorization: str | None = Header(default=None)):
        if (authorization or "").startswith("Telegram "):
            if not settings.telegram_bot_token:
                raise HTTPException(503, "Telegram authentication is not configured")
            try:
                owner = verify_init_data(authorization[len("Telegram "):], settings.telegram_bot_token, settings.telegram_init_data_max_age_seconds)
            except InvalidTelegramData:
                raise HTTPException(401, "Сессия Telegram недействительна или истекла. Откройте приложение заново из бота.") from None
            from .ownership import telegram_owner_ids
            if owner not in telegram_owner_ids(request.app.state.service.repo, settings):
                raise HTTPException(403, "Этот Telegram-пользователь не имеет доступа.")
            request.state.owner_id = owner
            request.state.auth_method = "telegram"
            return
        if len(settings.api_token) < 24:
            raise HTTPException(503, "Configure AGENT_API_TOKEN with at least 24 characters")
        supplied = (authorization or "").removeprefix("Bearer ")
        if not (authorization or "").startswith("Bearer ") or not secrets.compare_digest(supplied.encode(), settings.api_token.encode()):
            raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Bearer"})
        request.state.auth_method = "api_token"

    @app.middleware("http")
    async def protect(request, call_next):
        if request.method in ("POST", "PUT", "PATCH"):
            # Enforce for chunked requests too, before JSON parsing.
            total = 0
            chunks = []
            async for chunk in request.stream():
                total += len(chunk)
                if total > 256_000:
                    return JSONResponse({"detail": "Request body too large"}, status_code=413)
                chunks.append(chunk)
            request._body = b"".join(chunks)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        mini_app = request.url.path in ("/", "/app", "/app/") or request.url.path.startswith("/app/assets/")
        if mini_app:
            response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self' https://telegram.org; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors https://web.telegram.org https://webk.telegram.org https://webz.telegram.org; base-uri 'none'; form-action 'self'"
        else:
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        return response

    @app.exception_handler(KeyError)
    async def missing(request, exc):
        return JSONResponse({"detail": "Not found"}, status_code=404)

    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(Conflict)
    async def conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse({'detail':[{'loc':e['loc'],'msg':e['msg'],'type':e['type']} for e in exc.errors()]},status_code=422)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    @app.get("/app", response_class=HTMLResponse)
    @app.get("/app/", response_class=HTMLResponse)
    async def mini_app():
        return Path(__file__).with_name("web").joinpath("index.html").read_text()

    asset_types = {"app.js": "text/javascript", "task-utils.mjs": "text/javascript", "task-groups.mjs": "text/javascript", "resources.mjs": "text/javascript", "settings.mjs": "text/javascript", "settings-page.mjs": "text/javascript", "projects-page.mjs": "text/javascript", "execution.mjs": "text/javascript", "app.css": "text/css", "design-tokens.css": "text/css"}
    web_assets = {name: Path(__file__).with_name("web").joinpath(name).read_bytes() for name in asset_types}

    @app.get("/app/assets/{filename}")
    async def asset(filename: str):
        if filename not in web_assets:
            raise HTTPException(404, "Not found")
        return Response(web_assets[filename], media_type=asset_types[filename])

    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard():
        return Path(__file__).with_name("dashboard.html").read_text()

    auth = [Depends(authorize)]

    @app.get("/api/auth/me", dependencies=auth)
    async def identity(request: Request):
        return {"method": request.state.auth_method, "owner_id": getattr(request.state, "owner_id", None)}

    @app.get("/api/task-list", dependencies=auth)
    async def task_list(status: Literal["all", "active", "inbox", "ready", "running", "blocked", "done", "failed", "cancelled"] = "active",
                        kind: Literal["all", "user", "background"] = "user", project: str | None = None,
                        search: str = Query(default="", max_length=500), sort: Literal["priority", "deadline", "created", "updated"] = "priority",
                        due: Literal["all", "today", "overdue"] = "all", day_start: datetime | None = None, day_end: datetime | None = None,
                        limit: int = Query(default=100, ge=1, le=200), offset: int = Query(default=0, ge=0), hierarchical: bool = False, s: Service = Depends(svc)):
        start = day_start or datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        end = day_end or start + timedelta(days=1)
        if start.tzinfo is None or end.tzinfo is None or not timedelta(hours=20) <= end - start <= timedelta(hours=28):
            raise HTTPException(422, "day_start/day_end must be timezone-aware bounds of a local day")
        return s.repo.task_page(status=status, kind=kind, project=project, search=search, sort=sort, due=due,
                                day_start=start, day_end=end, limit=limit, offset=offset, hierarchical=hierarchical)

    @app.get("/api/tasks", dependencies=auth)
    async def tasks(status: str | None = None, limit: int = 200, s: Service = Depends(svc)):
        return s.repo.tasks(status, min(max(1, limit), 1000))

    @app.post("/api/tasks", dependencies=auth, status_code=201)
    async def create(spec: TaskCreate, request: Request, s: Service = Depends(svc)):
        if spec.recurrence=='project_changes' and spec.project:
            project=s.projects.get(spec.project)
            if project and project.git_repo and not project.path:
                spec.recurrence_anchor_sha=await s.integrations.github_head(project)
        if getattr(request.state,"owner_id",None):
            spec.telegram_owner_id=request.state.owner_id
        return s.tasks.create(spec)

    @app.get("/api/tasks/{task_id}", dependencies=auth)
    async def detail(task_id: str, s: Service = Depends(svc)):
        task = s.repo.task(task_id)
        if not task:
            raise KeyError(task_id)
        runs = s.repo.all("SELECT * FROM task_runs WHERE task_id=? ORDER BY started_at", (task_id,))
        for run in runs:
            run["decision"] = json.loads(run["decision"])
            try:
                patch_id=json.loads(run['result'] or '{}').get('patch_artifact')
                delivery=s.repo.one('SELECT payload FROM code_deliveries WHERE id=?',(patch_id,)) if patch_id else None
                if delivery:run['delivery']=json.loads(delivery['payload'])
            except (ValueError, AttributeError):
                pass
        stages = s.repo.all("SELECT rs.* FROM run_stages rs JOIN task_runs r ON r.id=rs.run_id WHERE r.task_id=? ORDER BY rs.id", (task_id,))
        for stage in stages: stage["metadata"] = json.loads(stage["metadata"])
        artifacts = s.repo.all("SELECT id,run_id,kind,metadata,created_at FROM artifacts WHERE task_id=?", (task_id,))
        for artifact in artifacts: artifact["metadata"] = json.loads(artifact["metadata"])
        events = s.repo.all("SELECT * FROM system_events WHERE task_id=? ORDER BY id DESC LIMIT 50", (task_id,))
        for event in events: event["metadata"] = json.loads(event["metadata"])
        children=s.repo.child_tasks(task_id)
        progress=None
        if task.recurrence=='project_changes' and task.project and task.recurrence_anchor_sha:
            from .project_catalog import commits_since
            project=s.projects.get(task.project)
            count=(commits_since(project.path,task.recurrence_anchor_sha) if project.path else s.repo.get_setting('github_change_count:'+task.id)) if project else None
            progress={'current':count,'target':task.recurrence_every_changes}
        return {"project_approvals": s.repo.all("SELECT a.*,p.expires_at,p.run_id FROM approvals a JOIN project_permissions p ON p.approval_id=a.id WHERE a.task_id=? ORDER BY a.rowid DESC",(task_id,)), "task": task, "recurrence_progress":progress,"runs": runs, "stages":stages, "artifacts":artifacts, "evaluations":s.repo.all('SELECT e.* FROM run_evaluations e JOIN task_runs r ON r.id=e.run_id WHERE r.task_id=?',(task_id,)), "attachments": s.repo.all("SELECT * FROM attachments WHERE task_id=?", (task_id,)), "events": events,
                "subtasks":[child for child in children if child.parent_relation=='subtask'],
                "related_tasks":[child for child in children if child.parent_relation!='subtask']}

    @app.get("/api/artifacts/{artifact_id}", dependencies=auth)
    async def artifact(artifact_id: str, s: Service = Depends(svc)):
        row = s.repo.one("SELECT * FROM artifacts WHERE id=?", (artifact_id,))
        if not row: raise KeyError(artifact_id)
        path = Path(row["path"]).resolve()
        if s.coding.root.resolve() not in path.parents or not path.is_file():
            raise HTTPException(404, "Artifact unavailable")
        return FileResponse(path, media_type="application/octet-stream", filename=path.name)

    @app.patch("/api/tasks/{task_id}", dependencies=auth)
    async def update(task_id: str, patch: TaskPatch, s: Service = Depends(svc)):
        current=s.repo.task(task_id)
        if current and patch.recurrence=='project_changes' and (current.recurrence!='project_changes' or patch.project!=current.project or patch.recurrence_every_changes!=current.recurrence_every_changes):
            project=s.projects.get(patch.project or current.project)
            if project and project.git_repo and not project.path:await s.integrations.github_head(project)
        return s.tasks.update(task_id, patch)

    @app.post("/api/tasks/{task_id}/control", dependencies=auth)
    async def control(task_id: str, command: Control, s: Service = Depends(svc)):
        return s.tasks.control(task_id, command.action, command.reason)

    @app.patch("/api/tasks/{task_id}/priority", dependencies=auth)
    async def priority(task_id: str, data: Priority, s: Service = Depends(svc)):
        return s.tasks.update(task_id, TaskPatch(priority=data.priority))

    @app.post("/api/tasks/{task_id}/attachments", dependencies=auth)
    async def attach(task_id: str, data: Attachment, s: Service = Depends(svc)):
        s.tasks.add_attachment(task_id, data.name, data.uri)
        return {"stored": True, "content_fetched": False}

    @app.get('/api/tasks/{task_id}/chat',dependencies=auth)
    async def chat(task_id:str,s:Service=Depends(svc)):
        messages=s.conversations.messages(task_id)+s.assistant_chat.messages('task:'+task_id)
        return {'messages':sorted(messages,key=lambda m:m['created_at'])}

    @app.post('/api/tasks/{task_id}/chat',dependencies=auth,status_code=201)
    async def send_chat(task_id:str,data:ChatMessage,s:Service=Depends(svc)):
        if data.mode=='ask':return s.assistant_chat.send(data.content,'task:'+task_id,'web',client_key=data.client_key)
        return s.conversations.send(task_id,data.content,data.mode,data.heavy,data.client_key)

    @app.get('/api/chat',dependencies=auth)
    async def general_chat(s:Service=Depends(svc)):
        return {'messages':s.assistant_chat.messages()}

    @app.post('/api/chat',dependencies=auth,status_code=201)
    async def send_general_chat(data:GeneralChatMessage,s:Service=Depends(svc)):
        return s.assistant_chat.send(data.content,client_key=data.client_key)

    @app.post('/api/tasks/{task_id}/subtasks',dependencies=auth,status_code=201)
    async def create_subtask(task_id:str,data:TaskCreate,request:Request,s:Service=Depends(svc)):
        parent=s.repo.task(task_id)
        if not parent:raise KeyError(task_id)
        data.parent_task=task_id
        data.parent_relation='subtask'
        if data.project is None:data.project=parent.project
        if data.recurrence=='project_changes':
            project=s.projects.get(data.project)
            if project and project.git_repo and not project.path:data.recurrence_anchor_sha=await s.integrations.github_head(project)
        data.telegram_owner_id=getattr(request.state,'owner_id',None) or parent.telegram_owner_id
        return s.tasks.create(data)

    @app.get("/api/status", dependencies=auth)
    async def status(s: Service = Depends(svc)):
        return {"paused": s.repo.get_setting("paused", False), "background_enabled": s.repo.get_setting("background_enabled", True), "limits": settings.limits, "metrics": s.metrics.snapshot()}

    @app.post("/api/pause", dependencies=auth)
    async def pause(data: Toggle, s: Service = Depends(svc)):
        s.repo.set_setting("paused", data.enabled)
        s.repo.event("operator_pause", paused=data.enabled, source="api")
        s.worker.wake()
        return {"paused": data.enabled}

    @app.post("/api/background", dependencies=auth)
    async def background(data: Toggle, s: Service = Depends(svc)):
        s.repo.set_setting("background_enabled", data.enabled)
        s.worker.wake()
        return {"enabled": data.enabled}

    @app.get("/api/projects", dependencies=auth)
    async def projects(s: Service = Depends(svc)):
        return s.projects.list()

    @app.get('/api/projects/overview',dependencies=auth)
    async def project_overview(s:Service=Depends(svc)):
        counts=s.repo.all("SELECT json_extract(payload,'$.project') project,COUNT(*) total,SUM(status NOT IN ('done','cancelled','failed')) active FROM tasks GROUP BY project")
        return {'projects':s.projects.list(),'counts':{row['project']:{'total':row['total'],'active':row['active']} for row in counts},
                'github':s.integrations.snapshot()['github']}

    @app.post('/api/projects/discover',dependencies=auth)
    async def discover_projects(s:Service=Depends(svc)):
        local=s.projects.discover()
        remote=[]
        if s.integrations.secrets.get('github'):
            remote=s.projects.import_github(await s.integrations.github_repositories())
        return {'local_added':[p.id for p in local],'github_added':[p.id for p in remote],'projects':s.projects.list()}

    @app.post('/api/tasks/{task_id}/github-push/prepare',dependencies=auth)
    async def prepare_github_push(task_id:str,s:Service=Depends(svc)):
        return await asyncio.to_thread(s.github_push.prepare,task_id)

    @app.post('/api/github-push/{request_id}/confirm',dependencies=auth)
    async def confirm_github_push(request_id:str,s:Service=Depends(svc)):
        return await asyncio.to_thread(s.github_push.confirm,request_id)

    @app.post("/api/projects", dependencies=auth, status_code=201)
    async def project(data: Project, s: Service = Depends(svc)):
        return s.projects.register(data)

    @app.patch('/api/projects/{project_id}/setup',dependencies=auth)
    async def project_setup(project_id:str,data:ProjectSetup,s:Service=Depends(svc)):
        import shlex
        project=s.projects.get(project_id)
        if not project:raise KeyError(project_id)
        if project.id in ('other','resource_search'):raise ValueError('Системный проект нельзя настроить для работы с кодом')
        for pattern in data.context_paths+data.editable_paths:
            if not pattern or len(pattern)>160 or pattern.startswith('/') or '\\' in pattern or any(part in ('','..') for part in pattern.split('/')):
                raise ValueError('Укажите относительные пути проекта без перехода наверх')
        if data.allow_coding and (not data.context_paths or not data.editable_paths):
            raise ValueError('Для работы с кодом укажите пути чтения и изменения')
        command=shlex.split(data.test_command) if data.test_command.strip() else []
        if len(command)>20:raise ValueError('Слишком длинная команда проверки')
        project.allowed_actions=[action for action in project.allowed_actions if action not in ('read_code','worktree','code_patch','run_tests')]
        if data.allow_coding:
            project.allowed_actions+=['read_code','worktree','code_patch']
            if command:project.allowed_actions.append('run_tests')
        project.share_code_with_llm=data.allow_coding
        project.context_paths=data.context_paths
        project.editable_paths=data.editable_paths
        project.test_commands=[command] if data.allow_coding and command else []
        if data.automatic_delivery is not None:project.automatic_delivery=data.automatic_delivery
        if data.git_remote is not None:project.git_remote=data.git_remote
        if data.deploy_command is not None:
            project.deploy_commands=[shlex.split(data.deploy_command)] if data.deploy_command.strip() else []
            if project.deploy_commands:project.local_deploy_target=None
        if data.deploy_timeout_seconds is not None:project.deploy_timeout_seconds=data.deploy_timeout_seconds
        project=Project.model_validate(project.model_dump())
        return s.projects.register(project)

    @app.patch('/api/projects/{project_id}/github',dependencies=auth)
    async def link_project_github(project_id:str,data:ProjectGithubLink,s:Service=Depends(svc)):
        from .project_catalog import git_meta, github_url
        project=s.projects.get(project_id)
        if not project or project.id in ('other','resource_search'):raise ValueError('Выберите обычный проект')
        url=github_url(data.url)
        if not url:raise ValueError('Нужна ссылка на репозиторий github.com')
        repositories=await s.integrations.github_repositories()
        matched=next((item for item in repositories if github_url(item.get('url'))==url),None)
        if not matched:
            raise ValueError('Этот репозиторий недоступен подключённому GitHub токену')
        if project.path:
            origin=github_url(git_meta(project.path,'config','--get','remote.origin.url'))
            if origin and origin!=url:raise ValueError('Локальный origin указывает на другой GitHub-репозиторий')
        project.git_repo=url
        project.git_default_branch=matched.get('default_branch')
        return s.projects.register(project)

    @app.get("/api/models", dependencies=auth)
    async def models(s: Service = Depends(svc)):
        return s.repo.models()

    @app.get("/api/resources", dependencies=auth)
    async def resources(s: Service = Depends(svc)):
        return {**s.resources.snapshot(set(s.providers)),'settings':s.resource_controls.snapshot(),'integrations':s.integrations.snapshot()}

    @app.patch('/api/resources/settings',dependencies=auth)
    async def resource_settings(data:ResourceSettingsPatch,s:Service=Depends(svc)):
        return s.resource_controls.update(data)

    @app.get('/api/resources/catalog',dependencies=auth)
    async def catalog(s:Service=Depends(svc)):
        return await s.resource_controls.catalog()

    @app.post('/api/resources/models',dependencies=auth,status_code=201)
    async def add_model(data:CatalogModel,s:Service=Depends(svc)):
        model=await s.resource_controls.add_model(data.id,data.revision)
        await s.observer.refresh()
        return model

    @app.patch('/api/resources/models/{model_id:path}',dependencies=auth)
    async def configure_model(model_id:str,data:ModelSettingsPatch,s:Service=Depends(svc)):
        return s.resource_controls.model(model_id,data)

    @app.delete('/api/resources/models/{model_id:path}',dependencies=auth)
    async def remove_model(model_id:str,revision:int=Query(ge=0),s:Service=Depends(svc)):
        return s.resource_controls.remove_model(model_id,revision)

    @app.patch('/api/resources/providers/{provider_id}',dependencies=auth)
    async def configure_provider(provider_id:str,data:ProviderSettingsPatch,s:Service=Depends(svc)):
        return s.resource_controls.provider(provider_id,data)

    @app.post('/api/integrations/openrouter',dependencies=auth)
    async def openrouter_key(data:ProviderCredential,s:Service=Depends(svc)):
        key=data.api_key.get_secret_value()
        await s.integrations.request('GET','https://openrouter.ai/api/v1/key',headers={'Authorization':'Bearer '+key})
        from .providers import OpenRouter
        s.integrations.secrets.set('openrouter',{'api_key':key})
        s.settings.openrouter_api_key=key;s.providers['openrouter']=OpenRouter(key,s.client);s.router.supported.add('openrouter')
        await s.observer.refresh();s.worker.wake()
        return {'connected':True}

    @app.post('/api/integrations/google',dependencies=auth)
    async def connect_google(data:GoogleConnection,s:Service=Depends(svc)):
        return await s.integrations.connect_google(data.client_id,data.client_secret.get_secret_value(),data.refresh_token.get_secret_value(),data.services)

    @app.post('/api/integrations/github',dependencies=auth)
    async def connect_github(data:GitHubCredential,s:Service=Depends(svc)):
        result=await s.integrations.connect_github(data.token.get_secret_value())
        s.projects.import_github(await s.integrations.github_repositories())
        s.delivery.next_pending_check=0
        s.worker.wake()
        return result

    @app.get('/api/integrations/github/repos',dependencies=auth)
    async def github_repos(s:Service=Depends(svc)):
        return await s.integrations.github_repositories()

    @app.delete('/api/integrations/github',dependencies=auth)
    async def disconnect_github(s:Service=Depends(svc)):
        s.integrations.disconnect_github()
        return {'connected':False}

    @app.delete('/api/integrations/google',dependencies=auth)
    async def disconnect_google(s:Service=Depends(svc)):
        s.integrations.disconnect_google()
        return {'connected':False}

    @app.get('/api/integrations/google/gmail',dependencies=auth)
    async def gmail(q:str=Query(default='',max_length=500),s:Service=Depends(svc)):
        return await s.integrations.gmail(q)

    @app.get('/api/integrations/google/docs/{document_id}',dependencies=auth)
    async def document(document_id:str,s:Service=Depends(svc)):
        return await s.integrations.document(document_id)

    @app.post("/api/resources/quota/{model_id:path}", dependencies=auth)
    async def quota(model_id: str, data: Quota, s: Service = Depends(svc)):
        s.resources.manual_quota(model_id, data.remaining, data.resets_at)
        s.worker.wake()
        return {"updated": True}

    @app.post('/api/resources/sync',dependencies=auth,status_code=201)
    async def sync_resources(s:Service=Depends(svc)):
        return s.tasks.create(TaskCreate(title='Refresh OpenRouter resource observations',handler='resource_sync',required_capabilities=[],max_cost=0,max_attempts=1))

    @app.get("/api/metrics", dependencies=auth)
    async def metrics(s: Service = Depends(svc)):
        return s.metrics.snapshot()

    @app.get("/api/usage", dependencies=auth)
    async def usage(s: Service = Depends(svc)):
        return s.repo.all("SELECT * FROM usage ORDER BY created_at DESC LIMIT 500")

    @app.post("/api/runs/{run_id}/rating", dependencies=auth)
    async def rate(run_id: str, rating: Rating, s: Service = Depends(svc)):
        with s.repo.transaction() as db:
            if not db.execute("SELECT run_id FROM usage WHERE run_id=?", (run_id,)).fetchone():
                raise KeyError(run_id)
            db.execute("UPDATE usage SET quality_score=? WHERE run_id=?", (rating.quality_score, run_id))
            db.execute("UPDATE task_runs SET quality_score=? WHERE id=?", (rating.quality_score, run_id))
            db.execute("INSERT INTO run_evaluations VALUES(?,?,?,?,?) ON CONFLICT(run_id,source) DO UPDATE SET score=excluded.score,created_at=excluded.created_at",(run_id,'human',rating.quality_score,'{}',now()))
            s.repo.event("run_rated", run_id=run_id, quality=rating.quality_score)
        return {"rated": True}

    @app.get("/api/events", dependencies=auth)
    async def events(s: Service = Depends(svc)):
        rows = s.repo.all("SELECT * FROM system_events ORDER BY id DESC LIMIT 100")
        for row in rows:
            row["metadata"] = json.loads(row["metadata"])
        return rows

    @app.post("/api/memory", dependencies=auth, status_code=201)
    async def memory(data: MemoryCreate, s: Service = Depends(svc)):
        if data.scope == "task" and not s.repo.task(data.scope_id or ""):
            raise KeyError(data.scope_id)
        if data.scope == "project" and not s.projects.get(data.scope_id or ""):
            raise KeyError(data.scope_id)
        return {"id": s.memory.add(data.scope, data.scope_id, data.content, data.tags, data.share_with_llm)}

    @app.get("/api/discoveries", dependencies=auth)
    async def discoveries(s: Service = Depends(svc)):
        return s.repo.all("SELECT * FROM discoveries ORDER BY discovered_at DESC LIMIT 200")

    @app.post("/api/discoveries", dependencies=auth, status_code=201)
    async def discovery(data: Discovery, s: Service = Depends(svc)):
        did = str(uuid4())
        with s.repo.transaction():
            s.repo.execute("INSERT INTO discoveries VALUES(?,?,?,?,?,?,?,?,?)", (did, data.provider, data.resource, data.conditions, data.limits, data.estimated_value, data.source, now(), data.verified_at.isoformat() if data.verified_at else None))
            task = s.tasks.create(TaskCreate(title=f"Evaluate resource: {data.resource}"[:500], description=f"Provider: {data.provider}\nConditions: {data.conditions}\nLimits: {data.limits}\nSource: {data.source}", type="resource", estimated_value=min(100, data.estimated_value), idempotency_key="discovery:" + did))
        return {"id": did, "task_id": task.id, "accounts_created": False}

    @app.get("/api/approvals", dependencies=auth)
    async def approvals(s: Service = Depends(svc)):
        return s.repo.all("SELECT * FROM approvals ORDER BY created_at DESC LIMIT 200")

    @app.post("/api/approvals/{approval_id}", dependencies=auth)
    async def approval(approval_id: str, data: Toggle, s: Service = Depends(svc)):
        s.tasks.decide_approval(approval_id, data.enabled)
        return {"reviewed": True, "executed": False}

    return app
