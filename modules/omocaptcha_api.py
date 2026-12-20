"""
Client REST cho OmoCaptcha (https://omocaptcha.com) — giải captcha Shopee slider.

Flow:
  1. POST /v2/createTask  -> taskId
  2. POST /v2/getTaskResult mỗi 2s cho đến khi status="ready"
  3. solution.end.x  -> pixel X trên ảnh nền (space của ảnh gửi lên)

Dùng:
    client = OmoCaptchaClient(api_key="...")
    x_px = client.solve_slider(mask_b64, bg_b64)   # pixel X trên ảnh nền
"""
import os
import time
import threading
from typing import Optional

import requests

from utils.logger import get_logger

logger = get_logger()

_BASE_URL = "https://api.omocaptcha.com/v2"
_POLL_INTERVAL = 2.0
_MAX_WAIT = 60.0


class OmoCaptchaError(Exception):
    def __init__(self, code: str = "", message: str = ""):
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}" if code else message)

    @property
    def is_credit_error(self) -> bool:
        return self.code in ("INVALID_CLIENT_KEY", "OUT_OF_CREDITS", "ERROR_KEY_DENIED_ACCESS")


class OmoCaptchaClient:
    """Thread-safe REST client cho OmoCaptcha."""

    def __init__(self, api_key: str, timeout: int = 45):
        self.api_key = (api_key or "").strip()
        self.timeout = max(10, int(timeout))
        self._local = threading.local()

    def _session(self) -> requests.Session:
        s = getattr(self._local, "s", None)
        if s is None:
            s = requests.Session()
            s.headers.update({"Content-Type": "application/json"})
            self._local.s = s
        return s

    def _post(self, endpoint: str, payload: dict) -> dict:
        url = f"{_BASE_URL}/{endpoint.lstrip('/')}"
        try:
            resp = self._session().post(url, json=payload, timeout=self.timeout)
        except requests.RequestException as e:
            raise OmoCaptchaError("NETWORK_ERROR", f"Lỗi kết nối OmoCaptcha: {e}") from e

        try:
            data = resp.json()
        except ValueError:
            raise OmoCaptchaError("INVALID_RESPONSE", f"OmoCaptcha trả non-JSON (HTTP {resp.status_code})")

        if not isinstance(data, dict):
            raise OmoCaptchaError("INVALID_RESPONSE", "Response không phải object")

        if data.get("errorId", 0) != 0:
            code = data.get("errorCode", "UNKNOWN")
            msg = data.get("errorDescription", str(data))
            raise OmoCaptchaError(code, msg)

        return data

    def create_task(self, mask_b64: str, bg_b64: str) -> str:
        """Tạo task giải captcha slider. Trả taskId."""
        data = self._post("createTask", {
            "clientKey": self.api_key,
            "task": {
                "type": "ShopeeSliderWebTask",
                "imageBase64s": [mask_b64, bg_b64],
            },
        })
        task_id = data.get("taskId", "")
        if not task_id:
            raise OmoCaptchaError("MISSING_TASK_ID", f"OmoCaptcha không trả taskId: {data}")
        return task_id

    def get_result(self, task_id: str) -> Optional[dict]:
        """
        Poll kết quả. Trả dict solution khi ready, None nếu còn processing.
        Raise OmoCaptchaError nếu fail.
        """
        data = self._post("getTaskResult", {
            "clientKey": self.api_key,
            "taskId": task_id,
        })
        status = data.get("status", "")
        if status == "ready":
            return data.get("solution") or {}
        if status == "fail":
            raise OmoCaptchaError("ERROR_JOB_STATUS", "Job failed")
        return None  # processing

    def solve_slider(self, mask_b64: str, bg_b64: str) -> float:
        """
        Giải captcha slider Shopee.
        Trả x (pixel trên ảnh nền) — tức vị trí mảnh ghép cần kéo tới.
        Raise OmoCaptchaError nếu không giải được.
        """
        if not self.api_key:
            raise OmoCaptchaError("MISSING_API_KEY", "Chưa set OMOCAPTCHA_API_KEY")

        t0 = time.time()
        task_id = self.create_task(mask_b64, bg_b64)
        logger.info(f"OmoCaptcha: taskId={task_id}")

        deadline = t0 + _MAX_WAIT
        while time.time() < deadline:
            time.sleep(_POLL_INTERVAL)
            solution = self.get_result(task_id)
            if solution is not None:
                end = solution.get("end") or {}
                x = end.get("x")
                if x is None:
                    raise OmoCaptchaError("MISSING_X", f"solution.end.x không có: {solution}")
                x = float(x)
                logger.info(f"OmoCaptcha: x={x:.1f}px ({time.time()-t0:.1f}s)")
                return x

        raise OmoCaptchaError("TIMEOUT", f"OmoCaptcha không trả kết quả sau {_MAX_WAIT:.0f}s")


# ── singleton ────────────────────────────────────────────────────────────────
_client_lock = threading.Lock()
_client_instance: Optional[OmoCaptchaClient] = None
_broken = False
_broken_reason = ""


def get_client() -> Optional[OmoCaptchaClient]:
    global _client_instance, _broken
    if _broken:
        return None
    with _client_lock:
        if _client_instance is None:
            import config as _cfg
            key = (getattr(_cfg, "OMOCAPTCHA_API_KEY", "") or "").strip()
            if not key:
                return None
            timeout = int(getattr(_cfg, "OMOCAPTCHA_TIMEOUT", 45) or 45)
            _client_instance = OmoCaptchaClient(api_key=key, timeout=timeout)
    return _client_instance


def solve(mask_b64: str, bg_b64: str) -> Optional[float]:
    """
    Convenience wrapper. Trả x pixel hoặc None nếu lỗi.
    Lỗi credit -> tắt client cho phiên, không gọi lại.
    """
    global _broken, _broken_reason
    if _broken:
        return None
    client = get_client()
    if client is None:
        return None
    try:
        return client.solve_slider(mask_b64, bg_b64)
    except OmoCaptchaError as e:
        if e.is_credit_error:
            _broken = True
            _broken_reason = str(e)
            logger.error(f"⛔ OmoCaptcha: {e} -> tắt trong phiên này.")
        else:
            logger.warning(f"⚠️ OmoCaptcha không giải được: {e}")
        return None
    except Exception as e:
        logger.error(f"❌ OmoCaptcha lỗi: {e}")
        return None
