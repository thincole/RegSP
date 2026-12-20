"""
Đánh dấu cửa sổ trình duyệt đang cần thao tác (CAPTCHA / xác minh) KHÔNG cướp chuột hay focus.

Thay vì gọi SetForegroundWindow / AttachThreadInput / Page.bringToFront (gây giật cửa sổ
đè lên phần mềm khác và mất chuột/phím), module này chỉ:
  1. Đổi tiêu đề tab thành '⚠️ GIẢI CAPTCHA — ...' để dễ nhận diện.
  2. Nháy biểu tượng Chrome trên thanh taskbar bằng Win32 FlashWindowEx (không giật focus).
"""
import ctypes
import ctypes.wintypes as wintypes
import logging
import os
import threading
import time
from typing import Optional

logger = logging.getLogger(__name__)

MARKER = "⚠️ GIẢI CAPTCHA"
_user32 = ctypes.windll.user32 if os.name == "nt" else None

_FLASHW_CAPTION = 0x00000001
_FLASHW_TRAY = 0x00000002
_FLASHW_ALL = _FLASHW_CAPTION | _FLASHW_TRAY
_FOCUS_LOCK = threading.Lock()


class _FLASHWINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("hwnd", wintypes.HWND),
        ("dwFlags", wintypes.DWORD),
        ("uCount", wintypes.UINT),
        ("dwTimeout", wintypes.DWORD),
    ]


def _find_hwnds_by_title(fragment: str) -> list:
    """Tìm HWND của các cửa sổ có tiêu đề chứa `fragment` (không phân biệt hoa thường)."""
    if _user32 is None or not fragment:
        return []
    found = []
    fragment_low = fragment.lower()

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def _enum(hwnd, _lparam):
        try:
            length = _user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buffer = ctypes.create_unicode_buffer(length + 1)
            _user32.GetWindowTextW(hwnd, buffer, length + 1)
            if fragment_low in buffer.value.lower() and _user32.IsWindowVisible(hwnd):
                found.append(int(hwnd))
        except Exception:
            pass
        return True

    try:
        _user32.EnumWindows(_enum, 0)
    except Exception as exc:
        logger.debug("EnumWindows lỗi: %s", exc)
    return found


def _flash_hwnd(hwnd: int, count: int = 3) -> bool:
    """Nháy taskbar + thanh tiêu đề cửa sổ HWND mà KHÔNG cướp foreground focus."""
    if _user32 is None or not hwnd:
        return False
    try:
        if not _user32.IsWindow(hwnd):
            return False
        info = _FLASHWINFO(
            cbSize=ctypes.sizeof(_FLASHWINFO),
            hwnd=int(hwnd),
            dwFlags=_FLASHW_ALL,
            uCount=max(1, int(count)),
            dwTimeout=0,
        )
        _user32.FlashWindowEx(ctypes.byref(info))
        return True
    except Exception as exc:
        logger.debug("Không nháy được taskbar cho HWND %s: %s", hwnd, exc)
        return False


def _raise_hwnd(hwnd: int) -> bool:
    """Tương thích ngược: chỉ nháy taskbar, không gọi SetForegroundWindow/AttachThreadInput."""
    return _flash_hwnd(hwnd, count=3)


def _resolve_driver_hwnd(driver, wait_for_os: float = 0.25) -> Optional[int]:
    """Xác định chính xác HWND của cửa sổ Chrome gắn với `driver` (có cache trên driver)."""
    if _user32 is None:
        return None
    cached = getattr(driver, "_dsh_hwnd", None)
    if cached:
        try:
            if _user32.IsWindow(int(cached)) and _user32.IsWindowVisible(int(cached)):
                return int(cached)
        except Exception:
            pass

    token = f"[win-{id(driver) & 0xFFFF:04x}-{int(time.time() * 1000) & 0xFFFF:04x}]"
    prev_title = None
    try:
        prev_title = driver.execute_script(
            """
            const prev = document.title || '';
            document.title = arguments[0] + (prev ? ' ' + prev : '');
            return prev;
            """,
            token,
        )
        time.sleep(max(0.05, min(0.4, wait_for_os)))
        hwnds = _find_hwnds_by_title(token)
        if hwnds:
            hwnd = hwnds[0]
            try:
                driver._dsh_hwnd = hwnd
            except Exception:
                pass
            return hwnd
    except Exception as exc:
        logger.debug("Không dò được HWND theo token: %s", exc)
    finally:
        if prev_title is not None:
            try:
                driver.execute_script(
                    """
                    if ((document.title || '').indexOf(arguments[0]) === 0) {
                        document.title = arguments[1];
                    }
                    """,
                    token,
                    prev_title,
                )
            except Exception:
                pass
    return None


def set_title(driver, marker: str = MARKER) -> bool:
    """Đổi tiêu đề tab thành '<marker> — <tiêu đề cũ>'; giữ tiêu đề cũ trong window.__origTitle."""
    try:
        driver.execute_script(
            """
            if (typeof window.__origTitle !== 'string') { window.__origTitle = document.title || ''; }
            document.title = arguments[0] + (window.__origTitle ? ' — ' + window.__origTitle : '');
            """,
            marker,
        )
        return True
    except Exception as exc:
        logger.debug("Không đổi được tiêu đề captcha: %s", exc)
        return False


def clear_title(driver) -> bool:
    """Trả tiêu đề tab về như cũ."""
    try:
        driver.execute_script(
            "if (typeof window.__origTitle === 'string') { document.title = window.__origTitle; delete window.__origTitle; }"
        )
        return True
    except Exception:
        return False


def bring_to_front(driver, flash_title: bool = True, wait_for_os: float = 0.25) -> bool:
    """
    Thông báo cửa sổ đang cần thao tác (đổi tiêu đề tab + nháy taskbar) KHÔNG cướp chuột/focus.
    """
    notified = False
    with _FOCUS_LOCK:
        if flash_title:
            notified = set_title(driver) or notified
        hwnd = _resolve_driver_hwnd(driver, wait_for_os=wait_for_os)
        if hwnd:
            notified = _flash_hwnd(hwnd, count=3) or notified
    return notified


def focus_if_captcha(driver, reason: str = "", enabled: Optional[bool] = None) -> bool:
    """Đánh dấu tab + nháy taskbar khi gặp captcha/xác minh (không bao giờ cướp focus)."""
    if enabled is None:
        try:
            import config
            enabled = bool(getattr(config, "CAPTCHA_FOCUS_WINDOW", False))
        except Exception:
            enabled = False
    # Luôn gắn tiêu đề tab để dễ nhận biết nếu cần; chỉ nháy taskbar khi enabled=True
    if not enabled:
        set_title(driver)
        return False
    ok = bring_to_front(driver)
    if ok:
        logger.warning(f"🔔 Đã đánh dấu tab / nháy taskbar cửa sổ cần thao tác{(' — ' + reason) if reason else ''}")
    return ok
