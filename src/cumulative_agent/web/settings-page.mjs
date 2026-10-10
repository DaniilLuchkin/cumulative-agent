import {el,renderGoogle,renderOpenRouter} from './settings.mjs';

let openConnectionId=null;

function section(root,title,description){
  const section=el('section',undefined,'settings-section');
  const heading=el('div',undefined,'settings-section-heading');
  heading.append(el('h2',title),el('p',description,'muted'));
  section.append(heading);root.append(section);return section;
}

function preferenceRow(parent,label,description,checked){
  const row=el('label',undefined,'preference-row');
  const copy=el('span',undefined,'preference-copy');copy.append(el('strong',label),el('span',description));
  const input=el('input');input.type='checkbox';input.checked=checked;
  row.append(copy,input);parent.append(row);return input;
}

export function renderSettings(root,data,{api,reload,toast,themePreference,onThemeChange,onResourceNavigate,onImport}){
  root.querySelector('dialog[open]')?.close();
  const content=document.createDocumentFragment();
  const appearance=section(content,'Внешний вид','Терминальное оформление. Выберите тёмную или светлую палитру.');
  const themeChoices=el('div',undefined,'theme-choices');themeChoices.setAttribute('role','radiogroup');themeChoices.setAttribute('aria-label','Тема приложения');
  for(const [value,label] of [['system','Терминал'],['light','Светлая'],['dark','Тёмная']]){
    const option=el('label',undefined,'theme-choice');
    const input=el('input');input.type='radio';input.name='app-theme';input.value=value;input.checked=themePreference===value;
    input.onchange=()=>onThemeChange(value);
    option.append(input,el('span',label));themeChoices.append(option);
  }
  appearance.append(themeChoices);

  const resources=section(content,'Ресурсы','Модели, доступные лимиты и расходы агента.');
  const resourceLink=el('button','Ресурсы','settings-link-row');resourceLink.type='button';resourceLink.setAttribute('aria-label','Ресурсы');resourceLink.append(el('span','→','model-chevron'));resourceLink.onclick=()=>onResourceNavigate('models');resources.append(resourceLink);

  const connections=section(content,'Подключения','Ключи проверяются и хранятся на сервере. Сохранённые значения здесь не показываются.');
  function connectionRow(id,title,description,connected){
    const row=el('button',undefined,'settings-link-row');row.type='button';row.dataset.connectionId=id;
    const copy=el('span',undefined,'settings-link-copy');copy.append(el('strong',title),el('span',description));
    row.append(copy,el('span',connected?'Подключён':'Подключить','settings-link-status'),el('span','›','model-chevron'));
    row.onclick=()=>openConnection(id);connections.append(row);
  }
  connectionRow('openrouter','OpenRouter','API-ключ для моделей и резервного чата',!!data.integrations?.openrouter?.connected);
  const google=data.integrations?.google;
  connectionRow('google','Google','Gmail и Документы · доступ для чтения',!!google?.connected);
  connectionRow('github','GitHub','Каталог репозиториев и отправка проверенных изменений',!!data.integrations?.github?.connected);
  if(data.credential_readiness?.chatgpt_codex){
    const info=el('p','ChatGPT Plus подключён через сервер. Модель и лимиты подписки доступны в «Ресурсах».','settings-hint');connections.append(info);
  }

  const behavior=section(content,'Работа агента','Общие переключатели. Лимиты расходов и выбор моделей находятся в «Ресурсах».');
  const form=el('form',undefined,'preference-form');behavior.append(form);
  const paused=preferenceRow(form,'Пауза агента','Новые задачи подождут, пока вы не снимете паузу.',data.settings.paused);
  const background=preferenceRow(form,'Фоновые задачи','Работа над собственными задачами агента во время простоя.',data.settings.background_enabled);
  const notifications=preferenceRow(form,'Уведомления в Telegram','Сообщения о завершении и важных событиях.',data.settings.telegram_notifications);
  const save=el('button','Сохранить','button primary');save.type='submit';form.append(save);
  form.onsubmit=async event=>{
    event.preventDefault();save.disabled=true;
    try{
      await api('resources/settings',{method:'PATCH',body:{revision:data.settings.revision,paused:paused.checked,background_enabled:background.checked,telegram_notifications:notifications.checked}});
      toast('Настройки сохранены');await reload();
    }catch(error){toast(error.message,true);save.disabled=false;}
  };
  const limits=el('button','Модели и лимиты →','settings-inline-link');limits.type='button';limits.onclick=()=>onResourceNavigate('limits');behavior.append(limits);

  function closePopup(dialog){openConnectionId=null;dialog.close();dialog.remove();}
  function openConnection(id){
    openConnectionId=id;root.querySelector('dialog')?.remove();
    const title=id==='google'?'Google · Gmail и Документы':id==='github'?'GitHub':'OpenRouter';
    const dialog=el('dialog',undefined,'resource-dialog');dialog.setAttribute('aria-label',title);
    const header=el('div',undefined,'resource-dialog-header');header.append(el('h2',title));
    const close=el('button','×','icon-button');close.type='button';close.setAttribute('aria-label','Закрыть настройки');close.onclick=()=>closePopup(dialog);header.append(close);
    const body=el('div',undefined,'resource-dialog-body');dialog.append(header,body);
    const handlers={api,reload,toast,onImport:spec=>{closePopup(dialog);onImport(spec);}};
    if(id==='google')renderGoogle(body,google,handlers);else if(id==='github')renderGitHub(body,data.integrations?.github,handlers);else renderOpenRouter(body,data,handlers);
    root.append(dialog);dialog.addEventListener('cancel',event=>{event.preventDefault();closePopup(dialog);});dialog.showModal();
  }
  root.replaceChildren(content);
  if(openConnectionId)openConnection(openConnectionId);
}

function renderGitHub(root,connection,{api,reload,toast}){
  root.append(el('p',connection?.connected?`Подключён аккаунт ${connection.login}. Проекты доступны в списке задач.`:'Подключите GitHub fine-grained token для выбранных репозиториев. Права: Metadata (read); для отправки изменений — Contents (read/write).','field-note'));
  const form=el('form',undefined,'settings-form');root.append(form);
  const label=el('label',connection?.connected?'Заменить токен':'Токен GitHub');form.append(label);
  const input=el('input');input.type='password';input.autocomplete='off';input.required=true;input.minLength=10;input.maxLength=3000;label.append(input);
  const submit=el('button','Подключить','button primary');submit.type='submit';form.append(submit);
  form.onsubmit=async event=>{event.preventDefault();submit.disabled=true;try{await api('integrations/github',{method:'POST',body:{token:input.value}});input.value='';toast('GitHub подключён, проекты сопоставлены');await reload();}catch(error){toast(error.message,true);submit.disabled=false;}};
  if(connection?.connected){
    const disconnect=el('button','Отключить GitHub','button secondary');disconnect.type='button';root.append(disconnect);
    disconnect.onclick=async()=>{disconnect.disabled=true;try{await api('integrations/github',{method:'DELETE'});toast('GitHub отключён');await reload();}catch(error){toast(error.message,true);disconnect.disabled=false;}};
  }
}
