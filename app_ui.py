"""Generic Tkinter desktop UI for configuring Google Sheets (gspread) and monitoring tasks."""
from __future__ import annotations

import datetime
import os
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Callable, Sequence

from sheets_client import (
    DEFAULT_HEADERS,
    GoogleSheetsWriter,
    SheetConfig,
    load_config,
    read_service_account_email,
    save_config,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG_PATH = os.path.join(BASE_DIR, "sheets_config.json")

# Worker callback signature:
#   worker_fn(cfg, emit_row, emit_log, stop_event) -> None
# where emit_row(fields_without_stt) writes to Sheets + table.
WorkerCallback = Callable[
    [SheetConfig, Callable[[Sequence[object]], None], Callable[[str], None], threading.Event],
    None,
]


def _default_demo_worker(
    cfg: SheetConfig,
    emit_row: Callable[[Sequence[object]], None],
    emit_log: Callable[[str], None],
    stop_event: threading.Event,
) -> None:
    emit_log("Chay thu che do demo (chua gan worker nghiep vu)...")
    if stop_event.is_set():
        return
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    emit_row([now, "Demo item", "OK-001", "Thanh cong", "Dong thu nghiem tu Tkinter UI"])
    emit_log("Hoan tat demo.")


class SheetsDesktopApp:
    def __init__(
        self,
        root: tk.Tk,
        config_path: str = DEFAULT_CONFIG_PATH,
        worker_fn: WorkerCallback | None = None,
        title: str = "Google Sheets Manager",
    ) -> None:
        self.root = root
        self.root.title(title)
        self.root.geometry("920x640")
        self.root.minsize(780, 520)

        self.config_path = config_path
        self.worker_fn = worker_fn or _default_demo_worker
        self.cfg = load_config(self.config_path)

        self._ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._writer: GoogleSheetsWriter | None = None
        self._ok_count = 0
        self._err_count = 0
        self._table_seq = 0

        self._build_vars()
        self._build_ui()
        self._poll_ui_queue()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_vars(self) -> None:
        self.var_sheet_id = tk.StringVar(value=self.cfg.sheet_id)
        self.var_worksheet = tk.StringVar(value=self.cfg.worksheet_name or "Sheet1")
        self.var_json_path = tk.StringVar(value=self.cfg.credentials_json)
        self.var_csv_path = tk.StringVar(
            value=self.cfg.csv_fallback_path or os.path.join(BASE_DIR, "backup_records.csv")
        )
        self.var_sa_email = tk.StringVar(value=self._format_sa_email(self.cfg.credentials_json))
        self.var_status = tk.StringVar(value="San sang | Thanh cong: 0 | Loi: 0")

    def _format_sa_email(self, json_path: str) -> str:
        if not json_path:
            return "Service Account: (chua chon file JSON)"
        email = read_service_account_email(json_path)
        if email:
            return f"Service Account (nho share Editor): {email}"
        return "Service Account: (khong doc duoc client_email)"

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=10)
        outer.pack(fill=tk.BOTH, expand=True)

        # --- Google Sheets config frame ---
        cfg_box = ttk.LabelFrame(outer, text="Cau hinh Google Sheets (gspread)", padding=10)
        cfg_box.pack(fill=tk.X, pady=(0, 8))
        cfg_box.columnconfigure(1, weight=1)

        ttk.Label(cfg_box, text="Sheet ID:").grid(row=0, column=0, sticky=tk.W, pady=3)
        ttk.Entry(cfg_box, textvariable=self.var_sheet_id).grid(
            row=0, column=1, sticky=tk.EW, padx=(6, 6), pady=3
        )
        ttk.Label(cfg_box, text="Ten Sheet:").grid(row=0, column=2, sticky=tk.W, pady=3)
        ttk.Entry(cfg_box, textvariable=self.var_worksheet, width=22).grid(
            row=0, column=3, sticky=tk.EW, padx=(6, 0), pady=3
        )

        ttk.Label(cfg_box, text="File JSON:").grid(row=1, column=0, sticky=tk.W, pady=3)
        ttk.Entry(cfg_box, textvariable=self.var_json_path).grid(
            row=1, column=1, columnspan=2, sticky=tk.EW, padx=(6, 6), pady=3
        )
        ttk.Button(cfg_box, text="Chon JSON...", command=self._browse_json).grid(
            row=1, column=3, sticky=tk.EW, padx=(6, 0), pady=3
        )

        ttk.Label(cfg_box, text="CSV du phong:").grid(row=2, column=0, sticky=tk.W, pady=3)
        ttk.Entry(cfg_box, textvariable=self.var_csv_path).grid(
            row=2, column=1, columnspan=2, sticky=tk.EW, padx=(6, 6), pady=3
        )
        ttk.Button(cfg_box, text="Chon CSV...", command=self._browse_csv).grid(
            row=2, column=3, sticky=tk.EW, padx=(6, 0), pady=3
        )

        ttk.Label(cfg_box, textvariable=self.var_sa_email, foreground="#335577").grid(
            row=3, column=0, columnspan=4, sticky=tk.W, pady=(4, 0)
        )

        # --- Action bar ---
        bar = ttk.Frame(outer)
        bar.pack(fill=tk.X, pady=(0, 8))

        self.btn_start = ttk.Button(bar, text="Bat dau", command=self._on_start)
        self.btn_start.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_stop = ttk.Button(bar, text="Dung", command=self._on_stop, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT, padx=(0, 6))

        ttk.Button(bar, text="Luu cau hinh", command=self._on_save_config).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(bar, text="Kiem tra ket noi", command=self._on_test_connection).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(bar, text="Ghi thu 1 dong", command=self._on_test_append).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(bar, text="Xoa log", command=self._clear_log).pack(side=tk.RIGHT)

        # --- Paned table + log ---
        paned = ttk.PanedWindow(outer, orient=tk.VERTICAL)
        paned.pack(fill=tk.BOTH, expand=True)

        table_frame = ttk.LabelFrame(paned, text="Du lieu da ghi", padding=6)
        columns = tuple(f"c{i}" for i in range(len(DEFAULT_HEADERS)))
        self.tree = ttk.Treeview(table_frame, columns=columns, show="headings", height=10)
        widths = [50, 140, 160, 180, 110, 220]
        for col, head, w in zip(columns, DEFAULT_HEADERS, widths):
            self.tree.heading(col, text=head)
            self.tree.column(col, width=w, anchor=tk.W)
        ysb = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=ysb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        ysb.pack(side=tk.RIGHT, fill=tk.Y)
        paned.add(table_frame, weight=3)

        log_frame = ttk.LabelFrame(paned, text="Nhat ky hoat dong", padding=6)
        self.txt_log = tk.Text(log_frame, height=9, state=tk.DISABLED, wrap=tk.WORD)
        log_sb = ttk.Scrollbar(log_frame, orient=tk.VERTICAL, command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=log_sb.set)
        self.txt_log.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        log_sb.pack(side=tk.RIGHT, fill=tk.Y)
        paned.add(log_frame, weight=2)

        # --- Status bar ---
        status_bar = ttk.Label(outer, textvariable=self.var_status, relief=tk.SUNKEN, anchor=tk.W, padding=(6, 3))
        status_bar.pack(fill=tk.X, pady=(6, 0))

    def _collect_config(self) -> SheetConfig:
        return SheetConfig(
            sheet_id=self.var_sheet_id.get().strip(),
            worksheet_name=self.var_worksheet.get().strip() or "Sheet1",
            credentials_json=self.var_json_path.get().strip(),
            csv_fallback_path=self.var_csv_path.get().strip(),
            headers=list(DEFAULT_HEADERS),
        )

    def _browse_json(self) -> None:
        path = filedialog.askopenfilename(
            title="Chon file Service Account JSON",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if path:
            self.var_json_path.set(path)
            self.var_sa_email.set(self._format_sa_email(path))

    def _browse_csv(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Chon file CSV du phong",
            defaultextension=".csv",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
        )
        if path:
            self.var_csv_path.set(path)

    def _on_save_config(self) -> None:
        self.cfg = self._collect_config()
        save_config(self.config_path, self.cfg)
        self.var_sa_email.set(self._format_sa_email(self.cfg.credentials_json))
        self.log(f"Da luu cau hinh -> {self.config_path}")

    def _on_test_connection(self) -> None:
        cfg = self._collect_config()
        self.log("Dang kiem tra ket noi Google Sheets...")

        def _run() -> None:
            writer = GoogleSheetsWriter(cfg)
            ok, msg = writer.test_connection()
            self._ui_queue.put(("log", f"[TEST] {'OK' if ok else 'FAIL'} - {msg}"))

        threading.Thread(target=_run, daemon=True).start()

    def _on_test_append(self) -> None:
        cfg = self._collect_config()
        self.log("Dang ghi thu 1 dong...")

        def _run() -> None:
            writer = GoogleSheetsWriter(cfg)
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            row_body = [now, "Test", "Ping", "OK", "Kiem tra ghi du lieu"]
            ok, msg = writer.append_row(row_body, auto_stt=True)
            self._ui_queue.put(("row", (ok, row_body)))
            self._ui_queue.put(("log", f"[TEST APPEND] {msg}"))

        threading.Thread(target=_run, daemon=True).start()

    def _on_start(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            return
        self._on_save_config()
        self._stop_event.clear()
        self._writer = GoogleSheetsWriter(self.cfg)
        self.btn_start.configure(state=tk.DISABLED)
        self.btn_stop.configure(state=tk.NORMAL)
        self.log("Bat dau chay tac vu...")

        def _emit_log(msg: str) -> None:
            self._ui_queue.put(("log", msg))

        def _emit_row(fields: Sequence[object]) -> None:
            assert self._writer is not None
            ok, msg = self._writer.append_row(fields, auto_stt=True)
            self._ui_queue.put(("row", (ok, list(fields))))
            self._ui_queue.put(("log", f"[SHEET] {msg}"))

        def _target() -> None:
            try:
                self.worker_fn(self.cfg, _emit_row, _emit_log, self._stop_event)
            except Exception as e:
                self._ui_queue.put(("log", f"[ERROR] {e}"))
            finally:
                self._ui_queue.put(("done", None))

        self._worker_thread = threading.Thread(target=_target, daemon=True)
        self._worker_thread.start()

    def _on_stop(self) -> None:
        self._stop_event.set()
        self.log("Da gui tin hieu dung...")

    def _clear_log(self) -> None:
        self.txt_log.configure(state=tk.NORMAL)
        self.txt_log.delete("1.0", tk.END)
        self.txt_log.configure(state=tk.DISABLED)

    def log(self, message: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.txt_log.configure(state=tk.NORMAL)
        self.txt_log.insert(tk.END, f"[{ts}] {message}\n")
        self.txt_log.see(tk.END)
        self.txt_log.configure(state=tk.DISABLED)

    def _update_status(self, state_label: str) -> None:
        self.var_status.set(
            f"{state_label} | Thanh cong: {self._ok_count} | Loi/CSV fallback: {self._err_count}"
        )

    def _poll_ui_queue(self) -> None:
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "log":
                    self.log(str(payload))
                elif kind == "row":
                    ok, fields = payload  # type: ignore[misc]
                    self._table_seq += 1
                    row_vals = [self._table_seq, *fields][: len(DEFAULT_HEADERS)]
                    while len(row_vals) < len(DEFAULT_HEADERS):
                        row_vals.append("")
                    self.tree.insert("", tk.END, values=row_vals)
                    if ok:
                        self._ok_count += 1
                    else:
                        self._err_count += 1
                    self._update_status("Dang chay" if self.btn_stop["state"] == tk.NORMAL else "San sang")
                elif kind == "done":
                    self.btn_start.configure(state=tk.NORMAL)
                    self.btn_stop.configure(state=tk.DISABLED)
                    self._update_status("Hoan tat")
        except queue.Empty:
            pass
        self.root.after(100, self._poll_ui_queue)

    def _on_close(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            if not messagebox.askyesno("Xac nhan", "Tac vu dang chay. Van dong cua so?"):
                return
            self._stop_event.set()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    SheetsDesktopApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
