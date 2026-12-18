"""Tich hop API thue Gmail nhan OTP cua Gmail94.com (profile, services, otp/create, otp/read)."""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass

import requests

from mailbox import MailError

DEFAULT_GMAIL94_BASE = "https://gmail94.com/api"
DEFAULT_GMAIL94_SERVICE = "museai"
CODE_6_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


class Gmail94Error(RuntimeError):
    pass


class Gmail94FatalError(Gmail94Error):
    """Loi khong the thu lai (sai token, het so du, dich vu khong ton tai)."""


@dataclass
class Gmail94Service:
    id: int
    name: str
    slug: str
    price: int
    description: str = ""


@dataclass
class Gmail94Order:
    email: str
    order_id: str
    service: str = DEFAULT_GMAIL94_SERVICE
    created_at: int = 0

    def to_line(self) -> str:
        return f"{self.email}|gmail94|{self.order_id}|{self.service}|{int(self.created_at or 0)}"


def parse_gmail94_line(line: str) -> Gmail94Order | None:
    """Doc 1 dong trong gmail_gmail94.txt: email|gmail94|order_id|service|created_at."""
    raw = (line or "").strip().strip(";,")
    if not raw or raw.startswith("#"):
        return None
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 3:
        return None
    email = parts[0].lower()
    tag = parts[1].lower()
    order_id = parts[2].strip()
    if "@" not in email or tag != "gmail94" or not order_id:
        return None
    service = (parts[3].strip().lower() if len(parts) >= 4 and parts[3].strip() else DEFAULT_GMAIL94_SERVICE)
    try:
        created_at = int(float(parts[4])) if len(parts) >= 5 and parts[4].strip() else 0
    except (TypeError, ValueError):
        created_at = 0
    return Gmail94Order(email=email, order_id=order_id, service=service, created_at=created_at)


def _is_fatal_message(msg: str) -> bool:
    low = (msg or "").lower()
    return any(
        k in low
        for k in (
            "unauthorized",
            "invalid token",
            "token không hợp lệ",
            "token khong hop le",
            "không đủ",
            "khong du",
            "insufficient",
            "not enough",
            "số dư",
            "so du",
            "balance",
            "hết tiền",
            "het tien",
            "out of money",
        )
    )


def _is_terminal_read_message(msg: str) -> bool:
    low = (msg or "").lower()
    return any(
        k in low
        for k in (
            "not found",
            "không tìm thấy đơn",
            "khong tim thay don",
            "expired",
            "hết hạn",
            "het han",
            "cancel",
            "đã hủy",
            "da huy",
            "refund",
            "hoàn tiền",
            "hoan tien",
            "order closed",
        )
    )


def _extract_6_digit(raw: str) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    if txt.isdigit() and len(txt) == 6:
        return txt
    m = CODE_6_RE.search(txt)
    return m.group(1) if m else ""


