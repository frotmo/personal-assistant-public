"""飞书渠道：长连接收消息 + 审批卡片。

命令式交互（v1）：帮助 / 同步 / 列表 / 拟稿 <message-id|最新> / 草稿 <id> /
批准 <id> / 发送 <id> / 驳回 <id>。卡片按钮与命令等价，走同一审批状态机。
"""

import json
import logging
import os
import time
from pathlib import Path

import lark_oapi as lark
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    P2ImMessageReceiveV1,
)

from core import audit, db
from core.config import load_config
from mail import drafts, sync

log = logging.getLogger("feishu")

HELP = """可用命令：
同步 —— 拉取新邮件并归档
列表 —— 最近邮件与草稿
拟稿 <message-id 或 最新> —— 生成回复草稿
草稿 <id> —— 查看草稿全文
批准 <id> —— 审批锁定草稿
发送 <id> —— 发送已审批草稿（校验哈希）
驳回 <id> —— 丢弃草稿
面板 —— 获取手机网页面板链接
门户登录 —— 获取一次性协助登录链接（10 分钟有效）
门户状态 —— 检查门户会话是否有效
通知 [部门] —— 最新学校/部门通知
通知搜索 <关键词> —— 按关键词搜学校通知
通知详情 <编号> [部门] —— 查看通知全文
待办 —— 门户待办事项
门户总览 —— 账户余额/未读消息等个人信息
流程 —— 查看自动化流程状态
运行流程 <名称> —— 立即执行（通知守望 / 每日摘要）
审计 —— 最近命令审计日志（时间/来源/内容/结果）"""


def _conn(cfg):
    return db.connect(cfg["storage"]["db_path"])


EVENT_MAX_AGE = 600


def _event_guard(conn, event_id: str, create_time_ms=None) -> str | None:
    """事件去重 + 时效检查，返回跳过原因（None=放行）。

    飞书长连接在 ACK 丢失/超时后会重投旧事件（SDK 在处理器执行完才回 ACK，
    LLM 慢调用期间连接可能被 NAT 掐断），旧命令绝不能被二次执行。
    """
    if event_id:
        if conn.execute("SELECT 1 FROM events_seen WHERE event_id=?", (event_id,)).fetchone():
            return "duplicate_event"
        with db.transaction(conn):
            conn.execute("INSERT INTO events_seen (event_id) VALUES (?)", (event_id,))
            conn.execute("DELETE FROM events_seen WHERE seen_at < datetime('now', '-1 day')")
    if create_time_ms:
        age = time.time() - int(create_time_ms) / 1000
        if age > EVENT_MAX_AGE:
            return f"stale_event({int(age)}s)"
    return None


def _password(cfg, mb):
    pw = os.environ.get(mb["password_env"], "")
    if not pw:
        raise ValueError(f"环境变量 {mb['password_env']} 未设置")
    return pw


