"""
Đặt cửa sổ lên MÀN HÌNH THỨ 2 (để màn 1 giữ nguyên cho công việc chính).

Dùng ctypes EnumDisplayMonitors — không cần cài thêm gì, chạy được trên Windows 10/11.
"""
import ctypes
import ctypes.wintypes as wintypes
import logging
import os
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

MONITORINFOF_PRIMARY = 0x1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

Rect = Tuple[int, int, int, int]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def list_monitors() -> List[dict]:
    """Trả danh sách màn hình: [{'x','y','w','h','primary'}] theo thứ tự Windows trả về."""
    monitors: List[dict] = []
    if os.name != "nt":
        return monitors
    try:
        user32 = ctypes.windll.user32
        monitor_proc = ctypes.WINFUNCTYPE(
            ctypes.c_int,
            wintypes.HMONITOR,
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            wintypes.LPARAM,
        )
        user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
        user32.GetMonitorInfoW.restype = wintypes.BOOL
        user32.EnumDisplayMonitors.argtypes = [
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            monitor_proc,
            wintypes.LPARAM,
        ]
        user32.EnumDisplayMonitors.restype = wintypes.BOOL

        def _callback(hmonitor, _hdc, _rect, _data):
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                work = info.rcWork
                monitors.append({
                    "x": int(work.left),
                    "y": int(work.top),
                    "w": int(work.right - work.left),
                    "h": int(work.bottom - work.top),
                    "primary": bool(info.dwFlags & MONITORINFOF_PRIMARY),
                })
            return 1

        user32.EnumDisplayMonitors(None, None, monitor_proc(_callback), 0)
    except Exception as exc:  # pragma: no cover - chỉ chạy trên Windows
        logger.debug("Không đọc được danh sách màn hình: %s", exc)
    return monitors


def primary_rect() -> Rect:
    """(x, y, w, h) của màn chính."""
    monitors = list_monitors()
    for monitor in monitors:
        if monitor.get("primary"):
            return monitor["x"], monitor["y"], monitor["w"], monitor["h"]
    if monitors:
        first = monitors[0]
        return first["x"], first["y"], first["w"], first["h"]
    return 0, 0, 1920, 1040


def secondary_rect() -> Optional[Rect]:
    """(x, y, w, h) của màn phụ; None nếu chỉ có một màn hình."""
    monitors = list_monitors()
    if len(monitors) < 2:
        return None
    secondary = [m for m in monitors if not m["primary"]]
    if not secondary:
        return None
    secondary.sort(key=lambda m: (m["x"], m["w"]), reverse=True)
    chosen = secondary[0]
    return chosen["x"], chosen["y"], chosen["w"], chosen["h"]


def active_monitor_rect() -> Rect:
    """Màn hình DUY NHẤT mà automation dùng: màn phụ nếu bật, ngược lại màn chính."""
    secondary = secondary_rect()
    if secondary:
        return secondary
    return primary_rect()


