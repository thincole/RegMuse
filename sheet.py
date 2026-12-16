"""Ghi ket qua len Google Sheet (gspread) + backup CSV tai may."""
from __future__ import annotations

import csv
import os
import re
import threading
import time
from typing import Callable

from config import Config

HEADER = ["STT", "Muse", "Mã Mời", "Status", "Gmail", "Thời Gian", "IP", "Cookie Hub"]
INVITE_CODE_RE = re.compile(r"^[A-Z0-9]{6}$")
VPN_FILE_RE = re.compile(r"([A-Za-z0-9_.-]+\.(?:conf|ovpn))", re.I)
IPV4_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
WG_ENDPOINT_RE = re.compile(r"^\s*Endpoint\s*=\s*(\d{1,3}(?:\.\d{1,3}){3})\b", re.I | re.M)
OVPN_REMOTE_RE = re.compile(r"^\s*remote\s+(\d{1,3}(?:\.\d{1,3}){3})\b", re.I | re.M)


def _extract_conf_ips(path: str) -> set[str]:
    """Doc cac dia chi IPv4 Endpoint / remote trong file .conf hoac .ovpn."""
    try:
        txt = open(path, "r", encoding="utf-8", errors="ignore").read(65536)
    except Exception:
        return set()
    ips: set[str] = set()
    for m in WG_ENDPOINT_RE.findall(txt):
        ips.add(m)
    for m in OVPN_REMOTE_RE.findall(txt):
        ips.add(m)
    return ips


def read_good_ips(cfg: Config) -> dict:
    """Doc cot G (IP) cac dong reg Thanh cong tu Google Sheet (du phong ket_qua.csv)."""
    rows: list[list[str]] = []
    source = ""
    err_msg = ""

    if cfg.sheet_enabled and cfg.sheet_id.strip():
        json_path = cfg.abs(cfg.sheet_json)
        if os.path.isfile(json_path):
            try:
                import gspread
                from google.oauth2.service_account import Credentials

                scopes = [
                    "https://www.googleapis.com/auth/spreadsheets",
                    "https://www.googleapis.com/auth/drive",
                ]
                creds = Credentials.from_service_account_file(json_path, scopes=scopes)
                client = gspread.authorize(creds)
                book = client.open_by_key(cfg.sheet_id.strip())
                ws = book.worksheet(cfg.sheet_name.strip() or "Sheet1")
                rows = ws.get_all_values()
                source = f"Google Sheet ({cfg.sheet_name.strip() or 'Sheet1'})"
            except Exception as exc:
                err_msg = str(exc)

    if not rows:
        csv_path = cfg.abs(cfg.results_csv)
        if os.path.isfile(csv_path):
            try:
                with open(csv_path, "r", encoding="utf-8-sig", newline="") as fh:
                    rows = list(csv.reader(fh))
                source = os.path.basename(csv_path)
            except Exception as exc:
                if not err_msg:
                    err_msg = str(exc)

    file_counts: dict[str, int] = {}
    ip_counts: dict[str, int] = {}
    subnets: set[str] = set()
    ok_rows = 0

    for row in rows[1:]:
        if len(row) < 7:
            continue
        status = str(row[3] or "").strip().lower()
        ip_cell = str(row[6] or "").strip()
        if not ip_cell:
            continue
        if status and (status.startswith("lỗi") or status.startswith("loi") or status.startswith("bỏ qua")):
            continue
        ok_rows += 1
        for fn in VPN_FILE_RE.findall(ip_cell):
            key = fn.strip().lower()
            file_counts[key] = file_counts.get(key, 0) + 1
        for ip in IPV4_RE.findall(ip_cell):
            ip_counts[ip] = ip_counts.get(ip, 0) + 1
            parts = ip.split(".")
            if len(parts) == 4:
                subnets.add(".".join(parts[:3]) + ".")

    return {
        "source": source,
        "ok_rows": ok_rows,
        "file_counts": file_counts,
        "ip_counts": ip_counts,
        "subnets": subnets,
        "error": err_msg,
    }


