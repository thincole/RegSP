"""
Check Captcha trắng Shopee nhanh bằng APTMBrowser Headless + CDP WebSocket thuần.

Không khởi tạo Selenium / ChromeDriver, không mở cửa sổ nổi, chặn tracker & ảnh CDN
nặng qua CDP Network.setBlockedURLs, lắng nghe sự kiện điều hướng thực thời để bắt
`/verify/traffic/error` ("Page Unavailable") ngay khi xuất hiện.
"""
import json
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

import requests
import websocket

import config
from modules.gemlogin_manager import start_profile_headless_cdp, stop_profile
from utils.logger import get_logger

logger = get_logger()

# Chỉ chặn analytics/trackers + media/font + ảnh sản phẩm CDN; giữ nguyên JS, CSS, API, captcha.
_BLOCKED_URLS = [
    "*google-analytics.com*",
    "*googletagmanager.com*",
    "*doubleclick.net*",
    "*connect.facebook.net*",
    "*facebook.com/tr*",
    "*analytics.tiktok.com*",
    "*sentry.io*",
    "*.mp4",
    "*.webm",
    "*.woff",
    "*.woff2",
    "*susercontent.com/file/*",
]

_BAD_CREDENTIAL_HINTS = (
    "sai mật khẩu",
    "mật khẩu không đúng",
    "tài khoản hoặc mật khẩu",
    "incorrect",
    "wrong password",
    "invalid login",
    "không tồn tại",
    "tên đăng nhập hoặc mật khẩu",
    "username or password",
)


def _is_white_captcha_state(url: str, body: str) -> bool:
    u = (url or "").lower()
    b = (body or "").lower()
    if "/verify/traffic/error" in u:
        return True
    if ("page unavailable" in b or "trang không khả dụng" in b or "หน้านี้ไม่พร้อมใช้งาน" in b) and (
        "something went wrong" in b
        or "back to home page" in b
        or "đã xảy ra lỗi" in b
        or "quay lại trang chủ" in b
        or "เกิดข้อผิดพลาด" in b
        or "กลับสู่หน้าหลัก" in b
        or "verify/traffic" in u
    ):
        return True
    return False


def _is_blocked_state(url: str, body: str) -> bool:
    if _is_white_captcha_state(url, body):
        return True
    b = (body or "").lower()
    if (
        "please try again later" in b
        or "verification can't be completed" in b
        or "không thể hoàn tất xác minh" in b
    ):
        return True
    return False


def _is_bad_credentials_text(body: str) -> bool:
    b = (body or "").lower()
    return any(hint in b for hint in _BAD_CREDENTIAL_HINTS)


class _HeadlessHandle:
    """Handle nhẹ đăng ký vào _OPEN_DRIVERS để force_stop_all() đóng ngay khi bấm DỪNG lần 2."""

    def __init__(self, profile_id: str):
        self.profile_id = str(profile_id)
        self._ws = None
        self._lock = threading.Lock()
        self.aborted = threading.Event()

    def attach_ws(self, ws) -> None:
        with self._lock:
            self._ws = ws

    def quit(self) -> None:
        self.aborted.set()
        with self._lock:
            ws = self._ws
            self._ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass


