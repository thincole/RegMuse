"""Xuat cookie hatch_* san sang chay giao thuc Noise (MuseAI) + kich nong VM (/api/session)."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from typing import Any, Callable

try:
    from curl_cffi import requests as _cffi_requests
except Exception:  # pragma: no cover
    _cffi_requests = None

import requests as _std_requests

Log = Callable[[str], None]

_FILE_LOCK = threading.Lock()
MUSE_DOMAINS = ("muse.ai", ".muse.ai")
ESSENTIAL_COOKIES = ("hatch_sess", "hatch_gw", "hatch_vml", "hatch_native_auth_device")


def extract_muse_cookies(raw_cookies: list[dict[str, Any]]) -> tuple[dict[str, str], dict[str, int]]:
    """Loc cookie thuoc muse.ai -> (cookies_dict, cookies_exp_dict) dung chuan MuseAI store.py."""
    cookies: dict[str, str] = {}
    cookies_exp: dict[str, int] = {}
    for item in raw_cookies or []:
        if not isinstance(item, dict):
            continue
        domain = str(item.get("domain") or "").lower().lstrip(".")
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") or "")
        if not name or not value:
            continue
        if domain and not (domain == "muse.ai" or domain.endswith(".muse.ai")):
            if not name.startswith("hatch_") and not name.startswith("__Host-hatch_"):
                continue
        cookies[name] = value
        exp = item.get("expires")
        try:
            exp_int = int(float(exp))
            if exp_int > 0:
                cookies_exp[name] = exp_int
        except (TypeError, ValueError):
            pass
    return cookies, cookies_exp


def hatch_cookie_header(cookies: dict[str, str]) -> str:
    """Tao chuoi cookie 'hatch_sess=...; hatch_...' dung chuan noise_backend.py."""
    pairs = [(k, v) for k, v in (cookies or {}).items() if k and v and str(k).startswith("hatch_")]
    if not any(k == "hatch_sess" for k, _ in pairs):
        return ""
    pairs.sort(key=lambda kv: (0 if kv[0] == "hatch_sess" else 1, kv[0]))
    return "; ".join(f"{k}={v}" for k, v in pairs)


def _compute_expires_at(cookies_exp: dict[str, int], now: int) -> int:
    for key in ESSENTIAL_COOKIES:
        if key in cookies_exp and cookies_exp[key] > now:
            return int(cookies_exp[key])
    vals = [int(v) for v in cookies_exp.values() if int(v) > now]
    return min(vals) if vals else (now + 30 * 86400)


def _proxy_dict(proxy_raw: str) -> dict[str, str] | None:
    if not (proxy_raw or "").strip():
        return None
    from browser import parse_proxy

    parsed = parse_proxy(proxy_raw)
    if parsed is None:
        return None
    url = parsed.server
    if parsed.username:
        scheme, rest = url.split("://", 1)
        url = f"{scheme}://{parsed.username}:{parsed.password}@{rest}"
    return {"http": url, "https": url}


def warmup_noise_vm(
    cookies: dict[str, str],
    cookies_exp: dict[str, int] | None = None,
    proxy_raw: str = "",
    tries: int = 2,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Goi GET https://muse.ai/api/session de lay/kich nong vm_id + cap nhat cookie hatch_vml/hatch_gw."""
    cur_cookies = dict(cookies or {})
    cur_exp = dict(cookies_exp or {})
    cookie_hdr = "; ".join(f"{k}={v}" for k, v in cur_cookies.items() if k and v)
    if not cur_cookies.get("hatch_sess"):
        return {
            "ok": False,
            "vm_id": "",
            "status": "no_hatch_sess",
            "cookies": cur_cookies,
            "cookies_exp": cur_exp,
        }

    headers = {
        "Cookie": cookie_hdr,
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://muse.ai",
        "Referer": "https://muse.ai/thread/new",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
        ),
    }
    proxies = _proxy_dict(proxy_raw)
    last_status = "unknown"

    def _merge_resp_cookies(resp) -> None:
        jar = getattr(resp, "cookies", None)
        if jar is None:
            return
        # requests.cookies.RequestsCookieJar yields Cookie objects with .name/.value/.expires
        try:
            for c in jar:
                cname = getattr(c, "name", None)
                cval = getattr(c, "value", None)
                if cname and cval:
                    cur_cookies[str(cname)] = str(cval)
                    cexp = getattr(c, "expires", None)
                    if cexp:
                        try:
                            exp_i = int(float(cexp))
                            if exp_i > 0:
                                cur_exp[str(cname)] = exp_i
                        except (TypeError, ValueError):
                            pass
            return
        except TypeError:
            pass
        # Fallback for dict-like jars (e.g. curl_cffi)
        try:
            for cname, cval in dict(jar).items():
                if cname and cval:
                    cur_cookies[str(cname)] = str(cval)
        except Exception:
            pass

    for attempt in range(max(1, int(tries))):
        # Neu attempt sau that bai qua proxy -> thu truc tiep (VN IP goi /api/session <1s rat on dinh)
        use_proxies = proxies if attempt == 0 else None
        try:
            resp = _std_requests.get(
                "https://muse.ai/api/session",
                headers=headers,
                proxies=use_proxies,
                timeout=timeout,
                allow_redirects=False,
            )
            if resp.status_code == 403 and _cffi_requests is not None:
                resp = _cffi_requests.get(
                    "https://muse.ai/api/session",
                    headers=headers,
                    proxies=use_proxies,
                    impersonate="chrome",
                    timeout=timeout,
                    allow_redirects=False,
                )
            if resp.status_code == 200:
                _merge_resp_cookies(resp)
                data = resp.json() if resp.text else {}
                vm_id = str(data.get("vm_id") or "").strip() if isinstance(data, dict) else ""
                if not vm_id and isinstance(data, dict):
                    elig = data.get("cvm_eligibility") or {}
                    dvm = elig.get("defaultVm") if isinstance(elig, dict) else None
                    if isinstance(dvm, dict):
                        vm_id = str(dvm.get("vmId") or "").strip()
                st = str(data.get("status") or "").strip() if isinstance(data, dict) else ""
                if vm_id or cur_cookies.get("hatch_vml"):
                    return {
                        "ok": True,
                        "vm_id": vm_id,
                        "status": st or "ready",
                        "cookies": cur_cookies,
                        "cookies_exp": cur_exp,
                    }
                last_status = st or "vm_warming"
            else:
                last_status = f"http_{resp.status_code}"
        except Exception as exc:
            last_status = type(exc).__name__
        if attempt + 1 < tries:
            time.sleep(1.5)

    return {
        "ok": False,
        "vm_id": "",
        "status": last_status,
        "cookies": cur_cookies,
        "cookies_exp": cur_exp,
    }


