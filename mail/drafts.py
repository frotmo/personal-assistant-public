"""草稿与发送：LLM 拟稿 → 人工审批（SHA-256 锁定）→ 校验一致才发送。

硬保证：send_draft 只发送与审批时哈希完全一致的文件内容；
审批后文件再被改动，发送会被拒绝。
"""

import hashlib
import smtplib
import sqlite3
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

from core import db
from kb import search as kb_search
from llm import client as llm_client

SYSTEM_PROMPT = """你是用户的邮件助手。根据收到的邮件和个人资料，替用户拟一封回复草稿。
要求：中文、语气得体简洁、直接输出邮件正文（不要主题行和称呼以外的格式标记）、
不确定的信息用【待补充：...】标出，绝不编造事实。"""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parse_draft(text: str) -> tuple[str, str, str]:
    """草稿文件 = 头部(To/Subject) + 空行 + 正文。返回 (to, subject, body)。"""
    head, _, body = text.partition("\n\n")
    to = subject = ""
    for line in head.splitlines():
        if line.startswith("To:"):
            to = line[3:].strip()
        elif line.startswith("Subject:"):
            subject = line[8:].strip()
    return to, subject, body.strip()


def create_draft(
    conn: sqlite3.Connection,
    cfg: dict,
    mailbox_name: str,
    message_id: str,
    drafts_dir: Path,
) -> int:
    """针对已归档邮件，结合 KB 上下文让 LLM 拟回复草稿。返回草稿 id。"""
    row = conn.execute(
        "SELECT * FROM mail_seen WHERE mailbox=? AND message_id=? AND status='archived'",
        (mailbox_name, message_id),
    ).fetchone()
    if row is None:
        raise ValueError(f"未找到已归档邮件: {message_id}")
    archive = Path(cfg["kb"]["root"]) / row["archive_path"]
    original = archive.read_text(encoding="utf-8")

    context = "\n".join(
        f"[{r.citation}] {r.snippet}" for r in kb_search.search(conn, row["subject"], 3)
    )

    body = llm_client.chat(
        cfg["llm"],
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"个人资料检索结果：\n{context or '（无）'}\n\n收到的邮件：\n{original}"},
        ],
    )
    subject = row["subject"]
    if not subject.lower().startswith("re:"):
        subject = "Re: " + subject
    recipient = _reply_recipient(original)

    drafts_dir.mkdir(parents=True, exist_ok=True)
    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO drafts (mailbox, message_id, recipient, subject, file_path) VALUES (?,?,?,?,?)",
            (mailbox_name, message_id, recipient, subject, ""),
        )
        draft_id = cur.lastrowid
        path = drafts_dir / f"draft-{draft_id}.md"
        path.write_text(f"To: {recipient}\nSubject: {subject}\n\n{body.strip()}\n", encoding="utf-8")
        conn.execute("UPDATE drafts SET file_path=? WHERE id=?", (str(path), draft_id))
    return draft_id


def _reply_recipient(archive_text: str) -> str:
    for line in archive_text.splitlines():
        if line.startswith("- From:"):
            return line[len("- From:"):].strip()
    raise ValueError("归档中缺少发件人，无法确定回复对象")


def approve(conn: sqlite3.Connection, draft_id: int, final_text: str | None = None) -> str:
    """审批通过。final_text 非空时先写入（手机/网页编辑后的最终版），再锁定哈希。"""
    row = conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
    if row is None or row["status"] not in ("pending", "approved"):
        raise ValueError(f"草稿 {draft_id} 不存在或状态不可审批")
    path = Path(row["file_path"])
    if final_text is not None:
        path.write_text(final_text, encoding="utf-8")
    digest = _sha256(path)
    with db.transaction(conn):
        conn.execute(
            "UPDATE drafts SET status='approved', content_hash=?, decided_at=datetime('now') WHERE id=?",
            (digest, draft_id),
        )
    return digest


def reject(conn: sqlite3.Connection, draft_id: int) -> None:
    with db.transaction(conn):
        conn.execute(
            "UPDATE drafts SET status='rejected', decided_at=datetime('now') WHERE id=? AND status IN ('pending','approved')",
            (draft_id,),
        )


def send_draft(conn: sqlite3.Connection, mb: dict, password: str, draft_id: int) -> str:
    """发送已审批草稿。内容哈希与审批记录不一致则拒绝。返回 SMTP Message-ID。"""
    row = conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
    if row is None or row["status"] != "approved":
        raise ValueError(f"草稿 {draft_id} 未审批，拒绝发送")
    path = Path(row["file_path"])
    if _sha256(path) != row["content_hash"]:
        raise ValueError(f"草稿 {draft_id} 内容与审批版本不一致，拒绝发送（请重新审批）")

    to, subject, body = parse_draft(path.read_text(encoding="utf-8"))
    msg = EmailMessage()
    msg["From"] = mb["username"]
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=mb["username"].split("@")[-1])
    msg.set_content(body)

    with smtplib.SMTP_SSL(mb["smtp_host"], mb["smtp_port"], timeout=60) as smtp:
        smtp.login(mb["username"], password)
        smtp.send_message(msg)

    with db.transaction(conn):
        conn.execute("INSERT INTO sends (draft_id, smtp_message_id) VALUES (?,?)", (draft_id, msg["Message-ID"]))
        conn.execute("UPDATE drafts SET status='sent' WHERE id=?", (draft_id,))
    return msg["Message-ID"]
