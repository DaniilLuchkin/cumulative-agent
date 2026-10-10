"""Durable commit -> push -> deployment for tested coding changes."""
import asyncio
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import tempfile
from urllib.parse import urlsplit

from .coding import clean_env
from .domain import BackgroundYield, Blocked, now
from .project_catalog import github_url


class CodeDelivery:
    def __init__(self, service):
        self.s = service
        self.pending_task = None
        self.next_pending_check = 0
        self.local = None

    async def host_action(self, action, project, identifier, task, run_id, state):
        key=action+'_job'
        job=self.s.repo.one('SELECT status FROM host_deploy_jobs WHERE id=?',(state.get(key),))
        if not job or job['status'] in ('failed','cancelled'):
            state[key]=self.local.submit(project,action,{name:state[name] for name in ('base','commit','branch','bundle') if name in state})
            self.save(identifier,task,run_id,state)
        try:
            await self.local.wait(state[key],project.deploy_timeout_seconds)
        except asyncio.CancelledError:
            running=self.s.repo.one('SELECT status FROM host_deploy_jobs WHERE id=?',(state[key],))
            if action=='deploy' and running and running['status']=='running' and self.local.target(project)['kind']=='cumulative' and not self.s.worker.enabled and not self.s.repo.get_setting('cancel_requested:'+task.id,False):
                # The separate host worker finishes restart and health checks.
                # Resume the same checkpoint after startup instead of consuming attempts.
                raise BackgroundYield() from None
            self.local.cancel(state[key])
            raise
        except TimeoutError:
            self.local.cancel(state[key])
            raise

    def save(self, identifier, task, run_id, state):
        self.s.repo.execute(
            'INSERT INTO code_deliveries VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at',
            (identifier, task.id, task.project, run_id, json.dumps(state), now()))

    @contextmanager
    def lock(self, project_id):
        root = self.s.coding.root / 'delivery-locks'
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (root / (hashlib.sha256(project_id.encode()).hexdigest() + '.lock')).open('a') as file:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Blocked('Другой запуск уже обновляет этот проект') from None
            try:
                yield
            finally:
                fcntl.flock(file, fcntl.LOCK_UN)

    async def command(self, argv, cwd, timeout=120, env=None):
        """Drain bounded output; never expose credentials or command output."""
        try:
            process = await asyncio.create_subprocess_exec(
                *argv, cwd=cwd, env=env or clean_env(), stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, start_new_session=True)
        except OSError:
            raise Blocked('Не удалось запустить команду завершения задачи') from None
        output = bytearray()
        try:
            async with asyncio.timeout(timeout):
                while chunk := await process.stdout.read(4096):
                    if len(output) < 32000:
                        output.extend(chunk[:32000-len(output)])
                await process.wait()
            if process.returncode:
                raise Blocked(f'Команда завершения задачи вернула код {process.returncode}')
            return output.decode(errors='replace').strip()
        except TimeoutError:
            raise Blocked('Превышено время команды завершения задачи') from None
        finally:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await process.wait()

    async def git(self, root, *args, env=None):
        runtime_env = {**clean_env(), **{key:value for key,value in os.environ.items() if key in (
            'HOME','SSH_AUTH_SOCK','HTTP_PROXY','HTTPS_PROXY','NO_PROXY','http_proxy','https_proxy','no_proxy',
            'SSL_CERT_FILE','SSL_CERT_DIR','GIT_SSL_CAINFO')}}
        return await self.command(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'safe.directory='+str(root),
                                   '-c', 'http.followRedirects=false', *args], root, env={**runtime_env, **(env or {})})

    def local_root(self, project):
        if not project.path:
            raise Blocked('Для редеплоя укажите локальный путь проекта')
        root = Path(project.path).resolve(strict=True)
        if not any(root == Path(p).resolve() or Path(p).resolve() in root.parents for p in self.s.settings.project_roots):
            raise Blocked('Путь проекта больше не разрешён')
        return root

    async def push(self, project, root, state):
        remotes = (await self.git(root, 'remote')).splitlines()
        remote = await self.git(root, 'config', '--get', 'remote.'+project.git_remote+'.url') if project.git_remote in remotes else None
        remote = remote or project.git_repo
        if not remote:
            state['push_status'] = 'awaiting_remote'
            return
        # GitHub credentials are only used for canonical github.com remotes.
        canonical = github_url(remote)
        if not canonical:
            try:
                parts=urlsplit(remote)
                if parts.scheme=='https' and (parts.hostname or '').lower()=='github.com' and not parts.port and not parts.query and not parts.fragment:
                    canonical=github_url('https://github.com'+parts.path)
            except ValueError:
                raise Blocked('Некорректный адрес Git remote') from None
        if canonical:
            if project.git_repo and canonical != project.git_repo:
                raise Blocked('Git remote не совпадает с привязкой GitHub')
            saved = self.s.integrations.secrets.get('github')
            if not saved:
                state['push_status'] = 'awaiting_github'
                return
            with tempfile.TemporaryDirectory(prefix='cumulative-push-') as directory:
                askpass = Path(directory)/'askpass.sh'
                askpass.write_text('#!/bin/sh\ncase "$1" in *Username*) printf x-access-token;; *) printf %s "$CUMULATIVE_GITHUB_TOKEN";; esac\n')
                askpass.chmod(0o700)
                await self.git(root, '-c', 'credential.helper=', 'push', '--quiet', canonical, state['commit']+':refs/heads/'+state['branch'],
                               env={**clean_env(), 'GIT_ASKPASS':str(askpass), 'CUMULATIVE_GITHUB_TOKEN':saved['token']})
        else:
            await self.git(root, 'push', '--quiet', remote, state['commit']+':refs/heads/'+state['branch'])
        state['push_status'] = 'pushed'
        # Git remote URLs may carry credentials; keep only the public GitHub URL
        # or the configured remote name in reports and persistent state.
        state['remote'] = canonical or project.git_remote

    async def deliver(self, task, run_id, checkpoint):
        project = self.s.projects.get(task.project)
        root = self.local_root(project)
        if not project.deploy_commands and not project.local_deploy_target:
            raise Blocked('Укажите команду редеплоя в настройках проекта и повторите завершение задачи')
        if project.local_deploy_target:
            self.local.target(project)
        with self.lock(project.id):
            identifier = checkpoint['patch_id']
            row = self.s.repo.one('SELECT payload FROM code_deliveries WHERE id=?', (identifier,))
            state = json.loads(row['payload']) if row else {}
            branch = await self.git(root, 'symbolic-ref', '--short', 'HEAD')
            if state and (state['root'] != str(root) or state['branch'] != branch):
                raise Blocked('Путь или рабочая ветка проекта изменились после начала завершения')
            if await self.git(root, 'status', '--porcelain', '--untracked-files=all'):
                raise Blocked('В проекте есть незакоммиченные изменения; сохраните их перед обновлением')
            current = await self.git(root, 'rev-parse', 'HEAD')
            if not state:
                patch_row = self.s.repo.one('SELECT path,run_id FROM artifacts WHERE id=? AND kind=\'patch\'', (identifier,))
                if not patch_row:
                    raise Blocked('Проверенный patch не найден')
                stage = self.s.repo.one('SELECT metadata FROM run_stages WHERE run_id=? AND name=\'context\' ORDER BY id DESC LIMIT 1', (patch_row['run_id'],))
                if not stage:
                    raise Blocked('Исходный коммит проверенного patch не найден')
                head = json.loads(stage['metadata'])['source_head']
                if current != head:
                    raise Blocked('Проект изменился после подготовки patch; нужна новая кодовая задача')
                patch = Path(patch_row['path']).resolve(strict=True)
                if self.s.coding.root.resolve() not in patch.parents:
                    raise Blocked('Patch находится вне хранилища артефактов')
                self.s.coding.stage(run_id, 'commit', 'running')
                with tempfile.TemporaryDirectory(prefix='cumulative-commit-') as directory:
                    checkout = Path(directory)/'checkout'
                    await self.git(root, 'clone', '--quiet', '--no-hardlinks', '--no-checkout', '--', str(root), str(checkout))
                    await self.git(checkout, 'checkout', '--quiet', '--detach', head)
                    await self.git(checkout, 'apply', '--index', '--', str(patch))
                    await self.git(checkout, '-c', 'user.name=Cumulative Agent', '-c', 'user.email=agent@localhost',
                                   'commit', '--quiet', '-m', 'Code task '+task.id)
                    commit = await self.git(checkout, 'rev-parse', 'HEAD')
                    bundle=None
                    if project.local_deploy_target:
                        directory=self.s.coding.root/'delivery-bundles'
                        directory.mkdir(parents=True,exist_ok=True,mode=0o700)
                        bundle=directory/(identifier+'.bundle')
                        await self.git(checkout,'bundle','create',str(bundle),'HEAD','^'+head)
                    else:
                        # Import the object before recording it; retries can fast-forward to it.
                        await self.git(root, 'fetch', '--quiet', '--', str(checkout), commit)
                state = {'root':str(root), 'branch':branch, 'base':head, 'commit':commit,
                         'push_status':'pending', 'deploy_status':'pending'}
                if bundle:state['bundle']=str(bundle)
                self.save(identifier, task, run_id, state)
            current = await self.git(root, 'rev-parse', 'HEAD')
            if await self.git(root, 'symbolic-ref', '--short', 'HEAD') != state['branch'] or await self.git(root, 'status', '--porcelain', '--untracked-files=all'):
                raise Blocked('Рабочая копия изменилась во время подготовки коммита')
            if current not in (state['base'], state['commit']):
                raise Blocked('Рабочая ветка изменилась; автоматическое обновление остановлено')
            if current != state['commit']:
                if project.local_deploy_target:
                    await self.host_action('promote',project,identifier,task,run_id,state)
                else:
                    await self.git(root, 'merge', '--ff-only', '--no-edit', state['commit'])
            if await self.git(root,'rev-parse','HEAD')!=state['commit']:
                raise Blocked('Локальный коммит проекта не обновлён')
            self.s.coding.stage(run_id, 'commit', commit=state['commit'], branch=branch)
            if state['push_status'] != 'pushed':
                self.s.coding.stage(run_id, 'push', 'running')
                try:
                    await self.push(project, root, state)
                except Blocked:
                    self.s.coding.stage(run_id, 'push', 'failed')
                    self.save(identifier, task, run_id, state)
                    raise
                self.save(identifier, task, run_id, state)
            self.s.coding.stage(run_id, 'push', 'done' if state['push_status']=='pushed' else 'pending', reason=state['push_status'])
            if state['deploy_status'] != 'deployed':
                if await self.git(root, 'rev-parse', 'HEAD') != state['commit'] or await self.git(root, 'symbolic-ref', '--short', 'HEAD') != state['branch']:
                    raise Blocked('Рабочая ветка изменилась перед редеплоем')
                self.s.coding.stage(run_id, 'deploy', 'running', commit=state['commit'])
                state['deploy_status'] = 'running'
                self.save(identifier, task, run_id, state)
                try:
                    async with asyncio.timeout(project.deploy_timeout_seconds):
                        if project.local_deploy_target:
                            await self.host_action('deploy',project,identifier,task,run_id,state)
                        else:
                            for command in project.deploy_commands:
                                await self.command(command, root, project.deploy_timeout_seconds,
                                                   env={**clean_env(), 'CUMULATIVE_COMMIT':state['commit'], 'CUMULATIVE_TASK_ID':task.id})
                except (Blocked, TimeoutError):
                    state['deploy_status'] = 'failed'
                    self.save(identifier, task, run_id, state)
                    self.s.coding.stage(run_id, 'deploy', 'failed')
                    raise Blocked('Редеплой не завершился. Проверьте команду и повторите завершение задачи') from None
                state['deploy_status'] = 'deployed'
                state['deployed_at'] = now()
                self.save(identifier, task, run_id, state)
            self.s.coding.stage(run_id, 'deploy', commit=state['commit'])
            if await self.git(root, 'rev-parse', 'HEAD') != state['commit']:
                raise Blocked('Команда редеплоя изменила коммит проекта; версия требует проверки')
            return state

    def schedule_pending(self):
        loop = asyncio.get_running_loop()
        if self.pending_task and not self.pending_task.done() or loop.time() < self.next_pending_check:
            return
        self.next_pending_check = loop.time()+60
        self.pending_task = asyncio.create_task(self.flush_pending())

    async def flush_pending(self):
        rows = self.s.repo.all('SELECT * FROM code_deliveries WHERE json_extract(payload,\'$.push_status\') IN (\'awaiting_github\',\'awaiting_remote\') ORDER BY updated_at LIMIT 20')
        for row in rows:
            state = json.loads(row['payload'])
            project = self.s.projects.get(row['project_id'])
            if not project or not project.automatic_delivery:
                continue
            try:
                root = self.local_root(project)
                if str(root) != state['root']:
                    continue
                with self.lock(project.id):
                    await self.push(project, root, state)
                    self.save(row['id'], self.s.repo.task(row['task_id']), row['run_id'], state)
                    if state['push_status']=='pushed':
                        self.s.coding.stage(row['run_id'], 'push', commit=state['commit'])
            except (Blocked, OSError, ValueError):
                self.s.repo.event('delivery_push_deferred', row['task_id'])

    async def stop(self):
        if self.pending_task:
            self.pending_task.cancel()
            await asyncio.gather(self.pending_task, return_exceptions=True)
