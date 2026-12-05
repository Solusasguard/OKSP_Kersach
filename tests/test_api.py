from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from backend.main import app, get_db_connection

client = TestClient(app)

def test_get_books_pagination():
    response = client.get("/api/books?page=1&size=5")
    assert response.status_code == 200
    data = response.json()
    assert "items" in data
    assert "total" in data
    assert len(data["items"]) <= 5

@pytest.fixture
def checkout_ids():
    with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
        cur.execute("INSERT INTO oleg_gusev.books (title, author) VALUES ('Тест', 'Тест') RETURNING id")
        book_id = cur.fetchone()['id']
        cur.execute("INSERT INTO oleg_gusev.copies (book_id) VALUES (%s) RETURNING id", (book_id,))
        copy_id = cur.fetchone()['id']
        cur.execute("INSERT INTO oleg_gusev.readers (full_name) VALUES ('Тест'), ('Тест') RETURNING id")
        reader_ids = [row['id'] for row in cur.fetchall()]
    try:
        yield copy_id, reader_ids
    finally:
        with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
            cur.execute('DELETE FROM oleg_gusev.checkouts WHERE copy_id = %s', (copy_id,))
            cur.execute('DELETE FROM oleg_gusev.copies WHERE id = %s', (copy_id,))
            cur.execute('DELETE FROM oleg_gusev.books WHERE id = %s', (book_id,))
            cur.execute('DELETE FROM oleg_gusev.readers WHERE id = ANY(%s)', (reader_ids,))


def test_checkout_already_issued_copy(checkout_ids):
    copy_id, (reader_one, reader_two) = checkout_ids
    response = client.post('/api/checkouts', params={'copy_id': copy_id, 'reader_id': reader_one})
    assert response.status_code == 201
    response_duplicate = client.post('/api/checkouts', params={'copy_id': copy_id, 'reader_id': reader_two})
    assert response_duplicate.status_code == 403
    assert response_duplicate.json()["detail"] == "Экземпляр уже выдан"


def test_summary_counts_match_database():
    with closing(get_db_connection()) as conn, conn.cursor() as cur:
        cur.execute('SELECT COUNT(*) AS n FROM oleg_gusev.checkouts WHERE return_date IS NULL')
        on_hand = cur.fetchone()['n']
        cur.execute('SELECT COUNT(*) AS n FROM oleg_gusev.checkouts WHERE return_date IS NULL AND due_date < CURRENT_DATE')
        overdue = cur.fetchone()['n']
    response = client.get('/api/summary')
    assert response.status_code == 200
    result = response.json()
    assert result['copies_on_hand'] == on_hand
    assert result['copies_overdue'] == overdue