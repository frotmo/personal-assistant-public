"""邮件 CLI：python -m mail sync | list | draft <message-id> | approve <id> [--file] | send <id> | reject <id>"""

import argparse
import os
import sys
from pathlib import Path

from core import db
from core.config import load_config
from mail import drafts, sync


def _mailbox(cfg: dict, name: str | None) -> dict:
    boxes = cfg["mail"]["mailboxes"]
    mb = boxes[0] if name is None else next((m for m in boxes if m["name"] == name), None)
    if mb is None:
        raise SystemExit(f"配置中没有邮箱: {name}")
    return mb


def _password(mb: dict) -> str:
    pw = os.environ.get(mb["password_env"], "")
    if not pw:
        raise SystemExit(f"环境变量 {mb['password_env']} 未设置")
    return pw


def main() -> None:
    parser = argparse.ArgumentParser(prog="mail", description="邮件同步与草稿审批")
    parser.add_argument("--mailbox", help="邮箱名（默认第一个）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sync", help="同步 INBOX 新邮件并归档")
    sub.add_parser("list", help="列出最近邮件与草稿")
    p_draft = sub.add_parser("draft", help="为指定邮件拟回复草稿")
    p_draft.add_argument("message_id")
    p_approve = sub.add_parser("approve", help="审批草稿（可附最终版文件）")
    p_approve.add_argument("draft_id", type=int)
    p_approve.add_argument("--file", help="编辑后的最终版草稿文件路径")
    p_send = sub.add_parser("send", help="发送已审批草稿")
    p_send.add_argument("draft_id", type=int)
    p_reject = sub.add_parser("reject", help="驳回草稿")
    p_reject.add_argument("draft_id", type=int)
    args = parser.parse_args()

    cfg = load_config()
    mb = _mailbox(cfg, args.mailbox)
    kb_root = Path(cfg["kb"]["root"])

    with db.connection(cfg["storage"]["db_path"]) as conn:
        if args.cmd == "sync":
            stats = sync.sync_mailbox(conn, mb, _password(mb), kb_root)
            print(f"同步完成：归档 {stats['archived']}，重复 {stats['duplicate']}，已处理 {stats['seen']}")
        elif args.cmd == "list":
            print("== 最近邮件 ==")
            for r in conn.execute("SELECT uid, subject, status, message_id FROM mail_seen ORDER BY seen_at DESC LIMIT 10"):
                print(f"  [{r['status']}] {r['subject']}  {r['message_id']}")
            print("== 草稿 ==")
            for r in conn.execute("SELECT id, status, subject, file_path FROM drafts ORDER BY id DESC LIMIT 10"):
                print(f"  #{r['id']} [{r['status']}] {r['subject']}  {r['file_path']}")
        elif args.cmd == "draft":
            if mb["receive_only"]:
                raise SystemExit(f"邮箱 {mb['name']} 已关闭回复功能（receive_only）")
            draft_id = drafts.create_draft(conn, cfg, mb["name"], args.message_id, Path(cfg["storage"]["drafts_dir"]))
            print(f"草稿 #{draft_id} 已生成，请审阅后 approve")
        elif args.cmd == "approve":
            final = Path(args.file).read_text(encoding="utf-8") if args.file else None
            digest = drafts.approve(conn, args.draft_id, final)
            print(f"草稿 #{args.draft_id} 已审批，内容锁定 {digest[:16]}…")
        elif args.cmd == "send":
            msg_id = drafts.send_draft(conn, mb, _password(mb), args.draft_id)
            print(f"草稿 #{args.draft_id} 已发送: {msg_id}")
        elif args.cmd == "reject":
            drafts.reject(conn, args.draft_id)
            print(f"草稿 #{args.draft_id} 已驳回")


if __name__ == "__main__":
    sys.exit(main())
