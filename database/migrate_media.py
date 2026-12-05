import argparse
import hashlib
from contextlib import closing

from backend.main import get_db_connection
from backend.media import object_key, put_object, read_object


def migrate(book_id=None):
    with closing(get_db_connection()) as conn, conn.cursor() as cur:
        cur.execute('''SELECT book_id, kind FROM oleg_gusev.book_media
                       WHERE content IS NOT NULL AND (%s IS NULL OR book_id = %s)
                       ORDER BY book_id, kind''', (book_id, book_id))
        keys = cur.fetchall()
    count = 0
    for item in keys:
        with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
            params = (item['book_id'], item['kind'])
            cur.execute('''SELECT content, media_type, size_bytes, sha256 FROM oleg_gusev.book_media
                           WHERE book_id = %s AND kind = %s AND content IS NOT NULL FOR UPDATE''', params)
            row = cur.fetchone()
            if row is None:
                continue
            data = bytes(row['content'])
            digest = hashlib.sha256(data).hexdigest()
            if len(data) != row['size_bytes'] or digest != row['sha256']:
                raise ValueError(f'Некорректные метаданные исходного файла: {params}')
            key = object_key(*params, digest)
            put_object(key, data, row['media_type'])
            if read_object(key) != data:
                raise ValueError(f'Контрольное чтение объекта не совпало: {key}')
            cur.execute('''UPDATE oleg_gusev.book_media SET object_key = %s, content = NULL
                           WHERE book_id = %s AND kind = %s''', (key, *params))
        count += 1
    return count


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Перенос BYTEA-файлов в S3')
    parser.add_argument('--book-id', type=int)
    args = parser.parse_args()
    print(f'Перенесено файлов: {migrate(args.book_id)}')
