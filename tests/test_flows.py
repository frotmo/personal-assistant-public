import time
from datetime import datetime

import pytest

from core import db
from flows import daily, mail_summary, notices, runner
from portal import query


@pytest.fixture
def cfg(tmp_path):
    db.connect(tmp_path / "state.db").close()
    return {
        "storage": {"db_path": str(tmp_path / "state.db")},
        "portal": {"base_url": "https://portal.example.edu", "username": ""},
        "mail": {"mailboxes": [{"name": "m", "password_env": "X"}]},
        "llm": {"base_url": "http://x", "model": "m", "api_key_env": "X"},
        "web": {"port": 8080, "base_url": "http://vps:8080", "token_env": "PANEL_TOKEN"},
    }


@pytest.fixture
def conn(cfg):
    c = db.connect(cfg["storage"]["db_path"])
    c.execute("INSERT INTO kv (key, value) VALUES ('owner_chat_id', 'oc_test')")
    c.commit()
    yield c
    c.close()


@pytest.fixture
def pushes(monkeypatch):
    sent = []
    import channels.feishu as feishu

    monkeypatch.setattr(feishu, "send_text", lambda cfg, chat, text: sent.append(text))
    return sent


def _rows(*titles):
    return [{"id": str(i), "title": t, "unit": "某部门", "time": "2026-11-17 10:00"} for i, t in enumerate(titles)]


def _fake_client(monkeypatch, school=(), dept=(), todo=None, expired=False):
    class FakeClient:
        def __init__(self, cfg):
            pass

        def recent_notices(self, kind="学校", num=7):
            if expired:
                raise query.SessionExpired("门户会话已失效")
            return list(school if kind == "学校" else dept)

        def todo_list(self):
            if expired:
                raise query.SessionExpired("门户会话已失效")
            return todo or []

    monkeypatch.setattr(query, "PortalClient", FakeClient)


def test_match_keywords():
    rows = _rows("奖学金评审通知", "选课安排", "放假通知")
    assert notices.match_keywords(rows, []) == rows
    assert [r["title"] for r in notices.match_keywords(rows, ["奖学金", "选课"])] == ["奖学金评审通知", "选课安排"]
    assert notices.match_keywords(rows, ["不存在"]) == []


def test_is_due_interval_and_daily(cfg, conn):
    now = datetime(2026, 11, 17, 9, 0, tzinfo=runner.BJT).timestamp()
    assert runner.is_due("通知守望", {"enabled": True, "interval_minutes": 30}, conn, now)
    assert not runner.is_due("通知守望", {"enabled": False}, conn, now)
    conn.execute("INSERT INTO kv VALUES (?, ?)", ("flow_last:通知守望", str(now - 600)))
    assert not runner.is_due("通知守望", {"interval_minutes": 30}, conn, now)
    assert runner.is_due("通知守望", {"interval_minutes": 30}, conn, now + 1201)
    # 每日摘要：8 点前不跑；8 点后当天首跑；当天跑过不再跑；次日再跑
    daily_cfg = {"at_hour": 8}
    early = datetime(2026, 11, 17, 7, 0, tzinfo=runner.BJT).timestamp()
    assert not runner.is_due("每日摘要", daily_cfg, conn, early)
    assert runner.is_due("每日摘要", daily_cfg, conn, now)
    conn.execute("INSERT INTO kv VALUES (?, ?)", ("flow_last:每日摘要", str(now - 60)))
    assert not runner.is_due("每日摘要", daily_cfg, conn, now)
    assert runner.is_due("每日摘要", daily_cfg, conn, now + 86400)


def test_notices_first_run_baseline_only(cfg, conn, pushes, monkeypatch):
    _fake_client(monkeypatch, school=_rows("通知A", "通知B"), dept=_rows("部门通知C"))
    result = notices.run(cfg, conn, {})
    assert "基线 3" in result and not pushes
    assert conn.execute("SELECT COUNT(*) c FROM flow_seen").fetchone()["c"] == 3


def test_notices_push_new_matched_only(cfg, conn, pushes, monkeypatch):
    conn.execute("INSERT INTO flow_seen (flow, item_id) VALUES ('通知守望', '学校:0')")
    _fake_client(monkeypatch, school=_rows("旧通知", "奖学金评审"), dept=_rows("部门杂务"))
    result = notices.run(cfg, conn, {"keywords": ["奖学金"]})
    assert "推送 1" in result
    assert len(pushes) == 1 and "奖学金评审" in pushes[0] and "旧通知" not in pushes[0] and "部门杂务" not in pushes[0]
    # 再跑一次：全部已见，不重复推送
    assert "未推送" in notices.run(cfg, conn, {"keywords": ["奖学金"]})
    assert len(pushes) == 1


