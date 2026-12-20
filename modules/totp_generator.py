"""
Tạo mã TOTP (Time-based One-Time Password) cho xác thực 2FA.
"""
import re
import time
import pyotp

from utils.logger import get_logger

logger = get_logger()


def generate_2fa_code(secret: str) -> str:
    """
    Tạo mã TOTP 6 số từ 2FA secret key (hỗ trợ cả khoảng trắng, dấu '-' và otpauth:// URI).

    Args:
        secret: Secret key base32 hoặc otpauth:// URI.

    Returns:
        Mã TOTP 6 số.
    """
    if not secret or not secret.strip():
        raise ValueError("2FA secret key rỗng")

    raw = secret.strip()
    try:
        if raw.lower().startswith("otpauth://"):
            totp = pyotp.parse_uri(raw)
        else:
            clean_secret = re.sub(r"[\s\-]+", "", raw).upper()
            totp = pyotp.TOTP(clean_secret)
        code = totp.now()
        logger.debug("Đã tạo mã 2FA TOTP 6 số")
        return code
    except Exception as e:
        logger.error(f"Lỗi tạo mã 2FA: {e}")
        raise ValueError(f"Secret key không hợp lệ: {e}")


def get_remaining_seconds(secret: str = "", interval: int = 30) -> int:
    """
    Lấy số giây còn lại trước khi mã TOTP hiện tại hết hạn (1..interval).
    """
    step = max(1, int(interval or 30))
    return step - (int(time.time()) % step)
