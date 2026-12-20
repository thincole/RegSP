"""
Client cho CaptchaPro Local Server (E:\\shopee-captcha-pro\\local_solver_server.py).

Server chạy tại http://127.0.0.1:8765/solve, dùng OpenCV ~5ms/lần, miễn phí, offline.

Chạy server trước:
    python "E:\\shopee-captcha-pro\\local_solver_server.py"

Dùng:
    x_px = solve_slider(mask_b64, bg_b64)   # pixel X trên ảnh nền, hoặc None
"""
import threading
import time
from typing import Optional

import requests

from utils.logger import get_logger

logger = get_logger()

def _server_url() -> str:
    try:
        import config as _cfg
        return (getattr(_cfg, "CAPTCHAPRO_SERVER_URL", "") or "http://127.0.0.1:8765/solve").strip()
    except Exception:
        return "http://127.0.0.1:8765/solve"

_TIMEOUT = 10
_lock = threading.Lock()
_last_check: float = 0.0
_server_alive: Optional[bool] = None
_CHECK_INTERVAL = 30.0  # re-ping mỗi 30s


def _ping() -> bool:
    try:
        resp = requests.post(
            _server_url(),
            json={"taskType": "slider_2d", "bgBase64": "", "pieceBase64": ""},
            timeout=2.0,
        )
        return resp.status_code == 200
    except Exception:
        return False


def is_server_running() -> bool:
    global _last_check, _server_alive
    now = time.time()
    with _lock:
        if _server_alive is None or (now - _last_check) > _CHECK_INTERVAL:
            _server_alive = _ping()
            _last_check = now
        return bool(_server_alive)


def _invalidate_cache() -> None:
    global _last_check
    with _lock:
        _last_check = 0.0


def solve_slider(
    mask_b64: str,
    bg_b64: str,
    bg_display_w: float = 0.0,
    bg_display_h: float = 0.0,
    piece_display_w: float = 0.0,
    piece_display_h: float = 0.0,
) -> Optional[float]:
    """
    Gửi bg + mask tới CaptchaPro local server.
    Truyền kích thước CSS display để server rescale piece đúng tỉ lệ DPI.
    Trả x pixel (tâm mảnh ghép trên ảnh nền) hoặc None nếu lỗi / server tắt.
    """
    if not is_server_running():
        return None

    payload: dict = {
        "taskType": "slider_2d",
        "bgBase64": bg_b64,
        "pieceBase64": mask_b64,
    }
    if bg_display_w > 10 and bg_display_h > 10:
        payload["bgDisplayWidth"] = float(bg_display_w)
        payload["bgDisplayHeight"] = float(bg_display_h)
    if piece_display_w > 5 and piece_display_h > 5:
        payload["pieceDisplayWidth"] = float(piece_display_w)
        payload["pieceDisplayHeight"] = float(piece_display_h)

    try:
        resp = requests.post(_server_url(), json=payload, timeout=_TIMEOUT)
        data = resp.json()
    except Exception as e:
        logger.warning(f"⚠️ CaptchaPro server lỗi kết nối: {e}")
        _invalidate_cache()
        return None

    if not data.get("ok"):
        logger.warning(f"⚠️ CaptchaPro server: {data.get('error', 'unknown error')}")
        return None

    point = data.get("point") or {}
    x = point.get("x")
    if x is None:
        logger.warning(f"⚠️ CaptchaPro server không trả point.x: {data}")
        return None

    score = data.get("score", 0.0)
    logger.info(
        f"CaptchaPro: x={float(x):.1f}px score={score:.2f} "
        f"(bg_css={bg_display_w:.0f}x{bg_display_h:.0f} "
        f"piece_css={piece_display_w:.0f}x{piece_display_h:.0f})"
    )
    return float(x)
