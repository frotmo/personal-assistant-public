"""流程：每日摘要。每天北京时间 at_hour 点后推送一次：近 24h 新邮件 + 待审批草稿 + 门户待办/最新通知。

门户部分失败不影响邮件部分；会话失效只在摘要里附一行提示。
"""

from datetime import datetime, timedelta, timezone

from flows.runner import BJT, notify
from portal import query


def run(cfg: dict, conn, fcfg: dict) -> str:
    now = datetime.now(BJT)
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    mails = conn.execute(
        "SELECT subject FROM mail_seen WHERE status='archived' AND seen_at>=? ORDER BY seen_at DESC", (cutoff,)
    ).fetchall()
    pending = conn.execute("SELECT COUNT(*) c FROM drafts WHERE status='pending'").fetchone()["c"]

    lines = [f"每日摘要 · {now.month}月{now.day}日", ""]
    lines.append(f"近 24 小时新邮件 {len(mails)} 封")
    lines += [f"· {r['subject']}" for r in mails[:5]]
    if len(mails) > 5:
        lines.append(f"· …等共 {len(mails)} 封，发送 列表 查看")
    if pending:
        lines.append(f"待审批草稿 {pending} 份（发送 列表 查看）")

    try:
        client = query.PortalClient(cfg)
        lines.append("")
        lines.append(query.format_todo(client.todo_list()))
        notices = client.recent_notices("学校", num=3)
        if notices:
            lines.append("最新学校通知：")
            lines += [f"· {r.get('title', '')}" for r in notices]
    except query.SessionExpired:
        lines.append("门户部分跳过：会话失效，发送 门户登录 恢复")
    except (RuntimeError, OSError) as e:
        lines.append(f"门户部分跳过：{e}")

    notify(cfg, conn, "\n".join(lines))
    return f"已推送（邮件 {len(mails)}，待审批 {pending}）"