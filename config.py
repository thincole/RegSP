"""
Cấu hình phần mềm tự động đăng nhập Facebook, Hotmail, đổi pass, login Shopee.
Người dùng chỉnh sửa file này để phù hợp với dữ liệu của mình.
"""
import os
from dotenv import load_dotenv

APP_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(APP_DIR, ".env"))

# ============================================================
# GOOGLE SHEETS
# ============================================================
GOOGLE_SHEET_URL = os.getenv(
    "GOOGLE_SHEET_URL",
    "https://docs.google.com/spreadsheets/d/YOUR_SHEET_ID/edit"
)
SHEET_NAME = os.getenv("SHEET_NAME", "AE PH Giỏ")
START_ROW = int(os.getenv("START_ROW", "55"))
END_ROW = int(os.getenv("END_ROW", "0"))  # 0 = đọc hết

COL_DATA = "B"              # Cột chứa FB + Hotmail info
COL_GMAIL_VERIFY_PHONE = "C"  # Cột ghi SĐT dùng verify khi login Gmail
COL_WHITE_CAPTCHA = "C"     # Cột đánh dấu "Captcha trắng" khi vào Shopee bị nhảy verify/traffic/error
COL_PROFILE = "E"           # Cột chứa tên Profile Gemlogin
COL_STATUS = "D"            # Cột ghi trạng thái Shopee.PH ("FB die", "reg Shopee lỗi")
COL_USERNAME = "F"          # Cột ghi Username Shopee.PH Affiliate
COL_AFFILIATE_ID = "G"      # Cột ghi Affiliate ID Shopee.PH
COL_FORWARD_EMAIL = "H"     # Cột ghi email Forwarding (@nguyenmaucole.io.vn)
COL_USERNAME_MY = "I"       # Cột ghi Username Shopee MY Affiliate
COL_AFFILIATE_ID_MY = "J"   # Cột ghi Affiliate ID Shopee MY
COL_STATUS_MY = "K"         # Cột ghi trạng thái Shopee MY
COL_USERNAME_ID = "L"       # Cột ghi Username Shopee ID Affiliate
COL_AFFILIATE_ID_ID = "M"   # Cột ghi Affiliate ID Shopee ID
COL_USERNAME_VN = "P"       # Cột ghi Username Shopee VN Affiliate
COL_AFFILIATE_ID_VN = "Q"   # Cột ghi Affiliate ID Shopee VN
COL_STATUS_VN = "R"         # Cột ghi trạng thái Shopee VN
COL_USERNAME_TH = "S"       # Cột ghi Username Shopee TH Affiliate (Thái Lan)
COL_AFFILIATE_ID_TH = "T"   # Cột ghi Affiliate ID Shopee TH (Thái Lan)
COL_STATUS_TH = "U"         # Cột ghi trạng thái Shopee TH (Thái Lan)

SHOPEE_RESULT_COLS = {
    "Shopee.PH": (COL_USERNAME, COL_AFFILIATE_ID),       # (F, G)
    "Shopee MY": (COL_USERNAME_MY, COL_AFFILIATE_ID_MY), # (I, J)
    "Shopee ID": (COL_USERNAME_ID, COL_AFFILIATE_ID_ID), # (L, M)
    "Shopee VN": (COL_USERNAME_VN, COL_AFFILIATE_ID_VN), # (P, Q)
    "Shopee TH": (COL_USERNAME_TH, COL_AFFILIATE_ID_TH), # (S, T)
}

SHOPEE_STATUS_COLS = {
    "Shopee.PH": COL_STATUS,     # D
    "Shopee MY": COL_STATUS_MY,  # K
    "Shopee ID": COL_STATUS,     # D
    "Shopee VN": COL_STATUS_VN,  # R
    "Shopee TH": COL_STATUS_TH,  # U
}

GOOGLE_SERVICE_ACCOUNT_FILE = os.getenv(
    "GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json"
)

# ============================================================
# DATA PARSING - Vị trí cố định trong chuỗi Cột B (split bởi '|')
# ============================================================
DATA_SEPARATOR = "|"

