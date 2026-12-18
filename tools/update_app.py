#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Reg Muse Acc - Công cụ Tải & Cập Nhật Phiên Bản Mới Nhất từ GitHub
Kho lưu trữ: https://github.com/thincole/RegMuse

Hỗ trợ 2 chế độ tự động:
  1. Git Update: Máy có cài Git và thư mục là kho Git -> git fetch + pull origin main.
  2. Direct GitHub Download (Zero-Git): Tải file ZIP trực tiếp từ nhánh main trên GitHub,
     không cần cài Git. Bảo vệ tuyệt đối dữ liệu cá nhân (config.json, wg/, ovpn/, logs/,
     gmail*.txt, hotmail*.txt, ket_qua.csv, muse_noise_*).
"""
from __future__ import annotations

import fnmatch
import os
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(TOOLS_DIR)
VERSION_FILE = os.path.join(BASE_DIR, "version.txt")
REQUIREMENTS_FILE = os.path.join(BASE_DIR, "requirements.txt")
TARGET_REPO_URL = "https://github.com/thincole/RegMuse"
TARGET_REPO_GIT = "https://github.com/thincole/RegMuse.git"
DEFAULT_BRANCH = "main"

GITHUB_ZIP_URLS = [
    f"https://codeload.github.com/thincole/RegMuse/zip/refs/heads/{DEFAULT_BRANCH}",
    f"https://github.com/thincole/RegMuse/archive/refs/heads/{DEFAULT_BRANCH}.zip",
]

# Thư mục cá nhân TUYỆT ĐỐI KHÔNG GHI ĐÈ khi cập nhật (wg/ được đồng bộ để cập nhật danh sách VPN mới cho các máy)
PROTECTED_DIRS = {
    ".git",
    "ovpn",
    "logs",
    "venv",
    ".venv",
    "__pycache__",
    ".idea",
    ".vscode",
    "muse-reg-tool",
}

# File cá nhân / API key / dữ liệu chạy TUYỆT ĐỐI KHÔNG GHI ĐÈ
PROTECTED_FILE_PATTERNS = (
    "config.json",
    ".env",
    "*.json",
    "gmail*.txt",
    "hotmail*.txt",
    "otpgmail_expired.txt",
    "gmail94_expired.txt",
    "shopmailmmo_expired.txt",
    "da_quy_doi.txt",
    "acc_da_tao.txt",
    "ket_qua.csv",
    "muse_noise_accounts.json",
    "muse_noise_cookies.txt",
    "Proxyus.txt",
    "proxies*.txt",
    "*.log",
    "*.bak",
)


def is_protected_file(file_name: str) -> bool:
    low = file_name.lower()
    return any(fnmatch.fnmatch(low, pat.lower()) for pat in PROTECTED_FILE_PATTERNS)


def run_cmd(
    cmd: list[str],
    check: bool = False,
    capture: bool = False,
) -> subprocess.CompletedProcess:
    kwargs: dict = {"cwd": BASE_DIR, "text": True, "encoding": "utf-8", "errors": "replace"}
    if capture:
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    return subprocess.run(cmd, check=check, **kwargs)


def get_version() -> str:
    if os.path.isfile(VERSION_FILE):
        try:
            with open(VERSION_FILE, "r", encoding="utf-8") as f:
                v = f.read().strip().lstrip("vV")
                if v:
                    return v
        except Exception:
            pass
    return "Chưa xác định"


def find_git() -> str | None:
    git_which = shutil.which("git")
    if git_which:
        return git_which
    if sys.platform == "win32":
        for c in (
            r"C:\Program Files\Git\cmd\git.exe",
            r"C:\Program Files\Git\bin\git.exe",
            r"C:\Program Files (x86)\Git\cmd\git.exe",
            os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Programs\Git\cmd\git.exe"),
            r"C:\Git\cmd\git.exe",
        ):
            if c and os.path.isfile(c):
                return c
    return None


def try_git_update(git_exe: str) -> bool:
    dot_git = os.path.join(BASE_DIR, ".git")
    if not os.path.isdir(dot_git):
        return False

    print("[*] Phát hiện kho Git cục bộ -> đang đồng bộ từ GitHub...")
    try:
        run_cmd([git_exe, "config", "--global", "--add", "safe.directory", BASE_DIR], capture=True)

        remotes = (run_cmd([git_exe, "remote"], capture=True).stdout or "").split()
        if "origin" in remotes:
            run_cmd([git_exe, "remote", "set-url", "origin", TARGET_REPO_GIT], capture=True)
        else:
            run_cmd([git_exe, "remote", "add", "origin", TARGET_REPO_GIT], capture=True)

        fetch_res = run_cmd([git_exe, "fetch", "origin", DEFAULT_BRANCH, "--tags"], capture=True)
        if fetch_res.returncode != 0:
            print("[!] Không fetch được nhánh main qua Git -> chuyển sang tải ZIP trực tiếp...")
            return False

        print(f"[*] Đang kéo mã nguồn mới nhất (git pull origin {DEFAULT_BRANCH})...")
        pull_res = run_cmd([git_exe, "pull", "origin", DEFAULT_BRANCH])
        if pull_res.returncode != 0:
            print("[!] Có thay đổi cục bộ xung đột -> lưu tạm (git stash) rồi kéo lại...")
            stashed = run_cmd([git_exe, "stash", "push", "-m", "auto-update-backup"], capture=True).returncode == 0
            retry = run_cmd([git_exe, "pull", "origin", DEFAULT_BRANCH])
            if retry.returncode != 0:
                if stashed:
                    run_cmd([git_exe, "stash", "pop"], capture=True)
                print("[!] Git pull không thành công -> tự động chuyển sang tải ZIP trực tiếp...")
                return False
            if stashed:
                run_cmd([git_exe, "stash", "pop"], capture=True)

        log_res = run_cmd([git_exe, "log", "-1", "--pretty=format:%h - %s (%ci)"], capture=True)
        if log_res.returncode == 0 and (log_res.stdout or "").strip():
            print(f"[*] Commit mới nhất: {log_res.stdout.strip()}")
        return True
    except Exception as exc:
        print(f"[!] Lỗi khi cập nhật qua Git: {exc}")
        return False


def update_via_direct_download() -> bool:
    print("[*] Chế độ Tải Trực Tiếp từ GitHub (Zero-Git)...")
    ctx = ssl.create_default_context()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) RegMuse-Updater/1.0",
        "Accept": "application/zip, */*",
    }

    zip_data = None
    last_error = None
    for url in GITHUB_ZIP_URLS:
        try:
            print(f"[*] Đang tải từ: {url}")
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, context=ctx, timeout=45) as resp:
                total_hdr = resp.getheader("Content-Length")
                total_bytes = int(total_hdr) if total_hdr and total_hdr.isdigit() else 0
                chunks: list[bytes] = []
                downloaded = 0
                t0 = time.time()
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    downloaded += len(chunk)
                    mb = downloaded / (1024 * 1024)
                    if total_bytes > 0:
                        pct = int(downloaded * 100 / total_bytes)
                        print(f"\r    -> Tiến độ: {mb:.2f} / {total_bytes / (1024 * 1024):.2f} MB ({pct}%)", end="", flush=True)
                    else:
                        print(f"\r    -> Đã tải: {mb:.2f} MB", end="", flush=True)
                print()
                zip_data = b"".join(chunks)
                if zip_data:
                    print(f"[✓] Tải xong ({len(zip_data) / (1024 * 1024):.2f} MB) trong {time.time() - t0:.1f}s")
                    break
        except Exception as exc:
            last_error = exc
            print(f"\n[!] Không tải được từ nguồn này ({exc}), thử nguồn dự phòng...")

    if not zip_data:
        print(f"\n[LỖI] Không thể tải mã nguồn từ GitHub: {last_error}")
        print("Kiểm tra kết nối mạng hoặc repo đã được đẩy nhánh 'main' lên chưa.")
        return False

    temp_dir = tempfile.mkdtemp(prefix="regmuse_update_")
    zip_path = os.path.join(temp_dir, "update.zip")
    try:
        with open(zip_path, "wb") as f:
            f.write(zip_data)
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(temp_dir)

        subdirs = [
            d for d in os.listdir(temp_dir)
            if os.path.isdir(os.path.join(temp_dir, d)) and d != "__MACOSX"
        ]
        source_root = os.path.join(temp_dir, subdirs[0]) if subdirs else temp_dir

        print("[*] Đang cập nhật mã nguồn + file VPN wg/ (giữ nguyên config.json, ovpn/, logs/, danh sách mail)...")
        updated_count = 0
        skipped_busy = 0

        for root, _dirs, files in os.walk(source_root):
            rel_dir = os.path.relpath(root, source_root)
            if rel_dir == ".":
                rel_dir = ""

            top_dir = rel_dir.split(os.sep)[0] if rel_dir else ""
            if top_dir in PROTECTED_DIRS:
                continue

            dest_dir = os.path.join(BASE_DIR, rel_dir) if rel_dir else BASE_DIR
            os.makedirs(dest_dir, exist_ok=True)

            for file_name in files:
                if is_protected_file(file_name):
                    continue
                src_file = os.path.join(root, file_name)
                dest_file = os.path.join(dest_dir, file_name)
                try:
                    if os.path.exists(dest_file):
                        os.chmod(dest_file, stat.S_IWRITE)
                    shutil.copy2(src_file, dest_file)
                    updated_count += 1
                except Exception as cp_err:
                    skipped_busy += 1
                    rel_f = os.path.join(rel_dir, file_name) if rel_dir else file_name
                    print(f"    [!] Bỏ qua file đang được sử dụng ({rel_f}): {cp_err}")

        print(f"[✓] Đã cập nhật {updated_count} tệp tin" + (f" (bỏ qua {skipped_busy} tệp đang bận)." if skipped_busy else "!"))
        return True
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def main() -> int:
    print("=" * 68)
    print("        Reg Muse Acc - Cập Nhật Phiên Bản Mới Nhất Từ GitHub")
    print(f"        Kho lưu trữ: {TARGET_REPO_URL}")
    print("=" * 68)
    print()

    old_ver = get_version()
    print(f"[*] Phiên bản hiện tại trên máy: v{old_ver}" if old_ver != "Chưa xác định" else f"[*] Phiên bản hiện tại: {old_ver}")
    print()

    success = False
    git_exe = find_git()
    if git_exe and os.path.isdir(os.path.join(BASE_DIR, ".git")):
        success = try_git_update(git_exe)

    if not success:
        success = update_via_direct_download()

    if not success:
        print()
        print("[X] CẬP NHẬT THẤT BẠI! Kiểm tra mạng hoặc đảm bảo đã upload code lên GitHub trước.")
        return 1

    new_ver = get_version()

    if os.path.isfile(REQUIREMENTS_FILE):
        print()
        print("[*] Kiểm tra thư viện Python (pip install -r requirements.txt)...")
        try:
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "-r", REQUIREMENTS_FILE, "--quiet", "--no-warn-script-location"],
                cwd=BASE_DIR,
                check=False,
            )
        except Exception as exc:
            print(f"[!] Cảnh báo cài thư viện: {exc}")

    print()
    print("=" * 68)
    print(" [✓] CẬP NHẬT HOÀN TẤT!")
    print()
    print(f" Phiên bản trước    : {old_ver}")
    print(f" Phiên bản hiện tại : {new_ver}")
    print()
    print(" Khởi động lại phần mềm bằng: Chay_Tool.bat")
    print("=" * 68)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
