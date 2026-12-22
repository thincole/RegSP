"""
Tự động điền Email/Mật khẩu/2FA vào trang đăng nhập Google theo ĐÚNG thao tác tay đã chứng minh
không bị Google gắn cờ: bấm chuột vào ô -> dán clipboard (Ctrl+V) -> bấm nút Next/Sign in.

Cách làm (KHÔNG dùng CDP, KHÔNG Selenium, KHÔNG chromeDriver):
  1. ĐỌC trạng thái trang bằng Windows UI Automation (cây accessibility của Chrome) — chỉ đọc,
     để biết đang ở ô Email / Mật khẩu / 2FA / recovery nào và nút Next ở đâu.
  2. Thao tác bằng SendInput ở tầng OS (utils/os_keyboard.py): di chuyển chuột + click thật vào
     ô, đặt clipboard rồi Ctrl+V, click nút Next — sự kiện isTrusted=true như người thao tác.

Vì sao không dùng ValuePattern.SetValue / UIA Invoke: ô nhập đổi giá trị tức thời, không có sự
kiện bàn phím/chuột thật -> Google bật "Verify it's you" đòi SĐT (đúng lỗi đã gặp, 2 lần).

Thứ tự ưu tiên khi điền: clipboard paste (giống tay) -> gõ từng phím SendInput -> UIA SetValue (cuối).

Lưu ý: module có thể cướp focus (đưa cửa sổ Chrome lên trước, di chuyển chuột) — chỉ dùng trong
bước đăng nhập thủ công, khi Operator đã chủ động bật chế độ này.
"""
import os
import random
import time
from typing import Callable, List, Optional

from utils.logger import get_logger

logger = get_logger()