class _CdpSession:
    """Client CDP tối giản trên 1 kết nối WebSocket, giữ toàn bộ event điều hướng/mạng."""

    def __init__(self, ws_url: str, timeout: float = 6.0):
        self.ws = websocket.create_connection(ws_url, timeout=timeout)
        self._seq = 0
        self.saw_white_captcha_url = ""
        self.saw_slider_captcha_url = ""
        self.blocked_api_hits: List[str] = []

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass

    def _on_event(self, msg: Dict) -> None:
        method = msg.get("method")
        if not method:
            return
        params = msg.get("params") or {}
        if method == "Page.frameNavigated":
            frame = params.get("frame") or {}
            # Chỉ xét top-level frame (không có parentId)
            if not frame.get("parentId"):
                url = str(frame.get("url") or "")
                ul = url.lower()
                if "/verify/traffic/error" in ul or "/verify/traffic" in ul:
                    self.saw_white_captcha_url = url
                elif "/verify/captcha" in ul:
                    self.saw_slider_captcha_url = url
        elif method == "Page.navigatedWithinDocument":
            url = str(params.get("url") or "")
            ul = url.lower()
            if "/verify/traffic/error" in ul or "/verify/traffic" in ul:
                self.saw_white_captcha_url = url
            elif "/verify/captcha" in ul:
                self.saw_slider_captcha_url = url
        elif method == "Network.responseReceived":
            resp = params.get("response") or {}
            status = int(resp.get("status") or 0)
            url = str(resp.get("url") or "")
            ul = url.lower()
            if status == 403 and ("/api/v" in ul or "shopee." in ul):
                short = url.split("?", 1)[0]
                if len(self.blocked_api_hits) < 20:
                    self.blocked_api_hits.append(f"{status}:{short}")
            if "/verify/traffic/error" in ul:
                self.saw_white_captcha_url = url

    def call(self, method: str, params: Optional[Dict] = None, timeout: float = 6.0) -> Optional[Dict]:
        self._seq += 1
        req_id = self._seq
        payload = {"id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.ws.send(json.dumps(payload))

        deadline = time.time() + timeout
        while time.time() < deadline:
            rem = max(0.05, min(0.5, deadline - time.time()))
            self.ws.settimeout(rem)
            try:
                raw = self.ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            except Exception:
                return None
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("id") == req_id:
                return msg.get("result")
            self._on_event(msg)
        return None

    def eval_js(self, expr: str, await_promise: bool = False, timeout: float = 6.0):
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": bool(await_promise),
            },
            timeout=timeout,
        )
        if not isinstance(res, dict):
            return None
        val_obj = res.get("result") or {}
        return val_obj.get("value")

    def drain(
        self,
        seconds: float,
        stop_event: Optional[threading.Event] = None,
        abort_event: Optional[threading.Event] = None,
        break_on_white: bool = True,
    ) -> None:
        deadline = time.time() + max(0.0, seconds)
        while time.time() < deadline:
            if (stop_event and stop_event.is_set()) or (abort_event and abort_event.is_set()):
                break
            if break_on_white and self.saw_white_captcha_url:
                break
            rem = max(0.05, min(0.35, deadline - time.time()))
            self.ws.settimeout(rem)
            try:
                raw = self.ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            except Exception:
                break
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            self._on_event(msg)


def _discover_page_ws_url(remote_address: str, timeout: float = 8.0) -> str:
    """Tìm webSocketDebuggerUrl của tab page đầu tiên từ CDP HTTP endpoint."""
    deadline = time.time() + timeout
    url = f"http://{remote_address}/json/list"
    while time.time() < deadline:
        try:
            r = requests.get(url, timeout=2.0)
            if r.status_code == 200:
                targets = r.json() or []
                for t in targets:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        return str(t["webSocketDebuggerUrl"])
        except Exception:
            pass
        time.sleep(0.2)
    return ""


def _read_page_snapshot(cdp: _CdpSession) -> Dict[str, str]:
    raw = cdp.eval_js(
        """
        JSON.stringify({
            url: location.href || '',
            ready: document.readyState || '',
            body: (document.body && document.body.innerText ? document.body.innerText : '').slice(0, 600),
            user: ((document.querySelector('.navbar__username') || document.querySelector('.navbar__link--account') || {}).innerText || '').trim(),
            hasSlider: !!document.querySelector('canvas[draggable="true"], img[draggable="true"]'),
            hasLoginInputs: !!(
                document.querySelector("input[name='loginKey'], input[name='username'], input[type='text']") &&
                document.querySelector("input[name='password'], input[type='password']")
            )
        })
        """,
        timeout=4.0,
    )
    if not raw:
        return {"url": "", "ready": "", "body": "", "user": "", "hasSlider": False, "hasLoginInputs": False}
    try:
        return json.loads(raw)
    except Exception:
        return {"url": "", "ready": "", "body": "", "user": "", "hasSlider": False, "hasLoginInputs": False}


