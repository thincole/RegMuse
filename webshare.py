"""Webshare.io API v2 client & dynamic sticky-session proxy template expander.

API Docs: https://apidocs.webshare.io/
Backbone proxy syntax (sticky residential session):
    http://{username}-{country_code}-{session_id}:{password}@p.webshare.io:80
Dynamic template supported by Reg Muse Acc:
    http://{username}-{cc}-{rand}:{password}@p.webshare.io:80
"""
from __future__ import annotations

import datetime
import re
import secrets
from urllib.parse import urlsplit

import requests

WEBSHARE_API_BASE = "https://proxy.webshare.io/api/v2"
DEFAULT_MUSE_COUNTRIES: tuple[str, ...] = (
    "ca",
    "jp",
    "tw",
    "hk",
    "au",
    "nz",
    "kr",
    "mx",
    "br",
    "us",
)

_PLACEHOLDER_RE = re.compile(r"\{(rand|session|cc|country)\}", flags=re.IGNORECASE)


class WebshareError(RuntimeError):
    """Loi khi goi Webshare REST API."""


def parse_countries(raw: str) -> tuple[str, ...]:
    items = [c.strip().lower() for c in re.split(r"[\s,;]+", raw or "") if c.strip()]
    clean = tuple(c for c in items if re.fullmatch(r"[a-z]{2}", c))
    return clean or DEFAULT_MUSE_COUNTRIES


def is_dynamic_proxy(raw: str) -> bool:
    return bool(_PLACEHOLDER_RE.search(raw or ""))


def expand_proxy_template(raw: str, countries: tuple[str, ...] | list[str] | None = None) -> str:
    """Thay the {cc}/{country} va {rand}/{session} trong chuoi proxy thanh 1 sticky session duy nhat."""
    text = (raw or "").strip()
    if not text or "{" not in text:
        return text
    pool = tuple(c.strip().lower() for c in (countries or DEFAULT_MUSE_COUNTRIES) if c.strip()) or DEFAULT_MUSE_COUNTRIES
    chosen_cc = secrets.choice(pool)
    session_num = str(100000 + secrets.randbelow(899999))

    def _repl(match: re.Match) -> str:
        key = match.group(1).lower()
        if key in ("cc", "country"):
            return chosen_cc
        return session_num

    return _PLACEHOLDER_RE.sub(_repl, text)


def format_webshare_label(proxy_raw: str) -> str:
    """Tao nhan gon cho cot G Sheet (vd: 'webshare (CA-482913)') ma KHONG lo user/password."""
    raw = (proxy_raw or "").strip()
    if "webshare.io" not in raw.lower():
        return ""
    try:
        u = urlsplit(raw if "://" in raw else "http://" + raw)
        user = (u.username or "").strip()
        parts = [p for p in user.split("-") if p]
        if len(parts) >= 3:
            cc = parts[1].upper()
            sid = parts[-1]
            return f"webshare ({cc}-{sid})"
        if len(parts) == 2:
            return f"webshare ({parts[1].upper()})"
    except Exception:
        pass
    return "webshare"


class WebshareClient:
    """REST client cho https://proxy.webshare.io/api/v2/ (Authorization: Token <APIKEY>)."""

    def __init__(self, api_key: str, timeout: float = 20.0):
        self.api_key = (api_key or "").strip()
        self.timeout = max(5.0, float(timeout))
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Token {self.api_key}",
                "Accept": "application/json",
                "User-Agent": "RegMuse/1.0",
            }
        )

    def _get(self, path: str, params: dict | None = None) -> dict:
        if not self.api_key:
            raise WebshareError("Chưa nhập Webshare API Token.")
        url = f"{WEBSHARE_API_BASE}/{path.lstrip('/')}"
        try:
            resp = self.session.get(url, params=params, timeout=self.timeout)
        except Exception as exc:
            raise WebshareError(f"Lỗi kết nối Webshare: {exc}") from exc
        if resp.status_code in (401, 403):
            raise WebshareError(f"Webshare API Token không hợp lệ (HTTP {resp.status_code}).")
        if resp.status_code >= 400:
            raise WebshareError(f"Webshare lỗi HTTP {resp.status_code}: {resp.text[:140]}")
        try:
            data = resp.json()
        except Exception as exc:
            raise WebshareError(f"Webshare trả về JSON lỗi: {exc}") from exc
        return data if isinstance(data, dict) else {"results": data}

    def summary(self) -> dict:
        """Doc goi dang chay, username/password Backbone, va dung luong GB da dung/con lai."""
        sub = self._get("/subscription/")
        plans_resp = self._get("/subscription/plan/")
        plans = plans_resp.get("results") or []
        plan_id = sub.get("plan")
        active_plan = next((p for p in plans if p.get("id") == plan_id), None)
        if active_plan is None:
            active_plan = next((p for p in plans if str(p.get("status") or "").lower() == "active"), None)
        if active_plan is None and plans:
            active_plan = plans[0]
        active_plan = active_plan if isinstance(active_plan, dict) else {}

        cfg = self._get("/proxy/config/")
        username = str(cfg.get("username") or "").strip()
        password = str(cfg.get("password") or "").strip()

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        start_iso = str(sub.get("start_date") or "").strip()
        if not start_iso:
            start_iso = (now_utc - datetime.timedelta(days=30)).isoformat()
        stats_params = {
            "timestamp__gte": start_iso,
            "timestamp__lte": now_utc.isoformat(),
        }
        if plan_id:
            stats_params["plan_id"] = str(plan_id)
        try:
            stats = self._get("/stats/aggregate/", params=stats_params)
        except Exception:
            stats = {}

        limit_gb = float(active_plan.get("bandwidth_limit") or 0.0)
        used_bytes = int(stats.get("bandwidth_total") or 0)
        used_mb = used_bytes / (1024 * 1024)
        used_gb = used_bytes / (1024 * 1024 * 1024)
        rem_gb = max(0.0, limit_gb - used_gb) if limit_gb > 0 else -1.0
        rem_mb = max(0.0, limit_gb * 1024.0 - used_mb) if limit_gb > 0 else -1.0

        template = (
            f"http://{username}-{{cc}}-{{rand}}:{password}@p.webshare.io:80"
            if (username and password)
            else ""
        )
        return {
            "plan_id": active_plan.get("id") or plan_id or 0,
            "status": str(active_plan.get("status") or "unknown"),
            "subtype": str(active_plan.get("proxy_subtype") or active_plan.get("proxy_type") or "proxy"),
            "username": username,
            "password": password,
            "bandwidth_limit_gb": limit_gb,
            "used_bytes": used_bytes,
            "used_mb": used_mb,
            "used_gb": used_gb,
            "remaining_mb": rem_mb,
            "remaining_gb": rem_gb,
            "requests_total": int(stats.get("requests_total") or 0),
            "requests_successful": int(stats.get("requests_successful") or 0),
            "requests_failed": int(stats.get("requests_failed") or 0),
            "end_date": str(sub.get("end_date") or "")[:10],
            "gateway_template": template,
        }
