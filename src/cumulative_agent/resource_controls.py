import json
import math

from .config import Limits
from .domain import Model, Conflict


class ResourceControls:
    def __init__(self, service):self.s=service

    def snapshot(self):
        cfg=self.s.settings
        return {'revision':self.s.repo.get_setting('resource_revision',0),'limits':cfg.limits.model_dump(),
                'codex_allocation_percent':cfg.codex_allocation_percent,'codex_reserve_percent':cfg.codex_reserve_percent,
                'paused':self.s.repo.get_setting('paused',False),'background_enabled':self.s.repo.get_setting('background_enabled',True),
                'telegram_notifications':self.s.repo.get_setting('telegram_notifications',False),
                'openrouter_daily_ranking':cfg.openrouter_daily_ranking,'openrouter_selection':self.s.repo.get_setting('openrouter_daily_selection',{}),
                'interaction_channel':'webapp','routing':'rules','heavy_model':'gpt-6.1-sol','heavy_effort':'high'}

    def commit(self, revision, change):
        with self.s.repo.transaction():
            current=self.s.repo.get_setting('resource_revision',0)
            if revision!=current:raise Conflict('Настройки изменились. Обновите вкладку ресурсов.')
            state=self.s.repo.get_setting('resource_settings',{})
            change(state)
            self.s.repo.set_setting('resource_settings',state)
            self.s.repo.set_setting('resource_revision',current+1)
            self.s.repo.event('resource_settings_updated',revision=current+1)
        self.s.worker.wake()

    def update(self, spec):
        cfg=self.s.settings
        values=spec.model_dump(exclude={'revision'},exclude_unset=True)
        limits=Limits.model_validate({**cfg.limits.model_dump(),**values.get('limits',{})})
        allocation=values.get('codex_allocation_percent',cfg.codex_allocation_percent)
        reserve=values.get('codex_reserve_percent',cfg.codex_reserve_percent)
        def change(state):
            state.update(limits=limits.model_dump(),codex_allocation_percent=allocation,codex_reserve_percent=reserve)
            if 'openrouter_daily_ranking' in values:state['openrouter_daily_ranking']=values['openrouter_daily_ranking']
            for name in ['paused','background_enabled','telegram_notifications']:
                if name in values:self.s.repo.set_setting(name,values[name])
            observation=self.s.repo.one("SELECT payload FROM resource_observations WHERE provider='chatgpt_codex'")
            if observation:
                data=json.loads(observation['payload']);data['status']='settings_changed'
                self.s.repo.execute("UPDATE resource_observations SET payload=? WHERE provider='chatgpt_codex'",(json.dumps(data),))
        self.commit(spec.revision,change)
        cfg.limits=limits;cfg.codex_allocation_percent=allocation;cfg.codex_reserve_percent=reserve
        if 'openrouter_daily_ranking' in values:cfg.openrouter_daily_ranking=values['openrouter_daily_ranking']
        return self.snapshot()

    def model(self, model_id, spec):
        values=spec.model_dump(exclude={'revision'},exclude_unset=True)
        updated={}
        def change(state):
            old=next((m for m in self.s.repo.models() if m.id==model_id),None)
            if not old:raise KeyError(model_id)
            if self.s.repo.one("SELECT id FROM task_runs WHERE model=? AND status='running'",(model_id,)):
                raise Conflict('Дождитесь завершения текущего запуска этой модели.')
            model=Model.model_validate({**old.model_dump(),**values})
            if model.provider=='chatgpt_codex' and model.id!='gpt-6.1-sol' and model.enabled:
                raise ValueError('Для Plus разрешена только gpt-6.1-sol High')
            state.setdefault('models',{})[model_id]=model.model_dump(mode='json')
            if 'enabled' in values:state.setdefault('manual_model_enabled',{})[model_id]=model.enabled
            self.s.repo.execute('UPDATE models SET payload=? WHERE id=?',(model.model_dump_json(),model_id))
            self.s.repo.set_setting('model_config:'+model_id,model.model_dump(mode='json'))
            updated['model']=model
        self.commit(spec.revision,change)
        model=updated['model']
        self.s.settings.models=[m for m in self.s.settings.models if m.id!=model_id]+[model]
        return model

    def remove_model(self,model_id,revision):
        def change(state):
            row=self.s.repo.one('SELECT payload FROM models WHERE id=?',(model_id,))
            if not row:raise KeyError(model_id)
            if self.s.repo.one("SELECT id FROM task_runs WHERE model=? AND status='running'",(model_id,)):
                raise Conflict('Дождитесь завершения запуска этой модели перед удалением.')
            deleted=set(state.get('deleted_models',[]));deleted.add(model_id)
            state['deleted_models']=sorted(deleted)
            state.setdefault('deleted_model_configs',{})[model_id]=json.loads(row['payload'])
            state.setdefault('models',{}).pop(model_id,None)
            self.s.repo.execute('DELETE FROM models WHERE id=?',(model_id,))
            self.s.repo.execute('DELETE FROM settings WHERE key=?',('model_config:'+model_id,))
            self.s.repo.event('model_removed',model=model_id)
        self.commit(revision,change)
        self.s.settings.models=[m for m in self.s.settings.models if m.id!=model_id]
        return {'removed':model_id,'history_retained':True}

    async def catalog(self):
        response=await self.s.client.get('https://openrouter.ai/api/v1/models',timeout=20)
        if response.status_code!=200:raise ValueError('Каталог OpenRouter временно недоступен')
        if len(response.content)>10_000_000:raise ValueError('Каталог OpenRouter слишком большой')
        catalog=response.json()
        if not isinstance(catalog,dict) or not isinstance(catalog.get('data'),list):
            raise ValueError('Каталог OpenRouter вернул некорректные данные')
        rows=[]
        for m in catalog['data']:
            try:
                if not isinstance(m.get('id'),str) or not 1<=len(m['id'])<=200:continue
                inp=float(m['pricing']['prompt'])*1_000_000;out=float(m['pricing']['completion'])*1_000_000
                if not math.isfinite(inp) or not math.isfinite(out) or inp<0 or out<0:continue
                context=int(m['context_length'])
                if context<128:continue
                maximum=(m.get('top_provider') or {}).get('max_completion_tokens')
                maximum=int(maximum) if maximum is not None else None
                if maximum is not None and maximum<1:continue
                rows.append({'id':m['id'],'name':m.get('name',m['id']),'input_price':inp,'output_price':out,'context_size':context,
                    'max_output_tokens':maximum,'free':inp==out==0})
            except (ValueError,TypeError,KeyError,OverflowError,AttributeError):continue
        native=next((m for m in self.s.settings.models if m.provider=='chatgpt_codex' and m.id=='gpt-6.1-sol'),None)
        saved=self.s.repo.get_setting('resource_settings',{}).get('deleted_model_configs',{}).get('gpt-6.1-sol')
        if not native and saved:native=Model.model_validate(saved)
        if native:
            rows.insert(0,{'id':native.id,'name':'ChatGPT Plus · GPT‑6.1 Sol High','provider':'chatgpt_codex','input_price':0,'output_price':0,
                'context_size':native.context_size,'max_output_tokens':native.max_output_tokens,'free':True})
        return rows

    def provider(self,provider_id,spec):
        values=spec.model_dump(exclude={'revision'},exclude_unset=True)
        updated={}
        def change(state):
            row=self.s.repo.one('SELECT payload FROM providers WHERE id=?',(provider_id,))
            if not row:raise KeyError(provider_id)
            if self.s.repo.one("SELECT id FROM task_runs WHERE provider=? AND status='running'",(provider_id,)):
                raise Conflict('Дождитесь завершения запуска этого провайдера.')
            merged={**state.setdefault('providers',{}).get(provider_id,{}),**values}
            state['providers'][provider_id]=merged
            self.s.repo.execute('UPDATE providers SET payload=? WHERE id=?',(json.dumps({**json.loads(row['payload']),**values}),provider_id))
            self.s.repo.set_setting('provider_override:'+provider_id,merged)
            updated.update(merged)
        self.commit(spec.revision,change)
        return updated

    async def add_model(self, model_id, revision):
        entry=next((m for m in await self.catalog() if m['id']==model_id),None)
        if not entry:raise ValueError('Модель отсутствует в каталоге OpenRouter')
        provider=entry.get('provider','openrouter')
        model=Model(id=model_id,provider=provider,enabled=False,input_price=entry['input_price'],output_price=entry['output_price'],
            context_size=entry['context_size'],max_output_tokens=min(2048,entry['max_output_tokens'] or 2048),capabilities=['general'],groups=['general','cheap'] if entry['free'] else ['general'])
        if provider=='chatgpt_codex':
            model.capabilities=['general','coding','reasoning','tools'];model.groups=['reasoning'];model.latency=120
        def change(state):
            if self.s.repo.one('SELECT id FROM models WHERE id=?',(model_id,)):
                raise Conflict('Модель уже добавлена в реестр')
            state['deleted_models']=[key for key in state.get('deleted_models',[]) if key!=model_id]
            state.get('deleted_model_configs',{}).pop(model_id,None)
            state.setdefault('models',{})[model_id]=model.model_dump(mode='json')
            state.setdefault('manual_model_enabled',{})[model_id]=False
            self.s.repo.execute('INSERT INTO models VALUES(?,?)',(model.id,model.model_dump_json()))
            self.s.repo.set_setting('model_config:'+model.id,model.model_dump(mode='json'))
        self.commit(revision,change)
        self.s.settings.models.append(model)
        return model
