"""Quan ly ket noi ProtonVPN qua file .ovpn va openvpn.exe (Windows)."""
from __future__ import annotations

import atexit
import ctypes
import ipaddress
import os
import queue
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

DEFAULT_OPENVPN_PATHS = (
    r"C:\Program Files\OpenVPN\bin\openvpn.exe",
    r"C:\Program Files (x86)\OpenVPN\bin\openvpn.exe",
)

IP_CHECK_URLS = (
    "https://api.ipify.org",
    "https://ifconfig.me/ip",
    "https://icanhazip.com",
)

LINUX_SCRIPT_RE = re.compile(
    r"^\s*(up|down|route-up|route-pre-down)\s+/(etc|usr)/",
    re.IGNORECASE,
)
AUTH_LINE_RE = re.compile(r"^\s*auth-user-pass(\s|$)", re.IGNORECASE)
AUTH_WITH_FILE_RE = re.compile(r"^\s*auth-user-pass\s+\S+", re.IGNORECASE)
INLINE_OPEN_RE = re.compile(r"^\s*<([a-z0-9_-]+)>\s*$", re.IGNORECASE)
INLINE_CLOSE_RE = re.compile(r"^\s*</([a-z0-9_-]+)>\s*$", re.IGNORECASE)


class VPNError(RuntimeError):
    """Loi ket noi hoac cau hinh OpenVPN."""


class VPNAuthError(VPNError):
    """Sai OpenVPN username/password (AUTH_FAILED)."""


def is_admin() -> bool:
    """Kiem tra tien trinh hien tai co quyen Administrator khong."""
    if os.name == "nt":
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    try:
        return os.geteuid() == 0  # type: ignore[attr-defined]
    except Exception:
        return False


def find_openvpn(preferred: str = "") -> str:
    """Tim file openvpn.exe tren may."""
    candidates: list[str] = []
    if preferred and preferred.strip():
        candidates.append(preferred.strip().strip('"'))
    found_in_path = shutil.which("openvpn")
    if found_in_path:
        candidates.append(found_in_path)
    candidates.extend(DEFAULT_OPENVPN_PATHS)
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return ""


def list_ovpn_files(path_or_dir: str) -> list[str]:
    """Liet ke tat ca file .ovpn (ho tro truyen 1 file hoac 1 thu muc)."""
    target = (path_or_dir or "").strip().strip('"')
    if not target:
        return []
    if os.path.isfile(target):
        return [os.path.abspath(target)] if target.lower().endswith(".ovpn") else []
    if not os.path.isdir(target):
        return []
    out: list[str] = []
    for root, dirs, files in os.walk(target):
        dirs.sort()
        for name in sorted(files):
            if name.lower().endswith(".ovpn"):
                out.append(os.path.abspath(os.path.join(root, name)))
    return out


def read_auth_file(path_or_dir: str) -> tuple[str, str]:
    """Tu dong doc username/password tu file auth.txt nam trong thu muc .ovpn."""
    target = (path_or_dir or "").strip().strip('"')
    if not target:
        return "", ""
    folder = os.path.dirname(os.path.abspath(target)) if os.path.isfile(target) else os.path.abspath(target)
    auth_path = os.path.join(folder, "auth.txt")
    if not os.path.isfile(auth_path):
        return "", ""
    try:
        lines = [ln.strip() for ln in open(auth_path, "r", encoding="utf-8", errors="ignore") if ln.strip()]
        if len(lines) >= 2:
            return lines[0], lines[1]
    except Exception:
        pass
    return "", ""


