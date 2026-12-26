"""Client dieu phoi muon/tra file VPN (.conf) dong qua Hub (hub.aptm.io.vn).

Giup 3+ may chay chung 1 tai khoan ProtonVPN KHONG bao gio chon trung file .conf (trung PrivateKey)
va giu tong ket noi toan he thong <= 9/10.
"""
from __future__ import annotations

import os
import socket
import threading
import time
from typing import Callable

import requests

Log = Callable[[str], None]


def default_client_id() -> str:
    try:
        host = (socket.gethostname() or "").strip()
    except Exception:
        host = ""
    if not host:
        host = os.environ.get("COMPUTERNAME") or f"pc-{os.getpid()}"
    return host[:64]


class HubVpnLeaseClient:
    """HTTP client goi /api/hub/vpn/{lease,heartbeat,release,status}."""

    def __init__(
        self,
        hub_url: str,
        api_key: str,
        client_id: str = "",
        max_per_client: int = 6,
        max_global: int = 18,
        max_per_account: int = 9,
        max_per_client_account: int = 3,
        ttl_sec: int = 120,
        timeout: float = 8.0,
        log: Log | None = None,
    ) -> None:
        base = (hub_url or "").strip().rstrip("/")
        if base and not base.startswith(("http://", "https://")):
            base = "https://" + base
        self.base = base
        self.api_key = (api_key or "").strip()
        self.client_id = (client_id or "").strip() or default_client_id()
        self.max_per_client = max(1, min(int(max_per_client or 6), 20))
        self.max_global = max(1, min(int(max_global or 18), 30))
        self.max_per_account = max(1, min(int(max_per_account or 9), 10))
        self.max_per_client_account = max(1, min(int(max_per_client_account or 3), 10))
        self.ttl_sec = max(30, min(int(ttl_sec or 120), 300))
        self.timeout = max(3.0, float(timeout))
        self.log: Log = log or (lambda *_: None)
        self._lock = threading.Lock()
        self._warned_missing_api = False
        self._warned_net_ts = 0.0
        self._warned_busy_ts = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.base and self.api_key)

    def _headers(self) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Client-Id": self.client_id,
            "User-Agent": "RegMuse-VpnLease/1.0",
        }
        if self.api_key:
            h["X-Hub-Key"] = self.api_key
            h["X-Admin-Key"] = self.api_key
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def _warn_once_404(self) -> None:
        with self._lock:
            if self._warned_missing_api:
                return
            self._warned_missing_api = True
        self.log(
            f"[VPN HUB] Hub ({self.base}) chưa bật API /api/hub/vpn/* (HTTP 404) -> "
            f"tạm chạy chọn VPN cục bộ. Hãy cập nhật & khởi động lại server.js trên máy Master!"
        )

    def _warn_net(self, msg: str) -> None:
        now = time.time()
        with self._lock:
            if now - self._warned_net_ts < 60.0:
                return
            self._warned_net_ts = now
        self.log(f"[VPN HUB] Tạm mất kết nối Hub ({msg}) -> dự phòng chọn cục bộ")

    def _warn_busy(self, msg: str) -> None:
        now = time.time()
        with self._lock:
            if now - self._warned_busy_ts < 30.0:
                return
            self._warned_busy_ts = now
        self.log(f"[VPN HUB] {msg}")

    def lease(
        self,
        candidates: list[str],
        shuffle: bool = True,
        max_per_client: int | None = None,
        max_per_client_account: int | None = None,
    ) -> tuple[str, str, int]:
        """Xin Hub cap doc quyen 1 file .conf tu danh sach candidates.

        Tra ve: (vpn_name_lower, status, wait_sec)
          status = 'leased' | 'busy' | 'unavailable'
        """
        if not self.enabled or not candidates:
            return "", "unavailable", 0
        eff_max_client = self.max_per_client if max_per_client is None else max(1, min(int(max_per_client), 20))
        eff_max_client_acct = (
            self.max_per_client_account
            if max_per_client_account is None
            else max(1, min(int(max_per_client_account), 10))
        )
        payload = {
            "client_id": self.client_id,
            "candidates": [str(c).strip().lower() for c in candidates if str(c).strip()],
            "ttl_sec": self.ttl_sec,
            "max_per_client": eff_max_client,
            "max_global": self.max_global,
            "max_per_account": self.max_per_account,
            "max_per_client_account": eff_max_client_acct,
            "shuffle": bool(shuffle),
        }
        try:
            resp = requests.post(
                f"{self.base}/api/hub/vpn/lease",
                json=payload,
                headers=self._headers(),
                timeout=self.timeout,
            )
        except Exception as exc:
            self._warn_net(f"{type(exc).__name__}: {str(exc)[:80]}")
            return "", "unavailable", 0

        if resp.status_code == 404:
            self._warn_once_404()
            return "", "unavailable", 0
        if resp.status_code in (401, 403):
            self._warn_net(f"HTTP {resp.status_code} sai Hub Key")
            return "", "unavailable", 0
        if not resp.ok:
            self._warn_net(f"HTTP {resp.status_code}")
            return "", "unavailable", 0

        try:
            data = resp.json() if resp.text else {}
        except Exception:
            return "", "unavailable", 0

        if isinstance(data, dict) and data.get("ok") and data.get("vpn_name"):
            name = str(data["vpn_name"]).strip().lower()
            c_act = data.get("client_active", "?")
            g_act = data.get("global_active", "?")
            g_max = data.get("max_global", self.max_global)
            ag = str(data.get("account_group") or "").strip()
            a_act = data.get("account_active", "?")
            a_max = data.get("max_per_account", self.max_per_account)
            ag_txt = f" [{ag}: {a_act}/{a_max}]" if ag else ""
            self.log(f"[VPN HUB] Máy {self.client_id} mượn {name}{ag_txt} (máy: {c_act}/{eff_max_client} | tổng: {g_act}/{g_max})")
            return name, "leased", 0

        reason = str((data or {}).get("reason") or "busy")
        wait_sec = max(2, int((data or {}).get("wait_sec") or 8))
        g_act = (data or {}).get("global_active", "?")
        g_max = (data or {}).get("max_global", self.max_global)
        self._warn_busy(f"Đang chờ slot VPN ({reason}, toàn hệ thống {g_act}/{g_max})")
        return "", "busy", wait_sec

    def heartbeat(self, vpn_names: list[str], max_per_client: int | None = None) -> tuple[list[str], list[str]]:
        """Gia han cac file .conf may nay dang giu. Tra ve (renewed, lost_names)."""
        if not self.enabled or not vpn_names:
            return [], []
        eff_max_client = self.max_per_client if max_per_client is None else max(1, min(int(max_per_client), 20))
        payload = {
            "client_id": self.client_id,
            "vpn_names": [str(n).strip().lower() for n in vpn_names if str(n).strip()],
            "ttl_sec": self.ttl_sec,
            "max_per_client": eff_max_client,
            "max_global": self.max_global,
            "max_per_account": self.max_per_account,
        }
        try:
            resp = requests.post(
                f"{self.base}/api/hub/vpn/heartbeat",
                json=payload,
                headers=self._headers(),
                timeout=self.timeout,
            )
            if resp.status_code == 404:
                self._warn_once_404()
                return [], []
            if not resp.ok:
                return [], []
            data = resp.json() if resp.text else {}
            if not isinstance(data, dict):
                return [], []
            renewed = [str(x).strip().lower() for x in (data.get("renewed") or [])]
            lost = [
                str(x.get("vpn_name") if isinstance(x, dict) else x).strip().lower()
                for x in (data.get("lost") or [])
            ]
            return renewed, [x for x in lost if x]
        except Exception:
            return [], []

    def release(
        self,
        vpn_names: list[str] | None = None,
        release_all: bool = False,
        cooldown_sec: int = 190,
        reason: str = "released",
    ) -> None:
        """Tra file .conf ve Hub (kem cooldown 190s cho UDP ProtonVPN xa slot)."""
        if not self.enabled:
            return
        if not release_all and not vpn_names:
            return
        payload = {
            "client_id": self.client_id,
            "vpn_names": [str(n).strip().lower() for n in (vpn_names or []) if str(n).strip()],
            "release_all": bool(release_all),
            "cooldown_sec": max(0, int(cooldown_sec)),
            "reason": str(reason or "released")[:80],
        }
        try:
            requests.post(
                f"{self.base}/api/hub/vpn/release",
                json=payload,
                headers=self._headers(),
                timeout=min(5.0, self.timeout),
            )
        except Exception:
            pass

    def status(self) -> dict:
        """Doc danh sach cac VPN dang duoc cac may giu tren Hub."""
        if not self.enabled:
            raise RuntimeError("Chưa cấu hình Hub URL hoặc Hub API Key.")
        resp = requests.get(
            f"{self.base}/api/hub/vpn/status",
            headers=self._headers(),
            timeout=self.timeout,
        )
        if resp.status_code == 404:
            raise RuntimeError("Hub chưa cập nhật server.js bản có /api/hub/vpn/status (HTTP 404).")
        if not resp.ok:
            raise RuntimeError(f"Hub trả lỗi HTTP {resp.status_code}: {resp.text[:140]}")
        data = resp.json() if resp.text else {}
        return data if isinstance(data, dict) else {}
