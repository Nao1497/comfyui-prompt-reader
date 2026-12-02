import sqlite3

from app import db


def test_missing_column_is_added_on_init(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    old_schema = db.SCHEMA.replace("    renamed_count             INTEGER NOT NULL DEFAULT 0,\n", "")
    conn.executescript(old_schema)
    conn.commit()
    conn.close()

    conn = db.open_database(path)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(scan_runs)")}
    assert "renamed_count" in cols
    db.init_schema(conn)  # idempotent
    conn.close()


def test_short_query_index_is_built_for_an_existing_dictionary(tmp_path):
    path = tmp_path / "old.db"
    conn = db.open_database(path)
    conn.execute(
        "INSERT INTO tags (name, name_normalized, category, category_name, post_count, other_names, source,"
        " created_at, updated_at) VALUES ('smile', 'smile', 0, 'general', 10, '笑顔', 'csv', 'x', 'x')"
    )
    conn.execute("DROP TABLE tag_grams")  # as a database created before tag_grams existed
    conn.commit()
    conn.close()

    conn = db.open_database(path)
    grams = {r[0] for r in conn.execute("SELECT gram FROM tag_grams")}
    assert grams == {"笑", "顔", "笑顔"}
    db.init_schema(conn)  # idempotent: not rebuilt or duplicated
    assert conn.execute("SELECT COUNT(*) FROM tag_grams").fetchone()[0] == 3
    conn.close()


def test_short_grams_keep_only_non_ascii():
    assert db.short_grams("ab", "") == set()
    assert db.short_grams("Aキ") == {"aキ", "キ"}
    assert db.short_grams("初音, ミク") == {"初", "音", "初音", "音,", " ミ", "ミ", "ミク", "ク"}
    assert db.uses_short_grams("ミク") and db.uses_short_grams("a猫")
    assert not db.uses_short_grams("ab") and not db.uses_short_grams("初音ミ") and not db.uses_short_grams("")
