import {toLocalInput} from './task-utils.mjs';
export const el=(tag,text,cls)=>{const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e;};
function field(form,label,value,{type='number',step='any',min}={}) {
  const box=el('label',undefined,'setting-field');box.append(el('span',label));
  const input=el('input');input.type=type;input.value=value??'';input.autocomplete='off';
  if(type==='checkbox')input.checked=!!value;
  else if(type==='number'){input.step=step;if(min!==undefined)input.min=min;}
  box.append(input);form.append(box);return input;
}
function button(parent,label,fn){const b=el('button',label,'button secondary');b.type='button';b.onclick=fn;parent.append(b);return b;}
function submit(form,label,fn,onError){const b=el('button',label,'button primary');b.type='submit';form.append(b);form.onsubmit=async event=>{event.preventDefault();b.disabled=true;try{await fn();}catch(e){onError(e.message,true);}finally{b.disabled=false;}};}
function advanced(parent,label){const d=el('details',undefined,'settings-advanced');d.append(el('summary',label));parent.append(d);return d;}
const optional=input=>input.value===''?null:Number(input.value);
const labels={daily_cost_limit:'Расходы за день, $',background_cost_limit:'Фон за день, $',task_cost_limit:'Расход на одну задачу, $',max_concurrent_agents:'Одновременные задачи',max_tokens:'Токены на запуск: контекст + ответ',max_steps:'Шаги на запуск',timeout_seconds:'Время запуска, секунд',poll_seconds:'Проверка очереди, секунд',lease_seconds:'Срок аренды запуска, секунд',planner_cooldown_seconds:'Интервал фонового планирования, секунд',max_background_backlog:'Максимум фоновых задач в очереди',minimum_expected_value:'Минимальная ожидаемая польза',min_free_disk_bytes:'Минимум свободного диска, байт',min_available_memory_bytes:'Минимум свободной памяти, байт',max_load_per_cpu:'Максимальная нагрузка на ядро',max_index_files:'Файлов при индексировании',max_context_bytes:'Размер контекста проекта, байт',max_snapshot_bytes:'Размер снимка проекта, байт',max_patch_bytes:'Размер patch, байт',test_timeout_seconds:'Время тестов, секунд'};

export function renderGlobalSettings(root,data,{api,reload,toast}) {
  const cfg=data.settings,form=el('form',undefined,'settings-form resource-global-form');root.append(form);
  form.append(el('h3','Выбор OpenRouter'));const ranking=field(form,'Ежедневный автовыбор бесплатной модели',cfg.openrouter_daily_ranking,{type:'checkbox'});
  const selection=cfg.openrouter_selection;
  form.append(el('p','Рейтинг shir-man.com · первая модель — основная, openrouter/free — резерв. Ручное выключение и удаление имеют приоритет.','field-note'));
  if(selection?.primary)form.append(el('p','Основная: '+selection.primary+' · проверено '+new Date(selection.checked_at).toLocaleString('ru-RU')+(selection.status==='refresh_failed'?' · обновление не удалось, сохранён прежний выбор':''),'field-note'));
  form.append(el('h3','Расходы'));const grid=el('div',undefined,'field-grid');form.append(grid);
  const inputs={};for(const key of ['daily_cost_limit','background_cost_limit','task_cost_limit'])inputs[key]=field(grid,labels[key],cfg.limits[key],{min:0});
  form.append(el('p','При дневном бюджете $0 платные модели не выполняют запросы.','field-note'));
  form.append(el('h3','ChatGPT Plus'));const plus=el('div',undefined,'field-grid');form.append(plus);
  const allocation=field(plus,'Доля Plus для агента, %',cfg.codex_allocation_percent,{min:0}),reserve=field(plus,'Резерв перед сбросом, %',cfg.codex_reserve_percent,{min:.1});
  form.append(el('p','Только тяжёлые задачи · Sol 6.1 High. Перед сбросом используется остаток по прогнозу.','field-note'));
  const exec=advanced(form,'Ограничения выполнения');const more=el('div',undefined,'field-grid');exec.append(more);
  for(const [key,value] of Object.entries(cfg.limits))if(!inputs[key])inputs[key]=field(more,labels[key]||key,value,{min:0});
  submit(form,'Сохранить лимиты',async()=>{await api('resources/settings',{method:'PATCH',body:{revision:cfg.revision,limits:Object.fromEntries(Object.entries(inputs).map(([k,v])=>[k,Number(v.value)])),codex_allocation_percent:Number(allocation.value),codex_reserve_percent:Number(reserve.value),openrouter_daily_ranking:ranking.checked}});toast('Лимиты сохранены');await reload();},toast);
  const routing=advanced(root,'Как выбирается исполнитель');routing.append(el('p','Роутер проверяет возможности, сложность и лимиты, затем сравнивает качество, надёжность, цену и задержку. Пользовательские задачи идут первыми. Модель можно закрепить в карточке задачи.','field-note'));
  const server=advanced(root,'Состояние сервера');server.append(el('p',`${data.local.cpu_count} ядра · нагрузка ${data.local.load_1m.toFixed(2)} · свободно ${(data.local.memory.MemAvailable/1024**3).toFixed(1)} ГБ памяти · ${(data.local.disk_free/1024**3).toFixed(1)} ГБ диска`,'field-note'));
}