# Index cố định (0-based) - ĐÃ XÁC NHẬN
FB_UID_INDEX = 0              # Facebook UID
FB_PASSWORD_INDEX = 1         # Facebook Password
FB_2FA_SECRET_INDEX = 2       # Facebook 2FA Secret Key
FB_COOKIE_INDEX = 3           # Facebook Cookie
FB_TOKEN_INDEX = 4            # Facebook Access Token
HOTMAIL_EMAIL_INDEX = 5       # Hotmail/Outlook Email
HOTMAIL_PASSWORD_INDEX = 6    # Hotmail Password
MS_TOKEN_INDEX = 7            # Microsoft Token
UUID_INDEX = 8                # UUID

# ============================================================
# BROWSER MANAGER: 'aptmbrowser' (mặc định) | 'gemlogin'
# ============================================================
_RAW_BROWSER_PROVIDER = os.getenv("BROWSER_PROVIDER", "aptmbrowser").strip().lower()
if _RAW_BROWSER_PROVIDER == "shardbrowser":
    _RAW_BROWSER_PROVIDER = "aptmbrowser"
BROWSER_PROVIDER = _RAW_BROWSER_PROVIDER if _RAW_BROWSER_PROVIDER in ("aptmbrowser", "gemlogin") else "aptmbrowser"

# GEMLOGIN API
GEMLOGIN_API_PORT = int(os.getenv("GEMLOGIN_API_PORT", "1010"))
GEMLOGIN_API_BASE = f"http://localhost:{GEMLOGIN_API_PORT}/api/v3"

# APTMBrowser LOCAL API (hỗ trợ cả biến môi trường SHARDBROWSER_* cũ)
APTMBROWSER_DIR = (
    os.getenv("APTMBROWSER_DIR")
    or os.getenv("SHARDBROWSER_DIR")
    or r"E:\1 -APTMBrowser"
).strip()
APTMBROWSER_API_PORT = int(
    os.getenv("APTMBROWSER_API_PORT")
    or os.getenv("SHARDBROWSER_API_PORT")
    or "40325"
)
APTMBROWSER_API_URL = (
    os.getenv("APTMBROWSER_API_URL")
    or os.getenv("SHARDBROWSER_API_URL")
    or f"http://127.0.0.1:{APTMBROWSER_API_PORT}"
).strip().rstrip("/")
APTMBROWSER_API_TOKEN = (
    os.getenv("APTMBROWSER_API_TOKEN")
    or os.getenv("SHARDBROWSER_API_TOKEN")
    or ""
).strip()

# Alias tương thích ngược
SHARDBROWSER_DIR = APTMBROWSER_DIR
SHARDBROWSER_API_PORT = APTMBROWSER_API_PORT
SHARDBROWSER_API_URL = APTMBROWSER_API_URL
SHARDBROWSER_API_TOKEN = APTMBROWSER_API_TOKEN

# ============================================================
# TIMING & THREADS (giây)
# ============================================================
MAX_THREADS = int(os.getenv("MAX_THREADS", "6"))   # 6 luồng: vừa 2 màn 27 inch, cửa sổ vẫn đủ lớn
CAPTCHA_TIMEOUT = int(os.getenv("CAPTCHA_TIMEOUT", "300"))          # 5 phút (300 giây)
# Chờ tay tối đa cho captcha Facebook (Shopee dùng CAPTCHA_FALLBACK_MANUAL, Google đã cap 60s)
FB_CAPTCHA_WAIT_SECONDS = int(os.getenv("FB_CAPTCHA_WAIT_SECONDS", "300") or 300)
CAPTCHA_CHECK_INTERVAL = int(os.getenv("CAPTCHA_CHECK_INTERVAL", "5"))  # Quét 5s 1 lần
PAGE_LOAD_TIMEOUT = 30
ELEMENT_WAIT_TIMEOUT = 15
DELAY_BETWEEN_ACTIONS = 2
DELAY_BETWEEN_PROFILES = 5
MAX_RETRIES = 2

# ============================================================
# URLs
# ============================================================
FACEBOOK_URL = "https://www.facebook.com/"
HOTMAIL_SUPPORT_URL = (
    "https://support.microsoft.com/vi-vn/accounts-billing"
    "/manage/how-to-sign-in-to-hotmail"
)
HOTMAIL_CHANGE_PASSWORD_URL = "https://account.live.com/proofs/Manage/"

# Shopee URLs cho các vùng
SHOPEE_URLS = {
    "Shopee.PH": "https://shopee.ph/buyer/login",
    "Shopee MY": "https://shopee.com.my/buyer/login",
    "Shopee ID": "https://shopee.co.id/buyer/login",
    "Shopee VN": "https://shopee.vn/buyer/login",
    "Shopee TH": "https://shopee.co.th/buyer/login",
}

