#!/usr/bin/env python3
"""Снимок ресурсов приложения, PostgreSQL и подключений к БД.

Скрипт раз в --interval секунд пишет в CSV:
  * timestamp;
  * CPU (%) и RSS (МБ) процесса приложения (uvicorn/python);
  * CPU (%) и RSS (МБ) процесса PostgreSQL;
  * общее и активное число подключений к БД из pg_stat_activity.

PID можно передать явно (--app-pid, --db-pid). Если PID не указан, процессы
ищутся автоматически по /proc: приложение — по cmdline с uvicorn/backend.main,
PostgreSQL — по имени процесса postgres. При автообнаружении ресурсы всех
найденных процессов суммируются.

Пример:
    python load/collect_metrics.py --interval 1.0 --out load/metrics.csv
"""

from __future__ import annotations

import argparse
import csv
import os
import signal
import sys
import time
from datetime import datetime
from pathlib import Path
from threading import Event
from urllib.parse import unquote, urlparse

try:
    from dotenv import load_dotenv

    # .env лежит в корне проекта, на уровень выше каталога load/
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    # Без python-dotenv работаем с переменными окружения, уже заданными в shell.
    pass

try:
    import psycopg2
except ImportError:
    # Без psycopg2 метрики процессов всё равно собираются, а колонки БД остаются пустыми.
    psycopg2 = None

CSV_HEADER = [
    "timestamp",
    "app_cpu_percent",
    "app_rss_mb",
    "db_cpu_percent",
    "db_rss_mb",
    "db_connections_total",
    "db_connections_active",
]

CLOCK_TICKS = os.sysconf("SC_CLK_TCK")
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")


def iter_pids():
    """Все числовые PID из /proc."""
    try:
        entries = os.listdir("/proc")
    except OSError:
        return
    for entry in entries:
        if entry.isdigit():
            yield int(entry)


def read_cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
    except OSError:
        return ""


def read_comm(pid):
    try:
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def find_app_pids():
    """PID uvicorn-процессов приложения (с приоритетом backend.main)."""
    preferred = []
    fallback = []
    for pid in iter_pids():
        cmdline = read_cmdline(pid)
        if "uvicorn" not in cmdline:
            continue
        fallback.append(pid)
        if "backend.main" in cmdline or "backend/main" in cmdline:
            preferred.append(pid)
    return sorted(preferred or fallback)


def find_db_pids():
    """PID всех процессов postgres (postmaster и его backend-процессы)."""
    return sorted(pid for pid in iter_pids() if read_comm(pid) == "postgres")


def read_proc_ticks(pid):
    """Суммарные utime+stime процесса в тиках, либо None."""
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as f:
            data = f.read()
    except OSError:
        return None

    # comm (второе поле) может содержать пробелы и скобки, поэтому ищем последнюю ')'.
    end = data.rfind(")")
    if end == -1:
        return None
    fields = data[end + 2 :].split()
    try:
        # После comm: state — это поле 3, utime — поле 14, stime — поле 15.
        return int(fields[11]) + int(fields[12])
    except (IndexError, ValueError):
        return None


def read_rss_mb(pid):
    """RSS процесса в МБ, либо None."""
    try:
        with open(f"/proc/{pid}/statm", "r", encoding="utf-8") as f:
            resident_pages = int(f.read().split()[1])
    except (OSError, IndexError, ValueError):
        return None
    return resident_pages * PAGE_SIZE / (1024 * 1024)


def sum_rss_mb(pids):
    values = [read_rss_mb(pid) for pid in pids]
    values = [value for value in values if value is not None]
    return sum(values) if values else None


class CpuTracker:
    """Считает CPU (%) по приросту utime+stime между опросами."""

    def __init__(self):
        self._previous_ticks = {}
        self._previous_time = None

    def sample(self, pids, now):
        current_ticks = {}
        delta_ticks = 0

        for pid in pids:
            ticks = read_proc_ticks(pid)
            if ticks is None:
                continue
            current_ticks[pid] = ticks
            previous = self._previous_ticks.get(pid)
            if previous is not None and ticks >= previous:
                delta_ticks += ticks - previous

        if not current_ticks:
            # Процесс не найден (или уже завершился): не выдаём ложный 0%.
            self._previous_ticks = {}
            self._previous_time = None
            return None

        if self._previous_time is None or now <= self._previous_time:
            cpu_percent = None
        else:
            elapsed = now - self._previous_time
            cpu_percent = delta_ticks / CLOCK_TICKS / elapsed * 100.0

        self._previous_ticks = current_ticks
        self._previous_time = now
        return cpu_percent


def resolve_db_name(dsn):
    if not dsn:
        return os.getenv("PGDATABASE", "oleg_gusev")
    if "://" in dsn:
        try:
            name = unquote(urlparse(dsn).path.lstrip("/"))
            return name or os.getenv("PGDATABASE", "oleg_gusev")
        except ValueError:
            return os.getenv("PGDATABASE", "oleg_gusev")
    for part in dsn.split():
        if part.startswith("dbname="):
            return part.split("=", 1)[1]
    return os.getenv("PGDATABASE", "oleg_gusev")


