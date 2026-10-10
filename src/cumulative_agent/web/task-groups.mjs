const node=(tag,cls,text)=>{const el=document.createElement(tag);if(cls)el.className=cls;if(text!==undefined)el.textContent=text;return el;};

// Cancel a hold when the finger moves: scrolling must never open settings.
export function onLongPress(element,open){
  let timer=null,start=null,held=false;
  const cancel=()=>{clearTimeout(timer);timer=null;};
  element.addEventListener('pointerdown',event=>{
    if(event.button!==0)return;
    held=false;start={x:event.clientX,y:event.clientY};cancel();
    timer=setTimeout(()=>{if(!element.isConnected)return;held=true;open();},550);
  });
  element.addEventListener('pointermove',event=>{if(start&&Math.hypot(event.clientX-start.x,event.clientY-start.y)>10)cancel();});
  for(const type of ['pointerup','pointercancel','pointerleave'])element.addEventListener(type,cancel);
  element.addEventListener('click',event=>{if(held){event.preventDefault();event.stopImmediatePropagation();held=false;}},true);
  element.addEventListener('contextmenu',event=>{event.preventDefault();cancel();if(!held){held=true;open();}});
  element.addEventListener('keydown',event=>{if(event.key==='F10'&&event.shiftKey){event.preventDefault();open();}});
}

