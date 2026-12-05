import argparse
import json
from contextlib import closing
from pathlib import Path
from statistics import median
from time import perf_counter

from fastapi.testclient import TestClient
from backend.main import app, get_db_connection


COUNTS_BEFORE = {
    'on-hand': 'SELECT COUNT(*) AS count FROM oleg_gusev.checkouts WHERE return_date IS NULL',
    'overdue': '''SELECT COUNT(*) AS count FROM oleg_gusev.checkouts
                  WHERE return_date IS NULL AND due_date < CURRENT_DATE''',
}
COUNTS_AFTER = {
    'counts': '''SELECT COUNT(*) AS on_hand,
                        COUNT(*) FILTER (WHERE due_date < CURRENT_DATE) AS overdue
                 FROM oleg_gusev.checkouts WHERE return_date IS NULL''',
}
POPULAR = '''SELECT b.title, COUNT(c.id) AS checkout_count FROM oleg_gusev.books b
             JOIN oleg_gusev.copies cp ON b.id = cp.book_id
             JOIN oleg_gusev.checkouts c ON cp.id = c.copy_id
             GROUP BY b.id, b.title ORDER BY checkout_count DESC LIMIT 5'''


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('version', choices=['before', 'after'])
    parser.add_argument('output', type=Path)
    parser.add_argument('--single', action='store_true', help='Один HTTP-вызов для подсчёта запросов в журнале')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    client = TestClient(app)

    def call():
        start = perf_counter()
        response = client.get('/api/summary')
        elapsed = (perf_counter() - start) * 1000
        response.raise_for_status()
        return response.json(), elapsed

    if args.single:
        body, elapsed = call()
        result = {'body': body, 'single_ms': elapsed}
        name = f'{args.version}-single'
    else:
        for _ in range(5):
            call()
        samples = [call() for _ in range(31)]
        body = samples[0][0]
        assert all(result == body for result, _ in samples)
        result = {'body': body, 'median_ms': median(ms for _, ms in samples), 'samples': [ms for _, ms in samples]}
        name = args.version
        queries = (COUNTS_BEFORE if args.version == 'before' else COUNTS_AFTER) | {'popular': POPULAR}
        with closing(get_db_connection()) as conn, conn.cursor() as cur:
            for label, query in queries.items():
                cur.execute('EXPLAIN (ANALYZE, BUFFERS) ' + query)
                text = '\n'.join(row['QUERY PLAN'] for row in cur.fetchall())
                (args.output / f'{args.version}-{label}.txt').write_text(query + '\n\n' + text + '\n')
    (args.output / f'{name}.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
