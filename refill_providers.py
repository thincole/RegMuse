"""Bo dieu phoi tu thue bu mail thong nhat cho 5 nha cung cap OTP."""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

from config import (
    Config,
    append_gmail94_accounts,
    append_otpaptm_accounts,
    append_otpcodesms_accounts,
    append_otpgmail_accounts,
    append_shopmailmmo_accounts,
)
from gmail94 import Gmail94FatalError
from otpaptm import OtpAptmFatalError, is_otpaptm_out_of_stock
from otpcodesms import OtpCodeSmsFatalError, is_otpcodesms_out_of_stock
from otpgmail import OtpGmailFatalError
from shopmailmmo import ShopMailMMOFatalError, is_out_of_stock_error


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    log_tag: str
    stock_tag: str
    enable_attr: str
    api_key_attr: str
    max_attr: str
    qty_attr: str
    file_attr: str
    mb_attr: str
    accounts_attr: str
    fatal_exc: tuple[type[BaseException], ...]
    append_fn: Callable[[str, list[Any]], None]
    fetch_orders: Callable[[Any, Config, int], tuple[list[Any], dict[str, Any]]]
    start_msg: Callable[[Config, int], str]
    require_service_attr: str = ""
    out_of_stock_fn: Callable[[str], bool] | None = None
    out_of_stock_wait_sec: float = 15.0
    out_of_stock_reset_err: bool = False
    empty_counts_as_error: bool = False
    balance_from_meta: bool = False
    include_total_vnd: bool = True
    check_meta_fatal: bool = False
    empty_msg: str = "Không trả về mail nào -> thử lại sau 15s"
    stock_msg_verb: str = "canh thử lại"
    fatal_msg_prefix: str = "Tắt thuê bù"
    mail_noun: str = "mail"
    extra_success_tag: Callable[[Config], str] | None = None


def _rent_otpcodesms(mb: Any, cfg: Config, qty: int) -> tuple[list[Any], dict[str, Any]]:
    ver = (cfg.otpcodesms_version or "v1").strip().lower() or "v1"
    svc = (cfg.otpcodesms_service or "").strip()
    dom = (cfg.otpcodesms_domain or "gmail.com").strip().lower() or "gmail.com"
    return mb.client.rent(service=svc, version=ver, domain=dom, count=qty)


def _rent_otpaptm(mb: Any, _cfg: Config, qty: int) -> tuple[list[Any], dict[str, Any]]:
    return mb.client.rent(count=qty)


def _rent_shopmailmmo(mb: Any, cfg: Config, qty: int) -> tuple[list[Any], dict[str, Any]]:
    svc = (cfg.shopmailmmo_service or "otp_gmail_museai").strip().lower() or "otp_gmail_museai"
    return mb.client.create_orders(service=svc, quantity=qty)


def _rent_gmail94(mb: Any, cfg: Config, qty: int) -> tuple[list[Any], dict[str, Any]]:
    svc = (cfg.gmail94_service or "museai").strip().lower() or "museai"
    return mb.client.create_orders(service=svc, quantity=qty)


def _rent_otpgmail(mb: Any, cfg: Config, qty: int) -> tuple[list[Any], dict[str, Any]]:
    svc = (cfg.otpgmail_service or "mta").strip() or "mta"
    dom = (cfg.otpgmail_domain or "gmail.com").strip().lower() or "gmail.com"
    wh = int(cfg.otpgmail_warehouse if cfg.otpgmail_warehouse is not None else 99)
    return mb.client.create_orders(service=svc, quantity=qty, domain=dom, warehouse=wh)


def _cs_start_msg(cfg: Config, qty: int) -> str:
    ver = (cfg.otpcodesms_version or "v1").strip().lower() or "v1"
    svc = (cfg.otpcodesms_service or "").strip()
    return f"Pool thiếu mail -> đang thuê thêm {qty} Gmail ({ver.upper()}, dv={svc})..."


def _og_start_msg(cfg: Config, qty: int) -> str:
    svc = (cfg.otpgmail_service or "mta").strip() or "mta"
    dom = (cfg.otpgmail_domain or "gmail.com").strip().lower() or "gmail.com"
    wh = int(cfg.otpgmail_warehouse if cfg.otpgmail_warehouse is not None else 99)
    wh_txt = "tự chọn (99)" if wh == 99 else f"kho {wh}"
    return f"Pool hết mail -> đang thuê thêm {qty} mail {svc} ({dom}, {wh_txt})..."


