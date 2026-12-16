"""Tich hop OtpGmail.net Public API v1:
- Thue mail le: GET /v1/services, POST /v1/orders, GET /v1/orders, GET /v1/orders/{id},
  POST /v1/orders/status, POST /v1/orders/{id}/next-code, POST /v1/orders/{id}/cancel.
- Thue theo lo (Batch): GET /v1/batches, GET /v1/batches/{id}, GET /v1/batches/{id}/mails/{mailId}/codes & proxyUrl.
- So du chung: GET /v1/balance.
"""
from __future__ import annotations

import html
import re
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import requests

from mailbox import CODE_RE, MailError

OTPGMAIL_API_BASE = "https://otpgmail.net"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_STYLE_RE = re.compile(r"(?is)<style.*?</style>")
_SCRIPT_RE = re.compile(r"(?is)<script.*?</script>")
_TAG_RE = re.compile(r"(?s)<[^>]+>")
_NEAR_CODE_RE = re.compile(
    r"(?i)(?:code|otp|mã|verification|security|xác\s*minh|confirm)[^0-9]{0,45}?(?<!\d)(\d{6})(?!\d)"
)
_FATAL_CODES = frozenset({"UNAUTHORIZED", "ACCOUNT_LOCKED", "INSUFFICIENT_BALANCE"})


class OtpGmailError(MailError):
    """Loi goi API OtpGmail.net."""


class OtpGmailTruncatedError(OtpGmailError):
    """Server OtpGmail nhan duoc thu nhung noi dung bi cat cut khong co ma 6 so -> nen bam Gui lai ma."""


class OtpGmailFatalError(MailError):
    """Loi nghiem trong cua OtpGmail.net (sai API key 401, khoa TK 403, het so du 402)."""


@dataclass
class OtpGmailService:
    code: str
    name: str
    price: int = 0
    stock: int = 0
    icloud_price: int | None = None
    icloud_stock: int = 0
    offers: list[dict[str, Any]] = field(default_factory=list)

    def min_offer(self, domain: str = "gmail.com") -> tuple[int, int]:
        """Tra ve (gia_re_nhat_con_hang_hoac_min, tong_ton) cho domain."""
        dom = (domain or "gmail.com").strip().lower()
        matched = [o for o in self.offers if str(o.get("domain") or "gmail.com").lower() == dom]
        if matched:
            total_stock = sum(int(o.get("stock") or 0) for o in matched)
            in_stock = [int(o.get("price") or 0) for o in matched if int(o.get("stock") or 0) > 0]
            prices = in_stock or [int(o.get("price") or 0) for o in matched]
            return (min(prices) if prices else 0, total_stock)
        if dom == "icloud.com":
            return (int(self.icloud_price or 0), int(self.icloud_stock or 0))
        return (int(self.price or 0), int(self.stock or 0))

    def label(self, domain: str = "gmail.com") -> str:
        price, stock = self.min_offer(domain)
        if price > 0:
            return f"{self.code} - {self.name} (từ {price:,}đ | tồn {stock:,})"
        return f"{self.code} - {self.name}"


@dataclass
class OtpGmailBatch:
    id: str
    service_code: str = ""
    service_name: str = ""
    domain: str = "gmail.com"
    warehouse: int = 1
    status: str = ""
    count_requested: int = 0
    count_received: int = 0
    count_charged: int = 0
    unit_price_vnd: int = 0
    charged_vnd: int = 0
    refund_vnd: int = 0
    hold_hours: int = 24
    expires_at: int = 0
    created_at: int = 0
    read_url: str = ""
    code_count: int = 0

    @property
    def is_active(self) -> bool:
        if self.status.lower() != "active":
            return False
        if self.expires_at > 0 and self.expires_at <= int(time.time()):
            return False
        return True

    def label(self) -> str:
        wh_txt = "iCloud" if self.warehouse == 3 or "icloud" in self.domain.lower() else "Gmail"
        st_txt = "còn hạn" if self.is_active else (self.status or "hết hạn")
        svc = self.service_name or self.service_code or "?"
        return f"{self.id} - {svc} ({wh_txt} | {self.count_received} mail | {st_txt})"


@dataclass
class OtpGmailBatchMail:
    """Dai dien 1 email OtpGmail (ho tro ca don le POST /v1/orders lan lo GET /v1/batches)."""

    email: str
    batch_id: str = ""
    mail_id: int = 0
    proxy_url: str = ""
    read_url: str = ""
    warehouse: int = 1
    expires_at: int = 0
    order_id: str = ""
    service: str = ""
    price: int = 0

    @property
    def is_order(self) -> bool:
        return bool(self.order_id)

    def can_poll_order(self) -> bool:
        return bool(self.order_id)

    def can_poll_api(self) -> bool:
        return bool(self.batch_id and self.mail_id > 0)

    def can_poll_proxy(self) -> bool:
        return bool(self.proxy_url and self.proxy_url.lower().startswith(("http://", "https://")))

    def to_line(self) -> str:
        addr = self.email.strip().lower()
        if self.order_id:
            return (
                f"{addr}|order|{self.order_id.strip()}|{self.service.strip()}|"
                f"{int(self.warehouse)}|{int(self.expires_at)}"
            )
        return (
            f"{addr}|{self.batch_id.strip()}|{int(self.mail_id)}|"
            f"{self.proxy_url.strip()}|{int(self.warehouse)}|{int(self.expires_at)}"
        )


