import json
import time
from pathlib import Path

import pytest
import rsa

from channels import web
from channels.web import route
from core import db
from portal import auth


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch):
    db.connect(tmp_path / "state.db").close()
    monkeypatch.setenv("PANEL_TOKEN", "tok")
    return {
        "storage": {"db_path": str(tmp_path / "state.db")},
        "portal": {"base_url": "https://portal.example.edu", "username": "2200000000"},
        "web": {"port": 8080, "base_url": "http://vps:8080", "token_env": "PANEL_TOKEN"},
        "mail": {"mailboxes": [{"name": "stu", "password_env": "X"}]},
    }


def test_nonce_lifecycle(cfg):
    nonce, link = auth.new_login_request(cfg)
    assert f"portal-login?nonce={nonce}" in link and "/t/tok/" in link
    assert auth.check_login_request(cfg, nonce)
    assert auth.check_login_request(cfg, nonce)  # 校验不销毁，失败可重试
    auth.consume_login_request(cfg, nonce)
    assert not auth.check_login_request(cfg, nonce)
    assert auth.login_request_status(cfg, nonce) == "done"  # 完成后保留，供幂等成功页


def test_nonce_expiry(cfg):
    nonce, _ = auth.new_login_request(cfg)
    conn = db.connect(cfg["storage"]["db_path"])
    conn.execute("UPDATE kv SET value=? WHERE key=?", (str(time.time() - 601), f"portal_login:{nonce}"))
    conn.commit()
    conn.close()
    assert not auth.check_login_request(cfg, nonce)


def _fake_sso(monkeypatch, respond):
    """模拟 SSO：respond(app_id, otp) 返回登录接口的响应 dict。"""
    pub, priv = rsa.newkeys(512)
    captured = {"calls": [], "callbacks": []}

    def fake_open(self, url, data=None, timeout=30):
        if "public-key" in url:
            return url, json.dumps({"success": True, "key": pub.save_pkcs1("PEM").decode(), "version": "v1"}).encode()
        if "/sso/login" in url:
            captured["calls"].append((data["appId"], data["otp"]))
            captured["last_data"] = data
            return url, json.dumps(respond(data["appId"], data["otp"])).encode()
        if "authorize" not in url and "callback" in url:
            captured["callbacks"].append(url)
        return url, b"<html>ok</html>"

    monkeypatch.setattr(auth.PortalAuth, "_open", fake_open)
    return captured, priv


def test_login_protocol_no_otp_needed(cfg, monkeypatch, tmp_path):
    # 免验证码场景：两个应用都直接发 token
    captured, priv = _fake_sso(monkeypatch, lambda app, otp: {"success": True, "token": f"T-{app}"})
    pa = auth.PortalAuth(tmp_path / "cookies.txt")
    pa.login("2200000000", "secret-pass")
    assert captured["calls"] == [("vpn", ""), ("portal", "")]
    import base64

    assert rsa.decrypt(base64.b64decode(captured["last_data"]["password"]), priv) == b"secret-pass"
    assert captured["last_data"]["redirectUrl"] == "https://portal.example.edu/sso/callback"
    assert any("token=T-vpn" in u and u.startswith("https://vpn.example.edu/auth/callback") for u in captured["callbacks"])
    # 回调地址按档案前缀改写后再访问
    assert any("token=T-portal" in u and u.startswith("https://portal.vpn.example.edu/sso/callback") for u in captured["callbacks"])
    pa.save_cookies()
    assert (tmp_path / "cookies.txt").exists()


def test_login_need_otp_then_resume(cfg, monkeypatch, tmp_path):
    def respond(app, otp):
        if not otp:
            return {"success": False, "errors": {"msg": "请输入动态验证码", "code": "OTP_REQUIRED"}}
        return {"success": True, "token": f"T-{app}"}

    captured, _ = _fake_sso(monkeypatch, respond)
    pa = auth.PortalAuth(tmp_path / "cookies.txt")
    with pytest.raises(auth.NeedOtp) as ei:
        pa.login("u", "p")
    state = ei.value.state
    assert state["username"] == "u" and state["done"] == []
    pa.resume_login(state, "123456")
    # 已完成的应不重复授权；两个应用都带验证码完成
    assert captured["calls"] == [("vpn", ""), ("vpn", "123456"), ("portal", "123456")]
    assert len(captured["callbacks"]) == 2


def test_login_otp_rejected_asks_again(cfg, monkeypatch, tmp_path):
    # 验证码过期/被拒：只需重补验证码，不重输密码
    captured, _ = _fake_sso(monkeypatch, lambda app, otp: {"success": False, "errors": {"msg": "动态验证码错误或已过期", "code": "OTP_REQUIRED"}})
    pa = auth.PortalAuth(tmp_path / "cookies.txt")
    with pytest.raises(auth.NeedOtp):
        pa.login("u", "p", "999999")


