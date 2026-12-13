# Сервис библиотеки
Учебный веб-сервис библиотеки: каталог, оформление выдачи экземпляров, контроль просрочек и сводка. Вариант 1 по дисциплине «Оптимизация клиент-серверных приложений».

[Курсовая работа: воспроизведение испытаний до/после и с одним/двумя экземплярами, исходные результаты](coursework/README.md).

## Требования
* PostgreSQL 16
* Python 3.12 (или выше)

## Установка и запуск
```bash
git clone https://github.com/Solusasguard/OKSP_Kersach.git
cd OKSP_Kersach
cp .env.example .env
# Обязательно укажи в .env свой реальный пароль от БД и убедись, что используется IP 127.0.0.1 (а не localhost) перед следующими шагами!

pip install -r requirements.txt
psql -U postgres -d oleg_gusev -f database/schema.sql
python database/fill_db.py --size small
python -m uvicorn backend.main:app --host 0.0.0.0 --port 8000
```

## Переменные окружения
| Переменная | Назначение | Пример |
|---|---|---|
| DATABASE_URL | подключение к БД | postgresql://postgres:changeme@127.0.0.1:5432/oleg_gusev |
| APP_PORT | порт сервиса | 8000 |

## Проверка работоспособности
Интерфейс API открывается по адресу http://localhost:8000/docs.

## Тесты
```bash
pytest tests/
```

## Нагрузочное тестирование (k6)
Сценарии лежат в `load/test.js` и используют открытую модель нагрузки (`constant-arrival-rate`). Перед запуском:

