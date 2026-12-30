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
    archive_dead_gmail94,
    archive_dead_otpcodesms,
    archive_dead_shopmailmmo,
    load_all_gmail_entries,
    read_created_24h_timestamps,
    read_created_counts,
    read_created_stats,
    read_gmail94_accounts,
    read_gmails,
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
from otpcodesms import OtpCodeSmsFatalError, OtpCodeSmsMailbox
from refill_providers import active_refill_provider, try_refill_provider
from sheet import SheetWriter
from shopmailmmo import ShopMailMMOFatalError, ShopMailMMOMailbox
from vpn_lease import HubVpnLeaseClient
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
    SQUEEZE_MAX_OK_PER_WAVE = 4          # Mac dinh 4 acc/dot -> ngu 6h (doi 4/5/6 trong tab Cai Dat)
    SQUEEZE_MAX_OK_PER_24H = 6           # Tran cung Meta ~6 acc/24h (acc #7 dinh checkpoint 98% & cach ly oan IP)
    SQUEEZE_T3_REST_5H_SEC = 18000.0     # Mode 6 acc/gmail: ngu 5h roi chay tiep dot moi

    def _max_ok_per_wave(self) -> int:
        try:
            val = int(getattr(self.cfg, "squeeze_max_ok_per_wave", self.SQUEEZE_MAX_OK_PER_WAVE) or self.SQUEEZE_MAX_OK_PER_WAVE)
        except Exception:
            val = self.SQUEEZE_MAX_OK_PER_WAVE
        return val if val in (4, 5, 6) else 4

    def _t3_rest_sec(self) -> float:
        return self.SQUEEZE_T3_REST_5H_SEC if self._max_ok_per_wave() == 6 else self.SQUEEZE_T3_REST_SEC

    def _t3_repeat_rest_sec(self) -> float:
        return self.SQUEEZE_T3_REST_5H_SEC if self._max_ok_per_wave() == 6 else self.SQUEEZE_T3_REPEAT_REST_SEC

    def _max_ok_per_24h(self) -> int:
        try:
            raw = getattr(self.cfg, "squeeze_max_ok_per_24h", self.SQUEEZE_MAX_OK_PER_24H)
            val = int(self.SQUEEZE_MAX_OK_PER_24H if raw is None else raw)
        except Exception:
            val = self.SQUEEZE_MAX_OK_PER_24H
        return 0 if val <= 0 else max(1, min(val, 50))

    def _effective_max_ok_per_24h(self) -> int:
        # Mode "6 acc/gmail roi nghi 5h" phai tam bo chan dong so 6/24h de mail thuc su ngu 5h roi chay tiep.
        return 0 if self._max_ok_per_wave() == 6 else self._max_ok_per_24h()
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
        self._worker_activity: dict[int, dict] = {}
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
        self.gmail94_accounts = read_gmail94_accounts(cfg)
        self.gmail94_mb: Gmail94Mailbox | None = (
            Gmail94Mailbox(
                api_key=cfg.gmail94_api_key,
                base=cfg.gmail94_api_base,
                accounts=self.gmail94_accounts,
                poll=max(min(float(cfg.mail_poll_seconds or 2.5), 2.5), 2.0),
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
                poll=max(min(float(cfg.mail_poll_seconds or 2.5), 2.5), 2.0),
                timeout=cfg.mail_timeout_seconds,
            )
            if (self.shopmailmmo_accounts or self.otp_mode == "shopmailmmo" or (cfg.shopmailmmo_api_key or "").strip())
            else None
        )
        self.otpcodesms_accounts = read_otpcodesms_accounts(cfg)
        self.otpcodesms_mb: OtpCodeSmsMailbox | None = (
            OtpCodeSmsMailbox(
                api_key=cfg.otpcodesms_api_key,
                base=cfg.otpcodesms_api_base,
                accounts=self.otpcodesms_accounts,
                poll=max(min(float(cfg.mail_poll_seconds or 2.5), 2.5), 2.0),
                timeout=cfg.mail_timeout_seconds,
            )
            if (self.otpcodesms_accounts or self.otp_mode == "otpcodesms" or (cfg.otpcodesms_api_key or "").strip())
            else None
        )
        self.mailbox = RoutedMailbox(
            self.direct_mb,
            gmail94=self.gmail94_mb,
            shopmailmmo=self.shopmailmmo_mb,
            otpcodesms=self.otpcodesms_mb,
            mode=self.otp_mode,
            mail_domain=cfg.mail_domain,
            email_sources=self.email_sources,
        )
        self.mailbox.set_abort_event(self.force_stop_event)
        self.mailbox_lock = threading.Lock()
        self.writer = SheetWriter(cfg, log)
        self.proxies = cfg.proxies()
        self.proxy_lock = threading.Lock()
        self._proxy_cursor = 0
        self.wg_pool: WireGuardPool | None = None
        if cfg.wg_enabled:
            lease_client = None
            vpn_db_url = (getattr(cfg, "vpn_db_url", "") or "https://db.aptm.io.vn").strip()
            vpn_db_key = (getattr(cfg, "vpn_db_api_key", "") or "shopee_secret_2026").strip()
            vpn_hub_url = (getattr(cfg, "vpn_hub_url", "") or "https://hub.aptm.io.vn").strip()
            vpn_hub_key = (getattr(cfg, "vpn_hub_api_key", "") or "").strip()
            if getattr(cfg, "wg_hub_lease", True) and ((vpn_db_url and vpn_db_key) or vpn_hub_url or ((cfg.hub_url or "").strip() and (cfg.hub_api_key or "").strip())):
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
                    fallback_hub_url=vpn_hub_url,
                    fallback_hub_api_key=vpn_hub_key,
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
                tunnel_cooldown_sec=float(getattr(cfg, "wg_tunnel_cooldown_seconds", WireGuardPool.DEFAULT_TUNNEL_COOLDOWN_SECONDS)),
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
        self._gmail_ok_ts_24h: dict[str, list[float]] = read_created_24h_timestamps(cfg)
        self._gmail_last_ok: dict[str, str] = _init_last_ok
        self._gmail_rented_at: dict[str, int] = read_rental_timestamps(cfg)
        self._gmail_session_ok: dict[str, int] = {}
        self._gmail_last_wg: dict[str, str] = {}
        self._refilled_emails: list[tuple[str, str]] = []
        self._refill_lock = threading.Lock()
        self._refilled_count = 0
        self._refill_consec_err = 0
        self._refill_next_try_at = 0.0
        self._refill_vpn_warn_ts = 0.0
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

    def _mark_worker_active(
        self,
        wid: int,
        email: str,
        session: BrowserSession,
        wg_name: str = "",
        wg_tunnel: WireGuardTunnel | None = None,
    ) -> None:
        now_m = time.monotonic()
        with self._sessions_lock:
            self._worker_activity[wid] = {
                "active": True,
                "email": email,
                "session": session,
                "wg_name": wg_name,
                "wg_tunnel": wg_tunnel,
                "started_at": now_m,
                "last_log_at": now_m,
                "killed": False,
                "kill_reason": "",
            }

    def _touch_worker_activity(self, wid: int) -> None:
        with self._sessions_lock:
            info = self._worker_activity.get(wid)
            if info and info.get("active"):
                info["last_log_at"] = time.monotonic()

    def _peek_worker_killed(self, wid: int) -> tuple[bool, str]:
        with self._sessions_lock:
            info = self._worker_activity.get(wid)
            if info and info.get("killed"):
                return True, str(info.get("kill_reason") or "Watchdog: Chrome/Playwright bị treo")
            return False, ""

    def _clear_worker_active(self, wid: int) -> None:
        with self._sessions_lock:
            info = self._worker_activity.get(wid)
            if info is not None:
                info["active"] = False
                info["wg_tunnel"] = None

    def _start_worker_watchdog(self, stop_wd: threading.Event) -> threading.Thread:
        """Giam sat luong worker: neu Chrome/Playwright treo im qua lau -> force_kill + ngat tunnel de giai phong luong & slot VPN."""
        idle_limit = max(300.0, float(self.cfg.mail_timeout_seconds or 120) + 150.0)
        hard_limit = max(720.0, idle_limit * 2.2)

        def _loop() -> None:
            while not stop_wd.wait(15.0):
                if self.force_stop_event.is_set():
                    return
                now_m = time.monotonic()
                victims: list[tuple[int, str, str, BrowserSession, WireGuardTunnel | None, float, float]] = []
                with self._sessions_lock:
                    for wid, info in self._worker_activity.items():
                        if not info.get("active") or info.get("killed"):
                            continue
                        idle_s = now_m - float(info.get("last_log_at") or now_m)
                        wall_s = now_m - float(info.get("started_at") or now_m)
                        if idle_s >= idle_limit or wall_s >= hard_limit:
                            info["killed"] = True
                            info["kill_reason"] = (
                                f"Watchdog: Chrome/Playwright bị treo (im lặng {int(idle_s)}s / tổng {int(wall_s)}s) "
                                "-> đã buộc tắt Chrome để giải phóng luồng & VPN"
                            )
                            sess = info.get("session")
                            wg_t = info.get("wg_tunnel")
                            if sess is not None:
                                victims.append(
                                    (
                                        wid,
                                        str(info.get("email") or ""),
                                        str(info.get("wg_name") or ""),
                                        sess,
                                        wg_t,
                                        idle_s,
                                        wall_s,
                                    )
                                )
                for wid, em, wg_nm, sess, wg_t, idle_s, wall_s in victims:
                    vpn_tag = f", VPN: {wg_nm}" if wg_nm else ""
                    self.log(
                        f"[WATCHDOG] [W{wid}] Treo không phản hồi {int(idle_s)}s (tổng {int(wall_s)}s) "
                        f"trên {em}{vpn_tag} -> buộc tắt Chrome & ngắt tunnel để giải phóng luồng & slot VPN!"
                    )
                    try:
                        sess.force_kill()
                    except Exception:
                        pass
                    if wg_t is not None:
                        try:
                            wg_t.stop()
                        except Exception:
                            pass

        t = threading.Thread(target=_loop, name="WorkerWatchdog", daemon=True)
        t.start()
        return t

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

    def cleanup(self) -> None:
        if self.wg_pool is not None:
            try:
                self.wg_pool.close_all()
                self.log("WG: đã đóng tất cả tunnel wireproxy (IP máy giữ nguyên).")
            except Exception:
                pass

    # ------------------------------------------------------------ helpers
    def _pick_proxy(self) -> str:
        if not self.proxies:
            return ""
        with self.proxy_lock:
            raw = self.proxies[self._proxy_cursor % len(self.proxies)]
            self._proxy_cursor += 1
        return raw

    def _log_job(self, job: Job, message: str) -> None:
        self.log(f"[{job.index}/{job.total}] {job.email} :: {message}")

    def _email_otp_mode(self, email: str) -> str:
        return self.mailbox.resolve_mode(email)

    def _is_rental_email(self, email: str) -> bool:
        low = (email or "").strip().lower()
        src = self.email_sources.get(low, "")
        return (
            src in ("otpcodesms", "shopmailmmo", "gmail94")
            or low in self.otpcodesms_accounts
            or low in self.shopmailmmo_accounts
            or low in self.gmail94_accounts
        )

    def _gmail_24h_ok_count(self, email: str) -> int:
        low = (email or "").strip().lower()
        cutoff = time.time() - 86400.0
        with self._counter_lock:
            tss = [t for t in self._gmail_ok_ts_24h.get(low, []) if t >= cutoff]
            if tss:
                self._gmail_ok_ts_24h[low] = tss
            else:
                self._gmail_ok_ts_24h.pop(low, None)
            return len(tss)

    def _on_wg_banned(self, conf_name: str, reason: str) -> None:
        if remove_selected_wg_file(self.cfg, conf_name):
            self.log(f"WG: đã tự bỏ tích {conf_name} khỏi config.json ({reason} / 0 OK) để lần sau không chọn lại")

    def _archive_spent_rental(self, email: str, reason: str) -> None:
        """Tu dong day mail thue (OtpCodeSMS / ShopMailMMO / Gmail94) da het han sang file *_expired.txt."""
        low = (email or "").strip().lower()
        try:
            if low in self.otpcodesms_accounts:
                archive_dead_otpcodesms(self.cfg, low, reason)
            elif low in self.shopmailmmo_accounts:
                archive_dead_shopmailmmo(self.cfg, low, reason)
            elif low in self.gmail94_accounts:
                archive_dead_gmail94(self.cfg, low, reason)
        except Exception:
            pass

    def _active_refill_provider(self) -> str:
        """Tra ve nguon tu thue bu dang bat ('otpcodesms' | 'shopmailmmo' | 'gmail94' | '')."""
        return active_refill_provider(self)

    def _can_auto_refill_otpgmail(self) -> bool:
        return bool(self._active_refill_provider())

    def check_vpn_ready_for_refill(self) -> tuple[bool, str]:
        """Chan tu thue bu mail moi khi WireGuard/Hub dang loi de tranh ton tien & orderTimeout."""
        if self.wg_pool is None:
            return True, ""
        return self.wg_pool.refill_health_status()

    def _try_auto_refill_otpgmail(self, need_count: int = 0, exact_count: bool = False) -> list[str]:
        """Thue bu mail OtpCodeSMS / ShopMailMMO / Gmail94 qua refill_providers."""
        return try_refill_provider(self, need_count=need_count, exact_count=exact_count)

    @staticmethod
    def _format_ip_label(ovpn_name: str = "", vpn_ip: str = "", proxy_raw: str = "") -> str:
        """Tao chuoi IP gon (khong lo user/pass proxy) de luu vao cot G Google Sheet khi reg thanh cong."""
        if ovpn_name or vpn_ip:
            if ovpn_name and vpn_ip:
                return f"{ovpn_name} ({vpn_ip})"
            return vpn_ip or ovpn_name
        if proxy_raw:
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
            pacing_txt = f"1 acc/VPN, nghỉ {int(round(self.wg_pool.tunnel_cooldown_sec))}s/VPN, xoay sau {self.wg_pool.MAX_TUNNEL_USES} lượt"
            wg_cap_txt = (
                f"{workers} luồng xếp hàng qua {acc_txt}"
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
                f"{wg_cap_txt}, {pacing_txt}, ngẫu nhiên={'bật' if cfg.wg_shuffle else 'tắt'}{hub_vpn_txt})"
            )
        if self.wg_pool is None and self.proxies:
            self.log(f"Chế độ Proxy xoay vòng: {len(self.proxies)} proxy — {workers} luồng (mỗi lượt 1 proxy riêng)")
        n_direct = sum(1 for m in pool if self._email_otp_mode(m) == "direct")
        n_cs = sum(1 for m in pool if self._email_otp_mode(m) == "otpcodesms")
        n_smm = sum(1 for m in pool if self._email_otp_mode(m) == "shopmailmmo")
        n_g94 = sum(1 for m in pool if self._email_otp_mode(m) == "gmail94")
        parts: list[str] = []
        if n_direct:
            parts.append(f"{n_direct} mail thật -> {cfg.mail_admin}")
        if n_cs:
            parts.append(f"{n_cs} OtpCodeSMS -> API")
        if n_smm:
            parts.append(f"{n_smm} ShopMailMMO -> API v2")
        if n_g94:
            parts.append(f"{n_g94} Gmail94 -> API")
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
        else:
            self.log(f"Bắt đầu: {total} tài khoản ({order_txt}), {workers} luồng")
        if workers > 1:
            self.log(f"Chạy {workers} luồng song song - OTP lọc theo đúng gmail/alias của từng acc")

        try:
            if loop_mode:
                self._run_loop_proxy(pool, total, workers)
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
                if (self.wg_pool is not None or len(self.proxies) > 1)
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
                    with queue_lock:
                        if not queue:
                            return
                        index, email = queue.pop(0)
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

        stop_wd = threading.Event()
        self._start_worker_watchdog(stop_wd)
        try:
            threads = [threading.Thread(target=worker, args=(i + 1,), daemon=True) for i in range(workers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                while thread.is_alive():
                    thread.join(timeout=1.0)
        finally:
            stop_wd.set()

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
            max_ok_per_24h=self._max_ok_per_24h(),
            is_rental_fn=self._is_rental_email,
            ok_ts_24h_init=self._gmail_ok_ts_24h,
            get_rental_ts_fn=lambda em: self._gmail_rented_at.get((em or "").strip().lower(), 0),
            t3_rest_sec_fn=self._t3_rest_sec,
            t3_repeat_rest_sec_fn=self._t3_repeat_rest_sec,
            max_ok_per_24h_fn=self._effective_max_ok_per_24h,
        )
        scheduler.init_from_disk()

        def worker(wid: int) -> None:
            init_proxy = (
                "http://per-context"
                if (self.wg_pool is not None or len(self.proxies) > 1)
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

        stop_wd = threading.Event()
        self._start_worker_watchdog(stop_wd)
        try:
            threads = [threading.Thread(target=worker, args=(i + 1,), daemon=True) for i in range(workers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                while thread.is_alive():
                    thread.join(timeout=1.0)
        finally:
            stop_wd.set()
        if not scheduler.active_pool and self.ok < target_ok and not self.stop.is_set():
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

    def _process(self, job: Job, wid: int, session: BrowserSession) -> tuple[bool, str]:
        cfg = self.cfg
        last_message = ""
        tried_wg: set[str] = set()
        def _jlog(msg: str) -> None:
            self._touch_worker_activity(wid)
            self._log_job(job, msg)

        for attempt in range(1, 4):
            alias = random_alias(cfg.mail_domain)
            context = None
            page = None
            wg_tunnel: WireGuardTunnel | None = None
            wg_reusable = False
            wg_gate_hit = False
            wg_age_gate = False
            wg_checkpoint = False
            wg_waitlist = False
            wg_succeeded = False
            active_proxy = ""
            ovpn_name = ""
            vpn_ip = ""
            try:
                if self.wg_pool is not None:
                    session.ensure_started()
                    with self._counter_lock:
                        prev_wg_cp = self._gmail_last_wg.get(job.email.lower(), "")
                    avoid_wg = {prev_wg_cp} if prev_wg_cp else None
                    wg_tunnel = self.wg_pool.acquire(exclude=tried_wg, prefer_avoid=avoid_wg)
                    tried_wg.add(wg_tunnel.conf_path)
                    with self._counter_lock:
                        self._gmail_last_wg[job.email.lower()] = wg_tunnel.conf_path
                    active_proxy = wg_tunnel.proxy_url
                    ovpn_name = wg_tunnel.name
                    vpn_ip = wg_tunnel.exit_ip
                    self._mark_worker_active(wid, job.email, session, wg_name=ovpn_name, wg_tunnel=wg_tunnel)
                    context = session.new_context(active_proxy, block_media=bool(cfg.block_media))
                    net_label = f"WG {ovpn_name} ({vpn_ip})"
                else:
                    session.ensure_started()
                    active_proxy = self._pick_proxy()
                    self._mark_worker_active(wid, job.email, session, wg_name="")
                    context = session.new_context(active_proxy, block_media=bool(cfg.block_media))
                    px_lbl = self._format_ip_label(proxy_raw=active_proxy) if active_proxy else "may"
                    net_label = f"proxy {px_lbl}"
                job_otp_mode = self._email_otp_mode(job.email)
                otp_tag = {
                    "direct": "aptm",
                    "otpcodesms": "OtpCodeSMS API",
                    "shopmailmmo": "ShopMailMMO API",
                    "gmail94": "Gmail94 API",
                }.get(job_otp_mode, job_otp_mode)
                _jlog(f"bắt đầu (alias {alias}, OTP: {otp_tag}, {net_label})")

                def _resolve_ref() -> str:
                    if cfg.auto_invite:
                        picked = self.writer.last_invite_code()
                        if picked:
                            _jlog(f"Auto Mời -> lấy mã từ dòng trên: {picked}")
                            return picked
                    return (cfg.referral_code or "").strip().upper()

                result = muse_signup(
                    context,
                    cfg,
                    self.mailbox,
                    self.mailbox_lock,
                    job.email,
                    _jlog,
                    otp_mode=job_otp_mode,
                    referral_resolver=_resolve_ref,
                    proxy_url=active_proxy,
                    stop_event=self.force_stop_event,
                )
                page = result["page"]
                pre_cookies = snapshot_context_cookies(context) if (cfg.export_noise or cfg.hub_auto_import) else []
                _jlog(f"mã mời {result['invite']} -> chuyển sang Meta")
                try:
                    final_alias = meta_swap_email(context, cfg, self.mailbox, job.email, alias, _jlog) or alias
                except Exception as swap_exc:
                    _jlog(f"! đổi email Meta lỗi lần 1 ({str(swap_exc)[:100]}) -> thử lại trong cùng phiên")
                    final_alias = meta_swap_email(context, cfg, self.mailbox, job.email, alias, _jlog) or alias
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
                        log=_jlog,
                        async_warmup=(not bool(cfg.hub_auto_import)),
                        ensure_vml=bool(cfg.hub_auto_import),
                    )
                if cfg.hub_auto_import and rec is not None:
                    hub_ok, hub_info = import_account_to_hub(
                        rec,
                        hub_url=cfg.hub_url,
                        api_key=cfg.hub_api_key,
                        enabled=True,
                        log=_jlog,
                    )
                    hub_status = "Đã import cookie" if hub_ok else f"Lỗi Hub: {hub_info[:50]}"
                status = "Thành công" if result.get("redeemed") else "Thành công (chưa quy đổi mã)"
                ip_label = self._format_ip_label(ovpn_name=ovpn_name, vpn_ip=vpn_ip, proxy_raw=active_proxy)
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
                    now_ok_ts = time.time()
                    cut_24h = now_ok_ts - 86400.0
                    cur_24h = [t for t in self._gmail_ok_ts_24h.get(low_m, []) if t >= cut_24h]
                    cur_24h.append(now_ok_ts)
                    self._gmail_ok_ts_24h[low_m] = cur_24h
                wg_reusable = True
                wg_succeeded = True
                _jlog(f"HOÀN TẤT - email thay the: {final_alias} (gmail {job.email} da xoa khoi Meta, dung lai duoc)")
                return (True, "")
            except (Gmail94FatalError, ShopMailMMOFatalError, OtpCodeSmsFatalError) as exc:
                last_message = str(exc)
                _jlog(f"LỖI API MAIL: {last_message}")
                self.stop.set()
                break
            except Exception as exc:
                if self.force_stop_event.is_set():
                    self._log_job(job, "đã dừng ngay theo yêu cầu")
                    return (False, "Đã dừng ngay")
                wd_killed, wd_reason = self._peek_worker_killed(wid)
                if wd_killed:
                    message = wd_reason
                else:
                    message = str(exc).splitlines()[0][:180] if str(exc) else exc.__class__.__name__
                last_message = message
                low_msg = message.lower()
                is_net_err = wd_killed or isinstance(exc, WGError) or any(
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
                wg_age_gate = ("xac nhan do tuoi" in low_msg) or (
                    isinstance(exc, RescuableGateError) and exc.gate == "age_gate"
                )
                wg_checkpoint = ("xac nhan nguoi that" in low_msg) or (
                    isinstance(exc, RescuableGateError) and exc.gate == "checkpoint"
                )
                max_24h_cap = self._max_ok_per_24h()
                prior_24h_ok = self._gmail_24h_ok_count(job.email) if wg_checkpoint else 0
                is_gmail_cap_checkpoint = bool(wg_checkpoint and max_24h_cap > 0 and prior_24h_ok >= max_24h_cap)
                if is_gmail_cap_checkpoint:
                    # Gmail da cham tran 6 acc/24h -> checkpoint do Gmail, KHONG phai do IP -> khong cach ly oan IP sach
                    wg_checkpoint = False
                    if ovpn_name:
                        self._log_job(
                            job,
                            f"WG: giữ nguyên IP {ovpn_name} (không cách ly oan) — checkpoint do Gmail đã đạt {prior_24h_ok}/{max_24h_cap} acc/24h",
                        )
                wg_waitlist = ("danh sach cho" in low_msg) or (
                    isinstance(exc, RescuableGateError) and exc.gate == "waitlist"
                )
                wg_gate_hit = (
                    wg_checkpoint
                    or wg_age_gate
                    or wg_waitlist
                    or ("khong the tao tai khoan" in low_msg)
                )
                # Ngat ngay tunnel khi loi mang, dinh gate (checkpoint/age_gate/waitlist) hoac force_new_ip;
                # giu lai tunnel khi loi chi do OTP/UI de tranh mo/dong UDP lien tuc.
                wg_reusable = (
                    not is_net_err
                    and not wg_checkpoint
                    and not wg_age_gate
                    and not wg_waitlist
                    and not getattr(exc, "force_new_ip", False)
                )
                self._log_job(job, f"LỖI (lần {attempt}/3): {message}")
                rescued = False
                if (not wd_killed) and isinstance(exc, RescuableGateError):
                    rescued = self._try_rescue_gmail(job, context, exc)
                    if rescued:
                        last_message = f"Đã gỡ Gmail khỏi acc lỗi ({exc.gate}) - có thể chạy lại"
                if (not rescued) and (not wd_killed) and cfg.screenshots_on_error and context is not None:
                    for index, tab in enumerate(list(context.pages), start=1):
                        shot = save_shot(tab, cfg, f"{job.email}_a{attempt}_p{index}")
                        if shot:
                            self._log_job(job, f"ảnh lỗi: {shot}")
                can_rotate_ip = (
                    (self.wg_pool is not None and len(self.wg_pool.files) > 1)
                    or (len(self.proxies) > 1)
                )
                is_checkpoint = isinstance(exc, RescuableGateError) and exc.gate == "checkpoint"
                should_retry = rescued or wd_killed or isinstance(exc, WGError) or (
                    self._retryable(message) and (can_rotate_ip or not is_checkpoint)
                )
                if attempt < 3 and should_retry and not self.stop.is_set():
                    retry_label = (
                        "file .conf WG khác"
                        if self.wg_pool is not None
                        else ("proxy khác" if self.proxies else "lượt mới")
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
                self._clear_worker_active(wid)
                if wg_tunnel is not None and self.wg_pool is not None:
                    self.wg_pool.release(
                        wg_tunnel,
                        reusable=wg_reusable,
                        gate_hit=wg_gate_hit,
                        age_gate=wg_age_gate,
                        checkpoint_hit=wg_checkpoint,
                        waitlist_hit=wg_waitlist,
                        succeeded=wg_succeeded,
                    )
        self.writer.append(job.email, "", f"Lỗi: {last_message}", job.email)
        if job.email.lower() in self.otpcodesms_accounts and self._is_otpgmail_dead(last_message):
            if archive_dead_otpcodesms(self.cfg, job.email, last_message):
                self._log_job(job, "đã loại mail OtpCodeSMS hết hạn/hủy khỏi pool -> otpcodesms_expired.txt")
        elif job.email.lower() in self.shopmailmmo_accounts and self._is_otpgmail_dead(last_message):
            if archive_dead_shopmailmmo(self.cfg, job.email, last_message):
                self._log_job(job, "đã loại mail ShopMailMMO hết hạn/hủy khỏi pool -> shopmailmmo_expired.txt")
        elif job.email.lower() in self.gmail94_accounts and self._is_otpgmail_dead(last_message):
            if archive_dead_gmail94(self.cfg, job.email, last_message):
                self._log_job(job, "đã loại mail Gmail94 hết hạn/hủy khỏi pool -> gmail94_expired.txt")
        with self._counter_lock:
            self.fail += 1
        if self.stop.is_set():
            self.log("Đã dừng theo yêu cầu")
        return (False, last_message)