def test_login_error_with_captcha(cfg, monkeypatch, tmp_path):
    _fake_sso(monkeypatch, lambda app, otp: {"success": False, "errors": {"msg": "需要验证码", "code": "CAPTCHA_REQUIRED"}, "needCaptcha": True})
    pa = auth.PortalAuth(tmp_path / "cookies.txt")
    with pytest.raises(auth.LoginError) as ei:
        pa.login("u", "p")
    assert ei.value.code == "CAPTCHA_REQUIRED" and ei.value.need_captcha


def test_login_page_requires_valid_nonce(cfg):
    resp = route("GET", "portal-login", {"nonce": "bogus"}, cfg)
    assert "链接无效" in resp.body
    nonce, _ = auth.new_login_request(cfg)
    resp = route("GET", "portal-login", {"nonce": nonce}, cfg)
    assert resp.status == 200 and "动态验证码" in resp.body and 'value="2200000000"' in resp.body


def test_login_post_success_consumes_nonce(cfg, monkeypatch):
    nonce, _ = auth.new_login_request(cfg)
    saved, notified = [], []
    monkeypatch.setattr(auth.PortalAuth, "login", lambda self, *a, **k: None)
    monkeypatch.setattr(auth.PortalAuth, "save_cookies", lambda self: saved.append(True))
    monkeypatch.setattr(web, "_notify", lambda c, t: notified.append(t))
    resp = route("POST", "portal-login", {"nonce": nonce, "username": "u", "password": "p", "otp": "123456"}, cfg)
    # 303 跳转：刷新只重发 GET，不会重复提交登录
    assert resp.status == 303 and resp.headers["Location"] == f"portal-login?nonce={nonce}"
    assert saved and notified
    assert not auth.check_login_request(cfg, nonce)  # 一次性：成功即不可再登录
    resp = route("GET", "portal-login", {"nonce": nonce}, cfg)
    assert "登录成功" in resp.body
    # 回归：重复 POST（双击/刷新重发）幂等返回成功页，不再报"链接无效"，不重复通知
    resp = route("POST", "portal-login", {"nonce": nonce, "username": "u", "password": "p", "otp": "123456"}, cfg)
    assert resp.status == 200 and "登录成功" in resp.body
    assert len(notified) == 1


def test_login_post_captcha_retry(cfg, monkeypatch):
    nonce, _ = auth.new_login_request(cfg)

    def fail(self, *a, **k):
        raise auth.LoginError("需要验证码", "CAPTCHA_REQUIRED", need_captcha=True)

    monkeypatch.setattr(auth.PortalAuth, "login", fail)
    resp = route("POST", "portal-login", {"nonce": nonce, "username": "u", "password": "secret", "otp": "1"}, cfg)
    assert "portal-captcha?attempt=" in resp.body
    assert "secret" not in resp.body  # 密码不回显
    assert auth.check_login_request(cfg, nonce)  # 失败不销毁，可重试
    attempt = resp.body.split("portal-captcha?attempt=")[1].split('"')[0]
    monkeypatch.setattr(auth.PortalAuth, "_open", lambda self, url, data=None, timeout=30: (url, b"\xff\xd8img"))
    resp = route("GET", "portal-captcha", {"attempt": attempt}, cfg)
    assert resp.raw == b"\xff\xd8img" and resp.content_type == "image/jpeg"
    assert route("GET", "portal-captcha", {"attempt": "bogus"}, cfg).status == 404


def test_login_post_otp_two_stage(cfg, monkeypatch):
    nonce, _ = auth.new_login_request(cfg)
    resumed = []

    def need_otp(self, username, password, otp="", captcha=""):
        raise auth.NeedOtp({"username": username, "encrypted": "x", "version": "v1", "captcha": "", "done": []})

    monkeypatch.setattr(auth.PortalAuth, "login", need_otp)
    monkeypatch.setattr(auth.PortalAuth, "resume_login", lambda self, state, otp: resumed.append(otp))
    monkeypatch.setattr(auth.PortalAuth, "save_cookies", lambda self: None)
    monkeypatch.setattr(web, "_notify", lambda c, t: None)
    resp = route("POST", "portal-login", {"nonce": nonce, "username": "u", "password": "secret"}, cfg)
    # 第二步只要验证码：无密码输入框，密码不回显
    assert "无需重输密码" in resp.body and 'name="password"' not in resp.body and "secret" not in resp.body
    attempt = resp.body.split('name="attempt" value="')[1].split('"')[0]
    resp = route("POST", "portal-login", {"nonce": nonce, "attempt": attempt, "otp": "123456"}, cfg)
    assert resp.status == 303 and resumed == ["123456"]


def test_feishu_portal_commands(cfg, monkeypatch):
    from channels.feishu import handle_command

    reply = handle_command("门户登录", cfg)
    assert "portal-login?nonce=" in reply["text"]
    reply = handle_command("门户状态", cfg)
    assert "尚未登录" in reply["text"]