# -*- coding: utf-8 -*-
"""muse_reg_http — Đăng ký & kích hoạt trọn gói Muse (Meta AI) bằng PURE-HTTP (curl_cffi).

Luồng trọn gói trong cùng 1 phiên (cùng IP + vân tay TLS + cookies):
  0) Seed cookies (GET /, GET /api/consent/status)
  1) POST /api/auth/native/restart -> csrf_token
  2) POST /api/auth/native/send-otp -> gửi mã 6 số
  3) doc_otp_fn(email) -> nhận OTP 6 số
  4) POST /api/auth/native/confirm-otp -> tos.content_version
  5) POST /api/auth/native/register-completion -> cookie hatch_sess + auth_meta_session.frl_access_token
  6) POST /api/hatch/accept-tos -> kích hoạt tài khoản (vượt disclosure)
  7) POST /api/hatch/lease-vm -> cấp phát VM (vmName / gatewayUrl)
  8) POST /api/hatch/invite (không body) -> tạo & lấy mã mời 6 ký tự
  9) POST /api/hatch/invite-code/redeem -> quy đổi mã lời mời nhận 1B token
"""
import inspect
import json
import random
import re
import threading
import time
import uuid
from curl_cffi import requests as rq

BASE = "https://muse.ai"
INVITE_CODE_RE = re.compile(r"^[A-Z0-9]{6}$")

_FN = [
    "Travis", "Gordon", "Melissa", "Brandon", "Sheila", "Derek", "Naomi", "Clifford",
    "Harold", "Rita", "Vincent", "Paula", "Marcus", "Diane", "Keith", "Lorraine",
    "Glenn", "Tanya", "Roger", "Bethany", "Owen", "Hannah", "Nathan", "Claire",
    "Lucas", "Audrey", "Trevor", "Valerie", "Caleb", "Megan",
]
_LN = [
    "Whitfield", "Barnes", "Lindqvist", "Okafor", "Castellano", "Pearson", "Mueller",
    "Donovan", "Abernathy", "Vance", "Holloway", "Reyes", "Sutton", "Delgado",
    "Fletcher", "Nakamura", "Callahan", "Mercer", "Keller", "Whitaker", "Preston",
    "Thornton", "Gallagher", "Ramirez", "Dalton", "Sinclair",
]

