import hashlib
import os
from contextlib import closing
from functools import lru_cache
from html import escape
from io import BytesIO
from typing import Literal
from urllib.parse import urlparse

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from PIL import Image
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from starlette.concurrency import run_in_threadpool

MAX_MEDIA_BYTES = 8 * 1024 * 1024
KINDS = {'cover': ('image/png', b'\x89PNG\r\n\x1a\n'), 'scan': ('application/pdf', b'%PDF-')}
Kind = Literal['cover', 'scan']


def storage_settings():
    endpoint = os.getenv('S3_ENDPOINT_URL', '').strip()
    bucket = os.getenv('S3_BUCKET', '').strip()
    try:
        url = urlparse(endpoint)
        valid = url.scheme in {'http', 'https'} and url.hostname and not (url.username or url.password)
    except ValueError:
        valid = False
    if not valid or not bucket:
        raise RuntimeError('Для медиа явно укажите S3_ENDPOINT_URL (HTTP(S)) и S3_BUCKET')
    return endpoint, bucket


@lru_cache(maxsize=1)
def s3_client():
    endpoint, _ = storage_settings()
    return boto3.client(
        's3', endpoint_url=endpoint,
        region_name=os.getenv('AWS_DEFAULT_REGION', 'us-east-1'),
        config=Config(s3={'addressing_style': 'path'}, connect_timeout=3, read_timeout=10,
                      request_checksum_calculation='when_required',
                      response_checksum_validation='when_required'),
    )


def bucket_name():
    return storage_settings()[1]


def object_key(book_id, kind, digest):
    return f'books/{book_id}/{kind}/{digest}'


def put_object(key, data, media_type):
    s3_client().put_object(Bucket=bucket_name(), Key=key, Body=data, ContentType=media_type)


def read_object(key):
    result = s3_client().get_object(Bucket=bucket_name(), Key=key)
    with closing(result['Body']) as body:
        return body.read()


def validate_media(kind, data):
    if not data.startswith(KINDS[kind][1]):
        raise HTTPException(415, 'Неверная сигнатура файла')
    try:
        if kind == 'cover':
            with Image.open(BytesIO(data), formats=['PNG']) as image:
                if image.width * image.height > 16_000_000:
                    raise ValueError('Слишком большое изображение')
                image.verify()
            with Image.open(BytesIO(data), formats=['PNG']) as image:
                image.load()
        else:
            reader = PdfReader(BytesIO(data), strict=True)
            if reader.is_encrypted or not reader.pages:
                raise ValueError('Зашифрованный или пустой PDF')
    except (OSError, SyntaxError, ValueError, TypeError, KeyError, IndexError, RecursionError,
            PdfReadError, Image.DecompressionBombError) as exc:
        raise HTTPException(415, 'Повреждённый или неподдерживаемый файл') from exc


def create_media_router(connect):
    router = APIRouter()

    @router.get('/api/books/{book_id}/media/{kind}')
    def download(book_id: int, kind: Kind):
        with closing(connect()) as conn, conn.cursor() as cur:
            cur.execute('''SELECT content, object_key, media_type
                           FROM oleg_gusev.book_media WHERE book_id = %s AND kind = %s''', (book_id, kind))
            media = cur.fetchone()
        if media is None:
            raise HTTPException(404, 'Файл не найден')
        try:
            data = read_object(media['object_key']) if media['object_key'] else bytes(media['content'])
        except (BotoCoreError, ClientError) as exc:
            raise HTTPException(502, 'Объектное хранилище недоступно') from exc
        disposition = 'attachment; filename="scan.pdf"' if kind == 'scan' else 'inline; filename="cover.png"'
        return Response(data, media_type=media['media_type'], headers={
            'Content-Disposition': disposition, 'X-Content-Type-Options': 'nosniff',
        })

    def save(book_id, kind, data, media_type):
        validate_media(kind, data)
        digest = hashlib.sha256(data).hexdigest()
        key = object_key(book_id, kind, digest)
        with closing(connect()) as conn, conn, conn.cursor() as cur:
            # Сериализуем загрузки для одной книги до записи объекта.
            cur.execute('SELECT id FROM oleg_gusev.books WHERE id = %s FOR UPDATE', (book_id,))
            if cur.fetchone() is None:
                raise HTTPException(404, 'Книга не найдена')
            cur.execute('SELECT 1 FROM oleg_gusev.book_media WHERE book_id = %s AND kind = %s', (book_id, kind))
            if cur.fetchone() is not None:
                raise HTTPException(409, 'Файл этого типа уже существует')
            try:
                put_object(key, data, media_type)
            except (BotoCoreError, ClientError) as exc:
                raise HTTPException(502, 'Объектное хранилище недоступно') from exc
            cur.execute('''INSERT INTO oleg_gusev.book_media
                           (book_id, kind, media_type, size_bytes, sha256, object_key)
                           VALUES (%s, %s, %s, %s, %s, %s)''', (book_id, kind, media_type, len(data), digest, key))
        return {'object_key': key, 'size_bytes': len(data), 'sha256': digest}

    @router.post('/api/books/{book_id}/media/{kind}', status_code=201)
    async def upload(book_id: int, kind: Kind, request: Request):
        media_type, _ = KINDS[kind]
        if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != media_type:
            raise HTTPException(415, 'Недопустимый тип файла')
        data = bytearray()
        async for part in request.stream():
            if len(data) + len(part) > MAX_MEDIA_BYTES:
                raise HTTPException(413, 'Файл превышает 8 МиБ')
            data.extend(part)
        return await run_in_threadpool(save, book_id, kind, bytes(data), media_type)

    @router.get('/books/{book_id}', response_class=HTMLResponse)
    def book_card(book_id: int):
        with closing(connect()) as conn, conn.cursor() as cur:
            cur.execute('SELECT title, author FROM oleg_gusev.books WHERE id = %s', (book_id,))
            book = cur.fetchone()
            if book is None:
                raise HTTPException(404, 'Книга не найдена')
            cur.execute('SELECT kind FROM oleg_gusev.book_media WHERE book_id = %s', (book_id,))
            kinds = {row['kind'] for row in cur.fetchall()}
        base = f'/api/books/{book_id}/media'
        cover = f'<img src="{base}/cover" alt="Обложка" style="max-width:320px">' if 'cover' in kinds else ''
        scan = f'<p><a href="{base}/scan">Скачать скан PDF</a></p>' if 'scan' in kinds else ''
        return f'''<!doctype html><html lang="ru"><meta charset="utf-8"><title>Карточка книги</title>
        <main style="font:20px system-ui; margin:2em"><h1>{escape(book['title'])}</h1>
        <p>Автор: {escape(book['author'])}</p>{cover}{scan}</main></html>'''

    return router
