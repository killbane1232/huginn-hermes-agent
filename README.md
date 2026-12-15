# Hermes × Huginn

Плагин канала `huginn` для [Hermes Agent](https://github.com/NousResearch/hermes-agent).
Отдельный подпроект: Hermes получает сообщения из сети Huginn через
[Huginn Bot API](https://github.com/killbane1232/huginn-bot-api), запускает обычную сессию агента
и возвращает ответ в тот же чат.

```text
Huginn Messenger ↔ RNS ↔ Huginn Bot API ↔ плагин huginn ↔ Hermes Gateway ↔ агент
```

## Возможности

- Личные сообщения и группы, команды Hermes (`/new`, `/help` и другие).
- Авторизация штатными allowlist/pairing-механизмами Hermes. В личных чатах
  идентификатор пользователя — полный `login:signature`, а не отображаемое имя.
- Long polling с отдельной очередью обработки, восстановлением после сетевых
  ошибок, ограниченной памятью и подавлением повторных `msg_id` в пределах процесса.
- Фильтрация исходящих сообщений ядра и событий состояния.
- Кнопки под сообщениями: уточнения с одиночным/множественным выбором,
  подтверждения команд, exec approvals, выбор модели и других настроек.
- Редактирование отправленного сообщения по ID через общий API Huginn.
- Текстовые ответы с разбиением длинных сообщений, отправка локальных документов
  через multipart (до 63 MiB), отдельная отправка для cron без запуска polling.
- Изоляция конфигурации профилей Hermes и блокировка второго Hermes-потребителя
  для того же bot peer на одной машине.

## Требования

Нужны настроенный Hermes Agent, его Python-окружение с `httpx` и работающий
Huginn Bot API. Проверено на исходниках Hermes
`0f3d79346c3aeb267d285d32563422959cd225bd` (2026-12-01), включая реальные
`PluginContext`, `PlatformConfig`, `BasePlatformAdapter` и `MessageEvent`.
Используется текущий API platform plugins; совместимость со старыми версиями
Hermes до появления этих интерфейсов не заявляется.

Для агента запустите отдельный экземпляр Bot API с собственной идентичностью и
SQLite-базой. Настройте сеть Reticulum на стороне Bot API. В `MUNINN_ADDR`
укажите адрес `rns://` с 32 шестнадцатеричными цифрами из журнала Muninn,
в `HUGINN_RNS_CONFIG` — путь к конфигурации интерфейсов RNS. Сам плагин
использует HTTP(S)-адрес REST-сервиса в `HUGINN_BOT_API_URL`.

Очередь Bot API `/updates` имеет одного потребителя: не подключайте
к тому же экземпляру Tartarus, второй gateway на другом хосте или ручной polling.
Иначе они будут забирать события друг у друга. `/healthz` и `/me` очередь не трогают.

## Установка

Из каталога этого подпроекта скопируйте код в каталог плагинов **активного профиля**:

```bash
plugin_dir="${HERMES_HOME:-$HOME/.hermes}/plugins/huginn"
mkdir -p "$plugin_dir"
cp __init__.py adapter.py buttons.py client.py plugin.yaml "$plugin_dir/"
hermes plugins enable huginn
```

При обновлении повторите копирование и перезапустите gateway. Если `httpx` отсутствует,
установите его в то же Python-окружение, из которого запускается Hermes:

```bash
python -m pip install 'httpx>=0.28.1,<1'
```

Добавьте переменные из [.env.example](.env.example) в `.env` активного профиля
Hermes (обычно `~/.hermes/.env`), сохранив уже имеющиеся настройки модели и ключи:

```dotenv
HUGINN_BOT_API_URL=http://127.0.0.1:8081
HUGINN_BOT_API_TOKEN=<значение BOT_API_TOKEN сервиса>
HUGINN_ALLOWED_USERS=alice:<полный-ключ-подписи>
```

Канал включается автоматически при наличии URL и токена. При настройке через
`config.yaml` можно вместо них указать:

```yaml
gateway:
  platforms:
    huginn:
      enabled: true
      extra:
        base_url: http://127.0.0.1:8081
        token: <значение BOT_API_TOKEN сервиса>
        poll_timeout: 25
        request_timeout: 10
```

Явные переменные окружения активного профиля имеют приоритет над `extra`.
Список пользователей задаётся отдельно через `HUGINN_ALLOWED_USERS`.
Для удалённого Bot API используйте HTTPS; URL может содержать префикс reverse proxy,
но не логин/пароль, query string или fragment.

Запустите Hermes:

```bash
hermes plugins list
hermes gateway run
```

Добавьте бота в Huginn по полному `peer_key` из `GET /api/v1/me` и напишите ему
с разрешённого аккаунта. Для первого контакта получите у пользователя его полный
ключ. Затем его можно найти среди известных боту контактов в `GET /api/v1/peers`
или взять `chat_id` из истории личного чата.
Без разрешения пользователя агент не выполняет запросы: дальше действуют
настройки pairing и глобальной авторизации Hermes. При непустом
`HUGINN_ALLOWED_USERS` неизвестные отправители игнорируются без выдачи pairing-кода.

## Параметры

| Переменная | Назначение / значение по умолчанию |
|---|---|
| `HUGINN_BOT_API_URL` | Обязательный базовый URL Bot API |
| `HUGINN_BOT_API_TOKEN` | Обязательный Bearer-токен |
| `HUGINN_ALLOWED_USERS` | Полные ключи личных собеседников через запятую |
| `HUGINN_GROUP_ALLOWED_CHATS` | UUID разрешённых групп через запятую |
| `HUGINN_ALLOW_ALL_USERS` | `false`; `true` разрешает всем пользоваться агентом |
| `HUGINN_HOME_CHANNEL` | Полный peer key или UUID группы для cron |
| `HUGINN_POLL_TIMEOUT` | `25`, целое число от 1 до 30 секунд |
| `HUGINN_REQUEST_TIMEOUT` | `10`, от 1 до 120 секунд; прибавляется к timeout long polling |

Разрешение группы даёт доступ **всем её участникам**. Bot API возвращает в
групповых сообщениях только логин автора, без его ключа подписи, поэтому плагин
не пытается восстановить ключ по имени. Личные чаты проверяются по полному ключу.
Участников группы стоит считать доверенными пользователями агента.

Для исходящей отправки через инструмент Hermes `send_message` укажите цель
`huginn:alice:<полный-ключ-подписи>` либо `huginn:<UUID-группы>`.

## Если Huginn не виден в логах

В версии 0.1.0 плагин логировал только ошибки: отсутствие строк Huginn само по
себе не означало отсутствия подключения. Начиная с 0.2.0 события пишутся через
стабильный logger `gateway.platforms.huginn`, который попадает в gateway.log.
Логи не содержат токен, текст сообщений, ключи пиров или пути вложений.

Сначала проверьте **на машине/в контейнере с gateway, под тем же пользователем
и в том же профиле**, что плагин обнаружен и включён:

```bash
hermes --version
hermes plugins list
hermes gateway status
hermes logs agent -n 200
hermes logs errors -n 100
```

В `plugins list` должна быть строка `huginn` со статусом enabled. Если строки нет,
проверьте наличие `plugin.yaml`, `__init__.py`, `adapter.py`, `client.py` в каталоге
плагина активного профиля. Одна установка через `pip install` плагин не регистрирует:
для этого подпроекта нужны копирование файлов и `hermes plugins enable huginn`
из инструкции выше. Ошибки обнаружения/импорта ищите также в `agent.log` и
`errors.log`: logger загрузчика Hermes может не попадать в `gateway.log`.

После копирования обновлённых файлов перезапустите gateway тем же способом,
которым он был запущен. Для установленной службы:

```bash
hermes gateway restart
hermes logs gateway -f
```

Уровень INFO показывает последовательность:

```text
Huginn plugin loading (version 0.2.1)
Huginn platform registered; waiting for gateway configuration
Huginn connecting to Bot API ...
Huginn connected: Bot API authentication succeeded; long polling started
Huginn polling active: Bot API returned a valid update response
```

Последняя строка может появиться через `HUGINN_POLL_TIMEOUT` секунд. Значения строк:

| Последний этап / ошибка | Что проверять |
|---|---|
| Нет `plugin loading` | Каталог/профиль, enabled, загрузчик; возможно, установлена старая копия |
| `plugin registration failed` | Совместимость версии Hermes, наличие `httpx`; traceback содержит подробности |
| Есть `registered`, нет `connecting` | Включение канала, URL/токен в активном профиле, `enabled: false` в YAML |
| `configuration rejected` | Сообщение называет отсутствующий или некорректный параметр |
| `env auto-enable skipped` | В env отсутствует URL/токен; при полной YAML-конфигурации это нормально |
| HTTP 401/403 | Токен не совпадает с `BOT_API_TOKEN` сервиса |
| HTTP 404 | URL/префикс proxy не ведёт на Huginn Bot API |
| `ConnectError` / `ReadTimeout` | Доступность API из среды gateway; в контейнере localhost означает сам контейнер |
| `could not acquire ... lock` | Другой Hermes-потребитель того же бота либо недоступен каталог lock-файлов |
| Есть `polling active`, нет входящих сообщений | Доставка в Huginn и отсутствие второго потребителя `/updates` |
| Есть `incoming message`, нет ответа | Далее проверяет права доступа и запускает агента сам Hermes; ищите ошибки авторизации/модели |

Для подробных причин игнорирования сообщений и диагностики загрузчика запустите
gateway в терминале **после остановки существующего экземпляра**:

```bash
HERMES_PLUGINS_DEBUG=1 hermes gateway run -vv
```

`-vv` включает DEBUG в stderr (терминале). `hermes logs --level DEBUG` только
фильтрует уже записанные строки и не включает подробное логирование.
Строки `message ignored` объясняют отбрасывание собственных ответов, дубликатов,
сообщений без `msg_id` или без полного ключа собеседника.

Bot API можно проверить без чтения очереди и без отправки сообщений. Эти команды
используют переменные текущего shell, поэтому их нужно задать отдельно, если
они есть только в `.env` Hermes:

```bash
curl --max-time 10 -sS -o /dev/null -w 'HTTP %{http_code}\n' \
  "${HUGINN_BOT_API_URL%/}/healthz"
curl --max-time 10 -sS -o /dev/null -w 'HTTP %{http_code}\n' \
  -H "Authorization: Bearer ${HUGINN_BOT_API_TOKEN}" \
  "${HUGINN_BOT_API_URL%/}/api/v1/me"
```

Оба запроса должны вернуть HTTP 200. Не вызывайте `/updates` вручную параллельно
с gateway: такой запрос заберёт сообщение из его очереди.

## Ограничения протокола

- HTTP `200 {"status":"ok"}` означает локальное сохранение в Bot API, а не
  доставку. Если адресат неизвестен, ядро может сохранить `send_error`, несмотря
  на HTTP 200; состояние проверяется в истории/событиях Bot API. Плагин не делает
  автоматический повтор POST после таймаута, чтобы не создать дубликат.
- Новая версия Bot API возвращает `message_id`; плагин передаёт его Hermes
  и поддерживает `edit_message` (включая обновление промежуточного ответа).
  Для кнопок и редактирования нужны обновлённые Bot API, ядро и Flutter-клиент.
  Со старым API остаётся только отправка текста/файлов. Typing, обычное
  цитирование и read-квитанции пока не поддерживаются.
- Входящие вложения обозначаются текстовой пометкой. Их содержимое недоступно:
  Bot API пока не предоставляет HTTP-скачивание. Путь `file_path` с сервера
  не открывается на машине Hermes. Исходящие файлы поддерживаются через
  `send_document`; прочие медиа-методы используют стандартное поведение Hermes.
- Очередь событий Bot API не имеет cursor/ack/replay. Нет гарантии восстановления
  пропущенных при остановке или переполнении очереди событий. История чата
  автоматически не перечитывается; это исключает повторное выполнение старых команд.
- Дедупликация хранит последние 2048 идентификаторов в памяти; очередь плагина —
  до 256 событий. При остановке выполняющийся запрос может быть отменён.

## Кнопки и версии сообщений

Штатный `clarify` Hermes создаёт кнопки автоматически. Нажатие передаётся
скрытым reply на карточку: `reply_parameters.message_id`, `callback_query.data`
и `callback_query.button_text`. Оно не появляется в истории отправителя.
Плагин проверяет полный ключ пользователя, исходную карточку и права на
конкретный запрос Hermes; повторное или устаревшее нажатие не выполняет действие.
Карточки хранятся в памяти (до 1024): после перезапуска gateway старые кнопки
нужно заменить новым запросом. Обычные ответы текстом также поддерживаются Hermes.

Для произвольной клавиатуры вызывающий код может передать в `send` или
`send_document` параметр `metadata={"reply_markup": {"inline_keyboard": ...}}`.
Внешние callback-кнопки поступают агенту с текстом кнопки, `callback_data` и ID
исходного сообщения. Префикс `h:` зарезервирован для штатных карточек плагина.

`HuginnClient.edit_message(chat_id, message_id, text=..., reply_markup=...)`
меняет существующую карточку. `{"inline_keyboard": []}` убирает кнопки;
отсутствие `reply_markup` сохраняет клавиатуру. Для защиты черновика от
параллельных изменений передайте `expected_revision` и `expected_revision_id`
из последней версии сообщения: конфликт вернёт HTTP 409. Плагин не повторяет
неоднозначно завершившийся PATCH автоматически.

Номер версии хранится в общей базе ядра. При доставке и синхронизации устройств
применяется только более новая пара `(revision, revision_id)`; время доставки
не определяет актуальность. Это общее поведение Huginn, доступное всем клиентам.

## Разработка и проверки

Подпроект не меняет Huginn Bot API или исходники Hermes. Тесты используют
`httpx.MockTransport` и **настоящие классы Hermes**, без подмены его API заглушками.
Не обращаются к живому боту и не вызывают LLM.

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'
# Каталог установленного/клонированного Hermes Agent с gateway/ и hermes_cli/:
HERMES_AGENT_PATH=/path/to/hermes-agent python -m pytest -q
```

Тестовый `HERMES_HOME` создаётся во временном каталоге, пользовательский профиль
не используется. Инструкция по интерфейсу плагина:
[Adding a Platform Adapter](https://hermes-agent.nousresearch.com/docs/developer-guide/adding-platform-adapters).

## Обычные reply (0.2.1)

`send(..., reply_to=message_id)` и `send_document(..., reply_to=message_id)`
передают `reply_parameters: {"message_id": message_id}` в Bot API для каждого
фрагмента текста или файла. Клавиатура не требуется. На уровне `HuginnClient`
доступен аргумент `reply_parameters` у `send_text` и `send_file`.
Входящее поле становится `MessageEvent.reply_to_message_id` и попадает в
штатную обработку Hermes. Нужен обновлённый Bot API с общей поддержкой reply;
для ответов из UI также требуется Flutter с передачей ID. Старые текстовые
цитаты без этого поля остаются без `reply_to_message_id`.
