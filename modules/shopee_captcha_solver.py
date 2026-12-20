"""
Tự động giải captcha kéo-thả (slider) của Shopee — hoàn toàn tại máy, không gọi API ngoài.

Luồng chạy:
  1. Tìm vùng captcha theo selector thật của Shopee (puzzle modal / khối crawl),
     không thấy mới rơi về heuristic hình học (ảnh lớn + mảnh ghép nhỏ).
  2. Chụp mảnh ghép và ảnh nền. Ưu tiên base64 gốc trong <img src="data:..."> (giữ alpha);
     không có thì chụp bằng CDP Page.captureScreenshot, ẩn lớp còn lại để ảnh không dính nhau.
     (Không dùng canvas.toDataURL vì ảnh Shopee nằm trên CDN khác origin -> canvas bị taint.)
  3. Giải toạ độ bằng engine tại máy (modules/shopee_slider_local.py):
     khớp mẫu NCC + dò lỗ phẳng + khớp biên dạng, mỗi chiến lược có điểm tin cậy riêng.
  4. Quy đổi toạ độ ảnh -> pixel CSS trên trang rồi kéo bằng CDP Input.dispatchMouseEvent
     với quỹ đạo giảm tốc + overshoot nhẹ cho giống người thật.

Không nhận diện/không đủ tin cậy -> trả False kèm lý do, luồng gọi fallback về giải tay.
"""
import base64
import json
import os
import random
import struct
import time
from typing import Any, Dict, List, Optional, Tuple

import config
from modules import shopee_captcha_selectors
from utils.error_handler import (
    BrowserClosedError,
    check_browser_alive,
    is_browser_closed_exception,
)
from utils.logger import get_logger

logger = get_logger()

# Giới hạn cứng, tránh treo khi DOM lạ
_MAX_DRAG_STEPS = 40
_MIN_BG_WIDTH = 150
_MIN_BG_HEIGHT = 60
_MIN_PIECE_SIDE = 24
_MAX_PIECE_SIDE = 170
_MIN_PIECE_AREA = 900
_MIN_PIECE_ASPECT = 0.55
_MAX_PIECE_ASPECT = 1.8
_MIN_CAPTURE_SIDE = 20

# ----------------------------------------------------------------------
# JavaScript: quét phần tử ảnh của captcha
# ----------------------------------------------------------------------
_JS_COLLECT = r"""
const out = [];
const refs = [];
const vw = window.innerWidth, vh = window.innerHeight;
const hasImage = (el) => {
  const tag = el.tagName.toLowerCase();
  if (tag === 'canvas' || tag === 'img') return true;
  const bg = getComputedStyle(el).backgroundImage || '';
  return bg.indexOf('url(') !== -1;
};
const rectOk = (r) => {
  if (r.width < 12 || r.height < 12) return false;
  if (r.bottom < 0 || r.right < 0 || r.top > vh + 2 || r.left > vw + 2) return false;
  return true;
};
const nodes = document.querySelectorAll('canvas, img, div, span, section, figure, article, li');
for (const el of nodes) {
  if (refs.length >= 60) break;
  if (!hasImage(el)) continue;
  const st = getComputedStyle(el);
  if (st.display === 'none' || st.visibility === 'hidden') continue;
  if (parseFloat(st.opacity || '1') < 0.05) continue;
  const r = el.getBoundingClientRect();
  if (!rectOk(r)) continue;
  refs.push(el);
  out.push({
    i: refs.length - 1,
    tag: el.tagName.toLowerCase(),
    id: el.id || '',
    cls: (el.className && typeof el.className === 'string') ? el.className.slice(0, 160) : '',
    x: r.left, y: r.top, w: r.width, h: r.height,
    src: (el.tagName.toLowerCase() === 'img') ? String(el.currentSrc || el.src || '').slice(0, 160) : ''
  });
}
window.__omoRefs = refs;
window.__omoSaved = {};
return out;
"""

_JS_HIDE = r"""
const refs = window.__omoRefs || [];
window.__omoSaved = window.__omoSaved || {};
for (const i of arguments[0]) {
  const el = refs[i];
  if (!el) continue;
  if (!(i in window.__omoSaved)) window.__omoSaved[i] = el.style.visibility || '';
  el.style.visibility = 'hidden';
}
return true;
"""

_JS_RESTORE = r"""
const refs = window.__omoRefs || [];
const saved = window.__omoSaved || {};
for (const k in saved) {
  const el = refs[k];
  if (el) el.style.visibility = saved[k];
}
window.__omoSaved = {};
return true;
"""

_JS_SCROLL_TO = r"""
const el = (window.__omoRefs || [])[arguments[0]];
if (!el) return false;
try { el.scrollIntoView({block: 'center', inline: 'center'}); } catch (e) { return false; }
return true;
"""

_JS_HANDLE = r"""
const bg = (window.__omoRefs || [])[arguments[0]];
if (!bg) return null;
const br = bg.getBoundingClientRect();
let best = null;
const nodes = document.querySelectorAll('div, span, button, i, a, em');
for (const el of nodes) {
  const r = el.getBoundingClientRect();
  if (r.width < 18 || r.width > 120) continue;
  if (r.height < 18 || r.height > 120) continue;
  if (r.top < br.bottom - 12) continue;
  if (r.top > br.bottom + 170) continue;
  if (r.left < br.left - 70) continue;
  if (r.left > br.left + 150) continue;
  const st = getComputedStyle(el);
  if (st.display === 'none' || st.visibility === 'hidden') continue;
  const cur = String(st.cursor || '').toLowerCase();
  const cls = (el.className && typeof el.className === 'string') ? el.className.toLowerCase() : '';
  let score = 0;
  if (cur.indexOf('grab') !== -1 || cur.indexOf('move') !== -1) score += 4;
  else if (cur.indexOf('pointer') !== -1) score += 2;
  if (/slider|handle|thumb|drag/.test(cls)) score += 4;
  else if (/btn|button/.test(cls)) score += 2;
  if (el.tagName.toLowerCase() === 'button') score += 1;
  const cx = r.left + r.width / 2;
  if (cx < br.left + br.width * 0.35) score += 1.5;
  if (!best || score > best.score) {
    best = {
      score: score,
      x: cx,
      y: r.top + r.height / 2,
      w: r.width,
      h: r.height,
      cls: cls.slice(0, 100)
    };
  }
}
return best;
"""

# Tìm tay kéo khi chỉ có toạ độ (không có element handle) — dùng cho nhánh heuristic
_JS_HANDLE_RECT = r"""
const bx = Number(arguments[0]), by = Number(arguments[1]);
const bw = Number(arguments[2]), bh = Number(arguments[3]);
const bottom = by + bh;
let best = null;
for (const el of document.querySelectorAll('div, span, button, i, a, em')) {
  const r = el.getBoundingClientRect();
  if (r.width < 18 || r.width > 120) continue;
  if (r.height < 18 || r.height > 120) continue;
  if (r.top < bottom - 12) continue;
  if (r.top > bottom + 170) continue;
  if (r.left < bx - 70) continue;
  if (r.left > bx + 150) continue;
  const st = getComputedStyle(el);
  if (st.display === 'none' || st.visibility === 'hidden') continue;
  const cur = String(st.cursor || '').toLowerCase();
  const cls = (el.className && typeof el.className === 'string') ? el.className.toLowerCase() : '';
  let score = 0;
  if (cur.indexOf('grab') !== -1 || cur.indexOf('move') !== -1) score += 4;
  else if (cur.indexOf('pointer') !== -1) score += 2;
  if (/slider|handle|thumb|drag/.test(cls)) score += 4;
  else if (/btn|button/.test(cls)) score += 2;
  if (el.tagName.toLowerCase() === 'button') score += 1;
  const cx = r.left + r.width / 2;
  if (cx < bx + bw * 0.35) score += 1.5;
  if (!best || score > best.score) {
    best = {score: score, x: cx, y: r.top + r.height / 2, cls: cls.slice(0, 100)};
  }
}
return best;
"""


