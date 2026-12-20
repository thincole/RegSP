"""
Tự động bấm nút 'Save' (Lưu) trên hộp thoại native 'Save password?' / 'Update password?'
của Chromium/Chrome bằng Windows UI Automation (InvokePattern / LegacyIAccessible).

Hoạt động hoàn toàn ở nền:
  - KHÔNG cướp focus cửa sổ hay giật cửa sổ lên trước.
  - KHÔNG di chuyển chuột hay gửi phím toàn cục.
  - Khớp đúng `browser_pid` của trình duyệt gắn với `driver` nên an toàn khi chạy song song nhiều luồng.
"""
import os
import time
from typing import List, Optional, Tuple

from utils.logger import get_logger

logger = get_logger()

_BUBBLE_TITLE_HINTS = (
    "save password",
    "update password",
    "lưu mật khẩu",
    "cập nhật mật khẩu",
    "simpan sandi",
    "perbarui sandi",
    "simpan kata laluan",
    "kemas kini kata laluan",
    "zapisać hasło",
    "zaktualizować hasło",
)

_SAVE_BTN_NAMES = {
    "save",
    "update",
    "lưu",
    "cập nhật",
    "simpan",
    "perbarui",
    "zapisz",
    "zaktualizuj",
}

_DISMISS_BTN_NAMES = {
    "never",
    "no thanks",
    "nope",
    "không bao giờ",
    "không, cảm ơn",
    "tidak pernah",
    "tidak, terima kasih",
    "nigdy",
    "nie, dziękuję",
}


def _resolve_browser_pid(driver) -> Optional[int]:
    """Lấy PID tiến trình browser Chrome gắn với `driver` (ưu tiên cache từ APTMBrowser / HWND)."""
    if os.name != "nt" or driver is None:
        return None

    cached_pid = getattr(driver, "_dsh_browser_pid", None)
    if cached_pid:
        try:
            pid_int = int(cached_pid)
            if pid_int > 0:
                return pid_int
        except (TypeError, ValueError):
            pass

    try:
        import win32process
        from utils.window_focus import _resolve_driver_hwnd

        hwnd = _resolve_driver_hwnd(driver, wait_for_os=0.15)
        if hwnd:
            _, pid = win32process.GetWindowThreadProcessId(int(hwnd))
            if pid and int(pid) > 0:
                try:
                    driver._dsh_browser_pid = int(pid)
                except Exception:
                    pass
                return int(pid)
    except Exception as exc:
        logger.debug(f"Không xác định được browser PID cho driver: {exc}")
    return None


def _enum_chrome_hwnds_for_pid(pid: int) -> List[Tuple[int, str]]:
    """Liệt kê tất cả cửa sổ Chrome_WidgetWin hiển thị thuộc đúng PID (bao gồm popup bubble)."""
    import win32gui
    import win32process

    found: List[Tuple[int, str]] = []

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
            found.append((int(hwnd), title))
        except Exception:
            pass
        return True

    win32gui.EnumWindows(_cb, None)
    return found


def _invoke_uia_button(btn) -> bool:
    """Kích hoạt nút UIA ở nền (không cướp focus / không di chuột)."""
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


def _collect_buttons_in_subtree(root_ctrl, max_depth: int = 8) -> List:
    """Thu thập toàn bộ ButtonControl trong cây con UIA (giới hạn độ sâu, bỏ qua Web Document)."""
    buttons = []
    stack = [(root_ctrl, 0)]
    while stack:
        ctrl, depth = stack.pop()
        if depth > max_depth:
            continue
        try:
            ctype = ctrl.ControlTypeName
        except Exception:
            continue
        # Bỏ qua nội dung trang web (DocumentControl) để không bao giờ bấm nhầm nút 'Save' của website
        if ctype == "DocumentControl":
            continue
        if ctype == "ButtonControl":
            buttons.append(ctrl)
            continue
        if depth == max_depth:
            continue
        try:
            children = ctrl.GetChildren() or []
        except Exception:
            children = []
        for child in reversed(children):
            stack.append((child, depth + 1))
    return buttons


def _try_click_save_in_hwnd(hwnd: int, title: str, auto_mod) -> bool:
    """Kiểm tra 1 HWND của Chrome xem có phải bubble 'Save password?' không; nếu đúng thì bấm Save."""
    try:
        ctrl = auto_mod.ControlFromHandle(hwnd)
        if ctrl is None:
            return False
    except Exception:
        return False

    title_low = (title or "").lower()
    ctrl_name_low = ""
    try:
        ctrl_name_low = (ctrl.Name or "").strip().lower()
    except Exception:
        pass

    is_pwd_bubble = any(h in title_low or h in ctrl_name_low for h in _BUBBLE_TITLE_HINTS)

    # Nếu chưa khớp ngay ở root title, kiểm tra các nút UI trong chrome-chrome (đã loại bỏ DocumentControl):
    # bubble Save password luôn có cặp nút (Save/Update) + (Never/No thanks).
    buttons = _collect_buttons_in_subtree(ctrl, max_depth=8)
    if not buttons:
        return False

    save_btn = None
    save_name = ""
    has_dismiss_btn = False
    for btn in buttons:
        try:
            bname = (btn.Name or "").strip().lower()
        except Exception:
            continue
        if not bname:
            continue
        if bname in _SAVE_BTN_NAMES and save_btn is None:
            save_btn = btn
            save_name = bname
        elif bname in _DISMISS_BTN_NAMES:
            has_dismiss_btn = True

    if save_btn is None:
        return False

    if not is_pwd_bubble and not has_dismiss_btn:
        return False

    if _invoke_uia_button(save_btn):
        logger.info(
            f"💾 Đã tự động bấm '{save_name.title()}' trên hộp thoại Chrome 'Save password?' (HWND={hwnd})"
        )
        return True
    return False


def click_chrome_save_password(driver, timeout: float = 0.0, poll_interval: float = 0.25) -> bool:
    """
    Tìm và bấm nút 'Save' trên hộp thoại Chrome 'Save password?' của đúng cửa sổ `driver`.

    Args:
        driver: Selenium WebDriver đang gắn với cửa sổ Chrome/APTMBrowser.
        timeout: Thời gian tối đa chờ hộp thoại xuất hiện (giây). 0 = kiểm tra 1 lần ngay.
        poll_interval: Khoảng nghỉ giữa các lần quét khi timeout > 0.

    Returns:
        True nếu đã phát hiện và bấm thành công nút Save/Update, ngược lại False.
    """
    if os.name != "nt" or driver is None:
        return False

    pid = _resolve_browser_pid(driver)
    if not pid:
        return False

    try:
        import uiautomation as auto
    except Exception as exc:
        logger.debug(f"uiautomation không khả dụng: {exc}")
        return False

    deadline = time.time() + max(0.0, float(timeout or 0.0))
    try:
        with auto.UIAutomationInitializerInThread():
            while True:
                hwnds = _enum_chrome_hwnds_for_pid(pid)
                # Ưu tiên các cửa sổ popup nhỏ/có tiêu đề khớp Save password trước cửa sổ chính
                hwnds.sort(
                    key=lambda item: (
                        0 if any(h in item[1].lower() for h in _BUBBLE_TITLE_HINTS) else 1,
                        len(item[1]),
                    )
                )
                for hwnd, title in hwnds:
                    if _try_click_save_in_hwnd(hwnd, title, auto):
                        return True
                if time.time() >= deadline:
                    return False
                time.sleep(max(0.1, float(poll_interval)))
    except Exception as exc:
        logger.debug(f"Lỗi khi kiểm tra hộp thoại Save password?: {exc}")
        return False
