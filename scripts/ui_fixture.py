"""Real application with temporary data and no worker, Telegram or model traffic."""
import os

import httpx
import uvicorn

from cumulative_agent.api import create_app
from cumulative_agent.config import Limits, Settings
from cumulative_agent.domain import Model, Project, TaskCreate
from cumulative_agent.service import Service


def main():
    settings = Settings(
        database=os.environ["UI_TEST_DATABASE"], api_token=os.environ["UI_TEST_TOKEN"],
        timezone="Europe/Moscow", project_roots=[],
        models=[Model(id="example/ui-model", provider="mock", capabilities=["general", "coding"])],
        limits=Limits(max_background_backlog=0),
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"data": []})))
    service = Service(settings, providers={}, client=client)
    service.repo.set_setting("paused", True)
    for project in (Project(id="ui-demo", name="Личное"), Project(id="ui-empty", name="Новый проект")):
        service.projects.register(project)
    service.tasks.create(TaskCreate(title="Записаться на встречу", status="inbox", execution_mode="human", project="ui-demo", deadline="2026-10-20T09:00:00Z"))
    parent = service.tasks.create(TaskCreate(title="Подготовить план проекта и согласовать следующие шаги с командой", status="inbox", execution_mode="human", project="ui-demo"))
    child=service.tasks.create(TaskCreate(title="Собрать примеры и вопросы", status="inbox", execution_mode="human", project="ui-demo", parent_task=parent.id, priority=30))
    service.tasks.create(TaskCreate(title="Уточнить один вопрос перед встречей", execution_mode="human", project="ui-demo", parent_task=child.id, priority=40))
    service.tasks.create(TaskCreate(title="Проверить отчёт с помощью AI", status="ready", execution_mode="ai", project="ui-demo"))
    service.tasks.create(TaskCreate(title="Разобрать заметки", status="inbox", execution_mode="human", project="ui-demo", recurrence="weekly", deadline="2026-10-21T15:00:00Z"))
    completed = service.tasks.create(TaskCreate(title="Отправить материалы", status="inbox", execution_mode="human", project="ui-demo"))
    service.tasks.control(completed.id, "complete")
    uvicorn.run(create_app(settings, service=service, start_worker=False), host="127.0.0.1", port=int(os.environ["UI_TEST_PORT"]), access_log=False)


if __name__ == "__main__":
    main()