# --- vân tay: mỗi lần tạo 1 bộ (impersonate đời + header khớp) ---
_FP_BANK = [
    {
        "imp": "chrome146",
        "v": "146",
        "plat": '"Windows"',
        "sec_ch_ua": '"Chromium";v="146", "Google Chrome";v="146", "Not-A.Brand";v="99"',
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
    },
    {
        "imp": "chrome142",
        "v": "142",
        "plat": '"Windows"',
        "sec_ch_ua": '"Chromium";v="142", "Google Chrome";v="142", "Not_A Brand";v="99"',
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    },
    {
        "imp": "chrome136",
        "v": "136",
        "plat": '"macOS"',
        "sec_ch_ua": '"Chromium";v="136", "Google Chrome";v="136", "Not.A/Brand";v="99"',
        "ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
    },
    {
        "imp": "chrome131",
        "v": "131",
        "plat": '"Windows"',
        "sec_ch_ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    },
    {
        "imp": "chrome124",
        "v": "124",
        "plat": '"Windows"',
        "sec_ch_ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    },
]

_FP_CACHE_LOCK = threading.Lock()
_AVAILABLE_FPS = None

_DISCLOSURE_TEXT = (
    "By using this product, you agree to the Muse Terms, which contains important "
    "information about your rights and responsibilities. Muse is subject to Meta’s AI "
    "Terms and the Meta Privacy Policy."
)


def _imp_kha_dung(imp):
    try:
        s = rq.Session(impersonate=imp)
        s.close()
        return True
    except Exception:
        return False


def available_fps():
    """Return cached list of fingerprints supported by the installed curl_cffi."""
    global _AVAILABLE_FPS
    if _AVAILABLE_FPS is not None:
        return list(_AVAILABLE_FPS)
    with _FP_CACHE_LOCK:
        if _AVAILABLE_FPS is None:
            avail = [f for f in _FP_BANK if _imp_kha_dung(f["imp"])]
            if not avail:
                fallback = dict(_FP_BANK[-1])
                fallback["imp"] = "chrome"
                avail = [fallback]
            _AVAILABLE_FPS = avail
        return list(_AVAILABLE_FPS)


def chon_fp(fp=None):
    """Chọn 1 vân tay khả dụng (impersonate lib hỗ trợ). None = ngẫu nhiên."""
    if fp and _imp_kha_dung(fp["imp"]):
        return dict(fp)
    avail = available_fps()
    return dict(random.choice(avail))


def _cookie_http_only(cookie) -> bool:
    rest = getattr(cookie, "_rest", None) or {}
    for key in ("HttpOnly", "httponly", "http_only"):
        if key in rest:
            val = rest.get(key)
            if isinstance(val, str):
                return val.strip().lower() in ("true", "1", "yes")
            return bool(val)
    return False


def _extract_cookie_list(jar):
    """Preserve full cookie attributes (domain, path, expires, secure, httpOnly)."""
    items = []
    for c in jar:
        item = {
            "name": c.name,
            "value": c.value,
            "domain": getattr(c, "domain", "") or ".muse.ai",
            "path": getattr(c, "path", "") or "/",
            "secure": bool(getattr(c, "secure", False)),
            "httpOnly": _cookie_http_only(c),
        }
        exp = getattr(c, "expires", None)
        if exp is not None:
            item["expirationDate"] = exp
        items.append(item)
    return items


def _has_frl_token(rc_raw):
    if not isinstance(rc_raw, dict):
        return False
    if rc_raw.get("frl_access_token") or rc_raw.get("access_token"):
        return True
    ams = rc_raw.get("auth_meta_session")
    if isinstance(ams, dict) and ams.get("frl_access_token"):
        return True
    return False


def _meta_frl_token(raw):
    if not isinstance(raw, dict):
        return ""
    token = str(raw.get("frl_access_token") or "").strip()
    if token:
        return token
    ams = raw.get("auth_meta_session")
    if isinstance(ams, dict):
        return str(ams.get("frl_access_token") or "").strip()
    return ""


def _tos_content_version(raw):
    """Tim tos content_version o response confirm-otp / decline-ntp-upsell."""
    if not isinstance(raw, dict):
        return ""
    candidates = [raw.get("tos"), raw.get("completion_tos"), raw.get("completionTos")]
    ntp = raw.get("ntp_upsell")
    if isinstance(ntp, dict):
        candidates.append(ntp.get("tos"))
        for key in ("decline", "offer"):
            child = ntp.get(key)
            if isinstance(child, dict):
                candidates.append(child.get("tos"))
    for tos in candidates:
        if not isinstance(tos, dict):
            continue
        for key in ("content_version", "contentVersion", "version"):
            value = tos.get(key)
            if value:
                return str(value)
    return ""


def bootstrap_meta_session(sess, fp, imp, raw, log=lambda m: None):
    """POST auth.meta.com/hatch/session/bootstrap/ -> set .auth.meta.com cookies.

    Native registration only talks to muse.ai, so the Meta Accounts Center
    session used by the contact-email step is minted here.
    """
    token = _meta_frl_token(raw)
    if not token:
        return False, "no_frl_token"
    try:
        r = sess.post(
            "https://auth.meta.com/hatch/session/bootstrap/",
            data={"frl_access_token": token},
            headers={
                "Origin": BASE,
                "Referer": BASE + "/",
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Upgrade-Insecure-Requests": "1",
                "Sec-Fetch-Site": "cross-site",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-User": "?1",
                "User-Agent": fp.get("ua", ""),
                "sec-ch-ua": fp.get("sec_ch_ua", ""),
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": fp.get("plat", '"Windows"'),
            },
            impersonate=imp,
            allow_redirects=True,
            timeout=25,
        )
        final_url = str(getattr(r, "url", "") or "").lower()
        meta_cookies = sorted(
            {
                f"{(getattr(c, 'domain', '') or '').lower()}|{getattr(c, 'name', '')}"
                for c in sess.cookies.jar
                if (getattr(c, "domain", "") or "").lower().endswith(("meta.com", "facebook.com"))
            }
        )
        log(f"Meta session bootstrap: HTTP {r.status_code}, cookies META/FB={len(meta_cookies)}")
        if "checkpoint" in final_url or "/blocked" in final_url:
            return False, f"checkpoint_http_{r.status_code}"
        return True, f"http_{r.status_code}"
    except Exception as exc:
        return False, f"{type(exc).__name__}:{str(exc)[:80]}"


class KetQua:
    def __init__(self):
        self.ok = False
        self.buoc = ""
        self.ly_do = ""
        self.email = ""
        self.bday = ""
        self.region = ""
        self.fp = ""
        self.cookies = {}
        self.cookie_list = []
        self.rc_raw = {}
        self.chi_tiet = {}
        # Trạng thái hậu đăng ký (pure-HTTP)
        self.activated = False
        self.checkpoint = False
        self.vm_id = ""
        self.gateway_url = ""
        self.invite_code = ""
        self.redeemed = False
        self.redeemed_code = ""

    def __repr__(self):
        return (
            "KetQua(ok=%s act=%s inv=%s red=%s vm=%s buoc=%s ly_do=%s)"
            % (self.ok, self.activated, self.invite_code, self.redeemed, self.vm_id[:8], self.buoc, self.ly_do)
        )


def _call_otp_fn(doc_otp_fn, email, cho_otp_giay, stop_event):
    """Call doc_otp_fn supporting 1-arg (email), 2-arg (email, timeout), or 3-arg (email, timeout, stop_event)."""
    try:
        sig = inspect.signature(doc_otp_fn)
        params = [
            p for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        n = len(params)
    except Exception:
        n = 1
        has_varargs = False

    if has_varargs or n >= 3:
        return doc_otp_fn(email, cho_otp_giay, stop_event)
    if n == 2:
        return doc_otp_fn(email, cho_otp_giay)
    return doc_otp_fn(email)


def _build_hatch_headers(f, referer=BASE + "/", json_ct=True):
    sec_ch_ua = f.get(
        "sec_ch_ua",
        '"Chromium";v="%s", "Google Chrome";v="%s", "Not?A_Brand";v="24"' % (f["v"], f["v"]),
    )
    h = {
        "sec-ch-ua": sec_ch_ua,
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": f["plat"],
        "accept": "*/*",
        "origin": BASE,
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "referer": referer,
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": "en-US,en;q=0.9",
        "priority": "u=1, i",
        "user-agent": f["ua"],
    }
    if json_ct:
        h["content-type"] = "application/json"
    return h


def run_post_register_steps(
    s,
    f,
    imp,
    kq,
    do_activate=True,
    do_lease_vm=True,
    do_invite=True,
    do_redeem=True,
    ref_code_fn=None,
    log=lambda m: None,
    notify=lambda step, detail="": None,
    stop_event=None,
):
    """Chạy tiếp 4 bước pure-HTTP ngay trên Session đã đăng ký:
    accept-tos -> lease-vm -> POST /api/hatch/invite -> POST /api/hatch/invite-code/redeem."""

    def stopped():
        return bool(stop_event is not None and stop_event.is_set())

    def safe_json(r):
        try:
            return r.json() if r.text else {}
        except Exception:
            return {}

    # 6) GET /access/disclosure (nâng cấp cookie hatch_sess) -> POST /api/hatch/accept-tos
    if do_activate and not stopped():
        notify("accept-tos", "Mở disclosure & kích hoạt")
        try:
            disc_hdrs = {
                "sec-ch-ua": f.get(
                    "sec_ch_ua",
                    '"Chromium";v="%s", "Google Chrome";v="%s", "Not?A_Brand";v="24"' % (f["v"], f["v"]),
                ),
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": f["plat"],
                "upgrade-insecure-requests": "1",
                "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "sec-fetch-site": "same-origin",
                "sec-fetch-mode": "navigate",
                "sec-fetch-dest": "document",
                "referer": BASE + "/",
                "accept-encoding": "gzip, deflate, br, zstd",
                "accept-language": "en-US,en;q=0.9",
                "user-agent": f["ua"],
            }
            s.get(
                BASE + "/access/disclosure",
                headers=disc_hdrs,
                impersonate=imp,
                allow_redirects=True,
                timeout=25,
                default_headers=False,
            )
        except Exception as exc:
            log(f"GET /access/disclosure lỗi tạm: {type(exc).__name__}: {str(exc)[:80]}")

        tos_body = {
            "saw_meta_ai_tos": True,
            "client_request_timestamp": str(int(time.time())),
            "entry_point": "web_onboarding_flow",
            "nux_type": "ROW",
            "disclosure_version": "v1",
            "disclosure_text": _DISCLOSURE_TEXT,
        }
        r = s.post(
            BASE + "/api/hatch/accept-tos",
            headers=_build_hatch_headers(f, referer=BASE + "/access/disclosure", json_ct=True),
            json=tos_body,
            impersonate=imp,
            timeout=25,
            default_headers=False,
        )
        j = safe_json(r)
        if r.ok and isinstance(j, dict) and j.get("success") is True:
            kq.activated = True
            log("accept-tos OK (đã kích hoạt)")
        else:
            err_type = j.get("type") if isinstance(j, dict) else ""
            if err_type == "checkpointRequired":
                kq.checkpoint = True
                kq.chi_tiet["checkpoint_url"] = j.get("checkpoint_url", "")
                kq.chi_tiet["activate_err"] = "checkpointRequired"
                log("accept-tos bị checkpointRequired -> bỏ qua bước hậu kỳ")
                return kq
            kq.chi_tiet["activate_err"] = f"HTTP {r.status_code} {err_type or str(j)[:120]}"
            log(f"accept-tos chưa OK: {kq.chi_tiet['activate_err']}")
            # Nếu không kích hoạt được thì thử kiểm tra xem đã kích hoạt sẵn chưa qua GET /api/hatch/invite
            r_chk = s.get(
                BASE + "/api/hatch/invite",
                headers=_build_hatch_headers(f, referer=BASE + "/", json_ct=False),
                impersonate=imp,
                timeout=20,
                default_headers=False,
            )
            j_chk = safe_json(r_chk)
            if r_chk.ok and isinstance(j_chk, dict) and j_chk.get("invite_state"):
                kq.activated = True
                log("Tài khoản đã ở trạng thái kích hoạt sẵn")
            else:
                if isinstance(j_chk, dict) and j_chk.get("type") == "checkpointRequired":
                    kq.checkpoint = True
                    kq.chi_tiet["checkpoint_url"] = j_chk.get("checkpoint_url", "")
                return kq

    # 7) lease-vm (cấp VM standard)
    if do_lease_vm and kq.activated and not stopped():
        notify("lease-vm", "Cấp phát VM")
        try:
            r = s.post(
                BASE + "/api/hatch/lease-vm",
                headers=_build_hatch_headers(f, referer=BASE + "/", json_ct=True),
                json={"vmType": "standard"},
                impersonate=imp,
                timeout=25,
                default_headers=False,
            )
            j = safe_json(r)
            if r.ok and isinstance(j, dict):
                kq.vm_id = str(j.get("vmName") or j.get("vm_id") or "").strip()
                kq.gateway_url = str(j.get("gatewayUrl") or "").strip()
            if not kq.vm_id:
                rs = s.get(
                    BASE + "/api/session",
                    headers=_build_hatch_headers(f, referer=BASE + "/", json_ct=False),
                    impersonate=imp,
                    timeout=20,
                    default_headers=False,
                )
                js = safe_json(rs)
                if rs.ok and isinstance(js, dict):
                    kq.vm_id = str(
                        js.get("vm_id")
                        or ((js.get("cvm_eligibility") or {}).get("defaultVm") or {}).get("vmId")
                        or ""
                    ).strip()
                    if not kq.gateway_url:
                        kq.gateway_url = str(js.get("endpoint_url") or "").strip()
            if kq.vm_id:
                log(f"lease-vm OK (vm={kq.vm_id[:12]}...)")
            else:
                log(f"lease-vm chưa ra vm_id (HTTP {r.status_code})")
        except Exception as exc:
            log(f"lease-vm lỗi tạm: {type(exc).__name__}: {str(exc)[:80]}")

    # 8) Lấy mã mời 6 ký tự (POST /api/hatch/invite KHÔNG body & KHÔNG content-type!)
    if do_invite and kq.activated and not stopped():
        notify("get-invite", "Tạo & lấy mã mời")
        for attempt in range(2):
            try:
                r = s.post(
                    BASE + "/api/hatch/invite",
                    headers=_build_hatch_headers(f, referer=BASE + "/", json_ct=False),
                    impersonate=imp,
                    timeout=20,
                    default_headers=False,
                )
                j = safe_json(r)
                code = str(j.get("code") or "").strip().upper() if (r.ok and isinstance(j, dict)) else ""
                if INVITE_CODE_RE.match(code):
                    kq.invite_code = code
                    kq.chi_tiet["invite_max_uses"] = j.get("max_uses")
                    log(f"Lấy mã mời OK: {code}")
                    break
                # Fallback GET /api/hatch/invite
                rg = s.get(
                    BASE + "/api/hatch/invite",
                    headers=_build_hatch_headers(f, referer=BASE + "/", json_ct=False),
                    impersonate=imp,
                    timeout=20,
                    default_headers=False,
                )
                jg = safe_json(rg)
                code_g = str(jg.get("code") or "").strip().upper() if (rg.ok and isinstance(jg, dict)) else ""
                if INVITE_CODE_RE.match(code_g):
                    kq.invite_code = code_g
                    kq.chi_tiet["invite_max_uses"] = jg.get("max_uses")
                    log(f"Lấy mã mời (GET) OK: {code_g}")
                    break
            except Exception as exc:
                log(f"Lấy mã mời lỗi (lần {attempt + 1}): {type(exc).__name__}: {str(exc)[:80]}")
            if attempt == 0 and not stopped():
                time.sleep(1.5)

    # 9) Quy đổi mã mời nhận 1B token
    if do_redeem and kq.activated and ref_code_fn is not None and not stopped():
        try:
            ref_code = (ref_code_fn() or "").strip().upper()
        except Exception:
            ref_code = ""
        if ref_code and not INVITE_CODE_RE.match(ref_code):
            log(f"Bỏ qua mã quy đổi không hợp lệ: {ref_code}")
            ref_code = ""
        if ref_code and kq.invite_code and ref_code == kq.invite_code:
            log(f"Bỏ qua quy đổi vì trùng mã của chính tài khoản ({ref_code})")
            ref_code = ""
        if ref_code:
            notify("redeem-1b", f"Quy đổi {ref_code}")
            try:
                r = s.post(
                    BASE + "/api/hatch/invite-code/redeem",
                    headers=_build_hatch_headers(f, referer=BASE + "/", json_ct=True),
                    json={"code": ref_code, "supportsRedemptionStatus": True},
                    impersonate=imp,
                    timeout=20,
                    default_headers=False,
                )
                j = safe_json(r)
                if r.ok and isinstance(j, dict) and j.get("success") is True:
                    kq.redeemed = True
                    kq.redeemed_code = ref_code
                    kq.chi_tiet["redemption_status"] = j.get("redemptionStatus", "redeemed")
                    log(f"Quy đổi +1B token OK (mã {ref_code})")
                else:
                    kq.chi_tiet["redeem_err"] = f"HTTP {r.status_code} {str(j)[:120]}"
                    log(f"Quy đổi mã {ref_code} thất bại: {kq.chi_tiet['redeem_err']}")
            except Exception as exc:
                kq.chi_tiet["redeem_err"] = f"{type(exc).__name__}: {str(exc)[:80]}"
                log(f"Quy đổi mã {ref_code} lỗi: {kq.chi_tiet['redeem_err']}")

    # Cập nhật lại cookie jar (có thể thêm hatch_gw / hatch_vml sau khi lease VM)
    try:
        ck = {c.name: c.value for c in s.cookies.jar}
        if ck:
            kq.cookies = ck
            kq.cookie_list = _extract_cookie_list(s.cookies.jar)
    except Exception:
        pass
    return kq


def activate_saved_account(
    cookie_list,
    cookies_dict,
    proxy=None,
    fp=None,
    do_activate=True,
    do_lease_vm=True,
    do_invite=True,
    do_redeem=True,
    ref_code_fn=None,
    log=lambda m: None,
    stop_event=None,
):
    """Chạy hậu kỳ (accept-tos -> lease-vm -> invite -> redeem 1B) cho 1 tài khoản đã lưu."""
    kq = KetQua()
    f = chon_fp(fp)
    imp = f["imp"]
    kq.fp = imp
    s = rq.Session(impersonate=imp)
    if proxy:
        s.proxies = {"http": proxy, "https": proxy}
    try:
        if cookie_list:
            for c in cookie_list:
                try:
                    s.cookies.set(c["name"], c["value"], domain=c.get("domain", ".muse.ai"))
                except Exception:
                    pass
        elif cookies_dict:
            for k, v in cookies_dict.items():
                try:
                    s.cookies.set(k, v, domain=".muse.ai")
                except Exception:
                    pass
        kq.cookies = dict(cookies_dict or {})
        kq.cookie_list = list(cookie_list or [])
        kq.ok = "hatch_sess" in kq.cookies
        run_post_register_steps(
            s,
            f,
            imp,
            kq,
            do_activate=do_activate,
            do_lease_vm=do_lease_vm,
            do_invite=do_invite,
            do_redeem=do_redeem,
            ref_code_fn=ref_code_fn,
            log=log,
            stop_event=stop_event,
        )
        return kq
    finally:
        try:
            s.close()
        except Exception:
            pass


def dang_ky(
    email,
    doc_otp_fn,
    region="US",
    proxy=None,
    fp=None,
    bday=None,
    cho_otp_giay=150,
    log=lambda m: None,
    seed_cookies=None,
    stop_event=None,
    step_cb=None,
    auto_activate=False,
    auto_lease_vm=False,
    auto_get_invite=False,
    auto_redeem=False,
    ref_code_fn=None,
    name_fn=None,
):
    """Đăng ký 1 tài khoản Muse (và tùy chọn kích hoạt + cấp VM + lấy mã mời + quy đổi 1B token)."""
    kq = KetQua()
    kq.email = email
    kq.region = region
    f = chon_fp(fp)
    imp = f["imp"]
    kq.fp = imp
    wf = str(uuid.uuid4())
    bday = bday or "%04d-%02d-%02d" % (
        random.randint(1990, 2001),
        random.randint(1, 12),
        random.randint(1, 28),
    )
    kq.bday = bday
    sec_ch_ua = f.get(
        "sec_ch_ua",
        '"Chromium";v="%s", "Google Chrome";v="%s", "Not?A_Brand";v="24"' % (f["v"], f["v"]),
    )

    def notify(step, detail=""):
        kq.buoc = step
        if step_cb:
            try:
                step_cb(step, detail)
            except Exception:
                pass

    def stopped():
        return bool(stop_event is not None and stop_event.is_set())

    s = rq.Session(impersonate=imp)
    if proxy:
        s.proxies = {"http": proxy, "https": proxy}

    def H_get(is_api=False):
        h = {
            "sec-ch-ua": sec_ch_ua,
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": f["plat"],
            "accept-encoding": "gzip, deflate, br, zstd",
            "accept-language": "en-US,en;q=0.9",
            "user-agent": f["ua"],
        }
        if is_api:
            h.update({
                "accept": "*/*",
                "sec-fetch-site": "same-origin",
                "sec-fetch-mode": "cors",
                "sec-fetch-dest": "empty",
                "referer": BASE + "/",
                "x-hatch-waterfall-id": wf,
            })
        else:
            h.update({
                "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "upgrade-insecure-requests": "1",
                "sec-fetch-site": "none",
                "sec-fetch-mode": "navigate",
                "sec-fetch-user": "?1",
                "sec-fetch-dest": "document",
            })
        return h

    entry_point = "login_home"

    def H(csrf=None, entry=False):
        h = {
            "sec-ch-ua": sec_ch_ua,
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": f["plat"],
            "accept": "*/*",
            "content-type": "application/json",
            "x-hatch-waterfall-id": wf,
            "origin": BASE,
            "sec-fetch-site": "same-origin",
            "sec-fetch-mode": "cors",
            "sec-fetch-dest": "empty",
            "referer": BASE + "/",
            "accept-encoding": "gzip, deflate, br, zstd",
            "accept-language": "en-US,en;q=0.9",
            "priority": "u=1, i",
            "user-agent": f["ua"],
        }
        if csrf:
            h["x-hatch-csrf-token"] = csrf
        if entry:
            h["x-hatch-caa-reg-entry-point"] = entry_point
        return h

    def post(path, body, csrf=None, entry=False):
        return s.post(
            BASE + path,
            headers=H(csrf, entry),
            json=body,
            impersonate=imp,
            timeout=40,
            default_headers=False,
        )

    def fail(buoc, ly_do, r=None):
        kq.buoc = buoc
        kq.ly_do = ly_do
        if r is not None:
            kq.chi_tiet["status"] = r.status_code
            try:
                kq.chi_tiet["resp"] = re.sub(r"[A-Za-z0-9_\-]{28,}", "<tok>", r.text)[:200]
            except Exception:
                pass
        return kq

    def finish_authenticated(raw, buoc, login_flow=False):
        """Chot phien sau register-completion hoac login completion."""
        ck = {c.name: c.value for c in s.cookies.jar}
        if login_flow and "hatch_sess" not in ck:
            redirect_to = str((raw or {}).get("redirect_to") or "/").strip() or "/"
            if redirect_to.startswith("/"):
                target = BASE + redirect_to
            elif redirect_to.startswith(BASE + "/"):
                target = redirect_to
            else:
                target = BASE + "/"
            try:
                s.get(
                    target,
                    headers=H_get(False),
                    impersonate=imp,
                    allow_redirects=True,
                    timeout=25,
                    default_headers=False,
                )
            except Exception as exc:
                log(f"  ! login redirect lỗi: {type(exc).__name__}: {str(exc)[:80]}")
            ck = {c.name: c.value for c in s.cookies.jar}
        kq.cookies = ck
        kq.cookie_list = _extract_cookie_list(s.cookies.jar)
        kq.rc_raw = raw if isinstance(raw, dict) else {}
        kq.chi_tiet["rc_keys"] = list(raw.keys()) if isinstance(raw, dict) else None
        kq.chi_tiet["has_frl_token"] = _has_frl_token(kq.rc_raw)
        kq.buoc = buoc
        if login_flow:
            kq.chi_tiet["login_flow"] = True
        kq.ok = "hatch_sess" in ck
        if not kq.ok:
            kq.ly_do = "khong_hatch_sess"
            return kq
        kq.chi_tiet["hatch"] = sorted(k for k in ck if k.startswith("hatch"))

        meta_ok, meta_detail = bootstrap_meta_session(s, f, imp, kq.rc_raw, log)
        kq.chi_tiet["meta_bootstrap"] = meta_detail
        if not meta_ok:
            log(f"Meta session bootstrap chưa OK: {meta_detail}")
        # Bootstrap co the sinh cookie .auth.meta.com/.facebook.com; giu lai
        # cho trinh duyet ke ca khi buoc hai ky sau bi chan/early-return.
        try:
            kq.cookies = {c.name: c.value for c in s.cookies.jar}
            kq.cookie_list = _extract_cookie_list(s.cookies.jar)
        except Exception:
            pass

        if auto_activate or auto_lease_vm or auto_get_invite or auto_redeem:
            run_post_register_steps(
                s,
                f,
                imp,
                kq,
                do_activate=bool(auto_activate or auto_lease_vm or auto_get_invite or auto_redeem),
                do_lease_vm=bool(auto_lease_vm),
                do_invite=bool(auto_get_invite),
                do_redeem=bool(auto_redeem),
                ref_code_fn=ref_code_fn,
                log=log,
                notify=notify,
                stop_event=stop_event,
            )
        return kq

    try:
        if stopped():
            return fail("cancelled", "dung_boi_nguoi_dung")

        # 0) seed cookie
        notify("seed", "GET / & consent")
        s.get(BASE + "/", headers=H_get(False), impersonate=imp, timeout=30, default_headers=False)
        s.get(BASE + "/api/consent/status", headers=H_get(True), impersonate=imp, timeout=30, default_headers=False)
        if seed_cookies:
            for _ck, _cv in seed_cookies.items():
                for _dom in (".muse.ai", ".meta.com"):
                    try:
                        s.cookies.set(_ck, _cv, domain=_dom)
                    except Exception:
                        pass

        if stopped():
            return fail("cancelled", "dung_boi_nguoi_dung")

        # 1) session seed + native auth restart. The web client always starts
        #    a fresh attempt with POST /api/auth/native/restart {"resume": false}.
        notify("bootstrap", "GET bootstrap + restart flow")
        rb = s.get(
            BASE + "/api/auth/native/bootstrap",
            headers=H_get(True),
            impersonate=imp,
            timeout=30,
            default_headers=False,
        )
        jb = {}
        try:
            jb = rb.json() or {}
        except Exception:
            jb = {}
        csrf = str(jb.get("csrf_token") or "").strip()
        flow_state = str(jb.get("flow_state") or "").strip()
        kq.chi_tiet["bootstrap_http"] = rb.status_code
        r = post("/api/auth/native/restart", {"resume": False})
        jr = {}
        if r.ok:
            try:
                jr = r.json() or {}
            except Exception:
                jr = {}
        restart_csrf = str(jr.get("csrf_token") or "").strip()
        if restart_csrf:
            csrf = restart_csrf
            flow_state = str(jr.get("flow_state") or flow_state).strip()
        kq.chi_tiet["restart_http"] = r.status_code
        kq.chi_tiet["flow_state"] = flow_state
        if not csrf:
            return fail("bootstrap", f"bootstrap={rb.status_code} restart={r.status_code} khong_csrf", r)

        if stopped():
            return fail("cancelled", "dung_boi_nguoi_dung")

        # 2) send-otp
        notify("send-otp", email)
        r = post("/api/auth/native/send-otp", {"contact_point": email, "region": region}, csrf, True)
        j = {}
        if r.ok:
            try:
                j = r.json() or {}
            except Exception:
                j = {}
        kq.chi_tiet["has_muse_account"] = j.get("has_muse_account")
        ntp_expected = bool(j.get("ntp_upsell_expected"))
        kq.chi_tiet["ntp_upsell_expected"] = ntp_expected
        if not r.ok or j.get("registration_state") != "otp_sent":
            return fail("send-otp", "state=%s" % j.get("registration_state"), r)
        if ntp_expected:
            entry_point = "ntp_upsell"
        log("send-otp OK (has_acc=%s, ntp_upsell=%s), chờ OTP..." % (j.get("has_muse_account"), ntp_expected))

        if stopped():
            return fail("cancelled", "dung_boi_nguoi_dung")

        # 3) đọc OTP
        notify("wait-otp", "Chờ mã 6 số")
        otp = _call_otp_fn(doc_otp_fn, email, cho_otp_giay, stop_event)
        if stopped():
            return fail("cancelled", "dung_boi_nguoi_dung")
        if not (otp and re.fullmatch(r"\d{6}", str(otp).strip())):
            return fail("doc-otp", "khong_doc_duoc_otp")
        otp = str(otp).strip()
        log("Nhận OTP %s -> confirm-otp..." % otp)

        # 4) confirm-otp
        notify("confirm-otp", "OTP=" + otp)
        r = post(
            "/api/auth/native/confirm-otp",
            {
                "otp_code": otp,
                "remember_device": True,
                "security_key_related_origins": True,
            },
            csrf,
            True,
        )
        j = {}
        if r.ok:
            try:
                j = r.json() or {}
            except Exception:
                j = {}
        state = str(j.get("registration_state") or "")
        kq.chi_tiet["confirm_state"] = state
        tcv = _tos_content_version(j)
        if r.ok and state == "ntp_upsell":
            # Tai khoan Meta cu -> web client bam "Tạo tài khoản mới":
            # POST /native/decline-ntp-upsell, sau do nhan completion_required.
            entry_point = "ntp_upsell"
            kq.chi_tiet["ntp_upsell"] = True
            log("confirm-otp: ntp_upsell -> decline để tạo tài khoản mới")
            rd = post("/api/auth/native/decline-ntp-upsell", {}, csrf, True)
            jd = {}
            if rd.ok:
                try:
                    jd = rd.json() or {}
                except Exception:
                    jd = {}
            state_d = str(jd.get("registration_state") or "")
            kq.chi_tiet["decline_http"] = rd.status_code
            kq.chi_tiet["decline_state"] = state_d
            if rd.ok and state_d == "completion_required":
                j = jd
                state = state_d
                tcv = tcv or _tos_content_version(jd)
            else:
                return fail(
                    "decline-ntp-upsell",
                    f"need_browser:ntp_upsell_{rd.status_code}_{state_d or 'unknown'}",
                    rd,
                )
        if not r.ok:
            return fail("confirm-otp", "state=%s" % (state or "None"), r)
        if state == "account_selection_required":
            return fail("confirm-otp", "need_browser:account_selection_required", r)
        if not state and (j.get("auth_meta_session") or j.get("redirect_to")):
            # Tai khoan/Meta da ton tai: confirm-otp ket thuc dang nhap, khong co
            # registration_state. Xu ly tiep nhu phien da xac thuc thay vi day sang Chrome.
            log("confirm-otp: đăng nhập hoàn tất (tài khoản đã tồn tại) -> lấy phiên & invite")
            return finish_authenticated(j, "login-completion", login_flow=True)
        if state != "completion_required":
            return fail("confirm-otp", "state=%s" % (state or "None"), r)
        if not tcv:
            return fail("confirm-otp", "need_browser:missing_tos", r)

        if stopped():
            return fail("cancelled", "dung_boi_nguoi_dung")

        # 5) register-completion
        fn = ln = ""
        if name_fn is not None:
            try:
                fn_raw, ln_raw = name_fn()
                fn, ln = str(fn_raw).strip(), str(ln_raw).strip()
            except Exception:
                fn = ln = ""
        if not fn or not ln:
            fn = random.choice(_FN)
            ln = random.choice(_LN)
        kq.chi_tiet["name"] = fn + " " + ln
        notify("register-completion", kq.chi_tiet["name"])
        r = post(
            "/api/auth/native/register-completion",
            {
                "date_of_birth": bday,
                "first_name": fn,
                "last_name": ln,
                "tos_content_version": tcv,
                "remember_device": True,
            },
            csrf,
            True,
        )
        j = {}
        try:
            j = r.json() or {}
        except Exception:
            j = {}

        if r.status_code == 200:
            return finish_authenticated(j, "register-completion")

        # 403 type: registrationBlocked (email/domain), underageRegistration, checkpointRequired...
        return fail("register-completion", "type=%s" % j.get("type"), r)
    except Exception as e:
        return fail(kq.buoc or "exc", "%s:%s" % (type(e).__name__, str(e)[:120]))
    finally:
        try:
            s.close()
        except Exception:
            pass


def apply_cookies_to_context(context, cookie_list, log=lambda m: None):
    """Nạp cookie jar của curl_cffi vào Playwright context để dùng tiếp phiên."""
    added = 0
    skipped = 0
    for raw in cookie_list or []:
        try:
            name = str(raw.get("name") or "").strip()
            value = str(raw.get("value") or "")
            domain = str(raw.get("domain") or "").strip()
            path = str(raw.get("path") or "/").strip() or "/"
            if not name or not domain:
                skipped += 1
                continue
            item = {
                "name": name,
                "value": value,
                "domain": domain,
                "path": path,
                "secure": bool(raw.get("secure")),
                "httpOnly": bool(raw.get("httpOnly")),
            }
            exp = raw.get("expirationDate")
            if exp is not None:
                try:
                    expf = float(exp)
                    if expf > 0:
                        item["expires"] = expf
                except Exception:
                    pass
            same_site = raw.get("sameSite")
            if same_site not in ("Strict", "Lax", "None"):
                domain_l = domain.lower()
                name_l = name.lower()
                if domain_l.endswith(("meta.com", "facebook.com", "instagram.com")):
                    same_site = "Lax" if name_l == "fs" else "None"
                elif name_l in ("hatch_native_auth_temp", "hatch_native_auth_device") or name_l.startswith("__host-"):
                    same_site = "Strict"
                else:
                    same_site = "Lax"
            if same_site == "None" and not item["secure"]:
                same_site = "Lax"
            item["sameSite"] = same_site
            context.add_cookies([item])
            added += 1
        except Exception as exc:
            skipped += 1
            if skipped <= 5:
                log(f"  ! bỏ cookie HTTP không nạp được: {type(exc).__name__}: {str(exc)[:100]}")
    log(f"  + nạp cookie HTTP vào Chrome: {added} cookie (bỏ qua {skipped})")
    return added


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage: python muse_reg_http.py <email> [proxy]")
        sys.exit(1)
    em = sys.argv[1]
    prx = sys.argv[2] if len(sys.argv) > 2 else None
    k = dang_ky(em, lambda e: None, proxy=prx, cho_otp_giay=1, log=lambda m: print("[log]", m))
    print(json.dumps({"ok": k.ok, "buoc": k.buoc, "ly_do": k.ly_do, "chi_tiet": k.chi_tiet}, ensure_ascii=False))
