"""
Đăng nhập Gmail chế độ STEALTH dùng trực tiếp API gốc của nhân ShardX (APTMBrowser):
  - `Script.run`  : thực thi JS trong isolated world riêng, KHÔNG gọi `Runtime.enable` (không bị Google BotGuard phát hiện CDP leak).
  - `Motion.*`    : di chuột theo đường cong sinh trắc (`Motion.glideTo`), bấm chuột thật (`Motion.tap`),
                    gõ phím theo nhịp người trong C++ (`Motion.enterText`, `Motion.pressKey`) — `isTrusted = true`,
                    KHÔNG cướp chuột/focus của máy nên chạy song song nhiều luồng ổn định.
  - Hoàn toàn KHÔNG gắn `chromedriver.exe` / Selenium trong suốt quá trình đăng nhập `accounts.google.com`.

Chỉ khi đăng nhập Gmail xong (đã vào `mail.google.com/mail`) mới bàn giao lại profile đang chạy cho Selenium
để làm các bước tiếp theo (Forwarding, Shopee, đổi mật khẩu...).
"""
import json
import random
import time
import urllib.request
from typing import Any, Dict, Optional, Tuple

from utils.logger import get_logger

logger = get_logger()

GMAIL_INBOX_URL = "https://mail.google.com/mail/u/0/#inbox"
GOOGLE_LOGIN_URL = (
    "https://accounts.google.com/ServiceLogin?service=mail&passive=true"
    "&continue=https%3A%2F%2Fmail.google.com%2Fmail%2Fu%2F0%2F"
)


class _StealthShardXClient:
    """Client WebSocket CDP tối giản — chỉ dùng `Script.run` và `Motion.*` (tuyệt đối không gọi `Runtime.enable`)."""

    def __init__(self, ws_url: str, remote_address: str = "", timeout: float = 65.0):
        import websocket  # websocket-client

        self._ws_mod = websocket
        self.ws_url = ws_url
        self.remote_address = remote_address
        self.timeout = float(timeout)
        self.ws = websocket.create_connection(ws_url, timeout=self.timeout)
        self._cid = 0
        self._pointer_created = False

    def _reconnect(self) -> bool:
        try:
            self.ws.close()
        except Exception:
            pass
        self._pointer_created = False
        new_ws = self.ws_url
        if self.remote_address:
            found_ws, _ = _find_page_ws(self.remote_address, timeout=10.0)
            if found_ws:
                new_ws = found_ws
        if not new_ws:
            return False
        self.ws_url = new_ws
        self.ws = self._ws_mod.create_connection(self.ws_url, timeout=self.timeout)
        return True

    def send(self, method: str, params: Optional[dict] = None) -> dict:
        last_exc = None
        for attempt in range(2):
            self._cid += 1
            my_id = self._cid
            payload = {"id": my_id, "method": method, "params": params or {}}
            try:
                self.ws.send(json.dumps(payload))
                while True:
                    raw = self.ws.recv()
                    msg = json.loads(raw)
                    if msg.get("id") == my_id:
                        if "error" in msg:
                            raise RuntimeError(f"ShardX CDP {method} error: {msg['error']}")
                        return msg.get("result") or {}
            except (OSError, self._ws_mod.WebSocketException) as exc:
                last_exc = exc
                if attempt == 0 and self._reconnect():
                    logger.debug(f"[Stealth] Đã tự nối lại WebSocket CDP sau lỗi tạm thời: {exc}")
                    time.sleep(0.5)
                    continue
                raise
        raise RuntimeError(f"ShardX CDP {method} thất bại: {last_exc}")

    def run_js(self, source: str) -> Any:
        res = self.send("Script.run", {"source": source})
        raw = res.get("result")
        if raw is None or raw in ("undefined", "null"):
            return None
        try:
            return json.loads(raw)
        except Exception:
            return raw

    def ensure_pointer(self) -> None:
        if self._pointer_created:
            return
        vp = self.run_js("({ w: window.innerWidth || 1000, h: window.innerHeight || 700 })") or {}
        vw = max(320, int(vp.get("w") or 1000))
        vh = max(300, int(vp.get("h") or 700))
        sx = random.randint(int(vw * 0.2), int(vw * 0.65))
        sy = random.randint(int(vh * 0.2), int(vh * 0.6))
        self.send("Motion.createPointer", {"x": sx, "y": sy})
        self._pointer_created = True

    def idle_browse_gesture(self, stop_flag=None) -> None:
        """Lắc chuột nhẹ tự nhiên trong lúc BotGuard thu thập tín hiệu chuột."""
        self.ensure_pointer()
        vp = self.run_js("({ w: window.innerWidth || 1000, h: window.innerHeight || 700 })") or {}
        vw = max(320, int(vp.get("w") or 1000))
        vh = max(300, int(vp.get("h") or 700))
        for _ in range(random.randint(2, 3)):
            if stop_flag is not None and stop_flag.is_set():
                return
            tx = random.randint(int(vw * 0.18), int(vw * 0.78))
            ty = random.randint(int(vh * 0.18), int(vh * 0.72))
            self.send("Motion.glideTo", {"x": tx, "y": ty, "targetWidth": 120})
            time.sleep(random.uniform(0.30, 0.75))

    def click_box(self, box: Dict[str, Any]) -> None:
        self.ensure_pointer()
        w = max(8.0, float(box.get("width") or 40.0))
        h = max(8.0, float(box.get("height") or 24.0))
        tx = float(box["left"]) + w * random.uniform(0.30, 0.70)
        ty = float(box["top"]) + h * random.uniform(0.30, 0.70)
        self.send("Motion.glideTo", {"x": tx, "y": ty, "targetWidth": w})
        time.sleep(random.uniform(0.10, 0.26))
        self.send("Motion.tap", {})

    def enter_text(self, text: str) -> None:
        self.send("Motion.enterText", {"text": text, "allowTypos": False})

    def press_key(self, key: str, modifiers=None) -> None:
        params: Dict[str, Any] = {"key": key}
        if modifiers:
            params["modifiers"] = modifiers
        self.send("Motion.pressKey", params)

    def close(self) -> None:
        try:
            if self._pointer_created:
                self.send("Motion.destroyPointer", {})
                self._pointer_created = False
        except Exception:
            pass
        try:
            self.ws.close()
        except Exception:
            pass