# ----------------------------------------------------------------------
# Tiện ích ảnh
# ----------------------------------------------------------------------
def _png_size(b64: str) -> Tuple[int, int]:
    """Đọc kích thước thật của ảnh PNG từ base64 (chỉ cần header IHDR)."""
    try:
        head = b64[:2048]
        head += "=" * ((-len(head)) % 4)
        raw = base64.b64decode(head, validate=False)
    except Exception:
        return 0, 0
    if len(raw) < 24 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        return 0, 0
    width, height = struct.unpack(">II", raw[16:24])
    return int(width), int(height)


def _overlap_area(a: Dict[str, Any], b: Dict[str, Any]) -> float:
    left = max(a["x"], b["x"])
    top = max(a["y"], b["y"])
    right = min(a["x"] + a["w"], b["x"] + b["w"])
    bottom = min(a["y"] + a["h"], b["y"] + b["h"])
    if right <= left or bottom <= top:
        return 0.0
    return (right - left) * (bottom - top)


def _hint_text(cand: Dict[str, Any]) -> str:
    return f"{cand.get('id', '')} {cand.get('cls', '')}".lower()


# ----------------------------------------------------------------------
# Nhận diện vùng captcha
# ----------------------------------------------------------------------
def _collect_candidates(driver) -> List[Dict[str, Any]]:
    """Quét DOM, trả danh sách phần tử có ảnh kèm toạ độ viewport."""
    try:
        raw = driver.execute_script(_JS_COLLECT) or []
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.debug(f"Captcha: lỗi quét DOM - {e}")
        return []

    out: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            cand = {
                "i": int(item.get("i", -1)),
                "tag": str(item.get("tag", "")),
                "id": str(item.get("id", "")),
                "cls": str(item.get("cls", "")),
                "x": float(item.get("x", 0) or 0),
                "y": float(item.get("y", 0) or 0),
                "w": float(item.get("w", 0) or 0),
                "h": float(item.get("h", 0) or 0),
                "src": str(item.get("src", "")),
            }
        except (TypeError, ValueError):
            continue
        if cand["i"] < 0 or cand["w"] < 12 or cand["h"] < 12:
            continue
        out.append(cand)
    return out


def _mask_score(cand: Dict[str, Any], bg: Dict[str, Any]) -> float:
    """Điểm càng cao càng giống mảnh ghép."""
    score = 0.0
    hint = _hint_text(cand)

    if any(k in hint for k in ("mask", "puzzle", "piece", "jigsaw", "slice", "cut", "block")):
        score += 6.0
    if any(k in hint for k in ("bg", "background", "back")):
        score -= 4.0

    if _overlap_area(cand, bg) > 0:
        score += 3.0

    side_max = max(cand["w"], cand["h"])
    if abs(cand["w"] - cand["h"]) <= max(6.0, 0.35 * side_max):
        score += 1.5

    bg_area = max(1.0, bg["w"] * bg["h"])
    cand_area = cand["w"] * cand["h"]
    score += 2.0 * (1.0 - min(1.0, cand_area / bg_area))
    return score