def match_good_vpn_files(files: list[str], good: dict) -> tuple[list[str], list[str]]:
    """Loc danh sach file .conf/.ovpn khop ten file hoac dai IP ngon tu cot G.

    Tra ve (danh_sach_ten_file_lowercase, danh_sach_nhan_tom_tat).
    """
    file_counts: dict[str, int] = dict(good.get("file_counts") or {})
    subnets: set[str] = set(good.get("subnets") or set())
    by_name = {os.path.basename(p).lower(): p for p in files}

    exact_matches: list[tuple[int, str]] = []
    good_entry_ips: set[str] = set()
    for low_name, full_path in by_name.items():
        cnt = file_counts.get(low_name, 0)
        if cnt > 0:
            exact_matches.append((cnt, low_name))
            good_entry_ips.update(_extract_conf_ips(full_path))

    exact_matches.sort(key=lambda x: (-x[0], x[1]))
    matched_names = [name for _, name in exact_matches]
    matched_set = set(matched_names)
    labels = [f"{name} ({cnt} OK)" for cnt, name in exact_matches]

    extra_matches: list[str] = []
    for low_name, full_path in sorted(by_name.items()):
        if low_name in matched_set:
            continue
        ep_ips = _extract_conf_ips(full_path)
        if not ep_ips:
            continue
        same_entry = bool(ep_ips & good_entry_ips)
        same_subnet = any(any(ip.startswith(sn) for sn in subnets) for ip in ep_ips)
        if same_entry or same_subnet:
            extra_matches.append(low_name)
            matched_set.add(low_name)
            labels.append(f"{low_name} (cùng dải)")

    return matched_names + extra_matches, labels


