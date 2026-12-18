"""命令审计：记录每条用户命令的时间/来源/执行者/内容/结果，供事后追溯。

只记命令与结果状态，绝不记录密码、二次验证码等敏感内容。保留最近 2000 条。
"""

from datetime import datetime, timedelta, timezone

from core import db

BJT = timezone(timedelta(hours=8))
MAX_ROWS = 2000


def log(conn, channel: str, actor: str, command: str, result: str = "ok") -> None:
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO audit (channel, actor, command, result) VALUES (?,?,?,?)",
            (channel, actor, command[:200], result[:200]),
        )
        conn.execute("DELETE FROM audit WHERE id <= (SELECT MAX(id) FROM audit) - ?", (MAX_ROWS,))


def reply_status(reply: dict) -> str:
    text = reply.get("text", "")
    if text.startswith(("操作失败", "未识别")):
        return text[:80]
    return "ok"


def format_recent(conn, limit: int = 10) -> str:
    rows = conn.execute(
        "SELECT at, channel, actor, command, result FROM audit ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    if not rows:
        return "暂无审计记录"
    lines = ["最近命令（北京时间）："]
    for r in rows:
        t = datetime.strptime(r["at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone(BJT)
        lines.append(f"{t:%m-%d %H:%M} [{r['channel']}] {(r['actor'] or '')[:10]}: {r['command']} → {r['result']}")
    return "\n".join(lines)
