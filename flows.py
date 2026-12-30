"""Luong thao tac tren muse.ai va accountscenter.meta.com."""
from __future__ import annotations

import os
import random
import re
import time
from typing import Callable
from urllib.parse import quote

from playwright.sync_api import Locator, Page

from browser import parse_proxy
from config import Config, append_redeemed, read_redeemed
from mailbox import Mailbox, MailError, random_alias
from names import month_label, random_dob, random_name
from gmail94 import Gmail94FatalError
from otpcodesms import OtpCodeSmsFatalError
from shopmailmmo import ShopMailMMOFatalError

Log = Callable[[str], None]


class FlowError(RuntimeError):
    pass


class RotateIPError(FlowError):
    """Gate do IP: phải bỏ tunnel hiện tại rồi thử IP khác."""

    force_new_ip = True


class NativeNeedsBrowserError(FlowError):
    """Trạng thái native auth cần để luồng Playwright xử lý (account picker/login)."""


class RescuableGateError(FlowError):
    """Muse chan age_gate/waitlist/checkpoint -> co the thu mo Accounts Center go Gmail de tai su dung."""

    def __init__(self, message: str, gate: str):
        super().__init__(message)
        self.gate = gate


# ---------------------------------------------------------------- helpers
def type_into(locator: Locator, text: str, delay: int = 20, tries: int = 4) -> None:
    """Go chu va kiem tra lai gia tri - React co the nuot ky tu neu go truoc khi hydrate."""
    last_error: Exception | None = None
    for _ in range(tries):
        try:
            locator.wait_for(state="visible", timeout=15_000)
            locator.click(timeout=8_000)
            locator.press("Control+A", timeout=8_000)
            locator.press("Delete", timeout=8_000)
            locator.type(text, delay=delay, timeout=10_000)
            time.sleep(0.15)
            if locator.input_value(timeout=8_000).strip() == text.strip():
                time.sleep(0.15)
                if locator.input_value(timeout=8_000).strip() == text.strip():
                    return
            locator.fill(text, timeout=8_000)
            time.sleep(0.25)
            if locator.input_value(timeout=8_000).strip() == text.strip():
                return
        except Exception as exc:
            last_error = exc
        time.sleep(0.4)
    raise FlowError(f"Khong go duoc chu vao o nhap: {text} ({last_error})")


def goto(page: Page, url: str, log: Log, tries: int = 4) -> None:
    last: Exception | None = None
    for attempt in range(tries):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            return
        except Exception as exc:
            last = exc
            log(f"  ! loi mo trang (lan {attempt + 1}): {exc}")
            page.wait_for_timeout(3000)
    raise FlowError(f"Khong mo duoc {url}: {last}")


def click_text(page: Page, labels: list[str], log: Log, exact: bool = True, timeout: int = 25_000) -> str:
    """Click phan tu dau tien khop text/aria-label. Nem FlowError neu khong thay."""
    deadline = time.time() + timeout / 1000
    while time.time() < deadline:
        for label in labels:
            for getter in (
                lambda: page.get_by_role("button", name=label, exact=exact),
                lambda: page.get_by_text(label, exact=exact),
                lambda: page.locator(f'[aria-label="{label}"]'),
            ):
                try:
                    loc = getter()
                    if loc.count() > 0 and loc.first.is_visible():
                        loc.first.click(timeout=8000)
                        return label
                except Exception:
                    continue
        page.wait_for_timeout(350)
    raise FlowError(f"Khong bam duoc: {labels}")


def wait_enabled(page: Page, names: list[str], timeout: float = 20) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for name in names:
            try:
                loc = page.get_by_role("button", name=name)
                if loc.count() and loc.first.is_enabled():
                    return True
            except Exception:
                continue
        page.wait_for_timeout(250)
    return False


def has_text(page: Page, text: str) -> bool:
    try:
        return text.lower() in page.inner_text("body", timeout=5000).lower()
    except Exception:
        return False