PROVIDERS: dict[str, ProviderSpec] = {
    "otpcodesms": ProviderSpec(
        name="otpcodesms",
        log_tag="[TỰ THUÊ BÙ OtpCodeSMS]",
        stock_tag="[CANH KHO OtpCodeSMS]",
        enable_attr="otpcodesms_auto_refill",
        api_key_attr="otpcodesms_api_key",
        require_service_attr="otpcodesms_service",
        max_attr="otpcodesms_refill_max",
        qty_attr="otpcodesms_refill_qty",
        file_attr="otpcodesms_gmail_file",
        mb_attr="otpcodesms_mb",
        accounts_attr="otpcodesms_accounts",
        fatal_exc=(OtpCodeSmsFatalError,),
        out_of_stock_fn=is_otpcodesms_out_of_stock,
        out_of_stock_wait_sec=30.0,
        out_of_stock_reset_err=True,
        append_fn=append_otpcodesms_accounts,
        fetch_orders=_rent_otpcodesms,
        start_msg=_cs_start_msg,
        check_meta_fatal=True,
        extra_success_tag=lambda c: ((c.otpcodesms_version or "v1").strip().lower() or "v1").upper(),
    ),
    "otpaptm": ProviderSpec(
        name="otpaptm",
        log_tag="[TỰ THUÊ BÙ OtpAPTM]",
        stock_tag="[CANH KHO OtpAPTM]",
        enable_attr="otpaptm_auto_refill",
        api_key_attr="otpaptm_api_key",
        max_attr="otpaptm_refill_max",
        qty_attr="otpaptm_refill_qty",
        file_attr="otpaptm_gmail_file",
        mb_attr="otpaptm_mb",
        accounts_attr="otpaptm_accounts",
        fatal_exc=(OtpAptmFatalError,),
        out_of_stock_fn=is_otpaptm_out_of_stock,
        out_of_stock_wait_sec=30.0,
        out_of_stock_reset_err=True,
        append_fn=append_otpaptm_accounts,
        fetch_orders=_rent_otpaptm,
        start_msg=lambda _c, q: f"Pool thiếu mail -> đang thuê thêm {q} @icloud.com...",
        balance_from_meta=True,
        mail_noun="mail",
    ),
    "shopmailmmo": ProviderSpec(
        name="shopmailmmo",
        log_tag="[TỰ THUÊ BÙ ShopMailMMO]",
        stock_tag="[CANH KHO ShopMailMMO]",
        enable_attr="shopmailmmo_auto_refill",
        api_key_attr="shopmailmmo_api_key",
        max_attr="shopmailmmo_refill_max",
        qty_attr="shopmailmmo_refill_qty",
        file_attr="shopmailmmo_gmail_file",
        mb_attr="shopmailmmo_mb",
        accounts_attr="shopmailmmo_accounts",
        fatal_exc=(ShopMailMMOFatalError,),
        out_of_stock_fn=is_out_of_stock_error,
        out_of_stock_wait_sec=15.0,
        append_fn=append_shopmailmmo_accounts,
        fetch_orders=_rent_shopmailmmo,
        start_msg=lambda c, q: (
            f"Pool thiếu mail -> đang thuê thêm {q} Gmail dịch vụ "
            f"{(c.shopmailmmo_service or 'otp_gmail_museai').strip().lower() or 'otp_gmail_museai'}..."
        ),
        mail_noun="Gmail",
    ),
    "gmail94": ProviderSpec(
        name="gmail94",
        log_tag="[TỰ THUÊ BÙ Gmail94]",
        stock_tag="[CANH KHO Gmail94]",
        enable_attr="gmail94_auto_refill",
        api_key_attr="gmail94_api_key",
        max_attr="gmail94_refill_max",
        qty_attr="gmail94_refill_qty",
        file_attr="gmail94_gmail_file",
        mb_attr="gmail94_mb",
        accounts_attr="gmail94_accounts",
        fatal_exc=(Gmail94FatalError,),
        out_of_stock_fn=is_out_of_stock_error,
        out_of_stock_wait_sec=15.0,
        append_fn=append_gmail94_accounts,
        fetch_orders=_rent_gmail94,
        start_msg=lambda c, q: (
            f"Pool thiếu mail -> đang thuê thêm {q} Gmail dịch vụ "
            f"{(c.gmail94_service or 'museai').strip().lower() or 'museai'}..."
        ),
        include_total_vnd=False,
        empty_msg="Không trả về mail nào -> canh lại sau 15s",
        stock_msg_verb="canh vợt lại",
        mail_noun="Gmail",
    ),
    "otpgmail": ProviderSpec(
        name="otpgmail",
        log_tag="[TỰ THUÊ BÙ]",
        stock_tag="[TỰ THUÊ BÙ]",
        enable_attr="otpgmail_auto_refill",
        api_key_attr="otpgmail_api_key",
        max_attr="otpgmail_refill_max",
        qty_attr="otpgmail_refill_qty",
        file_attr="otpgmail_gmail_file",
        mb_attr="otpgmail_mb",
        accounts_attr="otpgmail_accounts",
        fatal_exc=(OtpGmailFatalError,),
        append_fn=append_otpgmail_accounts,
        fetch_orders=_rent_otpgmail,
        start_msg=_og_start_msg,
        empty_counts_as_error=True,
        fatal_msg_prefix="Tắt thuê bù do OtpGmail",
    ),
}

