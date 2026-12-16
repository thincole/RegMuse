"""Tich hop DongVanFB API: mua Hotmail/Outlook TRUSTED va doc OTP qua Microsoft Graph API / OAuth2."""
from __future__ import annotations

import datetime
import email.utils
import html
import re
import secrets
import threading
import time
from dataclasses import dataclass

import requests

from mailbox import CODE_RE, Mail, MailError

DONGVAN_API_BASE = "https://api.dongvanfb.net"
DONGVAN_TOOLS_BASE = "https://tools.dongvanfb.net"
MS_TOKEN_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
MS_GRAPH_BASE = "https://graph.microsoft.com/v1.0"
TAG_RE = re.compile(r"<[^>]+>")


class DongVanError(MailError):
    """Loi goi API DongVanFB."""


class DongVanFatalError(MailError):
    """Loi nghiem trong cua DongVanFB (sai key, het so du)."""


@dataclass
class DongVanAccount:
    email: str
    password: str = ""
    refresh_token: str = ""
    client_id: str = ""

    def to_line(self) -> str:
        return f"{self.email}|{self.password}|{self.refresh_token}|{self.client_id}"


def _plain(raw: str) -> str:
    text = html.unescape(TAG_RE.sub(" ", raw or ""))
    return re.sub(r"\s+", " ", text).strip()


def parse_dongvan_line(raw: str) -> DongVanAccount | None:
    """Parse dong dinh dang email|password|refresh_token|client_id (bo dong rong/comment)."""
    line = (raw or "").strip()
    if not line or line.startswith("#") or "|" not in line:
        return None
    parts = [p.strip() for p in line.split("|")]
    if len(parts) < 4:
        return None
    addr = parts[0].lower()
    if "@" not in addr:
        return None
    password = parts[1]
    refresh_token = parts[2]
    client_id = parts[3]
    if not refresh_token or not client_id:
        return None
    return DongVanAccount(
        email=addr,
        password=password,
        refresh_token=refresh_token,
        client_id=client_id,
    )


def _parse_iso_ts(raw: str) -> int:
    text = (raw or "").strip()
    if not text:
        return 0
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp())
    except Exception:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0


class DongVanClient:
    """Client API DongVanFB: kiem tra so du, danh sach loai mail, mua Hotmail/Outlook."""

    def __init__(self, api_key: str, base: str = DONGVAN_API_BASE, timeout: float = 25.0):
        self.api_key = (api_key or "").strip()
        self.base = (base or DONGVAN_API_BASE).rstrip("/")
        self.timeout = float(timeout)
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})

    def _get(self, path: str, params: dict | None = None) -> dict:
        if not self.api_key:
            raise DongVanFatalError("Chưa nhập DongVanFB API Key")
        q = {"apikey": self.api_key}
        if params:
            q.update(params)
        url = f"{self.base}{path}"
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                resp = self.session.get(url, params=q, timeout=self.timeout)
                data = resp.json()
                if not isinstance(data, dict):
                    raise DongVanError(f"DongVanFB trả về dữ liệu lạ: {type(data).__name__}")
                if not data.get("status"):
                    msg = str(data.get("message") or f"HTTP {resp.status_code}")
                    low = msg.lower()
                    if any(k in low for k in ("apikey", "api key", "invalid key", "unauthorized", "balance", "không đủ tiền", "het tien")):
                        raise DongVanFatalError(f"DongVanFB: {msg}")
                    raise DongVanError(f"DongVanFB: {msg}")
                return data
            except (DongVanFatalError, DongVanError):
                raise
            except Exception as exc:
                last_err = exc
                if attempt < 2:
                    time.sleep(1.5)
        raise DongVanError(f"Không gọi được DongVanFB {path}: {last_err}")

    def balance(self) -> int:
        data = self._get("/user/balance")
        return int(data.get("balance") or 0)

    def account_types(self, in_stock_only: bool = False) -> list[dict]:
        data = self._get("/user/account_type")
        items = data.get("data") or []
        out: list[dict] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            qty = int(item.get("quality") or 0)
            if in_stock_only and qty <= 0:
                continue
            out.append(
                {
                    "id": int(item.get("id") or 0),
                    "name": str(item.get("name") or "").strip(),
                    "quality": qty,
                    "price": int(item.get("price") or 0),
                }
            )
        return out

    def buy(self, account_type: int = 5, quantity: int = 1) -> tuple[list[DongVanAccount], dict]:
        """Mua Hotmail/Outlook dang full (email|pass|refresh_token|client_id)."""
        qty = max(1, int(quantity))
        data = self._get(
            "/user/buy",
            {
                "account_type": int(account_type),
                "quality": qty,
                "type": "full",
            },
        )
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        raw_list = payload.get("list_data") or []
        accounts: list[DongVanAccount] = []
        for raw in raw_list:
            acc = parse_dongvan_line(str(raw or ""))
            if acc is not None:
                accounts.append(acc)
        if not accounts:
            raise DongVanError(f"DongVanFB mua không trả về dòng email|pass|rt|cid hợp lệ (raw={len(raw_list)})")
        meta = {
            "order_code": str(payload.get("order_code") or ""),
            "account_type": str(payload.get("account_type") or account_type),
            "quality": int(payload.get("quality") or len(accounts)),
            "price": int(payload.get("price") or 0),
            "total_amount": int(payload.get("total_amount") or 0),
            "balance": int(payload.get("balance") or 0),
        }
        return accounts, meta


