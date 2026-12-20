"""
Module xử lý lỗi và retry logic.
"""
import time
import functools
from typing import Callable, Any, Optional

from utils.logger import get_logger

logger = get_logger()


class AutoLoginError(Exception):
    """Base exception."""
    pass

class ProfileNotFoundError(AutoLoginError):
    """Profile Gemlogin không tìm thấy."""
    pass

class ProfileStartError(AutoLoginError):
    """Không thể khởi động profile."""
    pass

class LoginFailedError(AutoLoginError):
    """Đăng nhập thất bại."""
    pass


class FacebookCaptchaError(LoginFailedError):
    """Facebook yêu cầu Captcha/Confirm và đang bật chế độ Bỏ qua Captcha."""
    pass


class FacebookLockedError(LoginFailedError):
    """Tài khoản Facebook bị khóa / vô hiệu hóa (/checkpoint/disabled, checkpoint 282...)."""
    pass

class DataParsingError(AutoLoginError):
    """Lỗi phân tích dữ liệu."""
    pass

class SheetReadError(AutoLoginError):
    """Lỗi đọc Google Sheets."""
    pass

class PasswordChangeError(AutoLoginError):
    """Lỗi đổi mật khẩu."""
    pass


class BrowserClosedError(AutoLoginError):
    """Trình duyệt đã bị người dùng đóng thủ công."""
    pass


_FATAL_CLOSED_KEYWORDS = (
    "invalid session id",
    "session deleted",
    "disconnected",
    "not connected to devtools",
    "chrome not reachable",
    "trình duyệt đã bị đóng",
)

_WINDOW_CLOSED_KEYWORDS = (
    "no such window",
    "target window already closed",
    "web view not found",
)

_CLOSED_KEYWORDS = _FATAL_CLOSED_KEYWORDS + _WINDOW_CLOSED_KEYWORDS

_LOCAL_DRIVER_CONN_KEYWORDS = (
    "failed to establish a new connection",
    "connection refused",
    "forcibly closed by the remote host",
    "max retries exceeded",
)


def is_browser_closed_exception(exc: BaseException, driver: Any = None) -> bool:
    """
    Kiểm tra xem exception có phải do trình duyệt đã bị tắt/đóng hoàn toàn hay không.
    Nếu truyền `driver` và lỗi chỉ là tab/popup hiện tại vừa tự đóng (`no such window` /
    `target window already closed`) nhưng trình duyệt vẫn còn tab khác mở (`driver.window_handles`),
    trả về False để không giết nhầm phiên trình duyệt đang sống (VD: popup Google OAuth tự đóng).
    """
    if isinstance(exc, BrowserClosedError):
        return True
    # Không nhầm lỗi HTTP của requests (tempmail, HupSMS, Shopee API...) thành đóng trình duyệt
    exc_mod = (getattr(type(exc), "__module__", "") or "").lower()
    if exc_mod.startswith("requests"):
        return False
    msg = str(exc or "").lower()
    if any(k in msg for k in _FATAL_CLOSED_KEYWORDS):
        return True
    if any(k in msg for k in _WINDOW_CLOSED_KEYWORDS):
        if driver is not None:
            try:
                handles = driver.window_handles
                if handles:
                    return False
            except Exception:
                return True
        return True
    if any(k in msg for k in _LOCAL_DRIVER_CONN_KEYWORDS):
        if (
            "127.0.0.1" in msg
            or "localhost" in msg
            or "session" in msg
            or "selenium" in exc_mod
            or "webdriver" in exc_mod
        ):
            return True
    return False


def ensure_valid_window(driver: Any, preferred_handle: Optional[str] = None, url_hint: str = "shopee") -> Optional[str]:
    """
    Đảm bảo `driver` đang trỏ vào một tab còn tồn tại (tránh NoSuchWindowException sau khi popup OAuth tự đóng).
    Trả về handle đang chọn hoặc ném BrowserClosedError nếu trình duyệt thực sự đã đóng hết cửa sổ.
    """
    check_browser_alive(driver)
    handles = list(driver.window_handles or [])
    if not handles:
        raise BrowserClosedError("Trình duyệt đã bị đóng (không còn cửa sổ nào)")
    try:
        cur = driver.current_window_handle
        if cur in handles:
            return cur
    except Exception:
        pass
    if preferred_handle and preferred_handle in handles:
        try:
            driver.switch_to.window(preferred_handle)
            return preferred_handle
        except Exception:
            pass
    if url_hint:
        hint_low = url_hint.lower()
        for h in handles:
            try:
                driver.switch_to.window(h)
                if hint_low in (driver.current_url or "").lower():
                    return h
            except Exception:
                continue
    try:
        driver.switch_to.window(handles[0])
        return handles[0]
    except Exception as e:
        if is_browser_closed_exception(e, driver):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        return None


def check_browser_alive(driver: Any) -> None:
    """
    Kiểm tra trình duyệt còn mở hay không.
    Nếu người dùng đã tắt cửa sổ trình duyệt, ném BrowserClosedError ngay lập tức.
    """
    if driver is None:
        raise BrowserClosedError("Trình duyệt đã bị đóng")
    try:
        handles = driver.window_handles
        if not handles:
            raise BrowserClosedError("Trình duyệt đã bị đóng (không còn cửa sổ nào)")
    except BrowserClosedError:
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e


def retry(
    max_retries: int = 2,
    delay: float = 3.0,
    backoff_factor: float = 2.0,
    exceptions: tuple = (Exception,),
) -> Callable:
    """
    Decorator retry với exponential backoff.

    Args:
        max_retries: Số lần retry tối đa.
        delay: Thời gian chờ ban đầu (giây).
        backoff_factor: Hệ số tăng thời gian chờ.
        exceptions: Tuple các exception cần retry.
    """
    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args, **kwargs) -> Any:
            current_delay = delay
            last_exception = None

            for attempt in range(max_retries + 1):
                try:
                    return func(*args, **kwargs)
                except BrowserClosedError:
                    raise
                except exceptions as e:
                    if is_browser_closed_exception(e):
                        raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
                    last_exception = e
                    if attempt < max_retries:
                        logger.warning(
                            f"[Retry {attempt + 1}/{max_retries}] "
                            f"{func.__name__} failed: {e}. "
                            f"Retrying in {current_delay:.1f}s..."
                        )
                        time.sleep(current_delay)
                        current_delay *= backoff_factor
                    else:
                        logger.error(
                            f"[Failed] {func.__name__} failed after "
                            f"{max_retries} retries: {e}"
                        )
            raise last_exception

        return wrapper
    return decorator


def log_result(
    row_index: int,
    profile_name: str,
    fb_status: str,
    hotmail_status: str,
    change_pwd_status: str,
    shopee_status: str,
    error_msg: Optional[str] = None,
) -> dict:
    """
    Tạo bản ghi kết quả cho mỗi profile.

    Returns:
        Dict chứa thông tin kết quả.
    """
    result = {
        "row": row_index,
        "profile": profile_name,
        "facebook": fb_status,
        "hotmail": hotmail_status,
        "change_password": change_pwd_status,
        "shopee": shopee_status,
        "error": error_msg,
    }

    all_success = all(
        s == "success" for s in [fb_status, hotmail_status, change_pwd_status, shopee_status]
    )
    icon = "✅" if all_success else "❌"
    logger.info(
        f"{icon} Row {row_index} | Profile: {profile_name} | "
        f"FB: {fb_status} | Hotmail: {hotmail_status} | "
        f"ChgPwd: {change_pwd_status} | Shopee: {shopee_status}"
        + (f" | Error: {error_msg}" if error_msg else "")
    )

    return result