PROVIDER_ORDER: tuple[str, ...] = ("otpcodesms", "otpaptm", "shopmailmmo", "gmail94", "otpgmail")


def active_refill_provider(runner: Any) -> str:
    """Tra ve nguon tu thue bu dang bat theo thu tu uu tien (otp_mode duoc day len dau)."""
    if runner._refill_exhausted or runner.stop.is_set():
        return ""
    cfg = runner.cfg
    order = list(PROVIDER_ORDER)
    if runner.otp_mode in order:
        order.remove(runner.otp_mode)
        order.insert(0, runner.otp_mode)
    for name in order:
        spec = PROVIDERS[name]
        enabled = bool(getattr(cfg, spec.enable_attr, False))
        has_key = bool((getattr(cfg, spec.api_key_attr, "") or "").strip())
        has_svc = (not spec.require_service_attr) or bool((getattr(cfg, spec.require_service_attr, "") or "").strip())
        has_mb = getattr(runner, spec.mb_attr, None) is not None
        max_cap = int(getattr(cfg, spec.max_attr, 0) or 0)
        if enabled and has_key and has_svc and has_mb and (max_cap <= 0 or runner._refilled_count < max_cap):
            return name
    return ""


def _compute_qty(cfg: Config, spec: ProviderSpec, need_count: int, exact_count: bool) -> tuple[int, int]:
    max_cap = max(0, int(getattr(cfg, spec.max_attr, 0) or 0))
    base_qty = max(1, int(getattr(cfg, spec.qty_attr, 1) or 1))
    if exact_count and need_count > 0:
        qty = int(need_count)
    elif need_count > 0:
        qty = max(base_qty, int(need_count))
    else:
        qty = base_qty
    return qty, max_cap


def _record_transient_error(runner: Any, spec: ProviderSpec, exc_msg: str) -> None:
    runner._refill_consec_err += 1
    if runner._refill_consec_err >= 5:
        runner._refill_exhausted = True
        runner.log(f"! {spec.log_tag} Lỗi 5 lần liên tiếp ({exc_msg}) -> dừng thuê thêm.")
    else:
        wait_s = min(20.0 * runner._refill_consec_err, 120.0)
        runner._refill_next_try_at = time.time() + wait_s
        runner.log(
            f"! {spec.log_tag} Lỗi lần {runner._refill_consec_err}/5 ({exc_msg}) -> thử lại sau {int(wait_s)}s"
        )


