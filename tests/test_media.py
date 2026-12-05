import hashlib
import os
import subprocess
import sys
import uuid
from contextlib import closing
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfWriter

from backend.main import app, get_db_connection
from backend.media import bucket_name, s3_client, storage_settings


client = TestClient(app)


def pdf_fixture():
    out = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(out)
    return out.getvalue()


def test_media_routes_require_opt_in():
    command = ('from backend.main import app; paths = app.openapi()["paths"]; '
               'assert set(paths) == {"/api/books", "/api/checkouts", "/api/summary"}')
    subprocess.run([sys.executable, '-c', command], env={**os.environ, 'MEDIA_ENABLED': '0'}, check=True)


@pytest.mark.parametrize('missing', ['S3_ENDPOINT_URL', 'S3_BUCKET'])
def test_storage_requires_explicit_settings(monkeypatch, missing):
    monkeypatch.setenv('S3_ENDPOINT_URL', 'http://127.0.0.1:4568')
    monkeypatch.setenv('S3_BUCKET', 'test-bucket')
    monkeypatch.delenv(missing)
    with pytest.raises(RuntimeError, match='S3_ENDPOINT_URL'):
        storage_settings()


@pytest.fixture
def book_id():
    if os.getenv('MEDIA_ENABLED') != '1':
        pytest.skip('Тест требует запущенного S3 и выполненной миграции схемы media')
    with closing(get_db_connection()) as conn, conn:
        with conn.cursor() as cur:
            cur.execute('INSERT INTO oleg_gusev.books (title, author) VALUES (%s, %s) RETURNING id',
                        (f'Тест {uuid.uuid4()}', 'Тест'))
            value = cur.fetchone()['id']
    try:
        yield value
    finally:
        with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
            cur.execute('SELECT object_key FROM oleg_gusev.book_media WHERE book_id = %s AND object_key IS NOT NULL', (value,))
            keys = [row['object_key'] for row in cur.fetchall()]
            cur.execute('DELETE FROM oleg_gusev.books WHERE id = %s', (value,))
        for key in keys:
            s3_client().delete_object(Bucket=bucket_name(), Key=key)


def test_upload_and_download_scan(book_id):
    url = f'/api/books/{book_id}/media/scan'
    data = pdf_fixture()
    assert client.get(url).status_code == 404
    result = client.post(url, content=data, headers={'Content-Type': 'application/pdf'})
    assert result.status_code == 201
    assert result.json()['sha256'] == hashlib.sha256(data).hexdigest()
    response = client.get(url)
    assert response.status_code == 200
    assert response.content == data
    assert response.headers['content-type'] == 'application/pdf'
    assert client.post(url, content=data, headers={'Content-Type': 'application/pdf'}).status_code == 409
    with closing(get_db_connection()) as conn, conn.cursor() as cur:
        cur.execute('SELECT content, object_key FROM oleg_gusev.book_media WHERE book_id = %s', (book_id,))
        row = cur.fetchone()
        assert row['content'] is None
        assert row['object_key'] == result.json()['object_key']
    assert url in client.get(f'/books/{book_id}').text


def test_upload_png_and_reject_wrong_media_type(book_id):
    url = f'/api/books/{book_id}/media/cover'
    assert client.post(url, content=b'<svg/>', headers={'Content-Type': 'image/svg+xml'}).status_code == 415
    assert client.post(url, content=b'<svg/>', headers={'Content-Type': 'image/png'}).status_code == 415
    image = BytesIO()
    Image.new('RGB', (3, 5), 'blue').save(image, format='PNG')
    assert client.post(url, content=image.getvalue(), headers={'Content-Type': 'image/png'}).status_code == 201
    assert client.get(url).content == image.getvalue()


@pytest.mark.parametrize(('kind', 'mime', 'data'), [
    ('cover', 'image/png', b'\x89PNG\r\n\x1a\ntruncated'),
    ('scan', 'application/pdf', b'%PDF-1.4\n%%EOF'),
])
def test_rejects_truncated_file_with_correct_signature(book_id, kind, mime, data):
    url = f'/api/books/{book_id}/media/{kind}'
    assert client.post(url, content=data, headers={'Content-Type': mime}).status_code == 415
    assert client.get(url).status_code == 404


def test_legacy_scan_migration(book_id):
    from database.migrate_media import migrate
    from load.measure_media import verify_migrated

    data = pdf_fixture()
    digest = hashlib.sha256(data).hexdigest()
    with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
        cur.execute('''INSERT INTO oleg_gusev.book_media
                       (book_id, kind, media_type, size_bytes, sha256, content)
                       VALUES (%s, 'scan', 'application/pdf', %s, %s, %s)''', (book_id, len(data), digest, data))
    url = f'/api/books/{book_id}/media/scan'
    assert client.get(url).content == data
    assets = {'scan': ('application/pdf', data)}
    with pytest.raises(RuntimeError, match='не подтверждают'):
        verify_migrated(book_id, assets)
    assert migrate(book_id) == 1
    assert migrate(book_id) == 0
    assert client.get(url).content == data
    assert verify_migrated(book_id, assets)[0]['bytes'] == len(data)
    with closing(get_db_connection()) as conn, conn.cursor() as cur:
        cur.execute('SELECT content, object_key FROM oleg_gusev.book_media WHERE book_id = %s', (book_id,))
        media = cur.fetchone()
        assert media['content'] is None
        assert media['object_key'].endswith(digest)
