"""流程：门户通知守望。轮询学校/部门通知，去重后按关键词匹配，新命中推飞书。

只读 + 通知，无任何提交类副作用。首次运行只记基线不推送，避免刷屏。
会话失效时暂停并按 12 小时限频提醒一次，绝不代输密码。
"""

import time

from core import db
from flows.runner import notify
from portal import query

FLOW = "通知守望"
ALERT_INTERVAL = 12 * 3600


def notice_id(kind: str, row: dict) -> str:
    return f"{kind}:{row.get('id') or ''}"


def match_keywords(rows: list[dict], keywords: list[str]) -> list[dict]:
    if not keywords:
        return rows
    return [r for r in rows if any(k.lower() in str(r.get("title", "")).lower() for k in keywords)]


def _alert_expired(cfg, conn) -> None:
    key = f"flow_alert:{FLOW}"
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    if row and time.time() - float(row["value"]) < ALERT_INTERVAL:
        return
    with db.transaction(conn):
        conn.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, str(time.time())))
    notify(cfg, conn, "通知守望已暂停：门户会话失效。发送 门户登录 重新协助登录后自动恢复。")


def run(cfg: dict, conn, fcfg: dict) -> str:
    kinds = fcfg.get("kinds") or ["学校", "部门"]
    keywords = [str(k) for k in fcfg.get("keywords") or []]
    client = query.PortalClient(cfg)
    seen = {r["item_id"] for r in conn.execute("SELECT item_id FROM flow_seen WHERE flow=?", (FLOW,))}
    first_run = not seen

    fetched: list[tuple[str, list[dict]]] = []
    try:
        for kind in kinds:
            fetched.append((kind, client.recent_notices(kind, num=20)))
    except query.SessionExpired:
        _alert_expired(cfg, conn)
        return "已暂停：门户会话失效，等待重新协助登录"

    matched: list[tuple[str, list[dict]]] = []
    new_count = 0
    with db.transaction(conn):
        for kind, rows in fetched:
            fresh = [r for r in rows if notice_id(kind, r) not in seen]
            new_count += len(fresh)
            hits = match_keywords(fresh, keywords)
            if hits:
                matched.append((kind, hits))
            for r in rows:
                conn.execute("INSERT OR IGNORE INTO flow_seen (flow, item_id) VALUES (?, ?)", (FLOW, notice_id(kind, r)))

    if first_run:
        return f"首次运行：记录基线 {new_count} 条通知，此后只推送新增"
    if not matched:
        return f"新增 {new_count} 条，无关键词命中，未推送"

    lines = [f"门户新增通知（命中 {sum(len(h) for _, h in matched)} 条）："]
    for kind, hits in matched:
        lines.append(f"—— {kind} ——\n{query.format_notices(hits)}")
    lines.append("发送 通知详情 <编号> [部门] 查看全文")
    notify(cfg, conn, "\n".join(lines))
    return f"新增 {new_count} 条，推送 {sum(len(h) for _, h in matched)} 条"