def wait_text(page: Page, text: str, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if has_text(page, text):
            return True
        page.wait_for_timeout(450)
    return False


def wait_any_text(page: Page, texts: list[str], timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for text in texts:
            if has_text(page, text):
                return True
        page.wait_for_timeout(450)
    return False


def save_shot(page: Page, cfg: Config, name: str) -> str:
    folder = os.path.join(cfg.abs(cfg.logs_dir), "shots")
    os.makedirs(folder, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[:80]
    path = os.path.join(folder, f"{int(time.time())}_{safe}.png")
    try:
        page.screenshot(path=path, full_page=True)
    except Exception:
        return ""
    # Giu toi da 200 anh loi gan nhat de chay 24/7 khong day o cung
    try:
        pngs = sorted(
            (os.path.join(folder, fn) for fn in os.listdir(folder) if fn.lower().endswith(".png")),
            key=os.path.getmtime,
        )
        for old in pngs[:-200]:
            try:
                os.remove(old)
            except Exception:
                pass
    except Exception:
        pass
    return path


# ---------------------------------------------------------------- muse.ai
MUSE_EMAIL_PLACEHOLDER = "Số di động hoặc email"
MUSE_OTP_LABEL = "Mã bảo mật gồm 6 chữ số"
MUSE_INVITE_HEADER = "Mời"


def _has_cookie_banner(page: Page) -> bool:
    return (
        has_text(page, "Cho phép sử dụng cookie của Meta")
        or has_text(page, "Cho phép tất cả cookie")
        or has_text(page, "Allow the use of cookies from Meta")
        or has_text(page, "Allow all cookies")
    )


def accept_meta_cookies(page: Page, log: Log) -> bool:
    """Tu dong bam nut 'Cho phep tat ca cookie' / 'Allow all cookies' va xac nhan bang cookie da dong."""
    if not _has_cookie_banner(page):
        return False
    labels = (
        "Cho phép tất cả cookie",
        "Allow all cookies",
        "Từ chối cookie không bắt buộc",
        "Decline optional cookies",
    )
    clicked_any = False
    for attempt in range(3):
        if not _has_cookie_banner(page):
            return clicked_any
        clicked_this = False
        for label in labels:
            for finder in (
                lambda l=label: page.get_by_role("button", name=l, exact=False),
                lambda l=label: page.locator(f'[role="button"]:has-text("{l}")'),
                lambda l=label: page.get_by_text(l, exact=True),
            ):
                try:
                    loc = finder()
                    cnt = loc.count()
                    if cnt <= 0:
                        continue
                    target = None
                    for idx in range(cnt - 1, -1, -1):
                        cand = loc.nth(idx)
                        if cand.is_visible():
                            target = cand
                            break
                    if target is None:
                        continue
                    try:
                        target.scroll_into_view_if_needed(timeout=3000)
                    except Exception:
                        pass
                    if attempt == 0:
                        target.click(timeout=6000)
                    elif attempt == 1:
                        target.click(force=True, timeout=6000)
                    else:
                        target.evaluate("(el) => el.click()")
                    if not clicked_any:
                        log(f"  + đã bấm {label}")
                    clicked_any = True
                    clicked_this = True
                    page.wait_for_timeout(2000)
                    if not _has_cookie_banner(page):
                        return True
                    break
                except Exception:
                    continue
            if clicked_this:
                break
        if not clicked_this:
            page.wait_for_timeout(1200)
    return clicked_any


def _is_meta_choice_screen(page: Page) -> bool:
    """Nhan dien man hinh 'Chon mot tai khoan de tiep tuc' (ca dang FB, IG va dang cu)."""
    return (
        has_text(page, "Chọn một tài khoản để tiếp tục")
        or has_text(page, "Choose an account to continue")
        or has_text(page, "Tiếp tục bằng tài khoản mới")
        or has_text(page, "Continue with a new account")
        or has_text(page, "Dùng Tài khoản Meta hiện có")
        or has_text(page, "Sử dụng tài khoản có sẵn")
        or has_text(page, "Chúng tôi đã tìm thấy một Tài khoản Meta")
        or has_text(page, "We found a Meta account")
        or has_text(page, "Tiếp tục bằng Tài khoản Meta")
        or has_text(page, "Continue with Meta account")
    )


def _click_label_any(page: Page, labels: tuple[str, ...]) -> str:
    """Tim va bam nut/link/text hien thi khop mot trong cac nhan; tra ve nhan da bam hoac ''."""
    for label in labels:
        for finder in (
            lambda l=label: page.get_by_role("button", name=l, exact=False),
            lambda l=label: page.get_by_role("link", name=l, exact=False),
            lambda l=label: page.locator(f'[role="button"]:has-text("{l}")'),
            lambda l=label: page.get_by_text(l, exact=True),
        ):
            try:
                loc = finder()
                cnt = loc.count()
                if cnt <= 0:
                    continue
                for idx in range(min(cnt, 6)):
                    el = loc.nth(idx)
                    if el.is_visible():
                        try:
                            el.scroll_into_view_if_needed(timeout=3000)
                        except Exception:
                            pass
                        el.click(timeout=8000)
                        return label
            except Exception:
                continue
    return ""


def _is_browser_closed_exc(exc: BaseException) -> bool:
    txt = (str(exc) or "").lower()
    return any(
        k in txt
        for k in (
            "has been closed",
            "target closed",
            "connection closed",
            "pipe closed",
            "target crashed",
            "browser closed",
        )
    )


def _body_lower(page: Page) -> str:
    if page.is_closed():
        raise FlowError("Trang trình duyệt đã đóng")
    try:
        return page.inner_text("body", timeout=5000).lower()
    except Exception as exc:
        if page.is_closed() or _is_browser_closed_exc(exc):
            short = str(exc).splitlines()[0][:120] if str(exc) else exc.__class__.__name__
            raise FlowError(f"Trang trình duyệt đã đóng ({short})") from exc
        return ""


def _has_cookie_text(low: str) -> bool:
    return (
        "cho phép sử dụng cookie của meta" in low
        or "cho phép tất cả cookie" in low
        or "allow the use of cookies from meta" in low
        or "allow all cookies" in low
    )


def _is_meta_choice_text(low: str) -> bool:
    return (
        "chọn một tài khoản để tiếp tục" in low
        or "choose an account to continue" in low
        or "tiếp tục bằng tài khoản mới" in low
        or "continue with a new account" in low
        or "dùng tài khoản meta hiện có" in low
        or "sử dụng tài khoản có sẵn" in low
        or "chúng tôi đã tìm thấy một tài khoản meta" in low
        or "we found a meta account" in low
        or "tiếp tục bằng tài khoản meta" in low
        or "continue with meta account" in low
    )


def muse_stage(page: Page, body_low: str | None = None) -> str:
    """Doan xem muse.ai dang o man hinh nao (chi doc inner_text('body') 1 lan moi nhip)."""
    if page.is_closed():
        raise FlowError("Trang trình duyệt đã đóng")
    low = _body_lower(page) if body_low is None else body_low
    if "đang tạo tài khoản" in low or "creating account" in low:
        return "processing"
    if (
        "bạn hiện không thể tạo tài khoản mới" in low
        or "cannot create a new account" in low
        or "can't create a new account" in low
    ):
        return "reg_blocked"
    try:
        if (
            (page.locator('input[placeholder="Tên"]').count() > 0 or page.locator('input[placeholder="First name"]').count() > 0)
            and page.locator('[data-pel-click="login_birthday_continue_click"]').count() > 0
        ):
            return "birthday"
    except Exception as exc:
        if page.is_closed() or _is_browser_closed_exc(exc):
            raise FlowError("Trang trình duyệt đã đóng") from exc
    if (
        "ngày sinh của bạn là khi nào" in low
        or "what's your birthday" in low
        or "when is your birthday" in low
        or "hoàn tất quy trình tạo tài khoản" in low
        or "finish creating your account" in low
    ):
        try:
            if page.locator("select").count() >= 3:
                return "birthday"
        except Exception as exc:
            if page.is_closed() or _is_browser_closed_exc(exc):
                raise FlowError("Trang trình duyệt đã đóng") from exc
    try:
        if page.locator('[aria-label="Mời"]').count() > 0:
            if (
                "thêm họ tên của bạn" in low
                or "chúng tôi cần biết họ và tên của bạn" in low
                or "add your name" in low
            ):
                return "name_modal"
            return "chat"
    except Exception as exc:
        if page.is_closed() or _is_browser_closed_exc(exc):
            raise FlowError("Trang trình duyệt đã đóng") from exc
    if (
        "thêm họ tên của bạn" in low
        or "chúng tôi cần biết họ và tên của bạn" in low
        or "add your name" in low
    ):
        return "name_modal"
    if (
        ("đoạn chat" in low and ("nhắn tin" in low or "đang khởi động" in low or "đã kết nối" in low))
        or ("chats" in low and ("message" in low or "starting" in low or "connected" in low))
    ):
        return "chat"
    if _has_cookie_text(low):
        return "cookie_consent"
    if (
        "tham gia danh sách chờ muse" in low
        or "join the muse waitlist" in low
        or "chưa có ở quốc gia hoặc khu vực" in low
        or "not available in your country" in low
    ):
        return "waitlist"
    if (
        "ứng dụng xác thực" in low
        or "mã khôi phục" in low
        or "authenticator app" in low
        or "recovery codes" in low
    ):
        return "two_factor"
    if (
        "xác nhận bạn là người thật" in low
        or "confirm that you're human" in low
        or "confirm you're human" in low
        or "confirm you are human" in low
        or "help us confirm it's you" in low
    ):
        return "checkpoint"
    if (
        "xác nhận độ tuổi của bạn" in low
        or "confirm your age" in low
        or "verify your age" in low
    ):
        return "age_gate"
    if _is_meta_choice_text(low):
        return "meta_choice"
    if (
        "đồng ý với điều khoản và chính sách" in low
        or "agree to terms and policies" in low
        or ("đồng ý với tất cả" in low and "tôi đồng ý" in low)
        or ("agree to all" in low and "i agree" in low)
        or ("tôi đồng ý" in low and "dùng tài khoản khác" in low)
    ):
        return "terms_consent"
    if (
        "hoàn tất quy trình tạo tài khoản" in low
        or "bắt đầu với muse" in low
        or "get started with muse" in low
        or "finish creating your account" in low
    ):
        return "disclosure"
    if not low:
        return "unknown"
    if "nhập mã" in low:
        return "otp"
    if (
        "không thể xác minh lần đăng nhập" in low
        or "couldn't verify your login" in low
        or "unable to verify your login" in low
    ):
        return "verify_retry"
    if (
        "chào mừng bạn đến với muse" in low
        or "welcome to muse" in low
        or "đăng nhập hoặc tạo tài khoản" in low
        or "log in or sign up" in low
        or "sign in or create account" in low
    ):
        return "welcome"
    return "unknown"


def handle_region_name_modal(page: Page, log: Log) -> bool:
    """Tu dong dien hop thoai 'Them ho ten cua ban' (Ho / Ten -> Tiep tuc) hay xuat hien o IP JP/BE."""
    low = _body_lower(page)
    if not (
        "thêm họ tên của bạn" in low
        or "chúng tôi cần biết họ và tên của bạn" in low
        or "add your name" in low
    ):
        return False
    first, last = random_name()
    try:
        # Hop thoai co 2 o input: Ho (Last name) va Ten (First name)
        inputs = page.locator("input:visible")
        ho = page.get_by_label("Họ", exact=True)
        ten = page.get_by_label("Tên", exact=True)
        if ho.count() > 0 and ten.count() > 0:
            type_into(ho.first, last, delay=35)
            page.wait_for_timeout(250)
            type_into(ten.first, first, delay=35)
        elif inputs.count() >= 2:
            type_into(inputs.nth(0), last, delay=35)
            page.wait_for_timeout(250)
            type_into(inputs.nth(1), first, delay=35)
        else:
            return False
        page.wait_for_timeout(350)
        click_text(page, ["Tiếp tục", "Continue"], log, timeout=10_000)
        log(f"  + đã điền hộp thoại họ tên khu vực: {last} {first}")
        page.wait_for_timeout(1200)
        return True
    except Exception as exc:
        log(f"  ! lỗi điền hộp thoại họ tên: {exc}")
        return False


def handle_terms_consent(page: Page, log: Log) -> bool:
    """Tu dong bat 'Dong y voi tat ca' -> bam 'Toi dong y' (man hinh dieu khoan khu vuc KR)."""
    low = _body_lower(page)
    if _is_meta_choice_text(low):
        return False
    if not (
        "đồng ý với điều khoản và chính sách" in low
        or "agree to terms and policies" in low
        or "đồng ý với tất cả" in low
        or "agree to all" in low
        or ("tôi đồng ý" in low and "dùng tài khoản khác" in low)
    ):
        return False
    agree_labels = ["Tôi đồng ý", "I agree", "Đồng ý", "Agree"]
    try:
        # 1) Thu gat nut master switch / checkbox dau tien ('Dong y voi tat ca')
        toggles = page.locator('[role="switch"], input[type="checkbox"]')
        cnt = toggles.count()
        if cnt > 0:
            first = toggles.first
            try:
                first.scroll_into_view_if_needed(timeout=3000)
            except Exception:
                pass
            try:
                first.click(force=True, timeout=5000)
            except Exception:
                try:
                    first.evaluate("(el) => el.click()")
                except Exception:
                    pass
            page.wait_for_timeout(450)
        # 2) Neu nut 'Toi dong y' chua bat -> gat lan luot tat ca switch/checkbox chua bat
        if not wait_enabled(page, agree_labels, timeout=2.0):
            for idx in range(min(cnt, 12)):
                el = toggles.nth(idx)
                try:
                    aria_chk = (el.get_attribute("aria-checked") or "").lower()
                    is_chk = False
                    if aria_chk == "true":
                        is_chk = True
                    elif aria_chk == "":
                        try:
                            is_chk = bool(el.is_checked())
                        except Exception:
                            is_chk = False
                    if not is_chk:
                        try:
                            el.scroll_into_view_if_needed(timeout=2000)
                        except Exception:
                            pass
                        try:
                            el.click(force=True, timeout=4000)
                        except Exception:
                            el.evaluate("(n) => n.click()")
                        page.wait_for_timeout(200)
                except Exception:
                    continue
        # 3) Fallback click truc tiep text 'Dong y voi tat ca'
        if not wait_enabled(page, agree_labels, timeout=2.0):
            _click_label_any(page, ("Đồng ý với tất cả", "Agree to all"))
            page.wait_for_timeout(450)
        if not wait_enabled(page, agree_labels, timeout=5.0):
            log("  ! nút 'Tôi đồng ý' chưa bật ở màn điều khoản khu vực")
            return False
        click_text(page, agree_labels, log, timeout=10_000)
        log("  + đã đồng ý điều khoản và chính sách khu vực")
        page.wait_for_timeout(1200)
        return True
    except Exception as exc:
        log(f"  ! lỗi xử lý màn điều khoản khu vực: {exc}")
        return False


def wait_muse_stage(
    page: Page,
    log: Log,
    timeout: float = 180,
    skip_birthday: bool = False,
    stop_event=None,
) -> str:
    deadline = time.time() + timeout
    last = ""
    welcome_since = 0.0
    refresh_tries = 0
    terms_tries = 0
    while time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            raise FlowError("Đã dừng ngay")
        if page.is_closed():
            raise FlowError("Trang trình duyệt đã đóng")
        low = _body_lower(page)
        stage = muse_stage(page, body_low=low)
        if stage == "cookie_consent":
            accept_meta_cookies(page, log)
            continue
        if stage == "name_modal":
            handle_region_name_modal(page, log)
            continue
        if stage == "terms_consent":
            if terms_tries < 3:
                terms_tries += 1
                if handle_terms_consent(page, log):
                    continue
            page.wait_for_timeout(700)
            continue
        if stage == "verify_retry":
            if refresh_tries < 2:
                refresh_tries += 1
                log(f"  ! Muse báo lỗi tạm thời khi xác minh đăng nhập -> bấm Làm mới ({refresh_tries}/2)")
                try:
                    click_text(page, ["Làm mới", "Refresh", "Thử lại", "Try again"], log, timeout=8_000)
                except Exception:
                    try:
                        page.reload(wait_until="domcontentloaded", timeout=30_000)
                    except Exception:
                        pass
                page.wait_for_timeout(2000)
                continue
            raise FlowError("Muse không thể xác minh lần đăng nhập sau khi làm mới")
        if stage in ("disclosure", "chat", "meta_choice") or (stage == "birthday" and not skip_birthday):
            return stage
        if stage == "welcome":
            if welcome_since == 0.0:
                welcome_since = time.time()
            elif time.time() - welcome_since >= 12.0:
                raise FlowError("Meta đẩy ngược về màn chào mừng (acc mới bị khóa/từ chối ngay sau tạo)")
        else:
            welcome_since = 0.0
        if "không chính xác" in low or "không đúng" in low or "hết hạn" in low:
            return "bad_otp"
        if stage == "reg_blocked":
            raise FlowError("Muse báo: Bạn hiện không thể tạo tài khoản mới")
        if stage == "two_factor":
            raise FlowError("Tai khoan Meta da bat 2FA (ung dung xac thuc) - bo qua gmail nay")
        if stage == "waitlist":
            raise RescuableGateError("Muse chan vung (danh sach cho) - doi IP sang US/CA/SG", "waitlist")
        if stage == "checkpoint":
            raise RescuableGateError("Meta bat xac nhan nguoi that (captcha) - doi proxy/IP roi chay lai", "checkpoint")
        if stage == "age_gate":
            raise RescuableGateError("Meta bat xac nhan do tuoi (giay to/the) - doi proxy/IP roi chay lai", "age_gate")
        if stage != last:
            last = stage
            log(f"  ... muse: {stage}")
        page.wait_for_timeout(700)
    raise FlowError(f"muse.ai khong qua buoc tiep theo (dang o: {last})")


def fill_birthday(page: Page, log: Log) -> tuple[str, str, tuple[int, int, int]]:
    """Dien ngay sinh (va ten neu man hinh co yeu cau), bam Xac nhan voi nhip tu nhien."""
    first, last = random_name()
    dob = random_dob()
    day, month, year = dob
    page.wait_for_timeout(random.randint(900, 1600))
    has_name_vi = page.locator('input[placeholder="Tên"]').count() > 0
    has_name_en = page.locator('input[placeholder="First name"]').count() > 0
    has_name = has_name_vi or has_name_en
    if has_name:
        fn_loc = page.get_by_label("Tên", exact=True) if has_name_vi else page.get_by_label("First name", exact=True)
        ln_loc = page.get_by_label("Họ", exact=True) if has_name_vi else page.get_by_label("Last name", exact=True)
        type_into(fn_loc, first, delay=random.randint(65, 115))
        page.wait_for_timeout(random.randint(450, 900))
        type_into(ln_loc, last, delay=random.randint(65, 115))
        page.wait_for_timeout(random.randint(500, 1000))
    selects = page.locator("select")
    if selects.count() < 3:
        raise FlowError("Khong thay combobox ngay/thang/nam")
    selects.nth(0).select_option(label=str(day))
    page.wait_for_timeout(random.randint(450, 850))
    en_months = (
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    )
    try:
        selects.nth(1).select_option(label=month_label(month))
    except Exception:
        try:
            selects.nth(1).select_option(label=en_months[month - 1])
        except Exception:
            selects.nth(1).select_option(value=str(month))
    page.wait_for_timeout(random.randint(450, 850))
    years = selects.nth(2).locator("option").all_inner_texts()
    if str(year) not in [y.strip() for y in years]:
        raise FlowError(f"Nam {year} khong co trong danh sach")
    selects.nth(2).select_option(label=str(year))
    page.wait_for_timeout(random.randint(900, 1600))
    try:
        page.mouse.move(random.randint(520, 820), random.randint(360, 560), steps=random.randint(6, 12))
    except Exception:
        pass
    click_text(page, ["Xác nhận", "Confirm"], log)
    log(f"  + ho so: {first} {last} - {day:02d}/{month:02d}/{year}" if has_name else f"  + ngay sinh: {day:02d}/{month:02d}/{year}")
    return first, last, dob


def read_invite_code(page: Page, log: Log) -> str:
    wait_any_text(page, ["Sao chép liên kết giới thiệu", "Copy referral link", "Copy invite link"], 90)
    body = page.inner_text("body")
    if "Mời bạn bè" in body:
        tail = body.split("Mời bạn bè")[-1]
    elif "Invite friends" in body:
        tail = body.split("Invite friends")[-1]
    else:
        tail = body
    blocklist = {"MUSE", "TOKEN", "META", "LINK", "INVITE", "FRIEND"}
    for cand in re.findall(r"(?<![A-Za-z0-9])([A-Z0-9]{6})(?![A-Za-z0-9])", tail):
        if cand in blocklist:
            continue
        return cand
    raise FlowError("Khong doc duoc ma moi")


def dismiss_popups(page: Page, log: Log) -> None:
    """Dong cac popup quang cao (tien ich Chrome, goi y...) de khong che nut bam."""
    for _ in range(3):
        closed = False
        for label in ("Đóng", "Close", "Bỏ qua", "Skip", "Để sau", "Not now"):
            try:
                loc = page.locator(f'[aria-label="{label}"]')
                if loc.count() and loc.first.is_visible():
                    loc.first.click(timeout=3000)
                    closed = True
                    page.wait_for_timeout(700)
                    break
                btn = page.get_by_role("button", name=label, exact=True)
                if btn.count() and btn.first.is_visible():
                    btn.first.click(timeout=3000)
                    closed = True
                    page.wait_for_timeout(700)
                    break
            except Exception:
                continue
        if not closed:
            return


def muse_inbox(cfg: Config, email: str, otp_mode: str = "") -> str:
    """Muse gui OTP ve chinh email dang ky.
    - Domain alias (aptm.io.vn): doc thang hop thu do.
    - Che do otpcodesms / shopmailmmo / gmail94: doc thang email do.
    - Che do direct (Gmail that): doc qua hom admin (forward).
    """
    domain = email.rsplit("@", 1)[-1].lower()
    if domain == cfg.mail_domain.lower():
        return email
    mode = (otp_mode or cfg.gmail_otp_mode or "direct").strip().lower()
    if mode in ("otpcodesms", "shopmailmmo", "gmail94"):
        return email
    return cfg.mail_admin


def find_otp_input(page: Page) -> Locator | None:
    """Tim o nhap ma 6 so (aria-label hoac o text duy nhat dang hien)."""
    try:
        loc = page.get_by_label(MUSE_OTP_LABEL)
        if loc.count() and loc.first.is_visible():
            return loc.first
    except Exception:
        pass
    inputs = page.locator('input[type="text"]')
    for index in range(min(inputs.count(), 6)):
        element = inputs.nth(index)
        try:
            if element.is_visible():
                return element
        except Exception:
            continue
    return None


def type_otp(page: Page, code: str, log: Log) -> None:
    """Go ma OTP vao o nhap (co the la 1 o hoac 6 o roi). Khong kiem tra lai gia tri."""
    box = find_otp_input(page)
    if box is None:
        raise FlowError("Khong tim thay o nhap ma OTP")
    try:
        box.click(timeout=10_000)
    except Exception:
        pass
    page.keyboard.type(code, delay=45)
    page.wait_for_timeout(500)


def _curl_proxy(proxy_raw: str) -> str | None:
    """Doi format proxy cua tool (host:port:user:pass) sang URL curl_cffi."""
    proxy = parse_proxy(proxy_raw)
    if proxy is None:
        return None
    if not (proxy.username or proxy.password):
        return proxy.server
    scheme, host = proxy.server.split("://", 1)
    return f"{scheme}://{quote(proxy.username, safe='')}:{quote(proxy.password, safe='')}@{host}"


def complete_muse_flow(
    page: Page,
    context,
    cfg: Config,
    email: str,
    log: Log,
    referral_resolver: Callable[[], str] | None,
    stage: str,
    is_new_account: bool = False,
    stop_event=None,
) -> dict:
    """Tiep tuc tu man hinh Muse hien tai den khi co ma moi (ca Playwright lan HTTP fallback)."""
    new_acc_labels = (
        "Tiếp tục bằng tài khoản mới",
        "Tạo tài khoản mới",
        "Continue with a new account",
        "Continue with new account",
        "Create a new account",
        "Create new account",
    )
    existing_acc_labels = (
        "Sử dụng tài khoản có sẵn",
        "Use existing account",
        "Tiếp tục",
        "Continue",
    )
    for _mc_round in range(2):
        if stage != "meta_choice":
            break
        logged_choice = False
        for mc_try in range(10):
            clicked_lbl = _click_label_any(page, new_acc_labels)
            if clicked_lbl:
                if not logged_choice:
                    log(f"  + Muse thay TK Meta cu -> chon '{clicked_lbl}'")
                    logged_choice = True
            elif mc_try >= 3:
                # Chi fallback bam 'Tiep tuc' sau khi da doi ~4s ma man hinh thuc su khong co nut 'Tao tai khoan moi'
                clicked_lbl = _click_label_any(page, existing_acc_labels)
                if clicked_lbl and not logged_choice:
                    log(f"  + Muse thay TK Meta cu -> bam '{clicked_lbl}'")
                    logged_choice = True
            page.wait_for_timeout(1400)
            stage = muse_stage(page)
            if stage != "meta_choice":
                break
        if stage == "meta_choice":
            raise FlowError("Khong bam duoc nut chon tai khoan o man chon Tai khoan Meta")
        stage = wait_muse_stage(page, log, timeout=180, stop_event=stop_event)
        log(f"  + sau chon tai khoan: {stage}")

    if stage == "birthday":
        is_new_account = True
        fill_birthday(page, log)
        page.wait_for_timeout(800)
        stage = wait_muse_stage(page, log, timeout=240, skip_birthday=True, stop_event=stop_event)
        log(f"  + sau ho so: {stage}")

    if stage == "terms_consent":
        handle_terms_consent(page, log)
        stage = wait_muse_stage(page, log, timeout=120, skip_birthday=True, stop_event=stop_event)
        log(f"  + sau dieu khoan khu vuc: {stage}")

    if stage == "disclosure":
        for _ in range(14):
            stage = muse_stage(page)
            if stage == "chat":
                break
            if stage == "terms_consent":
                handle_terms_consent(page, log)
                continue
            try:
                click_text(page, ["Tiếp tục", "Continue"], log, timeout=12_000)
            except FlowError:
                stage = muse_stage(page)
                if stage == "chat":
                    break
            # Cho nhanh toi da 2.5s de chuyen sang chat (thoat ngay khi thay chat)
            for _w in range(5):
                page.wait_for_timeout(500)
                stage = muse_stage(page)
                if stage == "chat":
                    break
            if stage == "chat":
                break
        else:
            stage = muse_stage(page)
        if stage != "chat":
            for _ in range(30):
                page.wait_for_timeout(800)
                stage = muse_stage(page)
                if stage == "terms_consent":
                    handle_terms_consent(page, log)
                    stage = muse_stage(page)
                if stage == "name_modal":
                    handle_region_name_modal(page, log)
                    stage = muse_stage(page)
                if stage == "chat":
                    break

    handle_terms_consent(page, log)
    handle_region_name_modal(page, log)
    dismiss_popups(page, log)

    if stage in ("name_modal", "terms_consent"):
        stage = muse_stage(page)

    if stage != "chat":
        raise FlowError(f"Khong vao duoc khung chat Muse (dang o: {stage})")

    handle_region_name_modal(page, log)
    if not (page.locator('[aria-label="Mời"]').count() or page.locator('[aria-label="Invite"]').count()):
        wait_any_text(page, ["Mời", "Invite"], 35)
        handle_region_name_modal(page, log)
    click_text(page, ["Mời", "Invite"], log, timeout=45_000)
    code = read_invite_code(page, log)
    log(f"  + ma moi: {code}")
    redeemed = False
    ref_code = ""
    if referral_resolver is not None:
        try:
            ref_code = (referral_resolver() or "").strip().upper()
        except Exception:
            ref_code = ""
    if not ref_code:
        ref_code = (cfg.referral_code or "").strip().upper()
    if ref_code and ref_code == code.upper():
        log(f"  ! bo qua quy doi vi ma trung voi chinh tai khoan nay ({ref_code})")
        ref_code = ""
    if ref_code:
        if (not is_new_account) and email.lower() in read_redeemed(cfg):
            redeemed = True
            log("  + acc nay da quy doi ma o lan truoc, bo qua")
        else:
            try:
                redeemed = redeem_invite(page, ref_code, log)
            except Exception as exc:
                log(f"  ! loi khi quy doi ma: {exc}")
            if redeemed:
                append_redeemed(cfg, email)
            else:
                shot = save_shot(page, cfg, f"{email}_redeem")
                if shot:
                    log(f"  ! chup man hinh buoc quy doi: {shot}")
    try:
        states_dir = os.path.join(cfg.abs(cfg.logs_dir), "states")
        os.makedirs(states_dir, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.@-]+", "_", email)
        context.storage_state(path=os.path.join(states_dir, f"{safe}.json"))
    except Exception:
        pass
    return {"page": page, "invite": code, "email": email, "redeemed": redeemed}


def muse_signup_native(
    context,
    cfg: Config,
    mb: Mailbox,
    email: str,
    log: Log,
    otp_mode: str = "",
    referral_resolver: Callable[[], str] | None = None,
    proxy_url: str = "",
    stop_event=None,
) -> dict:
    """Dang ky Muse bang HTTP (curl_cffi), nap cookie vao context cho buoc Meta."""
    from gmail94 import Gmail94FatalError
    from muse_native import apply_cookies_to_context, dang_ky
    from otpcodesms import OtpCodeSmsFatalError
    from shopmailmmo import ShopMailMMOFatalError

    inbox = muse_inbox(cfg, email, otp_mode)
    since = mb.cursor(inbox)
    captured_otp_exc: list[BaseException] = []

    def _doc_otp(_address: str, _timeout: float, _stop_event=None) -> str:
        try:
            return mb.wait_code(inbox, since, cfg.mail_timeout_seconds, match=email)
        except BaseException as exc:
            captured_otp_exc.append(exc)
            raise

    def _resolve_referral() -> str:
        code = ""
        if referral_resolver is not None:
            try:
                code = (referral_resolver() or "").strip().upper()
            except Exception:
                code = ""
        if not code:
            code = (cfg.referral_code or "").strip().upper()
        return code

    day, month, year = random_dob()
    bday = f"{year:04d}-{month:02d}-{day:02d}"
    log(f"HTTP Muse: bắt đầu đăng ký {email}")
    result = dang_ky(
        email,
        _doc_otp,
        region=(getattr(cfg, "muse_http_region", "US") or "US").strip().upper(),
        proxy=_curl_proxy(proxy_url),
        bday=bday,
        cho_otp_giay=float(cfg.otp_timeout_seconds or 120),
        log=log,
        stop_event=stop_event,
        auto_activate=True,
        auto_lease_vm=True,
        auto_get_invite=True,
        auto_redeem=True,
        ref_code_fn=_resolve_referral,
        name_fn=random_name,
    )
    if captured_otp_exc:
        orig_exc = captured_otp_exc[-1]
        if isinstance(orig_exc, (Gmail94FatalError, ShopMailMMOFatalError, OtpCodeSmsFatalError)):
            raise orig_exc
    if (stop_event is not None and stop_event.is_set()) or result.buoc == "cancelled" or result.ly_do == "dung_boi_nguoi_dung":
        raise FlowError("Đã dừng ngay")
    if not result.ok:
        if captured_otp_exc:
            raise captured_otp_exc[-1]
        ly_do = result.ly_do or "khong_ro"
        detail = {
            k: result.chi_tiet.get(k)
            for k in (
                "status",
                "resp",
                "bootstrap_http",
                "flow_state",
                "has_muse_account",
                "ntp_upsell_expected",
                "confirm_state",
                "decline_http",
                "decline_state",
                "login_flow",
                "activated",
            )
            if result.chi_tiet.get(k) is not None
        }
        log(f"  ! HTTP Muse chi tiết: fp={result.fp} buoc={result.buoc} ly_do={ly_do} chi_tiet={detail}")
        if "need_browser:" in ly_do:
            raise NativeNeedsBrowserError(ly_do.split("need_browser:", 1)[1] or "unsupported_state")
        if "account_selection_required" in ly_do:
            raise NativeNeedsBrowserError("account_selection_required")
        if result.chi_tiet.get("has_muse_account") and "state=none" in ly_do.lower():
            raise NativeNeedsBrowserError("existing_muse_account")
        low_err = ly_do.lower()
        if any(k in low_err for k in ("timed out", "timeout", "curl: (28)", "err_timed_out")):
            raise FlowError(f"HTTP Muse lỗi mạng (err_timed_out - err_network): {ly_do}")
        if any(
            k in low_err
            for k in (
                "connection",
                "curl: (7)",
                "curl: (35)",
                "curl: (56)",
                "proxy",
                "tunnel",
                "err_network",
                "err_connection",
            )
        ):
            raise FlowError(f"HTTP Muse lỗi mạng (err_connection - err_network): {ly_do}")
        if "registrationBlocked" in ly_do:
            raise RotateIPError(
                "Muse báo: Bạn hiện không thể tạo tài khoản mới "
                "(HTTP registrationBlocked - khong the tao tai khoan)"
            )
        if "checkpoint" in ly_do.lower():
            raise RotateIPError(
                "Meta bắt xác nhận người thật (HTTP checkpoint - nguoi that)"
            )
        raise FlowError(f"HTTP Muse lỗi bước {result.buoc}: {ly_do}")
    if not result.invite_code:
        detail = (
            result.chi_tiet.get("activate_err")
            or result.chi_tiet.get("invite_err")
            or result.ly_do
            or "khong_lay_duoc_ma_moi"
        )
        missing_detail = {
            k: result.chi_tiet.get(k)
            for k in (
                "status",
                "flow_state",
                "has_muse_account",
                "ntp_upsell_expected",
                "confirm_state",
                "decline_http",
                "decline_state",
                "login_flow",
                "activated",
                "checkpoint",
                "checkpoint_url",
                "activate_err",
                "invite_err",
            )
            if result.chi_tiet.get(k) is not None
        }
        log(f"  ! HTTP Muse chi tiết: fp={result.fp} buoc={result.buoc} ly_do={detail} chi_tiet={missing_detail}")
        if result.cookies.get("hatch_sess"):
            log("  ! HTTP Muse chưa kích hoạt được -> đưa phiên sang Chrome để hoàn tất")
            added = apply_cookies_to_context(context, result.cookie_list, log=log)
            if added <= 0:
                raise FlowError("HTTP Muse không nạp được cookie vào trình duyệt cho bước kích hoạt")
            page = context.new_page()
            page.set_default_timeout(45_000)
            goto(page, cfg.muse_url, log)
            stage = wait_muse_stage(page, log, timeout=120)
            log(f"  + HTTP→Chrome vào màn hình: {stage}")
            is_new = not bool(result.chi_tiet.get("login_flow"))
            return complete_muse_flow(
                page,
                context,
                cfg,
                email,
                log,
                referral_resolver,
                stage,
                is_new_account=is_new,
            )
        raise FlowError(f"HTTP Muse không lấy được mã mời: {detail}")

    added = apply_cookies_to_context(context, result.cookie_list, log=log)
    if added <= 0:
        raise FlowError("HTTP Muse không nạp được cookie vào trình duyệt")

    if result.redeemed:
        append_redeemed(cfg, email)

    try:
        states_dir = os.path.join(cfg.abs(cfg.logs_dir), "states")
        os.makedirs(states_dir, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.@-]+", "_", email)
        context.storage_state(path=os.path.join(states_dir, f"{safe}.json"))
    except Exception:
        pass

    log(f"  + HTTP Muse xong: mã mời {result.invite_code}, quy đổi={'có' if result.redeemed else 'không'}")
    page = context.new_page()
    return {
        "page": page,
        "invite": result.invite_code,
        "email": email,
        "redeemed": bool(result.redeemed),
    }


def muse_signup(
    context,
    cfg: Config,
    mb: Mailbox,
    mailbox_lock,
    email: str,
    log: Log,
    otp_mode: str = "",
    referral_resolver: Callable[[], str] | None = None,
    proxy_url: str = "",
    stop_event=None,
) -> dict:
    """Dang ky (hoac dang nhap) Muse bang email, tra ve ma moi."""
    if getattr(cfg, "muse_http_signup", False):
        try:
            return muse_signup_native(
                context,
                cfg,
                mb,
                email,
                log,
                otp_mode=otp_mode,
                referral_resolver=referral_resolver,
                proxy_url=proxy_url,
                stop_event=stop_event,
            )
        except NativeNeedsBrowserError as exc:
            log(f"  ! HTTP Muse cần Chrome cho bước {exc} -> chuyển sang luồng Playwright")
    page = context.new_page()
    page.set_default_timeout(45_000)
    goto(page, cfg.muse_url, log)
    # Doi su kien 'load' (JS bundle React tai xong, ~1-2s; KHONG dung networkidle 25s) de tranh React hydrate xoa o email
    try:
        page.wait_for_load_state("load", timeout=15_000)
    except Exception:
        pass
    page.wait_for_timeout(800)
    field = page.get_by_placeholder(MUSE_EMAIL_PLACEHOLDER)
    init_deadline = time.time() + 25.0
    while time.time() < init_deadline:
        if field.count() > 0 and field.first.is_visible():
            break
        low0 = _body_lower(page)
        if _has_cookie_text(low0):
            accept_meta_cookies(page, log)
            continue
        if "chào mừng bạn đến với muse" in low0 or "welcome to muse" in low0:
            break
        page.wait_for_timeout(400)
    accept_meta_cookies(page, log)
    dismiss_popups(page, log)
    if has_text(page, "Chào mừng bạn đến với Muse") or has_text(page, "Welcome to Muse"):
        click_text(page, ["Dùng email hoặc số di động", "Use email or phone"], log, timeout=20_000)
        page.wait_for_timeout(800)
        dismiss_popups(page, log)
    field.wait_for(state="visible", timeout=60_000)
    type_into(field, email)
    # Kiem tra lai sau 600ms xem React hydration co xoa trang o email hay khong
    page.wait_for_timeout(600)
    try:
        if field.input_value().strip().lower() != email.strip().lower():
            type_into(field, email)
            page.wait_for_timeout(500)
    except Exception:
        pass
    if not wait_enabled(page, ["Tiếp tục", "Continue"], 12):
        # React doi khi chua bat nut neu go luc trang dang hydrate -> kich lai su kien input
        try:
            field.click()
            field.press("End")
            field.press("Backspace")
            field.type(email[-1], delay=50)
        except Exception:
            pass
        wait_enabled(page, ["Tiếp tục", "Continue"], 10)
    page.wait_for_timeout(350)
    inbox = muse_inbox(cfg, email, otp_mode)

    since = mb.cursor(inbox)
    reached_otp = False
    for submit_try in range(3):
        # Bao dam gia tri email van nam trong o truoc khi bam Tiep tuc (tranh React SSR reset ve rong)
        try:
            if field.count() > 0 and field.first.is_visible():
                cur_val = field.first.input_value().strip().lower()
                if cur_val != email.strip().lower():
                    type_into(field.first, email)
                    page.wait_for_timeout(450)
        except Exception:
            pass
        try:
            click_text(page, ["Tiếp tục", "Continue"], log, timeout=12_000)
        except FlowError:
            if submit_try < 2:
                log("  ! nút Tiếp tục chưa bật, tải lại / gõ lại email")
                if submit_try == 1:
                    goto(page, cfg.muse_url, log)
                    try:
                        page.wait_for_load_state("load", timeout=12_000)
                    except Exception:
                        pass
                    page.wait_for_timeout(900)
                    if has_text(page, "Chào mừng bạn đến với Muse") or has_text(page, "Welcome to Muse"):
                        click_text(page, ["Dùng email hoặc số di động", "Use email or phone"], log, timeout=15_000)
                        page.wait_for_timeout(600)
                    field = page.get_by_placeholder(MUSE_EMAIL_PLACEHOLDER)
                    field.wait_for(state="visible", timeout=30_000)
                type_into(field, email)
                wait_enabled(page, ["Tiếp tục", "Continue"], 12)
                continue
            raise FlowError("Không bấm được nút Tiếp tục ở muse.ai")

        wait_s = 10.0 if submit_try < 2 else 18.0
        step_deadline = time.time() + wait_s
        while time.time() < step_deadline:
            low_s = _body_lower(page)
            if "nhập mã" in low_s or "enter code" in low_s or "enter the code" in low_s:
                reached_otp = True
                break
            if "không thể gửi mã" in low_s or "unable to send code" in low_s or "couldn't send code" in low_s:
                raise FlowError("muse.ai từ chối gửi mã cho email này (bị giới hạn tần suất) - đổi gmail hoặc đợi")
            if _has_cookie_text(low_s):
                accept_meta_cookies(page, log)
            page.wait_for_timeout(450)
        if reached_otp:
            break
        # Chua sang o Nhap ma -> kiem tra xem React co xoa trang o email hoac chua gan onClick khong
        if submit_try < 2:
            dismiss_popups(page, log)
            try:
                if field.count() > 0 and field.first.is_visible():
                    log(f"  ! chưa sang ô Nhập mã (React nạp lại ô email) -> gõ lại & bấm Tiếp tục ({submit_try + 2}/3)")
                    type_into(field.first, email)
                    page.wait_for_timeout(600)
                    continue
            except Exception:
                pass
    if not reached_otp:
        if has_text(page, "không thể gửi mã"):
            raise FlowError("muse.ai từ chối gửi mã cho email này (bị giới hạn tần suất) - đổi gmail hoặc đợi")
        body = page.inner_text("body")[:220].replace("\n", " | ")
        raise FlowError(f"muse.ai không hiện ô nhập mã ({body})")
    code = mb.wait_code(inbox, since, cfg.mail_timeout_seconds, match=email)
    log(f"  + OTP Muse: {code}")

    stage = "otp"
    rejected_codes: set[str] = set()
    for attempt in range(3):
        if not has_text(page, "Nhập mã"):
            break
        otp = find_otp_input(page)
        if otp is None:
            page.wait_for_timeout(800)
            continue
        type_otp(page, code, log)
        page.wait_for_timeout(700)
        try:
            stage = wait_muse_stage(page, log, timeout=120, stop_event=stop_event)
        except FlowError:
            if not (stop_event is not None and stop_event.is_set()) and not page.is_closed() and has_text(page, "Nhập mã"):
                stage = "bad_otp"
            else:
                raise
        if stage != "bad_otp":
            break
        rejected_codes.add(code)
        log("  ! mã bị từ chối / hết hạn, xin mã mới")
        since = mb.cursor(inbox)
        try:
            click_text(page, ["Gửi lại mã", "Resend"], log, timeout=15_000)
        except Exception:
            pass
        page.wait_for_timeout(800)
        try:
            new_code = mb.wait_code(inbox, since, 150, fallback_after=1000, match=email)
        except (Gmail94FatalError, ShopMailMMOFatalError, OtpCodeSmsFatalError):
            raise
        except MailError as exc:
            raise FlowError("Muse không gửi lại mã (nghi bị giới hạn tần suất): " + str(exc)) from exc
        if new_code in rejected_codes:
            raise FlowError(f"Muse gửi lặp mã OTP bị từ chối ({new_code}) - email tạm bị giới hạn")
        code = new_code
        log(f"  + OTP Muse mới: {code}")
    if stage == "otp":
        stage = muse_stage(page)
        if stage not in ("birthday", "disclosure", "chat", "meta_choice"):
            raise FlowError("Muse không nhận mã OTP")
    log(f"  + muse vao man hinh: {stage}")

    return complete_muse_flow(
        page,
        context,
        cfg,
        email,
        log,
        referral_resolver,
        stage,
        stop_event=stop_event,
    )


# ---------------------------------------------------------------- meta
META_EDIT_LINK = [
    "Thêm hoặc chỉnh sửa thông tin liên hệ",
    "Add or edit contact info",
    "Add or edit contact information",
    "Edit contact info",
]
META_ADD_NEW = [
    "Thêm thông tin liên hệ mới",
    "Add new contact info",
    "Add new contact information",
]
META_ADD_EMAIL = [
    "Thêm email",
    "Thêm địa chỉ email",
    "Add email",
    "Add email address",
    "Add an email",
    "Add an email address",
]
META_NEXT = ["Tiếp", "Next", "Continue", "Tiếp tục", "Xác nhận", "Confirm"]
META_DELETE_EMAIL = [
    "Xóa email",
    "Xóa địa chỉ email",
    "Delete email",
    "Delete email address",
    "Remove email",
    "Remove email address",
]
META_DELETE_OK = ["Xóa", "Delete", "Remove"]
META_MANAGE_TITLE = "Thông tin liên hệ"


def open_contact_editor(page: Page, log: Log) -> None:
    """Mo danh sach thong tin lien he (co the phai bam link 2 lan qua dialog mac dinh)."""
    accept_meta_cookies(page, log)
    wait_any_text(page, [META_MANAGE_TITLE, "Contact info", "Contact points"], 60)
    accept_meta_cookies(page, log)
    click_text(page, META_EDIT_LINK, log, timeout=45_000)
    page.wait_for_timeout(600)
    for _ in range(3):
        if wait_text(page, "Thêm thông tin liên hệ mới", 6) or wait_text(page, "Add new contact info", 1.5):
            return
        try:
            click_text(page, META_EDIT_LINK, log, timeout=10_000)
        except FlowError:
            break
        page.wait_for_timeout(700)
    if not wait_any_text(page, ["Thêm thông tin liên hệ mới", "Add new contact info"], 8):
        raise FlowError("Không mở được danh sách thông tin liên hệ")


def add_alias_email(page: Page, cfg: Config, mb: Mailbox, alias: str, log: Log) -> None:
    click_text(page, META_ADD_NEW, log, timeout=40_000)
    page.wait_for_timeout(450)
    click_text(page, META_ADD_EMAIL, log, timeout=40_000)
    page.wait_for_timeout(600)

    field = page.locator("input[type=text]").last
    type_into(field, alias)
    page.wait_for_timeout(250)

    since = mb.cursor(alias)
    click_text(page, META_NEXT, log)
    page.wait_for_timeout(800)

    code = mb.wait_code(alias, since, cfg.mail_timeout_seconds, match=alias)
    log(f"  + OTP Meta: {code}")

    otp_field = page.locator("input[type=text]").last
    type_into(otp_field, code, delay=35)
    page.wait_for_timeout(300)
    click_text(page, META_NEXT, log)
    # Cho nhanh den khi hop thoai nhap OTP dong (hoac nut Dong / trang thong tin hien ra), toi da 11s
    page.wait_for_timeout(1200)
    done_deadline = time.time() + 10.0
    while time.time() < done_deadline:
        low = _body_lower(page)
        if "đã thêm" in low or "added" in low or "thông tin liên hệ mặc định" in low or "thêm thông tin liên hệ mới" in low:
            break
        if "default contact" in low or "add new contact info" in low:
            break
        if page.locator("input[type=text]").count() == 0:
            page.wait_for_timeout(600)
            break
        page.wait_for_timeout(500)


def ensure_default(page: Page, alias: str, log: Log) -> None:
    """Meta thuong tu dat email moi lam mac dinh; chi can kiem tra lai cho chac."""
    page.wait_for_timeout(450)
    checked = None
    try:
        checked = page.evaluate(
            "(a) => { const esc = (window.CSS && CSS.escape) ? CSS.escape(a) : a.replace(/[\"\\\\]/g, '\\\\$&'); const r = document.querySelector(`input[type=radio][name=\"${esc}\"]`); return r ? r.checked : null; }",
            alias,
        )
    except Exception:
        checked = None
    if checked is True:
        log("  + email moi da la mac dinh")
        return
    if checked is False:
        try:
            page.locator(f'input[type=radio][name="{alias}"]').first.click(force=True, timeout=6000)
            page.wait_for_timeout(1500)
            log("  + da dat email moi lam mac dinh")
            return
        except Exception:
            pass
    log("  + bo qua buoc dat mac dinh (Meta tu xu ly)")


def click_visible_text(page: Page, text: str, log: Log, timeout: int = 15_000) -> bool:
    """Bam phan tu co text hien thi dau tien (tranh locator tro vao element an)."""
    deadline = time.time() + timeout / 1000
    while time.time() < deadline:
        loc = page.get_by_text(text, exact=True)
        for index in range(min(loc.count(), 8)):
            element = loc.nth(index)
            try:
                if element.is_visible():
                    element.click(timeout=6000)
                    return True
            except Exception:
                continue
        page.wait_for_timeout(400)
    return False


def delete_original_email(page: Page, contact_url: str, email: str, log: Log) -> None:
    if not wait_any_text(page, ["Thêm thông tin liên hệ mới", "Add new contact info"], 0.6):
        on_contact_page = any(
            has_text(page, t)
            for t in ("Thông tin liên hệ mặc định", "Default contact", META_MANAGE_TITLE, "Contact info")
        )
        if on_contact_page:
            # Da o san trang lien he mac dinh -> mo thang editor, tranh goto(contact_url) lan 3 lang phi 6-10s
            try:
                open_contact_editor(page, log)
            except FlowError:
                goto(page, contact_url, log)
                wait_any_text(page, ["Thông tin liên hệ mặc định", "Default contact"], 60)
                open_contact_editor(page, log)
        else:
            # Meta thuong nhay ve Trang chu sau khi them email -> mo lai trang lien he
            goto(page, contact_url, log)
            wait_any_text(page, ["Thông tin liên hệ mặc định", "Default contact"], 60)
            open_contact_editor(page, log)
    page.wait_for_timeout(500)
    if page.get_by_text(email, exact=True).count() == 0:
        log(f"  + {email} da khong con trong Tai khoan Meta, bo qua buoc xoa")
        return
    if not click_visible_text(page, email, log, 20_000):
        raise FlowError(f"Khong bam duoc dong email {email} trong danh sach")
    page.wait_for_timeout(600)
    click_text(page, META_DELETE_EMAIL, log, timeout=30_000)
    page.wait_for_timeout(500)
    if not wait_any_text(page, ["Xóa email?", "Delete email?"], 15):
        log("  ! khong thay hop thoai xac nhan xoa")
    ok = page.get_by_role("button", name="Xóa", exact=True)
    clicked = False
    for index in range(min(ok.count(), 6)):
        try:
            if ok.nth(index).is_visible():
                ok.nth(index).click(timeout=6000)
                clicked = True
                break
        except Exception:
            continue
    if not clicked:
        click_text(page, META_DELETE_OK, log, timeout=25_000)
    # Cho nhanh den khi email cu bien mat khoi giao dien (toi da 10s thay vi ngu cung 8s)
    page.wait_for_timeout(1200)
    del_deadline = time.time() + 9.0
    while time.time() < del_deadline:
        low = _body_lower(page)
        if email.lower() not in low or "thông tin liên hệ mặc định" in low or "default contact" in low:
            break
        page.wait_for_timeout(500)
    if has_text(page, email) and not has_text(page, "Thông tin liên hệ mặc định") and not has_text(page, "Default contact"):
        log("  ! can kiem tra lai danh sach lien he")


def meta_swap_email(context, cfg: Config, mb: Mailbox, email: str, alias: str, log: Log, login_timeout: int = 90) -> str:
    page = context.new_page()
    page.set_default_timeout(45_000)
    goto(page, cfg.meta_contact_url, log)
    page.wait_for_timeout(600)
    accept_meta_cookies(page, log)
    if not wait_any_text(page, ["Tài khoản Meta", "Meta Account"], login_timeout):
        accept_meta_cookies(page, log)
        if not wait_any_text(page, ["Tài khoản Meta", "Meta Account"], min(15, login_timeout)):
            raise FlowError("Khong dang nhap duoc Accounts Center")
    page.wait_for_timeout(500)
    try:
        existing = [x for x in re.findall(r"[\w.+-]+@" + re.escape(cfg.mail_domain), page.inner_text("body"), re.I)
                    if x.lower() != email.lower()]
    except Exception:
        existing = []
    if existing:
        alias = existing[0]
        log(f"  + da co email {alias}, bo qua buoc them")
    else:
        open_contact_editor(page, log)
        add_alias_email(page, cfg, mb, alias, log)
    log("  + quay lai trang thong tin lien he")
    goto(page, cfg.meta_contact_url, log)
    wait_any_text(page, ["Thông tin liên hệ mặc định", "Default contact"], 60)
    page.wait_for_timeout(500)
    ensure_default(page, alias, log)
    delete_original_email(page, cfg.meta_contact_url, email, log)

    # xac minh gmail da bi xoa that su, de gmail con dung lai duoc
    page.wait_for_timeout(800)
    still_there = False
    try:
        if not wait_any_text(page, ["Thêm thông tin liên hệ mới", "Add new contact info"], 2):
            click_text(page, META_EDIT_LINK, log, timeout=12_000)
            wait_any_text(page, ["Thêm thông tin liên hệ mới", "Add new contact info"], 6)
        still_there = page.get_by_text(email, exact=True).count() > 0
    except Exception:
        still_there = False
    if still_there:
        raise FlowError(f"Chua xoa duoc {email} khoi Tai khoan Meta")
    log(f"  + da thay lien he: {alias} (xoa {email}, gmail da duoc giai phong)")
    return alias


def redeem_invite(page: Page, code: str, log: Log) -> bool:
    """Quy doi ma gioi thieu: Cai dat -> Quy doi ma loi moi -> nhap ma -> Xac nhan."""
    code = (code or "").strip().upper()
    if not code:
        log("  ! chua cau hinh ma gioi thieu, bo qua buoc quy doi")
        return False
    log(f"  + quy doi ma {code}")
    if not open_muse_settings(page, log):
        log("  ! khong mo duoc Cai dat cua Muse")
        return False
    try:
        page.get_by_text("Quy đổi mã lời mời", exact=False).first.click(timeout=15_000)
    except Exception:
        try:
            click_text(page, ["Quy đổi mã lời mời", "Redeem invite code"], log, timeout=10_000)
        except FlowError:
            log("  ! khong thay muc 'Quy đổi mã lời mời' trong Cai dat")
            return False
    page.wait_for_timeout(600)

    field = page.get_by_label("Mã lời mời")
    if field.count() == 0:
        field = page.locator('input[type="text"]:visible').last
    try:
        type_into(field, code, delay=30)
    except Exception as exc:
        log(f"  ! khong nhap duoc ma quy doi: {exc}")
        return False
    page.wait_for_timeout(300)

    confirm = page.get_by_role("button", name="Xác nhận", exact=True)
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            if confirm.count() and confirm.first.is_enabled():
                confirm.first.click(timeout=5000)
                break
        except Exception:
            pass
        page.wait_for_timeout(300)
    else:
        log("  ! nut Xac nhan quy doi khong bat")
        return False

    # Poll nhanh ket qua quy doi (thoat ngay khi thay thong bao thanh cong/tu choi, toi da 7s)
    page.wait_for_timeout(1000)
    res_deadline = time.time() + 6.5
    while time.time() < res_deadline:
        body = _body_lower(page)
        for marker in ("thành công", "da quy doi", "đã quy đổi", "chúc mừng", "success"):
            if marker in body:
                log("  + quy doi ma thanh cong")
                return True
        if "mã" in body and ("không hợp lệ" in body or "không đúng" in body or "đã được sử dụng" in body):
            log("  ! ma quy doi bi tu choi")
            return False
        page.wait_for_timeout(450)
    log("  + da gui ma quy doi")
    return True


def open_muse_settings(page: Page, log: Log) -> bool:
    """Mo man hinh Cai dat: bam icon Cai dat -> bam muc 'Cai dat' trong menu."""
    try:
        page.get_by_role("button", name="Cài đặt").first.click(timeout=10_000)
    except Exception:
        try:
            click_text(page, ["Cài đặt", "Settings"], log, timeout=8_000)
        except FlowError:
            return False
    page.wait_for_timeout(600)
    menu = page.locator('[role=menuitem]:has-text("Cài đặt")')
    try:
        if menu.count():
            menu.last.click(timeout=6000)
        else:
            page.get_by_text("Cài đặt", exact=True).last.click(timeout=6000)
    except Exception:
        pass
    page.wait_for_timeout(600)
    return wait_text(page, "Quy đổi mã lời mời", 20) or has_text(page, "Cài đặt")