def _fetch_account_info_in_page(cdp: _CdpSession) -> Tuple[Optional[int], str]:
    """
    Gọi /api/v4/account/basic/get_account_info ngay trong ngữ cảnh trang (cookie + proxy thật).
    Trả về (error_code, username_or_uid). (0, 'abc') = đã đăng nhập, (19, '') = chưa đăng nhập.
    """
    raw = cdp.eval_js(
        """
        (async () => {
            try {
                const ctrl = new AbortController();
                const timer = setTimeout(() => ctrl.abort(), 4500);
                const r = await fetch('/api/v4/account/basic/get_account_info', {
                    method: 'GET',
                    credentials: 'include',
                    headers: {
                        'Accept': 'application/json',
                        'X-Requested-With': 'XMLHttpRequest',
                        'X-API-SOURCE': 'pc'
                    },
                    signal: ctrl.signal
                });
                clearTimeout(timer);
                const j = await r.json();
                const d = (j && j.data) ? j.data : {};
                const u = d.username || (d.userid ? ('uid_' + d.userid) : '');
                return JSON.stringify({error: j ? j.error : null, user: String(u || '')});
            } catch (e) {
                return JSON.stringify({error: null, user: '', err: String(e)});
            }
        })()
        """,
        await_promise=True,
        timeout=6.0,
    )
    if not raw:
        return None, ""
    try:
        info = json.loads(raw)
        return info.get("error"), str(info.get("user") or "").strip()
    except Exception:
        return None, ""


def _cdp_fill_input(cdp: _CdpSession, css_selector: str, value: str) -> bool:
    """Điền ô React input qua CDP focus + select-all + Input.insertText, fallback native setter."""
    focused = cdp.eval_js(
        f"""
        (() => {{
            const el = document.querySelector({json.dumps(css_selector)});
            if (!el) return false;
            el.scrollIntoView({{block: 'center'}});
            el.focus();
            if (typeof el.select === 'function') el.select();
            return true;
        }})()
        """,
        timeout=3.0,
    )
    if not focused:
        return False

    # Xoá nội dung cũ nếu có
    cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
    cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
    cdp.call("Input.insertText", {"text": value})

    actual = cdp.eval_js(
        f"(document.querySelector({json.dumps(css_selector)}) || {{}}).value || ''",
        timeout=2.5,
    )
    if actual == value:
        return True

    # Fallback React native value setter
    ok = cdp.eval_js(
        f"""
        (() => {{
            const el = document.querySelector({json.dumps(css_selector)});
            if (!el) return false;
            const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
            setter.call(el, {json.dumps(value)});
            el.dispatchEvent(new Event('input', {{ bubbles: true }}));
            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
            return el.value === {json.dumps(value)};
        }})()
        """,
        timeout=3.0,
    )
    return bool(ok)


def _cdp_click_login_button(cdp: _CdpSession) -> bool:
    raw = cdp.eval_js(
        """
        (() => {
            const btns = Array.from(document.querySelectorAll('button'));
            const target = btns.find(b => {
                const t = (b.innerText || '').trim().toLowerCase();
                return (t === 'log in' || t === 'login' || t === 'đăng nhập' || t.includes('log in') || t.includes('đăng nhập')) && !b.disabled;
            });
            if (!target) return '';
            target.scrollIntoView({block: 'center'});
            const r = target.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) return '';
            return JSON.stringify({x: r.left + r.width / 2, y: r.top + r.height / 2});
        })()
        """,
        timeout=3.0,
    )
    if not raw:
        # Fallback nhấn Enter trên ô password
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
        return True

    pt = json.loads(raw)
    x, y = float(pt["x"]), float(pt["y"])
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
    cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})
    return True


