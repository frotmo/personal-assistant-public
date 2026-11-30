"""知识库索引：Markdown 按标题切段，jieba 分词后写入 SQLite FTS5。

增量策略：比较文件 mtime+size，只重建变化文件的段落；删除的文件同步清理。
"""

import logging
import re
import sqlite3
from pathlib import Path

import jieba

jieba.setLogLevel(logging.WARNING)

SCHEMA = """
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

HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def tokenize(text: str) -> str:
    return " ".join(jieba.cut_for_search(text))


def split_sections(text: str) -> list[tuple[str, int, str]]:
    """把 Markdown 切成 (标题, 起始行号, 正文) 段落。首个标题前的内容归入 '(开头)'。"""
    sections: list[tuple[str, int, list[str]]] = [("(开头)", 1, [])]
    for lineno, line in enumerate(text.splitlines(), start=1):
        m = HEADING_RE.match(line)
        if m:
            sections.append((m.group(2).strip(), lineno, []))
        else:
            sections[-1][2].append(line)
    return [(h, ln, "\n".join(body).strip()) for h, ln, body in sections if any(s.strip() for s in body)]


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)
    return conn


def _index_file(conn: sqlite3.Connection, root: Path, file: Path) -> None:
    rel = file.relative_to(root).as_posix()
    text = COMMENT_RE.sub("", file.read_text(encoding="utf-8"))
    conn.execute("DELETE FROM kb_fts WHERE path = ?", (rel,))
    for heading, line, body in split_sections(text):
        conn.execute(
            "INSERT INTO kb_fts (tokens, path, heading, line, body) VALUES (?, ?, ?, ?, ?)",
            (tokenize(heading + "\n" + body), rel, heading, line, body),
        )
    stat = file.stat()
    conn.execute(
        "INSERT OR REPLACE INTO docs (path, mtime, size) VALUES (?, ?, ?)",
        (rel, stat.st_mtime, stat.st_size),
    )


def sync(root: str | Path, conn: sqlite3.Connection) -> dict:
    """扫描知识库目录，增量更新索引。返回 {新增/更新, 删除, 不变} 计数。"""
    root = Path(root)
    changed = removed = unchanged = 0
    seen: set[str] = set()
    for file in sorted(root.rglob("*.md")):
        rel = file.relative_to(root).as_posix()
        seen.add(rel)
        stat = file.stat()
        row = conn.execute("SELECT mtime, size FROM docs WHERE path = ?", (rel,)).fetchone()
        if row and row[0] == stat.st_mtime and row[1] == stat.st_size:
            unchanged += 1
            continue
        _index_file(conn, root, file)
        changed += 1
    for (rel,) in conn.execute("SELECT path FROM docs").fetchall():
        if rel not in seen:
            conn.execute("DELETE FROM kb_fts WHERE path = ?", (rel,))
            conn.execute("DELETE FROM docs WHERE path = ?", (rel,))
            removed += 1
    conn.commit()
    return {"changed": changed, "removed": removed, "unchanged": unchanged}