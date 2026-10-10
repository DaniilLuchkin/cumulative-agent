import {statusLabels,priorityLabel,priorityTone,toLocalInput,deadlineForSave,deadlineLabel,canComplete} from './task-utils.mjs';
import {renderResources,selectResourceTab} from './resources.mjs';
import {renderSettings} from './settings-page.mjs';
import {renderExecution} from './execution.mjs';
import {renderProjects} from './projects-page.mjs';
import {createTaskGroups,onLongPress} from './task-groups.mjs';

const $ = id => document.getElementById(id);
const tg = window.Telegram?.WebApp;
const titles = {chat:'Чат',projects:'Проекты',active:'Задачи',today:'Задачи',overdue:'Задачи',done:'Задачи',failed:'Задачи',cancelled:'Задачи',background:'Задачи',resources:'Ресурсы',settings:'Настройки'};
const taskViews=new Set(['active']);
const state = {view:'active',search:'',project:'',sort:'priority',offset:0};
let taskModels=[],parentCreation=null,chatMode=false,taskMode='details',chatSending=false,resourcesDirty=false,projectDialog=null;
let authorization = '', projects = [], currentTask = null, creationKey = '', creationCallbacks=null, saving = false, loading = 0, editorGeneration = 0, toastTimer;

let themePreference='system';
try{themePreference=localStorage.getItem('agent-theme')||'system';}catch{}
if(!['system','light','dark'].includes(themePreference))themePreference='system';
function theme() { document.body.dataset.theme = themePreference==='system'?'dark':themePreference; }
function changeTheme(value){themePreference=value;try{localStorage.setItem('agent-theme',value);}catch{}theme();}
theme();
if (tg) {
  if (tg.initData)document.body.classList.add('telegram-webapp');
  if (tg.isVersionAtLeast?.('7.7') && typeof tg.disableVerticalSwipes === 'function')tg.disableVerticalSwipes();
  tg.expand(); tg.ready(); tg.onEvent('themeChanged',theme); tg.BackButton?.onClick(backView);
  // A reused Telegram WebView may still be in immersive mode from an older release.
  if(tg.initData && tg.isVersionAtLeast?.('8.0') && tg.isFullscreen && typeof tg.exitFullscreen==='function') {
    tg.onEvent('fullscreenChanged',()=>{if(!tg.isFullscreen)tg.expand();});
    tg.exitFullscreen();
  }
}
// Telegram keeps its software keyboard open after focus leaves a field unless
// the WebView explicitly blurs the editor on a tap elsewhere.
document.addEventListener('pointerdown',event=>{
  const active=document.activeElement;
  if(!active?.matches('input:not([type="checkbox"]):not([type="radio"]),textarea,[contenteditable="true"]'))return;
  if(event.target.closest('input,textarea,[contenteditable="true"],label'))return;
  active.blur();
});
$('timezone-label').textContent = Intl.DateTimeFormat().resolvedOptions().timeZone;

function toast(message, error = false) {
  clearTimeout(toastTimer); $('toast').textContent = message; $('toast').className = 'toast' + (error ? ' error' : ''); $('toast').hidden = false;
  toastTimer = setTimeout(() => $('toast').hidden = true, error ? 7000 : 3000);
}
function logout(message = '') {
  authorization = ''; loading++; closeEditor(); $('workspace').hidden = true; $('login-screen').hidden = false;
  taskGroups.reset();projectDialog?.close();projectDialog?.remove();projectDialog=null;$('access-token').value = '';
  $('resources-content').replaceChildren();$('settings-content').replaceChildren();state.view='active';updateBackButton();
  $('open-settings').setAttribute('aria-pressed','false');$('back-view').hidden=true;
  $('login-message').textContent = message || 'Откройте приложение из бота или войдите с токеном доступа.';
  $('login-message').className = 'login-message' + (message ? ' error' : '');
}
async function api(path, {method = 'GET', body, ...options} = {}) {
  const response = await fetch('/api/' + path, {...options,method,credentials:'omit',headers:{Authorization:authorization,'Content-Type':'application/json'},...(body !== undefined ? {body:JSON.stringify(body)} : {})});
  let data; try { data = await response.json(); } catch { throw new Error('Сервер вернул некорректный ответ.'); }
  if (!response.ok) {
    let message = Array.isArray(data.detail) ? data.detail.map(x => x.msg).join('; ') : data.detail || `Ошибка ${response.status}`;
    if (response.status === 401 || response.status === 403) {
      message = response.status === 403 ? 'У этой учётной записи нет доступа.' : (authorization.startsWith('Telegram ') ? 'Сессия истекла. Закройте приложение и откройте заново из бота.' : 'Неверный токен доступа.');
      logout(message);
    }
    throw new Error(message);
  }
  return data;
}
async function login(auth) {
  authorization = auth; $('login-message').textContent = 'Подключаемся…';
  try {
    await api('auth/me'); projects = await api('projects'); taskModels=await api('models');
    updateProjectSelectors();
    $('login-screen').hidden = true; $('workspace').hidden = false; $('access-token').value = ''; await loadTasks();
  } catch (error) { logout(error.message); }
}
function updateProjectSelectors(){
  const field=$('task-project'),selectedField=field.value;
  field.replaceChildren(new Option('Другие','other'));
  for(const project of projects){
    if(project.id!=='other')field.add(new Option(project.name||project.id,project.id));
  }
  field.value=selectedField||'other';
}
$('login-form').addEventListener('submit', async event => { event.preventDefault(); const token = $('access-token').value.trim(); if (token) await login('Bearer ' + token); });
$('logout').onclick = () => logout();

function renderTaskRows(root,tasks,depths={}) {
  const fragment = document.createDocumentFragment();
  for (const task of tasks) {
    const row = $('task-template').content.cloneNode(true), card = row.querySelector('.task-card'), content = row.querySelector('.task-content'), complete = row.querySelector('.completion-toggle');
    card.dataset.taskId = task.id;
    if (task.status === 'done') card.classList.add('completed');
    row.querySelector('.task-title').textContent = task.title;
    row.querySelector('.task-description').textContent = task.description.replace(/\s+/g,' ').slice(0,150);
    row.querySelector('.task-description').hidden = !task.description;
    const priority = row.querySelector('.priority-badge'); priority.classList.add(priorityTone(task.priority)); priority.querySelector('span').textContent = priorityLabel(task.priority); priority.title = `Приоритет: ${task.priority}`;
    const due = row.querySelector('.deadline-badge'); due.querySelector('span').textContent = deadlineLabel(task.deadline); due.classList.toggle('overdue',task.status !== 'done' && task.deadline && new Date(task.deadline) < new Date());
    due.hidden=!task.deadline;
    const recurrence=row.querySelector('.recurrence-badge');recurrence.hidden=!task.recurrence;recurrence.textContent=({daily:'Каждый день',weekly:'Каждую неделю',monthly:'Каждый месяц',project_changes:'Каждые '+task.recurrence_every_changes+' коммитов'})[task.recurrence]||'';
    priority.hidden=task.priority<=10;
    const status = row.querySelector('.task-status'); status.textContent = task.status==='running'?'Выполняется':task.run_next_requested_at && task.status==='ready' ? 'Следующая' : task.recurrence==='project_changes'&&task.status==='ready'?'Ждёт изменений':task.status==='ready'&&task.start_after&&new Date(task.start_after)>new Date()?'Запланирована':statusLabels[task.status]; status.classList.add(task.status);
    if(task.status==='running')card.classList.add('task-running');
    const depth=depths[task.id]||0;card.dataset.taskDepth=String(depth);
    if(depth){card.classList.add('task-subtask');card.style.setProperty('--task-depth',String(depth));}
    const executor=row.querySelector('.executor-badge');executor.textContent=task.execution_mode==='ai'?'AI':'Лично';executor.classList.toggle('ai',task.execution_mode==='ai');
    if(task.execution_mode==='human'&&task.status==='inbox')status.hidden=true;
    content.setAttribute('aria-label',`Открыть задачу: ${task.title}`); content.onclick = () => openTask(task.id,'summary');onLongPress(card,()=>openTask(task.id));
    complete.disabled = !canComplete(task); complete.setAttribute('aria-label',`${task.status === 'done' ? 'Вернуть в список' : 'Отметить выполненной'}: ${task.title}`);
    complete.title = task.status === 'running' ? 'Задача выполняется агентом' : task.proposal_action ? 'Нужно отдельное рассмотрение действия' : task.status === 'done' && !task.completed_manually ? 'Выполнена агентом' : complete.getAttribute('aria-label');
    complete.onclick = async () => {
      complete.disabled = true;
      try { await api(`tasks/${task.id}/control`,{method:'POST',body:{action:task.status === 'done' ? 'reopen' : 'complete'}}); toast(task.status === 'done' ? 'Задача возвращена в список' : 'Отмечена выполненной'); await loadTasks(); }
      catch (error) { complete.disabled = !canComplete(task); toast(error.message,true); }
    };
    const settings=document.createElement('button');settings.type='button';settings.className='task-options';settings.textContent='⋯';settings.setAttribute('aria-label','Настройки задачи: '+task.title);settings.onclick=()=>openTask(task.id);row.querySelector('.card-side').append(settings);
    fragment.append(row);
  }
  root.replaceChildren(fragment);
}
const taskGroups=createTaskGroups($('task-list'),{api,toast,renderRows:renderTaskRows,onProjectSettings:openProjectSettings,
  onSaved:()=>tg?.HapticFeedback?.notificationOccurred('success'),onAiConfigure:options=>newTask(options),isAuthorized:()=>!!authorization});