def _cdp_login_by_username(
    cdp: _CdpSession,
    login_url: str,
    username: str,
    passwords: List[str],
    stop_event: Optional[threading.Event],
    abort_event: Optional[threading.Event],
) -> Tuple[str, str]:
    """
    Đăng nhập Shopee bằng username/password qua CDP thuần khi profile chưa có cookie login.

    Trả về (state, logged_user):
      "ok"            - đăng nhập thành công
      "white_captcha" - gặp /verify/traffic/error / Page Unavailable / Please Try Again Later
      "bad_password"  - mọi mật khẩu thử đều bị Shopee báo sai
      "slider_captcha"- gặp captcha kéo ảnh (không phải captcha trắng)
      "ivs_check"     - yêu cầu Security Check (/verify/ivs)
      "stopped"       - bị yêu cầu dừng
      "unknown"       - không rõ
    """
    saw_bad = False
    for attempt, pwd in enumerate(passwords, 1):
        if (stop_event and stop_event.is_set()) or (abort_event and abort_event.is_set()):
            return "stopped", ""

        cdp.saw_white_captcha_url = ""
        cdp.saw_slider_captcha_url = ""
        cdp.call("Page.navigate", {"url": login_url}, timeout=6.0)
        cdp.drain(1.8, stop_event=stop_event, abort_event=abort_event)

        if cdp.saw_white_captcha_url:
            return "white_captcha", ""

        # Chờ tối đa 16s để thấy form login hoặc bị redirect / chặn (proxy chậm vẫn kịp tải React)
        form_ready = False
        wait_end = time.time() + 16.0
        while time.time() < wait_end:
            if (stop_event and stop_event.is_set()) or (abort_event and abort_event.is_set()):
                return "stopped", ""
            if cdp.saw_white_captcha_url:
                return "white_captcha", ""

            snap = _read_page_snapshot(cdp)
            cur = (snap.get("url") or "").lower()
            body = snap.get("body") or ""

            if _is_blocked_state(cur, body):
                return "white_captcha", ""

            if "/verify/captcha" in cur:
                # Chờ 3s xem captcha có tụt sang màn chặn traffic không
                cdp.drain(3.0, stop_event=stop_event, abort_event=abort_event)
                snap2 = _read_page_snapshot(cdp)
                if cdp.saw_white_captcha_url or _is_blocked_state(snap2.get("url", ""), snap2.get("body", "")):
                    return "white_captcha", ""
                return "slider_captcha", ""

            if "/buyer/login" not in cur and "/login" not in cur and "shopee." in cur and "/verify/" not in cur:
                err_code, api_user = _fetch_account_info_in_page(cdp)
                if err_code == 0 and api_user:
                    return "ok", api_user

            if snap.get("hasLoginInputs"):
                form_ready = True
                break

            cdp.drain(0.45, stop_event=stop_event, abort_event=abort_event)

        if not form_ready:
            snap = _read_page_snapshot(cdp)
            if _is_blocked_state(snap.get("url", ""), snap.get("body", "")):
                return "white_captcha", ""
            err_code, api_user = _fetch_account_info_in_page(cdp)
            if err_code == 0 and api_user:
                return "ok", api_user
            logger.warning(
                f"[Headless CDP] Quá giờ chờ form login (url={snap.get('url', '')[:80]}, "
                f"ready={snap.get('ready', '')}, body={snap.get('body', '')[:80]!r}) -> KHÔNG gắn oan Captcha trắng"
            )
            return "form_timeout", ""

        u_ok = _cdp_fill_input(cdp, "input[name='loginKey'], input[name='username'], input[type='text']", username)
        p_ok = _cdp_fill_input(cdp, "input[name='password'], input[type='password']", pwd)
        if not (u_ok and p_ok):
            logger.warning(f"[Headless CDP] Không điền được ô đăng nhập (lần thử {attempt})")
            continue

        cdp.drain(0.35, stop_event=stop_event, abort_event=abort_event)
        _cdp_click_login_button(cdp)

        # Theo dõi kết quả submit tối đa 7s
        submit_end = time.time() + 7.0
        bad_this_attempt = False
        while time.time() < submit_end:
            cdp.drain(0.5, stop_event=stop_event, abort_event=abort_event)
            if (stop_event and stop_event.is_set()) or (abort_event and abort_event.is_set()):
                return "stopped", ""
            if cdp.saw_white_captcha_url:
                return "white_captcha", ""

            snap = _read_page_snapshot(cdp)
            cur = (snap.get("url") or "").lower()
            body = snap.get("body") or ""

            if _is_blocked_state(cur, body):
                return "white_captcha", ""
            if "/verify/captcha" in cur:
                cdp.drain(3.0, stop_event=stop_event, abort_event=abort_event)
                snap2 = _read_page_snapshot(cdp)
                if cdp.saw_white_captcha_url or _is_blocked_state(snap2.get("url", ""), snap2.get("body", "")):
                    return "white_captcha", ""
                return "slider_captcha", ""
            if "/verify/ivs" in cur:
                return "ivs_check", ""
            if _is_bad_credentials_text(body):
                saw_bad = True
                bad_this_attempt = True
                logger.warning(f"[Headless CDP] Mật khẩu thử {attempt} bị Shopee báo sai cho '{username}'")
                break
            if "/buyer/login" not in cur and "/login" not in cur and "shopee." in cur:
                err_code, api_user = _fetch_account_info_in_page(cdp)
                return "ok", (api_user or snap.get("user") or username)

        if bad_this_attempt:
            continue

        err_code, api_user = _fetch_account_info_in_page(cdp)
        if err_code == 0 and api_user:
            return "ok", api_user

    if saw_bad:
        return "bad_password", ""
    return "unknown", ""


