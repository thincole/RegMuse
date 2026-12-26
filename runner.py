"""Dieu phoi dang ky nhieu tai khoan: chia luong, moi tai khoan mot context sach."""
from __future__ import annotations

import os
import random
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

from browser import BrowserSession, parse_proxy
from config import (
    MAX_WORKERS,
    Config,
    append_created,
    append_gmail94_accounts,
    append_otpgmail_accounts,
    append_otpaptm_accounts,
    append_otpcodesms_accounts,
    append_shopmailmmo_accounts,
    archive_dead_gmail94,
    archive_dead_otpgmail,
    archive_dead_otpaptm,
    archive_dead_otpcodesms,
    archive_dead_shopmailmmo,
    clear_gmail_state,
    load_all_gmail_entries,
    read_created_counts,
    read_created_stats,
    read_gmail94_accounts,
    read_gmail_states,
    read_gmails,
    read_otpgmail_accounts,
    read_otpaptm_accounts,
    read_otpcodesms_accounts,
    read_rental_timestamps,
    read_shopmailmmo_accounts,
    read_used,
    remove_redeemed,
    remove_selected_wg_file,
    remove_used,
    save_gmail_state,
)
from flows import FlowError, RescuableGateError, meta_swap_email, muse_signup, save_shot
from gmail94 import Gmail94FatalError, Gmail94Mailbox
from mailbox import Mailbox, RoutedMailbox, random_alias
from noise_export import export_from_context, import_account_to_hub, snapshot_context_cookies
from otpgmail import OtpGmailFatalError, OtpGmailMailbox
from otpaptm import OtpAptmFatalError, OtpAptmMailbox, is_otpaptm_out_of_stock
from otpcodesms import OtpCodeSmsFatalError, OtpCodeSmsMailbox, is_otpcodesms_out_of_stock
from sheet import SheetWriter
from shopmailmmo import ShopMailMMOFatalError, ShopMailMMOMailbox, is_out_of_stock_error
from vpn import OpenVPNManager, VPNAuthError, VPNError
from vpn_lease import HubVpnLeaseClient
from webshare import expand_proxy_template, format_webshare_label, is_dynamic_proxy, parse_countries
from wireguard_proxy import WGError, WireGuardPool, WireGuardTunnel

Log = Callable[[str], None]


@dataclass
class Job:
    index: int
    total: int
    email: str
    attempt: int = 1