class DbSampler:
    """Подключение к pg_stat_activity с переподключением при ошибках."""

    QUERY = """
        SELECT count(*) AS total,
               count(*) FILTER (WHERE state = 'active') AS active
        FROM pg_stat_activity
        WHERE datname = %s
          AND pid <> pg_backend_pid()  -- не считаем собственную сессию коллектора
    """

    def __init__(self, dsn, dbname):
        self.dsn = dsn
        self.dbname = dbname
        self.conn = None
        self.last_error = None

    def _warn(self, error):
        message = f"{type(error).__name__}: {error}"
        if message != self.last_error:
            print(f"[collect_metrics] ошибка опроса БД: {message}", file=sys.stderr)
            self.last_error = message

    def _connect(self):
        if not self.dsn or psycopg2 is None:
            return None
        if self.conn is not None:
            return self.conn
        try:
            self.conn = psycopg2.connect(self.dsn, connect_timeout=2)
            self.conn.autocommit = True
            self.last_error = None
        except Exception as error:  # сеть/авторизация/недоступная БД
            self._warn(error)
            self.conn = None
        return self.conn

    def sample(self):
        conn = self._connect()
        if conn is None:
            return None, None
        try:
            with conn.cursor() as cur:
                cur.execute(self.QUERY, (self.dbname,))
                total, active = cur.fetchone()
            self.last_error = None
            return int(total), int(active)
        except Exception as error:
            self._warn(error)
            try:
                conn.close()
            except Exception:
                pass
            self.conn = None
            return None, None

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None


def format_number(value, digits=2):
    return "" if value is None else f"{value:.{digits}f}"


def parse_args():
    parser = argparse.ArgumentParser(
        description="Сбор CPU/RSS и статистики подключений к PostgreSQL в CSV."
    )
    parser.add_argument("--app-pid", type=int, help="PID процесса приложения (uvicorn)")
    parser.add_argument("--db-pid", type=int, help="PID процесса PostgreSQL")
    parser.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="Интервал опроса в секундах (по умолчанию 1.0)",
    )
    parser.add_argument(
        "--out",
        default="load/metrics.csv",
        help="Путь к CSV-файлу (по умолчанию load/metrics.csv)",
    )
    args = parser.parse_args()
    if args.interval <= 0:
        parser.error("--interval должен быть больше нуля")
    return args


def main():
    args = parse_args()
    dsn = os.getenv("DATABASE_URL")
    dbname = resolve_db_name(dsn)

    if not dsn:
        print(
            "[collect_metrics] DATABASE_URL не найден: статистика подключений будет пустой",
            file=sys.stderr,
        )
    if psycopg2 is None:
        print(
            "[collect_metrics] psycopg2 не установлен: статистика подключений будет пустой",
            file=sys.stderr,
        )

    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)

    stop_event = Event()

    def handle_signal(signum, _frame):
        print(
            f"\n[collect_metrics] получен сигнал {signum}, завершаюсь...",
            file=sys.stderr,
        )
        stop_event.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    # Дописываем существующий файл; заголовок пишем только в пустой/новый.
    write_header = not output.exists() or output.stat().st_size == 0

    app_tracker = CpuTracker()
    db_tracker = CpuTracker()
    db_sampler = DbSampler(dsn, dbname)

    print(
        f"[collect_metrics] интервал={args.interval}s, файл={output}, БД={dbname}",
        file=sys.stderr,
    )
    if args.app_pid is None and not find_app_pids():
        print(
            "[collect_metrics] uvicorn не найден автоматически, "
            "укажи --app-pid",
            file=sys.stderr,
        )
    if args.db_pid is None and not find_db_pids():
        print(
            "[collect_metrics] postgres не найден автоматически, "
            "укажи --db-pid",
            file=sys.stderr,
        )

    try:
        with output.open("a", newline="", encoding="utf-8") as csv_file:
            writer = csv.writer(csv_file)
            if write_header:
                writer.writerow(CSV_HEADER)
                csv_file.flush()

            while not stop_event.is_set():
                started = time.monotonic()

                app_pids = [args.app_pid] if args.app_pid else find_app_pids()
                db_pids = [args.db_pid] if args.db_pid else find_db_pids()

                app_cpu = app_tracker.sample(app_pids, started)
                db_cpu = db_tracker.sample(db_pids, started)
                app_rss = sum_rss_mb(app_pids)
                db_rss = sum_rss_mb(db_pids)
                total_connections, active_connections = db_sampler.sample()

                row = [
                    datetime.now().astimezone().isoformat(timespec="seconds"),
                    format_number(app_cpu),
                    format_number(app_rss),
                    format_number(db_cpu),
                    format_number(db_rss),
                    "" if total_connections is None else total_connections,
                    "" if active_connections is None else active_connections,
                ]

                try:
                    writer.writerow(row)
                    csv_file.flush()
                except OSError as error:
                    print(
                        f"[collect_metrics] не удалось записать CSV: {error}",
                        file=sys.stderr,
                    )

                elapsed = time.monotonic() - started
                stop_event.wait(max(0.0, args.interval - elapsed))
    except KeyboardInterrupt:
        # На случай, если сигнал пришёл до установки обработчика.
        pass
    finally:
        db_sampler.close()
        print("[collect_metrics] готово", file=sys.stderr)


if __name__ == "__main__":
    main()