def clamp_rect(x: int, y: int, width: int, height: int) -> Tuple[int, int, int, int]:
    """Kẹp cửa sổ vào trong màn hình chứa nó (hỗ trợ cả màn hình xếp ngang lẫn xếp trên/dưới)."""
    monitors = list_monitors()
    if not monitors:
        return x, y, width, height
    best = None
    for monitor in monitors:
        if (
            monitor["x"] <= x < monitor["x"] + monitor["w"]
            and monitor["y"] <= y < monitor["y"] + monitor["h"]
        ):
            best = monitor
            break
    if best is None:
        # Chọn màn gần tâm cửa sổ nhất
        cx = x + width // 2
        cy = y + height // 2
        best = min(
            monitors,
            key=lambda m: (cx - (m["x"] + m["w"] // 2)) ** 2 + (cy - (m["y"] + m["h"] // 2)) ** 2,
        )
    width = min(width, best["w"])
    height = min(height, best["h"])
    x = max(best["x"], min(x, best["x"] + best["w"] - width))
    y = max(best["y"], min(y, best["y"] + best["h"] - height))
    return x, y, width, height


def window_rect_for(monitor_index: int = 2, width: int = 1280, height: int = 900) -> dict:
    """
    Toạ độ để đặt cửa sổ trên màn hình chỉ định.

    monitor_index: 0/None = không can thiệp, 1 = màn chính, 2 = màn phụ (mặc định), >=3 = màn phụ thứ N-1.
    """
    if monitor_index in (0, None):
        return {}
    if monitor_index == 1:
        rect = primary_rect()
    else:
        monitors = list_monitors()
        secondary = [m for m in monitors if not m["primary"]]
        secondary.sort(key=lambda m: (m["x"], m["w"]), reverse=True)
        if not secondary:
            rect = primary_rect()
            logger.info("Chỉ thấy 1 màn hình -> đặt cửa sổ trên màn chính %sx%s", rect[2], rect[3])
        else:
            sec_idx = min(max(0, int(monitor_index) - 2), len(secondary) - 1)
            chosen = secondary[sec_idx]
            rect = (chosen["x"], chosen["y"], chosen["w"], chosen["h"])

    x, y, w, h = rect
    width = min(width, max(640, w - 40))
    height = min(height, max(480, h - 60))
    pos_x = x + max(0, (w - width) // 2)
    pos_y = y + max(0, (h - height) // 2)
    pos_x, pos_y, width, height = clamp_rect(pos_x, pos_y, width, height)
    return {"x": int(pos_x), "y": int(pos_y), "width": int(width), "height": int(height)}


def manual_login_monitor1_layout() -> dict:
    """
    Tính tọa độ cửa sổ trình duyệt và hộp thoại hỗ trợ cho chế độ đăng nhập thủ công (login tay),
    LUÔN đặt gọn trên MÀN HÌNH 1 (màn hình chính).
    - Nếu Màn 1 rộng (>= 1500px): hộp thoại ở góc trên-trái, trình duyệt nằm bên phải không bị che.
    - Nếu Màn 1 hẹp hơn: trình duyệt căn giữa Màn 1, hộp thoại nằm góc trên-trái Màn 1.
    """
    px, py, pw, ph = primary_rect()
    dlg_x = int(px + 16)
    dlg_y = int(py + 36)

    if pw >= 1500:
        bx = int(px + 540)
        by = int(py + 20)
        bw = int(max(900, pw - 556))
        bh = int(max(640, ph - 40))
    else:
        rect = window_rect_for(
            1,
            width=min(1280, max(900, pw - 40)),
            height=min(900, max(640, ph - 40)),
        )
        bx = int(rect.get("x", px + 20))
        by = int(rect.get("y", py + 20))
        bw = int(rect.get("width", max(640, pw - 40)))
        bh = int(rect.get("height", max(480, ph - 40)))

    # Kẹp cứng trong đúng vùng làm việc của Màn hình 1
    bw = min(bw, max(640, pw))
    bh = min(bh, max(480, ph))
    bx = max(px, min(bx, px + pw - bw))
    by = max(py, min(by, py + ph - bh))

    return {
        "browser": {
            "x": int(bx),
            "y": int(by),
            "width": int(bw),
            "height": int(bh),
            "workArea": {
                "x": int(px),
                "y": int(py),
                "width": int(pw),
                "height": int(ph),
            },
        },
        "dialog": {"x": int(dlg_x), "y": int(dlg_y)},
        "monitor": {"x": int(px), "y": int(py), "width": int(pw), "height": int(ph)},
    }


def chrome_window_args(monitor_index: int = 2, width: int = 1280, height: int = 900) -> List[str]:
    """Tham số dòng lệnh Chrome để mở thẳng trên màn chỉ định."""
    rect = window_rect_for(monitor_index, width, height)
    if not rect:
        return []
    return [
        f"--window-position={rect['x']},{rect['y']}",
        f"--window-size={rect['width']},{rect['height']}",
    ]


def describe() -> str:
    monitors = list_monitors()
    if not monitors:
        return "không đọc được màn hình"
    parts = []
    for index, monitor in enumerate(monitors, start=1):
        tag = "chính" if monitor["primary"] else "phụ"
        parts.append(f"#{index}({tag}) {monitor['w']}x{monitor['h']}@({monitor['x']},{monitor['y']})")
    return " | ".join(parts)


def _read_monitor_config() -> Tuple[int, int, int]:
    try:
        import config
        raw_mon = getattr(config, "WINDOW_TARGET_MONITOR", 2)
        monitor = 2 if raw_mon is None else int(raw_mon)
        width = int(getattr(config, "WINDOW_WIDTH", 1280) or 1280)
        height = int(getattr(config, "WINDOW_HEIGHT", 900) or 900)
        return monitor, width, height
    except Exception:
        return 2, 1280, 900


def auto_rect() -> dict:
    """Rect theo cấu hình config (WINDOW_TARGET_MONITOR / WIDTH / HEIGHT); {} nếu đặt 0."""
    monitor, width, height = _read_monitor_config()
    return window_rect_for(monitor, width, height)


def auto_chrome_args() -> List[str]:
    """Tham số Chrome theo cấu hình."""
    monitor, width, height = _read_monitor_config()
    return chrome_window_args(monitor, width, height)


def virtual_rect() -> Rect:
    """Hình chữ nhật bao toàn bộ màn hình ảo (tổng các màn)."""
    monitors = list_monitors()
    if not monitors:
        return 0, 0, 1920, 1040
    left = min(m["x"] for m in monitors)
    top = min(m["y"] for m in monitors)
    right = max(m["x"] + m["w"] for m in monitors)
    bottom = max(m["y"] + m["h"] for m in monitors)
    return left, top, right - left, bottom - top


def grid_layout(count: int, scope: str = "auto", min_w: int = 360, min_h: int = 420,
                force_rows: int = 0) -> dict:
    """Chọn cách chia lưới tối ưu cho `count` cửa sổ."""
    count = max(1, int(count))
    if scope in ("auto", "secondary", "active"):
        rect = active_monitor_rect()
        scope = "active"
    else:
        rect = virtual_rect()
    x0, y0, width, height = rect
    gap = 6

    best = None
    row_candidates = range(1, min(6, count) + 1)
    if force_rows and 1 <= force_rows <= count:
        row_candidates = [force_rows]
    for rows in row_candidates:
        cols = (count + rows - 1) // rows
        cell_w = (width - gap * (cols + 1)) // cols
        cell_h = (height - gap * (rows + 1)) // rows
        if cell_w <= 0 or cell_h <= 0:
            continue
        fits = cell_w >= min_w and cell_h >= min_h
        area = cell_w * cell_h
        ratio = cell_w / max(1, cell_h)
        ratio_score = -abs(ratio - 1.33)
        score = (1 if fits else 0, area, ratio_score)
        if best is None or score > best[0]:
            best = (score, {"cols": cols, "rows": rows, "cell_w": cell_w, "cell_h": cell_h,
                            "x0": x0, "y0": y0, "gap": gap, "scope": scope,
                            "fits_min": fits, "width": width, "height": height})
    if best is None:
        return {"cols": 1, "rows": count, "cell_w": width, "cell_h": max(200, height // count),
                "x0": x0, "y0": y0, "gap": gap, "scope": scope, "fits_min": False,
                "width": width, "height": height}
    return best[1]


def usable_size() -> tuple:
    """Kích thước tối thiểu (đọc từ config; 0 = không đặt sàn)."""
    try:
        import config
        raw_w = getattr(config, "WINDOW_MIN_WIDTH", 0)
        raw_h = getattr(config, "WINDOW_MIN_HEIGHT", 0)
        return (0 if raw_w is None else int(raw_w), 0 if raw_h is None else int(raw_h))
    except Exception:
        return 0, 0


def cascade_rects(count: int, min_w: int = 1000, min_h: int = 720, step: int = 38) -> list:
    """Xếp CHỒNG khi không đủ chỗ để chia lưới mà vẫn giữ cửa sổ đủ lớn."""
    rect = active_monitor_rect()
    x0, y0, width, height = rect
    if width >= min_w + step * 2 + 20:
        w = min(width - 40, max(min_w, 1360))
    else:
        w = max(640, width - 40)
    h = min(height - 40, max(min_h, 900))
    rects = []
    for index in range(max(1, int(count))):
        offset = (index % 8) * step
        x = x0 + 12 + offset
        y = y0 + 8 + (index // 8) * step
        x, y = int(min(x, x0 + width - w)), int(min(y, y0 + height - h))
        rects.append({"slot": index, "x": x, "y": y, "width": int(w), "height": int(h)})
    return rects


def _single_monitor_grid_rects(rect: Rect, count: int, start_slot: int = 0,
                               min_w: int = 320, min_h: int = 300) -> list:
    """Chia lưới `count` cửa sổ gọn trong đúng vùng làm việc `rect` của 1 màn hình."""
    count = max(1, int(count))
    x0, y0, width, height = rect
    gap = 6
    force_rows = 2 if count >= 3 else 1
    rows = force_rows if 1 <= force_rows <= count else 1
    cols = (count + rows - 1) // rows
    cell_w = (width - gap * (cols + 1)) // cols
    cell_h = (height - gap * (rows + 1)) // rows
    if cell_w < min_w or cell_h < min_h:
        # Thử chia lại số hàng tối ưu trước khi rơi về cascade
        best = None
        for r_try in range(1, min(6, count) + 1):
            c_try = (count + r_try - 1) // r_try
            cw = (width - gap * (c_try + 1)) // c_try
            ch = (height - gap * (r_try + 1)) // r_try
            if cw <= 0 or ch <= 0:
                continue
            fits = cw >= min_w and ch >= min_h
            score = (1 if fits else 0, cw * ch, -abs((cw / max(1, ch)) - 1.33))
            if best is None or score > best[0]:
                best = (score, r_try, c_try, cw, ch, fits)
        if best is not None and best[5]:
            _, rows, cols, cell_w, cell_h, _ = best
        else:
            step = 38
            w = min(width - 40, max(min_w, 950))
            h = min(height - 40, max(min_h, 540))
            out = []
            for i in range(count):
                off = (i % 8) * step
                x = int(min(x0 + 12 + off, x0 + width - w))
                y = int(min(y0 + 8 + (i // 8) * step, y0 + height - h))
                out.append({"slot": start_slot + i, "x": x, "y": y, "width": int(w), "height": int(h)})
            return out

    rects = []
    for index in range(count):
        col = index % cols
        row = index // cols
        x = x0 + gap + col * (cell_w + gap)
        y = y0 + gap + row * (cell_h + gap)
        rects.append({
            "slot": start_slot + index,
            "x": int(x),
            "y": int(y),
            "width": int(cell_w),
            "height": int(cell_h),
        })
    return rects


def grid_rects(count: int, scope: str = "auto", min_w: int = 320, min_h: int = 300) -> list:
    """
    Danh sách rect cho `count` cửa sổ.
    - `scope="all"` và có >= 2 màn hình: chia theo từng màn (ưu tiên lấp đầy 4 góc Màn 2 trước,
      sau đó sang Màn 1 — VD: 8 luồng = 4 góc Màn 2 + 4 góc Màn 1, không bao giờ cắt ngang viền 2 màn).
    - Còn lại: chia lưới trên 1 màn hình đang chọn (`active_monitor_rect()`).
    """
    count = max(1, int(count))
    if scope == "all":
        monitors = list_monitors()
        if len(monitors) >= 2:
            # Sắp xếp: các màn phụ trước (x giảm dần giống secondary_rect), màn chính sau cùng
            secondaries = sorted([m for m in monitors if not m.get("primary")],
                                 key=lambda m: (m["x"], m["w"]), reverse=True)
            primaries = [m for m in monitors if m.get("primary")]
            ordered = secondaries + primaries

            # <= 4*num_monitors (VD: 5..8 luồng trên 2 màn): lấp tối đa 4 ô/màn (ưu tiên Màn 2 trước)
            per_cap = 4
            if count <= len(ordered) * per_cap:
                remaining = count
                counts_per_mon = []
                for _ in ordered:
                    take = min(per_cap, remaining)
                    counts_per_mon.append(take)
                    remaining -= take
            else:
                # > 4*num_monitors (VD: 9..12 luồng trên 2 màn): chia đều giữa các màn
                base, extra = divmod(count, len(ordered))
                counts_per_mon = [base + (1 if idx < extra else 0) for idx in range(len(ordered))]

            rects = []
            slot_offset = 0
            for mon, take in zip(ordered, counts_per_mon):
                if take <= 0:
                    continue
                mon_rect = (mon["x"], mon["y"], mon["w"], mon["h"])
                rects.extend(_single_monitor_grid_rects(
                    mon_rect, take, start_slot=slot_offset, min_w=min_w, min_h=min_h
                ))
                slot_offset += take
            if rects:
                return rects

    force_rows = 2 if count >= 3 else 1
    layout = grid_layout(count, scope=scope, min_w=min_w, min_h=min_h, force_rows=force_rows)
    if not layout.get("fits_min", True):
        return cascade_rects(count, min_w=min_w, min_h=min_h)
    rects = []
    for index in range(max(1, int(count))):
        col = index % layout["cols"]
        row = index // layout["cols"]
        x = layout["x0"] + layout["gap"] + col * (layout["cell_w"] + layout["gap"])
        y = layout["y0"] + layout["gap"] + row * (layout["cell_h"] + layout["gap"])
        rects.append({"slot": index, "x": int(x), "y": int(y),
                      "width": int(layout["cell_w"]), "height": int(layout["cell_h"])})
    return rects


def describe_grid(count: int, scope: str = "auto") -> str:
    layout = grid_layout(count, scope=scope)
    return (f"{count} cửa sổ -> {layout['cols']}x{layout['rows']} "
            f"({layout['cell_w']}x{layout['cell_h']}/cửa sổ, phạm vi {layout['scope']}, "
            f"{'đủ' if layout['fits_min'] else 'DƯỚI'} chuẩn tối thiểu)")


if __name__ == "__main__":
    print(describe())
    print("màn phụ:", secondary_rect())
    print("rect cho màn 2:", window_rect_for(2))
