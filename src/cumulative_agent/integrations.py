"""Explicit owner connections. Credentials stay encrypted on the server."""
import asyncio
import base64
import json
import os
import re
import time
from urllib.parse import quote
from pathlib import Path

import httpx
from cryptography.fernet import Fernet

from .domain import now


class SecretStore:
    def __init__(self,repo,database):
        self.repo=repo
        if database==':memory:':key=Fernet.generate_key()
        else:
            path=Path(database).parent/'integration.key'
            path.parent.mkdir(parents=True,exist_ok=True)
            try:
                fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            except FileExistsError:pass
            else:
                with os.fdopen(fd,'wb') as stream:stream.write(Fernet.generate_key())
            key=path.read_bytes()
        self.cipher=Fernet(key)

    def get(self,identifier):
        row=self.repo.one('SELECT payload FROM integration_secrets WHERE id=?',(identifier,))
        return json.loads(self.cipher.decrypt(row['payload'].encode())) if row else None

    def set(self,identifier,data):
        payload=self.cipher.encrypt(json.dumps(data).encode()).decode()
        self.repo.execute('INSERT INTO integration_secrets VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',(identifier,payload))

    def delete(self,identifier):self.repo.execute('DELETE FROM integration_secrets WHERE id=?',(identifier,))


class Integrations:
    SCOPES={'gmail':'https://www.googleapis.com/auth/gmail.readonly','docs':'https://www.googleapis.com/auth/documents.readonly'}

    def __init__(self,repo,settings,client):
        self.repo,self.settings,self.client=repo,settings,client
        self.secrets=SecretStore(repo,settings.database)
        self.token=None;self.expires=0;self.lock=asyncio.Lock()

    def snapshot(self):
        meta=self.repo.get_setting('google_connection',{})
        return {'google':{'connected':bool(self.secrets.get('google')),'services':meta.get('services',[]),'verified_at':meta.get('verified_at'),
            'access':'read_only','method':'oauth_refresh_token','scopes':self.SCOPES,
            'setup_url':'https://developers.google.com/oauthplayground/',
            'redirect_uri':'https://developers.google.com/oauthplayground'},
            'openrouter':{'connected':bool(self.settings.openrouter_api_key)},
            'github':{'connected':bool(self.secrets.get('github')),'login':self.repo.get_setting('github_login'),
                      'verified_at':self.repo.get_setting('github_verified_at')},
            'supported':['google','openrouter','github']}

    async def connect_github(self, token):
        headers={'Authorization':'Bearer '+token,'Accept':'application/vnd.github+json','X-GitHub-Api-Version':'2026-03-10'}
        user=await self.request('GET','https://api.github.com/user',headers=headers)
        if not isinstance(user,dict) or not isinstance(user.get('login'),str):raise ValueError('GitHub не подтвердил токен')
        # Confirm repository visibility before retaining the credential.
        await self.request('GET','https://api.github.com/user/repos',headers=headers,params={'per_page':1})
        with self.repo.transaction():
            self.secrets.set('github',{'token':token})
            self.repo.set_setting('github_login',user['login'])
            self.repo.set_setting('github_verified_at',now())
        self.repo.event('integration_connected',provider='github')
        return self.snapshot()['github']

    def disconnect_github(self):
        with self.repo.transaction():
            self.secrets.delete('github')
            self.repo.set_setting('github_login',None)
            self.repo.set_setting('github_verified_at',None)
        self.repo.event('integration_disconnected',provider='github')

    async def github_repositories(self):
        saved=self.secrets.get('github')
        if not saved:raise ValueError('Сначала подключите GitHub в настройках')
        headers={'Authorization':'Bearer '+saved['token'],'Accept':'application/vnd.github+json','X-GitHub-Api-Version':'2026-03-10'}
        repos=[]
        for page in range(1,6):
            result=await self.request('GET','https://api.github.com/user/repos',headers=headers,
                                      params={'per_page':100,'page':page,'sort':'pushed','affiliation':'owner,collaborator,organization_member'})
            if not isinstance(result,list):raise ValueError('GitHub вернул некорректный список репозиториев')
            for repo in result:
                if isinstance(repo,dict) and isinstance(repo.get('full_name'),str):
                    repos.append({'full_name':repo['full_name'],'url':repo.get('html_url'),
                                  'description':(repo.get('description') or '')[:500],
                                  'pushed_at':repo.get('pushed_at'),
                                  'default_branch':repo.get('default_branch'),
                                  'can_push':bool(repo.get('permissions',{}).get('push'))})
            if len(result)<100:break
        return repos

    async def github_head(self,project):
        from .project_catalog import github_slug
        slug=github_slug(project.git_repo)
        if not slug:raise ValueError('Нужен GitHub-репозиторий проекта')
        saved=self.secrets.get('github')
        if not saved:raise ValueError('Подключите GitHub в настройках')
        headers={'Authorization':'Bearer '+saved['token'],'Accept':'application/vnd.github+json','X-GitHub-Api-Version':'2026-03-10'}
        if project.git_default_branch:
            result=await self.request('GET',f'https://api.github.com/repos/{slug}/commits/{quote(project.git_default_branch,safe="")}',headers=headers)
            sha=result.get('sha') if isinstance(result,dict) else None
        else:
            result=await self.request('GET',f'https://api.github.com/repos/{slug}/commits',headers=headers,params={'per_page':1})
            sha=result[0].get('sha') if isinstance(result,list) and result and isinstance(result[0],dict) else None
        if not isinstance(sha,str) or not re.fullmatch(r'[0-9a-f]{40}',sha):raise ValueError('GitHub не вернул текущий коммит')
        self.repo.set_setting('github_head:'+project.id,sha)
        return sha

    async def github_changes(self,project,anchor,head):
        from .project_catalog import github_slug
        slug=github_slug(project.git_repo)
        if not slug or not re.fullmatch(r'[0-9a-f]{40}',anchor) or not re.fullmatch(r'[0-9a-f]{40}',head):
            raise ValueError('Некорректная ссылка или коммит GitHub')
        saved=self.secrets.get('github')
        if not saved:raise ValueError('Подключите GitHub в настройках')
        headers={'Authorization':'Bearer '+saved['token'],'Accept':'application/vnd.github+json','X-GitHub-Api-Version':'2026-03-10'}
        result=await self.request('GET',f'https://api.github.com/repos/{slug}/compare/{anchor}...{head}',headers=headers)
        count=result.get('ahead_by') if isinstance(result,dict) else None
        if not isinstance(count,int) or count<0:raise ValueError('GitHub не вернул число изменений')
        return count

    def github_recurrences_due(self,projects):
        if not self.secrets.get('github'):return False
        rows=self.repo.all("SELECT payload FROM tasks WHERE status IN ('ready','blocked') AND json_extract(payload,'$.recurrence')='project_changes'")
        for row in rows:
            task=json.loads(row['payload']);project=projects.get(task.get('project'))
            if project and not project.path and time.time()-self.repo.get_setting('github_change_checked:'+project.id,0)>=900:
                return True
        return False

    async def refresh_github_recurrences(self,projects):
        rows=self.repo.all("SELECT payload FROM tasks WHERE status IN ('ready','blocked') AND json_extract(payload,'$.recurrence')='project_changes'")
        groups={}
        for row in rows:
            task=json.loads(row['payload']);project=projects.get(task.get('project'))
            if project and not project.path and task.get('recurrence_anchor_sha'):
                groups.setdefault(project.id,[]).append(task)
        for project_id,tasks in groups.items():
            if time.time()-self.repo.get_setting('github_change_checked:'+project_id,0)<900:continue
            self.repo.set_setting('github_change_checked:'+project_id,time.time())
            project=projects.get(project_id)
            try:
                head=await self.github_head(project)
                for task in tasks:
                    count=await self.github_changes(project,task['recurrence_anchor_sha'],head)
                    self.repo.set_setting('github_change_count:'+task['id'],count)
            except ValueError:
                self.repo.event('github_recurrence_refresh_failed',project_id=project_id)

    async def request(self,method,url,**kwargs):
        try:
            response=await self.client.request(method,url,timeout=20,**kwargs)
            if response.status_code>=400:
                raise ValueError(f'Сервис вернул HTTP {response.status_code}. Проверьте разрешения, включённые API и подключение.')
            return response.json()
        except (httpx.HTTPError,KeyError,json.JSONDecodeError):
            raise ValueError('Сервис временно недоступен или вернул некорректный ответ') from None

    async def refresh(self,data):
        result=await self.request('POST','https://oauth2.googleapis.com/token',data={
            'client_id':data['client_id'],'client_secret':data['client_secret'],
            'refresh_token':data['refresh_token'],'grant_type':'refresh_token'})
        if not isinstance(result.get('access_token'),str):raise ValueError('Google не выдал токен доступа')
        return result

    async def connect_google(self,client_id,client_secret,refresh_token,services):
        if not services or not set(services)<=set(self.SCOPES):raise ValueError('Выберите Gmail и/или Google Docs')
        data={'client_id':client_id,'client_secret':client_secret,'refresh_token':refresh_token}
        result=await self.refresh(data)
        headers={'Authorization':'Bearer '+result['access_token']}
        if 'gmail' in services:
            await self.request('GET','https://gmail.googleapis.com/gmail/v1/users/me/profile',headers=headers)
        if 'docs' in services:
            granted=set(result.get('scope','').split())
            if self.SCOPES['docs'] not in granted:
                # Require the requested read permission rather than assuming an
                # unverified token has access to documents.
                raise ValueError('Выдайте Google Docs scope documents.readonly в OAuth Playground')
        async with self.lock:
            with self.repo.transaction():
                self.secrets.set('google',data)
                self.repo.set_setting('google_connection',{'services':sorted(set(services)),'verified_at':now()})
            self.token=result['access_token'];self.expires=time.time()+float(result.get('expires_in',3600))-60
        self.repo.event('integration_connected',provider='google',services=services)
        return self.snapshot()

    async def access_token(self,service):
        async with self.lock:
            data=self.secrets.get('google')
            if not data or service not in self.repo.get_setting('google_connection',{}).get('services',[]):
                raise ValueError('Этот сервис Google не подключён')
            if not self.token or time.time()>=self.expires:
                result=await self.refresh(data)
                self.token=result['access_token'];self.expires=time.time()+float(result.get('expires_in',3600))-60
            return self.token

    def disconnect_google(self):
        with self.repo.transaction():
            self.secrets.delete('google');self.repo.set_setting('google_connection',{})
        self.token=None;self.expires=0
        self.repo.event('integration_disconnected',provider='google')

    async def gmail(self,query):
        token=await self.access_token('gmail');headers={'Authorization':'Bearer '+token}
        listing=await self.request('GET','https://gmail.googleapis.com/gmail/v1/users/me/messages',params={'q':query,'maxResults':5},headers=headers)
        messages=[]
        for row in listing.get('messages',[]):
            if not re.fullmatch(r'[a-zA-Z0-9_-]+',row.get('id','')):continue
            data=await self.request('GET','https://gmail.googleapis.com/gmail/v1/users/me/messages/'+row['id'],params={'format':'full'},headers=headers)
            fields={h['name'].lower():h['value'] for h in data.get('payload',{}).get('headers',[])}
            text=[]
            def walk(part,output):
                encoded=part.get('body',{}).get('data')
                if part.get('mimeType')=='text/plain' and encoded:
                    try:output.append(base64.urlsafe_b64decode(encoded+'='*(-len(encoded)%4)).decode(errors='replace'))
                    except (ValueError,TypeError):pass
                for child in part.get('parts',[]):walk(child,output)
            walk(data.get('payload',{}),text)
            messages.append({'id':row['id'],'subject':fields.get('subject','Без темы'),'from':fields.get('from',''),
                'text':('\n'.join(text) or data.get('snippet',''))[:8000]})
        return {'messages':messages,'result_limit':5}

    async def document(self,identifier):
        if not re.fullmatch(r'[a-zA-Z0-9_-]{5,200}',identifier):raise ValueError('Нужен ID документа из ссылки Google Docs')
        token=await self.access_token('docs')
        data=await self.request('GET','https://docs.googleapis.com/v1/documents/'+identifier,params={'includeTabsContent':'true'},headers={'Authorization':'Bearer '+token})
        text=[]
        def walk(value):
            if isinstance(value,dict):
                if 'textRun' in value:text.append(value['textRun'].get('content',''))
                for key,child in value.items():
                    if key!='textRun':walk(child)
            elif isinstance(value,list):
                for child in value:walk(child)
        walk(data.get('tabs') or data.get('body',{}))
        return {'id':identifier,'title':data.get('title','Документ'),'text':'\n'.join(text)[:20000]}
