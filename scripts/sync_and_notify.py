"""定时同步：拉新邮件 → 更新 KB 索引 → 有新邮件时飞书通知主人。由 systemd timer 驱动。"""

import logging
import os
from pathlib import Path

from channels.feishu import send_text
from core import db
from core.config import load_config
from flows import mail_summary, runner
from kb import indexer
from mail import sync

log = logging.getLogger("sync")


def _listing(cfg, rows) -> str:
    summarize = runner.load_flow_config().get("邮件摘要", {}).get("enabled", True)
    lines = []
    for r in rows[:8]:
        line = f"· {r['subject']}"
        if summarize and r["archive_path"]:
            try:
                body = (Path(cfg["kb"]["root"]) / r["archive_path"]).read_text(encoding="utf-8")
            except OSError:
                body = ""
            brief = mail_summary.summarize(cfg, r["subject"], body) if body else ""
            if brief:
                line += f"\n  摘要：{brief}"
        lines.append(line)
    return "\n".join(lines)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = load_config()
    with db.connection(cfg["storage"]["db_path"]) as conn:
        kb_root = Path(cfg["kb"]["root"])
        total_archived = 0
        new_rows = []

        for mb in cfg["mail"]["mailboxes"]:
            password = os.environ.get(mb["password_env"], "")
            if not password:
                log.warning("邮箱 %s 缺少凭证，跳过", mb["name"])
                continue
            try:
                stats = sync.sync_mailbox(conn, mb, password, kb_root)
            except Exception as e:
                log.error("邮箱 %s 同步失败（可能登录态失效）: %s", mb["name"], e)
                chat_id = conn.execute("SELECT value FROM kv WHERE key='owner_chat_id'").fetchone()
                if chat_id:
                    send_text(cfg, chat_id[0], f"邮箱 {mb['name']} 同步失败：{e}\n请检查授权码/登录态，我不会代为重新登录。")
                continue
            total_archived += stats["archived"]
            if stats["archived"]:
                new_rows += conn.execute(
                    "SELECT subject, archive_path FROM mail_seen WHERE mailbox=? AND status='archived' ORDER BY seen_at DESC LIMIT ?",
                    (mb["name"], stats["archived"]),
                ).fetchall()
        indexer.sync(kb_root, conn)
        if total_archived:
            chat_id = conn.execute("SELECT value FROM kv WHERE key='owner_chat_id'").fetchone()
            if chat_id:
                send_text(cfg, chat_id[0], f"新邮件 {total_archived} 封已归档：\n{_listing(cfg, new_rows)}\n\n发送 列表 查看，拟稿 最新 生成回复草稿")
        log.info("同步完成，新归档 %d 封", total_archived)


if __name__ == "__main__":
    main()