SHOPEE_SIGNUP_URLS = {
    "Shopee.PH": "https://shopee.ph/buyer/signup",
    "Shopee MY": "https://shopee.com.my/buyer/signup",
    "Shopee ID": "https://shopee.co.id/buyer/signup",
    "Shopee VN": "https://shopee.vn/buyer/signup",
    "Shopee TH": "https://shopee.co.th/buyer/signup",
}

SHOPEE_HOME_URLS = {
    "Shopee.PH": "https://shopee.ph/",
    "Shopee MY": "https://shopee.com.my/",
    "Shopee ID": "https://shopee.co.id/",
    "Shopee VN": "https://shopee.vn/",
    "Shopee TH": "https://shopee.co.th/",
}

# Shopee Affiliate URLs
SHOPEE_AFFILIATE_URLS = {
    "Shopee.PH": "https://affiliate.shopee.ph/",
    "Shopee MY": "https://affiliate.shopee.com.my/",
    "Shopee ID": "https://affiliate.shopee.co.id/",
    "Shopee VN": "https://affiliate.shopee.vn/",
    "Shopee TH": "https://affiliate.shopee.co.th/",
}

# ============================================================
# MẬT KHẨU MỚI HOTMAIL & SHOPEE
# ============================================================
NEW_HOTMAIL_PASSWORD = os.getenv("NEW_HOTMAIL_PASSWORD", "Khoa01@@c")
NEW_SHOPEE_PASSWORD = os.getenv("NEW_SHOPEE_PASSWORD", "Khoa01@c")

# ============================================================
# HupSMS API (Thuê SIM VN xác minh SĐT Gmail)
# ============================================================
HUPSMS_ENABLED = os.getenv("HUPSMS_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")
HUPSMS_API_KEY = os.getenv("HUPSMS_API_KEY", "").strip()
HUPSMS_SERVICE_ID = int(os.getenv("HUPSMS_SERVICE_ID", "0") or 0)
HUPSMS_NETWORK = os.getenv("HUPSMS_NETWORK", "").strip()
HUPSMS_PREFIX = os.getenv("HUPSMS_PREFIX", "").strip()
HUPSMS_SMS_TIMEOUT = int(os.getenv("HUPSMS_SMS_TIMEOUT", "180") or 180)
HUPSMS_MAX_RETRIES = int(os.getenv("HUPSMS_MAX_RETRIES", "2") or 2)

# ============================================================
# OTPGmail Phone API (https://otpgmail.net/app/docs?tab=phone)
# Thuê SĐT theo thị trường Shopee (PH / MY / ID / VN) cho Tab Reg Fone
# ============================================================
OTPGMAIL_API_BASE = os.getenv("OTPGMAIL_API_BASE", "https://otpgmail.net").strip().rstrip("/")
OTPGMAIL_API_KEY = os.getenv("OTPGMAIL_API_KEY", "").strip()
OTPGMAIL_SHOPEE_SERVICE = os.getenv("OTPGMAIL_SHOPEE_SERVICE", "").strip()  # rỗng = tự dò qua /v1/phone/services?q=shopee
OTPGMAIL_MAX_PRICE_VND = int(os.getenv("OTPGMAIL_MAX_PRICE_VND", "0") or 0)  # 0 = không giới hạn giá
OTPGMAIL_SMS_TIMEOUT = int(os.getenv("OTPGMAIL_SMS_TIMEOUT", "180") or 180)
OTPGMAIL_MAX_RETRIES = int(os.getenv("OTPGMAIL_MAX_RETRIES", "2") or 2)

