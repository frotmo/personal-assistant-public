import smtplib
from email.message import EmailMessage
from pathlib import Path

import pytest

from core import db
from mail import drafts, sync


def make_raw(subject="测试通知", message_id="<m1@test>", body="请提交材料。", sender="office@example.edu"):
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "zhangsan@example.com"
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    msg["Date"] = "Mon, 16 Nov 2026 10:00:00 +0800"
    msg.set_content(body)
    return msg.as_bytes()


@pytest.fixture
def env(tmp_path: Path):
    conn = db.connect(tmp_path / "state.db")
    kb_root = tmp_path / "kb"
    kb_root.mkdir()
    yield conn, kb_root, tmp_path
    conn.close()


def test_archive_and_dedup(env):
    conn, kb_root, _ = env
    raw = make_raw()
    assert sync.process_message(conn, kb_root, "stu", 1, 100, raw) == "archived"
    assert sync.process_message(conn, kb_root, "stu", 1, 100, raw) == "seen"
    # 同 Message-ID 不同 UID（重扫/UIDVALIDITY 变化）→ duplicate，不重复归档
    assert sync.process_message(conn, kb_root, "stu", 1, 200, raw) == "duplicate"
    archives = list((kb_root / "往来归档" / "stu").glob("*.md"))
    assert len(archives) == 1
    text = archives[0].read_text(encoding="utf-8")
    assert "# 测试通知" in text and "请提交材料。" in text and "Message-ID: <m1@test>" in text


def test_filename_collision(env):
    conn, kb_root, _ = env
    sync.process_message(conn, kb_root, "stu", 1, 100, make_raw(message_id="<a@t>"))
    sync.process_message(conn, kb_root, "stu", 2, 100, make_raw(message_id="<b@t>"))
    assert len(list((kb_root / "往来归档" / "stu").glob("*.md"))) == 2


def test_draft_parse_roundtrip():
    text = "To: a@b.com\nSubject: Re: 你好\n\n正文第一段\n\n第二段"
    to, subject, body = drafts.parse_draft(text)
    assert to == "a@b.com" and subject == "Re: 你好"
    assert body == "正文第一段\n\n第二段"


def _setup_draft(conn, tmp_path, status="pending"):
    path = tmp_path / "draft-1.md"
    path.write_text("To: office@example.edu\nSubject: Re: 测试通知\n\n收到，我会尽快提交。\n", encoding="utf-8")
    cur = conn.execute(
        "INSERT INTO drafts (mailbox, message_id, recipient, subject, file_path, status) VALUES ('stu','<m1@test>','office@example.edu','Re: 测试通知',?,?)",
        (str(path), status),
    )
    conn.commit()
    return cur.lastrowid, path


def test_approve_locks_hash_and_tamper_blocked(env):
    conn, _, tmp_path = env
    draft_id, path = _setup_draft(conn, tmp_path)
    digest = drafts.approve(conn, draft_id)
    assert len(digest) == 64
    path.write_text("To: office@example.edu\nSubject: Re: 测试通知\n\n被篡改的内容\n", encoding="utf-8")
    with pytest.raises(ValueError, match="不一致"):
        drafts.send_draft(conn, {"username": "x", "smtp_host": "h", "smtp_port": 465}, "pw", draft_id)


def test_send_unapproved_blocked(env):
    conn, _, tmp_path = env
    draft_id, _ = _setup_draft(conn, tmp_path)
    with pytest.raises(ValueError, match="未审批"):
        drafts.send_draft(conn, {"username": "x", "smtp_host": "h", "smtp_port": 465}, "pw", draft_id)


def test_send_approved_exact_version(env, monkeypatch):
    conn, _, tmp_path = env
    draft_id, path = _setup_draft(conn, tmp_path)
    final = "To: office@example.edu\nSubject: Re: 测试通知\n\n最终确认版：材料已附。\n"
    drafts.approve(conn, draft_id, final)

    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, user, pw):
            pass

        def send_message(self, msg):
            sent["msg"] = msg

    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    mb = {"username": "zhangsan@example.com", "smtp_host": "smtp.qiye.163.com", "smtp_port": 465}
    drafts.send_draft(conn, mb, "pw", draft_id)
    assert sent["msg"]["To"] == "office@example.edu"
    assert "最终确认版" in sent["msg"].get_content()
    assert conn.execute("SELECT status FROM drafts WHERE id=?", (draft_id,)).fetchone()["status"] == "sent"
    assert conn.execute("SELECT COUNT(*) c FROM sends").fetchone()["c"] == 1


def test_create_draft_with_llm(env, monkeypatch):
    conn, kb_root, tmp_path = env
    sync.process_message(conn, kb_root, "stu", 1, 100, make_raw())
    cfg = {
        "kb": {"root": str(kb_root)},
        "storage": {"db_path": str(tmp_path / "state.db")},
        "llm": {"base_url": "http://fake", "model": "m", "api_key_env": "X"},
    }
    monkeypatch.setattr(drafts.llm_client, "chat", lambda *a, **k: "老师好，材料我将于周五前提交。")
    draft_id = drafts.create_draft(conn, cfg, "stu", "<m1@test>", tmp_path / "drafts")
    row = conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
    assert row["status"] == "pending" and row["recipient"] == "office@example.edu"
    assert row["subject"] == "Re: 测试通知"
    text = Path(row["file_path"]).read_text(encoding="utf-8")
    assert "周五前提交" in text