class Runner:
    # Co che vat kiet Gmail 3 tang truoc khi cho thue bu
    SQUEEZE_T1_REST_SEC = 120.0          # Tang 1: loi tam (IP ban / OTP lag) -> nghi 2p doi IP vat tiep
    SQUEEZE_T2_REST_SEC = 1200.0         # Tang 2: nghi hoi suc 20p roi thu 1 luot tham do
    SQUEEZE_T3_REST_SEC = 21600.0        # Tang 3: ngu 6h roi tu dong thuc day chay tiep dot moi 4 acc (giu trong file 72h)
    SQUEEZE_T3_REPEAT_REST_SEC = 21600.0 # Tang 3 (tu lan thuc day thu 2 lien tiep van bi chan, 0 OK): giu muc ngu 6h
    SQUEEZE_MAX_OK_PER_WAVE = 4          # Mac dinh 4 acc/dot -> ngu 6h roi chay tiep (doi 4/5 trong tab Cai Dat)

    def _max_ok_per_wave(self) -> int:
        try:
            val = int(getattr(self.cfg, "squeeze_max_ok_per_wave", self.SQUEEZE_MAX_OK_PER_WAVE) or self.SQUEEZE_MAX_OK_PER_WAVE)
        except Exception:
            val = self.SQUEEZE_MAX_OK_PER_WAVE
        return 5 if val == 5 else 4
    REFILL_WAKE_WINDOW_SEC = 300.0   # 5 phut: con mail sap day <=5p -> giu luong cho hoi suc khi Tat tu bu
    REFILL_MIN_INTERVAL_SEC = 180.0  # 3 phut khoa cung toi thieu giua 2 lan tu thue bu

    @staticmethod
    def _target_live_mails(workers: int) -> int:
        """So mail Tang 1 duy tri song song = workers - 3 (chua 3 luong tham do mail cu Tang 2/3)."""
        w = max(1, int(workers or 1))
        reserve = 3 if w >= 12 else (2 if w >= 6 else 0)
        return max(1, w - reserve)

    def __init__(
        self,
        cfg: Config,
        log: Callable[[str], None],
        stop_event: threading.Event,
        selected_emails: list[str] | None = None,
        email_sources: dict[str, str] | None = None,
        force_stop_event: threading.Event | None = None,
    ):
        self.cfg = cfg
        self.log = log
        self.stop = stop_event
        self.force_stop_event = force_stop_event if force_stop_event is not None else threading.Event()
        self._sessions_lock = threading.Lock()
        self._active_sessions: set[BrowserSession] = set()
        self.selected_emails = selected_emails
        self.email_sources: dict[str, str] = {addr: src for addr, src in load_all_gmail_entries(cfg)}
        if email_sources:
            for k, v in email_sources.items():
                self.email_sources[str(k).strip().lower()] = str(v).strip().lower()
        self.otp_mode = (cfg.gmail_otp_mode or "auto").strip().lower()
        self.direct_mb = Mailbox(
            cfg.mail_api_base,
            min(1.5, max(1.0, float(cfg.mail_poll_seconds or 4.0))),
            cfg.mail_timeout_seconds,
        )
        self.otpgmail_accounts = read_otpgmail_accounts(cfg)
        self.otpgmail_mb: OtpGmailMailbox | None = (
            OtpGmailMailbox(
                api_key=cfg.otpgmail_api_key,
                base=cfg.otpgmail_api_base,
                accounts=self.otpgmail_accounts,
                poll=max(float(cfg.mail_poll_seconds), 4.0),
                timeout=cfg.mail_timeout_seconds,
            )
            if (self.otpgmail_accounts or self.otp_mode == "otpgmail" or (cfg.otpgmail_api_key or "").strip())
            else None
        )
        self.gmail94_accounts = read_gmail94_accounts(cfg)
        self.gmail94_mb: Gmail94Mailbox | None = (
            Gmail94Mailbox(
                api_key=cfg.gmail94_api_key,
                base=cfg.gmail94_api_base,
                accounts=self.gmail94_accounts,
                poll=max(min(float(cfg.mail_poll_seconds or 3.0), 4.0), 2.5),
                timeout=cfg.mail_timeout_seconds,
            )
            if (self.gmail94_accounts or self.otp_mode == "gmail94" or (cfg.gmail94_api_key or "").strip())
            else None
        )
        self.shopmailmmo_accounts = read_shopmailmmo_accounts(cfg)
        self.shopmailmmo_mb: ShopMailMMOMailbox | None = (
            ShopMailMMOMailbox(
                api_key=cfg.shopmailmmo_api_key,
                base=cfg.shopmailmmo_api_base,
                accounts=self.shopmailmmo_accounts,
                poll=max(min(float(cfg.mail_poll_seconds or 3.0), 4.0), 2.5),
                timeout=cfg.mail_timeout_seconds,
            )
            if (self.shopmailmmo_accounts or self.otp_mode == "shopmailmmo" or (cfg.shopmailmmo_api_key or "").strip())
            else None
        )
        self.otpaptm_accounts = read_otpaptm_accounts(cfg)
        self.otpaptm_mb: OtpAptmMailbox | None = (
            OtpAptmMailbox(
                api_key=cfg.otpaptm_api_key,
                base=cfg.otpaptm_api_base,
                accounts=self.otpaptm_accounts,
                poll=max(min(float(cfg.mail_poll_seconds or 3.0), 4.0), 2.5),
                timeout=cfg.mail_timeout_seconds,
            )
            if (self.otpaptm_accounts or self.otp_mode == "otpaptm" or (cfg.otpaptm_api_key or "").strip())
            else None
        )
        self.otpcodesms_accounts = read_otpcodesms_accounts(cfg)
        self.otpcodesms_mb: OtpCodeSmsMailbox | None = (
            OtpCodeSmsMailbox(
                api_key=cfg.otpcodesms_api_key,
                base=cfg.otpcodesms_api_base,
                accounts=self.otpcodesms_accounts,
                poll=max(min(float(cfg.mail_poll_seconds or 3.0), 4.0), 2.5),
                timeout=cfg.mail_timeout_seconds,
            )
            if (self.otpcodesms_accounts or self.otp_mode == "otpcodesms" or (cfg.otpcodesms_api_key or "").strip())
            else None
        )
        self.mailbox = RoutedMailbox(
            self.direct_mb,
            otpgmail=self.otpgmail_mb,
            gmail94=self.gmail94_mb,
            shopmailmmo=self.shopmailmmo_mb,
            otpaptm=self.otpaptm_mb,
            otpcodesms=self.otpcodesms_mb,
            mode=self.otp_mode,
            mail_domain=cfg.mail_domain,
            email_sources=self.email_sources,
        )
        self.mailbox.set_abort_event(self.force_stop_event)
        self.mailbox_lock = threading.Lock()
        self.writer = SheetWriter(cfg, log)
        self.proxies = cfg.proxies()
        self._webshare_countries = parse_countries(cfg.webshare_countries)
        self._has_dynamic_proxies = any(is_dynamic_proxy(p) for p in self.proxies)
        self.proxy_lock = threading.Lock()
        self._proxy_cursor = 0
        self.wg_pool: WireGuardPool | None = None
        if cfg.wg_enabled:
            lease_client = None
            vpn_db_url = (getattr(cfg, "vpn_db_url", "") or "https://db.aptm.io.vn").strip()
            vpn_db_key = (getattr(cfg, "vpn_db_api_key", "") or "shopee_secret_2026").strip()
            if getattr(cfg, "wg_hub_lease", True) and ((vpn_db_url and vpn_db_key) or ((cfg.hub_url or "").strip() and (cfg.hub_api_key or "").strip())):
                lease_client = HubVpnLeaseClient(
                    hub_url=cfg.hub_url,
                    api_key=cfg.hub_api_key,
                    client_id=getattr(cfg, "wg_client_id", ""),
                    max_per_client=WireGuardPool.MAX_CONCURRENT_TUNNELS,
                    max_global=18,
                    max_per_account=9,
                    max_per_client_account=WireGuardPool.MAX_TUNNELS_PER_ACCOUNT,
                    log=self.log,
                    db_url=vpn_db_url,
                    db_api_key=vpn_db_key,
                    tool="reg_muse",
                )
            self.wg_pool = WireGuardPool(
                wg_source=cfg.abs(cfg.wg_dir),
                wireproxy_exe=cfg.abs(cfg.wireproxy_exe) if cfg.wireproxy_exe else "",
                timeout=max(15.0, float(cfg.vpn_timeout_seconds or 20)),
                shuffle=bool(cfg.wg_shuffle),
                selected_files=cfg.wg_selected_files,
                log=self.log,
                stop_event=self.force_stop_event,
                max_tunnels=min(max(1, min(int(cfg.workers or MAX_WORKERS), MAX_WORKERS)), WireGuardPool.MAX_CONCURRENT_TUNNELS),
                lease_client=lease_client,
                on_ban=self._on_wg_banned,
            )
        self.vpn: OpenVPNManager | None = None
        self._vpn_uses = 0
        if cfg.vpn_enabled and self.wg_pool is None:
            self.vpn = OpenVPNManager(
                ovpn_source=cfg.abs(cfg.vpn_dir),
                username=cfg.vpn_user,
                password=cfg.vpn_pass,
                openvpn_exe=cfg.openvpn_exe,
                timeout=cfg.vpn_timeout_seconds,
                verify_ip=True,
                shuffle=cfg.vpn_shuffle,
                selected_files=cfg.vpn_selected_files,
                log=self.log,
                stop_event=self.force_stop_event,
            )
        self.done = 0
        self.ok = 0
        self.fail = 0
        self.total = 0
        self._started_at: float = time.monotonic()
        self._ok_timestamps: deque[float] = deque()
        self._counter_lock = threading.Lock()
        _init_counts, _init_last_ok = read_created_stats(cfg)
        self._gmail_ok_counts: dict[str, int] = _init_counts
        self._gmail_last_ok: dict[str, str] = _init_last_ok
        self._gmail_rented_at: dict[str, int] = read_rental_timestamps(cfg)
        self._gmail_session_ok: dict[str, int] = {}
        self._refilled_emails: list[tuple[str, str]] = []
        self._refill_lock = threading.Lock()
        self._refilled_count = 0
        self._refill_consec_err = 0
        self._refill_next_try_at = 0.0
        self._refill_exhausted = False

    def get_stats(self) -> tuple[int, int, int]:
        with self._counter_lock:
            return self.ok, self.fail, self.total

    def get_ok_rate_per_min(self, window_sec: float = 300.0) -> float:
        """Toc do trung binh acc/phut trong window_sec giay gan nhat (mac dinh 5 phut)."""
        win = max(1.0, float(window_sec or 300.0))
        now = time.monotonic()
        cutoff = now - win
        with self._counter_lock:
            while self._ok_timestamps and self._ok_timestamps[0] < cutoff:
                self._ok_timestamps.popleft()
            cnt = len(self._ok_timestamps)
            elapsed = max(0.0, now - self._started_at)
        denom_min = min(win, max(60.0, elapsed)) / 60.0
        return (cnt / denom_min) if denom_min > 0 else 0.0

    def get_gmail_counts(self) -> tuple[dict[str, int], dict[str, int], list[tuple[str, str]]]:
        with self._counter_lock:
            return dict(self._gmail_ok_counts), dict(self._gmail_session_ok), list(self._refilled_emails)

    def get_gmail_live_meta(
        self,
    ) -> tuple[dict[str, int], dict[str, int], dict[str, str], dict[str, int], list[tuple[str, str]]]:
        with self._counter_lock:
            return (
                dict(self._gmail_ok_counts),
                dict(self._gmail_session_ok),
                dict(self._gmail_last_ok),
                dict(self._gmail_rented_at),
                list(self._refilled_emails),
            )

    def _register_session(self, session: BrowserSession) -> None:
        with self._sessions_lock:
            self._active_sessions.add(session)

    def _unregister_session(self, session: BrowserSession) -> None:
        with self._sessions_lock:
            self._active_sessions.discard(session)

    def request_force_stop(self) -> None:
        """Dung ngay lap tuc (bam DUNG lan 2): ngat luon trinh duyet Playwright va tunnel WG/VPN dang chay."""
        self.stop.set()
        self.force_stop_event.set()
        with self._sessions_lock:
            sessions = list(self._active_sessions)
        for sess in sessions:
            try:
                sess.force_kill()
            except Exception:
                pass
        if self.wg_pool is not None:
            try:
                self.wg_pool.close_all()
            except Exception:
                pass
        if self.vpn is not None:
            try:
                self.vpn.disconnect()
            except Exception:
                pass

    def cleanup(self) -> None:
        if self.wg_pool is not None:
            try:
                self.wg_pool.close_all()
                self.log("WG: đã đóng tất cả tunnel wireproxy (IP máy giữ nguyên).")
            except Exception:
                pass
        if self.vpn is not None:
            try:
                self.vpn.disconnect()
                self.log("VPN: đã ngắt kết nối.")
            except Exception:
                pass

    # ------------------------------------------------------------ helpers
    def _pick_proxy(self) -> str:
        if not self.proxies:
            return ""
        with self.proxy_lock:
            raw = self.proxies[self._proxy_cursor % len(self.proxies)]
            self._proxy_cursor += 1
        return expand_proxy_template(raw, self._webshare_countries)

    def _log_job(self, job: Job, message: str) -> None:
        self.log(f"[{job.index}/{job.total}] {job.email} :: {message}")

    def _email_otp_mode(self, email: str) -> str:
        return self.mailbox.resolve_mode(email)

    def _on_wg_banned(self, conf_name: str, reason: str) -> None:
        if remove_selected_wg_file(self.cfg, conf_name):
            self.log(f"WG: đã tự bỏ tích {conf_name} khỏi config.json ({reason} / 0 OK) để lần sau không chọn lại")

    def _archive_spent_rental(self, email: str, reason: str) -> None:
        """Tu dong day mail thue (OtpCodeSMS / OtpAPTM / ShopMailMMO / Gmail94 / OtpGmail) da het han sang file *_expired.txt."""
        low = (email or "").strip().lower()
        try:
            if low in self.otpcodesms_accounts:
                archive_dead_otpcodesms(self.cfg, low, reason)
            elif low in self.otpaptm_accounts:
                archive_dead_otpaptm(self.cfg, low, reason)
            elif low in self.shopmailmmo_accounts:
                archive_dead_shopmailmmo(self.cfg, low, reason)
            elif low in self.gmail94_accounts:
                archive_dead_gmail94(self.cfg, low, reason)
            elif low in self.otpgmail_accounts:
                archive_dead_otpgmail(self.cfg, low, reason)
        except Exception:
            pass

    def _active_refill_provider(self) -> str:
        """Tra ve nguon tu thue bu dang bat ('otpcodesms' | 'otpaptm' | 'shopmailmmo' | 'gmail94' | 'otpgmail' | '')."""
        cfg = self.cfg
        if self._refill_exhausted or self.stop.is_set():
            return ""
        cs_ready = (
            bool(cfg.otpcodesms_auto_refill)
            and bool((cfg.otpcodesms_api_key or "").strip())
            and bool((cfg.otpcodesms_service or "").strip())
            and self.otpcodesms_mb is not None
        )
        oa_ready = (
            bool(cfg.otpaptm_auto_refill)
            and bool((cfg.otpaptm_api_key or "").strip())
            and self.otpaptm_mb is not None
        )
        smm_ready = (
            bool(cfg.shopmailmmo_auto_refill)
            and bool((cfg.shopmailmmo_api_key or "").strip())
            and self.shopmailmmo_mb is not None
        )
        g94_ready = (
            bool(cfg.gmail94_auto_refill)
            and bool((cfg.gmail94_api_key or "").strip())
            and self.gmail94_mb is not None
        )
        og_ready = (
            bool(cfg.otpgmail_auto_refill)
            and bool((cfg.otpgmail_api_key or "").strip())
            and self.otpgmail_mb is not None
        )
        order = ["otpcodesms", "otpaptm", "shopmailmmo", "gmail94", "otpgmail"]
        if self.otp_mode in order:
            order.remove(self.otp_mode)
            order.insert(0, self.otp_mode)
        flags = {
            "otpcodesms": (cs_ready, int(cfg.otpcodesms_refill_max or 0)),
            "otpaptm": (oa_ready, int(cfg.otpaptm_refill_max or 0)),
            "shopmailmmo": (smm_ready, int(cfg.shopmailmmo_refill_max or 0)),
            "gmail94": (g94_ready, int(cfg.gmail94_refill_max or 0)),
            "otpgmail": (og_ready, int(cfg.otpgmail_refill_max or 0)),
        }
        for name in order:
            ready, max_cap = flags[name]
            if ready and (max_cap <= 0 or self._refilled_count < max_cap):
                return name
        return ""

    def _can_auto_refill_otpgmail(self) -> bool:
        return bool(self._active_refill_provider())

    def _try_auto_refill_otpgmail(self, need_count: int = 0, exact_count: bool = False) -> list[str]:
        """Thue bu mail OtpCodeSMS / OtpAPTM / ShopMailMMO / Gmail94 / OtpGmail khi pool thieu (co canh kho khi tam het hang)."""
        with self._refill_lock:
            provider = self._active_refill_provider()
            if not provider:
                return []
            now = time.time()
            if now < self._refill_next_try_at:
                return []
            cfg = self.cfg

            if provider == "otpcodesms":
                assert self.otpcodesms_mb is not None
                max_cap = max(0, int(cfg.otpcodesms_refill_max or 0))
                base_qty = max(1, int(cfg.otpcodesms_refill_qty or 1))
                qty = int(need_count) if (exact_count and need_count > 0) else (
                    max(base_qty, int(need_count)) if need_count > 0 else base_qty
                )
                if max_cap > 0:
                    left = max_cap - self._refilled_count
                    if left <= 0:
                        self._refill_exhausted = True
                        self.log(f"! [TỰ THUÊ BÙ OtpCodeSMS] Đã chạm trần {max_cap} mail/lượt chạy — dừng thuê thêm.")
                        return []
                    qty = min(qty, left)
                ver = (cfg.otpcodesms_version or "v1").strip().lower() or "v1"
                svc = (cfg.otpcodesms_service or "").strip()
                dom = (cfg.otpcodesms_domain or "gmail.com").strip().lower() or "gmail.com"
                self.log(f"[TỰ THUÊ BÙ OtpCodeSMS] Pool thiếu mail -> đang thuê thêm {qty} Gmail ({ver.upper()}, dv={svc})...")
                try:
                    orders, meta = self.otpcodesms_mb.client.rent(
                        service=svc,
                        version=ver,
                        domain=dom,
                        count=qty,
                    )
                except OtpCodeSmsFatalError as exc:
                    self._refill_exhausted = True
                    self.log(f"! [TỰ THUÊ BÙ OtpCodeSMS] Tắt thuê bù ({exc}) -> tiếp tục chạy nốt các Gmail còn trong pool.")
                    return []
                except Exception as exc:
                    if is_otpcodesms_out_of_stock(str(exc)):
                        self._refill_consec_err = 0
                        self._refill_next_try_at = time.time() + 30.0
                        self.log(f"! [CANH KHO OtpCodeSMS] Kho tạm hết hàng ({exc}) -> canh thử lại sau 30s")
                        return []
                    self._refill_consec_err += 1
                    if self._refill_consec_err >= 5:
                        self._refill_exhausted = True
                        self.log(f"! [TỰ THUÊ BÙ OtpCodeSMS] Lỗi 5 lần liên tiếp ({exc}) -> dừng thuê thêm.")
                    else:
                        wait_s = min(20.0 * self._refill_consec_err, 120.0)
                        self._refill_next_try_at = time.time() + wait_s
                        self.log(f"! [TỰ THUÊ BÙ OtpCodeSMS] Lỗi lần {self._refill_consec_err}/5 ({exc}) -> thử lại sau {int(wait_s)}s")
                    return []

                if not orders:
                    self._refill_next_try_at = time.time() + 15.0
                    self.log("! [CANH KHO OtpCodeSMS] Không trả về mail nào -> thử lại sau 15s")
                    return []

                self._refill_consec_err = 0
                self._refilled_count += len(orders)
                if meta.get("fatal_error"):
                    self._refill_exhausted = True
                    self.log(f"! [TỰ THUÊ BÙ OtpCodeSMS] Tắt thuê bù sau khi giao thiếu ({meta['fatal_error']})")
                else:
                    self._refill_next_try_at = time.time() + self.REFILL_MIN_INTERVAL_SEC
                append_otpcodesms_accounts(cfg.abs(cfg.otpcodesms_gmail_file), orders)
                added_emails: list[str] = []
                for o in orders:
                    addr = o.email.strip().lower()
                    self.otpcodesms_accounts[addr] = o
                    self.email_sources[addr] = "otpcodesms"
                    self.mailbox.email_sources[addr] = "otpcodesms"
                    added_emails.append(addr)
                self.otpcodesms_mb.add_accounts(orders)
                now_rent = int(time.time())
                with self._counter_lock:
                    for addr in added_emails:
                        self._gmail_rented_at[addr] = now_rent
                        self._refilled_emails.append((addr, "otpcodesms"))
                bal_txt = ""
                try:
                    bal_txt = f", còn dư {self.otpcodesms_mb.client.balance():,}đ"
                except Exception:
                    pass
                part_txt = f" | giao thiếu: {meta['partial_error']}" if meta.get("partial_error") else ""
                cap_txt = f"{self._refilled_count}/{max_cap}" if max_cap > 0 else f"{self._refilled_count}/∞"
                self.log(
                    f"[TỰ THUÊ BÙ OtpCodeSMS] Đã thuê thêm {len(orders)} mail ({ver.upper()}, đã bù {cap_txt}, {meta['total_vnd']:,}đ{bal_txt}{part_txt}): "
                    + ", ".join(added_emails)
                )
                return added_emails

            if provider == "otpaptm":
                assert self.otpaptm_mb is not None
                max_cap = max(0, int(cfg.otpaptm_refill_max or 0))
                base_qty = max(1, int(cfg.otpaptm_refill_qty or 1))
                qty = int(need_count) if (exact_count and need_count > 0) else (
                    max(base_qty, int(need_count)) if need_count > 0 else base_qty
                )
                if max_cap > 0:
                    left = max_cap - self._refilled_count
                    if left <= 0:
                        self._refill_exhausted = True
                        self.log(f"! [TỰ THUÊ BÙ OtpAPTM] Đã chạm trần {max_cap} mail/lượt chạy — dừng thuê thêm.")
                        return []
                    qty = min(qty, left)
                self.log(f"[TỰ THUÊ BÙ OtpAPTM] Pool thiếu mail -> đang thuê thêm {qty} @icloud.com...")
                try:
                    orders, meta = self.otpaptm_mb.client.rent(count=qty)
                except OtpAptmFatalError as exc:
                    self._refill_exhausted = True
                    self.log(f"! [TỰ THUÊ BÙ OtpAPTM] Tắt thuê bù ({exc}) -> tiếp tục chạy nốt các mail còn trong pool.")
                    return []
                except Exception as exc:
                    if is_otpaptm_out_of_stock(str(exc)):
                        self._refill_consec_err = 0
                        self._refill_next_try_at = time.time() + 30.0
                        self.log(f"! [CANH KHO OtpAPTM] Kho tạm hết hàng ({exc}) -> canh thử lại sau 30s")
                        return []
                    self._refill_consec_err += 1
                    if self._refill_consec_err >= 5:
                        self._refill_exhausted = True
                        self.log(f"! [TỰ THUÊ BÙ OtpAPTM] Lỗi 5 lần liên tiếp ({exc}) -> dừng thuê thêm.")
                    else:
                        wait_s = min(20.0 * self._refill_consec_err, 120.0)
                        self._refill_next_try_at = time.time() + wait_s
                        self.log(f"! [TỰ THUÊ BÙ OtpAPTM] Lỗi lần {self._refill_consec_err}/5 ({exc}) -> thử lại sau {int(wait_s)}s")
                    return []

                if not orders:
                    self._refill_next_try_at = time.time() + 15.0
                    self.log("! [CANH KHO OtpAPTM] Không trả về mail nào -> thử lại sau 15s")
                    return []

                self._refill_consec_err = 0
                self._refilled_count += len(orders)
                self._refill_next_try_at = time.time() + self.REFILL_MIN_INTERVAL_SEC
                append_otpaptm_accounts(cfg.abs(cfg.otpaptm_gmail_file), orders)
                added_emails: list[str] = []
                for o in orders:
                    addr = o.email.strip().lower()
                    self.otpaptm_accounts[addr] = o
                    self.email_sources[addr] = "otpaptm"
                    self.mailbox.email_sources[addr] = "otpaptm"
                    added_emails.append(addr)
                self.otpaptm_mb.add_accounts(orders)
                now_rent = int(time.time())
                with self._counter_lock:
                    for addr in added_emails:
                        self._gmail_rented_at[addr] = now_rent
                        self._refilled_emails.append((addr, "otpaptm"))
                bal_txt = f", còn dư {meta['balance']:,}đ" if meta.get("balance") is not None else ""
                cap_txt = f"{self._refilled_count}/{max_cap}" if max_cap > 0 else f"{self._refilled_count}/∞"
                self.log(
                    f"[TỰ THUÊ BÙ OtpAPTM] Đã thuê thêm {len(orders)} mail (đã bù {cap_txt}, {meta['total_vnd']:,}đ{bal_txt}): "
                    + ", ".join(added_emails)
                )
                return added_emails

            if provider == "shopmailmmo":
                assert self.shopmailmmo_mb is not None
                max_cap = max(0, int(cfg.shopmailmmo_refill_max or 0))
                base_qty = max(1, int(cfg.shopmailmmo_refill_qty or 1))
                qty = int(need_count) if (exact_count and need_count > 0) else (
                    max(base_qty, int(need_count)) if need_count > 0 else base_qty
                )
                if max_cap > 0:
                    left = max_cap - self._refilled_count
                    if left <= 0:
                        self._refill_exhausted = True
                        self.log(f"! [TỰ THUÊ BÙ ShopMailMMO] Đã chạm trần {max_cap} mail/lượt chạy — dừng thuê thêm.")
                        return []
                    qty = min(qty, left)
                svc = (cfg.shopmailmmo_service or "otp_gmail_museai").strip().lower() or "otp_gmail_museai"
                self.log(f"[TỰ THUÊ BÙ ShopMailMMO] Pool thiếu mail -> đang thuê thêm {qty} Gmail dịch vụ {svc}...")
                try:
                    orders, meta = self.shopmailmmo_mb.client.create_orders(service=svc, quantity=qty)
                except ShopMailMMOFatalError as exc:
                    self._refill_exhausted = True
                    self.log(f"! [TỰ THUÊ BÙ ShopMailMMO] Tắt thuê bù ({exc}) -> tiếp tục chạy nốt các Gmail còn trong pool.")
                    return []
                except Exception as exc:
                    if is_out_of_stock_error(str(exc)):
                        self._refill_next_try_at = time.time() + 15.0
                        self.log(f"! [CANH KHO ShopMailMMO] Kho tạm hết hàng ({exc}) -> canh thử lại sau 15s")
                        return []
                    self._refill_consec_err += 1
                    if self._refill_consec_err >= 5:
                        self._refill_exhausted = True
                        self.log(f"! [TỰ THUÊ BÙ ShopMailMMO] Lỗi 5 lần liên tiếp ({exc}) -> dừng thuê thêm.")
                    else:
                        wait_s = min(20.0 * self._refill_consec_err, 120.0)
                        self._refill_next_try_at = time.time() + wait_s
                        self.log(f"! [TỰ THUÊ BÙ ShopMailMMO] Lỗi lần {self._refill_consec_err}/5 ({exc}) -> thử lại sau {int(wait_s)}s")
                    return []

                if not orders:
                    self._refill_next_try_at = time.time() + 15.0
                    self.log("! [CANH KHO ShopMailMMO] Không trả về mail nào -> thử lại sau 15s")
                    return []

                self._refill_consec_err = 0
                self._refilled_count += len(orders)
                self._refill_next_try_at = time.time() + self.REFILL_MIN_INTERVAL_SEC
                append_shopmailmmo_accounts(cfg.abs(cfg.shopmailmmo_gmail_file), orders)
                added_emails: list[str] = []
                for o in orders:
                    addr = o.email.strip().lower()
                    self.shopmailmmo_accounts[addr] = o
                    self.email_sources[addr] = "shopmailmmo"
                    self.mailbox.email_sources[addr] = "shopmailmmo"
                    added_emails.append(addr)
                self.shopmailmmo_mb.add_accounts(orders)
                now_rent = int(time.time())
                with self._counter_lock:
                    for addr in added_emails:
                        self._gmail_rented_at[addr] = now_rent
                        self._refilled_emails.append((addr, "shopmailmmo"))
                bal_txt = ""
                try:
                    bal_txt = f", còn dư {self.shopmailmmo_mb.client.balance():,}đ"
                except Exception:
                    pass
                cap_txt = f"{self._refilled_count}/{max_cap}" if max_cap > 0 else f"{self._refilled_count}/∞"
                self.log(
                    f"[TỰ THUÊ BÙ ShopMailMMO] Đã thuê thêm {len(orders)} mail (đã bù {cap_txt}, {meta['total_vnd']:,}đ{bal_txt}): "
                    + ", ".join(added_emails)
                )
                return added_emails

            if provider == "gmail94":
                assert self.gmail94_mb is not None
                max_cap = max(0, int(cfg.gmail94_refill_max or 0))
                base_qty = max(1, int(cfg.gmail94_refill_qty or 1))
                qty = int(need_count) if (exact_count and need_count > 0) else (
                    max(base_qty, int(need_count)) if need_count > 0 else base_qty
                )
                if max_cap > 0:
                    left = max_cap - self._refilled_count
                    if left <= 0:
                        self._refill_exhausted = True
                        self.log(f"! [TỰ THUÊ BÙ Gmail94] Đã chạm trần {max_cap} mail/lượt chạy — dừng thuê thêm.")
                        return []
                    qty = min(qty, left)
                svc = (cfg.gmail94_service or "museai").strip().lower() or "museai"
                self.log(f"[TỰ THUÊ BÙ Gmail94] Pool thiếu mail -> đang thuê thêm {qty} Gmail dịch vụ {svc}...")
                try:
                    orders, meta = self.gmail94_mb.client.create_orders(service=svc, quantity=qty)
                except Gmail94FatalError as exc:
                    self._refill_exhausted = True
                    self.log(f"! [TỰ THUÊ BÙ Gmail94] Tắt thuê bù ({exc}) -> tiếp tục chạy nốt các Gmail còn trong pool.")
                    return []
                except Exception as exc:
                    if is_out_of_stock_error(str(exc)):
                        self._refill_next_try_at = time.time() + 15.0
                        self.log(f"! [CANH KHO Gmail94] Kho tạm hết hàng ({exc}) -> canh vợt lại sau 15s")
                        return []
                    self._refill_consec_err += 1
                    if self._refill_consec_err >= 5:
                        self._refill_exhausted = True
                        self.log(f"! [TỰ THUÊ BÙ Gmail94] Lỗi 5 lần liên tiếp ({exc}) -> dừng thuê thêm.")
                    else:
                        wait_s = min(20.0 * self._refill_consec_err, 120.0)
                        self._refill_next_try_at = time.time() + wait_s
                        self.log(f"! [TỰ THUÊ BÙ Gmail94] Lỗi lần {self._refill_consec_err}/5 ({exc}) -> thử lại sau {int(wait_s)}s")
                    return []

                if not orders:
                    self._refill_next_try_at = time.time() + 15.0
                    self.log("! [CANH KHO Gmail94] Không trả về mail nào -> canh lại sau 15s")
                    return []

                self._refill_consec_err = 0
                self._refilled_count += len(orders)
                self._refill_next_try_at = time.time() + self.REFILL_MIN_INTERVAL_SEC
                append_gmail94_accounts(cfg.abs(cfg.gmail94_gmail_file), orders)
                added_emails: list[str] = []
                for o in orders:
                    addr = o.email.strip().lower()
                    self.gmail94_accounts[addr] = o
                    self.email_sources[addr] = "gmail94"
                    self.mailbox.email_sources[addr] = "gmail94"
                    added_emails.append(addr)
                self.gmail94_mb.add_accounts(orders)
                now_rent = int(time.time())
                with self._counter_lock:
                    for addr in added_emails:
                        self._gmail_rented_at[addr] = now_rent
                        self._refilled_emails.append((addr, "gmail94"))
                bal_txt = ""
                try:
                    bal_txt = f", còn dư {self.gmail94_mb.client.balance():,}đ"
                except Exception:
                    pass
                cap_txt = f"{self._refilled_count}/{max_cap}" if max_cap > 0 else f"{self._refilled_count}/∞"
                self.log(
                    f"[TỰ THUÊ BÙ Gmail94] Đã thuê thêm {len(orders)} mail (đã bù {cap_txt}{bal_txt}): "
                    + ", ".join(added_emails)
                )
                return added_emails

            assert self.otpgmail_mb is not None
            max_cap = max(0, int(cfg.otpgmail_refill_max or 0))
            base_qty = max(1, int(cfg.otpgmail_refill_qty or 1))
            qty = int(need_count) if (exact_count and need_count > 0) else (
                max(base_qty, int(need_count)) if need_count > 0 else base_qty
            )
            if max_cap > 0:
                left = max_cap - self._refilled_count
                if left <= 0:
                    self._refill_exhausted = True
                    self.log(f"! [TỰ THUÊ BÙ] Đã chạm trần {max_cap} mail/lượt chạy — dừng thuê thêm.")
                    return []
                qty = min(qty, left)
            svc = (cfg.otpgmail_service or "mta").strip() or "mta"
            dom = (cfg.otpgmail_domain or "gmail.com").strip().lower() or "gmail.com"
            wh = int(cfg.otpgmail_warehouse if cfg.otpgmail_warehouse is not None else 99)
            wh_txt = "tự chọn (99)" if wh == 99 else f"kho {wh}"
            self.log(f"[TỰ THUÊ BÙ] Pool hết mail -> đang thuê thêm {qty} mail {svc} ({dom}, {wh_txt})...")
            try:
                mails, meta = self.otpgmail_mb.client.create_orders(
                    service=svc,
                    quantity=qty,
                    domain=dom,
                    warehouse=wh,
                )
            except OtpGmailFatalError as exc:
                self._refill_exhausted = True
                self.log(f"! [TỰ THUÊ BÙ] Tắt thuê bù do OtpGmail ({exc}) -> tiếp tục chạy nốt các Gmail còn trong pool.")
                return []
            except Exception as exc:
                self._refill_consec_err += 1
                if self._refill_consec_err >= 5:
                    self._refill_exhausted = True
                    self.log(f"! [TỰ THUÊ BÙ] Lỗi 5 lần liên tiếp ({exc}) -> dừng thuê thêm.")
                else:
                    wait_s = min(20.0 * self._refill_consec_err, 120.0)
                    self._refill_next_try_at = time.time() + wait_s
                    self.log(
                        f"! [TỰ THUÊ BÙ] Lỗi lần {self._refill_consec_err}/5 ({exc}) -> thử lại sau {int(wait_s)}s"
                    )
                return []

            if not mails:
                self._refill_consec_err += 1
                wait_s = min(20.0 * self._refill_consec_err, 120.0)
                self._refill_next_try_at = time.time() + wait_s
                self.log(f"! [TỰ THUÊ BÙ] OtpGmail không trả về mail nào -> thử lại sau {int(wait_s)}s")
                return []

            self._refill_consec_err = 0
            self._refilled_count += len(mails)
            self._refill_next_try_at = time.time() + self.REFILL_MIN_INTERVAL_SEC
            append_otpgmail_accounts(cfg.abs(cfg.otpgmail_gmail_file), mails)
            added_emails: list[str] = []
            for m in mails:
                addr = m.email.strip().lower()
                self.otpgmail_accounts[addr] = m
                self.email_sources[addr] = "otpgmail"
                self.mailbox.email_sources[addr] = "otpgmail"
                added_emails.append(addr)
            self.otpgmail_mb.add_accounts(mails)
            now_rent = int(time.time())
            with self._counter_lock:
                for addr in added_emails:
                    self._gmail_rented_at[addr] = now_rent
                    self._refilled_emails.append((addr, "otpgmail"))
            bal_txt = ""
            try:
                bal_txt = f", còn dư {self.otpgmail_mb.client.balance():,}đ"
            except Exception:
                pass
            cap_txt = f"{self._refilled_count}/{max_cap}" if max_cap > 0 else f"{self._refilled_count}/∞"
            self.log(
                f"[TỰ THUÊ BÙ] Đã thuê thêm {len(mails)} mail (đã bù {cap_txt}, {meta['total_vnd']:,}đ{bal_txt}): "
                + ", ".join(added_emails)
            )
            return added_emails

    @staticmethod
    def _format_ip_label(ovpn_name: str = "", vpn_ip: str = "", proxy_raw: str = "") -> str:
        """Tao chuoi IP gon (khong lo user/pass proxy) de luu vao cot G Google Sheet khi reg thanh cong."""
        if ovpn_name or vpn_ip:
            if ovpn_name and vpn_ip:
                return f"{ovpn_name} ({vpn_ip})"
            return vpn_ip or ovpn_name
        if proxy_raw:
            ws_lbl = format_webshare_label(proxy_raw)
            if ws_lbl:
                return ws_lbl
            px = parse_proxy(proxy_raw)
            if px is not None:
                return px.server.split("://", 1)[-1]
            return proxy_raw.split("@")[-1]
        try:
            import requests
            r = requests.get("https://api.ipify.org", timeout=4)
            if r.ok and r.text.strip():
                return r.text.strip()
        except Exception:
            pass
        return ""

    # ------------------------------------------------------------ main
    def run(self) -> dict:
        cfg = self.cfg
        with self._counter_lock:
            self._started_at = time.monotonic()
            self._ok_timestamps.clear()
        if self.selected_emails is not None:
            seen: set[str] = set()
            pending: list[str] = []
            for item in self.selected_emails:
                low = str(item or "").strip().lower()
                if low and "@" in low and low not in seen:
                    seen.add(low)
                    pending.append(low)
            while not pending and cfg.loop_gmails and self._can_auto_refill_otpgmail() and not self.stop.is_set():
                init_need = min(self._target_live_mails(int(cfg.workers or 1)), max(1, int(cfg.accounts or 1)))
                pending = self._try_auto_refill_otpgmail(need_count=init_need, exact_count=True)
                if not pending and self._can_auto_refill_otpgmail():
                    wait_s = max(1.0, self._refill_next_try_at - time.time())
                    if self.stop.wait(wait_s):
                        break
            if not pending:
                self.log("! Chưa tích chọn gmail nào để chạy.")
                return {"ok": 0, "fail": 0, "total": 0}
        else:
            all_entries = load_all_gmail_entries(cfg)
            used = read_used(cfg)
            pending = [addr for addr, _ in all_entries if addr not in used]
            while not pending and cfg.loop_gmails and self._can_auto_refill_otpgmail() and not self.stop.is_set():
                init_need = min(self._target_live_mails(int(cfg.workers or 1)), max(1, int(cfg.accounts or 1)))
                pending = self._try_auto_refill_otpgmail(need_count=init_need, exact_count=True)
                if not pending and self._can_auto_refill_otpgmail():
                    wait_s = max(1.0, self._refill_next_try_at - time.time())
                    if self.stop.wait(wait_s):
                        break
            if not pending:
                self.log("! Không còn gmail nào chưa dùng trong " + cfg.abs(cfg.gmail_file))
                return {"ok": 0, "fail": 0, "total": 0}
        gmail_shuffle = bool(getattr(cfg, "gmail_shuffle", True))
        if gmail_shuffle and len(pending) > 1:
            random.shuffle(pending)
        loop_mode = bool(cfg.loop_gmails)
        if loop_mode:
            total = max(1, int(cfg.accounts))
            pool = list(pending)
        else:
            total = min(int(cfg.accounts), len(pending))
            pool = pending[:total]
        with self._counter_lock:
            self.total = total

        needed_modes = {self._email_otp_mode(m) for m in pool}
        if "otpcodesms" in needed_modes:
            has_cs_key = bool((cfg.otpcodesms_api_key or "").strip())
            missing_cs = [
                m for m in pool
                if self._email_otp_mode(m) == "otpcodesms" and (m not in self.otpcodesms_accounts or not has_cs_key)
            ]
            if missing_cs:
                self.log(
                    f"! Có {len(missing_cs)} mail chế độ OtpCodeSMS nhưng thiếu API Key hoặc request_id ({missing_cs[0]}). "
                    "Hãy nhập CodeSMS Key rồi bấm 'Thuê CodeSMS'."
                )
                return {"ok": 0, "fail": 0, "total": 0}
        if "otpaptm" in needed_modes:
            has_oa_key = bool((cfg.otpaptm_api_key or "").strip())
            missing_oa = [
                m for m in pool
                if self._email_otp_mode(m) == "otpaptm" and (m not in self.otpaptm_accounts or not has_oa_key)
            ]
            if missing_oa:
                self.log(
                    f"! Có {len(missing_oa)} mail chế độ OtpAPTM nhưng thiếu API Key hoặc rental_id ({missing_oa[0]}). "
                    "Hãy nhập OtpAPTM Key rồi bấm 'Thuê iCloud'."
                )
                return {"ok": 0, "fail": 0, "total": 0}
        if "shopmailmmo" in needed_modes:
            has_smm_key = bool((cfg.shopmailmmo_api_key or "").strip())
            missing_smm = [
                m for m in pool
                if self._email_otp_mode(m) == "shopmailmmo" and m not in self.shopmailmmo_accounts
            ]
            if missing_smm:
                self.log(
                    f"! Có {len(missing_smm)} mail chế độ ShopMailMMO nhưng thiếu order_id ({missing_smm[0]}). "
                    "Hãy nhập ShopMailMMO Key rồi bấm 'Thuê ShopMailMMO'."
                )
                return {"ok": 0, "fail": 0, "total": 0}
        if "gmail94" in needed_modes:
            has_g94_key = bool((cfg.gmail94_api_key or "").strip())
            missing_g94 = [
                m for m in pool
                if self._email_otp_mode(m) == "gmail94" and (m not in self.gmail94_accounts or not has_g94_key)
            ]
            if missing_g94:
                self.log(
                    f"! Có {len(missing_g94)} mail chế độ Gmail94 nhưng thiếu API Key hoặc order_id ({missing_g94[0]}). "
                    "Hãy nhập Gmail94 Key rồi bấm 'Thuê Gmail94'."
                )
                return {"ok": 0, "fail": 0, "total": 0}
        if "otpgmail" in needed_modes:
            has_og_key = bool((cfg.otpgmail_api_key or "").strip())

            def _og_ready(addr: str) -> bool:
                acc = self.otpgmail_accounts.get(addr)
                if acc is None:
                    return False
                return (has_og_key and (acc.can_poll_order() or acc.can_poll_api())) or acc.can_poll_proxy()

            missing_og = [m for m in pool if self._email_otp_mode(m) == "otpgmail" and not _og_ready(m)]
            if missing_og and has_og_key and self.otpgmail_mb is not None:
                try:
                    synced = self.otpgmail_mb.sync_active_batches()
                    if synced:
                        append_otpgmail_accounts(cfg.abs(cfg.otpgmail_gmail_file), synced)
                        self.otpgmail_accounts = read_otpgmail_accounts(cfg)
                        self.otpgmail_mb.add_accounts(list(self.otpgmail_accounts.values()))
                        missing_og = [m for m in pool if self._email_otp_mode(m) == "otpgmail" and not _og_ready(m)]
                except OtpGmailFatalError as exc:
                    self.log(f"! LỖI OTPGMAIL API: {exc}")
                    return {"ok": 0, "fail": 0, "total": 0}
                except Exception as exc:
                    self.log(f"! Không tự đồng bộ được lô OtpGmail: {exc}")
            if missing_og:
                self.log(
                    f"! Có {len(missing_og)} mail chế độ OtpGmail nhưng thiếu API Key hoặc orderId/batch_id/proxyUrl ({missing_og[0]}). "
                    "Hãy nhập OtpGmail API Key rồi bấm 'Thuê mail' hoặc 'Tải lô'."
                )
                return {"ok": 0, "fail": 0, "total": 0}

        capped_workers = max(1, min(int(cfg.workers or 1), MAX_WORKERS))
        if loop_mode and self._can_auto_refill_otpgmail():
            workers = max(1, min(capped_workers, total))
        else:
            workers = max(1, min(capped_workers, len(pool), total))
        if self.wg_pool is not None:
            try:
                self.wg_pool.validate()
            except WGError as exc:
                self.log(f"! WireGuard: {exc}")
                return {"ok": 0, "fail": 0, "total": total}
            n_acc = max(1, len(self.wg_pool.account_groups))
            eff_max_now, acct_caps_now, b_snap_now = self.wg_pool._get_budget_limits(force=True)
            other_txt = b_snap_now.get("other_tools_summary") or ""
            shared_txt = (
                f", máy đang có {other_txt} -> Reg dùng tối đa {eff_max_now}/{b_snap_now.get('max_vpns', 6)} VPN "
                f"({', '.join(f'{k}:{v}' for k, v in sorted(acct_caps_now.items()))})"
                if int(b_snap_now.get("other_effective") or 0) > 0
                else f", chung trần {b_snap_now.get('max_vpns', 6)} VPN/máy với MuseAI"
            )
            acc_txt = f"{n_acc} acc ProtonVPN ({', '.join(self.wg_pool.account_groups)}), tối đa {self.wg_pool.max_tunnels} VPN/máy ({9 * n_acc}/{10 * n_acc} toàn hệ thống{shared_txt})"
            wg_cap_txt = (
                f"{workers} luồng chia sẻ {acc_txt}"
                if workers > max(1, eff_max_now)
                else f"{workers} luồng mỗi luồng 1 IP riêng ({acc_txt}"
            )
            hub_vpn_txt = (
                f", chia VPN Hub: {self.wg_pool.lease_client.client_id}"
                if (self.wg_pool.lease_client is not None and self.wg_pool.lease_client.enabled)
                else ", chia VPN Hub: tắt"
            )
            self.log(
                f"Chế độ ProtonVPN WireGuard (wireproxy): {len(self.wg_pool.files)} file .conf — "
                f"{wg_cap_txt}, ngẫu nhiên={'bật' if cfg.wg_shuffle else 'tắt'}{hub_vpn_txt})"
            )
        if self.vpn is not None:
            try:
                self.vpn.validate()
            except VPNError as exc:
                self.log(f"! VPN: {exc}")
                return {"ok": 0, "fail": 0, "total": total}
            rotate_every = max(1, int(cfg.vpn_rotate_every))
            batch_size = max(workers, rotate_every)
            self.log(
                f"Chế độ ProtonVPN: {len(self.vpn.files)} file .ovpn — {workers} luồng dùng chung 1 IP/đợt "
                f"(đổi IP mỗi {batch_size} tài khoản, ngẫu nhiên={'bật' if cfg.vpn_shuffle else 'tắt'})"
            )
        elif self.wg_pool is None and self.proxies:
            if self._has_dynamic_proxies:
                cc_txt = "/".join(c.upper() for c in self._webshare_countries)
                self.log(
                    f"Chế độ Proxy xoay phiên động (Webshare/Residential): {workers} luồng "
                    f"(mỗi lượt 1 IP riêng qua {cc_txt})"
                )
            else:
                self.log(f"Chế độ Proxy xoay vòng: {len(self.proxies)} proxy — {workers} luồng (mỗi lượt 1 proxy riêng)")
        n_direct = sum(1 for m in pool if self._email_otp_mode(m) == "direct")
        n_cs = sum(1 for m in pool if self._email_otp_mode(m) == "otpcodesms")
        n_oa = sum(1 for m in pool if self._email_otp_mode(m) == "otpaptm")
        n_smm = sum(1 for m in pool if self._email_otp_mode(m) == "shopmailmmo")
        n_g94 = sum(1 for m in pool if self._email_otp_mode(m) == "gmail94")
        n_og = sum(1 for m in pool if self._email_otp_mode(m) == "otpgmail")
        parts: list[str] = []
        if n_direct:
            parts.append(f"{n_direct} mail thật -> {cfg.mail_admin}")
        if n_cs:
            parts.append(f"{n_cs} OtpCodeSMS -> API")
        if n_oa:
            parts.append(f"{n_oa} OtpAPTM iCloud -> API v1")
        if n_smm:
            parts.append(f"{n_smm} ShopMailMMO -> API v2")
        if n_g94:
            parts.append(f"{n_g94} Gmail94 -> API")
        if n_og:
            parts.append(f"{n_og} OtpGmail -> API")
        self.log(f"Nguồn đọc OTP ({self.otp_mode}): " + " | ".join(parts))
        order_txt = "chọn ngẫu nhiên" if gmail_shuffle else "lần lượt"
        if loop_mode:
            cd = max(0, int(cfg.loop_cooldown_seconds))
            self.log(f"Chế độ Lặp vòng Gmail: mục tiêu {total} tài khoản từ {len(pool)} Gmail ({order_txt}, nghỉ {cd}s/mail, {workers} luồng)")
            refill_prov = self._active_refill_provider()
            tgt_live = self._target_live_mails(workers)
            reserve_cnt = max(0, workers - tgt_live)
            if refill_prov == "otpcodesms":
                cap_txt = str(int(cfg.otpcodesms_refill_max)) if int(cfg.otpcodesms_refill_max or 0) > 0 else "không giới hạn"
                self.log(
                    f"Tự thuê bù OtpCodeSMS: BẬT ({(cfg.otpcodesms_version or 'v1').upper()}/{cfg.otpcodesms_service}, "
                    f"duy trì {tgt_live}/{workers} mail Tầng 1, chừa {reserve_cnt} luồng thăm dò mail cũ, trần {cap_txt} mail)"
                )
            elif refill_prov == "otpaptm":
                cap_txt = str(int(cfg.otpaptm_refill_max)) if int(cfg.otpaptm_refill_max or 0) > 0 else "không giới hạn"
                self.log(
                    f"Tự thuê bù OtpAPTM: BẬT (@icloud.com, "
                    f"duy trì {tgt_live}/{workers} mail Tầng 1, chừa {reserve_cnt} luồng thăm dò mail cũ, trần {cap_txt} mail)"
                )
            elif refill_prov == "shopmailmmo":
                cap_txt = str(int(cfg.shopmailmmo_refill_max)) if int(cfg.shopmailmmo_refill_max or 0) > 0 else "không giới hạn"
                self.log(
                    f"Tự thuê bù ShopMailMMO: BẬT ({cfg.shopmailmmo_service or 'otp_gmail_museai'}, "
                    f"duy trì {tgt_live}/{workers} mail Tầng 1, chừa {reserve_cnt} luồng thăm dò mail cũ, trần {cap_txt} mail)"
                )
            elif refill_prov == "gmail94":
                cap_txt = str(int(cfg.gmail94_refill_max)) if int(cfg.gmail94_refill_max or 0) > 0 else "không giới hạn"
                self.log(
                    f"Tự thuê bù Gmail94: BẬT ({cfg.gmail94_service or 'museai'}, "
                    f"duy trì {tgt_live}/{workers} mail Tầng 1, chừa {reserve_cnt} luồng thăm dò mail cũ, trần {cap_txt} mail)"
                )
            elif refill_prov == "otpgmail":
                cap_txt = str(int(cfg.otpgmail_refill_max)) if int(cfg.otpgmail_refill_max or 0) > 0 else "không giới hạn"
                wh_val = int(cfg.otpgmail_warehouse if cfg.otpgmail_warehouse is not None else 99)
                self.log(
                    f"Tự thuê bù OtpGmail: BẬT (mta, {cfg.otpgmail_domain or 'gmail.com'}, "
                    f"kho {'tự chọn 99' if wh_val == 99 else wh_val}, duy trì {tgt_live}/{workers} mail Tầng 1, chừa {reserve_cnt} luồng thăm dò mail cũ, trần {cap_txt} mail)"
                )
        else:
            self.log(f"Bắt đầu: {total} tài khoản ({order_txt}), {workers} luồng")
        if workers > 1:
            self.log(f"Chạy {workers} luồng song song - OTP lọc theo đúng gmail/alias của từng acc")

        try:
            if loop_mode:
                if self.vpn is not None:
                    self._run_loop_vpn(pool, total, workers)
                else:
                    self._run_loop_proxy(pool, total, workers)
            elif self.vpn is not None and workers > 1:
                self._run_vpn_batches(pool, total, workers)
            else:
                self._run_standard(pool, total, workers)
        finally:
            self.cleanup()
        self.log(f"Xong: {self.ok} thành công / {self.fail} lỗi / {total} dự kiến")
        return {"ok": self.ok, "fail": self.fail, "total": total}

    def _run_standard(self, pending: list[str], total: int, workers: int) -> None:
        cfg = self.cfg
        queue = list(enumerate(pending, start=1))
        queue_lock = threading.Lock()

        def worker(wid: int) -> None:
            init_proxy = (
                "http://per-context"
                if (self.wg_pool is not None or (self.vpn is None and (len(self.proxies) > 1 or self._has_dynamic_proxies)))
                else ("" if self.vpn is not None else self._pick_proxy())
            )
            session = BrowserSession(cfg.headless, init_proxy, lambda m: self.log(f"[W{wid}] {m}"))
            self._register_session(session)
            if self.vpn is None:
                try:
                    session.start()
                except Exception as exc:
                    self._unregister_session(session)
                    self.log(f"[W{wid}] ! {exc}")
                    return
            try:
                jobs_since_restart = 0
                while not self.stop.is_set():
                    with queue_lock:
                        if not queue:
                            return
                        index, email = queue.pop(0)
                    if self.vpn is None:
                        if jobs_since_restart >= 25 or not session.is_healthy():
                            if jobs_since_restart >= 25:
                                self.log(f"[W{wid}] Làm mới tiến trình Chrome định kỳ (sau 25 lượt) để giải phóng RAM")
                            else:
                                self.log(f"[W{wid}] Chrome mất kết nối -> tự khởi động lại")
                            session.close()
                            try:
                                session.start()
                                jobs_since_restart = 0
                            except Exception as exc:
                                self.log(f"[W{wid}] ! không khởi động lại được Chrome: {exc}")
                                time.sleep(5.0)
                                continue
                    job = Job(index, total, email)
                    self._process(job, wid, session)
                    jobs_since_restart += 1
                    if self.stop.is_set():
                        return
            finally:
                self._unregister_session(session)
                session.close()

        threads = [threading.Thread(target=worker, args=(i + 1,), daemon=True) for i in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            while thread.is_alive():
                thread.join(timeout=1.0)

    def _run_vpn_batches(self, pending: list[str], total: int, workers: int) -> None:
        """Tat ca luong dung chung 1 IP ProtonVPN theo tung dot; xong dot moi ngat va doi IP moi."""
        assert self.vpn is not None
        cfg = self.cfg
        batch_size = max(workers, max(1, int(cfg.vpn_rotate_every)))
        backlog: list[Job] = [Job(idx, total, email, attempt=1) for idx, email in enumerate(pending, start=1)]
        wave = 0

        while backlog and not self.stop.is_set():
            wave += 1
            batch = backlog[:batch_size]
            backlog = backlog[batch_size:]

            try:
                ovpn_name, vpn_ip = self.vpn.rotate()
            except VPNAuthError as exc:
                self.log(f"! LỖI VPN AUTH: {exc}")
                self.stop.set()
                for job in batch + backlog:
                    self.writer.append(job.email, "", f"Lỗi: {exc}", job.email)
                    with self._counter_lock:
                        self.fail += 1
                return
            except VPNError as exc:
                self.log(f"! LỖI VPN đợt {wave}: {exc}")
                for job in batch:
                    self.writer.append(job.email, "", f"Lỗi: {exc}", job.email)
                    with self._counter_lock:
                        self.fail += 1
                continue

            self.mailbox.reset_session()
            wave_workers = min(workers, len(batch))
            self.log(f"--- Đợt VPN #{wave}: {ovpn_name} ({vpn_ip or 'connected'}) | {len(batch)} acc / {wave_workers} luồng ---")

            wave_queue = list(batch)
            wave_lock = threading.Lock()
            retries_next_wave: list[Job] = []
            retry_lock = threading.Lock()

            def _batch_worker(wid: int) -> None:
                session = BrowserSession(cfg.headless, "", lambda m: self.log(f"[W{wid}] {m}"))
                self._register_session(session)
                try:
                    session.start()
                except Exception as exc:
                    self._unregister_session(session)
                    self.log(f"[W{wid}] ! {exc}")
                    return
                try:
                    while not self.stop.is_set():
                        with wave_lock:
                            if not wave_queue:
                                return
                            job = wave_queue.pop(0)
                        status_tag, retry_job, _msg = self._process_single_attempt_shared_vpn(job, wid, session, ovpn_name, vpn_ip)
                        if status_tag == "retry" and retry_job is not None:
                            with retry_lock:
                                retries_next_wave.append(retry_job)
                finally:
                    self._unregister_session(session)
                    session.close()

            threads = [threading.Thread(target=_batch_worker, args=(i + 1,), daemon=True) for i in range(wave_workers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                while thread.is_alive():
                    thread.join(timeout=1.0)

            if retries_next_wave and not self.stop.is_set():
                backlog = retries_next_wave + backlog

    def _run_loop_proxy(self, pool: list[str], target_ok: int, workers: int) -> None:
        """Lap vong pool Gmail theo chu ky 4 acc/dot -> ngu 6h -> chay tiep 4 acc/dot (tu dong thuc day & thue bu)."""
        cfg = self.cfg
        cooldown = max(0.0, float(cfg.loop_cooldown_seconds))
        active_pool = list(pool)
        in_flight: set[str] = set()
        persisted = read_gmail_states(cfg)
        now_init = time.time()
        tier: dict[str, int] = {}
        ready_at: dict[str, float] = {}
        wake_cycles: dict[str, int] = {}
        wave_ok: dict[str, int] = {}
        init_t1 = init_t2 = init_t3 = init_t3_woke = 0
        init_woke_persist: list[tuple[str, int]] = []
        for m in active_pool:
            st = persisted.get(m)
            w_init = int(st.get("wakes", 0) or 0) if st else 0
            wo_init = int(st.get("wave_ok", 0) or 0) if st else 0
            if st and float(st.get("cooldown_until", 0.0)) > now_init:
                s_val = int(st.get("stage", 1) or 1)
                tier[m] = s_val if s_val in (2, 3) else 1
                ready_at[m] = float(st["cooldown_until"])
                wake_cycles[m] = w_init
                wave_ok[m] = 0 if s_val == 3 else wo_init
            elif st and int(st.get("stage", 1) or 1) == 2:
                # Da het 20p nghi (hoac dang cho tham do sau ngu) khi tat tool -> san sang 1 luot tham do ngay
                tier[m] = 2
                ready_at[m] = 0.0
                wake_cycles[m] = w_init
                wave_ok[m] = wo_init
            elif st and int(st.get("stage", 1) or 1) == 3:
                # Da ngu du 6h trong luc tat tool -> tham do nhanh 1 luot (Tang 2) cho dot 4 acc moi
                tier[m] = 2
                ready_at[m] = 0.0
                wake_cycles[m] = w_init + 1
                wave_ok[m] = 0
                init_t3_woke += 1
                init_woke_persist.append((m, w_init + 1))
            else:
                tier[m] = 1
                ready_at[m] = 0.0
                wake_cycles[m] = 0
                wave_ok[m] = wo_init if (st and int(st.get("stage", 1) or 1) == 1) else 0
            if tier[m] == 1:
                init_t1 += 1
            elif tier[m] == 2:
                init_t2 += 1
            else:
                init_t3 += 1
        for wm, w_cnt in init_woke_persist:
            save_gmail_state(cfg, wm, 2, 0.0, f"thăm dò đợt {w_cnt}", wakes=w_cnt, wave_ok=0)
        if init_t2 or init_t3:
            extra_woke = f" (gồm {init_t3_woke} mail vừa dậy thăm dò nhanh 1 lượt)" if init_t3_woke else ""
            self.log(
                f"[VẮT KIỆT] Trạng thái pool: {init_t1} sẵn sàng (Tầng 1) | "
                f"{init_t2} thăm dò/hồi sức (Tầng 2){extra_woke} | {init_t3} đang ngủ 6h (Tầng 3)"
            )
        consec_fails: dict[str, int] = {m: 0 for m in active_pool}
        rate_hits: dict[str, int] = {m: 0 for m in active_pool}
        ok_counts: dict[str, int] = {m: 0 for m in active_pool}
        welcome_hits: dict[str, int] = {m: 0 for m in active_pool}
        otp_timeouts: dict[str, int] = {m: 0 for m in active_pool}
        pool_lock = threading.Lock()
        refill_in_progress = False
        job_seq = 0
        last_picked = ""
        last_sleep_log_ts = 0.0
        last_disk_wake_ts = now_init
        use_random_gmail = bool(getattr(cfg, "gmail_shuffle", True))
        target_live = self._target_live_mails(workers)
        min_topup_gap = max(1, min(3, target_live // 2)) if target_live > 1 else 1

        def worker(wid: int) -> None:
            nonlocal job_seq, refill_in_progress, last_picked, last_sleep_log_ts, last_disk_wake_ts
            init_proxy = (
                "http://per-context"
                if (self.wg_pool is not None or len(self.proxies) > 1 or self._has_dynamic_proxies)
                else self._pick_proxy()
            )
            session = BrowserSession(cfg.headless, init_proxy, lambda m: self.log(f"[W{wid}] {m}"))
            self._register_session(session)
            try:
                session.start()
            except Exception as exc:
                self._unregister_session(session)
                self.log(f"[W{wid}] ! {exc}")
                return
            try:
                jobs_since_restart = 0
                while not self.stop.is_set():
                    picked_job: Job | None = None
                    wait_sec = 0.0
                    need_refill = False
                    refill_qty = 0
                    woke_t3: list[tuple[str, int]] = []
                    sleep_notice = ""
                    check_disk_wake = False
                    with pool_lock:
                        now_check = time.time()
                        if (now_check - last_disk_wake_ts) >= 60.0:
                            last_disk_wake_ts = now_check
                            check_disk_wake = True
                    if check_disk_wake:
                        # Dinh ky 60s kiem tra mail Tang 3 da ngu du 6h (tu dong load lai len phan mem chay dot 4 acc moi)
                        try:
                            disk_states = read_gmail_states(cfg)
                            now_dk = time.time()
                            woken_candidates = [
                                addr for addr, st in disk_states.items()
                                if int(st.get("stage", 1) or 1) == 3
                                and float(st.get("cooldown_until", 0.0) or 0.0) <= now_dk
                            ]
                            if woken_candidates:
                                live_entries = dict(load_all_gmail_entries(cfg))
                                added_back: list[tuple[str, str, int]] = []
                                with pool_lock:
                                    for addr in woken_candidates:
                                        if addr in live_entries and addr not in active_pool:
                                            src = live_entries[addr]
                                            w_next = int(disk_states.get(addr, {}).get("wakes", 0) or 0) + 1
                                            active_pool.append(addr)
                                            tier[addr] = 2
                                            ready_at[addr] = 0.0
                                            wake_cycles[addr] = w_next
                                            wave_ok[addr] = 0
                                            consec_fails[addr] = 0
                                            rate_hits[addr] = 0
                                            ok_counts[addr] = 0
                                            welcome_hits[addr] = 0
                                            otp_timeouts[addr] = 0
                                            added_back.append((addr, src, w_next))
                                for addr, src, w_next in added_back:
                                    save_gmail_state(cfg, addr, 2, 0.0, f"thăm dò đợt {w_next}", wakes=w_next, wave_ok=0)
                                    self.email_sources[addr] = src
                                    self.mailbox.email_sources[addr] = src
                                    with self._counter_lock:
                                        self._refilled_emails.append((addr, src))
                                    self.log(
                                        f"[VẮT KIỆT] {addr} đã ngủ đủ -> tự động nạp lại thăm dò nhanh 1 lượt (đợt {w_next})!"
                                    )
                        except Exception:
                            pass
                    with pool_lock:
                        if self.ok >= target_ok:
                            return
                        if (self.ok + len(in_flight)) >= target_ok:
                            wait_sec = 0.8
                        elif not active_pool:
                            if self._can_auto_refill_otpgmail():
                                if not refill_in_progress and time.time() >= self._refill_next_try_at:
                                    rem_need = max(1, target_ok - (self.ok + len(in_flight)))
                                    refill_qty = min(target_live, rem_need)
                                    refill_in_progress = True
                                    need_refill = True
                                else:
                                    wait_sec = 0.8
                            else:
                                return
                        else:
                            now = time.time()
                            # Tu dong danh thuc mail Tang 3 da het giac ngu -> vao thang Tang 2 (tham do nhanh 1 luot cho dot 4 acc moi)
                            for m in active_pool:
                                if m not in in_flight and tier.get(m, 1) == 3 and ready_at.get(m, 0.0) <= now:
                                    w_next = wake_cycles.get(m, 0) + 1
                                    tier[m] = 2
                                    wake_cycles[m] = w_next
                                    wave_ok[m] = 0
                                    welcome_hits[m] = 0
                                    otp_timeouts[m] = 0
                                    consec_fails[m] = 0
                                    rate_hits[m] = 0
                                    woke_t3.append((m, w_next))

                            # Duy tri target_live (= workers - 3) mail Tang 1 song song; van vat kiet het mail dang co,
                            # chi bu dung phan thieu khi tut >= min_topup_gap (hoac can sach Tang 1) va qua khoa 3 phut.
                            tier1_alive = [m for m in active_pool if tier.get(m, 1) == 1]
                            t1_count = len(tier1_alive)
                            deficit = max(0, target_live - t1_count)
                            should_topup = (
                                deficit > 0
                                and (t1_count == 0 or deficit >= min_topup_gap)
                                and self._can_auto_refill_otpgmail()
                                and not refill_in_progress
                                and now >= self._refill_next_try_at
                                and (self.ok + len(in_flight)) < target_ok
                            )
                            if should_topup:
                                rem_need = max(1, target_ok - (self.ok + len(in_flight)))
                                refill_qty = min(deficit, rem_need)
                                refill_in_progress = True
                                need_refill = True
                            else:
                                avail = [m for m in active_pool if m not in in_flight]
                                ready = [m for m in avail if ready_at.get(m, 0.0) <= now]

                                if ready:
                                    # Uu tien mail Tang 1 (mail moi / dang an) truoc mail tham do Tang 2
                                    t1_ready = [m for m in ready if tier.get(m, 1) == 1]
                                    tier_pool = t1_ready if t1_ready else ready
                                    # Trong nhom da chon, uu tien mail chua du gioi han acc/dot (van boc ngau nhien)
                                    max_per_wave = self._max_ok_per_wave()
                                    under_cap = [m for m in tier_pool if wave_ok.get(m, 0) < max_per_wave]
                                    cand_list = under_cap if under_cap else tier_pool
                                    if use_random_gmail:
                                        choices = (
                                            [m for m in cand_list if m != last_picked]
                                            if (len(cand_list) > 1 and last_picked)
                                            else cand_list
                                        )
                                        email = random.choice(choices)
                                        last_picked = email
                                    else:
                                        email = cand_list[0]
                                    active_pool.remove(email)
                                    active_pool.append(email)
                                    in_flight.add(email)
                                    job_seq += 1
                                    picked_job = Job(job_seq, target_ok, email)
                                else:
                                    # Khi Tat tu bu (hoac dang trong khoa 3p) van giu co che cho hoi suc mail sap day
                                    waking_soon = [
                                        m for m in active_pool
                                        if tier.get(m, 1) in (2, 3)
                                        and ((m in in_flight) or (ready_at.get(m, 0.0) <= now + self.REFILL_WAKE_WINDOW_SEC))
                                    ]
                                    can_squeeze_more = bool(tier1_alive or waking_soon)
                                    if not can_squeeze_more:
                                        if avail and not refill_in_progress and (now - last_sleep_log_ts) >= 300.0:
                                            earliest = min(ready_at.get(m, now) for m in avail)
                                            mins_left = max(1, int((earliest - now + 59) // 60))
                                            wake_hm = time.strftime("%H:%M", time.localtime(earliest))
                                            last_sleep_log_ts = now
                                            sleep_notice = (
                                                f"[VẮT KIỆT] Tất cả {len(active_pool)} Gmail đã cạn đợt hiện tại "
                                                f"-> đang chờ hồi sức (dậy sớm nhất lúc {wake_hm}, còn ~{mins_left} phút)..."
                                            )
                                        wait_sec = 1.0
                                    elif not avail:
                                        wait_sec = 1.0
                                    else:
                                        min_wait = min(ready_at.get(m, now) - now for m in avail)
                                        if not in_flight and min_wait > 60.0 and (now - last_sleep_log_ts) >= 300.0:
                                            earliest = now + min_wait
                                            mins_left = max(1, int((min_wait + 59) // 60))
                                            wake_hm = time.strftime("%H:%M", time.localtime(earliest))
                                            last_sleep_log_ts = now
                                            sleep_notice = (
                                                f"[VẮT KIỆT] Chờ {len(tier1_alive) + len(waking_soon)} Gmail hồi sức vắt tiếp "
                                                f"(mail dậy sớm nhất lúc {wake_hm}, còn ~{mins_left} phút — chưa thuê bù)..."
                                            )
                                        wait_sec = max(0.2, min(min_wait, 1.0))

                    for wm, w_next in woke_t3:
                        save_gmail_state(cfg, wm, 2, 0.0, f"thăm dò đợt {w_next}", wakes=w_next, wave_ok=0)
                        self.log(f"[VẮT KIỆT] {wm} hết giấc ngủ -> thức dậy thăm dò nhanh 1 lượt (đợt {w_next})!")
                    if sleep_notice:
                        self.log(sleep_notice)

                    if need_refill:
                        new_mails: list[str] = []
                        try:
                            new_mails = self._try_auto_refill_otpgmail(need_count=refill_qty, exact_count=True)
                        finally:
                            with pool_lock:
                                if new_mails:
                                    for addr in new_mails:
                                        if addr not in active_pool:
                                            active_pool.append(addr)
                                        tier[addr] = 1
                                        ready_at[addr] = 0.0
                                        wake_cycles[addr] = 0
                                        wave_ok[addr] = 0
                                        consec_fails[addr] = 0
                                        rate_hits[addr] = 0
                                        ok_counts[addr] = 0
                                        welcome_hits[addr] = 0
                                        otp_timeouts[addr] = 0
                                refill_in_progress = False
                        if new_mails:
                            continue
                        with pool_lock:
                            still_empty = not active_pool
                            still_running = bool(in_flight)
                        if still_empty and not self._can_auto_refill_otpgmail() and not still_running:
                            return
                        time.sleep(2.0)
                        continue
                    if picked_job is None:
                        time.sleep(max(0.2, min(wait_sec, 1.0)))
                        continue

                    # 24/7: tu khoi dong lai Chrome neu crash hoac dinh ky moi 25 luot de tranh ro RAM
                    if jobs_since_restart >= 25 or not session.is_healthy():
                        if jobs_since_restart >= 25:
                            self.log(f"[W{wid}] Làm mới Chrome định kỳ (sau 25 lượt) để chạy ổn định 24/7")
                        else:
                            self.log(f"[W{wid}] Chrome mất kết nối -> tự khởi động lại")
                        session.close()
                        try:
                            session.start()
                            jobs_since_restart = 0
                        except Exception as exc:
                            self.log(f"[W{wid}] ! không khởi động lại được Chrome: {exc}")
                            with pool_lock:
                                in_flight.discard(picked_job.email)
                                ready_at[picked_job.email] = time.time() + max(cooldown, 15.0)
                            time.sleep(5.0)
                            continue

                    ok, last_msg = self._process(picked_job, wid, session)
                    jobs_since_restart += 1
                    persist_action: tuple[str, int, float, str, int, int] | None = None
                    tier_log = ""
                    with pool_lock:
                        in_flight.discard(picked_job.email)
                        if self.force_stop_event.is_set() or last_msg == "Đã dừng ngay":
                            return
                        m_addr = picked_job.email
                        prev_tier = tier.get(m_addr, 1)
                        wc_cur = wake_cycles.get(m_addr, 0)
                        wo_cur = wave_ok.get(m_addr, 0)
                        max_per_wave = self._max_ok_per_wave()
                        if ok:
                            now_ok = time.time()
                            consec_fails[m_addr] = 0
                            rate_hits[m_addr] = 0
                            otp_timeouts[m_addr] = 0
                            welcome_hits[m_addr] = 0
                            wake_cycles[m_addr] = 0
                            ok_counts[m_addr] = ok_counts.get(m_addr, 0) + 1
                            cur_wave_ok = wo_cur + 1
                            with self._counter_lock:
                                tot_ok = self._gmail_ok_counts.get(m_addr, ok_counts[m_addr])
                            if cur_wave_ok >= max_per_wave:
                                # Du gioi han acc trong dot -> reset wave_ok=0 va ngu 6h, het 6h tu day chay tiep dot moi!
                                wave_ok[m_addr] = 0
                                wake_at = now_ok + self.SQUEEZE_T3_REST_SEC
                                tier[m_addr] = 3
                                ready_at[m_addr] = wake_at
                                wake_hm = time.strftime("%H:%M", time.localtime(wake_at))
                                persist_action = (
                                    "save",
                                    3,
                                    wake_at,
                                    f"đủ {cur_wave_ok} acc/đợt (tổng {tot_ok}, ngủ 6h)",
                                    0,
                                    0,
                                )
                                tier_log = (
                                    f"[VẮT KIỆT Tầng 3] {m_addr} đã đạt {cur_wave_ok}/{max_per_wave} acc đợt này "
                                    f"(tổng {tot_ok} acc) -> ngủ 6h (tự chạy lại đợt mới lúc {wake_hm}); giữ trong file 72h"
                                )
                            else:
                                wave_ok[m_addr] = cur_wave_ok
                                tier[m_addr] = 1
                                ready_at[m_addr] = now_ok + cooldown
                                persist_action = (
                                    "save",
                                    1,
                                    0.0,
                                    f"đang chạy đợt ({cur_wave_ok}/{max_per_wave})",
                                    0,
                                    cur_wave_ok,
                                )
                                if prev_tier >= 2:
                                    tier_log = (
                                        f"[VẮT KIỆT] {m_addr} hồi sức thành công (Tầng {prev_tier} -> Tầng 1, "
                                        f"đợt mới {cur_wave_ok}/{max_per_wave}, tổng {tot_ok} acc), tiếp tục chạy!"
                                    )
                        else:
                            now_done = time.time()
                            consec_fails[m_addr] = consec_fails.get(m_addr, 0) + 1
                            low_err = (last_msg or "").lower()
                            is_otp_to = ("không thấy mã otp" in low_err) or ("khong thay ma otp" in low_err)
                            is_welcome = ("màn chào mừng" in low_err) or ("man chao mung" in low_err)
                            with self._counter_lock:
                                tot_ok = self._gmail_ok_counts.get(m_addr, ok_counts.get(m_addr, 0))
                            if self._is_non_reusable(last_msg):
                                if m_addr in active_pool:
                                    active_pool.remove(m_addr)
                                persist_action = ("clear", 1, 0.0, "", 0, 0)
                                if self._is_otpgmail_dead(last_msg):
                                    self._archive_spent_rental(m_addr, last_msg or "dead")
                                    tier_log = f"! Lặp vòng: loại vĩnh viễn {m_addr} ({last_msg})"
                                else:
                                    tier_log = f"! Lặp vòng: bỏ qua trong phiên {m_addr} ({last_msg})"
                            elif is_welcome or is_otp_to:
                                if is_welcome:
                                    welcome_hits[m_addr] = welcome_hits.get(m_addr, 0) + 1
                                if is_otp_to:
                                    otp_timeouts[m_addr] = otp_timeouts.get(m_addr, 0) + 1
                                w_cnt = welcome_hits.get(m_addr, 0)
                                t_cnt = otp_timeouts.get(m_addr, 0)
                                err_tag = "welcome_bounce" if is_welcome else "timeout OTP"
                                if prev_tier == 2 or wo_cur >= max_per_wave:
                                    # Tham do Tang 2 van bi chan HOAC da du gioi han acc/dot -> ngu 6h
                                    is_repeat_t3 = prev_tier == 2 and wc_cur >= 2
                                    rest_sec = self.SQUEEZE_T3_REPEAT_REST_SEC if is_repeat_t3 else self.SQUEEZE_T3_REST_SEC
                                    sleep_h = int(round(rest_sec / 3600.0))
                                    wake_at = now_done + rest_sec
                                    tier[m_addr] = 3
                                    ready_at[m_addr] = wake_at
                                    wave_ok[m_addr] = 0
                                    welcome_hits[m_addr] = 0
                                    otp_timeouts[m_addr] = 0
                                    consec_fails[m_addr] = 0
                                    wake_hm = time.strftime("%d/%m %H:%M" if sleep_h >= 24 else "%H:%M", time.localtime(wake_at))
                                    persist_action = ("save", 3, wake_at, f"cạn đợt ({tot_ok} acc, ngủ {sleep_h}h)", wc_cur, 0)
                                    if is_repeat_t3:
                                        tier_log = (
                                            f"! [VẮT KIỆT Tầng 3] {m_addr} thăm dò đợt {wc_cur} vẫn bị Meta chặn ({err_tag}, tổng {tot_ok} acc) "
                                            f"-> ngủ {sleep_h}h (tự thử lại lúc {wake_hm}); giữ trong file 72h"
                                        )
                                    elif prev_tier == 2:
                                        tier_log = (
                                            f"! [VẮT KIỆT Tầng 3] {m_addr} thử hồi sức vẫn bị Meta chặn ({err_tag}, tổng {tot_ok} acc) "
                                            f"-> ngủ {sleep_h}h (tự chạy lại lúc {wake_hm}); giữ trong file 72h"
                                        )
                                    else:
                                        tier_log = (
                                            f"! [VẮT KIỆT Tầng 3] {m_addr} đã đạt {wo_cur} acc/đợt (tổng {tot_ok}) và dính {err_tag} "
                                            f"-> ngủ nhanh {sleep_h}h (tự chạy lại lúc {wake_hm}); giữ trong file 72h"
                                        )
                                elif w_cnt >= 2 or t_cnt >= 2 or (w_cnt + t_cnt) >= 3:
                                    # Chua du gioi han acc trong dot: nghi hoi suc 20 phut roi thu 1 luot tham do (giu nguyen wave_ok)
                                    wake_at = now_done + self.SQUEEZE_T2_REST_SEC
                                    tier[m_addr] = 2
                                    ready_at[m_addr] = wake_at
                                    wake_hm = time.strftime("%H:%M", time.localtime(wake_at))
                                    persist_action = ("save", 2, wake_at, f"hồi sức ({w_cnt}W+{t_cnt}T)", wc_cur, wo_cur)
                                    tier_log = (
                                        f"! [VẮT KIỆT Tầng 2] {m_addr} dính chặn ({w_cnt} welcome + {t_cnt} timeout OTP, đợt {wo_cur}/{max_per_wave}, tổng {tot_ok} acc) "
                                        f"-> nghỉ hồi sức 20 phút (thử lại lúc {wake_hm})"
                                    )
                                else:
                                    # Loi lan 1 (co the do IP ban / OTP cham) -> KHONG loai, nghi ngan 2 phut doi IP vat tiep
                                    ready_at[m_addr] = now_done + self.SQUEEZE_T1_REST_SEC
                                    tier_log = (
                                        f"! [VẮT KIỆT Tầng 1] {m_addr} dính {err_tag} lần {w_cnt + t_cnt} (đợt {wo_cur}/{max_per_wave}, tổng {tot_ok} acc) "
                                        f"-> nghỉ ngắn 2 phút rồi đổi IP vắt tiếp"
                                    )
                            elif self._is_rate_limited(last_msg):
                                rate_hits[m_addr] = rate_hits.get(m_addr, 0) + 1
                                if prev_tier == 2:
                                    is_repeat_t3 = wc_cur >= 2
                                    rest_sec = self.SQUEEZE_T3_REPEAT_REST_SEC if is_repeat_t3 else self.SQUEEZE_T3_REST_SEC
                                    sleep_h = int(round(rest_sec / 3600.0))
                                    wake_at = now_done + rest_sec
                                    tier[m_addr] = 3
                                    ready_at[m_addr] = wake_at
                                    wave_ok[m_addr] = 0
                                    rate_hits[m_addr] = 0
                                    wake_hm = time.strftime("%d/%m %H:%M" if sleep_h >= 24 else "%H:%M", time.localtime(wake_at))
                                    persist_action = ("save", 3, wake_at, f"rate_limit T3 ({sleep_h}h)", wc_cur, 0)
                                    tier_log = f"! [VẮT KIỆT Tầng 3] {m_addr} vẫn bị giới hạn tần suất -> ngủ {sleep_h}h (tự chạy lại lúc {wake_hm})"
                                elif rate_hits[m_addr] >= 3:
                                    wake_at = now_done + self.SQUEEZE_T2_REST_SEC
                                    tier[m_addr] = 2
                                    ready_at[m_addr] = wake_at
                                    rate_hits[m_addr] = 0
                                    wake_hm = time.strftime("%H:%M", time.localtime(wake_at))
                                    persist_action = ("save", 2, wake_at, "rate_limit T2", wc_cur, wo_cur)
                                    tier_log = f"! [VẮT KIỆT Tầng 2] {m_addr} giới hạn tần suất 3 lần -> nghỉ hồi sức 20p (lúc {wake_hm})"
                                else:
                                    backoff = max(cooldown * 6, 300.0)
                                    ready_at[m_addr] = now_done + backoff
                                    tier_log = (
                                        f"! Lặp vòng: {m_addr} bị giới hạn tạm ({rate_hits[m_addr]}/3) -> nghỉ {int(backoff)}s rồi thử lại"
                                    )
                            elif consec_fails[m_addr] >= (2 if (prev_tier == 2 and wc_cur >= 1) else 4):
                                consec_fails[m_addr] = 0
                                if prev_tier == 1:
                                    wake_at = now_done + self.SQUEEZE_T2_REST_SEC
                                    tier[m_addr] = 2
                                    ready_at[m_addr] = wake_at
                                    wake_hm = time.strftime("%H:%M", time.localtime(wake_at))
                                    persist_action = ("save", 2, wake_at, f"lỗi x4: {last_msg[:40]}", wc_cur, wo_cur)
                                    tier_log = f"! [VẮT KIỆT Tầng 2] {m_addr} lỗi liên tiếp 4 lần ({last_msg}) -> nghỉ hồi sức 20p (lúc {wake_hm})"
                                else:
                                    is_repeat_t3 = wc_cur >= 2
                                    rest_sec = self.SQUEEZE_T3_REPEAT_REST_SEC if is_repeat_t3 else self.SQUEEZE_T3_REST_SEC
                                    sleep_h = int(round(rest_sec / 3600.0))
                                    wake_at = now_done + rest_sec
                                    tier[m_addr] = 3
                                    ready_at[m_addr] = wake_at
                                    wave_ok[m_addr] = 0
                                    wake_hm = time.strftime("%d/%m %H:%M" if sleep_h >= 24 else "%H:%M", time.localtime(wake_at))
                                    persist_action = ("save", 3, wake_at, f"lỗi T3 ({sleep_h}h): {last_msg[:35]}", wc_cur, 0)
                                    tier_log = f"! [VẮT KIỆT Tầng 3] {m_addr} thử lại vẫn lỗi ({last_msg}) -> ngủ {sleep_h}h (tự chạy lại lúc {wake_hm})"
                            else:
                                backoff = min(max(cooldown, 15.0) * min(consec_fails[m_addr], 4), 180.0)
                                ready_at[m_addr] = now_done + backoff
                    if persist_action is not None:
                        act, stg, cd_ts, rsn, w_val, wo_val = persist_action
                        if act == "save":
                            save_gmail_state(cfg, picked_job.email, stg, cd_ts, rsn, wakes=w_val, wave_ok=wo_val)
                        else:
                            clear_gmail_state(cfg, picked_job.email)
                    if tier_log:
                        self.log(tier_log)
            finally:
                self._unregister_session(session)
                session.close()

        threads = [threading.Thread(target=worker, args=(i + 1,), daemon=True) for i in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            while thread.is_alive():
                thread.join(timeout=1.0)
        if not active_pool and self.ok < target_ok and not self.stop.is_set():
            self.log("! Lặp vòng: không còn Gmail khả dụng trong danh sách, dừng sớm.")

    def _run_loop_vpn(self, pool: list[str], target_ok: int, workers: int) -> None:
        """Lap vong pool Gmail theo tung dot ProtonVPN (moi dot dung 1 IP chung, xong dot doi IP moi)."""
        assert self.vpn is not None
        cfg = self.cfg
        cooldown = max(0.0, float(cfg.loop_cooldown_seconds))
        batch_cap = max(workers, max(1, int(cfg.vpn_rotate_every)))
        active_pool = list(pool)
        ready_at: dict[str, float] = {m: 0.0 for m in active_pool}
        consec_fails: dict[str, int] = {m: 0 for m in active_pool}
        retry_attempts: dict[str, int] = {}
        job_seq = 0
        wave = 0
        max_waves = max(50, target_ok * 10) if cfg.otpgmail_auto_refill else max(10, target_ok * 3)

        while self.ok < target_ok and not self.stop.is_set() and wave < max_waves:
            if not active_pool:
                if self._can_auto_refill_otpgmail():
                    new_mails = self._try_auto_refill_otpgmail()
                    if new_mails:
                        for addr in new_mails:
                            if addr not in active_pool:
                                active_pool.append(addr)
                            ready_at[addr] = 0.0
                            consec_fails[addr] = 0
                    elif self._can_auto_refill_otpgmail():
                        time.sleep(2.0)
                        continue
                    else:
                        break
                else:
                    break
            wave += 1
            remaining = target_ok - self.ok
            need = min(len(active_pool), batch_cap, remaining)

            # Chon `need` gmail khac nhau (ngau nhien trong cac mail da ranh neu bat gmail_shuffle)
            if bool(getattr(cfg, "gmail_shuffle", True)):
                now_wave = time.time()
                ready_now = [m for m in active_pool if ready_at.get(m, 0.0) <= now_wave]
                if len(ready_now) >= need:
                    chosen = random.sample(ready_now, need)
                else:
                    rest = [m for m in active_pool if m not in ready_now]
                    rest.sort(key=lambda m: (ready_at.get(m, 0.0), random.random()))
                    random.shuffle(ready_now)
                    chosen = (ready_now + rest)[:need]
            else:
                ordered = sorted(active_pool, key=lambda m: (ready_at.get(m, 0.0), active_pool.index(m)))
                chosen = ordered[:need]
            # Doi cooldown cho cac gmail trong dot nay (chia nhip 0.5s de dung duoc ngay khi bam DUNG)
            max_wait = max((ready_at.get(m, 0.0) - time.time()) for m in chosen)
            if max_wait > 1.5:
                self.log(f"Lặp vòng: đợi {int(max_wait)}s giãn cách OTP trước đợt VPN #{wave}...")
            while not self.stop.is_set():
                left = max((ready_at.get(m, 0.0) - time.time()) for m in chosen)
                if left <= 0:
                    break
                time.sleep(min(0.5, left))
            if self.stop.is_set():
                break

            try:
                ovpn_name, vpn_ip = self.vpn.rotate()
            except VPNAuthError as exc:
                self.log(f"! LỖI VPN AUTH: {exc}")
                self.stop.set()
                return
            except VPNError as exc:
                self.log(f"! LỖI VPN đợt {wave}: {exc}")
                time.sleep(2.0)
                continue

            self.mailbox.reset_session()

            batch: list[Job] = []
            for email in chosen:
                active_pool.remove(email)
                active_pool.append(email)
                att = retry_attempts.pop(email, 1)
                job_seq += 1
                batch.append(Job(job_seq, target_ok, email, attempt=att))

            wave_workers = min(workers, len(batch))
            self.log(
                f"--- Đợt Lặp VPN #{wave}: {ovpn_name} ({vpn_ip or 'connected'}) | "
                f"{len(batch)} acc / {wave_workers} luồng (đã đạt {self.ok}/{target_ok}) ---"
            )

            wave_queue = list(batch)
            wave_lock = threading.Lock()
            wave_results: list[tuple[str, str, Job | None, str]] = []
            res_lock = threading.Lock()

            def _batch_worker(wid: int) -> None:
                session = BrowserSession(cfg.headless, "", lambda m: self.log(f"[W{wid}] {m}"))
                self._register_session(session)
                try:
                    session.start()
                except Exception as exc:
                    self._unregister_session(session)
                    self.log(f"[W{wid}] ! {exc}")
                    return
                try:
                    while not self.stop.is_set():
                        with wave_lock:
                            if not wave_queue:
                                return
                            job = wave_queue.pop(0)
                        st, retry_job, last_msg = self._process_single_attempt_shared_vpn(job, wid, session, ovpn_name, vpn_ip)
                        with res_lock:
                            wave_results.append((job.email, st, retry_job, last_msg))
                finally:
                    self._unregister_session(session)
                    session.close()

            threads = [threading.Thread(target=_batch_worker, args=(i + 1,), daemon=True) for i in range(wave_workers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                while thread.is_alive():
                    thread.join(timeout=1.0)

            now_done = time.time()
            for email, st, retry_job, last_msg in wave_results:
                if st == "stopped":
                    continue
                if st == "ok":
                    consec_fails[email] = 0
                    ready_at[email] = now_done + cooldown
                elif st == "retry" and retry_job is not None:
                    retry_attempts[email] = retry_job.attempt
                    ready_at[email] = now_done + min(cooldown, 10.0)
                else:
                    consec_fails[email] = consec_fails.get(email, 0) + 1
                    if self._is_non_reusable(last_msg) or consec_fails[email] >= 5:
                        if email in active_pool:
                            active_pool.remove(email)
                        self.log(f"! Lặp vòng: loại {email} khỏi lượt này ({last_msg or 'lỗi liên tiếp'})")
                    elif self._is_rate_limited(last_msg):
                        ready_at[email] = now_done + max(cooldown * 6, 300.0)
                    else:
                        ready_at[email] = now_done + min(max(cooldown, 15.0) * min(consec_fails[email], 4), 300.0)

        if not active_pool and self.ok < target_ok and not self.stop.is_set():
            self.log("! Lặp vòng: không còn Gmail khả dụng trong danh sách, dừng sớm.")

    def _try_rescue_gmail(self, job: Job, context, exc: RescuableGateError) -> bool:
        """Khi dinh age_gate / waitlist: mo Accounts Center go Gmail ra khoi acc Meta loi (checkpoint khong vao duoc Accounts Center)."""
        if context is None or self.force_stop_event.is_set():
            return False
        if exc.gate not in ("age_gate", "waitlist"):
            return False
        email_low = (job.email or "").strip().lower()
        alias_suffix = "@" + (self.cfg.mail_domain or "aptm.io.vn").strip().lower().lstrip("@")
        if not email_low or email_low.endswith(alias_suffix):
            return False
        login_timeout = 45
        rescue_alias = random_alias(self.cfg.mail_domain)
        self._log_job(
            job,
            f"dính {exc.gate} -> tự vào Accounts Center gỡ {job.email} khỏi acc lỗi (alias rác {rescue_alias})...",
        )
        try:
            final_alias = (
                meta_swap_email(
                    context,
                    self.cfg,
                    self.mailbox,
                    job.email,
                    rescue_alias,
                    lambda m: self._log_job(job, m),
                    login_timeout=login_timeout,
                )
                or rescue_alias
            )
            remove_used(self.cfg, job.email)
            remove_redeemed(self.cfg, job.email)
            self._log_job(
                job,
                f"ĐÃ GỠ SẠCH {job.email} khỏi acc lỗi ({exc.gate} -> {final_alias}), dùng lại tạo acc mới ngay!",
            )
            return True
        except Exception as r_exc:
            short = str(r_exc).splitlines()[0][:120] if str(r_exc) else r_exc.__class__.__name__
            self._log_job(job, f"không gỡ tự động được ({short})")
            return False

    def _process_single_attempt_shared_vpn(
        self,
        job: Job,
        wid: int,
        session: BrowserSession,
        ovpn_name: str,
        vpn_ip: str,
    ) -> tuple[str, Job | None, str]:
        """Chay 1 luot tren IP VPN dung chung cua dot. Tra ve ('ok'|'retry'|'fail', retry_job, last_message)."""
        cfg = self.cfg
        alias = random_alias(cfg.mail_domain)
        context = None
        last_message = ""
        try:
            context = session.new_context("", block_media=bool(cfg.block_media))
            job_otp_mode = self._email_otp_mode(job.email)
            otp_tag = {
                "direct": "aptm",
                "otpcodesms": "OtpCodeSMS API",
                "otpaptm": "OtpAPTM iCloud",
                "shopmailmmo": "ShopMailMMO API",
                "gmail94": "Gmail94 API",
                "otpgmail": "OtpGmail API",
            }.get(job_otp_mode, job_otp_mode)
            self._log_job(
                job,
                f"bắt đầu lần {job.attempt}/3 (alias {alias}, OTP: {otp_tag}, VPN {ovpn_name} ({vpn_ip or 'connected'}))",
            )

            def _resolve_ref() -> str:
                if cfg.auto_invite:
                    picked = self.writer.last_invite_code()
                    if picked:
                        self._log_job(job, f"Auto Mời -> lấy mã từ dòng trên: {picked}")
                        return picked
                return (cfg.referral_code or "").strip().upper()

            result = muse_signup(
                context,
                cfg,
                self.mailbox,
                self.mailbox_lock,
                job.email,
                lambda m: self._log_job(job, m),
                otp_mode=job_otp_mode,
                referral_resolver=_resolve_ref,
                proxy_url="",
                stop_event=self.force_stop_event,
            )
            pre_cookies = snapshot_context_cookies(context) if (cfg.export_noise or cfg.hub_auto_import) else []
            self._log_job(job, f"mã mời {result['invite']} -> chuyển sang Meta")
            try:
                final_alias = meta_swap_email(context, cfg, self.mailbox, job.email, alias, lambda m: self._log_job(job, m)) or alias
            except Exception as swap_exc:
                if self.force_stop_event.is_set():
                    raise
                self._log_job(job, f"! đổi email Meta lỗi lần 1 ({str(swap_exc)[:100]}) -> thử lại trong cùng phiên")
                final_alias = meta_swap_email(context, cfg, self.mailbox, job.email, alias, lambda m: self._log_job(job, m)) or alias
            hub_status = ""
            rec = None
            if cfg.export_noise or cfg.hub_auto_import:
                rec = export_from_context(
                    context,
                    json_path=cfg.abs(cfg.noise_accounts_json),
                    txt_path=cfg.abs(cfg.noise_cookies_txt),
                    label=final_alias,
                    invite=result["invite"],
                    gmail=job.email,
                    proxy_raw="",
                    warmup_vm=bool(cfg.noise_warmup_vm or cfg.hub_auto_import),
                    fallback_cookies=pre_cookies,
                    log=lambda m: self._log_job(job, m),
                    async_warmup=(not bool(cfg.hub_auto_import)),
                    ensure_vml=bool(cfg.hub_auto_import),
                )
            if cfg.hub_auto_import and rec is not None:
                hub_ok, hub_info = import_account_to_hub(
                    rec,
                    hub_url=cfg.hub_url,
                    api_key=cfg.hub_api_key,
                    enabled=True,
                    log=lambda m: self._log_job(job, m),
                )
                hub_status = "Đã import cookie" if hub_ok else f"Lỗi Hub: {hub_info[:50]}"
            status = "Thành công" if result.get("redeemed") else "Thành công (chưa quy đổi mã)"
            ip_label = self._format_ip_label(ovpn_name=ovpn_name, vpn_ip=vpn_ip)
            self.writer.append(final_alias, result["invite"], status, job.email, ip=ip_label, hub_status=hub_status)
            append_created(cfg, job.email, final_alias, result["invite"])
            remove_used(cfg, job.email)
            remove_redeemed(cfg, job.email)
            with self._counter_lock:
                self.ok += 1
                self._ok_timestamps.append(time.monotonic())
                low_m = job.email.lower()
                self._gmail_ok_counts[low_m] = self._gmail_ok_counts.get(low_m, 0) + 1
                self._gmail_session_ok[low_m] = self._gmail_session_ok.get(low_m, 0) + 1
                self._gmail_last_ok[low_m] = time.strftime("%d/%m %H:%M")
            self._log_job(job, f"HOÀN TẤT - email thay the: {final_alias} (gmail {job.email} da xoa khoi Meta, dung lai duoc)")
            return ("ok", None, "")
        except (OtpGmailFatalError, Gmail94FatalError, ShopMailMMOFatalError, OtpAptmFatalError, OtpCodeSmsFatalError) as exc:
            last_message = str(exc)
            self._log_job(job, f"LỖI API MAIL: {last_message}")
            self.stop.set()
        except Exception as exc:
            if self.force_stop_event.is_set():
                self._log_job(job, "đã dừng ngay theo yêu cầu")
                return ("stopped", None, "Đã dừng ngay")
            message = str(exc).splitlines()[0][:180] if str(exc) else exc.__class__.__name__
            last_message = message
            self._log_job(job, f"LỖI (lần {job.attempt}/3): {message}")
            rescued = False
            if isinstance(exc, RescuableGateError):
                rescued = self._try_rescue_gmail(job, context, exc)
                if rescued:
                    last_message = f"Đã gỡ Gmail khỏi acc lỗi ({exc.gate}) - có thể chạy lại"
            if (not rescued) and cfg.screenshots_on_error and context is not None:
                for index, tab in enumerate(list(context.pages), start=1):
                    shot = save_shot(tab, cfg, f"{job.email}_a{job.attempt}_p{index}")
                    if shot:
                        self._log_job(job, f"ảnh lỗi: {shot}")
            if job.attempt < 3 and (rescued or self._retryable(message)) and not self.stop.is_set():
                self._log_job(job, "chuyển sang đợt VPN tiếp theo (IP khác) để thử lại")
                return ("retry", Job(job.index, job.total, job.email, attempt=job.attempt + 1), last_message)
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass

        self.writer.append(job.email, "", f"Lỗi: {last_message}", job.email)
        if job.email.lower() in self.otpcodesms_accounts and self._is_otpgmail_dead(last_message):
            if archive_dead_otpcodesms(self.cfg, job.email, last_message):
                self._log_job(job, "đã loại mail OtpCodeSMS hết hạn/hủy khỏi pool -> otpcodesms_expired.txt")
        elif job.email.lower() in self.otpaptm_accounts and self._is_otpgmail_dead(last_message):
            if archive_dead_otpaptm(self.cfg, job.email, last_message):
                self._log_job(job, "đã loại mail OtpAPTM hết hạn/hủy khỏi pool -> otpaptm_expired.txt")
        elif job.email.lower() in self.shopmailmmo_accounts and self._is_otpgmail_dead(last_message):
            if archive_dead_shopmailmmo(self.cfg, job.email, last_message):
                self._log_job(job, "đã loại mail ShopMailMMO hết hạn/hủy khỏi pool -> shopmailmmo_expired.txt")
        elif job.email.lower() in self.gmail94_accounts and self._is_otpgmail_dead(last_message):
            if archive_dead_gmail94(self.cfg, job.email, last_message):
                self._log_job(job, "đã loại mail Gmail94 hết hạn/hủy khỏi pool -> gmail94_expired.txt")
        elif job.email.lower() in self.otpgmail_accounts and self._is_otpgmail_dead(last_message):
            if archive_dead_otpgmail(self.cfg, job.email, last_message):
                self._log_job(job, "đã loại mail OtpGmail hết hạn/khóa khỏi pool -> otpgmail_expired.txt")
        with self._counter_lock:
            self.fail += 1
        return ("fail", None, last_message)

    RETRYABLE = (
        "do tuoi",
        "nguoi that",
        "danh sach cho",
        "chan vung",
        "khong the tao tai khoan",
        "khong qua buoc tiep theo",
        "khong hien o nhap ma",
        "khong mo duoc",
        "cắt cụt",
        "cat cut",
        "err_connection",
        "err_timed_out",
        "err_network",
        "target page",
        "has been closed",
        "Locator",
        "Timeout",
    )

    @staticmethod
    def _is_permanent_dead(message: str) -> bool:
        """Loi khoa vinh vien (checkpoint/2FA/welcome bounce) -> tu loai Hotmail khoi pool."""
        text = (message or "").lower()
        return any(
            m in text
            for m in (
                "xac nhan nguoi that",
                "da bat 2fa",
                "ung dung xac thuc",
                "màn chào mừng",
            )
        )

    @classmethod
    def _is_otpgmail_dead(cls, message: str) -> bool:
        """Don OtpGmail da het han/huy/khoa/het cua so mien phi -> loai khoi gmail_otpgmail.txt.
        KHONG loai don 24h con song chi vi 1 lan captcha/welcome_bounce do IP."""
        text = (message or "").lower()
        return any(
            m in text
            for m in (
                "da bat 2fa",
                "ung dung xac thuc",
                "không nhận thêm mã",
                "đã bị hủy/hoàn tiền",
                "đã tự hủy đơn",
                "hết cửa sổ nhận mã miễn phí",
                "đã hết hạn",
                "email_banned",
                "activation_gone",
                "hard_expired",
                "max_codes",
            )
        )

    @staticmethod
    def _is_rate_limited(message: str) -> bool:
        """Loi gioi han tan suat tam thoi -> nghi backoff 5 phut thay vi loai vinh vien."""
        text = (message or "").lower()
        return any(
            m in text
            for m in (
                "gioi han tan suat",
                "giới hạn tần suất",
                "tu choi gui ma",
                "từ chối gửi mã",
                "khong gui lai ma",
                "không gửi lại mã",
                "rate_limited",
                "429",
            )
        )

    @staticmethod
    def _is_non_reusable(message: str) -> bool:
        """Loi vinh vien gan lien voi chinh email do (loai khoi vong lap ngay).
        KHONG loai vinh vien chi vi 1 lan captcha / welcome_bounce (loi do IP, cho nghi roi quay lai dung IP khac)."""
        text = (message or "").lower()
        markers = (
            "xac nhan do tuoi",
            "da bat 2fa",
            "ung dung xac thuc",
            "chua xoa duoc",
            "bi tu choi",
            "bị từ chối",
            "bỏ qua: gmail",
            "không nhận thêm mã",
            "đã bị hủy/hoàn tiền",
            "đã tự hủy đơn",
            "hết cửa sổ nhận mã miễn phí",
            "đã hết hạn",
            "email_banned",
            "activation_gone",
            "hard_expired",
        )
        return any(m in text for m in markers)

    def _retryable(self, message: str) -> bool:
        text = message.lower()
        if (
            "bi tu choi" in text
            or "bị từ chối" in text
            or "khong gui lai ma" in text
            or "khong go duoc chu" in text
            or "da bat 2fa" in text
            or "ung dung xac thuc" in text
            or "đã tự hủy đơn" in text
            or "đã bị hủy" in text
            or "không nhận thêm mã" in text
            or "hết cửa sổ nhận mã miễn phí" in text
            or "đã hết hạn" in text
        ):
            return False
        if "xac nhan do tuoi" in text or "xac nhan nguoi that" in text:
            return False
        return any(key in text for key in (k.lower() for k in self.RETRYABLE))

    def _ensure_vpn(self, session: BrowserSession, force_rotate: bool) -> tuple[str, str]:
        assert self.vpn is not None
        rotate_every = max(1, int(self.cfg.vpn_rotate_every))
        need_rotate = force_rotate or (not self.vpn.is_alive()) or (self._vpn_uses >= rotate_every)
        if need_rotate:
            session.close()
            ovpn_name, ip = self.vpn.rotate()
            self._vpn_uses = 0
            self.mailbox.reset_session()
            session.start()
            return ovpn_name, ip
        if not session.is_running:
            session.start()
        return os.path.basename(self.vpn.current_file), self.vpn.current_ip

    def _process(self, job: Job, wid: int, session: BrowserSession) -> tuple[bool, str]:
        cfg = self.cfg
        last_message = ""
        tried_wg: set[str] = set()
        for attempt in range(1, 4):
            alias = random_alias(cfg.mail_domain)
            context = None
            page = None
            wg_tunnel: WireGuardTunnel | None = None
            wg_reusable = False
            wg_gate_hit = False
            wg_age_gate = False
            wg_succeeded = False
            active_proxy = ""
            ovpn_name = ""
            vpn_ip = ""
            try:
                if self.wg_pool is not None:
                    session.ensure_started()
                    wg_tunnel = self.wg_pool.acquire(exclude=tried_wg)
                    tried_wg.add(wg_tunnel.conf_path)
                    active_proxy = wg_tunnel.proxy_url
                    ovpn_name = wg_tunnel.name
                    vpn_ip = wg_tunnel.exit_ip
                    context = session.new_context(active_proxy, block_media=bool(cfg.block_media))
                    net_label = f"WG {ovpn_name} ({vpn_ip})"
                elif self.vpn is not None:
                    ovpn_name, vpn_ip = self._ensure_vpn(session, force_rotate=(attempt > 1))
                    context = session.new_context("", block_media=bool(cfg.block_media))
                    net_label = f"VPN {ovpn_name} ({vpn_ip or 'connected'})"
                else:
                    session.ensure_started()
                    active_proxy = self._pick_proxy()
                    context = session.new_context(active_proxy, block_media=bool(cfg.block_media))
                    px_lbl = self._format_ip_label(proxy_raw=active_proxy) if active_proxy else "may"
                    net_label = f"proxy {px_lbl}"
                job_otp_mode = self._email_otp_mode(job.email)
                otp_tag = {
                    "direct": "aptm",
                    "otpcodesms": "OtpCodeSMS API",
                    "otpaptm": "OtpAPTM iCloud",
                    "shopmailmmo": "ShopMailMMO API",
                    "otpgmail": "OtpGmail API",
                    "gmail94": "Gmail94 API",
                }.get(job_otp_mode, job_otp_mode)
                self._log_job(job, f"bắt đầu (alias {alias}, OTP: {otp_tag}, {net_label})")

                def _resolve_ref() -> str:
                    if cfg.auto_invite:
                        picked = self.writer.last_invite_code()
                        if picked:
                            self._log_job(job, f"Auto Mời -> lấy mã từ dòng trên: {picked}")
                            return picked
                    return (cfg.referral_code or "").strip().upper()

                result = muse_signup(
                    context,
                    cfg,
                    self.mailbox,
                    self.mailbox_lock,
                    job.email,
                    lambda m: self._log_job(job, m),
                    otp_mode=job_otp_mode,
                    referral_resolver=_resolve_ref,
                    proxy_url=active_proxy,
                    stop_event=self.force_stop_event,
                )
                page = result["page"]
                pre_cookies = snapshot_context_cookies(context) if (cfg.export_noise or cfg.hub_auto_import) else []
                self._log_job(job, f"mã mời {result['invite']} -> chuyển sang Meta")
                try:
                    final_alias = meta_swap_email(context, cfg, self.mailbox, job.email, alias, lambda m: self._log_job(job, m)) or alias
                except Exception as swap_exc:
                    self._log_job(job, f"! đổi email Meta lỗi lần 1 ({str(swap_exc)[:100]}) -> thử lại trong cùng phiên")
                    final_alias = meta_swap_email(context, cfg, self.mailbox, job.email, alias, lambda m: self._log_job(job, m)) or alias
                hub_status = ""
                rec = None
                if cfg.export_noise or cfg.hub_auto_import:
                    rec = export_from_context(
                        context,
                        json_path=cfg.abs(cfg.noise_accounts_json),
                        txt_path=cfg.abs(cfg.noise_cookies_txt),
                        label=final_alias,
                        invite=result["invite"],
                        gmail=job.email,
                        proxy_raw=("" if wg_tunnel is not None else active_proxy),
                        warmup_vm=bool(cfg.noise_warmup_vm or cfg.hub_auto_import),
                        fallback_cookies=pre_cookies,
                        log=lambda m: self._log_job(job, m),
                        async_warmup=(not bool(cfg.hub_auto_import)),
                        ensure_vml=bool(cfg.hub_auto_import),
                    )
                if cfg.hub_auto_import and rec is not None:
                    hub_ok, hub_info = import_account_to_hub(
                        rec,
                        hub_url=cfg.hub_url,
                        api_key=cfg.hub_api_key,
                        enabled=True,
                        log=lambda m: self._log_job(job, m),
                    )
                    hub_status = "Đã import cookie" if hub_ok else f"Lỗi Hub: {hub_info[:50]}"
                status = "Thành công" if result.get("redeemed") else "Thành công (chưa quy đổi mã)"
                ip_label = self._format_ip_label(ovpn_name=ovpn_name, vpn_ip=vpn_ip, proxy_raw=active_proxy)
                self.writer.append(final_alias, result["invite"], status, job.email, ip=ip_label, hub_status=hub_status)
                append_created(cfg, job.email, final_alias, result["invite"])
                remove_used(cfg, job.email)
                remove_redeemed(cfg, job.email)
                if self.vpn is not None:
                    self._vpn_uses += 1
                with self._counter_lock:
                    self.ok += 1
                    self._ok_timestamps.append(time.monotonic())
                    low_m = job.email.lower()
                    self._gmail_ok_counts[low_m] = self._gmail_ok_counts.get(low_m, 0) + 1
                    self._gmail_session_ok[low_m] = self._gmail_session_ok.get(low_m, 0) + 1
                    self._gmail_last_ok[low_m] = time.strftime("%d/%m %H:%M")
                wg_reusable = True
                wg_succeeded = True
                self._log_job(job, f"HOÀN TẤT - email thay the: {final_alias} (gmail {job.email} da xoa khoi Meta, dung lai duoc)")
                return (True, "")
            except VPNAuthError as exc:
                last_message = str(exc)
                self._log_job(job, f"LỖI VPN AUTH: {last_message}")
                self.stop.set()
                break
            except (OtpGmailFatalError, Gmail94FatalError, ShopMailMMOFatalError, OtpAptmFatalError, OtpCodeSmsFatalError) as exc:
                last_message = str(exc)
                self._log_job(job, f"LỖI API MAIL: {last_message}")
                self.stop.set()
                break
            except Exception as exc:
                if self.force_stop_event.is_set():
                    self._log_job(job, "đã dừng ngay theo yêu cầu")
                    return (False, "Đã dừng ngay")
                message = str(exc).splitlines()[0][:180] if str(exc) else exc.__class__.__name__
                last_message = message
                low_msg = message.lower()
                is_net_err = isinstance(exc, (WGError, VPNError)) or any(
                    k in low_msg
                    for k in (
                        "err_timed_out",
                        "err_connection",
                        "err_empty_response",
                        "err_network",
                        "err_proxy",
                        "err_tunnel",
                        "khong mo duoc",
                        "wireguard",
                    )
                )
                # Giu nguyen tunnel WireGuard dang song neu loi chi do Muse/OTP/UI (tranh dong/mo lien tuc vuot han muc 180s UDP ProtonVPN)
                wg_reusable = not is_net_err and not getattr(exc, "force_new_ip", False)
                wg_age_gate = ("xac nhan do tuoi" in low_msg) or (
                    isinstance(exc, RescuableGateError) and exc.gate == "age_gate"
                )
                wg_gate_hit = (
                    ("xac nhan nguoi that" in low_msg)
                    or wg_age_gate
                    or ("danh sach cho" in low_msg)
                    or ("khong the tao tai khoan" in low_msg)
                )
                self._log_job(job, f"LỖI (lần {attempt}/3): {message}")
                rescued = False
                if isinstance(exc, RescuableGateError):
                    rescued = self._try_rescue_gmail(job, context, exc)
                    if rescued:
                        last_message = f"Đã gỡ Gmail khỏi acc lỗi ({exc.gate}) - có thể chạy lại"
                if (not rescued) and cfg.screenshots_on_error and context is not None:
                    for index, tab in enumerate(list(context.pages), start=1):
                        shot = save_shot(tab, cfg, f"{job.email}_a{attempt}_p{index}")
                        if shot:
                            self._log_job(job, f"ảnh lỗi: {shot}")
                can_rotate_ip = (
                    (self.wg_pool is not None and len(self.wg_pool.files) > 1)
                    or (self.vpn is not None)
                    or (len(self.proxies) > 1)
                    or self._has_dynamic_proxies
                )
                is_checkpoint = isinstance(exc, RescuableGateError) and exc.gate == "checkpoint"
                should_retry = rescued or isinstance(exc, (VPNError, WGError)) or (
                    self._retryable(message) and (can_rotate_ip or not is_checkpoint)
                )
                if attempt < 3 and should_retry and not self.stop.is_set():
                    retry_label = (
                        "file .conf WG khác"
                        if self.wg_pool is not None
                        else ("file .ovpn khác" if self.vpn is not None else ("proxy khác" if self.proxies else "lượt mới"))
                    )
                    self._log_job(job, f"thử lại với {retry_label}")
                else:
                    break
            finally:
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        pass
                if wg_tunnel is not None and self.wg_pool is not None:
                    self.wg_pool.release(
                        wg_tunnel,
                        reusable=wg_reusable,
                        gate_hit=wg_gate_hit,
                        age_gate=wg_age_gate,
                        succeeded=wg_succeeded,
                    )
        # het luot -> ghi loi va ep doi IP VPN cho tai khoan ke tiep (tranh ket mai 1 IP loi)
        if self.vpn is not None:
            self._vpn_uses = max(self._vpn_uses + 1, int(self.cfg.vpn_rotate_every))
        self.writer.append(job.email, "", f"Lỗi: {last_message}", job.email)
        if job.email.lower() in self.otpcodesms_accounts and self._is_otpgmail_dead(last_message):
            if archive_dead_otpcodesms(self.cfg, job.email, last_message):
                self._log_job(job, "đã loại mail OtpCodeSMS hết hạn/hủy khỏi pool -> otpcodesms_expired.txt")
        elif job.email.lower() in self.otpaptm_accounts and self._is_otpgmail_dead(last_message):
            if archive_dead_otpaptm(self.cfg, job.email, last_message):
                self._log_job(job, "đã loại mail OtpAPTM hết hạn/hủy khỏi pool -> otpaptm_expired.txt")
        elif job.email.lower() in self.shopmailmmo_accounts and self._is_otpgmail_dead(last_message):
            if archive_dead_shopmailmmo(self.cfg, job.email, last_message):
                self._log_job(job, "đã loại mail ShopMailMMO hết hạn/hủy khỏi pool -> shopmailmmo_expired.txt")
        elif job.email.lower() in self.gmail94_accounts and self._is_otpgmail_dead(last_message):
            if archive_dead_gmail94(self.cfg, job.email, last_message):
                self._log_job(job, "đã loại mail Gmail94 hết hạn/hủy khỏi pool -> gmail94_expired.txt")
        elif job.email.lower() in self.otpgmail_accounts and self._is_otpgmail_dead(last_message):
            if archive_dead_otpgmail(self.cfg, job.email, last_message):
                self._log_job(job, "đã loại mail OtpGmail hết hạn/khóa khỏi pool -> otpgmail_expired.txt")
        with self._counter_lock:
            self.fail += 1
        if self.stop.is_set():
            self.log("Đã dừng theo yêu cầu")
        return (False, last_message)
