"""Campus portal authentication: SSO OAuth with optional OTP + VPN session.

The concrete flow comes from the site profile (portal/site.example.yaml,
overridden by the git-ignored portal/site.local.yaml):
1. open the SSO entry page to establish a session
2. fetch a public key and encrypt the password
3. POST the login form for each configured app; if the server asks for an
   OTP, raise NeedOtp and resume later without re-entering the password
4. follow each app's callback and persist only the session cookies

Passwords and OTPs live only in memory; cookies are persisted with 0600.
"""

import base64
import http.cookiejar
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import rsa

from core import db
from portal.site import load_site


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class LoginError(Exception):
    def __init__(self, msg: str, code: str = "", need_captcha: bool = False):
        super().__init__(msg)
        self.code = code
        self.need_captcha = need_captcha


class NeedOtp(Exception):
    """服务器要求动态验证码。携带登录中间态，供补填后继续（密码不落盘）。"""

    def __init__(self, state: dict):
        super().__init__("需要动态验证码")
        self.state = state


class PortalAuth:
    def __init__(self, cookie_file: str | Path, site: dict | None = None):
        self.site = site or load_site()
        self.auth = self.site["auth"]
        self.cookie_file = Path(cookie_file)
        self.jar = http.cookiejar.MozillaCookieJar(str(self.cookie_file))
        if self.cookie_file.exists():
            self.jar.load(ignore_discard=True, ignore_expires=True)
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    @property
    def account_label(self) -> str:
        return self.site.get("account_label", "账号")

    @property
    def otp_label(self) -> str:
        return self.site.get("otp_label", "动态验证码")

    def _open(self, url: str, data: dict | None = None, timeout: int = 30) -> tuple[str, bytes]:
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        with self.opener.open(url, body, timeout=timeout) as resp:
            return resp.geturl(), resp.read()

    def save_cookies(self) -> None:
        self.cookie_file.parent.mkdir(parents=True, exist_ok=True)
        self.jar.save(ignore_discard=True, ignore_expires=True)
        self.cookie_file.chmod(0o600)

    def check_session(self, portal_url: str | None = None) -> bool:
        """访问门户，落在登录标记页即会话失效。"""
        url = portal_url or self.site.get("session_check_url") or self.auth["sso_base"]
        final, _ = self._open(url)
        markers = self.site.get("session_invalid_markers") or []
        return not any(marker in final for marker in markers)

    def fetch_public_key(self) -> tuple[rsa.PublicKey, str]:
        resp = self.auth["response"]
        _, raw = self._open(f"{self.auth['sso_base']}{self.auth['public_key_path']}")
        data = json.loads(raw)
        if not data.get(resp["success"]):
            raise LoginError("获取公钥失败")
        # 公钥可能以 X.509（BEGIN PUBLIC KEY）或 PKCS#1（BEGIN RSA PUBLIC KEY）返回
        pem = data[resp["key"]].encode()
        try:
            key = rsa.PublicKey.load_pkcs1_openssl_pem(pem)
        except ValueError:
            key = rsa.PublicKey.load_pkcs1(pem)
        return key, str(data.get(resp["key_version"], ""))

    def _redirect_location(self, url: str) -> str:
        """GET 但不跟随重定向，返回 Location（无重定向返回空串）。"""
        opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPCookieProcessor(self.jar))
        try:
            with opener.open(url, timeout=30) as resp:
                return ""
        except urllib.error.HTTPError as e:
            return e.headers.get("Location", "") if e.code in (301, 302, 303, 307, 308) else ""

    def _app(self, key: str) -> dict:
        for app in self.auth["apps"]:
            if app["key"] == key:
                return app
        raise KeyError(f"site profile missing app: {key}")

    def _oauth_page_url(self, app: dict) -> str:
        params = self.auth["oauth_entry_params"]
        query = urllib.parse.urlencode({
            params["app_id"]: app["app_id"],
            params["app_name"]: app["app_name"],
            params["redirect_url"]: app["redirect_url"],
        })
        return f"{self.auth['sso_base']}{self.auth['oauth_entry_path']}?{query}"

    def _silent_token(self, app: dict) -> str | None:
        """已有 SSO 全局会话时，oauth 入口会 302 到 回调?token=...；否则返回 None。"""
        loc = self._redirect_location(self._oauth_page_url(app))
        token_param = self.auth.get("token_param", "token")
        if f"{token_param}=" not in loc:
            return None
        query = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
        return query[token_param][0]

    def _oauth_app(self, app: dict, state: dict, otp: str) -> str:
        """为单个应用走登录接口，返回回调 URL。要求验证码时抛 NeedOtp。"""
        fields = self.auth["form_fields"]
        resp = self.auth["response"]
        payload = {
            fields["app_id"]: app["app_id"],
            fields["username"]: state["username"],
            fields["password"]: state["encrypted"],
            fields["key_version"]: state["version"],
            fields["captcha"]: state["captcha"],
            fields["sms"]: "",
            fields["otp"]: otp,
            fields["redirect_url"]: app["redirect_url"],
        }
        if fields.get("remember_device"):
            payload[fields["remember_device"]] = self.auth["remember_device_value"]
        _, raw = self._open(f"{self.auth['sso_base']}{self.auth['login_path']}", payload)
        data = json.loads(raw)
        if not data.get(resp["success"]):
            err = data.get(resp["error"]) or {}
            msg, code = err.get(resp["error_message"], "登录失败"), err.get(resp["error_code"], "")
            # 未带验证码被要求补填，或验证码过期/被拒：都只需补验证码，无需重输密码
            if code in self.auth.get("otp_required_codes", []) or any(
                marker in msg for marker in self.auth.get("otp_required_messages", [])
            ):
                raise NeedOtp(state)
            raise LoginError(msg, code, bool(data.get(resp["captcha_required"])))
        sep = "&" if "?" in app["redirect_url"] else "?"
        token_param = self.auth.get("token_param", "token")
        return f"{app['redirect_url']}{sep}_rand={time.time()}&{token_param}={data[resp['token']]}"

    def login(self, username: str, password: str, otp: str = "", captcha: str = "") -> None:
        """协助登录：按站点档案依次授权各个应用。

        验证码按需：先不带验证码尝试，服务器要求时抛 NeedOtp，由渠道向用户
        索取后调 resume_login 继续。密码/验证码只在内存中。
        """
        self._open(self._oauth_page_url(self._app(self.auth["entry_app"])))  # 建立 SSO 会话
        pubkey, version = self.fetch_public_key()
        state = {
            "username": username,
            "encrypted": base64.b64encode(rsa.encrypt(password.encode(), pubkey)).decode(),
            "version": version, "captcha": captcha, "done": [],
        }
        self._login_apps(state, otp)

    def resume_login(self, state: dict, otp: str) -> None:
        """NeedOtp 后用户提供了验证码，继续完成剩余应用的授权。"""
        self._login_apps(state, otp)

    def _login_apps(self, state: dict, otp: str) -> None:
        for app in self.auth["apps"]:
            if app["key"] in state["done"]:
                continue
            callback = self._oauth_app(app, state, otp)
            # 回调地址可按站点档案做一次前缀改写
            rewrite_from = app.get("rewrite_from")
            if rewrite_from:
                callback = callback.replace(rewrite_from, app["rewrite_to"], 1)
            self._open(callback)
            state["done"].append(app["key"])

    def ensure_portal(self) -> bool:
        """SSO 会话仍有效时，为续期应用静默换 token（免凭据续期）。"""
        app = self._app(self.auth["renew_app"])
        token = self._silent_token(app)
        if not token:
            return False
        token_param = self.auth.get("token_param", "token")
        url = f"{app['redirect_url']}?_rand={time.time()}&{token_param}={token}"
        rewrite_from = app.get("rewrite_from")
        if rewrite_from:
            url = url.replace(rewrite_from, app["rewrite_to"], 1)
        self._open(url)
        return True

    def captcha_url(self) -> str:
        return f"{self.auth['sso_base']}{self.auth['captcha_path']}"


