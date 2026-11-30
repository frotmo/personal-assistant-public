from pathlib import Path

import pytest

from channels.web import route
from core import db


@pytest.fixture
def cfg(tmp_path: Path):
    path = tmp_path / "draft-1.md"
    path.write_text("To: a@b.com\nSubject: Re: 测试\n\n原始正文\n", encoding="utf-8")
    conn = db.connect(tmp_path / "state.db")
    conn.execute(
        "INSERT INTO drafts (mailbox, message_id, recipient, subject, file_path) VALUES ('stu','<m@t>','a@b.com','Re: 测试',?)",
        (str(path),),
    )
    conn.commit()
    conn.close()
    return {
        "storage": {"db_path": str(tmp_path / "state.db")},
        "mail": {"mailboxes": [{"name": "stu", "username": "me@x.com", "smtp_host": "h", "smtp_port": 465, "password_env": "X"}]},
    }


def test_list_page(cfg):
    resp = route("GET", "", {}, cfg)
    assert resp.status == 200 and "Re: 测试" in resp.body


def test_default_view_hides_decided_drafts(cfg):
    conn = db.connect(cfg["storage"]["db_path"])
    conn.execute(
        "INSERT INTO drafts (mailbox, message_id, recipient, subject, file_path, status) VALUES ('stu','<r@t>','a@b.com','Re: 驳回件','x.md','rejected')"
    )
    conn.execute(
        "INSERT INTO drafts (mailbox, message_id, recipient, subject, file_path, status) VALUES ('stu','<s@t>','a@b.com','Re: 发送件','x.md','sent')"
    )
    conn.commit()
    conn.close()
    resp = route("GET", "", {}, cfg)
    assert "Re: 测试" in resp.body  # pending 保留
    assert "Re: 驳回件" not in resp.body and "Re: 发送件" not in resp.body
    assert "?history=1" in resp.body
    resp = route("GET", "", {"history": "1"}, cfg)
    assert "Re: 驳回件" in resp.body and "Re: 发送件" in resp.body
    assert "Re: 测试" not in resp.body
    assert 'href="./"' in resp.body


def test_empty_views(cfg):
    conn = db.connect(cfg["storage"]["db_path"])
    conn.execute("UPDATE drafts SET status='rejected'")
    conn.commit()
    conn.close()
    assert "暂无待处理草稿" in route("GET", "", {}, cfg).body
    assert "Re: 测试" in route("GET", "", {"history": "1"}, cfg).body  # 驳回件进历史
    conn = db.connect(cfg["storage"]["db_path"])
    conn.execute("DELETE FROM drafts")
    conn.commit()
    conn.close()
    assert "暂无历史记录" in route("GET", "", {"history": "1"}, cfg).body


def test_list_time_shown_in_bjt(cfg):
    conn = db.connect(cfg["storage"]["db_path"])
    conn.execute("UPDATE drafts SET created_at='2026-11-17 16:27:20'")
    conn.commit()
    conn.close()
    resp = route("GET", "", {}, cfg)
    assert "11-18 00:27" in resp.body and "16:27" not in resp.body


def test_draft_page_shows_content(cfg):
    resp = route("GET", "draft/1", {}, cfg)
    assert "原始正文" in resp.body and "保存并批准" in resp.body
    # 回归：formaction 必须带草稿 id，否则相对路径会提交到 draft/reject
    assert 'formaction="1/approve"' in resp.body
    assert 'formaction="1/reject"' in resp.body


def test_bad_draft_id_returns_404(cfg):
    assert route("POST", "draft/reject", {}, cfg).status == 404


def test_approve_with_edited_content(cfg):
    resp = route("POST", "draft/1/approve", {"content": "To: a@b.com\nSubject: Re: 测试\n\n编辑后的最终版\n"}, cfg)
    assert resp.status == 303
    # 回归：Location 相对 POST 地址 /t/<tok>/draft/1/approve 解析后必须回到草稿页
    assert resp.headers["Location"].startswith("../1?")
    conn = db.connect(cfg["storage"]["db_path"])
    row = conn.execute("SELECT status, content_hash FROM drafts WHERE id=1").fetchone()
    assert row["status"] == "approved" and len(row["content_hash"]) == 64
    conn.close()
    resp = route("GET", "draft/1", {}, cfg)
    assert "编辑后的最终版" in resp.body and "确认发送" in resp.body


def test_reject(cfg):
    resp = route("POST", "draft/1/reject", {}, cfg)
    assert resp.status == 303
    from urllib.parse import urljoin
    resolved = urljoin("http://x/t/tok/draft/1/reject", resp.headers["Location"])
    assert resolved.startswith("http://x/t/tok/draft/1?"), resolved
    conn = db.connect(cfg["storage"]["db_path"])
    assert conn.execute("SELECT status FROM drafts WHERE id=1").fetchone()["status"] == "rejected"
    conn.close()


def test_missing_draft(cfg):
    assert route("GET", "draft/99", {}, cfg).status == 404