class DongVanMailbox:
    """Doc OTP tu Hotmail/Outlook bang OAuth2 refresh_token: uu tien Microsoft Graph API, du phong tools.dongvanfb.net."""

    def __init__(
        self,
        accounts: dict[str, DongVanAccount] | None = None,
        poll: float = 4.0,
        timeout: float = 150.0,
    ):
        self.accounts: dict[str, DongVanAccount] = {
            str(k).strip().lower(): v for k, v in (accounts or {}).items()
        }
        self.poll = max(2.0, float(poll))
        self.timeout = float(timeout)
        self._lock = threading.Lock()
        self._tokens: dict[str, tuple[str, float]] = {}
        self._cursors: dict[str, tuple[int, set[str]]] = {}
        self._local = threading.local()
        self.abort_event: threading.Event | None = None

    def set_abort_event(self, ev: threading.Event | None) -> None:
        self.abort_event = ev

    def _sleep_or_abort(self, seconds: float) -> None:
        if self.abort_event is not None:
            if self.abort_event.wait(max(0.0, float(seconds))):
                raise MailError("Đã dừng ngay theo yêu cầu")
        else:
            time.sleep(max(0.0, float(seconds)))

    def _session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
            self._local.session = sess
        return sess

    def reset_session(self) -> None:
        sess = getattr(self._local, "session", None)
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass
            self._local.session = None

    def has_account(self, address: str) -> bool:
        return (address or "").strip().lower() in self.accounts

    def add_accounts(self, accounts: list[DongVanAccount]) -> None:
        with self._lock:
            for acc in accounts:
                self.accounts[acc.email.strip().lower()] = acc

    def _get_account(self, address: str) -> DongVanAccount:
        key = (address or "").strip().lower()
        with self._lock:
            acc = self.accounts.get(key)
        if acc is None:
            raise MailError(f"Không có refresh_token/client_id DongVanFB cho {address}")
        return acc

    def _get_graph_token(self, acc: DongVanAccount) -> str:
        key = acc.email.lower()
        now = time.time()
        with self._lock:
            cached = self._tokens.get(key)
            if cached and cached[1] > now + 60:
                return cached[0]

        sess = self._session()
        last_err = ""
        for scope in ("", "https://graph.microsoft.com/Mail.Read offline_access"):
            payload = {
                "client_id": acc.client_id,
                "refresh_token": acc.refresh_token,
                "grant_type": "refresh_token",
            }
            if scope:
                payload["scope"] = scope
            try:
                resp = sess.post(MS_TOKEN_URL, data=payload, timeout=20)
                data = resp.json()
                token = str(data.get("access_token") or "")
                if token:
                    exp = now + max(300, int(data.get("expires_in") or 3600))
                    with self._lock:
                        self._tokens[key] = (token, exp)
                        new_rt = str(data.get("refresh_token") or "")
                        if new_rt:
                            acc.refresh_token = new_rt
                    return token
                last_err = str(data.get("error_description") or data.get("error") or f"HTTP {resp.status_code}")
            except Exception as exc:
                last_err = str(exc)
        raise MailError(f"Graph token lỗi: {last_err[:140]}")

    def _fetch_graph_messages(self, acc: DongVanAccount) -> list[tuple[str, Mail]]:
        token = self._get_graph_token(acc)
        sess = self._session()
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        select = "id,subject,receivedDateTime,from,bodyPreview,body"
        endpoints = [
            f"{MS_GRAPH_BASE}/me/messages?$top=15&$select={select}&$orderby=receivedDateTime desc",
            f"{MS_GRAPH_BASE}/me/mailFolders/junkemail/messages?$top=10&$select={select}&$orderby=receivedDateTime desc",
        ]
        seen: set[str] = set()
        out: list[tuple[str, Mail]] = []
        any_ok = False
        last_err = ""
        for url in endpoints:
            try:
                resp = sess.get(url, headers=headers, timeout=20)
                if resp.status_code == 401:
                    with self._lock:
                        self._tokens.pop(acc.email.lower(), None)
                    raise MailError("Graph 401")
                if resp.status_code >= 400:
                    last_err = f"Graph HTTP {resp.status_code}: {resp.text[:120]}"
                    continue
                any_ok = True
                data = resp.json()
                for item in data.get("value") or []:
                    if not isinstance(item, dict):
                        continue
                    mid = str(item.get("id") or "")
                    if not mid or mid in seen:
                        continue
                    seen.add(mid)
                    frm = item.get("from") or {}
                    eaddr = frm.get("emailAddress") if isinstance(frm, dict) else {}
                    sender = ""
                    if isinstance(eaddr, dict):
                        sender = f"{eaddr.get('name') or ''} {eaddr.get('address') or ''}".strip()
                    subj = str(item.get("subject") or "")
                    rec = str(item.get("receivedDateTime") or "")
                    body_obj = item.get("body") if isinstance(item.get("body"), dict) else {}
                    raw_body = str(body_obj.get("content") or item.get("bodyPreview") or "")
                    out.append((mid, Mail(subject=subj, sender=sender, received_at=rec, body=_plain(raw_body))))
            except MailError:
                raise
            except Exception as exc:
                last_err = str(exc)
        if not any_ok:
            raise MailError(last_err or "Graph API không trả dữ liệu")
        return out

    def _fetch_dongvan_tools_messages(self, acc: DongVanAccount) -> list[tuple[str, Mail]]:
        """Du phong qua tools.dongvanfb.net/api/get_messages_oauth2 (ho tro ca token IMAP-only)."""
        sess = self._session()
        url = f"{DONGVAN_TOOLS_BASE}/api/get_messages_oauth2"
        resp = sess.post(
            url,
            json={
                "email": acc.email,
                "refresh_token": acc.refresh_token,
                "client_id": acc.client_id,
            },
            timeout=25,
        )
        data = resp.json()
        if not isinstance(data, dict) or not data.get("status"):
            msg = data.get("message") if isinstance(data, dict) else f"HTTP {resp.status_code}"
            raise MailError(f"tools.dongvanfb.net lỗi: {msg}")
        raw_msgs = data.get("messages") or []
        out: list[tuple[str, Mail]] = []
        for idx, item in enumerate(raw_msgs):
            if not isinstance(item, dict):
                continue
            uid = str(item.get("uid") or item.get("id") or f"dv_{idx}")
            frm_raw = item.get("from")
            if isinstance(frm_raw, list):
                sender = " ".join(
                    (x.get("address") or x.get("name") or str(x)) if isinstance(x, dict) else str(x)
                    for x in frm_raw
                )
            elif isinstance(frm_raw, dict):
                sender = f"{frm_raw.get('name') or ''} {frm_raw.get('address') or ''}".strip()
            else:
                sender = str(frm_raw or "")
            subj = str(item.get("subject") or "")
            rec = str(item.get("date") or item.get("received_at") or "")
            body = _plain(str(item.get("message") or item.get("html") or item.get("body") or ""))
            code_field = str(item.get("code") or "").strip()
            if code_field and code_field not in body:
                body = f"{code_field} {body}".strip()
            out.append((uid, Mail(subject=subj, sender=sender, received_at=rec, body=body)))
        return out

    def list_messages(self, address: str) -> list[tuple[str, Mail]]:
        acc = self._get_account(address)
        try:
            return self._fetch_graph_messages(acc)
        except Exception:
            return self._fetch_dongvan_tools_messages(acc)

    def cursor(self, address: str) -> str:
        """Chup moc danh sach ID thu hien co truoc khi gui OTP."""
        seen_ids: set[str] = set()
        try:
            msgs = self.list_messages(address)
            seen_ids = {mid for mid, _ in msgs if mid}
        except Exception:
            pass
        token = f"dv:{int(time.time())}:{secrets.token_hex(4)}"
        with self._lock:
            self._cursors[token] = (int(time.time()), seen_ids)
            if len(self._cursors) > 300:
                self._cursors.pop(next(iter(self._cursors)), None)
        return token

    @staticmethod
    def _pick_code(items: list[tuple[str, Mail]]) -> str:
        if not items:
            return ""
        noise = [
            pair for pair in items
            if "forwarding" in pair[1].sender.lower() or "chuyển tiếp" in pair[1].subject.lower()
        ]
        pool = [pair for pair in items if pair not in noise] or items

        def _rank(pair: tuple[str, Mail]) -> tuple[int, int]:
            m = pair[1]
            blob = f"{m.sender} {m.subject}".lower()
            is_meta = 1 if ("meta" in blob or "muse" in blob or "facebook" in blob) else 0
            return (is_meta, _parse_iso_ts(m.received_at))

        ordered = sorted(pool, key=_rank, reverse=True)
        for _, m in ordered:
            codes = m.codes()
            if codes:
                return codes[0]
        return ""

    def wait_code(
        self,
        address: str,
        since: str = "",
        timeout: float | None = None,
        fallback_after: float = 90.0,
        fresh_window: float = 300.0,
        match: str = "",
    ) -> str:
        with self._lock:
            saved = self._cursors.get(since)
        if saved is not None:
            since_ts, baseline_ids = saved
        else:
            since_ts, baseline_ids = int(time.time()) - 30, set()

        deadline = time.time() + (timeout if timeout is not None else self.timeout)
        started = time.time()
        while time.time() < deadline:
            if self.abort_event is not None and self.abort_event.is_set():
                raise MailError("Đã dừng ngay theo yêu cầu")
            try:
                msgs = self.list_messages(address)
            except MailError:
                self._sleep_or_abort(self.poll)
                continue
            except Exception:
                self._sleep_or_abort(self.poll)
                continue

            fresh = [(mid, m) for mid, m in msgs if mid not in baseline_ids and m.codes()]
            if fresh:
                code = self._pick_code(fresh)
                if code:
                    return code

            if baseline_ids and (time.time() - started) > fallback_after and msgs:
                floor_ts = max(0, since_ts - int(fresh_window))
                recent = [
                    (mid, m) for mid, m in msgs
                    if m.codes() and (_parse_iso_ts(m.received_at) == 0 or _parse_iso_ts(m.received_at) >= floor_ts)
                ]
                if recent:
                    code = self._pick_code(recent)
                    if code:
                        return code

            self._sleep_or_abort(self.poll)
        raise MailError(f"Hết {int(timeout or self.timeout)}s không thấy mã OTP DongVanFB trong {address}")
