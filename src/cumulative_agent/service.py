import httpx

from .agents import LocalAgents
from .config import Settings
from .coding import CodingWorkflow
from .metrics import Metrics
from .planner import Planner
from .providers import OpenRouter
from .repository import Repository
from .resources import ResourceManager
from .reminders import Reminders
from .observations import ResourceObserver
from .routing import Router
from .scheduler import Scheduler
from .tasks import Memory, ProjectRegistry, TaskManager
from .telegram import Telegram
from .worker import Worker


class Service:
    def __init__(self, settings: Settings, providers=None, client=None):
        self.settings = settings
        self.repo = Repository(settings.database)
        self.client = client or httpx.AsyncClient(follow_redirects=False)
        from .integrations import Integrations
        self.integrations=Integrations(self.repo,settings,self.client)
        from .github_push import GitHubPush
        self.github_push=GitHubPush(self)
        saved_key=self.integrations.secrets.get('openrouter')
        if saved_key:settings.openrouter_api_key=saved_key['api_key']
        self.resources = ResourceManager(self.repo, settings)
        self.projects = ProjectRegistry(self.repo, settings)
        self.projects.discover()
        from .project_permissions import ProjectPermissions
        self.project_permissions=ProjectPermissions(self.repo,settings,self.projects)
        self.memory = Memory(self.repo)
        self.tasks = TaskManager(self.repo)
        self.providers = providers if providers is not None else ({"openrouter": OpenRouter(settings.openrouter_api_key, self.client)} if settings.openrouter_api_key else {})
        if providers is None and settings.codex_home:
            from .codex_provider import CodexProvider
            self.providers["chatgpt_codex"] = CodexProvider(self.repo, settings)
        self.tasks.project_permissions=self.project_permissions
        self.router = Router(self.repo, settings, set(self.providers))
        self.scheduler = Scheduler(self.repo, self.resources, self.router, self.memory, self.projects)
        self.coding = CodingWorkflow(self.repo, settings, self.projects, self.tasks)
        self.coding.integrations=self.integrations
        from .delivery import CodeDelivery
        self.delivery = CodeDelivery(self)
        from .local_deploy import LocalDeployment
        self.delivery.local = LocalDeployment(self.repo)
        self.coding.delivery = self.delivery
        self.scheduler.coding = self.coding
        self.scheduler.project_permissions=self.project_permissions
        self.planner = Planner(self.repo, settings, self.tasks, self.projects)
        self.agents = LocalAgents(self.repo, settings, self.projects)
        self.observer = ResourceObserver(self.repo, settings, self.client)
        self.agents.observer = self.observer
        self.worker = Worker(self.repo, settings, self.scheduler, self.planner, self.agents, self.providers)
        self.worker.integrations=self.integrations
        self.worker.projects=self.projects
        self.worker.coding = self.coding
        self.worker.delivery = self.delivery
        self.worker.project_permissions=self.project_permissions
        self.coding.should_yield = self.worker.should_yield
        self.agents.should_yield = self.worker.should_yield
        self.tasks.wake = self.worker.wake
        from .conversations import Conversations
        from .resource_controls import ResourceControls
        self.conversations=Conversations(self.repo,self.tasks,settings)
        self.worker.conversations=self.conversations
        self.resource_controls=ResourceControls(self)
        from .free_models import DailyFreeModels
        self.free_models=DailyFreeModels(self)
        self.worker.free_models=self.free_models
        self.tasks.cancel_running = self.worker.request_cancel
        self.reminders = Reminders(self.repo, settings, self.tasks)
        self.worker.reminders = self.reminders
        self.worker.observer = self.observer
        self.telegram = Telegram(self.repo, settings, self.tasks, self.resources, self.projects, self.client)
        from .assistant_chat import AssistantChat
        self.assistant_chat = AssistantChat(self)
        self.telegram.assistant_chat = self.assistant_chat
        self.telegram.reminders = self.reminders
        self.metrics = Metrics(self.repo)

    async def start(self):
        if "chatgpt_codex" in self.providers:
            await self.providers["chatgpt_codex"].refresh(force=True)
        self.worker.start()
        self.telegram.start()
        self.assistant_chat.start()

    async def stop(self):
        await self.delivery.stop()
        await self.assistant_chat.stop()
        await self.telegram.stop()
        await self.worker.stop()
        if "chatgpt_codex" in self.providers:
            await self.providers["chatgpt_codex"].close()
        await self.client.aclose()
        self.repo.close()
