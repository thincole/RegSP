"""
Gõ bàn phím SAO CHO GIỐNG NGƯỜI bằng Windows SendInput (không CDP, không Selenium).

Vì sao cần: điền giá trị bằng UI Automation (ValuePattern.SetValue) hoặc gán giá trị một phát
là dấu hiệu rõ ràng nhất của tự động hoá — Google thấy ô nhập đổi giá trị tức thời, không có
sự kiện bàn phím thật -> bật "Verify it's you" đòi SĐT. Trong khi gõ tay từng phím thì không
bao giờ bị.

SendInput ở tầng OS tạo ra sự kiện bàn phím THẬT (isTrusted = true, có keydown/keyup, có scan
code), không thể phân biệt với bàn phím vật lý. Module này thêm nhịp gõ có jitter như người.

Không dùng CDP, không dùng Selenium. Có thể cướp focus — chỉ dùng trong bước đăng nhập thủ công.
"""
import ctypes
import os
import random
import time
from typing import Callable, Optional

from utils.logger import get_logger

logger = get_logger()

if os.name == "nt":
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
else:
    _user32 = None
    _kernel32 = None

# ── Hằng số SendInput ────────────────────────────────────────────────────────
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

VK_RETURN = 0x0D
VK_TAB = 0x09
VK_ESCAPE = 0x1B
VK_CONTROL = 0x11
VK_BACK = 0x08
VK_DOWN = 0x28
VK_UP = 0x26


if os.name == "nt":
    ULONG_PTR = wintypes.WPARAM
    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

    class _INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

    _user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    _user32.SendInput.restype = wintypes.UINT


def _send(inputs) -> bool:
    """Gửi một mảng _INPUT tới SendInput; trả True nếu gửi đủ."""
    if _user32 is None:
        return False
    try:
        n = len(inputs)
        arr = (_INPUT * n)(*inputs)
        sent = _user32.SendInput(n, arr, ctypes.sizeof(_INPUT))
        return int(sent) == n
    except Exception as exc:
        logger.debug(f"SendInput lỗi: {exc}")
        return False


def _vk_input(vk: int, keyup: bool = False):
    flags = KEYEVENTF_KEYUP if keyup else 0
    return _INPUT(type=INPUT_KEYBOARD, ki=_KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0))


def _unicode_input(ch: str, keyup: bool = False):
    flags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if keyup else 0)
    return _INPUT(
        type=INPUT_KEYBOARD,
        ki=_KEYBDINPUT(wVk=0, wScan=ord(ch), dwFlags=flags, time=0, dwExtraInfo=0),
    )


def force_foreground(hwnd: int) -> bool:
    """Đưa cửa sổ lên trước để nhận phím (kèm mẹo AttachThreadInput cho Windows chặn cướp focus)."""
    if _user32 is None or not hwnd:
        return False
    try:
        SW_SHOW = 5
        SW_RESTORE = 9
        _user32.ShowWindow(hwnd, SW_SHOW)
        if _user32.IsIconic(hwnd):
            _user32.ShowWindow(hwnd, SW_RESTORE)

        fg_hwnd = _user32.GetForegroundWindow()
        fg_thread = _user32.GetWindowThreadProcessId(fg_hwnd, None)
        cur_thread = _kernel32.GetCurrentThreadId()
        attached = False
        if fg_thread and fg_thread != cur_thread:
            attached = bool(_user32.AttachThreadInput(cur_thread, fg_thread, True))
        try:
            _user32.BringWindowToTop(hwnd)
            _user32.SetForegroundWindow(hwnd)
            _user32.SetActiveWindow(hwnd)
            _user32.SetFocus(hwnd)
        finally:
            if attached:
                try:
                    _user32.AttachThreadInput(cur_thread, fg_thread, False)
                except Exception:
                    pass
        time.sleep(0.15)
        return int(_user32.GetForegroundWindow()) == int(hwnd)
    except Exception as exc:
        logger.debug(f"Không đưa được cửa sổ lên trước: {exc}")
        return False


def press_key(vk: int, hold_range=(0.04, 0.11)) -> bool:
    """Bấm một phím (mặc định như người: giữ 40-110ms rồi nhả)."""
    if _user32 is None:
        return False
    hold = random.uniform(*hold_range)
    ok = _send([_vk_input(vk, False)])
    time.sleep(hold)
    ok = _send([_vk_input(vk, True)]) and ok
    time.sleep(random.uniform(0.05, 0.14))
    return ok


def press_enter(stop_flag=None) -> bool:
    if stop_flag is not None and stop_flag.is_set():
        return False
    return press_key(VK_RETURN)


# ── Mouse (SendInput) ────────────────────────────────────────────────────────
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004


def _mouse_input(dx: int, dy: int, flags: int):
    return _INPUT(
        type=0,
        mi=_MOUSEINPUT(dx=dx, dy=dy, mouseData=0, dwFlags=flags, time=0, dwExtraInfo=0),
    )


