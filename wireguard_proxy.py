"""Chay ProtonVPN WireGuard (.conf) qua wireproxy (userspace) -> moi luong Chrome 1 HTTP proxy rieng, KHONG doi IP may that."""
from __future__ import annotations

import atexit
import os
import random
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import weakref
from typing import Callable

import requests
import vpn_budget

Log = Callable[[str], None]

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

IP_CHECK_URLS = (
    "https://api.ipify.org?format=text",
    "https://icanhazip.com",
    "https://ifconfig.me/ip",
)


class WGError(RuntimeError):
    """Loi khoi tao / ket noi tunnel WireGuard (wireproxy)."""


def find_wireproxy(preferred: str = "") -> str:
    candidates = [
        (preferred or "").strip(),
        os.path.join(BASE_DIR, "bin", "wireproxy.exe"),
        os.path.join(BASE_DIR, "wireproxy.exe"),
        shutil.which("wireproxy") or "",
        shutil.which("wireproxy.exe") or "",
    ]
    for path in candidates:
        if path:
            resolved = path if os.path.isabs(path) else os.path.join(BASE_DIR, path)
            if os.path.isfile(resolved):
                return resolved
    return ""


def _is_wg_conf(path: str) -> bool:
    try:
        txt = open(path, "r", encoding="utf-8", errors="ignore").read(4096)
    except Exception:
        return False
    low = txt.lower()
    return "[interface]" in low and "privatekey" in low and "[peer]" in low and "publickey" in low


def list_wg_files(source: str) -> list[str]:
    """Liet ke tat ca file WireGuard .conf hop le trong thu muc (hoac 1 file le)."""
    src = (source or "").strip()
    if not src:
        return []
    if os.path.isfile(src):
        return [os.path.abspath(src)] if _is_wg_conf(src) else []
    if os.path.isdir(src):
        q_dir = os.path.join(src, "quarantine")
        quarantined: set[str] = set()
        if os.path.isdir(q_dir):
            try:
                quarantined = {
                    e.lower() for e in os.listdir(q_dir) if e.lower().endswith(".conf")
                }
            except OSError:
                quarantined = set()
        found: list[str] = []
        for entry in sorted(os.listdir(src), key=lambda s: s.lower()):
            if entry.lower().endswith(".conf") and entry.lower() not in quarantined:
                full = os.path.abspath(os.path.join(src, entry))
                if os.path.isfile(full) and _is_wg_conf(full):
                    found.append(full)
        return found
    return []


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _secure_remove(path: str) -> None:
    if not path or not os.path.isfile(path):
        return
    try:
        size = os.path.getsize(path)
        if size > 0:
            with open(path, "r+b") as fh:
                fh.write(b"\x00" * size)
                fh.flush()
                os.fsync(fh.fileno())
    except Exception:
        pass
    try:
        os.remove(path)
    except Exception:
        pass


def _strip_ipv6_list(val: str) -> str:
    items = [x.strip() for x in val.split(",") if x.strip()]
    v4 = [x for x in items if ":" not in x]
    return ", ".join(v4) if v4 else val


def _build_wireproxy_config(wg_conf_path: str, work_dir: str, bind_port: int) -> str:
    """Tao file cau hinh wireproxy don (inline Interface + Peer + [http]) da loc sach IPv6 va them PersistentKeepalive."""
    out_lines: list[str] = []
    section = ""
    has_keepalive = False
    with open(wg_conf_path, "r", encoding="utf-8", errors="ignore") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or line.startswith(";"):
                continue
            low = line.lower()
            if line.startswith("[") and line.endswith("]"):
                section = low
                if section in ("[interface]", "[peer]"):
                    out_lines.append(line)
                continue
            if section not in ("[interface]", "[peer]"):
                continue
            if "=" not in line:
                continue
            k, v = [p.strip() for p in line.split("=", 1)]
            kl = k.lower()
            if kl in ("address", "allowedips", "dns"):
                v = _strip_ipv6_list(v)
                if not v:
                    continue
            if kl == "persistentkeepalive":
                has_keepalive = True
            if kl in ("table", "preup", "postup", "predown", "postdown", "saveconfig"):
                continue
            out_lines.append(f"{k} = {v}")

    if not has_keepalive:
        out_lines.append("PersistentKeepalive = 25")

    out_lines.append("")
    out_lines.append("[http]")
    out_lines.append(f"BindAddress = 127.0.0.1:{bind_port}")

    out_path = os.path.join(work_dir, "wireproxy.conf")
    with open(out_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(out_lines) + "\n")
    return out_path


def _check_proxy_ip(proxy_url: str, timeout: float = 8.0) -> str:
    proxies = {"http": proxy_url, "https": proxy_url}
    for url in IP_CHECK_URLS:
        sess = requests.Session()
        try:
            resp = sess.get(url, proxies=proxies, timeout=timeout)
            if resp.ok:
                ip = resp.text.strip().splitlines()[0].strip()
                if re.match(r"^\d{1,3}(\.\d{1,3}){3}$", ip):
                    return ip
        except Exception:
            continue
        finally:
            try:
                sess.close()
            except Exception:
                pass
    return ""


def _atexit_stop(ref: weakref.ReferenceType[WireGuardTunnel]) -> None:
    t = ref()
    if t is not None:
        try:
            t.stop()
        except Exception:
            pass


class WireGuardTunnel:
    """Mot tien trinh wireproxy.exe doc lap mo HTTP proxy 127.0.0.1:<port> cho 1 luong Chrome."""

    def __init__(self, conf_path: str, wireproxy_exe: str, timeout: float = 18.0) -> None:
        self.conf_path = os.path.abspath(conf_path)
        self.name = os.path.basename(self.conf_path)
        self.wireproxy_exe = wireproxy_exe
        self.timeout = max(8.0, float(timeout))
        self.port = 0
        self.proxy_url = ""
        self.exit_ip = ""
        self._proc: subprocess.Popen[str] | None = None
        self._work_dir = ""
        self._tmp_conf = ""
        self._lock = threading.Lock()
        atexit.register(_atexit_stop, weakref.ref(self))

    def is_alive(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def pid(self) -> int:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return int(getattr(self._proc, "pid", 0) or 0)
            return 0

    def start(
        self,
        stop_event: threading.Event | None = None,
        on_spawn: Callable[[], None] | None = None,
    ) -> str:
        if not self.wireproxy_exe or not os.path.isfile(self.wireproxy_exe):
            raise WGError("Không tìm thấy bin/wireproxy.exe")
        self.stop()

        port = _free_local_port()
        work_dir = tempfile.mkdtemp(prefix="muse_wg_")
        tmp_conf = _build_wireproxy_config(self.conf_path, work_dir, port)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            proc = subprocess.Popen(
                [self.wireproxy_exe, "-s", "-c", tmp_conf],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except Exception as exc:
            _secure_remove(tmp_conf)
            shutil.rmtree(work_dir, ignore_errors=True)
            raise WGError(f"Không chạy được wireproxy.exe: {exc}") from exc

        with self._lock:
            self._proc = proc
            self._work_dir = work_dir
            self._tmp_conf = tmp_conf
            self.port = port
            self.proxy_url = f"http://127.0.0.1:{port}"
        if on_spawn is not None:
            try:
                on_spawn()
            except Exception:
                pass

        try:
            # 1. Cho cong localhost mo
            listen_deadline = time.time() + 6.0
            listening = False
            while time.time() < listen_deadline:
                if stop_event and stop_event.is_set():
                    raise WGError("Đã dừng theo yêu cầu")
                if proc.poll() is not None:
                    raise WGError(f"wireproxy thoát sớm ({self.name}, exit={proc.returncode})")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                        listening = True
                        break
                except OSError:
                    time.sleep(0.2)
            if not listening:
                raise WGError(f"wireproxy không mở được cổng {port} ({self.name})")

            # 2. Xac minh IP thoat qua tunnel (chung minh handshake ProtonVPN thanh cong)
            ip_deadline = time.time() + self.timeout
            exit_ip = ""
            while time.time() < ip_deadline:
                if stop_event and stop_event.is_set():
                    raise WGError("Đã dừng theo yêu cầu")
                if proc.poll() is not None:
                    raise WGError(f"wireproxy đã tắt giữa chừng ({self.name})")
                exit_ip = _check_proxy_ip(self.proxy_url, timeout=min(7.0, max(3.0, ip_deadline - time.time())))
                if exit_ip:
                    break
                time.sleep(0.8)
            if not exit_ip:
                raise WGError(f"Không kết nối được WireGuard {self.name} (hết {int(self.timeout)}s không có Exit IP)")
            self.exit_ip = exit_ip
            return exit_ip
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        with self._lock:
            proc = self._proc
            tmp_conf = self._tmp_conf
            work_dir = self._work_dir
            self._proc = None
            self._tmp_conf = ""
            self._work_dir = ""
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2.0)
            except Exception:
                pass
        _secure_remove(tmp_conf)
        if work_dir and os.path.isdir(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)


def vpn_account_group(conf_path_or_name: str) -> str:
    """Nhan dien nhom tai khoan ProtonVPN tu ten file (wg-*.conf -> acc1, wg2-*.conf -> acc2, ...)."""
    bn = os.path.basename(str(conf_path_or_name or "")).strip().lower()
    m = re.match(r"^(?:wg|acc)(\d+)-", bn)
    if m and m.group(1):
        return f"acc{m.group(1)}"
    return "acc1"


def _atexit_pool_cleanup(ref: weakref.ReferenceType[WireGuardPool]) -> None:
    pool = ref()
    if pool is not None:
        try:
            vpn_budget.clear_owner(pool._budget_owner)
        except Exception:
            pass


class WireGuardPool:
    """Quan ly danh sach file .conf ProtonVPN cho nhieu luong song song.

    - Moi file .conf chi mo TOI DA 1 tien trinh wireproxy.exe (tranh dung PrivateKey bi ProtonVPN da).
    - Gioi han toi da `max_tunnels` tunnel song song (mac dinh 6/may, chia chung tran 6 VPN/may voi MuseAI).
    - Khi so luong > so file .conf (VD 18 luong tren 4-6 IP), cac luong duoc chia se chung cong HTTP proxy
      cua tunnel da bat (ref-counted) thay vi tao ket noi WireGuard trung lap.
    """

    MAX_TUNNELS_PER_ACCOUNT = vpn_budget.MACHINE_MAX_PER_ACCOUNT
    MAX_CONCURRENT_TUNNELS = vpn_budget.MACHINE_MAX_VPNS
    MAX_CONCURRENT_STARTS = 4
    MAX_REFS_PER_TUNNEL = 1
    MAX_REFS_UNPROVEN_TUNNEL = 1
    DEFAULT_TUNNEL_COOLDOWN_SECONDS = 90.0
    IDLE_ROTATE_SECONDS = 185.0
    MAX_TUNNEL_USES = 4
    MAX_GATE_HITS = 2
    ROTATE_PACE_SECONDS = 95.0
    MAX_START_FAILS_BEFORE_BAN = 2

    def __init__(
        self,
        wg_source: str,
        wireproxy_exe: str = "",
        timeout: float = 18.0,
        shuffle: bool = False,
        selected_files: list[str] | None = None,
        log: Log | None = None,
        stop_event: threading.Event | None = None,
        max_tunnels: int = MAX_CONCURRENT_TUNNELS,
        lease_client=None,
        on_ban: Callable[[str, str], None] | None = None,
        tunnel_cooldown_sec: float | None = DEFAULT_TUNNEL_COOLDOWN_SECONDS,
    ) -> None:
        self.wg_source = wg_source
        self.wireproxy_pref = wireproxy_exe
        self.timeout = max(8.0, float(timeout))
        self.shuffle = shuffle
        self.selected_files = [str(x).strip().lower() for x in (selected_files or []) if str(x).strip()]
        self.log: Log = log or (lambda *_: None)
        self.stop_event = stop_event
        self._requested_max_tunnels = max(1, min(int(max_tunnels or self.MAX_CONCURRENT_TUNNELS), self.MAX_CONCURRENT_TUNNELS))
        self.max_tunnels = self._requested_max_tunnels
        raw_cd = self.DEFAULT_TUNNEL_COOLDOWN_SECONDS if tunnel_cooldown_sec is None else float(tunnel_cooldown_sec)
        self.tunnel_cooldown_sec = max(0.0, min(raw_cd, 600.0))
        self.account_groups: list[str] = ["acc1"]
        self.lease_client = lease_client
        self.on_ban = on_ban
        self.exe_path = ""
        self.files: list[str] = []
        self._cursor = 0
        self._tunnels: dict[str, WireGuardTunnel] = {}
        self._starting_tunnels: dict[str, WireGuardTunnel] = {}
        self._refs: dict[str, int] = {}
        self._uses: dict[str, int] = {}
        self._gate_hits: dict[str, int] = {}
        self._total_gate_hits: dict[str, int] = {}
        self._checkpoint_hits: dict[str, int] = {}
        self._age_hits: dict[str, int] = {}
        self._waitlist_hits: dict[str, int] = {}
        self._ok_hits: dict[str, int] = {}
        self._start_fails: dict[str, int] = {}
        self._acct_consec_fails: dict[str, int] = {}
        self._acct_cooldown_until: dict[str, float] = {}
        self._acct_cooldown_logged_until: dict[str, float] = {}
        self._banned: set[str] = set()
        self._last_used: dict[str, float] = {}
        self._last_release_at: dict[str, float] = {}
        self._last_rest_before_job: dict[str, float] = {}
        self._tunnel_cooldown_until: dict[str, float] = {}
        self._last_rotation_at = 0.0
        self._poisoned: set[str] = set()
        self._starting: set[str] = set()
        self._leased_names: set[str] = set()
        self._pending_hub_starts = 0
        self._hub_busy_until = 0.0
        self._hub_unavail_until = 0.0
        self._hb_stop = threading.Event()
        self._hb_thread: threading.Thread | None = None
        self._consec_start_fails = 0
        self._cooldown_until = 0.0
        self._cooldown_logged_until = 0.0
        self._pacing_log_ts = 0.0
        self._empty_fb_log_ts = 0.0
        self._budget_owner = vpn_budget.make_owner_id("reg_muse", tag=f"p{id(self) & 0xFFFF:x}")
        self._budget_cache_ts = 0.0
        self._budget_cache_snap: dict | None = None
        self._budget_warn_ts = 0.0
        self._last_eff_cap_logged: int | None = None
        self._last_hub_hb_ts = 0.0
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        atexit.register(_atexit_pool_cleanup, weakref.ref(self))

    def _hub_lease_enabled(self) -> bool:
        return bool(self.lease_client is not None and getattr(self.lease_client, "enabled", False))

    def _has_healthy_live_tunnel_locked(self) -> bool:
        return any(
            (cp not in self._poisoned and cp not in self._banned and t.is_alive())
            for cp, t in self._tunnels.items()
        )

    def refill_health_status(self) -> tuple[bool, str]:
        """Tra ve (ok_de_thue_bu, ly_do_tam_hoan) de tranh mua them Gmail khi WireGuard/Hub dang loi."""
        eff_max, acct_caps, _snap = self._get_budget_limits()
        with self._cond:
            now_t = time.time()
            has_live = self._has_healthy_live_tunnel_locked()
            if eff_max <= 0 and not has_live:
                return False, "máy đang dùng hết 6/6 slot VPN cho tool khác"
            if self.files and len(self._banned) >= len(self.files):
                return False, f"tất cả {len(self.files)} file WG đã bị cách ly"
            if self._cooldown_until > now_t and not has_live:
                rem = max(1, int(round(self._cooldown_until - now_t)))
                return False, f"WireGuard đang tạm nghỉ {rem}s do lỗi kết nối liên tiếp"
            if self._consec_start_fails >= 3 and not has_live:
                return False, f"WireGuard lỗi kết nối {self._consec_start_fails} lần liên tiếp (0 tunnel sống)"
            active_groups = [ag for ag, cap in acct_caps.items() if cap > 0]
            if active_groups and not has_live and all(now_t < self._acct_cooldown_until.get(ag, 0.0) for ag in active_groups):
                rem = max(1, int(round(min(self._acct_cooldown_until.get(ag, now_t) - now_t for ag in active_groups))))
                return False, f"tất cả tài khoản ProtonVPN đang nghỉ hạ nhiệt UDP ({rem}s)"
            if self._hub_unavail_until > now_t and not has_live and self._consec_start_fails >= 1:
                return False, "VPN Hub đang mất kết nối và chưa có tunnel sống"
            return True, ""

    def _format_no_candidate_msg_locked(
        self,
        now_t: float,
        eff_max: int,
        acct_caps: dict[str, int],
        other_names: set[str],
        hub_down: bool,
    ) -> str:
        total = len(self.files)
        banned_cnt = len(self._banned)
        cool_cnt = sum(
            1
            for cp in self.files
            if cp not in self._banned
            and (self._is_cooling_locked(cp, now_t) or self._is_acct_cooling_locked(vpn_account_group(cp), now_t))
        )
        own_acct: dict[str, int] = {}
        for cp in list(self._tunnels.keys()) + list(self._starting):
            ag = vpn_account_group(cp)
            own_acct[ag] = own_acct.get(ag, 0) + 1
        usable = 0
        for cp in self.files:
            if cp in self._banned or cp in self._tunnels or cp in self._starting:
                continue
            if self._is_cooling_locked(cp, now_t):
                continue
            if os.path.basename(cp).lower() in other_names:
                continue
            ag = vpn_account_group(cp)
            if self._is_acct_cooling_locked(ag, now_t):
                continue
            if own_acct.get(ag, 0) >= acct_caps.get(ag, 0):
                continue
            usable += 1
        cap_detail = ", ".join(
            f"{ag}:{own_acct.get(ag, 0)}/{acct_caps.get(ag, 0)}"
            for ag in sorted(set(acct_caps.keys()) | set(own_acct.keys()))
        )
        hub_note = ", Hub tạm lỗi -> chạy cục bộ" if hub_down else ""
        return (
            f"[WG] Chưa mở được tunnel mới (khả dụng: {usable}/{total}, cách ly: {banned_cnt}, "
            f"đang nghỉ: {cool_cnt}, trần: {len(self._tunnels)}/{eff_max}, nhóm: {cap_detail}{hub_note}) -> tạm chờ..."
        )

    def _own_pids_locked(self) -> set[int]:
        pids: set[int] = set()
        for t in list(self._tunnels.values()) + list(self._starting_tunnels.values()):
            p = t.pid()
            if p > 0:
                pids.add(p)
        return pids

    def _sync_budget_slots(self) -> None:
        items: list[dict] = []
        seen_pids: set[int] = set()
        with self._cond:
            pairs = list(self._tunnels.items()) + list(self._starting_tunnels.items())
            for cp, t in pairs:
                pid = t.pid()
                if pid <= 0 or pid in seen_pids:
                    continue
                seen_pids.add(pid)
                items.append({
                    "pid": pid,
                    "name": t.name,
                    "account_group": vpn_account_group(cp),
                    "proto": "wireguard",
                })
        try:
            vpn_budget.sync_tunnels(self._budget_owner, "reg_muse", items, clear_reserve=True)
        except Exception:
            pass

    def _get_budget_limits(self, force: bool = False) -> tuple[int, dict[str, int], dict]:
        """Tinh han muc dong cua Reg MuseAcc sau khi tru VPN ma MuseAI/tool khac dang dung tren cung may."""
        now_m = time.monotonic()
        if not force and self._budget_cache_snap is not None and (now_m - self._budget_cache_ts) < 1.5:
            snap = self._budget_cache_snap
        else:
            with self._cond:
                own_pids = self._own_pids_locked()
            snap = vpn_budget.get_snapshot(
                self_owner_id=self._budget_owner,
                own_pids=own_pids,
                include_reservations=True,
                force_proc_scan=force,
            )
            self._budget_cache_snap = snap
            self._budget_cache_ts = now_m

        free_total = max(0, int(snap.get("free_for_self_respecting_reserve", self.max_tunnels)))
        other_accts = snap.get("other_by_account") or {}
        groups = self.account_groups or ["acc1"]
        acct_caps: dict[str, int] = {}
        for ag in groups:
            acct_caps[ag] = max(0, self.MAX_TUNNELS_PER_ACCOUNT - int(other_accts.get(ag, 0)))
        acct_sum = sum(acct_caps.values())
        eff_max = max(0, min(self.max_tunnels, free_total, acct_sum))

        if self._last_eff_cap_logged != eff_max:
            prev_cap = self._last_eff_cap_logged
            self._last_eff_cap_logged = eff_max
            other_eff = int(snap.get("other_effective") or 0)
            if other_eff > 0 or (prev_cap is not None and prev_cap < self.max_tunnels):
                other_txt = snap.get("other_tools_summary") or f"tool khác: {other_eff}"
                cap_detail = ", ".join(f"{ag}:{c}" for ag, c in sorted(acct_caps.items()))
                if eff_max < self.max_tunnels:
                    self.log(
                        f"[VPN Budget] Máy đang có {other_txt} -> Reg MuseAcc tự điều chỉnh trần còn "
                        f"{eff_max}/{snap.get('max_vpns', 6)} VPN ({cap_detail})"
                    )
                else:
                    self.log(
                        f"[VPN Budget] Slot VPN trên máy đã trống -> Reg MuseAcc mở lại tối đa "
                        f"{eff_max}/{snap.get('max_vpns', 6)} VPN ({cap_detail})"
                    )
        return eff_max, acct_caps, snap

    def _reconcile_budget_locked(self, eff_max: int, acct_caps: dict[str, int]) -> list[WireGuardTunnel]:
        """Neu MuseAI vua bat/dat cho them VPN lam vuot tran 6 VPN/may, ha bot tunnel thua ngay lap tuc."""
        evict: list[WireGuardTunnel] = []

        def _acct_counts() -> dict[str, int]:
            c: dict[str, int] = {}
            for cp in self._tunnels:
                ag = vpn_account_group(cp)
                c[ag] = c.get(ag, 0) + 1
            return c

        # 1) Dong ngay cac tunnel dang ranh (ref == 0) bi vuot han muc theo tai khoan hoac tong
        while True:
            ac = _acct_counts()
            over_accts = {ag for ag, cnt in ac.items() if cnt > acct_caps.get(ag, 0)}
            over_total = len(self._tunnels) > eff_max
            if not over_accts and not over_total:
                break
            idle_over_acct = [
                cp for cp in self._tunnels
                if self._refs.get(cp, 0) <= 0 and vpn_account_group(cp) in over_accts
            ]
            idle_any = [cp for cp in self._tunnels if self._refs.get(cp, 0) <= 0]
            pool_pick = idle_over_acct or (idle_any if over_total else [])
            if not pool_pick:
                break
            victim = min(pool_pick, key=lambda cp: self._last_used.get(cp, 0.0))
            old_t = self._tunnels.pop(victim, None)
            self._refs.pop(victim, None)
            self._uses.pop(victim, None)
            self._gate_hits.pop(victim, None)
            self._last_used.pop(victim, None)
            self._poisoned.discard(victim)
            if old_t is not None:
                evict.append(old_t)

        # 2) Neu van vuot tran do tunnel dang ban (ref > 0) -> danh dau poisoned de dong ngay khi xong request
        ac = _acct_counts()
        over_accts = {ag for ag, cnt in ac.items() if cnt > acct_caps.get(ag, 0)}
        need_poison_total = max(0, len(self._tunnels) - eff_max)
        if over_accts or need_poison_total > 0:
            # Uu tien danh dau tunnel thuoc nhom tai khoan vuot tran truoc
            for ag in sorted(over_accts):
                excess = ac[ag] - acct_caps.get(ag, 0)
                cands = [
                    cp for cp in self._tunnels
                    if vpn_account_group(cp) == ag and cp not in self._poisoned
                ]
                cands.sort(key=lambda cp: (self._refs.get(cp, 0), self._last_used.get(cp, 0.0)))
                for cp in cands[:excess]:
                    self._poisoned.add(cp)
            already_poisoned = sum(1 for cp in self._tunnels if cp in self._poisoned)
            still_need = max(0, need_poison_total - already_poisoned)
            if still_need > 0:
                cands = [cp for cp in self._tunnels if cp not in self._poisoned]
                cands.sort(key=lambda cp: (self._refs.get(cp, 0), self._last_used.get(cp, 0.0)))
                for cp in cands[:still_need]:
                    self._poisoned.add(cp)
        return evict

    def _ensure_heartbeat_started_locked(self) -> None:
        if self._hb_thread is not None and self._hb_thread.is_alive():
            return
        self._hb_stop.clear()
        self._hb_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
        self._hb_thread.start()

    def _heartbeat_loop(self) -> None:
        while not self._hb_stop.wait(1.8):
            if self.stop_event and self.stop_event.is_set():
                return
            # 1) Kiem tra han muc 6 VPN/may chung voi MuseAI -> nhuong bot tunnel ranh ngay khi MuseAI bat/dat cho
            eff_max, acct_caps, _snap = self._get_budget_limits(force=True)
            evict_now: list[WireGuardTunnel] = []
            with self._cond:
                evict_now = self._reconcile_budget_locked(eff_max, acct_caps)
                if evict_now:
                    self._cond.notify_all()
            if evict_now:
                self._evict_tunnels(evict_now, reason="budget_yield")
            else:
                self._sync_budget_slots()

            # 2) Gui heartbeat dinh ky len Hub (35s/lan) neu bat Hub lease
            if not self._hub_lease_enabled():
                continue
            now_m = time.monotonic()
            if (now_m - self._last_hub_hb_ts) < 35.0:
                continue
            self._last_hub_hb_ts = now_m
            with self._cond:
                active_cps = set(self._tunnels.keys()) | set(self._starting)
                names = sorted(
                    {
                        os.path.basename(cp).lower()
                        for cp in active_cps
                        if os.path.basename(cp).lower() in self._leased_names
                    }
                )
            if not names:
                continue
            try:
                hub_client_cap = max(
                    1,
                    min(
                        self.MAX_CONCURRENT_TUNNELS,
                        int((_snap or {}).get("max_vpns") or self.MAX_CONCURRENT_TUNNELS),
                    ),
                )
                _renewed, lost = self.lease_client.heartbeat(names, max_per_client=hub_client_cap)
            except Exception:
                continue
            if lost:
                lost_set = {str(x).strip().lower() for x in lost if str(x).strip()}
                poisoned_names: list[str] = []
                with self._cond:
                    for cp in list(self._tunnels.keys()):
                        bn = os.path.basename(cp).lower()
                        if bn in lost_set:
                            self._poisoned.add(cp)
                            self._leased_names.discard(bn)
                            poisoned_names.append(bn)
                    for bn in lost_set:
                        self._leased_names.discard(bn)
                    self._cond.notify_all()
                if poisoned_names:
                    self.log(f"[VPN HUB] Mất quyền giữ {', '.join(poisoned_names)} trên Hub -> tự nhả & đổi file khác")

    def _release_hub_lease(self, conf_path_or_name: str, cooldown_sec: int = 190, reason: str = "released") -> None:
        if not conf_path_or_name or not self._hub_lease_enabled():
            return
        bn = os.path.basename(conf_path_or_name).lower()
        with self._cond:
            was_leased = bn in self._leased_names
            self._leased_names.discard(bn)
        if was_leased:
            try:
                self.lease_client.release([bn], cooldown_sec=cooldown_sec, reason=reason)
            except Exception:
                pass

    def reload_files(self) -> list[str]:
        files = list_wg_files(self.wg_source)
        if self.selected_files:
            sel = set(self.selected_files)
            filtered = [
                f for f in files
                if os.path.basename(f).lower() in sel or os.path.abspath(f).lower() in sel
            ]
            if filtered:
                files = filtered
        if self.shuffle and len(files) > 1:
            random.shuffle(files)
        self.files = files
        self._cursor = 0
        self.account_groups = sorted({vpn_account_group(f) for f in files}) or ["acc1"]
        n_acc = max(1, len(self.account_groups))
        # Tu dong scale tran tunnel theo so tai khoan ProtonVPN thuc co (1 acc -> 3 VPN/may, 2 acc -> 6 VPN/may)
        self.max_tunnels = max(1, min(self._requested_max_tunnels, self.MAX_TUNNELS_PER_ACCOUNT * n_acc, self.MAX_CONCURRENT_TUNNELS))
        if self.lease_client is not None:
            self.lease_client.max_per_client = self.max_tunnels
            self.lease_client.max_global = min(9 * n_acc, 30)
            self.lease_client.max_per_account = 9
            self.lease_client.max_per_client_account = self.MAX_TUNNELS_PER_ACCOUNT
        return files

    def validate(self) -> None:
        exe = find_wireproxy(self.wireproxy_pref)
        if not exe:
            raise WGError("Không tìm thấy wireproxy.exe (cần đặt tại bin/wireproxy.exe).")
        self.exe_path = exe
        files = self.reload_files()
        if not files:
            raise WGError(
                f"Chưa có file WireGuard .conf nào trong: {self.wg_source or '(chưa chọn)'}.\n"
                "Vào account.protonvpn.com/downloads -> WireGuard -> tải các file server .conf bỏ vào thư mục wg/."
            )

    def _is_cooling_locked(self, cp: str, now_t: float) -> bool:
        return now_t < self._tunnel_cooldown_until.get(cp, 0.0)

    def _is_acct_cooling_locked(self, ag: str, now_t: float) -> bool:
        return now_t < self._acct_cooldown_until.get(ag, 0.0)

    def _next_ready_wait_locked(self, now_t: float) -> tuple[float, str, int, int]:
        """Tra ve (wait_sec_som_nhat, ten_file, so_tunnel_dang_chay, so_tunnel_dang_nghi)."""
        busy_cnt = 0
        cool_cnt = 0
        min_wait = 0.0
        min_name = ""
        for cp, t in self._tunnels.items():
            if cp in self._banned or cp in self._poisoned or not t.is_alive():
                continue
            if self._refs.get(cp, 0) > 0:
                busy_cnt += 1
            else:
                rem = self._tunnel_cooldown_until.get(cp, 0.0) - now_t
                if rem > 0.0:
                    cool_cnt += 1
                    if min_wait <= 0.0 or rem < min_wait:
                        min_wait = rem
                        min_name = t.name
        if min_wait <= 0.0:
            for cp in self.files:
                if cp in self._banned or cp in self._tunnels or cp in self._starting:
                    continue
                ag = vpn_account_group(cp)
                rem = max(
                    self._tunnel_cooldown_until.get(cp, 0.0) - now_t,
                    self._acct_cooldown_until.get(ag, 0.0) - now_t,
                )
                if rem > 0.0 and (min_wait <= 0.0 or rem < min_wait):
                    min_wait = rem
                    min_name = os.path.basename(cp)
        return min_wait, min_name, busy_cnt, cool_cnt

    def _pick_ready_idle_tunnel_locked(
        self,
        tried: set[str],
        now_t: float,
        prefer_avoid: set[str] | None = None,
        skip_avoid_if_can_open_new: bool = False,
    ) -> tuple[str, WireGuardTunnel | None]:
        """Chon tunnel dang song, ranh (ref==0) va da het thoi gian nghi ha nhiet; uu tien khac IP vua dung & nghi lau nhat."""
        avoid = prefer_avoid or set()
        ready: list[tuple[int, str]] = []
        n = len(self.files)
        for offset in range(n):
            idx = (self._cursor + offset) % n
            cand = self.files[idx]
            if cand in tried or cand in self._starting or cand in self._banned:
                continue
            if self._refs.get(cand, 0) != 0:
                continue
            existing = self._tunnels.get(cand)
            if existing is None or not existing.is_alive() or cand in self._poisoned:
                continue
            if self._is_cooling_locked(cand, now_t):
                continue
            ready.append((idx, cand))
        if not ready:
            return "", None
        non_avoid = [(idx, cp) for idx, cp in ready if cp not in avoid]
        if skip_avoid_if_can_open_new and not non_avoid:
            return "", None
        pick_pool = non_avoid or ready
        best_idx, best_cp = min(
            pick_pool,
            key=lambda item: (
                self._last_release_at.get(item[1], self._last_used.get(item[1], 0.0)),
                self._uses.get(item[1], 0),
            ),
        )
        rested_s = max(0.0, now_t - self._last_release_at.get(best_cp, self._last_used.get(best_cp, now_t)))
        self._cursor = (best_idx + 1) % n
        self._refs[best_cp] = 1
        self._last_used[best_cp] = now_t
        self._last_rest_before_job[best_cp] = rested_s
        return best_cp, self._tunnels[best_cp]

    def _select_candidate_locked(
        self,
        tried: set[str],
        allow_new_start: bool = True,
        eff_max: int | None = None,
        acct_caps: dict[str, int] | None = None,
        other_names: set[str] | None = None,
        prefer_avoid: set[str] | None = None,
    ) -> tuple[str, WireGuardTunnel | None, list[WireGuardTunnel]]:
        """Chon file .conf toi uu duoi lock. Tra ve (conf_path, existing_tunnel_or_None, tunnels_to_evict)."""
        if not self.files:
            raise WGError("Không có file .conf WireGuard nào")
        n = len(self.files)
        now_t = time.time()
        evict: list[WireGuardTunnel] = []
        cap_total = self.max_tunnels if eff_max is None else max(0, int(eff_max))
        caps_by_acct = acct_caps if acct_caps is not None else {ag: self.MAX_TUNNELS_PER_ACCOUNT for ag in (self.account_groups or ["acc1"])}
        ext_names = {str(x).strip().lower() for x in (other_names or ()) if str(x).strip()}

        # Don cac tunnel da chet hoac bi danh dau loi khi ref == 0
        for cp in list(self._tunnels.keys()):
            t = self._tunnels[cp]
            if self._refs.get(cp, 0) <= 0 and (cp in self._poisoned or not t.is_alive()):
                self._tunnels.pop(cp, None)
                self._refs.pop(cp, None)
                self._last_used.pop(cp, None)
                self._poisoned.discard(cp)
                evict.append(t)

        # Ha bot tunnel thua neu tong VPN tren may vuot tran 6/may
        evict.extend(self._reconcile_budget_locked(cap_total, caps_by_acct))

        live_slots = len(self._tunnels) + len(self._starting) + self._pending_hub_starts
        starting_slots = len(self._starting) + self._pending_hub_starts
        can_open_more = bool(
            allow_new_start
            and cap_total > 0
            and live_slots < cap_total
            and starting_slots < self.MAX_CONCURRENT_STARTS
        )

        # 1a) Uu tien tai dung tunnel da bat, dang ranh (ref == 0) VA da nghi du cooldown
        ready_cp, ready_t = self._pick_ready_idle_tunnel_locked(
            tried,
            now_t,
            prefer_avoid=prefer_avoid,
            skip_avoid_if_can_open_new=can_open_more,
        )
        if ready_t is not None:
            return ready_cp, ready_t, evict

        # 1b) Neu cho phep mo tunnel moi cuc bo (hoac kiem tra evict tunnel idle qua 185s)
        if cap_total > 0 and live_slots >= cap_total:
            idle_thresh = max(self.IDLE_ROTATE_SECONDS, self.tunnel_cooldown_sec)
            idle_confs = [
                cp for cp, _t in self._tunnels.items()
                if self._refs.get(cp, 0) <= 0
                and (now_t - self._last_used.get(cp, 0.0)) >= idle_thresh
            ]
            if idle_confs:
                oldest = min(idle_confs, key=lambda cp: self._last_used.get(cp, 0.0))
                old_t = self._tunnels.pop(oldest, None)
                self._refs.pop(oldest, None)
                self._last_used.pop(oldest, None)
                self._poisoned.discard(oldest)
                if old_t is not None:
                    evict.append(old_t)
                live_slots = len(self._tunnels) + len(self._starting) + self._pending_hub_starts

        if allow_new_start and cap_total > 0 and live_slots < cap_total and starting_slots < self.MAX_CONCURRENT_STARTS:
            acct_counts: dict[str, int] = {}
            for cp in list(self._tunnels.keys()) + list(self._starting):
                ag = vpn_account_group(cp)
                acct_counts[ag] = acct_counts.get(ag, 0) + 1
            best_idx = -1
            best_score: tuple[int, int, int] | None = None
            avoid = prefer_avoid or set()
            for offset in range(n):
                idx = (self._cursor + offset) % n
                cand = self.files[idx]
                if cand in tried or cand in self._starting or cand in self._banned or cand in self._tunnels:
                    continue
                if self._is_cooling_locked(cand, now_t):
                    continue
                if os.path.basename(cand).lower() in ext_names:
                    continue
                ag = vpn_account_group(cand)
                if self._is_acct_cooling_locked(ag, now_t):
                    continue
                ac = acct_counts.get(ag, 0)
                if ac >= caps_by_acct.get(ag, 0):
                    continue
                score = (1 if cand in avoid else 0, ac, offset)
                if best_score is None or score < best_score:
                    best_score = score
                    best_idx = idx
            if best_idx >= 0:
                cand = self.files[best_idx]
                self._cursor = (best_idx + 1) % n
                self._starting.add(cand)
                return cand, None, evict

        # 2) Fallback chon tunnel dang song neu da ranh va het cooldown (tuyet doi KHONG chia se song song / KHONG vuot cooldown!)
        def _ref_cap_for(cp: str) -> int:
            return self.MAX_REFS_PER_TUNNEL if self._ok_hits.get(cp, 0) > 0 else self.MAX_REFS_UNPROVEN_TUNNEL

        live_candidates = [
            cp for cp in self.files
            if cp not in tried
            and cp not in self._banned
            and cp in self._tunnels
            and cp not in self._poisoned
            and self._tunnels[cp].is_alive()
            and self._refs.get(cp, 0) < _ref_cap_for(cp)
            and not self._is_cooling_locked(cp, now_t)
        ]
        if not live_candidates:
            live_candidates = [
                cp for cp in self.files
                if cp not in self._banned
                and cp in self._tunnels
                and cp not in self._poisoned
                and self._tunnels[cp].is_alive()
                and self._refs.get(cp, 0) < _ref_cap_for(cp)
                and not self._is_cooling_locked(cp, now_t)
            ]
        if live_candidates:
            avoid = prefer_avoid or set()
            best = min(
                live_candidates,
                key=lambda cp: (
                    1 if cp in avoid else 0,
                    self._refs.get(cp, 0),
                    self._last_release_at.get(cp, self._last_used.get(cp, 0.0)),
                ),
            )
            if (
                (self._starting or self._pending_hub_starts)
                and len(self._tunnels) < min(n, cap_total)
                and self._refs.get(best, 0) >= 1
            ):
                return "", None, evict
            rested_s = max(0.0, now_t - self._last_release_at.get(best, self._last_used.get(best, now_t)))
            self._refs[best] = self._refs.get(best, 0) + 1
            self._last_used[best] = now_t
            self._last_rest_before_job[best] = rested_s
            return best, self._tunnels[best], evict

        # 3) Co file dang start / tat ca tunnel dang ban hoac nghi ha nhiet / may da day slot -> cho ngan
        has_busy_or_cooling = any(
            self._refs.get(cp, 0) > 0 or self._is_cooling_locked(cp, now_t)
            for cp in self._tunnels
        )
        if (
            cap_total <= 0
            or self._starting
            or self._pending_hub_starts
            or len(self._tunnels) >= min(n, cap_total)
            or has_busy_or_cooling
        ):
            return "", None, evict

        # 4) Fallback cuoi (chi khi allow_new_start=True, khong bi ban, da het cooldown va con slot trong han muc)
        if allow_new_start and live_slots < cap_total and starting_slots < self.MAX_CONCURRENT_STARTS:
            acct_counts = {}
            for cp in list(self._tunnels.keys()) + list(self._starting):
                ag = vpn_account_group(cp)
                acct_counts[ag] = acct_counts.get(ag, 0) + 1
            for offset in range(n):
                idx = (self._cursor + offset) % n
                cand = self.files[idx]
                ag = vpn_account_group(cand)
                if cand in self._banned or self._is_cooling_locked(cand, now_t) or self._is_acct_cooling_locked(ag, now_t):
                    continue
                if os.path.basename(cand).lower() in ext_names:
                    continue
                if cand not in self._tunnels and cand not in self._starting and acct_counts.get(ag, 0) < caps_by_acct.get(ag, 0):
                    self._cursor = (idx + 1) % n
                    self._starting.add(cand)
                    return cand, None, evict
        return "", None, evict

    def _evict_tunnels(self, evict: list[WireGuardTunnel], reason: str = "evicted") -> None:
        for old_t in evict:
            try:
                old_t.stop()
            except Exception:
                pass
            self._release_hub_lease(old_t.conf_path, cooldown_sec=190, reason=reason)
        if evict:
            self._sync_budget_slots()

    def acquire(
        self,
        max_tries: int | None = None,
        exclude: set[str] | None = None,
        prefer_avoid: set[str] | None = None,
    ) -> WireGuardTunnel:
        if not self.exe_path or not self.files:
            self.validate()
        limit = max_tries if max_tries is not None else min(len(self.files), 4)
        limit = max(1, limit)
        tried: set[str] = set(exclude or ())
        avoid_set: set[str] = set(prefer_avoid or ())
        last_err: Exception | None = None

        attempts = 0
        while attempts < limit:
            if self.stop_event and self.stop_event.is_set():
                raise WGError("Đã dừng theo yêu cầu")
            evict: list[WireGuardTunnel] = []
            conf_path = ""
            existing: WireGuardTunnel | None = None
            ref_now = 0
            reuse_uses = 0
            reuse_ok = 0
            reuse_rested = 0.0
            need_hub_lease = False
            eligible_map: dict[str, str] = {}

            eff_max, acct_caps, b_snap = self._get_budget_limits()
            other_names = {str(x).strip().lower() for x in (b_snap.get("other_tunnel_names") or []) if str(x).strip()}
            budget_wait_msg = ""
            pacing_wait_msg = ""

            with self._cond:
                self._ensure_heartbeat_started_locked()
                now_t = time.time()
                if self._cooldown_until > now_t and not self._has_healthy_live_tunnel_locked():
                    wait_chunk = min(0.5, self._cooldown_until - now_t)
                    self._cond.wait(timeout=max(0.1, wait_chunk))
                    continue

                if eff_max <= 0:
                    evict.extend(self._reconcile_budget_locked(0, acct_caps))
                    if not self._tunnels:
                        if (now_t - self._budget_warn_ts) >= 30.0:
                            self._budget_warn_ts = now_t
                            other_txt = b_snap.get("other_tools_summary") or f"tool khác: {b_snap.get('other_effective', 0)}"
                            budget_wait_msg = (
                                f"[VPN Budget] Máy đang dùng đủ {b_snap.get('max_vpns', 6)}/{b_snap.get('max_vpns', 6)} VPN "
                                f"({other_txt}) -> Reg MuseAcc tạm chờ trống slot (không vượt trần 6 VPN/máy)..."
                            )
                        if not evict:
                            self._cond.wait(timeout=1.5)
                            continue

                hub_down = self._hub_lease_enabled() and now_t < self._hub_unavail_until
                use_hub = eff_max > 0 and self._hub_lease_enabled() and now_t >= self._hub_busy_until and not hub_down
                if use_hub:
                    # 1) Don tunnel chet/idle va ha bot neu vuot tran 6 VPN/may
                    for cp in list(self._tunnels.keys()):
                        t = self._tunnels[cp]
                        if self._refs.get(cp, 0) <= 0 and (cp in self._poisoned or not t.is_alive()):
                            self._tunnels.pop(cp, None)
                            self._refs.pop(cp, None)
                            self._last_used.pop(cp, None)
                            self._poisoned.discard(cp)
                            evict.append(t)
                    evict.extend(self._reconcile_budget_locked(eff_max, acct_caps))

                    live_slots_pre = len(self._tunnels) + len(self._starting) + self._pending_hub_starts
                    starting_slots_pre = len(self._starting) + self._pending_hub_starts
                    can_open_hub = live_slots_pre < eff_max and starting_slots_pre < self.MAX_CONCURRENT_STARTS

                    ready_cp, ready_t = self._pick_ready_idle_tunnel_locked(
                        tried,
                        now_t,
                        prefer_avoid=avoid_set,
                        skip_avoid_if_can_open_new=can_open_hub,
                    )
                    if ready_t is not None:
                        conf_path, existing, ref_now = ready_cp, ready_t, 1
                        reuse_uses = self._uses.get(conf_path, 0)
                        reuse_ok = self._ok_hits.get(conf_path, 0)
                        reuse_rested = self._last_rest_before_job.get(conf_path, 0.0)

                    if existing is None:
                        live_slots = len(self._tunnels) + len(self._starting) + self._pending_hub_starts
                        starting_slots = len(self._starting) + self._pending_hub_starts
                        if live_slots >= eff_max:
                            idle_thresh = max(self.IDLE_ROTATE_SECONDS, self.tunnel_cooldown_sec)
                            idle_confs = [
                                cp for cp, _t in self._tunnels.items()
                                if self._refs.get(cp, 0) <= 0
                                and (now_t - self._last_used.get(cp, 0.0)) >= idle_thresh
                            ]
                            if idle_confs:
                                oldest = min(idle_confs, key=lambda cp: self._last_used.get(cp, 0.0))
                                old_t = self._tunnels.pop(oldest, None)
                                self._refs.pop(oldest, None)
                                self._last_used.pop(oldest, None)
                                self._poisoned.discard(oldest)
                                if old_t is not None:
                                    evict.append(old_t)
                                live_slots = len(self._tunnels) + len(self._starting) + self._pending_hub_starts

                        if live_slots < eff_max and starting_slots < self.MAX_CONCURRENT_STARTS:
                            own_acct_cnt: dict[str, int] = {}
                            for cp in list(self._tunnels.keys()) + list(self._starting):
                                ag = vpn_account_group(cp)
                                own_acct_cnt[ag] = own_acct_cnt.get(ag, 0) + 1
                            for cp in self.files:
                                ag = vpn_account_group(cp)
                                if self._is_acct_cooling_locked(ag, now_t):
                                    continue
                                if own_acct_cnt.get(ag, 0) >= acct_caps.get(ag, 0):
                                    continue
                                bn = os.path.basename(cp).lower()
                                if bn in other_names:
                                    continue
                                if (
                                    cp not in tried
                                    and cp not in self._banned
                                    and cp not in self._tunnels
                                    and cp not in self._starting
                                    and not self._is_cooling_locked(cp, now_t)
                                ):
                                    eligible_map[bn] = cp
                            if not eligible_map:
                                for cp in self.files:
                                    ag = vpn_account_group(cp)
                                    if self._is_acct_cooling_locked(ag, now_t):
                                        continue
                                    if own_acct_cnt.get(ag, 0) >= acct_caps.get(ag, 0):
                                        continue
                                    bn = os.path.basename(cp).lower()
                                    if bn in other_names:
                                        continue
                                    if (
                                        cp not in self._banned
                                        and cp not in self._tunnels
                                        and cp not in self._starting
                                        and not self._is_cooling_locked(cp, now_t)
                                    ):
                                        eligible_map[bn] = cp
                            if eligible_map:
                                self._pending_hub_starts += 1
                                need_hub_lease = True

                        if not need_hub_lease:
                            conf_path, existing, evict2 = self._select_candidate_locked(
                                tried,
                                allow_new_start=False,
                                eff_max=eff_max,
                                acct_caps=acct_caps,
                                other_names=other_names,
                                prefer_avoid=avoid_set,
                            )
                            evict.extend(evict2)
                            if not conf_path and existing is None:
                                if not evict:
                                    if (now_t - self._pacing_log_ts) >= 30.0:
                                        w_cd, w_nm, busy_c, cool_c = self._next_ready_wait_locked(now_t)
                                        if w_cd > 1.0:
                                            self._pacing_log_ts = now_t
                                            pacing_wait_msg = (
                                                f"[WG Pacing] {busy_c} VPN đang chạy, {cool_c} VPN đang nghỉ hạ nhiệt "
                                                f"(mở sớm nhất sau {int(round(w_cd))}s: {w_nm}) -> giữ luồng chờ, không dồn IP"
                                            )
                                        elif busy_c > 0:
                                            self._pacing_log_ts = now_t
                                            pacing_wait_msg = (
                                                f"[WG Pacing] Đủ {busy_c}/{eff_max} VPN đang chạy (tối đa 1 acc/VPN) -> giữ luồng chờ trống IP"
                                            )
                                    if (
                                        not pacing_wait_msg
                                        and not self._starting
                                        and not self._pending_hub_starts
                                        and (now_t - self._empty_fb_log_ts) >= 45.0
                                    ):
                                        self._empty_fb_log_ts = now_t
                                        pacing_wait_msg = self._format_no_candidate_msg_locked(
                                            now_t, eff_max, acct_caps, other_names, hub_down
                                        )
                                    if not pacing_wait_msg:
                                        self._cond.wait(timeout=0.5)
                                        continue
                            else:
                                ref_now = self._refs.get(conf_path, 1) if existing is not None else 0
                                if existing is not None:
                                    reuse_uses = self._uses.get(conf_path, 0)
                                    reuse_ok = self._ok_hits.get(conf_path, 0)
                                    reuse_rested = self._last_rest_before_job.get(conf_path, 0.0)
                elif eff_max > 0:
                    allow_local = (not self._hub_lease_enabled()) or hub_down
                    conf_path, existing, evict2 = self._select_candidate_locked(
                        tried,
                        allow_new_start=allow_local,
                        eff_max=eff_max,
                        acct_caps=acct_caps,
                        other_names=other_names,
                        prefer_avoid=avoid_set,
                    )
                    evict.extend(evict2)
                    if not conf_path and existing is None:
                        if not evict:
                            if (now_t - self._pacing_log_ts) >= 30.0:
                                w_cd, w_nm, busy_c, cool_c = self._next_ready_wait_locked(now_t)
                                if w_cd > 1.0:
                                    self._pacing_log_ts = now_t
                                    pacing_wait_msg = (
                                        f"[WG Pacing] {busy_c} VPN đang chạy, {cool_c} VPN đang nghỉ hạ nhiệt "
                                        f"(mở sớm nhất sau {int(round(w_cd))}s: {w_nm}) -> giữ luồng chờ, không dồn IP"
                                    )
                                elif busy_c > 0:
                                    self._pacing_log_ts = now_t
                                    pacing_wait_msg = (
                                        f"[WG Pacing] Đủ {busy_c}/{eff_max} VPN đang chạy (tối đa 1 acc/VPN) -> giữ luồng chờ trống IP"
                                    )
                            if (
                                not pacing_wait_msg
                                and not self._starting
                                and not self._pending_hub_starts
                                and (now_t - self._empty_fb_log_ts) >= 45.0
                            ):
                                self._empty_fb_log_ts = now_t
                                pacing_wait_msg = self._format_no_candidate_msg_locked(
                                    now_t, eff_max, acct_caps, other_names, hub_down
                                )
                            if not pacing_wait_msg:
                                self._cond.wait(timeout=0.5)
                                continue
                    else:
                        ref_now = self._refs.get(conf_path, 1) if existing is not None else 0
                        if existing is not None:
                            reuse_uses = self._uses.get(conf_path, 0)
                            reuse_ok = self._ok_hits.get(conf_path, 0)
                            reuse_rested = self._last_rest_before_job.get(conf_path, 0.0)

            if budget_wait_msg:
                self.log(budget_wait_msg)
            if pacing_wait_msg:
                self.log(pacing_wait_msg)
                with self._cond:
                    self._cond.wait(timeout=0.5)
                continue
            if evict:
                self._evict_tunnels(evict, reason="evicted")
            if eff_max <= 0 and existing is None and not need_hub_lease:
                time.sleep(0.5)
                continue

            if existing is not None:
                if ref_now > 1:
                    tag = f"dùng chung x{ref_now}"
                elif self.tunnel_cooldown_sec > 0:
                    tag = f"sau nghỉ {int(round(reuse_rested))}s, lượt #{reuse_uses + 1}/{self.MAX_TUNNEL_USES}, OK={reuse_ok}"
                else:
                    tag = f"tái dùng nhanh, lượt #{reuse_uses + 1}/{self.MAX_TUNNEL_USES}, OK={reuse_ok}"
                self.log(f"WG OK ({tag}): {existing.name} -> IP {existing.exit_ip} (local :{existing.port})")
                return existing

            if need_hub_lease:
                # Hub dem gop ca MuseAI + Reg MuseAcc theo cung client_id -> gui tran tong cua may (6),
                # con han muc rieng cua Reg (eff_max = 6 - MuseAI) da duoc khong che o local roi (tranh tru kep!).
                hub_client_cap = max(
                    1,
                    min(
                        self.MAX_CONCURRENT_TUNNELS,
                        int((b_snap or {}).get("max_vpns") or self.MAX_CONCURRENT_TUNNELS),
                    ),
                )
                chosen_name, st, wait_sec = self.lease_client.lease(
                    list(eligible_map.keys()),
                    shuffle=self.shuffle,
                    max_per_client=hub_client_cap,
                )
                evict_fb: list[WireGuardTunnel] = []
                cancel_lease_name = ""
                with self._cond:
                    self._pending_hub_starts = max(0, self._pending_hub_starts - 1)
                    if st == "leased" and chosen_name in eligible_map:
                        if self.stop_event and self.stop_event.is_set():
                            cancel_lease_name = chosen_name
                        else:
                            cp = eligible_map[chosen_name]
                            if cp not in self._tunnels and cp not in self._starting:
                                conf_path = cp
                                self._starting.add(conf_path)
                                self._leased_names.add(chosen_name)
                                self._ensure_heartbeat_started_locked()
                            else:
                                cancel_lease_name = chosen_name
                        self._cond.notify_all()
                    elif st == "busy":
                        # Hub da du slot toan he thong hoac tat ca file dang cooldown -> cho ngan (khong chia se de IP!)
                        self._hub_busy_until = time.time() + min(max(wait_sec, 2), 6)
                        has_live = bool(self._tunnels)
                        self._cond.notify_all()
                        if not has_live:
                            end_wait = time.time() + min(max(wait_sec, 2), 4)
                            while time.time() < end_wait:
                                if self.stop_event and self.stop_event.is_set():
                                    break
                                self._cond.wait(timeout=0.5)
                        continue
                    else:
                        # Hub 404/530/502 hoac tam mat mang -> tam backoff goi Hub 20s (tranh livelock spam 530) va du phong chon cuc bo
                        self._hub_unavail_until = max(self._hub_unavail_until, time.time() + 20.0)
                        conf_path, existing, evict_fb = self._select_candidate_locked(
                            tried,
                            allow_new_start=True,
                            eff_max=eff_max,
                            acct_caps=acct_caps,
                            other_names=other_names,
                            prefer_avoid=avoid_set,
                        )
                        ref_now = self._refs.get(conf_path, 1) if existing is not None else 0
                        if existing is not None:
                            reuse_uses = self._uses.get(conf_path, 0)
                            reuse_ok = self._ok_hits.get(conf_path, 0)
                            reuse_rested = self._last_rest_before_job.get(conf_path, 0.0)
                        self._cond.notify_all()
                if cancel_lease_name:
                    try:
                        self.lease_client.release([cancel_lease_name], cooldown_sec=0, reason="cancelled")
                    except Exception:
                        pass
                if evict_fb:
                    self._evict_tunnels(evict_fb, reason="evicted")
                if existing is not None:
                    if ref_now > 1:
                        tag = f"dùng chung x{ref_now}"
                    elif self.tunnel_cooldown_sec > 0:
                        tag = f"sau nghỉ {int(round(reuse_rested))}s, lượt #{reuse_uses + 1}/{self.MAX_TUNNEL_USES}, OK={reuse_ok}"
                    else:
                        tag = f"tái dùng nhanh, lượt #{reuse_uses + 1}/{self.MAX_TUNNEL_USES}, OK={reuse_ok}"
                    self.log(f"WG OK ({tag}): {existing.name} -> IP {existing.exit_ip} (local :{existing.port})")
                    return existing
                if not conf_path:
                    fb_empty_msg = ""
                    with self._cond:
                        now_fb = time.time()
                        if (
                            not self._starting
                            and not self._pending_hub_starts
                            and (now_fb - self._empty_fb_log_ts) >= 45.0
                        ):
                            self._empty_fb_log_ts = now_fb
                            fb_empty_msg = self._format_no_candidate_msg_locked(
                                now_fb, eff_max, acct_caps, other_names, hub_down=True
                            )
                        if not (self.stop_event and self.stop_event.is_set()):
                            self._cond.wait(timeout=1.5)
                    if fb_empty_msg:
                        self.log(fb_empty_msg)
                    continue

            if not conf_path:
                with self._cond:
                    if not (self.stop_event and self.stop_event.is_set()):
                        self._cond.wait(timeout=0.5)
                continue

            attempts += 1
            tried.add(conf_path)
            tunnel = WireGuardTunnel(conf_path, self.exe_path, timeout=self.timeout)
            with self._cond:
                self._starting_tunnels[conf_path] = tunnel
            try:
                exit_ip = tunnel.start(stop_event=self.stop_event, on_spawn=self._sync_budget_slots)
                with self._cond:
                    self._starting.discard(conf_path)
                    self._starting_tunnels.pop(conf_path, None)
                    self._poisoned.discard(conf_path)
                    self._tunnels[conf_path] = tunnel
                    self._refs[conf_path] = 1
                    self._uses[conf_path] = 0
                    self._gate_hits[conf_path] = 0
                    self._start_fails[conf_path] = 0
                    ag_ok = vpn_account_group(conf_path)
                    self._acct_consec_fails[ag_ok] = 0
                    self._acct_cooldown_until.pop(ag_ok, None)
                    self._last_used[conf_path] = time.time()
                    self._last_rest_before_job[conf_path] = 0.0
                    self._consec_start_fails = 0
                    self._cooldown_until = 0.0
                    self._ensure_heartbeat_started_locked()
                    self._cond.notify_all()
                self._sync_budget_slots()
                self.log(f"WG OK (mới, lượt #1/{self.MAX_TUNNEL_USES}): {tunnel.name} -> IP {exit_ip} (local :{tunnel.port})")
                return tunnel
            except WGError as exc:
                last_err = exc
                cooldown_msg = ""
                acct_cd_msg = ""
                start_ban_msg = ""
                with self._cond:
                    self._starting.discard(conf_path)
                    self._starting_tunnels.pop(conf_path, None)
                    self._consec_start_fails += 1
                    sf_cnt = self._start_fails.get(conf_path, 0) + 1
                    self._start_fails[conf_path] = sf_cnt
                    # Tam nghi tang dan cho file .conf vua loi ket noi (45s -> 90s -> 135s -> 180s -> toi da 210s > 180s UDP timeout ProtonVPN)
                    fail_cd = min(45.0 * sf_cnt, 210.0)
                    now_fail = time.time()
                    fail_cd_until = now_fail + fail_cd
                    if fail_cd_until > self._tunnel_cooldown_until.get(conf_path, 0.0):
                        self._tunnel_cooldown_until[conf_path] = fail_cd_until
                    ag_fail = vpn_account_group(conf_path)
                    ac_sf = self._acct_consec_fails.get(ag_fail, 0) + 1
                    self._acct_consec_fails[ag_fail] = ac_sf
                    if ac_sf >= 3:
                        ac_step = 1 + (ac_sf - 3) // 2
                        ac_wait = min(60.0 * ac_step, 195.0)
                        ac_until = now_fail + ac_wait
                        if ac_until > self._acct_cooldown_until.get(ag_fail, 0.0):
                            self._acct_cooldown_until[ag_fail] = ac_until
                        if self._acct_cooldown_until[ag_fail] > self._acct_cooldown_logged_until.get(ag_fail, 0.0) + 1.0:
                            self._acct_cooldown_logged_until[ag_fail] = self._acct_cooldown_until[ag_fail]
                            acct_cd_msg = (
                                f"WG [{ag_fail}]: lỗi kết nối {ac_sf} lần liên tiếp -> tạm nghỉ {int(ac_wait)}s "
                                f"cho ProtonVPN [{ag_fail}] nhả slot UDP cũ (chống spam kết nối)..."
                            )
                    if (
                        sf_cnt >= self.MAX_START_FAILS_BEFORE_BAN
                        and self._ok_hits.get(conf_path, 0) == 0
                        and (len(self.files) - len(self._banned)) > self.max_tunnels
                    ):
                        self._banned.add(conf_path)
                        start_ban_msg = f"WG cách ly cả phiên (lỗi kết nối {sf_cnt} lần / 0 OK): {tunnel.name}"
                    if self._consec_start_fails >= 4 and not self._has_healthy_live_tunnel_locked():
                        step = 1 + (self._consec_start_fails - 4) // 4
                        wait_s = min(60.0 * step, 195.0)
                        target_ts = now_fail + wait_s
                        if target_ts > self._cooldown_until:
                            self._cooldown_until = target_ts
                        if self._cooldown_until > self._cooldown_logged_until + 1.0:
                            self._cooldown_logged_until = self._cooldown_until
                            cooldown_msg = (
                                f"WG: ProtonVPN đang đầy 10 kết nối (hoặc máy khác đang chiếm slot) -> "
                                f"tạm nghỉ {int(wait_s)}s cho phiên UDP cũ nhả slot rồi tự thử lại..."
                            )
                    self._cond.notify_all()
                self._sync_budget_slots()
                self._release_hub_lease(conf_path, cooldown_sec=int(max(45, fail_cd)), reason="start_failed")
                cd_note = f" [nghỉ tạm {int(fail_cd)}s]" if not start_ban_msg else ""
                self.log(f"WG lỗi ({attempts}/{limit}): {exc}{cd_note}")
                if start_ban_msg:
                    self.log(start_ban_msg)
                if acct_cd_msg:
                    self.log(acct_cd_msg)
                if cooldown_msg:
                    self.log(cooldown_msg)
            except BaseException:
                with self._cond:
                    self._starting.discard(conf_path)
                    self._starting_tunnels.pop(conf_path, None)
                    self._cond.notify_all()
                self._sync_budget_slots()
                self._release_hub_lease(conf_path, cooldown_sec=30, reason="start_aborted")
                raise
        raise WGError(f"Không bật được WireGuard sau {limit} file .conf: {last_err}")

    def release(
        self,
        tunnel: WireGuardTunnel | None,
        reusable: bool = False,
        gate_hit: bool = False,
        age_gate: bool = False,
        checkpoint_hit: bool = False,
        waitlist_hit: bool = False,
        succeeded: bool = False,
    ) -> None:
        if tunnel is None:
            return
        to_stop: WireGuardTunnel | None = None
        banned_msg = ""
        rotate_msg = ""
        rest_msg = ""
        ban_persist_name = ""
        ban_persist_reason = ""
        eff_max, acct_caps, _b_snap = self._get_budget_limits()
        with self._cond:
            cp = tunnel.conf_path
            cur = self._tunnels.get(cp)
            if cur is tunnel:
                now_t = time.time()
                new_ref = max(0, self._refs.get(cp, 1) - 1)
                self._refs[cp] = new_ref
                self._last_used[cp] = now_t
                self._last_release_at[cp] = now_t
                uses_now = self._uses.get(cp, 0) + 1
                self._uses[cp] = uses_now
                if self.tunnel_cooldown_sec > 0.0:
                    self._tunnel_cooldown_until[cp] = now_t + self.tunnel_cooldown_sec
                if succeeded:
                    self._ok_hits[cp] = self._ok_hits.get(cp, 0) + 1
                ok_cnt = self._ok_hits.get(cp, 0)
                rest_before = self._last_rest_before_job.get(cp, 0.0)
                rest_txt = f"nghỉ trước={int(round(rest_before))}s" if uses_now > 1 else "lượt đầu"
                if age_gate:
                    self._age_hits[cp] = self._age_hits.get(cp, 0) + 1
                    age_cnt = self._age_hits[cp]
                    # Dinh age_gate -> ngat ngay; chi cach ly ca phien neu 0 OK hoac dinh >=3 lan (tranh ban oan IP 39 OK vi 1 lan age_gate!)
                    self._poisoned.add(cp)
                    if (ok_cnt == 0 or age_cnt >= 3) and (len(self.files) - len(self._banned) > self.max_tunnels):
                        self._banned.add(cp)
                        banned_msg = f"WG LOẠI NGAY (age_gate #{age_cnt}): {tunnel.name} (IP={tunnel.exit_ip}, OK phiên={ok_cnt}) -> ngắt & đổi IP khác"
                        if ok_cnt == 0:
                            ban_persist_name = tunnel.name.lower()
                            ban_persist_reason = "age_gate"
                    else:
                        cool_ag = max(self.tunnel_cooldown_sec, 180.0)
                        self._tunnel_cooldown_until[cp] = max(self._tunnel_cooldown_until.get(cp, 0.0), now_t + cool_ag)
                        banned_msg = (
                            f"WG dính age_gate #{age_cnt} ({tunnel.name}, IP={tunnel.exit_ip}, OK phiên={ok_cnt}) "
                            f"-> ngắt & nghỉ {int(cool_ag)}s xoay IP khác (giữ lại IP đã nhiều OK)"
                        )
                if waitlist_hit:
                    self._waitlist_hits[cp] = self._waitlist_hits.get(cp, 0) + 1
                    wl_cnt = self._waitlist_hits[cp]
                    # Dinh danh sach cho (chan vung quoc gia) -> ngat ngay; chi cach ly ca phien neu 0 OK hoac >=2 lan
                    self._poisoned.add(cp)
                    if not banned_msg:
                        if (ok_cnt == 0 or wl_cnt >= 2) and (len(self.files) - len(self._banned) > self.max_tunnels):
                            self._banned.add(cp)
                            banned_msg = f"WG LOẠI NGAY (waitlist #{wl_cnt}/chặn vùng): {tunnel.name} (IP={tunnel.exit_ip}, OK phiên={ok_cnt}) -> ngắt & đổi IP khác"
                            if ok_cnt == 0:
                                ban_persist_name = tunnel.name.lower()
                                ban_persist_reason = "waitlist"
                        else:
                            cool_wl = max(self.tunnel_cooldown_sec, 180.0)
                            self._tunnel_cooldown_until[cp] = max(self._tunnel_cooldown_until.get(cp, 0.0), now_t + cool_wl)
                            banned_msg = (
                                f"WG dính waitlist #{wl_cnt} ({tunnel.name}, IP={tunnel.exit_ip}, OK phiên={ok_cnt}) "
                                f"-> ngắt & nghỉ {int(cool_wl)}s xoay IP khác"
                            )
                if checkpoint_hit:
                    self._checkpoint_hits[cp] = self._checkpoint_hits.get(cp, 0) + 1
                    cp_cnt = self._checkpoint_hits[cp]
                    # Dinh checkpoint (giet vinh vien Gmail!) -> NGAT NGAY tunnel va cach ly ca phien neu 0 OK hoac >=2 lan
                    self._poisoned.add(cp)
                    if not banned_msg:
                        if (ok_cnt == 0 or cp_cnt >= 2) and (len(self.files) - len(self._banned) > self.max_tunnels):
                            self._banned.add(cp)
                            banned_msg = (
                                f"WG CÁCH LY NGAY (checkpoint #{cp_cnt}, dùng={uses_now}, OK phiên={ok_cnt}, {rest_txt}, IP={tunnel.exit_ip}): "
                                f"{tunnel.name} -> ngắt & đổi IP khác (bảo vệ Gmail)"
                            )
                        else:
                            banned_msg = (
                                f"WG dính checkpoint #{cp_cnt} ({tunnel.name}, IP={tunnel.exit_ip}, dùng={uses_now}, OK phiên={ok_cnt}, {rest_txt}) "
                                "-> ngắt tunnel ngay & xoay IP khác"
                            )
                if gate_hit:
                    self._gate_hits[cp] = self._gate_hits.get(cp, 0) + 1
                    self._total_gate_hits[cp] = self._total_gate_hits.get(cp, 0) + 1
                    if (
                        not banned_msg
                        and self._total_gate_hits[cp] >= 2
                        and ok_cnt == 0
                        and len(self.files) - len(self._banned) > self.max_tunnels
                    ):
                        self._banned.add(cp)
                        self._poisoned.add(cp)
                        banned_msg = f"WG cách ly cả phiên: {tunnel.name} (dính chặn/gate {self._total_gate_hits[cp]} lần / 0 OK)"
                elif reusable:
                    self._gate_hits[cp] = 0
                if not reusable:
                    self._poisoned.add(cp)
                elif (
                    len(self.files) > self.max_tunnels
                    and (uses_now >= self.MAX_TUNNEL_USES or self._gate_hits.get(cp, 0) >= self.MAX_GATE_HITS)
                    and (now_t - self._last_rotation_at) >= self.ROTATE_PACE_SECONDS
                ):
                    # Xoay vong em sang IP khac trong danh sach (cach nhau >= 95s de khong vuot tran 10 ket noi ProtonVPN)
                    self._poisoned.add(cp)
                    self._last_rotation_at = now_t
                    if not banned_msg:
                        rotate_msg = (
                            f"WG xoay vòng êm (đủ {uses_now}/{self.MAX_TUNNEL_USES} lượt, OK phiên={ok_cnt}): "
                            f"{tunnel.name} ({tunnel.exit_ip}) -> ngắt & đổi IP khác"
                        )
                ag_now = vpn_account_group(cp)
                own_ag_now = sum(1 for k in self._tunnels if vpn_account_group(k) == ag_now)
                over_budget = len(self._tunnels) > eff_max or own_ag_now > acct_caps.get(ag_now, 0)
                should_drop = (
                    new_ref == 0
                    and (
                        over_budget
                        or cp in self._poisoned
                        or cp in self._banned
                        or not tunnel.is_alive()
                        or bool(self.stop_event and self.stop_event.is_set())
                    )
                )
                if should_drop:
                    self._tunnels.pop(cp, None)
                    self._refs.pop(cp, None)
                    self._uses.pop(cp, None)
                    self._gate_hits.pop(cp, None)
                    self._last_used.pop(cp, None)
                    self._poisoned.discard(cp)
                    to_stop = tunnel
                elif new_ref == 0 and self.tunnel_cooldown_sec > 0.0:
                    outcome = "OK" if succeeded else "lỗi nhẹ"
                    rest_msg = (
                        f"WG nghỉ {int(round(self.tunnel_cooldown_sec))}s sau {outcome} "
                        f"(dùng {uses_now}/{self.MAX_TUNNEL_USES}, OK={ok_cnt}): {tunnel.name} ({tunnel.exit_ip})"
                    )
            else:
                to_stop = tunnel
            self._cond.notify_all()
        if banned_msg:
            self.log(banned_msg)
        elif rotate_msg:
            self.log(rotate_msg)
        elif rest_msg:
            self.log(rest_msg)
        if ban_persist_name and self.on_ban is not None:
            try:
                self.on_ban(ban_persist_name, ban_persist_reason or "age_gate")
            except Exception:
                pass
        if to_stop is not None:
            try:
                to_stop.stop()
            except Exception:
                pass
            self._release_hub_lease(to_stop.conf_path, cooldown_sec=190, reason="closed")
            self._sync_budget_slots()

    def close_all(self) -> None:
        self._hb_stop.set()
        with self._cond:
            tunnels = list(self._tunnels.values()) + list(self._starting_tunnels.values())
            leased_snapshot = sorted(self._leased_names)
            self._tunnels.clear()
            self._starting_tunnels.clear()
            self._refs.clear()
            self._uses.clear()
            self._gate_hits.clear()
            self._waitlist_hits.clear()
            self._start_fails.clear()
            self._acct_consec_fails.clear()
            self._acct_cooldown_until.clear()
            self._acct_cooldown_logged_until.clear()
            self._hub_unavail_until = 0.0
            self._last_used.clear()
            self._last_release_at.clear()
            self._last_rest_before_job.clear()
            self._tunnel_cooldown_until.clear()
            self._poisoned.clear()
            self._starting.clear()
            self._leased_names.clear()
            self._pending_hub_starts = 0
            self._cond.notify_all()
        for t in tunnels:
            try:
                t.stop()
            except Exception:
                pass
        try:
            vpn_budget.clear_owner(self._budget_owner)
        except Exception:
            pass
        if leased_snapshot and self._hub_lease_enabled():
            try:
                self.lease_client.release(vpn_names=leased_snapshot, release_all=False, cooldown_sec=190, reason="shutdown")
            except Exception:
                pass