def test_notices_session_expired_alert_throttled(cfg, conn, pushes, monkeypatch):
    _fake_client(monkeypatch, expired=True)
    assert "已暂停" in notices.run(cfg, conn, {})
    assert len(pushes) == 1 and "门户登录" in pushes[0]
    notices.run(cfg, conn, {})
    assert len(pushes) == 1  # 12 小时内不重复提醒
    assert conn.execute("SELECT COUNT(*) c FROM flow_seen").fetchone()["c"] == 0  # 未标记已见


def test_run_flow_force_and_unknown(cfg, conn, monkeypatch):
    monkeypatch.setattr(runner, "load_flow_config", lambda: {"通知守望": {"enabled": False}})
    with pytest.raises(ValueError):
        runner.run_flow("不存在", cfg, conn, force=True)
    assert "停用" in runner.run_flow("通知守望", cfg, conn)  # 非强制且停用
    _fake_client(monkeypatch, school=_rows("A"))
    runner.run_flow("通知守望", cfg, conn, force=True)
    assert conn.execute("SELECT value FROM kv WHERE key='flow_last:通知守望'").fetchone()


def test_daily_digest(cfg, conn, pushes, monkeypatch):
    conn.execute(
        "INSERT INTO mail_seen (mailbox, uidvalidity, uid, subject, status, seen_at) VALUES ('m',1,1,'新邮件','archived',datetime('now'))"
    )
    conn.execute(
        "INSERT INTO mail_seen (mailbox, uidvalidity, uid, subject, status, seen_at) VALUES ('m',1,2,'旧邮件','archived','2020-01-01 00:00:00')"
    )
    conn.execute("INSERT INTO drafts (mailbox, recipient, subject, file_path) VALUES ('m','a@b','回复','x.md')")
    _fake_client(monkeypatch, school=_rows("最新通知甲"), todo=[{"title": "待办事项X"}])
    result = daily.run(cfg, conn, {})
    assert "邮件 1" in result
    text = pushes[0]
    assert "新邮件" in text and "旧邮件" not in text
    assert "待审批草稿 1" in text and "待办事项X" in text and "最新通知甲" in text


def test_daily_digest_portal_expired_still_sends(cfg, conn, pushes, monkeypatch):
    _fake_client(monkeypatch, expired=True)
    daily.run(cfg, conn, {})
    assert "门户部分跳过" in pushes[0] and "每日摘要" in pushes[0]


def test_mail_summary_and_fallback(cfg, monkeypatch):
    from llm import client

    monkeypatch.setattr(client, "chat", lambda *a, **k: "核心：请周五前提交材料。\n多余行")
    assert mail_summary.summarize(cfg, "通知", "正文") == "核心：请周五前提交材料。"

    def boom(*a, **k):
        raise RuntimeError("LLM 挂了")

    monkeypatch.setattr(client, "chat", boom)
    assert mail_summary.summarize(cfg, "通知", "正文") == ""
    monkeypatch.setattr(client, "chat", lambda *a, **k: "  \n")  # 推理耗尽预算返回空
    assert mail_summary.summarize(cfg, "通知", "正文") == ""


def test_sync_listing_resolves_archive_relative_to_kb_root(cfg, tmp_path, monkeypatch):
    # 回归：archive_path 存的是相对 KB 根目录的路径，读取时必须拼根目录
    from scripts import sync_and_notify

    cfg["kb"] = {"root": str(tmp_path / "kb")}
    archive = tmp_path / "kb" / "往来归档" / "m" / "a.md"
    archive.parent.mkdir(parents=True)
    archive.write_text("# 标题\n\n正文内容", encoding="utf-8")
    seen_bodies = []
    monkeypatch.setattr(runner, "load_flow_config", lambda: {"邮件摘要": {"enabled": True}})
    monkeypatch.setattr(mail_summary, "summarize", lambda c, s, b: seen_bodies.append(b) or "一句话摘要")
    rows = [{"subject": "标题", "archive_path": "往来归档/m/a.md"}, {"subject": "丢失", "archive_path": "不存在.md"}]
    listing = sync_and_notify._listing(cfg, rows)
    assert seen_bodies == ["# 标题\n\n正文内容"]
    assert "摘要：一句话摘要" in listing and "· 丢失" in listing


def test_feishu_flow_commands(cfg, conn, pushes, monkeypatch):
    from channels.feishu import handle_command

    monkeypatch.setattr(runner, "load_flow_config", lambda: {})
    reply = handle_command("流程", cfg)
    assert "通知守望" in reply["text"] and "每日摘要" in reply["text"] and "邮件摘要" in reply["text"]
    _fake_client(monkeypatch, school=_rows("A"))
    reply = handle_command("运行流程 通知守望", cfg)
    assert "基线" in reply["text"]
    assert "用法" in handle_command("运行流程", cfg)["text"]
    assert "操作失败" in handle_command("运行流程 不存在", cfg)["text"]