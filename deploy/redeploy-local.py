"""Deploy this repository's current runtime files to the local systemd service."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import urllib.request


def runtime_files(package):
    result={}
    for file in sorted(package.rglob('*')):
        relative=file.relative_to(package)
        if any(part.startswith('.') or part=='__pycache__' for part in relative.parts) or file.suffix in ('.pyc','.pyo'):
            continue
        if file.name.endswith(('~','.bak','.orig','.rej')) or '.bak-' in file.name:
            continue
        if file.is_symlink():raise ValueError('Runtime source must not contain symlinks: '+str(relative))
        if file.is_file():
            content=file.read_bytes()
            if file.suffix=='.py':compile(content,str(file),'exec')
            result[str(relative)]=content
    return result


def digest(files):
    return {name:hashlib.sha256(content).hexdigest() for name,content in files.items()}


def health():
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(30):
        try:
            with opener.open('http://127.0.0.1:8001/health',timeout=2) as response:
                if response.status==200:return
        except OSError:time.sleep(1)
    raise RuntimeError('Cumulative Agent did not pass /health')


def redeploy(source,target,backup_root,run=subprocess.run,check_health=health):
    package=source/'src/cumulative_agent'
    destination=target/'src/cumulative_agent'
    snapshot=runtime_files(package)
    for required in ('__init__.py','api.py','service.py','worker.py','web/index.html'):
        if required not in snapshot:raise ValueError('Incomplete runtime package: '+required)
    if destination.is_symlink():raise ValueError('Installed runtime package must not be a symlink')
    stamp=datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f')
    backup=backup_root/('cumulative-agent-redeploy-'+stamp)
    backup.mkdir(parents=True,mode=0o700);backup.chmod(0o700)
    metadata=destination.stat()
    saved=backup/'cumulative_agent'
    run(['systemctl','stop','cumulative-agent.service'],check=True)
    replaced=False
    try:
        with tempfile.TemporaryDirectory(prefix='.redeploy-',dir=destination.parent) as directory:
            staged=Path(directory)/'cumulative_agent';staged.mkdir()
            for name,content in snapshot.items():
                file=staged/name;file.parent.mkdir(parents=True,exist_ok=True);file.write_bytes(content)
            for file in [staged,*staged.rglob('*')]:
                os.chown(file,metadata.st_uid,metadata.st_gid)
                file.chmod(0o755 if file.is_dir() else 0o644)
            if digest(runtime_files(package))!=digest(snapshot):raise RuntimeError('Source files changed during deployment')
            destination.rename(saved)
            try:staged.rename(destination)
            except BaseException:
                saved.rename(destination)
                raise
            replaced=True
        executable=target/'.venv/bin/python'
        environment={**os.environ,'PYTHONPATH':str(target/'src'),'PYTHONDONTWRITEBYTECODE':'1'}
        run([str(executable),'-c',
             'from cumulative_agent.repository import Repository; r=Repository("/var/lib/cumulative-agent/agent.sqlite3"); r.close()'],env=environment,check=True)
        run(['systemctl','start','cumulative-agent.service'],check=True)
        check_health()
        installed=digest(runtime_files(destination))
        if installed!=digest(snapshot):raise RuntimeError('Installed files do not match the source snapshot')
        (backup/'deployment.json').write_text(json.dumps({'source':str(source),'files':installed,'health':'ok'},indent=2))
        return backup
    except BaseException:
        run(['systemctl','stop','cumulative-agent.service'],check=False)
        if replaced:
            destination.rename(backup/'failed-runtime')
            saved.rename(destination)
        run(['systemctl','start','cumulative-agent.service'],check=False)
        raise


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--check',action='store_true',help='Compare source and installed files without restarting')
    args=parser.parse_args()
    source=Path(__file__).resolve().parents[1]
    target=Path('/opt/cumulative-agent')
    if args.check:
        expected=digest(runtime_files(source/'src/cumulative_agent'))
        installed=digest(runtime_files(target/'src/cumulative_agent'))
        differences=sorted(name for name in expected.keys()|installed.keys() if expected.get(name)!=installed.get(name))
        print(json.dumps({'runtime_matches':not differences,'different_files':differences},ensure_ascii=False))
        return
    if os.geteuid()!=0:parser.error('Use sudo to update /opt and restart systemd')
    with Path('/var/lib/cumulative-agent/host-deploy.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:parser.error('Another local deployment is running; retry after it finishes')
        backup=redeploy(source,target,Path('/home/ubuntu/backups'))
    print('Cumulative Agent deployed; runtime verified; health=200; backup='+str(backup))


if __name__=='__main__':main()
