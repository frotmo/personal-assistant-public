from pathlib import Path

import pytest

from channels.feishu import build_card, handle_command
from core import db
from mail import sync
from tests.test_mail import make_raw


@pytest.fixture
def cfg(tmp_path: Path):
    kb_root = tmp_path / "kb"
    kb_root.mkdir()
    conn = db.connect(tmp_path / "state.db")
    sync.process_message(conn, kb_root, "stu", 1, 100, make_raw())
    conn.close()
    return {
        "kb": {"root": str(kb_root)},
        "storage": {"db_path": str(tmp_path / "state.db"), "drafts_dir": str(tmp_path / "drafts")},
        "llm": {"base_url": "http://fake", "model": "m", "api_key_env": "X"},
        "mail": {"mailboxes": [{"name": "stu", "receive_only": False, "password_env": "X",
                                "username": "me@example.com", "smtp_host": "h", "smtp_port": 465}]},
    }


def test_help_and_list(cfg):
    assert "拟稿" in handle_command("帮助", cfg)["text"]
    assert "测试通知" in handle_command("列表", cfg)["text"]


def test_draft_latest_and_approve_flow(cfg, monkeypatch):
    from mail import drafts
    monkeypatch.setattr(drafts.llm_client, "chat", lambda *a, **k: "收到，周五前提交。")
    reply = handle_command("拟稿 最新", cfg)
    assert "card" in reply
    draft_id, text, status = reply["card"]
    assert status == "pending" and "周五前提交" in text

    reply = handle_command(f"批准 {draft_id}", cfg)
    assert reply["card"][2] == "approved"

    conn = db.connect(cfg["storage"]["db_path"])
    row = conn.execute("SELECT status, content_hash FROM drafts WHERE id=?", (draft_id,)).fetchone()
    assert row["status"] == "approved" and len(row["content_hash"]) == 64
    conn.close()


def test_send_without_approval_blocked(cfg, monkeypatch):
    from mail import drafts
    monkeypatch.setattr(drafts.llm_client, "chat", lambda *a, **k: "正文")
    draft_id = handle_command("拟稿 最新", cfg)["card"][0]
    reply = handle_command(f"发送 {draft_id}", cfg)
    assert "未审批" in reply["text"]


def test_receive_only_blocks_draft(cfg, monkeypatch):
    cfg["mail"]["mailboxes"][0]["receive_only"] = True
    assert "关闭回复" in handle_command("拟稿 最新", cfg)["text"]


def test_unknown_command(cfg):
    assert "未识别" in handle_command("随便说点什么", cfg)["text"]


def test_card_buttons_by_status():
    pending = build_card(1, "正文", "pending")
    actions = [a["value"]["action"] for a in pending["elements"][1]["actions"]]
    assert actions == ["approve", "reject"]
    approved = build_card(1, "正文", "approved")
    actions = [a["value"]["action"] for a in approved["elements"][1]["actions"]]
    assert actions == ["send", "reject"]