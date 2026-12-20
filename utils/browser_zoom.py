"""
Module zoom trình duyệt (đã vô hiệu hoá theo yêu cầu để tránh zoom sai tỉ lệ và
tránh cướp focus / bắn phím Ctrl toàn cục bằng user32.keybd_event).

Giữ lại chữ ký hàm `set_zoom` / `reset_zoom` dạng no-op để tương thích ngược.
"""
from typing import Optional

CHROME_LEVELS = [25, 33, 50, 67, 75, 80, 90, 100, 110, 125, 150, 175, 200, 250, 300, 400, 500]


def current_inner_width(driver) -> int:
    try:
        return int(driver.execute_script("return window.innerWidth || 0;") or 0)
    except Exception:
        return 0


def reset_zoom(driver) -> None:
    """No-op: tính năng tự động zoom đã được tắt."""
    return None


def set_zoom(driver, percent: float = 100, verify: bool = True) -> Optional[str]:
    """No-op: tính năng tự động zoom đã được tắt để không cướp focus/chuột."""
    return None
