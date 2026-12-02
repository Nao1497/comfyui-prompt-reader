"""SQLite connection and schema initialisation (design.md §2)."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS images (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    content_hash      TEXT    NOT NULL UNIQUE,
    file_path         TEXT    NOT NULL,
    dir_path          TEXT    NOT NULL,
    file_name         TEXT    NOT NULL,
    file_size         INTEGER NOT NULL,
    image_width       INTEGER,
    image_height      INTEGER,
    file_mtime        TEXT    NOT NULL,
    presence          TEXT    NOT NULL,
    is_favorite       INTEGER NOT NULL DEFAULT 0,
    thumbnail_name    TEXT,
    thumbnail_status  TEXT    NOT NULL,
    extraction_status TEXT    NOT NULL,
    positive_prompt   TEXT,
    negative_prompt   TEXT,
    model_name        TEXT,
    seed              INTEGER,
    steps             INTEGER,
    cfg               REAL,
    sampler_name      TEXT,
    scheduler         TEXT,
    gen_width         INTEGER,
    gen_height        INTEGER,
    created_at        TEXT    NOT NULL,
    updated_at        TEXT    NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uk_images_content_hash ON images (content_hash);
CREATE INDEX IF NOT EXISTS idx_images_cursor   ON images (file_mtime DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_images_favorite ON images (is_favorite, file_mtime DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_images_dir      ON images (dir_path, file_mtime DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_images_presence ON images (presence);

CREATE TABLE IF NOT EXISTS image_raw_metadata (
    image_id      INTEGER PRIMARY KEY REFERENCES images (id) ON DELETE CASCADE,
    prompt_json   TEXT,
    workflow_json TEXT
);

CREATE TABLE IF NOT EXISTS loras (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL UNIQUE,   -- ComfyUI lora_name: path relative to the LoRA folder, "/" separators
    file_name     TEXT    NOT NULL,
    file_size     INTEGER,
    file_mtime    TEXT,
    presence      TEXT    NOT NULL,          -- active / missing / unknown (seen only in workflows)
    trigger_words TEXT    NOT NULL DEFAULT '',
    memo          TEXT    NOT NULL DEFAULT '',
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS image_loras (
    image_id       INTEGER NOT NULL REFERENCES images (id) ON DELETE CASCADE,
    lora_id        INTEGER NOT NULL REFERENCES loras (id) ON DELETE CASCADE,
    strength_model REAL,
    strength_clip  REAL,
    PRIMARY KEY (image_id, lora_id)
);

CREATE INDEX IF NOT EXISTS idx_image_loras_lora ON image_loras (lora_id);

CREATE TABLE IF NOT EXISTS tags (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT    NOT NULL UNIQUE,   -- CSV "tag" as written (underscores kept)
    name_normalized TEXT    NOT NULL UNIQUE,   -- prompt_tokens.normalize_name(name), the matching key
    category        INTEGER,                   -- NULL for LoRA trigger words
    category_name   TEXT    NOT NULL,
    post_count      INTEGER NOT NULL DEFAULT 0,
    tag_created_at  TEXT,                      -- CSV "created_at"
    aliases         TEXT    NOT NULL DEFAULT '',
    other_names     TEXT    NOT NULL DEFAULT '',
    posts_url       TEXT,
    wiki_url        TEXT,
    has_wiki        TEXT,
    source          TEXT    NOT NULL,          -- csv / lora
    lora_id         INTEGER REFERENCES loras (id) ON DELETE SET NULL,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tags_post_count ON tags (post_count DESC);
CREATE INDEX IF NOT EXISTS idx_tags_source ON tags (source);

CREATE TABLE IF NOT EXISTS tag_aliases (
    alias_normalized TEXT    NOT NULL,
    tag_id           INTEGER NOT NULL REFERENCES tags (id) ON DELETE CASCADE,
    PRIMARY KEY (alias_normalized, tag_id)
);

CREATE INDEX IF NOT EXISTS idx_tag_aliases_tag ON tag_aliases (tag_id);

CREATE TABLE IF NOT EXISTS image_prompt_tokens (
    image_id  INTEGER NOT NULL REFERENCES images (id) ON DELETE CASCADE,
    side      TEXT    NOT NULL,                -- positive / negative
    position  INTEGER NOT NULL,
    token     TEXT    NOT NULL,
    PRIMARY KEY (image_id, side, position)
);

CREATE INDEX IF NOT EXISTS idx_image_prompt_tokens_token ON image_prompt_tokens (token);

CREATE TABLE IF NOT EXISTS image_tags (
    image_id INTEGER NOT NULL REFERENCES images (id) ON DELETE CASCADE,
    tag_id   INTEGER NOT NULL REFERENCES tags (id) ON DELETE CASCADE,
    PRIMARY KEY (image_id, tag_id)
);

CREATE INDEX IF NOT EXISTS idx_image_tags_tag ON image_tags (tag_id, image_id);

CREATE TABLE IF NOT EXISTS tag_imports (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at         TEXT    NOT NULL,
    finished_at        TEXT,
    file_name          TEXT,
    read_count         INTEGER NOT NULL DEFAULT 0,
    imported_count     INTEGER NOT NULL DEFAULT 0,
    skipped_count      INTEGER NOT NULL DEFAULT 0,
    alias_count        INTEGER NOT NULL DEFAULT 0,
    linked_image_count INTEGER NOT NULL DEFAULT 0,
    error              TEXT
);

CREATE TABLE IF NOT EXISTS scan_runs (
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at                TEXT    NOT NULL,
    finished_at               TEXT,
    scanned_count             INTEGER NOT NULL DEFAULT 0,
    created_count             INTEGER NOT NULL DEFAULT 0,
    updated_count             INTEGER NOT NULL DEFAULT 0,
    missing_count             INTEGER NOT NULL DEFAULT 0,
    extract_failed_count      INTEGER NOT NULL DEFAULT 0,
    thumbnail_generated_count INTEGER NOT NULL DEFAULT 0,
    thumbnail_failed_count    INTEGER NOT NULL DEFAULT 0,
    renamed_count             INTEGER NOT NULL DEFAULT 0,
    error                     TEXT
);
"""

