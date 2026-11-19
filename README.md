# Сервис библиотеки
Выдает экземпляры книг читателям, контролирует возвраты и автоматически рассчитывает просрочку и штрафы. Учебный сервис курсовой работы по дисциплине «Оптимизация клиент-серверных приложений».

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