def _find_page_ws(remote_address: str, timeout: float = 15.0, stop_flag=None) -> Tuple[str, str]:
    """Lấy WebSocket URL của tab Google/page chính từ `http://<remote_address>/json/list`."""
    deadline = time.time() + max(3.0, float(timeout))
    url = f"http://{remote_address}/json/list"
    while time.time() < deadline:
        if stop_flag is not None and stop_flag.is_set():
            return "", ""
        try:
            with urllib.request.urlopen(url, timeout=4) as r:
                targets = json.loads(r.read().decode("utf-8", errors="ignore"))
            pages = [
                t for t in (targets if isinstance(targets, list) else [])
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
            ]
            if pages:
                picked = next(
                    (
                        t for t in pages
                        if any(k in (t.get("url") or "").lower() for k in ("accounts.google.com", "mail.google.com"))
                    ),
                    pages[0],
                )
                return str(picked["webSocketDebuggerUrl"]), str(picked.get("url") or "")
        except Exception:
            pass
        time.sleep(0.3)
    return "", ""


def _wait_google_botguard_ready(
    sx: _StealthShardXClient,
    label: str,
    required_selector: str = "",
    timeout: float = 40.0,
    quiet: float = 3.5,
    stop_flag=None,
) -> Dict[str, Any]:
    """
    Chờ trang đăng nhập Google tải xong HOÀN TOÀN trước khi đụng vào ô nhập:
      - `document.readyState === 'complete'` và `document.fonts.status === 'loaded'`
      - Không còn `[role="progressbar"]` / `[aria-busy="true"]` đang hiện
      - Ô mục tiêu (nếu truyền `required_selector`) đã render thật trên màn hình (`width > 40`)
      - Tài nguyên `gstatic.com` đã tải xong và số lượng `performance.getEntriesByType('resource')`
        đứng yên liên tục suốt `quiet` giây (đảm bảo BotGuard VM & iframe `CheckConnection` xong).
    """
    deadline = time.time() + max(8.0, float(timeout))
    last_rc = -1
    quiet_since: Optional[float] = None
    last_state: Dict[str, Any] = {}
    sel_json = json.dumps(required_selector or "")

    while time.time() < deadline:
        if stop_flag is not None and stop_flag.is_set():
            return last_state
        try:
            st = sx.run_js(
                f"""(() => {{
                    const ready = document.readyState === 'complete';
                    const fontsOk = !document.fonts || document.fonts.status === 'loaded';
                    let busy = false;
                    for (const el of document.querySelectorAll('[role="progressbar"], [aria-busy="true"]')) {{
                        if (el.getAttribute('aria-hidden') === 'true') continue;
                        const s = getComputedStyle(el);
                        if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') < 0.05) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width > 10 && r.height > 1) {{ busy = true; break; }}
                    }}
                    const sel = {sel_json};
                    let inpVisible = !sel;
                    if (sel) {{
                        for (const el of document.querySelectorAll(sel)) {{
                            const s = getComputedStyle(el);
                            const r = el.getBoundingClientRect();
                            if (s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') >= 0.1 && r.width > 30 && r.height > 14) {{
                                inpVisible = true;
                                break;
                            }}
                        }}
                    }}
                    const entries = performance.getEntriesByType('resource') || [];
                    const rc = entries.length;
                    const hasGstatic = entries.some(e => (e.name || '').includes('gstatic.com'));
                    const href = location.href || '';
                    const isInbox = href.includes('mail.google.com/mail') && !href.includes('accounts.google.com');
                    return {{
                        ready, fontsOk, busy, inpVisible, rc, hasGstatic, isInbox,
                        href, title: document.title || ''
                    }};
                }})()"""
            )
        except Exception:
            time.sleep(0.4)
            continue

        if isinstance(st, dict):
            last_state = st
            if st.get("isInbox"):
                return st
            ready_ok = (
                st.get("ready")
                and st.get("fontsOk")
                and not st.get("busy")
                and st.get("inpVisible")
                and (st.get("hasGstatic") or not required_selector)
            )
            if ready_ok:
                rc = int(st.get("rc") or 0)
                now = time.time()
                if rc != last_rc:
                    last_rc = rc
                    quiet_since = now
                elif quiet_since is None:
                    quiet_since = now
                elif (now - quiet_since) >= quiet:
                    logger.info(
                        f"🛡️ [Stealth] {label} đã tải & ổn định hoàn toàn "
                        f"(rc={rc}, quiet={quiet:.1f}s)"
                    )
                    return st
            else:
                quiet_since = None
        time.sleep(0.35)

    logger.debug(f"[Stealth] Hết {timeout:.0f}s chờ ổn định {label} -> tiếp tục kiểm tra trạng thái.")
    return last_state