const taskCanvas=$('workspace').querySelector('.main-content');
let canvasGesture=null;
taskCanvas.addEventListener('pointerdown',event=>{
  canvasGesture=event.button===0?{x:event.clientX,y:event.clientY,moved:false}:null;
});
taskCanvas.addEventListener('pointermove',event=>{
  if(canvasGesture&&Math.hypot(event.clientX-canvasGesture.x,event.clientY-canvasGesture.y)>10)canvasGesture.moved=true;
});
taskCanvas.addEventListener('pointercancel',()=>{canvasGesture=null;});
taskCanvas.addEventListener('click',event=>{
  const gesture=canvasGesture;canvasGesture=null;
  if(!gesture||gesture.moved||state.view!=='active'||!authorization||$('editor').open||projectDialog?.open)return;
  if(event.target.closest('button,a,input,select,textarea,label,summary,dialog,[contenteditable],.task-card,.task-project-heading,.group-pagination'))return;
  if(window.getSelection()?.toString())return;
  taskGroups.focusDraft();
});
async function loadTasks(){
  if(!authorization)return;
  const resources=state.view==='resources',settings=state.view==='settings';
  const main=$('workspace').querySelector('.main-content');main.classList.toggle('tasks-view',!resources&&!settings);
  main.querySelector('.page-header').hidden=!resources&&!settings;
  $('task-panel').hidden=resources||settings;$('resource-panel').hidden=!resources;$('settings-panel').hidden=!settings&&!resources;$('settings-content').hidden=!settings;$('settings-session').hidden=!settings;
  $('refresh-resources').hidden=!resources;$('view-title').textContent=titles[state.view];
  $('open-settings').setAttribute('aria-pressed',String(settings||resources));$('back-view').hidden=!settings&&!resources;updateBackButton();
  if(resources)return loadResources();if(settings)return loadSettings();
  const generation=++loading;
  try{
    const [data,status]=await Promise.all([api('projects/overview'),api('status')]);
    if(generation!==loading||!authorization)return;
    projects=data.projects;updateProjectSelectors();await taskGroups.render(projects);
    $('sync-status').textContent='';$('agent-note').textContent=status.paused?'Агент на паузе':'Пользовательские задачи — первые';
  }catch(error){if(generation===loading){$('sync-status').textContent='Нет связи';toast(error.message,true);}}
}
async function showProjectDialog(projectId=null){
  const auth=authorization;
  try{
    const data=await api('projects/overview');if(!authorization||authorization!==auth)return;
    const project=data.projects.find(item=>item.id===projectId);if(projectId&&!project)throw new Error('Проект не найден.');
    projectDialog?.close();projectDialog?.remove();
    const dialog=document.createElement('dialog');dialog.className='resource-dialog';dialog.setAttribute('aria-label',project?'Настройки проекта: '+project.name:'Добавить проект');projectDialog=dialog;
    const header=document.createElement('div');header.className='resource-dialog-header';
    const heading=document.createElement('h2');heading.textContent=project?project.name:'Добавить проект';
    const close=document.createElement('button');close.type='button';close.className='icon-button';close.textContent='×';close.setAttribute('aria-label','Закрыть настройки проекта');
    const dismiss=()=>{dialog.close();dialog.remove();if(projectDialog===dialog)projectDialog=null;updateBackButton();};close.onclick=dismiss;
    dialog.addEventListener('cancel',event=>{event.preventDefault();dismiss();});header.append(heading,close);dialog.append(header);
    const body=document.createElement('div');body.className='resource-dialog-body';dialog.append(body);
    renderProjects(body,{...data,knownProjects:data.projects,projects:project?[project]:[]},{api,toast,reload:async()=>{dismiss();await loadTasks();},
      onTasks:async id=>{dismiss();await taskGroups.expand(id);},onNewTask:id=>{dismiss();newTask({projectId:id});}});
    if(project){body.querySelector('.project-add')?.remove();const details=body.querySelector('.project-settings');if(details)details.open=true;
      const refresh=document.createElement('button');refresh.type='button';refresh.className='button secondary';refresh.textContent='Обновить список проектов';refresh.onclick=async()=>{refresh.disabled=true;try{await api('projects/discover',{method:'POST'});dismiss();await loadTasks();}catch(error){toast(error.message,true);refresh.disabled=false;}};body.append(refresh);
    }else{const add=body.querySelector('.project-add');add.open=true;add.querySelector('summary').hidden=true;}
    document.body.append(dialog);dialog.showModal();tg?.BackButton?.show();
  }catch(error){toast(error.message,true);}
}
function openProjectSettings(id){return showProjectDialog(id);}
$('add-project').onclick=()=>showProjectDialog();
async function loadResources() {
  const generation = ++loading; $('resources-status').textContent = 'Обновляем…';
  $('view-subtitle').textContent = 'API, модели и запас для следующей задачи.';
  try {
    const data = await api('resources');
    if (generation !== loading || !authorization || state.view !== 'resources') return;
    taskModels=data.models;resourcesDirty=false;
    renderResources($('resources-content'),data,{api,reload:loadResources,toast,onClose:()=>resourcesDirty=false,onImport:spec=>newTask({spec})});
    $('resources-status').textContent = '';
  } catch (error) { if (generation === loading && authorization) { $('resources-status').textContent = 'Не удалось обновить'; toast(error.message,true); } }
}
async function loadSettings(){
  const generation=++loading;
  $('view-subtitle').textContent='Подключения и поведение агента в одном месте.';
  try{
    const data=await api('resources');
    if(generation!==loading||!authorization||state.view!=='settings')return;
    renderSettings($('settings-content'),data,{api,reload:loadSettings,toast,themePreference,onThemeChange:changeTheme,onResourceNavigate:tab=>{selectResourceTab(tab);setView('resources');},onImport:spec=>newTask({spec})});
    $('agent-note').textContent=data.settings.paused?'Агент на паузе':'Пользовательские задачи — первые';
  }catch(error){if(generation===loading&&authorization)toast(error.message,true);}
}
$('resources-content').addEventListener('input',()=>resourcesDirty=true);
$('refresh-resources').onclick = loadTasks;
function setView(view,{project=null}={}){
  state.view=view;state.offset=0;
  if(taskViews.has(view))state.project=project||'';
  return loadTasks();
}
function updateBackButton(){if($('editor').open||projectDialog?.open||state.view!=='active')tg?.BackButton?.show();else tg?.BackButton?.hide();}
function backView(){
  if($('editor').open||projectDialog?.open){closeEditor();return;}
  const popup=document.querySelector('#settings-panel dialog[open]');
  if(popup){const close=popup.querySelector('.resource-dialog-header .icon-button');if(close)close.click();else popup.close();return;}
  return setView(state.view==='resources'?'settings':'active');
}
$('open-settings').onclick=()=>setView('settings');
$('back-view').onclick=backView;

