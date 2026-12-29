"""Cau hinh cho tool dang ky Muse. Tat ca gia tri luu trong config.json canh file chay."""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field, asdict

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
MAX_WORKERS = 24
_GMAIL_STATE_LOCK = threading.Lock()
_RENTAL_FILE_LOCK = threading.Lock()
_USED_FILE_LOCK = threading.Lock()


def _atomic_write_lines(path: str, lines: list[str]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            for ln in lines:
                fh.write(ln + "\n")
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        raise

DEFAULTS = {
    "gmail_file": "gmail.txt",
    "auto_refill_qty": 5,
    "auto_refill_max": 200,
    "gmail94_gmail_file": "gmail_gmail94.txt",
    "gmail94_api_key": "",
    "gmail94_api_base": "https://gmail94.com/api",
    "gmail94_service": "museai",
    "gmail94_auto_refill": False,
    "gmail94_refill_qty": 5,
    "gmail94_refill_max": 200,
    "shopmailmmo_gmail_file": "gmail_shopmailmmo.txt",
    "shopmailmmo_api_key": "",
    "shopmailmmo_api_base": "https://api.shopmailmmo.com/api/v2/public",
    "shopmailmmo_service": "otp_gmail_museai",
    "shopmailmmo_auto_refill": False,
    "shopmailmmo_refill_qty": 5,
    "shopmailmmo_refill_max": 200,
    "otpcodesms_gmail_file": "gmail_otpcodesms.txt",
    "otpcodesms_api_key": "",
    "otpcodesms_api_base": "https://otpcodesms.com",
    "otpcodesms_version": "v4",
    "otpcodesms_service": "museai",
    "otpcodesms_domain": "gmail.com",
    "otpcodesms_auto_refill": False,
    "otpcodesms_refill_qty": 5,
    "otpcodesms_refill_max": 200,
    "rental_max_age_hours": 24,
    "squeeze_max_ok_per_wave": 4,
    "squeeze_max_ok_per_24h": 6,
    "accounts": 1,
    "loop_gmails": False,
    "loop_cooldown_seconds": 30,
    "gmail_shuffle": True,
    "workers": 18,
    "headless": False,
    "block_media": True,
    "export_noise": True,
    "noise_warmup_vm": True,
    "noise_accounts_json": "muse_noise_accounts.json",
    "noise_cookies_txt": "muse_noise_cookies.txt",
    "hub_auto_import": True,
    "hub_url": "https://hub.aptm.io.vn",
    "hub_api_key": "ThinAPTM",
    "proxy": "",
    "vpn_timeout_seconds": 35,
    "wg_enabled": False,
    "wg_dir": "wg",
    "wg_selected_files": [],
    "wg_shuffle": False,
    "wg_tunnel_cooldown_seconds": 90,
    "wg_hub_lease": True,
    "wg_client_id": "",
    "vpn_db_url": "https://db.aptm.io.vn",
    "vpn_db_api_key": "shopee_secret_2026",
    "vpn_hub_url": "https://hub.aptm.io.vn",
    "vpn_hub_api_key": "",
    "wireproxy_exe": "bin/wireproxy.exe",
    "muse_url": "https://muse.ai/",
    "muse_http_signup": False,
    "muse_http_region": "US",
    "meta_contact_url": "https://accountscenter.meta.com/account_overview/contact_points",
    "mail_api_base": "https://mail.aptm.io.vn",
    "mail_admin": "admin@aptm.io.vn",
    "mail_domain": "aptm.io.vn",
    "gmail_otp_mode": "auto",
    "selected_gmails": [],
    "referral_code": "",
    "auto_invite": False,
    "mail_poll_seconds": 4,
    "mail_timeout_seconds": 60,
    "otp_timeout_seconds": 120,
    "step_timeout_seconds": 60,
    "sheet_id": "",
    "sheet_name": "accmuse",
    "sheet_json": "service_account.json",
    "sheet_enabled": True,
    "results_csv": "ket_qua.csv",
    "used_file": "gmail_da_dung.txt",
    "redeemed_file": "da_quy_doi.txt",
    "created_file": "acc_da_tao.txt",
    "gmail_state_file": "gmail_state.json",
    "logs_dir": "logs",
    "screenshots_on_error": True,
}


@dataclass
class Config:
    gmail_file: str = DEFAULTS["gmail_file"]
    auto_refill_qty: int = 5
    auto_refill_max: int = 200
    gmail94_gmail_file: str = DEFAULTS["gmail94_gmail_file"]
    gmail94_api_key: str = ""
    gmail94_api_base: str = DEFAULTS["gmail94_api_base"]
    gmail94_service: str = DEFAULTS["gmail94_service"]
    gmail94_auto_refill: bool = False
    gmail94_refill_qty: int = 5
    gmail94_refill_max: int = 200
    shopmailmmo_gmail_file: str = DEFAULTS["shopmailmmo_gmail_file"]
    shopmailmmo_api_key: str = ""
    shopmailmmo_api_base: str = DEFAULTS["shopmailmmo_api_base"]
    shopmailmmo_service: str = DEFAULTS["shopmailmmo_service"]
    shopmailmmo_auto_refill: bool = False
    shopmailmmo_refill_qty: int = 5
    shopmailmmo_refill_max: int = 200
    otpcodesms_gmail_file: str = DEFAULTS["otpcodesms_gmail_file"]
    otpcodesms_api_key: str = ""
    otpcodesms_api_base: str = DEFAULTS["otpcodesms_api_base"]
    otpcodesms_version: str = DEFAULTS["otpcodesms_version"]
    otpcodesms_service: str = DEFAULTS["otpcodesms_service"]
    otpcodesms_domain: str = DEFAULTS["otpcodesms_domain"]
    otpcodesms_auto_refill: bool = False
    otpcodesms_refill_qty: int = 5
    otpcodesms_refill_max: int = 200
    rental_max_age_hours: int = 24
    squeeze_max_ok_per_wave: int = 4
    squeeze_max_ok_per_24h: int = 6
    accounts: int = 1
    loop_gmails: bool = False
    loop_cooldown_seconds: int = 30
    gmail_shuffle: bool = True
    workers: int = 18
    headless: bool = False
    block_media: bool = True
    export_noise: bool = True
    noise_warmup_vm: bool = True
    noise_accounts_json: str = DEFAULTS["noise_accounts_json"]
    noise_cookies_txt: str = DEFAULTS["noise_cookies_txt"]
    hub_auto_import: bool = True
    hub_url: str = DEFAULTS["hub_url"]
    hub_api_key: str = DEFAULTS["hub_api_key"]
    proxy: str = ""
    vpn_timeout_seconds: int = 35
    wg_enabled: bool = False
    wg_dir: str = DEFAULTS["wg_dir"]
    wg_selected_files: list[str] = field(default_factory=list)
    wg_shuffle: bool = False
    wg_tunnel_cooldown_seconds: int = 90
    wg_hub_lease: bool = True
    wg_client_id: str = ""
    vpn_db_url: str = DEFAULTS["vpn_db_url"]
    vpn_db_api_key: str = DEFAULTS["vpn_db_api_key"]
    vpn_hub_url: str = DEFAULTS["vpn_hub_url"]
    vpn_hub_api_key: str = DEFAULTS["vpn_hub_api_key"]
    wireproxy_exe: str = DEFAULTS["wireproxy_exe"]
    muse_url: str = DEFAULTS["muse_url"]
    muse_http_signup: bool = DEFAULTS["muse_http_signup"]
    muse_http_region: str = DEFAULTS["muse_http_region"]
    meta_contact_url: str = DEFAULTS["meta_contact_url"]
    mail_api_base: str = DEFAULTS["mail_api_base"]
    mail_admin: str = DEFAULTS["mail_admin"]
    mail_domain: str = DEFAULTS["mail_domain"]
    gmail_otp_mode: str = DEFAULTS["gmail_otp_mode"]
    selected_gmails: list[str] = field(default_factory=list)
    referral_code: str = DEFAULTS["referral_code"]
    auto_invite: bool = False
    mail_poll_seconds: float = DEFAULTS["mail_poll_seconds"]
    mail_timeout_seconds: float = DEFAULTS["mail_timeout_seconds"]
    otp_timeout_seconds: float = DEFAULTS["otp_timeout_seconds"]
    step_timeout_seconds: float = DEFAULTS["step_timeout_seconds"]
    sheet_id: str = ""
    sheet_name: str = DEFAULTS["sheet_name"]
    sheet_json: str = DEFAULTS["sheet_json"]
    sheet_enabled: bool = True
    results_csv: str = DEFAULTS["results_csv"]
    used_file: str = DEFAULTS["used_file"]
    redeemed_file: str = DEFAULTS["redeemed_file"]
    created_file: str = DEFAULTS["created_file"]
    gmail_state_file: str = DEFAULTS["gmail_state_file"]
    logs_dir: str = DEFAULTS["logs_dir"]
    screenshots_on_error: bool = True

    def abs(self, path: str) -> str:
        if not path:
            return path
        return path if os.path.isabs(path) else os.path.join(BASE_DIR, path)

    def proxies(self) -> list[str]:
        return [ln.strip() for ln in (self.proxy or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2)


def load_config(path: str = CONFIG_PATH) -> Config:
    data = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items()}
    raw_dict: dict = {}
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                raw_dict = raw
                data.update({k: v for k, v in raw.items() if k in data})
        except Exception:
            pass
    if "auto_refill_qty" not in raw_dict:
        legacy_q = raw_dict.get("otpgmail_refill_qty", raw_dict.get("otpcodesms_refill_qty", 5))
        data["auto_refill_qty"] = max(1, int(legacy_q or 5))
    if "auto_refill_max" not in raw_dict:
        legacy_m = raw_dict.get("otpgmail_refill_max", raw_dict.get("otpcodesms_refill_max", 200))
        data["auto_refill_max"] = max(0, int(legacy_m if legacy_m is not None else 200))
    cfg = Config()
    for key, value in data.items():
        if hasattr(cfg, key):
            if key in ("selected_gmails", "wg_selected_files"):
                if isinstance(value, list):
                    setattr(cfg, key, [str(x).strip().lower() for x in value if str(x).strip()])
                else:
                    setattr(cfg, key, [])
            else:
                setattr(cfg, key, value)
    try:
        cfg.workers = max(1, min(int(cfg.workers or 1), MAX_WORKERS))
    except Exception:
        cfg.workers = 1
    try:
        cap = int(getattr(cfg, "squeeze_max_ok_per_wave", 4) or 4)
    except Exception:
        cap = 4
    cfg.squeeze_max_ok_per_wave = cap if cap in (4, 5, 6) else 4
    try:
        cap24 = int(getattr(cfg, "squeeze_max_ok_per_24h", 6))
    except Exception:
        cap24 = 6
    cfg.squeeze_max_ok_per_24h = 0 if cap24 <= 0 else max(1, min(cap24, 50))
    try:
        wg_cd = int(getattr(cfg, "wg_tunnel_cooldown_seconds", 90))
    except Exception:
        wg_cd = 90
    cfg.wg_tunnel_cooldown_seconds = max(0, min(wg_cd, 600))
    return cfg


def save_config(cfg: Config, path: str = CONFIG_PATH) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(cfg.to_json())
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        raise


def _read_email_file(path: str) -> list[str]:
    if not path or not os.path.isfile(path):
        return []
    out: list[str] = []
    seen: set[str] = set()
    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            raw = line.strip().strip(";,")
            if not raw or raw.startswith("#"):
                continue
            value = raw.split("|", 1)[0].strip()
            if "@" not in value:
                continue
            low = value.lower()
            if low in seen:
                continue
            seen.add(low)
            out.append(low)
    return out


def read_gmails(cfg: Config) -> list[str]:
    """Doc danh sach email tu gmail_file (bo header/trung lap/khoang trang)."""
    return _read_email_file(cfg.abs(cfg.gmail_file))


def read_otpcodesms_accounts(cfg: Config) -> dict[str, "OtpCodeSmsOrder"]:
    """Doc tat ca tai khoan Gmail thue tu otpcodesms.site trong gmail_otpcodesms.txt va gmail.txt."""
    from otpcodesms import parse_otpcodesms_line

    out: dict[str, "OtpCodeSmsOrder"] = {}
    for rel in (cfg.otpcodesms_gmail_file, cfg.gmail_file):
        path = cfg.abs(rel)
        if not path or not os.path.isfile(path):
            continue
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if rel == cfg.gmail_file and "|otpcodesms|" not in line.lower():
                    continue
                acc = parse_otpcodesms_line(line)
                if acc is not None:
                    out[acc.email] = acc
    return out


def append_otpcodesms_accounts(path: str, orders: list) -> int:
    """Luu danh sach don otpcodesms.site vao gmail_otpcodesms.txt (tranh trung lap)."""
    from otpcodesms import parse_otpcodesms_line

    with _RENTAL_FILE_LOCK:
        existing: dict[str, str] = {}
        order: list[str] = []
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    acc = parse_otpcodesms_line(line)
                    if acc is not None and acc.email not in existing:
                        existing[acc.email] = acc.to_line()
                        order.append(acc.email)
        added = 0
        now_ts = int(time.time())
        for acc in orders:
            addr = acc.email.strip().lower()
            if not addr:
                continue
            if int(getattr(acc, "created_at", 0) or 0) <= 0:
                acc.created_at = now_ts
            if addr not in existing:
                order.append(addr)
                added += 1
            existing[addr] = acc.to_line()
        _atomic_write_lines(path, [existing[addr] for addr in order])
        return added


def archive_dead_otpcodesms(cfg: Config, email: str, reason: str = "") -> bool:
    """Chuyen 1 don OtpCodeSMS het han/huy ra khoi gmail_otpcodesms.txt sang otpcodesms_expired.txt."""
    from otpcodesms import parse_otpcodesms_line

    target = (email or "").strip().lower()
    src_path = cfg.abs(cfg.otpcodesms_gmail_file)
    if not target or not src_path:
        return False
    with _RENTAL_FILE_LOCK:
        if not os.path.isfile(src_path):
            return False
        keep_lines: list[str] = []
        removed_line = ""
        with open(src_path, "r", encoding="utf-8", errors="ignore") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                acc = parse_otpcodesms_line(line)
                if acc is not None and acc.email == target:
                    removed_line = line
                else:
                    keep_lines.append(line)
        if not removed_line:
            return False
        _atomic_write_lines(src_path, keep_lines)
        dead_path = cfg.abs("otpcodesms_expired.txt")
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(dead_path, "a", encoding="utf-8") as fh:
            fh.write(f"{removed_line} # {stamp} | {reason}\n")
        return True


def read_shopmailmmo_accounts(cfg: Config) -> dict[str, "ShopMailMMOOrder"]:
    """Doc tat ca tai khoan thue tu ShopMailMMO.com trong gmail_shopmailmmo.txt va gmail.txt."""
    from shopmailmmo import parse_shopmailmmo_line

    out: dict[str, "ShopMailMMOOrder"] = {}
    for rel in (cfg.shopmailmmo_gmail_file, cfg.gmail_file):
        path = cfg.abs(rel)
        if not path or not os.path.isfile(path):
            continue
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                acc = parse_shopmailmmo_line(line)
                if acc is not None:
                    out[acc.email] = acc
    return out


def append_shopmailmmo_accounts(path: str, orders: list) -> int:
    """Luu danh sach don ShopMailMMO.com vao gmail_shopmailmmo.txt (tranh trung lap)."""
    from shopmailmmo import parse_shopmailmmo_line

    with _RENTAL_FILE_LOCK:
        existing: dict[str, str] = {}
        order: list[str] = []
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    acc = parse_shopmailmmo_line(line)
                    if acc is not None and acc.email not in existing:
                        existing[acc.email] = acc.to_line()
                        order.append(acc.email)
        added = 0
        now_ts = int(time.time())
        for acc in orders:
            addr = acc.email.strip().lower()
            if not addr:
                continue
            if int(getattr(acc, "created_at", 0) or 0) <= 0:
                acc.created_at = now_ts
            if addr not in existing:
                order.append(addr)
                added += 1
            existing[addr] = acc.to_line()
        _atomic_write_lines(path, [existing[addr] for addr in order])
        return added


def archive_dead_shopmailmmo(cfg: Config, email: str, reason: str = "") -> bool:
    """Chuyen 1 don ShopMailMMO het han/huy/du 5 acc ra khoi gmail_shopmailmmo.txt sang shopmailmmo_expired.txt."""
    from shopmailmmo import parse_shopmailmmo_line

    target = (email or "").strip().lower()
    src_path = cfg.abs(cfg.shopmailmmo_gmail_file)
    if not target or not src_path:
        return False
    with _RENTAL_FILE_LOCK:
        if not os.path.isfile(src_path):
            return False
        keep_lines: list[str] = []
        removed_line = ""
        with open(src_path, "r", encoding="utf-8", errors="ignore") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                acc = parse_shopmailmmo_line(line)
                if acc is not None and acc.email == target:
                    removed_line = line
                else:
                    keep_lines.append(line)
        if not removed_line:
            return False
        _atomic_write_lines(src_path, keep_lines)
        dead_path = cfg.abs("shopmailmmo_expired.txt")
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(dead_path, "a", encoding="utf-8") as fh:
            fh.write(f"{removed_line} # {stamp} | {reason}\n")
        return True


def read_gmail94_accounts(cfg: Config) -> dict[str, "Gmail94Order"]:
    """Doc tat ca tai khoan thue tu Gmail94.com trong gmail_gmail94.txt va gmail.txt."""
    from gmail94 import parse_gmail94_line

    out: dict[str, "Gmail94Order"] = {}
    for rel in (cfg.gmail94_gmail_file, cfg.gmail_file):
        path = cfg.abs(rel)
        if not path or not os.path.isfile(path):
            continue
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                acc = parse_gmail94_line(line)
                if acc is not None:
                    out[acc.email] = acc
    return out


def append_gmail94_accounts(path: str, orders: list) -> int:
    """Luu danh sach don Gmail94.com vao gmail_gmail94.txt (tranh trung lap)."""
    from gmail94 import parse_gmail94_line

    with _RENTAL_FILE_LOCK:
        existing: dict[str, str] = {}
        order: list[str] = []
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    acc = parse_gmail94_line(line)
                    if acc is not None and acc.email not in existing:
                        existing[acc.email] = acc.to_line()
                        order.append(acc.email)
        added = 0
        now_ts = int(time.time())
        for acc in orders:
            addr = acc.email.strip().lower()
            if not addr:
                continue
            if int(getattr(acc, "created_at", 0) or 0) <= 0:
                acc.created_at = now_ts
            if addr not in existing:
                order.append(addr)
                added += 1
            existing[addr] = acc.to_line()
        _atomic_write_lines(path, [existing[addr] for addr in order])
        return added


def archive_dead_gmail94(cfg: Config, email: str, reason: str = "") -> bool:
    """Chuyen 1 don Gmail94 het han/huy ra khoi gmail_gmail94.txt sang gmail94_expired.txt."""
    from gmail94 import parse_gmail94_line

    target = (email or "").strip().lower()
    src_path = cfg.abs(cfg.gmail94_gmail_file)
    if not target or not src_path:
        return False
    with _RENTAL_FILE_LOCK:
        if not os.path.isfile(src_path):
            return False
        keep_lines: list[str] = []
        removed_line = ""
        with open(src_path, "r", encoding="utf-8", errors="ignore") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                acc = parse_gmail94_line(line)
                if acc is not None and acc.email == target:
                    removed_line = line
                else:
                    keep_lines.append(line)
        if not removed_line:
            return False
        _atomic_write_lines(src_path, keep_lines)
        dead_path = cfg.abs("gmail94_expired.txt")
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(dead_path, "a", encoding="utf-8") as fh:
            fh.write(f"{removed_line} # {stamp} | {reason}\n")
        return True


def write_email_list(path: str, emails: list[str]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    seen: set[str] = set()
    clean: list[str] = []
    for item in emails:
        low = str(item or "").strip().lower()
        if low and "@" in low and low not in seen:
            seen.add(low)
            clean.append(low)
    with open(path, "w", encoding="utf-8") as fh:
        for email in clean:
            fh.write(email + "\n")


RENTAL_MAX_AGE_SECONDS = 24 * 3600
STATE_KEEP_MIN_SECONDS = 3 * 86400


def rental_max_age_seconds(cfg: Config) -> int:
    """Tra ve so giay toi da giu mail thue (0 = khong tu dong xoa, mac dinh 24h)."""
    raw = getattr(cfg, "rental_max_age_hours", 24)
    try:
        hrs = int(raw if raw is not None else 24)
    except (TypeError, ValueError):
        hrs = 24
    return 0 if hrs <= 0 else hrs * 3600


def prune_expired_rentals(cfg: Config, max_age_sec: int | None = None) -> dict[str, int]:
    """Tu dong xoa & chuyen sang *_expired.txt moi mail thue qua han theo cfg.rental_max_age_hours (0 = tat)."""
    from gmail94 import parse_gmail94_line
    from otpcodesms import parse_otpcodesms_line
    from shopmailmmo import parse_shopmailmmo_line

    eff_max_sec = rental_max_age_seconds(cfg) if max_age_sec is None else max(0, int(max_age_sec))
    removed = {"gmail94": 0, "shopmailmmo": 0, "otpcodesms": 0}
    if eff_max_sec <= 0:
        return removed
    eff_hours = max(1, int(round(eff_max_sec / 3600.0)))
    now_ts = int(time.time())
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")

    def _prune_file(src_rel: str, dead_rel: str, parser, is_expired, stamp_missing, key: str) -> None:
        src_path = cfg.abs(src_rel)
        if not src_path:
            return
        with _RENTAL_FILE_LOCK:
            if not os.path.isfile(src_path):
                return
            keep_lines: list[str] = []
            expired_lines: list[str] = []
            changed = False
            try:
                with open(src_path, "r", encoding="utf-8", errors="ignore") as fh:
                    raw_lines = [ln.strip() for ln in fh if ln.strip()]
            except Exception:
                return
            for line in raw_lines:
                acc = parser(line)
                if acc is None:
                    keep_lines.append(line)
                    continue
                if is_expired(acc):
                    expired_lines.append(line)
                    changed = True
                else:
                    new_line = stamp_missing(acc, line)
                    if new_line != line:
                        changed = True
                    keep_lines.append(new_line)
            if not changed:
                return
            try:
                _atomic_write_lines(src_path, keep_lines)
            except Exception:
                return
            if expired_lines:
                removed[key] = len(expired_lines)
                dead_path = cfg.abs(dead_rel)
                try:
                    with open(dead_path, "a", encoding="utf-8") as fh:
                        for ln in expired_lines:
                            fh.write(f"{ln} # {stamp} | auto_expired_{eff_hours}h\n")
                except Exception:
                    pass

    _prune_file(
        cfg.gmail94_gmail_file,
        "gmail94_expired.txt",
        parse_gmail94_line,
        lambda a: int(getattr(a, "created_at", 0) or 0) > 0 and (now_ts - int(a.created_at)) >= eff_max_sec,
        lambda a, ln: (setattr(a, "created_at", now_ts) or a.to_line())
        if int(getattr(a, "created_at", 0) or 0) <= 0
        else ln,
        "gmail94",
    )
    _prune_file(
        cfg.shopmailmmo_gmail_file,
        "shopmailmmo_expired.txt",
        parse_shopmailmmo_line,
        lambda a: int(getattr(a, "created_at", 0) or 0) > 0 and (now_ts - int(a.created_at)) >= eff_max_sec,
        lambda a, ln: (setattr(a, "created_at", now_ts) or a.to_line())
        if int(getattr(a, "created_at", 0) or 0) <= 0
        else ln,
        "shopmailmmo",
    )
    _prune_file(
        cfg.otpcodesms_gmail_file,
        "otpcodesms_expired.txt",
        parse_otpcodesms_line,
        lambda a: int(getattr(a, "created_at", 0) or 0) > 0 and (now_ts - int(a.created_at)) >= eff_max_sec,
        lambda a, ln: (setattr(a, "created_at", now_ts) or a.to_line())
        if int(getattr(a, "created_at", 0) or 0) <= 0
        else ln,
        "otpcodesms",
    )
    return removed


def load_all_gmail_entries(cfg: Config) -> list[tuple[str, str]]:
    """Tra ve danh sach (email, source) voi source = 'direct' | 'otpcodesms' | 'shopmailmmo' | 'gmail94'.

    Tu dong don sach mail thue qua han theo cfg.rental_max_age_hours truoc khi nap.
    """
    from gmail94 import parse_gmail94_line
    from otpcodesms import parse_otpcodesms_line
    from shopmailmmo import parse_shopmailmmo_line

    prune_expired_rentals(cfg)

    otpcodesms_map = read_otpcodesms_accounts(cfg)
    shopmailmmo_map = read_shopmailmmo_accounts(cfg)
    gmail94_map = read_gmail94_accounts(cfg)
    tagged_in_main: dict[str, str] = {}
    main_order: list[str] = []
    main_path = cfg.abs(cfg.gmail_file)
    if os.path.isfile(main_path):
        with open(main_path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                raw = line.strip().strip(";,")
                if not raw or raw.startswith("#"):
                    continue
                cs_acc = parse_otpcodesms_line(raw)
                if cs_acc is not None and "|otpcodesms|" in raw.lower():
                    addr = cs_acc.email
                    if addr not in tagged_in_main:
                        main_order.append(addr)
                    tagged_in_main[addr] = "otpcodesms"
                    continue
                smm_acc = parse_shopmailmmo_line(raw)
                if smm_acc is not None and "|shopmailmmo|" in raw.lower():
                    addr = smm_acc.email
                    if addr not in tagged_in_main:
                        main_order.append(addr)
                    tagged_in_main[addr] = "shopmailmmo"
                    continue
                g94_acc = parse_gmail94_line(raw)
                if g94_acc is not None:
                    addr = g94_acc.email
                    if addr not in tagged_in_main:
                        main_order.append(addr)
                    tagged_in_main[addr] = "gmail94"
                    continue
                parts = [p.strip() for p in raw.split("|")]
                addr = parts[0].lower()
                if "@" not in addr:
                    continue
                if addr not in tagged_in_main:
                    main_order.append(addr)
                if len(parts) >= 2 and parts[1].lower() == "otpcodesms":
                    tagged_in_main[addr] = "otpcodesms"
                elif len(parts) >= 2 and parts[1].lower() == "shopmailmmo":
                    tagged_in_main[addr] = "shopmailmmo"
                elif len(parts) >= 2 and parts[1].lower() == "gmail94":
                    tagged_in_main[addr] = "gmail94"
                elif addr not in tagged_in_main:
                    tagged_in_main[addr] = "direct"

    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for addr in main_order:
        if addr in seen:
            continue
        seen.add(addr)
        if addr in otpcodesms_map or tagged_in_main.get(addr) == "otpcodesms":
            src = "otpcodesms"
        elif addr in shopmailmmo_map or tagged_in_main.get(addr) == "shopmailmmo":
            src = "shopmailmmo"
        elif addr in gmail94_map or tagged_in_main.get(addr) == "gmail94":
            src = "gmail94"
        else:
            src = "direct"
        entries.append((addr, src))
    for addr in otpcodesms_map:
        if addr in seen:
            continue
        seen.add(addr)
        entries.append((addr, "otpcodesms"))
    for addr in shopmailmmo_map:
        if addr in seen:
            continue
        seen.add(addr)
        entries.append((addr, "shopmailmmo"))
    for addr in gmail94_map:
        if addr in seen:
            continue
        seen.add(addr)
        entries.append((addr, "gmail94"))
    return entries


def read_used(cfg: Config) -> set[str]:
    path = cfg.abs(cfg.used_file)
    if not os.path.isfile(path):
        return set()
    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
        return {ln.strip().lower() for ln in fh if ln.strip()}


def append_used(cfg: Config, email: str) -> None:
    path = cfg.abs(cfg.used_file)
    with _USED_FILE_LOCK:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(email.lower() + "\n")


def read_redeemed(cfg: Config) -> set[str]:
    path = cfg.abs(cfg.redeemed_file)
    if not os.path.isfile(path):
        return set()
    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
        return {ln.strip().lower() for ln in fh if ln.strip()}


def append_redeemed(cfg: Config, email: str) -> None:
    path = cfg.abs(cfg.redeemed_file)
    with _USED_FILE_LOCK:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(email.lower() + "\n")


def remove_redeemed(cfg: Config, email: str) -> None:
    """Go gmail khoi da_quy_doi.txt sau khi da xoa khoi Meta de lan sau tao acc moi van quy doi duoc."""
    path = cfg.abs(cfg.redeemed_file)
    with _USED_FILE_LOCK:
        if not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                lines = [ln.strip() for ln in fh if ln.strip()]
        except Exception:
            return
        keep = [ln for ln in lines if ln.lower() != email.lower()]
        if len(keep) == len(lines):
            return
        try:
            _atomic_write_lines(path, keep)
        except Exception:
            pass


def remove_used(cfg: Config, email: str) -> None:
    """Go gmail khoi so 'dang ban' khi da xoa no khoi Tai khoan Meta."""
    path = cfg.abs(cfg.used_file)
    with _USED_FILE_LOCK:
        if not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                lines = [ln.strip() for ln in fh if ln.strip()]
        except Exception:
            return
        keep = [ln for ln in lines if ln.lower() != email.lower()]
        if len(keep) == len(lines):
            return
        try:
            _atomic_write_lines(path, keep)
        except Exception:
            pass


def append_created(cfg: Config, gmail: str, alias: str, code: str) -> None:
    """Luu lich su gmail -> email thay the -> ma moi."""
    path = cfg.abs(cfg.created_file)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    import time as _time
    stamp = _time.strftime("%Y-%m-%d %H:%M:%S")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"{gmail.lower()}|{alias.lower()}|{code}|{stamp}\n")


def read_created_stats(cfg: Config) -> tuple[dict[str, int], dict[str, str]]:
    """Doc tong so acc da tao va moc thoi gian tao thanh cong gan nhat (dd/MM HH:mm) theo tung Gmail."""
    path = cfg.abs(cfg.created_file)
    counts: dict[str, int] = {}
    last_raw: dict[str, str] = {}
    if not os.path.isfile(path):
        return counts, {}
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "|" not in line:
                    continue
                parts = [p.strip() for p in line.split("|")]
                addr = parts[0].lower()
                if "@" not in addr:
                    continue
                counts[addr] = counts.get(addr, 0) + 1
                if len(parts) >= 4 and parts[3]:
                    ts_str = parts[3]
                    if ts_str > last_raw.get(addr, ""):
                        last_raw[addr] = ts_str
    except Exception:
        pass
    last_fmt: dict[str, str] = {}
    for addr, ts_str in last_raw.items():
        # Chuyen 'YYYY-MM-DD HH:MM:SS' -> 'DD/MM HH:MM'
        try:
            st = time.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S")
            last_fmt[addr] = time.strftime("%d/%m %H:%M", st)
        except Exception:
            last_fmt[addr] = ts_str[:16]
    return counts, last_fmt


def read_created_counts(cfg: Config) -> dict[str, int]:
    """Dem tong so tai khoan Muse da tao thanh cong theo tung Gmail tu acc_da_tao.txt."""
    counts, _ = read_created_stats(cfg)
    return counts


def read_created_24h_timestamps(cfg: Config, window_sec: float = 86400.0) -> dict[str, list[float]]:
    """Doc cac moc unix timestamp tao acc thanh cong trong cua so 24h gan nhat theo tung Gmail."""
    path = cfg.abs(cfg.created_file)
    out: dict[str, list[float]] = {}
    if not path or not os.path.isfile(path):
        return out
    cutoff = time.time() - max(60.0, float(window_sec))
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "|" not in line:
                    continue
                parts = [p.strip() for p in line.split("|")]
                if len(parts) < 4 or "@" not in parts[0] or not parts[3]:
                    continue
                try:
                    ts = time.mktime(time.strptime(parts[3][:19], "%Y-%m-%d %H:%M:%S"))
                except Exception:
                    continue
                if ts >= cutoff:
                    out.setdefault(parts[0].lower(), []).append(ts)
    except Exception:
        pass
    for tss in out.values():
        tss.sort()
    return out


def read_rental_timestamps(cfg: Config) -> dict[str, int]:
    """Tra ve unix timestamp luc thue cua tung mail thue (ShopMailMMO, Gmail94, OtpCodeSMS)."""
    rented: dict[str, int] = {}
    for addr, acc in read_gmail94_accounts(cfg).items():
        ts = int(getattr(acc, "created_at", 0) or 0)
        if ts > 0:
            rented[addr] = ts
    for addr, acc in read_shopmailmmo_accounts(cfg).items():
        ts = int(getattr(acc, "created_at", 0) or 0)
        if ts > 0:
            rented[addr] = ts
    for addr, acc in read_otpcodesms_accounts(cfg).items():
        ts = int(getattr(acc, "created_at", 0) or 0)
        if ts > 0:
            rented[addr] = ts
    return rented


def read_gmail_states(cfg: Config) -> dict[str, dict]:
    """Doc trang thai vat kiet 3 tang (gmail_state.json) cua tung Gmail."""
    path = cfg.abs(getattr(cfg, "gmail_state_file", "gmail_state.json") or "gmail_state.json")
    now = time.time()
    out: dict[str, dict] = {}
    with _GMAIL_STATE_LOCK:
        if not os.path.isfile(path):
            return out
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                raw = json.load(fh)
        except Exception:
            return out
    if not isinstance(raw, dict):
        return out
    state_keep_sec = max(STATE_KEEP_MIN_SECONDS, rental_max_age_seconds(cfg) or (30 * 86400))
    for addr, info in raw.items():
        low = str(addr or "").strip().lower()
        if not low or "@" not in low or not isinstance(info, dict):
            continue
        stage = int(info.get("stage", 1) or 1)
        cd_until = float(info.get("cooldown_until", 0.0) or 0.0)
        updated_at = float(info.get("updated_at", 0.0) or 0.0)
        if updated_at > 0 and (now - updated_at) > state_keep_sec and cd_until <= now:
            continue
        out[low] = {
            "stage": max(1, min(stage, 3)),
            "cooldown_until": cd_until,
            "reason": str(info.get("reason", "") or ""),
            "updated_at": updated_at,
            "wakes": max(0, int(info.get("wakes", 0) or 0)),
            "wave_ok": max(0, int(info.get("wave_ok", 0) or 0)),
        }
    return out


def _write_gmail_states_unlocked(path: str, data: dict[str, dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def save_gmail_state(
    cfg: Config,
    email: str,
    stage: int,
    cooldown_until: float,
    reason: str = "",
    wakes: int = 0,
    wave_ok: int = 0,
) -> None:
    """Luu trang thai nghi hoi suc / ngu 6h va so acc trong dot hien tai cua 1 Gmail."""
    low = (email or "").strip().lower()
    if not low or "@" not in low:
        return
    path = cfg.abs(getattr(cfg, "gmail_state_file", "gmail_state.json") or "gmail_state.json")
    now = time.time()
    with _GMAIL_STATE_LOCK:
        data: dict[str, dict] = {}
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict):
                    data = raw
            except Exception:
                data = {}
        data[low] = {
            "stage": max(1, min(int(stage), 3)),
            "cooldown_until": round(float(cooldown_until), 1),
            "reason": str(reason or "")[:100],
            "updated_at": round(now, 1),
            "wakes": max(0, int(wakes or 0)),
            "wave_ok": max(0, int(wave_ok or 0)),
        }
        state_keep_sec = max(STATE_KEEP_MIN_SECONDS, rental_max_age_seconds(cfg) or (30 * 86400))
        for k in list(data.keys()):
            v = data.get(k)
            if not isinstance(v, dict):
                data.pop(k, None)
                continue
            upd = float(v.get("updated_at", 0.0) or 0.0)
            cd = float(v.get("cooldown_until", 0.0) or 0.0)
            if upd > 0 and (now - upd) > state_keep_sec and cd <= now:
                data.pop(k, None)
        try:
            _write_gmail_states_unlocked(path, data)
        except Exception:
            pass


def clear_gmail_state(cfg: Config, email: str) -> None:
    """Xoa trang thai nghi/can khi Gmail da hoi suc OK hoac bi loai vinh vien."""
    low = (email or "").strip().lower()
    if not low:
        return
    path = cfg.abs(getattr(cfg, "gmail_state_file", "gmail_state.json") or "gmail_state.json")
    with _GMAIL_STATE_LOCK:
        if not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                raw = json.load(fh)
        except Exception:
            return
        if not isinstance(raw, dict) or low not in raw:
            return
        raw.pop(low, None)
        try:
            _write_gmail_states_unlocked(path, raw)
        except Exception:
            pass


_WG_BAN_LOCK = threading.Lock()


def remove_selected_wg_file(cfg: Config, conf_name: str) -> bool:
    """Tu dong bo tich 1 file .conf (VD dinh age_gate / 0 OK) khoi cfg.wg_selected_files va config.json."""
    target = os.path.basename(str(conf_name or "")).strip().lower()
    if not target:
        return False
    removed = False
    with _WG_BAN_LOCK:
        cur = [str(x).strip().lower() for x in (cfg.wg_selected_files or []) if str(x).strip()]
        if target in cur:
            cfg.wg_selected_files = [x for x in cur if x != target]
            removed = True
        if os.path.isfile(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8", errors="ignore") as fh:
                    disk = json.load(fh)
                if isinstance(disk, dict) and isinstance(disk.get("wg_selected_files"), list):
                    disk_sel = [str(x).strip().lower() for x in disk["wg_selected_files"] if str(x).strip()]
                    if target in disk_sel:
                        disk["wg_selected_files"] = [x for x in disk_sel if x != target]
                        tmp = CONFIG_PATH + ".tmp"
                        with open(tmp, "w", encoding="utf-8") as fh:
                            json.dump(disk, fh, ensure_ascii=False, indent=2)
                        os.replace(tmp, CONFIG_PATH)
                        removed = True
            except Exception:
                pass
    return removed
