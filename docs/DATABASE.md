# SQLite и транзакционные границы

[Миграция 005](../src/msu_sarov/migrations/005.sql) добавляет таблицы [закрытой статистики](ACTIVITY.md). По умолчанию сбор выключен. Структура профилей, фильтров и подписок не меняется.

[Миграция 004](../src/msu_sarov/migrations/004.sql) расширяет ограничение display_mode с сохранением значений. Таблица sheet_layout хранит номера и границы пар, порядок групп и кафедры последнего проверенного представления API для снимка. Первичный ключ snap ссылается на snapshots.id с каскадным удалением. При неизменных занятиях метаданные оформления обновляются отдельно, без создания уведомлений.

Рабочая [миграция 001](../src/msu_sarov/migrations/001.sql) задаёт схему v1. При запуске приложение применяет её к пустой БД. [Миграция 002](../src/msu_sarov/migrations/002.sql) добавляет users.display_mode. Существующие профили получают компактный формат. [Миграция 003](../src/msu_sarov/migrations/003.sql) разделяет ручной хеш кандидата и основу автоматического подтверждения, отдельно хранит проверенную ссылку PDF. Она инвалидирует прежние неполные подтверждения и ожидающие API-сводки нормализатора v1. Профили, подписки, фильтры и снимки остаются в БД. [Эксперименты](../research/check.py) используют исходный [исследовательский DDL](../research/schema.sql). INTEGER для Telegram uid (64 бит), флагов 0/1 и времени UTC в секундах. TEXT для календарной даты ISO, исходных значений и JSON. Дополнительно к CHECK проверять календарную допустимость дат, грамматику JSON, согласованность feed и всех ссылок домена, запрет пустых идентификаторов и URL.

```mermaid
erDiagram
    courses ||--o{ cohorts : содержит
    courses ||--o{ feeds : получает
    terms ||--o{ feeds : разделяет
    cohorts ||--o{ subjects : определяет
    subjects ||--o{ aliases : имеет
    subjects ||--|{ variants : содержит
    feeds ||--o{ snapshots : версии
    feeds ||--o| heads : указатель
    snapshots ||--o| heads : текущий
    snapshots ||--|{ coverage : покрывает
    cohorts ||--o{ coverage : участвует
    coverage ||--o{ events : включает
    variants ||--o{ events : описывает
    events ||--o{ event_teachers : состав
    teachers ||--o{ event_teachers : указан
    cohorts ||--o{ users : выбрана
    users ||--o{ subject_rules : исключает
    subjects ||--o{ subject_rules : цель
    users ||--o{ variant_rules : уточняет
    variants ||--o{ variant_rules : цель
    snapshots ||--o{ changes : сравнение
    cohorts ||--o{ changes : затронута
    changes ||--o{ outbox : порождает
    users ||--o{ outbox : получает
```

## Владение, обновление и сроки

|Таблицы|Кто пишет и как долго хранить|
|---|---|
|courses, terms, cohorts|Импорт подтверждает курс, учебный год, группу и дату наблюдения. При коллизии ключей остановить импорт. Малая справочная история остаётся, архив не предлагать как актуальную группу.|
|subjects, aliases, variants|Upsert каталога при принятии, aliases только миграцией. Сохранять до окончания учебного года + 180 дней и дольше при любых ссылках на настройки или снимки. Удалять только неиспользуемые, начиная с вариантов.|
|teachers, event_teachers|Словарь текстовых форм и принадлежность паре. Связи живут со снимком, неиспользуемые имена удалять еженедельно.|
|feeds, heads|Область источника, время попытки, последняя полная проверка, статус (new, ok, pending, unpublished, error, quarantine), кандидат и активный указатель. При сбое менять только состояние попытки. Завершившийся feed архивировать спустя 180 дней при отсутствии ссылок.|
|snapshots, coverage, events|Только вставка полного принятого набора. Хранить head, его непосредственного предшественника и версии, нужные changes. Прочие чистить спустя 48 ч. Удалять через CASCADE от snapshots после проверок. Архивный head снимать только вне доступного периода и без зависимостей.|
|users|Одна запись на private uid, отдельный chat_id не нужен. Выбор группы, ревизия, согласие и блокировка меняются атомарно. Формат compact, detailed или table сохраняется без изменения ревизии подписки. Удаление по запросу либо после 365 дней неактивности, предупредить в политике. touched обновлять максимум раз в сутки при взаимодействии.|
|subject_rules, variant_rules|Профиль владеет правилами в разных группах через цель, только текущая доступна для редактирования. До сброса/удаления пользователя. Каскад при удалении.|
|changes|Неизменяемый план по паре версий одной области для одной группы. Срок 7 дней, пока есть outbox не удалять.|
|outbox|Одна сводка на переход и uid. Завершённые 48 ч, unknown/dead 7 дней, незавершённые по [политике](NOTIFICATIONS.md). Удаление профиля каскадное.|
|service_state|Глобальная пауза отправителя после 429 в UTC. Запись ключа pause_until обновляется при следующем 429. При закрытом пилоте ключ pilot_uid закрепляет ID первого зарегистрированного тестировщика.|
|applied|Обезличенные update_id успешных мутаций, защита от повторной обработки после рестарта, 48 ч. Нет FK к пользователю.|

