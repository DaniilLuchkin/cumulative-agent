const el=(tag,text,cls)=>{const node=document.createElement(tag);if(text!==undefined)node.textContent=text;if(cls)node.className=cls;return node;};
const builtin=new Set(['other','resource_search']);

export function renderProjects(root,data,{api,reload,toast,onTasks,onNewTask}){
  root.replaceChildren();
  const list=el('div',undefined,'projects-list');root.append(list);
  const sorted=[...data.projects].sort((a,b)=>Number(builtin.has(a.id))-Number(builtin.has(b.id))||(b.last_activity||'').localeCompare(a.last_activity||'')||a.name.localeCompare(b.name));
  for(const project of sorted){
    const card=el('article',undefined,'project-card');
    const heading=el('div',undefined,'project-card-heading');
    const title=el('h2',project.name||project.id);heading.append(title);
    const type=builtin.has(project.id)?'Системный':project.path?'На сервере':project.git_repo?'На GitHub':'Личный список';
    heading.append(el('span',type,'project-kind'));card.append(heading);
    if(project.description)card.append(el('p',project.description,'muted'));
    const meta=el('div',undefined,'project-card-meta');
    const counts=data.counts[project.id]||{total:0,active:0};
    meta.append(el('span',`${counts.active} активных · ${counts.total} всего`));
    if(project.last_activity){const d=new Date(project.last_activity);if(!Number.isNaN(d.getTime()))meta.append(el('span','Изменён '+d.toLocaleDateString('ru-RU')));}
    card.append(meta);
    if(project.path)card.append(el('p',project.path,'project-path'));
    const actions=el('div',undefined,'project-card-actions');
    const tasks=el('button','Задачи','button secondary');tasks.type='button';tasks.onclick=()=>onTasks(project.id);actions.append(tasks);
    const add=el('button','+ Задача','button secondary');add.type='button';add.onclick=()=>onNewTask(project.id);actions.append(add);
    if(project.git_repo){const link=el('a','GitHub ↗','button secondary');link.href=project.git_repo;link.target='_blank';link.rel='noopener noreferrer';actions.append(link);}
    else if(data.github.connected){
      const link=el('button','Сопоставить GitHub','button secondary');link.type='button';actions.append(link);
      link.onclick=async()=>{link.disabled=true;try{
        const repos=await api('integrations/github/repos');
        const dialog=el('dialog',undefined,'resource-dialog');dialog.setAttribute('aria-label','Сопоставить GitHub');
        const body=el('div',undefined,'resource-dialog-body');dialog.append(body);
        body.append(el('h2','Сопоставить с GitHub'));
        const select=el('select');select.setAttribute('aria-label','Репозиторий GitHub');
        for(const repo of repos)select.add(new Option(repo.full_name,repo.url));
        body.append(select);
        const controls=el('div',undefined,'task-actions');const cancel=el('button','Отмена','button secondary');cancel.type='button';
        cancel.onclick=()=>{dialog.close();dialog.remove();};
        const save=el('button','Сопоставить','button primary');save.type='button';
        save.onclick=async()=>{save.disabled=true;try{await api(`projects/${encodeURIComponent(project.id)}/github`,{method:'PATCH',body:{url:select.value}});cancel.click();toast('GitHub-репозиторий сопоставлен');await reload();}catch(error){toast(error.message,true);save.disabled=false;}};
        controls.append(cancel,save);body.append(controls);document.body.append(dialog);dialog.showModal();
        dialog.addEventListener('cancel',event=>{event.preventDefault();cancel.click();});
      }catch(error){toast(error.message,true);}finally{link.disabled=false;}};
    }
    card.append(actions);list.append(card);
    if(!builtin.has(project.id)&&(project.path||project.git_repo)){
      const details=el('details',undefined,'project-settings editor-advanced');details.append(el('summary','Настроить работу агента'));card.append(details);
      const form=el('form',undefined,'settings-form');details.append(form);
      const enabledLabel=el('label','Разрешить работу агента с кодом');
      const enabled=el('input');enabled.type='checkbox';enabled.checked=project.allowed_actions.includes('code_patch');enabledLabel.prepend(enabled);form.append(enabledLabel);
      function field(label,value){const wrapper=el('label',label);const input=el('input');input.value=value;wrapper.append(input);form.append(wrapper);return input;}
      const read=field('Пути чтения, через запятую',(project.context_paths?.length?project.context_paths:['src/**','app/**','tests/**']).join(', '));
      const edit=field('Пути изменения, через запятую',(project.editable_paths?.length?project.editable_paths:['src/**','app/**','tests/**']).join(', '));
      const test=field('Команда проверки (без shell)',project.test_commands?.[0]?.join(' ')||'');
      if(project.local_deploy_target)form.append(el('p','Локальный редеплой настроен автоматически: сборка, обновление запущенного приложения и проверка готовности.','field-note'));
      const deliveryLabel=el('label','После успешных тестов: коммит, push и редеплой');
      const delivery=el('input');delivery.type='checkbox';delivery.checked=project.automatic_delivery!==false;deliveryLabel.prepend(delivery);form.append(deliveryLabel);
      const remote=field('Git remote',project.git_remote||'origin');
      const quote=arg=>/^[A-Za-z0-9_./:=-]+$/.test(arg)?arg:'"'+arg.replace(/\\/g,'\\\\').replace(/"/g,'\\"')+'"';
      const deploy=field(project.local_deploy_target?'Своя команда вместо настроенного редеплоя (необязательно)':'Команда редеплоя (без shell)',project.deploy_commands?.[0]?.map(quote).join(' ')||'');
      deploy.placeholder=project.local_deploy_target?'Уже настроено на сервере':'Например: /usr/local/bin/redeploy-my-project';
      const timeout=field('Максимальное время редеплоя, секунд',String(project.deploy_timeout_seconds||300));timeout.type='number';timeout.min='1';timeout.max='3600';
      form.append(el('p','Изменения обновят текущую рабочую ветку проекта. Без подключения GitHub коммит и редеплой выполнятся локально, а push дождётся подключения. Команда редеплоя должна завершаться только после готовности приложения и допускать повторный запуск. Для редеплоя нужен локальный путь проекта.','field-note'));
      const save=el('button','Сохранить','button primary');save.type='submit';form.append(save);
      form.onsubmit=async event=>{event.preventDefault();save.disabled=true;try{
        const paths=value=>value.split(',').map(v=>v.trim()).filter(Boolean);
        await api(`projects/${encodeURIComponent(project.id)}/setup`,{method:'PATCH',body:{allow_coding:enabled.checked,context_paths:paths(read.value),editable_paths:paths(edit.value),test_command:test.value.trim(),automatic_delivery:delivery.checked,git_remote:remote.value.trim(),deploy_command:deploy.value.trim(),deploy_timeout_seconds:Number(timeout.value)}});
        toast('Настройки проекта сохранены');await reload();
      }catch(error){toast(error.message,true);save.disabled=false;}};
    }
  }
  const add=el('details',undefined,'project-add');root.prepend(add);
  add.append(el('summary','Добавить проект','project-add-button'));
  const form=el('form',undefined,'settings-form');add.append(form);
  for(const [id,label,placeholder] of [['name','Название','Мой проект'],['path','Путь на сервере (если есть)','/home/ubuntu/projects/my-project'],['url','Ссылка GitHub (если есть)','https://github.com/owner/repo']]){
    const field=el('label',label);const input=el('input');input.name=id;input.placeholder=placeholder;input.maxLength=id==='name'?120:500;field.append(input);form.append(field);
  }
  form.elements.name.required=true;
  const submit=el('button','Добавить проект','button primary');submit.type='submit';form.append(submit);
  form.onsubmit=async event=>{event.preventDefault();submit.disabled=true;try{
    const name=form.elements.name.value.trim(),path=form.elements.path.value.trim(),url=form.elements.url.value.trim();
    const candidate=url.split('/').filter(Boolean).at(-1)||path.split('/').filter(Boolean).at(-1)||name;
    let id=candidate.toLowerCase().replace(/\.git$/,'').replace(/[^a-z0-9_-]+/g,'-').replace(/^-|-$/g,'').slice(0,70)||'project';
    if((data.knownProjects||data.projects).some(project=>project.id===id))id+='-'+crypto.randomUUID().slice(0,6);
    await api('projects',{method:'POST',body:{id,name,path:path||null,git_repo:url||null}});
    toast('Проект добавлен');await reload();
  }catch(error){toast(error.message,true);submit.disabled=false;}};
}