export function renderModelEditor(root,model,data,{api,reload,toast,onDelete}) {
  root.dataset.modelSettings=model.id;
  const state=el('div',undefined,'model-state-control');root.append(state);
  const toggle=button(state,model.enabled?'Включена':'Выключена',async()=>{toggle.disabled=true;try{await api('resources/models/'+encodeURIComponent(model.id),{method:'PATCH',body:{revision:data.settings.revision,enabled:!model.enabled}});toast(model.enabled?'Модель выключена':'Модель включена');await reload();}catch(e){toast(e.message,true);toggle.disabled=false;}});
  toggle.className='model-switch';toggle.setAttribute('role','switch');toggle.setAttribute('aria-label','Использовать '+model.id);toggle.setAttribute('aria-checked',String(model.enabled));
  state.append(el('span',model.provider==='chatgpt_codex'?'ChatGPT Plus · High · тяжёлые задачи':'OpenRouter','field-note'));
  root.append(el('p',model.provider==='chatgpt_codex'?'Включено в подписку Plus':`Вход $${model.input_price} / выход $${model.output_price} за 1М токенов`,'model-price'));
  if(model.provider==='chatgpt_codex' && data.observations?.chatgpt_codex) {
    const info=data.observations.chatgpt_codex,section=advanced(root,'Лимиты подписки');
    const windows=[info.limits?.primary,info.limits?.secondary].filter(Boolean);
    for(const [label,min,max] of [['5 часов',240,420],['Неделя',9000,20000],['Месяц',20000,50000]]) {
      const window=windows.find(w=>w.windowDurationMins>=min&&w.windowDurationMins<max);
      if(label==='Месяц'&&!window)continue;
      section.append(el('p',`${label}: ${window?`осталось ${Math.max(0,100-window.usedPercent)}% · сброс ${new Date(window.resetsAt*1000).toLocaleString('ru-RU')}`:'n/a'}`,'field-note'));
    }
    if(info.policy?.start_at)section.append(el('p','Прогноз использования остатка: '+new Date(info.policy.start_at*1000).toLocaleString('ru-RU'),'field-note'));
  }
  if(model.enabled && model.input_price+model.output_price>0 && data.budgets.daily.limit===0)root.append(el('p','Модель включена, но дневной бюджет $0 запрещает платные запросы. Бюджет меняется в разделе «Лимиты».','field-note'));
  const f=el('form',undefined,'settings-form');root.append(f);const g=el('div',undefined,'field-grid');f.append(g);
  const output=field(g,'Максимальный ответ, токенов',model.max_output_tokens,{min:1}),rpm=field(g,'Запросов в минуту',model.requests_per_minute,{min:1});
  const extra=advanced(f,'Квоты и возможности');const quotaGrid=el('div',undefined,'field-grid');extra.append(quotaGrid);
  const tpm=field(quotaGrid,'Токенов в минуту — пусто: без местного лимита',model.tokens_per_minute,{min:1}),quota=field(quotaGrid,'Остаток квоты — пусто: неизвестен',model.quota_remaining,{min:0}),total=field(quotaGrid,'Полная квота, токенов',model.quota_limit,{min:0}),date=field(quotaGrid,'Следующий сброс квоты',toLocalInput(model.resets_at),{type:'datetime-local'}),period=field(quotaGrid,'Период пополнения, секунд',model.reset_period_seconds,{min:60});
  const caps=el('div',undefined,'capability-options');extra.append(caps);const capInputs={};for(const [cap,label] of Object.entries({general:'Общие задачи',coding:'Код',reasoning:'Рассуждения',vision:'Изображения',tools:'Инструменты'}))capInputs[cap]=field(caps,label,model.capabilities.includes(cap),{type:'checkbox'});
  submit(f,'Сохранить лимиты',async()=>{await api('resources/models/'+encodeURIComponent(model.id),{method:'PATCH',body:{revision:data.settings.revision,max_output_tokens:Number(output.value),requests_per_minute:Number(rpm.value),tokens_per_minute:optional(tpm),quota_remaining:optional(quota),quota_limit:optional(total),resets_at:date.value?new Date(date.value).toISOString():null,reset_period_seconds:optional(period),capabilities:Object.entries(capInputs).filter(([,v])=>v.checked).map(([k])=>k)}});toast('Лимиты модели сохранены');await reload();},toast);
  const footer=el('div',undefined,'model-delete');root.append(footer);
  const remove=button(footer,'Удалить модель',async()=>{remove.disabled=true;try{await api('resources/models/'+encodeURIComponent(model.id)+'?revision='+data.settings.revision,{method:'DELETE'});onDelete();toast('Модель удалена из реестра');await reload();}catch(e){toast(e.message,true);remove.disabled=false;}});remove.classList.add('danger');footer.append(el('p','История задач и результатов сохранится. Модель можно снова добавить из каталога.','field-note'));
}

