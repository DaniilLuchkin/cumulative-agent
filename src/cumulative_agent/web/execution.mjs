const stages = {context:'Чтение выбранных файлов',worktree:'Рабочая копия',analysis:'Анализ',model:'Запрос к модели',patch:'Подготовка patch',tests:'Проверка тестами',commit:'Коммит и обновление проекта',push:'Отправка в Git',deploy:'Редеплой проекта',review:'Ревью',local:'Локальная проверка',finished:'Завершение'};
const statuses = {done:'Готово',passed:'Пройдено',running:'Выполняется',pending:'Требует решения',unverified:'Не подтверждено',failed:'Ошибка',cancelled:'Отменено',yielded:'Фон приостановлен'};
const money = n => '$' + Number(n || 0).toFixed(6);
function node(tag,text,className='') { const n=document.createElement(tag); n.textContent=text; n.className=className; return n; }
function report(run) {
  try {
    const value=JSON.parse(run.result);
    const delivery=run.delivery||value?.delivery;
    if(Array.isArray(value.tests)&&delivery){
      const push={pushed:'отправлено',awaiting_github:'ожидает подключения GitHub',awaiting_remote:'ожидает настройки remote',pending:'ожидает отправки'};
      return `${value.summary||'Код обновлён'}\n\nФайлы: ${(value.changed_files||[]).join(', ')}\nТесты: ${value.tests_passed?'пройдены':'не пройдены'}\nКоммит: ${delivery.commit}\nВетка: ${delivery.branch}\nPush: ${push[delivery.push_status]||delivery.push_status}\nРедеплой: ${delivery.deploy_status==='deployed'?'готово':delivery.deploy_status}`;
    }
    if (Array.isArray(value.tests)) return `${value.summary || 'Проверка проекта завершена'}\n\nФайлы: ${(value.changed_files || []).join(', ') || 'без изменений'}\nТесты: ${value.tests_passed ? 'пройдены' : 'результат не подтверждён'}\n` + value.tests.map(t=>`${(t.command || []).join(' ')}: ${t.status}\n${t.output || t.reason || ''}`).join('\n') + (value.review_required ? '\nPatch ожидает вашего ревью. Основной проект не изменён.' : '');
    if (value && typeof value==='object') {
      const {summary,...details}=value;
      if(typeof summary==='string')return summary+(Object.keys(details).length ? '\n\nДетали выполнения:\n'+JSON.stringify(details,null,2) : '');
      return JSON.stringify(value,null,2);
    }
  } catch {}
  return run.result || run.error || 'Агент ещё работает.';
}
export function renderExecution(root, detail, {download,rate,onChat}) {
  const opened=new Set([...root.querySelectorAll('details[open]')].map(item=>item.dataset.runId || 'history'));
  root.replaceChildren();
  const task=detail.task, lastRun=detail.runs.at(-1);
  const completedRun=detail.runs.filter(run=>run.status==='done'&&run.result).at(-1);
  if(completedRun||task.status==='done'){
    const outcome=node('button','','task-outcome');outcome.type='button';outcome.setAttribute('aria-label','Открыть чат по итогам задачи');
    outcome.append(node('span',task.status==='done'?'Итоги выполнения':'Предыдущие итоги','outcome-heading'));
    outcome.append(node('span',completedRun?report(completedRun).slice(0,1200):'Вы отметили задачу выполненной вручную.','outcome-text'));
    outcome.append(node('span','Уточнить или дополнить в чате →','outcome-link'));outcome.onclick=()=>onChat?.();root.append(outcome);
  }else{
    root.append(node('p',task.status==='running'?'Агент выполняет задачу. Итоги появятся здесь после завершения.':task.description||'Итоги появятся здесь после выполнения задачи.','task-overview'));
  }
  const currentStages=detail.stages?.filter(stage=>stage.run_id===lastRun?.id) || [];
  if(task.status==='running' || lastRun || task.status==='blocked') {
    const panel=document.createElement('section');panel.className='execution-panel '+(task.status==='running'?'is-running':task.status==='failed'||lastRun?.status==='failed'&&task.status!=='done'?'is-failed':task.status==='blocked'?'is-blocked':'is-done');
    panel.setAttribute('role','status');
    if(task.status==='running') {
      const current=currentStages.findLast(stage=>stage.status==='running') || currentStages.at(-1);
      panel.append(node('h3','Задача выполняется','execution-heading'));
      panel.append(node('p',current ? `Сейчас: ${stages[current.name] || current.name}` : 'Агент начал работу. Ожидаем первый этап.','execution-message'));
      const progress=document.createElement('div');progress.className='execution-activity';progress.setAttribute('aria-label','Выполнение продолжается');panel.append(progress);
    } else if(task.status==='failed') {
      panel.append(node('h3','Не удалось выполнить','execution-heading'));
      panel.append(node('p',lastRun?.error || 'Причина пока не указана. Откройте детали запуска ниже.','execution-message'));
    } else if(task.status==='blocked') {
      panel.append(node('h3','Выполнение ожидает','execution-heading'));
      panel.append(node('p','Причина ожидания указана выше. После её устранения агент сможет продолжить работу.','execution-message'));
    } else if(task.status==='ready' && lastRun?.status==='failed') {
      panel.append(node('h3','Ожидает повторной попытки','execution-heading'));
      panel.append(node('p',lastRun.error || 'Предыдущий запуск не удался. Повторная попытка стоит в очереди.','execution-message'));
    } else if(lastRun?.status==='done' && task.status==='done') {
      panel.append(node('h3','Задача выполнена','execution-heading'));
      panel.append(node('p',`Завершена ${new Date(lastRun.finished_at || lastRun.started_at).toLocaleString('ru-RU')}`,'execution-message'));
    } else if(task.status==='cancelled') {
      panel.append(node('h3','Выполнение отменено','execution-heading'));
    } else if(lastRun) {
      panel.append(node('h3',statuses[lastRun.status] || 'Последний запуск','execution-heading'));
    }
    root.append(panel);
  }
  if(lastRun?.result && lastRun.status!=='running' && lastRun.status!=='yielded') {
    const result=document.createElement('section');result.className='execution-result';
    result.append(node('h3',task.status==='failed'?'Что удалось сделать':'Результат','execution-section-title'));
    result.append(node('pre',report(lastRun)));
    root.append(result);
  }
  if(lastRun) {
    const section=document.createElement('section');section.className='execution-steps';
    section.append(node('h3',task.status==='running'?'Ход выполнения':'Как выполнялось','execution-section-title'));
    section.append(node('p',lastRun.model ? `Исполнитель: ${lastRun.model}${lastRun.provider ? ' · '+lastRun.provider : ''}` : 'Исполнитель: локальный агент','field-note'));
    if(currentStages.length){
      const list=document.createElement('ol');list.className='execution-stages';
      const latest=new Map();for(const stage of currentStages)latest.set(stage.name,stage);
      for(const stage of latest.values()) {
        const item=node('li',`${stages[stage.name] || stage.name} · ${statuses[stage.status] || stage.status}`);
        item.className='stage-'+stage.status;list.append(item);
      }
      section.append(list);
    }
    root.append(section);
  }
  const total=detail.runs.reduce((n,r)=>n+Number(r.charged_cost ?? r.reserved_cost ?? 0),0);
  root.append(node('p',`Расходы и активные резервы: ${money(total)}`,'field-note'));
  for(const artifact of detail.artifacts || []) {
    const button=node('button',artifact.kind==='patch' ? 'Скачать patch' : 'Скачать отчёт','button secondary');button.type='button';button.onclick=()=>download(artifact.id);root.append(button);
  }
  for(const run of [...detail.runs].reverse()) {
    const box=document.createElement('details');
    box.dataset.runId=run.id;box.open=opened.has(run.id);
    box.append(node('summary',`${run.id===lastRun?.id?'Детали последнего запуска':'Предыдущий запуск'} · ${statuses[run.status] || run.status} · ${new Date(run.started_at).toLocaleString('ru-RU')}`));
    box.append(node('p',`${run.model || 'Локально'} · ${money(run.charged_cost ?? run.reserved_cost)} · токены ${run.input_tokens ?? '—'} / ${run.output_tokens ?? '—'}`,'field-note'));
    const reasons=run.decision?.routing?.reasons;
    if(reasons?.length) { const explanation=document.createElement('details'); explanation.append(node('summary','Почему выбрана эта модель'),node('p',reasons.join('\n'),'routing-reasons'));box.append(explanation); }
    box.append(node('pre',report(run)));
    if(run.model && ['done','yielded'].includes(run.status)) {
      const ratings=node('div','Оценка результата: ','rating-actions');
      for(const [label,value] of [['Полезно',1],['Частично',0.5],['Не помогло',0]]) {const button=node('button',label,'button secondary');button.type='button';button.onclick=()=>rate(run.id,value);ratings.append(button);}
      if(run.quality_score!==null) ratings.append(node('span',String(run.quality_score),'field-note'));box.append(ratings);
    }
    root.append(box);
  }
  const history=document.createElement('details');history.open=opened.has('history');history.append(node('summary','История задачи'));
  const labels={task_created:'Создана',task_updated:'Изменена',task_control:'Изменён статус',task_cancel_requested:'Запрошена отмена',task_retried:'Создан повторный запуск',run_finished:'Запуск завершён',run_claimed:'Запуск начат',task_waiting:'Ожидание',run_stage:'Этап выполнения'};
  const list=document.createElement('ol');list.className='execution-history';
  for(const event of detail.events || []) {
    const changes=event.metadata?.changes || {};
    const text=Object.entries(changes).map(([key,value])=>`${key}: ${value.before ?? '—'} → ${value.after ?? '—'}`).join('; ');
    list.append(node('li',`${new Date(event.created_at).toLocaleString('ru-RU')} · ${labels[event.kind] || event.kind}${text ? '\n'+text : ''}`));
  }
  history.append(list);root.append(history);
}