Индексы в DDL покрывают чтение группы и диапазона, подписчиков, due и аренду, удаление связей, выборку истории. Для небольших справочников достаточно PK/UNIQUE. На росте проверять EXPLAIN QUERY PLAN. Внешний ключ на пользователя не даёт разрешения менять его правила. Репозиторий принимает uid только из проверенного контекста и проверяет, что целевой предмет/вариант относится к текущему gid. Сравнение ключей SQL с BINARY после нормализации Python, не полагаться на NOCASE для кириллицы.

## Рабочие запросы

Именованные параметры привязывать через sqlite3. Полное расписание перед фильтрацией уже в events. Проекция пользователя (граничные даты включены) с выбором одного индекса на диапазон

```sql
SELECT e.*, f.source, f.checked_at, f.status
FROM users u JOIN events e ON e.gid=u.gid
JOIN heads h ON h.snap=e.snap JOIN feeds f ON f.id=h.feed
LEFT JOIN subject_rules s ON s.uid=u.uid AND s.subject=e.subject
LEFT JOIN variant_rules r ON r.uid=u.uid AND r.variant=e.variant
WHERE u.uid=:uid AND e.day BETWEEN :lo AND :hi
  AND coalesce(r.enabled, s.uid IS NULL)=1
ORDER BY e.day, e.start_min IS NULL, e.start_min, e.eid;
```

Список статусов отдельно, чтобы отличить «скрыто», «нет строк» и «не получено». Запрашивать также известные feeds без head по курсу/году и состоянию, сверять с ожидаемыми датами в приложении.

```sql
SELECT c.day, f.source, f.checked_at, f.status, count(e.eid) AS total
FROM users u JOIN coverage c ON u.gid=c.gid
JOIN heads h ON h.snap=c.snap JOIN feeds f ON f.id=h.feed
LEFT JOIN events e ON (e.snap,e.gid,e.day)=(c.snap,c.gid,c.day)
WHERE u.uid=:uid AND c.day BETWEEN :lo AND :hi
GROUP BY c.snap,c.gid,c.day;
```

Пример явного исключения ветви при включённом предмете. Проверить rowcount каждого условного изменения, при нуле откатить и перерисовать экран. При совпадении с наследуемым значением вместо INSERT выполнять DELETE по (uid,variant). Для массового действия один захват ревизии.

```sql
BEGIN IMMEDIATE;
INSERT INTO applied VALUES(:update_id,:expires) ON CONFLICT DO NOTHING;
UPDATE users SET rev=rev+1 WHERE uid=:uid AND rev=:rev AND gid=:gid
 AND EXISTS(SELECT 1 FROM cohorts WHERE id=:gid AND catalog_rev=:catalog);
INSERT INTO variant_rules(uid,variant,enabled)
 SELECT :uid,v.id,0 FROM variants v JOIN subjects s ON s.id=v.subject
 WHERE v.id=:vid AND s.gid=:gid
ON CONFLICT(uid,variant) DO UPDATE SET enabled=excluded.enabled;
UPDATE outbox SET state='obsolete',updated=:now WHERE uid=:uid
 AND state IN ('ready','leased','retry');
COMMIT;
```