function closeEditor() { const callbacks=creationCallbacks;creationCallbacks=null;callbacks?.onCancel?.(); if(projectDialog?.open){projectDialog.close();projectDialog.remove();projectDialog=null;}editorGeneration++; if ($('editor').open) $('editor').close(); currentTask = null; saving = false; $('save-task').disabled = false; updateBackButton(); }
function updateExecutionFields(){
  const ai=$('task-ai').checked;
  $('task-execution').value=ai?'ready':'inbox';
  $('execution-hint').textContent=ai?'Задачу выполнит AI':'Выполню сам';
  $('agent-task-settings').hidden=!ai;$('agent-task-settings').open=ai;
  $('task-agent-options').hidden=!ai;$('task-handler-options').hidden=!ai;
}
function resetEditor(task = null) {
  currentTask = task; saving = false; $('task-form').reset(); $('save-error').textContent = ''; $('run-results').replaceChildren(); $('task-actions').replaceChildren(); $('blocked-reason').textContent = '';
  $('task-tabs').hidden=!task;chatMode=false;setTaskMode(false);$('chat-messages').replaceChildren();
  $('task-details').hidden = !task; $('new-task-options').hidden = false;
  $('task-ai').checked=task?.execution_mode==='ai';
  $('task-handler').replaceChildren(new Option('Ответ модели','llm'),new Option('Изменение кода и обновление проекта','coding'),new Option('Локальная проверка тестами','project_tests'));
  if(task&&!['llm','coding','project_tests'].includes(task.handler))$('task-handler').add(new Option('Локальная операция',task.handler));
  $('task-handler').value=task?.handler||'llm';
  updateExecutionFields();
  $('editor-heading').textContent = task ? 'Детали задачи' : 'Новая задача'; $('save-task').textContent = task ? 'Сохранить' : 'Создать задачу'; $('save-task').disabled = false;
  $('task-title').value = task?.title || ''; $('task-description').value = task?.description || ''; $('task-project').value = task?.project || '';
  const priority = task?.priority ?? 10; $('priority-level').value = [0,10,20,30].includes(priority) ? String(priority) : 'custom'; $('priority-custom').value = priority;
  $('custom-priority-field').hidden = $('priority-level').value !== 'custom'; $('priority-custom').required = !$('custom-priority-field').hidden;
  $('task-complexity').value=task?.complexity || 'normal';
  $('task-model').replaceChildren(new Option('Автоматический выбор',''));
  for(const model of taskModels.filter(m=>m.enabled || m.id===task?.preferred_model)) $('task-model').add(new Option(model.id,model.id));
  $('task-model').value=task?.preferred_model||'';
  $('parent-task-note').hidden=!(task?.parent_task || parentCreation);$('parent-task-note').textContent=parentCreation?'Подзадача: '+parentCreation.title:task?.parent_task?'Родительская задача: '+task.parent_task:'';
  $('task-deadline').value = toLocalInput(task?.deadline);
  $('task-recurrence').value=task?.recurrence || '';
  $('task-recurrence-changes').value=String(task?.recurrence_every_changes||10);
  updateRecurrenceFields();
  $('advanced-task-settings').open=!!task&&(priority!==10||!!task.project||!!task.recurrence||task.notify_before_minutes!==15);
  $('agent-task-settings').open=$('task-ai').checked;
  const alert=task?.notify_before_minutes ?? 15;
  if (![0,15,60,1440].includes(alert)) { const option=document.createElement('option');option.value=alert;option.textContent='За '+alert+' минут';$('task-alert').append(option); }
  $('task-alert').value=String(alert);
  updateEditorLock(task);
  $('editor').showModal();
  tg?.BackButton?.show();
}
function updateEditorLock(task){
  const fixed=task && ['running','done'].includes(task.status);
  for(const field of ['task-title','task-description','task-project','task-complexity','task-model','task-ai','task-handler'])$(field).disabled=!!fixed;
}
function newTask({parent=null,spec=null,projectId=null,onCreated=null,onCancel=null}={}) { closeEditor();creationCallbacks={onCreated,onCancel};editorGeneration++;parentCreation=parent;creationKey = 'miniapp:' + crypto.randomUUID();resetEditor();$('task-project').value=projectId||parent?.project||state.project||'other';if(parent){$('priority-level').value=[0,10,20,30].includes(parent.priority)?String(parent.priority):'custom';$('priority-custom').value=parent.priority;$('custom-priority-field').hidden=$('priority-level').value!=='custom';$('advanced-task-settings').open=true;}if(spec){$('task-title').value=spec.title.slice(0,500);$('task-description').value=spec.description;$('task-ai').checked=spec.execution_mode==='ai'||spec.status==='ready';}updateExecutionFields();$('task-title').focus(); }

