"""May trang thai 3 tang (vat kiet Gmail 4/5 acc -> ngu 6h -> tu dong day) tach khoi Runner."""
from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from typing import Callable

from config import Config, clear_gmail_state, load_all_gmail_entries, read_gmail_states, save_gmail_state


@dataclass
class PoolDecision:
    action: str  # "done" | "wait" | "refill" | "job"
    email: str = ""
    job_seq: int = 0
    wait_sec: float = 0.0
    refill_qty: int = 0


class GmailPoolScheduler:
    """Quan ly vong lap Gmail thread-safe, tach biet khoi Chrome/Playwright."""

    def __init__(
        self,
        cfg: Config,
        pool: list[str],
        *,
        workers: int,
        target_live: int,
        t1_rest_sec: float,
        t2_rest_sec: float,
        t3_rest_sec: float,
        t3_repeat_rest_sec: float,
        wake_window_sec: float,
        max_ok_per_wave_fn: Callable[[], int],
        log_fn: Callable[[str], None],
        is_non_reusable_fn: Callable[[str], bool],
        is_dead_fn: Callable[[str], bool],
        is_rate_limited_fn: Callable[[str], bool],
        archive_dead_fn: Callable[[str, str], None],
        get_total_ok_fn: Callable[[str, int], int],
        can_refill_fn: Callable[[], bool],
        get_refill_next_try_fn: Callable[[], float],
        on_disk_wake_fn: Callable[[str, str], None],
    ):
        self.cfg = cfg
        self.cooldown = max(0.0, float(cfg.loop_cooldown_seconds))
        self.use_random = bool(getattr(cfg, "gmail_shuffle", True))
        self.workers = max(1, int(workers or 1))
        self.target_live = max(1, int(target_live or 1))
        self.min_topup_gap = max(1, min(3, self.target_live // 2)) if self.target_live > 1 else 1
        self.t1_rest_sec = t1_rest_sec
        self.t2_rest_sec = t2_rest_sec
        self.t3_rest_sec = t3_rest_sec
        self.t3_repeat_rest_sec = t3_repeat_rest_sec
        self.wake_window_sec = wake_window_sec
        self._max_ok_per_wave = max_ok_per_wave_fn
        self._log = log_fn
        self._is_non_reusable = is_non_reusable_fn
        self._is_dead = is_dead_fn
        self._is_rate_limited = is_rate_limited_fn
        self._archive_dead = archive_dead_fn
        self._get_total_ok = get_total_ok_fn
        self._can_refill = can_refill_fn
        self._get_refill_next_try = get_refill_next_try_fn
        self._on_disk_wake = on_disk_wake_fn

        self.lock = threading.Lock()
        self.active_pool: list[str] = list(pool)
        self.in_flight: set[str] = set()
        self.tier: dict[str, int] = {}
        self.ready_at: dict[str, float] = {}
        self.wake_cycles: dict[str, int] = {}
        self.wave_ok: dict[str, int] = {}
        self.consec_fails: dict[str, int] = {m: 0 for m in self.active_pool}
        self.rate_hits: dict[str, int] = {m: 0 for m in self.active_pool}
        self.ok_counts: dict[str, int] = {m: 0 for m in self.active_pool}
        self.welcome_hits: dict[str, int] = {m: 0 for m in self.active_pool}
        self.otp_timeouts: dict[str, int] = {m: 0 for m in self.active_pool}
        self.refill_in_progress = False
        self.job_seq = 0
        self.last_picked = ""
        self.last_sleep_log_ts = 0.0
        self.last_disk_wake_ts = 0.0

    def _reset_mail_counters(self, addr: str, *, tier_val: int, wakes: int = 0, wave_val: int = 0) -> None:
        self.tier[addr] = tier_val
        self.ready_at[addr] = 0.0
        self.wake_cycles[addr] = wakes
        self.wave_ok[addr] = wave_val
        self.consec_fails[addr] = 0
        self.rate_hits[addr] = 0
        self.ok_counts[addr] = 0
        self.welcome_hits[addr] = 0
        self.otp_timeouts[addr] = 0

    def init_from_disk(self) -> None:
        persisted = read_gmail_states(self.cfg)
        now_init = time.time()
        self.last_disk_wake_ts = now_init
        init_t1 = init_t2 = init_t3 = init_t3_woke = 0
        init_woke_persist: list[tuple[str, int]] = []
        for m in self.active_pool:
            st = persisted.get(m)
            w_init = int(st.get("wakes", 0) or 0) if st else 0
            wo_init = int(st.get("wave_ok", 0) or 0) if st else 0
            if st and float(st.get("cooldown_until", 0.0)) > now_init:
                s_val = int(st.get("stage", 1) or 1)
                self.tier[m] = s_val if s_val in (2, 3) else 1
                self.ready_at[m] = float(st["cooldown_until"])
                self.wake_cycles[m] = w_init
                self.wave_ok[m] = 0 if s_val == 3 else wo_init
            elif st and int(st.get("stage", 1) or 1) == 2:
                self.tier[m] = 2
                self.ready_at[m] = 0.0
                self.wake_cycles[m] = w_init
                self.wave_ok[m] = wo_init
            elif st and int(st.get("stage", 1) or 1) == 3:
                self.tier[m] = 2
                self.ready_at[m] = 0.0
                self.wake_cycles[m] = w_init + 1
                self.wave_ok[m] = 0
                init_t3_woke += 1
                init_woke_persist.append((m, w_init + 1))
            else:
                self.tier[m] = 1
                self.ready_at[m] = 0.0
                self.wake_cycles[m] = 0
                self.wave_ok[m] = wo_init if (st and int(st.get("stage", 1) or 1) == 1) else 0
            if self.tier[m] == 1:
                init_t1 += 1
            elif self.tier[m] == 2:
                init_t2 += 1
            else:
                init_t3 += 1
        for wm, w_cnt in init_woke_persist:
            save_gmail_state(self.cfg, wm, 2, 0.0, f"thăm dò đợt {w_cnt}", wakes=w_cnt, wave_ok=0)
        if init_t2 or init_t3:
            extra_woke = f" (gồm {init_t3_woke} mail vừa dậy thăm dò nhanh 1 lượt)" if init_t3_woke else ""
            self._log(
                f"[VẮT KIỆT] Trạng thái pool: {init_t1} sẵn sàng (Tầng 1) | "
                f"{init_t2} thăm dò/hồi sức (Tầng 2){extra_woke} | {init_t3} đang ngủ 6h (Tầng 3)"
            )

    def maybe_check_disk_wake(self) -> None:
        """Dinh ky 60s nap lai cac mail Tang 3 da ngu du tu file trang thai."""
        with self.lock:
            now_check = time.time()
            if (now_check - self.last_disk_wake_ts) < 60.0:
                return
            self.last_disk_wake_ts = now_check
        try:
            disk_states = read_gmail_states(self.cfg)
            now_dk = time.time()
            woken_candidates = [
                addr for addr, st in disk_states.items()
                if int(st.get("stage", 1) or 1) == 3
                and float(st.get("cooldown_until", 0.0) or 0.0) <= now_dk
            ]
            if not woken_candidates:
                return
            live_entries = dict(load_all_gmail_entries(self.cfg))
            added_back: list[tuple[str, str, int]] = []
            with self.lock:
                for addr in woken_candidates:
                    if addr in live_entries and addr not in self.active_pool:
                        src = live_entries[addr]
                        w_next = int(disk_states.get(addr, {}).get("wakes", 0) or 0) + 1
                        self.active_pool.append(addr)
                        self._reset_mail_counters(addr, tier_val=2, wakes=w_next, wave_val=0)
                        added_back.append((addr, src, w_next))
            for addr, src, w_next in added_back:
                save_gmail_state(self.cfg, addr, 2, 0.0, f"thăm dò đợt {w_next}", wakes=w_next, wave_ok=0)
                self._on_disk_wake(addr, src)
                self._log(
                    f"[VẮT KIỆT] {addr} đã ngủ đủ -> tự động nạp lại thăm dò nhanh 1 lượt (đợt {w_next})!"
                )
        except Exception:
            pass

    def acquire_next(self, ok_count: int, target_ok: int) -> PoolDecision:
        woke_t3: list[tuple[str, int]] = []
        sleep_notice = ""
        decision = PoolDecision(action="wait", wait_sec=1.0)
        with self.lock:
            if ok_count >= target_ok:
                return PoolDecision(action="done")
            if (ok_count + len(self.in_flight)) >= target_ok:
                return PoolDecision(action="wait", wait_sec=0.8)
            if not self.active_pool:
                if self._can_refill():
                    if not self.refill_in_progress and time.time() >= self._get_refill_next_try():
                        rem_need = max(1, target_ok - (ok_count + len(self.in_flight)))
                        self.refill_in_progress = True
                        return PoolDecision(action="refill", refill_qty=min(self.target_live, rem_need))
                    return PoolDecision(action="wait", wait_sec=0.8)
                return PoolDecision(action="done")

            now = time.time()
            for m in self.active_pool:
                if m not in self.in_flight and self.tier.get(m, 1) == 3 and self.ready_at.get(m, 0.0) <= now:
                    w_next = self.wake_cycles.get(m, 0) + 1
                    self.tier[m] = 2
                    self.wake_cycles[m] = w_next
                    self.wave_ok[m] = 0
                    self.welcome_hits[m] = 0
                    self.otp_timeouts[m] = 0
                    self.consec_fails[m] = 0
                    self.rate_hits[m] = 0
                    woke_t3.append((m, w_next))

            tier1_alive = [m for m in self.active_pool if self.tier.get(m, 1) == 1]
            t1_count = len(tier1_alive)
            deficit = max(0, self.target_live - t1_count)
            should_topup = (
                deficit > 0
                and (t1_count == 0 or deficit >= self.min_topup_gap)
                and self._can_refill()
                and not self.refill_in_progress
                and now >= self._get_refill_next_try()
                and (ok_count + len(self.in_flight)) < target_ok
            )
            if should_topup:
                rem_need = max(1, target_ok - (ok_count + len(self.in_flight)))
                self.refill_in_progress = True
                decision = PoolDecision(action="refill", refill_qty=min(deficit, rem_need))
            else:
                avail = [m for m in self.active_pool if m not in self.in_flight]
                ready = [m for m in avail if self.ready_at.get(m, 0.0) <= now]
                if ready:
                    t1_ready = [m for m in ready if self.tier.get(m, 1) == 1]
                    tier_pool = t1_ready if t1_ready else ready
                    max_per_wave = self._max_ok_per_wave()
                    under_cap = [m for m in tier_pool if self.wave_ok.get(m, 0) < max_per_wave]
                    cand_list = under_cap if under_cap else tier_pool
                    if self.use_random:
                        choices = (
                            [m for m in cand_list if m != self.last_picked]
                            if (len(cand_list) > 1 and self.last_picked)
                            else cand_list
                        )
                        email = random.choice(choices)
                        self.last_picked = email
                    else:
                        email = cand_list[0]
                    self.active_pool.remove(email)
                    self.active_pool.append(email)
                    self.in_flight.add(email)
                    self.job_seq += 1
                    decision = PoolDecision(action="job", email=email, job_seq=self.job_seq)
                else:
                    waking_soon = [
                        m for m in self.active_pool
                        if self.tier.get(m, 1) in (2, 3)
                        and ((m in self.in_flight) or (self.ready_at.get(m, 0.0) <= now + self.wake_window_sec))
                    ]
                    if not (tier1_alive or waking_soon):
                        if avail and not self.refill_in_progress and (now - self.last_sleep_log_ts) >= 300.0:
                            earliest = min(self.ready_at.get(m, now) for m in avail)
                            mins_left = max(1, int((earliest - now + 59) // 60))
                            wake_hm = time.strftime("%H:%M", time.localtime(earliest))
                            self.last_sleep_log_ts = now
                            sleep_notice = (
                                f"[VẮT KIỆT] Tất cả {len(self.active_pool)} Gmail đã cạn đợt hiện tại "
                                f"-> đang chờ hồi sức (dậy sớm nhất lúc {wake_hm}, còn ~{mins_left} phút)..."
                            )
                        decision = PoolDecision(action="wait", wait_sec=1.0)
                    elif not avail:
                        decision = PoolDecision(action="wait", wait_sec=1.0)
                    else:
                        min_wait = min(self.ready_at.get(m, now) - now for m in avail)
                        if not self.in_flight and min_wait > 60.0 and (now - self.last_sleep_log_ts) >= 300.0:
                            earliest = now + min_wait
                            mins_left = max(1, int((min_wait + 59) // 60))
                            wake_hm = time.strftime("%H:%M", time.localtime(earliest))
                            self.last_sleep_log_ts = now
                            sleep_notice = (
                                f"[VẮT KIỆT] Chờ {len(tier1_alive) + len(waking_soon)} Gmail hồi sức vắt tiếp "
                                f"(mail dậy sớm nhất lúc {wake_hm}, còn ~{mins_left} phút — chưa thuê bù)..."
                            )
                        decision = PoolDecision(action="wait", wait_sec=max(0.2, min(min_wait, 1.0)))

        for wm, w_next in woke_t3:
            save_gmail_state(self.cfg, wm, 2, 0.0, f"thăm dò đợt {w_next}", wakes=w_next, wave_ok=0)
            self._log(f"[VẮT KIỆT] {wm} hết giấc ngủ -> thức dậy thăm dò nhanh 1 lượt (đợt {w_next})!")
        if sleep_notice:
            self._log(sleep_notice)
        return decision

    def finish_refill(self, new_mails: list[str]) -> bool:
        """Nap mail moi thue vao Tang 1. Tra True neu pool rong va khong con kha nang chay tiep."""
        with self.lock:
            for addr in new_mails:
                if addr not in self.active_pool:
                    self.active_pool.append(addr)
                self._reset_mail_counters(addr, tier_val=1, wakes=0, wave_val=0)
            self.refill_in_progress = False
            if new_mails:
                return False
            still_empty = not self.active_pool
            still_running = bool(self.in_flight)
        return still_empty and (not self._can_refill()) and (not still_running)

    def release_on_restart_error(self, email: str) -> None:
        with self.lock:
            self.in_flight.discard(email)
            self.ready_at[email] = time.time() + max(self.cooldown, 15.0)

    def record_result(self, email: str, ok: bool, last_msg: str, *, force_stopped: bool = False) -> bool:
        """Cap nhat tang/ngu cua Gmail. Tra True neu worker can thoat ngay (force stop)."""
        persist_action: tuple[str, int, float, str, int, int] | None = None
        tier_log = ""
        with self.lock:
            self.in_flight.discard(email)
            if force_stopped or last_msg == "Đã dừng ngay":
                return True
            prev_tier = self.tier.get(email, 1)
            wc_cur = self.wake_cycles.get(email, 0)
            wo_cur = self.wave_ok.get(email, 0)
            max_per_wave = self._max_ok_per_wave()
            now_ts = time.time()
            if ok:
                persist_action, tier_log = self._handle_ok_locked(email, prev_tier, wo_cur, max_per_wave, now_ts)
            else:
                persist_action, tier_log = self._handle_fail_locked(
                    email, prev_tier, wc_cur, wo_cur, max_per_wave, last_msg, now_ts
                )
        if persist_action is not None:
            act, stg, cd_ts, rsn, w_val, wo_val = persist_action
            if act == "save":
                save_gmail_state(self.cfg, email, stg, cd_ts, rsn, wakes=w_val, wave_ok=wo_val)
            else:
                clear_gmail_state(self.cfg, email)
        if tier_log:
            self._log(tier_log)
        return False

    def _enter_t3_locked(
        self,
        email: str,
        *,
        is_repeat: bool,
        now_ts: float,
        reason_fmt: Callable[[int], str],
        wakes: int,
    ) -> tuple[tuple[str, int, float, str, int, int], int, str]:
        rest_sec = self.t3_repeat_rest_sec if is_repeat else self.t3_rest_sec
        sleep_h = int(round(rest_sec / 3600.0))
        wake_at = now_ts + rest_sec
        self.tier[email] = 3
        self.ready_at[email] = wake_at
        self.wave_ok[email] = 0
        wake_hm = time.strftime("%d/%m %H:%M" if sleep_h >= 24 else "%H:%M", time.localtime(wake_at))
        persist = ("save", 3, wake_at, reason_fmt(sleep_h), wakes, 0)
        return persist, sleep_h, wake_hm

    def _handle_ok_locked(
        self, email: str, prev_tier: int, wo_cur: int, max_per_wave: int, now_ok: float
    ) -> tuple[tuple[str, int, float, str, int, int] | None, str]:
        self.consec_fails[email] = 0
        self.rate_hits[email] = 0
        self.otp_timeouts[email] = 0
        self.welcome_hits[email] = 0
        self.wake_cycles[email] = 0
        self.ok_counts[email] = self.ok_counts.get(email, 0) + 1
        cur_wave_ok = wo_cur + 1
        tot_ok = self._get_total_ok(email, self.ok_counts[email])
        if cur_wave_ok >= max_per_wave:
            persist, _sleep_h, wake_hm = self._enter_t3_locked(
                email,
                is_repeat=False,
                now_ts=now_ok,
                reason_fmt=lambda h: f"đủ {cur_wave_ok} acc/đợt (tổng {tot_ok}, ngủ {h}h)",
                wakes=0,
            )
            log_msg = (
                f"[VẮT KIỆT Tầng 3] {email} đã đạt {cur_wave_ok}/{max_per_wave} acc đợt này "
                f"(tổng {tot_ok} acc) -> ngủ 6h (tự chạy lại đợt mới lúc {wake_hm}); giữ trong file 72h"
            )
            return persist, log_msg
        self.wave_ok[email] = cur_wave_ok
        self.tier[email] = 1
        self.ready_at[email] = now_ok + self.cooldown
        persist = ("save", 1, 0.0, f"đang chạy đợt ({cur_wave_ok}/{max_per_wave})", 0, cur_wave_ok)
        log_msg = ""
        if prev_tier >= 2:
            log_msg = (
                f"[VẮT KIỆT] {email} hồi sức thành công (Tầng {prev_tier} -> Tầng 1, "
                f"đợt mới {cur_wave_ok}/{max_per_wave}, tổng {tot_ok} acc), tiếp tục chạy!"
            )
        return persist, log_msg

    def _handle_fail_locked(
        self,
        email: str,
        prev_tier: int,
        wc_cur: int,
        wo_cur: int,
        max_per_wave: int,
        last_msg: str,
        now_done: float,
    ) -> tuple[tuple[str, int, float, str, int, int] | None, str]:
        self.consec_fails[email] = self.consec_fails.get(email, 0) + 1
        low_err = (last_msg or "").lower()
        is_otp_to = ("không thấy mã otp" in low_err) or ("khong thay ma otp" in low_err)
        is_welcome = ("màn chào mừng" in low_err) or ("man chao mung" in low_err)
        tot_ok = self._get_total_ok(email, self.ok_counts.get(email, 0))

        if self._is_non_reusable(last_msg):
            if email in self.active_pool:
                self.active_pool.remove(email)
            persist = ("clear", 1, 0.0, "", 0, 0)
            if self._is_dead(last_msg):
                self._archive_dead(email, last_msg or "dead")
                return persist, f"! Lặp vòng: loại vĩnh viễn {email} ({last_msg})"
            return persist, f"! Lặp vòng: bỏ qua trong phiên {email} ({last_msg})"

        is_checkpoint = (
            ("xac nhan nguoi that" in low_err)
            or ("xác nhận bạn là người thật" in low_err)
            or ("confirm that you're human" in low_err)
            or ("http checkpoint" in low_err)
        )
        if is_checkpoint:
            self.welcome_hits[email] = 0
            self.otp_timeouts[email] = 0
            self.consec_fails[email] = 0
            persist, sleep_h, wake_hm = self._enter_t3_locked(
                email,
                is_repeat=(prev_tier == 2 and wc_cur >= 2),
                now_ts=now_done,
                reason_fmt=lambda h: f"dính checkpoint ({tot_ok} acc, ngủ {h}h)",
                wakes=wc_cur,
            )
            return persist, (
                f"! [VẮT KIỆT Tầng 3] {email} dính checkpoint Meta (đợt {wo_cur}/{max_per_wave}, tổng {tot_ok} acc) "
                f"-> ngủ {sleep_h}h tránh lặp welcome/timeout (tự thăm dò lại lúc {wake_hm})"
            )

        if is_welcome or is_otp_to:
            if is_welcome:
                self.welcome_hits[email] = self.welcome_hits.get(email, 0) + 1
            if is_otp_to:
                self.otp_timeouts[email] = self.otp_timeouts.get(email, 0) + 1
            w_cnt = self.welcome_hits.get(email, 0)
            t_cnt = self.otp_timeouts.get(email, 0)
            err_tag = "welcome_bounce" if is_welcome else "timeout OTP"
            if prev_tier == 2 or wo_cur >= max_per_wave or (w_cnt >= 1 and t_cnt >= 1):
                is_welcome_otp_stuck = (prev_tier != 2 and wo_cur < max_per_wave and w_cnt >= 1 and t_cnt >= 1)
                is_repeat_t3 = prev_tier == 2 and wc_cur >= 2
                self.welcome_hits[email] = 0
                self.otp_timeouts[email] = 0
                self.consec_fails[email] = 0
                persist, sleep_h, wake_hm = self._enter_t3_locked(
                    email,
                    is_repeat=is_repeat_t3,
                    now_ts=now_done,
                    reason_fmt=(
                        (lambda h: f"kẹt welcome+OTP ({w_cnt}W+{t_cnt}T, {tot_ok} acc, ngủ {h}h)")
                        if is_welcome_otp_stuck
                        else (lambda h: f"cạn đợt ({tot_ok} acc, ngủ {h}h)")
                    ),
                    wakes=wc_cur,
                )
                if is_repeat_t3:
                    log_msg = (
                        f"! [VẮT KIỆT Tầng 3] {email} thăm dò đợt {wc_cur} vẫn bị Meta chặn ({err_tag}, tổng {tot_ok} acc) "
                        f"-> ngủ {sleep_h}h (tự thử lại lúc {wake_hm}); giữ trong file 72h"
                    )
                elif prev_tier == 2:
                    log_msg = (
                        f"! [VẮT KIỆT Tầng 3] {email} thử hồi sức vẫn bị Meta chặn ({err_tag}, tổng {tot_ok} acc) "
                        f"-> ngủ {sleep_h}h (tự chạy lại lúc {wake_hm}); giữ trong file 72h"
                    )
                elif is_welcome_otp_stuck:
                    log_msg = (
                        f"! [VẮT KIỆT Tầng 3] {email} kẹt chuỗi {w_cnt} welcome + {t_cnt} timeout OTP "
                        f"(đợt {wo_cur}/{max_per_wave}, tổng {tot_ok} acc) -> dừng lặp ngay, nghỉ {sleep_h}h (lúc {wake_hm}); giữ trong file 72h"
                    )
                else:
                    log_msg = (
                        f"! [VẮT KIỆT Tầng 3] {email} đã đạt {wo_cur} acc/đợt (tổng {tot_ok}) và dính {err_tag} "
                        f"-> ngủ nhanh {sleep_h}h (tự chạy lại lúc {wake_hm}); giữ trong file 72h"
                    )
                return persist, log_msg
            if w_cnt >= 2 or t_cnt >= 2 or (w_cnt + t_cnt) >= 3:
                wake_at = now_done + self.t2_rest_sec
                self.tier[email] = 2
                self.ready_at[email] = wake_at
                wake_hm = time.strftime("%H:%M", time.localtime(wake_at))
                persist = ("save", 2, wake_at, f"hồi sức ({w_cnt}W+{t_cnt}T)", wc_cur, wo_cur)
                return persist, (
                    f"! [VẮT KIỆT Tầng 2] {email} dính chặn ({w_cnt} welcome + {t_cnt} timeout OTP, "
                    f"đợt {wo_cur}/{max_per_wave}, tổng {tot_ok} acc) -> nghỉ hồi sức 20 phút (thử lại lúc {wake_hm})"
                )
            self.ready_at[email] = now_done + self.t1_rest_sec
            return None, (
                f"! [VẮT KIỆT Tầng 1] {email} dính {err_tag} lần {w_cnt + t_cnt} "
                f"(đợt {wo_cur}/{max_per_wave}, tổng {tot_ok} acc) -> nghỉ ngắn 2 phút rồi đổi IP vắt tiếp"
            )

        if self._is_rate_limited(last_msg):
            self.rate_hits[email] = self.rate_hits.get(email, 0) + 1
            if prev_tier == 2:
                self.rate_hits[email] = 0
                persist, sleep_h, wake_hm = self._enter_t3_locked(
                    email,
                    is_repeat=(wc_cur >= 2),
                    now_ts=now_done,
                    reason_fmt=lambda h: f"rate_limit T3 ({h}h)",
                    wakes=wc_cur,
                )
                return persist, f"! [VẮT KIỆT Tầng 3] {email} vẫn bị giới hạn tần suất -> ngủ {sleep_h}h (tự chạy lại lúc {wake_hm})"
            if self.rate_hits[email] >= 3:
                wake_at = now_done + self.t2_rest_sec
                self.tier[email] = 2
                self.ready_at[email] = wake_at
                self.rate_hits[email] = 0
                wake_hm = time.strftime("%H:%M", time.localtime(wake_at))
                return ("save", 2, wake_at, "rate_limit T2", wc_cur, wo_cur), (
                    f"! [VẮT KIỆT Tầng 2] {email} giới hạn tần suất 3 lần -> nghỉ hồi sức 20p (lúc {wake_hm})"
                )
            backoff = max(self.cooldown * 6, 300.0)
            self.ready_at[email] = now_done + backoff
            return None, f"! Lặp vòng: {email} bị giới hạn tạm ({self.rate_hits[email]}/3) -> nghỉ {int(backoff)}s rồi thử lại"

        if self.consec_fails[email] >= (2 if (prev_tier == 2 and wc_cur >= 1) else 4):
            self.consec_fails[email] = 0
            if prev_tier == 1:
                wake_at = now_done + self.t2_rest_sec
                self.tier[email] = 2
                self.ready_at[email] = wake_at
                wake_hm = time.strftime("%H:%M", time.localtime(wake_at))
                return ("save", 2, wake_at, f"lỗi x4: {last_msg[:40]}", wc_cur, wo_cur), (
                    f"! [VẮT KIỆT Tầng 2] {email} lỗi liên tiếp 4 lần ({last_msg}) -> nghỉ hồi sức 20p (lúc {wake_hm})"
                )
            persist, sleep_h, wake_hm = self._enter_t3_locked(
                email,
                is_repeat=(wc_cur >= 2),
                now_ts=now_done,
                reason_fmt=lambda h: f"lỗi T3 ({h}h): {last_msg[:35]}",
                wakes=wc_cur,
            )
            return persist, f"! [VẮT KIỆT Tầng 3] {email} thử lại vẫn lỗi ({last_msg}) -> ngủ {sleep_h}h (tự chạy lại lúc {wake_hm})"

        backoff = min(max(self.cooldown, 15.0) * min(self.consec_fails[email], 4), 180.0)
        self.ready_at[email] = now_done + backoff
        return None, ""