def import_account_to_hub(
    record: dict[str, Any],
    hub_url: str = "https://hub.aptm.io.vn",
    api_key: str = "ThinAPTM",
    enabled: bool = True,
    tries: int = 2,
    timeout: float = 15.0,
    log: Log | None = None,
) -> tuple[bool, str]:
    """Day cookie tai khoan moi tao len Hub trung tam (POST /api/hub/import).

    Tu dong goi /api/session bo sung hatch_vml neu thieu de tai khoan duoc Hub nhan la song ngay lap tuc.
    """
    log = log or (lambda *_: None)
    base = (hub_url or "").strip().rstrip("/")
    if not base:
        return False, "thiếu Hub URL"
    if not base.startswith(("http://", "https://")):
        base = "https://" + base

    label = str(record.get("label") or "").strip().lower()
    cookies = dict(record.get("cookies") or {})
    cookies_exp = dict(record.get("cookies_exp") or {})

    if not cookies.get("hatch_sess"):
        return False, "thiếu cookie hatch_sess"

    if not cookies.get("hatch_vml"):
        info = warmup_noise_vm(cookies, cookies_exp=cookies_exp, tries=3, timeout=15.0)
        if info.get("cookies"):
            cookies = dict(info["cookies"])
        if info.get("cookies_exp"):
            cookies_exp = dict(info["cookies_exp"])
        record["cookies"] = cookies
        record["cookies_exp"] = cookies_exp
        if info.get("vm_id"):
            record["vm_id"] = str(info["vm_id"])

    if not cookies.get("hatch_vml"):
        log("  ! Hub import: chưa lấy được cookie hatch_vml từ /api/session -> bỏ qua đẩy Hub")
        return False, "thiếu hatch_vml"

    clean_exp: dict[str, int] = {}
    for k, v in cookies_exp.items():
        try:
            vi = int(float(v))
            if vi > 0:
                clean_exp[str(k)] = vi
        except (TypeError, ValueError):
            pass

    payload = {
        "label": label,
        "cookies": cookies,
        "cookies_exp": clean_exp,
        "enabled": bool(enabled),
        "note": str(record.get("note") or "").strip(),
    }
    headers = {"Content-Type": "application/json"}
    key = (api_key or "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
        headers["X-Hub-Key"] = key
        headers["X-Admin-Key"] = key

    url = f"{base}/api/hub/import"
    last_err = "unknown"
    for attempt in range(max(1, int(tries))):
        try:
            resp = _std_requests.post(url, json=payload, headers=headers, timeout=timeout)
            if resp.status_code == 200:
                data = resp.json() if resp.text else {}
                if isinstance(data, dict) and data.get("success") and int(data.get("added_count") or 0) >= 1:
                    added = data.get("added") or data.get("accounts") or []
                    hub_id = str(added[0].get("id") or "") if added and isinstance(added[0], dict) else ""
                    log(f"  + đã import cookie lên Hub ({base}, id={hub_id or 'ok'}, có hatch_vml)")
                    return True, hub_id or "ok"
                last_err = str((data.get("detail") or data.get("message") or resp.text)[:120]) if isinstance(data, dict) else f"bad_json"
            else:
                last_err = f"HTTP {resp.status_code}: {resp.text[:100]}"
                if resp.status_code in (400, 401, 403):
                    break
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {str(exc)[:80]}"
        if attempt + 1 < tries:
            time.sleep(1.5)

    log(f"  ! import cookie lên Hub lỗi: {last_err}")
    return False, last_err


def _atomic_write_json(path: str, payload: Any) -> None:
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".muse_tmp_", suffix=".json", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.remove(tmp_path)
        except Exception:
            pass
        raise


def save_noise_account(
    json_path: str,
    txt_path: str,
    label: str,
    cookies: dict[str, str],
    cookies_exp: dict[str, int],
    invite: str = "",
    gmail: str = "",
    vm_id: str = "",
    proxy: str = "",
) -> dict[str, Any] | None:
    """Luu tai khoan vao muse_noise_accounts.json (chuan MuseAI store.py) + muse_noise_cookies.txt."""
    cookie_hdr = hatch_cookie_header(cookies)
    if not cookie_hdr:
        return None

    now = int(time.time())
    clean_label = (label or gmail or "").strip().lower()
    note_parts = [p for p in [f"invite={invite}" if invite else "", f"gmail={gmail}" if gmail else "", f"vm={vm_id}" if vm_id else ""] if p]
    note = "Reg Muse Acc | " + " | ".join(note_parts) if note_parts else "Reg Muse Acc"

    with _FILE_LOCK:
        records: list[dict[str, Any]] = []
        if os.path.isfile(json_path):
            try:
                loaded = json.load(open(json_path, "r", encoding="utf-8"))
                if isinstance(loaded, list):
                    records = [x for x in loaded if isinstance(x, dict)]
            except Exception:
                records = []

        existing = next(
            (r for r in records if clean_label and str(r.get("label") or "").strip().lower() == clean_label),
            None,
        )
        if existing is not None:
            existing["cookies"] = cookies
            existing["cookies_exp"] = cookies_exp
            existing["expires_at"] = _compute_expires_at(cookies_exp, now)
            existing["ok"] = True
            existing["muse_locked"] = False
            existing["note"] = note
            existing["synced_at"] = now
            if vm_id:
                existing["vm_id"] = vm_id
            if invite:
                existing["invite"] = invite
            record = existing
        else:
            record = {
                "id": uuid.uuid4().hex[:12],
                "label": clean_label,
                "cookies": cookies,
                "cookies_exp": cookies_exp,
                "expires_at": _compute_expires_at(cookies_exp, now),
                "expiry_anchor": None,
                "enabled": True,
                "created_at": now,
                "last_used": 0,
                "last_keepalive": 0,
                "use_count": 0,
                "success_count": 0,
                "success_since_use": 0,
                "last_success_at": 0,
                "ok": True,
                "note": note,
                "synced_at": now,
                "proxy": proxy or "",
                "muse_locked": False,
                "vm_id": vm_id,
                "invite": invite,
            }
            records.append(record)

        _atomic_write_json(json_path, records)

        if txt_path:
            os.makedirs(os.path.dirname(os.path.abspath(txt_path)), exist_ok=True)
            lines: list[str] = []
            if os.path.isfile(txt_path):
                try:
                    lines = [ln.rstrip("\r\n") for ln in open(txt_path, "r", encoding="utf-8", errors="ignore") if ln.strip()]
                except Exception:
                    lines = []
            kept = [ln for ln in lines if not ln.lower().startswith(clean_label + "|")]
            kept.append(f"{clean_label}|{invite}|{vm_id}|{cookie_hdr}")
            with open(txt_path, "w", encoding="utf-8") as fh:
                for ln in kept:
                    fh.write(ln + "\n")

    return record


def snapshot_context_cookies(context) -> list[dict[str, Any]]:
    """Chup nhanh cookie muse.ai tu context (goi truoc khi doi email Meta de khong mat hatch_sess)."""
    try:
        raw = context.cookies(["https://muse.ai"])
        if raw:
            return list(raw)
        return list(context.cookies())
    except Exception:
        return []


def export_from_context(
    context,
    json_path: str,
    txt_path: str,
    label: str,
    invite: str = "",
    gmail: str = "",
    proxy_raw: str = "",
    warmup_vm: bool = True,
    fallback_cookies: list[dict[str, Any]] | None = None,
    log: Log | None = None,
    async_warmup: bool = True,
    ensure_vml: bool = False,
) -> dict[str, Any] | None:
    """Trich cookie tu Playwright context -> lay hatch_vml (neu can) -> ghi file Noise."""
    log = log or (lambda *_: None)
    try:
        raw_cookies = context.cookies(["https://muse.ai"])
        if not raw_cookies:
            raw_cookies = context.cookies()
    except Exception as exc:
        log(f"  ! không đọc được cookie Muse để xuất Noise: {exc}")
        raw_cookies = []

    cookies, cookies_exp = extract_muse_cookies(raw_cookies)
    if fallback_cookies:
        fb_cookies, fb_exp = extract_muse_cookies(fallback_cookies)
        for k, v in fb_cookies.items():
            if k not in cookies:
                cookies[k] = v
        for k, v in fb_exp.items():
            if k not in cookies_exp:
                cookies_exp[k] = v
    if "hatch_sess" not in cookies:
        log("  ! chưa thấy cookie hatch_sess — bỏ qua xuất Noise")
        return None

    vm_id = ""
    need_sync_warmup = (warmup_vm and not async_warmup) or (ensure_vml and not cookies.get("hatch_vml"))
    if need_sync_warmup:
        info = warmup_noise_vm(cookies, cookies_exp=cookies_exp, proxy_raw=proxy_raw, tries=2, timeout=12.0)
        if info.get("cookies"):
            cookies = dict(info["cookies"])
        if info.get("cookies_exp"):
            cookies_exp = dict(info["cookies_exp"])
        vm_id = str(info.get("vm_id") or "")
        vml_tag = ", có hatch_vml" if cookies.get("hatch_vml") else ""
        if vm_id:
            log(f"  + Noise VM sẵn sàng: {vm_id}{vml_tag}")
        else:
            log(f"  + Noise cookie OK (VM status: {info.get('status')}{vml_tag})")

    rec = save_noise_account(
        json_path=json_path,
        txt_path=txt_path,
        label=label,
        cookies=cookies,
        cookies_exp=cookies_exp,
        invite=invite,
        gmail=gmail,
        vm_id=vm_id,
        proxy=proxy_raw,
    )
    if rec is not None and warmup_vm and async_warmup and not need_sync_warmup:
        cookies_copy = dict(cookies)
        exp_copy = dict(cookies_exp)

        def _bg_warmup() -> None:
            try:
                info = warmup_noise_vm(cookies_copy, cookies_exp=exp_copy, proxy_raw=proxy_raw, tries=2)
                got_vm = str(info.get("vm_id") or "")
                upd_c = dict(info.get("cookies") or cookies_copy)
                upd_e = dict(info.get("cookies_exp") or exp_copy)
                if got_vm or upd_c.get("hatch_vml"):
                    save_noise_account(
                        json_path=json_path,
                        txt_path=txt_path,
                        label=label,
                        cookies=upd_c,
                        cookies_exp=upd_e,
                        invite=invite,
                        gmail=gmail,
                        vm_id=got_vm,
                        proxy=proxy_raw,
                    )
            except Exception:
                pass

        threading.Thread(target=_bg_warmup, daemon=True).start()
    if rec is not None:
        log(f"  + đã xuất cookie Noise ({len(cookies)} cookies, id={rec['id']}) -> {os.path.basename(json_path)}")
    return rec


def export_existing_states(
    states_dir: str,
    json_path: str,
    txt_path: str,
    warmup_vm: bool = False,
    log: Log | None = None,
) -> int:
    """Quet toan bo logs/states/*.json da luu truoc do va xuat sang file Noise."""
    log = log or (lambda *_: None)
    if not os.path.isdir(states_dir):
        return 0
    exported = 0
    for name in sorted(os.listdir(states_dir)):
        if not name.lower().endswith(".json"):
            continue
        fpath = os.path.join(states_dir, name)
        try:
            data = json.load(open(fpath, "r", encoding="utf-8"))
        except Exception:
            continue
        raw = data.get("cookies") if isinstance(data, dict) else None
        if not isinstance(raw, list):
            continue
        cookies, cookies_exp = extract_muse_cookies(raw)
        if "hatch_sess" not in cookies:
            continue
        label = name[:-5]
        vm_id = ""
        if warmup_vm:
            info = warmup_noise_vm(cookies, tries=1)
            vm_id = str(info.get("vm_id") or "")
        rec = save_noise_account(
            json_path=json_path,
            txt_path=txt_path,
            label=label,
            cookies=cookies,
            cookies_exp=cookies_exp,
            gmail=label,
            vm_id=vm_id,
        )
        if rec is not None:
            exported += 1
    log(f"[NOISE EXPORT] Đã xuất {exported} tài khoản từ {states_dir} -> {os.path.basename(json_path)}")
    return exported
