# Миграция monitoring + db-clean на Windows

> Техническое описание функционала мониторинга и уведомлений (без секретов) —
> в корневом [`README.md`](../README.md). Этот документ — про перенос на Windows.

> Быстрый путь: чтобы opencode на Windows-машине развернул всё сам, скопируй
> в его чат текст из **`DEPLOY-PROMPT.md`** (после предварительной ручной
> копировки двух папок, см. шаг 0).

Перенос сторожей мониторинга (pricing-alert, MySQL-скан) и автоочистки БД
(db-clean) с macOS на машину Windows в корп. сети. Цель — освободить Mac от
непрерывных фоновых задач: Windows-машина всегда онлайн в корп. сети.

## Архитектура после переноса

- **Секреты** — Windows Credential Manager (keyring, пространство `opencode`).
  Источник на macOS — Keychain (ещё живые демоны продолжают читать оттуда).
- **Каналы уведомлений** — B24 (chat `chat123028`) + Telegram (комната 4385).
  macOS-баннер остаётся только на darwin-машинах (в `notify.py` канал
  автоматически отключается на Windows).
- **Расписание** — Планировщик задач Windows (вместо launchd):

  | Задача | Расписание | Команда |
  |---|---|---|
  | `tradesoft-pricing-alert` | каждые 15 мин | `pricing_alert.py --collect-only` (только журнал; сразу шлётся лишь старт глобального инцидента) |
  | `tradesoft-pricing-digest-0900/1500/2100` | ежедневно 09:00/15:00/21:00 | `pricing_digest.py` (сводка 3×/сутки, 0 запросов ClickHouse) |
  | `tradesoft-tg-support-reader` | каждые 10 мин | `tg_support_alert.py` |
  | `tradesoft-b24-support-reader` | каждые 10 мин | `b24_support_alert.py` (скан B24 `chat598`, тот же движок разбора, отдельное состояние `logs\b24_support_*`) |
  | `tradesoft-db-clean` | ежедневно 21:00 | `db_clean.py --commit --notify` |
  | `tradesoft-db-clean-retry` | каждые 30 мин, пока стоит маркер | `Invoke-DbCleanRetry.ps1` → `db_clean.py --commit --notify` |

