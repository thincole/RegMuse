"""Thread-safe Google Sheets writer (gspread) with Service Account auth, retry, and CSV fallback."""
from __future__ import annotations

import csv
import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Iterable, Sequence

import gspread
from google.oauth2.service_account import Credentials

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
]

DEFAULT_HEADERS = ["STT", "Thoi gian", "Muc", "Gia tri", "Trang thai", "Ghi chu"]


@dataclass
class SheetConfig:
    sheet_id: str = ""
    worksheet_name: str = "Sheet1"
    credentials_json: str = ""
    csv_fallback_path: str = "backup_records.csv"
    headers: list[str] = field(default_factory=lambda: list(DEFAULT_HEADERS))

    def is_sheets_configured(self) -> bool:
        return bool(
            self.sheet_id.strip()
            and self.worksheet_name.strip()
            and self.credentials_json.strip()
        )


def load_config(path: str) -> SheetConfig:
    if not os.path.isfile(path):
        return SheetConfig()
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    if not isinstance(raw, dict):
        return SheetConfig()
    valid = {k: v for k, v in raw.items() if k in SheetConfig.__dataclass_fields__}
    return SheetConfig(**valid)


def save_config(path: str, cfg: SheetConfig) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(asdict(cfg), f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def read_service_account_email(credentials_json: str) -> str:
    try:
        with open(credentials_json, "r", encoding="utf-8") as f:
            data = json.load(f)
        return str(data.get("client_email", "")).strip()
    except Exception:
        return ""


class GoogleSheetsWriter:
    """Appends structured rows to Google Sheets with retry and automatic local CSV backup."""

    def __init__(self, cfg: SheetConfig, max_retries: int = 3, base_delay: float = 1.5) -> None:
        self.cfg = cfg
        self.max_retries = max(1, max_retries)
        self.base_delay = max(0.2, base_delay)
        self._lock = threading.Lock()
        self._worksheet: gspread.Worksheet | None = None
        self._row_index: int = 0

    def reset_connection(self) -> None:
        with self._lock:
            self._worksheet = None

    def _connect_locked(self) -> gspread.Worksheet:
        if self._worksheet is not None:
            return self._worksheet

        cred_path = self.cfg.credentials_json.strip()
        sheet_id = self.cfg.sheet_id.strip()
        ws_name = self.cfg.worksheet_name.strip() or "Sheet1"

        if not cred_path or not os.path.isfile(cred_path):
            raise FileNotFoundError(f"Khong tim thay file JSON credentials: {cred_path}")
        if not sheet_id:
            raise ValueError("Chua nhap Sheet ID.")

        creds = Credentials.from_service_account_file(cred_path, scopes=SCOPES)
        client = gspread.authorize(creds)
        spreadsheet = client.open_by_key(sheet_id)

        try:
            ws = spreadsheet.worksheet(ws_name)
        except gspread.WorksheetNotFound:
            cols = max(len(self.cfg.headers), 6)
            ws = spreadsheet.add_worksheet(title=ws_name, rows=1000, cols=cols)

        self._ensure_header_locked(ws)
        self._worksheet = ws
        return ws

    def _ensure_header_locked(self, ws: gspread.Worksheet) -> None:
        headers = list(self.cfg.headers or DEFAULT_HEADERS)
        existing_first = ws.row_values(1)
        if not existing_first:
            ws.append_row(headers, value_input_option="USER_ENTERED")
            self._row_index = 0
        else:
            all_col1 = ws.col_values(1)
            self._row_index = max(0, len(all_col1) - 1)

    def test_connection(self) -> tuple[bool, str]:
        with self._lock:
            self._worksheet = None
            try:
                ws = self._connect_locked()
                email = read_service_account_email(self.cfg.credentials_json)
                return True, f"Ket noi OK -> '{ws.spreadsheet.title}' / '{ws.title}' ({email})"
            except gspread.exceptions.APIError as e:
                email = read_service_account_email(self.cfg.credentials_json)
                hint = f" (Hay share quyen Editor cho {email})" if email else ""
                return False, f"Loi Google API: {e}{hint}"
            except Exception as e:
                return False, f"Loi ket noi: {e}"

    def _write_csv_locked(self, rows: Sequence[Sequence[object]]) -> None:
        csv_path = self.cfg.csv_fallback_path.strip()
        if not csv_path:
            return
        parent = os.path.dirname(os.path.abspath(csv_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        need_header = not os.path.isfile(csv_path) or os.path.getsize(csv_path) == 0
        with open(csv_path, "a", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            if need_header:
                writer.writerow(self.cfg.headers or DEFAULT_HEADERS)
            for row in rows:
                writer.writerow(["" if v is None else str(v) for v in row])

    def append_row(self, values: Sequence[object], auto_stt: bool = False) -> tuple[bool, str]:
        return self.append_rows([values], auto_stt=auto_stt)

    def append_rows(
        self,
        rows: Iterable[Sequence[object]],
        auto_stt: bool = False,
    ) -> tuple[bool, str]:
        batch = [list(r) for r in rows]
        if not batch:
            return True, "Khong co dong nao de ghi."

        with self._lock:
            prepared: list[list[str]] = []
            for row in batch:
                if auto_stt:
                    self._row_index += 1
                    row = [self._row_index, *row]
                prepared.append(["" if v is None else str(v) for v in row])

            self._write_csv_locked(prepared)

            if not self.cfg.is_sheets_configured():
                return False, "Chua cau hinh Google Sheets (da luu CSV du phong)."

            last_err: Exception | None = None
            for attempt in range(1, self.max_retries + 1):
                try:
                    ws = self._connect_locked()
                    if len(prepared) == 1:
                        ws.append_row(prepared[0], value_input_option="USER_ENTERED")
                    else:
                        ws.append_rows(prepared, value_input_option="USER_ENTERED")
                    return True, f"Da ghi {len(prepared)} dong len Google Sheets."
                except Exception as e:
                    last_err = e
                    self._worksheet = None
                    if attempt < self.max_retries:
                        time.sleep(self.base_delay * attempt)

            return False, f"Ghi Google Sheets that bai sau {self.max_retries} lan (da luu CSV): {last_err}"