def ovpn_needs_credentials(ovpn_path: str) -> bool:
    """Kiem tra file .ovpn co dong auth-user-pass khong kem file pass hay khong."""
    try:
        with open(ovpn_path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped or stripped.startswith(("#", ";")):
                    continue
                if AUTH_LINE_RE.match(stripped) and not AUTH_WITH_FILE_RE.match(stripped):
                    return True
    except Exception:
        pass
    return False


def get_public_ip(timeout: float = 10.0) -> str:
    """Lay IP public hien tai bang session sach (bo qua proxy he thong)."""
    for url in IP_CHECK_URLS:
        sess = requests.Session()
        sess.trust_env = False
        try:
            resp = sess.get(url, timeout=timeout, headers={"User-Agent": "curl/8.0"})
            if resp.status_code == 200:
                candidate = resp.text.strip().splitlines()[0].strip()
                try:
                    ipaddress.ip_address(candidate)
                    return candidate
                except ValueError:
                    continue
        except Exception:
            continue
        finally:
            try:
                sess.close()
            except Exception:
                pass
    return ""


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


def extract_proton_exit_suffix(ovpn_path: str) -> str:
    """Doc hau to +b:<so> trong comment file .ovpn server le cua ProtonVPN (vd ca-116 -> '+b:7')."""
    try:
        with open(ovpn_path, "r", encoding="utf-8", errors="ignore") as fh:
            for idx, raw in enumerate(fh):
                if idx > 80:
                    break
                line = raw.strip()
                if line.lower().startswith("<ca>"):
                    break
                if line.startswith("#") and "+b:" in line:
                    m = re.search(r"(\+b:\d+)", line)
                    if m:
                        return m.group(1)
    except Exception:
        pass
    return ""


def _prepare_config(ovpn_path: str, work_dir: str, override_auth: bool) -> str:
    """Tao ban sao .ovpn sach: go dong up/down Linux va tranh xung dot auth-user-pass."""
    out_lines: list[str] = []
    in_inline_block = False
    with open(ovpn_path, "r", encoding="utf-8", errors="ignore") as fh:
        for raw in fh:
            line = raw.rstrip("\r\n")
            if in_inline_block:
                out_lines.append(line)
                if INLINE_CLOSE_RE.match(line):
                    in_inline_block = False
                continue
            if INLINE_OPEN_RE.match(line):
                in_inline_block = True
                out_lines.append(line)
                continue
            stripped = line.strip()
            if stripped and not stripped.startswith(("#", ";")):
                if override_auth and AUTH_LINE_RE.match(stripped):
                    continue
                if os.name == "nt" and LINUX_SCRIPT_RE.match(stripped):
                    continue
            out_lines.append(line)
    out_path = os.path.join(work_dir, "profile.ovpn")
    with open(out_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(out_lines) + "\n")
    return out_path


def _atexit_cleanup(ref: weakref.ReferenceType[OpenVPNManager]) -> None:
    mgr = ref()
    if mgr is not None:
        try:
            mgr.disconnect()
        except Exception:
            pass


class OpenVPNManager:
    """Quan ly vong doi tien trinh openvpn.exe va xoay file .ovpn."""

    def __init__(
        self,
        ovpn_source: str,
        username: str = "",
        password: str = "",
        openvpn_exe: str = "",
        timeout: float = 35.0,
        verify_ip: bool = True,
        shuffle: bool = False,
        selected_files: list[str] | None = None,
        log: Log | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.ovpn_source = ovpn_source
        u = (username or "").strip()
        p = (password or "").strip()
        if not (u and p):
            fu, fp = read_auth_file(ovpn_source)
            u = u or fu
            p = p or fp
        self.username = u
        self.password = p
        self.openvpn_exe_pref = openvpn_exe
        self.timeout = max(10.0, float(timeout))
        self.verify_ip = verify_ip
        self.shuffle = shuffle
        self.selected_files = [str(x).strip().lower() for x in (selected_files or []) if str(x).strip()]
        self.log: Log = log or (lambda *_: None)
        self.stop_event = stop_event

        self.exe_path: str = ""
        self.files: list[str] = []
        self._cursor = 0
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._mgmt_port = 0
        self._temp_dir = ""
        self._auth_file = ""
        self.current_file = ""
        self.current_ip = ""
        self.current_entry_ip = ""
        self._budget_owner = vpn_budget.make_owner_id("reg_muse", tag=f"ovpn_{id(self) & 0xFFFF:x}")

        atexit.register(_atexit_cleanup, weakref.ref(self))

    # ------------------------------------------------------------ setup
    def reload_files(self) -> list[str]:
        files = list_ovpn_files(self.ovpn_source)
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
        exe = find_openvpn(self.openvpn_exe_pref)
        if not exe:
            raise VPNError(
                "Không tìm thấy openvpn.exe. Cài OpenVPN (https://openvpn.net/community-downloads/) "
                "hoặc chọn đúng đường dẫn openvpn.exe."
            )
        self.exe_path = exe

        if not is_admin():
            raise VPNError(
                "OpenVPN cần quyền Administrator để cấu hình route mạng. "
                "Hãy chạy lại tool bằng Chay_Tool_Admin.bat (Run as Administrator)."
            )

        files = self.reload_files()
        if not files:
            raise VPNError(f"Không tìm thấy file .ovpn nào trong: {self.ovpn_source or '(chưa chọn)'}")

        if not (self.username and self.password):
            if any(ovpn_needs_credentials(f) for f in files[:3]):
                raise VPNError(
                    "Thiếu OpenVPN Username / Password của ProtonVPN "
                    "(lấy ở ProtonVPN Account -> OpenVPN / IKEv2 username & password)."
                )

    def is_alive(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def _next_file(self) -> str:
        if not self.files:
            self.reload_files()
        if not self.files:
            raise VPNError(f"Không có file .ovpn trong: {self.ovpn_source}")
        path = self.files[self._cursor % len(self.files)]
        self._cursor += 1
        return path

    # ------------------------------------------------------------ connect
    def connect(self, ovpn_path: str) -> str:
        if not self.exe_path:
            self.exe_path = find_openvpn(self.openvpn_exe_pref)
        if not self.exe_path:
            raise VPNError("Không tìm thấy openvpn.exe")
        if not is_admin():
            raise VPNError("Cần chạy tool bằng quyền Administrator để bật OpenVPN")

        self.disconnect()

        allowed, b_snap = vpn_budget.wait_for_budget(
            self._budget_owner,
            "reg_muse",
            wanted_count=1,
            accounts={"acc1": 1},
            timeout=8.0,
            stop_event=self.stop_event,
        )
        if allowed < 1:
            vpn_budget.clear_reservation(self._budget_owner)
            other_txt = b_snap.get("other_tools_summary") or f"tool khác ({b_snap.get('other_live', 0)} VPN)"
            raise VPNError(
                f"Máy đã đạt trần {b_snap.get('max_vpns', 6)}/{b_snap.get('max_vpns', 6)} VPN "
                f"({other_txt} đang giữ hết slot). Hãy giảm VPN bên MuseAI trước khi bật OpenVPN ở Reg MuseAcc."
            )

        name = os.path.basename(ovpn_path)
        work_dir = tempfile.mkdtemp(prefix="muse_ovpn_")
        exit_suffix = extract_proton_exit_suffix(ovpn_path)
        auth_file = ""
        if self.username and self.password:
            eff_user = self.username
            if exit_suffix and "+b:" not in eff_user:
                eff_user = f"{eff_user}{exit_suffix}"
            auth_file = os.path.join(work_dir, "auth.txt")
            with open(auth_file, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(f"{eff_user}\n{self.password}\n")

        cfg_path = _prepare_config(ovpn_path, work_dir, override_auth=bool(auth_file))
        mgmt_port = _free_local_port()

        cmd = [
            self.exe_path,
            "--config",
            cfg_path,
            "--management",
            "127.0.0.1",
            str(mgmt_port),
            "--auth-retry",
            "nointeract",
            "--connect-retry-max",
            "1",
            "--verb",
            "3",
        ]
        if auth_file:
            cmd.extend(["--auth-user-pass", auth_file])

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self.log(f"VPN: đang kết nối {name}...")

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="ignore",
                bufsize=1,
                cwd=os.path.dirname(os.path.abspath(ovpn_path)),
                creationflags=creationflags,
            )
        except Exception as exc:
            _secure_remove(auth_file)
            shutil.rmtree(work_dir, ignore_errors=True)
            raise VPNError(f"Không chạy được openvpn.exe: {exc}") from exc

        with self._lock:
            self._proc = proc
            self._mgmt_port = mgmt_port
            self._temp_dir = work_dir
            self._auth_file = auth_file
        vpn_budget.sync_tunnels(
            self._budget_owner,
            "reg_muse",
            [{"pid": int(proc.pid), "name": name, "account_group": "acc1", "proto": "openvpn"}],
            clear_reserve=True,
        )

        line_queue: queue.Queue[str | None] = queue.Queue()
        tail: list[str] = []
        stop_enqueue = threading.Event()

        def _drain() -> None:
            assert proc.stdout is not None
            try:
                for raw in proc.stdout:
                    if stop_enqueue.is_set():
                        continue
                    text = raw.strip()
                    if text:
                        line_queue.put(text)
            except Exception:
                pass
            finally:
                if not stop_enqueue.is_set():
                    line_queue.put(None)

        threading.Thread(target=_drain, daemon=True).start()

        deadline = time.time() + self.timeout
        connected = False
        entry_ip = ""
        try:
            while time.time() < deadline:
                if self.stop_event and self.stop_event.is_set():
                    raise VPNError("Đã dừng theo yêu cầu")
                try:
                    line = line_queue.get(timeout=0.4)
                except queue.Empty:
                    if proc.poll() is not None:
                        break
                    continue

                if line is None:
                    break
                tail.append(line)
                if len(tail) > 25:
                    tail.pop(0)

                m_rem = re.search(r"link remote:\s*\[AF_INET\]([0-9.]+):\d+", line, re.I)
                if m_rem:
                    entry_ip = m_rem.group(1)

                low = line.lower()
                if "initialization sequence completed" in low:
                    connected = True
                    break
                if "auth_failed" in low or "auth-failure" in low:
                    raise VPNAuthError(
                        "Sai OpenVPN Username/Password ProtonVPN (AUTH_FAILED). "
                        "Lưu ý: dùng tài khoản OpenVPN/IKEv2 trong mục Account, không phải mật khẩu đăng nhập web."
                    )
                if "access is denied" in low or "requires administrator" in low:
                    raise VPNError("OpenVPN bị từ chối quyền hệ thống — cần chạy Run as Administrator")
                if "all tap-windows adapters" in low or "there are no tap-windows adapters" in low:
                    raise VPNError("Không có card mạng ảo OpenVPN (DCO/Wintun/TAP) khả dụng")
                if "exiting due to fatal error" in low:
                    raise VPNError(f"OpenVPN lỗi: {line[-160:]}")

            stop_enqueue.set()

            if not connected:
                hint = self._extract_error(tail)
                raise VPNError(f"Quá {int(self.timeout)}s không kết nối được {name}" + (f" ({hint})" if hint else ""))

            # Cho Windows on dinh bang route & DNS sau khi tunnel len
            time.sleep(1.5)
            ip = ""
            if self.verify_ip:
                for _ in range(3):
                    if self.stop_event and self.stop_event.is_set():
                        raise VPNError("Đã dừng theo yêu cầu")
                    ip = get_public_ip(timeout=8.0)
                    if ip:
                        break
                    time.sleep(1.5)
                if not ip:
                    raise VPNError(f"Tunnel {name} đã lên nhưng không lấy được IP mạng")

            self.current_file = ovpn_path
            self.current_ip = ip
            self.current_entry_ip = entry_ip
            meta_parts: list[str] = []
            if entry_ip:
                meta_parts.append(f"Entry {entry_ip}")
            if exit_suffix:
                meta_parts.append(exit_suffix)
            suffix_txt = f" ({', '.join(meta_parts)})" if meta_parts else ""
            self.log(f"VPN OK: {name}" + (f" -> IP {ip}" if ip else "") + suffix_txt)
            return ip
        except Exception:
            self.disconnect()
            raise

    def rotate(self, max_tries: int | None = None) -> tuple[str, str]:
        """Doi sang file .ovpn ke tiep. Tra ve (ten_file, ip_moi)."""
        if not self.files:
            self.reload_files()
        if not self.files:
            raise VPNError(f"Không có file .ovpn trong: {self.ovpn_source}")

        limit = max_tries if max_tries is not None else min(len(self.files), 5)
        limit = max(1, limit)
        last_err: Exception | None = None

        for idx in range(limit):
            if self.stop_event and self.stop_event.is_set():
                raise VPNError("Đã dừng theo yêu cầu")
            candidate = self._next_file()
            try:
                ip = self.connect(candidate)
                return os.path.basename(candidate), ip
            except VPNAuthError:
                raise
            except VPNError as exc:
                last_err = exc
                self.log(f"VPN lỗi ({idx + 1}/{limit}): {exc}")
                if idx + 1 < limit:
                    time.sleep(1.0)
        raise VPNError(f"Không kết nối được VPN sau {limit} file .ovpn: {last_err}")

    # ------------------------------------------------------------ disconnect
    def disconnect(self) -> None:
        with self._lock:
            proc = self._proc
            port = self._mgmt_port
            temp_dir = self._temp_dir
            auth_file = self._auth_file
            was_connected = bool(self.current_file)
            self._proc = None
            self._mgmt_port = 0
            self._temp_dir = ""
            self._auth_file = ""
            self.current_file = ""
            self.current_ip = ""

        if proc is not None and proc.poll() is None:
            if port:
                self._send_mgmt_sigterm(port)
            try:
                proc.wait(timeout=4.5)
            except subprocess.TimeoutExpired:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.5)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass

        if proc is not None and proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass

        _secure_remove(auth_file)
        if temp_dir and os.path.isdir(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)
        try:
            vpn_budget.clear_owner(self._budget_owner)
        except Exception:
            pass

        if was_connected:
            time.sleep(0.6)

    @staticmethod
    def _send_mgmt_sigterm(port: int) -> None:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.5) as sock:
                sock.settimeout(1.0)
                try:
                    sock.recv(512)
                except Exception:
                    pass
                sock.sendall(b"signal SIGTERM\r\n")
                try:
                    sock.recv(512)
                except Exception:
                    pass
        except Exception:
            pass

    @staticmethod
    def _extract_error(lines: list[str]) -> str:
        keywords = ("error", "failed", "fatal", "cannot", "unable", "denied", "options error")
        for line in reversed(lines):
            low = line.lower()
            if any(k in low for k in keywords):
                return line[-160:]
        return lines[-1][-160:] if lines else ""