def _find_visible_box(sx: _StealthShardXClient, css_selector: str, scroll_first: bool = True) -> Optional[Dict[str, Any]]:
    sel_json = json.dumps(css_selector)
    if scroll_first:
        scrolled = sx.run_js(
            f"""(() => {{
                for (const el of document.querySelectorAll({sel_json})) {{
                    const s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') < 0.1) continue;
                    const r0 = el.getBoundingClientRect();
                    if (r0.width <= 4 || r0.height <= 4) continue;
                    if (r0.top < 12 || r0.bottom > (window.innerHeight - 12)) {{
                        el.scrollIntoView({{ block: 'center', behavior: 'instant' }});
                        return true;
                    }}
                    return false;
                }}
                return false;
            }})()"""
        )
        if scrolled:
            time.sleep(0.18)
    return sx.run_js(
        f"""(() => {{
            const els = document.querySelectorAll({sel_json});
            for (const el of els) {{
                const s = getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') < 0.1) continue;
                const r = el.getBoundingClientRect();
                if (r.width > 4 && r.height > 4 && r.bottom > 0 && r.top < window.innerHeight) {{
                    return {{
                        left: r.left, top: r.top, width: r.width, height: r.height,
                        val: el.value || '',
                        text: (el.innerText || el.value || '').trim().slice(0, 80)
                    }};
                }}
            }}
            return null;
        }})()"""
    )


def _find_button_by_labels(sx: _StealthShardXClient, labels: Tuple[str, ...]) -> Optional[Dict[str, Any]]:
    labels_json = json.dumps([lb.lower() for lb in labels])
    # Bước 1: Cuộn nút vào giữa màn hình trước rồi đợi 0.25s cho layout/sticky bar ổn định
    found_info = sx.run_js(
        f"""(() => {{
            const want = {labels_json};
            const selectors = [
                'input#confirm',
                'button#confirm',
                'input[type="submit"]',
                'button',
                'input[type="button"]',
                'a[role="button"]',
                'div[role="button"]'
            ];
            const seen = new Set();
            let best = null;
            for (const sel of selectors) {{
                for (const el of document.querySelectorAll(sel)) {{
                    if (seen.has(el)) continue;
                    seen.add(el);
                    const s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') < 0.1) continue;
                    if (el.disabled) continue;
                    const txt = (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().toLowerCase().replace(/\\s+/g, ' ');
                    if (!txt) continue;
                    const exact = want.some(w => txt === w);
                    const partial = !exact && want.some(w => txt.includes(w));
                    if (!exact && !partial) continue;
                    const r0 = el.getBoundingClientRect();
                    if (r0.width < 12 || r0.height < 12) continue;
                    const score = (exact ? 10 : 0) + (sel.includes('confirm') ? 5 : 0) + (el.tagName === 'INPUT' || el.tagName === 'BUTTON' ? 3 : 0);
                    if (!best || score > best.score) {{
                        best = {{ el, score, txt }};
                    }}
                }}
            }}
            if (!best) return null;
            best.el.scrollIntoView({{ block: 'center', behavior: 'instant' }});
            return {{ scrolled: true, text: best.txt, tag: best.el.tagName, id: best.el.id || '' }};
        }})()"""
    )
    if not isinstance(found_info, dict):
        return None
    time.sleep(0.25)
    return sx.run_js(
        f"""(() => {{
            const want = {labels_json};
            const selectors = [
                'input#confirm',
                'button#confirm',
                'input[type="submit"]',
                'button',
                'input[type="button"]',
                'a[role="button"]',
                'div[role="button"]'
            ];
            const seen = new Set();
            let best = null;
            for (const sel of selectors) {{
                for (const el of document.querySelectorAll(sel)) {{
                    if (seen.has(el)) continue;
                    seen.add(el);
                    const s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') < 0.1) continue;
                    if (el.disabled) continue;
                    const txt = (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().toLowerCase().replace(/\\s+/g, ' ');
                    if (!txt) continue;
                    const exact = want.some(w => txt === w);
                    const partial = !exact && want.some(w => txt.includes(w));
                    if (!exact && !partial) continue;
                    const r = el.getBoundingClientRect();
                    if (r.width < 12 || r.height < 12) continue;
                    const score = (exact ? 10 : 0) + (sel.includes('confirm') ? 5 : 0) + (el.tagName === 'INPUT' || el.tagName === 'BUTTON' ? 3 : 0);
                    if (!best || score > best.score) {{
                        best = {{ el, score, txt, r }};
                    }}
                }}
            }}
            if (!best) return null;
            const r = best.r;
            return {{
                left: r.left, top: r.top, width: r.width, height: r.height,
                text: best.txt, tag: best.el.tagName, id: best.el.id || '',
                inViewport: r.bottom > 0 && r.top < window.innerHeight
            }};
        }})()"""
    )


def _js_click_speedbump_button(sx: _StealthShardXClient, labels: Tuple[str, ...]) -> bool:
    """Fallback click JS trực tiếp nút xác nhận điều khoản Google (I understand / Accept) khi đã qua bước mật khẩu."""
    labels_json = json.dumps([lb.lower() for lb in labels])
    res = sx.run_js(
        f"""(() => {{
            const want = {labels_json};
            const nodes = document.querySelectorAll('input#confirm, button#confirm, input[type="submit"], button, input[type="button"]');
            for (const el of nodes) {{
                const s = getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden' || el.disabled) continue;
                const txt = (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().toLowerCase().replace(/\\s+/g, ' ');
                if (want.some(w => txt === w || txt.includes(w))) {{
                    el.scrollIntoView({{ block: 'center', behavior: 'instant' }});
                    el.focus();
                    el.click();
                    if (el.form && typeof el.form.requestSubmit === 'function') {{
                        try {{ el.form.requestSubmit(el); }} catch (e) {{}}
                    }}
                    return {{ clicked: true, text: txt, tag: el.tagName, id: el.id || '' }};
                }}
            }}
            return null;
        }})()"""
    )
    return bool(isinstance(res, dict) and res.get("clicked"))