# ============================================================
# GIẢI CAPTCHA SHOPEE TẠI MÁY (không dùng API ngoài)
# ============================================================
SHOPEE_CAPTCHA_AUTO = os.getenv("SHOPEE_CAPTCHA_AUTO", "1").strip().lower() not in ("0", "false", "no", "off")
# Số lượt kéo thử cho 1 captcha
SHOPEE_SOLVE_ATTEMPTS = int(os.getenv("SHOPEE_SOLVE_ATTEMPTS", "2") or 2)
# Ngưỡng tin cậy tối thiểu: (đỉnh - trung bình) / độ lệch chuẩn của bản đồ điểm
SHOPEE_LOCAL_MIN_CONFIDENCE = float(os.getenv("SHOPEE_LOCAL_MIN_CONFIDENCE", "2.5") or 2.5)
# Không giải được thì chờ giải tay (mặc định bật)
CAPTCHA_FALLBACK_MANUAL = os.getenv("CAPTCHA_FALLBACK_MANUAL", "1").strip().lower() not in ("0", "false", "no", "off")
# Lưu ảnh + DOM captcha vào logs/captcha_debug/ để soi và chạy bench
CAPTCHA_DEBUG_IMAGES = os.getenv("CAPTCHA_DEBUG_IMAGES", "1").strip().lower() not in ("0", "false", "no", "off")
# Sau bao nhiêu giây chưa giải được thì kêu người (beep + đưa cửa sổ lên trước)
CAPTCHA_MANUAL_WAIT_SECONDS = int(os.getenv("CAPTCHA_MANUAL_WAIT_SECONDS", "30") or 30)

# ============================================================
# CAPTCHA PROVIDER
# ============================================================
# local = captchapro (nếu server chạy) → numpy | omocaptcha = chỉ dùng API
CAPTCHA_PROVIDER = os.getenv("CAPTCHA_PROVIDER", "local").strip().lower()

# ============================================================
# OMOCAPTCHA (https://omocaptcha.com)
# ============================================================
OMOCAPTCHA_API_KEY = os.getenv("OMOCAPTCHA_API_KEY", "").strip()
OMOCAPTCHA_TIMEOUT = int(os.getenv("OMOCAPTCHA_TIMEOUT", "60") or 60)

# ============================================================
# CAPTCHAPRO LOCAL SERVER (E:\shopee-captcha-pro\local_solver_server.py)
# ============================================================
CAPTCHAPRO_SERVER_URL = os.getenv("CAPTCHAPRO_SERVER_URL", "http://127.0.0.1:8765/solve").strip()

# ============================================================
# LOGGING & VERSION
# ============================================================
LOG_DIR = "logs"
LOG_LEVEL = "DEBUG"

VERSION_FILE = os.path.join(APP_DIR, "VERSION")
GITHUB_REPO_URL = "https://github.com/thincole/RegSP"
GITHUB_RAW_VERSION_URL = "https://raw.githubusercontent.com/thincole/RegSP/main/VERSION"


def get_app_version() -> str:
    try:
        if os.path.exists(VERSION_FILE):
            with open(VERSION_FILE, "r", encoding="utf-8") as f:
                ver = f.read().strip()
                if ver:
                    return ver if ver.upper().startswith("V") else f"V {ver}"
    except Exception:
        pass
    return "V 1.0.1"


APP_VERSION = get_app_version()

# Đọc OTP/link trực tiếp từ hộp thư Gmail của tài khoản trước khi chờ forwarding.
# Bật vì tenant Workspace của 2anh18.online chặn forwarding ra ngoài.
GMAIL_INBOX_FIRST = os.getenv("GMAIL_INBOX_FIRST", "1").strip().lower() in ("1", "true", "yes", "on")

# Hộp thư DÙNG CHUNG: Workspace default-routing đổ bản sao mọi thư của tên miền về đây.
# Dùng làm nguồn thứ 2 khi không đọc được hộp thư riêng của tài khoản.
SHARED_MAILBOX = os.getenv("SHARED_MAILBOX", "admin@nguyenmaucole.io.vn").strip()
SHARED_MAILBOX_ENABLED = os.getenv("SHARED_MAILBOX_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")

# Cổng bắt buộc: phải cài được Gmail Forwarding thì mới chạy các bước sau.
# Lý do: các bước sau đọc OTP/link qua thư; tên miền nguồn có thể chết bất cứ lúc nào.
GMAIL_FORWARDING_REQUIRED = os.getenv("GMAIL_FORWARDING_REQUIRED", "1").strip().lower() in ("1", "true", "yes", "on")
GMAIL_FORWARDING_RETRIES = int(os.getenv("GMAIL_FORWARDING_RETRIES", "3") or 3)

# Màn hình cho cửa sổ automation: 1 = màn chính, 2 = màn phụ (mặc định), 0 = không dịch.
WINDOW_TARGET_MONITOR = int(os.getenv("WINDOW_TARGET_MONITOR", "2") or 2)
WINDOW_WIDTH = int(os.getenv("WINDOW_WIDTH", "1280") or 1280)
WINDOW_HEIGHT = int(os.getenv("WINDOW_HEIGHT", "900") or 900)