Первичная регистрация — `INSERT INTO users(uid,gid,touched) VALUES(?,?,?)` после сверки каталога, повторный /start только читает. Удаление — `DELETE FROM users WHERE uid=? AND rev=?` с обработкой повтора через applied и инвалидированием экранов. Для выключения предмета в одной транзакции удалить его дочерние переопределения и вставить (uid,subject) после тех же проверок.

```sql
-- Публикация. Между BEGIN и COMMIT вставить также снимок, coverage, events,
-- связи, changes и рассчитанные задания. Условия ниже для непервой версии.
BEGIN IMMEDIATE;
UPDATE heads SET snap=:new WHERE feed=:feed AND snap=:expected;
-- Если changes() != 1, ROLLBACK. Для первой версии INSERT без замены.
UPDATE feeds SET status='ok',checked_at=:now,attempted_at=:now,
 pending_hash=NULL,pending_since=NULL WHERE id=:feed;
COMMIT;

BEGIN IMMEDIATE;
UPDATE outbox SET state='leased',lease_until=:now+60,updated=:now
 WHERE id=(SELECT id FROM outbox WHERE state IN ('ready','retry') AND due<=:now
           ORDER BY due,id LIMIT 1)
 RETURNING id,uid,change_id,rev;
COMMIT;
```

Прочитать RETURNING полностью до COMMIT. Изменения head и адресатов одной публикации неделимы. Вставлять changes только после проверки одинакового feed у before/after и принадлежности группы. Приложение не даёт SQL-консоль пользователю.

## Эксплуатация

SQLite выбран из-за локального диска, одного писателя, встроенных транзакций и малого объёма. JSON-файлы усложняют согласованную запись нескольких сущностей. Серверная СУБД оправдана при независимых писателях на нескольких машинах или устойчивой очереди записи после оптимизации.

* Один сериализованный писатель в собственном потоке, максимум два короткоживущих читателя по соединению на поток, query_only для читателей. На каждом соединении foreign_keys=ON, busy_timeout=5000, synchronous=FULL для писателя, cache_size=-4096. WAL только на локальной ФС. Контрольные точки только через писателя, PASSIVE после крупных пакетов, TRUNCATE в тихое окно при отсутствии долгих читателей. Проверить наличие исправления [WAL-reset](https://www.sqlite.org/wal.html#the_wal_reset_bug) в дистрибутиве (3.51.3+, исправленные ветки 3.50.7, 3.44.6 или подтверждённый backport). До подтверждения на устройстве использовать один доступ к БД через одно соединение без параллельных checkpoint/backup или rollback journal с FULL. Прототип проверяет синтаксис и сценарии, не сертифицирует библиотеку.
* Сеть, парсинг и классификация вне транзакций. Ограничить повторы SQLITE_BUSY с jitter до двух повторов целой транзакции, проверяя исходный head/rev. Неизвестный результат COMMIT сначала сверять по ключам. SQLITE_FULL/CORRUPT — остановить запись и доставку, [процедура восстановления](RASPBERRY_PI.md).
* Изменения схемы — нумерованные SQL-миграции под эксклюзивным запуском, резервная копия до обновления, проверка user_version, foreign_key_check и quick_check, повышение версии вместе с COMMIT. Не смешивать Python executescript с открытой внешней транзакцией из-за возможного предварительного COMMIT. Старый бинарник отказывается от более новой схемы.
* Ежесуточно [Online Backup](https://sqlite.org/backup.html) через Connection.backup, проверка копии integrity_check и FK. Не копировать одиночный файл работающей WAL-БД. Чистка в порядке applied, outbox, changes, снимки, справочники, по 100 строк за транзакцию с паузой. При каскаде удалять по одному снимку. Повторно использовать свободные страницы, не выполнять ежедневный VACUUM. Следить за page_count, freelist_count и WAL. Ограничения объёма в [расчёте](PERFORMANCE.md).

### Ответы вне покрытия

Состояния отдельных дат без валидного снимка (неизвестный семестр, ожидание публикации, незавершённый запрос) сохранять в ограниченной оперативной карте (course, day) → (state, observed_at) на текущее окно. Для известного семестра также обновлять feeds.status. Не вставлять фиктивные строки coverage. После рестарта до опроса показывать только подтверждённые доступные дни с checked_at и пометкой о повторной проверке, для остальных «Нет проверенных данных». Это позволяет пережить отсутствие semester и не смешать «ещё не опубликовано» с «занятий нет».
