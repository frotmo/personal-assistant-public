from pathlib import Path

import pytest

from channels.web import route
from core import audit, db
from portal import auth


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    db.connect(tmp_path / "state.db").close()
    monkeypatch.setenv("PANEL_TOKEN", "tok")
    return {
        "storage": {"db_path": str(tmp_path / "state.db")},
        "portal": {"base_url": "https://portal.example.edu", "username": ""},
        "mail": {"mailboxes": [{"name": "m", "password_env": "X", "username": "me@example.com", "smtp_host": "h", "smtp_port": 465}]},
        "web": {"port": 8080, "base_url": "http://vps:8080", "token_env": "PANEL_TOKEN"},
    }


def test_log_and_retention(cfg):
    conn = db.connect(cfg["storage"]["db_path"])
    conn.executemany(
        "INSERT INTO audit (channel, actor, command) VALUES ('feishu', 'ou_x', ?)",
        [(f"命令{i}",) for i in range(2005)],
    )
    conn.commit()
    audit.log(conn, "feishu", "ou_x", "最新命令")
    assert conn.execute("SELECT COUNT(*) c FROM audit").fetchone()["c"] == audit.MAX_ROWS
    assert conn.execute("SELECT command FROM audit ORDER BY id DESC LIMIT 1").fetchone()["command"] == "最新命令"
    conn.close()


def test_reply_status():
    assert audit.reply_status({"text": "同步完成"}) == "ok"
    assert audit.reply_status({"card": (1, "x", "pending")}) == "ok"
    assert audit.reply_status({"text": "操作失败：草稿不存在"}).startswith("操作失败")
    assert audit.reply_status({"text": "未识别命令：x"}).startswith("未识别")


def test_format_recent_bjt(cfg):
    conn = db.connect(cfg["storage"]["db_path"])
    assert audit.format_recent(conn) == "暂无审计记录"
    conn.execute("INSERT INTO audit (at, channel, actor, command, result) VALUES ('2026-11-17 16:27:20', 'feishu', 'ou_abc', '拟稿 最新', 'ok')")
    conn.commit()
    text = audit.format_recent(conn)
    assert "11-18 00:27" in text and "拟稿 最新" in text and "feishu" in text
    conn.close()


def test_feishu_audit_command(cfg):
    from channels.feishu import handle_command

    conn = db.connect(cfg["storage"]["db_path"])
    audit.log(conn, "card", "ou_abc", "驳回 9")
    conn.close()
    reply = handle_command("审计", cfg)
    assert "驳回 9" in reply["text"]


def test_web_draft_actions_audited(cfg, tmp_path):
    path = tmp_path / "draft-1.md"
    path.write_text("To: a@b.com\nSubject: Re: 测试\n\n正文\n", encoding="utf-8")
    conn = db.connect(cfg["storage"]["db_path"])
    conn.execute(
        "INSERT INTO drafts (mailbox, message_id, recipient, subject, file_path) VALUES ('m','<m@t>','a@b.com','Re: 测试',?)",
        (str(path),),
    )
    conn.commit()
    conn.close()
    assert route("POST", "draft/1/approve", {"content": "To: a@b.com\nSubject: Re: 测试\n\n最终版\n"}, cfg).status == 303
    assert route("POST", "draft/1/reject", {}, cfg).status == 303
    conn = db.connect(cfg["storage"]["db_path"])
    rows = conn.execute("SELECT command, result FROM audit ORDER BY id").fetchall()
    assert [(r["command"], r["result"]) for r in rows] == [("approve #1", "ok"), ("reject #1", "ok")]
    conn.close()


def test_event_guard_dedup_and_freshness(cfg):
    import time

    from channels.feishu import EVENT_MAX_AGE, _event_guard

    conn = db.connect(cfg["storage"]["db_path"])
    now_ms = int(time.time() * 1000)
    assert _event_guard(conn, "ev1", now_ms) is None  # 新事件放行
    assert _event_guard(conn, "ev1", now_ms) == "duplicate_event"  # 重投拦截
    old_ms = int((time.time() - EVENT_MAX_AGE - 60) * 1000)
    reason = _event_guard(conn, "ev2", old_ms)
    assert reason and reason.startswith("stale_event")  # 过期事件拦截
    assert _event_guard(conn, "ev3", now_ms) is None
    assert _event_guard(conn, "", None) is None  # 无 event_id 时不做去重
    conn.execute("UPDATE events_seen SET seen_at=datetime('now','-2 day') WHERE event_id='ev1'")
    conn.commit()
    _event_guard(conn, "ev4", now_ms)  # 触发清理
    assert not conn.execute("SELECT 1 FROM events_seen WHERE event_id='ev1'").fetchone()
    conn.close()


def test_portal_login_audited(cfg, monkeypatch):
    nonce, _ = auth.new_login_request(cfg)
    monkeypatch.setattr(auth.PortalAuth, "login", lambda self, *a, **k: None)
    monkeypatch.setattr(auth.PortalAuth, "save_cookies", lambda self: None)
    from channels import web

    monkeypatch.setattr(web, "_notify", lambda c, t: None)
    resp = route("POST", "portal-login", {"nonce": nonce, "username": "2200000000", "password": "p"}, cfg)
    assert resp.status == 303
    conn = db.connect(cfg["storage"]["db_path"])
    row = conn.execute("SELECT actor, command, result FROM audit ORDER BY id DESC LIMIT 1").fetchone()
    assert (row["actor"], row["command"], row["result"]) == ("2200000000", "portal-login", "ok")
    conn.close()

    # 登录失败也留痕，且不记录密码
    nonce2, _ = auth.new_login_request(cfg)

    def fail(self, *a, **k):
        raise auth.LoginError("密码错误", "E01")

    monkeypatch.setattr(auth.PortalAuth, "login", fail)
    route("POST", "portal-login", {"nonce": nonce2, "username": "2200000000", "password": "secret"}, cfg)
    conn = db.connect(cfg["storage"]["db_path"])
    row = conn.execute("SELECT result FROM audit ORDER BY id DESC LIMIT 1").fetchone()
    assert row["result"].startswith("error:") and "secret" not in row["result"]
    assert conn.execute("SELECT COUNT(*) c FROM audit WHERE command LIKE '%secret%'").fetchone()["c"] == 0
    conn.close()