- **БД-доступ** — данные приложения PSA лежат в
  `%APPDATA%\Parallels SQL Admin\` (servers.json + servers.key). Ключ — Fernet
  `file_key`, поэтому `servers.json` и `servers.key` переносятся **как есть**
  (в отличие от master_password, где нужен пароль).

## Что задействовано по коду

- `monitoring/notify.py` — `secret_get()`: macOS Keychain / Windows Credential
  Manager / env `SEC_<UPPER_SNAKE>`. Канал `macos` включается только на darwin.
  Нейтральная разметка текстов: `[[текст|url]]` — ссылка, `**текст**` — жирный;
  B24 получает BBCode (`[url]`, `[b]`), Telegram — HTML (`<a>`, `<b>`),
  баннер/Windows-тост/лог-фолбэк — чистый текст без маркеров.
- `monitoring/pricing_alert.py` — Grafana-секреты через `secret_get()`, CSV-фоллбэк
  в `%TEMP%`, ALERTS_LOG через env. Пороги числа поставщиков
  (`min_runtime_providers`, `min_error_providers`) отсекают локальные сбои:
  уведомление только о глобальной деградации. Каждое решение детектора
  пишется в `logs\pricing_alert_events.jsonl` — в отличие от `alerts.log`,
  который создаётся только при сбое доставки.
  Тихий ярус (`single_provider_*` в `pricing_alert_config.json`) добавляет
  уведомления о сбое ровно одного поставщика: не чаще одного раза в
  `single_provider_every_hours` (3 ч) сквозь эпизоды, общий троттлинг на все
  поставщики, вход по порогу `single_provider_error_pct` (20 %) или
  `single_provider_runtime_sec` (20 с), одно сообщение о восстановлении на
  эпизод, выключатель — `single_provider_notify: false`. Превышение
  `single_provider_max_n` считается выходом за рамки яруса, а не восстановлением.
- `monitoring/detect_pricing_degradation.py` — данные PSA через
  `common.paths.app_data_dir()` (кроссплатформенный каталог).
- `db-clean/db_clean.py` — `--notify` шлёт в B24/Telegram напрямую
  (без macOS-агента corp-notify.sh) только фактическое удаление БД;
  FAIL/dryrun/нули — в лог и Windows-тост; RETRY-маркер под env;
  B24-секреты — из Credential Manager, если нет `.env`.
- `ts-b24/scripts/b24_client.py` — поддержал B24_BASE_URL/B24_WEBHOOK_TOKEN из env.

## Оповещения по группе ts-support

- `tg_support_read.py` — чтение `getUpdates` ботом-читателем
  (`opencode.tg-support-reader-token`, privacy выключен), offset в
  `logs\tg_support_reader_state.json`; вручную: `--follow`, `--reset`.
- `tg_support_alert.py` — разовый опрос (тот же offset), разбор сообщений
  модулем `msg_parse.py` по словарям `tg_support_config.json`, отправка через
  `notify.notify_all` (B24 `chat123028` + Telegram 4385) от alert-бота
  `opencode.tg-alert-token`. Состояние: `logs\tg_support_sent.json` (дедуп по
  `message_id`, cooldown), `logs\tg_support_chain.json` (открытые инциденты),
  `logs\tg_support.lock`, журнал `logs\tg_support_alert.log`.
- Отбор сообщений (всё настраивается в `tg_support_config.json`):
  - `author_marks` — уведомление дают только сообщения авторов с пометкой
    (по умолчанию «Сис. админ»): ищется в `username`, `first_name`, `last_name`
    или в начале текста, регистр и точки не важны;
  - `author_usernames` — авторы без пометки в профиле: сейчас `alxweb_ru`
    (Алексей Яковлев, создатель чата); сравнение по username без `@`;
  - оба списка пустые — фильтр снят; `--any-author` отключает его разово;
  - `max_message_age_minutes` (60) — сообщения старше порога пропускаются как
    старые инциденты, в том числе накопившиеся в очереди `getUpdates` за время
    простоя бота; `--max-age N` меняет порог, `0` — без ограничения;
  - `max_messages_per_run` (5) и `cooldown_seconds` (300 на подпись серверов) —
    защита от серии однотипных уведомлений.
- В одном уведомлении только серверы, реально названные в тексте сообщения.
- Формат уведомления: `⚠️ **ts-support** · **серверы** · время`, ниже
  `**автор:** текст`, блок проектов с выделенным ярлыком и строка
  `**Сообщение:** <ссылка>`. Жирный рендерится как `[b]` в B24 и `<b>` в
  Telegram, в баннере/тосте/логе маркеры снимаются. Двойная звёздочка в тексте
  автора становится одинарной, чтобы не ломать пары маркеров.
- Разбор сообщений (`msg_parse.py`, без LLM и без нечётких сравнений):
  - нормализация: регистр, `ё→е`, тире → `-`, пунктуация → пробелы;
    кириллические омоглифы используются только для поиска имён серверов
    (`p7-ru1`, `p7.ru1`, `P7RU 3` → `p7ru3`);
  - словари `incident` (слова, основы `stems`, фразы `phrases`), `resolved`
    и `planned` в конфиге; совпадение по целому слову, поэтому «диск» не ловит
    «дискетту», а «код 500» не ловит «1500»; основы из нескольких слов тоже
    работают (`не восстанов` ловит `не восстановлена`);
  - приоритет: проблема важнее восстановления, плановые работы подавляют
    сообщение, кроме случаев «начинаются/начали работы … уже не отвечает»
    (`planned.override`);
  - `ignore_exact` — короткие реплики целиком («ок», «спасибо», «работает»).
- Shadow-лог (раздел `shadow` в конфиге): сообщения без явного события не
  отправляются, а пишутся в `logs\tg_support_unmatched.jsonl` с причиной
  (`server_only`, `planned`, `no_hits`, `restore_noserver`, `incident_noserver`) —
  по нему словари пополняются. Инцидент, в котором сервер так и не назван,
  вместо «холостого» алерта пересылается текстом без автора со ссылкой в каналы
  из `no_server.relay_channels` (у tg-скана — B24 chat123028). Просмотр:
  `tg_support_alert.py --shadow [N]`. В `--dry-run` shadow-файл не изменяется.
- Восстановление (раздел `resolved` в конфиге): сообщения о возврате сервера в
  работу — «восстановлен», «снова онлайн», «заработал», «подняли»,
  «работы завершены» и т.п. — транслируются как `✅ … сервер и проекты онлайн`
  в те же каналы
  (B24 + Telegram), с текстом автора и ссылкой на сообщение. Свой cooldown
  `resolved.cooldown_seconds` (900), от incident-cooldown не зависит.
  `resolved.problem_phrases/problem_words/problem_stems` («не отвечает»,
  «не онлайн», «упал» и т.п.) важнее: при их наличии
  сообщение уходит как инцидент, а не как восстановление. Отключается
  `resolved.enabled: false`.
- Цепочка инцидента (раздел `chain` в конфиге): если в сообщении о
  восстановлении сервер не назван, он берётся из последнего открытого
  инцидента (`logs\tg_support_chain.json`, окно `chain.window_minutes` = 720
  мин). Если открытого инцидента нет, такое восстановление уходит в shadow-лог
  и не отправляется. Несколько открытых серверов: уточнение по названному
  домену проекта
  (`chain.match_by_project`, сверка с Projects), иначе берётся самый свежий, а
  при словах «серверы/проекты онлайн» — все открытые. Сообщение закрывает
  инцидент. `✅` идёт без блока проектов и рассылается, только если сервер был
  объявлен открытым (в общей памяти объявлений или в локальной цепочке); если
  открытого инцидента нет — запись в лог. История чата недоступна: цепочка
  опирается только на собственные отправленные уведомления.
- `prj_active_projects.py` — проекты сервера из портала Projects
  (`http://www.projects.prj`): read-only POST `schedule.html`
  (`filter=active`, `cst_string=%`, `srv_srg_id[]=1|14|53|74|75`) + проверка
  `prj_archive`; для `scope=hosted` дополнительно полный реестр
  `admin/projects.html` (`pg_count` из `admin_page_size`, 12 838 проектов).
  Кэши: `logs\prj_projects_cache.json` (TTL `cache_ttl_hours`),
  `logs\prj_admin_projects.json` (TTL `admin_cache_ttl_hours`),
  `logs\prj_archive_cache.json` (TTL `archive_cache_ttl_hours`, по проекту).
  Системный прокси игнорируется. Секреты: `opencode.projects.prj-login-user`,
  `opencode.projects.prj-login`.
