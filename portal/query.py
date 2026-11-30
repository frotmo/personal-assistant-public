"""Portal read-only queries: notices, todos, and account overview.

All functions are read-only. On 401, retry once with a silent session renewal;
if that still fails, raise SessionExpired so the channel can ask the user to
re-login — never enter credentials on the user's behalf.

Endpoint paths and response keys come from the site profile; the public code
only knows normalized shapes.
"""

import html as html_mod
import json
import re
import urllib.error
import urllib.parse

from portal.auth import PortalAuth, cookie_path
from portal.site import load_site


class SessionExpired(Exception):
    pass


def html_to_text(s: str) -> str:
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", s, flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html_mod.unescape(s)
    s = re.sub(r"[ \t\xa0]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n\n", s).strip()


class PortalClient:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.site = load_site(cfg)
        self.q = self.site["query"]
        self.auth = PortalAuth(cookie_path(cfg), self.site)

    def _json(self, path: str, params: dict | None = None) -> dict:
        url = f"{self.q['base_url'].rstrip('/')}/{path.lstrip('/')}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        try:
            _, raw = self.auth._open(url, {})
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise
            if not self.auth.ensure_portal():
                raise SessionExpired("门户会话已失效，请发送 门户登录 重新协助登录")
            _, raw = self.auth._open(url, {})
        data = json.loads(raw)
        if not data.get("success", True):
            raise RuntimeError(data.get("errors", {}).get("msg") or data.get("msg") or "门户接口返回失败")
        return data

    def _kind(self, kind: str) -> dict:
        kinds = self.q["notice_kinds"]
        return kinds.get(kind) or next(iter(kinds.values()))

    def _notices(self, rows: list[dict]) -> list[dict]:
        fields = self.q["notice_row_fields"]
        out = []
        for row in rows:
            item_id = row.get(fields["id"])
            if item_id in (None, "") and fields.get("id_fallback"):
                item_id = row.get(fields["id_fallback"])
            out.append({
                "id": str(item_id or ""),
                "title": row.get(fields["title"], ""),
                "unit": row.get(fields["unit"], ""),
                "time": str(row.get(fields["time"], ""))[:16],
            })
        return out

    def recent_notices(self, kind: str = "学校", num: int = 7) -> list[dict]:
        k = self._kind(kind)
        rows = self._json(k["recent_path"], {"num": num}).get(self.q["rows_key"]) or []
        return self._notices(rows)

    def search_notices(self, keyword: str, kind: str = "学校", limit: int = 10) -> list[dict]:
        k = self._kind(kind)
        rows = self._json(k["search_path"], {"start": 0, "limit": limit, "keyword": keyword}).get(self.q["rows_key"]) or []
        return self._notices(rows)

    def notice_detail(self, notice_id: str, kind: str = "学校") -> dict:
        k = self._kind(kind)
        notice = self._json(k["detail_path"], {"id": notice_id}).get(self.q["detail_key"]) or {}
        fields = self.q["notice_detail_fields"]
        return {
            "title": notice.get(fields["title"]) or notice.get(fields.get("fallback_title", ""), ""),
            "unit": notice.get(fields["unit"], ""),
            "date": notice.get(fields["date"], ""),
            "text": html_to_text(notice.get(fields["content"], "")),
        }

    def todo_list(self) -> list[dict]:
        rows = self._json(self.q["todo_path"]).get(self.q["rows_key"]) or []
        keys = self.q.get("todo_title_keys") or ["title"]
        out = []
        for row in rows:
            title = next((row[k] for k in keys if row.get(k)), None)
            out.append({"title": title or json.dumps(row, ensure_ascii=False)[:100]})
        return out

    def overview(self) -> dict:
        cfg = self.q["overview"]
        d = self._json(cfg["primary_path"])
        fallback = cfg.get("fallback_path")
        if fallback:
            try:
                msg = self._json(fallback)
                d.update({k: v for k, v in msg.items() if k != "success"})
            except RuntimeError:
                pass
        return d


def format_notices(rows: list[dict]) -> str:
    if not rows:
        return "暂无通知"
    return "\n".join(f"[{r['id']}] {r['title']}\n  {r['unit']} · {r['time']}" for r in rows)


def format_overview(d: dict, site: dict | None = None) -> str:
    site = site or load_site()
    overview = site["query"]["overview"]
    labels = overview["labels"]
    lines = [f"{label}：{d[key]}" for key, label in labels.items() if d.get(key) not in (None, "")]
    aggregate = overview.get("aggregate_keys") or []
    if aggregate and not any(d.get(k) for k in aggregate):
        lines.append("（汇总数据暂不可用：服务端接口可能故障）")
    return "\n".join(lines) or "门户未返回个人信息（可能接口权限不足）"


def format_todo(rows: list[dict]) -> str:
    if not rows:
        return "没有待办事项"
    return f"待办 {len(rows)} 项：\n" + "\n".join(r["title"] for r in rows)