def mouse_move_to(x: int, y: int, steps: int = 26, duration: float = 0.6) -> bool:
    """Di chuyển chuột tới toạ độ (x, y) màn hình theo đường cong nhỏ, có nhịp như người."""
    if _user32 is None:
        return False
    try:
        cur = ctypes.wintypes.POINT()
        _user32.GetCursorPos(ctypes.byref(cur))
        start_x, start_y = int(cur.x), int(cur.y)
        steps = max(2, int(steps))
        # đường đi hơi cong: thêm độ lệch ngang/dọc nhỏ ngẫu nhiên ở giữa đường
        bend_x = random.uniform(-18, 18)
        bend_y = random.uniform(-12, 12)
        for i in range(1, steps + 1):
            t = i / steps
            e = 1 - (1 - t) ** 2  # ease-out
            bulge = (1 - abs(2 * t - 1))  # phồng lên ở giữa
            nx = int(start_x + (x - start_x) * e + bend_x * bulge)
            ny = int(start_y + (y - start_y) * e + bend_y * bulge)
            _user32.SetCursorPos(nx, ny)
            time.sleep(max(0.004, duration / steps) + random.uniform(-0.002, 0.006))
        _user32.SetCursorPos(int(x), int(y))
        time.sleep(random.uniform(0.1, 0.25))
        return True
    except Exception as exc:
        logger.debug(f"Không di chuyển được chuột: {exc}")
        return False


def mouse_click(x: int, y: int, stop_flag=None) -> bool:
    """Di chuyển tới (x, y) rồi bấm chuột trái (SendInput)."""
    if _user32 is None:
        return False
    if stop_flag is not None and stop_flag.is_set():
        return False
    try:
        mouse_move_to(int(x), int(y))
        time.sleep(random.uniform(0.08, 0.22))
        down = _send([_mouse_input(0, 0, MOUSEEVENTF_LEFTDOWN)])
        time.sleep(random.uniform(0.05, 0.14))
        up = _send([_mouse_input(0, 0, MOUSEEVENTF_LEFTUP)])
        time.sleep(random.uniform(0.12, 0.3))
        return bool(down and up)
    except Exception as exc:
        logger.debug(f"Không bấm được chuột: {exc}")
        return False


# ── Clipboard ────────────────────────────────────────────────────────────────
def set_clipboard(text: str) -> bool:
    """Đặt nội dung vào clipboard hệ thống (Unicode)."""
    try:
        import win32clipboard
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32clipboard.CF_UNICODETEXT, text or "")
        finally:
            win32clipboard.CloseClipboard()
        return True
    except Exception as exc:
        logger.debug(f"Không đặt được clipboard: {exc}")
        return False


def paste_clipboard(stop_flag=None) -> bool:
    """Bấm Ctrl+V bằng SendInput (bàn phím thật) để dán clipboard vào ô đang focus."""
    if _user32 is None:
        return False
    if stop_flag is not None and stop_flag.is_set():
        return False
    try:
        _send([_vk_input(VK_CONTROL, False)])
        _send([_vk_input(ord("V"), False)])
        time.sleep(random.uniform(0.04, 0.09))
        _send([_vk_input(ord("V"), True)])
        _send([_vk_input(VK_CONTROL, True)])
        time.sleep(random.uniform(0.1, 0.2))
        return True
    except Exception as exc:
        logger.debug(f"Không dán được clipboard: {exc}")
        return False


def select_all_and_delete() -> None:
    """Ctrl+A rồi Backspace để xoá sạch ô đang focus."""
    if _user32 is None:
        return
    _send([_vk_input(VK_CONTROL, False)])
    _send([_vk_input(ord("A"), False)])
    _send([_vk_input(ord("A"), True)])
    _send([_vk_input(VK_CONTROL, True)])
    time.sleep(0.08)
    press_key(VK_BACK)


def type_text(
    text: str,
    min_delay: float = 0.055,
    max_delay: float = 0.165,
    stop_flag=None,
    progress: Optional[Callable[[int, int], None]] = None,
) -> bool:
    """
    Gõ từng ký tự bằng SendInput (KEYEVENTF_UNICODE) với nhịp ngẫu nhiên như người.

    Có jitter + thỉnh thoảng dừng ngẫu nhiên 0.2-0.5s (như người đọc lại) để nhịp gõ
    không đều máy móc — đây chính là chỗ Google hay bắt lỗi tự động hoá.
    """
    if _user32 is None:
        return False
    total = len(text or "")
    for idx, ch in enumerate(text or ""):
        if stop_flag is not None and stop_flag.is_set():
            return False
        if ch == "\n":
            press_key(VK_RETURN)
        elif ch == "\t":
            press_key(VK_TAB)
        else:
            # keydown + keyup với thời gian nhả ngẫu nhiên
            down = _send([_unicode_input(ch, False)])
            time.sleep(random.uniform(0.018, 0.065))
            up = _send([_unicode_input(ch, True)])
            if not (down and up):
                return False
        if progress:
            try:
                progress(idx + 1, total)
            except Exception:
                pass
        time.sleep(random.uniform(min_delay, max_delay))
        # thỉnh thoảng nghỉ ngắn hơn/chậm hơn như người
        roll = random.random()
        if roll < 0.04:
            time.sleep(random.uniform(0.25, 0.55))
        elif roll < 0.10:
            time.sleep(random.uniform(0.12, 0.22))
    return True
