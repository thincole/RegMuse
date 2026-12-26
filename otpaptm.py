"""otp.aptm.io.vn API v1 client & multi-OTP mailbox adapter for @icloud.com rentals.

Endpoints (all GET, JSON envelope {"success": true|false, ...}):
  - GET /api/v1/balance?api_key=...
  - GET /api/v1/rent?api_key=...&count=1
  - GET /api/v1/otp?api_key=...&email=... (or &rental_id=...)
  - GET /api/v1/refund?api_key=...&rental_id=...
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass

import requests

from mailbox import MailError

DEFAULT_OTPAPTM_BASE = "https://otp.aptm.io.vn"


class OtpAptmError(RuntimeError):
    """Loi tam thoi khi goi otp.aptm.io.vn API (het kho, mang, 502, timeout...)."""


class OtpAptmFatalError(OtpAptmError):
    """Loi nghiem trong: sai API key, khoa tai khoan hoac het so du."""


@dataclass
class OtpAptmOrder:
    """1 don thue email @icloud.com nhan OTP cua otp.aptm.io.vn.

    Dinh dang luu trong gmail_otpaptm.txt:
        email|otpaptm|rental_id|created_at
    """

    email: str
    rental_id: str
    created_at: int = 0
    price: int = 0

    def to_line(self) -> str:
        return (
            f"{self.email.strip().lower()}|otpaptm|{str(self.rental_id).strip()}"
            f"|{int(self.created_at or 0)}"
        )


def parse_otpaptm_line(line: str) -> OtpAptmOrder | None:
    raw = (line or "").strip()
    if not raw or raw.startswith("#"):
        return None
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 2:
        return None
    email = parts[0].lower()
    if "@" not in email:
        return None
    if len(parts) >= 3 and parts[1].lower() == "otpaptm":
        rental_id = parts[2]
        try:
            created_at = int(parts[3]) if len(parts) >= 4 and parts[3] else 0
        except ValueError:
            created_at = 0
    elif len(parts) == 2 or (len(parts) >= 2 and parts[1].isdigit()):
        # Ho tro dinh dang rut gon email|rental_id[|created_at]
        rental_id = parts[1]
        try:
            created_at = int(parts[2]) if len(parts) >= 3 and parts[2] else 0
        except ValueError:
            created_at = 0
    else:
        return None
    if not rental_id:
        return None
    return OtpAptmOrder(
        email=email,
        rental_id=str(rental_id),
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


def _is_fatal_message(msg: str) -> bool:
    low = (msg or "").strip().lower()
    return any(
        k in low
        for k in (
            "api key không hợp lệ",
            "api key khong hop le",
            "invalid api key",
            "unauthorized",
            "bị khoá",
            "bị khóa",
            "bi khoa",
            "không đủ số dư",
            "khong du so du",
            "số dư không đủ",
            "hết số dư",
            "insufficient balance",
            "insufficientbalance",
        )
    )


def _is_terminal_status(status: str, msg: str) -> bool:
    s = (status or "").strip().lower()
    m = (msg or "").strip().lower()
    if s in ("refunded", "cancelled", "canceled", "expired", "failed", "disabled", "not_found", "closed"):
        return True
    return any(
        k in m
        for k in (
            "đã hoàn tiền",
            "da hoan tien",
            "đã hủy",
            "đã huỷ",
            "hết hạn",
            "het han",
            "không tìm thấy đơn",
            "khong tim thay don",
            "not found",
            "refunded",
            "expired",
            "cancelled",
            "canceled",
        )
    )


def is_otpaptm_out_of_stock(msg: str) -> bool:
    low = (msg or "").strip().lower()
    return any(
        k in low
        for k in (
            "hết kho",
            "het kho",
            "hết hàng",
            "het hang",
            "hết mail",
            "het mail",
            "vừa hết",
            "vua het",
            "tạm hết",
            "tam het",
            "hồi lượt",
            "hoi luot",
            "chờ apple",
            "cho apple",
            "bơm lại",
            "bom lai",
            "không đủ mail",
            "khong du mail",
            "out of stock",
            "outofstock",
            "no email available",
            "stock",
        )
    )


class OtpAptmClient:
    """HTTP client cho https://otp.aptm.io.vn/api/v1."""

    def __init__(
        self,
        api_key: str,
        base: str = DEFAULT_OTPAPTM_BASE,
        timeout: float = 25.0,
    ):
        self.api_key = (api_key or "").strip()
        raw_base = (base or DEFAULT_OTPAPTM_BASE).strip().rstrip("/")
        if raw_base.endswith("/api/v1"):
            raw_base = raw_base[:-7]
        self.base = raw_base or DEFAULT_OTPAPTM_BASE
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

    def _get_json(self, path: str, params: dict | None = None) -> dict:
        if not self.api_key:
            raise OtpAptmFatalError("Chưa nhập OtpAPTM API Key (ic_...).")
        q = dict(params or {})
        q["api_key"] = self.api_key
        url = f"{self.base}/api/v1/{path.lstrip('/')}"
        try:
            resp = self.session.get(url, params=q, timeout=self.timeout)
        except Exception as exc:
            raise OtpAptmError(f"Lỗi mạng khi gọi otp.aptm.io.vn ({path}): {exc}") from exc

        try:
            body = resp.json()
            if not isinstance(body, dict):
                body = {"success": False, "detail": f"Unexpected JSON: {str(body)[:160]}"}
        except Exception:
            body = {"success": False, "detail": f"HTTP {resp.status_code}: {resp.text[:160]}"}

        msg = str(body.get("detail") or body.get("message") or body.get("error") or "").strip()
        if resp.status_code in (401, 403):
            raise OtpAptmFatalError(f"OtpAPTM từ chối xác thực: {msg or f'HTTP {resp.status_code}'}")
        if resp.status_code >= 500:
            raise OtpAptmError(f"Lỗi máy chủ OtpAPTM (HTTP {resp.status_code}): {msg}")
        if resp.status_code >= 400:
            if _is_fatal_message(msg):
                raise OtpAptmFatalError(f"OtpAPTM: {msg}")
            raise OtpAptmError(f"OtpAPTM (HTTP {resp.status_code}): {msg or 'Yêu cầu thất bại'}")
        return body

    def balance(self) -> dict:
        """GET /api/v1/balance?api_key=... -> {username, balance, price_per_email, stock}."""
        body = self._get_json("/balance")
        if body.get("success") is not True:
            msg = str(body.get("detail") or body.get("message") or "Không đọc được số dư OtpAPTM")
            if _is_fatal_message(msg):
                raise OtpAptmFatalError(f"OtpAPTM: {msg}")
            raise OtpAptmError(f"OtpAPTM: {msg}")
        try:
            bal = int(float(body.get("balance") or 0))
        except (TypeError, ValueError):
            bal = 0
        try:
            price = int(float(body.get("price_per_email") or 0))
        except (TypeError, ValueError):
            price = 0
        try:
            stock = int(float(body.get("stock") or 0))
        except (TypeError, ValueError):
            stock = 0
        return {
            "username": str(body.get("username") or ""),
            "balance": bal,
            "price_per_email": price,
            "stock": stock,
        }

    def rent(self, count: int = 1) -> tuple[list[OtpAptmOrder], dict]:
        """GET /api/v1/rent?api_key=...&count=... -> (orders, meta)."""
        qty = max(1, min(int(count or 1), 50))
        body = self._get_json("/rent", params={"count": qty})
        if body.get("success") is not True:
            msg = str(body.get("detail") or body.get("message") or "Không thuê được email OtpAPTM")
            if _is_fatal_message(msg):
                raise OtpAptmFatalError(f"OtpAPTM: {msg}")
            raise OtpAptmError(f"OtpAPTM: {msg}")
        raw_items = body.get("data")
        if not isinstance(raw_items, list):
            raw_items = [raw_items] if isinstance(raw_items, dict) else []
        now_ts = int(time.time())
        orders: list[OtpAptmOrder] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            email = str(item.get("email") or "").strip().lower()
            rental_id = str(item.get("rental_id") or item.get("id") or "").strip()
            if "@" not in email or not rental_id:
                continue
            try:
                price = int(float(item.get("price") or 0))
            except (TypeError, ValueError):
                price = 0
            orders.append(
                OtpAptmOrder(
                    email=email,
                    rental_id=rental_id,
                    created_at=now_ts,
                    price=price,
                )
            )
        try:
            new_bal = int(float(body.get("balance"))) if body.get("balance") is not None else None
        except (TypeError, ValueError):
            new_bal = None
        total_vnd = sum(int(o.price or 0) for o in orders)
        meta = {
            "requested": qty,
            "delivered": len(orders),
            "total_vnd": total_vnd,
            "balance": new_bal,
        }
        return orders, meta

    def get_otp(self, email: str = "", rental_id: str = "") -> tuple[str, str, str, list[str], bool]:
        """GET /api/v1/otp?api_key=...&rental_id=... (hoac email=...).

        Tra ve: (otp_6_digits, status, subject, verify_links, is_terminal).
        """
        params: dict[str, str] = {}
        rid = str(rental_id or "").strip()
        addr = (email or "").strip().lower()
        if rid:
            params["rental_id"] = rid
        elif addr:
            params["email"] = addr
        else:
            raise OtpAptmError("Thiếu email hoặc rental_id khi lấy OTP OtpAPTM.")

        body = self._get_json("/otp", params=params)
        status = str(body.get("status") or "").strip().lower()
        msg = str(body.get("detail") or body.get("message") or status or "waiting").strip()
        if body.get("success") is not True:
            if _is_fatal_message(msg):
                raise OtpAptmFatalError(f"OtpAPTM: {msg}")
            return "", status or "waiting", "", [], _is_terminal_status(status, msg)

        if _is_terminal_status(status, msg):
            return "", status or msg, "", [], True

        raw_otp = body.get("otp") or body.get("code") or ""
        otp_6 = _extract_6_digit(str(raw_otp))
        subject = str(body.get("subject") or "").strip()
        raw_links = body.get("verify_links")
        links = [str(u).strip() for u in raw_links if str(u).strip()] if isinstance(raw_links, list) else []
        if otp_6:
            return otp_6, status or "otp_received", subject, links, False
        return "", status or "waiting", subject, links, False

    def refund(self, rental_id: str) -> tuple[bool, str, dict]:
        """GET /api/v1/refund?api_key=...&rental_id=... -> (ok, message, body)."""
        rid = str(rental_id or "").strip()
        if not rid:
            return False, "Thiếu rental_id", {}
        body = self._get_json("/refund", params={"rental_id": rid})
        ok = body.get("success") is True
        msg = str(body.get("detail") or body.get("message") or ("Đã hoàn tiền" if ok else "Không hoàn tiền được"))
        return ok, msg, body