export async function renderCatalog(root,data,{api,reload,toast,onAdded}) {
  root.append(el('p','Загружаем каталог…','field-note'));
  try {
    const rows=await api('resources/catalog');if(!root.isConnected)return;root.replaceChildren();
    const f=el('form',undefined,'settings-form');root.append(f);
    const search=field(f,'Найти модель','',{type:'search'}),free=field(f,'Только бесплатные',false,{type:'checkbox'}),select=el('select');select.size=7;select.setAttribute('aria-label','Модель из каталога');f.append(select);
    const registered=new Set(data.models.map(m=>m.id));
    const draw=()=>{select.replaceChildren();for(const m of rows.filter(x=>!registered.has(x.id)&&(!free.checked||x.free)&&(x.name+' '+x.id).toLowerCase().includes(search.value.toLowerCase())))select.add(new Option(m.id+' · '+(m.provider==='chatgpt_codex'?'Plus':m.free?'$0':`$${m.input_price} / $${m.output_price} за 1М`),m.id));if(select.options.length)select.selectedIndex=0;};search.oninput=draw;free.onchange=draw;draw();
    f.append(el('p','Модель добавится выключенной. Включите её после настройки лимитов.','field-note'));
    submit(f,'Добавить выбранную модель',async()=>{if(!select.value)throw new Error('Выберите модель');await api('resources/models',{method:'POST',body:{id:select.value,revision:data.settings.revision}});onAdded(select.value);toast('Модель добавлена выключенной');await reload();},toast);
  }catch(e){root.replaceChildren(el('p',e.message,'form-error'));}
}

export function renderOpenRouter(root,data,{api,reload,toast}) {
  const connected=data.integrations?.openrouter.connected;root.append(el('p',connected?'API-ключ подключён':'Введите API-ключ OpenRouter','field-note'));
  const f=el('form',undefined,'settings-form');root.append(f);const key=field(f,connected?'Заменить API-ключ':'API-ключ','',{type:'password'});
  submit(f,'Сохранить ключ',async()=>{await api('integrations/openrouter',{method:'POST',body:{api_key:key.value}});key.value='';toast('Ключ проверен и сохранён');await reload();},toast);
  const p=data.providers.find(p=>p.id==='openrouter');if(!p)return;
  const more=advanced(root,'Ограничения провайдера'),limits=el('form',undefined,'settings-form');more.append(limits);
  const rpm=field(limits,'Запросов в минуту',p.requests_per_minute,{min:1}),balance=field(limits,'Местный баланс, $ — пусто: не отслеживать',p.balance,{min:0});
  submit(limits,'Сохранить лимиты провайдера',async()=>{await api('resources/providers/openrouter',{method:'PATCH',body:{revision:data.settings.revision,requests_per_minute:Number(rpm.value),balance:optional(balance)}});toast('Лимиты сохранены');await reload();},toast);
  button(root,'Проверить OpenRouter',async()=>{try{await api('resources/sync',{method:'POST',body:{}});toast('Проверка OpenRouter поставлена в очередь');}catch(e){toast(e.message,true);}});
  const obs=data.observations?.openrouter;if(obs?.observed_at)root.append(el('p','Проверено '+new Date(obs.observed_at).toLocaleString('ru-RU')+(obs.key_limit_remaining!==null&&obs.key_limit_remaining!==undefined?` · лимит ключа $${obs.key_limit_remaining}`:''),'field-note'));
}

