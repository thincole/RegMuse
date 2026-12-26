"""otpcodesms.site API client & multi-OTP mailbox adapter for Gmail V1-V5 rentals.

Postman API docs: https://documenter.getpostman.com/view/52706314/2sBYAuRWHZ
Base URL: https://otpcodesms.site/api (all GET requests, auth via &key=<API_KEY>)

Endpoints:
  - Balance:  ?action=get_balance&key=...
  - Gmail V1: get_mail_services, get_mail(&service=&domain=gmail.com), get_mail_code(&id=), cancel_mail(&id=)
  - Gmail V2: get_mail_services_2, get_mail_2(&service=), get_mail_code_2(&id=)   [handle TOO_FAST]
  - Gmail V3: get_mail_services_3, get_mail_3(&service=), get_mail_code_3(&id=)   [max 1h30m / 100 OTPs]
  - Gmail V4: get_mail_services_4, get_mail_4(&service=), get_mail_code_4(&id=)
  - Gmail V5: get_mail_services_5, get_mail_5(&service=), get_mail_code_5(&id=)
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass

import requests

from mailbox import MailError

DEFAULT_OTPCODESMS_BASE = "https://otpcodesms.com"
DEFAULT_OTPCODESMS_VERSION = "v4"
DEFAULT_OTPCODESMS_DOMAIN = "gmail.com"
DEFAULT_OTPCODESMS_SERVICE = "museai"

# version -> (list_services_action, rent_action, get_code_action, cancel_action)
VERSION_ACTIONS: dict[str, tuple[str, str, str, str]] = {
    "v1": ("get_mail_services", "get_mail", "get_mail_code", "cancel_mail"),
    "v2": ("get_mail_services_2", "get_mail_2", "get_mail_code_2", ""),
    "v3": ("get_mail_services_3", "get_mail_3", "get_mail_code_3", ""),
    "v4": ("get_mail_services_4", "get_mail_4", "get_mail_code_4", ""),
    "v5": ("get_mail_services_5", "get_mail_5", "get_mail_code_5", ""),
}

OTPCODESMS_VERSIONS: tuple[str, ...] = ("v1", "v2", "v3", "v4", "v5")


def normalize_version(version: str) -> str:
    raw = str(version or DEFAULT_OTPCODESMS_VERSION).strip().lower()
    if raw in VERSION_ACTIONS:
        return raw
    if raw in ("1", "2", "3", "4", "5"):
        return f"v{raw}"
    return DEFAULT_OTPCODESMS_VERSION


class OtpCodeSmsError(RuntimeError):
    """Loi tam thoi khi goi otpcodesms.site API (het kho, mang, timeout, TOO_FAST...)."""


class OtpCodeSmsFatalError(OtpCodeSmsError):
    """Loi nghiem trong: sai API key, khoa tai khoan hoac het so du."""


@dataclass
class OtpCodeSmsOrder:
    """1 don thue Gmail nhan OTP cua otpcodesms.site (V1-V5).

    Dinh dang luu trong gmail_otpcodesms.txt:
        email|otpcodesms|request_id|version|service|created_at
    """

    email: str
    request_id: str
    version: str = DEFAULT_OTPCODESMS_VERSION
    service: str = DEFAULT_OTPCODESMS_SERVICE
    created_at: int = 0
    price: int = 0
    timeout_minutes: int = 0

    def to_line(self) -> str:
        ver = normalize_version(self.version)
        svc = str(self.service or "").strip()
        return (
            f"{self.email.strip().lower()}|otpcodesms|{str(self.request_id).strip()}"
            f"|{ver}|{svc}|{int(self.created_at or 0)}"
        )


def parse_otpcodesms_line(line: str) -> OtpCodeSmsOrder | None:
    raw = (line or "").strip()
    if not raw or raw.startswith("#"):
        return None
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 3:
        return None
    email = parts[0].lower()
    if "@" not in email:
        return None
    if parts[1].lower() != "otpcodesms":
        return None
    request_id = parts[2]
    if not request_id:
        return None
    version = normalize_version(parts[3]) if len(parts) >= 4 and parts[3] else DEFAULT_OTPCODESMS_VERSION
    service = parts[4] if len(parts) >= 5 else ""
    try:
        created_at = int(parts[5]) if len(parts) >= 6 and parts[5] else 0
    except ValueError:
        created_at = 0
    return OtpCodeSmsOrder(
        email=email,
        request_id=str(request_id),
        version=version,
        service=str(service or "").strip(),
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


def _parse_int(val, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _extract_message(body: dict) -> str:
    parts = [
        body.get("message"),
        body.get("detail"),
        body.get("error"),
        body.get("msg"),
        body.get("code"),
    ]
    for p in parts:
        txt = str(p or "").strip()
        if txt:
            return txt
    return ""


def _is_too_fast(body: dict, msg: str) -> bool:
    for raw in (msg, body.get("status"), body.get("error"), body.get("code"), body.get("otp_code")):
        low = str(raw or "").strip().lower()
        if "too_fast" in low or "too fast" in low or "quá nhanh" in low or "qua nhanh" in low:
            return True
    return False


def _is_fatal_message(msg: str) -> bool:
    low = (msg or "").strip().lower()
    return any(
        k in low
        for k in (
            "invalid key",
            "invalid_key",
            "invalid api key",
            "api key không hợp lệ",
            "api key khong hop le",
            "sai api key",
            "key không đúng",
            "key khong dung",
            "unauthorized",
            "forbidden",
            "bị khoá",
            "bị khóa",
            "bi khoa",
            "tài khoản bị khóa",
            "không đủ tiền",
            "khong du tien",
            "không đủ số dư",
            "khong du so du",
            "số dư không đủ",
            "hết số dư",
            "het so du",
            "insufficient balance",
            "insufficient_balance",
            "not enough balance",
            "balance not enough",
        )
    )


def _is_terminal_status(status: str, msg: str) -> bool:
    s = (status or "").strip().lower()
    m = (msg or "").strip().lower()
    if s in (
        "cancelled",
        "canceled",
        "expired",
        "refunded",
        "failed",
        "completed",
        "timeout",
        "timed_out",
        "closed",
        "not_found",
        "done",
    ):
        return True
    return any(
        k in m
        for k in (
            "đã hủy",
            "đã huỷ",
            "da huy",
            "hết hạn",
            "het han",
            "đã hoàn tiền",
            "da hoan tien",
            "không tìm thấy đơn",
            "khong tim thay don",
            "không tìm thấy",
            "not found",
            "expired",
            "refunded",
            "cancelled",
            "canceled",
            "timeout",
        )
    )


def is_otpcodesms_out_of_stock(msg: str) -> bool:
    low = (msg or "").strip().lower()
    return any(
        k in low
        for k in (
            "hết hàng",
            "het hang",
            "hết kho",
            "het kho",
            "hết mail",
            "het mail",
            "hết email",
            "het email",
            "tạm hết",
            "tam het",
            "vừa hết",
            "vua het",
            "không đủ mail",
            "khong du mail",
            "không còn mail",
            "khong con mail",
            "no mail",
            "no_mail",
            "no stock",
            "no_stock",
            "out of stock",
            "out_of_stock",
            "outofstock",
            "stock empty",
            "empty stock",
            "count=0",
            "stock=0",
            "unavailable",
        )
    )


class OtpCodeSmsClient:
    """HTTP client cho https://otpcodesms.site/api (Gmail V1-V5)."""

    def __init__(
        self,
        api_key: str,
        base: str = DEFAULT_OTPCODESMS_BASE,
        timeout: float = 25.0,
    ):
        self.api_key = (api_key or "").strip()
        raw_base = (base or DEFAULT_OTPCODESMS_BASE).strip().rstrip("/")
        if raw_base.lower().endswith("/api"):
            raw_base = raw_base[:-4]
        # otpcodesms.site hien loi DNS (SERVFAIL) -> tu chuyen sang ten mien hoat dong otpcodesms.com
        if "otpcodesms.site" in raw_base.lower():
            raw_base = "https://otpcodesms.com"
        self.base = raw_base or DEFAULT_OTPCODESMS_BASE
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

    def _get_json(self, action: str, params: dict | None = None):
        if not self.api_key:
            raise OtpCodeSmsFatalError("Chưa nhập OtpCodeSMS API Key.")
        q: dict[str, str] = {"action": action, "key": self.api_key}
        if params:
            for k, v in params.items():
                if v is not None and str(v) != "":
                    q[k] = str(v)
        url = f"{self.base}/api"
        try:
            resp = self.session.get(url, params=q, timeout=self.timeout)
        except Exception as exc:
            raise OtpCodeSmsError(f"Lỗi mạng khi gọi {self.base} ({action}): {exc}") from exc

        try:
            body = resp.json()
        except Exception:
            text = (resp.text or "").strip()
            body = {"success": False, "message": f"HTTP {resp.status_code}: {text[:180]}"}

        if isinstance(body, dict):
            msg = _extract_message(body)
        else:
            msg = ""

        if resp.status_code in (401, 403):
            raise OtpCodeSmsFatalError(f"OtpCodeSMS từ chối xác thực: {msg or f'HTTP {resp.status_code}'}")
        if resp.status_code >= 500:
            raise OtpCodeSmsError(f"Lỗi máy chủ OtpCodeSMS (HTTP {resp.status_code}): {msg}")
        if resp.status_code >= 400:
            if _is_fatal_message(msg):
                raise OtpCodeSmsFatalError(f"OtpCodeSMS: {msg}")
            raise OtpCodeSmsError(f"OtpCodeSMS (HTTP {resp.status_code}): {msg or 'Yêu cầu thất bại'}")
        return body

    def balance(self) -> int:
        """GET /api?action=get_balance&key=... -> int (VND)."""
        body = self._get_json("get_balance")
        if not isinstance(body, dict):
            raise OtpCodeSmsError(f"OtpCodeSMS get_balance trả về dữ liệu lạ: {type(body).__name__}")
        if body.get("success") is False:
            msg = _extract_message(body) or "Không đọc được số dư OtpCodeSMS"
            if _is_fatal_message(msg):
                raise OtpCodeSmsFatalError(f"OtpCodeSMS: {msg}")
            raise OtpCodeSmsError(f"OtpCodeSMS: {msg}")
        return _parse_int(body.get("balance", body.get("money")), 0)

    def list_services(self, version: str = DEFAULT_OTPCODESMS_VERSION) -> list[dict]:
        """Lay danh sach dich vu Gmail theo kenh v1..v5."""
        ver = normalize_version(version)
        list_action = VERSION_ACTIONS[ver][0]
        body = self._get_json(list_action)
        raw_items: list = []
        if isinstance(body, list):
            raw_items = body
        elif isinstance(body, dict):
            if body.get("success") is False:
                msg = _extract_message(body) or f"Không lấy được dịch vụ Gmail {ver.upper()}"
                if _is_fatal_message(msg):
                    raise OtpCodeSmsFatalError(f"OtpCodeSMS: {msg}")
                raise OtpCodeSmsError(f"OtpCodeSMS ({ver.upper()}): {msg}")
            for key in ("data", "services", "items"):
                val = body.get(key)
                if isinstance(val, list):
                    raw_items = val
                    break
        out: list[dict] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            svc_code = str(item.get("service") if item.get("service") is not None else item.get("id") or "").strip()
            if not svc_code:
                continue
            raw_stock = item.get("stock")
            if raw_stock is None:
                raw_stock = item.get("count")
            stock = _parse_int(raw_stock, -1) if raw_stock is not None else -1
            out.append(
                {
                    "version": ver,
                    "service": svc_code,
                    "name": str(item.get("name") or svc_code).strip(),
                    "domain": str(item.get("domain") or DEFAULT_OTPCODESMS_DOMAIN).strip().lower(),
                    "price": _parse_int(item.get("price"), 0),
                    "stock": stock,
                    "timeout_minutes": _parse_int(item.get("timeout_minutes"), 0),
                    "status": str(item.get("status") or "active").strip().lower(),
                }
            )
        return out

    def rent(
        self,
        service: str,
        version: str = DEFAULT_OTPCODESMS_VERSION,
        domain: str = DEFAULT_OTPCODESMS_DOMAIN,
        count: int = 1,
    ) -> tuple[list[OtpCodeSmsOrder], dict]:
        """Thue 1..50 Gmail tren kenh v1..v5 (goi tuan tu tung don).

        Giu lai toan bo don da tru tien neu don sau gap loi het hang/het so du.
        """
        ver = normalize_version(version)
        svc = str(service or "").strip()
        if not svc:
            raise OtpCodeSmsError(
                f"Chưa chọn/nhập mã dịch vụ OtpCodeSMS Gmail {ver.upper()}. "
                "Hãy bấm 'Check dư / DV' rồi chọn dịch vụ."
            )
        dom = str(domain or DEFAULT_OTPCODESMS_DOMAIN).strip().lower() or DEFAULT_OTPCODESMS_DOMAIN
        qty = max(1, min(int(count or 1), 50))
        rent_action = VERSION_ACTIONS[ver][1]
        params: dict[str, str] = {"service": svc}
        if ver == "v1":
            params["domain"] = dom

        orders: list[OtpCodeSmsOrder] = []
        partial_error = ""
        fatal_error = ""
        now_ts = int(time.time())

        for i in range(qty):
            if i > 0:
                time.sleep(0.25)
            try:
                body = self._get_json(rent_action, params=params)
                if not isinstance(body, dict):
                    raise OtpCodeSmsError(f"OtpCodeSMS {rent_action} trả về dữ liệu lạ: {type(body).__name__}")
                if body.get("success") is not True:
                    msg = _extract_message(body) or f"Không thuê được Gmail {ver.upper()} ({svc})"
                    if _is_fatal_message(msg):
                        raise OtpCodeSmsFatalError(f"OtpCodeSMS: {msg}")
                    raise OtpCodeSmsError(f"OtpCodeSMS ({ver.upper()}): {msg}")
                email = str(body.get("mail") or body.get("email") or "").strip().lower()
                request_id = str(body.get("request_id") or body.get("id") or "").strip()
                if "@" not in email or not request_id:
                    raise OtpCodeSmsError(
                        f"OtpCodeSMS ({ver.upper()}) thiếu mail/request_id: {str(body)[:160]}"
                    )
                orders.append(
                    OtpCodeSmsOrder(
                        email=email,
                        request_id=request_id,
                        version=ver,
                        service=svc,
                        created_at=now_ts,
                        price=_parse_int(body.get("price"), 0),
                        timeout_minutes=_parse_int(body.get("timeout_minutes"), 0),
                    )
                )
            except OtpCodeSmsFatalError as exc:
                if orders:
                    fatal_error = str(exc)
                    partial_error = str(exc)
                    break
                raise
            except Exception as exc:
                if orders:
                    partial_error = str(exc)
                    break
                raise

        total_vnd = sum(int(o.price or 0) for o in orders)
        meta = {
            "version": ver,
            "service": svc,
            "domain": dom,
            "requested": qty,
            "delivered": len(orders),
            "total_vnd": total_vnd,
            "partial_error": partial_error,
            "fatal_error": fatal_error,
        }
        return orders, meta

    def get_otp(self, request_id: str, version: str = DEFAULT_OTPCODESMS_VERSION) -> tuple[str, str, int, bool]:
        """Lay OTP moi nhat cua 1 don Gmail V1-V5.

        Tra ve: (otp_6_digits, status, otp_count, is_terminal).
        """
        rid = str(request_id or "").strip()
        if not rid:
            raise OtpCodeSmsError("Thiếu request_id khi lấy OTP OtpCodeSMS.")
        ver = normalize_version(version)
        otp_action = VERSION_ACTIONS[ver][2]
        body = self._get_json(otp_action, params={"id": rid})
        if not isinstance(body, dict):
            return "", "waiting", 0, False

        status = str(body.get("status") or "").strip().lower()
        msg = _extract_message(body)
        raw_otp = str(body.get("otp_code") or body.get("otp") or body.get("code") or "").strip()
        otp_count = _parse_int(body.get("otp_count"), 0)

        if _is_too_fast(body, msg):
            return "", "too_fast", otp_count, False

        if _is_fatal_message(msg):
            raise OtpCodeSmsFatalError(f"OtpCodeSMS: {msg}")

        # Gmail V3 tra success=false khi otp_code="is_coming" & status="WaitingFirstOtp" -> KHONG phai loi
        waiting_token = raw_otp.lower() in ("", "is_coming", "waiting", "none", "null")
        if _is_terminal_status(status, msg):
            return "", status or msg or "expired", otp_count, True

        if waiting_token:
            return "", status or "waiting", otp_count, False

        otp_6 = _extract_6_digit(raw_otp)
        if otp_6:
            return otp_6, status or "active", otp_count, False

        if body.get("success") is False and msg:
            return "", status or msg, otp_count, _is_terminal_status(status, msg)
        return "", status or "waiting", otp_count, False

    def cancel(self, request_id: str, version: str = DEFAULT_OTPCODESMS_VERSION) -> tuple[bool, str, dict]:
        """Huy don Gmail V1 (chi sau 120s va khi chua co OTP dau tien)."""
        ver = normalize_version(version)
        cancel_action = VERSION_ACTIONS[ver][3]
        if not cancel_action:
            return False, f"Kênh {ver.upper()} không hỗ trợ hủy đơn qua API.", {}
        rid = str(request_id or "").strip()
        if not rid:
            return False, "Thiếu request_id", {}
        body = self._get_json(cancel_action, params={"id": rid})
        if not isinstance(body, dict):
            return False, f"Phản hồi hủy lạ: {str(body)[:120]}", {}
        ok = body.get("success") is True
        msg = _extract_message(body) or ("Đã gửi lệnh hủy" if ok else "Không hủy được đơn")
        return ok, msg, body


