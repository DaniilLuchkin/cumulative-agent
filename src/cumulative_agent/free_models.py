"""Daily public recommendations, corroborated against OpenRouter's catalog."""
import asyncio
import json
import re
from datetime import datetime, timedelta, timezone

from .domain import Model, now
from .observations import numeric


RANKING_URL = 'https://shir-man.com/api/free-llm/top-models'
CATALOG_URL = 'https://openrouter.ai/api/v1/models'
FALLBACK = 'openrouter/free'


def free_catalog_model(entry):
    """Only accept free, unexpired text generation models from the official API."""
    identifier = entry['id']
    if identifier != FALLBACK and not re.fullmatch(r'[\w.-]+/[\w.-]+:free', identifier):
        raise ValueError('Not a free model ID')
    prices = entry['pricing']
    if 'prompt' not in prices or 'completion' not in prices or any(numeric(v) != 0 for v in prices.values()):
        raise ValueError('Nonzero price')
    if 'text' not in entry['architecture']['output_modalities']:
        raise ValueError('Not a text model')
    context = int(numeric(entry['context_length']))
    if context < 8192:
        raise ValueError('Insufficient context')
    expiry = entry.get('expiration_date')
    if expiry and datetime.fromisoformat(expiry).date() <= datetime.now(timezone.utc).date():
        raise ValueError('Expired model')
    maximum = entry.get('top_provider', {}).get('max_completion_tokens')
    output = min(2048, int(numeric(maximum))) if maximum is not None else 2048
    caps = ['general', 'coding']
    parameters = entry.get('supported_parameters', [])
    if 'reasoning' in parameters: caps.append('reasoning')
    # These runs use the text-only adapter; do not advertise executable tools/vision.
    return Model(id=identifier, enabled=True, context_size=context, max_output_tokens=output,
                 capabilities=caps, groups=['cheap', 'general', 'coding'], requests_per_minute=2)


class DailyFreeModels:
    def __init__(self, service):
        self.s = service
        self.pending = None

    def schedule(self):
        if not self.s.settings.openrouter_daily_ranking or not self.s.settings.openrouter_api_key:
            return
        if self.s.repo.get_setting('paused', False): return
        if self.pending and not self.pending.done(): return
        current = datetime.now(timezone.utc)
        state = self.s.repo.get_setting('openrouter_daily_selection', {})
        if state.get('checked_at', '')[:10] == current.date().isoformat(): return
        last = state.get('attempted_at')
        if last and current - datetime.fromisoformat(last) < timedelta(hours=1): return
        # Public metadata refresh runs concurrently, without delaying user tasks.
        self.pending = asyncio.create_task(self.refresh())

    async def refresh(self):
        if not self.s.settings.openrouter_daily_ranking:
            return {'status': 'disabled'}
        repo = self.s.repo
        with repo.transaction():
            state = repo.get_setting('openrouter_daily_selection', {})
            state['attempted_at'] = now()
            repo.set_setting('openrouter_daily_selection', state)
        try:
            ranking_response, catalog_response = await asyncio.gather(
                self.s.client.get(RANKING_URL, timeout=15),
                self.s.client.get(CATALOG_URL, timeout=15))
            ranking_response.raise_for_status(); catalog_response.raise_for_status()
            if len(ranking_response.content) > 1_000_000 or len(catalog_response.content) > 10_000_000:
                raise ValueError('Oversized metadata')
            ranking = ranking_response.json()
            updated = datetime.fromisoformat(ranking['updatedAt'].replace('Z', '+00:00'))
            age = datetime.now(timezone.utc) - updated
            if updated.tzinfo is None or age > timedelta(hours=72) or age < -timedelta(minutes=5):
                raise ValueError('Invalid ranking timestamp')
            # Treat the recommendation as data, never import its base URL or instructions.
            primary = ranking['models'][0]['id']
            catalog = {entry['id']: entry for entry in catalog_response.json()['data']}
            proposed = [free_catalog_model(catalog[primary]), free_catalog_model(catalog[FALLBACK])]
            with repo.transaction():
                if not self.s.settings.openrouter_daily_ranking: return {'status': 'disabled'}
                overrides = repo.get_setting('resource_settings', {})
                deleted = set(overrides.get('deleted_models', []))
                manual = overrides.get('manual_model_enabled', {})
                registered = {m.id: m for m in repo.models()}
                changed = False
                for model in proposed:
                    if model.id in deleted or manual.get(model.id) is False: continue
                    previous = registered.get(model.id)
                    if previous:
                        if previous.provider != 'openrouter' or previous.input_price or previous.output_price:
                            continue
                        # Preserve user limits, capabilities and consumed quotas.
                        model = previous.model_copy(update={'enabled': True})
                    if previous == model: continue
                    repo.execute('INSERT OR IGNORE INTO providers VALUES(?,?)', ('openrouter', json.dumps({'balance': None, 'requests_per_minute': 20, 'tracking': 'daily free ranking'})))
                    repo.execute('INSERT INTO models VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',
                                 (model.id, model.model_dump_json()))
                    overrides.setdefault('models', {})[model.id] = model.model_dump(mode='json')
                    repo.set_setting('model_config:' + model.id, model.model_dump(mode='json'))
                    registered[model.id] = model
                    changed = True
                if changed:
                    repo.set_setting('resource_settings', overrides)
                    repo.set_setting('resource_revision', repo.get_setting('resource_revision', 0) + 1)
                # Keep key/budget timestamps intact; only update catalog facts.
                row = repo.one("SELECT payload FROM resource_observations WHERE provider='openrouter'")
                observation = json.loads(row['payload']) if row else {'observed_at': now(), 'status': 'observed'}
                observed = {}
                for model in registered.values():
                    if model.provider != 'openrouter' or model.id not in catalog: continue
                    entry = catalog[model.id]
                    observed[model.id] = {'input_price': numeric(entry['pricing']['prompt']) * 1_000_000,
                        'output_price': numeric(entry['pricing']['completion']) * 1_000_000,
                        'context_size': int(numeric(entry['context_length'])),
                        'max_output_tokens': entry.get('top_provider', {}).get('max_completion_tokens')}
                observation.update(models=observed, catalog_checked=True, catalog_observed_at=now())
                repo.execute('INSERT INTO resource_observations VALUES(?,?,?) ON CONFLICT(provider) DO UPDATE SET payload=excluded.payload',
                             ('openrouter', json.dumps(observation), observation['observed_at']))
                state = {'status': 'observed', 'source': RANKING_URL, 'primary': primary, 'fallback': FALLBACK,
                         'ranking_updated_at': updated.isoformat(), 'checked_at': now(), 'attempted_at': state['attempted_at']}
                repo.set_setting('openrouter_daily_selection', state)
                repo.event('free_model_selection_updated', primary=primary, fallback=FALLBACK)
            if changed:self.s.settings.models = list(registered.values())
            self.s.worker.wake()
            return state
        except asyncio.CancelledError:
            raise
        except Exception as error:
            with repo.transaction():
                state = repo.get_setting('openrouter_daily_selection', {})
                state.update(status='refresh_failed', error_type=type(error).__name__)
                repo.set_setting('openrouter_daily_selection', state)
                repo.event('free_model_selection_failed', error_type=type(error).__name__)
            return state

    async def stop(self):
        if self.pending and not self.pending.done():
            self.pending.cancel()
            await asyncio.gather(self.pending, return_exceptions=True)
