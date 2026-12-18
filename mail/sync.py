"""邮件同步：IMAP 拉取 → 双重去重 → 归档为知识库 Markdown。

去重两把锁：
1. (mailbox, uidvalidity, uid) 主键 —— 同一封信不重复处理（重启/重扫安全）
2. Message-ID 查重 —— UIDVALIDITY 变化或跨文件夹投递时兜底
"""

import email
import email.policy
import email.utils
import imaplib
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from core import db


def _slug(subject: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff-]+", "-", subject).strip("-")[:40] or "no-subject"


def _body_text(msg: email.message.EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain",))
    if part is None:
        return "（无纯文本正文）"
    return part.get_content().strip()


def archive_markdown(mailbox: str, msg: email.message.EmailMessage) -> tuple[str, str]:
    """返回 (归档相对路径, Markdown 内容)。"""
    subject = str(msg.get("Subject", "（无主题）"))
    try:
        date = email.utils.parsedate_to_datetime(msg.get("Date"))
    except (TypeError, ValueError):
        date = datetime.now(timezone.utc)
    rel = f"往来归档/{mailbox}/{date:%Y%m%d}-{_slug(subject)}.md"
    headers = "\n".join(
        f"- {name}: {msg.get(name)}"
        for name in ("From", "To", "Date", "Message-ID", "In-Reply-To", "References")
        if msg.get(name)
    )
    content = f"# {subject}\n\n{headers}\n\n## 正文\n\n{_body_text(msg)}\n"
    return rel, content


def process_message(
    conn: sqlite3.Connection,
    kb_root: Path,
    mailbox: str,
    uid: int,
    uidvalidity: int,
    raw: bytes,
) -> str:
    """处理单封原始邮件，返回状态：archived / duplicate / seen。纯逻辑，便于测试。"""
    if conn.execute(
        "SELECT 1 FROM mail_seen WHERE mailbox=? AND uidvalidity=? AND uid=?",
        (mailbox, uidvalidity, uid),
    ).fetchone():
        return "seen"

    msg = email.message_from_bytes(raw, policy=email.policy.default)
    message_id = str(msg.get("Message-ID", "")).strip()
    subject = str(msg.get("Subject", "（无主题）"))

    if message_id and conn.execute(
        "SELECT 1 FROM mail_seen WHERE message_id=? AND status='archived'", (message_id,)
    ).fetchone():
        with db.transaction(conn):
            conn.execute(
                "INSERT INTO mail_seen (mailbox, uidvalidity, uid, message_id, subject, status) VALUES (?,?,?,?,?,'duplicate')",
                (mailbox, uidvalidity, uid, message_id, subject),
            )
        return "duplicate"

    rel, content = archive_markdown(mailbox, msg)
    target = kb_root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    n = 1
    while target.exists():
        target = kb_root / (rel[:-3] + f"-{n}.md")
        n += 1
    target.write_text(content, encoding="utf-8")
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO mail_seen (mailbox, uidvalidity, uid, message_id, subject, status, archive_path) VALUES (?,?,?,?,?,'archived',?)",
            (mailbox, uidvalidity, uid, message_id, subject, target.relative_to(kb_root).as_posix()),
        )
    return "archived"


def sync_mailbox(conn: sqlite3.Connection, mb: dict, password: str, kb_root: Path) -> dict:
    """连接 IMAP 同步 INBOX 新邮件。只读拉取，不改动服务器上的邮件状态。"""
    imap = imaplib.IMAP4_SSL(mb["imap_host"], mb["imap_port"])
    try:
        imap.login(mb["username"], password)
        imap.select("INBOX", readonly=True)
        uidvalidity = int(imap.response("UIDVALIDITY")[1][0])
        _, data = imap.uid("SEARCH", None, "ALL")
        stats = {"archived": 0, "duplicate": 0, "seen": 0}
        for uid_bytes in data[0].split():
            uid = int(uid_bytes)
            if conn.execute(
                "SELECT 1 FROM mail_seen WHERE mailbox=? AND uidvalidity=? AND uid=?",
                (mb["name"], uidvalidity, uid),
            ).fetchone():
                stats["seen"] += 1
                continue
            _, msg_data = imap.uid("FETCH", str(uid), "(RFC822)")
            raw = msg_data[0][1]
            stats[process_message(conn, kb_root, mb["name"], uid, uidvalidity, raw)] += 1
        return stats
    finally:
        try:
            imap.logout()
        except Exception:
            pass