def _parse_cursor(since: str) -> tuple[int | None, str]:
    raw = str(since or "").strip()
    if not raw:
        return None, ""
    if ":" in raw:
        head, tail = raw.split(":", 1)
        if head.isdigit():
            return int(head), tail.strip()
    return None, raw


class OtpCodeSmsMailbox:
    """Bo doc OTP cho Gmail thue tu otpcodesms.site (tuong thich RoutedMailbox, ho tro multi-OTP)."""

    def __init__(
        self,
        api_key: str,
        base: str = DEFAULT_OTPCODESMS_BASE,
        accounts: dict[str, OtpCodeSmsOrder] | None = None,
        poll: float = 3.0,
        timeout: float = 60.0,
    ):
        self.client = OtpCodeSmsClient(api_key=api_key, base=base)
        self.poll = max(2.0, float(poll))
        self.timeout = max(20.0, float(timeout))
        self._lock = threading.Lock()
        self.accounts: dict[str, OtpCodeSmsOrder] = {}
        if accounts:
            for k, v in accounts.items():
                self.accounts[str(k).strip().lower()] = v
        self._seen_codes: dict[str, set[str]] = {}
        self._last_code: dict[str, str] = {}
        self._last_count: dict[str, int] = {}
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

    def add_accounts(self, orders: list[OtpCodeSmsOrder]) -> None:
        with self._lock:
            for o in orders:
                self.accounts[o.email.strip().lower()] = o

    def has_account(self, address: str) -> bool:
        with self._lock:
            return (address or "").strip().lower() in self.accounts

    def _get_order(self, address: str) -> OtpCodeSmsOrder:
        low = (address or "").strip().lower()
        with self._lock:
            order = self.accounts.get(low)
        if order is None:
            raise MailError(f"Không tìm thấy request_id OtpCodeSMS cho {low}")
        return order

    def cursor(self, address: str) -> str:
        low = (address or "").strip().lower()
        order = self._get_order(low)
        try:
            otp, _status, otp_cnt, _term = self.client.get_otp(
                request_id=order.request_id,
                version=order.version,
            )
            if otp or otp_cnt > 0:
                with self._lock:
                    if otp:
                        self._last_code[low] = otp
                        self._seen_codes.setdefault(low, set()).add(otp)
                    if otp_cnt > self._last_count.get(low, 0):
                        self._last_count[low] = otp_cnt
                    cur_cnt = self._last_count.get(low, 0)
                    cur_otp = self._last_code.get(low, "")
                return f"{cur_cnt}:{cur_otp}"
        except Exception:
            pass
        with self._lock:
            cur_cnt = self._last_count.get(low, 0)
            cur_otp = self._last_code.get(low, "")
        return f"{cur_cnt}:{cur_otp}" if (cur_cnt or cur_otp) else ""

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
        prev_cnt, prev_code = _parse_cursor(since)

        consec_term = 0
        while time.time() < deadline:
            if self.abort_event is not None and self.abort_event.is_set():
                raise MailError("Đã dừng ngay theo yêu cầu")
            try:
                otp, status, otp_cnt, is_term = self.client.get_otp(
                    request_id=order.request_id,
                    version=order.version,
                )
            except OtpCodeSmsFatalError:
                raise
            except OtpCodeSmsError:
                self._sleep_or_abort(self.poll)
                continue

            if status == "too_fast":
                self._sleep_or_abort(max(self.poll, 4.0))
                continue

            if otp:
                with self._lock:
                    seen = self._seen_codes.get(low, set())
                    count_advanced = (prev_cnt is not None and otp_cnt > prev_cnt) or (
                        prev_cnt is None and otp_cnt > self._last_count.get(low, 0)
                    )
                    is_fresh = count_advanced or (otp != prev_code and otp not in seen)
                    if is_fresh:
                        self._last_code[low] = otp
                        self._seen_codes.setdefault(low, set()).add(otp)
                        if otp_cnt > self._last_count.get(low, 0):
                            self._last_count[low] = otp_cnt
                        return otp

            if is_term:
                consec_term += 1
                if consec_term >= 2:
                    raise MailError(f"Đơn OtpCodeSMS đã hết hạn/hủy ({status}) cho {low}")
            else:
                consec_term = 0

            self._sleep_or_abort(self.poll)

        raise MailError(f"Hết {int(wait_limit)}s không thấy mã OTP OtpCodeSMS cho {low}")
