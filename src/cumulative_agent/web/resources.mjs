import {el,renderGlobalSettings,renderModelEditor,renderCatalog} from './settings.mjs';
const view={tab:'models',model:null,catalog:false,search:''};
export function selectResourceTab(tab){view.tab=tab==='limits'?'limits':'models';}
const money=value=>'$'+new Intl.NumberFormat('en-US',{maximumFractionDigits:4}).format(value);
const shortName=model=>model.id.split('/').at(-1).replace(/:free$/,'');

export function renderResources(root,data,handlers) {
  // Refresh data while keeping the currently selected section and model.
  root.querySelector('dialog[open]')?.close();
  const fragment=document.createDocumentFragment(),overview=el('div',undefined,'resource-overview');
  const summary=(label,value)=>{const box=el('div');box.append(el('span',label,'overview-label'),el('strong',value));overview.append(box);};
  summary('Модели',`${data.models.filter(m=>m.enabled).length} из ${data.models.length} включены`);
  summary('Расход за день',money(data.budgets.daily.used)+' / '+money(data.budgets.daily.limit));
  if(data.chat_usage?.turns)summary('Чат · сегодня',`${money(data.chat_usage.cost||0)} · ${data.chat_usage.turns} ответов`);
  const quota=data.observations?.chatgpt_codex?.limits||{},windows=[quota.primary,quota.secondary].filter(Boolean);
  const windowFor=(min,max)=>windows.find(w=>w.windowDurationMins>=min&&w.windowDurationMins<max);
  const remaining=w=>w?`${Math.max(0,100-w.usedPercent)}%`:'n/a';
  const month=windowFor(20000,50000);
  summary('Codex',`5 ч ${remaining(windowFor(240,420))} · неделя ${remaining(windowFor(9000,20000))}${month?' · месяц '+remaining(month):''}`);
  fragment.append(overview);
  const tabs=el('div',undefined,'resource-tabs');tabs.setAttribute('role','tablist');tabs.setAttribute('aria-label','Разделы ресурсов');fragment.append(tabs);
  const panels={};
  for(const [id,title] of [['models','Модели'],['limits','Лимиты']]) {
    const tab=el('button',title);tab.type='button';tab.dataset.resourceTab=id;tab.id='resource-tab-'+id;tab.setAttribute('role','tab');tab.setAttribute('aria-controls','resource-section-'+id);tabs.append(tab);
    const panel=el('section',undefined,'resource-section');panel.id='resource-section-'+id;panel.setAttribute('role','tabpanel');panel.setAttribute('aria-labelledby',tab.id);panels[id]=panel;fragment.append(panel);
    tab.onclick=()=>{view.tab=id;for(const [key,node] of Object.entries(panels))node.hidden=key!==id;for(const button of tabs.children){const active=button.dataset.resourceTab===id;button.setAttribute('aria-selected',String(active));button.tabIndex=active?0:-1;}handlers.onNavigate?.();};
    tab.onkeydown=event=>{if(['ArrowRight','ArrowLeft','Home','End'].includes(event.key)){event.preventDefault();const choices=[...tabs.children],current=choices.indexOf(tab);const next=event.key==='Home'?0:event.key==='End'?choices.length-1:(current+(event.key==='ArrowRight'?1:-1)+choices.length)%choices.length;choices[next].click();choices[next].focus();}};
  }
  function closePopup(dialog) {view.model=null;view.catalog=false;dialog.close();dialog.remove();handlers.onClose?.();}
  function popup(title,subtitle,build) {
    root.querySelector('dialog')?.remove();const dialog=el('dialog',undefined,'resource-dialog');dialog.setAttribute('aria-label',title);
    const header=el('div',undefined,'resource-dialog-header'),names=el('div');names.append(el('h2',title));if(subtitle)names.append(el('p',subtitle,'field-note'));
    const close=el('button','×','icon-button');close.type='button';close.setAttribute('aria-label','Закрыть настройки');close.onclick=()=>closePopup(dialog);header.append(names,close);
    const body=el('div',undefined,'resource-dialog-body');dialog.append(header,body);root.append(dialog);dialog.addEventListener('cancel',event=>{event.preventDefault();closePopup(dialog);});build(body);dialog.showModal();
  }
  function openModel(model) {
    view.model=model.id;view.catalog=false;
    popup(shortName(model),model.id,body=>renderModelEditor(body,model,data,{...handlers,onDelete:()=>{view.model=null;}}));
  }
  function openCatalog() {
    view.catalog=true;view.model=null;
    popup('Добавить модель',null,body=>renderCatalog(body,data,{...handlers,onAdded:id=>{view.catalog=false;view.model=id;}}));
  }
  const tools=el('div',undefined,'resource-model-toolbar'),search=el('input');search.type='search';search.placeholder='Найти модель';search.setAttribute('aria-label','Поиск подключённых моделей');search.value=view.search;
  const add=el('button','+ Добавить модель','button secondary');add.type='button';add.onclick=openCatalog;tools.append(search,add);panels.models.append(tools);
  const list=el('div',undefined,'compact-model-list');panels.models.append(list);
  function drawModels() {
    list.replaceChildren();const models=data.models.filter(m=>m.id.toLowerCase().includes(view.search.toLowerCase()));
    for(const model of models) {
      const row=el('button',undefined,'compact-model-row');row.type='button';row.dataset.modelId=model.id;row.setAttribute('aria-label','Настроить '+shortName(model));
      const title=el('div',undefined,'compact-model-title');title.append(el('strong',shortName(model)));
      const provider=model.provider==='chatgpt_codex'?'ChatGPT Plus · High':model.provider==='openrouter'?'OpenRouter':model.provider;
      title.append(el('span',provider+(model.provider==='chatgpt_codex'?'':model.input_price+model.output_price===0?' · бесплатно':` · ${money(model.input_price)} / ${money(model.output_price)} за 1М`),'field-note'));
      if(data.settings.openrouter_daily_ranking && model.provider==='openrouter') {
        const selected=data.settings.openrouter_selection;
        if(model.id===selected?.primary)title.append(el('span','Основная · ежедневный рейтинг','field-note'));
        else if(model.id===selected?.fallback)title.append(el('span','Резерв','field-note'));
      }
      const state=el('span',model.enabled?'Включена':'Выключена','model-state '+(model.enabled?'enabled':''));row.append(title,state,el('span','›','model-chevron'));row.onclick=()=>openModel(model);list.append(row);
    }
    if(!models.length)list.append(el('p',data.models.length?'Модель не найдена':'Моделей пока нет. Добавьте из каталога.','field-note'));
  }
  search.oninput=()=>{view.search=search.value;drawModels();};drawModels();
  renderGlobalSettings(panels.limits,data,handlers);
  root.replaceChildren(fragment);
  tabs.querySelector('[data-resource-tab="'+view.tab+'"]').click();
  const selected=data.models.find(m=>m.id===view.model);
  if(selected)openModel(selected);else if(view.catalog)openCatalog();else view.model=null;
}
