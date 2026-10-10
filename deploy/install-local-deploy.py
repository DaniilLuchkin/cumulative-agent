"""Install local deployment recipes after verifying the existing applications."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time
import urllib.request


def main():
    if os.geteuid()!=0:raise RuntimeError('Run with sudo')
    source=Path(__file__).resolve().parents[1]
    target=Path('/opt/cumulative-agent')
    database=Path('/var/lib/cumulative-agent/agent.sqlite3')
    manifest=json.loads((source/'deploy/local-targets.example.json').read_text())
    subprocess.run(['/usr/bin/python3',str(source/'deploy/host_deploy_worker.py'),'--manifest',str(source/'deploy/local-targets.example.json'),'--check'],check=True)
    files=['src/cumulative_agent/domain.py','src/cumulative_agent/repository.py','src/cumulative_agent/service.py',
           'src/cumulative_agent/delivery.py','src/cumulative_agent/local_deploy.py','src/cumulative_agent/api.py',
           'src/cumulative_agent/web/projects-page.mjs','docs/PROJECT_WORKFLOWS.md']
    root_files={Path('/usr/local/lib/cumulative-agent/host_deploy_worker.py'):source/'deploy/host_deploy_worker.py',
                Path('/etc/systemd/system/cumulative-agent-deploy.service'):source/'deploy/cumulative-agent-deploy.service',
                Path('/etc/systemd/system/cumulative-agent-deploy.timer'):source/'deploy/cumulative-agent-deploy.timer',
                Path('/etc/cumulative-agent-deployments.json'):source/'deploy/local-targets.example.json'}
    backup=Path('/home/ubuntu/backups')/('cumulative-local-deploy-'+time.strftime('%Y%m%d-%H%M%S'))
    backup.mkdir(parents=True,mode=0o700);backup.chmod(0o700)
    previous=[]
    for destination in [target/file for file in files]+list(root_files):
        if destination.exists():
            saved=backup/str(destination).lstrip('/');saved.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(destination,saved);previous.append((destination,saved,destination.stat()))
        else:previous.append((destination,None,None))
    connection=sqlite3.connect(database)
    old_projects=connection.execute('SELECT id,payload FROM projects').fetchall();connection.close()
    (backup/'project-settings.json').write_text(json.dumps(old_projects))
    subprocess.run(['systemctl','stop','cumulative-agent.service'],check=True)
    try:
        for file in files:
            destination=target/file
            metadata=destination.stat() if destination.exists() else (target/'src/cumulative_agent/service.py').stat()
            temporary=destination.with_name(destination.name+'.local-deploy-update')
            shutil.copyfile(source/file,temporary)
            os.chown(temporary,metadata.st_uid,metadata.st_gid);temporary.chmod(metadata.st_mode & 0o777)
            temporary.replace(destination)
        for destination,origin in root_files.items():
            destination.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(origin,destination);os.chown(destination,0,0);destination.chmod(0o644)
        subprocess.run([str(target/'.venv/bin/python'),'-c',
            'from cumulative_agent.repository import Repository; r=Repository("/var/lib/cumulative-agent/agent.sqlite3"); r.close()'],
            env={**os.environ,'PYTHONPATH':str(target/'src'),'PYTHONDONTWRITEBYTECODE':'1'},check=True)
        connection=sqlite3.connect(database)
        with connection:
            for identifier,entry in manifest['targets'].items():
                row=connection.execute('SELECT payload FROM projects WHERE id=?',(identifier,)).fetchone()
                if not row:raise RuntimeError('Registered project not found: '+identifier)
                data=json.loads(row[0])
                if Path(data['path']).resolve()!=Path(entry['path']).resolve():raise RuntimeError('Registered path changed: '+identifier)
                if data.get('deploy_commands'):raise RuntimeError('Project has an existing manual deployment: '+identifier)
                data.update(local_deploy_target=identifier,automatic_delivery=True,deploy_timeout_seconds=entry['timeout_seconds'])
                connection.execute('UPDATE projects SET payload=? WHERE id=?',(json.dumps(data,ensure_ascii=False),identifier))
        connection.close()
        subprocess.run(['systemctl','daemon-reload'],check=True)
        subprocess.run(['systemctl','start','cumulative-agent.service'],check=True)
        for _ in range(30):
            try:
                with urllib.request.urlopen('http://127.0.0.1:8001/health',timeout=2) as response:
                    if response.status==200:break
            except OSError:time.sleep(1)
        else:raise RuntimeError('Agent health check failed')
        subprocess.run(['systemctl','enable','--now','cumulative-agent-deploy.timer'],check=True)
        subprocess.run(['systemctl','start','cumulative-agent-deploy.service'],check=True)
        subprocess.run(['/usr/bin/python3',str(next(iter(root_files))),'--check'],check=True)
        print('Configured '+str(len(manifest['targets']))+' local deployment targets; backup='+str(backup))
    except BaseException:
        subprocess.run(['systemctl','stop','cumulative-agent-deploy.timer','cumulative-agent-deploy.service'],check=False)
        subprocess.run(['systemctl','disable','cumulative-agent-deploy.timer'],check=False)
        subprocess.run(['systemctl','stop','cumulative-agent.service'],check=False)
        for destination,saved,metadata in previous:
            if saved:
                shutil.copy2(saved,destination);os.chown(destination,metadata.st_uid,metadata.st_gid)
            elif destination.exists():destination.unlink()
        connection=sqlite3.connect(database)
        with connection:connection.executemany('UPDATE projects SET payload=? WHERE id=?',[(payload,identifier) for identifier,payload in old_projects])
        connection.close()
        subprocess.run(['systemctl','daemon-reload'],check=False)
        subprocess.run(['systemctl','start','cumulative-agent.service'],check=False)
        raise


if __name__=='__main__':main()