def _detect_logged_in_email(sx: _StealthShardXClient) -> str:
    val = sx.run_js(
        """(() => {
            const href = (location.href || '').toLowerCase();
            if (!href.includes('mail.google.com/mail') || href.includes('accounts.google.com')) return '';
            const re = /[a-z0-9._%+\\-]+@[a-z0-9.\\-]+\\.[a-z]{2,}/i;
            const title = document.title || '';
            const tm = title.match(re);
            if (tm) return tm[0].toLowerCase();
            const ariaEls = document.querySelectorAll('a[aria-label*="@"], button[aria-label*="@"], img[alt*="@"]');
            for (const el of ariaEls) {
                const s = (el.getAttribute('aria-label') || el.getAttribute('alt') || '');
                const m = s.match(re);
                if (m) return m[0].toLowerCase();
            }
            return '__INBOX__';
        })()"""
    )
    return str(val or "").strip().lower()


def _dismiss_gmail_welcome_modals(sx: _StealthShardXClient, wait_seconds: float = 4.0) -> bool:
    """
    Đóng ngay hộp thoại chào mừng Gmail ('Chào mừng bạn đến với Gmail' / 'Welcome to Gmail' — nút × 'Đóng hộp thoại')
    và thông báo 'No thanks' / 'Không, cảm ơn' ngay sau khi vào hộp thư.
    Bấm bằng Motion.click_box (isTrusted=true) kèm fallback DOM click để tương thích 100% với nút Wiz của Google.
    """
    dismissed_any = False
    deadline = time.time() + max(0.5, float(wait_seconds))
    while time.time() < deadline:
        target = sx.run_js(
            r"""(() => {
                const norm = (s) => (s || '').normalize('NFC').replace(/[\u2018\u2019\u02bc]/g, "'").replace(/\s+/g, ' ').trim().toLowerCase();
                const isVis = (el) => {
                    if (!el) return false;
                    const st = getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') < 0.05) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 4 && r.height > 4;
                };
                const isFwd = (el) => {
                    const t = norm(el ? el.innerText : '');
                    return t.includes('forwarding') || t.includes('chuyển tiếp') || t.includes('pop/imap');
                };
                const pack = (el, label) => {
                    const r = el.getBoundingClientRect();
                    return {
                        label,
                        left: r.left, top: r.top, width: r.width, height: r.height,
                        inView: r.bottom > 0 && r.top < window.innerHeight && r.right > 0 && r.left < window.innerWidth
                    };
                };
                const fire = (el) => {
                    try { el.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, view: window })); } catch (e) {}
                    try { el.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true, view: window })); } catch (e) {}
                    try { el.click(); } catch (e) {}
                };
                // 1. Hộp thoại modal ('Chào mừng bạn đến với Gmail' / 'Welcome to Gmail'...)
                for (const dlg of document.querySelectorAll('[role="dialog"], [role="alertdialog"], [aria-modal="true"]')) {
                    if (!isVis(dlg) || isFwd(dlg)) continue;
                    const dlgTxt = norm(dlg.innerText || '');
                    const isWelcome = dlgTxt.includes('chào mừng bạn đến với gmail') || dlgTxt.includes('welcome to gmail') || dlgTxt.includes('google workspace');
                    for (const b of dlg.querySelectorAll('button, [role="button"]')) {
                        if (!isVis(b)) continue;
                        const al = norm(b.getAttribute('aria-label') || b.getAttribute('title') || b.getAttribute('data-tooltip') || '');
                        if (al === 'close' || al === 'đóng' || al === 'close dialog' || al === 'đóng hộp thoại' || al.startsWith('close ') || al.startsWith('đóng ')) {
                            const info = pack(b, 'dialog_close:' + al);
                            if (!info.inView) fire(b);
                            return info;
                        }
                    }
                    for (const b of dlg.querySelectorAll('button, [role="button"]')) {
                        if (!isVis(b)) continue;
                        const bt = norm(b.innerText || b.textContent || '');
                        if (['no thanks', 'no, thanks', 'không, cảm ơn', 'không cảm ơn', 'not now', 'để sau', 'got it', 'đã hiểu', 'dismiss', 'bỏ qua', 'close', 'đóng'].includes(bt)
                            || (isWelcome && (bt === 'bắt đầu' || bt === 'get started'))) {
                            const info = pack(b, 'dialog_btn:' + bt);
                            if (!info.inView) fire(b);
                            return info;
                        }
                    }
                }
                // 2. Card nổi 'No thanks' / 'Không, cảm ơn' ngoài dialog
                for (const b of document.querySelectorAll('button, [role="button"]')) {
                    if (!isVis(b)) continue;
                    const bt = norm(b.innerText || b.textContent || '');
                    if (!['no thanks', 'no, thanks', 'không, cảm ơn', 'không cảm ơn'].includes(bt)) continue;
                    const dlg = b.closest('[role="dialog"], [role="alertdialog"]');
                    if (dlg && isFwd(dlg)) continue;
                    const info = pack(b, 'no_thanks:' + bt);
                    if (!info.inView) fire(b);
                    return info;
                }
                return null;
            })()"""
        )
        if isinstance(target, dict) and target.get("label"):
            if target.get("inView"):
                try:
                    sx.click_box(target)
                except Exception:
                    pass
            logger.info(f"✅ [Stealth Gmail] Đã tự đóng thông báo chào mừng Gmail ({target.get('label')})")
            dismissed_any = True
            time.sleep(0.8)
        else:
            time.sleep(0.5)
    return dismissed_any


