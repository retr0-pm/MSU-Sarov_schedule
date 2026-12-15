# Установка и эксплуатация

Предполагается Raspberry Pi OS Lite 64-bit, Python 3.11+ и systemd. Подготовьте релиз из проверенного коммита, запишите SHA и сохраните предыдущий релиз. Файлы устанавливает оператор. [Контуры изоляции и процедуры восстановления](../docs/RASPBERRY_PI.md).

1. Создайте системного пользователя `msu-schedule` без доступа к управлению ПК. Разместите релиз в `/opt/msu-schedule/releases/<SHA>`, владелец root, код доступен службе на чтение.
2. Соберите для целевого Python два окружения из `uv.lock`. Проверяйте доступность колёс до установки, не компилируйте зависимости на плате. Пример сборки в каталоге релиза с установленным uv.

   ```sh
   uv export --locked --no-dev --no-emit-project -o requirements.runtime.txt
   uv export --locked --no-dev --no-emit-project --extra pdf -o requirements.pdf.txt
   uv build --wheel --locked
   python3 -m venv venv
   python3 -m venv pdf-venv
   venv/bin/python -m pip install --only-binary=:all: --require-hashes -r requirements.runtime.txt
   pdf-venv/bin/python -m pip install --only-binary=:all: --require-hashes -r requirements.pdf.txt
   venv/bin/python -m pip install --no-deps dist/msu_sarov_schedule-0.1.0-py3-none-any.whl
   pdf-venv/bin/python -m pip install --no-deps dist/msu_sarov_schedule-0.1.0-py3-none-any.whl
   ```

   Для офлайн-установки предварительно скачайте колёса на системе целевой архитектуры из этих же списков с хешами и передайте их с релизом. В команды pip добавьте `--no-index --find-links wheelhouse`. Проверьте происхождение и SHA колеса приложения по артефакту собственной сборки.

3. Подготовьте `/etc/msu-schedule/config.toml` по [шаблону](config.example.toml), режим 0640 root:msu-schedule. Укажите контакт оператора и ID нового бота. Поместите отдельный токен в `/etc/msu-schedule/telegram.token`, режим 0600 root:root. unit передаёт его через LoadCredential. Учитывайте права прежней службы и фактические InaccessiblePaths в новом drop-in.
4. Переключите `/opt/msu-schedule/current` атомарной заменой симлинка. Скопируйте пять файлов `*.service` и `*.socket`/`*.timer` этого каталога в `/etc/systemd/system`. Проверьте `systemd-analyze verify` для новых unit и исполняемые пути. Затем

   ```sh
   sudo systemctl daemon-reload
   sudo systemctl enable --now msu-schedule-pdf.socket msu-schedule.service msu-schedule-health.timer
   systemctl status msu-schedule.service
   journalctl -u msu-schedule.service --since today
   ```

5. Для закрытого пилота задайте allowed_user_ids с Telegram ID тестовых участников. При пустом списке тестировщик может войти через pilot_username. Первый /start из личного чата с таким именем закрепляет числовой ID в SQLite. При смене имени доступ остаётся у закреплённого ID. Без pilot_username пустой список перекрывает регистрацию, ответы и рассылку. Отсутствие параметра оставляет публичный режим. Перед пилотом проверьте изолированный тестовый бот, сценарии T14–T16, установку ARM64, время/NTP, чтение официальных источников, свободное место и отрицательную проверку доступа к ресурсам прежнего бота. [Матрица](../docs/TESTING.md).

## Доступ к Telegram в закрытом пилоте

Параметр telegram_proxy принимает локальный HTTP CONNECT endpoint вида `http://127.0.0.1:18094` и передаётся только Telegram-клиенту. TLS проверяется для api.telegram.org. Импорт МГУ использует собственное прямое подключение. Временный SSH-туннель подходит для проверки с ПК. Для автономной работы проверьте отдельный устойчивый исходящий маршрут с Pi.

## Пилот на 32-битной Raspbian

Для устройства с `dpkg --print-architecture = armhf` runtime-колёса из lock можно перенести с рабочего компьютера и установить из wheelhouse. Штатный набор PDF для ARM64 не переносится целиком на armhf. В закрытом пилоте использовано отдельное PDF-окружение с pdfplumber 0.11.9, pdfminer.six 20251230, pypdfium2 5.15.2 armv7l и пакетами Raspbian Pillow 11.1.0 и cryptography 43.0.0. Системные пакеты Pillow и библиотек распаковываются через dpkg-deb в приватный каталог релиза, вне системного APT. Для PDF-службы задать PYTHONPATH на приватные Python-пакеты и LD_LIBRARY_PATH на каталог arm-linux-gnueabihf. Проверить импорты и обе ведомости через Unix-сокет перед включением пилота. Основной процесс использует свой venv и штатный lock.

## Локальные команды оператора

Запускать при остановленном основном unit от пользователя службы. Используйте тот же config, по умолчанию `/etc/msu-schedule/config.toml`. Для проверки ведомостей оставьте включённым локальный PDF-сокет.

- `msu-schedule check` проверяет целостность SQLite.
- `msu-schedule status` выводит состояния и отпечатки кандидатов без персональных данных.
- `msu-schedule refresh` загружает проверенные снимки, не обращаясь к Telegram.
- `msu-schedule accept <feed> <hash> [--source exam]` повторно скачивает кандидата и принимает подтверждённый оператором хеш без рассылки.
- `msu-schedule backup <путь>` создаёт проверенную копию. При разрешённом backup_dir служба создаёт локальную копию в сутки и меняет её по семидневной ротации. Храните зашифрованную копию на отдельном устройстве.
- `msu-schedule forget-profiles --confirm-empty-profiles` очищает восстановленную БД от профилей, фильтров и заданий до возвращения сервиса в сеть, если актуальность согласий и удалений неизвестна.

Для обновления остановите unit и PDF-сокет, сохраните копию, проверьте новый релиз, переключите симлинк и возобновите службы. При несовместимой схеме применяйте проверенную миграцию либо процедуру восстановления из архитектурного руководства. Проверка heartbeat сообщает о сбоях через локальный журнал. Основная служба перезапускается systemd после фатального сбоя. Автоматический перезапуск из вспомогательного timer намеренно не наделён правами управления службами.