class Gmail94Client:
    """Client HTTP goi API https://gmail94.com/api."""

    def __init__(
        self,
        api_key: str,
        base: str = DEFAULT_GMAIL94_BASE,
        timeout: float = 20.0,
    ):
        self.api_key = (api_key or "").strip()
        self.base = (base or DEFAULT_GMAIL94_BASE).strip().rstrip("/")
        self.timeout = max(5.0, float(timeout))
        self._lock = threading.Lock()
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Accept": "application/json",
            }
        )

    def reset_session(self) -> None:
        with self._lock:
            try:
                self.session.close()
            except Exception:
                pass
            self.session = requests.Session()
            self.session.headers.update(
                {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                    "Accept": "application/json",
                }
            )

    def _request_json(
        self,
        path: str,
        params: dict | None = None,
        require_auth: bool = True,
        allow_404: bool = False,
        allow_400: bool = False,
    ) -> tuple[int, dict]:
        if require_auth and not self.api_key:
            raise Gmail94FatalError("Chưa nhập Gmail94 API Key (token).")
        q = dict(params or {})
        if require_auth:
            q["token"] = self.api_key
        url = f"{self.base}/{path.lstrip('/')}"
        try:
            resp = self.session.get(url, params=q, timeout=self.timeout)
        except Exception as exc:
            raise Gmail94Error(f"Lỗi mạng khi gọi Gmail94 ({path}): {exc}") from exc

        status_code = resp.status_code
        data: dict = {}
        try:
            parsed = resp.json()
            if isinstance(parsed, dict):
                data = parsed
            elif isinstance(parsed, list):
                data = {"data": parsed, "success": True}
        except Exception:
            data = {"success": False, "message": resp.text[:200]}

        if status_code in (401, 403):
            msg = str(data.get("message") or "Unauthorized")
            raise Gmail94FatalError(f"Gmail94 từ chối xác thực (HTTP {status_code}): {msg}")
        if status_code == 404 and allow_404:
            return status_code, data
        if status_code == 400 and allow_400:
            return status_code, data
        if status_code >= 500:
            msg = str(data.get("message") or f"HTTP {status_code}")
            raise Gmail94Error(f"Lỗi máy chủ Gmail94 (HTTP {status_code}): {msg}")
        if status_code >= 400:
            msg = str(data.get("message") or f"HTTP {status_code}")
            if _is_fatal_message(msg):
                raise Gmail94FatalError(f"Gmail94: {msg}")
            raise Gmail94Error(f"Gmail94 (HTTP {status_code}): {msg}")
        return status_code, data

    def profile(self) -> dict:
        _, data = self._request_json("profile", require_auth=True)
        if data.get("success") is False:
            msg = str(data.get("message") or "Không đọc được thông tin tài khoản Gmail94")
            if _is_fatal_message(msg):
                raise Gmail94FatalError(msg)
            raise Gmail94Error(msg)
        info = data.get("data") if isinstance(data.get("data"), dict) else data
        raw_money = info.get("money") if isinstance(info, dict) else 0
        try:
            money = int(float(str(raw_money).replace(",", "").strip() or 0))
        except (TypeError, ValueError):
            money = 0
        return {
            "name": str((info or {}).get("name") or ""),
            "email": str((info or {}).get("email") or ""),
            "money": money,
        }

    def balance(self) -> int:
        return int(self.profile().get("money") or 0)

    def list_services(self) -> list[Gmail94Service]:
        _, data = self._request_json("services", require_auth=False)
        items = data.get("data") or []
        out: list[Gmail94Service] = []
        if not isinstance(items, list):
            return out
        for it in items:
            if not isinstance(it, dict):
                continue
            slug = str(it.get("slug") or it.get("name") or "").strip().lower()
            if not slug:
                continue
            try:
                sid = int(it.get("id") or 0)
            except (TypeError, ValueError):
                sid = 0
            try:
                price = int(float(str(it.get("price") or 0).replace(",", "").strip()))
            except (TypeError, ValueError):
                price = 0
            out.append(
                Gmail94Service(
                    id=sid,
                    name=str(it.get("name") or slug),
                    slug=slug,
                    price=price,
                    description=str(it.get("description") or ""),
                )
            )
        return out

    def create_order(self, service: str = DEFAULT_GMAIL94_SERVICE) -> Gmail94Order:
        svc = (service or DEFAULT_GMAIL94_SERVICE).strip().lower()
        _, data = self._request_json("otp/create", params={"service": svc}, require_auth=True)
        if data.get("success") is False:
            msg = str(data.get("message") or "Không tạo được đơn Gmail94")
            if _is_fatal_message(msg):
                raise Gmail94FatalError(f"Gmail94: {msg}")
            raise Gmail94Error(f"Gmail94: {msg}")
        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        email = str((inner or {}).get("email") or "").strip().lower()
        order_id = str((inner or {}).get("order_id") or (inner or {}).get("id") or "").strip()
        if "@" not in email or not order_id:
            raise Gmail94Error(f"Gmail94 trả về đơn không hợp lệ: {data}")
        return Gmail94Order(
            email=email,
            order_id=order_id,
            service=svc,
            created_at=int(time.time()),
        )

    def create_orders(
        self,
        service: str = DEFAULT_GMAIL94_SERVICE,
        quantity: int = 1,
    ) -> tuple[list[Gmail94Order], dict]:
        qty = max(1, min(int(quantity or 1), 50))
        svc = (service or DEFAULT_GMAIL94_SERVICE).strip().lower()
        orders: list[Gmail94Order] = []
        last_err: Exception | None = None
        for idx in range(qty):
            try:
                orders.append(self.create_order(service=svc))
            except Gmail94FatalError as exc:
                if orders:
                    last_err = exc
                    break
                raise
            except Exception as exc:
                last_err = exc
                if orders:
                    break
                raise
            if idx + 1 < qty:
                time.sleep(0.25)
        meta = {
            "requested": qty,
            "delivered": len(orders),
            "service": svc,
            "partial_error": str(last_err) if last_err else "",
        }
        return orders, meta

    def read_otp(self, order_id: str, service: str = DEFAULT_GMAIL94_SERVICE) -> tuple[str, str, bool]:
        """Doc OTP cho 1 don. Tra ve (otp_6_digits, message, is_terminal)."""
        svc = (service or DEFAULT_GMAIL94_SERVICE).strip().lower()
        code_http, data = self._request_json(
            "otp/read",
            params={"order_id": str(order_id).strip(), "service": svc},
            require_auth=True,
            allow_404=True,
            allow_400=True,
        )
        msg = str(data.get("message") or "").strip()
        if code_http == 404:
            return "", msg or "Resource not found", True
        if code_http == 400:
            if _is_fatal_message(msg):
                raise Gmail94FatalError(f"Gmail94: {msg}")
            if _is_terminal_read_message(msg):
                return "", msg or "Order closed", True
            raise Gmail94Error(f"Gmail94 (HTTP 400): {msg}")
        if data.get("success") is True:
            inner = data.get("data") if isinstance(data.get("data"), dict) else {}
            raw_otp = (
                data.get("otp")
                or data.get("code")
                or inner.get("otp")
                or inner.get("code")
                or ""
            )
            otp_6 = _extract_6_digit(str(raw_otp))
            if otp_6:
                return otp_6, "ok", False
            return "", msg or "waiting", False
        if _is_fatal_message(msg):
            raise Gmail94FatalError(f"Gmail94: {msg}")
        return "", msg or "waiting", _is_terminal_read_message(msg)


