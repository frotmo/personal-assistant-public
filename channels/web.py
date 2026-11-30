"""移动网页面板：草稿查看/编辑/审批/发送。标准库 http.server 实现，零框架依赖。

安全：所有路径必须带随机 token 前缀 /t/<token>/（飞书发送 面板 命令获取链接）。
v1 走内网 HTTP，token 防外人访问；公网暴露前必须升级 HTTPS。
"""

import html
import hmac
import os
import secrets
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from core import audit, db
from core.config import load_config
from mail import drafts
from portal import auth
from portal.site import load_site


@dataclass
class Response:
    status: int = 200
    body: str = ""
    content_type: str = "text/html; charset=utf-8"
    headers: dict = field(default_factory=dict)
    raw: bytes = b""


# 登录中间态：attempt_id → (PortalAuth, 创建时间, NeedOtp state 或 None)。
# 验证码须同一 SSO 会话；二次验证续接时密码只在内存中间态里，不落盘。
_pending: dict[str, tuple[auth.PortalAuth, float, dict | None]] = {}


def _page(title: str, inner: str) -> str:
    return f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><style>
body{{font-family:system-ui,sans-serif;margin:0;padding:16px;background:#f5f6f7;color:#222}}
.card{{background:#fff;border-radius:10px;padding:16px;margin-bottom:12px}}
textarea{{width:100%;min-height:300px;font-size:14px;box-sizing:border-box}}
button{{padding:10px 18px;margin:8px 8px 0 0;border:0;border-radius:8px;font-size:15px}}
.primary{{background:#3370ff;color:#fff}}.danger{{background:#f54a45;color:#fff}}
a{{color:#3370ff;text-decoration:none}}.muted{{color:#888;font-size:13px}}
</style></head><body>{inner}</body></html>"""


def _login_form(cfg: dict, nonce: str, error: str = "", attempt: str = "", username: str = "",
                otp_only: bool = False) -> Response:
    site = load_site(cfg)
    account_label = html.escape(site.get("account_label", "账号"))
    otp_label = html.escape(site.get("otp_label", "动态验证码"))
    otp_hint = html.escape(site.get("otp_hint", otp_label))
    username = username or cfg["portal"].get("username", "")
    captcha = ""
    if attempt and not otp_only:
        captcha = f"""<label>验证码</label><br>
<img src="portal-captcha?attempt={attempt}" alt="验证码" style="height:40px;vertical-align:middle">
<input name="captcha" autocomplete="off" style="width:120px"><br>"""
    note = f'<div class="card" style="color:#f54a45">{html.escape(error)}</div>' if error else ""
    if otp_only:
        fields = f"""<p>账号密码已验证，服务器要求{otp_label}。请输入{otp_label}完成登录（无需重输密码）。</p>
<label>{otp_label}</label><br><input name="otp" inputmode="numeric" autocomplete="off" autofocus style="width:100%"><br>"""
    else:
        fields = f"""<label>{account_label}</label><br><input name="username" value="{html.escape(username)}" style="width:100%"><br>
<label>密码</label><br><input name="password" type="password" autocomplete="off" style="width:100%"><br>
<label>{otp_hint}</label><br><input name="otp" inputmode="numeric" autocomplete="off" style="width:100%"><br>
{captcha}"""
    inner = f"""<h2>门户协助登录</h2>{note}
<form method="post" action="portal-login"><div class="card">
<input type="hidden" name="nonce" value="{html.escape(nonce)}">
<input type="hidden" name="attempt" value="{html.escape(attempt)}">
{fields}
<button class="primary" type="submit">登录</button>
<p class="muted">密码与二次验证码仅用于本次登录，不会保存到磁盘；成功后只保留会话 Cookie。</p>
</div></form>"""
    return Response(body=_page("门户协助登录", inner))


def _notify(cfg: dict, text: str) -> None:
    """尽力向飞书主人会话发通知，失败不影响登录结果。"""
    try:
        conn = db.connect(cfg["storage"]["db_path"])
        row = conn.execute("SELECT value FROM kv WHERE key='owner_chat_id'").fetchone()
        conn.close()
        if row:
            from channels.feishu import send_text

            send_text(cfg, row[0], text)
    except Exception:
        pass


def _login_success() -> Response:
    return Response(body=_page("登录成功", '<div class="card">门户登录成功，会话已建立。密码与验证码未保存。</div><a href="./">← 返回面板</a>'))


def _portal_routes(method: str, path: str, form: dict, cfg: dict) -> Response | None:
    if path == "portal-login" and method in ("GET", "POST"):
        nonce = form.get("nonce", "")
        status = auth.login_request_status(cfg, nonce)
        if status == "done":
            # 重复提交/刷新：登录已完成，幂等返回成功页
            return _login_success()
        if status == "invalid":
            return Response(body=_page("链接失效", '<div class="card">链接无效或已过期（10 分钟有效）。请在飞书重新发送「门户登录」。</div>'))
        if method == "GET":
            return _login_form(cfg, nonce)
        for k, (_, t, _s) in list(_pending.items()):
            if time.time() - t > 600:
                del _pending[k]
        attempt = form.get("attempt", "")
        entry = _pending.get(attempt)
        pa = entry[0] if entry else auth.PortalAuth(auth.cookie_path(cfg), load_site(cfg))
        username = form.get("username", "").strip()
        otp = form.get("otp", "").strip()
        audit_result = "error: 未完成"
        conn = db.connect(cfg["storage"]["db_path"])
        try:
            try:
                if entry and entry[2] is not None:
                    pa.resume_login(entry[2], otp)  # 二次验证续接：密码在内存中间态里
                else:
                    pa.login(username, form.get("password", ""), otp, form.get("captcha", "").strip())
            except auth.NeedOtp as e:
                audit_result = "need_otp"
                attempt = secrets.token_urlsafe(8)
                _pending[attempt] = (pa, time.time(), e.state)
                return _login_form(cfg, nonce, "", attempt, e.state["username"], otp_only=True)
            except auth.LoginError as e:
                if e.need_captcha:
                    audit_result = "need_captcha"
                    attempt = secrets.token_urlsafe(8)
                    _pending[attempt] = (pa, time.time(), None)
                    return _login_form(cfg, nonce, f"{e}，请输入验证码后重试", attempt, username)
                audit_result = f"error: {e}"
                return _login_form(cfg, nonce, str(e), "", username)
            except Exception as e:
                audit_result = f"error: {e}"
                return _login_form(cfg, nonce, f"网络或服务异常：{e}", "", username)
            pa.save_cookies()
            auth.consume_login_request(cfg, nonce)
            _pending.pop(attempt, None)
            _notify(cfg, "门户登录成功，会话已建立。可以发送「门户状态」随时检查。")
            audit_result = "ok"
            # 303 跳转：刷新页面只会重发 GET，不会重复提交登录
            return Response(303, "", headers={"Location": f"portal-login?nonce={nonce}"})
        finally:
            # 审计只记登录结果状态，不记密码/验证码
            audit.log(conn, "web", username or "panel", "portal-login", audit_result)
            conn.close()

    if path == "portal-captcha" and method == "GET":
        entry = _pending.get(form.get("attempt", ""))
        if entry is None:
            return Response(404, _page("404", "验证码会话不存在"))
        _, img = entry[0]._open(entry[0].captcha_url())
        return Response(content_type="image/jpeg", raw=img)
    return None


def _bjt(utc_str: str) -> str:
    """库里存的是 UTC，面板统一按北京时间展示。"""
    t = datetime.strptime(utc_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return t.astimezone(timezone(timedelta(hours=8))).strftime("%m-%d %H:%M")


def route(method: str, path: str, form: dict, cfg: dict) -> Response:
    """纯逻辑路由（token 校验在 HTTP 层）。path 形如 '' / 'draft/3' / 'draft/3/approve'。"""
    resp = _portal_routes(method, path, form, cfg)
    if resp is not None:
        return resp
    conn = db.connect(cfg["storage"]["db_path"])
    mb = cfg["mail"]["mailboxes"][0]
    try:
        if path == "" and method == "GET":
            history = form.get("history") == "1"
            if history:
                rows = conn.execute(
                    "SELECT id, status, subject, created_at FROM drafts WHERE status IN ('sent','rejected') ORDER BY id DESC LIMIT 30"
                ).fetchall()
                heading, empty, nav = "草稿历史", "暂无历史记录", '<a href="./">← 返回待处理</a>'
            else:
                rows = conn.execute(
                    "SELECT id, status, subject, created_at FROM drafts WHERE status IN ('pending','approved') ORDER BY id DESC LIMIT 30"
                ).fetchall()
                heading, empty, nav = "邮件草稿", "暂无待处理草稿", '<a href="?history=1">历史记录 →</a>'
            items = "".join(
                f'<div class="card"><a href="draft/{r["id"]}">#{r["id"]} {html.escape(r["subject"])}</a>'
                f'<div class="muted">{r["status"]} · {_bjt(r["created_at"])}</div></div>'
                for r in rows
            ) or f'<div class="card">{empty}</div>'
            return Response(body=_page(heading, f'<h2>{heading}</h2>{items}<div class="card">{nav}</div>'))

        parts = path.split("/")
        if len(parts) >= 2 and parts[0] == "draft":
            try:
                draft_id = int(parts[1])
            except ValueError:
                return Response(404, _page("404", "页面不存在"))
            row = conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
            if row is None:
                return Response(404, _page("404", "草稿不存在"))
            action = parts[2] if len(parts) > 2 else ""

            if method == "GET" and action == "":
                content = Path(row["file_path"]).read_text(encoding="utf-8")
                msg = form.get("_msg", "")
                buttons = ""
                if row["status"] in ("pending", "approved"):
                    buttons += f'<button class="primary" formaction="{draft_id}/approve" type="submit">保存并批准</button>'
                    buttons += f'<button class="danger" formaction="{draft_id}/reject" type="submit">驳回</button>'
                if row["status"] == "approved":
                    buttons += f'<button class="primary" formaction="{draft_id}/send" type="submit">确认发送</button>'
                note = f'<div class="card">{html.escape(msg)}</div>' if msg else ""
                inner = f"""<h2>草稿 #{draft_id} <span class="muted">{row["status"]}</span></h2>{note}
<form method="post"><div class="card">
<textarea name="content">{html.escape(content)}</textarea><div>{buttons}</div>
</div></form><a href="../">← 返回列表</a>"""
                return Response(body=_page(f"草稿 #{draft_id}", inner))

            if method == "POST":
                password = os.environ.get(mb["password_env"], "")
                try:
                    if action == "approve":
                        drafts.approve(conn, draft_id, form.get("content"))
                        msg = "已批准，内容已锁定。确认无误后点 确认发送。"
                    elif action == "reject":
                        drafts.reject(conn, draft_id)
                        msg = "已驳回"
                    elif action == "send":
                        if not password:
                            raise ValueError(f"环境变量 {mb['password_env']} 未设置")
                        drafts.send_draft(conn, mb, password, draft_id)
                        msg = "已发送"
                    else:
                        return Response(404, _page("404", "未知操作"))
                except ValueError as e:
                    msg = f"操作失败：{e}"
                audit.log(conn, "web", "panel", f"{action} #{draft_id}", "ok" if not msg.startswith("操作失败") else msg[:80])
                # POST 地址形如 /t/<token>/draft/<id>/<action>，../<id> 回到草稿页
                loc = f"../{draft_id}?_msg={urllib.parse.quote(msg)}"
                return Response(303, "", headers={"Location": loc})
        return Response(404, _page("404", "页面不存在"))
    finally:
        conn.close()


class PanelHandler(BaseHTTPRequestHandler):
    cfg: dict = {}
    token: str = ""

    def _dispatch(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        prefix = f"/t/{self.token}/"
        if not hmac.compare_digest(parsed.path[: len(prefix)], prefix):
            self.send_response(404)
            self.end_headers()
            return
        path = parsed.path[len(prefix):]
        form = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        if method == "POST":
            length = int(self.headers.get("Content-Length", 0))
            form.update({k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8")).items()})
        try:
            resp = route(method, path, form, self.cfg)
        except Exception as e:
            resp = Response(500, _page("错误", f"服务器内部错误：{html.escape(str(e))}"))
        self.send_response(resp.status)
        self.send_header("Content-Type", resp.content_type)
        for k, v in resp.headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(resp.raw if resp.raw else resp.body.encode("utf-8"))

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def log_message(self, fmt, *args):
        pass


def main() -> None:
    cfg = load_config()
    token = os.environ.get(cfg["web"]["token_env"], "")
    if not token:
        raise SystemExit(f"环境变量 {cfg['web']['token_env']} 未设置")
    PanelHandler.cfg = cfg
    PanelHandler.token = token
    server = ThreadingHTTPServer((cfg["web"]["host"], cfg["web"]["port"]), PanelHandler)
    print(f"面板启动: http://{cfg['web']['host']}:{cfg['web']['port']}/t/<token>/")
    server.serve_forever()


if __name__ == "__main__":
    main()