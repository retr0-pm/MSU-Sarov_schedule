# MSU-Sarov Schedule

Проект персонального расписания МГУ в Сарове для Telegram. Студент выбирает курс и группу, сразу видит все доступные занятия, при желании убирает ненужные варианты и включает уведомления. Планируется автономная работа на Raspberry Pi 3B.

Исходный код Telegram-бота, SQLite, импорт JSON и изолированный импорт экзаменационных ведомостей находятся в этом репозитории. Для установки используйте [комплект systemd](deploy/README.md). [Отчёт о проверках и готовности](docs/IMPLEMENTATION_REPORT.md).

## Что определило проект

В «Оформлении» доступна [классическая таблица](docs/TABLES.md). Примеры PNG для [одной группы](docs/examples/2-2026-12-09-skt.png) и [второго курса](docs/examples/2-2026-12-09-course.png) построены по публичным данным за один день.

* [Публичный API](https://sarov.msu.ru/education/schedule) отдаёт данные сразу по курсу. Два курса и десять групп в декабрьской выборке обслуживаются одной общей загрузкой по датам.
* [Ведомости сессии](https://sarov.msu.ru/education/exams) содержали экзамены на даты с пустым lessons. Для них предусмотрен отдельный проверяемый импорт.
* Идентификаторы каталога переживают сдвиг окна. Фильтры вычисляются только при просмотре и определении адресатов. При ошибке источника сохраняется последняя проверенная версия.

## Навигация

|Задача|Документы|
|---|---|
|Проверить предпосылки|[Аудит](docs/SOURCE_AUDIT.md) · [API и экзамены](docs/API_RESEARCH.md) · [Требования](docs/REQUIREMENTS.md)|
|Понять систему|[Архитектура](docs/ARCHITECTURE.md) · [Решения](docs/DECISIONS.md) · [Модель](docs/DATA_MODEL.md) · [SQLite](docs/DATABASE.md)|
|Реализовать поведение|[Фильтры](docs/FILTERING.md) · [Сравнение](docs/CHANGE_DETECTION.md) · [Уведомления](docs/NOTIFICATIONS.md) · [Экраны](docs/BOT_UX.md)|
|Проверить и выпустить|[Безопасность](docs/SECURITY.md) · [Raspberry Pi](docs/RASPBERRY_PI.md) · [Нагрузка](docs/PERFORMANCE.md) · [Испытания](docs/TESTING.md) · [Этапы](docs/IMPLEMENTATION_PLAN.md)|

## Воспроизведение

Python 3.11+, SQLite с STRICT и JSON и шрифты Liberation Serif (Regular и Bold из fonts-liberation). После установки зафиксированных зависимостей интеграционные тесты используют подставные источники и Telegram.

```sh
uv sync --locked --extra pdf
uv run --no-sync python -m unittest discover -s tests -v
```

Исследовательские эксперименты архитектурного этапа выполняются офлайн без сторонних пакетов.

```sh
python3 -B research/check.py
python3 -B research/replay.py
python3 -B research/bench.py
```

[Схема](research/schema.sql), [журнал наблюдений](research/observations.csv), [обезличенные фрагменты](research/fixtures/) и [результаты стенда](research/bench.txt) предназначены для проверки решений. Из фрагментов удалены посторонние строки, имена преподавателей заменены, заголовок объявления обобщён. Это не полные дни для публикации. Суффиксы CSV описаны в исследовании. Исходные архивы и PDF не распространяются. Лицензия на собственные материалы — [MIT](LICENSE).
