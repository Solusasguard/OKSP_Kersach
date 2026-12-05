CREATE TABLE IF NOT EXISTS oleg_gusev.book_media (
    book_id INTEGER NOT NULL REFERENCES oleg_gusev.books(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('cover', 'scan')),
    media_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes > 0),
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    content BYTEA,
    object_key TEXT UNIQUE,
    PRIMARY KEY (book_id, kind),
    CHECK ((content IS NULL) <> (object_key IS NULL)),
    CHECK (content IS NULL OR octet_length(content) = size_bytes)
);
