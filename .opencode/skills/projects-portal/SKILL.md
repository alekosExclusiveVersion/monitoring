---
name: Projects portal (prj_active_projects)
description: Портал Projects (http://www.projects.prj): список проектов на сервере, кэши, архивность, CLI. Загружай при работе с prj_active_projects.py, projects_portal, списком проектов на сервере, кэшем prj_*_cache.json
---

# Projects portal

Репозиторий: `%USERPROFILE%\Work\scripts\monitoring`. Модуль: `prj_active_projects.py`.

## Назначение

Read-only POST на `http://www.projects.prj/schedule.html` → список проектов, привязанных к серверу (по полю `db:`). Используется в алертах поддержки для блока «Затронутые проекты».

## URL и аутентификация

- URL: `http://www.projects.prj` (внутренний, только из корпсети, минуя прокси: `ProxyHandler({})`).
- Basic Auth: секреты `opencode.projects.prj-login-user` / `opencode.projects.prj-login` (keyring service `opencode`).
- Эндпоинт: `POST /schedule.html` с формой `filter_button=1&filter=active&cst_string=%&srv_srg_id[]=...`.
- Админка: `GET /admin/projects.html` (реестр + архивность).

## Конфиг

Секция `projects_portal` в `tg_support_config.json` / `b24_support_config.json`:

- `url`, `groups` (1,14), `extended_groups` (53,74,75), `extended` (true)
- `scope`: active | live | hosted
- `sm_url`, `sm_cache_ttl_minutes`
- `max_projects_per_server` (30), `cache_ttl_hours` (6), `admin_cache_ttl_hours` (24), `archive_cache_ttl_hours` (24)
- `admin_page_size` (50000), `check_archive` (true), `timeout` (15), `retries` (1)
- `exclude_archive_unknown` (false)

## Кэши

- `logs/prj_projects_cache.json` — список проектов (TTL 6 ч), ключ по набору групп.
- `logs/prj_admin_projects.json` — реестр админки (TTL 24 ч, 12k+ проектов).
- `logs/prj_archive_cache.json` — флаги архивности по project id (TTL 24 ч).

Запись атомарная (tmp + os.replace), файловый лок, prune старых флагов.

## CLI

```powershell
.venv\Scripts\python.exe prj_active_projects.py --server kz1 --json
.venv\Scripts\python.exe prj_active_projects.py --server p5ru3 --scope hosted
.venv\Scripts\python.exe prj_active_projects.py --all --refresh
```

Флаги: `--server`, `--scope {active,live,hosted}`, `--json`, `--refresh`, `--extended`/`--no-extended`, `--all`.

## Ловушки

- Портал отвечает ~80 с на полный fetch (463 проектов × check_archived); timeout 15 с × 2 retries = 30 с deadline на блок. При недоступности — «портал Projects недоступен», алерт всё равно уходит.
- Архивность проверяется лениво только для проектов запрошенного сервера.
- Санити-чек: пустой парсинг или падение >50% → RuntimeError, кэш не затирается.
- `_sm_down` сбрасывается между вызовами.
- Basic Auth поверх http; редиректы с Authorization блокируются (_SafeRedirectHandler).

## Связь с алертами

`tg_support_alert.py` / `b24_support_alert.py` вызывают `prj.projects_for_server(server, portal, extended=extended)` и `prj.format_block(...)`. При ошибке портала — текст «список недоступен».

## Проверка

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests
.venv\Scripts\python.exe prj_active_projects.py --server kz1 --json
```