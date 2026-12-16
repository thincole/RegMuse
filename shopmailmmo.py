"""ShopMailMMO.com Public API v2 client & multi-OTP mailbox adapter.

API Docs: https://shopmailmmo.com/api-docs
Base URL: https://api.shopmailmmo.com/api/v2/public
Endpoints (all GET, HTTP 200 JSON envelope {"status": "success"|"error", ...}):
  - GET /me?api_key=...
  - GET /services?service=otp_gmail_museai
  - GET /orders?api_key=...&service=otp_gmail_museai&unique_key=...
  - GET /orders/otp?order_id=...&unique_key=...[&from=<unix_ts>]
"""
from __future__ import annotations

import re
import threading
import time
import uuid
from dataclasses import dataclass

import requests

from mailbox import MailError

DEFAULT_SHOPMAILMMO_BASE = "https://api.shopmailmmo.com/api/v2/public"
DEFAULT_SHOPMAILMMO_SERVICE = "otp_gmail_museai"


class ShopMailMMOError(RuntimeError):
    """Loi tam thoi khi goi ShopMailMMO API (het kho, mang, timeout...)."""


class ShopMailMMOFatalError(ShopMailMMOError):
    """Loi nghiem trong: sai API key hoac het so du."""


@dataclass
class ShopMailMMOOrder:
    """1 don thue email nhan OTP cua ShopMailMMO.

    Dinh dang luu trong gmail_shopmailmmo.txt:
        email|shopmailmmo|order_id|service|created_at
    """

    email: str
    order_id: str
    service: str = DEFAULT_SHOPMAILMMO_SERVICE
    created_at: int = 0
    price: int = 0

    def to_line(self) -> str:
        return (
            f"{self.email.strip().lower()}|shopmailmmo|{self.order_id.strip()}"
            f"|{(self.service or DEFAULT_SHOPMAILMMO_SERVICE).strip().lower()}|{int(self.created_at or 0)}"
        )


def parse_shopmailmmo_line(line: str) -> ShopMailMMOOrder | None:
    raw = (line or "").strip()
    if not raw or raw.startswith("#"):
        return None
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 3:
        return None
    email = parts[0].lower()
    if "@" not in email:
        return None
    if parts[1].lower() == "shopmailmmo":
        order_id = parts[2]
        service = (parts[3] if len(parts) >= 4 and parts[3] else DEFAULT_SHOPMAILMMO_SERVICE).lower()
        try:
            created_at = int(parts[4]) if len(parts) >= 5 and parts[4] else 0
        except ValueError:
            created_at = 0
    else:
        # Ho tro dinh dang rut gon email|order_id|service
        order_id = parts[1]
        service = (parts[2] or DEFAULT_SHOPMAILMMO_SERVICE).lower()
        try:
            created_at = int(parts[3]) if len(parts) >= 4 and parts[3] else 0
        except ValueError:
            created_at = 0
    if not order_id:
        return None
    return ShopMailMMOOrder(
        email=email,
        order_id=order_id,
        service=service,
        created_at=created_at,
    )


def _extract_6_digit(text: str) -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    if re.fullmatch(r"\d{6}", s):
        return s
    m = re.search(r"(?<!\d)(\d{6})(?!\d)", s)
    return m.group(1) if m else ""


def _is_fatal_error_code(msg: str) -> bool:
    low = (msg or "").strip().lower()
    return any(
        k in low
        for k in (
            "error.unauthorized",
            "unauthorized",
            "error.insufficientbalance",
            "insufficientbalance",
            "insufficient balance",
            "invalid api key",
            "không đủ tiền",
            "hết số dư",
        )
    )


def _is_terminal_otp_code(msg: str) -> bool:
    low = (msg or "").strip().lower()
    return any(
        k in low
        for k in (
            "error.ordertimeout",
            "ordertimeout",
            "error.notfound",
            "notfound",
            "error.maildisabled",
            "maildisabled",
            "error.invalidrequest",
            "expired",
            "cancel",
            "refund",
            "timeout",
            "hết hạn",
        )
    )


def is_out_of_stock_error(msg: str) -> bool:
    low = (msg or "").strip().lower()
    return any(
        k in low
        for k in (
            "error.outofstock",
            "outofstock",
            "out of stock",
            "no email available",
            "hết hàng",
            "hết kho",
        )
    )