# Columns added after the first release; applied to existing databases on start-up.
MIGRATIONS: list[tuple[str, str, str]] = [
    ("scan_runs", "renamed_count", "INTEGER NOT NULL DEFAULT 0"),
]


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open ``db_path`` (creating parent directories) with WAL and foreign keys on.

    ``check_same_thread=False`` lets the FastAPI threadpool share the connection;
    callers serialise access with a lock (NFR-1: single local user).
    """
    db_path = Path(db_path)
    if str(db_path) != ":memory:":
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# FTS5 external-content index over the dictionary (design §2 tags_fts). The trigram
# tokenizer needs SQLite 3.34+; when unavailable the search falls back to LIKE.
FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS tags_fts USING fts5(
    name_normalized, aliases, other_names, category_name,
    content='tags', content_rowid='id', tokenize='trigram'
);
"""


# Unigrams and bigrams that contain a non-ASCII character, one row per (gram, tag).
# The trigram index cannot answer queries shorter than three characters, and LIKE
# over a million rows is a full scan when few rows match (a rare kanji pair). The
# key order lets a short query read the first ``limit`` hits by post_count directly.
# ASCII-only grams are left out: they would make the table about seven times larger,
# and short ASCII queries usually match early in the post_count order anyway.
GRAM_SCHEMA = """
CREATE TABLE IF NOT EXISTS tag_grams (
    gram       TEXT    NOT NULL,
    post_count INTEGER NOT NULL,
    tag_id     INTEGER NOT NULL,
    PRIMARY KEY (gram, post_count DESC, tag_id)
) WITHOUT ROWID;
"""