def _pick_pair(candidates: List[Dict[str, Any]]) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """
    Chọn cặp (mảnh ghép, ảnh nền) từ danh sách ứng viên.

    Nguyên tắc: ảnh nền phải là phần tử có mảnh ghép nằm trong/đè lên nó.
    Nhờ vậy một div nền trang rộng cả màn hình (cũng "có ảnh") không bị chọn nhầm.
    Trong các ứng viên thoả điều kiện, ưu tiên canvas/img rồi tới vùng gọn nhất.
    """
    if not candidates:
        return None

    bg_pool = [
        c for c in candidates
        if c["w"] >= _MIN_BG_WIDTH and c["h"] >= _MIN_BG_HEIGHT
    ]
    if not bg_pool:
        return None

    def _piece_candidates_for(bg: Dict[str, Any], require_overlap: bool) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        bg_area = max(1.0, bg["w"] * bg["h"])
        for cand in candidates:
            if cand["i"] == bg["i"]:
                continue
            if not (_MIN_PIECE_SIDE <= cand["w"] <= _MAX_PIECE_SIDE):
                continue
            if not (_MIN_PIECE_SIDE <= cand["h"] <= _MAX_PIECE_SIDE):
                continue
            if (cand["w"] * cand["h"]) < _MIN_PIECE_AREA:
                continue
            aspect = cand["w"] / max(1.0, cand["h"])
            if aspect < _MIN_PIECE_ASPECT or aspect > _MAX_PIECE_ASPECT:
                continue
            if (cand["w"] * cand["h"]) > (bg_area * 0.5):
                continue
            if require_overlap and _overlap_area(cand, bg) <= 0:
                continue
            out.append(cand)
        return out

    def _best_piece(bg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        # Ưu tiên mảnh ghép nằm đè lên nền; không có mới nới lỏng điều kiện
        for require_overlap in (True, False):
            pool = _piece_candidates_for(bg, require_overlap)
            if pool:
                return max(pool, key=lambda c: _mask_score(c, bg))
        return None

    def _bg_rank(item: Tuple[Dict[str, Any], Dict[str, Any]]) -> Tuple[int, float]:
        bg, _piece = item
        is_real_image = 1 if bg["tag"] in ("canvas", "img") else 0
        # Vùng gọn nhất (diện tích nhỏ) thường chính là khung captcha
        return is_real_image, -(bg["w"] * bg["h"])

    evaluated: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for bg in bg_pool:
        piece = _best_piece(bg)
        if piece is not None:
            evaluated.append((bg, piece))

    if not evaluated:
        return None

    bg, mask = max(evaluated, key=_bg_rank)
    return mask, bg


# ----------------------------------------------------------------------
# Chụp ảnh phần tử qua CDP
# ----------------------------------------------------------------------
def _viewport(driver) -> Tuple[int, int]:
    try:
        size = driver.execute_script("return {w: window.innerWidth, h: window.innerHeight};") or {}
        return int(size.get("w", 0) or 0), int(size.get("h", 0) or 0)
    except Exception:
        return 0, 0


def _capture_rect(driver, rect: Dict[str, Any]) -> str:
    """Chụp vùng rect (toạ độ viewport, pixel CSS) -> base64 PNG. '' nếu thất bại."""
    vp_w, vp_h = _viewport(driver)
    if vp_w <= 0 or vp_h <= 0:
        return ""

    x = max(0, int(round(rect["x"])))
    y = max(0, int(round(rect["y"])))
    w = int(round(rect["w"]))
    h = int(round(rect["h"]))

    # Cắt theo viewport để Chrome không từ chối clip
    w = min(w, vp_w - x)
    h = min(h, vp_h - y)
    if w < _MIN_CAPTURE_SIDE or h < _MIN_CAPTURE_SIDE:
        return ""

    try:
        result = driver.execute_cdp_cmd(
            "Page.captureScreenshot",
            {
                "format": "png",
                "fromSurface": True,
                "captureBeyondViewport": False,
                "clip": {
                    "x": float(x),
                    "y": float(y),
                    "width": float(w),
                    "height": float(h),
                    "scale": 1,
                },
            },
        )
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.debug(f"Captcha: chụp ảnh thất bại - {e}")
        return ""

    data = str((result or {}).get("data", "") or "")
    return data if len(data) >= 200 else ""


def _capture_pair(driver, mask: Dict[str, Any], bg: Dict[str, Any]) -> Tuple[str, str]:
    """
    Chụp mảnh ghép (đã ẩn nền) và ảnh nền (đã ẩn mảnh ghép).

    Ẩn lớp còn lại bằng visibility:hidden để ảnh chụp chỉ còn đúng phần tử cần.
    """
    mask_b64 = ""
    bg_b64 = ""

    try:
        driver.execute_script(_JS_HIDE, [bg["i"]])
        time.sleep(0.12)
        mask_b64 = _capture_rect(driver, mask)
    finally:
        try:
            driver.execute_script(_JS_RESTORE)
        except Exception:
            pass

    time.sleep(0.08)
    try:
        driver.execute_script(_JS_HIDE, [mask["i"]])
        time.sleep(0.12)
        bg_b64 = _capture_rect(driver, bg)
    finally:
        try:
            driver.execute_script(_JS_RESTORE)
        except Exception:
            pass

    return mask_b64, bg_b64


# ----------------------------------------------------------------------
# Kéo slider bằng CDP
# ----------------------------------------------------------------------
def _dispatch_mouse(
    driver, event_type: str, x: float, y: float, button: str = "none", buttons: int = 0
) -> None:
    params: Dict[str, Any] = {
        "type": event_type,
        "x": round(float(x), 2),
        "y": round(float(y), 2),
        "button": button,
        "buttons": buttons,
    }
    if event_type in ("mousePressed", "mouseReleased"):
        params["clickCount"] = 1
    driver.execute_cdp_cmd("Input.dispatchMouseEvent", params)


def _build_points(dx: float, dy: float) -> List[Tuple[float, float]]:
    """
    Quỹ đạo kéo giống người: giảm tốc dần, overshoot nhẹ rồi chỉnh lại.

    Số bước tỉ lệ quãng đường nhưng luôn <= _MAX_DRAG_STEPS.
    """
    distance = max(abs(dx), abs(dy))
    steps = int(min(_MAX_DRAG_STEPS, max(10, distance / 9.0)))
    overshoot = min(4.0, max(1.0, distance * 0.012))
    sign = 1.0 if dx >= 0 else -1.0

    points: List[Tuple[float, float]] = []
    for idx in range(1, steps + 1):
        t = idx / steps
        eased = 1.0 - (1.0 - t) ** 3
        x = (dx + overshoot * sign) * eased
        y = dy * eased
        if idx < steps:
            y += random.uniform(-1.0, 1.0)
        points.append((x, y))

    points.append((dx + overshoot * sign, dy))
    points.append((dx, dy))
    return points


def _human_drag(driver, x0: float, y0: float, dx: float, dy: float) -> None:
    """Nhấn giữ tại (x0, y0), kéo theo quỹ đạo, thả chuột."""
    _dispatch_mouse(driver, "mouseMoved", x0, y0)
    time.sleep(random.uniform(0.05, 0.12))

    _dispatch_mouse(driver, "mousePressed", x0, y0, button="left", buttons=1)
    time.sleep(random.uniform(0.06, 0.14))

    # Nhích nhẹ trước khi kéo để trang nhận dragstart
    _dispatch_mouse(driver, "mouseMoved", x0 + 2, y0 + random.uniform(-1, 1), buttons=1)
    time.sleep(random.uniform(0.03, 0.07))

    for offset_x, offset_y in _build_points(dx, dy):
        _dispatch_mouse(driver, "mouseMoved", x0 + offset_x, y0 + offset_y, buttons=1)
        time.sleep(random.uniform(0.006, 0.018))

    time.sleep(random.uniform(0.15, 0.35))
    _dispatch_mouse(driver, "mouseReleased", x0 + dx, y0 + dy, button="left", buttons=0)


def reset_drag_ratio() -> None:
    """
    Giữ lại cho tương thích (main.py gọi đầu mỗi mẻ).

    Tỉ lệ kéo giờ tính bằng hình học mỗi lần kéo, không học dần nữa.
    """
    return


# Tỉ lệ hình học: mảnh ghép dịch = k × quãng kéo tay kéo.
# k = (rộng ảnh - rộng mảnh) / (rộng thanh trượt - rộng tay kéo)
# KHÔNG đo bằng mắt nữa: phép đo "mảnh dịch bao nhiêu" trên trang Shopee rất nhiễu
# (React render lại + animation reset), từng cho ra tỉ lệ 0.76–1.93 sai bét và làm
# hỏng luôn cú kéo. Hình học thì tất định.
def _explain_drag_ratio(bg_rect: Dict[str, float], piece_rect: Dict[str, float],
                       handle_rect: Optional[Dict[str, float]]) -> Tuple[float, str]:
    """Trả (k, giải thích). k = quãng mảnh ghép / quãng tay kéo."""
    bg_w = float(bg_rect.get("w") or 0)
    piece_w = float(piece_rect.get("w") or 0)
    thumb_w = float((handle_rect or {}).get("w") or 40.0)

    piece_travel = bg_w - piece_w
    track_w = bg_w  # thanh trượt của Shopee rộng đúng bằng ảnh
    thumb_travel = track_w - thumb_w
    if piece_travel <= 5 or thumb_travel <= 5:
        return 1.0, "không đủ dữ liệu hình học -> k=1.0"
    k = piece_travel / thumb_travel
    if not (0.2 <= k <= 5.0):
        return 1.0, f"k ngoài khoảng hợp lý ({k:.3f}) -> k=1.0"
    return k, (
        f"k={k:.3f} (mảnh {piece_travel:.0f}px / tay kéo {thumb_travel:.0f}px, "
        f"thanh {track_w:.0f}px)"
    )


def _human_drag_calibrated(driver, x0: float, y0: float, desired_move: float,
                           read_piece_x=None, k: float = 1.0):
    """
    Kéo tay kéo đúng quãng để mảnh ghép dịch `desired_move` pixel.

    `k` là tỉ lệ hình học (mảnh dịch / tay kéo) — tính ở `_drag_and_confirm`.
    """
    k = float(k or 1.0)
    drag_px = desired_move / (k if k > 0 else 1.0)
    drag_px = max(-2000.0, min(2000.0, drag_px))
    _human_drag(driver, x0, y0, drag_px, 0.0)
    time.sleep(0.25)
    return k, None


def _mouse_glide(driver, start_x: float, y: float, delta_x: float, steps: int = 10) -> float:
    """Trượt chuột từ start_x thêm delta_x theo nhiều bước nhỏ; trả vị trí cuối."""
    steps = max(2, int(steps))
    for i in range(1, steps + 1):
        _dispatch_mouse(driver, "mouseMoved", start_x + delta_x * i / steps, y + random.uniform(-0.6, 0.6), buttons=1)
        time.sleep(random.uniform(0.008, 0.018))
    return start_x + delta_x


def _human_drag_closed_loop(driver, x0: float, y0: float, desired_move: float,
                            read_piece_x=None, max_steps: int = 6,
                            gain_guess: float = 1.4) -> Tuple[float, str]:
    """
    Kéo vòng kín HAI PHA: ước lượng bằng gain, đo một lần, sửa một nhịp, thả.

    Vì sao không đọc mỗi bước: mỗi lần gọi execute_cdp_cmd/execute_script trên trang Shopee
    mất 1-4s (đo thật: cú kéo 68px mất 58s, lệch +9px). Hai pha chỉ cần 2-3 lần đọc nên vừa
    nhanh vừa chính xác hơn (lệch mục tiêu ≤3px).
    """
    if read_piece_x is None:
        return 0.0, "không đọc được vị trí mảnh ghép"
    base = read_piece_x()
    if base is None:
        return 0.0, "không đọc được vị trí mảnh ghép"

    gain = max(0.2, min(4.0, float(gain_guess)))
    _dispatch_mouse(driver, "mouseMoved", x0, y0)
    time.sleep(random.uniform(0.04, 0.09))
    _dispatch_mouse(driver, "mousePressed", x0, y0, button="left", buttons=1)
    time.sleep(random.uniform(0.05, 0.11))
    _dispatch_mouse(driver, "mouseMoved", x0 + 3, y0 + random.uniform(-1, 1), buttons=1)
    time.sleep(random.uniform(0.03, 0.07))

    # Pha 1: đi theo ước lượng ban đầu.
    mouse_dx = 3.0
    target_mouse = max(4.0, abs(desired_move) / gain)
    mouse_dx = _mouse_glide(driver, x0 + mouse_dx, y0, target_mouse, steps=12) - x0
    time.sleep(0.10)
    current = read_piece_x()
    piece_dx = (current - base) if current is not None else 0.0

    # Chốt an toàn: phép đọc trong lúc kéo có thể rác (Shopee render lại canvas). Nếu con số
    # vô lý thì kéo hở nốt phần còn lại theo gain thực nghiệm, không "sửa" theo số rác.
    if desired_move > 10 and (piece_dx > desired_move * 1.8 or piece_dx < desired_move * 0.1):
        estimate = (desired_move - piece_dx) / max(0.5, min(2.5, gain))
        mouse_dx = _mouse_glide(driver, x0 + mouse_dx, y0, estimate, steps=8) - x0
        time.sleep(0.08)

    # Pha 2: sửa sai (chỉ khi lệch > 2.5px), tối đa 2 nhịp.
    for _ in range(2):
        error = desired_move - piece_dx
        if current is None or abs(error) <= 2.5:
            break
        step_gain = (piece_dx / mouse_dx) if (mouse_dx > 4 and piece_dx > 2) else gain
        step_gain = max(0.2, min(4.0, step_gain))
        correction = error / step_gain
        # không bao giờ nhảy quá xa một nhịp
        correction = max(-60.0, min(60.0, correction))
        mouse_dx = _mouse_glide(driver, x0 + mouse_dx, y0, correction, steps=6) - x0
        time.sleep(0.08)
        current = read_piece_x()
        if current is not None:
            piece_dx = current - base

    time.sleep(random.uniform(0.06, 0.12))
    _dispatch_mouse(driver, "mouseReleased", x0 + mouse_dx, y0, button="left", buttons=0)
    time.sleep(0.08)
    final = read_piece_x()
    if final is not None:
        piece_dx = final - base
    return piece_dx, (
        f"vòng kín 2 pha: chuột {mouse_dx:.0f}px -> mảnh {piece_dx:.0f}px "
        f"(đích {desired_move:.0f}px, lệch {piece_dx - desired_move:+.0f}px)"
    )


def _find_handle(driver, bg_rect: Dict[str, float], piece_rect: Dict[str, float]) -> Tuple[float, float, str]:
    """Tìm tay kéo của slider theo toạ độ; không thấy thì kéo trực tiếp mảnh ghép."""
    try:
        handle = driver.execute_script(
            _JS_HANDLE_RECT,
            bg_rect.get("x", 0),
            bg_rect.get("y", 0),
            bg_rect.get("w", 0),
            bg_rect.get("h", 0),
        )
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        handle = None

    if isinstance(handle, dict):
        try:
            score = float(handle.get("score", 0) or 0)
            hx = float(handle.get("x", 0) or 0)
            hy = float(handle.get("y", 0) or 0)
        except (TypeError, ValueError):
            score, hx, hy = 0.0, 0.0, 0.0
        if score >= 2.0 and hx > 0 and hy > 0:
            return hx, hy, f"handle(score={score:.1f},cls={str(handle.get('cls', ''))[:40]})"

    return (
        piece_rect["x"] + piece_rect["w"] / 2.0,
        piece_rect["y"] + piece_rect["h"] / 2.0,
        "piece-center",
    )


# ----------------------------------------------------------------------
# Debug
# ----------------------------------------------------------------------
def _debug_dir() -> str:
    return os.path.join(
        getattr(config, "APP_DIR", os.getcwd()),
        getattr(config, "LOG_DIR", "logs"),
        "captcha_debug",
    )


def _save_debug_artifact(name: str, payload: bytes) -> None:
    try:
        folder = _debug_dir()
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        with open(path, "wb") as fh:
            fh.write(payload)
        logger.debug(f"Captcha: đã lưu debug {path}")
    except Exception as e:
        logger.debug(f"Captcha: không lưu được debug - {e}")


def _dump_debug(
    driver,
    tag: str,
    candidates: List[Dict[str, Any]],
    mask_b64: str = "",
    bg_b64: str = "",
) -> None:
    """Lưu DOM + ảnh captcha để chỉnh selector khi Shopee đổi giao diện."""
    if not getattr(config, "CAPTCHA_DEBUG_IMAGES", True):
        return ""

    stamp = time.strftime("%Y%m%d_%H%M%S")
    prefix = f"{stamp}_{tag or 'shopee'}"

    try:
        url = ""
        try:
            url = (driver.current_url or "")[:300]
        except Exception:
            url = ""
        info = {"url": url, "candidates": candidates}
        _save_debug_artifact(
            f"{prefix}_dom.json",
            json.dumps(info, ensure_ascii=False, indent=2).encode("utf-8"),
        )
    except Exception:
        pass

    for suffix, data in (("mask", mask_b64), ("background", bg_b64)):
        if not data:
            continue
        try:
            _save_debug_artifact(f"{prefix}_{suffix}.png", base64.b64decode(data))
        except Exception:
            pass

    return prefix


# ----------------------------------------------------------------------
# Truy cập phần tử đã đánh index bởi _collect_candidates
# ----------------------------------------------------------------------
_JS_GET_REF = "return (window.__omoRefs || [])[arguments[0]] || null;"

_JS_CONTAINER_HTML = r"""
const el = (window.__omoRefs || [])[arguments[0]];
if (!el) return '';
let node = el;
for (let i = 0; i < 4 && node.parentElement; i++) node = node.parentElement;
return (node.outerHTML || '').slice(0, 20000);
"""


def _ref_by_index(driver, index: int):
    """Lấy lại element từ index của window.__omoRefs."""
    try:
        return driver.execute_script(_JS_GET_REF, index)
    except Exception:
        return None


def _data_uri_for_index(driver, index: int) -> str:
    """Ảnh gốc (giữ alpha) của phần tử heuristic chọn, nếu là <img> có src."""
    element = _ref_by_index(driver, index)
    if element is None:
        return ""
    return _element_data_uri(driver, element)


def _container_html(driver, index: int) -> str:
    """outerHTML của khối chứa phần tử (để viết selector khi DOM Shopee đổi)."""
    try:
        return str(driver.execute_script(_JS_CONTAINER_HTML, index) or "")
    except Exception:
        return ""


# ----------------------------------------------------------------------
# Chụp ảnh theo selector thật của Shopee
# ----------------------------------------------------------------------
def _el_rect(element) -> Dict[str, float]:
    """Rect của element (toạ độ viewport, pixel CSS)."""
    rect = element.rect or {}
    return {
        "x": float(rect.get("x", 0) or 0),
        "y": float(rect.get("y", 0) or 0),
        "w": float(rect.get("width", 0) or 0),
        "h": float(rect.get("height", 0) or 0),
    }


def _set_visibility(driver, element, value: str) -> None:
    try:
        driver.execute_script("arguments[0].style.visibility = arguments[1];", element, value)
    except Exception:
        pass


# Tải ảnh gốc ngay trong trang (fetch -> FileReader) để giữ alpha và độ phân giải thật.
_JS_FETCH_IMG = r"""
const src = arguments[0], done = arguments[arguments.length - 1];
// file:// không fetch được -> trả ngay, tránh treo hết timeout script
if (location.protocol === 'file:' || !src) { done(''); }
else {
  try {
    fetch(src, {credentials: 'include'})
      .then(function (r) { if (!r.ok) throw new Error('http ' + r.status); return r.blob(); })
      .then(function (b) {
        const fr = new FileReader();
        fr.onload = function () { done(String(fr.result || '')); };
        fr.onerror = function () { done(''); };
        fr.readAsDataURL(b);
      })
      .catch(function () { done(''); });
  } catch (e) { done(''); }
}
"""


def _element_data_uri(driver, element) -> str:
    """
    Lấy base64 gốc của ảnh trong element (giữ alpha + độ phân giải thật).

    - <img src="data:...">  -> cắt thẳng base64.
    - src tương đối / http / blob -> fetch ngay trong trang rồi đọc thành data URI.
    Thất bại (CORS, mạng) -> trả '' để nơi gọi chụp màn hình.
    """
    # <canvas>: đọc trực tiếp pixel -> giữ alpha thật và đúng độ phân giải gốc.
    # Phải kiểm tra TRƯỚC vì canvas không có thuộc tính src.
    try:
        tag_name = (element.tag_name or "").lower()
    except Exception:
        tag_name = ""
    if tag_name == "canvas":
        try:
            canvas_uri = driver.execute_script(
                "try { return arguments[0].toDataURL('image/png'); }"
                " catch (e) { return ''; }",
                element,
            ) or ""
        except Exception:
            canvas_uri = ""
        canvas_uri = str(canvas_uri)
        marker = canvas_uri.find(";base64,")
        if canvas_uri.startswith("data:image/") and marker != -1:
            data = canvas_uri[marker + len(";base64,"):].strip()
            if len(data) > 200:
                return data
        return ""

    try:
        src = element.get_attribute("src") or ""
    except Exception:
        return ""
    src = src.strip()
    if not src:
        return ""

    if src.startswith("data:image/"):
        marker = src.find(";base64,")
        if marker == -1:
            return ""
        data = src[marker + len(";base64,"):].strip()
        return data if len(data) > 200 else ""


    try:
        previous = driver.timeouts.script
    except Exception:
        previous = None
    try:
        driver.set_script_timeout(4)
        data_uri = driver.execute_async_script(_JS_FETCH_IMG, src) or ""
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        data_uri = ""
    finally:
        if previous is not None:
            try:
                driver.set_script_timeout(previous)
            except Exception:
                pass

    data_uri = str(data_uri or "")
    if not data_uri.startswith("data:image/"):
        return ""
    marker = data_uri.find(";base64,")
    if marker == -1:
        return ""
    data = data_uri[marker + len(";base64,"):].strip()
    return data if len(data) > 200 else ""


def _capture_piece_rgba(driver, piece_element, piece_rect) -> str:
    """
    Chụp mảnh ghép 2 lần (nền trắng + nền đen) để khôi phục alpha thật.

    Mảnh ghép của Shopee là PNG trong suốt; chụp màn hình thường làm nó phẳng ra
    (vùng trong suốt thành trắng) -> mọi solver mất hình dạng mảnh.
    Với công thức trộn alpha: I = α·C + (1-α)·B
        I_trắng - I_đen = (1-α)·255  =>  α = 1 - (I_trắng - I_đen)/255
        C = I_đen / α
    Trả base64 PNG có alpha, hoặc "" nếu không dựng được.
    """
    try:
        parent = driver.execute_script(
            "return arguments[0].offsetParent || arguments[0].parentElement;", piece_element
        )
    except Exception:
        parent = None
    if parent is None:
        return ""

    try:
        old_color = driver.execute_script(
            "return arguments[0].style.backgroundColor || '';", parent
        ) or ""
    except Exception:
        old_color = ""

    white_b64 = ""
    black_b64 = ""
    try:
        driver.execute_script("arguments[0].style.backgroundColor = '#ffffff';", parent)
        time.sleep(0.09)
        white_b64 = _capture_rect(driver, piece_rect)
        driver.execute_script("arguments[0].style.backgroundColor = '#000000';", parent)
        time.sleep(0.09)
        black_b64 = _capture_rect(driver, piece_rect)
    finally:
        try:
            driver.execute_script(
                "arguments[0].style.backgroundColor = arguments[1];", parent, old_color
            )
        except Exception:
            pass

    if not white_b64 or not black_b64:
        return ""

    try:
        import io

        import numpy as np
        from PIL import Image

        white = np.asarray(
            Image.open(io.BytesIO(base64.b64decode(white_b64))).convert("RGB"), dtype=np.float64
        )
        black = np.asarray(
            Image.open(io.BytesIO(base64.b64decode(black_b64))).convert("RGB"), dtype=np.float64
        )
        if white.shape != black.shape:
            return ""

        alpha = 1.0 - np.clip((white - black).mean(axis=2) / 255.0, 0.0, 1.0)
        solid = alpha[..., None] > 0.02
        content = np.where(solid, black / np.where(solid, alpha[..., None], 1.0), 0.0)
        rgba = np.dstack([np.clip(content, 0, 255), np.clip(alpha * 255.0, 0, 255)]).astype(np.uint8)

        buffer = io.BytesIO()
        Image.fromarray(rgba, mode="RGBA").save(buffer, format="PNG")
        return base64.b64encode(buffer.getvalue()).decode()
    except Exception as e:
        logger.debug(f"Captcha: không dựng được alpha cho mảnh ghép - {e}")
        return ""


def _capture_selector_pair(driver, bg_element, piece_element) -> Tuple[str, str, Dict[str, Any]]:
    """
    Chụp mảnh ghép và ảnh nền từ 2 element thật của Shopee.

    Ưu tiên base64 gốc trong <img src="data:..."> (giữ alpha), không có mới chụp màn hình.
    Ẩn element này khi chụp element kia để ảnh không dính pixel của nhau.
    """
    try:
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", bg_element)
        time.sleep(0.3)
        bg_rect = _el_rect(bg_element)
        piece_rect = _el_rect(piece_element)
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        return "", "", {}

    _set_visibility(driver, bg_element, "hidden")
    time.sleep(0.12)
    try:
        mask_b64 = _element_data_uri(driver, piece_element)
        if not mask_b64:
            mask_b64 = _capture_piece_rgba(driver, piece_element, piece_rect)
        if not mask_b64:
            mask_b64 = _capture_rect(driver, piece_rect)
    finally:
        _set_visibility(driver, bg_element, "")

    bg_b64 = _element_data_uri(driver, bg_element)
    if not bg_b64:
        time.sleep(0.08)
        try:
            _set_visibility(driver, piece_element, "hidden")
            time.sleep(0.12)
            bg_b64 = _capture_rect(driver, bg_rect)
        finally:
            _set_visibility(driver, piece_element, "")

    return mask_b64, bg_b64, {"bg": bg_rect, "piece": piece_rect}


def _acquire_captcha_images(driver, tag: str) -> Tuple[str, str, Dict[str, Any], Optional[Dict[str, Any]], str]:
    """
    Lấy ảnh captcha: ưu tiên selector thật, fallback về heuristic hình học.

    Trả (mask_b64, bg_b64, geom, elements, source).
    """
    try:
        elements = shopee_captcha_selectors.find_slider_elements(driver)
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        elements = {"scope": None, "kind": "", "bg": None, "piece": None, "handle": None}

    if elements.get("bg") is not None and elements.get("piece") is not None:
        mask_b64, bg_b64, geom = _capture_selector_pair(driver, elements["bg"], elements["piece"])
        if mask_b64 and bg_b64:
            return mask_b64, bg_b64, geom, elements, f"selector:{elements.get('kind', '')}"

    # Fallback: heuristic hình học (DOM lạ / Shopee đổi cấu trúc)
    candidates = _collect_candidates(driver)
    pair = _pick_pair(candidates)
    if pair is None:
        _dump_debug(driver, tag, candidates)
        return "", "", {}, None, ""

    mask, bg = pair
    vp_w, vp_h = _viewport(driver)
    if bg["y"] < 0 or bg["y"] + bg["h"] > vp_h or bg["x"] < 0 or bg["x"] + bg["w"] > vp_w:
        try:
            driver.execute_script(_JS_SCROLL_TO, bg["i"])
            time.sleep(0.35)
            candidates = _collect_candidates(driver)
            pair = _pick_pair(candidates)
            if pair is None:
                return "", "", {}, None, ""
            mask, bg = pair
        except Exception as e:
            if is_browser_closed_exception(e):
                raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e

    mask_b64, bg_b64 = _capture_pair(driver, mask, bg)
    if not mask_b64 or not bg_b64:
        _dump_debug(driver, tag, candidates, mask_b64, bg_b64)
        return "", "", {}, None, ""

    # Ưu tiên ảnh gốc (giữ alpha) — ảnh chụp màn hình luôn bị phẳng, làm sai cả
    # solver tại máy lẫn dịch vụ ngoài.
    source = "heuristic"
    mask_src = _data_uri_for_index(driver, mask["i"])
    bg_src = _data_uri_for_index(driver, bg["i"])
    if mask_src:
        mask_b64 = mask_src
        source = "heuristic+src"
    else:
        # Không có ảnh gốc -> khôi phục alpha bằng cách chụp trên nền trắng/đen
        mask_el = _ref_by_index(driver, mask["i"])
        if mask_el is not None:
            bg_el = _ref_by_index(driver, bg["i"])
            if bg_el is not None:
                _set_visibility(driver, bg_el, "hidden")
            try:
                rgba = _capture_piece_rgba(
                    driver,
                    mask_el,
                    {"x": mask["x"], "y": mask["y"], "w": mask["w"], "h": mask["h"]},
                )
            finally:
                if bg_el is not None:
                    _set_visibility(driver, bg_el, "")
            if rgba:
                mask_b64 = rgba
                source = "heuristic+alpha"
    if bg_src:
        bg_b64 = bg_src
        source = source if source != "heuristic" else "heuristic+src"

    geom = {
        "bg": {"x": bg["x"], "y": bg["y"], "w": bg["w"], "h": bg["h"]},
        "piece": {"x": mask["x"], "y": mask["y"], "w": mask["w"], "h": mask["h"]},
        "piece_index": mask["i"],
        "bg_index": bg["i"],
    }

    # Ghi lại HTML khối captcha để lần sau viết selector cho đúng
    try:
        if getattr(config, "CAPTCHA_DEBUG_IMAGES", True):
            html = _container_html(driver, bg["i"])
            if html:
                stamp = time.strftime("%Y%m%d_%H%M%S")
                _save_debug_artifact(f"{stamp}_heuristic_container.html", html.encode("utf-8"))
    except Exception:
        pass

    return mask_b64, bg_b64, geom, None, source


def _call_captchapro(mask_b64: str, bg_b64: str, geom: Optional[Dict] = None) -> Optional[float]:
    """
    Gọi CaptchaPro local server (127.0.0.1:8765).
    Trả x pixel trên ảnh nền hoặc None nếu server tắt / lỗi.
    """
    try:
        from modules import captchapro_local
        bg_rect = (geom or {}).get("bg") or {}
        piece_rect = (geom or {}).get("piece") or {}
        return captchapro_local.solve_slider(
            mask_b64, bg_b64,
            bg_display_w=float(bg_rect.get("w") or 0),
            bg_display_h=float(bg_rect.get("h") or 0),
            piece_display_w=float(piece_rect.get("w") or 0),
            piece_display_h=float(piece_rect.get("h") or 0),
        )
    except Exception as e:
        logger.warning(f"⚠️ captchapro_local lỗi: {e}")
        return None


def _call_omocaptcha(mask_b64: str, bg_b64: str) -> Optional[float]:
    """
    Gọi OmoCaptcha ShopeeSliderWebTask.
    Trả x pixel trên ảnh nền (image-pixel space) hoặc None.
    """
    try:
        from modules import omocaptcha_api
    except Exception as e:
        logger.error(f"❌ Không nạp được omocaptcha_api: {e}")
        return None

    x_px = omocaptcha_api.solve(mask_b64, bg_b64)
    return x_px  # None nếu lỗi



_JS_PIECE_LEFT = r"""
const canvas = document.querySelector('canvas[draggable="true"]')
        || document.querySelector('img[draggable="true"]')
        || document.querySelector('div[style*="translateX"] canvas');
if (!canvas) return null;
const readX = (el) => {
  if (!el || !el.style) return null;
  const m = /translateX\(([-\d.]+)px\)/.exec(el.style.transform || '');
  return m ? parseFloat(m[1]) : null;
};
// 1) translateX của phần tử bọc (Shopee cập nhật theo tay kéo)
let el = canvas.parentElement;
for (let i = 0; i < 4 && el; i++, el = el.parentElement) {
  const v = readX(el);
  if (v !== null) return v;
}
// 2) không có transform -> lùi về toạ độ tuyệt đối (trừ gốc trang để cùng hệ quy chiếu)
return canvas.getBoundingClientRect().left;
"""


def _piece_screen_x(driver, elements, geom) -> Optional[float]:
    """Đọc lại toạ độ X (CSS) của mảnh ghép trên trang; None nếu không đọc được."""
    # Truy vấn lại DOM mỗi lần: Shopee có thể render lại canvas, element cũ thành stale.
    try:
        fresh = driver.execute_script(_JS_PIECE_LEFT)
        if fresh is not None:
            return float(fresh)
    except Exception:
        pass
    try:
        if elements and elements.get("piece") is not None:
            return _el_rect(elements["piece"])["x"]
        index = geom.get("piece_index")
        if index is not None:
            element = _ref_by_index(driver, int(index))
            if element is not None:
                return _el_rect(element)["x"]
    except Exception:
        pass
    return None


_LAST_DRAG: Dict[str, float] = {"drag": 0.0, "moved": 0.0, "k": 0.0}


def _drag_and_confirm(driver, handle_x, handle_y, dx_css, elements, geom) -> Tuple[bool, str]:
    """
    Kéo slider one-shot dùng tỉ lệ hình học k, đọc vị trí mảnh TRƯỚC và SAU (không trong lúc kéo).

    Closed-loop bị loại vì getBoundingClientRect trả giá trị animation giữa chừng của Shopee
    -> đọc sai -> chuột đi 350px mảnh chỉ nhích 131px. One-shot + đo sau ổn định hơn nhiều.
    """
    try:
        driver.execute_script(
            "const c = document.querySelector('canvas[draggable=\"true\"]');"
            "if (c) c.scrollIntoView({block: 'center', inline: 'center'});"
        )
        time.sleep(0.18)
    except Exception:
        pass

    bg_rect = geom.get("bg") or {}
    piece_rect = geom.get("piece") or {}
    handle_rect = None
    for _ in range(4):
        try:
            fresh = _el_rect(elements["handle"]) if (elements and elements.get("handle") is not None) else None
        except Exception:
            fresh = None
        if fresh is None or (handle_rect and abs(fresh.get("x", 0) - handle_rect.get("x", 0)) < 0.5
                             and abs(fresh.get("y", 0) - handle_rect.get("y", 0)) < 0.5):
            handle_rect = fresh or handle_rect
            break
        handle_rect = fresh
        time.sleep(0.12)
    try:
        if handle_rect and handle_rect.get("w", 0) > 0:
            handle_x = handle_rect["x"] + handle_rect["w"] / 2
            handle_y = handle_rect["y"] + handle_rect["h"] / 2
    except Exception:
        pass

    k, k_note = _explain_drag_ratio(bg_rect, piece_rect, handle_rect)
    drag_px = dx_css / (k if k > 0 else 1.0)
    logger.info(f"📐 {k_note} -> one-shot {drag_px:.0f}px cho đích {dx_css:.0f}px")

    before = _piece_screen_x(driver, elements, geom)

    # One-shot: kéo đúng drag_px, không đọc DOM trong lúc animate
    _human_drag(driver, handle_x, handle_y, drag_px, 0.0)
    time.sleep(0.5)

    after = _piece_screen_x(driver, elements, geom)
    if before is not None and after is not None and abs(after - before) > 4.0:
        _LAST_DRAG.update(drag=float(dx_css), moved=float(after - before), k=float(k or 0.0))
        return True, f"mảnh ghép dịch {after - before:.0f}px (one-shot, đích {dx_css:.0f}px)"

    # Không dịch -> thử kéo trực tiếp tâm mảnh ghép
    piece_rect = geom.get("piece") or {}
    if piece_rect.get("w", 0) <= 0:
        _LAST_DRAG.update(drag=float(dx_css), moved=0.0, k=float(k or 0.0))
        return False, "mảnh ghép không di chuyển (không xác định được tâm để kéo lại)"

    logger.warning("⚠️ Kéo lần đầu không làm mảnh ghép di chuyển -> thử kéo trực tiếp mảnh ghép.")
    center_x = piece_rect["x"] + piece_rect["w"] / 2
    center_y = piece_rect["y"] + piece_rect["h"] / 2
    _human_drag(driver, center_x, center_y, drag_px, 0.0)
    time.sleep(0.5)

    after2 = _piece_screen_x(driver, elements, geom)
    if before is not None and after2 is not None and abs(after2 - before) > 4.0:
        _LAST_DRAG.update(drag=float(dx_css), moved=float(after2 - before), k=float(k or 0.0))
        return True, f"kéo trực tiếp mảnh ghép, dịch {after2 - before:.0f}px"
    _LAST_DRAG.update(drag=float(dx_css), moved=0.0, k=float(k or 0.0))
    return False, "mảnh ghép vẫn không di chuyển sau 2 kiểu kéo"


# ----------------------------------------------------------------------
# Học từ lượt thật
# ----------------------------------------------------------------------
def _learned_weights() -> Optional[Dict[str, float]]:
    """Trọng số chiến lược học từ các lượt kéo thật; None khi chưa đủ mẫu."""
    try:
        from modules import captcha_learning

        return captcha_learning.priors() or None
    except Exception:
        return None


def _log_learning_attempt(
    debug_prefix: str,
    target_x_img: Optional[float],
    chosen_y: int,
    chosen_strategy: str,
    chosen_confidence: float,
    source: str,
    local,
    moved: bool,
    attempt: int,
) -> None:
    """
    Ghi một lượt kéo vào nhật ký học — kể cả lượt kéo hỏng.

    `cands` lưu cả danh sách phương án của lượt: khi Shopee chấp nhận, mọi phương án
    trong danh sách đều có nhãn đúng/sai, nên một lượt thắng sinh nhiều mẫu hơn là chỉ
    lưu đáp án được chọn.
    """
    if target_x_img is None:
        return
    try:
        from modules import captcha_learning
    except Exception:
        return

    cands = []
    if local is not None:
        cands = [
            {"x": c.x, "z": c.confidence, "strategy": c.strategy}
            for c in local.candidates[:6]
        ]
    try:
        captcha_learning.record_attempt(
            mask_path=(debug_prefix + "_mask.png") if debug_prefix else "",
            bg_path=(debug_prefix + "_background.png") if debug_prefix else "",
            x=int(round(float(target_x_img))),
            y=int(chosen_y),
            strategy=str(chosen_strategy),
            confidence=float(chosen_confidence),
            moved=float(_LAST_DRAG.get("moved", 0.0)),
            source=source,
            candidates=cands,
            drag_px=float(_LAST_DRAG.get("drag", 0.0)),
            ratio=float(_LAST_DRAG.get("k", 0.0)),
            turn=int(attempt),
            note="drag-ok" if moved else "drag-fail",
        )
    except Exception as _e:
        logger.debug(f"Không ghi được nhật ký học: {_e}")


# ----------------------------------------------------------------------
# API chính
# ----------------------------------------------------------------------
def _ensure_images_for_widget(driver) -> None:
    """Nếu đang chặn ảnh mà widget captcha dùng <img draggable> thì bỏ chặn ngay."""
    try:
        from utils import net_opt
        if net_opt.captcha_uses_img(driver):
            cleared = net_opt.apply(driver, "off")
            logger.info("Widget captcha dùng <img> -> đã bỏ chặn ảnh để solver thấy được mảnh ghép")
            return cleared
    except Exception:
        pass


def solve_shopee_captcha(driver, tag: str = "") -> Tuple[bool, str]:
    """
    Giải 1 lượt captcha Shopee đang hiển thị bằng solver tại máy (không gọi API).

    Trả (True, mô tả) nếu đã kéo xong (luồng gọi tự kiểm tra captcha đã qua chưa),
    (False, lý do) nếu không giải được để rơi về chế độ giải tay.
    """
    check_browser_alive(driver)

    min_conf = float(getattr(config, "SHOPEE_LOCAL_MIN_CONFIDENCE", 2.5) or 2.5)
    attempts = max(1, int(getattr(config, "SHOPEE_SOLVE_ATTEMPTS", 2) or 2))

    try:
        from modules.shopee_slider_local import solve_local, summarise
    except Exception as e:
        logger.error(f"❌ Không nạp được solver tại máy ({e}) -> cần `pip install numpy Pillow`.")
        return False, "thiếu thư viện numpy/Pillow cho solver tại máy"

    last_reason = "không nhận diện được vùng captcha"

    _ensure_images_for_widget(driver)

    for attempt in range(1, attempts + 1):
        check_browser_alive(driver)

        mask_b64, bg_b64, geom, elements, source = _acquire_captcha_images(driver, tag)
        if not mask_b64 or not bg_b64:
            return False, "không nhận diện được vùng captcha"

        debug_prefix = _dump_debug(driver, tag, [], mask_b64, bg_b64)

        bg_rect = geom.get("bg") or {}
        piece_rect = geom.get("piece") or {}
        if bg_rect.get("w", 0) <= 0 or piece_rect.get("w", 0) <= 0:
            return False, "không đo được khung captcha"

        # Chẩn đoán: mảnh ghép có alpha thật không? Không có alpha thì mọi đáp án chỉ là
        # phỏng đoán (NCC không còn ý nghĩa) — log rõ để không đoán mò khi đọc log.
        try:
            import io as _io

            import numpy as _np
            from PIL import Image as _Image

            _piece_img = _Image.open(_io.BytesIO(base64.b64decode(mask_b64))).convert("RGBA")
            _alpha = _np.asarray(_piece_img.getchannel("A"), dtype=_np.float64)
            _transparent = float((_alpha < 128).mean()) * 100.0
            if _transparent >= 5.0:
                logger.info(f"🧩 Mảnh ghép có alpha {_transparent:.0f}% — solver đáng tin.")
            else:
                logger.warning(
                    f"⚠️ Mảnh ghép KHÔNG có alpha ({_transparent:.0f}% trong suốt) "
                    "-> đáp án chỉ là phỏng đoán; kiểm tra canvas toDataURL / selector."
                )
        except Exception as _e:
            logger.debug(f"Không kiểm tra được alpha của mảnh ghép: {_e}")

        logger.info(
            f"🔎 Captcha ({source}): mảnh ghép {int(piece_rect['w'])}x{int(piece_rect['h'])} "
            f"@({int(piece_rect['x'])},{int(piece_rect['y'])}), nền {int(bg_rect['w'])}x{int(bg_rect['h'])} "
            f"@({int(bg_rect['x'])},{int(bg_rect['y'])})"
        )

        # --- Chọn nguồn toạ độ: local (captchapro → numpy) → omocaptcha ---
        provider = str(getattr(config, "CAPTCHA_PROVIDER", "auto") or "auto").strip().lower()
        if provider not in ("local", "omocaptcha"):
            provider = "local"

        target_x_img: Optional[float] = None
        how = ""
        chosen_strategy = "omocaptcha"
        chosen_confidence = 0.0
        chosen_y = 0
        local = None

        # Ngưỡng của engine v2 là z của lọc khớp hình dạng; z này thấp hơn z cũ
        # (2.5 ứng với ~1.5) nên quy đổi để ô "Ngưỡng" trên GUI vẫn giữ nguyên ý nghĩa.
        hole_min_z = max(0.5, float(min_conf) * 0.6)
        learned_weights = _learned_weights()

        if provider == "local":
            # CaptchaPro (OpenCV, miễn phí) trước nếu server đang bật
            x_pro = _call_captchapro(mask_b64, bg_b64, geom)
            if x_pro is not None:
                target_x_img = x_pro
                how = f"captchapro:{x_pro:.1f}px"
                chosen_strategy = "captchapro"

            # Fallback: numpy local solver
            if target_x_img is None:
                try:
                    local = solve_local(
                        mask_b64,
                        bg_b64,
                        min_confidence=hole_min_z,
                        weights=learned_weights,
                    )
                except Exception as e:
                    local = None
                    logger.error(f"❌ Solver tại máy lỗi: {e}")
                if local is not None:
                    target_x_img = float(local.x)
                    how = summarise(local)
                    chosen_strategy = str(local.strategy)
                    chosen_confidence = float(local.confidence)
                    chosen_y = int(local.y)
                    if local.candidates:
                        logger.info(
                            "🧠 Xếp hạng: "
                            + ", ".join(
                                f"x={c.x}({c.strategy},z={c.confidence:.1f},sup={c.support})"
                                for c in local.candidates[:3]
                            )
                        )

        if target_x_img is None and provider == "omocaptcha":
            x_omo = _call_omocaptcha(mask_b64, bg_b64)
            if x_omo is not None:
                target_x_img = x_omo
                how = f"omocaptcha:{x_omo:.1f}px"

        if target_x_img is None:
            last_reason = f"không có phương án đủ tin cậy ({provider})"
            logger.warning(f"⚠️ [lượt {attempt}/{attempts}] {last_reason}")
            if attempt < attempts:
                time.sleep(0.8)
                continue
            return False, last_reason

        # --- Quy đổi toạ độ ảnh nền (pixel ảnh) sang pixel CSS trên trang ---
        png_w, _png_h = _png_size(bg_b64)
        scale = (png_w / bg_rect["w"]) if (png_w > 0 and bg_rect["w"] > 0) else 1.0
        if scale <= 0:
            scale = 1.0

        # Toạ độ API/engine là pixel của ẢNH; khoảng cách phần tử là pixel CSS.
        # Đổi CSS -> ảnh phải CHIA scale (scale = rộng ảnh / rộng CSS).
        piece_offset_img = (piece_rect["x"] - bg_rect["x"]) / scale
        dx_css = (target_x_img - piece_offset_img) / scale

        # CSS zoom (utils/zoom.py): khi trang bị thu nhỏ/phóng to, getBoundingClientRect trả
        # kích thước ĐÃ co, nên dx_css bị nhân thêm zoom. Nhưng cú kéo chuột tác động lên
        # translateX của mảnh ghép (đơn vị layout, KHÔNG co) — nên phải bù lại để không hụt
        # đúng (1 - zoom) lần quãng đường, ví dụ zoom 90% sẽ hụt 10%.
        try:
            _zoom = float(driver.execute_script(
                "return parseFloat(document.documentElement.style.zoom) || 1;"))
        except Exception:
            _zoom = 1.0
        if _zoom and abs(_zoom - 1.0) > 0.001:
            dx_css_unzoomed = dx_css / _zoom
            logger.info(f"🔍 Bù zoom {int(round(_zoom*100))}%: kéo {dx_css_unzoomed:.1f}px (thay vì {dx_css:.1f}px)")
            dx_css = dx_css_unzoomed
        dy_css = 0.0

        if abs(dx_css) < 3.0:
            last_reason = f"toạ độ đích không hợp lệ (dx={dx_css:.1f}px)"
            logger.warning(f"⚠️ [lượt {attempt}/{attempts}] {last_reason}")
            if attempt < attempts:
                time.sleep(0.8)
                continue
            return False, last_reason
        if abs(dx_css) > bg_rect["w"]:
            logger.warning(
                f"⚠️ Quãng kéo {dx_css:.1f}px vượt bề rộng ảnh nền {bg_rect['w']:.0f}px, vẫn thử."
            )

        # --- Tay kéo: selector thật > tâm mảnh ghép > heuristic ---
        handle_x = handle_y = 0.0
        handle_src = ""
        if elements and elements.get("handle") is not None:
            try:
                handle_rect = _el_rect(elements["handle"])
                handle_x = handle_rect["x"] + handle_rect["w"] / 2
                handle_y = handle_rect["y"] + handle_rect["h"] / 2
                handle_src = "selector-handle"
            except Exception:
                handle_src = ""
        if not handle_src:
            if elements is not None:
                handle_x = piece_rect["x"] + piece_rect["w"] / 2
                handle_y = piece_rect["y"] + piece_rect["h"] / 2
                handle_src = "piece-center"
            else:
                handle_x, handle_y, handle_src = _find_handle(driver, bg_rect, piece_rect)

        logger.info(
            f"🖱️ Kéo {dx_css:.1f}px ({how}, scale={scale:.2f}, bắt đầu={handle_src})"
        )

        try:
            moved, confirm = _drag_and_confirm(
                driver, handle_x, handle_y, dx_css, elements, geom
            )
        except Exception as e:
            if is_browser_closed_exception(e):
                raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
            return False, f"lỗi khi kéo slider: {e}"

        # Ghi nhật ký TRƯỚC khi xét mảnh ghép có dịch hay không: lượt kéo hỏng cũng là
        # dữ liệu (nó nói phương án nào SAI và cú kéo hỏng vì đâu) — bản cũ đánh rơi
        # toàn bộ 15 lượt chạy thật vì chỉ ghi khi đã qua bước kiểm tra này.
        _log_learning_attempt(
            debug_prefix, target_x_img, chosen_y, chosen_strategy,
            chosen_confidence, source, local, moved, attempt,
        )

        if not moved:
            last_reason = f"kéo {dx_css:.0f}px nhưng {confirm}"
            logger.warning(f"⚠️ [lượt {attempt}/{attempts}] {last_reason}")
            if attempt < attempts:
                time.sleep(0.8)
                continue
            return False, last_reason

        logger.info(f"✔️ {confirm}")
        return True, f"đã kéo {dx_css:.0f}px ({how}, {handle_src}, nguồn={source})"

    return False, last_reason


def dump_captcha_debug(driver, tag: str = "manual") -> str:
    """
    Lưu ảnh + DOM captcha hiện tại ra logs/captcha_debug/ để soi selector.

    Trả đường dẫn thư mục debug.
    """
    candidates = _collect_candidates(driver)
    pair = _pick_pair(candidates)
    mask_b64 = ""
    bg_b64 = ""
    if pair is not None:
        mask, bg = pair
        mask_b64, bg_b64 = _capture_pair(driver, mask, bg)
    prefix = _dump_debug(driver, tag, candidates, mask_b64, bg_b64)
    if not prefix:
        return ""
    # Trả PREFIX đầy đủ để caller ghép "_mask.png" / "_background.png" đúng file vừa lưu
    return os.path.join(_debug_dir(), prefix)