class Gmail94Mailbox:
    """Bo doc OTP tu Gmail94.com tuong thich giao dien RoutedMailbox."""

    def __init__(
        self,
        api_key: str,
        base: str = DEFAULT_GMAIL94_BASE,
        accounts: dict[str, Gmail94Order] | None = None,
        poll: float = 3.0,
        timeout: float = 90.0,
    ):
        self.client = Gmail94Client(api_key=api_key, base=base)
        self.poll = max(2.0, float(poll))
        self.timeout = max(20.0, float(timeout))
        self._lock = threading.Lock()
        self.accounts: dict[str, Gmail94Order] = {}
        if accounts:
            for k, v in accounts.items():
                self.accounts[str(k).strip().lower()] = v
        self._seen_codes: dict[str, set[str]] = {}
        self._last_code: dict[str, str] = {}
        self.abort_event: threading.Event | None = None

    def set_abort_event(self, ev: threading.Event | None) -> None:
        self.abort_event = ev

    def _sleep_or_abort(self, seconds: float) -> None:
        if self.abort_event is not None:
            if self.abort_event.wait(max(0.0, float(seconds))):
                raise MailError("Đã dừng ngay theo yêu cầu")
        else:
            time.sleep(max(0.0, float(seconds)))

    def reset_session(self) -> None:
        self.client.reset_session()

    def add_accounts(self, orders: list[Gmail94Order]) -> None:
        with self._lock:
            for o in orders:
                self.accounts[o.email.strip().lower()] = o

    def has_account(self, address: str) -> bool:
        with self._lock:
            return (address or "").strip().lower() in self.accounts

    def _get_order(self, address: str) -> Gmail94Order:
        low = (address or "").strip().lower()
        with self._lock:
            order = self.accounts.get(low)
        if order is None:
            raise MailError(f"Không tìm thấy order_id Gmail94 cho {low}")
        return order

    def cursor(self, address: str) -> str:
        low = (address or "").strip().lower()
        order = self._get_order(low)
        with self._lock:
            cached = self._last_code.get(low, "")
        if cached:
            return cached
        try:
            otp, _msg, _term = self.client.read_otp(order.order_id, order.service)
            if otp:
                with self._lock:
                    self._last_code[low] = otp
                    self._seen_codes.setdefault(low, set()).add(otp)
                return otp
        except Exception:
            pass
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
        low = (address or "").strip().lower()
        order = self._get_order(low)
        wait_limit = float(timeout if timeout is not None else self.timeout)
        deadline = time.time() + wait_limit
        prev = (since or "").strip()
        consec_term = 0

        while time.time() < deadline:
            if self.abort_event is not None and self.abort_event.is_set():
                raise MailError("Đã dừng ngay theo yêu cầu")
            try:
                otp, msg, is_term = self.client.read_otp(order.order_id, order.service)
            except Gmail94FatalError:
                raise
            except Gmail94Error:
                self._sleep_or_abort(self.poll)
                continue

            if otp:
                with self._lock:
                    seen = self._seen_codes.get(low, set())
                    is_old = (prev and otp == prev) or (otp in seen)
                if not is_old:
                    with self._lock:
                        self._last_code[low] = otp
                        self._seen_codes.setdefault(low, set()).add(otp)
                    return otp
                consec_term = 0
            elif is_term:
                consec_term += 1
                if consec_term >= 1:
                    raise MailError(f"Đơn Gmail94 đã hết hạn/hủy ({msg}) cho {low}")
            else:
                consec_term = 0

            self._sleep_or_abort(self.poll)

        raise MailError(f"Hết {int(wait_limit)}s không thấy mã OTP Gmail94 cho {low}")
