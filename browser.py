"""Quan ly trinh duyet Playwright: moi tai khoan mot context sach, ho tro proxy."""
from __future__ import annotations

import os
import random
import re
import subprocess
import threading
from dataclasses import dataclass

from playwright.sync_api import Browser, BrowserContext, Playwright, sync_playwright

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36",
]

LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-default-browser-check",
    "--no-first-run",
    "--lang=vi-VN",
]

_KEEP_IMAGE_MARKERS = ("captcha", "challenge", "turnstile", "arkose", "hcaptcha", "recaptcha")


def _install_media_blocker(context: BrowserContext) -> None:
    """Chan tai video/audio/font va anh nang (giu lai anh captcha/svg) de giam CPU/RAM Chrome."""

    def _handler(route) -> None:
        try:
            req = route.request
            rtype = req.resource_type
            if rtype in ("media", "font"):
                route.abort()
                return
            if rtype == "image":
                url = (req.url or "").lower()
                if not url.endswith(".svg") and ".svg?" not in url and not any(m in url for m in _KEEP_IMAGE_MARKERS):
                    route.abort()
                    return
            route.continue_()
        except Exception:
            try:
                route.continue_()
            except Exception:
                pass

    context.route("**/*", _handler)


@dataclass
class Proxy:
    server: str
    username: str = ""
    password: str = ""

    def as_playwright(self) -> dict:
        data = {"server": self.server}
        if self.username:
            data["username"] = self.username
        if self.password:
            data["password"] = self.password
        return data


def parse_proxy(raw: str) -> Proxy | None:
    """Nhan: host:port | host:port:user:pass | user:pass@host:port | scheme://user:pass@host:port"""
    text = (raw or "").strip()
    if not text:
        return None
    scheme = "http"
    match = re.match(r"^(https?|socks5)://(.+)$", text, re.I)
    if match:
        scheme = match.group(1).lower()
        text = match.group(2)
    user = passwd = ""
    if "@" in text:
        creds, host = text.rsplit("@", 1)
        if ":" in creds:
            user, passwd = creds.split(":", 1)
        else:
            user = creds
    else:
        parts = text.split(":")
        if len(parts) == 4:
            host, port, user, passwd = parts
            text = f"{host}:{port}"
        elif len(parts) == 2:
            host = text
        else:
            host = text
    return Proxy(server=f"{scheme}://{text}", username=user, password=passwd)


class BrowserError(RuntimeError):
    pass


class BrowserSession:
    """Mot Playwright + Chromium cho moi luong. Context moi cho moi tai khoan."""

    def __init__(self, headless: bool = False, proxy_raw: str = "", log=None):
        self.headless = headless
        self.proxy = parse_proxy(proxy_raw)
        self.log = log or (lambda *_: None)
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._driver_pid: int | None = None
        self._proc_lock = threading.Lock()

    @property
    def is_running(self) -> bool:
        return self._browser is not None

    def is_healthy(self) -> bool:
        if self._browser is None:
            return False
        try:
            return bool(self._browser.is_connected())
        except Exception:
            return False

    def ensure_started(self) -> None:
        if self.is_healthy():
            return
        self.close()
        self.start()

    def start(self) -> None:
        self._pw = sync_playwright().start()
        try:
            proc = getattr(
                getattr(getattr(getattr(self._pw, "_impl_obj", None), "_connection", None), "_transport", None),
                "_proc",
                None,
            )
            pid = getattr(proc, "pid", None)
            with self._proc_lock:
                self._driver_pid = int(pid) if pid else None
        except Exception:
            with self._proc_lock:
                self._driver_pid = None
        launch: dict = {
            "headless": self.headless,
            "args": list(LAUNCH_ARGS),
            "ignore_default_args": ["--enable-automation"],
        }
        if self.proxy:
            launch["proxy"] = self.proxy.as_playwright()
        used_channel = ""
        try:
            self._browser = self._pw.chromium.launch(channel="chrome", **launch)
            used_channel = "Chrome"
        except Exception:
            try:
                self._browser = self._pw.chromium.launch(**launch)
                used_channel = "Chromium"
            except Exception as exc:
                self.close()
                raise BrowserError(f"Khong mo duoc Chromium: {exc}") from exc
        ver = ""
        try:
            ver = f" {self._browser.version.split('.')[0]}"
        except Exception:
            pass
        self._real_major = self._browser.version.split(".")[0] if getattr(self._browser, "version", "") else "141"
        self.log(
            f"Browser san sang ({used_channel}{ver}"
            + (f", proxy {self.proxy.server}" if self.proxy else "")
            + ")"
        )

    def new_context(
        self,
        proxy_raw: str = "",
        storage_state: str | None = None,
        block_media: bool = True,
    ) -> BrowserContext:
        if not self._browser:
            raise BrowserError("Browser chua start")
        options: dict = {
            "locale": "vi-VN",
            "viewport": {"width": 1366, "height": 860},
            "device_scale_factor": 1,
            "java_script_enabled": True,
        }
        # Khi headless=True, chi thay HeadlessChrome -> Chrome voi DUNG phien ban that cua trinh duyet
        if self.headless:
            major = getattr(self, "_real_major", "141")
            options["user_agent"] = (
                f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
            )
        if storage_state:
            options["storage_state"] = storage_state
        override = parse_proxy(proxy_raw)
        if override:
            options["proxy"] = override.as_playwright()
        context = self._browser.new_context(**options)
        if block_media:
            _install_media_blocker(context)
        context.set_default_timeout(45_000)
        return context

    def force_kill(self) -> None:
        """Ngat ngay tien trinh Playwright driver + Chrome con cua phien nay (goi an toan tu thread khac)."""
        with self._proc_lock:
            pid = self._driver_pid
            self._driver_pid = None
        if not pid:
            return
        try:
            if os.name == "nt":
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                    timeout=5,
                )
            else:
                import signal
                os.kill(pid, signal.SIGKILL)
        except Exception:
            pass

    def close(self) -> None:
        try:
            if self._browser:
                self._browser.close()
        except Exception:
            pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        with self._proc_lock:
            self._driver_pid = None
        self._browser = None
        self._pw = None
