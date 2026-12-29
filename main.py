"""Giao dien dieu khien tool dang ky Muse - Tkinter."""
from __future__ import annotations

import concurrent.futures
import os
import queue
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import requests

from browser import parse_proxy

from config import (
    BASE_DIR,
    CONFIG_PATH,
    MAX_WORKERS,
    Config,
    append_gmail94_accounts,
    append_otpcodesms_accounts,
    append_shopmailmmo_accounts,
    load_all_gmail_entries,
    load_config,
    prune_expired_rentals,
    read_created_counts,
    read_created_stats,
    read_gmail94_accounts,
    read_gmail_states,
    read_otpcodesms_accounts,
    read_redeemed,
    read_rental_timestamps,
    read_shopmailmmo_accounts,
    read_used,
    save_config,
)
from gmail94 import Gmail94Client, Gmail94Error, Gmail94FatalError
from noise_export import export_existing_states
from otpcodesms import (
    OTPCODESMS_VERSIONS,
    OtpCodeSmsClient,
    OtpCodeSmsError,
    OtpCodeSmsFatalError,
    normalize_version,
)
from runner import Runner
from sheet import match_good_vpn_files, read_good_ips
from shopmailmmo import ShopMailMMOClient, ShopMailMMOError, ShopMailMMOFatalError
from stats import DailyStatRow, compute_daily_stats, fmt_int_vn, fmt_vnd
from vpn_lease import HubVpnLeaseClient, default_client_id
import vpn_budget
from wireguard_proxy import WGError, WireGuardPool, find_wireproxy, list_wg_files, vpn_account_group

APP_TITLE = "Reg Muse Acc - Trình đăng ký tài khoản Muse"


