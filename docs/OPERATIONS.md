# Operations: Ubuntu 24.04 ARM64

Целевой сервер пока не подключён; команды ниже — инструкции установки, а не
отчёт о выполненном deployment. Выберите systemd **или** Docker, не оба одновременно.

## Автоматическая новая установка на Oracle

На Ubuntu 24.04 ARM64/x86_64, как обычный пользователь с sudo:
Публичный репозиторий клонируется без GitHub authentication.

```bash
sudo apt-get update && sudo apt-get install -y git && git clone https://github.com/DaniilLuchkin/cumulative-agent.git && sudo bash cumulative-agent/deploy/install-ubuntu.sh
```

Если репозиторий уже клонирован, достаточно:

```bash
sudo bash cumulative-agent/deploy/install-ubuntu.sh
```

Для source archive без GitHub: перенесите `cumulative-agent-improved.tar.gz` на
сервер и выполните `tar -xzf cumulative-agent-improved.tar.gz`, затем ту же команду
`sudo bash cumulative-agent/deploy/install-ubuntu.sh`. Установка из архива не
требует GitHub authentication и не копирует `.env`/БД/local config.

Ввод Telegram/OpenRouter secrets скрыт. Установщик копирует только tracked Git
files (либо явный список исходников из готового source archive) в `/opt/cumulative-agent`,
создаёт venv, env/config и systemd unit. Worker
и бот работают в одном процессе; БД и owner binding сохраняются через StateDirectory.
Установщик отказывается перезаписывать существующий сервис. Дефолтные модели
выключены, paid budget = 0, ключ OpenRouter сам по себе не включает платные вызовы.

Откройте TCP 80 и 443 в **Oracle VCN Security List или NSG** и в host firewall.
HTTPS может работать **по публичному IPv4 без домена**: Certbot ≥5.4 поддерживает
webroot IP issuance, Let's Encrypt profile `shortlived`. Скрипт спросит email и
согласие на условия CA, создаст/использует бесплатный ACME account. IP сертификата
попадает в публичные certificate transparency logs. Сертификат выдаётся только
после проверки доступа к `http://IP/.well-known/acme-challenge/...` снаружи.
80 должен оставаться доступным для автоматических renewals.

Приложение слушает 127.0.0.1:8000, Nginx публикует HTTPS на 443. HTTP обслуживает
ACME challenges и redirect; до получения сертификата API по HTTP не публикуется.
На ARM64 целевом сервере необходимо проверить фактический запуск и доступность
публичных портов; скрипт не изменяет правила Oracle/firewall.

При ошибке HTTPS установка запускает только Telegram/loopback интерфейс.
После исправления доступа к портам:

```bash
sudo bash /opt/cumulative-agent/deploy/enable-ip-https.sh ВАШ_ПУБЛИЧНЫЙ_IPV4
```

Эта команда также подходит при смене IP: обновляет certificate и Web App URL.
Другие Nginx virtual hosts не удаляются. Она использует выделенные site/lineage,
не перезаписывает unmanaged `cumulative-agent-ip` site. Выделенный Certbot venv
отдельно от приложения. Renewal timer вызывает `certbot renew` дважды в сутки;
deploy hook перезагружает Nginx только после успешного продления.

```bash
sudo systemctl status cumulative-agent
sudo journalctl -u cumulative-agent -f
sudo systemctl list-timers cumulative-agent-certbot.timer
sudo journalctl -u cumulative-agent-certbot.service
```

После запуска **сразу напишите `/start` своему боту**. Первый private text update,
полученный ботом, привязывает owner ID атомарно в SQLite; групповые сообщения,
боты и запросы браузера владельца не назначают. Следующие пользователи игнорируются.
Не публикуйте имя бота до привязки; если бот использовался ранее, первым может
оказаться накопленный Telegram update. Для существующего публичного бота задайте
`TELEGRAM_OWNER_IDS` явно вместо первого сообщения.

Для смены/восстановления владельца без удаления БД:

```bash
sudoedit /etc/cumulative-agent.env
# TELEGRAM_OWNER_IDS=ВАШ_ЧИСЛОВОЙ_ID
# TELEGRAM_CLAIM_FIRST_USER=false
sudo systemctl restart cumulative-agent
```

Для LLM включите разрешённую модель и проверенные цены/бюджеты:

```bash
sudoedit /etc/cumulative-agent.yaml
sudo systemctl restart cumulative-agent
```

Обычный браузер использует `AGENT_API_TOKEN` из root-only env, внутри Telegram
авторизация автоматическая. Если установка остановилась до конца, сохраните
созданные данные/конфиги и выясните причину по выводу; повторный fresh-install
не затирает частично созданный `/opt` или secrets. Не удаляйте БД ради переустановки.

