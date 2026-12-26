"""Doc hop thu OTP: ho tro aptm.io.vn (truc tiep/forward), ShopMailMMO, Gmail94 va OtpGmail."""
from __future__ import annotations

import datetime
import html
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass

import requests

CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
TAG_RE = re.compile(r"<[^>]+>")


@dataclass
class Mail:
    subject: str
    sender: str
    received_at: str
    body: str

    def codes(self) -> list[str]:
        blob = f"{self.subject}\n{self.body}"
        return CODE_RE.findall(blob)


class MailError(RuntimeError):
    pass


def _plain(raw: str) -> str:
    text = html.unescape(TAG_RE.sub(" ", raw or ""))
    return re.sub(r"\s+", " ", text)


class Mailbox:
    def __init__(self, base: str, poll: float = 4.0, timeout: float = 150.0):
        self.base = base.rstrip("/")
        self.poll = poll
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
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
        """Dong pool ket noi cu sau khi doi IP VPN de tranh socket treo."""
        try:
            self.session.close()
        except Exception:
            pass
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})

    def list_mails(self, address: str) -> list[Mail]:
        url = f"{self.base}/api/emails"
        last_err: Exception | None = None
        for _ in range(3):
            if self.abort_event is not None and self.abort_event.is_set():
                raise MailError("Đã dừng ngay theo yêu cầu")
            try:
                resp = self.session.get(url, params={"address": address}, timeout=30)
                resp.raise_for_status()
                data = resp.json()
                if not isinstance(data, list):
                    raise MailError(f"API tra ve du lieu la: {type(data).__name__}")
                out: list[Mail] = []
                for item in data:
                    out.append(
                        Mail(
                            subject=str(item.get("subject") or ""),
                            sender=str(item.get("sender") or ""),
                            received_at=str(item.get("received_at") or ""),
                            body=_plain(str(item.get("body_html") or item.get("body") or "")),
                        )
                    )
                return out
            except MailError:
                raise
            except Exception as exc:  # mang loi, server loi - thu lai
                last_err = exc
                self._sleep_or_abort(2)
        raise MailError(f"Khong doc duoc hop thu {address}: {last_err}")

    def cursor(self, address: str) -> str:
        """Moc thoi gian cua thu moi nhat - dung de chi nhan thu den SAU moc nay."""
        mails = self.list_mails(address)
        if not mails:
            return ""
        return max(m.received_at for m in mails)

    def wait_code(self, address: str, since: str = "", timeout: float | None = None,
                  fallback_after: float = 90.0, fresh_window: float = 300.0,
                  match: str = "") -> str:
        """Cho thu moi co ma 6 so. Tra ve ma. Nem MailError neu het gio.

        fallback_after: neu qua nguong nay van chua co thu moi, dung ma moi nhat
        con trong fresh_window giay (tranh dung ma da het han).
        """
        deadline = time.time() + (timeout if timeout is not None else self.timeout)
        started = time.time()
        while time.time() < deadline:
            if self.abort_event is not None and self.abort_event.is_set():
                raise MailError("Đã dừng ngay theo yêu cầu")
            try:
                mails = self.list_mails(address)
            except MailError:
                self._sleep_or_abort(self.poll)
                continue
            fresh = [m for m in mails if m.received_at > since and m.codes() and _matches(m, match)]
            if fresh:
                noise = [m for m in fresh if "forwarding" in m.sender.lower() or "chuyển tiếp" in m.subject.lower()]
                real = [m for m in fresh if m not in noise]
                pool = real or fresh
                pool.sort(key=lambda m: m.received_at)
                best = pool[-1]
                meta_like = [m for m in pool if "meta" in (m.sender + m.subject).lower()]
                if meta_like:
                    best = meta_like[-1]
                return best.codes()[0]
            if since and time.time() - started > fallback_after:
                floor = (datetime.datetime.utcnow() - datetime.timedelta(seconds=fresh_window)).strftime("%Y-%m-%d %H:%M:%S")
                pool = [m for m in mails if m.codes() and m.received_at >= floor and _matches(m, match)]
                if pool:
                    pool.sort(key=lambda m: m.received_at)
                    return pool[-1].codes()[0]
            self._sleep_or_abort(self.poll)
        raise MailError(f"Het {int(timeout or self.timeout)}s khong thay ma OTP trong {address}")

    def clear(self, address: str) -> None:
        try:
            self.session.delete(f"{self.base}/api/emails", params={"address": address}, timeout=20)
        except Exception:
            pass


