"""Host-side deployment broker. Targets come only from a root-owned manifest.

The application submits a tested commit; this worker imports it as the repository
owner and runs the preconfigured recipe. It can survive the agent's own restart.
No commands, paths, service names or Docker flags are accepted from a job.
"""
import argparse
from datetime import datetime, timezone
import fcntl
import io
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import shutil
import signal
import sqlite3
import subprocess
import tarfile
import tempfile
import time
import urllib.request


def now():
    return datetime.now(timezone.utc).isoformat()


class DeploymentError(Exception):
    pass


class HostWorker:
    def __init__(self, database, manifest):
        self.database=Path(database).resolve()
        self.manifest=json.loads(Path(manifest).read_text())
        self.db=sqlite3.connect(database,timeout=10,isolation_level=None)
        self.db.row_factory=sqlite3.Row
        self.db.execute('PRAGMA busy_timeout=10000')
        self.deadline=None
        self.job_id=None

    def close(self):
        self.db.close()

    def command(self, argv, target, owner=False):
        account=pwd.getpwnam(target.get('owner','ubuntu'))
        env={'HOME':account.pw_dir,'PATH':target.get('tool_path','/usr/local/bin:/usr/bin:/bin'),
             'LANG':'C.UTF-8','GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null','GIT_TERMINAL_PROMPT':'0'}
        for key in ('HTTP_PROXY','HTTPS_PROXY','NO_PROXY','http_proxy','https_proxy','no_proxy','SSL_CERT_FILE','SSL_CERT_DIR','GIT_SSL_CAINFO'):
            if key in os.environ:env[key]=os.environ[key]
        if owner and os.geteuid()==0 and account.pw_uid!=0:
            argv=['/usr/sbin/runuser','-u',account.pw_name,'--',*argv]
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            process=subprocess.Popen(argv,cwd=target['path'],env=env,stdout=output,stderr=errors,start_new_session=True)
            try:
                while process.poll() is None:
                    if self.deadline is not None and time.monotonic()>self.deadline:
                        raise DeploymentError('Превышено время локального обновления')
                    if self.job_id:
                        row=self.db.execute('SELECT status FROM host_deploy_jobs WHERE id=?',(self.job_id,)).fetchone()
                        if row and row['status']=='cancel_requested':raise DeploymentError('Локальное обновление отменено')
                    if output.tell()+errors.tell()>64_000_000:raise DeploymentError('Превышен лимит вывода команды')
                    time.sleep(.1)
                if process.returncode:
                    raise DeploymentError('Шаг '+Path(argv[-1] if len(argv)==1 else argv[0]).name+' завершился с кодом '+str(process.returncode))
                output.seek(0)
                return output.read(50_000_000)
            finally:
                if process.poll() is None:
                    try:os.killpg(process.pid,signal.SIGKILL)
                    except ProcessLookupError:pass
                    process.wait()

    def git(self, target, *args):
        return self.command(['git','-c','core.hooksPath=/dev/null','-c','safe.directory='+target['path'],*args],target,owner=True).decode().strip()

    def validate(self, target, payload, allow_base=False):
        for key in ('commit','base'):
            if not re.fullmatch('[0-9a-f]{40}',payload.get(key,'')):
                raise DeploymentError('Некорректный коммит локального обновления')
        branch=payload.get('branch','')
        if not branch or branch.startswith('-'):
            raise DeploymentError('Некорректная ветка')
        self.git(target,'check-ref-format','--branch',branch)
        if self.git(target,'symbolic-ref','--short','HEAD')!=branch:
            raise DeploymentError('Рабочая ветка проекта изменилась')
        head=self.git(target,'rev-parse','HEAD')
        if head!=payload['commit'] and (not allow_base or head!=payload['base']):
            raise DeploymentError('Проект изменился после проверки patch')
        if self.git(target,'status','--porcelain','--untracked-files=all'):
            raise DeploymentError('В проекте есть незакоммиченные изменения')

    def promote(self, target, payload):
        self.validate(target,payload,allow_base=True)
        if self.git(target,'rev-parse','HEAD')==payload['commit']:return
        bundle=Path(payload.get('bundle','')).resolve(strict=True)
        artifacts=(self.database.parent/'artifacts'/'delivery-bundles').resolve()
        if bundle.parent!=artifacts or bundle.suffix!='.bundle' or bundle.stat().st_size>50_000_000:
            raise DeploymentError('Bundle находится вне разрешённого хранилища')
        account=pwd.getpwnam(target.get('owner','ubuntu'))
        with tempfile.TemporaryDirectory(prefix='cumulative-import-',dir='/var/tmp') as directory:
            directory=Path(directory)
            copy=directory/'changes.bundle';shutil.copyfile(bundle,copy)
            if os.geteuid()==0:
                os.chown(directory,account.pw_uid,account.pw_gid)
                os.chown(copy,account.pw_uid,account.pw_gid)
            self.git(target,'bundle','verify',str(copy))
            self.git(target,'fetch','--quiet','--',str(copy),'HEAD')
            if self.git(target,'rev-parse','FETCH_HEAD')!=payload['commit'] or self.git(target,'rev-parse',payload['commit']+'^')!=payload['base']:
                raise DeploymentError('Bundle не соответствует проверенному коммиту')
            self.validate(target,payload,allow_base=True)
            self.git(target,'merge','--ff-only','--no-edit',payload['commit'])
        self.validate(target,payload)

    def compose(self, target, *args):
        return self.command(['/usr/bin/docker','--host=unix:///var/run/docker.sock','compose','--project-directory',target['path'],
                             '-p',target['compose_project'],'-f',target['compose_file'],*args],target)

    def check_running(self, target):
        kind=target['kind']
        if kind=='compose':
            for service in target['services']:
                ids=self.compose(target,'ps','-q',service).decode().split()
                if not ids:raise DeploymentError('Контейнер приложения не запущен: '+service)
                for ident in ids:
                    result=self.command(['/usr/bin/docker','--host=unix:///var/run/docker.sock','inspect','--format',
                                         '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}',ident],target).decode().strip()
                    if not result.startswith('running') or 'unhealthy' in result or 'starting' in result:
                        raise DeploymentError('Приложение ещё не готово: '+service)
        else:
            self.command(['/usr/bin/systemctl','is-active','--quiet',target['unit']],target)
        if target.get('health_url'):
            opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with opener.open(target['health_url'],timeout=3) as response:
                    if response.status!=200:raise DeploymentError('Проверка готовности вернула ошибку')
            except OSError:
                raise DeploymentError('Приложение не отвечает на проверку готовности') from None

    def install_agent(self, target, payload):
        archive=self.command(['git','-c','core.hooksPath=/dev/null','-C',target['path'],'archive',payload['commit'],'src/cumulative_agent'],target,owner=True)
        destination=Path(target['install_path'])/'src/cumulative_agent'
        with tempfile.TemporaryDirectory(prefix='cumulative-install-') as directory:
            package=Path(directory)/'package';package.mkdir()
            with tarfile.open(fileobj=io.BytesIO(archive)) as files:
                for item in files:
                    name=PurePosixPath(item.name)
                    if not item.isfile():continue
                    if name.parts[:2]!=('src','cumulative_agent') or '..' in name.parts:
                        raise DeploymentError('Некорректный путь пакета в коммите')
                    relative=Path(*name.parts[2:]);path=package/relative
                    path.parent.mkdir(parents=True,exist_ok=True)
                    with files.extractfile(item) as source,path.open('wb') as output:shutil.copyfileobj(source,output)
            for required in ('api.py','service.py','worker.py','delivery.py','local_deploy.py'):
                if not (package/required).is_file():raise DeploymentError('Коммит не содержит полный пакет агента')
            if destination.is_symlink():raise DeploymentError('Каталог установленного пакета является symlink')
            previous=destination.with_name('cumulative_agent.previous')
            staged=destination.with_name('cumulative_agent.next')
            if previous.exists():shutil.rmtree(previous)
            if staged.exists():shutil.rmtree(staged)
            shutil.copytree(package,staged)
            for path in [staged,*staged.rglob('*')]:path.chmod(0o755 if path.is_dir() else 0o644)
            destination.rename(previous)
            staged.rename(destination)
        return previous

    def deploy(self, target, payload):
        self.validate(target,payload)
        previous=None
        try:
            for command in target.get('build_commands',[]):self.command(command,target,owner=True)
            if target['kind']=='compose':
                self.compose(target,'build',*target['services'])
                self.validate(target,payload)
                self.compose(target,'up','-d','--no-deps','--wait','--wait-timeout',str(target.get('health_timeout',120)),*target['services'])
            else:
                if target['kind']=='cumulative':previous=self.install_agent(target,payload)
                self.validate(target,payload)
                self.command(['/usr/bin/systemctl','restart',target['unit']],target)
            last_error=None
            for _ in range(target.get('health_timeout',120)):
                try:
                    self.check_running(target);last_error=None;break
                except DeploymentError as error:
                    last_error=error;time.sleep(1)
                    if self.deadline and time.monotonic()>self.deadline:raise
            if last_error:raise last_error
            if self.git(target,'rev-parse','HEAD')!=payload['commit']:
                raise DeploymentError('Коммит проекта изменился во время редеплоя')
        except BaseException:
            if previous and previous.exists():
                destination=Path(target['install_path'])/'src/cumulative_agent'
                failed=destination.with_name('cumulative_agent.failed')
                if failed.exists():shutil.rmtree(failed)
                destination.rename(failed);previous.rename(destination)
                self.command(['/usr/bin/systemctl','restart',target['unit']],target)
            raise

    def run_job(self, row):
        target=self.manifest['targets'].get(row['target'])
        if not target:raise DeploymentError('Этот проект не настроен для локального обновления')
        self.deadline=time.monotonic()+target.get('timeout_seconds',1800)
        self.job_id=row['id']
        payload=json.loads(row['payload'])
        release=self.db.execute("SELECT payload FROM code_deliveries WHERE project_id=? AND json_extract(payload,'$.commit')=? LIMIT 1",(target.get('project_id',row['target']),payload.get('commit'))).fetchone()
        if not release:raise DeploymentError('Проверенное завершение кодовой задачи не найдено')
        release=json.loads(release['payload'])
        if any(release.get(key)!=payload.get(key) for key in ('base','commit','branch')) or Path(release['root']).resolve()!=Path(target['path']).resolve():
            raise DeploymentError('Запрос не соответствует проверенному завершению задачи')
        if row['action']=='promote':self.promote(target,payload)
        elif row['action']=='deploy':self.deploy(target,payload)
        else:raise DeploymentError('Неизвестный этап локального обновления')

    def tick(self):
        self.db.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                        ('host_deploy_last_tick',json.dumps(now())))
        row=self.db.execute("SELECT * FROM host_deploy_jobs WHERE status IN ('queued','running') ORDER BY created_at LIMIT 1").fetchone()
        if not row:return
        self.db.execute("UPDATE host_deploy_jobs SET status='running',updated_at=? WHERE id=?",(now(),row['id']))
        try:
            self.run_job(row)
            status,error='done',None
        except Exception as failure:
            status='failed'
            error=str(failure) if isinstance(failure,DeploymentError) else 'Ошибка локального supervisor: '+type(failure).__name__
        self.db.execute('UPDATE host_deploy_jobs SET status=?,updated_at=?,error=? WHERE id=?',(status,now(),error,row['id']))
        print(json.dumps({'job':row['id'],'target':row['target'],'status':status,'error':error},ensure_ascii=False),flush=True)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--database',default='/var/lib/cumulative-agent/agent.sqlite3')
    parser.add_argument('--manifest',default='/etc/cumulative-agent-deployments.json')
    parser.add_argument('--check',action='store_true')
    args=parser.parse_args()
    worker=HostWorker(args.database,args.manifest)
    try:
        if args.check:
            for name,target in worker.manifest['targets'].items():
                worker.check_running(target)
                print(json.dumps({'target':name,'kind':target['kind'],'status':'ready'},ensure_ascii=False))
        else:
            lock=worker.database.parent/'host-deploy.lock'
            with lock.open('a') as file:
                try:fcntl.flock(file,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:return
                worker.tick()
    finally:worker.close()


if __name__=='__main__':main()