def handle_command(text: str, cfg: dict) -> dict:
    """纯逻辑命令分发，返回 {'text': ...} 或 {'card': (draft_id, body, status)}。便于测试。"""
    parts = text.strip().split(maxsplit=1)
    cmd = parts[0] if parts else ""
    arg = parts[1].strip() if len(parts) > 1 else ""
    mb = cfg["mail"]["mailboxes"][0]
    conn = _conn(cfg)
    try:
        if cmd in ("帮助", "help", "?", "？"):
            return {"text": HELP}
        if cmd == "同步":
            stats = sync.sync_mailbox(conn, mb, _password(cfg, mb), Path(cfg["kb"]["root"]))
            return {"text": f"同步完成：归档 {stats['archived']}，重复 {stats['duplicate']}，已处理 {stats['seen']}"}
        if cmd == "列表":
            lines = ["最近邮件："]
            for r in conn.execute("SELECT subject, status, message_id FROM mail_seen ORDER BY seen_at DESC LIMIT 8"):
                lines.append(f"[{r['status']}] {r['subject']}\n  {r['message_id']}")
            lines.append("草稿：")
            for r in conn.execute("SELECT id, status, subject FROM drafts ORDER BY id DESC LIMIT 8"):
                lines.append(f"#{r['id']} [{r['status']}] {r['subject']}")
            return {"text": "\n".join(lines)}
        if cmd == "拟稿":
            if mb["receive_only"]:
                return {"text": f"邮箱 {mb['name']} 已关闭回复功能"}
            if arg == "最新":
                row = conn.execute("SELECT message_id FROM mail_seen WHERE status='archived' ORDER BY seen_at DESC LIMIT 1").fetchone()
                if row is None:
                    return {"text": "还没有已归档邮件，先发送 同步"}
                arg = row["message_id"]
            draft_id = drafts.create_draft(conn, cfg, mb["name"], arg, Path(cfg["storage"]["drafts_dir"]))
            return _draft_card(conn, draft_id)
        if cmd == "草稿":
            row = conn.execute("SELECT * FROM drafts WHERE id=?", (arg,)).fetchone()
            if row is None:
                return {"text": f"草稿 #{arg} 不存在"}
            return {"text": Path(row["file_path"]).read_text(encoding="utf-8")}
        if cmd == "批准":
            drafts.approve(conn, int(arg))
            return _send_confirm_card(conn, int(arg))
        if cmd == "发送":
            draft_id = int(arg)
            row = conn.execute("SELECT status FROM drafts WHERE id=?", (draft_id,)).fetchone()
            if row is None or row["status"] != "approved":
                return {"text": f"操作失败：草稿 {draft_id} 未审批，拒绝发送"}
            msg_id = drafts.send_draft(conn, mb, _password(cfg, mb), draft_id)
            return {"text": f"草稿 #{arg} 已发送：{msg_id}"}
        if cmd == "驳回":
            drafts.reject(conn, int(arg))
            return {"text": f"草稿 #{arg} 已驳回"}
        if cmd == "面板":
            token = os.environ.get(cfg["web"].get("token_env", ""), "")
            if not token:
                return {"text": "面板未配置（PANEL_TOKEN 缺失）"}
            return {"text": f"手机面板（内网打开）：\n{cfg['web']['base_url']}/t/{token}/"}
        if cmd == "门户登录":
            from portal.auth import new_login_request
            from portal.site import load_site

            site = load_site(cfg)
            _, link = new_login_request(cfg)
            account = site.get("account_label", "账号")
            return {"text": f"请在 10 分钟内打开链接，输入{account}和密码完成登录（{site.get('otp_label', '动态验证码')}仅在服务器要求时补填）：\n{link}\n密码与验证码不会保存，成功后只保留会话 Cookie。"}
        if cmd == "门户状态":
            from portal.auth import PortalAuth, cookie_path
            from portal.site import load_site

            pa = PortalAuth(cookie_path(cfg), load_site(cfg))
            if not pa.cookie_file.exists():
                return {"text": "尚未登录过门户，请发送 门户登录"}
            ok = pa.check_session()
            return {"text": "门户会话有效" if ok else "门户会话已失效，请发送 门户登录 重新协助登录"}
        if cmd == "审计":
            return {"text": audit.format_recent(conn)}
        if cmd == "流程":
            from flows import runner

            return {"text": runner.status_text(cfg, conn)}
        if cmd == "运行流程":
            from flows import runner

            if not arg:
                return {"text": "用法：运行流程 <通知守望|每日摘要>"}
            return {"text": runner.run_flow(arg, cfg, conn, force=True)}
        if cmd in ("通知", "通知搜索", "通知详情", "待办", "门户总览"):
            from portal import query

            try:
                client = query.PortalClient(cfg)
                if cmd == "通知":
                    kind = "部门" if arg == "部门" else "学校"
                    return {"text": f"最新{kind}通知：\n{query.format_notices(client.recent_notices(kind))}"}
                if cmd == "通知搜索":
                    if not arg:
                        return {"text": "用法：通知搜索 <关键词>"}
                    return {"text": f"搜索「{arg}」：\n{query.format_notices(client.search_notices(arg))}"}
                if cmd == "通知详情":
                    parts = arg.split()
                    if not parts:
                        return {"text": "用法：通知详情 <编号> [部门]"}
                    kind = "部门" if len(parts) > 1 and parts[1] == "部门" else "学校"
                    d = client.notice_detail(parts[0], kind)
                    return {"text": f"{d['title']}\n{d['unit']} · {d['date']}\n\n{d['text'][:3000]}"}
                if cmd == "待办":
                    return {"text": query.format_todo(client.todo_list())}
                return {"text": query.format_overview(client.overview(), client.site)}
            except query.SessionExpired as e:
                return {"text": str(e)}
        return {"text": f"未识别命令：{cmd}\n\n{HELP}"}
    except (ValueError, RuntimeError, OSError) as e:
        return {"text": f"操作失败：{e}"}
    finally:
        conn.close()


def _draft_card(conn, draft_id: int) -> dict:
    row = conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
    body = Path(row["file_path"]).read_text(encoding="utf-8")
    return {"card": (draft_id, f"草稿 #{draft_id}（待审批）\n\n{body}", "pending")}


def _send_confirm_card(conn, draft_id: int) -> dict:
    row = conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
    body = Path(row["file_path"]).read_text(encoding="utf-8")
    return {"card": (draft_id, f"草稿 #{draft_id} 已审批锁定，确认后发送：\n\n{body}", "approved")}


def build_card(draft_id: int, text: str, status: str) -> dict:
    buttons = []
    if status == "pending":
        buttons = [
            {"text": "批准", "action": "approve", "type": "primary"},
            {"text": "驳回", "action": "reject", "type": "danger"},
        ]
    elif status == "approved":
        buttons = [
            {"text": "确认发送", "action": "send", "type": "primary"},
            {"text": "驳回", "action": "reject", "type": "danger"},
        ]
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": f"邮件草稿 #{draft_id}"}, "template": "blue"},
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": text[:2500]}},
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": b["text"]},
                        "type": b["type"],
                        "value": {"action": b["action"], "draft_id": str(draft_id)},
                    }
                    for b in buttons
                ],
            },
        ],
    }


