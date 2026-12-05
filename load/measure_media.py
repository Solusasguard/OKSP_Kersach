import argparse
import hashlib
import json
import random
from contextlib import closing
from io import BytesIO
from pathlib import Path
from statistics import median
from time import perf_counter

import requests
from PIL import Image, ImageDraw

from backend.main import get_db_connection
from backend.media import bucket_name, object_key, s3_client


def fixture(kind, label='sample document'):
    out = BytesIO()
    if kind == 'scan':
        image = Image.new('RGB', (600, 800), 'white')
        draw = ImageDraw.Draw(image)
        draw.text((40, 50), f'OKSP Kersach — DZ 3 / {label}', fill='black')
        for y in range(110, 700, 25):
            draw.line((40, y, 560, y), fill='#777777')
        image.save(out, format='PDF')
    else:
        image = Image.new('RGB', (640, 800), '#203659')
        draw = ImageDraw.Draw(image)
        draw.rectangle((30, 30, 610, 770), outline='#ffdd75', width=8)
        draw.text((65, 80), 'OKSP Kersach\nDZ 3 / Book cover', fill='white', font_size=38)
        noise = Image.frombytes('RGB', (510, 480), random.Random(42).randbytes(510 * 480 * 3))
        image.paste(noise, (65, 220))
        image.save(out, format='PNG')
    return out.getvalue()


def checksum(data):
    return hashlib.sha256(data).hexdigest()


def usage(books):
    with closing(get_db_connection()) as conn, conn.cursor() as cur:
        cur.execute('''SELECT COALESCE(SUM(octet_length(content)), 0) AS bytes,
                              pg_total_relation_size('oleg_gusev.book_media') AS physical_bytes
                       FROM oleg_gusev.book_media WHERE book_id = ANY(%s)''', (books,))
        return dict(cur.fetchone())


def verify_migrated(book_id, assets):
    expected = {kind: (object_key(book_id, kind, checksum(data)), len(data), checksum(data))
                for kind, (_, data) in assets.items()}
    with closing(get_db_connection()) as conn, conn.cursor() as cur:
        cur.execute('''SELECT kind, object_key, size_bytes, sha256, content IS NULL AS in_s3
                       FROM oleg_gusev.book_media WHERE book_id = %s''', (book_id,))
        rows = cur.fetchall()
    if not all(row['in_s3'] for row in rows) or {
        row['kind']: (row['object_key'], row['size_bytes'], row['sha256']) for row in rows
    } != expected:
        raise RuntimeError('Метаданные не подтверждают полный перенос тестовых файлов в S3')
    objects = []
    for key, size, _ in expected.values():
        meta = s3_client().head_object(Bucket=bucket_name(), Key=key)
        if meta['ContentLength'] != size:
            raise RuntimeError(f'Размер объекта не совпадает с исходным: {key}')
        objects.append({'key': key, 'bytes': size})
    return objects


def run(mode, base, out, book_id, new_id):
    media_types = {'cover': 'image/png', 'scan': 'application/pdf'}
    if mode == 'before':
        assets = {kind: (mime, fixture(kind)) for kind, mime in media_types.items()}
        with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
            for kind, (mime, data) in assets.items():
                cur.execute('''INSERT INTO oleg_gusev.book_media
                               (book_id, kind, media_type, size_bytes, sha256, content)
                               VALUES (%s, %s, %s, %s, %s, %s)''', (book_id, kind, mime, len(data), checksum(data), data))
        for kind, (_, data) in assets.items():
            (out / f'{kind}.fixture').write_bytes(data)
    else:
        assets = {kind: (mime, (out / f'{kind}.fixture').read_bytes()) for kind, mime in media_types.items()}

    objects = verify_migrated(book_id, assets) if mode == 'after' else []
    records = {}
    with requests.Session() as session:
        for kind, (mime, data) in assets.items():
            url = f'{base}/api/books/{book_id}/media/{kind}'
            times = []
            for _ in range(16):
                start = perf_counter()
                r = session.get(url, timeout=15)
                download = r.content
                times.append((perf_counter() - start) * 1000)
                r.raise_for_status()
                assert r.headers['Content-Type'] == mime and download == data
            records[kind] = {'bytes': len(download), 'sha256': checksum(download),
                             'first_ms': times[0], 'median_ms': median(times[1:]), 'samples_ms': times[1:]}
        new = None
        if mode == 'after':
            mime, data = media_types['scan'], fixture('scan', 'new upload')
            assert data != assets['scan'][1]
            url = f'{base}/api/books/{new_id}/media/scan'
            response = session.post(url, data=data, headers={'Content-Type': mime}, timeout=15)
            response.raise_for_status()
            assert response.status_code == 201
            new = response.json()
            r = session.get(url, timeout=15)
            r.raise_for_status()
            assert r.content == data and new['sha256'] == checksum(r.content) and new['size_bytes'] == len(r.content)

    result = {'bucket': bucket_name(), 'book_id': book_id, 'new_book_id': new_id, 'downloads': records,
              'db': usage([book_id, new_id]), 'objects': objects, 'new': new}
    (out / f'{mode}.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('mode', choices=['before', 'after'])
    p.add_argument('output', type=Path)
    p.add_argument('--base', default='http://127.0.0.1:8000')
    p.add_argument('--book-id', type=int, default=1)
    p.add_argument('--new-book-id', type=int, default=2)
    a = p.parse_args()
    a.output.mkdir(parents=True, exist_ok=True)
    run(a.mode, a.base, a.output, a.book_id, a.new_book_id)
