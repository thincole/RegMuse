"""Client dieu phoi muon/tra file VPN (.conf) dong qua Master DB (db.aptm.io.vn) va du phong qua Hub.

Giup 3+ may chay chung 2 tai khoan ProtonVPN (du moi may chay hub / hub2 / hub3 khac nhau)
KHONG bao gio chon trung file .conf (trung PrivateKey), giu <= 6 VPN/may, <= 3/TK/may va <= 18/20 toan he thong.
"""
from __future__ import annotations

import os
import socket
import threading
import time
from typing import Callable

import requests

Log = Callable[[str], None]

DEFAULT_MASTER_DB_URL = "https://db.aptm.io.vn"
DEFAULT_MASTER_DB_KEY = "shopee_secret_2026"
DEFAULT_FALLBACK_HUB_URL = "https://hub.aptm.io.vn"
DEFAULT_FALLBACK_HUB_KEY = "ThinAPTM"


def default_client_id() -> str:
    try:
        host = (socket.gethostname() or "").strip()
    except Exception:
        host = ""
    if not host:
        host = os.environ.get("COMPUTERNAME") or f"pc-{os.getpid()}"
    return host[:64]


class HubVpnLeaseClient:
    """HTTP client goi Master DB (/api/vpn/*) lam nguon chinh cho ca 3 may, tu dong du phong Hub (/api/hub/vpn/*)."""

    def __init__(
        self,
        hub_url: str = "",
        api_key: str = "",
        client_id: str = "",
        max_per_client: int = 6,
        max_global: int = 18,
        max_per_account: int = 9,
        max_per_client_account: int = 3,
        ttl_sec: int = 120,
        timeout: float = 8.0,
        log: Log | None = None,
        db_url: str = DEFAULT_MASTER_DB_URL,
        db_api_key: str = DEFAULT_MASTER_DB_KEY,
        tool: str = "reg_muse",
        fallback_hub_url: str = DEFAULT_FALLBACK_HUB_URL,
        fallback_hub_api_key: str = "",
    ) -> None:
        base = (hub_url or "").strip().rstrip("/")
        if base and not base.startswith(("http://", "https://")):
            base = "https://" + base
        self.base = base
        self.api_key = (api_key or "").strip()

        fb_base = (fallback_hub_url or "").strip().rstrip("/")
        if fb_base and not fb_base.startswith(("http://", "https://")):
            fb_base = "https://" + fb_base
        self.fallback_hub_base = fb_base if (fb_base and fb_base.lower() != base.lower()) else ""
        self.fallback_hub_api_key = (fallback_hub_api_key or "").strip() or DEFAULT_FALLBACK_HUB_KEY

        db_base = (db_url or "").strip().rstrip("/")
        if db_base and not db_base.startswith(("http://", "https://")):
            db_base = "https://" + db_base
        self.db_base = db_base
        self.db_api_key = (db_api_key or "").strip() or DEFAULT_MASTER_DB_KEY
        self.tool = (tool or "reg_muse").strip().lower()[:32]

        self.client_id = (client_id or "").strip() or default_client_id()
        self.max_per_client = max(1, min(int(max_per_client or 6), 20))
        self.max_global = max(1, min(int(max_global or 18), 30))
        self.max_per_account = max(1, min(int(max_per_account or 9), 10))
        self.max_per_client_account = max(1, min(int(max_per_client_account or 3), 10))
        self.ttl_sec = max(30, min(int(ttl_sec or 120), 300))
        self.timeout = max(3.0, float(timeout))
        self.log: Log = log or (lambda *_: None)
        self._lock = threading.Lock()
        self._warned_missing_apis: set[str] = set()
        self._warned_db_404 = False
        self._db_missing_until = 0.0
        self._hub_missing_until: dict[str, float] = {}
        self._warned_net_ts = 0.0
        self._warned_busy_ts = 0.0

    @property
    def enabled(self) -> bool:
        return bool(
            (self.db_base and self.db_api_key)
            or (self.base and self.api_key)
            or (self.fallback_hub_base and self.fallback_hub_api_key)
        )

    @property
    def active_base(self) -> str:
        now = time.time()
        if self.db_base and self.db_api_key and now >= self._db_missing_until:
            return self.db_base
        if self.base and self.api_key and now >= self._hub_missing_until.get(self.base, 0.0):
            return self.base
        if self.fallback_hub_base and self.fallback_hub_api_key and now >= self._hub_missing_until.get(self.fallback_hub_base, 0.0):
            return self.fallback_hub_base
        return self.base or self.fallback_hub_base or self.db_base

    def _backends(self) -> list[tuple[str, str, str, dict[str, str]]]:
        """Tra ve danh sach (kind, base_url, api_prefix, headers) theo thu tu uu tien: Master DB -> Hub -> Hub mac dinh."""
        now = time.time()
        out: list[tuple[str, str, str, dict[str, str]]] = []
        if self.db_base and self.db_api_key and now >= self._db_missing_until:
            out.append((
                "db",
                self.db_base,
                "/api/vpn",
                {
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "X-API-Key": self.db_api_key,
                    "X-Client-Id": self.client_id,
                    "Authorization": f"Bearer {self.db_api_key}",
                    "User-Agent": "RegMuse-VpnLease/2.0",
                },
            ))
        if self.base and self.api_key and now >= self._hub_missing_until.get(self.base, 0.0):
            out.append(("hub", self.base, "/api/hub/vpn", self._headers(self.api_key)))
        if (
            self.fallback_hub_base
            and self.fallback_hub_api_key
            and now >= self._hub_missing_until.get(self.fallback_hub_base, 0.0)
        ):
            out.append(("hub", self.fallback_hub_base, "/api/hub/vpn", self._headers(self.fallback_hub_api_key)))
        return out

    def _headers(self, api_key: str | None = None) -> dict[str, str]:
        key = self.api_key if api_key is None else (api_key or "").strip()
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Client-Id": self.client_id,
            "User-Agent": "RegMuse-VpnLease/2.0",
        }
        if key:
            h["X-Hub-Key"] = key
            h["X-Admin-Key"] = key
            h["Authorization"] = f"Bearer {key}"
        return h

    def _warn_once_db_404(self) -> None:
        with self._lock:
            self._db_missing_until = time.time() + 180.0
            if self._warned_db_404:
                return
            self._warned_db_404 = True
        self.log(
            f"[VPN DB] Master DB ({self.db_base}) chưa cập nhật API /api/vpn/* (HTTP 404) -> "
            "tạm dự phòng Hub/cục bộ. Hãy chạy patch_master_v2.bat trên Master Phone để đồng bộ cả 3 máy!"
        )

    def _warn_once_404(self, hub_url: str = "") -> None:
        target = hub_url or self.base
        with self._lock:
            self._hub_missing_until[target] = time.time() + 180.0
            if target in self._warned_missing_apis:
                return
            self._warned_missing_apis.add(target)
        fb_note = (
            f" -> tự dự phòng {self.fallback_hub_base}"
            if (self.fallback_hub_base and target != self.fallback_hub_base)
            else " -> tạm chạy chọn VPN cục bộ (vẫn giữ trần 6 VPN/máy)."
        )
        self.log(f"[VPN HUB] Hub ({target}) chưa bật API /api/hub/vpn/* (HTTP 404){fb_note}")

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
            "tool": self.tool,
            "candidates": [str(c).strip().lower() for c in candidates if str(c).strip()],
            "ttl_sec": self.ttl_sec,
            "max_per_client": eff_max_client,
            "max_global": self.max_global,
            "max_per_account": self.max_per_account,
            "max_per_client_account": eff_max_client_acct,
            "shuffle": bool(shuffle),
        }
        for kind, b_url, prefix, hdrs in self._backends():
            tag = "VPN DB" if kind == "db" else "VPN HUB"
            try:
                resp = requests.post(
                    f"{b_url}{prefix}/lease",
                    json=payload,
                    headers=hdrs,
                    timeout=self.timeout,
                )
            except Exception as exc:
                self._warn_net(f"{tag} {type(exc).__name__}: {str(exc)[:80]}")
                continue

            if resp.status_code == 404:
                if kind == "db":
                    self._warn_once_db_404()
                else:
                    self._warn_once_404(b_url)
                continue
            if resp.status_code in (401, 403):
                self._warn_net(f"{tag} HTTP {resp.status_code} sai API Key")
                continue
            if not resp.ok:
                self._warn_net(f"{tag} HTTP {resp.status_code}")
                continue

            try:
                data = resp.json() if resp.text else {}
            except Exception:
                continue

            if isinstance(data, dict) and data.get("ok") and data.get("vpn_name"):
                name = str(data["vpn_name"]).strip().lower()
                c_act = data.get("client_active", "?")
                g_act = data.get("global_active", "?")
                g_max = data.get("max_global", self.max_global)
                ag = str(data.get("account_group") or "").strip()
                a_act = data.get("account_active", "?")
                a_max = data.get("max_per_account", self.max_per_account)
                ag_txt = f" [{ag}: {a_act}/{a_max}]" if ag else ""
                self.log(f"[{tag}] Máy {self.client_id} mượn {name}{ag_txt} (máy: {c_act}/{eff_max_client} | tổng: {g_act}/{g_max})")
                return name, "leased", 0

            reason = str((data or {}).get("reason") or "busy")
            wait_sec = max(2, int((data or {}).get("wait_sec") or 8))
            g_act = (data or {}).get("global_active", "?")
            g_max = (data or {}).get("max_global", self.max_global)
            self._warn_busy(f"[{tag}] Đang chờ slot VPN ({reason}, toàn hệ thống {g_act}/{g_max})")
            return "", "busy", wait_sec
        return "", "unavailable", 0

    def heartbeat(self, vpn_names: list[str], max_per_client: int | None = None) -> tuple[list[str], list[str]]:
        """Gia han cac file .conf may nay dang giu. Tra ve (renewed, lost_names)."""
        if not self.enabled or not vpn_names:
            return [], []
        eff_max_client = self.max_per_client if max_per_client is None else max(1, min(int(max_per_client), 20))
        payload = {
            "client_id": self.client_id,
            "tool": self.tool,
            "vpn_names": [str(n).strip().lower() for n in vpn_names if str(n).strip()],
            "ttl_sec": self.ttl_sec,
            "max_per_client": eff_max_client,
            "max_global": self.max_global,
            "max_per_account": self.max_per_account,
        }
        for kind, b_url, prefix, hdrs in self._backends():
            try:
                resp = requests.post(
                    f"{b_url}{prefix}/heartbeat",
                    json=payload,
                    headers=hdrs,
                    timeout=self.timeout,
                )
                if resp.status_code == 404:
                    if kind == "db":
                        self._warn_once_db_404()
                    else:
                        self._warn_once_404(b_url)
                    continue
                if not resp.ok:
                    continue
                data = resp.json() if resp.text else {}
                if not isinstance(data, dict):
                    continue
                renewed = [str(x).strip().lower() for x in (data.get("renewed") or [])]
                lost = [
                    str(x.get("vpn_name") if isinstance(x, dict) else x).strip().lower()
                    for x in (data.get("lost") or [])
                ]
                return renewed, [x for x in lost if x]
            except Exception:
                continue
        return [], []

    def release(
        self,
        vpn_names: list[str] | None = None,
        release_all: bool = False,
        cooldown_sec: int = 190,
        reason: str = "released",
    ) -> None:
        """Tra file .conf ve Master DB / Hub (kem cooldown 190s cho UDP ProtonVPN xa slot)."""
        if not self.enabled:
            return
        if not release_all and not vpn_names:
            return
        payload = {
            "client_id": self.client_id,
            "tool": self.tool,
            "vpn_names": [str(n).strip().lower() for n in (vpn_names or []) if str(n).strip()],
            "release_all": bool(release_all),
            "cooldown_sec": max(0, int(cooldown_sec)),
            "reason": str(reason or "released")[:80],
        }
        for kind, b_url, prefix, hdrs in self._backends():
            try:
                resp = requests.post(
                    f"{b_url}{prefix}/release",
                    json=payload,
                    headers=hdrs,
                    timeout=min(5.0, self.timeout),
                )
                if resp.ok:
                    return
                if resp.status_code == 404:
                    if kind == "db":
                        self._warn_once_db_404()
                    else:
                        self._warn_once_404(b_url)
            except Exception:
                continue

    def reset(self, client_id: str = "", tool: str = "") -> dict:
        """Xoa sach danh sach giu VPN tren Master DB (hoac theo client_id/tool)."""
        if not (self.db_base and self.db_api_key):
            raise RuntimeError("Chưa cấu hình Master DB URL hoặc API Key.")
        resp = requests.post(
            f"{self.db_base}/api/vpn/reset",
            json={"client_id": client_id, "tool": tool},
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-API-Key": self.db_api_key,
                "Authorization": f"Bearer {self.db_api_key}",
            },
            timeout=self.timeout,
        )
        if not resp.ok:
            raise RuntimeError(f"Master DB trả lỗi HTTP {resp.status_code}: {resp.text[:140]}")
        return resp.json() if resp.text else {"ok": True}

    def status(self) -> dict:
        """Doc danh sach cac VPN dang duoc ca 3 may giu (uu tien Master DB db.aptm.io.vn, du phong Hub)."""
        if not self.enabled:
            raise RuntimeError("Chưa cấu hình Master DB hoặc Hub URL/API Key.")
        last_err = ""
        for kind, b_url, prefix, hdrs in self._backends():
            try:
                resp = requests.get(
                    f"{b_url}{prefix}/status",
                    headers=hdrs,
                    timeout=self.timeout,
                )
                if resp.status_code == 404:
                    last_err = f"{b_url}{prefix}/status -> HTTP 404 (chưa cập nhật)"
                    if kind == "db":
                        self._warn_once_db_404()
                    else:
                        self._warn_once_404(b_url)
                    continue
                if not resp.ok:
                    last_err = f"{b_url} trả lỗi HTTP {resp.status_code}: {resp.text[:120]}"
                    continue
                data = resp.json() if resp.text else {}
                if isinstance(data, dict):
                    data.setdefault("source", "master_db" if kind == "db" else "hub")
                    data.setdefault("endpoint", b_url)
                    return data
            except Exception as exc:
                last_err = f"{b_url}: {exc}"
                continue
        raise RuntimeError(last_err or "Không đọc được trạng thái VPN từ Master DB / Hub.")
