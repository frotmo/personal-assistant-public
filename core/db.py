"""SQLite 统一入口：状态表、知识库索引和连接/事务基础设施。"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_seen (
    mailbox      TEXT NOT NULL,
    uidvalidity  INTEGER NOT NULL,
    uid          INTEGER NOT NULL,
    message_id   TEXT,
    subject      TEXT,
    status       TEXT NOT NULL,          -- archived | duplicate
    archive_path TEXT,
    seen_at      TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (mailbox, uidvalidity, uid)
);
CREATE INDEX IF NOT EXISTS idx_seen_msgid ON mail_seen (message_id);

CREATE TABLE IF NOT EXISTS drafts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    mailbox      TEXT NOT NULL,
    message_id   TEXT,
    recipient      TEXT NOT NULL,
    subject      TEXT NOT NULL,
    file_path    TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',  -- pending | approved | sent | rejected
    content_hash TEXT,                   -- 审批时锁定的 SHA-256，发送前强制校验
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    decided_at   TEXT
);

CREATE TABLE IF NOT EXISTS sends (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id        INTEGER NOT NULL REFERENCES drafts(id),
    smtp_message_id TEXT,
    sent_at         TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS flow_seen (
    flow    TEXT NOT NULL,
    item_id TEXT NOT NULL,
    seen_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (flow, item_id)
);

CREATE TABLE IF NOT EXISTS audit (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      TEXT NOT NULL DEFAULT (datetime('now')),  -- UTC
    channel TEXT NOT NULL,           -- feishu | card | web
    actor   TEXT,                    -- 飞书 open_id 或 panel
    command TEXT NOT NULL,
    result  TEXT NOT NULL DEFAULT 'ok'
);

CREATE TABLE IF NOT EXISTS events_seen (
    event_id TEXT PRIMARY KEY,
    seen_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS docs (
    path  TEXT PRIMARY KEY,
    mtime REAL NOT NULL,
    size  INTEGER NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5 (
    tokens,
    path    UNINDEXED,
    heading UNINDEXED,
    line    UNINDEXED,
    body    UNINDEXED
);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    """打开数据库并应用统一的 SQLite 配置与幂等建表。"""
    target: str | Path = db_path
    if str(db_path) != ":memory:":
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        target = path

    conn = sqlite3.connect(target, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def connection(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    """打开连接并在作用域结束时关闭。"""
    conn = connect(db_path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """提交作用域内的写入，异常时回滚并继续抛出。"""
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