def check_white_captcha_headless_cdp(
    profile_id: str,
    profile_name: str,
    region_name: str = "Shopee.PH",
    username: str = "",
    passwords: Optional[List[str]] = None,
    wait_seconds: Optional[float] = None,
    stop_event: Optional[threading.Event] = None,
    on_handle: Optional[Callable[[_HeadlessHandle], None]] = None,
    on_release_handle: Optional[Callable[[_HeadlessHandle], None]] = None,
) -> Dict:
    """
    Chạy quy trình check Captcha trắng nhanh qua APTMBrowser Headless + CDP WebSocket thuần.

    Trả về dict:
      {
        "status": "clean" | "white_captcha" | "bad_password" | "error" | "stopped",
        "logged_user": str,
        "logged_in_via": "existing_cookie" | "username_login" | "guest" | "",
        "final_url": str,
        "detail": str,
        "elapsed_s": float,
        "launch_s": float,
      }
    """
    t0 = time.time()
    if wait_seconds is None:
        try:
            wait_seconds = float(getattr(config, "WHITE_CAPTCHA_WAIT_SECONDS", 18) or 18)
        except (TypeError, ValueError):
            wait_seconds = 18.0

    login_url = getattr(config, "SHOPEE_URLS", {}).get(region_name, "https://shopee.ph/buyer/login")
    home_urls = getattr(config, "SHOPEE_HOME_URLS", {}) or {}
    home_url = home_urls.get(region_name) or (login_url.split("/buyer/login")[0].rstrip("/") + "/")

    candidate_passwords = []
    for p in (passwords or []):
        v = (p or "").strip()
        if v and v not in candidate_passwords:
            candidate_passwords.append(v)

    result = {
        "status": "error",
        "logged_user": "",
        "logged_in_via": "",
        "final_url": "",
        "detail": "",
        "elapsed_s": 0.0,
        "launch_s": 0.0,
    }

    handle = _HeadlessHandle(profile_id)
    started = False
    cdp: Optional[_CdpSession] = None

    try:
        if stop_event and stop_event.is_set():
            result["status"] = "stopped"
            return result

        info = start_profile_headless_cdp(profile_id, start_url="about:blank")
        started = True
        result["launch_s"] = round(time.time() - t0, 2)
        if on_handle:
            try:
                on_handle(handle)
            except Exception:
                pass

        remote_addr = info.get("remote_debugging_address") or ""
        page_ws = _discover_page_ws_url(remote_addr, timeout=8.0)
        if not page_ws:
            result["detail"] = f"Không tìm thấy page target CDP tại {remote_addr}"
            return result

        cdp = _CdpSession(page_ws, timeout=6.0)
        handle.attach_ws(cdp.ws)

        cdp.call("Network.enable", {})
        cdp.call("Page.enable", {})
        cdp.call("Runtime.enable", {})
        cdp.call("Network.setBlockedURLs", {"urls": _BLOCKED_URLS})

        # Bước 1: Mở thẳng trang chủ Shopee (không đụng /buyer/login nếu đã có cookie login)
        t_home = time.time()
        cdp.call("Page.navigate", {"url": home_url}, timeout=6.0)

        # Chờ DOM trang chủ ổn định tối đa 4s, nhưng nếu nổ captcha trắng thì bắt ngay
        settle_end = time.time() + 4.0
        while time.time() < settle_end:
            cdp.drain(0.45, stop_event=stop_event, abort_event=handle.aborted)
            if (stop_event and stop_event.is_set()) or handle.aborted.is_set():
                result["status"] = "stopped"
                return result
            if cdp.saw_white_captcha_url:
                result["status"] = "white_captcha"
                result["final_url"] = cdp.saw_white_captcha_url
                result["detail"] = "Chuyển hướng /verify/traffic/error ngay khi mở trang chủ"
                return result
            snap = _read_page_snapshot(cdp)
            if _is_white_captcha_state(snap.get("url", ""), snap.get("body", "")):
                result["status"] = "white_captcha"
                result["final_url"] = snap.get("url", "")
                result["detail"] = "Page Unavailable / verify/traffic/error ngay trên trang chủ"
                return result
            if snap.get("ready") in ("interactive", "complete") and len(snap.get("body", "")) > 20:
                break

        # Bước 2: Kiểm tra cookie hiện tại bằng API chính thức trong ngữ cảnh trình duyệt
        err_code, api_user = _fetch_account_info_in_page(cdp)
        if err_code == 0 and api_user:
            result["logged_user"] = api_user
            result["logged_in_via"] = "existing_cookie"
            logger.info(
                f"[{profile_name}] [Headless CDP] Đã đăng nhập sẵn Shopee (user='{api_user}') -> bỏ qua trang login"
            )
        elif username and candidate_passwords:
            logger.info(
                f"[{profile_name}] [Headless CDP] Chưa có phiên đăng nhập (err={err_code}) -> "
                f"đăng nhập bằng username '{username}' ({len(candidate_passwords)} mật khẩu)"
            )
            login_state, logged_user = _cdp_login_by_username(
                cdp=cdp,
                login_url=login_url,
                username=username,
                passwords=candidate_passwords,
                stop_event=stop_event,
                abort_event=handle.aborted,
            )
            if login_state == "stopped":
                result["status"] = "stopped"
                return result
            if login_state == "white_captcha":
                result["status"] = "white_captcha"
                result["final_url"] = cdp.saw_white_captcha_url or _read_page_snapshot(cdp).get("url", "")
                result["detail"] = "Bị chặn / captcha trắng khi đăng nhập"
                return result
            if login_state == "bad_password":
                result["status"] = "bad_password"
                result["final_url"] = _read_page_snapshot(cdp).get("url", "")
                result["detail"] = f"Sai mật khẩu ({len(candidate_passwords)} ứng viên)"
                return result
            if login_state == "form_timeout":
                result["status"] = "error"
                result["final_url"] = _read_page_snapshot(cdp).get("url", "")
                result["detail"] = "Quá giờ tải form đăng nhập (proxy chậm hoặc trang login chưa tải xong)"
                return result
            if login_state == "ok":
                result["logged_user"] = logged_user or username
                result["logged_in_via"] = "username_login"
                logger.info(
                    f"[{profile_name}] [Headless CDP] Đăng nhập thành công (user='{result['logged_user']}')"
                )
            else:
                result["logged_in_via"] = f"login_{login_state}"
                logger.info(
                    f"[{profile_name}] [Headless CDP] Đăng nhập dừng ở trạng thái '{login_state}' -> "
                    f"quay lại trang chủ kiểm tra captcha trắng"
                )

            # Quay lại trang chủ để quan sát captcha trắng
            cdp.saw_white_captcha_url = ""
            cdp.saw_slider_captcha_url = ""
            t_home = time.time()
            cdp.call("Page.navigate", {"url": home_url}, timeout=6.0)
        else:
            result["logged_in_via"] = "guest"
            logger.info(
                f"[{profile_name}] [Headless CDP] Không có username cột F/I/L -> kiểm tra phiên hiện tại trên {home_url}"
            )

        # Bước 3: Quan sát trang chủ trong thời gian wait_seconds, ngắt ngay nếu nổ captcha trắng
        deadline = t_home + wait_seconds
        saw_slider_logged = False
        while time.time() < deadline:
            if (stop_event and stop_event.is_set()) or handle.aborted.is_set():
                result["status"] = "stopped"
                return result

            cdp.drain(0.6, stop_event=stop_event, abort_event=handle.aborted)
            if cdp.saw_white_captcha_url:
                result["status"] = "white_captcha"
                result["final_url"] = cdp.saw_white_captcha_url
                result["detail"] = "Chuyển hướng /verify/traffic/error khi đứng ở trang chủ"
                return result

            snap = _read_page_snapshot(cdp)
            cur_url = snap.get("url", "")
            body = snap.get("body", "")
            result["final_url"] = cur_url

            if _is_white_captcha_state(cur_url, body):
                result["status"] = "white_captcha"
                result["detail"] = "Phát hiện Page Unavailable / verify/traffic/error ở trang chủ"
                return result

            if not saw_slider_logged and (snap.get("hasSlider") or "/verify/captcha" in cur_url.lower()):
                saw_slider_logged = True
                logger.info(
                    f"[{profile_name}] [Headless CDP] Gặp captcha CÓ ẢNH (kéo mảnh) -> bình thường, không phải captcha trắng"
                )

        if not result["logged_user"]:
            snap = _read_page_snapshot(cdp)
            result["final_url"] = snap.get("url", "") or result["final_url"]
            u_dom = (snap.get("user") or "").strip()
            if u_dom and u_dom.lower() not in ("log in", "login", "sign up", "đăng nhập", "đăng ký"):
                result["logged_user"] = u_dom

        result["status"] = "clean"
        result["detail"] = (
            f"Sạch sau {wait_seconds:.0f}s"
            + (" (có gặp captcha ảnh)" if saw_slider_logged else "")
        )
        if cdp.blocked_api_hits:
            logger.debug(f"[{profile_name}] [Headless CDP] API 403 ghi nhận: {cdp.blocked_api_hits[:5]}")
        return result

    except Exception as exc:
        if handle.aborted.is_set() or (stop_event and stop_event.is_set()):
            result["status"] = "stopped"
            return result
        result["status"] = "error"
        result["detail"] = f"{type(exc).__name__}: {exc}"
        logger.error(f"[{profile_name}] [Headless CDP] Lỗi check captcha trắng: {exc}")
        return result
    finally:
        if cdp is not None:
            cdp.close()
        if on_release_handle:
            try:
                on_release_handle(handle)
            except Exception:
                pass
        if started:
            try:
                stop_profile(profile_id)
            except Exception as exc:
                logger.warning(f"[{profile_name}] [Headless CDP] Lỗi đóng profile {profile_id}: {exc}")
        result["elapsed_s"] = round(time.time() - t0, 2)