def _fill_input_via_motion(
    sx: _StealthShardXClient,
    css_selector: str,
    value: str,
    is_password: bool = False,
) -> bool:
    """Click vào ô input bằng `Motion.glideTo` + `Motion.tap`, gõ `Motion.enterText` và xác nhận giá trị đã vào."""
    for attempt in range(2):
        box = _find_visible_box(sx, css_selector, scroll_first=True)
        if not box:
            return False
        sx.click_box(box)
        time.sleep(random.uniform(0.30, 0.65))
        if attempt > 0 or box.get("val"):
            try:
                sx.press_key("Escape")
                time.sleep(0.10)
            except Exception:
                pass
            sx.press_key("a", ["Control"])
            time.sleep(0.10)
            sx.press_key("Backspace")
            time.sleep(0.18)
        sx.enter_text(value)
        time.sleep(random.uniform(0.45, 0.85))
        after = _find_visible_box(sx, css_selector, scroll_first=False)
        got = str((after or {}).get("val") or "")
        if is_password:
            if len(got) >= len(value):
                return True
        else:
            if got.strip().lower() == value.strip().lower():
                return True
        logger.debug(f"[Stealth] Ô nhập chưa khớp sau lần {attempt + 1} (len={len(got)}/{len(value)}) -> thử lại")
    return True