export function createTaskGroups(root,{api,toast,renderRows,onProjectSettings,onSaved,isAuthorized,onAiConfigure}){
  const groups=new Map();let generation=0,activeProjectId=null;
  function create(project){
    const section=node('section','task-project');section.dataset.projectId=project.id;
    const heading=node('div','task-project-heading');
    const toggle=node('button','project-toggle');toggle.type='button';toggle.setAttribute('aria-expanded','false');
    const chevron=node('span','project-disclosure','›');chevron.setAttribute('aria-hidden','true');
    const name=node('span','project-name',project.name||project.id);toggle.append(chevron,name);
    const settings=node('button','project-options','⋯');settings.type='button';settings.setAttribute('aria-label','Настройки проекта: '+(project.name||project.id));
    settings.onclick=()=>onProjectSettings(project.id);onLongPress(toggle,()=>onProjectSettings(project.id));
    heading.append(toggle,settings);
    const body=node('div','task-project-body');body.id='project-tasks-'+project.id;body.hidden=true;toggle.setAttribute('aria-controls',body.id);
    const feedback=node('p','group-feedback');feedback.setAttribute('role','status');
    const list=node('div','project-task-list');list.setAttribute('role','group');list.setAttribute('aria-label','Задачи проекта: '+(project.name||project.id));
    const form=node('form','project-compose');form.setAttribute('aria-label','Новая задача в проекте: '+(project.name||project.id));
    const input=node('textarea','project-draft');input.rows=1;input.maxLength=40501;input.setAttribute('aria-label','Написать задачу в проекте: '+(project.name||project.id));input.setAttribute('enterkeyhint','done');
    const caret=node('span','task-caret');caret.setAttribute('aria-hidden','true');
    const save=node('button','draft-save','✓');save.type='submit';save.hidden=true;save.setAttribute('aria-label','Сохранить задачу в проекте: '+(project.name||project.id));
    const aiLabel=node('label','draft-ai-choice');
    const aiInput=node('input');aiInput.type='checkbox';aiInput.setAttribute('aria-label','С помощью AI в проекте: '+(project.name||project.id));
    aiLabel.append(aiInput,node('span',null,'AI'));aiLabel.hidden=true;
    form.append(input,caret,save,aiLabel);
    const pagination=node('div','group-pagination');pagination.hidden=true;
    const prev=node('button','link-button','← Назад'),next=node('button','link-button','Дальше →'),range=node('span');prev.type=next.type='button';pagination.append(prev,range,next);
    body.append(feedback,list,form,pagination);section.append(heading,body);
    const group={project,section,toggle,name,settings,body,list,feedback,form,input,save,pagination,prev,next,range,offset:0,request:0,page:null,signature:null,draftRequest:null,saving:false};
    section.addEventListener('pointerdown',()=>{activeProjectId=group.project.id;});
    toggle.onclick=()=>{const open=body.hidden;body.hidden=!open;toggle.setAttribute('aria-expanded',String(open));if(open)load(group);};
    prev.onclick=()=>{group.offset=Math.max(0,group.offset-50);load(group);};
    next.onclick=()=>{if(group.page?.next_offset!==null){group.offset=group.page.next_offset;load(group);}};
    function resize(){form.classList.toggle('has-draft',!!input.value);save.hidden=!input.value.trim();aiLabel.hidden=!input.value.trim();input.style.height='auto';input.style.height=Math.max(38,input.scrollHeight)+'px';}
    input.oninput=resize;
    aiInput.onchange=()=>{
      if(!aiInput.checked)return;
      const [title,...lines]=input.value.trim().split('\n');
      if(!title||title.length>500){aiInput.checked=false;toast('Добавьте название до 500 символов.',true);return;}
      const content=input.value;
      onAiConfigure({projectId:group.project.id,spec:{title,description:lines.join('\n'),status:'ready',execution_mode:'ai'},
        onCreated:()=>{if(input.value===content){input.value='';group.draftRequest=null;}aiInput.checked=false;resize();},
        onCancel:()=>{aiInput.checked=false;resize();}});
    };
    input.onkeydown=event=>{if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing){event.preventDefault();form.requestSubmit();}};
    form.onclick=event=>{if(!event.target.closest('button,label,input'))input.focus();};
    form.onsubmit=async event=>{
      event.preventDefault();const content=input.value.trim();if(!content||group.saving||!isAuthorized())return;
      const [title,...lines]=content.split('\n'),description=lines.join('\n');
      if(title.length>500||description.length>40000)return toast('Название — до 500 символов, детали — до 40 000.',true);
      const mode=aiInput.checked?'ai':'human';
      if(group.draftRequest?.content!==content||group.draftRequest?.mode!==mode)group.draftRequest={content,mode,body:{title,description,project:group.project.id,status:mode==='ai'?'ready':'inbox',execution_mode:mode,idempotency_key:'miniapp:'+crypto.randomUUID(),task_timezone:Intl.DateTimeFormat().resolvedOptions().timeZone||'UTC'}};
      const version=generation;group.saving=true;input.readOnly=true;aiInput.disabled=true;save.disabled=true;
      try{
        await api('tasks',{method:'POST',body:group.draftRequest.body});
        if(version!==generation||!isAuthorized())return;
        input.value='';aiInput.checked=false;group.draftRequest=null;resize();group.offset=0;await load(group);onSaved();input.focus();
      }catch(error){if(version===generation&&isAuthorized())toast(error.message,true);}
      finally{group.saving=false;input.readOnly=false;aiInput.disabled=false;save.disabled=false;}
    };
    groups.set(project.id,group);return group;
  }
  async function load(group){
    const request=++group.request,version=generation;
    try{
      const query=new URLSearchParams({status:'all',kind:'all',project:group.project.id,sort:'priority',hierarchical:'true',limit:'50',offset:String(group.offset)});
      const page=await api('task-list?'+query);
      if(version!==generation||request!==group.request||!isAuthorized())return;
      if(page.total&&group.offset>=page.total){group.offset=0;return load(group);}
      group.page=page;group.feedback.textContent='';
      const signature=JSON.stringify([page.items,page.depths]);
      if(group.signature!==signature){renderRows(group.list,page.items,page.depths);group.signature=signature;}
      group.pagination.hidden=page.total<=page.limit;group.prev.disabled=group.offset===0;group.next.disabled=page.next_offset===null;
      group.range.textContent=`${page.total?group.offset+1:0}–${group.offset+page.root_count} из ${page.total}`;
    }catch(error){if(version===generation&&request===group.request&&isAuthorized())group.feedback.textContent=error.message;}
  }
  return {
    async render(projects){
      const ids=new Set(projects.map(project=>project.id));
      for(const [id,group] of groups)if(!ids.has(id)){group.section.remove();groups.delete(id);}
      const sorted=[...projects].sort((a,b)=>Number(['other','resource_search'].includes(a.id))-Number(['other','resource_search'].includes(b.id))||(a.name||a.id).localeCompare(b.name||b.id,'ru'));
      sorted.forEach((project,index)=>{
        const group=groups.get(project.id)||create(project);group.project=project;group.name.textContent=project.name||project.id;
        const at=root.children[index];if(at!==group.section)root.insertBefore(group.section,at||null);
      });
      await Promise.all([...groups.values()].filter(group=>!group.body.hidden).map(load));
    },
    async expand(id){const group=groups.get(id);if(!group)return;activeProjectId=id;group.body.hidden=false;group.toggle.setAttribute('aria-expanded','true');await load(group);},
    focusDraft(){
      const group=groups.get(activeProjectId)||[...groups.values()].find(item=>!item.body.hidden)||groups.get('other')||groups.values().next().value;
      if(!group)return;
      activeProjectId=group.project.id;
      const opening=group.body.hidden;group.body.hidden=false;group.toggle.setAttribute('aria-expanded','true');
      // Focus during the tap itself so mobile WebViews can open the keyboard.
      group.input.focus({preventScroll:true});group.input.scrollIntoView({block:'nearest'});
      if(opening)load(group).then(()=>{if(document.activeElement===group.input)group.input.scrollIntoView({block:'nearest'});});
    },
    reset(){generation++;activeProjectId=null;groups.clear();root.replaceChildren();}
  };
}
