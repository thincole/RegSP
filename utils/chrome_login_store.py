"""
Ghi thẳng tài khoản Google vào Chrome Password Manager của profile (Login Data) TRƯỚC khi mở.

Lý do: thay vì gõ/dán email-mật khẩu (Google gắn cờ "Verify it's you"), ta nạp sẵn credential vào
kho mật khẩu của Chromium. Khi mở trang đăng nhập Google, Chrome **tự điền** (autofill) như người
dùng đã lưu mật khẩu từ trước — hành vi mà Google coi là bình thường.

Lưu ý:
  - Phải chạy khi profile CHƯA mở (Chrome đang chạy có thể ghi đè / khoá DB).
  - Chrome mã hoá password bằng khóa os_crypt trong `Local State` (DPAPI + AES-256-GCM).
    Module đọc khóa đó bằng win32crypt rồi mã hoá lại đúng định dạng `v10`.
  - Nếu DB khoá / không đọc được khóa, trả False (tầng trên bỏ qua và dùng đường cũ).
"""
import base64
import json
import os
import sqlite3
import time
from typing import Optional

from utils.logger import get_logger

logger = get_logger()

GOOGLE_ORIGIN = "https://accounts.google.com/"
_GOOGLE_SIGNON = "https://accounts.google.com/"
_DEFAULT_FORM_DATA = (
    b"\x1c\x00\x00\x00\x08\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    b"\x00\x00\x00\x00\x00\x00\x00\x04\x00\x00\x00null"
)


def _profile_user_data_dir(profile_id: str) -> str:
    """Thư mục user-data (chứa `Local State`, `Default/Login Data`) của profile."""
    try:
        from modules.gemlogin_manager import _get_aptmbrowser_profile_dir
        udd = _get_aptmbrowser_profile_dir(profile_id)
        if udd:
            return udd
    except Exception:
        pass
    try:
        import config
        app_dir = getattr(config, "APTMBROWSER_DIR", "") or getattr(config, "SHARDBROWSER_DIR", "")
        if app_dir:
            cand = os.path.join(os.path.normpath(app_dir), "data", "user-data", str(profile_id))
            if os.path.isdir(cand):
                return cand
    except Exception:
        pass
    return ""


def _os_crypt_key(udd: str) -> Optional[bytes]:
    """Lấy khóa os_crypt (32 byte) từ `Local State` của profile (DPAPI)."""
    try:
        import win32crypt
        state_path = os.path.join(udd, "Local State")
        if not os.path.exists(state_path):
            return None
        raw = json.load(open(state_path, encoding="utf-8"))
        enc_b64 = ((raw.get("os_crypt") or {}).get("encrypted_key") or "").strip()
        if not enc_b64:
            return None
        enc = base64.b64decode(enc_b64)
        if enc[:5] != b"DPAPI":
            return None
        return win32crypt.CryptUnprotectData(enc[5:], None, None, None, 0)[1]
    except Exception as exc:
        logger.debug(f"Không lấy được os_crypt key: {exc}")
        return None


def _encrypt_password(key: bytes, plaintext: str) -> bytes:
    """Mã hoá mật khẩu đúng định dạng Chromium: b'v10' + nonce(12) + AES-256-GCM."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, (plaintext or "").encode("utf-8"), None)
    return b"v10" + nonce + ct


def _win_epoch_now() -> int:
    """Thời điểm hiện tại theo mốc Windows (microsecond kể từ 1601-01-01)."""
    return int((time.time() + 11644473600) * 1_000_000)


def import_google_login(profile_id: str, email: str, password: str) -> bool:
    """
    Nạp (hoặc cập nhật) credential Google vào `Login Data` của profile.

    Xoá các credential Google cũ khác trong cùng profile để Chrome chỉ gợi ý đúng tài khoản này.
    Trả True nếu ghi được.
    """
    if not email or not password:
        return False
    udd = _profile_user_data_dir(profile_id)
    if not udd:
        logger.debug(f"Không tìm thấy thư mục user-data của profile {profile_id}")
        return False

    db_path = os.path.join(udd, "Default", "Login Data")
    if not os.path.exists(db_path):
        logger.debug(f"Không thấy Login Data: {db_path}")
        return False

    key = _os_crypt_key(udd)
    if not key:
        logger.debug("Không đọc được os_crypt key -> bỏ qua import credential")
        return False

    enc_pass = _encrypt_password(key, password)
    now = _win_epoch_now()

    conn = None
    try:
        conn = sqlite3.connect(db_path, timeout=3)
        cur = conn.cursor()

        # Dọn credential Google cũ khác (tránh Chrome gợi ý nhiều tài khoản, chọn nhầm)
        cur.execute("DELETE FROM logins WHERE signon_realm = ? AND lower(username_value) != ?",
                    (_GOOGLE_SIGNON, email.lower()))

        cur.execute(
            "SELECT id FROM logins WHERE signon_realm = ? AND lower(username_value) = ?",
            (_GOOGLE_SIGNON, email.lower()),
        )
        row = cur.fetchone()
        if row:
            cur.execute(
                "UPDATE logins SET password_value=?, date_password_modified=?, blacklisted_by_user=0 "
                "WHERE id=?",
                (enc_pass, now, row[0]),
            )
            action = "cập nhật"
        else:
            cur.execute(
                """
                INSERT INTO logins (
                    origin_url, action_url, username_element, username_value, password_element,
                    password_value, submit_element, signon_realm, date_created, blacklisted_by_user,
                    scheme, password_type, times_used, form_data, display_name, icon_url,
                    federation_url, skip_zero_click, generation_upload_status,
                    possible_username_pairs, date_last_used, moving_blocked_for,
                    date_password_modified, sender_email, sender_name, date_received,
                    sharing_notification_displayed, keychain_identifier, sender_profile_image_url,
                    date_last_filled, actor_login_approved
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 3, 0, ?, '', '', '', 0, 0, ?, 0, ?, ?, '', '', 0, 0, ?, '', 0, 0)
                """,
                (
                    GOOGLE_ORIGIN, "", "", email, "",
                    enc_pass, "", _GOOGLE_SIGNON, now,
                    _DEFAULT_FORM_DATA, b"\x00\x00\x00\x00", b"\x00\x00\x00\x00", now,
                    b"",
                ),
            )
            action = "thêm mới"
        conn.commit()
        logger.info(f"🔐 Đã import credential Google vào profile {profile_id}: {email} ({action})")
        return True
    except Exception as exc:
        logger.warning(f"⚠️ Không ghi được credential vào Login Data của {profile_id}: {exc}")
        return False
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass


def has_google_login(profile_id: str, email: str = "") -> bool:
    """Kiểm tra profile đã có credential Google chưa (tùy chọn đúng email)."""
    udd = _profile_user_data_dir(profile_id)
    if not udd:
        return False
    db_path = os.path.join(udd, "Default", "Login Data")
    if not os.path.exists(db_path):
        return False
    try:
        conn = sqlite3.connect(db_path, timeout=3)
        cur = conn.cursor()
        if email:
            cur.execute("SELECT 1 FROM logins WHERE signon_realm = ? AND lower(username_value) = ? LIMIT 1",
                        (_GOOGLE_SIGNON, email.lower()))
        else:
            cur.execute("SELECT 1 FROM logins WHERE signon_realm = ? LIMIT 1", (_GOOGLE_SIGNON,))
        found = cur.fetchone() is not None
        conn.close()
        return found
    except Exception:
        return False