def _strip_html(raw: str) -> str:
    text = _STYLE_RE.sub(" ", raw or "")
    text = _SCRIPT_RE.sub(" ", text)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def extract_otp_code(value: str, is_raw: bool = False) -> str:
    """Trich ma OTP 6 so tu truong code (ca dang ma truc tiep lan thu nguyen van isRaw=true)."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if not is_raw:
        if re.fullmatch(r"\d{6}", raw):
            return raw
        found = CODE_RE.findall(raw)
        if found:
            return found[0]
    plain = _strip_html(raw)
    low = plain.lower()
    if "forwarding" in low and ("confirm" in low or "chuyển tiếp" in low) and "meta" not in low and "muse" not in low:
        return ""
    near = _NEAR_CODE_RE.findall(plain)
    if near:
        return near[0]
    found = CODE_RE.findall(plain)
    return found[0] if found else ""


def parse_otpgmail_line(raw: str) -> OtpGmailBatchMail | None:
    """Doc 1 dong tu gmail_otpgmail.txt (hoac dan truc tiep tu web OtpGmail).

    Ho tro:
      1) Don le (POST /v1/orders): email|order|<orderId>|<service>|<warehouse>|<expires_at>
      2) Lo (GET /v1/batches):     email|<batch_id>|<mail_id>|<proxy_url>|<warehouse>|<expires_at>
      3) Dan tu web (Kho 1):       email|https://otpgmail.net/... hoac email----https://... hoac email<tab>https://...
    """
    line = (raw or "").strip()
    if not line or line.startswith("#"):
        return None
    if " #" in line:
        line = line.split(" #", 1)[0].strip()

    # Format dan web: email----url
    if "----" in line:
        parts = [p.strip() for p in line.split("----")]
        if len(parts) >= 2 and "@" in parts[0]:
            addr = parts[0].lower()
            url = next((p for p in parts[1:] if p.lower().startswith(("http://", "https://"))), "")
            if url:
                is_read_page = "/app/batch/" in url.lower()
                bid = url.rstrip("/").rsplit("/", 1)[-1] if is_read_page else ""
                return OtpGmailBatchMail(
                    email=addr,
                    batch_id=bid,
                    mail_id=0,
                    proxy_url="" if is_read_page else url,
                    read_url=url if is_read_page else "",
                    warehouse=3 if "icloud.com" in addr else 1,
                )
        return None

    # Format phan tach bang |
    if "|" in line:
        parts = [p.strip() for p in line.split("|")]
        addr = parts[0].lower()
        if "@" not in addr:
            return None
        # Dang don le: email|order|<orderId>[|<service>[|<warehouse>[|<expires_at>]]]
        if len(parts) >= 3 and parts[1].lower() == "order" and parts[2]:
            oid = parts[2]
            svc = parts[3] if len(parts) >= 4 else ""
            wh = 3 if "icloud.com" in addr else 1
            if len(parts) >= 5 and parts[4].isdigit():
                wh = int(parts[4])
            exp = int(parts[5]) if len(parts) >= 6 and parts[5].isdigit() else 0
            return OtpGmailBatchMail(
                email=addr,
                order_id=oid,
                service=svc,
                warehouse=wh,
                expires_at=exp,
            )
        # Dang email|https://... (2 cot)
        if len(parts) == 2 and parts[1].lower().startswith(("http://", "https://")):
            url = parts[1]
            is_read_page = "/app/batch/" in url.lower()
            bid = url.rstrip("/").rsplit("/", 1)[-1] if is_read_page else ""
            return OtpGmailBatchMail(
                email=addr,
                batch_id=bid,
                mail_id=0,
                proxy_url="" if is_read_page else url,
                read_url=url if is_read_page else "",
                warehouse=3 if "icloud.com" in addr else 1,
            )
        # Dang email|otpgmail (gan nhan thu cong)
        if len(parts) == 2 and parts[1].lower() in ("otpgmail", "otpgmail_batch", "otpgmail_order"):
            return OtpGmailBatchMail(
                email=addr,
                warehouse=3 if "icloud.com" in addr else 1,
            )
        # Dang lo day du: email|batch_id|mail_id[|proxy_url[|warehouse[|expires_at]]]
        if len(parts) >= 3 and parts[1] and parts[2].isdigit():
            batch_id = parts[1]
            mail_id = int(parts[2])
            proxy_url = parts[3] if len(parts) >= 4 else ""
            if proxy_url.lower() in ("none", "null", "-"):
                proxy_url = ""
            wh = 3 if "icloud.com" in addr else 1
            if len(parts) >= 5 and parts[4].isdigit():
                wh = int(parts[4])
            exp = int(parts[5]) if len(parts) >= 6 and parts[5].isdigit() else 0
            return OtpGmailBatchMail(
                email=addr,
                batch_id=batch_id,
                mail_id=mail_id,
                proxy_url=proxy_url,
                warehouse=wh,
                expires_at=exp,
            )
        return None

    # Format dan web: email<tab>https://... hoac email https://...
    m = re.match(r"^([^\s@]+@[^\s@]+)[\s,:;]+(https?://\S+)$", line, re.I)
    if m:
        addr = m.group(1).strip().lower()
        url = m.group(2).strip()
        is_read_page = "/app/batch/" in url.lower()
        bid = url.rstrip("/").rsplit("/", 1)[-1] if is_read_page else ""
        return OtpGmailBatchMail(
            email=addr,
            batch_id=bid,
            mail_id=0,
            proxy_url="" if is_read_page else url,
            read_url=url if is_read_page else "",
            warehouse=3 if "icloud.com" in addr else 1,
        )
    return None


def _parse_batch_obj(raw: dict[str, Any]) -> OtpGmailBatch:
    return OtpGmailBatch(
        id=str(raw.get("id") or "").strip(),
        service_code=str(raw.get("serviceCode") or "").strip(),
        service_name=str(raw.get("serviceName") or "").strip(),
        domain=str(raw.get("domain") or "gmail.com").strip().lower(),
        warehouse=int(raw.get("warehouse") or 1),
        status=str(raw.get("status") or "").strip().lower(),
        count_requested=int(raw.get("countRequested") or 0),
        count_received=int(raw.get("countReceived") or 0),
        count_charged=int(raw.get("countCharged") or 0),
        unit_price_vnd=int(raw.get("unitPriceVnd") or 0),
        charged_vnd=int(raw.get("chargedVnd") or 0),
        refund_vnd=int(raw.get("refundVnd") or 0),
        hold_hours=int(raw.get("holdHours") or 24),
        expires_at=int(raw.get("expiresAt") or 0),
        created_at=int(raw.get("createdAt") or 0),
        read_url=str(raw.get("readUrl") or "").strip(),
        code_count=int(raw.get("codeCount") or 0),
    )


def _parse_order_mail(raw: dict[str, Any]) -> OtpGmailBatchMail | None:
    addr = str(raw.get("email") or "").strip().lower()
    oid = str(raw.get("orderId") or raw.get("id") or "").strip()
    if "@" not in addr or not oid:
        return None
    return OtpGmailBatchMail(
        email=addr,
        order_id=oid,
        service=str(raw.get("service") or "").strip(),
        warehouse=int(raw.get("warehouse") or (3 if "icloud.com" in addr else 1)),
        expires_at=int(raw.get("rentExpiresAt") or raw.get("codeDeadlineAt") or 0),
        price=int(raw.get("price") or 0),
    )


class OtpGmailClient:
    """Client Public API /v1 cua otpgmail.net (dung requests + Browser UA de khong bi CDN 403)."""

    def __init__(self, api_key: str, base: str = OTPGMAIL_API_BASE, timeout: float = 25.0):
        self.api_key = (api_key or "").strip()
        self.base = (base or OTPGMAIL_API_BASE).strip().rstrip("/")
        self.timeout = max(5.0, float(timeout))
        self._local = threading.local()

    def _session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update(
                {
                    "User-Agent": BROWSER_UA,
                    "Accept": "application/json",
                }
            )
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

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        if not self.api_key:
            raise OtpGmailFatalError("Chưa nhập OtpGmail API Key (Authorization: Bearer og_...)")
        h = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": BROWSER_UA,
        }
        if extra:
            h.update(extra)
        return h

    def _request_raw(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: float | None = None,
        retries: int = 3,
    ) -> dict[str, Any]:
        url = f"{self.base}{path}"
        headers = self._headers(extra_headers)
        req_timeout = float(timeout) if timeout is not None else self.timeout
        last_err: Exception | None = None

        for attempt in range(max(1, int(retries))):
            try:
                resp = self._session().request(
                    method=method.upper(),
                    url=url,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=req_timeout,
                )
                status = resp.status_code
                data: dict[str, Any] | None = None
                try:
                    parsed = resp.json()
                    if isinstance(parsed, dict):
                        data = parsed
                except Exception:
                    data = None

                if data is not None and data.get("success") is True:
                    return data

                err_obj = data.get("error") if isinstance(data, dict) and isinstance(data.get("error"), dict) else {}
                code = str(err_obj.get("code") or "").strip().upper()
                msg = str(err_obj.get("message") or "").strip()
                retryable = bool(err_obj.get("retryable"))
                retry_after = err_obj.get("retryAfterSec")
                if retry_after is None and resp.headers.get("Retry-After"):
                    try:
                        retry_after = int(float(resp.headers.get("Retry-After", "0")))
                    except Exception:
                        retry_after = None

                if status == 401 or code == "UNAUTHORIZED":
                    raise OtpGmailFatalError(msg or "OtpGmail API Key không hợp lệ hoặc bị thiếu (401)")
                if status == 402 or code == "INSUFFICIENT_BALANCE":
                    raise OtpGmailFatalError(msg or "Số dư tài khoản OtpGmail không đủ (402)")
                if status == 403 and (code == "ACCOUNT_LOCKED" or "khóa" in msg.lower() or "locked" in msg.lower()):
                    raise OtpGmailFatalError(msg or "Tài khoản OtpGmail đang bị khóa (403)")
                if code in _FATAL_CODES:
                    raise OtpGmailFatalError(msg or f"OtpGmail lỗi {code}")

                detail = msg or (resp.text[:160].strip() if resp.text else f"HTTP {status}")
                tag = f"{code}: {detail}" if code else f"HTTP {status}: {detail}"
                err = OtpGmailError(f"OtpGmail {tag}")

                should_retry = (
                    attempt + 1 < retries
                    and (retryable or status in (429, 500, 502, 503, 504))
                )
                if should_retry:
                    wait_sec = float(retry_after) if retry_after is not None else (2.0 if status == 429 else 1.5)
                    time.sleep(max(1.0, min(wait_sec, 15.0)))
                    last_err = err
                    continue
                raise err
            except OtpGmailFatalError:
                raise
            except OtpGmailError as exc:
                last_err = exc
                if attempt + 1 >= retries:
                    raise
            except Exception as exc:
                last_err = OtpGmailError(f"Không kết nối được OtpGmail ({path}): {exc}")
                if attempt + 1 < retries:
                    time.sleep(1.5)
                    continue
                raise last_err from exc
        raise last_err or OtpGmailError(f"Gọi OtpGmail {path} thất bại")

    def _request_json(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: float | None = None,
        retries: int = 3,
    ) -> Any:
        raw = self._request_raw(
            method=method,
            path=path,
            params=params,
            json_body=json_body,
            extra_headers=extra_headers,
            timeout=timeout,
            retries=retries,
        )
        return raw.get("data")

    # ------------------------------------------------------------ chung
    def balance(self) -> int:
        """GET /v1/balance -> so du VND."""
        data = self._request_json("GET", "/v1/balance")
        if not isinstance(data, dict):
            raise OtpGmailError("Phản hồi /v1/balance không hợp lệ")
        return int(data.get("balance") or 0)

    def list_services(self) -> list[OtpGmailService]:
        """GET /v1/services -> danh sach dich vu kem gia/ton theo kho."""
        data = self._request_json("GET", "/v1/services")
        if not isinstance(data, list):
            return []
        out: list[OtpGmailService] = []
        for item in data:
            if not isinstance(item, dict) or not item.get("code"):
                continue
            ic = item.get("icloud") if isinstance(item.get("icloud"), dict) else None
            offers = [o for o in (item.get("offers") or []) if isinstance(o, dict)]
            out.append(
                OtpGmailService(
                    code=str(item.get("code") or "").strip(),
                    name=str(item.get("name") or "").strip(),
                    price=int(item.get("price") or 0),
                    stock=int(item.get("stock") or 0),
                    icloud_price=int(ic.get("price") or 0) if ic else None,
                    icloud_stock=int(ic.get("stock") or 0) if ic else 0,
                    offers=offers,
                )
            )
        return out

    # ------------------------------------------------------------ thue mail le (POST /v1/orders)
    def create_orders(
        self,
        service: str = "mta",
        quantity: int = 1,
        domain: str = "gmail.com",
        warehouse: int = 99,
        idempotency_key: str = "",
    ) -> tuple[list[OtpGmailBatchMail], dict[str, Any]]:
        """POST /v1/orders: thue 1..200 mail le. Dung Idempotency-Key chong tao don trung."""
        svc = (service or "mta").strip()
        qty = max(1, min(int(quantity), 200))
        dom = (domain or "gmail.com").strip().lower()
        wh = int(warehouse)
        idem = (idempotency_key or "").strip() or str(uuid.uuid4())
        body: dict[str, Any] = {
            "service": svc,
            "quantity": qty,
            "domain": dom,
            "warehouse": wh,
        }
        raw = self._request_raw(
            "POST",
            "/v1/orders",
            json_body=body,
            extra_headers={"Idempotency-Key": idem},
            timeout=max(self.timeout, 30.0),
            retries=3,
        )
        items = raw.get("data")
        if isinstance(items, dict):
            items = [items]
        mails: list[OtpGmailBatchMail] = []
        total_vnd = 0
        for item in (items or []):
            if not isinstance(item, dict):
                continue
            acc = _parse_order_mail(item)
            if acc is not None:
                mails.append(acc)
                total_vnd += acc.price
        meta = {
            "requested": qty,
            "delivered": len(mails),
            "total_vnd": total_vnd,
            "partial": raw.get("partial"),
            "idempotency_key": idem,
        }
        return mails, meta

    def list_orders(
        self,
        status: str = "waiting_code",
        limit: int = 100,
        max_pages: int = 3,
    ) -> list[OtpGmailBatchMail]:
        """GET /v1/orders -> liet ke don da thue (mac dinh don dang waiting_code)."""
        out: list[OtpGmailBatchMail] = []
        seen: set[str] = set()
        cursor = ""
        for _ in range(max(1, int(max_pages))):
            params: dict[str, Any] = {"limit": max(1, min(int(limit), 200))}
            if status:
                params["status"] = status.strip()
            if cursor:
                params["cursor"] = cursor
            raw = self._request_raw("GET", "/v1/orders", params=params)
            items = raw.get("data") or []
            for item in items:
                if not isinstance(item, dict):
                    continue
                acc = _parse_order_mail(item)
                if acc is not None and acc.order_id not in seen:
                    seen.add(acc.order_id)
                    out.append(acc)
            cursor = str(raw.get("nextCursor") or "").strip()
            if not cursor:
                break
        return out

    def list_reusable_orders(self, limit: int = 100, max_pages: int = 3) -> list[OtpGmailBatchMail]:
        """Liet ke tat ca don con song va mien phi OTP (waiting_code + completed chua bi chan/tinh phi), gom ca iCloud & Gmail."""
        candidates: list[OtpGmailBatchMail] = []
        seen: set[str] = set()
        cursor = ""
        for _ in range(max(1, int(max_pages))):
            params: dict[str, Any] = {"limit": max(1, min(int(limit), 200))}
            if cursor:
                params["cursor"] = cursor
            raw = self._request_raw("GET", "/v1/orders", params=params)
            items = raw.get("data") or []
            for item in items:
                if not isinstance(item, dict):
                    continue
                st = str(item.get("status") or "").lower()
                if st not in ("", "waiting_code", "completed"):
                    continue
                if item.get("nextCodeBlocked"):
                    continue
                fee_obj = item.get("nextCodeFee") if isinstance(item.get("nextCodeFee"), dict) else None
                if fee_obj and int(fee_obj.get("feePriceVnd") or 0) > 0:
                    continue
                acc = _parse_order_mail(item)
                if acc is not None and acc.order_id not in seen:
                    seen.add(acc.order_id)
                    candidates.append(acc)
            cursor = str(raw.get("nextCursor") or "").strip()
            if not cursor:
                break
        if not candidates:
            return []
        # Kiem tra nhanh hang loat qua POST /v1/orders/status (toi da 100 don/lan) de loc don da het cua so mien phi
        status_map: dict[str, dict[str, Any]] = {}
        try:
            for i in range(0, len(candidates), 100):
                chunk_ids = [c.order_id for c in candidates[i : i + 100]]
                for row in self.orders_status(chunk_ids):
                    oid = str(row.get("id") or row.get("orderId") or "").strip()
                    if oid:
                        status_map[oid] = row
        except Exception:
            status_map = {}
        alive: list[OtpGmailBatchMail] = []
        for acc in candidates:
            info = status_map.get(acc.order_id)
            if info:
                st = str(info.get("status") or "").lower()
                if st in ("cancelled", "expired"):
                    continue
                if info.get("nextCodeBlocked"):
                    continue
                fee_obj = info.get("nextCodeFee") if isinstance(info.get("nextCodeFee"), dict) else None
                if fee_obj and int(fee_obj.get("feePriceVnd") or 0) > 0:
                    continue
            alive.append(acc)
        return alive

    def get_order(self, order_id: str) -> dict[str, Any]:
        """GET /v1/orders/{id} -> trang thai don + mang otp[] (moi nhat o cuoi)."""
        oid = (order_id or "").strip()
        if not oid:
            raise OtpGmailError("Thiếu orderId OtpGmail")
        data = self._request_json("GET", f"/v1/orders/{oid}")
        return data if isinstance(data, dict) else {}

    def orders_status(self, order_ids: list[str]) -> list[dict[str, Any]]:
        """POST /v1/orders/status -> tra trang thai toi da 100 don trong 1 request."""
        ids = [str(x).strip() for x in (order_ids or []) if str(x).strip()][:100]
        if not ids:
            return []
        data = self._request_json("POST", "/v1/orders/status", json_body={"ids": ids})
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []

    def request_next_code(
        self,
        order_id: str,
        confirm_fee: bool = False,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """POST /v1/orders/{id}/next-code -> mo luot cho ma tiep theo tren cung mail (mien phi trong cua so)."""
        oid = (order_id or "").strip()
        if not oid:
            raise OtpGmailError("Thiếu orderId để xin mã tiếp")
        body: dict[str, Any] = {}
        if confirm_fee:
            body["confirmFee"] = True
        if refresh:
            body["refresh"] = True
        extra = {"Idempotency-Key": str(uuid.uuid4())} if confirm_fee else None
        data = self._request_json(
            "POST",
            f"/v1/orders/{oid}/next-code",
            json_body=body or None,
            extra_headers=extra,
            retries=1,
        )
        return data if isinstance(data, dict) else {}

    def cancel_order(self, order_id: str) -> dict[str, Any]:
        """POST /v1/orders/{id}/cancel -> huy don chua co OTP de hoan 100% tien."""
        oid = (order_id or "").strip()
        if not oid:
            raise OtpGmailError("Thiếu orderId để hủy đơn")
        data = self._request_json("POST", f"/v1/orders/{oid}/cancel", retries=2)
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------ thue theo lo (GET /v1/batches)
    def list_batches(
        self,
        page: int = 1,
        page_size: int = 20,
        only_active: bool = False,
    ) -> tuple[list[OtpGmailBatch], int]:
        """GET /v1/batches?page=...&pageSize=... (toi da 100)."""
        data = self._request_json(
            "GET",
            "/v1/batches",
            params={"page": max(1, int(page)), "pageSize": max(1, min(int(page_size), 100))},
        )
        if not isinstance(data, dict):
            return [], 0
        raw_items = data.get("items") or []
        batches = [_parse_batch_obj(it) for it in raw_items if isinstance(it, dict) and it.get("id")]
        if only_active:
            batches = [b for b in batches if b.is_active]
        total = int(data.get("total") or len(batches))
        return batches, total

    def get_batch(self, batch_id: str) -> tuple[OtpGmailBatch, list[OtpGmailBatchMail]]:
        """GET /v1/batches/{id} -> chi tiet lo + danh sach mails[]."""
        bid = (batch_id or "").strip()
        if not bid:
            raise OtpGmailError("Thiếu ID lô OtpGmail")
        if "/" in bid:
            bid = bid.rstrip("/").rsplit("/", 1)[-1].strip()
        data = self._request_json("GET", f"/v1/batches/{bid}")
        if not isinstance(data, dict):
            raise OtpGmailError(f"Phản hồi /v1/batches/{bid} không hợp lệ")
        batch = _parse_batch_obj(data)
        mails: list[OtpGmailBatchMail] = []
        for item in data.get("mails") or []:
            if not isinstance(item, dict):
                continue
            addr = str(item.get("email") or "").strip().lower()
            if "@" not in addr:
                continue
            mid = int(item.get("id") or 0)
            px_raw = item.get("proxyUrl")
            proxy_url = str(px_raw).strip() if px_raw else ""
            read_url = str(item.get("readUrl") or batch.read_url or "").strip()
            mails.append(
                OtpGmailBatchMail(
                    email=addr,
                    batch_id=batch.id or bid,
                    mail_id=mid,
                    proxy_url=proxy_url,
                    read_url=read_url,
                    warehouse=batch.warehouse or (3 if "icloud.com" in addr else 1),
                    expires_at=batch.expires_at,
                )
            )
        return batch, mails

    def get_mail_codes(self, batch_id: str, mail_id: int, poll: int = 1) -> dict[str, Any]:
        """GET /v1/batches/{id}/mails/{mailId}/codes?poll=0|1."""
        bid = (batch_id or "").strip()
        if not bid or int(mail_id) <= 0:
            raise OtpGmailError("Thiếu batch_id hoặc mail_id để đọc mã OtpGmail")
        data = self._request_json(
            "GET",
            f"/v1/batches/{bid}/mails/{int(mail_id)}/codes",
            params={"poll": 1 if poll else 0},
        )
        return data if isinstance(data, dict) else {}

    def read_proxy_url(self, proxy_url: str) -> dict[str, Any]:
        """GET proxyUrl (Kho 1 Gmail — khong can API key, tra {"status":1,"code":"...","all_codes":[...]})."""
        url = (proxy_url or "").strip()
        if not url:
            raise OtpGmailError("Thiếu proxyUrl")
        try:
            resp = self._session().get(
                url,
                headers={"User-Agent": BROWSER_UA, "Accept": "application/json"},
                timeout=self.timeout,
            )
            if resp.status_code == 429:
                raise OtpGmailError("OtpGmail proxyUrl rate limit (429)")
            if resp.status_code >= 400:
                raise OtpGmailError(f"OtpGmail proxyUrl HTTP {resp.status_code}")
            data = resp.json()
            return data if isinstance(data, dict) else {}
        except OtpGmailError:
            raise
        except Exception as exc:
            raise OtpGmailError(f"Lỗi đọc proxyUrl OtpGmail: {exc}") from exc


class OtpGmailMailbox:
    """Doc OTP cho email OtpGmail.net — ho tro ca don le (/v1/orders/{id}) lan lo (/v1/batches/... & proxyUrl).

    Tuong thich giao dien Mailbox (cursor / wait_code / reset_session / has_account) cua tool.
    """

    def __init__(
        self,
        api_key: str = "",
        base: str = OTPGMAIL_API_BASE,
        accounts: dict[str, OtpGmailBatchMail] | None = None,
        poll: float = 4.0,
        timeout: float = 150.0,
        auto_cancel_on_timeout: bool = True,
    ):
        self.api_key = (api_key or "").strip()
        self.base = (base or OTPGMAIL_API_BASE).strip().rstrip("/")
        self.poll = max(3.0, float(poll))
        self.timeout = float(timeout)
        self.auto_cancel_on_timeout = bool(auto_cancel_on_timeout)
        self.client = OtpGmailClient(api_key=self.api_key, base=self.base)
        self._lock = threading.Lock()
        self._accounts: dict[str, OtpGmailBatchMail] = {
            k.strip().lower(): v for k, v in (accounts or {}).items()
        }
        self._cursors: dict[str, tuple[int, int, set[tuple[int, str]], int]] = {}
        self._hydrated = False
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

    def has_account(self, address: str) -> bool:
        return (address or "").strip().lower() in self._accounts

    def add_accounts(self, mails: list[OtpGmailBatchMail]) -> None:
        with self._lock:
            for item in mails:
                addr = item.email.strip().lower()
                if addr:
                    self._accounts[addr] = item

    def sync_active_batches(self, max_batches: int = 10) -> list[OtpGmailBatchMail]:
        """Tu tai tat ca don dang mo (/v1/orders?status=waiting_code) va lo con han (/v1/batches)."""
        if not self.api_key:
            return []
        loaded: list[OtpGmailBatchMail] = []
        try:
            open_orders = self.client.list_orders(status="waiting_code", limit=100, max_pages=2)
            if open_orders:
                self.add_accounts(open_orders)
                loaded.extend(open_orders)
        except OtpGmailFatalError:
            raise
        except Exception:
            pass
        batches, _ = self.client.list_batches(page=1, page_size=min(max_batches, 50), only_active=True)
        for b in batches[:max_batches]:
            try:
                _, mails = self.client.get_batch(b.id)
                self.add_accounts(mails)
                loaded.extend(mails)
            except OtpGmailFatalError:
                raise
            except Exception:
                continue
        return loaded

    def _is_pollable(self, acc: OtpGmailBatchMail | None) -> bool:
        if acc is None:
            return False
        if self.api_key and (acc.can_poll_order() or acc.can_poll_api()):
            return True
        return acc.can_poll_proxy()

    def _resolve_account(self, address: str) -> OtpGmailBatchMail:
        key = (address or "").strip().lower()
        with self._lock:
            acc = self._accounts.get(key)
        if self._is_pollable(acc):
            assert acc is not None
            return acc
        if self.api_key and not self._hydrated:
            self._hydrated = True
            try:
                if acc is not None and acc.batch_id:
                    _, mails = self.client.get_batch(acc.batch_id)
                    self.add_accounts(mails)
                else:
                    self.sync_active_batches()
            except OtpGmailFatalError:
                raise
            except Exception:
                pass
            with self._lock:
                acc = self._accounts.get(key)
        if acc is None:
            raise OtpGmailError(f"Không có thông tin đơn/lô OtpGmail cho {address} (hãy bấm 'Thuê mail' hoặc 'Tải lô')")
        if not self._is_pollable(acc):
            raise OtpGmailError(
                f"Email {address} thiếu API Key hoặc orderId/batch_id/mail_id/proxyUrl để đọc mã OtpGmail"
            )
        return acc

    @staticmethod
    def _parse_order_otps(order_data: dict[str, Any]) -> list[tuple[int, str]]:
        out: list[tuple[int, str]] = []
        for item in order_data.get("otp") or []:
            if isinstance(item, dict):
                raw_code = str(item.get("code") or "")
                raw_text = str(item.get("text") or "")
                otp = extract_otp_code(raw_code, is_raw=bool(item.get("isRaw")))
                if not otp and raw_text:
                    otp = extract_otp_code(raw_text, is_raw=True)
                rec_at = int(item.get("receivedAt") or 0)
            else:
                otp = extract_otp_code(str(item), is_raw=False)
                rec_at = 0
            if otp:
                out.append((rec_at, otp))
        return out

    @staticmethod
    def _raw_item_count(meta: dict[str, Any]) -> int:
        if not isinstance(meta, dict):
            return 0
        if isinstance(meta.get("otp"), list):
            return len(meta["otp"])
        if isinstance(meta.get("codes"), list):
            return len(meta["codes"])
        return 0

    @staticmethod
    def _has_new_truncated_mail(meta: dict[str, Any], baseline_raw: int, since_ts: int) -> bool:
        """Phat hien server OtpGmail vua nhan 1 thu moi sau moc cursor nhung noi dung bi cat cut mat ma 6 so."""
        if not isinstance(meta, dict):
            return False
        raw_list = meta.get("otp") if isinstance(meta.get("otp"), list) else meta.get("codes")
        if not isinstance(raw_list, list) or len(raw_list) <= baseline_raw:
            return False
        for item in raw_list[baseline_raw:]:
            if not isinstance(item, dict):
                continue
            rec_at = int(item.get("receivedAt") or 0)
            if rec_at and rec_at < since_ts - 15:
                continue
            raw_code = str(item.get("code") or "")
            raw_text = str(item.get("text") or "")
            otp = extract_otp_code(raw_code, is_raw=bool(item.get("isRaw")))
            if not otp and raw_text:
                otp = extract_otp_code(raw_text, is_raw=True)
            if not otp and (raw_code.strip() or raw_text.strip()):
                return True
        return False

    def _fetch_entries(self, acc: OtpGmailBatchMail, poll: int = 1) -> tuple[list[tuple[int, str]], dict[str, Any]]:
        """Tra ve (danh_sach_(received_at, otp_6_so), meta_don) theo thu tu cu -> moi nhat o cuoi."""
        # 1) Don le: GET /v1/orders/{orderId}
        if self.api_key and acc.can_poll_order():
            data = self.client.get_order(acc.order_id)
            return self._parse_order_otps(data), data

        # 2) Lo API chinh thuc (Kho 1 Gmail + Kho 3 iCloud)
        if self.api_key and acc.can_poll_api():
            data = self.client.get_mail_codes(acc.batch_id, acc.mail_id, poll=poll)
            raw_codes = data.get("codes") or []
            out: list[tuple[int, str]] = []
            for item in raw_codes:
                if not isinstance(item, dict):
                    continue
                otp = extract_otp_code(str(item.get("code") or ""), is_raw=bool(item.get("isRaw")))
                if otp:
                    rec_at = int(item.get("receivedAt") or 0)
                    out.append((rec_at, otp))
            return out, data

        # 3) Du phong: proxyUrl (Kho 1 Gmail khong can API key)
        if acc.can_poll_proxy():
            data = self.client.read_proxy_url(acc.proxy_url)
            out = []
            all_codes = data.get("all_codes")
            if isinstance(all_codes, list):
                for item in all_codes:
                    if isinstance(item, dict):
                        otp = extract_otp_code(str(item.get("code") or ""), is_raw=bool(item.get("isRaw")))
                        rec_at = int(item.get("receivedAt") or item.get("at") or 0)
                    else:
                        otp = extract_otp_code(str(item), is_raw=False)
                        rec_at = 0
                    if otp:
                        out.append((rec_at, otp))
            top_code = extract_otp_code(str(data.get("code") or ""), is_raw=bool(data.get("isRaw")))
            if top_code and (not out or out[-1][1] != top_code):
                out.append((0, top_code))
            return out, data

        raise OtpGmailError(f"Không có kênh đọc OTP cho {acc.email}")

    def cursor(self, address: str) -> str:
        """Chup moc danh sach ma da co truoc khi gui OTP; tu goi next-code (mien phi) de don le san sang nhan ma tiep."""
        now_ts = int(time.time())
        baseline_count = 0
        baseline_set: set[tuple[int, str]] = set()
        baseline_raw = 0
        try:
            acc = self._resolve_account(address)
            entries, meta = self._fetch_entries(acc, poll=0)
            baseline_count = len(entries)
            baseline_set = set(entries)
            baseline_raw = self._raw_item_count(meta)
            # Don le da nhan ma o tai khoan truoc -> mo/lam moi luot nghe ma moi (mien phi trong cua so)
            if (
                acc.can_poll_order()
                and self.api_key
                and str(meta.get("status") or "").lower() == "completed"
                and not meta.get("nextCodeBlocked")
            ):
                fee_obj = meta.get("nextCodeFee") if isinstance(meta.get("nextCodeFee"), dict) else None
                fee_vnd = int(fee_obj.get("feePriceVnd") or 0) if fee_obj else 0
                if fee_vnd == 0:
                    is_listening = bool(meta.get("listening"))
                    wh = int(meta.get("warehouse") or acc.warehouse or 1)
                    try:
                        if not is_listening:
                            self.client.request_next_code(acc.order_id, confirm_fee=False)
                        elif wh == 2:
                            # Kho 2: refresh=True lam moi cua so nghe 20 phut (mien phi) truoc khi gui OTP moi
                            self.client.request_next_code(acc.order_id, confirm_fee=False, refresh=True)
                    except Exception:
                        pass
        except OtpGmailFatalError:
            raise
        except Exception:
            pass
        token = f"og:{now_ts}:{secrets.token_hex(4)}"
        with self._lock:
            self._cursors[token] = (now_ts, baseline_count, baseline_set, baseline_raw)
            if len(self._cursors) > 300:
                self._cursors.pop(next(iter(self._cursors)), None)
        return token

    def wait_code(
        self,
        address: str,
        since: str = "",
        timeout: float | None = None,
        fallback_after: float = 90.0,
        fresh_window: float = 300.0,
        match: str = "",
    ) -> str:
        acc = self._resolve_account(address)
        with self._lock:
            saved = self._cursors.get(since)
        if saved is not None:
            since_ts, baseline_count, baseline_set, baseline_raw = saved
        else:
            since_ts, baseline_count, baseline_set, baseline_raw = int(time.time()) - 30, 0, set(), 0

        # Docs: don le poll 3-5s; lo batch poll 5-10s
        step_poll = max(3.0, self.poll) if acc.can_poll_order() else max(5.0, self.poll)
        deadline = time.time() + (timeout if timeout is not None else self.timeout)
        started = time.time()
        asked_next_code = False
        last_refresh_at = started
        next_refresh_avail_at = 0.0
        truncated_seen_at = 0.0
        last_status = ""
        last_entries_count = 0

        while time.time() < deadline:
            if self.abort_event is not None and self.abort_event.is_set():
                raise MailError("Đã dừng ngay theo yêu cầu")
            try:
                entries, meta = self._fetch_entries(acc, poll=1)
            except OtpGmailFatalError:
                raise
            except MailError as exc:
                delay = max(step_poll * 2.0, 10.0) if "429" in str(exc) or "RATE_LIMITED" in str(exc) else step_poll
                self._sleep_or_abort(min(delay, max(0.5, deadline - time.time())))
                continue
            except Exception:
                self._sleep_or_abort(min(step_poll, max(0.5, deadline - time.time())))
                continue

            last_entries_count = len(entries)
            if entries:
                # Chi lay ma MOI phat sinh sau moc cursor (KHONG bao gio tai su dung ma cu cua acc truoc)
                fresh: list[tuple[int, str]] = []
                for idx, pair in enumerate(entries):
                    rec_at, otp = pair
                    if idx >= baseline_count:
                        if rec_at == 0 or rec_at >= since_ts - 15:
                            fresh.append((rec_at, otp))
                    elif pair not in baseline_set and rec_at >= since_ts - 15:
                        fresh.append((rec_at, otp))
                if fresh:
                    return fresh[-1][1]

            # Phat hien thu moi den nhung server OtpGmail cat cut mat than chua 6 so -> cho ngan 15s roi bao nhanh de bam Gui lai ma
            if self._has_new_truncated_mail(meta, baseline_raw, since_ts):
                if truncated_seen_at == 0.0:
                    truncated_seen_at = time.time()
                elif (time.time() - truncated_seen_at) >= 15.0:
                    raise OtpGmailTruncatedError(
                        f"OtpGmail nhận được thư cho {address} nhưng bị cắt cụt mất mã OTP"
                    )

            if acc.can_poll_order() and isinstance(meta, dict):
                last_status = str(meta.get("status") or "").lower()
                block_reason = str(meta.get("nextCodeBlockReason") or "").strip()
                wh = int(meta.get("warehouse") or acc.warehouse or 1)

                if last_status == "cancelled":
                    reason_txt = f" ({block_reason})" if block_reason else ""
                    raise OtpGmailError(f"Đơn OtpGmail {acc.order_id} đã bị hủy/hoàn tiền{reason_txt}")

                if last_status == "expired":
                    raise OtpGmailError(f"Đơn OtpGmail {acc.order_id} đã hết hạn")

                if last_status == "completed" and meta.get("nextCodeBlocked"):
                    reason_txt = block_reason or "không nhận thêm mã"
                    raise OtpGmailError(f"Đơn OtpGmail {acc.order_id} không nhận thêm mã ({reason_txt})")

                if last_status == "completed" and not meta.get("nextCodeBlocked"):
                    fee_obj = meta.get("nextCodeFee") if isinstance(meta.get("nextCodeFee"), dict) else None
                    fee_vnd = int(fee_obj.get("feePriceVnd") or 0) if fee_obj else 0
                    is_listening = bool(meta.get("listening"))
                    if not is_listening:
                        if fee_vnd > 0:
                            raise OtpGmailError(
                                f"Đơn OtpGmail {acc.order_id} đã hết cửa sổ nhận mã miễn phí (phí {fee_vnd:,}đ)"
                            )
                        if not asked_next_code:
                            asked_next_code = True
                            try:
                                resp = self.client.request_next_code(acc.order_id, confirm_fee=False)
                                avail = resp.get("refreshAvailableAt")
                                if avail:
                                    next_refresh_avail_at = float(avail)
                            except OtpGmailFatalError:
                                raise
                            except OtpGmailError as exc:
                                msg_low = str(exc).lower()
                                if any(k in msg_low for k in ("order_expired", "email_banned", "next_code_fee_confirm")):
                                    raise OtpGmailError(
                                        f"Đơn OtpGmail {acc.order_id} không nhận thêm mã ({exc})"
                                    ) from exc
                            except Exception:
                                pass
                    elif fee_vnd == 0:
                        # Dang listening nhung qua 30s chua thay thu -> goi refresh=True (mien phi) mo lai ket noi
                        now_f = time.time()
                        if (now_f - last_refresh_at) >= 30.0 and now_f >= next_refresh_avail_at:
                            last_refresh_at = now_f
                            try:
                                resp = self.client.request_next_code(acc.order_id, confirm_fee=False, refresh=True)
                                avail = resp.get("refreshAvailableAt")
                                if avail:
                                    next_refresh_avail_at = float(avail)
                            except Exception:
                                pass

            remaining = deadline - time.time()
            if remaining <= 0:
                break
            self._sleep_or_abort(min(step_poll, remaining))

        # Het gio ma don le van waiting_code & chua co OTP nao -> tu huy hoan 100% tien
        if (
            self.auto_cancel_on_timeout
            and acc.can_poll_order()
            and self.api_key
            and last_entries_count == 0
            and last_status in ("", "waiting_code")
        ):
            try:
                self.client.cancel_order(acc.order_id)
                raise MailError(
                    f"Hết {int(timeout or self.timeout)}s không thấy mã OTP OtpGmail cho {address} (đã tự hủy đơn {acc.order_id} hoàn tiền)"
                )
            except MailError:
                raise
            except Exception:
                pass

        raise MailError(f"Hết {int(timeout or self.timeout)}s không thấy mã OTP OtpGmail cho {address}")