- `sm_projects.py` — инструмент ручной сверки, в оповещениях не участвует:
  реестр проектов из System Monitor (`https://sm.office.tradesoft.ru`),
  `GET /api/project/<id>` без авторизации, отдаёт `id`, `name`, `users` (логины
  Parts.Resource), `allowedIpList`; кэш `logs\sm_projects_cache.json` (TTL
  `sm_cache_ttl_minutes`, default 30). Эндпоинт `/api/project/<id>/info` не
  используется — он отдаёт `apiKey`/`serviceKeys`.
- Состав блока «Затронутые проекты»: `scope=active` (по умолчанию) — только
  неархивные проекты с активной услугой групп 1/14, 53/74/75 (поддержка и
  лицензия Parts.Resource, аренда Parts.Resource, синхронизатор и его поддержка).
  Проекты без активных услуг в уведомление не попадают, даже если они есть в
  System Monitor. В списке только адрес сайта, по одному в строке, без ID и
  названия. Группы 53/74/75 учитываются по умолчанию
  (`projects_portal.extended`), отключаются `--no-extended`.
- Режимы сверки (только вручную, в уведомление не идут):
  `--scope live` — активная услуга **или** пользователь в System Monitor;
  `--scope hosted` — все неархивные проекты сервера, включая проекты без услуги
  и без пользователей. Не более `max_projects_per_server` строк в блоке,
  остальные сворачиваются. Если System Monitor недоступен, режим `live`
  строится по активным услугам с соответствующей пометкой.
- Сообщение-инцидент = шапка с серверами и временем, блок «Затронутые проекты»
  на каждый упомянутый сервер и ссылка на исходное сообщение; пересказ текста и
  автор не дублируются. При недоступности портала уведомление уходит без списка.
- Проверка вручную:
  ```powershell
  .venv\Scripts\python.exe -m unittest discover -s tests
  .venv\Scripts\python.exe tg_support_read.py --follow
  .venv\Scripts\python.exe tg_support_alert.py --dry-run
  .venv\Scripts\python.exe tg_support_alert.py --shadow
  .venv\Scripts\python.exe prj_active_projects.py --server p5ru3
  .venv\Scripts\python.exe sm_projects.py 4123
  ```

## Порядок установки (на Windows-машине)

0. **Склонировать репозитории** на Windows-машину (см. `DEPLOY-PROMPT.md`, шаг 1):
   ```
   %USERPROFILE%\Work\scripts\monitoring
   %USERPROFILE%\Work\scripts\db-clean
   %USERPROFILE%\Work\scripts\parallels-sql-admins
   %USERPROFILE%\Work\ts-b24
   ```
   Плюс бинарь/сборка Parallels SQL Admin для Windows (данные в `%APPDATA%`).

