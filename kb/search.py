"""知识库检索：FTS5 全文匹配 + bm25 排序，结果带原文出处（路径#标题 + 行号）。"""

import re
import sqlite3
from dataclasses import dataclass

import jieba


@dataclass
class SearchResult:
    path: str
    heading: str
    line: int
    snippet: str
    score: float

    @property
    def citation(self) -> str:
        return f"{self.path}#{self.heading} (L{self.line})"


def _query_tokens(query: str) -> list[str]:
    return [t for t in jieba.cut_for_search(query) if re.search(r"\w", t)]


def _snippet(body: str, tokens: list[str], width: int = 120) -> str:
    lowered = body.lower()
    positions = [lowered.find(t.lower()) for t in tokens]
    hits = [p for p in positions if p >= 0]
    start = max(0, min(hits) - width // 3) if hits else 0
    text = body[start : start + width].replace("\n", " ")
    return ("…" if start > 0 else "") + text + ("…" if start + width < len(body) else "")


def search(conn: sqlite3.Connection, query: str, limit: int = 5) -> list[SearchResult]:
    tokens = _query_tokens(query)
    if not tokens:
        return []
    match = " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens)
    rows = conn.execute(
        """SELECT path, heading, line, body, bm25(kb_fts) AS score
           FROM kb_fts WHERE kb_fts MATCH ? ORDER BY score LIMIT ?""",
        (match, limit),
    ).fetchall()
    return [
        SearchResult(path, heading, line, _snippet(body, tokens), score)
        for path, heading, line, body, score in rows
    ]