class OtpAptmMailbox:
    """Bo doc OTP cho email @icloud.com tu otp.aptm.io.vn (tuong thich RoutedMailbox)."""

    def __init__(
        self,
        api_key: str,
        base: str = DEFAULT_OTPAPTM_BASE,
        accounts: dict[str, OtpAptmOrder] | None = None,
        poll: float = 2.5,
        timeout: float = 60.0,
    ):
        self.client = OtpAptmClient(api_key=api_key, base=base)
        self.poll = max(2.0, float(poll))
        self.timeout = max(20.0, float(timeout))
        self._lock = threading.Lock()
        self.accounts: dict[str, OtpAptmOrder] = {}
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

    def add_accounts(self, orders: list[OtpAptmOrder]) -> None:
        with self._lock:
            for o in orders:
                self.accounts[o.email.strip().lower()] = o

    def has_account(self, address: str) -> bool:
        with self._lock:
            return (address or "").strip().lower() in self.accounts

    def _get_order(self, address: str) -> OtpAptmOrder:
        low = (address or "").strip().lower()
        with self._lock:
            order = self.accounts.get(low)
        if order is None:
            raise MailError(f"Không tìm thấy rental_id OtpAPTM cho {low}")
        return order

    def cursor(self, address: str) -> str:
        low = (address or "").strip().lower()
        order = self._get_order(low)
        try:
            otp, _status, _subj, _links, _term = self.client.get_otp(
                email=order.email,
                rental_id=order.rental_id,
            )
            if otp:
                with self._lock:
                    self._last_code[low] = otp
                    self._seen_codes.setdefault(low, set()).add(otp)
                return otp
        except Exception:
            pass
        with self._lock:
            return self._last_code.get(low, "")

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
        prev_code = (since or "").strip()

        consec_term = 0
        while time.time() < deadline:
            if self.abort_event is not None and self.abort_event.is_set():
                raise MailError("Đã dừng ngay theo yêu cầu")
            try:
                otp, status, _subj, _links, is_term = self.client.get_otp(
                    email=order.email,
                    rental_id=order.rental_id,
                )
            except OtpAptmFatalError:
                raise
            except OtpAptmError:
                self._sleep_or_abort(self.poll)
                continue

            if otp:
                with self._lock:
                    seen = self._seen_codes.get(low, set())
                    if otp != prev_code and otp not in seen:
                        self._last_code[low] = otp
                        self._seen_codes.setdefault(low, set()).add(otp)
                        return otp

            if is_term:
                consec_term += 1
                if consec_term >= 2:
                    raise MailError(f"Đơn OtpAPTM đã hết hạn/hủy ({status}) cho {low}")
            else:
                consec_term = 0

            self._sleep_or_abort(self.poll)

        raise MailError(f"Hết {int(wait_limit)}s không thấy mã OTP OtpAPTM cho {low}")