def stealth_login_gmail_cdp(
    profile_info: Dict[str, Any],
    gmail_email: str,
    gmail_password: str,
    recovery_email: str = "",
    twofa_secret: str = "",
    stop_flag=None,
) -> Tuple[str, str]:
    """
    Đăng nhập Gmail tự động KHÔNG gắn ChromeDriver/Selenium (dùng ShardX `Script.run` + `Motion.*`).

    Returns:
        (status, detail):
          - ("ok", "")               : Đã vào hộp thư Gmail thành công (không bị Verify Phone).
          - ("wrong_password", msg)  : Sai mật khẩu Google.
          - ("disabled", msg)        : Tài khoản Google bị vô hiệu hóa / không tồn tại.
          - ("challenge", msg)       : Gặp challenge SĐT/Captcha -> bàn giao cho luồng Selenium/HupSMS.
          - ("stopped", msg)         : Người dùng yêu cầu dừng.
          - ("unavailable", msg)     : Không kết nối được ShardX stealth CDP -> dùng luồng cũ.
    """
    gmail_clean = (gmail_email or "").strip()
    pwd_clean = gmail_password or ""
    rec_clean = (recovery_email or "").strip()
    twofa_clean = (twofa_secret or "").strip()

    remote_address = str(profile_info.get("remote_debugging_address") or "").strip()
    is_patched = bool(profile_info.get("is_patched_engine", False))
    provider = str(profile_info.get("provider") or "").lower()
    if not remote_address or not is_patched or provider not in ("aptmbrowser", "shardbrowser"):
        return "unavailable", "Không phải APTMBrowser ShardX patched engine"

    if not gmail_clean or not pwd_clean:
        return "unavailable", "Thiếu email hoặc mật khẩu Gmail"

    page_ws, init_url = _find_page_ws(remote_address, timeout=15.0, stop_flag=stop_flag)
    if not page_ws:
        return "unavailable", "Không tìm thấy tab trang web qua CDP"

    sx: Optional[_StealthShardXClient] = None
    try:
        sx = _StealthShardXClient(page_ws, remote_address=remote_address, timeout=65.0)
        # Kiểm tra nhanh ShardX `Script.run` có hoạt động không (chịu được proxy tải chậm >25s)
        probe = None
        for _p_try in range(3):
            if stop_flag is not None and stop_flag.is_set():
                return "stopped", "Đã dừng theo yêu cầu"
            try:
                probe = sx.run_js("({ href: location.href || '', title: document.title || '' })")
                if isinstance(probe, dict):
                    break
            except Exception as _pe:
                logger.debug(f"[Stealth Gmail] Chờ tab phản hồi Script.run (lần {_p_try + 1}/3): {_pe}")
                time.sleep(2.0)
        if not isinstance(probe, dict):
            return "unavailable", "Trang đăng nhập Google không phản hồi (proxy chậm hoặc lỗi mạng)"

        logger.info(f"🛡️ [Stealth Gmail] Bắt đầu đăng nhập không ChromeDriver cho {gmail_clean} (tab={init_url[:65]})")

        cur_href = (probe.get("href") or "").lower()
        if not cur_href or cur_href.startswith(("about:", "chrome:")):
            sx.send("Page.navigate", {"url": GOOGLE_LOGIN_URL})
            time.sleep(1.5)

        # Chờ trang đầu tiên tải & ổn định hoàn toàn (tăng timeout 60s cho proxy chậm khi mở nhiều luồng)
        _wait_google_botguard_ready(
            sx,
            "Trang đăng nhập Gmail",
            required_selector="",
            timeout=60.0,
            quiet=3.2,
            stop_flag=stop_flag,
        )
        if stop_flag is not None and stop_flag.is_set():
            return "stopped", "Đã dừng theo yêu cầu"

        # Kiểm tra đã đăng nhập sẵn chưa
        logged_email = _detect_logged_in_email(sx)
        if logged_email:
            if logged_email == "__inbox__" or logged_email == gmail_clean.lower():
                logger.info(f"✅ [Stealth Gmail] Profile đã đăng nhập sẵn Gmail ({gmail_clean})!")
                return "ok", ""
            logger.warning(
                f"⚠️ [Stealth Gmail] Profile đang đăng nhập '{logged_email}' khác '{gmail_clean}' -> đăng xuất..."
            )
            sx.send("Page.navigate", {"url": "https://accounts.google.com/Logout"})
            time.sleep(3.0)
            sx.send("Page.navigate", {"url": GOOGLE_LOGIN_URL})
            time.sleep(1.5)
            _wait_google_botguard_ready(sx, "Trang đăng nhập sau Logout", timeout=30.0, quiet=3.0, stop_flag=stop_flag)

        # Nếu rơi vào trang giới thiệu workspace.google.com / google.com/gmail -> chuyển sang ServiceLogin
        cur_now = str((sx.run_js("location.href") or "")).lower()
        if "accounts.google.com" not in cur_now and "mail.google.com/mail" not in cur_now:
            sx.send("Page.navigate", {"url": GOOGLE_LOGIN_URL})
            time.sleep(1.5)
            _wait_google_botguard_ready(sx, "Trang ServiceLogin", timeout=35.0, quiet=3.2, stop_flag=stop_flag)

        # Xử lý màn hình 'Choose an account' nếu có
        clicked_account_tile = False
        email_box = _find_visible_box(sx, "input#identifierId, input[type='email'], input[name='identifier']", scroll_first=True)
        if not email_box:
            # Thử tìm ô chọn tài khoản khớp email hoặc 'Use another account'
            tile = sx.run_js(
                f"""(() => {{
                    const target = {json.dumps(gmail_clean.lower())};
                    for (const el of document.querySelectorAll('[data-identifier], [data-email], li')) {{
                        const id = (el.getAttribute('data-identifier') || el.getAttribute('data-email') || el.innerText || '').toLowerCase();
                        if (id.includes(target)) {{
                            el.scrollIntoView({{ block: 'center', behavior: 'instant' }});
                            const r = el.getBoundingClientRect();
                            if (r.width > 30 && r.height > 20) return {{ left: r.left, top: r.top, width: r.width, height: r.height }};
                        }}
                    }}
                    return null;
                }})()"""
            )
            if isinstance(tile, dict):
                logger.info(f"🛡️ [Stealth Gmail] Chọn tài khoản có sẵn '{gmail_clean}' bằng Motion...")
                sx.idle_browse_gesture(stop_flag)
                time.sleep(random.uniform(0.8, 1.5))
                sx.click_box(tile)
                clicked_account_tile = True
                time.sleep(2.0)
            else:
                use_other = _find_button_by_labels(sx, ("use another account", "sử dụng một tài khoản khác"))
                if not use_other:
                    use_other = sx.run_js(
                        """(() => {
                            for (const el of document.querySelectorAll('li, div[role="link"], div[role="button"]')) {
                                const t = (el.innerText || '').trim().toLowerCase();
                                if (t.includes('use another account') || t.includes('sử dụng một tài khoản khác')) {
                                    el.scrollIntoView({ block: 'center', behavior: 'instant' });
                                    const r = el.getBoundingClientRect();
                                    if (r.width > 30 && r.height > 18) return { left: r.left, top: r.top, width: r.width, height: r.height };
                                }
                            }
                            return null;
                        })()"""
                    )
                if isinstance(use_other, dict):
                    sx.idle_browse_gesture(stop_flag)
                    sx.click_box(use_other)
                    time.sleep(2.0)
                    _wait_google_botguard_ready(
                        sx,
                        "Màn nhập Email sau Use another account",
                        required_selector="input#identifierId, input[type='email'], input[name='identifier']",
                        timeout=30.0,
                        quiet=3.0,
                        stop_flag=stop_flag,
                    )

        # Kiểm tra lại inbox sau khi bấm chọn tài khoản
        if _detect_logged_in_email(sx):
            logger.info(f"✅ [Stealth Gmail] Đã vào hộp thư Gmail ({gmail_clean}) từ màn chọn tài khoản!")
            return "ok", ""

        # Bước 1: Nhập Email
        if not clicked_account_tile:
            if not _find_visible_box(sx, "input#identifierId, input[type='email'], input[name='identifier']", scroll_first=False):
                _wait_google_botguard_ready(
                    sx,
                    "Màn nhập Email Gmail",
                    required_selector="input#identifierId, input[type='email'], input[name='identifier']",
                    timeout=35.0,
                    quiet=3.2,
                    stop_flag=stop_flag,
                )
            if stop_flag is not None and stop_flag.is_set():
                return "stopped", "Đã dừng theo yêu cầu"

            if _detect_logged_in_email(sx):
                return "ok", ""

            sx.idle_browse_gesture(stop_flag)
            time.sleep(random.uniform(1.4, 2.4))

            if not _fill_input_via_motion(
                sx,
                "input#identifierId, input[type='email'], input[name='identifier']",
                gmail_clean,
                is_password=False,
            ):
                return "unavailable", "Không thấy ô nhập Email trên trang Google"

            # Đóng bong bóng gợi ý "Use passkey from another device" của Chrome (tránh che nút Next)
            try:
                sx.press_key("Escape")
                time.sleep(0.35)
            except Exception:
                pass

            time.sleep(random.uniform(0.6, 1.1))
            # Bấm Next và xác nhận trang ĐÃ chuyển khỏi màn nhập Email (tối đa 3 lần nếu bong bóng passkey nuốt click)
            for submit_try in range(3):
                if submit_try == 0:
                    next_btn = _find_visible_box(sx, "#identifierNext button, #identifierNext", scroll_first=True)
                    if next_btn:
                        sx.click_box(next_btn)
                    else:
                        sx.press_key("Enter")
                elif submit_try == 1:
                    logger.info(f"🛡️ [Stealth Gmail] Màn Email chưa chuyển trang -> đóng popup passkey & ấn Enter ({gmail_clean})...")
                    try:
                        sx.press_key("Escape")
                        time.sleep(0.25)
                    except Exception:
                        pass
                    em_box = _find_visible_box(sx, "input#identifierId, input[type='email'], input[name='identifier']", scroll_first=False)
                    if em_box:
                        sx.click_box(em_box)
                        time.sleep(0.2)
                    sx.press_key("Enter")
                else:
                    next_btn = _find_visible_box(sx, "#identifierNext button, #identifierNext", scroll_first=True)
                    if next_btn:
                        sx.click_box(next_btn)
                    else:
                        sx.press_key("Enter")

                # Chờ tối đa 6s xem trang đã rời màn nhập Email hoặc hiện ô Password chưa
                left_email = False
                for _w in range(12):
                    time.sleep(0.5)
                    chk = sx.run_js(
                        """(() => {
                            const href = (location.href || '').toLowerCase();
                            const body = (document.body ? document.body.innerText : '').toLowerCase();
                            const pwd = document.querySelector("input[name='Passwd'], input[type='password']");
                            const pwdVis = Boolean(pwd && getComputedStyle(pwd).display !== 'none' && pwd.getBoundingClientRect().width > 20);
                            const idEl = document.querySelector("input#identifierId, input[name='identifier']");
                            const idVis = Boolean(idEl && getComputedStyle(idEl).display !== 'none' && idEl.getBoundingClientRect().width > 20);
                            const busy = Array.from(document.querySelectorAll('[role="progressbar"], [aria-busy="true"]')).some(el => {
                                if (el.getAttribute('aria-hidden') === 'true') return false;
                                const s = getComputedStyle(el);
                                return s.display !== 'none' && s.visibility !== 'hidden' && el.getBoundingClientRect().width > 10;
                            });
                            return {
                                pwdVis, idVis, busy,
                                notFound: body.includes("couldn't find your google account") || body.includes("không tìm thấy tài khoản google"),
                                moved: !href.includes('/signin/identifier') || href.includes('/challenge/') || href.includes('mail.google.com')
                            };
                        })()"""
                    )
                    if isinstance(chk, dict) and (chk.get("pwdVis") or not chk.get("idVis") or chk.get("moved") or chk.get("notFound")):
                        left_email = True
                        break
                    if isinstance(chk, dict) and chk.get("busy"):
                        # Đang gửi request qua proxy chậm -> chờ thêm chút, không bấm trùng
                        time.sleep(1.5)
                if left_email:
                    break

        # Kiểm tra tài khoản không tồn tại ngay sau bước email
        body_after_email = str(sx.run_js("(document.body ? document.body.innerText : '').slice(0, 600)") or "").lower()
        if "couldn't find your google account" in body_after_email or "không tìm thấy tài khoản google" in body_after_email:
            return "disabled", f"Tài khoản Gmail không tồn tại: {gmail_clean}"

        # Bước 2: Chờ màn nhập Mật khẩu ổn định hoàn toàn rồi gõ bằng Motion.enterText
        _wait_google_botguard_ready(
            sx,
            "Màn nhập Mật khẩu Gmail",
            required_selector="input[name='Passwd'], #password input[type='password'], input[type='password']",
            timeout=50.0,
            quiet=3.5,
            stop_flag=stop_flag,
        )
        if stop_flag is not None and stop_flag.is_set():
            return "stopped", "Đã dừng theo yêu cầu"

        if _detect_logged_in_email(sx):
            logger.info(f"✅ [Stealth Gmail] Đã vào hộp thư Gmail ({gmail_clean}) không cần nhập lại mật khẩu!")
            return "ok", ""

        pwd_box = _find_visible_box(
            sx,
            "input[name='Passwd'], #password input[type='password'], input[type='password']",
            scroll_first=True,
        )
        if not pwd_box:
            cur_u = str(sx.run_js("location.href") or "").lower()
            cur_b = str(sx.run_js("(document.body ? document.body.innerText : '').slice(0, 500)") or "").lower()
            if "couldn't find" in cur_b or "không tìm thấy" in cur_b:
                return "disabled", f"Tài khoản Gmail không tồn tại: {gmail_clean}"
            if any(k in cur_u for k in ("/signin/challenge/", "recaptcha")) or any(
                k in cur_b for k in ("verify it's you", "verify it’s you", "xác minh danh tính", "confirm you're not a robot")
            ):
                return "challenge", f"Google yêu cầu xác minh trước bước mật khẩu (url={cur_u[:80]})"
            return "unavailable", f"Không chuyển được sang ô mật khẩu (url={cur_u[:80]})"

        sx.idle_browse_gesture(stop_flag)
        time.sleep(random.uniform(1.3, 2.3))

        if not _fill_input_via_motion(
            sx,
            "input[name='Passwd'], #password input[type='password'], input[type='password']",
            pwd_clean,
            is_password=True,
        ):
            return "unavailable", "Không điền được ô mật khẩu Google"

        try:
            sx.press_key("Escape")
            time.sleep(0.25)
        except Exception:
            pass

        time.sleep(random.uniform(0.7, 1.3))
        pwd_next = _find_visible_box(sx, "#passwordNext button, #passwordNext", scroll_first=True)
        if pwd_next:
            sx.click_box(pwd_next)
        else:
            sx.press_key("Enter")

        # Bước 3: Theo dõi sau mật khẩu (I understand / speedbump / 2FA / recovery / Inbox / Verify)
        filled_2fa = False
        filled_recovery = False
        speedbump_clicks = 0
        deadline = time.time() + 45.0

        while time.time() < deadline:
            if stop_flag is not None and stop_flag.is_set():
                return "stopped", "Đã dừng theo yêu cầu"
            time.sleep(1.2)
            state = sx.run_js(
                """(() => ({
                    href: location.href || '',
                    title: document.title || '',
                    body: (document.body ? document.body.innerText : '').slice(0, 1200)
                }))()"""
            )
            if not isinstance(state, dict):
                continue

            href = str(state.get("href") or "")
            href_low = href.lower()
            body_low = str(state.get("body") or "").lower()

            if "mail.google.com/mail" in href_low and "accounts.google.com" not in href_low:
                logger.info(f"✅ [Stealth Gmail] Đăng nhập Gmail ({gmail_clean}) thành công — KHÔNG bị Verify Phone!")
                time.sleep(1.5)
                _dismiss_gmail_welcome_modals(sx, wait_seconds=3.5)
                return "ok", ""

            if any(k in body_low for k in ("wrong password", "sai mật khẩu", "mật khẩu không chính xác")):
                return "wrong_password", "Sai mật khẩu Gmail"

            if any(
                k in body_low
                for k in ("account disabled", "your account has been disabled", "tài khoản đã bị vô hiệu hóa")
            ):
                return "disabled", "Tài khoản Gmail bị vô hiệu hóa (Gmail die)"

            # Speedbump / Workspace Terms of Service ("I understand" / "Tôi hiểu" / "Accept" / "Continue")
            if (
                "speedbump" in href_low
                or "gaplustos" in href_low
                or "workspacetermsofservice" in href_low
                or "i understand" in body_low
                or "tôi hiểu" in body_low
                or "welcome to your new account" in body_low
                or "chào mừng bạn đến với tài khoản mới" in body_low
            ) and speedbump_clicks < 5:
                sb_labels = ("i understand", "tôi hiểu", "accept", "chấp nhận", "confirm", "xác nhận", "continue", "tiếp tục")
                btn = _find_button_by_labels(sx, sb_labels)
                if btn:
                    speedbump_clicks += 1
                    logger.info(
                        f"🛡️ [Stealth Gmail] Bấm nút xác nhận điều khoản '{btn.get('text')}' "
                        f"({btn.get('tag')}#{btn.get('id')}, inView={btn.get('inViewport')}, lần {speedbump_clicks})..."
                    )
                    time.sleep(random.uniform(0.5, 1.0))
                    if btn.get("inViewport"):
                        sx.click_box(btn)
                    if speedbump_clicks >= 2 or not btn.get("inViewport"):
                        _js_click_speedbump_button(sx, sb_labels)
                    time.sleep(2.5)
                    continue

            # Passkey / Recovery nudge có thể bỏ qua ("Not now" / "Skip" / "Để sau")
            if any(k in href_low for k in ("passkeyenrollment", "gds.google.com", "recoveryoptions")):
                skip_btn = _find_button_by_labels(
                    sx, ("not now", "để sau", "skip", "bỏ qua", "cancel", "hủy", "confirm", "xác nhận")
                )
                if skip_btn:
                    logger.info(f"🛡️ [Stealth Gmail] Bỏ qua nhắc nhở '{skip_btn.get('text')}'...")
                    sx.click_box(skip_btn)
                    time.sleep(2.0)
                    continue

            # 2FA Authenticator (totpPin)
            if twofa_clean and not filled_2fa and "/signin/challenge/iap" not in href_low:
                totp_box = _find_visible_box(sx, "input#totpPin, input[name='totpPin']", scroll_first=True)
                if totp_box:
                    try:
                        from modules.totp_generator import generate_2fa_code, get_remaining_seconds

                        if get_remaining_seconds(twofa_clean) < 5:
                            time.sleep(6)
                        code = generate_2fa_code(twofa_clean)
                        logger.info(f"🔐 [Stealth Gmail] Nhập mã 2FA cho {gmail_clean}...")
                        if _fill_input_via_motion(sx, "input#totpPin, input[name='totpPin']", code, is_password=False):
                            filled_2fa = True
                            time.sleep(random.uniform(0.6, 1.1))
                            t_next = _find_visible_box(sx, "#totpNext button, #totpNext", scroll_first=True)
                            if t_next:
                                sx.click_box(t_next)
                            else:
                                sx.press_key("Enter")
                            time.sleep(2.5)
                            continue
                    except Exception as exc:
                        logger.debug(f"[Stealth Gmail] Lỗi nhập 2FA: {exc}")

            # Xác nhận email khôi phục
            if rec_clean and not filled_recovery and (
                "recovery" in body_low or "email khôi phục" in body_low or "/challenge/kpe" in href_low
            ):
                rec_box = _find_visible_box(
                    sx, "input#knowledge-preregistered-email-response, input[type='email']", scroll_first=True
                )
                if rec_box:
                    logger.info(f"📧 [Stealth Gmail] Điền email khôi phục ({rec_clean})...")
                    if _fill_input_via_motion(
                        sx,
                        "input#knowledge-preregistered-email-response, input[type='email']",
                        rec_clean,
                        is_password=False,
                    ):
                        filled_recovery = True
                        time.sleep(random.uniform(0.6, 1.1))
                        r_next = _find_button_by_labels(sx, ("next", "tiếp theo", "continue", "tiếp tục"))
                        if r_next:
                            sx.click_box(r_next)
                        else:
                            sx.press_key("Enter")
                        time.sleep(2.5)
                        continue

            # Phát hiện challenge xác minh SĐT / Captcha -> bàn giao cho Selenium + HupSMS
            if any(
                k in href_low
                for k in ("/signin/challenge/iap", "/signin/challenge/ipp", "/signin/challenge/idv", "recaptcha")
            ) or any(
                k in body_low
                for k in ("verify it's you", "verify it’s you", "xác minh danh tính", "confirm you're not a robot")
            ):
                logger.warning(f"⚠️ [Stealth Gmail] Gặp challenge ({href[:85]}) -> chuyển sang luồng xử lý dự phòng.")
                return "challenge", f"Google yêu cầu xác minh ({href[:85]})"

        return "challenge", "Hết thời gian chờ vào hộp thư Gmail sau khi nhập mật khẩu"

    except Exception as exc:
        logger.warning(f"⚠️ [Stealth Gmail] Lỗi kỹ thuật ({exc}) -> chuyển sang luồng Selenium dự phòng.")
        return "unavailable", str(exc)
    finally:
        if sx is not None:
            sx.close()