Источники поддержки IP: [Certbot 5.3](https://github.com/certbot/certbot/releases/tag/v5.3.0),
[Certbot 5.4 webroot](https://github.com/certbot/certbot/releases/tag/v5.4.0).

## Systemd

Установите Python 3.12, venv, Git, bubblewrap и util-linux штатными пакетами Ubuntu. Скопируйте этот
проект в `/opt/cumulative-agent`; не заменяйте существующее дерево без проверки.
Создайте `.venv`, установите `requirements.lock`, затем `pip install --no-deps .`.
Код и venv доступны service user на чтение/исполнение; данные отдельно.

Скопируйте `config/default.yaml` в `/etc/cumulative-agent.yaml`,
`deploy/cumulative-agent.service` в `/etc/systemd/system/`.
Создайте `/etc/cumulative-agent.env` с режимом 0600, owner root:

```ini
AGENT_API_TOKEN=<long-random-token>
OPENROUTER_API_KEY=<optional>
TELEGRAM_BOT_TOKEN=<optional>
TELEGRAM_OWNER_IDS=<private-owner-user-ids>
TELEGRAM_CLAIM_FIRST_USER=false
TELEGRAM_WEBAPP_URL=https://tasks.your-domain.com/app
```

Файлы `/etc` требуют root. После настройки:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now cumulative-agent
sudo systemctl status cumulative-agent
sudo journalctl -u cumulative-agent -f
```

DynamicUser + StateDirectory создают изолированный writable `/var/lib/cumulative-agent`
и режим 0700. Production directories доступны только для чтения, ProtectHome
скрывает домашние каталоги. Рекомендуемый путь проектов `/srv/projects`; явно
разрешите чтение нужных каталогов сервисному пользователю без world-readable secrets.
Приложение не требует права записи в проекты. Патчи создаются в отдельном snapshot
и worktree внутри StateDirectory; LLM не получает shell. Тесты запускаются только
через bubblewrap, без сети и secrets, с read-only деревом. Если Ubuntu AppArmor или
user namespaces запрещают sandbox, отчёт покажет «не проверено»; обхода нет.
Opt-in, curated test runtime и ручное применение: [PROJECT_WORKFLOWS.md](PROJECT_WORKFLOWS.md).

Dashboard остаётся loopback. Удобный доступ:

```bash
ssh -L 8000:127.0.0.1:8000 user@your-server
```

Для публичного web endpoint нужен TLS reverse proxy с дополнительным access control;
самостоятельно firewall/публикация здесь не меняются.

Для Telegram Mini App HTTPS endpoint должен быть доступен с телефона. Пример domain proxy
в `deploy/nginx-miniapp.conf.example`; инструкция настройки URL/menu button и
signed Telegram auth в [TELEGRAM_MINI_APP.md](TELEGRAM_MINI_APP.md). Дополнительный
reverse-proxy login не должен блокировать загрузку Mini App из Telegram; API
всегда требует signed owner initData или bearer token. Старый мониторинг теперь
по `/dashboard`, интерфейс задач — `/app` и `/`.

## Docker Compose

Image использует официальный multi-arch Python 3.12 и не требует x86 extensions.
Проверка ARM64 build/run на целевом host ещё обязательна.

```bash
cp config/default.yaml config/local.yaml
cp .env.example .env
# Edit secrets and model/budget config locally; do not commit .env.
chmod 600 .env
mkdir -p data
sudo chown 10001:10001 data
chmod 700 data
docker compose build
docker compose up -d
docker compose logs -f agent
```

Host порт только 127.0.0.1; внутри container binding 0.0.0.0 явно разрешён.
Read-only root, no capabilities, CPU/RAM limits, log rotation. Для проектов добавьте
read-only bind mounts и соответствующие внутренние `project_roots`. Secret .env
не включается в build context. Не ставьте quotas выше действительно разрешённых.

Git и bubblewrap включены в image. Docker seccomp/user namespaces могут запрещать
вложенный sandbox: тогда tests остаются `unavailable`. Не используйте `privileged`
ради тестов; для такого host выполните ручную проверку patch в подходящем executor.

При build в managed environment за HTTP proxy используйте доверенный CA bundle:
`docker build --secret id=proxy_ca,src=/etc/ssl/certs/ca-certificates.crt -t cumulative-agent .`.
Для runtime с таким proxy смонтируйте combined CA bundle read-only и задайте
`SSL_CERT_FILE` (HTTPX); TLS verification никогда не отключать. На обычном Ubuntu
такой mount не нужен.

## Backup and restore

Обновление существующей установки выполняется отдельно от fresh installer.
Сначала сделайте backup БД и сохраните текущие code/venv/config, затем остановите
сервис, установите проверенные исходники и wheel/dependencies и запустите его снова.
Сохраните `/etc/cumulative-agent.env`, YAML и StateDirectory. Новые таблицы создаются
автоматически; для coding настройте `max_steps: 8` и project opt-in. Старый executable
не поддерживает новые handlers/statuses: rollback требует сохранённого backup.

SQLite online backup API корректно включает WAL:

```bash
AGENT_DATABASE=data/agent.sqlite3 .venv/bin/cumulative-agent backup --output /path/to/new-backup.sqlite3
```

Backup destination должен быть новым; существующий файл не перезаписывается.
При systemd DynamicUser выполняйте backup через управляемый service context или
остановите сервис и скопируйте полный DB/WAL/SHM набор как root. Не делайте `cp`
одного live SQLite файла, пока worker пишет.

Для restore остановите сервис, сохраните текущий DB/WAL/SHM отдельно, скопируйте
проверенный backup в чистый каталог с нужными permissions, запустите сервис.
Не перетирайте исходные файлы без резервной копии. После восстановления возможны
повторные Telegram acknowledgement/results; task idempotency и conservative
reservations защищают очередь и стоимость, не обеспечивают exactly-once remote API.

## Operational acceptance

Проверьте private owner chat, task creation/result delivery, реальные OpenRouter
usage и цены на одной явно ограниченной задаче, API-key cap, service restart,
disk/RAM pressure, backup integrity и восстановление. Не включайте дорогие
фоновые модели до получения статистики качества и проверки quotas.

## Codex subscription allocation

The optional `chatgpt_codex` provider runs the official `codex app-server` using a
separate ChatGPT login in `codex_home`. API-key fallback and paid OpenRouter
models are not enabled by this integration. Use a private state directory for
login credentials; never add auth files to the repository. The systemd user must
own it and be allowed to write it for credential refresh.

`codex_allocation_percent: 20` allocates up to 20 percentage points of weekly
usage to this agent. Personal usage elsewhere reduces the shared availability.
`codex_reserve_percent: 1` keeps a final reserve in both windows. Admission uses
fresh official limit observations and a buffer based on recently observed tasks;
individual calls have unknown costs and percentage observations are rounded.
Concurrent personal use may be conservatively attributed to the agent. Empty
or stale observations stop subscription calls. Unknown failed-call usage is
charged conservatively; no automatic quota reset credit is consumed.

The latest-start estimate learns observed weekly consumption per second and the
ratio between weekly and short-window consumption. It includes short-window
refill waits, a 25% throughput reduction, and a 15% time buffer. When learning is
insufficient, the initial trigger is five hours before weekly reset. The lead
window is bounded to 30 minutes–24 hours to avoid spending the personal reserve
very early on an unreliable slow estimate. Once late mode starts it stays active
until reset. Search planning runs hourly normally and at most once per minute in
late mode, only while idle, with varied research topics and previous reports.
There is no guarantee that all remaining usage can be consumed before reset.
Results remain visible as research tasks; they do not automatically register
accounts, redeem promotions, enable providers, or increase budgets.

Open the Resources tab to view the reported five-hour and weekly quota windows,
the agent allocation, current policy, and forecast start. Missing windows display
`n/a`; a monthly window appears when the account reports one. The UI uses the
actual `windowDurationMins` values, not a fixed assumption about Free plans.
`/pause` stops task starts; `/background off` disables
background planning and causes running subscription background work to yield.

### Heavy tasks and one-use project confirmations

Codex is pinned to `gpt-6.1-sol` with reasoning effort `high`. Only tasks marked
`complex` can use it, including in late quota mode. The scheduler, atomic claim,
and provider enforce this rule. Ordinary research is never upgraded to heavy
just to consume subscription allowance. Select "Тяжёлая" in the Mini App, or
start a Telegram task with `/task Тяжёлая задача: ...`. Non-subscription models must be
configured independently; unavailable free resources leave ordinary tasks waiting.

### Luna conversation

The Mini App's Общий чат and ordinary private Telegram messages share one
conversation. Luna receives a read-only snapshot of recent tasks, enabled models,
pause state, and reported Codex limits so it can answer questions about the app.
Bot commands retain their own handlers; Telegram task intake is
explicit via `/task <описание>`. A task's Чат задачи is a separate discussion.
Questions there no longer create child tasks. Use Создать подзадачу to start work,
and Добавить к описанию to change a pending task's brief.

The chat uses `gpt-6-luna` at low effort through the signed-in ChatGPT plan when
the account reports a paid plan and the normal subscription allocation permits
it. Otherwise it uses `openai/gpt-6-luna` through the saved OpenRouter key. The
OpenRouter chat has no daily application spending cap, but each answer is capped
at 1,500 output tokens and its actual cost appears in Resources. It does not
consume the task budget or change the Sol 6.1 High task policy. If neither
provider is available, the conversation records an error instead of silently
substituting a different model. Chat history survives service restarts.

The context sent to Luna is trimmed to the recent conversation and a short task
summary; the composer shows an approximate token count. Stray zero-width spaces
and BOM are removed from model context. These ideas were adapted
from the [shir-man.com LLM tools](https://shir-man.com/) for bounded context and
clean text; the site is not granted access to local data. The cleanup is narrow:
it removes stray zero-width spaces and BOM from model context, preserving
joiners used in emoji and other writing systems.

With `project_confirmation_required: true`, any task associated with another
registered project requires confirmation before reading project files. The VM
may be an allowed location (`project_roots: ["/"]`); this does not grant automatic
project work. `owned_project_paths` exempts only exact paths of this agent's own
project. Operating system permissions still apply; the service remains under a
dynamic user, with a read-only system/home view and write access to its state.

A project grant binds the task's content, action, selected paths, complexity,
limits, and project configuration. It is consumed atomically at the start of one
execution and cannot authorize a retry or a resumed execution. Unused grants
expire after 30 minutes. Changing task content or project settings invalidates
the grant. Rejecting a request does not generate repeated requests automatically.
Confirm or reject from the task in `/app`, or inspect `/approvals` and use
`/approve ID` or `/reject ID`. Existing deployment/merge/payment proposals remain
review-only; project coding creates patch artifacts rather than overwriting a
production working tree.

## Web App controls and task conversations

The Web App at `/app` is the primary interface. Resource settings include model
activation, an OpenRouter catalog, model and provider request/token quotas,
monetary budgets, execution limits, the Plus allocation/reserve, pause, background
work, and optional Telegram notifications. Changes apply without a restart and
are stored in SQLite (`resource_settings`); they override the YAML startup
configuration. Settings revisions reject stale simultaneous edits. A model or
provider's limits cannot be edited during its active run. Zero daily/background
budgets remain in force until the owner explicitly changes them.

Each task has a chat and a list of subtasks. Chat requests create bounded child
tasks using the same queue, routing, budgets and project confirmation rules.
Their answers appear in the original chat; earlier execution results are retained.
A note can update an unstarted task without a model call. For running or completed
tasks, send a chat request to revise the result through a separate execution.
Subtasks can also be created from the list, card, or chat text. The parent relation
organizes tasks; it does not implicitly make a child depend on its parent.

The router is application code, not another LLM. It checks capabilities, context,
complexity, quotas, budgets and cooldowns, then ranks eligible models by measured
quality/reliability, price and latency. Model preferences in task cards override
ranking while retaining those checks. Plus remains limited to explicitly heavy
requests on `gpt-6.1-sol` with `high` effort.

## Google connections

In Resources, connect Gmail and/or Google Docs with your own OAuth Client ID,
Client Secret and Refresh Token. The interface contains instructions for the
[official OAuth Playground](https://developers.google.com/oauthplayground/).
Use `https://developers.google.com/oauthplayground` as the OAuth client redirect
URI and enable “Use your own OAuth credentials” in the Playground. This supports
the application's current IP-based URL without a Google callback to that IP.
Request only the selected read scopes: `gmail.readonly` and/or
`documents.readonly`. Enable the corresponding APIs in Google Cloud. Google
consent screens in testing may require reconnection after seven days.

Connections support explicit Gmail searches (up to five messages) and reading
Google Docs by link/ID, including document tabs. Selected text can become an
inbox task; it is not automatically sent to an LLM. No email sending or remote
writing is provided by these read adapters. Disconnect removes the agent's
stored credentials; revoke the grant in Google Account settings to revoke it at
Google as well.

Credentials are encrypted with Fernet before storage in `integration_secrets`.
The key is `integration.key` beside the database, created with mode 0600. Back up
the database and this key together in a private location. API responses, events
and validation errors never include credentials. A saved OpenRouter credential
also survives restarts and overrides the environment's baseline key.

## Compact resource interface

Resources has three sections: Models, Limits and Connections. Each registered
model appears once in a compact list. Click a model to open its settings: the
switch applies immediately, token/request limits have their own save action,
and quotas/capabilities are under advanced settings. Delete removes the model
from the registry while retaining task/run history. Startup YAML cannot recreate
a deleted entry because SQLite stores a deletion marker. Deletion is blocked
while the model has an active run. Re-add deleted models from the catalog; they
start disabled. The catalog also supports restoring the Plus Sol model.

## Daily free OpenRouter selection

Enable `openrouter_daily_ranking` in Resources → Limits. The service fetches
`https://shir-man.com/api/free-llm/top-models` once per UTC day and verifies
`models[0].id` against the official OpenRouter catalog before making it the
primary route. `openrouter/free` is the fallback. Only zero-price, unexpired text
models with at least 8k context are accepted. The public ranking receives no
API key, prompts or tasks, and cannot change the inference URL or budgets.

The metadata job runs independently of the background queue, without delaying
user tasks. A failed refresh retains the last successful choice and retries no
more than once an hour. Rank publications older than 72 hours are rejected.
Manual model disable/delete overrides automatic activation, including after a
restart. Token limits and consumed quotas remain intact. Previously available
models stay registered; explicitly pinned task models keep their normal rules.

For unpinned OpenRouter tasks, the primary route precedes the free fallback,
then other eligible models. Every route still passes context, capability,
price, quota and request-limit checks. Model unavailability/invalid responses
cool down that model for at least five minutes, allowing the fallback on the
task's next permitted attempt. Each attempt has its own reservation and history;
one-use project approvals and task retry limits still apply. Account HTTP 429
retains the provider-wide cooldown. API requests enforce maximum price zero for
these free models. Heavy tasks retain the existing Sol 6.1 High policy.

## Telegram Mini App launch and scrolling

On startup the bot sets the "Мои задачи" Web App menu button for its configured
owner chat. It also sets it when the first owner is claimed. The Mini App expands
on open and, on Telegram 7.7+ clients, disables vertical gestures that would
minimize it while scrolling tasks. The Telegram header remains available for
intentional minimizing. Mobile task pages scroll inside the Web App viewport.
The app uses Telegram's middle, expanded view (`expand()`), leaving the native
header visible. If a reused WebView is still in immersive fullscreen from an
older release, the app calls `exitFullscreen()` and expands it again. It does not
request immersive fullscreen or add fullscreen-only safe-area padding.

Telegram's Main Mini App entry in the Apps search tab and the bot profile is
configured in @BotFather, not through the Bot API. For @cumulative_agent_bot,
open @BotFather → /mybots → cumulative_agent_bot → Bot Settings → Configure Mini
App → Enable Mini App; use `https://40.233.91.116:9443/app` as the URL. The
current bot has no Main Mini App yet (`getMe.has_main_web_app` is absent).
Until configured, the owner-chat menu button still launches the same Web App.

## Projects, GitHub and recurring work

Projects is the second Mini App tab. At startup the service discovers Git
repositories under `/home/ubuntu`, `/opt` and `/srv` using directory and Git
metadata only. It never enables code actions during discovery. "Другие" and
"Поиск ресурсов" are built in; tasks without an unambiguous project match go
to "Другие". The project tab can refresh discovery, add a project manually,
filter its tasks and configure code scope and a test command. Working with
other projects still requires a fresh task approval for each run.

Connect GitHub in Settings with a fine-grained token limited to the selected
repositories. Metadata read access lists and matches repositories; Contents
read/write is needed to push. The token is encrypted in `integration_secrets`.
Remote-only repositories appear in Projects. If code work is enabled for one,
its source is cloned into the agent's isolated artifact directory after the
task-specific project approval. This does not deploy or edit the original
working tree. Keep `integration.key` with database backups.

A completed coding task with a passing configured test and a patch can be
sent to GitHub from its task card. The preview shows destination repository,
new `agent/task-…` branch, source commit and changed paths. The explicit
confirmation is single-use and expires after 30 minutes. Push creates only a
new branch; it never force-pushes, merges or deploys. A failed push needs a new
preview and confirmation. Disconnecting GitHub removes the saved token.

Tasks can repeat daily, weekly or monthly from their chosen deadline. The
first run waits until that deadline; later occurrences are scheduled for the
next future period after success or failure, without filling missed intervals.
"После изменений в проекте" waits for the configured number of commits since
the task was created or the previous occurrence. It uses local Git metadata
for local projects and polls GitHub's compare API for remote-only projects no
more than once every 15 minutes. It does not start while higher-priority user
work is runnable. An explicit "Запустить сейчас" overrides the recurrence wait
for that occurrence; all normal execution limits and project approvals apply.