class SheetWriter:
    def __init__(self, cfg: Config, log: Callable[[str], None]):
        self.cfg = cfg
        self.log = log
        self.lock = threading.Lock()
        self.ws = None
        self.error = ""
        self._last_invite = ""
        self._connect()

    def _connect(self) -> None:
        if not self.cfg.sheet_enabled:
            self.error = "tắt trong cài đặt"
            return
        if not self.cfg.sheet_id.strip():
            self.error = "chưa nhập ID sheet"
            return
        json_path = self.cfg.abs(self.cfg.sheet_json)
        if not os.path.isfile(json_path):
            self.error = f"không thấy file JSON: {json_path}"
            return
        try:
            import gspread
            from google.oauth2.service_account import Credentials

            scopes = ["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
            creds = Credentials.from_service_account_file(json_path, scopes=scopes)
            client = gspread.authorize(creds)
            book = client.open_by_key(self.cfg.sheet_id.strip())
            self.ws = book.worksheet(self.cfg.sheet_name.strip() or "Sheet1")
            self._ensure_header()
            self.log(f"Sheet OK: {self.cfg.sheet_name}")
        except Exception as exc:
            self.error = str(exc)
            self.ws = None
            self.log(f"! Không kết nối được Google Sheet: {exc}")

    def _ensure_header(self) -> None:
        if self.ws is None:
            return
        try:
            if getattr(self.ws, "col_count", len(HEADER)) < len(HEADER):
                self.ws.add_cols(len(HEADER) - self.ws.col_count)
        except Exception:
            pass
        values = self.ws.row_values(1)
        if not values or not any(v.strip() for v in values):
            self.ws.append_row(HEADER, value_input_option="USER_ENTERED")
            return
        for index, name in enumerate(HEADER, start=1):
            current = values[index - 1].strip() if index <= len(values) else ""
            if not current:
                self.ws.update_cell(1, index, name)

    def next_stt(self) -> int:
        """STT = so lon nhat dang co + 1 (khong dem dong, tranh trung khi xoa dong)."""
        if self.ws is None:
            return self._csv_count() + 1
        try:
            values = self.ws.col_values(1)
            numbers = []
            for value in values:
                value = str(value).strip()
                if value.isdigit():
                    numbers.append(int(value))
            return (max(numbers) + 1) if numbers else 1
        except Exception:
            return self._csv_count() + 1

    def _csv_count(self) -> int:
        path = self.cfg.abs(self.cfg.results_csv)
        if not os.path.isfile(path):
            return 0
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            return max(sum(1 for _ in csv.reader(fh)) - 1, 0)

    def _csv_last_invite(self) -> str:
        path = self.cfg.abs(self.cfg.results_csv)
        if not os.path.isfile(path):
            return ""
        try:
            with open(path, "r", encoding="utf-8-sig", newline="") as fh:
                rows = list(csv.reader(fh))
            for row in reversed(rows[1:]):
                if len(row) >= 3:
                    cand = str(row[2] or "").strip().upper()
                    if INVITE_CODE_RE.match(cand):
                        return cand
        except Exception:
            pass
        return ""

    def last_invite_code(self) -> str:
        """Doc ma moi 6 ky tu gan nhat o cot C (ben tren hang sap ghi) tu Google Sheet / CSV."""
        with self.lock:
            if self.ws is not None:
                try:
                    values = self.ws.col_values(3)
                    for val in reversed(values[1:]):
                        cand = str(val or "").strip().upper()
                        if INVITE_CODE_RE.match(cand):
                            self._last_invite = cand
                            return cand
                except Exception:
                    pass
            if self._last_invite and INVITE_CODE_RE.match(self._last_invite):
                return self._last_invite
            return self._csv_last_invite()

    def append(
        self,
        email: str,
        code: str,
        status: str,
        gmail: str = "",
        ip: str = "",
        hub_status: str = "",
    ) -> None:
        with self.lock:
            clean_code = str(code or "").strip().upper()
            if INVITE_CODE_RE.match(clean_code):
                self._last_invite = clean_code
            st_low = str(status or "").strip().lower()
            is_ok = bool(st_low) and not (st_low.startswith("lỗi") or st_low.startswith("loi") or st_low.startswith("bỏ qua"))
            ok_stamp = time.strftime("OK-%d/%m/%Y %H:%M:%S") if is_ok else ""
            ip_val = str(ip or "").strip() if is_ok else ""
            hub_val = str(hub_status or "").strip() if is_ok else ""
            if not is_ok:
                self._append_csv(["", email, code, status, gmail, "", "", ""])
                return
            stt = self.next_stt()
            row = [stt, email, code, status, gmail, ok_stamp, ip_val, hub_val]
            extra = (
                (f" | {ok_stamp}" if ok_stamp else "")
                + (f" | {ip_val}" if ip_val else "")
                + (f" | {hub_val}" if hub_val else "")
            )
            if self.ws is not None:
                try:
                    self.ws.append_row(row, value_input_option="USER_ENTERED")
                    self.log(f"  + đã ghi Sheet dòng {stt}: {email} | {code} | {status}{extra}")
                except Exception as exc:
                    self._connect()
                    if self.ws is not None:
                        try:
                            stt = self.next_stt()
                            row = [stt, email, code, status, gmail, ok_stamp, ip_val, hub_val]
                            self.ws.append_row(row, value_input_option="USER_ENTERED")
                            self.log(f"  + đã ghi Sheet dòng {stt}: {email} | {code} | {status}{extra}")
                        except Exception as exc2:
                            self.log(f"  ! ghi Sheet lỗi ({exc2}), ghi CSV")
                    else:
                        self.log(f"  ! ghi Sheet lỗi ({exc}), ghi CSV")
            self._append_csv(row)

    def _append_csv(self, row: list) -> None:
        path = self.cfg.abs(self.cfg.results_csv)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        new_file = not os.path.isfile(path)
        for attempt in range(3):
            try:
                with open(path, "a", encoding="utf-8-sig", newline="") as fh:
                    writer = csv.writer(fh)
                    if new_file:
                        writer.writerow(HEADER)
                    writer.writerow(row)
                return
            except PermissionError:
                time.sleep(1)
            except Exception:
                return