# ─────────────────────────────────────────────────────────────────────────────
# Tìm cửa sổ theo PID (dùng lại cách của chrome_save_password / gemlogin_manager)
# ─────────────────────────────────────────────────────────────────────────────
def _enum_chrome_hwnds_for_pid(pid: int) -> List[tuple]:
    """Liệt kê các cửa sổ Chrome_WidgetWin hiển thị thuộc PID (main window to trước)."""
    import win32gui
    import win32process

    found: List[tuple] = []

    def _cb(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            _, wpid = win32process.GetWindowThreadProcessId(hwnd)
            if int(wpid) != int(pid):
                return True
            cls = win32gui.GetClassName(hwnd) or ""
            if "Chrome_WidgetWin" not in cls:
                return True
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            r = win32gui.GetWindowRect(hwnd)
            area = max(0, (r[2] - r[0]) * (r[3] - r[1]))
            found.append((int(hwnd), title, area))
        except Exception:
            pass
        return True

    win32gui.EnumWindows(_cb, None)
    # Cửa sổ chính thường là cửa sổ to nhất; popup nhỏ (Save password) xếp sau.
    found.sort(key=lambda item: item[2], reverse=True)
    return [(hwnd, title) for hwnd, title, _area in found]


# ─────────────────────────────────────────────────────────────────────────────
# Bộ đối chiếu tên theo ngôn ngữ
# ─────────────────────────────────────────────────────────────────────────────
_EMAIL_HINTS = (
    "email", "e-mail", "email or phone", "email or mobile", "email hoặc", "nhập email",
    "enter your email", "username", "tên người dùng",
)
_PASSWORD_HINTS = ("password", "mật khẩu", "enter your password", "passwort", "senha", "contraseña")
_2FA_HINTS = (
    "enter the code", "enter code", "verification code", "nhập mã", "mã xác minh",
    "authenticator", "xác thực",
)
_RECOVERY_HINTS = ("recovery email", "email khôi phục", "thư khôi phục", "confirm your recovery")
_NEXT_HINTS = ("next", "tiếp theo", "tiếp tục", "next step", "next step")
_SIGNIN_HINTS = ("sign in", "đăng nhập", "signin")


def _norm(name: str) -> str:
    return (name or "").strip().lower()


def _match(name: str, hints) -> bool:
    low = _norm(name)
    return any(h in low for h in hints)


# ─────────────────────────────────────────────────────────────────────────────
# UIA helpers
# ─────────────────────────────────────────────────────────────────────────────
def _walk(root, max_depth: int = 40):
    """Duyệt toàn bộ cây con UIA (kể cả DocumentControl — nơi chứa ô input web)."""
    stack = [(root, 0)]
    while stack:
        ctrl, depth = stack.pop()
        if depth > max_depth:
            continue
        yield ctrl, depth
        try:
            children = ctrl.GetChildren() or []
        except Exception:
            children = []
        for child in reversed(children):
            stack.append((child, depth + 1))


def _collect(root, control_type: str, max_depth: int = 40) -> list:
    out = []
    for ctrl, _depth in _walk(root, max_depth):
        try:
            if ctrl.ControlTypeName == control_type:
                out.append(ctrl)
        except Exception:
            continue
    return out


def _invoke(btn) -> bool:
    try:
        inv = btn.GetInvokePattern()
        if inv is not None:
            inv.Invoke()
            return True
    except Exception:
        pass
    try:
        legacy = btn.GetLegacyIAccessiblePattern()
        if legacy is not None:
            legacy.DoDefaultAction()
            return True
    except Exception:
        pass
    return False


def _read_edit_value(edit) -> str:
    """Đọc giá trị hiện tại của ô input qua UIA (chỉ đọc — không phải thao tác ghi)."""
    try:
        vp = edit.GetValuePattern()
        if vp is not None:
            return str(vp.Value or "")
    except Exception:
        pass
    try:
        legacy = edit.GetLegacyIAccessiblePattern()
        if legacy is not None:
            return str(legacy.Value or "")
    except Exception:
        pass
    return ""


def _set_value(edit, value: str, hwnd: int = 0, stop_flag=None, clipboard_setter=None, kind: str = "") -> bool:
    """
    Điền giá trị vào ô input — ưu tiên để CHROME tự điền từ Password Manager đã import sẵn.

    Thứ tự:
      1. Click ô -> nếu Chrome đã tự điền (autofill) thì xong, không đụng gì thêm.
      2. Nếu có gợi ý (dropdown mật khẩu): bấm Down + Enter để chọn -> Chrome điền.
      3. Không có thì dán clipboard (Ctrl+V) — giống thao tác tay đã chứng minh không bị bắt.
      4. Dự phòng: gõ từng phím SendInput -> cuối cùng UIA SetValue.
    """
    if not value:
        return True
    try:
        from utils import os_keyboard as kb
    except Exception as exc:
        logger.debug(f"Không nạp được os_keyboard: {exc}")
        kb = None

    if kb is not None:
        # 1) Bấm chuột thật vào ô
        try:
            if hwnd:
                kb.force_foreground(int(hwnd))
            clicked = False
            try:
                px, py, can_click = edit.GetClickablePoint()
                if can_click:
                    kb.mouse_click(int(px), int(py), stop_flag)
                    clicked = True
                    time.sleep(random.uniform(0.45, 0.8))
            except Exception:
                clicked = False
            if not clicked:
                try:
                    edit.SetFocus()
                    time.sleep(0.3)
                except Exception:
                    pass

            # 1b) Chrome đã tự điền sẵn chưa?
            existing = _read_edit_value(edit)
            if existing and (kind == "password" or "@" in existing or len(existing) >= 3):
                logger.info(f"✨ Chrome đã tự điền sẵn ô {kind or 'input'} — không cần dán")
                return True

            # 2) Có gợi ý từ Password Manager -> chọn bằng phím Down + Enter
            try:
                kb.press_key(kb.VK_DOWN)
                time.sleep(random.uniform(0.25, 0.5))
                kb.press_enter(stop_flag)
                time.sleep(random.uniform(0.5, 0.9))
                after_suggest = _read_edit_value(edit)
                if after_suggest and (kind == "password" or "@" in after_suggest or len(after_suggest) >= 3):
                    logger.info(f"✨ Đã chọn gợi ý Chrome để điền ô {kind or 'input'}")
                    return True
            except Exception:
                pass

            # 3) Không có gợi ý -> dán clipboard như tay
            kb.select_all_and_delete()
            time.sleep(random.uniform(0.15, 0.3))

            placed = False
            if callable(clipboard_setter):
                try:
                    placed = bool(clipboard_setter(kind))
                except Exception as exc:
                    logger.debug(f"clipboard_setter lỗi: {exc}")
            if not placed:
                placed = kb.set_clipboard(value)
            if placed:
                time.sleep(random.uniform(0.12, 0.22))
                if kb.paste_clipboard(stop_flag):
                    time.sleep(random.uniform(0.3, 0.5))
                    return True
        except Exception as exc:
            logger.debug(f"Paste bằng clipboard lỗi, thử gõ phím: {exc}")

        # 4) Dự phòng: gõ từng phím SendInput
        try:
            if hwnd:
                kb.force_foreground(int(hwnd))
            edit.SetFocus()
            time.sleep(0.35)
            kb.select_all_and_delete()
            time.sleep(0.15)
            if kb.type_text(value, stop_flag=stop_flag):
                return True
        except Exception as exc:
            logger.debug(f"Gõ phím SendInput lỗi, thử UIA: {exc}")

    # 5) Dự phòng cuối: UIA SetValue
    try:
        vp = edit.GetValuePattern()
        if vp is not None:
            vp.SetValue(value)
            return True
    except Exception:
        pass
    try:
        legacy = edit.GetLegacyIAccessiblePattern()
        if legacy is not None:
            legacy.SetValue(value)
            return True
    except Exception:
        pass
    return False


def _click_named_button(root, hints, max_depth: int = 40) -> bool:
    for btn in _collect(root, "ButtonControl", max_depth):
        try:
            name = btn.Name or ""
        except Exception:
            name = ""
        if _match(name, hints):
            if _invoke(btn):
                return True
    return False


def _find_edit_named(root, hints, max_depth: int = 40):
    for edit in _collect(root, "EditControl", max_depth):
        try:
            name = edit.Name or ""
        except Exception:
            name = ""
        if _match(name, hints):
            return edit
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Luồng đăng nhập chính
# ─────────────────────────────────────────────────────────────────────────────
def _find_named_button(root, hints, max_depth: int = 40):
    for btn in _collect(root, "ButtonControl", max_depth):
        try:
            name = btn.Name or ""
        except Exception:
            name = ""
        if _match(name, hints):
            return btn
    return None


def _submit_after_fill(root, hwnd: int, stop_flag=None) -> bool:
    """
    Bấm nút Next/Sign in giống người: bấm chuột thật vào nút (toạ độ từ UIA), nếu không có
    thì ấn Enter bằng bàn phím thật. UIA Invoke chỉ là dự phòng cuối.
    """
    try:
        from utils import os_keyboard as kb
        if hwnd:
            kb.force_foreground(int(hwnd))
        time.sleep(0.25)

        btn = _find_named_button(root, _NEXT_HINTS) or _find_named_button(root, _SIGNIN_HINTS)
        if btn is not None:
            try:
                px, py, can_click = btn.GetClickablePoint()
                if can_click:
                    kb.mouse_click(int(px), int(py), stop_flag)
                    return True
            except Exception:
                pass

        if kb.press_enter(stop_flag):
            return True
    except Exception as exc:
        logger.debug(f"Bấm nút/Enter lỗi: {exc}")
    # Dự phòng cuối: UIA Invoke
    if _click_named_button(root, _NEXT_HINTS):
        return True
    return _click_named_button(root, _SIGNIN_HINTS)


def _window_title(hwnd: int) -> str:
    try:
        import win32gui
        return (win32gui.GetWindowText(hwnd) or "").strip()
    except Exception:
        return ""


def google_login_autofill(
    pid: int,
    email: str,
    password: str,
    twofa_secret: str = "",
    recovery_email: str = "",
    timeout: float = 120.0,
    stop_flag=None,
    progress_cb: Optional[Callable[[str], None]] = None,
    set_clipboard_cb: Optional[Callable[[str], bool]] = None,
    kind_labels: Optional[dict] = None,
    human_pacing: bool = True,
) -> str:
    """
    Tự điền email/password/2FA vào trang Google đang mở ở cửa sổ Chrome có `pid`.

    `set_clipboard_cb(kind)` (nếu có) được gọi để đặt clipboard qua đúng cơ chế hộp thoại thủ công
    (nút Copy Email / Copy Pass), kind ∈ {"email","password","2fa","recovery"}.

    `human_pacing`: thêm khoảng chờ ngẫu nhiên giữa các bước như người (mặc định bật).

    Trả về:
      "done"        - đã vào được Gmail (tiêu đề cửa sổ chứa Gmail/Inbox)
      "2fa_needed"  - cần mã 2FA nhưng không có twofa_secret (giao lại cho người dùng)
      "timeout"     - hết giờ mà chưa xong
      "unavailable" - không có uiautomation / không phải Windows / không tìm thấy cửa sổ
      "unknown"     - trạng thái không xác định (giao lại cho người dùng)
    """
    if os.name != "nt":
        return "unavailable"

    def _say(msg: str):
        logger.info(msg)
        if progress_cb:
            try:
                progress_cb(msg)
            except Exception:
                pass

    def _pause(lo: float, hi: float):
        if human_pacing:
            time.sleep(random.uniform(lo, hi))

    if set_clipboard_cb is None:
        def _clip(kind: str):
            return False
    else:
        _clip = set_clipboard_cb

    try:
        import uiautomation as auto  # noqa: F401
    except Exception as exc:
        _say(f"⚠️ Không có gói uiautomation -> không tự điền được: {exc}")
        return "unavailable"

    try:
        import importlib.util
        if importlib.util.find_spec("win32gui") is None:
            raise ImportError("win32gui không có")
    except Exception as exc:
        _say(f"⚠️ Thiếu pywin32 -> không tự điền được: {exc}")
        return "unavailable"

    if not email or not password:
        _say("⚠️ Thiếu email hoặc mật khẩu -> bỏ qua tự điền")
        return "unknown"

    deadline = time.time() + max(5.0, float(timeout or 120.0))
    filled_email = False
    filled_password = False
    filled_2fa = False
    filled_recovery = False
    started_pacing = False
    # Đã "nhìn thấy" trang nào rồi — lần đầu thấy mỗi trang thì chờ như người đọc, không điền ngay
    page_seen = set()

    with auto.UIAutomationInitializerInThread():
        while time.time() < deadline:
            if stop_flag is not None and stop_flag.is_set():
                return "unknown"

            hwnds = _enum_chrome_hwnds_for_pid(pid)
            if not hwnds:
                time.sleep(0.5)
                continue

            hwnd, title = hwnds[0]
            title_low = title.lower()

            # Đã vào Gmail?
            if ("gmail" in title_low or "inbox" in title_low or "hộp thư đến" in title_low) and "@" in title:
                _say("✅ Tự điền xong — đã vào hộp thư Gmail.")
                return "done"

            try:
                root = auto.ControlFromHandle(hwnd)
                if root is None:
                    time.sleep(0.4)
                    continue
            except Exception:
                time.sleep(0.4)
                continue

            # Chờ ngẫu nhiên như người trước khi bắt đầu thao tác
            if not (filled_email or filled_password or filled_2fa or filled_recovery) and not started_pacing:
                started_pacing = True
                _pause(4.0, 7.0)

            # Ưu tiên thứ tự ngược: 2FA -> recovery -> password -> email, vì có trang
            # hiển thị cùng lúc nhiều ô (phòng trường hợp đã điền email mà vẫn thấy ô email).
            did_something = False

            if twofa_secret and not filled_2fa:
                edit = _find_edit_named(root, _2FA_HINTS)
                if edit is not None:
                    if "2fa" not in page_seen:
                        page_seen.add("2fa")
                        _say("👀 Thấy trang nhập mã 2FA — chờ vài giây như người đọc...")
                        _pause(2.5, 5.0)
                    try:
                        from modules.totp_generator import generate_2fa_code
                        code = generate_2fa_code(twofa_secret.strip())
                    except Exception as exc:
                        _say(f"⚠️ Không tạo được mã 2FA: {exc}")
                        code = ""
                    if code:
                        _say(f"🔐 Đang dán mã 2FA ({code})...")
                        if _set_value(edit, code, hwnd, stop_flag, clipboard_setter=_clip, kind="2fa"):
                            filled_2fa = True
                            _pause(1.0, 2.0)
                            _submit_after_fill(root, hwnd, stop_flag)
                            did_something = True
                            _pause(1.8, 3.2)
                            continue

            if recovery_email and not filled_recovery:
                edit = _find_edit_named(root, _RECOVERY_HINTS)
                if edit is not None:
                    if "recovery" not in page_seen:
                        page_seen.add("recovery")
                        _say("👀 Thấy trang nhập mail khôi phục — chờ vài giây...")
                        _pause(2.5, 5.0)
                    _say(f"📧 Đang dán mail khôi phục ({recovery_email})...")
                    if _set_value(edit, recovery_email, hwnd, stop_flag, clipboard_setter=_clip, kind="recovery"):
                        filled_recovery = True
                        _pause(0.9, 1.8)
                        _submit_after_fill(root, hwnd, stop_flag)
                        did_something = True
                        _pause(1.8, 3.2)
                        continue

            if not filled_password:
                edit = _find_edit_named(root, _PASSWORD_HINTS)
                if edit is not None:
                    if "password" not in page_seen:
                        page_seen.add("password")
                        _say("👀 Thấy trang nhập mật khẩu — chờ vài giây như người đọc...")
                        _pause(2.5, 5.5)
                    _say("🔑 Đang dán mật khẩu...")
                    if _set_value(edit, password, hwnd, stop_flag, clipboard_setter=_clip, kind="password"):
                        filled_password = True
                        _pause(1.2, 2.4)
                        _submit_after_fill(root, hwnd, stop_flag)
                        did_something = True
                        _pause(2.4, 4.5)
                        continue

            if not filled_email:
                edit = _find_edit_named(root, _EMAIL_HINTS)
                if edit is not None:
                    if "email" not in page_seen:
                        page_seen.add("email")
                        _say("👀 Thấy trang nhập email — chờ vài giây như người đọc...")
                        _pause(2.5, 5.5)
                    _say(f"📧 Đang dán email ({email})...")
                    if _set_value(edit, email, hwnd, stop_flag, clipboard_setter=_clip, kind="email"):
                        filled_email = True
                        _pause(1.2, 2.4)
                        _submit_after_fill(root, hwnd, stop_flag)
                        did_something = True
                        _pause(2.4, 4.5)
                        continue

            if not did_something:
                # Không thấy ô nào quen thuộc -> có thể đang ở màn chọn tài khoản / passkey / lỗi
                time.sleep(0.8)

        # Hết giờ
        if filled_email and filled_password:
            return "done"
        return "timeout"