def send_text(cfg: dict, chat_id: str, text: str) -> None:
    """供通知脚本复用：向指定会话发文本。"""
    fc = cfg["feishu"]
    client = (
        lark.Client.builder().app_id(fc["app_id"]).app_secret(os.environ[fc["app_secret_env"]])
        .log_level(lark.LogLevel.WARNING).build()
    )
    req = (
        CreateMessageRequest.builder().receive_id_type("chat_id")
        .request_body(CreateMessageRequestBody.builder().receive_id(chat_id).msg_type("text")
                      .content(json.dumps({"text": text}, ensure_ascii=False)).build())
        .build()
    )
    resp = client.im.v1.message.create(req)
    if not resp.success():
        log.error("通知发送失败: %s %s", resp.code, resp.msg)


class FeishuChannel:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        fc = cfg["feishu"]
        self.allowed = set(fc.get("allowed_open_ids") or [])
        self.client = (
            lark.Client.builder().app_id(fc["app_id"]).app_secret(os.environ[fc["app_secret_env"]])
            .log_level(lark.LogLevel.WARNING).build()
        )
        handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self._on_message)
            .register_p2_card_action_trigger(self._on_card)
            .build()
        )
        self.ws = lark.ws.Client(fc["app_id"], os.environ[fc["app_secret_env"]], event_handler=handler, log_level=lark.LogLevel.WARNING)

    def _send(self, chat_id: str, reply: dict) -> None:
        if "card" in reply:
            draft_id, text, status = reply["card"]
            msg_type, content = "interactive", json.dumps(build_card(draft_id, text, status), ensure_ascii=False)
        else:
            msg_type, content = "text", json.dumps({"text": reply["text"]}, ensure_ascii=False)
        req = (
            CreateMessageRequest.builder().receive_id_type("chat_id")
            .request_body(CreateMessageRequestBody.builder().receive_id(chat_id).msg_type(msg_type).content(content).build())
            .build()
        )
        resp = self.client.im.v1.message.create(req)
        if not resp.success():
            log.error("发送失败: %s %s", resp.code, resp.msg)

    def _on_message(self, data: P2ImMessageReceiveV1) -> None:
        event = data.event
        if event.message.chat_type != "p2p":
            return
        open_id = event.sender.sender_id.open_id
        if not self.allowed:
            self._send(event.message.chat_id, {"text": f"首次使用：请把下面这行发给管理员，将你加入白名单后机器人才能执行命令。\nopen_id: {open_id}"})
            return
        if open_id not in self.allowed:
            self._send(event.message.chat_id, {"text": "你没有操作权限"})
            return
        text = (
            json.loads(event.message.content).get("text", "").strip()
            if event.message.message_type == "text"
            else f"<{event.message.message_type}>"
        )
        with db.connection(self.cfg["storage"]["db_path"]) as conn:
            with db.transaction(conn):
                conn.execute("INSERT OR REPLACE INTO kv (key, value) VALUES ('owner_chat_id', ?)", (event.message.chat_id,))
            skip = _event_guard(conn, getattr(getattr(data, "header", None), "event_id", ""), event.message.create_time)
            if skip:
                audit.log(conn, "feishu", open_id, text, f"skipped: {skip}")
        if skip:
            return
        if event.message.message_type != "text":
            self._send(event.message.chat_id, {"text": "目前只支持文本命令，发送 帮助 查看"})
            return
        reply = handle_command(text, self.cfg)
        with db.connection(self.cfg["storage"]["db_path"]) as conn:
            audit.log(conn, "feishu", open_id, text, audit.reply_status(reply))
        self._send(event.message.chat_id, reply)

    def _on_card(self, data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
        event = data.event
        open_id = event.operator.open_id
        if open_id not in self.allowed:
            return P2CardActionTriggerResponse({"toast": {"type": "error", "content": "无权限"}})
        value = event.action.value or {}
        action, draft_id = value.get("action"), value.get("draft_id", "")
        with db.connection(self.cfg["storage"]["db_path"]) as conn:
            skip = _event_guard(conn, getattr(getattr(data, "header", None), "event_id", ""))
            if skip:
                audit.log(conn, "card", open_id, f"{action} {draft_id}", f"skipped: {skip}")
        if skip:
            return P2CardActionTriggerResponse({"toast": {"type": "info", "content": "重复事件已忽略"}})
        cmd = {"approve": "批准", "reject": "驳回", "send": "发送"}.get(action, "")
        reply = handle_command(f"{cmd} {draft_id}", self.cfg)
        with db.connection(self.cfg["storage"]["db_path"]) as conn:
            audit.log(conn, "card", open_id, f"{cmd} {draft_id}", audit.reply_status(reply))
        chat_id = getattr(event.context, "open_chat_id", None)
        if chat_id:
            self._send(chat_id, reply)
        return P2CardActionTriggerResponse({"toast": {"type": "success", "content": "已处理"}})

    def start(self) -> None:
        log.info("飞书长连接启动")
        self.ws.start()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    FeishuChannel(load_config()).start()


if __name__ == "__main__":
    main()
