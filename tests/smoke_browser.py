"""Opt-in browser acceptance: real API, desktop/mobile, signed Telegram bridge.

Requires development-only Playwright and Chromium, plus loopback sockets.
Provider calls and real Telegram traffic are disabled.
"""
import hashlib
import hmac
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import yaml
from playwright.sync_api import expect, sync_playwright

from cumulative_agent.domain import Project, TaskCreate
from cumulative_agent.repository import Repository
from cumulative_agent.tasks import TaskManager


def open_settings(page):
    page.locator('#open-settings').click()


def open_resources(page):
    open_settings(page)
    page.get_by_role('button', name='Ресурсы', exact=True).click()


def open_tasks(page):
    open_settings(page)
    page.locator('#back-view').click()


def open_new_task(page):
    open_tasks(page)
    page.get_by_role('button',name='Настройки проекта: Другие',exact=True).click()
    page.locator('.resource-dialog').get_by_role('button',name='+ Задача',exact=True).click()


def main():
    root = Path(__file__).resolve().parents[1]
    screenshots = Path(os.environ.get("SCREENSHOTS_PATH", str(root / "docs" / "screenshots")))
    screenshots.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        temporary = Path(directory)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1]
        token = secrets.token_urlsafe(32)
        bot_token = "123456:synthetic-browser-test-token"
        database = str(temporary / "agent.sqlite3")
        config = temporary / "config.yaml"
        config.write_text(yaml.safe_dump({"database": database,
            "providers": {"openrouter": {"balance":4.32,"requests_per_minute":20},"chatgpt_codex":{}},
            "models": [{"id":"example/coding-model","provider":"openrouter","enabled":True,"capabilities":["general","coding"],
                        "input_price":.15,"output_price":.6,"quota_remaining":72000,"quota_limit":100000,
                        "resets_at":(datetime.now(ZoneInfo('UTC'))+timedelta(minutes=45)).isoformat(),"requests_per_minute":10,
                        "tokens_per_minute":20000,"context_size":128000},
                       {"id":"example/free-model","provider":"openrouter","enabled":True,"quota_remaining":None}],
            "limits": {"max_background_backlog": 0,"daily_cost_limit":2,"background_cost_limit":.25}}))
        repo = Repository(database)
        repo.set_setting("paused", True)
        for project in (Project(id="other", name="Другие"), Project(id="resource_search", name="Поиск ресурсов")):
            repo.execute("INSERT INTO projects(id,payload) VALUES(?,?)", (project.id, project.model_dump_json()))
        tasks = TaskManager(repo)
        local_now = datetime.now(ZoneInfo("Europe/Moscow"))
        tasks.create(TaskCreate(title="Проверить job-assistant на баги", description="Проверить обработку ошибок и подготовить отчёт.", priority=30, status="inbox", deadline=(local_now-timedelta(days=1)).replace(hour=18,minute=0,second=0,microsecond=0)))
        tasks.create(TaskCreate(title="Обновить документацию проекта", description="Собрать решения по архитектуре и инструкции запуска.", priority=20, status="inbox", deadline=local_now.replace(hour=18,minute=0,second=0,microsecond=0)))
        tasks.create(TaskCreate(title="Спланировать следующую неделю", priority=10, status="inbox", deadline=(local_now+timedelta(days=1)).replace(hour=18,minute=0,second=0,microsecond=0)))
        tasks.create(TaskCreate(title="Разобрать заметки", description="Личное напоминание: остаётся во входящих.", priority=0, status="inbox"))
        completed = tasks.create(TaskCreate(title="Подключить список задач", status="inbox"))
        tasks.control(completed.id, "complete")
        tasks.create(TaskCreate(title="Отчёт по затратам моделей", type="optimization", handler="usage_review", required_capabilities=[]))
        repo.close()
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None,[str(root/"src"),os.environ.get('PYTHONPATH')])), AGENT_CONFIG=str(config), AGENT_API_TOKEN=token, TELEGRAM_BOT_TOKEN=bot_token, TELEGRAM_OWNER_IDS="123", OPENROUTER_API_KEY="synthetic-resource-test-key")
        env.pop("AGENT_DATABASE", None)
        # Disable the poller while keeping Mini App HMAC verification enabled.
        launcher = temporary / "server.py"
        launcher.write_text("""from cumulative_agent.api import create_app
from cumulative_agent.config import load_settings
from cumulative_agent.service import Service
import uvicorn,httpx
s=load_settings()
async def metadata(request):
    if request.url.path.endswith('/token'):
        return httpx.Response(200,json={'access_token':'synthetic-access','expires_in':3600,'scope':'https://www.googleapis.com/auth/gmail.readonly https://www.googleapis.com/auth/documents.readonly'})
    if request.url.path.endswith('/profile'):return httpx.Response(200,json={'emailAddress':'test@example.test'})
    if '/documents/' in request.url.path:return httpx.Response(200,json={'title':'Документ для проверки','body':{'content':[{'paragraph':{'elements':[{'textRun':{'content':'Содержимое документа для задачи'}}]}}]}})
    if request.url.path.endswith('/key'):return httpx.Response(200,json={'data':{'limit_remaining':4.32,'limit':5}})
    return httpx.Response(200,json={'data':[{'id':m.id,'name':m.id,'pricing':{'prompt':str(m.input_price/1000000),'completion':str(m.output_price/1000000)},'context_length':m.context_size,'top_provider':{'max_completion_tokens':m.max_output_tokens}} for m in s.models]+[{'id':'example/added:free','name':'Added free model','pricing':{'prompt':'0','completion':'0'},'context_length':8192}]})
service=Service(s,client=httpx.AsyncClient(transport=httpx.MockTransport(metadata)))
uvicorn.run(create_app(s,service=service,start_worker=False),host='127.0.0.1',port="""+str(port)+",access_log=False)\n")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{port}"
        with (temporary / "server.log").open("w+") as log:
            process = subprocess.Popen([sys.executable,str(launcher)],cwd=root,env=env,stdout=log,stderr=log)
            try:
                for _ in range(100):
                    try:
                        opener.open(base+"/health",timeout=1).close(); break
                    except (OSError,urllib.error.URLError):
                        if process.poll() is not None: raise RuntimeError("Browser fixture server failed")
                        time.sleep(.05)
                else: raise TimeoutError("Readiness timeout")
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH"),headless=True,args=["--no-sandbox","--disable-dev-shm-usage"])
                    context = browser.new_context(viewport={"width":1440,"height":900},timezone_id="Europe/Moscow",locale="ru-RU")
                    context.route("https://telegram.org/**",lambda route: route.fulfill(status=200,content_type="text/javascript",body=""))
                    page = context.new_page()
                    errors = []
                    page.on("pageerror",lambda error: errors.append(str(error)))
                    page.goto(base+"/app")
                    page.get_by_label("Токен доступа",exact=True).fill(token)
                    page.get_by_role("button",name="Открыть задачи",exact=True).click()
                    expect(page.locator("#workspace")).to_be_visible()
                    page.locator('.task-project[data-project-id=other] .project-toggle[aria-expanded=false]').click()
                    expect(page.locator(".task-card")).to_have_count(5)
                    expect(page.locator(".task-title").first).to_have_text("Проверить job-assistant на баги")
                    page.screenshot(path=str(screenshots/"tasks-desktop.png"),full_page=True)
                    monitor=context.new_page();monitor.on('pageerror',lambda error: errors.append(str(error)))
                    monitor.goto(base+'/dashboard')
                    expect(monitor.get_by_role('heading',name='Мониторинг')).to_be_visible()
                    monitor.get_by_label('API-токен').fill(token)
                    monitor.get_by_role('button',name='Подключиться').click()
                    expect(monitor.locator('#state')).to_contain_text('Обновлено:')
                    monitor.screenshot(path=str(screenshots/'monitor-desktop.png'),full_page=True)
                    monitor.close()
                    open_resources(page)
                    expect(page.get_by_role('heading',name='Ресурсы',exact=True)).to_be_visible()
                    expect(page.locator('[data-model-id="example/coding-model"]')).to_contain_text('coding-model')
                    expect(page.locator('[data-model-id="example/free-model"]')).to_contain_text('бесплатно')
                    expect(page.locator('[data-model-settings]')).to_have_count(0)
                    page.locator('[data-model-id="example/coding-model"]').click()
                    expect(page.locator('.resource-dialog')).to_be_visible()
                    expect(page.get_by_label('Максимальный ответ, токенов',exact=True)).to_have_value('2048')
                    page.locator('.resource-dialog').get_by_text('Квоты и возможности',exact=True).click()
                    expect(page.get_by_label('Остаток квоты — пусто: неизвестен',exact=True)).to_have_value('72000')
                    page.get_by_role('button',name='Закрыть настройки',exact=True).click()
                    expect(page.locator('#add-task')).not_to_be_visible()
                    expect(page.locator('#task-panel')).not_to_be_visible()
                    assert 'synthetic-resource-test-key' not in page.locator('#workspace').inner_text()
                    assert page.locator('.compact-model-row[data-model-id]').count()==2
                    page.evaluate('window.scrollTo(0,0)')
                    page.screenshot(path=str(screenshots/'resources-desktop.png'),full_page=True)
                    page.get_by_role('button',name='Обновить',exact=True).click()
                    expect(page.locator('#resources-status')).to_be_empty()
                    expect(page.locator('.resource-dialog')).to_have_count(0)
                    open_tasks(page)
                    expect(page.locator('.task-card')).to_have_count(5)
                    open_new_task(page)
                    page.get_by_label("Что нужно сделать?",exact=True).fill("Моя новая задача")
                    page.get_by_label("Детали",exact=False).fill("Контекст <img src=x onerror=alert(1)> остаётся текстом.")
                    page.locator('#advanced-task-settings summary').click()
                    page.get_by_label("Приоритет",exact=True).select_option("20")
                    page.locator('#task-deadline').fill("2026-10-05T15:45")
                    page.locator('#task-ai').uncheck()
                    page.get_by_role("button",name="Создать задачу",exact=True).click()
                    expect(page.locator("#editor")).not_to_be_visible()
                    open_tasks(page)
                    expect(page.get_by_role("button",name="Открыть задачу: Моя новая задача",exact=True)).to_be_visible()
                    request = urllib.request.Request(base+"/api/task-list?search="+urllib.parse.quote("Моя новая задача"),headers={"Authorization":"Bearer "+token})
                    with opener.open(request) as response: created = json.load(response)["items"][0]
                    assert created["priority"] == 20 and created["status"] == "inbox"
                    assert datetime.fromisoformat(created["deadline"]).astimezone(ZoneInfo("UTC")).hour == 12
                    page.get_by_role("button",name="Открыть задачу: Моя новая задача",exact=True).click()
                    page.locator('#show-task-details').click()
                    expect(page.locator("#editor")).to_be_visible()
                    page.get_by_label("Приоритет",exact=True).select_option("custom")
                    page.get_by_label("Числовой приоритет",exact=True).fill("77")
                    page.get_by_role("button",name="Без срока",exact=True).click()
                    page.get_by_role("button",name="Сохранить",exact=True).click()
                    expect(page.locator(".task-title").first).to_have_text("Моя новая задача")
                    page.get_by_role("button",name="Отметить выполненной: Моя новая задача",exact=True).click()
                    expect(page.locator('.task-card.completed').filter(has_text="Моя новая задача")).to_be_visible()
                    # Hidden task filters were removed; lifecycle checks use the same API.
                    request=urllib.request.Request(base+'/api/tasks/'+created['id']+'/control',
                        data=json.dumps({'action':'reopen'}).encode(),
                        headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'},method='POST')
                    with opener.open(request) as response: assert json.load(response)['status']=='inbox'
                    open_tasks(page)
                    expect(page.locator('.task-card')).to_have_count(6)
                    assert page.locator("#workspace img").count() == 0
                    # An older save response must not close a newly opened draft.
                    page.get_by_role("button",name="Открыть задачу: Моя новая задача",exact=True).click()
                    page.locator('#show-task-details').click()
                    page.locator("#task-description").fill("Настроить сроки и порядок выполнения задач.")
                    held = []
                    def hold_save(route):
                        if route.request.method == "PATCH":
                            held.append((route, route.fetch()))
                        else:
                            route.continue_()
                    task_url = base+"/api/tasks/"+created["id"]
                    page.route(task_url,hold_save)
                    page.get_by_role("button",name="Сохранить",exact=True).click()
                    for _ in range(100):
                        if held: break
                        page.wait_for_timeout(20)
                    assert held
                    page.get_by_role("button",name="Закрыть",exact=True).click()
                    open_new_task(page)
                    page.get_by_label("Что нужно сделать?",exact=True).fill("Не потерять новый черновик")
                    held[0][0].fulfill(response=held[0][1])
                    expect(page.locator("#toast")).to_have_text("Задача сохранена")
                    expect(page.locator("#editor")).to_be_visible()
                    expect(page.get_by_label("Что нужно сделать?",exact=True)).to_have_value("Не потерять новый черновик")
                    page.unroute(task_url,hold_save)
                    page.get_by_role("button",name="Закрыть",exact=True).click()
                    fields={"auth_date":str(int(time.time())),"user":json.dumps({"id":123,"first_name":"Test"}),"query_id":"browser-test"}
                    secret=hmac.new(b"WebAppData",bot_token.encode(),hashlib.sha256).digest()
                    fields["hash"]=hmac.new(secret,"\n".join(f"{k}={v}" for k,v in sorted(fields.items())).encode(),hashlib.sha256).hexdigest()
                    bridge="window.Telegram={WebApp:{initData:"+json.dumps(urlencode(fields))+",colorScheme:'light',isFullscreen:true,isVersionAtLeast(v){return v==='7.7'||v==='8.0'},disableVerticalSwipes(){this.swipesDisabled=true},ready(){},expand(){this.expanded=true},exitFullscreen(){this.exitRequested=true;this.isFullscreen=false;this.events?.fullscreenChanged?.()},onEvent(event,fn){(this.events??={})[event]=fn},BackButton:{onClick(fn){this.handler=fn},show(){this.visible=true},hide(){this.visible=false}}}};"
                    mobile=browser.new_context(viewport={"width":390,"height":844},timezone_id="Europe/Moscow",locale="ru-RU",is_mobile=True,has_touch=True)
                    mobile.route("https://telegram.org/**",lambda route: route.fulfill(status=200,content_type="text/javascript",body=bridge))
                    phone=mobile.new_page(); phone.on("pageerror",lambda error: errors.append(str(error)))
                    phone.goto(base+"/app")
                    expect(phone.locator("#workspace")).to_be_visible()
                    phone.locator('.task-project[data-project-id=other] .project-toggle[aria-expanded=false]').click()
                    expect(phone.locator(".task-card")).to_have_count(6)
                    assert phone.evaluate("window.Telegram.WebApp.swipesDisabled")
                    assert phone.evaluate("window.Telegram.WebApp.expanded && window.Telegram.WebApp.exitRequested && !window.Telegram.WebApp.isFullscreen")
                    assert phone.locator('.sidebar').count()==0
                    assert phone.evaluate("document.body.classList.contains('telegram-webapp')")
                    assert phone.evaluate("(() => { const list=document.querySelector('#task-list'),scroll=document.querySelector('.main-content'),filler=document.createElement('div');filler.style.height='1200px';list.append(filler);scroll.scrollTop=scroll.scrollHeight;const works=scroll.scrollTop>0&&window.scrollY===0;filler.remove();scroll.scrollTop=0;return works;})()")
                    assert phone.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                    assert phone.locator('[data-view="resources"]').count()==0
                    expect(phone.locator('#open-settings')).to_be_visible()
                    phone.screenshot(path=str(screenshots/"tasks-mobile.png"),full_page=True)
                    open_resources(phone)
                    expect(phone.locator('#resource-panel')).to_be_visible()
                    expect(phone.locator('[data-model-id="example/coding-model"]')).to_be_visible()
                    assert phone.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                    phone.evaluate('window.scrollTo(0,0)')
                    phone.screenshot(path=str(screenshots/'resources-mobile.png'),full_page=True)
                    open_tasks(phone)
                    expect(phone.locator('#task-panel')).to_be_visible()
                    open_new_task(phone)
                    assert phone.evaluate("window.Telegram.WebApp.BackButton.visible")
                    phone.evaluate("window.Telegram.WebApp.BackButton.handler()")
                    expect(phone.locator("#editor")).not_to_be_visible()
                    open_new_task(phone)
                    phone.get_by_label("Что нужно сделать?",exact=True).fill("Новое напоминание")
                    phone.locator('#advanced-task-settings summary').click()
                    phone.get_by_label("Приоритет",exact=True).select_option("30")
                    phone.locator('#task-ai').uncheck()
                    expect(phone.locator('#task-agent-options')).not_to_be_visible()
                    phone.get_by_role("button",name="Завтра",exact=True).click()
                    phone.get_by_label('Повторять',exact=True).select_option('daily')
                    phone.get_by_label('Напомнить до срока',exact=True).select_option('60')
                    phone.screenshot(path=str(screenshots/"task-editor-mobile.png"),full_page=True)
                    assert phone.locator("#editor").bounding_box()["width"] == 390
                    phone.get_by_role("button",name="Создать задачу",exact=True).click()
                    expect(phone.locator("#editor")).not_to_be_visible()
                    open_tasks(phone)
                    expect(phone.get_by_role("button",name="Открыть задачу: Новое напоминание",exact=True)).to_be_visible()
                    request=urllib.request.Request(base+'/api/task-list?search='+urllib.parse.quote('Новое напоминание'),headers={'Authorization':'Bearer '+token})
                    with opener.open(request) as response: reminder=json.load(response)['items'][0]
                    assert reminder['recurrence']=='daily' and reminder['task_timezone']=='Europe/Moscow' and reminder['notify_before_minutes']==60
                    phone.get_by_role('button',name='Открыть задачу: Новое напоминание',exact=True).click()
                    phone.locator('#show-task-details').click()
                    expect(phone.get_by_text('История задачи',exact=True)).to_be_visible()
                    phone.get_by_role('button',name='Отменить выполнение',exact=True).click()
                    request=urllib.request.Request(base+'/api/tasks/'+reminder['id']+'/control',
                        data=json.dumps({'action':'retry'}).encode(),
                        headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'},method='POST')
                    with opener.open(request) as response: retried=json.load(response)
                    assert retried['status']=='inbox' and retried['execution_mode']=='human'
                    open_tasks(phone)
                    expect(phone.locator('.task-card[data-task-id="'+retried['id']+'"] .task-content')).to_be_visible()
                    phone.evaluate("window.Telegram.WebApp.colorScheme='dark';window.Telegram.WebApp.events.themeChanged()")
                    expect(phone.locator("body")).to_have_attribute("data-theme","dark")
                    phone.set_viewport_size({"width":320,"height":720})
                    assert phone.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                    open_resources(phone)
                    expect(phone.locator('[data-model-id="example/coding-model"]')).to_be_visible()
                    assert phone.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                    expect(phone.locator('#toast')).to_be_hidden()
                    phone.evaluate('window.scrollTo(0,0)')
                    phone.screenshot(path=str(screenshots/'resources-dark-mobile.png'),full_page=True)
                    open_settings(phone)
                    expect(phone.get_by_role('heading',name='Настройки',exact=True)).to_be_visible()
                    phone.locator('[data-connection-id="openrouter"]').click()
                    phone.get_by_role('button',name='Проверить OpenRouter',exact=True).click()
                    expect(phone.locator('#toast')).to_have_text('Проверка OpenRouter поставлена в очередь')
                    phone.get_by_role('button',name='Закрыть настройки',exact=True).click()
                    phone.get_by_label('Тема приложения').get_by_text('Светлая').click()
                    expect(phone.locator('body')).to_have_attribute('data-theme','light')
                    phone.get_by_label('Тема приложения').get_by_text('Терминал').click()
                    expect(phone.locator('body')).to_have_attribute('data-theme','dark')
                    open_resources(phone)
                    phone.get_by_role('tab',name='Лимиты',exact=True).click()
                    expect(phone.locator('#toast')).to_be_hidden()
                    phone.screenshot(path=str(screenshots/'limits-mobile.png'),full_page=True)
                    phone.locator('.main-content').evaluate('(node)=>node.scrollTop=420')
                    phone.screenshot(path=str(screenshots/'limits-lower-mobile.png'),full_page=True)
                    phone.locator('.main-content').evaluate('(node)=>node.scrollTop=0')
                    # New resource controls apply immediately through the real API.
                    phone.get_by_label('Расходы за день, $',exact=True).fill('0')
                    phone.get_by_label('Доля Plus для агента, %',exact=True).fill('15')
                    phone.get_by_label('Ежедневный автовыбор бесплатной модели',exact=True).check()
                    phone.get_by_role('button',name='Сохранить лимиты',exact=True).click()
                    expect(phone.locator('#toast')).to_have_text('Лимиты сохранены')
                    expect(phone.get_by_label('Доля Plus для агента, %',exact=True)).to_have_value('15')
                    expect(phone.get_by_label('Ежедневный автовыбор бесплатной модели',exact=True)).to_be_checked()
                    phone.get_by_role('tab',name='Модели',exact=True).click()
                    phone.locator('[data-model-id="example/free-model"]').click()
                    controls=phone.locator('[data-model-settings="example/free-model"]')
                    phone.screenshot(path=str(screenshots/'model-editor-mobile.png'),full_page=True)
                    controls.get_by_label('Максимальный ответ, токенов',exact=True).fill('512')
                    controls.get_by_role('button',name='Сохранить лимиты',exact=True).click()
                    expect(phone.locator('#toast')).to_have_text('Лимиты модели сохранены')
                    expect(controls.get_by_label('Максимальный ответ, токенов',exact=True)).to_have_value('512')
                    toggle=phone.get_by_role('switch',name='Использовать example/free-model',exact=True)
                    toggle.click()
                    expect(toggle).to_have_attribute('aria-checked','false')
                    toggle.click()
                    expect(toggle).to_have_attribute('aria-checked','true')
                    phone.get_by_role('button',name='Закрыть настройки',exact=True).click()
                    phone.get_by_role('button',name='+ Добавить модель',exact=True).click()
                    phone.get_by_label('Найти модель',exact=True).fill('example/added')
                    phone.get_by_role('button',name='Добавить выбранную модель',exact=True).click()
                    expect(phone.locator('#toast')).to_have_text('Модель добавлена выключенной')
                    expect(phone.locator('[data-model-settings="example/added:free"]')).to_be_visible()
                    expect(phone.get_by_role('switch',name='Использовать example/added:free',exact=True)).to_have_attribute('aria-checked','false')
                    phone.get_by_role('button',name='Удалить модель',exact=True).click()
                    expect(phone.locator('[data-model-id="example/added:free"]')).to_have_count(0)
                    expect(phone.locator('.resource-dialog')).to_have_count(0)
                    open_settings(phone)
                    phone.locator('[data-connection-id="google"]').click()
                    # Google OAuth credentials stay out of the response and DOM after save.
                    phone.get_by_label('Google Client ID',exact=True).fill('synthetic-client-id')
                    phone.get_by_label('Google Client Secret',exact=True).fill('synthetic-client-secret')
                    phone.get_by_label('Google Refresh Token',exact=True).fill('synthetic-refresh-token')
                    phone.get_by_role('button',name='Проверить и подключить Google',exact=True).click()
                    expect(phone.locator('#toast')).to_have_text('Google подключён')
                    expect(phone.get_by_label('Google Client Secret',exact=True)).to_have_value('')
                    expect(phone.get_by_label('Google Refresh Token',exact=True)).to_have_value('')
                    phone.get_by_label('Ссылка или ID Google Doc',exact=True).fill('https://docs.google.com/document/d/doc12345/edit')
                    phone.get_by_role('button',name='Прочитать документ',exact=True).click()
                    expect(phone.locator('.integration-preview')).to_contain_text('Содержимое документа для задачи')
                    phone.get_by_role('button',name='Создать задачу с этим текстом',exact=True).click()
                    expect(phone.get_by_label('Что нужно сделать?',exact=True)).to_have_value('Разобрать: Документ для проверки')
                    phone.get_by_role('button',name='Создать задачу',exact=True).click()
                    expect(phone.locator('#editor')).not_to_be_visible()
                    open_tasks(phone)
                    phone.get_by_role('button',name='Открыть задачу: Разобрать: Документ для проверки',exact=True).click()
                    phone.locator('#show-task-details').click()
                    phone.get_by_role('button',name='+ Подзадача',exact=True).click()
                    expect(phone.locator('#parent-task-note')).to_contain_text('Документ для проверки')
                    phone.get_by_label('Что нужно сделать?',exact=True).fill('Дочерняя задача из карточки')
                    phone.locator('#task-ai').uncheck()
                    phone.get_by_role('button',name='Создать задачу',exact=True).click()
                    phone.get_by_role('button',name='Открыть задачу: Разобрать: Документ для проверки',exact=True).click()
                    phone.locator('#show-task-details').click()
                    expect(phone.locator('#subtasks-list')).to_contain_text('Дочерняя задача из карточки')
                    phone.get_by_role('button',name='Чат задачи',exact=True).click()
                    phone.get_by_label('Обсудить задачу',exact=True).fill('Сохранённое уточнение')
                    phone.get_by_role('button',name='Добавить к описанию',exact=True).click()
                    expect(phone.locator('#toast')).to_have_text('Уточнение сохранено')
                    expect(phone.locator('#chat-messages')).to_contain_text('Сохранённое уточнение')
                    phone.get_by_label('Обсудить задачу',exact=True).fill('Перепиши результат короче')
                    phone.get_by_role('button',name='Обсудить с Luna',exact=True).click()
                    expect(phone.locator('#toast')).to_have_text('Luna отвечает в чате')
                    expect(phone.locator('#chat-messages')).to_contain_text('Перепиши результат короче')
                    expect(phone.locator('#chat-messages')).to_contain_text('в очереди')
                    phone.get_by_label('Обсудить задачу',exact=True).fill('Подзадача из чата')
                    phone.get_by_role('button',name='Создать подзадачу',exact=True).click()
                    expect(phone.get_by_label('Что нужно сделать?',exact=True)).to_have_value('Подзадача из чата')
                    phone.get_by_role('button',name='Создать задачу',exact=True).click()
                    expect(phone.locator('#editor')).not_to_be_visible()
                    assert not errors, errors
                    browser.close()
            finally:
                process.terminate()
                try: process.wait(timeout=10)
                except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=5)
                assert process.returncode in (0,-signal.SIGTERM)
        print(json.dumps({"desktop":"passed","mobile":"passed","resources":"passed","telegram_signed_login":"passed","create_edit_complete_reopen":"passed","cancel_retry_recurrence_history":"passed","resource_sync_queue":"passed","late_save_draft":"passed","telegram_back_button":"passed","dark_theme":"passed","timezone":"Europe/Moscow","javascript_errors":0,"screenshots":str(screenshots)}))


if __name__ == "__main__":
    main()
