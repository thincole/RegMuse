"""Chay khong giao dien: python cli.py --accounts 2 --headless"""
from __future__ import annotations

import argparse
import sys
import threading
import time

from config import MAX_WORKERS, append_gmail94_accounts, append_otpgmail_accounts, append_shopmailmmo_accounts, load_config, save_config
from gmail94 import Gmail94Client
from otpgmail import OtpGmailClient
from runner import Runner
from shopmailmmo import ShopMailMMOClient


def main() -> int:
    parser = argparse.ArgumentParser(description="Dang ky tai khoan Muse + thay email Meta")
    parser.add_argument("--accounts", type=int, default=0, help="so tai khoan can tao (0 = lay theo config)")
    parser.add_argument("--loop", action="store_true", help="lap vong danh sach gmail toi khi du --accounts")
    parser.add_argument("--loop-cooldown", type=int, default=-1, help="gian cach giay giua 2 lan dung lai cung 1 gmail")
    parser.add_argument("--workers", type=int, default=0, help="so luong chay song song")
    parser.add_argument("--headless", action="store_true", help="an trinh duyet")
    parser.add_argument("--show", action="store_true", help="hien trinh duyet")
    parser.add_argument("--no-sheet", action="store_true", help="khong ghi Google Sheet")
    parser.add_argument("--gmail-file", default="", help="file danh sach gmail")
    parser.add_argument("--gmail", default="", help="chi chay cac gmail nay (cach nhau bang dau phay)")
    parser.add_argument("--otp-mode", choices=["auto", "shopmailmmo", "gmail94", "otpgmail", "direct"], default="", help="cach doc OTP: auto, shopmailmmo, gmail94, otpgmail, hoac direct")
    parser.add_argument("--otpgmail-key", default="", help="API key OtpGmail.net (Bearer og_...)")
    parser.add_argument("--otpgmail-base", default="", help="Base URL OtpGmail.net (mac dinh https://otpgmail.net)")
    parser.add_argument("--otpgmail-batch", default="", help="ID lo OtpGmail (hoac 'latest' de tu tai lo moi nhat) roi chay luon")
    parser.add_argument("--otpgmail-service", default="", help="ma dich vu OtpGmail khi thue le (mac dinh mta = muse.ai)")
    parser.add_argument("--otpgmail-domain", choices=["gmail.com", "icloud.com"], default="", help="duoi mail OtpGmail khi thue le")
    parser.add_argument("--otpgmail-warehouse", type=int, default=-1, help="kho OtpGmail khi thue le (99=ngau nhien, 0=re nhat, 1-4)")
    parser.add_argument("--rent-otpgmail", type=int, default=0, help="thue N mail le tu OtpGmail (POST /v1/orders) roi chay luon")
    parser.add_argument("--otpgmail-auto-refill", action="store_true", help="tu thue bu mail OtpGmail khi pool het cho toi khi du --accounts")
    parser.add_argument("--otpgmail-refill-qty", type=int, default=0, help="so mail thue bu moi lan (mac dinh 1)")
    parser.add_argument("--otpgmail-refill-max", type=int, default=-1, help="tran toi da so mail tu thue bu (0 = khong gioi han)")
    parser.add_argument("--gmail94-key", default="", help="API key Gmail94")
    parser.add_argument("--rent-gmail94", type=int, default=0, help="thue N mail tu Gmail94 roi chay luon")
    parser.add_argument("--shopmailmmo-key", default="", help="API key ShopMailMMO")
    parser.add_argument("--rent-shopmailmmo", type=int, default=0, help="thue N mail tu ShopMailMMO roi chay luon")
    parser.add_argument("--proxy", default="", help="proxy cho luong dau tien")
    parser.add_argument("--code", default="", help="ma gioi thieu can quy doi")
    parser.add_argument("--auto-invite", action="store_true", help="tu lay ma moi cua dong phia tren tren Sheet/CSV")
    parser.add_argument("--muse-http", action="store_true", help="dung HTTP API cho buoc dang ky Muse (khong Chrome)")
    parser.add_argument("--no-muse-http", action="store_true", help="dung Playwright cho buoc dang ky Muse")
    parser.add_argument("--no-block-media", action="store_true", help="tat che do chan anh/video/font cua Chrome")
    parser.add_argument("--no-export-noise", action="store_true", help="khong xuat cookie Noise sau khi reg")
    parser.add_argument("--no-warmup-vm", action="store_true", help="khong goi /api/session kich nong VM")
    parser.add_argument("--vpn", action="store_true", help="bat ProtonVPN (.ovpn) thay proxy")
    parser.add_argument("--no-vpn", action="store_true", help="tat ProtonVPN (.ovpn)")
    parser.add_argument("--vpn-dir", default="", help="thu muc hoac file .ovpn")
    parser.add_argument("--vpn-user", default="", help="OpenVPN username ProtonVPN")
    parser.add_argument("--vpn-pass", default="", help="OpenVPN password ProtonVPN")
    parser.add_argument("--vpn-rotate", type=int, default=0, help="doi file .ovpn moi N tai khoan")
    parser.add_argument("--vpn-shuffle", action="store_true", help="chon ngau nhien file .ovpn")
    parser.add_argument("--wg", action="store_true", help="bat ProtonVPN WireGuard (.conf + wireproxy, chi fake Chrome tool)")
    parser.add_argument("--no-wg", action="store_true", help="tat ProtonVPN WireGuard")
    parser.add_argument("--wg-dir", default="", help="thu muc chua file .conf WireGuard")
    parser.add_argument("--wg-shuffle", action="store_true", help="chon ngau nhien file .conf WireGuard")
    args = parser.parse_args()

    cfg = load_config()
    if args.accounts:
        cfg.accounts = args.accounts
    if args.loop:
        cfg.loop_gmails = True
    if args.loop_cooldown >= 0:
        cfg.loop_cooldown_seconds = args.loop_cooldown
    if args.workers:
        cfg.workers = max(1, min(int(args.workers), MAX_WORKERS))
    if args.headless:
        cfg.headless = True
    if args.show:
        cfg.headless = False
    if args.no_sheet:
        cfg.sheet_enabled = False
    if args.gmail_file:
        cfg.gmail_file = args.gmail_file
    if args.otp_mode:
        cfg.gmail_otp_mode = args.otp_mode
    if args.otpgmail_key:
        cfg.otpgmail_api_key = args.otpgmail_key.strip()
    if args.otpgmail_base:
        cfg.otpgmail_api_base = args.otpgmail_base.strip().rstrip("/")
    if args.otpgmail_batch and args.otpgmail_batch.strip().lower() != "latest":
        cfg.otpgmail_batch_id = args.otpgmail_batch.strip()
    if args.otpgmail_service:
        cfg.otpgmail_service = args.otpgmail_service.strip()
    if args.otpgmail_domain:
        cfg.otpgmail_domain = args.otpgmail_domain.strip().lower()
    if args.otpgmail_warehouse >= 0:
        cfg.otpgmail_warehouse = args.otpgmail_warehouse
    if args.otpgmail_auto_refill:
        cfg.otpgmail_auto_refill = True
        cfg.loop_gmails = True
    if args.otpgmail_refill_qty > 0:
        cfg.otpgmail_refill_qty = args.otpgmail_refill_qty
    if args.otpgmail_refill_max >= 0:
        cfg.otpgmail_refill_max = args.otpgmail_refill_max
    if args.gmail94_key:
        cfg.gmail94_api_key = args.gmail94_key.strip()
    if args.shopmailmmo_key:
        cfg.shopmailmmo_api_key = args.shopmailmmo_key.strip()
    if args.proxy:
        cfg.proxy = args.proxy
    if args.code:
        cfg.referral_code = args.code.strip().upper()
    if args.auto_invite:
        cfg.auto_invite = True
    if args.muse_http:
        cfg.muse_http_signup = True
    if args.no_muse_http:
        cfg.muse_http_signup = False
    if args.no_block_media:
        cfg.block_media = False
    if args.no_export_noise:
        cfg.export_noise = False
    if args.no_warmup_vm:
        cfg.noise_warmup_vm = False
    if args.vpn:
        cfg.vpn_enabled = True
    if args.no_vpn:
        cfg.vpn_enabled = False
    if args.vpn_dir:
        cfg.vpn_dir = args.vpn_dir
    if args.vpn_user:
        cfg.vpn_user = args.vpn_user
    if args.vpn_pass:
        cfg.vpn_pass = args.vpn_pass
    if args.vpn_rotate > 0:
        cfg.vpn_rotate_every = args.vpn_rotate
    if args.vpn_shuffle:
        cfg.vpn_shuffle = True
    if args.wg:
        cfg.wg_enabled = True
        cfg.vpn_enabled = False
    if args.no_wg:
        cfg.wg_enabled = False
    if args.wg_dir:
        cfg.wg_dir = args.wg_dir
    if args.wg_shuffle:
        cfg.wg_shuffle = True
    save_config(cfg)

    selected_emails: list[str] | None = None
    if args.rent_otpgmail > 0:
        og_cli = OtpGmailClient(cfg.otpgmail_api_key, base=cfg.otpgmail_api_base)
        mails, meta = og_cli.create_orders(
            service=cfg.otpgmail_service or "mta",
            quantity=args.rent_otpgmail,
            domain=cfg.otpgmail_domain or "gmail.com",
            warehouse=int(cfg.otpgmail_warehouse if cfg.otpgmail_warehouse is not None else 99),
        )
        added = append_otpgmail_accounts(cfg.abs(cfg.otpgmail_gmail_file), mails)
        print(
            f"[OTPGMAIL] Da thue {len(mails)}/{args.rent_otpgmail} mail le "
            f"(service={cfg.otpgmail_service}, domain={cfg.otpgmail_domain}, kho={cfg.otpgmail_warehouse}, "
            f"tong {meta['total_vnd']:,}d, them moi {added})",
            flush=True,
        )
        selected_emails = [m.email for m in mails]
        if not args.accounts:
            cfg.accounts = len(selected_emails)
    if args.otpgmail_batch.strip():
        og_cli = OtpGmailClient(cfg.otpgmail_api_key, base=cfg.otpgmail_api_base)
        req_bid = args.otpgmail_batch.strip()
        if req_bid.lower() == "latest":
            batches, _ = og_cli.list_batches(page=1, page_size=20)
            picked = next((b for b in batches if b.is_active), batches[0] if batches else None)
            if picked is None:
                print("[OTPGMAIL] Khong tim thay lo nao trong tai khoan", flush=True)
                return 2
            req_bid = picked.id
        batch, mails = og_cli.get_batch(req_bid)
        added = append_otpgmail_accounts(cfg.abs(cfg.otpgmail_gmail_file), mails)
        cfg.otpgmail_batch_id = batch.id
        save_config(cfg)
        print(
            f"[OTPGMAIL] Da tai lo {batch.id} ({batch.service_name or batch.service_code}, {len(mails)} mail, them moi {added})",
            flush=True,
        )
        selected_emails = [m.email for m in mails]
        if not args.accounts:
            cfg.accounts = len(selected_emails)
    if args.rent_gmail94 > 0:
        g94_cli = Gmail94Client(cfg.gmail94_api_key, base=cfg.gmail94_api_base)
        orders, _meta = g94_cli.create_orders(service=cfg.gmail94_service or "museai", quantity=args.rent_gmail94)
        append_gmail94_accounts(cfg.abs(cfg.gmail94_gmail_file), orders)
        print(f"[GMAIL94] Da thue {len(orders)}/{args.rent_gmail94} mail", flush=True)
        selected_emails = [o.email for o in orders]
        if not args.accounts:
            cfg.accounts = len(selected_emails)
    if args.rent_shopmailmmo > 0:
        smm_cli = ShopMailMMOClient(cfg.shopmailmmo_api_key, base=cfg.shopmailmmo_api_base)
        orders, meta = smm_cli.create_orders(service=cfg.shopmailmmo_service or "otp_gmail_museai", quantity=args.rent_shopmailmmo)
        append_shopmailmmo_accounts(cfg.abs(cfg.shopmailmmo_gmail_file), orders)
        print(f"[SHOPMAILMMO] Da thue {len(orders)}/{args.rent_shopmailmmo} mail (tong {meta['total_vnd']:,}d)", flush=True)
        selected_emails = [o.email for o in orders]
        if not args.accounts:
            cfg.accounts = len(selected_emails)
    if args.gmail.strip():
        selected_emails = [x.strip().lower() for x in args.gmail.split(",") if x.strip()]
        if not args.accounts:
            cfg.accounts = len(selected_emails)

    stop = threading.Event()
    runner = Runner(cfg, lambda message: print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True), stop, selected_emails=selected_emails)
    try:
        stats = runner.run()
    except KeyboardInterrupt:
        stop.set()
        runner.cleanup()
        print("Da dung boi nguoi dung")
        return 130
    return 0 if stats.get("fail", 0) == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