def try_refill_provider(runner: Any, need_count: int = 0, exact_count: bool = False) -> list[str]:
    """Thue bu mail tu nha cung cap dang bat (co khoa chong goi trung va canh kho)."""
    with runner._refill_lock:
        name = active_refill_provider(runner)
        if not name:
            return []
        if time.time() < runner._refill_next_try_at:
            return []

        spec = PROVIDERS[name]
        cfg = runner.cfg
        mb = getattr(runner, spec.mb_attr)
        assert mb is not None

        qty, max_cap = _compute_qty(cfg, spec, need_count, exact_count)
        if max_cap > 0:
            left = max_cap - runner._refilled_count
            if left <= 0:
                runner._refill_exhausted = True
                runner.log(f"! {spec.log_tag} Đã chạm trần {max_cap} mail/lượt chạy — dừng thuê thêm.")
                return []
            qty = min(qty, left)

        runner.log(f"{spec.log_tag} {spec.start_msg(cfg, qty)}")
        try:
            orders, meta = spec.fetch_orders(mb, cfg, qty)
        except spec.fatal_exc as exc:
            runner._refill_exhausted = True
            runner.log(
                f"! {spec.log_tag} {spec.fatal_msg_prefix} ({exc}) "
                f"-> tiếp tục chạy nốt các {spec.mail_noun} còn trong pool."
            )
            return []
        except Exception as exc:
            if spec.out_of_stock_fn and spec.out_of_stock_fn(str(exc)):
                if spec.out_of_stock_reset_err:
                    runner._refill_consec_err = 0
                runner._refill_next_try_at = time.time() + spec.out_of_stock_wait_sec
                runner.log(
                    f"! {spec.stock_tag} Kho tạm hết hàng ({exc}) "
                    f"-> {spec.stock_msg_verb} sau {int(spec.out_of_stock_wait_sec)}s"
                )
                return []
            _record_transient_error(runner, spec, str(exc))
            return []

        if not orders:
            if spec.empty_counts_as_error:
                runner._refill_consec_err += 1
                wait_s = min(20.0 * runner._refill_consec_err, 120.0)
                runner._refill_next_try_at = time.time() + wait_s
                runner.log(f"! {spec.log_tag} OtpGmail không trả về mail nào -> thử lại sau {int(wait_s)}s")
            else:
                runner._refill_next_try_at = time.time() + 15.0
                runner.log(f"! {spec.stock_tag} {spec.empty_msg}")
            return []

        runner._refill_consec_err = 0
        runner._refilled_count += len(orders)
        if spec.check_meta_fatal and meta.get("fatal_error"):
            runner._refill_exhausted = True
            runner.log(f"! {spec.log_tag} Tắt thuê bù sau khi giao thiếu ({meta['fatal_error']})")
        else:
            runner._refill_next_try_at = time.time() + runner.REFILL_MIN_INTERVAL_SEC

        spec.append_fn(cfg.abs(getattr(cfg, spec.file_attr)), orders)
        accounts_map: dict[str, Any] = getattr(runner, spec.accounts_attr)
        added_emails: list[str] = []
        for item in orders:
            addr = item.email.strip().lower()
            accounts_map[addr] = item
            runner.email_sources[addr] = spec.name
            runner.mailbox.email_sources[addr] = spec.name
            added_emails.append(addr)
        mb.add_accounts(orders)

        now_rent = int(time.time())
        with runner._counter_lock:
            for addr in added_emails:
                runner._gmail_rented_at[addr] = now_rent
                runner._refilled_emails.append((addr, spec.name))

        bal_txt = ""
        if spec.balance_from_meta:
            if meta.get("balance") is not None:
                bal_txt = f", còn dư {meta['balance']:,}đ"
        else:
            try:
                bal_txt = f", còn dư {mb.client.balance():,}đ"
            except Exception:
                pass

        details: list[str] = []
        if spec.extra_success_tag is not None:
            details.append(spec.extra_success_tag(cfg))
        cap_txt = f"{runner._refilled_count}/{max_cap}" if max_cap > 0 else f"{runner._refilled_count}/∞"
        details.append(f"đã bù {cap_txt}")
        if spec.include_total_vnd and "total_vnd" in meta:
            details.append(f"{meta['total_vnd']:,}đ")
        part_txt = f" | giao thiếu: {meta['partial_error']}" if (spec.check_meta_fatal and meta.get("partial_error")) else ""
        runner.log(
            f"{spec.log_tag} Đã thuê thêm {len(orders)} mail ({', '.join(details)}{bal_txt}{part_txt}): "
            + ", ".join(added_emails)
        )
        return added_emails