class ShopMailMMOClient:
    """HTTP client cho https://api.shopmailmmo.com/api/v2/public."""

    def __init__(
        self,
        api_key: str,
        base: str = DEFAULT_SHOPMAILMMO_BASE,
        timeout: float = 25.0,
    ):
        self.api_key = (api_key or "").strip()
        self.base = (base or DEFAULT_SHOPMAILMMO_BASE).strip().rstrip("/")
        self.timeout = max(5.0, float(timeout))
        self._lock = threading.Lock()
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) RegMuse/1.0",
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
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) RegMuse/1.0",
                    "Accept": "application/json",
                }
            )

    def _get_json(
        self,
        path: str,
        params: dict | None = None,
        require_auth: bool = True,
    ) -> dict:
        if require_auth and not self.api_key:
            raise ShopMailMMOFatalError("Chưa nhập ShopMailMMO API Key.")
        q = dict(params or {})
        if require_auth:
            q["api_key"] = self.api_key
        url = f"{self.base}/{path.lstrip('/')}"
        try:
            resp = self.session.get(url, params=q, timeout=self.timeout)
        except Exception as exc:
            raise ShopMailMMOError(f"Lỗi mạng khi gọi ShopMailMMO ({path}): {exc}") from exc

        try:
            body = resp.json()
            if not isinstance(body, dict):
                body = {"status": "error", "message": f"Unexpected JSON: {str(body)[:160]}"}
        except Exception:
            body = {"status": "error", "message": f"HTTP {resp.status_code}: {resp.text[:160]}"}

        if resp.status_code in (401, 403):
            msg = str(body.get("message") or f"HTTP {resp.status_code}")
            raise ShopMailMMOFatalError(f"ShopMailMMO từ chối xác thực: {msg}")
        if resp.status_code >= 500:
            msg = str(body.get("message") or f"HTTP {resp.status_code}")
            raise ShopMailMMOError(f"Lỗi máy chủ ShopMailMMO: {msg}")
        return body

    def me(self) -> dict:
        """GET /me?api_key=... -> {id, email, balance, created_at}."""
        body = self._get_json("/me", require_auth=True)
        if body.get("status") != "success":
            msg = str(body.get("message") or "Không đọc được tài khoản ShopMailMMO")
            if _is_fatal_error_code(msg):
                raise ShopMailMMOFatalError(f"ShopMailMMO: {msg}")
            raise ShopMailMMOError(f"ShopMailMMO: {msg}")
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        try:
            bal = int(float(data.get("balance") or 0))
        except (TypeError, ValueError):
            bal = 0
        return {
            "id": str(data.get("id") or ""),
            "email": str(data.get("email") or ""),
            "balance": bal,
            "created_at": int(data.get("created_at") or 0),
        }

    def balance(self) -> int:
        return int(self.me().get("balance") or 0)

    def check_stock(self, service: str = DEFAULT_SHOPMAILMMO_SERVICE) -> dict:
        """GET /services?service=... -> {service, price, stock} (khong can API key)."""
        svc = (service or DEFAULT_SHOPMAILMMO_SERVICE).strip().lower()
        body = self._get_json("/services", params={"service": svc}, require_auth=False)
        if body.get("status") != "success":
            msg = str(body.get("message") or f"Không kiểm tra được kho dịch vụ {svc}")
            raise ShopMailMMOError(f"ShopMailMMO: {msg}")
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        try:
            price = int(float(data.get("price") or 0))
        except (TypeError, ValueError):
            price = 0
        try:
            stock = int(float(data.get("stock") or 0))
        except (TypeError, ValueError):
            stock = 0
        return {
            "service": str(data.get("service") or svc),
            "price": price,
            "stock": stock,
        }

    def create_order(self, service: str = DEFAULT_SHOPMAILMMO_SERVICE) -> ShopMailMMOOrder:
        """GET /orders?api_key=...&service=...&unique_key=... -> 1 don thue Gmail OTP."""
        svc = (service or DEFAULT_SHOPMAILMMO_SERVICE).strip().lower()
        params = {
            "service": svc,
            "unique_key": str(uuid.uuid4()),
        }
        body = self._get_json("/orders", params=params, require_auth=True)
        if body.get("status") != "success":
            msg = str(body.get("message") or "Không tạo được đơn ShopMailMMO")
            if _is_fatal_error_code(msg):
                raise ShopMailMMOFatalError(f"ShopMailMMO: {msg}")
            raise ShopMailMMOError(f"ShopMailMMO: {msg}")
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        email = str(data.get("email") or "").strip().lower()
        order_id = str(data.get("id") or data.get("order_id") or "").strip()
        if "@" not in email or not order_id:
            raise ShopMailMMOError(f"ShopMailMMO trả về đơn không hợp lệ: {body}")
        try:
            created_at = int(data.get("created_at") or time.time())
        except (TypeError, ValueError):
            created_at = int(time.time())
        try:
            price = int(float(data.get("price") or 0))
        except (TypeError, ValueError):
            price = 0
        return ShopMailMMOOrder(
            email=email,
            order_id=order_id,
            service=str(data.get("service") or svc).strip().lower(),
            created_at=created_at,
            price=price,
        )

    def create_orders(
        self,
        service: str = DEFAULT_SHOPMAILMMO_SERVICE,
        quantity: int = 1,
    ) -> tuple[list[ShopMailMMOOrder], dict]:
        qty = max(1, min(int(quantity or 1), 50))
        svc = (service or DEFAULT_SHOPMAILMMO_SERVICE).strip().lower()
        orders: list[ShopMailMMOOrder] = []
        last_err: Exception | None = None
        for idx in range(qty):
            try:
                orders.append(self.create_order(service=svc))
            except ShopMailMMOFatalError as exc:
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
                time.sleep(0.2)
        total_vnd = sum(int(o.price or 0) for o in orders)
        meta = {
            "requested": qty,
            "delivered": len(orders),
            "service": svc,
            "total_vnd": total_vnd,
            "partial_error": str(last_err) if last_err else "",
        }
        return orders, meta

    def get_otp(
        self,
        order_id: str,
        from_ts: int | None = None,
    ) -> tuple[str, int, list[dict], str, bool]:
        """GET /orders/otp?order_id=...&unique_key=...[&from=...] (khong can API key).

        Tra ve: (otp_6_digits, received_at, otp_history, message, is_terminal).
        """
        params: dict[str, str] = {
            "order_id": str(order_id).strip(),
            "unique_key": str(uuid.uuid4()),
        }
        if from_ts is not None and int(from_ts) > 0:
            params["from"] = str(int(from_ts))

        body = self._get_json("/orders/otp", params=params, require_auth=False)
        if body.get("status") != "success":
            msg = str(body.get("message") or "waiting").strip()
            if _is_fatal_error_code(msg):
                raise ShopMailMMOFatalError(f"ShopMailMMO: {msg}")
            retryable = body.get("retryable")
            is_term = _is_terminal_otp_code(msg) or (retryable is False)
            return "", 0, [], msg, is_term

        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        order_status = str(data.get("status") or "").strip().lower()
        raw_history = data.get("otp_history")
        history = raw_history if isinstance(raw_history, list) else []

        if order_status in ("timeout", "expired", "cancelled", "canceled", "refunded", "failed", "disabled"):
            return "", 0, history, f"status={order_status}", True

        raw_otp = data.get("otp") or ""
        otp_6 = _extract_6_digit(str(raw_otp))
        try:
            recv_at = int(data.get("received_at") or 0)
        except (TypeError, ValueError):
            recv_at = 0

        if otp_6:
            return otp_6, recv_at, history, "ok", False
        return "", recv_at, history, order_status or "waiting", False