def cookie_path(cfg: dict) -> Path:
    return Path(cfg["storage"]["db_path"]).parent / "portal_cookies.txt"


def new_login_request(cfg: dict) -> tuple[str, str]:
    """生成一次性协助登录请求，返回 (nonce, 登录页链接)。"""
    nonce = secrets.token_urlsafe(16)
    with db.connection(cfg["storage"]["db_path"]) as conn:
        with db.transaction(conn):
            for k, v in conn.execute("SELECT key, value FROM kv WHERE key LIKE 'portal_login:%'").fetchall():
                ts = float(v[5:] if v.startswith("done:") else v)
                ttl = 3600 if v.startswith("done:") else 600
                if time.time() - ts > ttl:
                    conn.execute("DELETE FROM kv WHERE key=?", (k,))
            conn.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (f"portal_login:{nonce}", str(time.time())))
    token = os.environ.get(cfg["web"]["token_env"], "")
    link = f"{cfg['web']['base_url']}/t/{token}/portal-login?nonce={nonce}"
    return nonce, link


def login_request_status(cfg: dict, nonce: str) -> str:
    """valid=可登录（10 分钟）；done=已登录成功（1 小时内重复访问显示成功页）；invalid=无效。"""
    with db.connection(cfg["storage"]["db_path"]) as conn:
        row = conn.execute("SELECT value FROM kv WHERE key=?", (f"portal_login:{nonce}",)).fetchone()
    if not row:
        return "invalid"
    v = row[0]
    if v.startswith("done:"):
        return "done" if time.time() - float(v[5:]) < 3600 else "invalid"
    return "valid" if time.time() - float(v) < 600 else "invalid"


def check_login_request(cfg: dict, nonce: str) -> bool:
    return login_request_status(cfg, nonce) == "valid"


def consume_login_request(cfg: dict, nonce: str) -> None:
    """登录成功后标记完成（保留 1 小时，重复提交/刷新显示成功页而非报错）。"""
    with db.connection(cfg["storage"]["db_path"]) as conn:
        with db.transaction(conn):
            conn.execute("UPDATE kv SET value=? WHERE key=?", (f"done:{time.time()}", f"portal_login:{nonce}"))