1. **Перенести PSA-данные** с macOS в `%APPDATA%\Parallels SQL Admin\`:
   - `~/Library/Application Support/Parallels SQL Admin/servers.json`
   - `~/Library/Application Support/Parallels SQL Admin/servers.key`
   Ключ копируется вместе с файлом — ничего расшифровывать не надо.

2. **Секреты в Credential Manager** (ключи такие же, как в macOS Keychain):
   ```bash
   echo "<secret>" | py windows/win_secrets.py set opencode.tg-alert-token
   py windows/win_secrets.py set opencode.tg-alert-chat2
   py windows/win_secrets.py set opencode.tg-alert-thread
   py windows/win_secrets.py set opencode.tg-support-reader-token
   py windows/win_secrets.py set opencode.tg-support-chat
   py windows/win_secrets.py set opencode.projects.prj-login-user
   py windows/win_secrets.py set opencode.projects.prj-login
   py windows/win_secrets.py set opencode.grafana.login
   py windows/win_secrets.py set opencode.grafana.password
   py windows/win_secrets.py set opencode.ts-b24.base-url
   py windows/win_secrets.py set opencode.ts-b24.webhook-token
   ```
   (Список полный — с источником в AGENTS.md macOS и `~/.config/opencode/AGENTS.md`.)

3. **Установить зависимости** (Python >= 3.11 обязателен, `python` в PATH):
   ```powershell
   powershell -ExecutionPolicy Bypass -File windows/setup-windows.ps1
   ```
   Создаст venv в `%USERPROFILE%\Work\scripts\monitoring\.venv`, поставит
   пакеты из `windows/requirements.txt`.

4. **Создать задачи Планировщика** (из install-скрипта, либо отдельно):
   ```powershell
   powershell -ExecutionPolicy Bypass -File windows/tasks-windows.ps1
   ```
   Проверка: `Get-ScheduledTask -TaskName 'tradesoft-*'`,
   состояние задач/последний запуск — в `eventvwr` / `Get-ScheduledTaskInfo`.

5. **Проверить сетевую доступность** с Windows-машины:
   - `aisql.tradesoft.corp\supportsql` (MSSQL, порт 1433)
   - MySQL :3306 (p5ru3 и пр.), Grafana `grafana.tradesoft.ru`
   - B24 `b24.tradesoft.ru`; Telegram IP `149.154.167.220:443`
   - Прямой DNS корп. сети обязателен (для `*.tradesoft.corp`).

6. **Тест-прогон** на Windows:
   ```powershell
   .venv\Scripts\python.exe monitoring\pricing_alert.py   # окно/норма
   .venv\Scripts\python.exe db-clean\db_clean.py --dry-run
   .venv\Scripts\python.exe db-clean\db_clean.py --dry-run --notify
   ```

7. **Переключение**: после стабильной работы на Windows остановить демоны
   macOS (launchd: `pricing-alert`, `corp-db-clean*`; `corp-notify` оставить —
   он обслуживает VPN-баннеры). Секреты в Keychain оставить — они не мешают.

## Наследие macOS (факт после миграции)

Состояние macOS-машины после переноса заданий на Windows (24.09.2026):

| Демон | Что было | Что сейчас |
|---|---|---|
| `com.tradesoft.pricing-alert` (user) | сторож проценки, каждые 15 мин | **остановлен + disabled** (bootout + `launchctl disable`) |
| `com.tradesoft.corp-db-clean` (root) | автоочистка aisql, 03:00 | **остановлен + disabled** (bootout + disable) |
| `com.tradesoft.corp-db-clean-retry` (root) | ретрай очистки, каждые 15 мин | **остановлен + disabled** |
| `com.tradesoft.corp-notify` (user) | баннеры + дублирование db-clean в B24/Telegram | **оставлен**, только VPN-ветки: из `corp-notify.sh` вырезаны `db-clean.*` (title и блок дублирования) — артефактная правка вне git, осталась в `/usr/local/sbin/` |

Следствия:
- pricing-alert и db-clean на macOS больше не шлют события → B24/Telegram не
  дублируются с Windows;
- до запуска задач на Windows существует временное окно без боевого мониторинга
  (кроме VPN-баннеров corp-notify);
- `pricing_alert.py`/`db_clean.py` остаются в репозитории как
  кроссплатформенный код — на Windows они нужны, на macOS их демоны отключены;
- VPN-маршруты/баннеры (`routes-dead.*`, `vpn.*`) по-прежнему на macOS.

## Ограничения / нюансы

- **Секреты не дублируются автоматически**: Keychain (macOS) и Credential Manager
  (Windows) — независимые хранилища. После переноса править нужно оба вручную,
  если демоны ещё живы на обеих машинах.
- **pricing-alert** посылает алерты только если в момент запуска машина онлайн;
  обратную засылку проспанных окон не делает (как и на macOS).
- **db-clean на Windows**: retry есть (`tradesoft-db-clean-retry` каждые
  30 мин через `Invoke-DbCleanRetry.ps1`, срабатывает по маркеру
  `db-clean.retry`); в B24/Telegram уходит только фактическое удаление БД,
  `FAIL` (включая `FAIL precheck`: DNS/ping), `dryrun` и нули — в
  `db-clean.log` и Windows-тост; повторные недоступности в retry тихие
  (`DB_CLEAN_RETRY=1`, только лог).