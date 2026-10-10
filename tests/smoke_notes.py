"""Opt-in browser checks for the blank task canvas and compact project list.

Uses an isolated in-memory API, synthetic login and no model or Telegram traffic.
Requires development-only Playwright and Chromium.
"""
import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from cumulative_agent.domain import Project, TaskCreate, TaskPatch
from cumulative_agent.api import create_app
from cumulative_agent.service import Service
from test_system import MockProvider, settings


def main():
    root = Path(__file__).resolve().parents[1] / 'src/cumulative_agent/web'
    cfg = settings(project_roots=[])
    service = Service(cfg, providers={'mock': MockProvider()})
    service.projects.register(Project(id='empty', name='Пустой проект', git_repo='https://github.com/example/empty'))
    completed=service.tasks.create(TaskCreate(title='Готовый отчёт',project='other'))
    async def finish_fixture():
        selection=service.scheduler.next();run=service.worker.claim(selection);await service.worker.execute(selection,run)
    asyncio.run(finish_fixture())
    service.tasks.create(TaskCreate(title='Ежедневная проверка',status='inbox',project='other',deadline='2026-10-20T12:00:00Z',recurrence='daily'))
    errors, posts = [], []
    lose_response = False
    with TestClient(create_app(cfg, service, start_worker=False)) as client, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH'), headless=True,
                                    args=['--no-sandbox', '--disable-dev-shm-usage'])
        for width in (1280, 390, 320):
            context = browser.new_context(viewport={'width': width, 'height': 844},
                                          is_mobile=width < 680, has_touch=width < 680)
            page = context.new_page()
            page.on('pageerror', lambda error: (errors.append(str(error)), print('JavaScript error:', error, flush=True)))

            def route_request(route):
                nonlocal lose_response
                request = route.request
                url = urlsplit(request.url)
                if url.hostname == 'telegram.org':
                    route.fulfill(status=200, content_type='text/javascript', body='')
                elif url.path.startswith('/api/'):
                    response = client.request(request.method, url.path + ('?' + url.query if url.query else ''),
                                              headers={'Authorization': request.headers.get('authorization', ''), 'Content-Type': 'application/json'},
                                              content=request.post_data)
                    if response.status_code >= 400: print('API error:', url.path, response.status_code, response.text, flush=True)
                    if url.path == '/api/tasks' and request.method == 'POST':
                        posts.append(json.loads(request.post_data))
                        if lose_response:
                            lose_response = False
                            route.fulfill(status=503, json={'detail': 'Ошибка соединения для проверки'})
                            return
                    route.fulfill(status=response.status_code, content_type='application/json', body=response.content)
                elif url.path.startswith('/app/assets/'):
                    file = root / Path(url.path).name
                    mime = 'text/css' if file.suffix == '.css' else 'text/javascript'
                    route.fulfill(status=200, content_type=mime, body=file.read_bytes())
                else:
                    route.fulfill(status=200, content_type='text/html', body=(root / 'index.html').read_bytes())

            context.route('**/*', route_request)
            page.goto('https://app.test/app')
            page.get_by_label('Токен доступа', exact=True).fill(cfg.api_token)
            page.get_by_role('button', name='Открыть задачи', exact=True).click()
            expect(page.locator('#workspace')).to_be_visible()
            expect(page.locator('.page-header')).to_be_hidden()
            expect(page.locator('#views')).to_have_count(0)
            expect(page.locator('.sidebar')).to_have_count(0)
            expect(page.locator('#open-settings')).to_be_visible()
            expect(page.locator('body')).to_have_attribute('data-theme','dark')
            assert 'monospace' in page.locator('body').evaluate('(el)=>getComputedStyle(el).fontFamily')
            gear=page.locator('#open-settings').bounding_box()
            assert gear['x']+gear['width']>width*.75 and gear['y']<50
            expect(page.locator('#views [data-view=projects]')).to_have_count(0)
            expect(page.locator('#views [data-view=chat]')).to_have_count(0)
            # A blank-canvas tap starts a personal reminder in the default list.
            canvas=page.locator('.main-content').bounding_box();blank_x=canvas['x']+canvas['width']-10
            page.mouse.click(blank_x,740)
            default=page.locator('.task-project[data-project-id=other]')
            expect(default.locator('.project-draft')).to_be_focused()
            default.locator('.project-draft').fill('Тап по экрану '+str(width))
            default.locator('.project-draft').press('Enter')
            expect(default.locator('.task-title').filter(has_text='Тап по экрану '+str(width))).to_be_visible()
            default.locator('.project-toggle').click()
            group=page.locator('.task-project[data-project-id=empty]')
            toggle=group.locator('.project-toggle');toggle.click()
            expect(toggle).to_have_attribute('aria-expanded','true')
            draft=group.locator('.project-draft')
            expect(draft).to_be_visible()
            page.mouse.click(blank_x,740)
            expect(draft).to_be_focused()
            draft.evaluate('el=>el.blur()')
            page.mouse.move(blank_x,740);page.mouse.down();page.mouse.move(blank_x-30,725);page.mouse.up()
            expect(draft).not_to_be_focused()
            if width==1280:expect(group.locator('.task-card')).to_have_count(0)
            draft.fill('Задача '+str(width)+'\nДетали <img src=x onerror=alert(1)>')
            if width==390:lose_response=True
            if width==320:group.locator('.draft-save').click()
            else:draft.press('Enter')
            if width==390:
                expect(page.locator('#toast')).to_contain_text('Ошибка соединения')
                expect(draft).not_to_have_value('');draft.press('Enter')
                expect(group.locator('.task-title').filter(has_text='Задача 390')).to_have_count(1)
                assert posts[-1]['idempotency_key']==posts[-2]['idempotency_key']
            expect(draft).to_have_value('')
            expect(page.get_by_role('button',name='Открыть задачу: Задача '+str(width),exact=True)).to_be_visible()
            expect(page.locator('#workspace img')).to_have_count(0)
            human=service.repo.task(service.repo.all("SELECT id FROM tasks WHERE json_extract(payload,'$.title')=?",('Задача '+str(width),))[0]['id'])
            assert (human.execution_mode,human.status)==('human','inbox')
            expect(group.locator('.task-card').filter(has_text='Задача '+str(width)).locator('.executor-badge')).to_have_text('Лично')
            draft.fill('Не потерять черновик');toggle.click();toggle.click()
            expect(draft).to_have_value('Не потерять черновик')
            page.get_by_role('button',name='Открыть задачу: Задача '+str(width),exact=True).click()
            expect(page.locator('#task-fields')).to_be_hidden()
            page.locator('#show-task-details').click()
            expect(page.locator('#task-description')).to_have_value('Детали <img src=x onerror=alert(1)>')
            expect(page.locator('#task-ai')).not_to_be_checked()
            expect(page.locator('#agent-task-settings')).to_be_hidden()
            page.locator('#task-ai').check()
            expect(page.locator('#agent-task-settings')).to_be_visible()
            expect(page.locator('#task-model')).to_be_visible()
            page.get_by_role('button',name='Сохранить',exact=True).click()
            expect(page.locator('#editor')).to_be_hidden()
            assert service.repo.task(human.id).execution_mode=='ai'
            page.get_by_role('button',name='Настройки задачи: Задача '+str(width),exact=True).click()
            expect(page.locator('#task-ai')).to_be_checked()
            page.locator('#task-ai').uncheck()
            expect(page.locator('#agent-task-settings')).to_be_hidden()
            page.get_by_role('button',name='Сохранить',exact=True).click()
            expect(page.locator('#editor')).to_be_hidden()
            assert service.repo.task(human.id).status=='inbox'
            page.get_by_role('button',name='Настройки задачи: Задача '+str(width),exact=True).click()
            page.get_by_role('button',name='Закрыть',exact=True).click()
            # A hold opens settings; a moving finger cancels the hold.
            target=page.get_by_role('button',name='Открыть задачу: Задача '+str(width),exact=True)
            box=target.bounding_box();page.mouse.move(box['x']+20,box['y']+10);page.mouse.down();page.wait_for_timeout(650);page.mouse.up()
            expect(page.locator('#editor')).to_be_visible();expect(page.locator('#task-fields')).to_be_visible()
            page.get_by_role('button',name='Закрыть',exact=True).click()
            box=target.bounding_box();page.mouse.move(box['x']+20,box['y']+10);page.mouse.down();page.mouse.move(box['x']+box['width']+50,box['y']+box['height']+30);page.wait_for_timeout(650);page.mouse.up()
            expect(page.locator('#editor')).to_be_hidden()
            heading=group.locator('.project-toggle');heading.scroll_into_view_if_needed();box=heading.bounding_box();page.mouse.move(box['x']+20,box['y']+10);page.mouse.down();page.wait_for_timeout(650);page.mouse.up()
            expect(page.get_by_role('dialog',name='Настройки проекта: Пустой проект',exact=True)).to_be_visible()
            page.get_by_role('button',name='Закрыть настройки проекта',exact=True).click()
            other=page.locator('.task-project[data-project-id=other]');other.locator('.project-toggle').click()
            scheduled=other.locator('.task-card').filter(has_text='Ежедневная проверка')
            expect(scheduled.locator('.deadline-badge')).to_be_visible()
            expect(scheduled.locator('.recurrence-badge')).to_have_text('Каждый день')
            if width==1280:
                done=other.locator('.task-card').filter(has_text='Готовый отчёт')
                expect(done).to_have_class('task-card completed')
                done.get_by_role('button',name='Открыть задачу: Готовый отчёт',exact=True).click()
                report=page.get_by_role('button',name='Открыть чат по итогам задачи',exact=True)
                expect(report).to_contain_text('Verified mock report');report.click()
                expect(page.locator('#task-chat')).to_be_visible()
                page.locator('#chat-input').fill('Дополнить выводы')
                page.get_by_role('button',name='Отправить и продолжить задачу',exact=True).click()
                expect(page.locator('#toast')).to_have_text('Задача снова в очереди')
                assert service.repo.task(completed.id).status=='ready'
                assert len(service.repo.all('SELECT * FROM task_runs WHERE task_id=?',(completed.id,)))==1
                page.get_by_role('button',name='Закрыть',exact=True).click()
                expect(other.locator('.task-card').filter(has_text='Готовый отчёт')).not_to_have_class('task-card completed')
            created=group.locator('.task-card').filter(has_text='Задача '+str(width))
            created.get_by_role('button',name='Отметить выполненной: Задача '+str(width),exact=True).click()
            expect(created).to_have_class('task-card completed')
            expect(created).to_be_visible()
            # Opting into AI opens its configuration and consumes the draft once saved.
            draft.fill('AI задача '+str(width))
            group.locator('.draft-ai-choice input').check()
            expect(page.locator('#editor')).to_be_visible()
            expect(page.locator('#task-ai')).to_be_checked()
            expect(page.locator('#agent-task-settings')).to_be_visible()
            page.get_by_role('button',name='Создать задачу',exact=True).click()
            expect(page.locator('#editor')).to_be_hidden()
            expect(draft).to_have_value('')
            ai=service.repo.decode_task(service.repo.all("SELECT * FROM tasks WHERE json_extract(payload,'$.title')=?",('AI задача '+str(width),))[0])
            assert (ai.execution_mode,ai.status)==('ai','ready')
            expect(group.locator('.task-title').filter(has_text='AI задача '+str(width))).to_have_count(1)
            page.get_by_role('button',name='Настройки задачи: AI задача '+str(width),exact=True).click()
            page.get_by_role('button',name='+ Подзадача',exact=True).click()
            expect(page.locator('#task-ai')).not_to_be_checked()
            expect(page.locator('#agent-task-settings')).to_be_hidden()
            page.locator('#task-title').fill('Личная подзадача '+str(width))
            page.get_by_role('button',name='Создать задачу',exact=True).click()
            expect(page.locator('#editor')).to_be_hidden()
            sub=service.repo.decode_task(service.repo.all("SELECT * FROM tasks WHERE json_extract(payload,'$.title')=?",('Личная подзадача '+str(width),))[0])
            assert (sub.parent_task,sub.execution_mode,sub.status)==(ai.id,'human','inbox')
            service.tasks.update(sub.id,TaskPatch(priority=1000))
            toggle.click();toggle.click()
            subrow=group.locator('.task-card[data-task-id="'+sub.id+'"]')
            expect(subrow).to_be_visible()
            expect(subrow).to_have_attribute('data-task-depth','1')
            page.wait_for_function('([child,parent])=>document.querySelector(`[data-task-id="${child}"]`)?.previousElementSibling?.dataset.taskId===parent',arg=[sub.id,ai.id])
            # Dismissing AI configuration retains the text as a personal draft.
            draft.fill('Не потерять черновик');group.locator('.draft-ai-choice input').check()
            expect(page.locator('#editor')).to_be_visible()
            page.get_by_role('button',name='Закрыть',exact=True).click()
            expect(draft).to_have_value('Не потерять черновик')
            expect(group.locator('.draft-ai-choice input')).not_to_be_checked()
            page.get_by_role('button',name='Добавить проект',exact=True).click()
            dialog=page.get_by_role('dialog',name='Добавить проект',exact=True)
            dialog.locator('[name=name]').fill('Проект '+str(width))
            dialog.get_by_role('button',name='Добавить проект',exact=True).click()
            expect(page.locator('.project-name').filter(has_text='Проект '+str(width))).to_be_visible()
            personal=next(p for p in service.projects.list() if p.name=='Проект '+str(width))
            assert personal.path is None and personal.git_repo is None
            if width==1280:
                personal_ids=[]
                for name in ('Домашние дела','Личные планы'):
                    page.get_by_role('button',name='Добавить проект',exact=True).click()
                    dialog=page.get_by_role('dialog',name='Добавить проект',exact=True)
                    dialog.locator('[name=name]').fill(name)
                    dialog.get_by_role('button',name='Добавить проект',exact=True).click()
                    expect(page.locator('.project-name').filter(has_text=name)).to_be_visible()
                    personal_ids.append(next(p.id for p in service.projects.list() if p.name==name))
                assert len(set(personal_ids))==2
                expect(page.locator('.project-name').filter(has_text='Домашние дела')).to_be_visible()
            expect(draft).to_have_value('Не потерять черновик')
            page.locator('#open-settings').click()
            expect(page.locator('#settings-panel')).to_be_visible()
            expect(page.locator('#settings-content')).to_be_visible()
            page.get_by_role('button',name='Ресурсы',exact=True).click()
            expect(page.locator('#resource-panel')).to_be_visible()
            expect(page.locator('#settings-panel #resource-panel')).to_be_visible()
            page.locator('#back-view').click()
            expect(page.locator('#settings-content')).to_be_visible()
            page.locator('#back-view').click()
            expect(page.locator('#task-panel')).to_be_visible()
            expect(page.locator('#back-view')).to_be_hidden()
            expect(draft).to_have_value('Не потерять черновик')
            assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
            draft.fill('');page.screenshot(path='/tmp/reminders-tasks-'+str(width)+'.png',full_page=True)
            context.close()
        assert not errors, errors
        browser.close()
    print('Project groups, empty row, long press, retained completed tasks, report/chat/revision, recurrence, project creation and 320px layout: passed')


if __name__ == '__main__':
    main()
