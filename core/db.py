"""运行时状态库：邮件处理记录（幂等去重）、草稿审批状态、发送日志。"""

import sqlite3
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
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn