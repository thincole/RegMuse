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
        found: list[str] = []
        for entry in sorted(os.listdir(src), key=lambda s: s.lower()):
            if entry.lower().endswith(".conf"):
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

    def start(self, stop_event: threading.Event | None = None) -> str:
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


class WireGuardPool:
    """Quan ly danh sach file .conf ProtonVPN cho nhieu luong song song.

    - Moi file .conf chi mo TOI DA 1 tien trinh wireproxy.exe (tranh dung PrivateKey bi ProtonVPN da).
    - Gioi han toi da `max_tunnels` tunnel song song (mac dinh 8, duoi nguong 10 ket noi/tai khoan ProtonVPN).
    - Khi so luong > so file .conf (VD 10 luong tren 7 IP ngon), cac luong duoc chia se chung cong HTTP proxy
      cua tunnel da bat (ref-counted) thay vi tao ket noi WireGuard trung lap.
    """

    MAX_CONCURRENT_TUNNELS = 3
    MAX_CONCURRENT_STARTS = 2
    IDLE_ROTATE_SECONDS = 185.0
    MAX_TUNNEL_USES = 20
    MAX_GATE_HITS = 3
    ROTATE_PACE_SECONDS = 95.0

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
    ) -> None:
        self.wg_source = wg_source
        self.wireproxy_pref = wireproxy_exe
        self.timeout = max(8.0, float(timeout))
        self.shuffle = shuffle
        self.selected_files = [str(x).strip().lower() for x in (selected_files or []) if str(x).strip()]
        self.log: Log = log or (lambda *_: None)
        self.stop_event = stop_event
        self.max_tunnels = max(1, min(int(max_tunnels or self.MAX_CONCURRENT_TUNNELS), self.MAX_CONCURRENT_TUNNELS))
        self.exe_path = ""
        self.files: list[str] = []
        self._cursor = 0
        self._tunnels: dict[str, WireGuardTunnel] = {}
        self._refs: dict[str, int] = {}
        self._uses: dict[str, int] = {}
        self._gate_hits: dict[str, int] = {}
        self._total_gate_hits: dict[str, int] = {}
        self._age_hits: dict[str, int] = {}
        self._ok_hits: dict[str, int] = {}
        self._banned: set[str] = set()
        self._last_used: dict[str, float] = {}
        self._last_rotation_at = 0.0
        self._poisoned: set[str] = set()
        self._starting: set[str] = set()
        self._consec_start_fails = 0
        self._cooldown_until = 0.0
        self._cooldown_logged_until = 0.0
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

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

    def _select_candidate_locked(self, tried: set[str]) -> tuple[str, WireGuardTunnel | None, list[WireGuardTunnel]]:
        """Chon file .conf toi uu duoi lock. Tra ve (conf_path, existing_tunnel_or_None, tunnels_to_evict)."""
        if not self.files:
            raise WGError("Không có file .conf WireGuard nào")
        n = len(self.files)
        evict: list[WireGuardTunnel] = []

        # Don cac tunnel da chet hoac bi danh dau loi khi ref == 0
        for cp in list(self._tunnels.keys()):
            t = self._tunnels[cp]
            if self._refs.get(cp, 0) <= 0 and (cp in self._poisoned or not t.is_alive()):
                self._tunnels.pop(cp, None)
                self._refs.pop(cp, None)
                self._last_used.pop(cp, None)
                self._poisoned.discard(cp)
                evict.append(t)

        # 1) Uu tien file chua co ai dang dung (ref == 0, khong dang start) va chua thu
        #    Uu tien tunnel da am san truoc neu dang dung dung danh sach nho, hoac quay vong deu
        for offset in range(n):
            idx = (self._cursor + offset) % n
            cand = self.files[idx]
            if cand in tried or cand in self._starting or cand in self._banned:
                continue
            if self._refs.get(cand, 0) == 0:
                existing = self._tunnels.get(cand)
                if existing is not None and existing.is_alive() and cand not in self._poisoned:
                    self._cursor = (idx + 1) % n
                    self._refs[cand] = 1
                    self._last_used[cand] = time.time()
                    return cand, existing, evict
                # Muon mo moi -> kiem tra nguong max_tunnels (tranh vuot 10 ket noi ProtonVPN va 180s UDP zombie timeout)
                live_slots = len(self._tunnels) + len(self._starting)
                if live_slots >= self.max_tunnels:
                    now_t = time.time()
                    idle_confs = [
                        cp for cp, t in self._tunnels.items()
                        if self._refs.get(cp, 0) <= 0
                        and cp != cand
                        and (now_t - self._last_used.get(cp, 0.0)) >= self.IDLE_ROTATE_SECONDS
                    ]
                    if idle_confs:
                        oldest = min(idle_confs, key=lambda cp: self._last_used.get(cp, 0.0))
                        old_t = self._tunnels.pop(oldest, None)
                        self._refs.pop(oldest, None)
                        self._last_used.pop(oldest, None)
                        self._poisoned.discard(oldest)
                        if old_t is not None:
                            evict.append(old_t)
                        live_slots = len(self._tunnels) + len(self._starting)
                if live_slots < self.max_tunnels and len(self._starting) < self.MAX_CONCURRENT_STARTS:
                    self._cursor = (idx + 1) % n
                    self._starting.add(cand)
                    return cand, None, evict

        # 2) Tat ca slot dang ban (VD 10 luong tren 7 file .conf, hoac da cham 8 tunnel)
        #    -> Chia se tunnel dang song it luong dung nhat (KHONG bao gio mo trung PrivateKey!)
        live_candidates = [
            cp for cp in self.files
            if cp not in tried
            and cp not in self._banned
            and cp in self._tunnels
            and cp not in self._poisoned
            and self._tunnels[cp].is_alive()
        ]
        if not live_candidates:
            live_candidates = [
                cp for cp in self.files
                if cp not in self._banned and cp in self._tunnels and cp not in self._poisoned and self._tunnels[cp].is_alive()
            ]
        if live_candidates:
            best = min(live_candidates, key=lambda cp: (self._refs.get(cp, 0), self._last_used.get(cp, 0.0)))
            # Neu cac tunnel khac van dang bat tay (_starting) ma tunnel nay da co >=2 luong -> cho vai giay de chia deu x2/tunnel, tranh don x10 vao 1 IP
            if self._starting and self._refs.get(best, 0) >= 2:
                return "", None, evict
            self._refs[best] = self._refs.get(best, 0) + 1
            self._last_used[best] = time.time()
            return best, self._tunnels[best], evict

        # 3) Co file dang start hoac tat ca tunnel dang cho dong (poisoned/ref>0) -> cho ngan
        if self._starting or len(self._tunnels) >= min(n, self.max_tunnels):
            return "", None, evict

        # 4) Fallback cuoi: chi mo file chua co trong _tunnels/_starting (giu tran MAX_CONCURRENT_STARTS)
        if len(self._starting) < self.MAX_CONCURRENT_STARTS:
            for offset in range(n):
                idx = (self._cursor + offset) % n
                cand = self.files[idx]
                if cand not in self._tunnels and cand not in self._starting:
                    self._cursor = (idx + 1) % n
                    self._starting.add(cand)
                    return cand, None, evict
        return "", None, evict

    def acquire(self, max_tries: int | None = None, exclude: set[str] | None = None) -> WireGuardTunnel:
        if not self.exe_path or not self.files:
            self.validate()
        limit = max_tries if max_tries is not None else min(len(self.files), 4)
        limit = max(1, limit)
        tried: set[str] = set(exclude or ())
        last_err: Exception | None = None

        attempts = 0
        while attempts < limit:
            if self.stop_event and self.stop_event.is_set():
                raise WGError("Đã dừng theo yêu cầu")
            evict: list[WireGuardTunnel] = []
            with self._cond:
                now_t = time.time()
                if self._cooldown_until > now_t and not self._tunnels:
                    wait_chunk = min(0.5, self._cooldown_until - now_t)
                    self._cond.wait(timeout=max(0.1, wait_chunk))
                    continue
                conf_path, existing, evict = self._select_candidate_locked(tried)
                if not conf_path and existing is None:
                    self._cond.wait(timeout=0.5)
                    continue
                ref_now = self._refs.get(conf_path, 1) if existing is not None else 0

            for old_t in evict:
                try:
                    old_t.stop()
                except Exception:
                    pass

            if existing is not None:
                tag = f"dùng chung x{ref_now}" if ref_now > 1 else "tái dùng nhanh"
                self.log(f"WG OK ({tag}): {existing.name} -> IP {existing.exit_ip} (local :{existing.port})")
                return existing

            attempts += 1
            tried.add(conf_path)
            tunnel = WireGuardTunnel(conf_path, self.exe_path, timeout=self.timeout)
            try:
                exit_ip = tunnel.start(stop_event=self.stop_event)
                with self._cond:
                    self._starting.discard(conf_path)
                    self._poisoned.discard(conf_path)
                    self._tunnels[conf_path] = tunnel
                    self._refs[conf_path] = 1
                    self._uses[conf_path] = 0
                    self._gate_hits[conf_path] = 0
                    self._last_used[conf_path] = time.time()
                    self._consec_start_fails = 0
                    self._cooldown_until = 0.0
                    self._cond.notify_all()
                self.log(f"WG OK: {tunnel.name} -> IP {exit_ip} (local :{tunnel.port})")
                return tunnel
            except WGError as exc:
                last_err = exc
                cooldown_msg = ""
                with self._cond:
                    self._starting.discard(conf_path)
                    self._consec_start_fails += 1
                    if self._consec_start_fails >= 4 and not self._tunnels:
                        step = 1 + (self._consec_start_fails - 4) // 4
                        wait_s = min(45.0 * step, 120.0)
                        target_ts = time.time() + wait_s
                        if target_ts > self._cooldown_until:
                            self._cooldown_until = target_ts
                        if self._cooldown_until > self._cooldown_logged_until + 1.0:
                            self._cooldown_logged_until = self._cooldown_until
                            cooldown_msg = (
                                f"WG: ProtonVPN đang đầy 10 kết nối (hoặc máy khác đang chiếm slot) -> "
                                f"tạm nghỉ {int(wait_s)}s cho phiên UDP cũ nhả slot rồi tự thử lại..."
                            )
                    self._cond.notify_all()
                self.log(f"WG lỗi ({attempts}/{limit}): {exc}")
                if cooldown_msg:
                    self.log(cooldown_msg)
        raise WGError(f"Không bật được WireGuard sau {limit} file .conf: {last_err}")

    def release(
        self,
        tunnel: WireGuardTunnel | None,
        reusable: bool = False,
        gate_hit: bool = False,
        age_gate: bool = False,
        succeeded: bool = False,
    ) -> None:
        if tunnel is None:
            return
        to_stop: WireGuardTunnel | None = None
        banned_msg = ""
        with self._cond:
            cp = tunnel.conf_path
            cur = self._tunnels.get(cp)
            if cur is tunnel:
                now_t = time.time()
                new_ref = max(0, self._refs.get(cp, 1) - 1)
                self._refs[cp] = new_ref
                self._last_used[cp] = now_t
                self._uses[cp] = self._uses.get(cp, 0) + 1
                if succeeded:
                    self._ok_hits[cp] = self._ok_hits.get(cp, 0) + 1
                if age_gate:
                    self._age_hits[cp] = self._age_hits.get(cp, 0) + 1
                    # IP dinh age_gate >=2 lan ma chua tao duoc acc nao -> cach ly ca phien (tranh dot slot Gmail)
                    if (
                        self._age_hits[cp] >= 2
                        and self._ok_hits.get(cp, 0) == 0
                        and len(self.files) - len(self._banned) > self.max_tunnels
                    ):
                        self._banned.add(cp)
                        self._poisoned.add(cp)
                        banned_msg = f"WG cách ly cả phiên: {tunnel.name} (dính age_gate {self._age_hits[cp]} lần / 0 OK)"
                if gate_hit:
                    self._gate_hits[cp] = self._gate_hits.get(cp, 0) + 1
                    self._total_gate_hits[cp] = self._total_gate_hits.get(cp, 0) + 1
                    if (
                        not banned_msg
                        and self._total_gate_hits[cp] >= 3
                        and self._ok_hits.get(cp, 0) == 0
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
                    and (self._uses[cp] >= self.MAX_TUNNEL_USES or self._gate_hits.get(cp, 0) >= self.MAX_GATE_HITS)
                    and (now_t - self._last_rotation_at) >= self.ROTATE_PACE_SECONDS
                ):
                    # Xoay vong em sang IP khac trong danh sach (cach nhau >= 75s de khong vuot tran 10 ket noi ProtonVPN)
                    self._poisoned.add(cp)
                    self._last_rotation_at = now_t
                should_drop = (
                    new_ref == 0
                    and (
                        cp in self._poisoned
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
            else:
                to_stop = tunnel
            self._cond.notify_all()
        if banned_msg:
            self.log(banned_msg)
        if to_stop is not None:
            try:
                to_stop.stop()
            except Exception:
                pass

    def close_all(self) -> None:
        with self._cond:
            tunnels = list(self._tunnels.values())
            self._tunnels.clear()
            self._refs.clear()
            self._uses.clear()
            self._gate_hits.clear()
            self._last_used.clear()
            self._poisoned.clear()
            self._starting.clear()
            self._cond.notify_all()
        for t in tunnels:
            try:
                t.stop()
            except Exception:
                pass
