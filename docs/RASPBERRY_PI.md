# Эксплуатация на Raspberry Pi 3B

Устанавливаемые файлы и актуальные команды находятся в [deploy](../deploy/README.md). На физической плате команды ещё не выполнялись. [Pi 3B](https://www.raspberrypi.com/products/raspberry-pi-3-model-b/) имеет 1 ГБ RAM. Цель — Raspberry Pi OS Lite 64-bit, без GUI и без входящего HTTP. Плата уже обслуживает отдельную инфраструктуру. До установки измерить свободную RAM, остаток диска, питание, температуру и доступность сети. Проверить aarch64, версии Python, systemd, SQLite и доступность cgroup. Не менять глобальные настройки, сетевой режим, sudoers или службу управления ПК.

## Установка

1. Создать отдельного системного пользователя и группу `msu-schedule` без домашнего каталога и входа. Пример для новой установки
   ```sh
   sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin msu-schedule
   sudo install -d -o root -g root -m 0755 /opt/msu-schedule/releases
   sudo install -d -o root -g msu-schedule -m 0750 /etc/msu-schedule
   ```
2. Проверенный артефакт в `/opt/msu-schedule/releases/<git-sha>/`. В каждом релизе отдельный venv под Python 3.11+, wheel приложения, lock и wheelhouse для aarch64. Устанавливать `venv/bin/python -m pip install --no-index --find-links wheelhouse --require-hashes -r requirements.lock` с хешем самого приложения. Сборку выполнять без прав root. Код и venv после установки доступны службе только на чтение. Симлинк `current` заменять атомарным rename в том же каталоге.
3. Несекретный config.toml root:msu-schedule 0640 с ожидаемым bot_id, timezone Europe/Moscow, интервалом 3600, лимитами и контактом оператора. Токен **отдельного** бота в `/etc/msu-schedule/telegram.token` root:root 0600, ввод без попадания в history или stdout. Читать через CREDENTIALS_DIRECTORY. Не обращаться за конфигурацией к другим ботам. Проверить getMe и отсутствие webhook только у нового бота.
4. Файл состояния `/var/lib/msu-schedule/schedule.sqlite3`, права 0600. Первичная миграция перед polling, повторные только в режиме обслуживания. Тестовые данные и рабочая БД раздельно.

## Пример основного unit

```ini
[Unit]
Description=MSU Sarov Schedule
After=network.target time-sync.target
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
Type=simple
User=msu-schedule
Group=msu-schedule
WorkingDirectory=/opt/msu-schedule/current
ExecStart=/opt/msu-schedule/current/venv/bin/python -B -m msu_sarov --config /etc/msu-schedule/config.toml
LoadCredential=telegram.token:/etc/msu-schedule/telegram.token
StateDirectory=msu-schedule
StateDirectoryMode=0700
RuntimeDirectory=msu-schedule
RuntimeDirectoryMode=0700
UMask=0077
Restart=on-failure
RestartSec=15
TimeoutStopSec=35
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
ProtectProc=invisible
CapabilityBoundingSet=
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
RestrictSUIDSGID=yes
LockPersonality=yes
MemoryHigh=180M
MemoryMax=256M
CPUQuota=100%
TasksMax=32
LimitCORE=0
LogRateLimitIntervalSec=60
LogRateLimitBurst=60

[Install]
WantedBy=multi-user.target
```

Статическая проверка systemd-analyze verify на стенде прошла при подстановке /usr/bin/python3 в копию вместо будущего пути venv. Исходный шаблон требует установленного исполняемого файла. Запуск на плате не проверялся.

CPUQuota 100% — бюджет одного ядра, а не всей платы. Уточнить лимиты после совместного теста. ProtectSystem оставляет многие файлы читаемыми. До установки закрыть доступ нового uid к ресурсам прежнего бота, в том числе через InaccessiblePaths в **новом** drop-in для фактических путей вне /home. Проверить отрицательные права без чтения секретов. Если прежний сервис открывает незащищённое управление по локальной сети, сначала изолировать исходящие соединения нового uid к этим адресам, проверить доступ к DNS, Telegram и МГУ. При невозможной изоляции не включать сервис на этой плате.

Для PDF подготовить `msu-schedule-pdf.socket` с ListenStream=/run/msu-schedule-pdf.sock, SocketMode=0660, SocketGroup=msu-schedule, Accept=yes, MaxConnections=1 и шаблон `msu-schedule-pdf@.service` со StandardInput=socket, StandardOutput=socket, отдельным ExecStart без токена. Ограничения [обработчика](SECURITY.md), в том числе InaccessiblePaths для /etc/msu-schedule, /var/lib/msu-schedule и /run/credentials основного сервиса. Валидация unit через systemd-analyze verify на целевой ОС. Затем

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now msu-schedule-pdf.socket msu-schedule.service
systemctl status msu-schedule.service
journalctl -u msu-schedule.service --since today
systemctl show msu-schedule.service -p MemoryCurrent -p NRestarts
```

Временные сетевые ошибки обрабатываются внутри приложения. При исчерпании лимита перезапусков разбирать причину, затем reset-failed только для этого unit. Служба пишет атомарный health.json в RuntimeDirectory раз в минуту. Локальный timer каждые 5 минут сверяет heartbeat, время удачного polling и успешной проверки каждого feed, глубину и возраст очереди, unknown, free disk и возраст копии. При зависании цикла >5 минут проверить журнал и при необходимости перезапустить только новый unit. Timer не имеет полномочий перезапуска, аварийный выход обработает Restart=on-failure. Недоступность внешних систем лишь журналировать. Не изменять общую политику journald, использовать лимит сообщений и при необходимости отдельное пространство журнала.

## Резервирование, возврат версии и аварии

* Ежедневно и перед миграцией создать копию через sqlite3 backup в отдельном защищённом временном файле, проверить integrity_check=ok, пустой foreign_key_check, user_version и читаемость head. Шифровать ключом получателя оператора и передавать на отдельный носитель, не в GitHub. Не включать токен. Ротация максимум 7 суток, ежемесячный тест восстановления на отдельной БД без сети. При отсутствии внешнего носителя явно отмечать риск потери всей карты.
* Установка обновления — проверка SHA и зависимостей, закрытие мутаций и отправки, остановка unit и PDF socket, контрольная копия, миграция, offline smoke с запретом отправки, переключение current, запуск, проверка версии, журналов, head и тестового чата с согласия владельца. Старый релиз оставить. До допуска пользовательских операций возможен возврат к предмиграционной копии и предыдущему current. После открытия записи откат только с совместимой БД или протестированной обратной миграцией, иначе восстановление по правилам ниже.
* Аварийное восстановление — остановить unit, сохранить повреждённый комплект БД/WAL/SHM в закрытом карантине, развернуть проверенную копию в новом каталоге без прежних sidecar-файлов. Если нельзя доказать актуальность согласий и удалений, **до выхода в сеть** очистить users с каскадом правил и очереди, отбрасывать старые ожидающие обновления нового бота после подтверждения оператором, заново зарегистрировать студентов. При гарантированно актуальной копии всё равно обезвредить все недоставленные задания, повторно проверить источник и принять базу без ретрорассылки. При отсутствии копии — чистая БД, полная загрузка и новая регистрация. Обычная перезагрузка с целой БД этого не требует.

|Сбой|Действие|
|---|---|
|Питание|Устойчивое питание, желательно UPS и качественная endurance microSD. После загрузки проверить часы/NTP до удаления, сравнения и рассылки, WAL recovery и quick_check. Синхронная запись не спасает от физической порчи.|
|Нет интернета/Telegram|Кэш остаётся на диске, Telegram без связи не показывает новые ответы. Повторять polling с ограниченной задержкой, восстанавливать очередь с проверкой срока.|
|Нет МГУ или не прошла проверка|Показывать последний head на доступную дату с временем проверки и предупреждением. Для не покрытой даты ответ «нет проверенных данных».|
|Повреждена БД|Не рассылать и не считать отсутствие строк отменой. Восстановить на исправном носителе.|
|Мало места|При остатке <512 МиБ очистить только истёкшие записи и сообщить оператору. При <256 МиБ или SQLITE_FULL остановить импорт и отправку, откатить транзакцию, доступное чтение с предупреждением. Не удалять WAL вручную. После освобождения места проверить БД и head.|
|Рестарт во время отправки|Не повторять sending вслепую. [Машина состояний](NOTIFICATIONS.md).|