$('close-editor').onclick = closeEditor; $('cancel-editor').onclick = closeEditor;
$('editor').addEventListener('cancel',event => { event.preventDefault(); closeEditor(); });
$('priority-level').onchange = () => { $('custom-priority-field').hidden = $('priority-level').value !== 'custom'; $('priority-custom').required = !$('custom-priority-field').hidden; };
$('task-ai').onchange = updateExecutionFields;
$('task-recurrence').onchange=updateRecurrenceFields;
function updateRecurrenceFields(){
  const changes=$('task-recurrence').value==='project_changes';
  $('recurrence-changes-field').hidden=!changes;
  $('task-recurrence-changes').required=changes;
  $('task-alert').disabled=changes;
}
$('task-model').onchange=()=>{if(taskModels.find(m=>m.id===$('task-model').value)?.provider==='chatgpt_codex')$('task-complexity').value='complex';};
$('task-complexity').onchange=()=>{if($('task-complexity').value!=='complex' && taskModels.find(m=>m.id===$('task-model').value)?.provider==='chatgpt_codex')$('task-model').value='';};
for (const button of document.querySelectorAll('[data-date]')) button.onclick = () => {
  if (button.dataset.date === 'clear') { $('task-deadline').value = ''; return; }
  const date = new Date(); if (button.dataset.date === 'tomorrow') date.setDate(date.getDate()+1); date.setHours(18,0,0,0);
  if (button.dataset.date === 'today' && date < new Date()) date.setHours(23,59,0,0);
  $('task-deadline').value = toLocalInput(date);
};
async function taskControl(action) {
  if (!currentTask || saving) return;
  const generation = editorGeneration, taskId = currentTask.id;
  saving = true;
  try { await api(`tasks/${taskId}/control`,{method:'POST',body:{action,reason:'task list'}}); if (generation === editorGeneration) closeEditor(); if (authorization) { toast('Список обновлён'); await loadTasks(); } }
  catch (error) { if (generation === editorGeneration) $('save-error').textContent = error.message; }
  finally { if (generation === editorGeneration) saving = false; }
}
function actionButton(label, action) { const button = document.createElement('button'); button.type = 'button'; button.className = 'button secondary'; button.textContent = label; button.onclick = () => taskControl(action); $('task-actions').append(button); }
async function queueTaskNow(){
  if(!currentTask||saving)return;
  const taskId=currentTask.id,generation=editorGeneration;
  saving=true;
  try{
    const queued=await api(`tasks/${taskId}/control`,{method:'POST',body:{action:'run_next',reason:'manual launch'}});
    const reopen=generation===editorGeneration;
    if(reopen)closeEditor();
    toast(queued.id===taskId?'Задача поставлена первой в очередь':'Создана новая попытка первой в очереди');
    if(state.view==='failed')await setView('active');else await loadTasks();
    if(reopen&&editorGeneration===generation+1)await openTask(queued.id);
  }catch(error){if(generation===editorGeneration)$('save-error').textContent=error.message;else toast(error.message,true);}
  finally{if(generation===editorGeneration)saving=false;}
}
async function showGithubPush(task){
  try{
    const preview=await api(`tasks/${task.id}/github-push/prepare`,{method:'POST'});
    const dialog=document.createElement('dialog');dialog.className='resource-dialog';dialog.setAttribute('aria-label','Отправка изменений в GitHub');
    const header=document.createElement('div');header.className='resource-dialog-header';
    const title=document.createElement('h2');title.textContent='Отправить новую ветку?';header.append(title);dialog.append(header);
    const body=document.createElement('div');body.className='resource-dialog-body';
    for(const line of [`Репозиторий: ${preview.github_repo}`,`Ветка: ${preview.branch}`,`Исходный коммит: ${preview.source_head.slice(0,12)}`,`Файлы: ${preview.files.join(', ')}`,'Будет создана отдельная ветка. Основная ветка и файлы на сервере не изменятся. Это разрешение действует один раз.']){
      const p=document.createElement('p');p.textContent=line;body.append(p);
    }
    const actions=document.createElement('div');actions.className='task-actions';
    const cancel=document.createElement('button');cancel.type='button';cancel.className='button secondary';cancel.textContent='Отмена';
    cancel.onclick=()=>{dialog.close();dialog.remove();};
    const confirm=document.createElement('button');confirm.type='button';confirm.className='button primary';confirm.textContent='Отправить ветку';
    confirm.onclick=async()=>{confirm.disabled=true;try{const result=await api(`github-push/${preview.request_id}/confirm`,{method:'POST'});dialog.close();dialog.remove();toast('Ветка отправлена в GitHub');
      const link=document.createElement('a');link.className='button secondary';link.textContent='Открыть ветку ↗';link.href=result.url;link.target='_blank';link.rel='noopener noreferrer';$('task-actions').append(link);
    }catch(error){toast(error.message,true);confirm.disabled=false;}};
    actions.append(cancel,confirm);body.append(actions);dialog.append(body);document.body.append(dialog);dialog.showModal();
    dialog.addEventListener('cancel',event=>{event.preventDefault();cancel.click();});
  }catch(error){toast(error.message,true);}
}
function renderTaskState(detail) {
    const task=detail.task,id=task.id,generation=editorGeneration;
    $('detail-status').textContent = `${statusLabels[task.status]} · ${task.type === 'user' ? 'Ваша задача' : 'Фоновая задача'} · Создана ${new Date(task.created_at).toLocaleDateString('ru-RU')}`;
    $('detail-status').className='detail-status status-'+task.status;
    const reason=$('blocked-reason');reason.className='field-note';reason.textContent='';
    const blocked=task.blocked_reason || '';
    if(blocked==='approval_required')reason.textContent='Нужно ваше решение: действие требует отдельного разрешения.';
    else if(blocked.startsWith('wait:dependencies'))reason.textContent='Ожидаем завершения связанных задач.';
    else if(blocked.includes('project_confirmation_rejected'))reason.textContent='Нужно ваше решение: доступ к проекту был отклонён. Разрешите новый запуск или уточните задачу.';
    else if(blocked.includes('project_confirmation_required'))reason.textContent='Нужно ваше подтверждение для работы с проектом.';
    else if(/clarif|уточн|context_paths|code_paths|GitHub|project|проект/i.test(blocked))reason.textContent='Нужно уточнение или настройка проекта: '+blocked.replace(/^wait:/,'')+'. Добавьте детали в описание задачи или её чат.';
    else if(blocked.startsWith('wait:'))reason.textContent='Агент ждёт подходящую модель, доступный ресурс или выполнение условий задачи: '+blocked.slice(5)+'.';
    else if(blocked.startsWith('manual:'))reason.textContent='Вы приостановили эту задачу.';
    if(task.status==='ready'&&task.start_after&&new Date(task.start_after)>new Date())$('blocked-reason').textContent='Запланирована на '+new Date(task.start_after).toLocaleString('ru-RU')+'. Более приоритетные задачи выполняются первыми.';
    if(detail.recurrence_progress&&task.status==='ready'&&!task.run_next_requested_at){
      const p=detail.recurrence_progress;$('blocked-reason').textContent=`После ${p.target} коммитов в проекте · сейчас ${p.current??'n/a'}/${p.target}. Пользовательские задачи остаются первыми.`;
    }
    if(task.status==='failed'){
      const error=detail.runs?.at(-1)?.error||'';
      reason.textContent=error.includes('OpenRouter HTTP 429')?'OpenRouter временно ограничил запросы (429). Можно запустить новую попытку позже.':error.includes('Provider metadata refresh failed')?'Не удалось обновить данные OpenRouter. Прежние данные сохранены.':error.includes('interrupted during shutdown')?'Запуск прервался при перезапуске сервиса. Можно повторить задачу.':'Последний запуск не удался. Причина указана в отчёте ниже.';
    }
    $('task-actions').replaceChildren();
    const approval=task.execution_mode==='ai'?detail.project_approvals?.find(a=>a.status==='pending'):null;
    if(approval) {
      $('blocked-reason').textContent='Работа с проектом требует вашего подтверждения. Разрешение действует на один запуск и истекает через 30 минут, если запуск не начался.';
      for(const [label,enabled] of [['Разрешить один запуск',true],['Отклонить работу с проектом',false]]) {
        const button=document.createElement('button');button.type='button';button.className='button secondary';button.textContent=label;
        button.onclick=async()=>{button.disabled=true;try{await api('approvals/'+approval.id,{method:'POST',body:{enabled}});if(generation===editorGeneration){await openTask(id);await loadTasks();}}catch(error){toast(error.message,true);button.disabled=false;}};
        $('task-actions').append(button);
      }
    }
    if (task.type==='user' && task.execution_mode==='ai' && !task.proposal_action && ['ready','blocked','failed'].includes(task.status)) {
      const run=document.createElement('button');run.type='button';run.className='button primary';run.textContent='Запустить сейчас';run.onclick=queueTaskNow;$('task-actions').append(run);
      if(task.run_next_requested_at)$('blocked-reason').textContent=[$('blocked-reason').textContent,'Задача первая в очереди; лимиты и подтверждения продолжают действовать.'].filter(Boolean).join(' ');
    }
    const project=projects.find(item=>item.id===task.project);
    if(task.handler==='coding'&&task.status==='done'&&project?.automatic_delivery===false&&project?.git_repo&&detail.artifacts.some(a=>a.kind==='patch')&&detail.artifacts.some(a=>a.kind==='report')){
      const push=document.createElement('button');push.type='button';push.className='button secondary';push.textContent='Отправить в GitHub';push.onclick=()=>showGithubPush(task);$('task-actions').append(push);
    }
    if (canComplete(task)) actionButton(task.status === 'done' ? 'Вернуть в список' : 'Отметить выполненной',task.status === 'done' ? 'reopen' : 'complete');
    if (task.status === 'ready') actionButton('Приостановить задачу','block');
    if (!['done','cancelled'].includes(task.status)) actionButton('Отменить выполнение','cancel');
    if (!task.proposal_action && ['done','failed','cancelled'].includes(task.status)) actionButton(task.status==='failed'?'Повторить завершение / задачу':'Повторить новой задачей','retry');
    if(reason.textContent)reason.classList.add(task.status==='failed'?'needs-error':approval||/project_confirmation|clarif|уточн|context_paths|code_paths|GitHub|проект/i.test(blocked)?'needs-input':'needs-wait');
    updateEditorLock(task);
}
async function openTask(id,mode='details') {
  const generation = ++editorGeneration;
  try {
    const detail = await api('tasks/' + id); if (generation !== editorGeneration || !authorization) return;
    const task = detail.task;parentCreation=null; resetEditor(task);
    renderSubtasks(detail);setTaskMode(mode);await loadChat(id,generation);if(generation!==editorGeneration)return;
    renderTaskState(detail);
    renderExecution($('run-results'),detail,{download:downloadArtifact,rate:rateRun,onChat:()=>{setTaskMode('chat');loadChat(currentTask.id).catch(error=>toast(error.message,true));}});
    if (task.completed_manually) { const note = document.createElement('p'); note.className = 'field-note'; note.textContent = 'Вы отметили задачу выполненной вручную.'; $('run-results').prepend(note); }
  } catch (error) { toast(error.message,true); }
}
async function downloadArtifact(id) {
  try {
    const response=await fetch('/api/artifacts/'+id,{headers:{Authorization:authorization}});
    if(!response.ok) throw new Error('Артефакт недоступен');
    const url=URL.createObjectURL(await response.blob()), link=document.createElement('a');link.href=url;
    link.download=response.headers.get('Content-Disposition')?.match(/filename="([^"]+)"/)?.[1] || 'artifact';link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
  } catch(error) { toast(error.message,true); }
}
async function rateRun(id,quality_score) {
  try { await api('runs/'+id+'/rating',{method:'POST',body:{quality_score}});toast('Оценка сохранена'); }
  catch(error) { toast(error.message,true); }
}
$('task-form').addEventListener('submit', async event => {
  event.preventDefault(); if (saving || !authorization) return;
  const generation = editorGeneration, task = currentTask, callbacks=creationCallbacks;
  $('save-error').textContent = ''; saving = true; $('save-task').disabled = true;
  try {
    const title = $('task-title').value.trim(); if (!title) throw new Error('Добавьте название задачи.');
    const priority = Number($('priority-level').value === 'custom' ? $('priority-custom').value : $('priority-level').value);
    if (!Number.isInteger(priority) || priority < -1000 || priority > 1000) throw new Error('Приоритет должен быть целым числом от −1000 до 1000.');
    const body = {title,preferred_model:$('task-model').value||null,complexity:$('task-complexity').value,description:$('task-description').value,priority,project:$('task-project').value || null,deadline:deadlineForSave($('task-deadline').value,task?.deadline)};
    body.execution_mode=$('task-ai').checked?'ai':'human';
    if(['llm','coding','project_tests'].includes($('task-handler').value))body.handler=$('task-handler').value;
    body.recurrence=$('task-recurrence').value || null;
    body.recurrence_every_changes=body.recurrence==='project_changes'?Number($('task-recurrence-changes').value):null;
    body.task_timezone=task?.task_timezone || Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
    body.notify_before_minutes=Number($('task-alert').value);
    if(body.recurrence && body.recurrence!=='project_changes' && !body.deadline) throw new Error('Для повторения задайте дедлайн.');
    if(body.recurrence==='project_changes'){
      if(!projects.find(project=>project.id===body.project)?.git_repo&&!projects.find(project=>project.id===body.project)?.path)throw new Error('Выберите Git-проект для повтора после изменений.');
      if(!Number.isInteger(body.recurrence_every_changes)||body.recurrence_every_changes<1||body.recurrence_every_changes>10000)throw new Error('Укажите число коммитов от 1 до 10000.');
    }
    if (task) {
      body.expected_updated_at = task.updated_at;
      if (['running','done'].includes(task.status)) for (const key of ['title','description','project','complexity','preferred_model','execution_mode','handler']) delete body[key];
      await api('tasks/' + task.id,{method:'PATCH',body});
    } else {
      body.status = $('task-execution').value; body.idempotency_key = creationKey;
      body.handler=$('task-ai').checked?$('task-handler').value:'llm';
      if(body.complexity==='complex'){body.timeout_seconds=600;body.max_tokens=8192;}
      if(body.handler==='coding') {body.required_capabilities=['coding'];body.max_steps=8;body.max_tokens=8192;}
      if(body.handler==='project_tests') {body.required_capabilities=[];body.max_steps=8;}
      await api(parentCreation?'tasks/'+parentCreation.id+'/subtasks':'tasks',{method:'POST',body});
    }
    if (generation === editorGeneration) { callbacks?.onCreated?.();creationCallbacks=null;closeEditor(); }
    if (authorization) { state.offset = 0; toast('Задача сохранена'); await loadTasks(); tg?.HapticFeedback?.notificationOccurred('success'); }
  } catch (error) { if (generation === editorGeneration) $('save-error').textContent = error.message; }
  finally { if (generation === editorGeneration) { saving = false; $('save-task').disabled = false; } }
});
setInterval(async () => {
  if(!authorization || document.visibilityState!=='visible') return;
  if(!$('editor').open) {if(projectDialog?.open)return;if(state.view==='resources' && (resourcesDirty || $('resources-content').querySelector('dialog[open]')))return;return loadTasks();}
  if(currentTask && !saving) {
    const generation=editorGeneration;
    try { const detail=await api('tasks/'+currentTask.id);if(generation===editorGeneration){if(detail.task.status!==currentTask.status){currentTask=detail.task;renderTaskState(detail);}renderExecution($('run-results'),detail,{download:downloadArtifact,rate:rateRun,onChat:()=>{setTaskMode('chat');loadChat(currentTask.id).catch(error=>toast(error.message,true));}});renderSubtasks(detail);if(chatMode)await loadChat(currentTask.id,generation);} } catch {}
  }
},15000);
document.addEventListener('visibilitychange',() => { if (!document.hidden && authorization && !$('editor').open) loadTasks(); });
if (tg?.initData) { $('login-form').hidden = true; await login('Telegram ' + tg.initData); }