def read_app_version() -> str:
    """Doc phien ban hien tai tu version.txt (vd: v1.0.38)."""
    ver_path = os.path.join(BASE_DIR, "version.txt")
    try:
        if os.path.isfile(ver_path):
            raw = open(ver_path, "r", encoding="utf-8", errors="ignore").read().strip().lstrip("vV")
            if raw:
                return f"v{raw}"
    except Exception:
        pass
    return "v?"


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.cfg = load_config()
        self.log_queue: queue.Queue[str] = queue.Queue()
        self.runner: Runner | None = None
        self.worker: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.force_stop_event = threading.Event()
        self.running = False
        self.log_file: str | None = None
        self.log_lock = threading.Lock()
        self.gmail_vars: list[tuple[str, tk.BooleanVar]] = []
        self.gmail_sources: dict[str, str] = {}
        self.gmail_status: dict[str, str] = {}
        self.gmail_count_labels: dict[str, tk.Label] = {}
        self.gmail_last_ok_labels: dict[str, tk.Label] = {}
        self.gmail_rented_labels: dict[str, tk.Label] = {}
        self._gmail_empty_label: ttk.Label | None = None
        self._sleeping_gmails: set[str] = set()
        self._last_wake_poll_ts = time.time()
        self._last_bal_poll_ts = 0.0
        self._last_refill_seen_len = 0
        self._provider_prices: dict[str, int] = {"gmail94": 550, "shopmailmmo": 500, "otpcodesms": 650}
        self._provider_bal_busy = False
        self._provider_bal_busy_map: dict[str, bool] = {}
        self.vpn_file_vars: list[tuple[str, tk.BooleanVar]] = []
        self.app_version = read_app_version()

        root.title(f"Reg Muse Acc {self.app_version} - Trình đăng ký tài khoản Muse")
        root.geometry("1260x860")
        root.minsize(1040, 720)
        self._build_style()
        self._build_ui()
        self._load_to_ui()
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(200, self._drain_log)
        self._log(f"Sẵn sàng ({self.app_version}). Kiểm tra cấu hình rồi bấm BẮT ĐẦU.")
        self.root.after(600, self._refresh_all_balances)
        self.root.after(1200, self._run_housekeeping_once)

    def _run_housekeeping_once(self) -> None:
        try:
            from housekeeping import cleanup_runtime_artifacts, format_cleanup_summary

            summary = format_cleanup_summary(cleanup_runtime_artifacts(self.cfg))
            if summary:
                self._log(summary)
        except Exception:
            pass

    # ------------------------------------------------------------ ui
    def _build_style(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TLabel", font=("Segoe UI", 9))
        style.configure("Header.TLabel", font=("Segoe UI", 10, "bold"))
        style.configure("Go.TButton", font=("Segoe UI", 10, "bold"))
        style.configure("TNotebook.Tab", padding=(14, 6), font=("Segoe UI", 9, "bold"))

    def _build_ui(self) -> None:
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True)

        tab_ctrl = ttk.Frame(self.notebook)
        tab_settings = ttk.Frame(self.notebook)
        tab_stats = ttk.Frame(self.notebook)
        self.notebook.add(tab_ctrl, text="  Điều khiển  ")
        self.notebook.add(tab_settings, text="  Cài Đặt  ")
        self.notebook.add(tab_stats, text="  Thống kê  ")
        self._tab_stats = tab_stats
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        self.lbl_version = tk.Label(
            self.root,
            text=f"Phiên bản {self.app_version}",
            font=("Segoe UI", 9, "bold"),
            fg="#0369a1",
            bg="#e0f2fe",
            padx=8,
            pady=2,
            relief="solid",
            borderwidth=1,
        )
        self.lbl_version.place(in_=self.notebook, relx=1.0, x=-10, y=3, anchor="ne")

        outer = ttk.Frame(tab_ctrl, padding=10)
        outer.pack(fill="both", expand=True)

        settings_wrap = ttk.Frame(tab_settings, padding=12)
        settings_wrap.pack(fill="both", expand=True)

        top = ttk.Frame(outer)
        top.pack(fill="x")

        left = ttk.LabelFrame(top, text=" Tài khoản & Trình duyệt ", padding=10)
        left.pack(side="left", fill="both", expand=True)

        right = ttk.LabelFrame(settings_wrap, text=" Google Sheet & Hub Cookie ", padding=12)
        right.pack(fill="x")

        self.var_gmail = tk.StringVar()
        self.var_accounts = tk.StringVar(value="1")
        self.var_loop_gmails = tk.BooleanVar(value=False)
        self.var_loop_cooldown = tk.StringVar(value="30")
        self.var_gmail_shuffle = tk.BooleanVar(value=True)
        self.var_workers = tk.StringVar(value="18")
        self.var_headless = tk.BooleanVar(value=False)
        self.var_block_media = tk.BooleanVar(value=True)
        self.var_export_noise = tk.BooleanVar(value=True)
        self.var_muse_http = tk.BooleanVar(value=False)
        self.var_muse_http_region = tk.StringVar(value="US")

        self._file_row(left, 0, "File gmail:", self.var_gmail, self._pick_gmail)

        acc_row = ttk.Frame(left)
        acc_row.grid(row=1, column=0, columnspan=3, sticky="we", pady=3)
        ttk.Label(acc_row, text="Số tài khoản:").pack(side="left")
        ttk.Entry(acc_row, textvariable=self.var_accounts, width=7).pack(side="left", padx=(6, 12))
        ttk.Checkbutton(
            acc_row,
            text="Lặp vòng Gmail",
            variable=self.var_loop_gmails,
        ).pack(side="left")
        ttk.Label(acc_row, text="Nghỉ (s):").pack(side="left", padx=(10, 4))
        ttk.Entry(acc_row, textvariable=self.var_loop_cooldown, width=5).pack(side="left")

        self._entry_row(left, 2, f"Số luồng (max {MAX_WORKERS}):", self.var_workers, width=8)

        proxy_head = ttk.Frame(left)
        proxy_head.grid(row=3, column=0, columnspan=3, sticky="we", pady=(8, 2))
        ttk.Label(proxy_head, text="Proxy (mỗi dòng 1, để trống nếu không dùng):").pack(side="left")
        self.lbl_proxy_count = ttk.Label(proxy_head, text="", foreground="#0f766e")
        self.lbl_proxy_count.pack(side="left", padx=(6, 0))
        self.btn_proxy_filter = ttk.Button(proxy_head, text="Nạp & lọc file", width=13, command=self._load_and_filter_proxy_file)
        self.btn_proxy_filter.pack(side="right")
        self.txt_proxy = tk.Text(left, height=3, width=52, font=("Consolas", 9), relief="solid", borderwidth=1)
        self.txt_proxy.grid(row=4, column=0, columnspan=3, sticky="we", pady=(0, 4))
        self.txt_proxy.bind("<KeyRelease>", lambda _e: self._refresh_proxy_count())

        chk_row = ttk.Frame(left)
        chk_row.grid(row=5, column=0, columnspan=3, sticky="we", pady=(2, 0))
        ttk.Checkbutton(chk_row, text="Ẩn Chrome", variable=self.var_headless).pack(side="left")
        ttk.Checkbutton(chk_row, text="Chrome nhẹ (chặn ảnh/video)", variable=self.var_block_media).pack(side="left", padx=(10, 0))
        ttk.Checkbutton(chk_row, text="Xuất Noise (+kích VM)", variable=self.var_export_noise).pack(side="left", padx=(10, 0))
        ttk.Checkbutton(chk_row, text="Muse HTTP (đăng ký)", variable=self.var_muse_http).pack(side="left", padx=(10, 4))
        ttk.Label(chk_row, text="Vùng:").pack(side="left")
        ttk.Entry(chk_row, textvariable=self.var_muse_http_region, width=4).pack(side="left", padx=(3, 0))
        left.columnconfigure(1, weight=1)

        self.var_sheet_id = tk.StringVar()
        self.var_sheet_name = tk.StringVar()
        self.var_sheet_json = tk.StringVar()
        self.var_sheet_on = tk.BooleanVar(value=True)
        self.var_hub_auto_import = tk.BooleanVar(value=True)
        self.var_hub_url = tk.StringVar(value="https://hub.aptm.io.vn")
        self.var_hub_key = tk.StringVar(value="ThinAPTM")

        self._entry_row(right, 0, "ID sheet:", self.var_sheet_id, width=34)
        self._entry_row(right, 1, "Tên sheet:", self.var_sheet_name, width=34)
        self._file_row(right, 2, "File JSON:", self.var_sheet_json, self._pick_json)
        ttk.Checkbutton(right, text="Ghi kết quả lên Google Sheet", variable=self.var_sheet_on).grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(6, 0)
        )
        ttk.Label(
            right,
            text="Cột: A=STT  B=Muse  C=Mã Mời  D=Status  E=Gmail  F=OK-giờ  G=IP  H=Cookie Hub",
            foreground="#666",
        ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(4, 4))

        hub_row = ttk.Frame(right)
        hub_row.grid(row=5, column=0, columnspan=3, sticky="we", pady=(4, 0))
        ttk.Checkbutton(
            hub_row,
            text="Tự import cookie lên Hub",
            variable=self.var_hub_auto_import,
        ).pack(side="left")
        ttk.Entry(hub_row, textvariable=self.var_hub_url, width=18).pack(side="left", fill="x", expand=True, padx=(8, 4))
        ttk.Label(hub_row, text="Key:").pack(side="left", padx=(2, 2))
        ttk.Entry(hub_row, textvariable=self.var_hub_key, width=10, show="*").pack(side="left", padx=(0, 4))
        self.btn_hub_test = ttk.Button(hub_row, text="Test Hub", width=8, command=self._test_hub)
        self.btn_hub_test.pack(side="right")
        self.lbl_hub_status = ttk.Label(right, text="", foreground="#475569")
        self.lbl_hub_status.grid(row=6, column=0, columnspan=3, sticky="w", pady=(6, 0))
        right.columnconfigure(1, weight=1)

        rental_cfg_frame = ttk.LabelFrame(settings_wrap, text=" Quản lý Mail thuê & Giới hạn đợt ", padding=10)
        rental_cfg_frame.pack(fill="x", pady=(10, 0))
        age_row = ttk.Frame(rental_cfg_frame)
        age_row.pack(fill="x")
        self.var_rental_age_hours = tk.StringVar(value="24 - 1 ngày (24h)")
        self._rental_age_opts = (
            "24 - 1 ngày (24h)",
            "48 - 2 ngày (48h)",
            "72 - 3 ngày (72h)",
            "96 - 4 ngày (96h)",
            "120 - 5 ngày (120h)",
            "168 - 7 ngày (168h)",
            "336 - 14 ngày (336h)",
            "0 - Không tự xóa",
        )
        ttk.Label(age_row, text="Tự chuyển mail thuê sang *_expired.txt sau:").pack(side="left")
        self.cmb_rental_age = ttk.Combobox(
            age_row,
            textvariable=self.var_rental_age_hours,
            values=self._rental_age_opts,
            width=20,
        )
        self.cmb_rental_age.pack(side="left", padx=(8, 8))
        ttk.Label(
            age_row,
            text="(gõ số giờ tùy ý hoặc chọn 0 = giữ mãi không tự xóa)",
            foreground="#64748b",
        ).pack(side="left")
        ttk.Button(
            age_row,
            text="Áp dụng & Lưu",
            command=self._save_rental_age_setting,
        ).pack(side="right")

        wave_row = ttk.Frame(rental_cfg_frame)
        wave_row.pack(fill="x", pady=(8, 0))
        self._squeeze_cap_opts = (
            "4 acc/gmail rồi nghỉ 6h",
            "5 acc/gmail rồi nghỉ 6h",
            "6 acc/gmail rồi nghỉ 5h",
        )
        self.var_squeeze_cap = tk.StringVar(value=self._squeeze_cap_opts[0])
        ttk.Label(wave_row, text="Giới hạn mỗi đợt / Gmail:").pack(side="left")
        self.cmb_squeeze_cap = ttk.Combobox(
            wave_row,
            textvariable=self.var_squeeze_cap,
            values=self._squeeze_cap_opts,
            width=25,
            state="readonly",
        )
        self.cmb_squeeze_cap.pack(side="left", padx=(8, 8))
        self.cmb_squeeze_cap.bind("<<ComboboxSelected>>", self._on_squeeze_cap_changed)
        ttk.Label(
            wave_row,
            text="(tự lưu & áp dụng ngay cả khi đang chạy)",
            foreground="#64748b",
        ).pack(side="left")

        mail = ttk.LabelFrame(top, text=" Mail OTP & Cách đọc Gmail ", padding=10)
        mail.pack(side="left", fill="both", expand=True, padx=(10, 0))
        self.var_otp_mode = tk.StringVar(value="auto")
        self.var_refill_qty = tk.StringVar(value="5")
        self.var_refill_max = tk.StringVar(value="200")
        self.var_g94_key = tk.StringVar()
        self.var_g94_show = tk.BooleanVar(value=False)
        self.var_g94_qty = tk.StringVar(value="5")
        self.var_g94_auto_refill = tk.BooleanVar(value=False)
        self.var_smm_key = tk.StringVar()
        self.var_smm_show = tk.BooleanVar(value=False)
        self.var_smm_qty = tk.StringVar(value="5")
        self.var_smm_auto_refill = tk.BooleanVar(value=False)
        self.var_cs_key = tk.StringVar()
        self.var_cs_show = tk.BooleanVar(value=False)
        self.var_cs_ver = tk.StringVar(value="v4")
        self.var_cs_service = tk.StringVar(value="museai")
        self.var_cs_qty = tk.StringVar(value="5")
        self.var_cs_auto_refill = tk.BooleanVar(value=False)
        self._cs_services_by_ver: dict[str, list[dict]] = {}
        self.var_mail_api = tk.StringVar()
        self.var_mail_admin = tk.StringVar()
        self.var_mail_domain = tk.StringVar()
        self.var_referral = tk.StringVar()
        self.var_auto_invite = tk.BooleanVar(value=False)

        mode_row = ttk.Frame(mail)
        mode_row.grid(row=0, column=0, columnspan=3, sticky="we", pady=(0, 4))
        ttk.Label(mode_row, text="Đọc OTP:").pack(side="left")
        ttk.Radiobutton(
            mode_row,
            text="Tự động",
            variable=self.var_otp_mode,
            value="auto",
            command=self._on_otp_mode_change,
        ).pack(side="left", padx=(5, 4))
        ttk.Radiobutton(
            mode_row,
            text="CodeSMS",
            variable=self.var_otp_mode,
            value="otpcodesms",
            command=self._on_otp_mode_change,
        ).pack(side="left", padx=(0, 4))
        ttk.Radiobutton(
            mode_row,
            text="ShopMMO",
            variable=self.var_otp_mode,
            value="shopmailmmo",
            command=self._on_otp_mode_change,
        ).pack(side="left", padx=(0, 4))
        ttk.Radiobutton(
            mode_row,
            text="Gmail94",
            variable=self.var_otp_mode,
            value="gmail94",
            command=self._on_otp_mode_change,
        ).pack(side="left", padx=(0, 4))
        ttk.Radiobutton(
            mode_row,
            text="aptm",
            variable=self.var_otp_mode,
            value="direct",
            command=self._on_otp_mode_change,
        ).pack(side="left")

        refill_shared_row = ttk.Frame(mail)
        refill_shared_row.grid(row=1, column=0, columnspan=3, sticky="we", pady=2)
        ttk.Label(refill_shared_row, text="Tự thuê bù:", foreground="#475569").pack(side="left")
        ttk.Label(refill_shared_row, text="Bù/lần:").pack(side="left", padx=(8, 2))
        ttk.Entry(refill_shared_row, textvariable=self.var_refill_qty, width=3).pack(side="left")
        ttk.Label(refill_shared_row, text="Trần tối đa:").pack(side="left", padx=(8, 2))
        ttk.Entry(refill_shared_row, textvariable=self.var_refill_max, width=4).pack(side="left")
        ttk.Label(refill_shared_row, text="(0=∞)", foreground="#666").pack(side="left", padx=(3, 0))

        g94_row = ttk.Frame(mail)
        g94_row.grid(row=4, column=0, columnspan=3, sticky="we", pady=3)
        ttk.Label(g94_row, text="Gmail94 Key:", foreground="#0369a1").pack(side="left")
        self.ent_g94_key = ttk.Entry(g94_row, textvariable=self.var_g94_key, width=10, show="*")
        self.ent_g94_key.pack(side="left", fill="x", expand=True, padx=(4, 4))
        self.lbl_g94_bal = ttk.Label(
            g94_row,
            text="Dư: --",
            font=("Segoe UI", 8, "bold"),
            foreground="#64748b",
            width=24,
            anchor="e",
            cursor="hand2",
        )
        self.lbl_g94_bal.pack(side="left", padx=(0, 4))
        self._bind_balance_click(self.lbl_g94_bal, "gmail94")
        ttk.Checkbutton(g94_row, text="Hiện", variable=self.var_g94_show, command=self._toggle_gmail94_key).pack(side="left", padx=(0, 3))
        self.btn_g94_check = ttk.Button(g94_row, text="Check dư", width=10, command=self._check_gmail94)
        self.btn_g94_check.pack(side="right")

        g94_rent_row = ttk.Frame(mail)
        g94_rent_row.grid(row=5, column=0, columnspan=3, sticky="we", pady=2)
        self.lbl_g94_price = ttk.Label(g94_rent_row, text="MUSE.AI (550đ)", foreground="#0369a1")
        self.lbl_g94_price.pack(side="left")
        ttk.Checkbutton(
            g94_rent_row,
            text="Tự bù Gmail94",
            variable=self.var_g94_auto_refill,
            command=self._on_g94_auto_refill_toggle,
        ).pack(side="left", padx=(8, 6))
        ttk.Label(g94_rent_row, text="SL:").pack(side="left")
        ttk.Entry(g94_rent_row, textvariable=self.var_g94_qty, width=3).pack(side="left", padx=(3, 6))
        self.btn_g94_rent = ttk.Button(g94_rent_row, text="Thuê Gmail94", width=13, command=self._rent_gmail94)
        self.btn_g94_rent.pack(side="right")

        smm_row = ttk.Frame(mail)
        smm_row.grid(row=6, column=0, columnspan=3, sticky="we", pady=3)
        ttk.Label(smm_row, text="ShopMMO Key:", foreground="#0f766e").pack(side="left")
        self.ent_smm_key = ttk.Entry(smm_row, textvariable=self.var_smm_key, width=10, show="*")
        self.ent_smm_key.pack(side="left", fill="x", expand=True, padx=(4, 4))
        self.lbl_smm_bal = ttk.Label(
            smm_row,
            text="Dư: --",
            font=("Segoe UI", 8, "bold"),
            foreground="#64748b",
            width=24,
            anchor="e",
            cursor="hand2",
        )
        self.lbl_smm_bal.pack(side="left", padx=(0, 4))
        self._bind_balance_click(self.lbl_smm_bal, "shopmailmmo")
        ttk.Checkbutton(smm_row, text="Hiện", variable=self.var_smm_show, command=self._toggle_shopmailmmo_key).pack(side="left", padx=(0, 3))
        self.btn_smm_check = ttk.Button(smm_row, text="Check kho", width=10, command=self._check_shopmailmmo)
        self.btn_smm_check.pack(side="right")

        smm_rent_row = ttk.Frame(mail)
        smm_rent_row.grid(row=7, column=0, columnspan=3, sticky="we", pady=2)
        self.lbl_smm_price = ttk.Label(smm_rent_row, text="MUSE.AI (500đ)", foreground="#0f766e")
        self.lbl_smm_price.pack(side="left")
        ttk.Checkbutton(
            smm_rent_row,
            text="Tự bù ShopMMO",
            variable=self.var_smm_auto_refill,
            command=self._on_smm_auto_refill_toggle,
        ).pack(side="left", padx=(8, 6))
        ttk.Label(smm_rent_row, text="SL:").pack(side="left")
        ttk.Entry(smm_rent_row, textvariable=self.var_smm_qty, width=3).pack(side="left", padx=(3, 6))
        self.btn_smm_rent = ttk.Button(smm_rent_row, text="Thuê ShopMMO", width=13, command=self._rent_shopmailmmo)
        self.btn_smm_rent.pack(side="right")

        cs_row = ttk.Frame(mail)
        cs_row.grid(row=8, column=0, columnspan=3, sticky="we", pady=3)
        ttk.Label(cs_row, text="CodeSMS Key:", foreground="#c2410c").pack(side="left")
        self.ent_cs_key = ttk.Entry(cs_row, textvariable=self.var_cs_key, width=10, show="*")
        self.ent_cs_key.pack(side="left", fill="x", expand=True, padx=(4, 4))
        self.lbl_cs_bal = ttk.Label(
            cs_row,
            text="Dư: --",
            font=("Segoe UI", 8, "bold"),
            foreground="#64748b",
            width=24,
            anchor="e",
            cursor="hand2",
        )
        self.lbl_cs_bal.pack(side="left", padx=(0, 4))
        self._bind_balance_click(self.lbl_cs_bal, "otpcodesms")
        ttk.Checkbutton(cs_row, text="Hiện", variable=self.var_cs_show, command=self._toggle_otpcodesms_key).pack(side="left", padx=(0, 3))
        self.btn_cs_check = ttk.Button(cs_row, text="Check DV", width=10, command=self._check_otpcodesms)
        self.btn_cs_check.pack(side="right")

        cs_rent_row = ttk.Frame(mail)
        cs_rent_row.grid(row=9, column=0, columnspan=3, sticky="we", pady=2)
        self.cmb_cs_ver = ttk.Combobox(
            cs_rent_row,
            textvariable=self.var_cs_ver,
            values=OTPCODESMS_VERSIONS,
            width=3,
            state="readonly",
        )
        self.cmb_cs_ver.pack(side="left", padx=(0, 4))
        self.cmb_cs_ver.bind("<<ComboboxSelected>>", lambda _e: self._on_cs_ver_change())
        ttk.Label(cs_rent_row, text="DV:").pack(side="left")
        self.cmb_cs_service = ttk.Combobox(
            cs_rent_row,
            textvariable=self.var_cs_service,
            values=(),
            width=12,
        )
        self.cmb_cs_service.pack(side="left", fill="x", expand=True, padx=(3, 4))
        ttk.Checkbutton(
            cs_rent_row,
            text="Tự bù CS",
            variable=self.var_cs_auto_refill,
            command=self._on_cs_auto_refill_toggle,
        ).pack(side="left", padx=(0, 4))
        ttk.Label(cs_rent_row, text="SL:").pack(side="left")
        ttk.Entry(cs_rent_row, textvariable=self.var_cs_qty, width=3).pack(side="left", padx=(2, 4))
        self.btn_cs_rent = ttk.Button(cs_rent_row, text="Thuê CodeSMS", width=13, command=self._rent_otpcodesms)
        self.btn_cs_rent.pack(side="right")

        aptm_row = ttk.Frame(mail)
        aptm_row.grid(row=10, column=0, columnspan=3, sticky="we", pady=3)
        ttk.Label(aptm_row, text="API aptm:").pack(side="left")
        ttk.Entry(aptm_row, textvariable=self.var_mail_api, width=16).pack(side="left", fill="x", expand=True, padx=(4, 6))
        ttk.Label(aptm_row, text="Admin:").pack(side="left")
        ttk.Entry(aptm_row, textvariable=self.var_mail_admin, width=14).pack(side="left", fill="x", expand=True, padx=(4, 0))

        alias_ref = ttk.Frame(mail)
        alias_ref.grid(row=11, column=0, columnspan=3, sticky="we", pady=3)
        ttk.Label(alias_ref, text="Domain:").pack(side="left")
        ttk.Entry(alias_ref, textvariable=self.var_mail_domain, width=10).pack(side="left", fill="x", expand=True, padx=(4, 6))
        ttk.Label(alias_ref, text="Mã mời:").pack(side="left")
        ttk.Entry(alias_ref, textvariable=self.var_referral, width=8).pack(side="left", padx=(4, 4))
        ttk.Checkbutton(
            alias_ref,
            text="Auto Mời",
            variable=self.var_auto_invite,
        ).pack(side="left")
        mail.columnconfigure(1, weight=1)

        vpn = ttk.LabelFrame(settings_wrap, text=" ProtonVPN — WireGuard (chỉ Chrome tool) ", padding=12)
        vpn.pack(fill="x", pady=(12, 0))
        self.var_wg_enabled = tk.BooleanVar(value=False)
        self.var_wg_dir = tk.StringVar(value="wg")
        self.var_vpn_shuffle = tk.BooleanVar(value=False)
        self.var_wg_cooldown = tk.StringVar(value="90")
        self.var_wg_hub_lease = tk.BooleanVar(value=True)
        self.var_wg_client_id = tk.StringVar(value=default_client_id())
        self.var_vpn_hub_key = tk.StringVar(value="")
        self.wg_file_vars: list[tuple[str, tk.BooleanVar]] = []

        vpn_head = ttk.Frame(vpn)
        vpn_head.grid(row=0, column=0, columnspan=3, sticky="we", pady=(0, 3))
        ttk.Checkbutton(
            vpn_head,
            text="Bật ProtonVPN WireGuard (.conf — riêng Chrome, không đổi IP máy)",
            variable=self.var_wg_enabled,
        ).pack(side="left")

        vpn_info_row = ttk.Frame(vpn)
        vpn_info_row.grid(row=1, column=0, columnspan=3, sticky="we", pady=(0, 2))
        self.lbl_vpn_info = ttk.Label(vpn_info_row, text="", foreground="#555")
        self.lbl_vpn_info.pack(side="left")

        self._file_row(vpn, 2, "Thư mục WG:", self.var_wg_dir, self._pick_vpn_dir)

        ovpn_pick_row = ttk.Frame(vpn)
        ovpn_pick_row.grid(row=3, column=0, columnspan=3, sticky="we", pady=3)
        ttk.Label(ovpn_pick_row, text="Server:").pack(side="left")
        self.ovpn_checks_frame = ttk.Frame(ovpn_pick_row)
        self.ovpn_checks_frame.pack(side="left", fill="x", expand=True, padx=(4, 4))
        ttk.Button(ovpn_pick_row, text="All", width=4, command=self._select_all_ovpn).pack(side="right")
        self.btn_vpn_good = ttk.Button(ovpn_pick_row, text="IP ngon", width=7, command=self._select_good_ips)
        self.btn_vpn_good.pack(side="right", padx=(0, 3))
        ttk.Button(ovpn_pick_row, text="Tải lại", width=6, command=lambda: self._load_vpn_server_list(preserve_selection=True)).pack(side="right", padx=(0, 3))

        opts = ttk.Frame(vpn)
        opts.grid(row=4, column=0, columnspan=3, sticky="we", pady=3)
        ttk.Checkbutton(opts, text="Ngẫu nhiên", variable=self.var_vpn_shuffle).pack(side="left")
        ttk.Label(opts, text="Nghỉ mỗi VPN (s):").pack(side="left", padx=(14, 4))
        ttk.Entry(opts, textvariable=self.var_wg_cooldown, width=5).pack(side="left")
        ttk.Label(opts, text="(1 acc/VPN, chống dồn IP)", foreground="#64748b").pack(side="left", padx=(4, 0))
        self.btn_vpn_test = ttk.Button(opts, text="Test IP", command=self._test_vpn)
        self.btn_vpn_test.pack(side="right")

        hub_vpn_row = ttk.Frame(vpn)
        hub_vpn_row.grid(row=5, column=0, columnspan=3, sticky="we", pady=(3, 0))
        ttk.Checkbutton(
            hub_vpn_row,
            text="Chia VPN qua Hub (chống trùng 3 máy)",
            variable=self.var_wg_hub_lease,
        ).pack(side="left")
        ttk.Label(hub_vpn_row, text="Tên máy:").pack(side="left", padx=(8, 3))
        ttk.Entry(hub_vpn_row, textvariable=self.var_wg_client_id, width=13).pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.btn_vpn_hub = ttk.Button(hub_vpn_row, text="Xem VPN Hub", width=12, command=self._check_vpn_hub)
        self.btn_vpn_hub.pack(side="right")

        hub_vpn_key_row = ttk.Frame(vpn)
        hub_vpn_key_row.grid(row=6, column=0, columnspan=3, sticky="we", pady=(3, 0))
        ttk.Label(hub_vpn_key_row, text="Key Hub VPN (hub.aptm.io.vn):").pack(side="left")
        ttk.Entry(hub_vpn_key_row, textvariable=self.var_vpn_hub_key, width=16, show="*").pack(side="left", padx=(6, 6))
        ttk.Label(
            hub_vpn_key_row,
            text="(để trống = dùng key mặc định của hub.aptm.io.vn; hub2/hub3 giữ key riêng ở ô Key)",
            foreground="#64748b",
        ).pack(side="left")
        vpn.columnconfigure(1, weight=1)

        bar = ttk.Frame(outer)
        bar.pack(fill="x", pady=10)
        self.btn_start = ttk.Button(bar, text="BẮT ĐẦU", style="Go.TButton", command=self._start)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(bar, text="DỪNG", command=self._stop, state="disabled")
        self.btn_stop.pack(side="left", padx=8)
        ttk.Button(bar, text="LƯU CẤU HÌNH", command=self._save).pack(side="left")
        ttk.Button(bar, text="MỞ THƯ MỤC", command=self._open_folder).pack(side="left", padx=8)
        ttk.Button(bar, text="XUẤT NOISE CŨ", command=self._export_old_states).pack(side="left")
        self.lbl_status = ttk.Label(bar, text="Chưa chạy", foreground="#555")
        self.lbl_status.pack(side="right")
        self.lbl_session_ok = ttk.Label(
            bar,
            text="Thành công phiên: 0 | Lỗi: 0",
            font=("Segoe UI", 10, "bold"),
            foreground="#0f766e",
        )
        self.lbl_session_ok.pack(side="right", padx=(0, 14))
        self.lbl_session_rate = ttk.Label(
            bar,
            text="Tốc độ (5p): 0.00 acc/phút",
            font=("Segoe UI", 10, "bold"),
            foreground="#64748b",
        )
        self.lbl_session_rate.pack(side="right", padx=(0, 16))

        bottom = ttk.PanedWindow(outer, orient="horizontal")
        bottom.pack(fill="both", expand=True)

        gmail_frame = ttk.LabelFrame(bottom, text=" Danh sách Gmail ", padding=6)
        g_bar = ttk.Frame(gmail_frame)
        g_bar.pack(fill="x", pady=(0, 4))
        self.lbl_gmail_count = ttk.Label(g_bar, text="Chọn: 0 / 0", foreground="#0f766e")
        self.lbl_gmail_count.pack(side="left")
        ttk.Button(g_bar, text="Tải lại", width=6, command=lambda: self._load_gmail_list(preserve_selection=True)).pack(side="right")
        ttk.Button(g_bar, text="Bỏ", width=4, command=self._unselect_all_gmails).pack(side="right", padx=(0, 3))
        ttk.Button(g_bar, text="Gmail94", width=8, command=lambda: self._select_only_source("gmail94")).pack(side="right", padx=(0, 3))
        ttk.Button(g_bar, text="ShopMMO", width=9, command=lambda: self._select_only_source("shopmailmmo")).pack(side="right", padx=(0, 3))
        ttk.Button(g_bar, text="CodeSMS", width=8, command=lambda: self._select_only_source("otpcodesms")).pack(side="right", padx=(0, 3))
        ttk.Button(g_bar, text="Thật", width=5, command=lambda: self._select_only_source("direct")).pack(side="right", padx=(0, 3))
        ttk.Button(g_bar, text="Tất cả", width=6, command=self._select_all_gmails).pack(side="right", padx=(0, 3))

        self.var_gmail_from = tk.StringVar(value="1")
        self.var_gmail_to = tk.StringVar(value="")
        g_range_bar = ttk.Frame(gmail_frame)
        g_range_bar.pack(fill="x", pady=(0, 4))
        ttk.Label(g_range_bar, text="Từ dòng:").pack(side="left")
        ent_g_from = ttk.Entry(g_range_bar, textvariable=self.var_gmail_from, width=5)
        ent_g_from.pack(side="left", padx=(4, 6))
        ttk.Label(g_range_bar, text="đến:").pack(side="left")
        ent_g_to = ttk.Entry(g_range_bar, textvariable=self.var_gmail_to, width=5)
        ent_g_to.pack(side="left", padx=(4, 6))
        ttk.Button(g_range_bar, text="Chọn khoảng", width=11, command=self._select_gmail_range).pack(side="left", padx=(0, 4))
        ttk.Button(g_range_bar, text="Bỏ khoảng", width=10, command=self._unselect_gmail_range).pack(side="left", padx=(0, 4))
        ttk.Button(g_range_bar, text="Chưa cạn", width=9, command=self._select_unsaturated_gmails).pack(side="left")
        ttk.Checkbutton(g_range_bar, text="Chọn ngẫu nhiên", variable=self.var_gmail_shuffle).pack(side="right")
        ent_g_from.bind("<Return>", lambda _e: self._select_gmail_range())
        ent_g_to.bind("<Return>", lambda _e: self._select_gmail_range())

        g_hdr = ttk.Frame(gmail_frame)
        g_hdr.pack(fill="x", pady=(0, 2))
        ttk.Label(g_hdr, text="Tài khoản Gmail", font=("Segoe UI", 8, "bold"), foreground="#475569").pack(side="left", padx=(4, 0))
        ttk.Label(g_hdr, text="Nguồn", font=("Segoe UI", 8, "bold"), foreground="#475569", width=10, anchor="center").pack(side="right", padx=(2, 18))
        ttk.Label(g_hdr, text="Đã tạo", font=("Segoe UI", 8, "bold"), foreground="#0f766e", width=10, anchor="e").pack(side="right", padx=(4, 4))
        ttk.Label(g_hdr, text="OK gần nhất", font=("Segoe UI", 8, "bold"), foreground="#0369a1", width=11, anchor="center").pack(side="right", padx=(4, 4))
        ttk.Label(g_hdr, text="Ngày thuê", font=("Segoe UI", 8, "bold"), foreground="#475569", width=11, anchor="center").pack(side="right", padx=(4, 4))

        g_body = ttk.Frame(gmail_frame)
        g_body.pack(fill="both", expand=True)
        self.gmail_canvas = tk.Canvas(g_body, highlightthickness=0, borderwidth=0)
        g_scroll = ttk.Scrollbar(g_body, orient="vertical", command=self.gmail_canvas.yview)
        self.gmail_inner = ttk.Frame(self.gmail_canvas)
        self._gmail_win = self.gmail_canvas.create_window((0, 0), window=self.gmail_inner, anchor="nw")
        self.gmail_canvas.configure(yscrollcommand=g_scroll.set)
        self.gmail_canvas.pack(side="left", fill="both", expand=True)
        g_scroll.pack(side="right", fill="y")

        self.gmail_inner.bind(
            "<Configure>",
            lambda _e: self.gmail_canvas.configure(scrollregion=self.gmail_canvas.bbox("all")),
        )
        self.gmail_canvas.bind(
            "<Configure>",
            lambda e: self.gmail_canvas.itemconfigure(self._gmail_win, width=e.width),
        )
        self.gmail_canvas.bind("<Enter>", lambda _e: self._bind_gmail_wheel(True))
        self.gmail_canvas.bind("<Leave>", lambda _e: self._bind_gmail_wheel(False))

        log_frame = ttk.LabelFrame(bottom, text=" Nhật ký ", padding=6)
        self.txt_log = tk.Text(log_frame, bg="#0f172a", fg="#e2e8f0", insertbackground="#e2e8f0",
                               font=("Consolas", 9), wrap="word", relief="flat")
        self.txt_log.tag_configure("log_ok", foreground="#22c55e", font=("Consolas", 9, "bold"))
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=scroll.set)
        self.txt_log.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        bottom.add(gmail_frame, weight=1)
        bottom.add(log_frame, weight=2)

        settings_log_frame = ttk.LabelFrame(settings_wrap, text=" Kết quả kiểm tra (Hub / VPN) ", padding=8)
        settings_log_frame.pack(fill="both", expand=True, pady=(12, 0))
        self.txt_settings_log = tk.Text(
            settings_log_frame,
            height=8,
            bg="#0f172a",
            fg="#e2e8f0",
            insertbackground="#e2e8f0",
            font=("Consolas", 9),
            wrap="word",
            relief="flat",
        )
        self.txt_settings_log.tag_configure("ok", foreground="#22c55e", font=("Consolas", 9, "bold"))
        self.txt_settings_log.tag_configure("err", foreground="#f87171", font=("Consolas", 9, "bold"))
        st_log_scroll = ttk.Scrollbar(settings_log_frame, orient="vertical", command=self.txt_settings_log.yview)
        self.txt_settings_log.configure(yscrollcommand=st_log_scroll.set)
        self.txt_settings_log.pack(side="left", fill="both", expand=True)
        st_log_scroll.pack(side="right", fill="y")

        self._build_stats_tab(tab_stats)

    def _on_tab_changed(self, _event=None) -> None:
        try:
            cur = self.notebook.select()
            if cur == str(self._tab_stats):
                self._refresh_stats_tab()
        except Exception:
            pass

    def _build_stats_tab(self, parent: ttk.Frame) -> None:
        bg_outer = "#0b1220"
        bg_header = "#111827"
        bg_table = "#0f172a"

        wrap = tk.Frame(parent, bg=bg_outer, padx=14, pady=14)
        wrap.pack(fill="both", expand=True)

        card = tk.Frame(wrap, bg=bg_table, highlightthickness=1, highlightbackground="#1e293b")
        card.pack(fill="both", expand=True)

        hdr = tk.Frame(card, bg=bg_header, padx=14, pady=10)
        hdr.pack(fill="x")
        tk.Label(
            hdr,
            text="📅  Thống Kê Chi Tiết Theo Ngày (Reg · Chi Phí Mail · Video)",
            font=("Segoe UI", 11, "bold"),
            bg=bg_header,
            fg="#f8fafc",
        ).pack(side="left")
        self.lbl_stats_days = tk.Label(
            hdr,
            text="0 ngày",
            font=("Segoe UI", 8, "bold"),
            bg="#1e293b",
            fg="#94a3b8",
            padx=8,
            pady=2,
        )
        self.lbl_stats_days.pack(side="left", padx=(10, 0))

        self.var_stats_provider = tk.StringVar(value="Tất cả nguồn")
        self.var_stats_range = tk.StringVar(value="30 ngày")
        tk.Button(
            hdr,
            text="Làm mới",
            font=("Segoe UI", 9, "bold"),
            bg="#1e293b",
            fg="#e2e8f0",
            activebackground="#334155",
            activeforeground="#f8fafc",
            relief="flat",
            padx=10,
            pady=3,
            cursor="hand2",
            command=self._refresh_stats_tab,
        ).pack(side="right", padx=(6, 0))
        cmb_range = ttk.Combobox(
            hdr,
            textvariable=self.var_stats_range,
            values=("7 ngày", "14 ngày", "30 ngày", "Tất cả ngày"),
            width=12,
            state="readonly",
        )
        cmb_range.pack(side="right", padx=(6, 0))
        cmb_range.bind("<<ComboboxSelected>>", lambda _e: self._refresh_stats_tab())
        cmb_prov = ttk.Combobox(
            hdr,
            textvariable=self.var_stats_provider,
            values=("Tất cả nguồn", "ShopMailMMO", "Gmail94", "OtpGmail", "OtpAPTM", "OtpCodeSMS"),
            width=14,
            state="readonly",
        )
        cmb_prov.pack(side="right")
        cmb_prov.bind("<<ComboboxSelected>>", lambda _e: self._refresh_stats_tab())

        tk.Frame(card, bg="#1e293b", height=1).pack(fill="x")

        # Column specs: (label, weight, anchor)
        self._stats_cols = [
            ("Ngày", 22, "w"),
            ("Acc Muse Reg", 12, "e"),
            ("Gmail Thuê", 11, "e"),
            ("Acc / Gmail", 11, "e"),
            ("Hoàn / Hủy", 10, "e"),
            ("Tiền Thực Chi", 13, "e"),
            ("Giá TB / Acc", 11, "e"),
            ("Video Đã Tạo", 12, "e"),
        ]

        col_hdr = tk.Frame(card, bg=bg_table, padx=16, pady=9)
        col_hdr.pack(fill="x")
        for col_idx, (title, weight, anc) in enumerate(self._stats_cols):
            col_hdr.columnconfigure(col_idx, weight=weight, uniform="stcol")
            tk.Label(
                col_hdr,
                text=title,
                font=("Segoe UI", 9, "bold"),
                bg=bg_table,
                fg="#94a3b8",
                anchor=anc,
            ).grid(row=0, column=col_idx, sticky="we", padx=4)

        tk.Frame(card, bg="#1e293b", height=1).pack(fill="x")

        body_wrap = tk.Frame(card, bg=bg_table)
        body_wrap.pack(fill="both", expand=True)
        self.stats_canvas = tk.Canvas(body_wrap, bg=bg_table, highlightthickness=0, borderwidth=0)
        st_scroll = ttk.Scrollbar(body_wrap, orient="vertical", command=self.stats_canvas.yview)
        self.stats_inner = tk.Frame(self.stats_canvas, bg=bg_table)
        self._stats_win = self.stats_canvas.create_window((0, 0), window=self.stats_inner, anchor="nw")
        self.stats_canvas.configure(yscrollcommand=st_scroll.set)
        self.stats_canvas.pack(side="left", fill="both", expand=True)
        st_scroll.pack(side="right", fill="y")
        self.stats_inner.bind(
            "<Configure>",
            lambda _e: self.stats_canvas.configure(scrollregion=self.stats_canvas.bbox("all")),
        )
        self.stats_canvas.bind(
            "<Configure>",
            lambda e: self.stats_canvas.itemconfigure(self._stats_win, width=e.width),
        )
        self.stats_canvas.bind("<Enter>", lambda _e: self.stats_canvas.bind_all("<MouseWheel>", self._on_stats_wheel))
        self.stats_canvas.bind("<Leave>", lambda _e: self.stats_canvas.unbind_all("<MouseWheel>"))

        tk.Frame(card, bg="#334155", height=1).pack(fill="x")
        self.stats_footer = tk.Frame(card, bg="#131c2e", padx=16, pady=10)
        self.stats_footer.pack(fill="x")

        self.lbl_stats_note = tk.Label(
            wrap,
            text=(
                "Nguồn cục bộ: acc_da_tao.txt & gmail_* / *_expired.txt  ·  "
                "Đơn giá ước tính: ShopMailMMO 500đ · Gmail94 550đ · OtpAPTM 300đ · OtpGmail 1.150đ/350đ · OtpCodeSMS 1.000đ  ·  "
                "Video Đã Tạo: hiển thị '-' (cục bộ chưa ghi nhận số video)"
            ),
            font=("Segoe UI", 8),
            bg=bg_outer,
            fg="#64748b",
            anchor="w",
        )
        self.lbl_stats_note.pack(fill="x", pady=(8, 0))

        self._refresh_stats_tab()

    def _on_stats_wheel(self, event) -> None:
        try:
            self.stats_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
        except Exception:
            pass

    def _render_stats_row(
        self,
        parent: tk.Frame,
        row: DailyStatRow,
        bg: str,
        is_total: bool = False,
    ) -> None:
        if is_total:
            fr = parent
        else:
            fr = tk.Frame(parent, bg=bg, padx=16, pady=9)
            fr.pack(fill="x")
        for col_idx, (_title, weight, _anc) in enumerate(self._stats_cols):
            fr.columnconfigure(col_idx, weight=weight, uniform="stcol")

        date_cell = tk.Frame(fr, bg=bg)
        date_cell.grid(row=0, column=0, sticky="we", padx=4)
        date_font = ("Consolas", 10, "bold")
        date_fg = "#facc15" if is_total else "#f8fafc"
        lbl_d = tk.Label(
            date_cell,
            text=("Tổng cộng" if is_total else row.date),
            font=(("Segoe UI", 10, "bold") if is_total else date_font),
            bg=bg,
            fg=date_fg,
        )
        lbl_d.pack(side="left")
        if (not is_total) and row.is_today:
            tk.Label(
                date_cell,
                text="Hôm nay",
                font=("Segoe UI", 8, "bold"),
                bg="#164e63",
                fg="#7dd3fc",
                padx=7,
                pady=1,
            ).pack(side="left", padx=(8, 0))

        acc_txt = fmt_int_vn(row.acc_reg)
        rent_txt = fmt_int_vn(row.rented)
        ratio_txt = f"{row.acc_per_mail:.2f}x" if row.rented > 0 else "-"
        ref_txt = fmt_int_vn(row.refunded)
        spent_txt = fmt_vnd(row.spent_vnd)
        avg_txt = fmt_vnd(row.avg_per_acc) if row.acc_reg > 0 else "-"
        vid_txt = fmt_int_vn(row.videos) if row.videos is not None else "-"

        vals = [
            (acc_txt, "#4ade80", "e", ("Consolas", 10, "bold")),
            (rent_txt, "#f8fafc", "e", ("Consolas", 10)),
            (ratio_txt, "#cbd5e1", "e", ("Consolas", 10)),
            (ref_txt, "#94a3b8", "e", ("Consolas", 10)),
            (spent_txt, "#facc15", "e", ("Consolas", 10, "bold")),
            (avg_txt, "#e2e8f0", "e", ("Consolas", 10)),
            (vid_txt, "#c084fc", "e", ("Consolas", 10, "bold")),
        ]
        for offset, (txt, fg, anc, fnt) in enumerate(vals, start=1):
            tk.Label(fr, text=txt, font=fnt, bg=bg, fg=fg, anchor=anc).grid(
                row=0, column=offset, sticky="we", padx=4
            )
        if not is_total:
            tk.Frame(parent, bg="#1e293b", height=1).pack(fill="x")

    def _refresh_stats_tab(self) -> None:
        if not hasattr(self, "stats_inner"):
            return
        prov_map = {
            "Tất cả nguồn": "all",
            "ShopMailMMO": "shopmailmmo",
            "Gmail94": "gmail94",
            "OtpGmail": "otpgmail",
            "OtpAPTM": "otpaptm",
            "OtpCodeSMS": "otpcodesms",
        }
        range_map = {
            "7 ngày": 7,
            "14 ngày": 14,
            "30 ngày": 30,
            "Tất cả ngày": 0,
        }
        prov = prov_map.get(self.var_stats_provider.get(), "all")
        max_days = range_map.get(self.var_stats_range.get(), 30)
        rows, totals = compute_daily_stats(self.cfg, provider_filter=prov, max_days=max_days)

        for w in self.stats_inner.winfo_children():
            w.destroy()
        for w in self.stats_footer.winfo_children():
            w.destroy()

        self.lbl_stats_days.configure(text=f"{len(rows)} ngày")
        if not rows:
            tk.Label(
                self.stats_inner,
                text="Chưa có dữ liệu thống kê cục bộ (acc_da_tao.txt / gmail_*).",
                font=("Segoe UI", 10),
                bg="#0f172a",
                fg="#64748b",
                pady=28,
            ).pack(fill="x")
        else:
            for idx, r in enumerate(rows):
                bg = "#0f172a" if (idx % 2 == 0) else "#111b2e"
                self._render_stats_row(self.stats_inner, r, bg=bg, is_total=False)
        self._render_stats_row(self.stats_footer, totals, bg="#131c2e", is_total=True)

    def _file_row(self, parent, row: int, label: str, var: tk.StringVar, picker) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=3)
        ttk.Entry(parent, textvariable=var, width=34).grid(row=row, column=1, sticky="we", pady=3)
        ttk.Button(parent, text="...", width=3, command=picker).grid(row=row, column=2, padx=(4, 0))

    def _entry_row(self, parent, row: int, label: str, var: tk.StringVar, width: int = 20) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=3)
        ttk.Entry(parent, textvariable=var, width=width).grid(row=row, column=1, sticky="we", pady=3)

    # ------------------------------------------------------------ data
    def _load_to_ui(self) -> None:
        cfg = self.cfg
        gmail_file = cfg.gmail_file or "gmail.txt"
        if not os.path.isfile(cfg.abs(gmail_file)) and os.path.isfile(os.path.join(BASE_DIR, "gmail.txt")):
            gmail_file = "gmail.txt"
            cfg.gmail_file = gmail_file
        self.var_gmail.set(gmail_file)
        self.var_accounts.set(str(cfg.accounts))
        self.var_loop_gmails.set(bool(cfg.loop_gmails))
        self.var_loop_cooldown.set(str(max(0, int(cfg.loop_cooldown_seconds if cfg.loop_cooldown_seconds is not None else 30))))
        self.var_gmail_shuffle.set(bool(getattr(cfg, "gmail_shuffle", True)))
        self.var_workers.set(str(max(1, min(int(cfg.workers or 1), MAX_WORKERS))))
        self.var_headless.set(bool(cfg.headless))
        self.var_block_media.set(bool(cfg.block_media))
        self.var_export_noise.set(bool(cfg.export_noise))
        self.var_muse_http.set(bool(getattr(cfg, "muse_http_signup", False)))
        self.var_muse_http_region.set((getattr(cfg, "muse_http_region", "US") or "US").strip().upper()[:2] or "US")
        self.txt_proxy.delete("1.0", "end")
        self.txt_proxy.insert("1.0", cfg.proxy or "")
        self.var_sheet_id.set(cfg.sheet_id)
        self.var_sheet_name.set(cfg.sheet_name)
        self.var_sheet_json.set(cfg.sheet_json)
        self.var_sheet_on.set(bool(cfg.sheet_enabled))
        self.var_hub_auto_import.set(bool(cfg.hub_auto_import))
        self.var_hub_url.set(cfg.hub_url or "https://hub.aptm.io.vn")
        self.var_hub_key.set(cfg.hub_api_key or "ThinAPTM")
        mode = (cfg.gmail_otp_mode or "auto").strip().lower()
        self.var_otp_mode.set(
            mode if mode in ("auto", "otpcodesms", "shopmailmmo", "gmail94", "direct") else "auto"
        )
        self.var_refill_qty.set(str(max(1, int(cfg.auto_refill_qty or 5))))
        self.var_refill_max.set(str(max(0, int(cfg.auto_refill_max if cfg.auto_refill_max is not None else 200))))
        self.var_g94_key.set(cfg.gmail94_api_key or "")
        self.var_g94_auto_refill.set(bool(cfg.gmail94_auto_refill))
        self.var_smm_key.set(cfg.shopmailmmo_api_key or "")
        self.var_smm_auto_refill.set(bool(cfg.shopmailmmo_auto_refill))
        self.var_cs_key.set(cfg.otpcodesms_api_key or "")
        self.var_cs_ver.set(normalize_version(cfg.otpcodesms_version))
        self.var_cs_service.set(cfg.otpcodesms_service or "")
        self.var_cs_auto_refill.set(bool(cfg.otpcodesms_auto_refill))
        self._set_rental_age_ui(getattr(cfg, "rental_max_age_hours", 24))
        self._set_squeeze_cap_ui(getattr(cfg, "squeeze_max_ok_per_wave", 4))
        self.var_mail_api.set(cfg.mail_api_base)
        self.var_mail_admin.set(cfg.mail_admin)
        self.var_mail_domain.set(cfg.mail_domain)
        self.var_referral.set(cfg.referral_code)
        self.var_auto_invite.set(bool(cfg.auto_invite))
        self.var_wg_dir.set(cfg.wg_dir or "wg")
        self.var_wg_enabled.set(bool(cfg.wg_enabled))
        self.var_vpn_shuffle.set(bool(cfg.wg_shuffle))
        self.var_wg_cooldown.set(str(max(0, min(int(getattr(cfg, "wg_tunnel_cooldown_seconds", 90)), 600))))
        self.var_wg_hub_lease.set(bool(getattr(cfg, "wg_hub_lease", True)))
        self.var_wg_client_id.set((getattr(cfg, "wg_client_id", "") or "").strip() or default_client_id())
        self.var_vpn_hub_key.set((getattr(cfg, "vpn_hub_api_key", "") or "").strip())
        self._on_otp_mode_change()
        self._load_vpn_server_list(saved_selection=cfg.wg_selected_files)
        self._load_gmail_list(saved_selection=cfg.selected_gmails, sync_accounts=False)
        self._refresh_proxy_count()

    def _collect(self) -> Config:
        cfg = self.cfg
        cfg.gmail_file = self.var_gmail.get().strip()
        cfg.accounts = max(1, self._int(self.var_accounts.get(), 1))
        cfg.loop_gmails = bool(self.var_loop_gmails.get())
        cfg.loop_cooldown_seconds = max(0, self._int(self.var_loop_cooldown.get(), 30))
        cfg.gmail_shuffle = bool(self.var_gmail_shuffle.get())
        cfg.workers = max(1, min(self._int(self.var_workers.get(), 1), MAX_WORKERS))
        self.var_workers.set(str(cfg.workers))
        cfg.headless = bool(self.var_headless.get())
        cfg.block_media = bool(self.var_block_media.get())
        cfg.export_noise = bool(self.var_export_noise.get())
        cfg.muse_http_signup = bool(self.var_muse_http.get())
        reg_raw = (self.var_muse_http_region.get() or "US").strip().upper()
        cfg.muse_http_region = reg_raw[:2] if len(reg_raw) >= 2 and reg_raw[:2].isalpha() else "US"
        cfg.proxy = self.txt_proxy.get("1.0", "end").strip()
        cfg.sheet_id = self.var_sheet_id.get().strip()
        cfg.sheet_name = self.var_sheet_name.get().strip() or "Sheet1"
        cfg.sheet_json = self.var_sheet_json.get().strip()
        cfg.sheet_enabled = bool(self.var_sheet_on.get())
        cfg.hub_auto_import = bool(self.var_hub_auto_import.get())
        cfg.hub_url = (self.var_hub_url.get().strip() or "https://hub.aptm.io.vn").rstrip("/")
        cfg.hub_api_key = self.var_hub_key.get().strip() or "ThinAPTM"
        mode = self.var_otp_mode.get()
        cfg.gmail_otp_mode = (
            mode if mode in ("auto", "otpcodesms", "shopmailmmo", "gmail94", "direct") else "auto"
        )
        cfg.auto_refill_qty = max(1, min(self._int(self.var_refill_qty.get(), 5), 50))
        cfg.auto_refill_max = max(0, self._int(self.var_refill_max.get(), 200))
        cfg.gmail94_api_key = self.var_g94_key.get().strip()
        cfg.gmail94_service = "museai"
        cfg.gmail94_auto_refill = bool(self.var_g94_auto_refill.get())
        cfg.gmail94_refill_qty = cfg.auto_refill_qty
        cfg.gmail94_refill_max = cfg.auto_refill_max
        cfg.shopmailmmo_api_key = self.var_smm_key.get().strip()
        cfg.shopmailmmo_service = "otp_gmail_museai"
        cfg.shopmailmmo_auto_refill = bool(self.var_smm_auto_refill.get())
        cfg.shopmailmmo_refill_qty = cfg.auto_refill_qty
        cfg.shopmailmmo_refill_max = cfg.auto_refill_max
        cfg.otpcodesms_api_key = self.var_cs_key.get().strip()
        cfg.otpcodesms_version = normalize_version(self.var_cs_ver.get())
        cfg.otpcodesms_service = self._selected_otpcodesms_service()
        cfg.otpcodesms_auto_refill = bool(self.var_cs_auto_refill.get())
        cfg.otpcodesms_refill_qty = cfg.auto_refill_qty
        cfg.otpcodesms_refill_max = cfg.auto_refill_max
        cfg.rental_max_age_hours = self._selected_rental_age_hours()
        cfg.squeeze_max_ok_per_wave = self._selected_squeeze_cap()
        cfg.mail_api_base = self.var_mail_api.get().strip().rstrip("/")
        cfg.mail_admin = self.var_mail_admin.get().strip()
        cfg.mail_domain = self.var_mail_domain.get().strip().lstrip("@")
        cfg.referral_code = self.var_referral.get().strip().upper()
        cfg.auto_invite = bool(self.var_auto_invite.get())
        cfg.selected_gmails = self._get_selected_gmails()
        cfg.wg_enabled = bool(self.var_wg_enabled.get())
        cfg.wg_hub_lease = bool(self.var_wg_hub_lease.get())
        cfg.wg_client_id = (self.var_wg_client_id.get() or "").strip() or default_client_id()
        cfg.vpn_hub_api_key = (self.var_vpn_hub_key.get() or "").strip()
        cfg.wg_dir = self.var_wg_dir.get().strip() or "wg"
        cfg.wg_selected_files = self._get_selected_ovpn_files()
        cfg.wg_shuffle = bool(self.var_vpn_shuffle.get())
        cfg.wg_tunnel_cooldown_seconds = max(0, min(self._int(self.var_wg_cooldown.get(), 90), 600))
        return cfg

    # ------------------------------------------------------------ gmail list
    def _bind_gmail_wheel(self, active: bool) -> None:
        if active:
            self.gmail_canvas.bind_all("<MouseWheel>", self._on_gmail_wheel)
        else:
            self.gmail_canvas.unbind_all("<MouseWheel>")

    def _on_gmail_wheel(self, event) -> None:
        try:
            self.gmail_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
        except Exception:
            pass

    def _get_selected_gmails(self) -> list[str]:
        return [email for email, var in self.gmail_vars if var.get()]

    def _update_gmail_count(self, sync_accounts: bool = True) -> None:
        total = len(self.gmail_vars)
        selected_list = [email for email, var in self.gmail_vars if var.get()]
        selected = len(selected_list)
        n_real = sum(1 for m in selected_list if self.gmail_sources.get(m, "direct") == "direct")
        n_cs = sum(1 for m in selected_list if self.gmail_sources.get(m, "direct") == "otpcodesms")
        n_smm = sum(1 for m in selected_list if self.gmail_sources.get(m, "direct") == "shopmailmmo")
        n_g94 = sum(1 for m in selected_list if self.gmail_sources.get(m, "direct") == "gmail94")
        segs = []
        if n_real:
            segs.append(f"{n_real} thật")
        if n_cs:
            segs.append(f"{n_cs} CS")
        if n_smm:
            segs.append(f"{n_smm} SMM")
        if n_g94:
            segs.append(f"{n_g94} G94")
        detail = f" ({', '.join(segs)})" if segs else ""
        self.lbl_gmail_count.configure(
            text=f"Chọn: {selected}/{total}{detail}",
            foreground="#0f766e" if selected > 0 else "#b45309",
        )
        if sync_accounts and selected > 0 and not self.var_loop_gmails.get():
            self.var_accounts.set(str(selected))

    def _toggle_gmail_source(self, email: str) -> None:
        """Hien thong tin nguon doc OTP cua email trong danh sach."""
        cur = self.gmail_sources.get(email, "direct")
        if cur == "otpcodesms":
            self._log(f"[OTPCODESMS] {email} đọc OTP qua API otpcodesms.com ({self.cfg.otpcodesms_gmail_file}, tự động).")
        elif cur == "shopmailmmo":
            self._log(f"[SHOPMAILMMO] {email} đọc OTP qua API ShopMailMMO.com ({self.cfg.shopmailmmo_gmail_file}, tự động).")
        elif cur == "gmail94":
            self._log(f"[GMAIL94] {email} đọc OTP qua API Gmail94.com ({self.cfg.gmail94_gmail_file}, tự động).")
        else:
            self._log(f"[APTM] {email} đọc OTP forward qua {self.cfg.mail_admin}.")

    @staticmethod
    def _format_gmail_count_badge(total_cnt: int, sess_cnt: int = 0) -> tuple[str, str, tuple]:
        if total_cnt <= 0:
            return "0 acc", "#94a3b8", ("Segoe UI", 8)
        if sess_cnt > 0 and total_cnt > sess_cnt:
            txt = f"{total_cnt} acc (+{sess_cnt})"
        else:
            txt = f"{total_cnt} acc"
        return txt, "#15803d", ("Segoe UI", 8, "bold")

    @staticmethod
    def _format_ts_short(ts: int) -> str:
        if not ts or int(ts) <= 0:
            return "-"
        try:
            return time.strftime("%d/%m %H:%M", time.localtime(int(ts)))
        except Exception:
            return "-"

    def _append_gmail_row(
        self,
        idx: int,
        email: str,
        src: str,
        checked: bool,
        used: set[str],
        redeemed: set[str],
        total_cnt: int = 0,
        sess_cnt: int = 0,
        rented_ts: int = 0,
        last_ok_str: str = "",
        state_tag: str = "",
    ) -> None:
        if self._gmail_empty_label is not None:
            try:
                self._gmail_empty_label.destroy()
            except Exception:
                pass
            self._gmail_empty_label = None
        self.gmail_sources[email] = src
        var = tk.BooleanVar(value=checked)
        tags: list[str] = []
        if email in used:
            tags.append("đã dùng")
        if email in redeemed:
            tags.append("đã quy đổi")
        if state_tag:
            tags.append(state_tag)
        if email in self.gmail_status:
            tags.append(self.gmail_status[email])
        label = f"{idx}. {email}" + (f"  [{', '.join(tags)}]" if tags else "")

        row = ttk.Frame(self.gmail_inner)
        row.pack(anchor="w", fill="x", padx=2, pady=1)
        cb = ttk.Checkbutton(
            row,
            text=label,
            variable=var,
            command=lambda: self._update_gmail_count(sync_accounts=True),
        )
        cb.pack(side="left", fill="x", expand=True)

        if src == "otpcodesms":
            b_txt, b_bg, b_fg, b_abg = "CodeSMS", "#ffedd5", "#c2410c", "#fed7aa"
        elif src == "shopmailmmo":
            b_txt, b_bg, b_fg, b_abg = "ShopMMO", "#ccfbf1", "#0f766e", "#99f6e4"
        elif src == "gmail94":
            b_txt, b_bg, b_fg, b_abg = "Gmail94", "#e0f2fe", "#0284c7", "#bae6fd"
        else:
            b_txt, b_bg, b_fg, b_abg = "Thật→aptm", "#fef3c7", "#b45309", "#fde68a"
        badge = tk.Button(
            row,
            text=b_txt,
            font=("Segoe UI", 7, "bold"),
            bg=b_bg,
            fg=b_fg,
            activebackground=b_abg,
            relief="flat",
            width=9,
            padx=3,
            pady=0,
            cursor="hand2",
            command=lambda e=email: self._toggle_gmail_source(e),
        )
        badge.pack(side="right", padx=(4, 2))

        cnt_txt, cnt_fg, cnt_font = self._format_gmail_count_badge(total_cnt, sess_cnt)
        lbl_cnt = tk.Label(
            row,
            text=cnt_txt,
            font=cnt_font,
            fg=cnt_fg,
            width=10,
            anchor="e",
        )
        lbl_cnt.pack(side="right", padx=(4, 4))

        ok_txt = last_ok_str or "-"
        lbl_last_ok = tk.Label(
            row,
            text=ok_txt,
            font=("Segoe UI", 8),
            fg="#0369a1" if last_ok_str else "#94a3b8",
            width=11,
            anchor="center",
        )
        lbl_last_ok.pack(side="right", padx=(4, 4))

        rent_txt = self._format_ts_short(rented_ts)
        lbl_rented = tk.Label(
            row,
            text=rent_txt,
            font=("Segoe UI", 8),
            fg="#475569" if rented_ts > 0 else "#94a3b8",
            width=11,
            anchor="center",
        )
        lbl_rented.pack(side="right", padx=(4, 4))

        self.gmail_count_labels[email] = lbl_cnt
        self.gmail_last_ok_labels[email] = lbl_last_ok
        self.gmail_rented_labels[email] = lbl_rented
        self.gmail_vars.append((email, var))

    def _load_gmail_list(
        self,
        preserve_selection: bool = False,
        saved_selection: list[str] | None = None,
        sync_accounts: bool = True,
    ) -> None:
        had_items = bool(self.gmail_vars)
        prev_selected = set(self._get_selected_gmails()) if preserve_selection else set()
        for child in self.gmail_inner.winfo_children():
            child.destroy()
        self.gmail_vars.clear()
        self.gmail_sources.clear()
        self.gmail_count_labels.clear()
        self.gmail_last_ok_labels.clear()
        self.gmail_rented_labels.clear()
        self._gmail_empty_label = None

        tmp_cfg = Config(
            gmail_file=self.var_gmail.get().strip() or "gmail.txt",
            gmail94_gmail_file=self.cfg.gmail94_gmail_file,
            shopmailmmo_gmail_file=self.cfg.shopmailmmo_gmail_file,
            otpcodesms_gmail_file=self.cfg.otpcodesms_gmail_file,
            rental_max_age_hours=self._selected_rental_age_hours(),
            used_file=self.cfg.used_file,
            redeemed_file=self.cfg.redeemed_file,
            created_file=self.cfg.created_file,
        )
        pruned = prune_expired_rentals(tmp_cfg)
        pruned_total = sum(pruned.values())
        if pruned_total > 0:
            parts = [f"{v} {k}" for k, v in pruned.items() if v > 0]
            age_h = tmp_cfg.rental_max_age_hours
            self._log(f"[TỰ DỌN {age_h}H] Đã xóa {pruned_total} mail thuê quá {age_h} giờ ({', '.join(parts)}) -> *_expired.txt")
        entries = load_all_gmail_entries(tmp_cfg)
        used = read_used(tmp_cfg)
        redeemed = read_redeemed(tmp_cfg)
        created_counts, last_ok_map = read_created_stats(tmp_cfg)
        rented_map = read_rental_timestamps(tmp_cfg)
        gmail_states = read_gmail_states(tmp_cfg)
        now_ui = time.time()
        if not entries:
            self._gmail_empty_label = ttk.Label(
                self.gmail_inner,
                text="Chưa có Gmail (thêm vào gmail.txt hoặc bấm Thuê CodeSMS / ShopMMO / Gmail94).",
                foreground="#666",
            )
            self._gmail_empty_label.pack(anchor="w", padx=4, pady=4)
            self._update_gmail_count(sync_accounts=False)
            return

        gmails = [addr for addr, _ in entries]
        saved_set = {s.strip().lower() for s in (saved_selection or []) if s.strip()}
        if preserve_selection and had_items:
            target_set = prev_selected
        elif saved_set and any(g in saved_set for g in gmails):
            target_set = saved_set
        elif saved_selection is not None and len(saved_selection) == 0 and (
            self.var_g94_auto_refill.get()
            or self.var_smm_auto_refill.get()
            or self.var_cs_auto_refill.get()
        ):
            target_set = set()
        else:
            target_set = {g for g in gmails if g not in used}

        self._sleeping_gmails.clear()
        for idx, (email, src) in enumerate(entries, start=1):
            st_tag = ""
            st_info = gmail_states.get(email)
            if st_info:
                cd_left = float(st_info.get("cooldown_until", 0.0) or 0.0) - now_ui
                stg = int(st_info.get("stage", 1) or 1)
                if cd_left > 60:
                    self._sleeping_gmails.add(email)
                    if stg == 3:
                        st_tag = f"ngủ {cd_left / 3600.0:.1f}h"
                    elif stg == 2:
                        st_tag = f"hồi sức {int((cd_left + 59) // 60)}p"
            self._append_gmail_row(
                idx=idx,
                email=email,
                src=src,
                checked=(email in target_set),
                used=used,
                redeemed=redeemed,
                total_cnt=created_counts.get(email, 0),
                sess_cnt=0,
                rented_ts=rented_map.get(email, 0),
                last_ok_str=last_ok_map.get(email, ""),
                state_tag=st_tag,
            )

        self.gmail_canvas.yview_moveto(0)
        self._update_gmail_count(sync_accounts=sync_accounts)

    def _select_all_gmails(self) -> None:
        for _, var in self.gmail_vars:
            var.set(True)
        self._update_gmail_count(sync_accounts=True)

    def _select_only_source(self, source: str) -> None:
        for email, var in self.gmail_vars:
            var.set(self.gmail_sources.get(email, "direct") == source)
        self._update_gmail_count(sync_accounts=True)

    def _unselect_all_gmails(self) -> None:
        for _, var in self.gmail_vars:
            var.set(False)
        self._update_gmail_count(sync_accounts=False)

    def _select_unsaturated_gmails(self) -> None:
        states = read_gmail_states(self.cfg)
        now = time.time()
        picked = 0
        sleeping_t3 = 0
        for email, var in self.gmail_vars:
            st = states.get(email)
            is_t3_sleep = bool(
                st
                and int(st.get("stage", 1) or 1) == 3
                and float(st.get("cooldown_until", 0.0) or 0.0) > now
            )
            if is_t3_sleep:
                var.set(False)
                sleeping_t3 += 1
            else:
                var.set(True)
                picked += 1
        self._update_gmail_count(sync_accounts=True)
        self._log(
            f"[VẮT KIỆT] Đã chọn {picked}/{len(self.gmail_vars)} Gmail chưa cạn "
            f"(bỏ qua {sleeping_t3} mail đang ngủ 6h chờ chạy lại)."
        )

    def _parse_gmail_range(self) -> tuple[int, int] | None:
        total = len(self.gmail_vars)
        if total == 0:
            return None
        raw_from = (self.var_gmail_from.get() or "").strip()
        raw_to = (self.var_gmail_to.get() or "").strip()
        start = self._int(raw_from, 1) if raw_from else 1
        end = self._int(raw_to, total) if raw_to else total
        if start > end:
            start, end = end, start
        start = max(1, min(start, total))
        end = max(1, min(end, total))
        self.var_gmail_from.set(str(start))
        self.var_gmail_to.set(str(end))
        return start, end

    def _select_gmail_range(self) -> None:
        rng = self._parse_gmail_range()
        if rng is None:
            return
        start, end = rng
        total = len(self.gmail_vars)
        for idx, (_email, var) in enumerate(self.gmail_vars, start=1):
            var.set(start <= idx <= end)
        if total > 0:
            self.gmail_canvas.yview_moveto(max(0.0, (start - 1) / total))
        self._update_gmail_count(sync_accounts=True)

    def _unselect_gmail_range(self) -> None:
        rng = self._parse_gmail_range()
        if rng is None:
            return
        start, end = rng
        for idx, (_email, var) in enumerate(self.gmail_vars, start=1):
            if start <= idx <= end:
                var.set(False)
        self._update_gmail_count(sync_accounts=True)

    # ------------------------------------------------------------ otp mode
    def _selected_rental_age_hours(self) -> int:
        raw = (self.var_rental_age_hours.get() or "").strip() if hasattr(self, "var_rental_age_hours") else "24"
        head = raw.split("-", 1)[0].strip()
        try:
            hrs = int(head)
        except Exception:
            hrs = 24
        return 0 if hrs <= 0 else hrs

    def _set_rental_age_ui(self, hours: int) -> None:
        try:
            h = max(0, int(hours if hours is not None else 24))
        except (TypeError, ValueError):
            h = 24
        match = next((o for o in self._rental_age_opts if o.startswith(f"{h} -")), "")
        self.var_rental_age_hours.set(match if match else str(h))

    def _selected_squeeze_cap(self) -> int:
        raw = (self.var_squeeze_cap.get() or "").strip() if hasattr(self, "var_squeeze_cap") else "4"
        if raw.startswith("6"):
            return 6
        if raw.startswith("5"):
            return 5
        return 4

    def _set_squeeze_cap_ui(self, cap: int) -> None:
        try:
            c = int(cap if cap is not None else 4)
        except (TypeError, ValueError):
            c = 4
        if c not in (4, 5, 6):
            c = 4
        idx = {4: 0, 5: 1, 6: 2}[c]
        self.var_squeeze_cap.set(self._squeeze_cap_opts[idx])

    def _on_squeeze_cap_changed(self, _event=None) -> None:
        cap = self._selected_squeeze_cap()
        self._set_squeeze_cap_ui(cap)
        cfg = self._collect()
        save_config(cfg)
        if self.runner is not None:
            self.runner.cfg.squeeze_max_ok_per_wave = cap
        rest_h = 5 if cap == 6 else 6
        msg = f"[VẮT KIỆT] Đã cập nhật giới hạn đợt: {cap} acc/gmail rồi nghỉ {rest_h}h."
        self._settings_log(msg, level="ok")
        if self.running:
            self._log(msg)

    def _save_rental_age_setting(self) -> None:
        hrs = self._selected_rental_age_hours()
        self._set_rental_age_ui(hrs)
        cap = self._selected_squeeze_cap()
        self._set_squeeze_cap_ui(cap)
        cfg = self._collect()
        save_config(cfg)
        if self.runner is not None:
            self.runner.cfg.squeeze_max_ok_per_wave = cap
        rest_h = 5 if cap == 6 else 6
        desc = "không tự động xóa" if hrs <= 0 else f"giữ {hrs} giờ ({hrs / 24:.1f} ngày)"
        self._settings_log(
            f"[MAIL THUÊ] Đã lưu cài đặt: {desc} | Giới hạn đợt: {cap} acc/gmail rồi nghỉ {rest_h}h.",
            level="ok",
        )
        self._load_gmail_list(preserve_selection=True, sync_accounts=False)

    def _sync_live_auto_refill(self) -> None:
        """Ap dung ngay lap tuc viec bat/tat Tu thue bu vao Runner dang chay (khong can bam DUNG)."""
        g94_on = bool(self.var_g94_auto_refill.get())
        smm_on = bool(self.var_smm_auto_refill.get())
        cs_on = bool(self.var_cs_auto_refill.get())
        self.cfg.gmail94_auto_refill = g94_on
        self.cfg.shopmailmmo_auto_refill = smm_on
        self.cfg.otpcodesms_auto_refill = cs_on
        if self.runner is not None:
            self.runner.cfg.gmail94_auto_refill = g94_on
            self.runner.cfg.shopmailmmo_auto_refill = smm_on
            self.runner.cfg.otpcodesms_auto_refill = cs_on
            if g94_on or smm_on or cs_on:
                # Reset co tam dung (vd het tien/loi x5 truoc do) de tool thu thue bu lai ngay
                self.runner._refill_exhausted = False
                self.runner._refill_consec_err = 0
                self.runner._refill_next_try_at = 0.0
            if self.running:
                active = "OtpCodeSMS" if cs_on else ("ShopMailMMO" if smm_on else ("Gmail94" if g94_on else "TẮT"))
                self._log(f"[TỰ THUÊ BÙ] Cập nhật trực tiếp trong phiên đang chạy: {active}")

    def _toggle_gmail94_key(self) -> None:
        self.ent_g94_key.configure(show="" if self.var_g94_show.get() else "*")

    def _on_g94_auto_refill_toggle(self) -> None:
        if self.var_g94_auto_refill.get():
            self.var_loop_gmails.set(True)
            self.var_smm_auto_refill.set(False)
            self.var_cs_auto_refill.set(False)
        self._sync_live_auto_refill()

    def _toggle_shopmailmmo_key(self) -> None:
        self.ent_smm_key.configure(show="" if self.var_smm_show.get() else "*")

    def _on_smm_auto_refill_toggle(self) -> None:
        if self.var_smm_auto_refill.get():
            self.var_loop_gmails.set(True)
            self.var_g94_auto_refill.set(False)
            self.var_cs_auto_refill.set(False)
        self._sync_live_auto_refill()

    @staticmethod
    def _format_bal_badge(balance: int | None, unit_price: int = 0) -> tuple[str, str]:
        if balance is None:
            return "Dư: --", "#64748b"
        bal_s = f"{int(balance):,}".replace(",", ".") + "đ"
        if unit_price > 0:
            cnt = max(0, int(balance) // int(unit_price))
            fg = "#b91c1c" if cnt < 5 else "#15803d"
            return f"Dư: {bal_s} (~{cnt} mail)", fg
        return f"Dư: {bal_s}", "#0369a1"

    def _set_provider_balance(self, provider: str, balance: int | None, unit_price: int = 0) -> None:
        if unit_price and unit_price > 0:
            self._provider_prices[provider] = int(unit_price)
        eff_price = int(self._provider_prices.get(provider, 0) or 0)
        txt, fg = self._format_bal_badge(balance, eff_price)
        if provider == "gmail94" and hasattr(self, "lbl_g94_bal"):
            self.lbl_g94_bal.configure(text=txt, foreground=fg)
            if eff_price > 0 and hasattr(self, "lbl_g94_price"):
                self.lbl_g94_price.configure(text=f"MUSE.AI ({eff_price:,}đ)")
        elif provider == "shopmailmmo" and hasattr(self, "lbl_smm_bal"):
            self.lbl_smm_bal.configure(text=txt, foreground=fg)
            if eff_price > 0 and hasattr(self, "lbl_smm_price"):
                self.lbl_smm_price.configure(text=f"MUSE.AI ({eff_price:,}đ)")
        elif provider == "otpcodesms" and hasattr(self, "lbl_cs_bal"):
            self.lbl_cs_bal.configure(text=txt, foreground=fg)

    def _bind_balance_click(self, lbl: ttk.Label, provider: str) -> None:
        lbl.bind("<Button-1>", lambda _e, p=provider: self._refresh_single_balance(p))
        lbl.bind("<Enter>", lambda _e, w=lbl: w.configure(font=("Segoe UI", 8, "bold", "underline")))
        lbl.bind("<Leave>", lambda _e, w=lbl: w.configure(font=("Segoe UI", 8, "bold")))

    def _balance_label_for(self, provider: str) -> ttk.Label | None:
        if provider == "gmail94":
            return getattr(self, "lbl_g94_bal", None)
        if provider == "shopmailmmo":
            return getattr(self, "lbl_smm_bal", None)
        if provider == "otpcodesms":
            return getattr(self, "lbl_cs_bal", None)
        return None

    def _refresh_single_balance(self, provider: str) -> None:
        """Bam truc tiep vao nhan so du -> cap nhat ngay so du hien tai cua nguon do (chay duoc ca khi dang reg)."""
        if self._provider_bal_busy_map.get(provider):
            return
        lbl = self._balance_label_for(provider)
        tag_map = {"gmail94": "GMAIL94", "shopmailmmo": "SHOPMAILMMO", "otpcodesms": "OTPCODESMS"}
        tag = tag_map.get(provider, provider.upper())
        if provider == "gmail94":
            key = (self.var_g94_key.get() or "").strip()
            base = self.cfg.gmail94_api_base
        elif provider == "shopmailmmo":
            key = (self.var_smm_key.get() or "").strip()
            base = self.cfg.shopmailmmo_api_base
        elif provider == "otpcodesms":
            key = (self.var_cs_key.get() or "").strip()
            base = self.cfg.otpcodesms_api_base
        else:
            return
        if not key:
            self._log(f"! [{tag}] Chưa nhập API Key để cập nhật số dư.")
            return
        prev_txt = str(lbl.cget("text")) if lbl is not None else "Dư: --"
        prev_fg = str(lbl.cget("foreground")) if lbl is not None else "#64748b"
        if lbl is not None:
            lbl.configure(text="Đang cập nhật...", foreground="#0369a1")
        self._provider_bal_busy_map[provider] = True
        cs_ver = normalize_version(self.var_cs_ver.get()) if provider == "otpcodesms" else ""
        cs_svc = (self._selected_otpcodesms_service() or "museai") if provider == "otpcodesms" else ""
        smm_svc = (self.cfg.shopmailmmo_service or "otp_gmail_museai") if provider == "shopmailmmo" else ""

        def _worker() -> None:
            try:
                if provider == "gmail94":
                    cli = Gmail94Client(key, base)
                    bal = int(cli.profile().get("money") or 0)
                    pr = self._provider_prices.get("gmail94", 550)
                    try:
                        svcs = cli.list_services()
                        m = next((s for s in svcs if s.slug == "museai"), None)
                        if m and int(m.price or 0) > 0:
                            pr = int(m.price)
                    except Exception:
                        pass
                    bal_s = f"{bal:,}".replace(",", ".") + "đ"
                    cnt = max(0, bal // pr) if pr > 0 else 0

                    def _done_g94() -> None:
                        self._set_provider_balance("gmail94", bal, pr)
                        self._log(f"[GMAIL94] Số dư hiện tại: {bal_s} (~{cnt} mail, {pr:,}đ/mail)")

                    self.root.after(0, _done_g94)
                elif provider == "shopmailmmo":
                    cli = ShopMailMMOClient(key, base)
                    bal = int(cli.me().get("balance") or 0)
                    pr = self._provider_prices.get("shopmailmmo", 500)
                    stock_txt = ""
                    try:
                        st = cli.check_stock(smm_svc)
                        if int(st.get("price") or 0) > 0:
                            pr = int(st["price"])
                        if st.get("stock") is not None:
                            stock_txt = f", kho: {int(st['stock']):,}"
                    except Exception:
                        pass
                    bal_s = f"{bal:,}".replace(",", ".") + "đ"
                    cnt = max(0, bal // pr) if pr > 0 else 0

                    def _done_smm() -> None:
                        self._set_provider_balance("shopmailmmo", bal, pr)
                        self._log(f"[SHOPMAILMMO] Số dư hiện tại: {bal_s} (~{cnt} mail, {pr:,}đ/mail{stock_txt})")

                    self.root.after(0, _done_smm)
                elif provider == "otpcodesms":
                    cli = OtpCodeSmsClient(key, base)
                    bal = int(cli.balance() or 0)
                    svcs = cli.list_services(version=cs_ver)
                    m = next((s for s in svcs if s["service"] == cs_svc), None) or next(
                        (s for s in svcs if "muse" in (s["service"] + " " + s["name"]).lower()), None
                    )
                    pr = int(m["price"]) if (m and int(m.get("price") or 0) > 0) else self._provider_prices.get("otpcodesms", 650)
                    bal_s = f"{bal:,}".replace(",", ".") + "đ"
                    cnt = max(0, bal // pr) if pr > 0 else 0

                    def _done_cs() -> None:
                        if svcs:
                            self._cs_services_by_ver[cs_ver] = svcs
                            self._refresh_cs_services_combo()
                        self._set_provider_balance("otpcodesms", bal, pr)
                        self._log(f"[OTPCODESMS] Số dư hiện tại: {bal_s} (~{cnt} mail, {pr:,}đ/mail)")

                    self.root.after(0, _done_cs)
            except Exception as exc:
                err_s = str(exc)

                def _fail() -> None:
                    if lbl is not None:
                        lbl.configure(text=prev_txt, foreground=prev_fg)
                    self._log(f"! [{tag}] Lỗi cập nhật số dư: {err_s}")

                try:
                    self.root.after(0, _fail)
                except Exception:
                    pass
            finally:
                self._provider_bal_busy_map[provider] = False

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_all_balances(self) -> None:
        if self._provider_bal_busy:
            return
        g94_key = (self.var_g94_key.get() or "").strip()
        smm_key = (self.var_smm_key.get() or "").strip()
        cs_key = (self.var_cs_key.get() or "").strip()
        cs_ver = normalize_version(self.var_cs_ver.get())
        cs_svc = self._selected_otpcodesms_service() or "museai"
        g94_base = self.cfg.gmail94_api_base
        smm_base = self.cfg.shopmailmmo_api_base
        cs_base = self.cfg.otpcodesms_api_base
        if not (g94_key or smm_key or cs_key):
            return
        self._provider_bal_busy = True
        self._last_bal_poll_ts = time.time()

        def _worker() -> None:
            try:
                if g94_key:
                    try:
                        cli = Gmail94Client(g94_key, g94_base)
                        bal = int(cli.profile().get("money") or 0)
                        pr = self._provider_prices.get("gmail94", 550)
                        try:
                            svcs = cli.list_services()
                            m = next((s for s in svcs if s.slug == "museai"), None)
                            if m and int(m.price or 0) > 0:
                                pr = int(m.price)
                        except Exception:
                            pass
                        self.root.after(0, lambda b=bal, p=pr: self._set_provider_balance("gmail94", b, p))
                    except Exception:
                        pass
                if smm_key:
                    try:
                        cli = ShopMailMMOClient(smm_key, smm_base)
                        bal = int(cli.me().get("balance") or 0)
                        pr = self._provider_prices.get("shopmailmmo", 500)
                        try:
                            st = cli.check_stock(self.cfg.shopmailmmo_service or "otp_gmail_museai")
                            if int(st.get("price") or 0) > 0:
                                pr = int(st["price"])
                        except Exception:
                            pass
                        self.root.after(0, lambda b=bal, p=pr: self._set_provider_balance("shopmailmmo", b, p))
                    except Exception:
                        pass
                if cs_key:
                    try:
                        cli = OtpCodeSmsClient(cs_key, cs_base)
                        bal = int(cli.balance() or 0)
                        svcs = cli.list_services(version=cs_ver)
                        m = next((s for s in svcs if s["service"] == cs_svc), None) or next(
                            (s for s in svcs if "muse" in (s["service"] + " " + s["name"]).lower()), None
                        )
                        pr = int(m["price"]) if (m and int(m.get("price") or 0) > 0) else self._provider_prices.get("otpcodesms", 650)

                        def _upd_cs(b=bal, p=pr, v=cs_ver, items=svcs) -> None:
                            if not self._cs_services_by_ver.get(v):
                                self._cs_services_by_ver[v] = items
                                self._refresh_cs_services_combo()
                            self._set_provider_balance("otpcodesms", b, p)

                        self.root.after(0, _upd_cs)
                    except Exception:
                        pass
            finally:
                self._provider_bal_busy = False

        threading.Thread(target=_worker, daemon=True).start()

    def _toggle_otpcodesms_key(self) -> None:
        self.ent_cs_key.configure(show="" if self.var_cs_show.get() else "*")

    def _selected_otpcodesms_service(self) -> str:
        raw = (self.var_cs_service.get() or "").strip()
        if " - " in raw:
            return raw.split(" - ", 1)[0].strip()
        return raw

    def _on_cs_ver_change(self) -> None:
        ver = normalize_version(self.var_cs_ver.get())
        if ver in self._cs_services_by_ver:
            self._refresh_cs_services_combo()
        elif (self.var_cs_key.get() or "").strip() and not self.running:
            self._check_otpcodesms()
        else:
            self._refresh_cs_services_combo()

    def _refresh_cs_services_combo(self) -> None:
        ver = normalize_version(self.var_cs_ver.get())
        items = self._cs_services_by_ver.get(ver, [])
        opts: list[str] = []
        for s in items:
            st_val = int(s.get("stock", -1))
            st_txt = f"tồn {st_val:,}" if st_val >= 0 else "không rõ tồn"
            opts.append(f"{s['service']} - {s['name']} ({int(s.get('price') or 0):,}đ | {st_txt})")
        self.cmb_cs_service.configure(values=tuple(opts))
        if not opts:
            return
        cur_code = self._selected_otpcodesms_service()
        match = next((o for o in opts if cur_code and o.startswith(f"{cur_code} - ")), "")
        if match:
            self.var_cs_service.set(match)
        else:
            # Uu tien dich vu muse/meta neu co
            fav = next(
                (o for o in opts if any(k in o.lower() for k in ("muse", "meta"))),
                opts[0],
            )
            self.var_cs_service.set(fav)

    def _on_cs_auto_refill_toggle(self) -> None:
        if self.var_cs_auto_refill.get():
            self.var_loop_gmails.set(True)
            self.var_g94_auto_refill.set(False)
            self.var_smm_auto_refill.set(False)
        self._sync_live_auto_refill()

    def _check_otpcodesms(self) -> None:
        if self.running:
            return
        cfg = self._collect()
        save_config(cfg)
        if not cfg.otpcodesms_api_key:
            messagebox.showerror(APP_TITLE, "Chưa nhập OtpCodeSMS API Key.")
            return
        ver = normalize_version(cfg.otpcodesms_version)
        self.btn_cs_check.configure(state="disabled")
        self._log(f"[OTPCODESMS] Đang kiểm tra số dư & danh sách dịch vụ Gmail {ver.upper()}...")

        def _worker() -> None:
            try:
                cli = OtpCodeSmsClient(cfg.otpcodesms_api_key, cfg.otpcodesms_api_base)
                bal = cli.balance()
                services = cli.list_services(version=ver)
                favs = [
                    s for s in services
                    if any(k in (s["service"] + " " + s["name"]).lower() for k in ("muse", "meta", "facebook", "fb"))
                ]
                self._log_threadsafe(
                    f"[OTPCODESMS] Số dư: {bal:,}đ | Kênh {ver.upper()}: {len(services)} dịch vụ Gmail "
                    f"(khớp muse/meta/fb: {len(favs)})"
                )
                preview = favs if favs else services[:15]
                for s in preview[:20]:
                    st_val = int(s.get("stock", -1))
                    st_txt = f"tồn {st_val:,}" if st_val >= 0 else "không rõ tồn"
                    tm_val = int(s.get("timeout_minutes") or 0)
                    tm_txt = f", {tm_val}p" if tm_val > 0 else ""
                    self._log_threadsafe(
                        f"  * {s['service']} | {s['name']} | {s['price']:,}đ | {st_txt}{tm_txt}"
                    )

                def _upd() -> None:
                    self._cs_services_by_ver[ver] = services
                    self._refresh_cs_services_combo()
                    sel_code = self._selected_otpcodesms_service()
                    m_svc = next((s for s in services if s["service"] == sel_code), None)
                    pr = int(m_svc["price"]) if (m_svc and int(m_svc.get("price") or 0) > 0) else 0
                    self._set_provider_balance("otpcodesms", bal, pr)
                    self._on_otp_mode_change()

                self.root.after(0, _upd)
            except (OtpCodeSmsFatalError, OtpCodeSmsError, Exception) as exc:
                self._log_threadsafe(f"[OTPCODESMS] ! {exc}")
                self.root.after(0, self._on_otp_mode_change)

        threading.Thread(target=_worker, daemon=True).start()

    def _rent_otpcodesms(self) -> None:
        if self.running:
            return
        cfg = self._collect()
        save_config(cfg)
        if not cfg.otpcodesms_api_key:
            messagebox.showerror(APP_TITLE, "Chưa nhập OtpCodeSMS API Key.")
            return
        ver = normalize_version(cfg.otpcodesms_version)
        svc = (cfg.otpcodesms_service or "").strip()
        if not svc:
            messagebox.showerror(
                APP_TITLE,
                f"Chưa chọn/nhập mã dịch vụ OtpCodeSMS Gmail {ver.upper()}.\n"
                "Hãy bấm 'Check dư / DV' rồi chọn dịch vụ (hoặc nhập tay vào ô DV).",
            )
            return
        qty = max(1, min(self._int(self.var_cs_qty.get(), 1), 50))
        dom = (cfg.otpcodesms_domain or "gmail.com").strip().lower() or "gmail.com"
        self.btn_cs_rent.configure(state="disabled")
        self.btn_cs_check.configure(state="disabled")
        self._log(f"[OTPCODESMS] Đang thuê {qty} Gmail kênh {ver.upper()} (dv={svc})...")

        def _worker() -> None:
            try:
                cli = OtpCodeSmsClient(cfg.otpcodesms_api_key, cfg.otpcodesms_api_base)
                orders, meta = cli.rent(service=svc, version=ver, domain=dom, count=qty)
                if not orders:
                    raise OtpCodeSmsError("OtpCodeSMS không trả về tài khoản nào.")
                added = append_otpcodesms_accounts(cfg.abs(cfg.otpcodesms_gmail_file), orders)
                bal_txt = ""
                bal_val = None
                try:
                    bal_val = int(cli.balance())
                    bal_txt = f" | còn dư {bal_val:,}đ"
                except Exception:
                    pass
                part_txt = f" | giao thiếu: {meta['partial_error']}" if meta.get("partial_error") else ""
                new_addrs = [o.email for o in orders]
                self._log_threadsafe(
                    f"[OTPCODESMS] Đã thuê {len(orders)}/{qty} Gmail ({ver.upper()}, tổng {meta['total_vnd']:,}đ, {added} mới{bal_txt}{part_txt}): "
                    + ", ".join(new_addrs[:5])
                    + (" ..." if len(new_addrs) > 5 else "")
                )

                def _refresh() -> None:
                    if bal_val is not None:
                        self._set_provider_balance("otpcodesms", bal_val)
                    self._load_gmail_list(saved_selection=new_addrs, sync_accounts=False)
                    self.var_otp_mode.set("auto")
                    save_config(self._collect())
                    self._on_otp_mode_change()

                self.root.after(0, _refresh)
            except (OtpCodeSmsFatalError, OtpCodeSmsError, Exception) as exc:
                self._log_threadsafe(f"[OTPCODESMS] ! {exc}")
                self.root.after(0, self._on_otp_mode_change)

        threading.Thread(target=_worker, daemon=True).start()

    def _check_shopmailmmo(self) -> None:
        if self.running:
            return
        cfg = self._collect()
        save_config(cfg)
        if not cfg.shopmailmmo_api_key:
            messagebox.showerror(APP_TITLE, "Chưa nhập ShopMailMMO API Key.")
            return
        self.btn_smm_check.configure(state="disabled")

        def _worker() -> None:
            try:
                cli = ShopMailMMOClient(cfg.shopmailmmo_api_key, cfg.shopmailmmo_api_base)
                me = cli.me()
                svc = (cfg.shopmailmmo_service or "otp_gmail_museai").strip().lower() or "otp_gmail_museai"
                st = cli.check_stock(svc)
                self._log_threadsafe(
                    f"[SHOPMAILMMO] TK: {me.get('email') or me.get('id') or 'OK'} | "
                    f"Số dư: {me['balance']:,}đ | {st['service']}: {st['price']:,}đ/mail | tồn kho: {st['stock']:,}"
                )
                self.root.after(0, lambda b=int(me["balance"]), p=int(st["price"]): self._set_provider_balance("shopmailmmo", b, p))
            except (ShopMailMMOFatalError, ShopMailMMOError, Exception) as exc:
                self._log_threadsafe(f"[SHOPMAILMMO] ! {exc}")
            finally:
                self.root.after(0, self._on_otp_mode_change)

        threading.Thread(target=_worker, daemon=True).start()

    def _rent_shopmailmmo(self) -> None:
        if self.running:
            return
        cfg = self._collect()
        save_config(cfg)
        if not cfg.shopmailmmo_api_key:
            messagebox.showerror(APP_TITLE, "Chưa nhập ShopMailMMO API Key.")
            return
        qty = max(1, min(self._int(self.var_smm_qty.get(), 1), 50))
        svc = (cfg.shopmailmmo_service or "otp_gmail_museai").strip().lower() or "otp_gmail_museai"
        self.btn_smm_rent.configure(state="disabled")
        self.btn_smm_check.configure(state="disabled")
        self._log(f"[SHOPMAILMMO] Đang thuê {qty} Gmail dịch vụ {svc} (500đ/mail)...")

        def _worker() -> None:
            try:
                cli = ShopMailMMOClient(cfg.shopmailmmo_api_key, cfg.shopmailmmo_api_base)
                orders, meta = cli.create_orders(service=svc, quantity=qty)
                if not orders:
                    raise ShopMailMMOError("ShopMailMMO không trả về tài khoản nào.")
                added = append_shopmailmmo_accounts(cfg.abs(cfg.shopmailmmo_gmail_file), orders)
                bal_txt = ""
                bal_val = None
                try:
                    bal_val = int(cli.balance())
                    bal_txt = f" | còn dư {bal_val:,}đ"
                except Exception:
                    pass
                new_addrs = [o.email for o in orders]
                self._log_threadsafe(
                    f"[SHOPMAILMMO] Đã thuê {len(orders)}/{qty} Gmail (tổng {meta['total_vnd']:,}đ, {added} mới{bal_txt}): "
                    + ", ".join(new_addrs[:5])
                    + (" ..." if len(new_addrs) > 5 else "")
                )

                def _refresh() -> None:
                    if bal_val is not None:
                        self._set_provider_balance("shopmailmmo", bal_val)
                    self._load_gmail_list(saved_selection=new_addrs, sync_accounts=False)
                    self.var_otp_mode.set("auto")
                    save_config(self._collect())
                    self._on_otp_mode_change()

                self.root.after(0, _refresh)
            except (ShopMailMMOFatalError, ShopMailMMOError, Exception) as exc:
                self._log_threadsafe(f"[SHOPMAILMMO] ! {exc}")
                self.root.after(0, self._on_otp_mode_change)

        threading.Thread(target=_worker, daemon=True).start()

    def _check_gmail94(self) -> None:
        if self.running:
            return
        cfg = self._collect()
        save_config(cfg)
        if not cfg.gmail94_api_key:
            messagebox.showerror(APP_TITLE, "Chưa nhập Gmail94 API Key.")
            return
        self.btn_g94_check.configure(state="disabled")

        def _worker() -> None:
            try:
                cli = Gmail94Client(cfg.gmail94_api_key, cfg.gmail94_api_base)
                prof = cli.profile()
                svcs = cli.list_services()
                muse = next((s for s in svcs if s.slug == "museai"), None)
                price_txt = f" | MUSE.AI ({muse.slug}): {muse.price:,}đ/mail" if muse else ""
                self._log_threadsafe(
                    f"[GMAIL94] TK: {prof.get('name') or prof.get('email') or 'OK'} | "
                    f"Số dư: {prof['money']:,}đ{price_txt}"
                )
                g94_p = int(muse.price) if muse else 0
                self.root.after(0, lambda b=int(prof["money"]), p=g94_p: self._set_provider_balance("gmail94", b, p))
            except Exception as exc:
                self._log_threadsafe(f"[GMAIL94] ! {exc}")
            finally:
                self.root.after(0, lambda: self.btn_g94_check.configure(state="normal"))

        threading.Thread(target=_worker, daemon=True).start()

    def _rent_gmail94(self) -> None:
        if self.running:
            return
        cfg = self._collect()
        save_config(cfg)
        if not cfg.gmail94_api_key:
            messagebox.showerror(APP_TITLE, "Chưa nhập Gmail94 API Key.")
            return
        qty = max(1, min(self._int(self.var_g94_qty.get(), 1), 50))
        svc = (cfg.gmail94_service or "museai").strip().lower() or "museai"
        g94_price = int(self._provider_prices.get("gmail94", 550) or 550)
        self.btn_g94_rent.configure(state="disabled")
        self.btn_g94_check.configure(state="disabled")
        self._log(f"[GMAIL94] Đang thuê {qty} Gmail dịch vụ {svc} ({g94_price:,}đ/mail)...")

        def _worker() -> None:
            try:
                cli = Gmail94Client(cfg.gmail94_api_key, cfg.gmail94_api_base)
                orders, meta = cli.create_orders(service=svc, quantity=qty)
                if not orders:
                    raise Gmail94Error("Gmail94 không trả về tài khoản nào.")
                added = append_gmail94_accounts(cfg.abs(cfg.gmail94_gmail_file), orders)
                bal_txt = ""
                bal_val = None
                try:
                    bal_val = int(cli.balance())
                    bal_txt = f" | còn dư {bal_val:,}đ"
                except Exception:
                    pass
                new_addrs = [o.email for o in orders]
                self._log_threadsafe(
                    f"[GMAIL94] Đã thuê {len(orders)}/{qty} Gmail ({added} mới){bal_txt}: "
                    + ", ".join(new_addrs[:5])
                    + (" ..." if len(new_addrs) > 5 else "")
                )

                def _refresh() -> None:
                    if bal_val is not None:
                        self._set_provider_balance("gmail94", bal_val)
                    self._load_gmail_list(saved_selection=new_addrs, sync_accounts=False)
                    self.var_otp_mode.set("auto")
                    save_config(self._collect())

                self.root.after(0, _refresh)
            except Exception as exc:
                self._log_threadsafe(f"[GMAIL94] ! {exc}")
            finally:
                def _enable() -> None:
                    self.btn_g94_rent.configure(state="normal")
                    self.btn_g94_check.configure(state="normal")

                self.root.after(0, _enable)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_otp_mode_change(self) -> None:
        state = "disabled" if self.running else "normal"
        self.btn_g94_check.configure(state=state)
        self.btn_g94_rent.configure(state=state)
        self.btn_smm_check.configure(state=state)
        self.btn_smm_rent.configure(state=state)
        self.btn_cs_check.configure(state=state)
        self.btn_cs_rent.configure(state=state)

    @staticmethod
    def _int(value: str, default: int) -> int:
        try:
            return int(str(value).strip())
        except Exception:
            return default

    def _pick_gmail(self) -> None:
        path = filedialog.askopenfilename(title="Chọn file gmail", initialdir=BASE_DIR, filetypes=[("Text", "*.txt"), ("All", "*.*")])
        if path:
            self.var_gmail.set(path)
            self._load_gmail_list(preserve_selection=False, sync_accounts=True)

    def _pick_json(self) -> None:
        path = filedialog.askopenfilename(title="Chọn service account JSON", initialdir=BASE_DIR, filetypes=[("JSON", "*.json"), ("All", "*.*")])
        if path:
            self.var_sheet_json.set(path)

    def _pick_vpn_dir(self) -> None:
        path = filedialog.askdirectory(title="Chọn thư mục chứa file WireGuard .conf ProtonVPN", initialdir=BASE_DIR)
        if path:
            self.var_wg_dir.set(path)
            self._load_vpn_server_list(preserve_selection=False)

    def _get_selected_ovpn_files(self) -> list[str]:
        return [name for name, var in self.vpn_file_vars if var.get()]

    def _short_ovpn_label(self, filename: str) -> str:
        stem = os.path.splitext(filename)[0]
        head = stem.split(".")[0].strip()
        return (head.upper() if len(head) <= 8 else stem[:10])

    def _load_vpn_server_list(
        self,
        preserve_selection: bool = False,
        saved_selection: list[str] | None = None,
    ) -> None:
        had_prev = bool(self.vpn_file_vars)
        prev_sel = set(self._get_selected_ovpn_files()) if preserve_selection else set()
        for child in self.ovpn_checks_frame.winfo_children():
            child.destroy()
        self.vpn_file_vars.clear()

        raw_dir = self.var_wg_dir.get().strip() or "wg"
        resolved = raw_dir if os.path.isabs(raw_dir) else os.path.join(BASE_DIR, raw_dir)
        files = list_wg_files(resolved)
        names = [os.path.basename(f).lower() for f in files]

        saved_set = {s.strip().lower() for s in (saved_selection or []) if s.strip()}
        if preserve_selection and had_prev:
            target = prev_sel
        elif saved_set and any(n in saved_set for n in names):
            target = saved_set
        else:
            target = set(names)

        if not names:
            ttk.Label(self.ovpn_checks_frame, text="(bỏ file .conf ProtonVPN vào thư mục wg/)", foreground="#888").pack(side="left")
        else:
            ordered_names = sorted(names, key=lambda n: (0 if n in target else 1, n))
            for name in ordered_names[:12]:
                var = tk.BooleanVar(value=(name in target))
                ttk.Checkbutton(
                    self.ovpn_checks_frame,
                    text=self._short_ovpn_label(name),
                    variable=var,
                    command=self._refresh_vpn_info,
                ).pack(side="left", padx=(0, 4))
                self.vpn_file_vars.append((name, var))
            if len(ordered_names) > 12:
                for name in ordered_names[12:]:
                    self.vpn_file_vars.append((name, tk.BooleanVar(value=(name in target))))
                ttk.Label(self.ovpn_checks_frame, text=f"+{len(ordered_names) - 12}", foreground="#0f766e").pack(side="left")

        self._refresh_vpn_info()

    def _select_all_ovpn(self) -> None:
        for _, var in self.vpn_file_vars:
            var.set(True)
        self._refresh_vpn_info()

    def _select_good_ips(self) -> None:
        """Doc cot G (IP) tu Google Sheet / CSV va chi tich chon cac server WireGuard da reg thanh cong."""
        if self.running:
            return
        cfg = self._collect()
        raw_dir = self.var_wg_dir.get().strip() or "wg"
        resolved = raw_dir if os.path.isabs(raw_dir) else os.path.join(BASE_DIR, raw_dir)
        files = list_wg_files(resolved)
        if not files:
            messagebox.showwarning(APP_TITLE, f"Chưa thấy file WireGuard nào trong thư mục:\n{resolved}")
            return
        self.btn_vpn_good.configure(state="disabled", text="Đọc...")
        self._log("[IP NGON] Đang đọc danh sách IP thành công từ cột G Google Sheet...")

        def _worker() -> None:
            try:
                good = read_good_ips(cfg)
                matched, labels = match_good_vpn_files(files, good)

                def _apply() -> None:
                    self.btn_vpn_good.configure(state="normal", text="IP ngon")
                    src_txt = good.get("source") or "Sheet/CSV"
                    ok_rows = int(good.get("ok_rows") or 0)
                    if ok_rows == 0:
                        err = good.get("error") or "cột G chưa có dòng IP thành công nào"
                        self._log(f"[IP NGON] Không tìm thấy IP thành công ({err}).")
                        messagebox.showwarning(APP_TITLE, f"Chưa đọc được IP thành công ở cột G:\n{err}")
                        return
                    if not matched:
                        found_names = ", ".join(sorted((good.get("file_counts") or {}).keys())) or "(chỉ có IP thô)"
                        self._log(
                            f"[IP NGON] Đọc {ok_rows} dòng từ {src_txt} nhưng không có file WireGuard (.conf) nào khớp trong {resolved} (cột G có: {found_names})."
                        )
                        messagebox.showwarning(
                            APP_TITLE,
                            f"Đã đọc {ok_rows} dòng OK từ {src_txt}, nhưng không khớp file WireGuard (.conf) nào trong:\n{resolved}\n\nCột G đang có: {found_names}",
                        )
                        return
                    self.cfg.wg_selected_files = list(matched)
                    self._load_vpn_server_list(preserve_selection=False, saved_selection=matched)
                    updated_cfg = self._collect()
                    save_config(updated_cfg)
                    self._log(
                        f"[IP NGON] Đọc {ok_rows} dòng OK từ {src_txt} -> đã chọn {len(matched)}/{len(files)} server: "
                        + ", ".join(labels)
                    )

                self.root.after(0, _apply)
            except Exception as exc:
                def _err() -> None:
                    self.btn_vpn_good.configure(state="normal", text="IP ngon")
                    self._log(f"[IP NGON] Lỗi đọc cột G: {exc}")

                self.root.after(0, _err)

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_vpn_info(self) -> None:
        raw_dir = self.var_wg_dir.get().strip() or "wg"
        resolved = raw_dir if os.path.isabs(raw_dir) else os.path.join(BASE_DIR, raw_dir)
        total = len(list_wg_files(resolved))
        sel_names = self._get_selected_ovpn_files()
        sel = len(sel_names)
        acc_groups = sorted({vpn_account_group(n) for n in sel_names}) if sel_names else ["acc1"]
        eff_cap = min(WireGuardPool.MAX_TUNNELS_PER_ACCOUNT * max(1, len(acc_groups)), WireGuardPool.MAX_CONCURRENT_TUNNELS)
        wp_ok = bool(find_wireproxy(self.cfg.wireproxy_exe))
        mb_txt = f"chung máy {eff_cap}/{vpn_budget.MACHINE_MAX_VPNS} VPN"
        try:
            bs = vpn_budget.get_snapshot()
            if bs.get("total_live", 0) > 0:
                mb_txt = f"máy {bs['total_live']}/{bs['max_vpns']} VPN (còn {bs['free_machine_slots']})"
        except Exception:
            pass
        parts = [
            f"{sel}/{total} .conf",
            f"{len(acc_groups)} acc ({mb_txt})",
            "wireproxy OK" if wp_ok else "Thiếu wireproxy.exe",
            "Không đổi IP máy",
        ]
        color = "#0f766e" if (sel > 0 and wp_ok) else ("#b45309" if self.var_wg_enabled.get() else "#666")
        self.lbl_vpn_info.configure(text=" | ".join(parts), foreground=color)

    def _refresh_proxy_count(self) -> None:
        raw = self.txt_proxy.get("1.0", "end")
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        n = len(lines)
        self.lbl_proxy_count.configure(text="" if n == 0 else f"({n} proxy)")

    def _load_and_filter_proxy_file(self) -> None:
        """Chon file .txt danh sach proxy -> quet song song chi giu cac proxy HTTP song -> nap vao o Proxy."""
        if self.running:
            return
        path = filedialog.askopenfilename(
            title="Chọn file danh sách Proxy (.txt)",
            initialdir=BASE_DIR,
            filetypes=[("Text files", "*.txt"), ("All", "*.*")],
        )
        if not path:
            return
        try:
            raw_lines = [
                ln.strip()
                for ln in open(path, "r", encoding="utf-8", errors="ignore")
                if ln.strip() and not ln.strip().startswith("#")
            ]
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"Không đọc được file proxy:\n{exc}")
            return
        if not raw_lines:
            messagebox.showwarning(APP_TITLE, "File không có dòng proxy nào.")
            return
        self.btn_proxy_filter.configure(state="disabled", text="Đang lọc...")
        self._log(f"[PROXY] Đang quét sống {len(raw_lines)} proxy từ {os.path.basename(path)}...")

        def _check_one(raw: str) -> tuple[str, str]:
            px = parse_proxy(raw)
            if px is None:
                return "", ""
            _, hostport = px.server.split("://", 1)
            auth = f"{px.username}:{px.password}@" if px.username else ""
            url = f"http://{auth}{hostport}"
            try:
                r = requests.get("https://api.ipify.org?format=text", proxies={"http": url, "https": url}, timeout=7)
                if r.ok and r.text.strip():
                    return raw, r.text.strip()
            except Exception:
                pass
            return "", ""

        def _worker() -> None:
            alive: list[str] = []
            seen_ip: set[str] = set()
            t0 = time.time()
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=25) as ex:
                    for raw, ip in ex.map(_check_one, raw_lines):
                        if raw:
                            alive.append(raw)
                            seen_ip.add(ip)
            except Exception as exc:
                self._log_threadsafe(f"[PROXY] Lỗi quét: {exc}")

            dt = time.time() - t0

            def _apply() -> None:
                self.btn_proxy_filter.configure(state="normal", text="Nạp & lọc file")
                if not alive:
                    self._log(f"[PROXY] 0/{len(raw_lines)} proxy sống (quét xong trong {dt:.1f}s).")
                    messagebox.showwarning(APP_TITLE, f"Không tìm thấy proxy sống nào trong {len(raw_lines)} dòng.")
                    return
                self.txt_proxy.delete("1.0", "end")
                self.txt_proxy.insert("1.0", "\n".join(alive))
                self._refresh_proxy_count()
                cfg = self._collect()
                save_config(cfg)
                self._log(
                    f"[PROXY] Quét xong {len(raw_lines)} dòng trong {dt:.1f}s -> nạp {len(alive)} proxy sống "
                    f"({len(seen_ip)} IP riêng) vào ô Proxy. (Nhớ bỏ tích 'Bật ProtonVPN' nếu muốn chạy bằng proxy này.)"
                )

            self.root.after(0, _apply)

        threading.Thread(target=_worker, daemon=True).start()

    def _open_folder(self) -> None:
        try:
            subprocess.Popen(["explorer", BASE_DIR])
        except Exception as exc:
            self._log(f"! không mở được thư mục: {exc}")

    def _export_old_states(self) -> None:
        cfg = self._collect()
        states_dir = os.path.join(cfg.abs(cfg.logs_dir), "states")
        json_path = cfg.abs(cfg.noise_accounts_json)
        txt_path = cfg.abs(cfg.noise_cookies_txt)

        def _worker() -> None:
            try:
                count = export_existing_states(
                    states_dir=states_dir,
                    json_path=json_path,
                    txt_path=txt_path,
                    warmup_vm=False,
                    log=self._log_threadsafe,
                )
                if count == 0:
                    self._log_threadsafe("[NOISE EXPORT] Không tìm thấy file state nào có hatch_sess trong logs/states.")
            except Exception as exc:
                self._log_threadsafe(f"[NOISE EXPORT] Lỗi: {exc}")

        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------ actions
    def _save(self) -> None:
        cfg = self._collect()
        save_config(cfg)
        self._refresh_vpn_info()
        self._log(f"Đã lưu cấu hình: {CONFIG_PATH}")

    def _settings_log(self, message: str, level: str = "") -> None:
        stamped = self._stamp_log(message)
        self._log_threadsafe(stamped)

        def _append() -> None:
            if not hasattr(self, "txt_settings_log"):
                return
            tag = ()
            if level == "ok":
                tag = ("ok",)
            elif level == "err":
                tag = ("err",)
            self.txt_settings_log.insert("end", stamped + "\n", tag)
            self.txt_settings_log.see("end")

        self.root.after(0, _append)

    def _test_vpn(self) -> None:
        if self.running:
            return
        cfg = self._collect()
        save_config(cfg)
        self._refresh_vpn_info()
        self.btn_vpn_test.configure(state="disabled")
        self._settings_log("[TEST WG] Đang kiểm tra kết nối IP WireGuard...")

        def _worker() -> None:
            pool: WireGuardPool | None = None
            try:
                pool = WireGuardPool(
                    wg_source=cfg.abs(cfg.wg_dir),
                    wireproxy_exe=cfg.abs(cfg.wireproxy_exe) if cfg.wireproxy_exe else "",
                    timeout=max(15.0, float(cfg.vpn_timeout_seconds or 20)),
                    shuffle=cfg.wg_shuffle,
                    selected_files=cfg.wg_selected_files,
                    log=self._log_threadsafe,
                )
                pool.validate()
                tunnel = pool.acquire(max_tries=1)
                try:
                    self._settings_log(
                        f"[TEST WG] Thành công: {tunnel.name} -> Exit IP {tunnel.exit_ip} "
                        f"(proxy nội bộ {tunnel.proxy_url}, máy thật giữ nguyên IP!)",
                        level="ok",
                    )
                finally:
                    pool.release(tunnel)
            except WGError as exc:
                self._settings_log(f"[TEST WG] Lỗi: {exc}", level="err")
            except Exception as exc:
                self._settings_log(f"[TEST WG] Lỗi: {exc}", level="err")
            finally:
                if pool is not None:
                    try:
                        pool.close_all()
                    except Exception:
                        pass
                self.root.after(0, lambda: self.btn_vpn_test.configure(state="normal"))

        threading.Thread(target=_worker, daemon=True).start()

    def _start(self) -> None:
        if self.running:
            return
        cfg = self._collect()
        save_config(cfg)
        self._refresh_vpn_info()
        if cfg.otpcodesms_auto_refill:
            if not (cfg.otpcodesms_api_key or "").strip():
                messagebox.showerror(APP_TITLE, "Đang bật 'Tự bù CodeSMS' nhưng chưa nhập OtpCodeSMS API Key.")
                return
            if not (cfg.otpcodesms_service or "").strip():
                messagebox.showerror(APP_TITLE, "Đang bật 'Tự bù CodeSMS' nhưng chưa chọn/nhập mã dịch vụ (ô DV).")
                return
            if not cfg.loop_gmails:
                cfg.loop_gmails = True
                self.var_loop_gmails.set(True)
                save_config(cfg)
        if cfg.shopmailmmo_auto_refill:
            if not (cfg.shopmailmmo_api_key or "").strip():
                messagebox.showerror(APP_TITLE, "Đang bật 'Tự thuê bù ShopMailMMO' nhưng chưa nhập ShopMailMMO API Key.")
                return
            if not cfg.loop_gmails:
                cfg.loop_gmails = True
                self.var_loop_gmails.set(True)
                save_config(cfg)
        if cfg.gmail94_auto_refill:
            if not (cfg.gmail94_api_key or "").strip():
                messagebox.showerror(APP_TITLE, "Đang bật 'Tự thuê bù Gmail94' nhưng chưa nhập Gmail94 API Key.")
                return
            if not cfg.loop_gmails:
                cfg.loop_gmails = True
                self.var_loop_gmails.set(True)
                save_config(cfg)
        selected = self._get_selected_gmails()
        has_auto_refill = (
            cfg.loop_gmails
            and (
                (cfg.otpcodesms_auto_refill and bool((cfg.otpcodesms_api_key or "").strip()) and bool((cfg.otpcodesms_service or "").strip()))
                or (cfg.shopmailmmo_auto_refill and bool((cfg.shopmailmmo_api_key or "").strip()))
                or (cfg.gmail94_auto_refill and bool((cfg.gmail94_api_key or "").strip()))
            )
        )
        if not selected and not has_auto_refill:
            if (
                not os.path.isfile(cfg.abs(cfg.gmail_file))
                and not os.path.isfile(cfg.abs(cfg.otpcodesms_gmail_file))
                and not os.path.isfile(cfg.abs(cfg.shopmailmmo_gmail_file))
                and not os.path.isfile(cfg.abs(cfg.gmail94_gmail_file))
            ):
                messagebox.showerror(APP_TITLE, f"Không thấy file gmail:\n{cfg.abs(cfg.gmail_file)}")
                return
            messagebox.showerror(APP_TITLE, "Chưa tích chọn Gmail nào trong danh sách.")
            return
        needed_modes = set()
        for addr in selected:
            if cfg.gmail_otp_mode == "auto":
                src = self.gmail_sources.get(addr, "direct")
                if src in ("otpcodesms", "shopmailmmo", "gmail94"):
                    needed_modes.add(src)
                else:
                    needed_modes.add("direct")
            else:
                needed_modes.add(cfg.gmail_otp_mode)
        if "otpcodesms" in needed_modes:
            cs_map = read_otpcodesms_accounts(cfg)
            if not (cfg.otpcodesms_api_key or "").strip():
                messagebox.showerror(APP_TITLE, "Có email OtpCodeSMS nhưng chưa nhập OtpCodeSMS API Key.")
                return
            missing_cs = [
                a for a in selected
                if (cfg.gmail_otp_mode == "otpcodesms" or self.gmail_sources.get(a) == "otpcodesms")
                and a not in cs_map
            ]
            if missing_cs:
                messagebox.showerror(
                    APP_TITLE,
                    f"Không thấy request_id OtpCodeSMS cho {missing_cs[0]}. Hãy bấm 'Thuê CodeSMS' hoặc bật 'Tự bù CodeSMS'.",
                )
                return
        if "shopmailmmo" in needed_modes:
            smm_map = read_shopmailmmo_accounts(cfg)
            missing_smm = [
                a for a in selected
                if (cfg.gmail_otp_mode == "shopmailmmo" or self.gmail_sources.get(a) == "shopmailmmo")
                and a not in smm_map
            ]
            if missing_smm:
                messagebox.showerror(
                    APP_TITLE,
                    f"Không thấy order_id ShopMailMMO cho {missing_smm[0]}. Hãy bấm 'Thuê ShopMMO' hoặc bật 'Tự thuê bù ShopMailMMO'.",
                )
                return
        if "gmail94" in needed_modes:
            g94_map = read_gmail94_accounts(cfg)
            if not (cfg.gmail94_api_key or "").strip():
                messagebox.showerror(APP_TITLE, "Có email Gmail94 nhưng chưa nhập Gmail94 API Key.")
                return
            missing_g94 = [
                a for a in selected
                if (cfg.gmail_otp_mode == "gmail94" or self.gmail_sources.get(a) == "gmail94")
                and a not in g94_map
            ]
            if missing_g94:
                messagebox.showerror(
                    APP_TITLE,
                    f"Không thấy order_id Gmail94 cho {missing_g94[0]}. Hãy bấm 'Thuê Gmail94' hoặc bật 'Tự thuê bù Gmail94'.",
                )
                return
        if cfg.wg_enabled:
            if not cfg.wg_selected_files:
                messagebox.showerror(
                    APP_TITLE,
                    "Chưa tích chọn file WireGuard .conf nào trong khung ProtonVPN.\n"
                    "Hãy tải các file WireGuard (.conf) từ ProtonVPN bỏ vào thư mục wg/ rồi bấm 'Tải lại'.",
                )
                return
            try:
                WireGuardPool(
                    wg_source=cfg.abs(cfg.wg_dir),
                    wireproxy_exe=cfg.abs(cfg.wireproxy_exe) if cfg.wireproxy_exe else "",
                    selected_files=cfg.wg_selected_files,
                ).validate()
            except WGError as exc:
                messagebox.showerror(APP_TITLE, f"Lỗi cấu hình ProtonVPN WireGuard (.conf):\n{exc}")
                return
        self.running = True
        self._last_refill_seen_len = 0
        self.stop_event.clear()
        self.force_stop_event.clear()
        os.makedirs(os.path.join(BASE_DIR, "logs"), exist_ok=True)
        self.log_file = os.path.join(BASE_DIR, "logs", time.strftime("run_%Y%m%d_%H%M%S.log"))
        with open(self.log_file, "w", encoding="utf-8") as fh:
            fh.write(f"# Reg Muse Acc - {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(text="DỪNG", state="normal")
        self.btn_vpn_test.configure(state="disabled")
        self.btn_vpn_good.configure(state="disabled")
        self.btn_proxy_filter.configure(state="disabled")
        self.btn_g94_check.configure(state="disabled")
        self.btn_g94_rent.configure(state="disabled")
        self.btn_smm_check.configure(state="disabled")
        self.btn_smm_rent.configure(state="disabled")
        self.btn_cs_check.configure(state="disabled")
        self.btn_cs_rent.configure(state="disabled")
        self.lbl_status.configure(text="Đang chạy...", foreground="#0f766e")
        self.lbl_session_ok.configure(text=f"Thành công phiên: 0/{int(cfg.accounts)} | Lỗi: 0", foreground="#0f766e")
        self.lbl_session_rate.configure(text="Tốc độ (5p): 0.00 acc/phút", foreground="#64748b")
        self._log("=" * 70)
        self.runner = Runner(
            cfg,
            self._log_threadsafe,
            self.stop_event,
            selected_emails=selected,
            email_sources=dict(self.gmail_sources),
            force_stop_event=self.force_stop_event,
        )
        self.worker = threading.Thread(target=self._run_worker, daemon=True)
        self.worker.start()

    def _run_worker(self) -> None:
        try:
            assert self.runner is not None
            stats = self.runner.run()
            self.log_queue.put(f"KẾT QUẢ: {stats['ok']} thành công, {stats['fail']} lỗi / {stats['total']} tài khoản")
        except Exception as exc:
            self.log_queue.put(f"! Lỗi hệ thống: {exc}")
        finally:
            self.root.after(0, self._finish)

    def _finish(self) -> None:
        self.running = False
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(text="DỪNG", state="disabled")
        self.btn_vpn_test.configure(state="normal")
        self.btn_vpn_good.configure(state="normal")
        self.btn_proxy_filter.configure(state="normal")
        self._on_otp_mode_change()
        self._load_gmail_list(preserve_selection=True, sync_accounts=False)
        self._refresh_session_stats()
        self.lbl_status.configure(text="Đã dừng", foreground="#555")

    def _stop(self) -> None:
        if not self.running:
            return
        if not self.stop_event.is_set():
            self.stop_event.set()
            self.btn_stop.configure(text="DỪNG NGAY (x2)", state="normal")
            self.lbl_status.configure(
                text="Đang chờ xong các luồng hiện tại... (bấm DỪNG lần nữa để dừng ngay)",
                foreground="#b45309",
            )
            self._log(
                "Yêu cầu dừng (lần 1): đang chờ các lệnh hiện tại hoàn tất rồi mới dừng. "
                "Bấm nút DỪNG thêm lần nữa để dừng ngay lập tức."
            )
            return
        if not self.force_stop_event.is_set():
            self.force_stop_event.set()
            self.btn_stop.configure(text="ĐANG DỪNG NGAY...", state="disabled")
            self.lbl_status.configure(text="Đang dừng ngay lập tức...", foreground="#b91c1c")
            self._log("Yêu cầu DỪNG NGAY (lần 2): đang ngắt lập tức trình duyệt và tunnel VPN đang chạy...")
            runner = self.runner
            if runner is not None:
                threading.Thread(target=runner.request_force_stop, daemon=True).start()

    def _test_hub(self) -> None:
        cfg = self._collect()
        base = (cfg.hub_url or "https://hub.aptm.io.vn").strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            base = "https://" + base
        key = (cfg.hub_api_key or "").strip()
        self.btn_hub_test.configure(state="disabled")
        self.lbl_hub_status.configure(text=f"Đang kiểm tra kết nối {base} ...", foreground="#0369a1")
        self._settings_log(f"[HUB] Đang kiểm tra kết nối {base} ...")

        def _work() -> None:
            try:
                headers = {}
                if key:
                    headers["Authorization"] = f"Bearer {key}"
                    headers["X-Hub-Key"] = key
                r = requests.get(f"{base}/api/hub/status", headers=headers, timeout=10)
                if r.status_code == 200:
                    d = r.json()
                    alive = d.get("alive_accounts", "?")
                    total = d.get("total_accounts", "?")
                    avail = d.get("available_slots", "?")
                    msg = f"[HUB] KẾT NỐI OK ({base}) — Tổng: {total} TK | Sống: {alive} | Slot rảnh: {avail}"
                    self._settings_log(msg, level="ok")
                    self.root.after(0, lambda m=msg: self.lbl_hub_status.configure(text=m, foreground="#15803d"))
                else:
                    msg = f"[HUB] ! Lỗi HTTP {r.status_code}: {r.text[:140]}"
                    self._settings_log(msg, level="err")
                    self.root.after(0, lambda m=msg: self.lbl_hub_status.configure(text=m, foreground="#b91c1c"))
            except Exception as exc:
                msg = f"[HUB] ! Không kết nối được {base}: {exc}"
                self._settings_log(msg, level="err")
                self.root.after(0, lambda m=msg: self.lbl_hub_status.configure(text=m, foreground="#b91c1c"))
            finally:
                self.root.after(0, lambda: self.btn_hub_test.configure(state="normal"))

        threading.Thread(target=_work, daemon=True).start()

    def _check_vpn_hub(self) -> None:
        cfg = self._collect()
        client = HubVpnLeaseClient(
            hub_url=cfg.hub_url,
            api_key=cfg.hub_api_key,
            client_id=cfg.wg_client_id,
            db_url=getattr(cfg, "vpn_db_url", "https://db.aptm.io.vn"),
            db_api_key=getattr(cfg, "vpn_db_api_key", "shopee_secret_2026"),
            tool="reg_muse",
            fallback_hub_url=getattr(cfg, "vpn_hub_url", "https://hub.aptm.io.vn"),
            fallback_hub_api_key=getattr(cfg, "vpn_hub_api_key", ""),
        )
        if not client.enabled:
            self._settings_log("[VPN DB] ! Chưa cấu hình Master DB hoặc Hub URL/API Key.", level="err")
            return
        self.btn_vpn_hub.configure(state="disabled")
        self._settings_log(f"[VPN DB] Đang kiểm tra trạng thái mượn VPN toàn hệ thống ({client.active_base}) ...")

        def _work() -> None:
            try:
                data = client.status()
                src_lbl = "Master DB" if data.get("source") == "master_db" else "Hub"
                active = int(data.get("active_count") or 0)
                cd_cnt = int(data.get("cooldown_count") or 0)
                by_client = data.get("by_client") or {}
                acct_cnt = data.get("account_counts") or {}
                acct_txt = ""
                if acct_cnt:
                    acct_txt = " [" + ", ".join(f"{k}: {v}/9" for k, v in sorted(acct_cnt.items())) + "]"
                total_cap = int(data.get("max_global") or max(9, 9 * max(len(acct_cnt), 2)))
                if by_client:
                    parts = [
                        f"{cid} ({len(vpns)}/6): {', '.join(vpns)}"
                        for cid, vpns in sorted(by_client.items())
                    ]
                    self._settings_log(
                        f"[VPN {src_lbl}] Đang giữ {active}/{total_cap} VPN{acct_txt} (chờ xả UDP: {cd_cnt}) — " + " | ".join(parts),
                        level="ok",
                    )
                else:
                    self._settings_log(
                        f"[VPN {src_lbl}] Hiện chưa có máy nào đang giữ VPN (0/{total_cap}, chờ xả UDP: {cd_cnt}).",
                        level="ok",
                    )
            except Exception as exc:
                self._settings_log(f"[VPN DB] ! {exc}", level="err")
            finally:
                self.root.after(0, lambda: self.btn_vpn_hub.configure(state="normal"))

        threading.Thread(target=_work, daemon=True).start()

    def _on_close(self) -> None:
        if self.running:
            if not messagebox.askyesno(APP_TITLE, "Tool đang chạy. Ngắt VPN và thoát?"):
                return
            self.stop_event.set()
            self.force_stop_event.set()
            if self.runner is not None:
                try:
                    self.runner.request_force_stop()
                except Exception:
                    pass
        if self.runner is not None:
            try:
                self.runner.cleanup()
            except Exception:
                pass
        self.root.destroy()

    # ------------------------------------------------------------ log
    @staticmethod
    def _stamp_log(message: str) -> str:
        msg = str(message or "")
        if len(msg) >= 11 and msg[0] == "[" and msg[9] == "]" and msg[3] == ":" and msg[6] == ":":
            return msg
        return f"[{time.strftime('%H:%M:%S')}] {msg}"

    def _log_threadsafe(self, message: str) -> None:
        stamped = self._stamp_log(message)
        self.log_queue.put(stamped)
        if self.log_file:
            with self.log_lock:
                try:
                    with open(self.log_file, "a", encoding="utf-8") as fh:
                        fh.write(stamped + "\n")
                except Exception:
                    pass

    def _log(self, message: str) -> None:
        stamped = self._stamp_log(message)
        tags = ("log_ok",) if ("HOÀN TẤT" in stamped or "HOAN TAT" in stamped) else ()
        self.txt_log.insert("end", stamped + "\n", tags)
        self.txt_log.see("end")

    def _refresh_session_stats(self) -> None:
        runner = self.runner
        if runner is None:
            return
        try:
            ok, fail, total = runner.get_stats()
        except Exception:
            return
        if total > 0:
            txt = f"Thành công phiên: {ok}/{total} | Lỗi: {fail}"
        else:
            txt = f"Thành công phiên: {ok} | Lỗi: {fail}"
        color = "#15803d" if ok > 0 else "#0f766e"
        if self.lbl_session_ok.cget("text") != txt:
            self.lbl_session_ok.configure(text=txt, foreground=color)
        try:
            rate_5m = runner.get_ok_rate_per_min(300.0)
            rate_txt = f"Tốc độ (5p): {rate_5m:.2f} acc/phút"
            rate_fg = "#0369a1" if rate_5m > 0 else "#64748b"
            if self.lbl_session_rate.cget("text") != rate_txt:
                self.lbl_session_rate.configure(text=rate_txt, foreground=rate_fg)
        except Exception:
            pass
        try:
            total_map, sess_map, last_ok_map, rented_map, refilled = runner.get_gmail_live_meta()
        except Exception:
            return
        added_any = False
        rechecked_any = False
        var_by_email = {e: v for e, v in self.gmail_vars}
        for addr, src in refilled:
            if addr not in self.gmail_count_labels:
                self._append_gmail_row(
                    idx=len(self.gmail_vars) + 1,
                    email=addr,
                    src=src,
                    checked=True,
                    used=set(),
                    redeemed=set(),
                    total_cnt=total_map.get(addr, 0),
                    sess_cnt=sess_map.get(addr, 0),
                    rented_ts=rented_map.get(addr, 0),
                    last_ok_str=last_ok_map.get(addr, ""),
                )
                added_any = True
            elif addr in var_by_email and not var_by_email[addr].get():
                var_by_email[addr].set(True)
                rechecked_any = True
        if added_any or rechecked_any:
            self._update_gmail_count(sync_accounts=False)
        if len(refilled) > self._last_refill_seen_len:
            self._last_refill_seen_len = len(refilled)
            self._refresh_all_balances()
        for email, lbl in list(self.gmail_count_labels.items()):
            tot = total_map.get(email, 0)
            ses = sess_map.get(email, 0)
            new_txt, new_fg, new_font = self._format_gmail_count_badge(tot, ses)
            try:
                if lbl.cget("text") != new_txt:
                    lbl.configure(text=new_txt, fg=new_fg, font=new_font)
            except Exception:
                pass
            lbl_ok = self.gmail_last_ok_labels.get(email)
            if lbl_ok is not None:
                ok_s = last_ok_map.get(email, "")
                want_ok = ok_s or "-"
                try:
                    if lbl_ok.cget("text") != want_ok:
                        lbl_ok.configure(text=want_ok, fg="#0369a1" if ok_s else "#94a3b8")
                except Exception:
                    pass
            lbl_r = self.gmail_rented_labels.get(email)
            if lbl_r is not None:
                r_ts = rented_map.get(email, 0)
                want_r = self._format_ts_short(r_ts)
                try:
                    if lbl_r.cget("text") != want_r:
                        lbl_r.configure(text=want_r, fg="#475569" if r_ts > 0 else "#94a3b8")
                except Exception:
                    pass

    def _drain_log(self) -> None:
        try:
            while True:
                message = self.log_queue.get_nowait()
                self._log(message)
        except queue.Empty:
            pass
        if self.running:
            self._refresh_session_stats()
            if (time.time() - self._last_bal_poll_ts) >= 90.0:
                self._refresh_all_balances()
        elif self._sleeping_gmails and (time.time() - self._last_wake_poll_ts) >= 60.0:
            self._last_wake_poll_ts = time.time()
            try:
                st_map = read_gmail_states(self.cfg)
                now_p = time.time()
                woken = [
                    m for m in list(self._sleeping_gmails)
                    if (m not in st_map) or float(st_map[m].get("cooldown_until", 0.0) or 0.0) <= now_p
                ]
                if woken:
                    prev_sel = set(self._get_selected_gmails()) | set(woken)
                    self._load_gmail_list(preserve_selection=False, saved_selection=list(prev_sel), sync_accounts=False)
                    self._log(f"[VẮT KIỆT] {len(woken)} Gmail đã đủ 6h nghỉ -> tự động nạp lại & tích sẵn trong danh sách!")
            except Exception:
                pass
        self.root.after(200, self._drain_log)


def main() -> None:
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