class ShopMailMMOMailbox:
    """Bo doc OTP ShopMailMMO tuong thich giao dien RoutedMailbox (ho tro da ma OTP bang `from` + `otp_history`)."""

    def __init__(
        self,
        api_key: str,
        base: str = DEFAULT_SHOPMAILMMO_BASE,
        accounts: dict[str, ShopMailMMOOrder] | None = None,
        poll: float = 2.5,
        timeout: float = 90.0,
    ):
        self.client = ShopMailMMOClient(api_key=api_key, base=base)
        self.poll = max(2.0, float(poll))
        self.timeout = max(20.0, float(timeout))
        self._lock = threading.Lock()
        self.accounts: dict[str, ShopMailMMOOrder] = {}
        if accounts:
            for k, v in accounts.items():
                self.accounts[str(k).strip().lower()] = v
        self._seen_codes: dict[str, set[str]] = {}
        self._last_code: dict[str, str] = {}
        self._last_received_at: dict[str, int] = {}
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

    def add_accounts(self, orders: list[ShopMailMMOOrder]) -> None:
        with self._lock:
            for o in orders:
                self.accounts[o.email.strip().lower()] = o

    def has_account(self, address: str) -> bool:
        with self._lock:
            return (address or "").strip().lower() in self.accounts

    def _get_order(self, address: str) -> ShopMailMMOOrder:
        low = (address or "").strip().lower()
        with self._lock:
            order = self.accounts.get(low)
        if order is None:
            raise MailError(f"Không tìm thấy order_id ShopMailMMO cho {low}")
        return order

    def _record_history(self, low: str, history: list[dict], latest_otp: str = "", latest_ts: int = 0) -> tuple[str, int]:
        max_ts = int(latest_ts or 0)
        last_code = latest_otp
        with self._lock:
            seen = self._seen_codes.setdefault(low, set())
            if latest_otp:
                seen.add(latest_otp)
            for item in history:
                if not isinstance(item, dict):
                    continue
                c = _extract_6_digit(str(item.get("value") or item.get("otp") or ""))
                try:
                    ts = int(item.get("received_at") or 0)
                except (TypeError, ValueError):
                    ts = 0
                if c:
                    seen.add(c)
                if ts >= max_ts and c:
                    max_ts = ts
                    last_code = c
            if max_ts > self._last_received_at.get(low, 0):
                self._last_received_at[low] = max_ts
            if last_code:
                self._last_code[low] = last_code
            return self._last_code.get(low, ""), self._last_received_at.get(low, 0)

    def cursor(self, address: str) -> str:
        low = (address or "").strip().lower()
        order = self._get_order(low)
        with self._lock:
            c = self._last_code.get(low, "")
            ts = self._last_received_at.get(low, 0)
        if c or ts:
            return f"{c}@{ts}"
        try:
            otp, recv_at, history, _msg, _term = self.client.get_otp(order.order_id, from_ts=None)
            c2, ts2 = self._record_history(low, history, otp, recv_at)
            if c2 or ts2:
                return f"{c2}@{ts2}"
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

        prev_code = ""
        from_ts = 0
        raw_since = (since or "").strip()
        if "@" in raw_since:
            p_code, p_ts = raw_since.split("@", 1)
            prev_code = p_code.strip()
            try:
                from_ts = int(p_ts.strip() or 0)
            except ValueError:
                from_ts = 0
        elif raw_since:
            prev_code = raw_since

        with self._lock:
            from_ts = max(from_ts, self._last_received_at.get(low, 0))

        consec_term = 0
        while time.time() < deadline:
            if self.abort_event is not None and self.abort_event.is_set():
                raise MailError("Đã dừng ngay theo yêu cầu")
            try:
                otp, recv_at, history, msg, is_term = self.client.get_otp(
                    order.order_id,
                    from_ts=(from_ts if from_ts > 0 else None),
                )
            except ShopMailMMOFatalError:
                raise
            except ShopMailMMOError:
                self._sleep_or_abort(self.poll)
                continue

            # 1) Uu tien field `otp` truc tiep khi moi hon `from_ts` va chua dung
            chosen_code = ""
            chosen_ts = recv_at
            with self._lock:
                seen = self._seen_codes.get(low, set())
                if otp and (recv_at > from_ts or (otp != prev_code and otp not in seen)):
                    if otp != prev_code and otp not in seen:
                        chosen_code = otp
                # 2) Fallback: quet otp_history phong truong hop `otp` bi bo qua
                if not chosen_code and history:
                    best_ts = from_ts
                    for item in history:
                        if not isinstance(item, dict):
                            continue
                        c = _extract_6_digit(str(item.get("value") or item.get("otp") or ""))
                        try:
                            ts = int(item.get("received_at") or 0)
                        except (TypeError, ValueError):
                            ts = 0
                        if c and c != prev_code and c not in seen and ts >= best_ts:
                            best_ts = ts
                            chosen_code = c
                            chosen_ts = ts

            if chosen_code:
                with self._lock:
                    self._last_code[low] = chosen_code
                    self._seen_codes.setdefault(low, set()).add(chosen_code)
                    if chosen_ts > self._last_received_at.get(low, 0):
                        self._last_received_at[low] = chosen_ts
                return chosen_code

            if is_term:
                consec_term += 1
                if consec_term >= 2:
                    raise MailError(f"Đơn ShopMailMMO đã hết hạn/hủy ({msg}) cho {low}")
            else:
                consec_term = 0

            self._sleep_or_abort(self.poll)

        raise MailError(f"Hết {int(wait_limit)}s không thấy mã OTP ShopMailMMO cho {low}")
