#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Reg Muse Acc - Công cụ Quản lý Phiên bản & Đẩy Code lên GitHub
Kho đích: https://github.com/thincole/RegMuse
Tự động tăng version (patch +1) mỗi lần upload và gắn thẻ tag vX.Y.Z.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(TOOLS_DIR)
VERSION_FILE = os.path.join(BASE_DIR, "version.txt")
TARGET_REPO_URL = "https://github.com/thincole/RegMuse"
TARGET_REPO_GIT = "https://github.com/thincole/RegMuse.git"
DEFAULT_BRANCH = "main"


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


def parse_semver(text: str) -> tuple[int, int, int] | None:
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)$", (text or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def format_semver(ver: tuple[int, int, int]) -> str:
    return f"{ver[0]}.{ver[1]}.{ver[2]}"


def get_current_version() -> str:
    if os.path.isfile(VERSION_FILE):
        try:
            with open(VERSION_FILE, "r", encoding="utf-8") as f:
                v = f.read().strip().lstrip("vV")
                if parse_semver(v):
                    return v
        except Exception:
            pass
    return "1.0.0"


def collect_existing_tags(git_exe: str) -> set[tuple[int, int, int]]:
    found: set[tuple[int, int, int]] = set()
    # Tag cục bộ
    try:
        res = run_cmd([git_exe, "-c", "safe.directory=*", "tag", "-l"], capture=True)
        if res.returncode == 0 and res.stdout:
            for line in res.stdout.splitlines():
                sv = parse_semver(line)
                if sv:
                    found.add(sv)
    except Exception:
        pass
    # Tag trên GitHub remote (tránh trùng khi đẩy từ máy khác)
    try:
        res = run_cmd([git_exe, "ls-remote", "--tags", TARGET_REPO_GIT], capture=True)
        if res.returncode == 0 and res.stdout:
            for line in res.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[1].startswith("refs/tags/"):
                    tag_name = parts[1][len("refs/tags/") :].removesuffix("^{}")
                    sv = parse_semver(tag_name)
                    if sv:
                        found.add(sv)
    except Exception:
        pass
    return found


def has_any_commit(git_exe: str) -> bool:
    res = run_cmd([git_exe, "rev-parse", "--verify", "HEAD"], capture=True)
    return res.returncode == 0


def compute_next_version(git_exe: str, current_str: str) -> str:
    """Luôn tăng version patch +1 mỗi lần upload (lần đầu tiên chưa có commit/tag nào dùng 1.0.0)."""
    curr = parse_semver(current_str) or (1, 0, 0)
    tags = collect_existing_tags(git_exe)
    committed = has_any_commit(git_exe)

    if not tags and not committed:
        return format_semver(curr)

    highest = curr
    if tags:
        max_tag = max(tags)
        if max_tag > highest:
            highest = max_tag
    return format_semver((highest[0], highest[1], highest[2] + 1))


def ensure_repo(git_exe: str) -> None:
    dot_git = os.path.join(BASE_DIR, ".git")
    if not os.path.isdir(dot_git):
        print("[*] Chưa có kho Git cục bộ -> đang khởi tạo (git init -b main)...")
        run_cmd([git_exe, "init", "-b", DEFAULT_BRANCH], check=True)

    run_cmd([git_exe, "config", "--global", "--add", "safe.directory", BASE_DIR], capture=True)

    remotes = (run_cmd([git_exe, "remote"], capture=True).stdout or "").split()
    if "origin" in remotes:
        cur_url = (run_cmd([git_exe, "remote", "get-url", "origin"], capture=True).stdout or "").strip()
        if cur_url != TARGET_REPO_GIT:
            run_cmd([git_exe, "remote", "set-url", "origin", TARGET_REPO_GIT], check=True)
    else:
        run_cmd([git_exe, "remote", "add", "origin", TARGET_REPO_GIT], check=True)
    print(f"[*] Remote origin -> {TARGET_REPO_GIT}")


