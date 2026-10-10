"""Unprivileged client for owner-configured host deployment targets."""
import asyncio
import json
from pathlib import Path
from uuid import uuid4

from .domain import Blocked, now


class LocalDeployment:
    def __init__(self, repo, manifest='/etc/cumulative-agent-deployments.json'):
        self.repo = repo
        self.manifest = Path(manifest)

    def target(self, project):
        try:
            entry = json.loads(self.manifest.read_text())['targets'][project.local_deploy_target]
        except (OSError, KeyError, ValueError):
            raise Blocked('Локальный редеплой этого проекта не настроен на сервере') from None
        if Path(entry['path']).resolve() != Path(project.path).resolve():
            raise Blocked('Путь проекта не совпадает с локальной настройкой редеплоя')
        return entry

    def submit(self, project, action, payload):
        self.target(project)
        identifier=str(uuid4())
        self.repo.execute('INSERT INTO host_deploy_jobs VALUES(?,?,?,?,?,?,?,NULL)',
                          (identifier,project.local_deploy_target,action,json.dumps(payload),'queued',now(),now()))
        return identifier

    async def wait(self, identifier, timeout):
        async with asyncio.timeout(timeout):
            while True:
                row=self.repo.one('SELECT * FROM host_deploy_jobs WHERE id=?',(identifier,))
                if not row:raise Blocked('Запрос локального редеплоя не найден')
                if row['status']=='done':return
                if row['status'] in ('failed','cancelled'):
                    raise Blocked(row['error'] or 'Локальное обновление проекта не завершилось')
                await asyncio.sleep(.25)

    def cancel(self, identifier):
        self.repo.execute("UPDATE host_deploy_jobs SET status=CASE status WHEN 'queued' THEN 'cancelled' ELSE 'cancel_requested' END,updated_at=? WHERE id=? AND status IN ('queued','running')",
                          (now(),identifier))
