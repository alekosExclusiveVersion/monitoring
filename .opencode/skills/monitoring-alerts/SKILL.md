---
name: Алерты поддержки (внутри репозитория monitoring)
description: Как устроены алерты инцидентов в этом репозитории — движок process(), дедуп между чатами (support_announce), форматы сообщений, конфиги-словари, тесты и точки расширения. Загружай при правке tg_support_alert.py, b24_support_alert.py, notify.py, support_announce.py, msg_parse.py или конфигов алертов
---

# Алерты поддержки — устройство репозитория

Репозиторий: `%USERPROFILE%\Work\scripts\monitoring` (ветка `main`).
Машинный контекст (порталы, имена записей Credential Manager, задачи планировщика)
лежит в глобальном скилле `monitoring`; здесь — только то, что видно из кода.

## Карта файлов

| Файл | Роль |
|---|---|
| `msg_parse.py` | чистая классификация текста: инцидент / восстановление / planned / shadow. Без сети, файлов и секретов |
| `tg_support_alert.py` | движок: опрос TG, классификация, дедуп, цепочка, сборка текстов, отправка |
| `b24_support_alert.py` | опрос B24-чата `chat598` + обёртки билдеров (метка `b24-support`) |
| `support_announce.py` | общая память объявлений серверов (файл `logs/support_announce.json`) |
| `notify.py` | каналы отправки: `notify_all(title, text, channels)` → B24 `chat123028` + Telegram-тема; рендер `**`/`[[ссылка]]`; `chunk_text` |
| `prj_active_projects.py` | блок «Затронутые проекты» из портала Projects |
| `pricing_alert.py`, `pricing_digest.py` | цены провайдеров (другой контур, тот же notify) |
| `clean_client_dbs.py` | чистка клиентских БД (боевое удаление — только `--commit`) |
| `tests/` | `test_process_policy.py` (политика), `test_support_format.py` (формат), `test_support_announce.py` (память), `test_b24_support.py`, `test_notify_links.py` |

## Порядок работы `process()`

1. классификация (`msg_parse.classify`) → вид: incident / restore / restore_noserver / planned / shadow;
2. доверие автору (`marked_author` / `author_ids`), свежесть (`max_message_age_minutes`), `ignore_exact`;
3. дедуп по `message_id` (`state["messages"]`) и cooldown по подписи серверов;
4. подстановка сервера из цепочки (`chain.json`), уточнение по домену проекта;
5. **резерв объявления** в общей памяти (`ann.reserve`) — один инцидент на сервер, один алерт на оба чата;
6. рассылка инцидента откладывается до конца батча: если дальше пришло восстановление, инцидент подавляется (`pending`);
7. в конце батча — рассылка отложенного (в те каналы, которых не хватало: `channels`).

## Форматы сообщений

- `build_message` — инцидент: шапка `⚠️ **ts-support** · **сервер** · время`, блоки «Затронутые проекты» на каждый сервер, строка `**Сообщение:** <ссылка>`. Текст и автор **не** пересылаются.
- `build_resolved` — восстановление: `✅ … · сервер и проекты онлайн`, строка автора как основание, без блока проектов.
- `build_relay` — инцидент без сервера: шапка с ярлыком «инцидент», текст сообщения без автора, ссылка. Уходит только в каналы `no_server.relay_channels`.
- Разметка `**…**` нейтральная, `notify.py` рендерит её под каждый канал; текст автора проходит через `_literal` (двойная звёздочка → одинарная), чтобы не сломать пары маркеров. Длинные тексты режет `chunk_text`.

## Дедуп между чатами (support_announce)

- Файл общий для обоих сканов: `logs/support_announce.json`; запись: сервер → `{since, source, message_id, channels{}}`.
- `reserve()` под lock-файлом (`support_announce.lock`) помечает сервер и недостающие каналы: если алерт по серверу уже уходил в B24, второй раз он уйдёт только в Telegram.
- `close()` при восстановлении **помечает** запись `closed` (не удаляет) — так второй скан не пришлёт своё ✅. Новый инцидент снова открывает запись.
- `states()` → `open` / `closed` / `absent` — по этому решается, кто шлёт ✅.
- TTL: `announce.window_minutes` (720). Протухшие записи вычищаются при сохранении.
- Правило: ✅ уходит один раз — от того, кто закрыл открытое объявление; если в памяти записи нет, решает локальная цепочка (окно `chain.window_minutes`).

## Конфиги

`tg_support_config.json` / `b24_support_config.json`:

| Секция | Что настраивает |
|---|---|
| `incident.{words,stems,phrases}` | слова признака инцидента |
| `resolved.*` | слова восстановления, `problem_*` (важнее восстановления), `cooldown_seconds` |
| `planned.{phrases,stems,override}` | плановые работы (по умолчанию в shadow) |
| `server_stems` | корни имён серверов (`p7ru1` → `p7-ru1`, `p7.ru1`) |
| `author_marks` / `author_usernames` / `author_ids` | доверенные авторы (в b24 ещё `author_ids`) |
| `ignore_exact` | короткие реплики целиком |
| `announce.{file,window_minutes}` | общая память объявлений |
| `no_server.relay_channels` | куда пересылать безсерверный инцидент (в tg — `["b24"]`, в b24 — пусто) |
| `chain.*`, `shadow.*`, `resolved.cooldown_seconds` | цепочка, shadow-лог, отдельный cooldown восстановления |

Новое слово инцидента добавляется **в конфиг**, а не в код: словарь в `msg_parse.py` только чистая логика.

## Тесты

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests
```

- `test_process_policy.py` — решения `process()`: дедуп, цепочка, подавление, релей, поведение при недоступной памяти объявлений;
- `test_support_format.py` — тексты алертов (шапка, отсутствие автора, ссылки, разметка);
- `test_support_announce.py` — память объявлений (reserve/close/states, TTL, `closed`, `OSError`);
- `test_b24_support.py` — b24-обёртки и обход прокси;
- `test_notify_links.py` — фильтр каналов и рендер ссылок.

Новую логику → сначала тест, потом код. Тесты не ходят в сеть и не пишут в репозиторий (кроме `logs/test_shadow.jsonl` — это существующая практика, файл в `.gitignore`).

## Ловушки

- **Без `--dry-run` сканеры реально отправляют алерты** в чаты. `--dry-run` не двигает offset, дедуп, цепочку и shadow-лог.
- Инцидент без сервера: не «холостой» алерт, а shadow-запись (`incident_noserver`) + пересылка текста в `no_server.relay_channels`.
- Восстановление без открытого объявления — только лог, не рассылка.
- Системный прокси: Projects, System Monitor и портал B24 доступны **только напрямую** из корпсети (`ProxyHandler({})`, `notify.bypass_proxy()`).
- Кодировка: состояние и логи — UTF-8; в консоли Windows полагаться не на cp1251.
- Состояние и журналы — в `logs/` (в `.gitignore`): `*_alert.log`, `*_sent.json`, `*_chain.json`, `support_announce.json`, `support_announce.lock`.

## Соглашения

- Комментарии, docstring и тексты логов — по-русски; формат времени `FMT = "%Y-%m-%d %H:%M:%S"`.
- Секреты — только через `secret_get`/Credential Manager, никогда в коде и не в вывод.
- `README.md` — источник правды по поведению: меняешь логику → правишь README и `windows/README.md` в том же коммите.
- Коммит в стиле репозитория: `feat(alerts): …`, `docs: …`.
