"""流程引擎：YAML 只放开关与参数，流程本体是 flows/ 下的可读 Python 函数。

调度由 systemd timer 每 10 分钟调用 scripts/run_flows.py，这里判断各流程是否到期。
时间一律按北京时间（UTC+8）计算，与服务器时区无关。
"""

import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from core import db
from core.config import PROJECT_ROOT

log = logging.getLogger("flows")

BJT = timezone(timedelta(hours=8))


def load_flow_config(path: Path | None = None) -> dict:
    path = path or PROJECT_ROOT / "flows.yaml"
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def registry() -> dict:
    from flows import daily, notices

    return {"通知守望": notices.run, "每日摘要": daily.run}


def _last_run(conn, name: str) -> float | None:
    row = conn.execute("SELECT value FROM kv WHERE key=?", (f"flow_last:{name}",)).fetchone()
    return float(row["value"]) if row else None


def is_due(name: str, fcfg: dict, conn, now: float | None = None) -> bool:
    if not fcfg.get("enabled", True):
        return False
    now = now if now is not None else time.time()
    last = _last_run(conn, name)
    if "at_hour" in fcfg:
        today = datetime.fromtimestamp(now, BJT).date()
        if datetime.fromtimestamp(now, BJT).hour < int(fcfg["at_hour"]):
            return False
        return last is None or datetime.fromtimestamp(last, BJT).date() < today
    interval = float(fcfg.get("interval_minutes", 30)) * 60
    return last is None or now - last >= interval


def run_flow(name: str, cfg: dict, conn, force: bool = False) -> str:
    """执行一个流程并记录运行时间。force=True 跳过到期判断（手动触发）。"""
    flows_cfg = load_flow_config()
    fcfg = flows_cfg.get(name, {})
    if name not in registry():
        raise ValueError(f"未知流程：{name}")
    if not force and not is_due(name, fcfg, conn):
        return f"流程「{name}」未到运行时间或已停用"
    result = registry()[name](cfg, conn, fcfg)
    with db.transaction(conn):
        conn.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (f"flow_last:{name}", str(time.time())))
    log.info("流程 %s 完成：%s", name, result)
    return result


def status_text(cfg: dict, conn) -> str:
    flows_cfg = load_flow_config()
    lines = []
    for name in registry():
        fcfg = flows_cfg.get(name, {})
        last = _last_run(conn, name)
        when = datetime.fromtimestamp(last, BJT).strftime("%m-%d %H:%M") if last else "从未"
        state = "启用" if fcfg.get("enabled", True) else "停用"
        lines.append(f"{name}：{state}，上次运行 {when}")
    mail_cfg = flows_cfg.get("邮件摘要", {})
    lines.append(f"邮件摘要：{'启用' if mail_cfg.get('enabled', True) else '停用'}（随邮件同步生效）")
    lines.append("发送 运行流程 <名称> 可立即执行；参数在服务器 flows.yaml 中调整")
    return "\n".join(lines)


def notify(cfg: dict, conn, text: str) -> bool:
    """向主人飞书会话推送；未绑定会话时只记日志。"""
    row = conn.execute("SELECT value FROM kv WHERE key='owner_chat_id'").fetchone()
    if not row:
        log.warning("尚未绑定主人会话，跳过推送：%s", text[:50])
        return False
    from channels.feishu import send_text

    send_text(cfg, row["value"], text)
    return True