export function renderGoogle(root,google,{api,reload,toast,onImport}) {
  const c=el('section');root.append(c);
  c.append(el('p',google?.connected?'Подключено: '+google.services.join(', ')+'. Доступ для чтения.':'Подключите свой аккаунт Google. Секреты хранятся на сервере в зашифрованном виде.','resource-description'));
  const help=el('details');help.append(el('summary','Как подключить Google на текущем IP-адресе'));
  const steps=el('ol');for(const text of ['В Google Cloud включите Gmail API и Google Docs API. Создайте OAuth consent screen и добавьте свой аккаунт как тестового пользователя.','Создайте OAuth Client типа Web application. Добавьте redirect URI https://developers.google.com/oauthplayground.','Откройте OAuth Playground, нажмите шестерёнку, включите Use your own OAuth credentials и введите Client ID и Client Secret.','Выберите нужные scopes ниже, нажмите Authorize APIs, затем Exchange authorization code for tokens. Скопируйте Refresh token в форму. Тестовые Google-приложения могут требовать повторного подключения через 7 дней.'])steps.append(el('li',text));help.append(steps);
  for(const [name,url] of [['Google Cloud','https://console.cloud.google.com/apis/credentials'],['OAuth Playground','https://developers.google.com/oauthplayground/']]){const a=el('a',name);a.href=url;a.target='_blank';a.rel='noopener noreferrer';help.append(a,document.createTextNode(' '));}
  help.append(el('pre','https://www.googleapis.com/auth/gmail.readonly\nhttps://www.googleapis.com/auth/documents.readonly','connection-scopes'));c.append(help);
  const f=el('form',undefined,'settings-form');c.append(f);const id=field(f,'Google Client ID','',{type:'text'}),secret=field(f,'Google Client Secret','',{type:'password'}),refresh=field(f,'Google Refresh Token','',{type:'password'}),gmail=field(f,'Gmail',google?.connected?google.services.includes('gmail'):true,{type:'checkbox'}),docs=field(f,'Google Docs',google?.connected?google.services.includes('docs'):true,{type:'checkbox'});
  submit(f,google?.connected?'Переподключить Google':'Проверить и подключить Google',async()=>{await api('integrations/google',{method:'POST',body:{client_id:id.value.trim(),client_secret:secret.value,refresh_token:refresh.value,services:[...(gmail.checked?['gmail']:[]),...(docs.checked?['docs']:[])]}});secret.value='';refresh.value='';toast('Google подключён');await reload();},toast);
  if(!google?.connected)return;
  button(c,'Отключить Google от агента',async()=>{try{await api('integrations/google',{method:'DELETE'});await reload();toast('Доступ агента отключён; разрешение Google можно отозвать в аккаунте Google.');}catch(e){toast(e.message,true);}});
  function preview(title,text){const box=el('section',undefined,'integration-preview');box.append(el('h4',title),el('pre',text,'result-text'));button(box,'Создать задачу с этим текстом',()=>onImport({title:'Разобрать: '+title,description:text,status:'inbox'}));c.append(box);}
  if(google.services.includes('gmail')){const search=el('form',undefined,'settings-form'),q=field(search,'Поиск в Gmail','is:unread',{type:'text'});c.append(search);submit(search,'Прочитать до 5 писем',async()=>{const data=await api('integrations/google/gmail?q='+encodeURIComponent(q.value));if(!data.messages.length)toast('Писем не найдено');for(const m of data.messages)preview(m.subject,`От: ${m.from}\n${m.text}`);},toast);}
  if(google.services.includes('docs')){const doc=el('form',undefined,'settings-form'),id=field(doc,'Ссылка или ID Google Doc','',{type:'text'});c.append(doc);submit(doc,'Прочитать документ',async()=>{const value=id.value.trim().match(/\/document\/d\/([\w-]+)/)?.[1]||id.value.trim();const d=await api('integrations/google/docs/'+encodeURIComponent(value));preview(d.title,d.text);},toast);}
}