class RoutedMailbox:
    """Dieu phoi doc OTP theo tung email:
    - @aptm.io.vn (admin hoac alias Meta) luon doc qua aptm.io.vn.
    - OtpCodeSMS ('otpcodesms') -> doc qua otpcodesms.site API (Gmail V1-V5).
    - OtpAPTM ('otpaptm') -> doc qua otp.aptm.io.vn API v1.
    - ShopMailMMO ('shopmailmmo') -> doc qua ShopMailMMO API v2.
    - Gmail94 ('gmail94') -> doc qua Gmail94 API.
    - OtpGmail ('otpgmail') -> doc qua OtpGmail API / proxyUrl.
    - Mail that ('direct') -> doc qua admin@aptm.io.vn.
    """

    def __init__(
        self,
        direct: Mailbox,
        otpgmail: object | None = None,
        gmail94: object | None = None,
        shopmailmmo: object | None = None,
        otpaptm: object | None = None,
        otpcodesms: object | None = None,
        mode: str = "auto",
        mail_domain: str = "aptm.io.vn",
        email_sources: dict[str, str] | None = None,
    ):
        self.direct = direct
        self.otpgmail = otpgmail
        self.gmail94 = gmail94
        self.shopmailmmo = shopmailmmo
        self.otpaptm = otpaptm
        self.otpcodesms = otpcodesms
        self.mode = (mode or "auto").strip().lower()
        self.mail_domain = (mail_domain or "aptm.io.vn").strip().lower().lstrip("@")
        self.email_sources: dict[str, str] = {
            str(k).strip().lower(): str(v).strip().lower()
            for k, v in (email_sources or {}).items()
        }

    def resolve_mode(self, address: str) -> str:
        addr = (address or "").strip().lower()
        domain = addr.rsplit("@", 1)[-1] if "@" in addr else ""
        if not domain or domain == self.mail_domain:
            return "direct"
        if self.mode == "direct":
            return "direct"
        if self.mode == "otpcodesms":
            return "otpcodesms"
        if self.mode == "otpaptm":
            return "otpaptm"
        if self.mode == "shopmailmmo":
            return "shopmailmmo"
        if self.mode == "gmail94":
            return "gmail94"
        if self.mode == "otpgmail":
            return "otpgmail"
        # mode == 'auto'
        src = self.email_sources.get(addr, "direct")
        if src == "otpcodesms" or (
            self.otpcodesms is not None
            and hasattr(self.otpcodesms, "has_account")
            and self.otpcodesms.has_account(addr)  # type: ignore[attr-defined]
        ):
            if self.otpcodesms is not None:
                return "otpcodesms"
        if src == "otpaptm" or (
            self.otpaptm is not None
            and hasattr(self.otpaptm, "has_account")
            and self.otpaptm.has_account(addr)  # type: ignore[attr-defined]
        ):
            if self.otpaptm is not None:
                return "otpaptm"
        if src == "shopmailmmo" or (
            self.shopmailmmo is not None
            and hasattr(self.shopmailmmo, "has_account")
            and self.shopmailmmo.has_account(addr)  # type: ignore[attr-defined]
        ):
            if self.shopmailmmo is not None:
                return "shopmailmmo"
        if src == "gmail94" or (
            self.gmail94 is not None
            and hasattr(self.gmail94, "has_account")
            and self.gmail94.has_account(addr)  # type: ignore[attr-defined]
        ):
            if self.gmail94 is not None:
                return "gmail94"
        if src == "otpgmail" or (
            self.otpgmail is not None
            and hasattr(self.otpgmail, "has_account")
            and self.otpgmail.has_account(addr)  # type: ignore[attr-defined]
        ):
            if self.otpgmail is not None:
                return "otpgmail"
        return "direct"

    def _pick(self, address: str):
        resolved = self.resolve_mode(address)
        if resolved == "otpcodesms" and self.otpcodesms is not None:
            return self.otpcodesms
        if resolved == "otpaptm" and self.otpaptm is not None:
            return self.otpaptm
        if resolved == "shopmailmmo" and self.shopmailmmo is not None:
            return self.shopmailmmo
        if resolved == "gmail94" and self.gmail94 is not None:
            return self.gmail94
        if resolved == "otpgmail" and self.otpgmail is not None:
            return self.otpgmail
        return self.direct

    def reset_session(self) -> None:
        self.direct.reset_session()
        if self.otpcodesms is not None and hasattr(self.otpcodesms, "reset_session"):
            self.otpcodesms.reset_session()  # type: ignore[attr-defined]
        if self.otpaptm is not None and hasattr(self.otpaptm, "reset_session"):
            self.otpaptm.reset_session()  # type: ignore[attr-defined]
        if self.shopmailmmo is not None and hasattr(self.shopmailmmo, "reset_session"):
            self.shopmailmmo.reset_session()  # type: ignore[attr-defined]
        if self.gmail94 is not None and hasattr(self.gmail94, "reset_session"):
            self.gmail94.reset_session()  # type: ignore[attr-defined]
        if self.otpgmail is not None and hasattr(self.otpgmail, "reset_session"):
            self.otpgmail.reset_session()  # type: ignore[attr-defined]

    def set_abort_event(self, ev: threading.Event | None) -> None:
        self.direct.set_abort_event(ev)
        if self.otpcodesms is not None and hasattr(self.otpcodesms, "set_abort_event"):
            self.otpcodesms.set_abort_event(ev)  # type: ignore[attr-defined]
        if self.otpaptm is not None and hasattr(self.otpaptm, "set_abort_event"):
            self.otpaptm.set_abort_event(ev)  # type: ignore[attr-defined]
        if self.shopmailmmo is not None and hasattr(self.shopmailmmo, "set_abort_event"):
            self.shopmailmmo.set_abort_event(ev)  # type: ignore[attr-defined]
        if self.gmail94 is not None and hasattr(self.gmail94, "set_abort_event"):
            self.gmail94.set_abort_event(ev)  # type: ignore[attr-defined]
        if self.otpgmail is not None and hasattr(self.otpgmail, "set_abort_event"):
            self.otpgmail.set_abort_event(ev)  # type: ignore[attr-defined]

    def close(self) -> None:
        pass

    def cursor(self, address: str) -> str:
        return self._pick(address).cursor(address)

    def wait_code(
        self,
        address: str,
        since: str = "",
        timeout: float | None = None,
        fallback_after: float = 90.0,
        fresh_window: float = 300.0,
        match: str = "",
    ) -> str:
        return self._pick(address).wait_code(
            address,
            since=since,
            timeout=timeout,
            fallback_after=fallback_after,
            fresh_window=fresh_window,
            match=match,
        )


def _matches(mail: "Mail", match: str) -> bool:
    """Thu co dung cua tai khoan dang reg khong (nguoi gui/chu de/noi dung chua email do)."""
    token = (match or "").strip().lower()
    if not token:
        return True
    blob = f"{mail.sender} {mail.subject} {mail.body}".lower()
    if token in blob:
        return True
    local = token.split("@")[0]
    if not local:
        return True
    pattern = re.compile(r"(?<![a-z0-9._+-])" + re.escape(local) + r"(?![a-z0-9._-])")
    return bool(pattern.search(blob))


def random_alias(domain: str, prefix: str = "") -> str:
    import secrets
    import string

    alphabet = string.ascii_lowercase + string.digits
    body = "".join(secrets.choice(alphabet) for _ in range(10))
    local = f"{prefix}{body}" if prefix else body
    if not local[0].isalpha():
        local = "m" + local
    return f"{local}@{domain}"


def quote(address: str) -> str:
    return urllib.parse.quote(address)
