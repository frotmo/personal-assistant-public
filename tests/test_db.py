import sqlite3

import pytest

from core import db


def test_connect_creates_parent_and_applies_pragmas(tmp_path):
    db_path = tmp_path / "nested" / "state.db"

    with db.connection(db_path) as conn:
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert {"mail_seen", "drafts", "docs", "kb_fts"} <= tables

    assert db_path.exists()


def test_transaction_commits_and_rolls_back(tmp_path):
    with db.connection(tmp_path / "state.db") as conn:
        with db.transaction(conn):
            conn.execute("INSERT INTO kv (key, value) VALUES ('kept', '1')")

        with pytest.raises(RuntimeError, match="rollback"):
            with db.transaction(conn):
                conn.execute("INSERT INTO kv (key, value) VALUES ('discarded', '2')")
                raise RuntimeError("rollback")

        rows = conn.execute("SELECT key FROM kv ORDER BY key").fetchall()
        assert [row["key"] for row in rows] == ["kept"]


def test_connection_closes_on_exit(tmp_path):
    with db.connection(tmp_path / "state.db") as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1

    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")