def main() -> int:
    auto_yes = "--yes" in sys.argv or "-y" in sys.argv

    print("=" * 68)
    print("        Reg Muse Acc - Quản Lý Phiên Bản & Đẩy Code Lên GitHub")
    print(f"        Kho đích: {TARGET_REPO_URL}")
    print("=" * 68)
    print()

    git_exe = find_git()
    if not git_exe:
        print("[LỖI] Không tìm thấy Git trên máy tính!")
        print("Vui lòng cài đặt Git tại: https://git-scm.com/")
        return 1

    git_ver = run_cmd([git_exe, "--version"], capture=True)
    print(f"[*] {(git_ver.stdout or '').strip()}")

    ensure_repo(git_exe)

    curr_ver = get_current_version()
    next_ver = compute_next_version(git_exe, curr_ver)

    print()
    print(f"[*] Phiên bản hiện tại : v{curr_ver}")
    print(f"[*] Phiên bản upload   : v{next_ver}  (tự động tăng)")
    print()

    if auto_yes:
        new_ver = next_ver
        commit_msg = f"Release v{new_ver}"
    else:
        try:
            inp_ver = input(f"Nhập phiên bản mới [Enter = '{next_ver}']: ").strip().lstrip("vV")
        except (EOFError, KeyboardInterrupt):
            print("\n[!] Đã hủy thao tác.")
            return 0

        if inp_ver:
            if not parse_semver(inp_ver):
                print(f"[LỖI] Định dạng version không hợp lệ '{inp_ver}' (cần dạng X.Y.Z, vd 1.0.2).")
                return 1
            new_ver = inp_ver
        else:
            new_ver = next_ver

        default_msg = f"Release v{new_ver}"
        try:
            inp_msg = input(f"Nhập mô tả cập nhật [Enter = '{default_msg}']: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n[!] Đã hủy thao tác.")
            return 0
        commit_msg = inp_msg if inp_msg else default_msg

    # Lưu phiên bản mới vào version.txt
    old_ver_content = None
    if os.path.isfile(VERSION_FILE):
        with open(VERSION_FILE, "r", encoding="utf-8") as f:
            old_ver_content = f.read()

    with open(VERSION_FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write(new_ver + "\n")
    print(f"[✓] Đã cập nhật version.txt -> {new_ver}")

    # Stage toàn bộ file code (tôn trọng .gitignore, không đẩy config.json / API key / wg / logs)
    print()
    print("[*] Đang gom tệp tin (git add -A)...")
    run_cmd([git_exe, "add", "-A"], check=True)

    status_res = run_cmd([git_exe, "status", "--short"], capture=True)
    changed_lines = [ln for ln in (status_res.stdout or "").splitlines() if ln.strip()]
    if changed_lines:
        print(f"[*] Tổng cộng {len(changed_lines)} tệp thay đổi sẽ được đẩy:")
        for ln in changed_lines[:25]:
            print(f"    {ln}")
        if len(changed_lines) > 25:
            print(f"    ... và {len(changed_lines) - 25} tệp khác")
        print(f"[*] Đang tạo commit: \"{commit_msg}\"...")
        commit_res = run_cmd([git_exe, "commit", "-m", commit_msg])
        if commit_res.returncode != 0:
            print("[X] Tạo commit thất bại!")
            if old_ver_content is not None:
                with open(VERSION_FILE, "w", encoding="utf-8", newline="\n") as f:
                    f.write(old_ver_content)
            return commit_res.returncode
    else:
        print("[*] Không có thay đổi nào ngoài version hiện tại.")

    # Đảm bảo nhánh là main
    run_cmd([git_exe, "branch", "-M", DEFAULT_BRANCH], capture=True)

    # Gắn thẻ phiên bản (tag)
    tag_name = f"v{new_ver}"
    print(f"[*] Đang gắn thẻ phiên bản: {tag_name}...")
    run_cmd([git_exe, "tag", "-a", tag_name, "-m", commit_msg, "-f"], check=True)

    # Đẩy code lên GitHub
    print(f"[*] Đang đẩy mã nguồn lên nhánh '{DEFAULT_BRANCH}'...")
    push_res = run_cmd([git_exe, "push", "-u", "origin", DEFAULT_BRANCH])
    if push_res.returncode != 0:
        print()
        print("[!] Đẩy trực tiếp chưa thành công, thử đồng bộ (git pull --rebase)...")
        run_cmd([git_exe, "pull", "--rebase", "origin", DEFAULT_BRANCH])
        print(f"[*] Đang thử đẩy lại lên '{DEFAULT_BRANCH}'...")
        push_retry = run_cmd([git_exe, "push", "-u", "origin", DEFAULT_BRANCH])
        if push_retry.returncode != 0:
            print("[X] Lỗi đẩy lên GitHub. Kiểm tra kết nối mạng hoặc quyền đăng nhập GitHub.")
            return push_retry.returncode

    # Đẩy tag
    print(f"[*] Đang đẩy thẻ phiên bản {tag_name}...")
    tag_push = run_cmd([git_exe, "push", "origin", tag_name, "-f"])
    if tag_push.returncode != 0:
        print(f"[!] Cảnh báo: đẩy tag {tag_name} không thành công (code đã được đẩy lên main).")

    print()
    print("=" * 68)
    print(f" [✓] ĐÃ ĐẨY PHIÊN BẢN {tag_name} LÊN GITHUB THÀNH CÔNG!")
    print()
    print(f" Kho lưu trữ : {TARGET_REPO_URL}")
    print(f" Phiên bản   : {tag_name}")
    print(f" Nội dung    : {commit_msg}")
    print()
    print(" Các máy khác có thể chạy 'update.bat' để tải bản cập nhật này.")
    print("=" * 68)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