# Khi captcha xuất hiện: mặc định TẮT cướp focus; nếu bật chỉ nháy taskbar (không cướp chuột/phím).
CAPTCHA_FOCUS_WINDOW = os.getenv("CAPTCHA_FOCUS_WINDOW", "0").strip().lower() in ("1", "true", "yes", "on")

# Đồng bộ múi giờ/ngôn ngữ trình duyệt cho khớp vị trí proxy.
# Lý do đo được 27/11: profile PH569 có IP Philippines nhưng tz=Asia/Saigon, lang=vi
# -> tổ hợp rất dễ bị Shopee gắn cờ "Please Try Again Later".
FINGERPRINT_ALIGN_TO_PROXY = os.getenv("FINGERPRINT_ALIGN_TO_PROXY", "1").strip().lower() in ("1", "true", "yes", "on")

# Sàn kích thước cửa sổ: dưới mức này Shopee ẩn/thu gọn nút và ô nhập.
# Nếu không đủ chỗ chia lưới, cửa sổ sẽ xếp chồng chứ KHÔNG thu nhỏ quá sàn.
WINDOW_MIN_WIDTH = int(os.getenv("WINDOW_MIN_WIDTH", "0") or 0)      # 0 = không đặt sàn, chia đều tuyệt đối
WINDOW_MIN_HEIGHT = int(os.getenv("WINDOW_MIN_HEIGHT", "0") or 0)

# Tăng tốc: chặn tài nguyên không cần (CDP Network.setBlockedURLs).
#   off | trackers | trackers+img
# KHÔNG tắt JS được: Shopee là SPA React, tắt JS thì trang trống, không có nút/ô nhập.
PROFILE_BLOCK_MODE = os.getenv("PROFILE_BLOCK_MODE", "trackers").strip().lower()

# Bật/tắt bước cài Gmail Forwarding (tab Reg Gmail, Bước 1).
#  1 = cài forwarding (chậm hơn nhưng có bản sao dự phòng ở tên miền khác)
#  0 = BỎ QUA forwarding, đọc OTP/link trực tiếp trong hộp thư Gmail của tài khoản
GMAIL_FORWARDING_ENABLED = os.getenv("GMAIL_FORWARDING_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")

# Không fake proxy ở Bước 1 (Login Gmail) trong tab Reg Gmail:
#  1 = Bước 1 mở trình duyệt chạy IP trực tiếp (không dùng proxy), xong Bước 1 tự mở lại CÓ proxy cho các bước sau
#  0 = Dùng proxy của profile ngay từ Bước 1 (mặc định)
GMAIL_STEP1_NO_PROXY = os.getenv("GMAIL_STEP1_NO_PROXY", "0").strip().lower() in ("1", "true", "yes", "on")

# Đăng nhập Gmail thủ công ở Bước 1 (tab Reg Gmail):
#  1 = Mở profile ở chế độ thường (KHÔNG CDP / KHÔNG Selenium) để người dùng tự đăng nhập 1 lần lưu phiên vào profile,
#      sau đó tự chạy tiếp Forwarding / Shopee như bình thường.
GMAIL_MANUAL_LOGIN = os.getenv("GMAIL_MANUAL_LOGIN", "0").strip().lower() in ("1", "true", "yes", "on")

# Đã tắt tính năng tự động zoom (giữ nguyên 100%, không dùng Ctrl+- / keybd_event).
PROFILE_ZOOM = 1.0
ZOOM_MODE = "off"
PASSWORD_STEP_ZOOM = 0

# Bước "Check captcha trắng": đứng yên ở trang chủ Shopee bao nhiêu giây rồi kết luận.
WHITE_CAPTCHA_WAIT_SECONDS = float(os.getenv("WHITE_CAPTCHA_WAIT_SECONDS", "18") or 18)

# Chế độ Check captcha trắng nhanh (APTMBrowser Headless + CDP thuần, không Selenium/ChromeDriver)
FAST_WHITE_CAPTCHA_HEADLESS = os.getenv("FAST_WHITE_CAPTCHA_HEADLESS", "1").strip().lower() not in (
    "0", "false", "no", "off"
)
