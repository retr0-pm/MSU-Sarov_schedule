# Модульный монолит

Один экземпляр Python 3.11+ под systemd. Один цикл asyncio обслуживает Telegram и координирует фоновые операции. Бот показывает уже сохранённые данные. Обращение студента не запускает сбор с сайта. Изолированный короткоживущий процесс для PDF ограничивает сбои на недоверенном документе. Никаких внешних очередей и публичного сервера.

```mermaid
flowchart LR
    Clock[Планировщик] --> HTTP[Клиент МГУ]
    HTTP --> API[Дневные JSON]
    HTTP --> PDF[Ведомости сессии]
    API --> Check[Проверка покрытия]
    PDF --> Check
    Check --> Norm[Нормализация]
    Norm --> Cat[Каталог и варианты]
    Cat --> Diff[Сравнение версий]
    Diff --> Tx[Публикация]
    Tx --> Rules[Персональная проекция]
    Rules --> Tx
    Tx --> DB[(SQLite)]
    DB --> Worker[Отправитель]
    Worker --> TG[Telegram]
    TG --> Poll[Long polling]
    Poll --> UI[Экраны и команды]
    UI --> Rules
    UI --> DB
    DB --> UI
    UI --> TG
```

## Размер и зависимости

|Подход|Оценка для задачи|
|---|---|
|[python-telegram-bot](https://docs.python-telegram-bot.org/en/stable/) 22.8|Выбран базовый пакет, async Bot, типизированные объекты, HTTPX. Без JobQueue, persistence, webhook и дополнительных расширений. Достаточно для getUpdates, сообщений, клавиатуры и классификации ошибок.|
|[aiogram 3](https://docs.aiogram.dev/en/latest/)|Сильные роутеры и FSM, aiohttp. Уместен при сложных диалогах, здесь краткоживущие экраны и один профиль в SQLite. Дополнительный стек зависимостей потребует проверки ARM-колёс.|
|Собственный HTTP-клиент Telegram|Позволяет убрать библиотеку, но придётся поддерживать типы обновлений, разбор ошибок, multipart и совместимость API. Экономия памяти не измерена.|

Стартовый стек — PTB 22.8, совместимый HTTPX 0.28.x, requests 2.32+ <3 для адаптации старого клиента в выделенном потоке, стандартные sqlite3, zoneinfo, tomllib, asyncio, logging, html.parser. Для ведомостей — отдельный профиль окружения pdfplumber 0.11.x, не вызывать растеризацию в штатном режиме. До фиксации релиза построить lock с хешами, выполнить установку и тесты на Linux aarch64 с выбранным Python 3.11+ и системной tzdata. Проверить наличие колёс всех транзитивных зависимостей, в том числе PDF, и актуальные исправления. При проблеме PDF сохранять предупреждение и прямую ссылку, полный релиз покрытия сессии блокировать. Версии — исходные кандидаты, установка на плате ещё не проверена.

## Предлагаемое дерево и контракты

```text
src/msu_sarov/
  __main__.py  config.py  diagnostics.py  scheduler.py
  source/   client.py  discovery.py  validate.py  exams.py
  domain/   model.py  normalize.py  catalog.py  choices.py  rules.py  diff.py
  storage/  sqlite.py  migrations/  queries.py  outbox.py
  service/  refresh.py  timetable.py  preferences.py  delivery.py
  bot/      polling.py  routes.py  screens.py  callbacks.py  transport.py
tests/      fixtures/  unit/  integration/  replay/  load/
```

Предметные функции чистые, без Telegram, БД и HTTP. Входы — frozen dataclass со slots и tuple, время и генератор случайных чисел внедряются. Репозитории скрывают SQL. Ниже `Result[T] = Ok(value:T) | Err(code, retryable, retry_after?, scope?)`, отсутствие публикации — штатное значение, не исключение Python.

|Модуль|Контракт и граница|
|---|---|
|config, diagnostics|`load(path) → Settings` проверяет интервалы, лимиты, URL из разрешённого набора и пути. `health(now) → Health` возвращает состояние циклов, lag, размеры, статусы источников и очереди, без текстов и uid.|
|scheduler|`plan(today, courses) → tuple[DayKey,...]` уникален. `run_due(clock, stop)` исключает перекрытие, задержка с jitter, без догоняющих серий.|
|source.discovery, client|`discover(html) → Result[tuple[int,...]]`, `get_day(DayKey) → Result[RawDay]`. Только получение, ограничение размеров, проверка HTTP и декодирование.|
|source.validate, exams|`validate(days, expected, probes) → Result[tuple[Segment,...]]` различает VerifiedInput, Unpublished, Unknown. `parse_exam(bytes, scope) → Result[ExamTable]` проверяет заголовки и полноту ячеек.|
|domain.normalize, catalog|`expand(VerifiedInput) → Result[tuple[DraftEvent,...]]`, `resolve(drafts, registry) → Candidate + CatalogPatch`. Временные ключи до SQL upsert. Модель и происхождение в [описании данных](DATA_MODEL.md).|
|domain.choices, rules|`classify(events) → tuple[ChoiceSet,...]`, `visible(event, Preferences) → bool`. [Общие правила](FILTERING.md) для просмотра и рассылки.|
|domain.diff|`compare(old, candidate, cutoff) → Plan` с pairs, confidence, changed_fields, coverage, pending_reason и несопоставленными сторонами. `project(plan, prefs, other_sources) → Digest?`.|
|storage.sqlite, queries|`read_view(uid, interval) → ViewData` в одной читающей транзакции. `publish(expected_head, plan) → Published(snap,n_jobs) or Conflict` записывает каталог, события и очередь. `edit(uid, rev, catalog_rev, action) → Profile or Stale`.|
|service.refresh|`refresh(course, window) → RefreshReport` по сегментам (unchanged, promoted, pending, refused). Не смешивает ошибки курсов.|
|service.timetable, preferences|`show(uid, period) → ScreenModel` различает нет данных и скрытые пары. `apply(context, action) → ScreenModel` проверяет владельца и область.|
|storage.outbox, service.delivery|`claim(now) → Lease?`, `prepare(lease) → Digest or Obsolete`, `complete(lease, outcome)` условен по попытке. [Состояния](NOTIFICATIONS.md).|
|bot|`route(Update) → Action`, `render(model) → Screen(text, rows)`, `send(uid, screen) → Accepted or Rejected or Unknown`. Домен не импортирует PTB.|

## Последовательности

```mermaid
sequenceDiagram
    participant P as Планировщик
    participant S as МГУ
    participant D as Проверка и сравнение
    participant B as SQLite
    participant W as Отправитель
    P->>S: По одному GET на курс и дату
    P->>S: Контрольная дата сегмента
    P->>D: Матрица и ожидаемые дни
    D->>B: Прочитать head и каталог
    alt Ошибка или ожидание подтверждения
        D->>B: Сохранить только статус попытки
    else Есть проверенная версия
        D->>B: BEGIN IMMEDIATE и проверка head
        D->>B: Снимок, правила адресатов, дельта, очередь, head
        D->>B: COMMIT
        W->>B: Аренда, проверка профиля
        W->>W: Отправить вне транзакции
        W->>B: Зафиксировать исход
    end
```

**Запуск.** Проверить права, время и схему, восстановить аренды, открыть клиент Bot, сверить getMe с настроенным id отдельного бота, убедиться в отсутствии webhook. Не удалять чужой webhook. Запустить сбор, polling, доставку и уборку с независимыми обработчиками сбоев. Telegram недоступен — сбор продолжается. При SIGTERM прекратить новые операции, дать до 25 с на завершение, оставить неясные sending для восстановления и закрыть соединения.

**Чтение.** В приватном чате получить текущий профиль, версии, coverage и проекцию одним чтением. Объединить источники по [модели](DATA_MODEL.md), вернуть экран. Никаких long-running транзакций во время ответа. Изменение правила — проверка контекста и CAS, после commit перечитать экран. При Stale ответить новой клавиатурой.

**Polling.** Один `Bot.get_updates` с timeout 30 с и HTTP read timeout 40 с, limit 25, allowed_updates message и callback_query. Следующий offset = последний последовательно обработанный update_id + 1 только после успешной обработки или безопасного отказа. Мутации фиксируют applied до подтверждения. После обрыва возможен повтор ответа, не повтор мутации. Ошибку входа закрыть безопасно, временную ошибку БД повторить с задержкой, не продвигая offset через незавершённую операцию. Не полагаться на бесконечное хранение обновлений в [Bot API](https://core.telegram.org/bots/api#getupdates).

**Сбор.** Каждый час со случайным сдвигом до 3 минут, не чаще одного запроса в 2,2 с на весь домен. GET connect 5 с, read 15 с, общий бюджет 10 минут, до двух повторов безопасного чтения с паузой 5/20 с и jitter. При 429 соблюдать Retry-After даже за пределами цикла, при последовательных ошибках остановить серию. Постоянная 4xx или несовпадение схемы — диагностика, без агрессивных повторов. Ежедневные discovery и ведомости делят тот же лимит. При рестарте учитывать attempted_at, не запускать лавину. При неизменном содержимом обновить freshness. Сбой отдельного компонента не теряет head. Фатальный сбой цикла или нарушенный инвариант — ненулевой выход для systemd.

### Профиль проверок при запуске

Разделять проверку Telegram и сбор сайта на независимые задачи. Проверка getMe обязательна перед любым polling и отправкой, но её повтор не останавливает загрузку источников. При недостоверных часах разрешено только чтение ранее подтверждённых данных с предупреждением до синхронизации. Предотвратить второй экземпляр advisory lock в StateDirectory, при конфликте Telegram не запускать параллельный getUpdates.
