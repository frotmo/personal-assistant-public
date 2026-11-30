import os
import sqlite3
from pathlib import Path

import pytest

from kb import indexer, search


@pytest.fixture
def kb(tmp_path: Path):
    root = tmp_path / "kb"
    root.mkdir()
    (root / "个人资料").mkdir()
    (root / "个人资料" / "基本信息.md").write_text(
        "# 基本信息\n\n姓名：张三\n学校：示例大学软件学院\n\n# 联系方式\n\n邮箱：zhangsan@example.com\n",
        encoding="utf-8",
    )
    (root / "事务" ).mkdir()
    (root / "事务" / "报销流程.md").write_text(
        "# 报销流程\n\n第一步：整理发票\n第二步：在门户提交报销单\n第三步：导师审批\n",
        encoding="utf-8",
    )
    conn = indexer.connect(tmp_path / "test.db")
    yield root, conn
    conn.close()


def test_index_and_search_with_citation(kb):
    root, conn = kb
    stats = indexer.sync(root, conn)
    assert stats["changed"] == 2
    results = search.search(conn, "报销单怎么提交")
    assert results, "应命中报销流程"
    top = results[0]
    assert top.path == "事务/报销流程.md"
    assert top.heading == "报销流程"
    assert "门户" in top.snippet
    assert top.citation.startswith("事务/报销流程.md#报销流程 (L")


def test_search_contact(kb):
    root, conn = kb
    indexer.sync(root, conn)
    results = search.search(conn, "邮箱地址")
    assert any(r.path == "个人资料/基本信息.md" and r.heading == "联系方式" for r in results)


def test_incremental_update(kb):
    root, conn = kb
    indexer.sync(root, conn)
    file = root / "事务" / "报销流程.md"
    file.write_text("# 报销流程\n\n新流程：线上填报，无需纸质发票\n", encoding="utf-8")
    stats = indexer.sync(root, conn)
    assert stats["changed"] == 1 and stats["unchanged"] == 1
    results = search.search(conn, "纸质发票")
    assert results and "无需纸质发票" in results[0].snippet
    assert not search.search(conn, "导师审批"), "旧内容应被清除"


def test_removed_file(kb):
    root, conn = kb
    indexer.sync(root, conn)
    (root / "事务" / "报销流程.md").unlink()
    stats = indexer.sync(root, conn)
    assert stats["removed"] == 1
    assert not search.search(conn, "报销")


def test_unchanged_skip(kb):
    root, conn = kb
    indexer.sync(root, conn)
    stats = indexer.sync(root, conn)
    assert stats == {"changed": 0, "removed": 0, "unchanged": 2}


def test_empty_query(kb):
    _, conn = kb
    assert search.search(conn, "！！！") == []