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
    append_otpgmail_accounts,
    archive_dead_gmail94,
    archive_dead_otpgmail,
    archive_dead_otpaptm,
    archive_dead_otpcodesms,
    archive_dead_shopmailmmo,
    load_all_gmail_entries,
    read_created_counts,
    read_created_stats,
    read_gmail94_accounts,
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
)
from flows import FlowError, RescuableGateError, meta_swap_email, muse_signup, save_shot
from gmail94 import Gmail94FatalError, Gmail94Mailbox
from gmail_pool import GmailPoolScheduler
from mailbox import Mailbox, RoutedMailbox, random_alias
from noise_export import export_from_context, import_account_to_hub, snapshot_context_cookies
from otpgmail import OtpGmailFatalError, OtpGmailMailbox
from otpaptm import OtpAptmFatalError, OtpAptmMailbox
from otpcodesms import OtpCodeSmsFatalError, OtpCodeSmsMailbox
from refill_providers import active_refill_provider, try_refill_provider
from sheet import SheetWriter
from shopmailmmo import ShopMailMMOFatalError, ShopMailMMOMailbox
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
        return active_refill_provider(self)

    def _can_auto_refill_otpgmail(self) -> bool:
        return bool(self._active_refill_provider())

    def _try_auto_refill_otpgmail(self, need_count: int = 0, exact_count: bool = False) -> list[str]:
        """Thue bu mail OtpCodeSMS / OtpAPTM / ShopMailMMO / Gmail94 / OtpGmail qua refill_providers."""
        return try_refill_provider(self, need_count=need_count, exact_count=exact_count)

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
        """Lap vong pool Gmail theo chu ky 4/5 acc/dot -> ngu 6h -> tu dong day (uy quyen cho GmailPoolScheduler)."""
        cfg = self.cfg

        def _on_disk_wake(addr: str, src: str) -> None:
            self.email_sources[addr] = src
            self.mailbox.email_sources[addr] = src
            with self._counter_lock:
                self._refilled_emails.append((addr, src))

        def _get_total_ok(addr: str, fallback: int) -> int:
            with self._counter_lock:
                return self._gmail_ok_counts.get(addr, fallback)

        scheduler = GmailPoolScheduler(
            cfg,
            pool,
            workers=workers,
            target_live=self._target_live_mails(workers),
            t1_rest_sec=self.SQUEEZE_T1_REST_SEC,
            t2_rest_sec=self.SQUEEZE_T2_REST_SEC,
            t3_rest_sec=self.SQUEEZE_T3_REST_SEC,
            t3_repeat_rest_sec=self.SQUEEZE_T3_REPEAT_REST_SEC,
            wake_window_sec=self.REFILL_WAKE_WINDOW_SEC,
            max_ok_per_wave_fn=self._max_ok_per_wave,
            log_fn=self.log,
            is_non_reusable_fn=self._is_non_reusable,
            is_dead_fn=self._is_otpgmail_dead,
            is_rate_limited_fn=self._is_rate_limited,
            archive_dead_fn=self._archive_spent_rental,
            get_total_ok_fn=_get_total_ok,
            can_refill_fn=self._can_auto_refill_otpgmail,
            get_refill_next_try_fn=lambda: self._refill_next_try_at,
            on_disk_wake_fn=_on_disk_wake,
        )
        scheduler.init_from_disk()

        def worker(wid: int) -> None:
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
                    scheduler.maybe_check_disk_wake()
                    decision = scheduler.acquire_next(self.ok, target_ok)
                    if decision.action == "done":
                        return
                    if decision.action == "refill":
                        new_mails: list[str] = []
                        try:
                            new_mails = self._try_auto_refill_otpgmail(need_count=decision.refill_qty, exact_count=True)
                        finally:
                            should_exit = scheduler.finish_refill(new_mails)
                        if new_mails:
                            continue
                        if should_exit:
                            return
                        time.sleep(2.0)
                        continue
                    if decision.action == "wait":
                        time.sleep(max(0.2, min(decision.wait_sec, 1.0)))
                        continue

                    picked_job = Job(decision.job_seq, target_ok, decision.email)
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
                            scheduler.release_on_restart_error(picked_job.email)
                            time.sleep(5.0)
                            continue

                    ok, last_msg = self._process(picked_job, wid, session)
                    jobs_since_restart += 1
                    should_stop = scheduler.record_result(
                        picked_job.email,
                        ok,
                        last_msg,
                        force_stopped=self.force_stop_event.is_set(),
                    )
                    if should_stop:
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
        if not scheduler.active_pool and self.ok < target_ok and not self.stop.is_set():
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