function setTaskMode(mode){
  taskMode=mode===true?'chat':mode===false?'details':mode;chatMode=taskMode==='chat';
  $('task-fields').hidden=taskMode!=='details';$('task-chat').hidden=!chatMode;
  $('run-results').hidden=chatMode;$('save-task').hidden=taskMode!=='details';
  $('task-details').classList.toggle('summary-mode',taskMode==='summary');
  for(const [id,value] of [['show-task-details','details'],['show-task-summary','summary'],['show-task-chat','chat']])$(id).setAttribute('aria-pressed',String(taskMode===value));
}
function renderMessages(root,messages) {
  const nearBottom=root.scrollHeight-root.scrollTop-root.clientHeight<80;
  root.replaceChildren();
  for(const message of messages) {
    const item=document.createElement('article');item.className='chat-message '+message.role;
    const label=document.createElement('p');label.className='chat-label';
    const status=message.status==='queued'?' · в очереди':message.status==='running'?' · отвечает…':message.status==='error'?' · ошибка':'';
    label.textContent=(message.role==='user'?'Вы':'Luna')+' · '+new Date(message.created_at).toLocaleString('ru-RU')+status;
    const body=document.createElement('div');body.className='chat-text';body.textContent=message.content;
    item.append(label,body);
    if(message.provider && message.provider!=='error')item.append(Object.assign(document.createElement('small'),{className:'field-note',textContent:message.provider==='chatgpt_codex'?'ChatGPT':'OpenRouter'}));
    if(message.role==='user'&&message.reply_task_id){const link=document.createElement('button');link.type='button';link.className='link-button';link.textContent=(message.reply_task_id===currentTask?.id?'Продолжение задачи: ':'Подзадача: ')+(statusLabels[message.reply_status]||'в очереди')+' · Открыть';link.onclick=()=>openTask(message.reply_task_id);item.append(link);}
    root.append(item);
  }
  if(nearBottom)root.scrollTop=root.scrollHeight;
}
function renderSubtasks(detail) {
  const list=$('subtasks-list');list.replaceChildren();
  if(detail.task.parent_task){const b=document.createElement('button');b.type='button';b.className='link-button';b.textContent=detail.task.parent_relation==='subtask'?'← Открыть родительскую задачу':'← Открыть исходную задачу';b.onclick=()=>openTask(detail.task.parent_task);list.append(b);}
  for(const task of detail.subtasks){const b=document.createElement('button');b.type='button';b.className='subtask-row';b.textContent=task.title+' · '+statusLabels[task.status];b.onclick=()=>openTask(task.id);list.append(b);}
  if(!detail.subtasks.length){const p=document.createElement('p');p.className='field-note';p.textContent='Подзадач пока нет. Создайте их здесь или из чата.';list.append(p);}
  for(const task of detail.related_tasks||[]){const b=document.createElement('button');b.type='button';b.className='subtask-row';const label={recurrence:'Повторение',retry:'Повторный запуск',chat:'Ответ в чате',review:'Рассмотрение'}[task.parent_relation]||'Связанная задача';b.textContent=label+': '+task.title+' · '+statusLabels[task.status];b.onclick=()=>openTask(task.id);list.append(b);}
}
async function loadChat(id,generation=editorGeneration) {
  const [chat,detail]=await Promise.all([api('tasks/'+id+'/chat'),api('tasks/'+id)]);
  if(generation!==editorGeneration || currentTask?.id!==id)return;
  const lastResult=detail.runs.filter(r=>r.status==='done'&&r.result).at(-1)?.result;
  $('task-chat-context-text').textContent=detail.task.title+(detail.task.description?'\n\n'+detail.task.description:'')+(lastResult?'\n\nПоследний результат:\n'+lastResult:'');
  renderMessages($('chat-messages'),chat.messages);
  $('save-chat-note').disabled=['running','done'].includes(detail.task.status);
  $('send-chat').disabled=detail.task.status==='running'||!!detail.task.proposal_action||chatSending;
  $('send-chat').textContent=detail.task.execution_mode==='human'?'Сохранить уточнение':'Отправить и продолжить задачу';
}
let chatRequest=null;
async function sendChat(mode) {
  if(!currentTask || chatSending)return;
  const id=currentTask.id,generation=editorGeneration,content=$('chat-input').value.trim(),heavy=false;
  if(!content)return toast('Введите сообщение',true);
  const signature=JSON.stringify([id,content,mode,heavy]);
  if(chatRequest?.signature!==signature)chatRequest={signature,key:'webchat:'+crypto.randomUUID()};
  chatSending=true;$('send-chat').disabled=true;
  try{await api('tasks/'+id+'/chat',{method:'POST',body:{content,mode,heavy,client_key:chatRequest.key}});chatRequest=null;
    if(generation===editorGeneration){$('chat-input').value='';await loadChat(id,generation);const d=await api('tasks/'+id);if(generation===editorGeneration){currentTask=d.task;$('task-description').value=d.task.description;renderSubtasks(d);renderTaskState(d);renderExecution($('run-results'),d,{download:downloadArtifact,rate:rateRun,onChat:()=>setTaskMode('chat')});}}
    if(mode==='revise')await loadTasks();
    toast(mode==='revise'?(currentTask?.execution_mode==='human'?'Изменения сохранены':'Задача снова в очереди'):mode==='note'?'Уточнение сохранено':'Luna отвечает в чате');
  }catch(error){toast(error.message,true);}finally{chatSending=false;$('send-chat').disabled=false;}
}
$('show-task-details').onclick=()=>setTaskMode(false);
$('show-task-chat').onclick=()=>{setTaskMode(true);if(currentTask)loadChat(currentTask.id).catch(e=>toast(e.message,true));};
$('create-subtask').onclick=()=>{if(currentTask)newTask({parent:currentTask});};
$('chat-subtask').onclick=()=>{if(!currentTask)return;const content=$('chat-input').value.trim();newTask({parent:currentTask,spec:{title:content.slice(0,120)||'Новая подзадача',description:content,status:'inbox'}});};
$('show-task-summary').onclick=()=>setTaskMode('summary');
$('send-chat').onclick=()=>sendChat('revise');$('ask-task-chat').onclick=()=>sendChat('ask');$('save-chat-note').onclick=()=>sendChat('note');