# Columns searched by the dictionary search, in tags_fts and tag_grams alike.
SEARCH_COLUMNS = ("name_normalized", "aliases", "other_names", "category_name")
MAX_GRAM = 2


def short_grams(*values: str) -> set[str]:
    """Distinct lowercased substrings of 1-2 characters that contain a non-ASCII character."""
    grams: set[str] = set()
    for value in values:
        if not value or value.isascii():
            continue
        s = value.lower()
        for i, ch in enumerate(s):
            if not ch.isascii():
                grams.add(ch)
            pair = s[i:i + 2]
            if len(pair) == 2 and not pair.isascii():
                grams.add(pair)
    return grams


def uses_short_grams(query: str) -> bool:
    """True when ``query`` is answered from tag_grams rather than FTS or LIKE."""
    return 0 < len(query) <= MAX_GRAM and not query.isascii()


def rebuild_tag_grams(conn: sqlite3.Connection) -> int:
    """Recreate tag_grams from every tag; return the number of rows written.

    Rows are staged unsorted and then copied in key order, which is much faster than
    inserting into the clustered key at random. Runs inside the caller's transaction.
    """
    conn.execute("DROP TABLE IF EXISTS temp.gram_stage")
    conn.execute("CREATE TEMP TABLE gram_stage (gram TEXT, post_count INTEGER, tag_id INTEGER)")
    cols = ", ".join(SEARCH_COLUMNS)
    batch: list[tuple[str, int, int]] = []
    # Only rows with a multi-byte character can yield a gram; skip the rest in SQL.
    non_ascii = " OR ".join(f"length(CAST({c} AS BLOB)) <> length({c})" for c in SEARCH_COLUMNS)
    for row in conn.execute(f"SELECT id, post_count, {cols} FROM tags WHERE {non_ascii}").fetchall():
        tag_id, post_count = row[0], row[1]
        for gram in short_grams(*row[2:]):
            batch.append((gram, post_count, tag_id))
        if len(batch) >= 50000:
            conn.executemany("INSERT INTO gram_stage VALUES (?, ?, ?)", batch)
            batch.clear()
    if batch:
        conn.executemany("INSERT INTO gram_stage VALUES (?, ?, ?)", batch)
    conn.execute("DELETE FROM tag_grams")
    cur = conn.execute(
        "INSERT INTO tag_grams SELECT gram, post_count, tag_id FROM gram_stage"
        " ORDER BY gram, post_count DESC, tag_id"
    )
    conn.execute("DROP TABLE temp.gram_stage")
    return int(cur.rowcount)


def insert_tag_grams(conn: sqlite3.Connection, tag_id: int, post_count: int, *values: str) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO tag_grams (gram, post_count, tag_id) VALUES (?, ?, ?)",
        [(g, post_count, tag_id) for g in short_grams(*values)],
    )


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
    return row is not None


def init_schema(conn: sqlite3.Connection) -> None:
    """Create tables and indexes if they do not exist, then add any missing columns."""
    had_grams = _table_exists(conn, "tag_grams")
    conn.executescript(SCHEMA)
    conn.executescript(GRAM_SCHEMA)
    if not had_grams and conn.execute("SELECT 1 FROM tags LIMIT 1").fetchone():
        # A dictionary imported before tag_grams existed: index it once now.
        log = logging.getLogger(__name__)
        log.info("building the short-query tag index for the existing dictionary")
        log.info("short-query tag index: %s rows", rebuild_tag_grams(conn))
    for table, column, decl in MIGRATIONS:
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    try:
        conn.executescript(FTS_SCHEMA)
    except sqlite3.OperationalError as exc:
        logging.getLogger(__name__).warning("FTS5 trigram index unavailable, tag search uses LIKE: %s", exc)
    conn.commit()


def fts_available(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tags_fts'").fetchone()
    return row is not None


def open_database(db_path: str | Path) -> sqlite3.Connection:
    conn = connect(db_path)
    init_schema(conn)
    return conn
