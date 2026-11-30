import json
import urllib.error
from pathlib import Path

import pytest

from channels.feishu import handle_command
from core import db
from portal import query


@pytest.fixture
def cfg(tmp_path: Path):
    db.connect(tmp_path / "state.db").close()
    return {
        "storage": {"db_path": str(tmp_path / "state.db")},
        "portal": {"base_url": "https://portal.example.edu"},
        "mail": {"mailboxes": [{"name": "stu", "password_env": "X"}]},
    }


def test_html_to_text():
    raw = '<p style="x">标题</p><p>第一行<br>第二行&nbsp;&amp; 后续</p><script>bad()</script>'
    assert query.html_to_text(raw) == "标题\n第一行\n第二行 & 后续"


def _client(cfg, monkeypatch, responses):
    """responses: url 片段 → (status, body) 或 callable；记录 ensure_portal 调用。"""
    client = query.PortalClient(cfg)
    calls = {"ensure": 0}

    def fake_open(url, data=None, timeout=30):
        for frag, resp in responses.items():
            if frag in url:
                status, body = resp(url) if callable(resp) else resp
                if status != 200:
                    raise urllib.error.HTTPError(url, status, "err", {}, None)
                return url, body.encode()
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(client.auth, "_open", fake_open)
    monkeypatch.setattr(client.auth, "ensure_portal", lambda: calls.update(ensure=calls["ensure"] + 1) or True)
    return client, calls


def test_recent_notices(cfg, monkeypatch):
    rows = [{"itemId": "1", "subject": "测试通知", "publisher": "财务部", "publishedAt": "2026-11-17 10:00:00"}]
    client, _ = _client(cfg, monkeypatch, {"notice/recentSchool.do": (200, json.dumps({"success": True, "rows": rows}))})
    normalized = [{"id": "1", "title": "测试通知", "unit": "财务部", "time": "2026-11-17 10:00"}]
    assert client.recent_notices() == normalized
    text = query.format_notices(normalized)
    assert "[1] 测试通知" in text and "财务部" in text


def test_401_silent_renew_then_retry(cfg, monkeypatch):
    state = {"n": 0}

    def resp(url):
        state["n"] += 1
        if state["n"] == 1:
            return 401, ""
        return 200, json.dumps({"success": True, "rows": []})

    client, calls = _client(cfg, monkeypatch, {"todo/list.do": resp})
    assert client.todo_list() == []
    assert calls["ensure"] == 1 and state["n"] == 2


def test_401_renew_fails_raises_session_expired(cfg, monkeypatch):
    client, _ = _client(cfg, monkeypatch, {"account/basicInfo.do": (401, "")})
    monkeypatch.setattr(client.auth, "ensure_portal", lambda: False)
    with pytest.raises(query.SessionExpired):
        client.overview()


def test_notice_detail_strips_html(cfg, monkeypatch):
    notice = {"subject": "标题", "publisher": "校办", "publishedAt": "2026-11-17",
              "content": "<p>正文<strong>重点</strong></p>"}
    client, _ = _client(cfg, monkeypatch, {"notice/schoolDetail.do": (200, json.dumps({"success": True, "notice": notice}))})
    d = client.notice_detail("123")
    assert d["title"] == "标题" and d["text"] == "正文重点"


def test_overview_falls_back_to_basic_info(cfg, monkeypatch):
    basic = {"success": True, "name": "张三", "department": "示例学院"}
    client, _ = _client(cfg, monkeypatch, {
        "account/basicInfo.do": (200, json.dumps(basic)),
        "account/messages.do": (200, json.dumps({"success": False})),  # 服务端聚合接口故障
    })
    d = client.overview()
    assert d["name"] == "张三"
    text = query.format_overview(d, client.site)
    assert "姓名：张三" in text and "汇总数据暂不可用" in text


def test_feishu_notice_commands(cfg, monkeypatch):
    rows = [{"id": "9", "title": "放假通知", "unit": "校办", "time": "2026-11-17 09:00"}]
    monkeypatch.setattr(query.PortalClient, "recent_notices", lambda self, kind="学校", num=7: rows)
    reply = handle_command("通知", cfg)
    assert "放假通知" in reply["text"]
    monkeypatch.setattr(query.PortalClient, "todo_list", lambda self: [])
    assert "没有待办" in handle_command("待办", cfg)["text"]
    monkeypatch.setattr(query.PortalClient, "overview", lambda self: {"card_balance": "12.5元"})
    assert "卡余额：12.5元" in handle_command("门户总览", cfg)["text"]


def test_feishu_session_expired_message(cfg, monkeypatch):
    def boom(self, *a, **k):
        raise query.SessionExpired("门户会话已失效，请发送 门户登录 重新协助登录")

    monkeypatch.setattr(query.PortalClient, "recent_notices", boom)
    assert "门户登录" in handle_command("通知", cfg)["text"]