* установи [k6](https://k6.io/docs/get-started/installation/);
* наполни базу объёмом `working` (сценарий `mixed` использует `copy_id` 1..30000 и `reader_id` 1..3000):

  ```bash
  python database/fill_db.py --size working
  ```

* запусти API на `http://127.0.0.1:8000`.

Параметры задаются переменными окружения:

| Переменная | Назначение | Допустимые значения / по умолчанию |
|---|---|---|
| `SCENARIO` | профиль нагрузки | `mixed` (по умолчанию) или `heavy` |
| `RATE` | число итераций в секунду | положительное число, по умолчанию `10` |
| `DURATION` | длительность теста | строка k6, например `30s`, `1m`, `5m`; по умолчанию `1m` |
| `BASE_URL` | базовый URL API | по умолчанию `http://127.0.0.1:8000` |

Профили:

* `mixed` — 75% `GET /api/books` (случайная `page` 1..500, `size=20`), 20% `POST /api/checkouts` (случайные `copy_id` 1..30000 и `reader_id` 1..3000), 5% `GET /api/summary`;
* `heavy` — 100% `GET /api/summary`.

Для `POST /api/checkouts` статусы `201` (выдано) и `403` (экземпляр занят или есть долги) считаются ожидаемыми и не влияют на `http_req_failed`. Пороги: `p(95) < 500 мс` и доля ошибок `< 1%`.

### Примеры запуска

Перед серией ступеней наполни БД рабочим объёмом:

```bash
python database/fill_db.py --size working
```

Ступени выполняются по 30 секунд с удвоением `RATE`. Смешанный профиль начинаем с `RATE=1`:

```bash
for rate in 1 2 4 8 16 32; do
  SCENARIO=mixed RATE="$rate" DURATION=30s k6 run load/test.js
done
```

Тяжёлый профиль начинаем с `RATE=2`:

```bash
for rate in 2 4 8 16 32 64; do
  SCENARIO=heavy RATE="$rate" DURATION=30s k6 run load/test.js
done
```

Другой адрес API:

```bash
SCENARIO=mixed RATE=2 DURATION=30s BASE_URL=http://192.168.1.10:8000 k6 run load/test.js
```

k6 завершится с ненулевым кодом, если порог не выполнен. Если в выводе есть предупреждение о нехватке VUs (`insufficient VUs`), снизь `RATE` или увеличь `maxVUs` в `load/test.js`.

### Сбор ресурсов и профилирование

`load/collect_metrics.py` раз в секунду (или `--interval`) пишет в CSV метку времени, CPU (%) и RSS (МБ) процессов приложения и PostgreSQL, а также общее и активное число подключений к БД `oleg_gusev`. PID можно не указывать — скрипт найдёт `uvicorn` и `postgres` автоматически; при необходимости передай `--app-pid` и `--db-pid`.

Запусти сбор метрик в отдельном терминале параллельно с k6:

```bash
python load/collect_metrics.py --interval 1 --out load/metrics_heavy.csv
```

С явными PID:

```bash
python load/collect_metrics.py \
  --app-pid "$(pgrep -f 'uvicorn backend.main:app' | head -n1)" \
  --db-pid "$(pgrep -o postgres)" \
  --interval 1 \
  --out load/metrics_heavy.csv
```

Файл дописывается между запусками; скрипт корректно завершается по `Ctrl+C` и `SIGTERM`.

Для поиска узких мест на пределе тяжёлой операции сними профиль `py-spy` одновременно с нагрузкой:

```bash
pip install py-spy
UVICORN_PID="$(pgrep -f 'uvicorn backend.main:app' | head -n1)"

# Запись профиля в течение 60 секунд
sudo py-spy record --pid "$UVICORN_PID" --duration 60 --rate 100 --output load/profile_heavy.svg

# Либо интерактивный просмотр в реальном времени
sudo py-spy top --pid "$UVICORN_PID"
```

В другом терминале в это время запусти тяжёлый профиль на последней успешной ступени, где `p(95)` ещё близок к 500 мс:

```bash
SCENARIO=heavy RATE=32 DURATION=60s k6 run load/test.js
```

`sudo` нужен, если ядро запрещает ptrace для обычного пользователя; при доступном `CAP_SYS_PTRACE` можно без него. Готовый SVG-профиль открывается в браузере.

## Программный интерфейс
| Метод и путь | Параметры | Ответ | Ошибки |
|---|---|---|---|
| GET /api/books | page, size | {"items": [...], "total": N} | 401 |
| POST /api/checkouts | copy_id, reader_id | 201 и запись о выдаче | 401, 403, 404 |
| GET /api/summary | - | Сводка: выдано на руки, просрочено, популярные книги | 401 |

## ДЗ № 3: обложки и сканы в S3

Изменение не затрагивает контракт трёх исходных маршрутов. Сводка считает открытые и просроченные выдачи одним SQL-запросом с `FILTER`; запрос рейтинга книг не изменён.

Для демонстрации нужен отдельный экземпляр S3 или локальный S3rver (`npm install -g s3rver`):

```bash
mkdir -p /tmp/oksp-dz3-objects
s3rver --address 127.0.0.1 --port 4568 --directory /tmp/oksp-dz3-objects --configure-bucket library
```

В другом терминале укажи `DATABASE_URL` тестовой базы; следующая команда добавляет таблицу к уже применённой `database/schema.sql`. Тестовые ключи ниже действуют только для локального S3rver:

```bash
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f database/media.sql
export MEDIA_ENABLED=1 S3_ENDPOINT_URL=http://127.0.0.1:4568 S3_BUCKET=library AWS_DEFAULT_REGION=us-east-1
export AWS_ACCESS_KEY_ID=S3RVER AWS_SECRET_ACCESS_KEY=S3RVER
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

Медиамаршруты отключены по умолчанию. При `MEDIA_ENABLED=1` обязательны явные `S3_ENDPOINT_URL` и `S3_BUCKET`. Запускай демонстрацию только на `127.0.0.1`: разграничения ролей нет, персональные документы загружать нельзя. Карточка книги — `/books/1`. `POST /api/books/{id}/media/{cover|scan}` принимает PNG (`image/png`) или PDF (`application/pdf`) до 8 МиБ, проверяет структуру файла; `GET` возвращает содержимое. Повторный `POST` для существующего файла возвращает 409. В PostgreSQL остаются метаданные и ключ `books/{id}/{kind}/{sha256}`.

### Воспроизведение измерений

На отдельной базе с заполнением `working` и запущенным API:

```bash
python -m load.measure_media before /tmp/oksp-media-results
python -m database.migrate_media --book-id 1
python -m load.measure_media after /tmp/oksp-media-results
python -m pytest -q tests/
```

При отсутствии файлов в ДЗ № 2 команда `before` загружает подготовленные PNG и PDF в `BYTEA` у книги 1. Мигратор записывает объект, проверяет содержимое обратным чтением и только потом очищает `content`. Повторный запуск пропускает готовые строки. Команда `after` проверяет размеры и SHA-256, а затем отправляет отдельный PDF для книги 2. Для повторного эксперимента используй свежую базу и новый бакет: очистка PostgreSQL не удаляет объекты из S3, а ошибка коммита после записи объекта может оставить объект без строки-метаданных.

SQL-замер: `python -m load.inspect_summary after /tmp/oksp-sql-results` (для исходной версии запусти тот же модуль с `before` и с импортом `backend` из отдельного checkout ДЗ № 2). Ключ `--single` делает один запрос — удобно с `PGAPPNAME` и `PGOPTIONS='-c log_statement=all'` в выделенной БД.

Нагрузочный запуск делает свежее заполнение `working` перед каждой ступенью и сохраняет JSON k6 и CSV ресурсов. **Запускать только с выделенной БД**: заполнение удаляет данные в таблицах проекта, включая метаданные файлов при наличии `book_media`. Маршруты файлов не входят в старые нагрузки `mixed` и `heavy`.

```bash
bash load/compare_dz3.sh after /tmp/oksp-k6-results
```

Для исходной серии запусти этот же скрипт из рабочего каталога checkout ДЗ № 2, передав абсолютный путь к скрипту и ярлык `before`. Для каждой серии нужны свободный порт 8000 и отсутствующий подкаталог результата (`before` или `after`). Скрипт проверяет, что сборщик записал полные ресурсные замеры. `MIXED_RATES`, `HEAVY_RATES` и `DURATION` переопределяют стандартные ступени (30 с).
