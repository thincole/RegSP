import queue
import random
import re
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import tkinter as tk
import config
from modules.shopee_captcha_solver import reset_drag_ratio
from utils.logger import setup_logger, get_logger
from modules.google_sheets import read_sheet_data, write_cell, write_status_cell, append_tag_cell
from modules.data_parser import (
    parse_column_b,
    validate_parsed_data,
    parse_gmail_column_b,
    validate_gmail_parsed_data,
)
from modules.gemlogin_manager import (
    ensure_gemlogin_running,
    find_profile_by_name,
    get_browser_provider,
    start_profile,
    start_profile_manual,
    stop_profile,
    wait_profile_closed,
    connect_selenium,
)
from modules.fast_white_captcha import check_white_captcha_headless_cdp
from modules.facebook_login import login_facebook
from modules.gmail_login import (
    login_gmail,
    setup_gmail_forwarding,
    accept_google_i_understand_if_present,
    GMAIL_INBOX_URL,
    GOOGLE_LOGIN_URL,
)
from modules.hotmail_login import (
    login_hotmail,
    setup_hotmail_forwarding,
    replace_hotmail_recovery_email,
    set_preferred_recovery_domain,
)
from modules.change_password import change_hotmail_password
from modules.shopee_login import (  # noqa: F401
    check_shopee_access,
    check_shopee_white_captcha,
    login_shopee_by_username,
    is_shopee_white_captcha,
    login_shopee_account_via_facebook,
    login_shopee_account_via_google,
    register_shopee_by_phone,
    add_email_to_shopee_account,
    register_shopee_affiliate,
    change_shopee_password,
)
from modules.otpgmail_phone_api import (
    OtpGmailPhoneClient,
    OtpGmailPhoneError,
    OtpGmailInsufficientBalanceError,
    OtpGmailOutOfStockError,
    OtpGmailPriceChangedError,
    get_country_for_shopee_region,
)
from utils.error_handler import (
    LoginFailedError,
    FacebookCaptchaError,
    FacebookLockedError,
    BrowserClosedError,
    is_browser_closed_exception,
    check_browser_alive,
)
from utils.chrome_save_password import click_chrome_save_password
from gui.app import AutoLoginApp


# Số luồng đang chạy — dùng để chia lưới cửa sổ (đặt lại trong hàm chạy mẻ).
_WINDOW_COUNT = 1


_OPEN_DRIVERS = {}
_OPEN_DRIVERS_LOCK = threading.Lock()
_MANUAL_GMAIL_LOCK = threading.Lock()
_HARD_STOP = threading.Event()


def _register_driver(driver, profile_id=None):
    try:
        with _OPEN_DRIVERS_LOCK:
            _OPEN_DRIVERS[id(driver)] = (driver, profile_id)
    except Exception:
        pass


def _unregister_driver(driver):
    try:
        with _OPEN_DRIVERS_LOCK:
            _OPEN_DRIVERS.pop(id(driver), None)
    except Exception:
        pass


def force_stop_all(reason: str = "người dùng bấm DỪNG lần 2"):
    """
    Dừng NGAY: đánh dấu hard-stop và đóng mọi trình duyệt đang mở.

    Đóng driver khiến luồng đang chờ Selenium nhận BrowserClosedError -> thoát ngay khỏi
    bước đang chạy, ghi trạng thái "Đóng trình duyệt" và nhả slot.
    """
    _HARD_STOP.set()
    opened = []
    try:
        with _OPEN_DRIVERS_LOCK:
            opened = list(_OPEN_DRIVERS.values())
            _OPEN_DRIVERS.clear()
    except Exception:
        pass
    logger = get_logger()
    logger.warning(f"🛑 DỪNG NGAY ({reason}) — đóng {len(opened)} trình duyệt đang mở")
    for driver, profile_id in opened:
        try:
            driver.quit()
        except Exception:
            pass
        try:
            if profile_id:
                stop_profile(profile_id)
        except Exception:
            pass
    return len(opened)


def _login_for_white_captcha(driver, row, region, profile_name, row_index) -> str:
    """
    Chạy RIÊNG bước "Check captcha trắng" thì phải tự đăng nhập Shopee bằng username.

    Username theo thị trường: PH -> cột F, MY -> cột I, ID -> cột L, VN -> cột P.
    Mật khẩu thử lần lượt: NEW_SHOPEE_PASSWORD (GUI) -> "Khoa01@c" -> "Khoa01@@c".

    Trả về chuỗi trạng thái:
      "ok"           - đăng nhập được
      "no_username"  - dòng không có username -> không đăng nhập, vẫn check phiên hiện tại
      "bad_password" - đã thử hết mật khẩu mà không vào được -> caller ghi "sai mật khẩu" vào cột C
      "error"        - lỗi khác
    """
    _log = get_logger()
    try:
        username = ((row.get("usernames") or {}).get(region) or "").strip()
    except Exception:
        username = ""

    col_letter = {
        "Shopee.PH": getattr(config, "COL_USERNAME", "F"),
        "Shopee MY": getattr(config, "COL_USERNAME_MY", "I"),
        "Shopee ID": getattr(config, "COL_USERNAME_ID", "L"),
        "Shopee VN": getattr(config, "COL_USERNAME_VN", "P"),
        "Shopee TH": getattr(config, "COL_USERNAME_TH", "S"),
    }.get(region, "F")

    if not username:
        _log.info(
            f"Dòng {row_index} ({profile_name}): không có username ở cột {col_letter} "
            f"-> không đăng nhập bằng username, check trên phiên hiện tại"
        )
        return "no_username"

    passwords = []
    for candidate in (getattr(config, "NEW_SHOPEE_PASSWORD", ""), "Khoa01@c", "Khoa01@@c"):
        value = (candidate or "").strip()
        if value and value not in passwords:
            passwords.append(value)

    _log.info(
        f"Dòng {row_index} ({profile_name}): đăng nhập Shopee bằng username '{username}' "
        f"({region}) với {len(passwords)} mật khẩu ứng viên"
    )
    try:
        state = login_shopee_by_username(driver, username, passwords, region_name=region)
    except BrowserClosedError:
        raise
    except Exception as exc:
        if is_browser_closed_exception(exc):
            raise BrowserClosedError(str(exc)) from exc
        _log.warning(f"Dòng {row_index} ({profile_name}): đăng nhập username lỗi - {exc}")
        return "error"

    return state if state in ("ok", "bad_password", "blocked") else "unknown"


def _process_white_captcha_fast_row(row, gui_config, region, stop_flag) -> bool:
    """
    Luồng Check Captcha trắng nhanh qua APTMBrowser Headless + CDP WebSocket thuần
    (chỉ dùng khi chạy độc lập bước Check Captcha trắng và đang chọn APTMBrowser).
    """
    logger = get_logger()
    if stop_flag.is_set() or _HARD_STOP.is_set():
        return True

    sheet_url = gui_config['GOOGLE_SHEET_URL']
    sheet_name = gui_config['SHEET_NAME']
    sa_file = gui_config['GOOGLE_SERVICE_ACCOUNT_FILE']
    row_index = row['row_index']
    profile_name = row['profile_name']
    col_c = getattr(config, 'COL_WHITE_CAPTCHA', 'C')

    try:
        username = ((row.get("usernames") or {}).get(region) or "").strip()
    except Exception:
        username = ""

    passwords = []
    for candidate in (
        gui_config.get("NEW_SHOPEE_PASSWORD", ""),
        getattr(config, "NEW_SHOPEE_PASSWORD", ""),
        "Khoa01@c",
        "Khoa01@@c",
    ):
        val = (candidate or "").strip()
        if val and val not in passwords:
            passwords.append(val)

    try:
        profile_id = find_profile_by_name(profile_name)
    except Exception as exc:
        logger.error(f"Dòng {row_index} ({profile_name}): Không tìm thấy profile APTMBrowser - {exc}")
        return False

    res = check_white_captcha_headless_cdp(
        profile_id=profile_id,
        profile_name=profile_name,
        region_name=region,
        username=username,
        passwords=passwords,
        stop_event=_HARD_STOP,
        on_handle=lambda h: _register_driver(h, profile_id),
        on_release_handle=lambda h: _unregister_driver(h),
    )

    status = res.get("status", "error")
    elapsed = res.get("elapsed_s", 0.0)
    logged_user = res.get("logged_user", "")
    via = res.get("logged_in_via", "")
    detail = res.get("detail", "")

    if status == "stopped":
        logger.info(f"Dòng {row_index} ({profile_name}): Đã dừng Check nhanh ({elapsed:.1f}s).")
        return True

    if status == "white_captcha":
        if append_tag_cell(sheet_url, sheet_name, row_index, col_c, "Captcha trắng", sa_file):
            logger.warning(
                f"Dòng {row_index} ({profile_name}): ⚠️ Phát hiện Captcha trắng ({region}) "
                f"[Headless CDP, {elapsed:.1f}s] -> Đã ghi 'Captcha trắng' vào cột {col_c}. ({detail})"
            )
        else:
            logger.error(
                f"Dòng {row_index} ({profile_name}): Phát hiện Captcha trắng nhưng KHÔNG ghi được vào cột {col_c}."
            )
        return True

    if status == "bad_password":
        if append_tag_cell(sheet_url, sheet_name, row_index, col_c, "sai mật khẩu", sa_file):
            logger.error(
                f"Dòng {row_index} ({profile_name}): ❌ SAI MẬT KHẨU Shopee ({region}) "
                f"[Headless CDP, {elapsed:.1f}s] -> Đã ghi 'sai mật khẩu' vào cột {col_c}."
            )
        else:
            logger.error(
                f"Dòng {row_index} ({profile_name}): Sai mật khẩu nhưng KHÔNG ghi được vào cột {col_c}."
            )
        return True

    if status == "clean":
        user_note = f", user={logged_user}" if logged_user else ""
        via_note = f", {via}" if via else ""
        logger.info(
            f"Dòng {row_index} ({profile_name}): ✅ Không bị Captcha trắng ({region}) "
            f"[Headless CDP, {elapsed:.1f}s{user_note}{via_note}]."
        )
        return True

    logger.error(
        f"Dòng {row_index} ({profile_name}): Lỗi Check nhanh Headless CDP ({elapsed:.1f}s) - {detail}"
    )
    return False


def _set_zoom_percent(driver, percent: float, force_reset: bool = False) -> None:
    """No-op: đã bỏ tự động zoom để không làm lệch trang và không cướp focus."""
    return None


def _should_skip_row_for_region(row: dict, region: str, mode: str, selected_steps: list) -> str:
    """
    Quy tắc bỏ qua dòng theo thị trường trước khi mở trình duyệt:
      1. Khi chạy các bước Shopee (bao gồm reg / reg aff Shopee), kiểm tra cột trạng thái theo thị trường:
         - Shopee.PH (Cột D): chứa 'Lỗi đăng ký SP Mobile PH' -> bỏ qua.
         - Shopee MY (Cột K): chứa 'Lỗi đăng ký SP Mobile MY' -> bỏ qua.
         - Shopee ID (Cột D): chứa 'Lỗi đăng ký SP Mobile ID' -> bỏ qua.
         - Shopee VN (Cột R): chứa 'Lỗi đăng ký SP Mobile VN' -> bỏ qua.
      2. Khi chạy luồng reg / reg aff Shopee (Gmail: bước 2 hoặc 3; Clone: bước 2 hoặc 5):
         - Shopee.PH: Cột F đã có tài khoản -> bỏ qua.
         - Shopee MY: Cột I đã có tài khoản -> bỏ qua.
         - Shopee ID: Cột L đã có tài khoản -> bỏ qua.
         - Shopee VN: Cột P đã có tài khoản -> bỏ qua.
         (Giữ nguyên cho các bước chạy riêng trên acc đã có như Login Gmail/FB, Đổi pass, Check captcha trắng.)
    Trả về chuỗi lý do nếu cần bỏ qua, ngược lại "".
    """
    region_code = _shopee_region_code(region)
    status_col = _shopee_status_col(region)
    steps_set = set(selected_steps or [])
    if mode == "fone":
        has_shopee_reg_step = bool(steps_set & {1, 2})
        has_any_shopee_step = bool(steps_set & {1, 2, 3, 4})
    elif mode == "gmail":
        has_shopee_reg_step = bool(steps_set & {2, 3})
        has_any_shopee_step = bool(steps_set & {2, 3, 4, 5})
    else:
        has_shopee_reg_step = bool(steps_set & {2, 5})
        has_any_shopee_step = bool(steps_set & {2, 5, 6, 7})

    if has_any_shopee_step and region_code in ("PH", "MY", "ID", "VN", "TH"):
        status_norm = " ".join(str(row.get("status") or "").split()).lower()
        mobile_err_label = f"Lỗi đăng ký SP Mobile {region_code}"
        if mobile_err_label.lower() in status_norm:
            return f"Cột {status_col} chứa '{mobile_err_label}'"

    if has_shopee_reg_step:
        region_meta = {
            "PH": ("Shopee.PH", getattr(config, "COL_USERNAME", "F")),
            "MY": ("Shopee MY", getattr(config, "COL_USERNAME_MY", "I")),
            "ID": ("Shopee ID", getattr(config, "COL_USERNAME_ID", "L")),
            "VN": ("Shopee VN", getattr(config, "COL_USERNAME_VN", "P")),
            "TH": ("Shopee TH", getattr(config, "COL_USERNAME_TH", "S")),
        }.get(region_code)
        if region_meta:
            canonical_region, col_letter = region_meta
            usernames = row.get("usernames") or {}
            existing_val = str(
                usernames.get(canonical_region) or usernames.get(region) or ""
            ).strip()
            if existing_val:
                return f"Cột {col_letter} đã có tài khoản {canonical_region} ('{existing_val}')"

    return ""


def _should_skip_row_for_shopee_ph(row: dict, region: str, mode: str, selected_steps: list) -> str:
    """Alias giữ tương thích ngược -> gọi _should_skip_row_for_region."""
    return _should_skip_row_for_region(row, region, mode, selected_steps)


def _shopee_region_code(region: str) -> str:
    """'Shopee.PH' / 'Shopee MY' -> 'PH' / 'MY'."""
    text = str(region or "Shopee.PH").strip()
    for separator in (".", " "):
        if separator in text:
            text = text.split(separator)[-1]
    return text.strip().upper() or "PH"


def _shopee_status_col(region: str) -> str:
    """Cột ghi trạng thái theo thị trường: PH -> D, MY -> K, ID -> D, VN -> R, TH -> U."""
    mapping = getattr(config, "SHOPEE_STATUS_COLS", None) or {}
    if region in mapping and mapping[region]:
        return mapping[region]
    code = _shopee_region_code(region)
    if code == "MY":
        return getattr(config, "COL_STATUS_MY", "K")
    if code == "VN":
        return getattr(config, "COL_STATUS_VN", "R")
    if code == "TH":
        return getattr(config, "COL_STATUS_TH", "U")
    return getattr(config, "COL_STATUS", "D")


def _initial_profile_start_url(region: str, mode: str, selected_steps: list) -> str:
    """
    URL khởi đầu cho tab duy nhất khi mở profile (tránh khôi phục tab cũ):
      - Nếu bước đầu là Login Gmail / Login FB / Hotmail -> 'about:blank' để không tải sẵn trang cũ;
        khi tới bước Shopee sẽ dùng đúng 1 tab duy nhất cho thị trường đang chạy.
      - Nếu vào thẳng các bước Shopee (Login Shopee / Reg AFF / Đổi pass / Check captcha) ->
        mở thẳng URL của đúng thị trường Shopee đang chọn.
    """
    steps = set(selected_steps or [])
    if mode == "fone":
        if 1 in steps:
            signup_urls = getattr(config, "SHOPEE_SIGNUP_URLS", {}) or {}
            return signup_urls.get(region) or (
                getattr(config, "SHOPEE_URLS", {}).get(region, "https://shopee.ph/buyer/login")
            ).replace("/buyer/login", "/buyer/signup")
        if 2 in steps:
            return getattr(config, "SHOPEE_AFFILIATE_URLS", {}).get(region, "https://affiliate.shopee.ph/")
        return getattr(config, "SHOPEE_HOME_URLS", {}).get(region, "https://shopee.ph/")

    if mode == "gmail":
        if 1 in steps:
            return "about:blank"
        if 2 in steps:
            return getattr(config, "SHOPEE_URLS", {}).get(region, "https://shopee.ph/buyer/login")
        if 3 in steps:
            return getattr(config, "SHOPEE_AFFILIATE_URLS", {}).get(region, "https://affiliate.shopee.ph/")
        return getattr(config, "SHOPEE_HOME_URLS", {}).get(region, "https://shopee.ph/")

    # mode == "clone"
    if 1 in steps:
        return "about:blank"
    if 2 in steps:
        return getattr(config, "SHOPEE_URLS", {}).get(region, "https://shopee.ph/buyer/login")
    if steps & {3, 4}:
        return "about:blank"
    if 5 in steps:
        return getattr(config, "SHOPEE_AFFILIATE_URLS", {}).get(region, "https://affiliate.shopee.ph/")
    return getattr(config, "SHOPEE_HOME_URLS", {}).get(region, "https://shopee.ph/")


def _mark_shopee_account_ok(sheet_url, sheet_name, row_index, region, profile_name, sa_file):
    """
    Ghi cột trạng thái theo thị trường (PH -> D, MY -> K) khi ĐÃ TẠO ĐƯỢC tài khoản Shopee.

    Định dạng Operator yêu cầu: "Tao Ok Giỏ PH 27/11/2026 06:45" (vùng lấy theo thị trường
    đang chạy, giờ lấy lúc tạo xong).
    """
    log = get_logger()
    region_code = _shopee_region_code(region)
    status_col = _shopee_status_col(region)
    stamp = time.strftime("%d/%m/%Y %H:%M")
    message = f"Tao Ok Giỏ {region_code} {stamp}"
    try:
        written = write_status_cell(sheet_url, sheet_name, row_index, status_col, message, sa_file)
    except Exception as exc:
        log.error(f"Dòng {row_index} ({profile_name}): không ghi được cột "
                  f"{status_col} '{message}' - {exc}")
        return ""
    if written:
        log.info(f"Dòng {row_index} ({profile_name}): Đã ghi cột {status_col}: {message}")
    else:
        log.error(f"Dòng {row_index} ({profile_name}): KHÔNG ghi được cột "
                  f"{status_col} '{message}' (kiểm tra quyền Editor)")
    return message


def _process_single_row(row, gui_config, selected_steps, stop_flag, window_slot=None):
    logger = get_logger()
    if stop_flag.is_set():
        return

    sheet_url = gui_config['GOOGLE_SHEET_URL']
    sheet_name = gui_config['SHEET_NAME']
    sa_file = gui_config['GOOGLE_SERVICE_ACCOUNT_FILE']
    new_hotmail_pass = gui_config['NEW_HOTMAIL_PASSWORD']
    new_shopee_pass = gui_config.get('NEW_SHOPEE_PASSWORD', getattr(config, 'NEW_SHOPEE_PASSWORD', ''))

    row_index = row['row_index']
    raw_data = row['raw_data']
    profile_name = row['profile_name']

    if not profile_name:
        logger.error(f"Dòng {row_index}: Thiếu tên profile Gemlogin (cột E). Bỏ qua dòng này.")
        return False

    logger.info(f"Đang xử lý dòng {row_index} - Profile: {profile_name}")

    want_login_hotmail = 3 in selected_steps
    want_change_pass = bool(gui_config.get('HOTMAIL_CHANGE_PASSWORD', False))
    want_change_recovery = bool(gui_config.get('HOTMAIL_CHANGE_RECOVERY', False))
    validation_steps = list(selected_steps)
    if (want_change_pass or want_change_recovery) and 3 not in validation_steps:
        validation_steps.append(3)
    only_white_captcha_clone = (validation_steps == [7])

    try:
        parsed = parse_column_b(raw_data) if (raw_data or not only_white_captcha_clone) else {}
        if not validate_parsed_data(parsed, validation_steps):
            logger.error(f"Dòng {row_index} ({profile_name}): Dữ liệu không đủ cho các bước đã chọn. Bỏ qua dòng này.")
            return False
    except Exception as e:
        if only_white_captcha_clone:
            parsed = {}
        else:
            logger.error(f"Dòng {row_index} ({profile_name}): Lỗi parse dữ liệu - {e}")
            return False

    if stop_flag.is_set() or _HARD_STOP.is_set():
        return True

    shopee_urls = getattr(config, 'SHOPEE_URLS', {})
    region = gui_config.get('SHOPEE_REGION', 'Shopee.PH')
    if region not in shopee_urls:
        region = 'Shopee.PH'
    region_code = _shopee_region_code(region)
    status_col = _shopee_status_col(region)
    shopee_url = shopee_urls.get(region, 'https://shopee.ph/buyer/login')

    if (
        only_white_captcha_clone
        and get_browser_provider() == "aptmbrowser"
        and bool(gui_config.get('FAST_WHITE_CAPTCHA_HEADLESS', getattr(config, 'FAST_WHITE_CAPTCHA_HEADLESS', True)))
    ):
        return _process_white_captcha_fast_row(row, gui_config, region, stop_flag)

    driver = None
    profile_id = None
    initial_url = _initial_profile_start_url(region, "clone", validation_steps)
    try:
        profile_id = find_profile_by_name(profile_name)
        profile_info = start_profile(
            profile_id,
            window_slot=window_slot,
            total_windows=_WINDOW_COUNT,
            start_url=initial_url,
        )
        profile_info["_region"] = region_code
        driver = connect_selenium(profile_info)   # rect theo slot do start_profile tính
        _register_driver(driver, profile_id)
    except Exception as e:
        logger.error(f"Dòng {row_index} ({profile_name}): Lỗi mở profile - {e}")
        if profile_id:
            try:
                stop_profile(profile_id)
            except Exception:
                pass
        return False

    white_captcha_marked = False

    def _mark_white_captcha():
        nonlocal white_captcha_marked
        if white_captcha_marked:
            return
        white_captcha_marked = True
        col_c = getattr(config, 'COL_WHITE_CAPTCHA', 'C')
        if append_tag_cell(sheet_url, sheet_name, row_index, col_c, 'Captcha trắng', sa_file):
            logger.warning(
                f"Dòng {row_index} ({profile_name}): ⚠️ Phát hiện Captcha trắng Shopee -> Đã đánh dấu 'Captcha trắng' vào cột {col_c}."
            )
        else:
            logger.error(
                f"Dòng {row_index} ({profile_name}): Phát hiện Captcha trắng nhưng KHÔNG ghi được vào cột {col_c}."
            )

    try:
        try:
            driver._on_white_captcha = _mark_white_captcha
            # Reg Clone dùng Hotmail/tempmail, không kế thừa cờ FWMail=OFF từ tab Reg Gmail
            driver._dsh_fwd_enabled = True
        except Exception:
            pass
        rec_target_domain = (gui_config.get('HOTMAIL_RECOVERY_DOMAIN') or 'nguyenmaucole.io.vn').strip().lstrip('@').lower()
        fwd_target_domain = (gui_config.get('HOTMAIL_FORWARDING_DOMAIN') or 'nguyenmaucole.io.vn').strip().lstrip('@').lower()
        set_preferred_recovery_domain(rec_target_domain)

        # Bước 1: Login Facebook
        if 1 in selected_steps:
            check_browser_alive(driver)
            fb_no_cookie = bool(gui_config.get('FB_NO_COOKIE', False))
            fb_skip_captcha = bool(gui_config.get('FB_SKIP_CAPTCHA', False))
            fb_flags = []
            if fb_no_cookie:
                fb_flags.append("ID + Pass, bỏ qua Cookie")
            if fb_skip_captcha:
                fb_flags.append("Bỏ qua Captcha")
            if fb_flags:
                logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 1 - Login Facebook ({' | '.join(fb_flags)})")
            else:
                logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 1 - Login Facebook")
            try:
                fb_ok = login_facebook(
                    driver,
                    parsed['fb_uid'],
                    parsed['fb_password'],
                    parsed.get('fb_2fa_secret', ''),
                    "" if fb_no_cookie else parsed.get('fb_cookie', ''),
                    parsed.get('hotmail_email', ''),
                    parsed.get('hotmail_password', ''),
                    parsed.get('recovery_email', ''),
                    new_hotmail_pass,
                    rec_target_domain,
                    fwd_target_domain,
                    allow_change_hotmail_pass=bool(want_change_pass and (new_hotmail_pass or "").strip()),
                    allow_change_hotmail_recovery=want_change_recovery,
                    skip_captcha=fb_skip_captcha,
                )
            except BrowserClosedError:
                raise
            except FacebookCaptchaError as e:
                check_browser_alive(driver)
                col_d = getattr(config, 'COL_STATUS', 'D')
                logger.warning(
                    f"Dòng {row_index} ({profile_name}): ⏭️ Bỏ qua do gặp {e}. Đánh dấu 'Captcha FB' vào cột {col_d}."
                )
                write_status_cell(sheet_url, sheet_name, row_index, col_d, 'Captcha FB', sa_file)
                return
            except FacebookLockedError as e:
                check_browser_alive(driver)
                logger.warning(
                    f"Dòng {row_index} ({profile_name}): 🔒 {e}. Đánh dấu 'FB bị khóa' vào cột {status_col}."
                )
                write_status_cell(sheet_url, sheet_name, row_index, status_col, 'FB bị khóa', sa_file)
                return
            except LoginFailedError as e:
                if is_browser_closed_exception(e):
                    raise BrowserClosedError(str(e)) from e
                logger.error(f"Dòng {row_index} ({profile_name}): Login Facebook lỗi - {e}")
                fb_ok = False

            if not fb_ok:
                check_browser_alive(driver)
                logger.error(f"Dòng {row_index} ({profile_name}): Login Facebook thất bại. Đánh dấu 'FB die'.")
                write_status_cell(sheet_url, sheet_name, row_index, status_col, 'FB die', sa_file)
                return
            logger.info(f"Dòng {row_index} ({profile_name}): Login Facebook thành công.")

        # Bước 2: Login tài khoản Shopee PH hoặc MY hoặc ID bằng Facebook
        if 2 in selected_steps:
            check_browser_alive(driver)
            blocked_reason = ""
            try:
                blocked_reason = check_shopee_access(driver, shopee_url)
            except Exception as exc:
                logger.debug(f"Kiểm tra chặn Shopee lỗi: {exc}")
            if blocked_reason:
                logger.error(
                    f"Dòng {row_index} ({profile_name}): Shopee đang CHẶN ({blocked_reason}) — dừng dòng."
                )
                write_status_cell(sheet_url, sheet_name, row_index, status_col,
                           f"Shopee chặn IP {region_code}", sa_file)
                return
            logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 2 - Login tài khoản {region} bằng Facebook")
            shopee_err_msg = f"reg Shopee lỗi {region_code}"
            try:
                shopee_login_ok = login_shopee_account_via_facebook(
                    driver,
                    parsed['fb_uid'],
                    parsed['fb_password'],
                    shopee_url,
                    region,
                    parsed.get('hotmail_email', ''),
                    parsed.get('hotmail_password', ''),
                    parsed.get('recovery_email', ''),
                    new_hotmail_pass,
                )
            except BrowserClosedError:
                raise
            except LoginFailedError as e:
                if is_browser_closed_exception(e):
                    raise BrowserClosedError(str(e)) from e
                logger.error(f"Dòng {row_index} ({profile_name}): Login tài khoản {region} lỗi - {e}")
                if "Mobile Phone Verification" in str(e) or "Lỗi đăng ký SP Mobile" in str(e):
                    shopee_err_msg = f"Lỗi đăng ký SP Mobile {region_code}"
                shopee_login_ok = False

            if not shopee_login_ok:
                check_browser_alive(driver)
                logger.error(f"Dòng {row_index} ({profile_name}): Login tài khoản {region} thất bại. Đánh dấu '{shopee_err_msg}'.")
                write_status_cell(sheet_url, sheet_name, row_index, status_col, shopee_err_msg, sa_file)
                return
            logger.info(f"Dòng {row_index} ({profile_name}): Login tài khoản {region} bằng Facebook thành công.")
            _mark_shopee_account_ok(sheet_url, sheet_name, row_index, region, profile_name, sa_file)

        # Bước 3: Login Hotmail / Thay mail khôi phục / Đổi pass Hotmail (3 tùy chọn độc lập)
        hot_ok = not want_login_hotmail
        recovery_email = parsed.get('recovery_email', '')
        if want_login_hotmail:
            check_browser_alive(driver)
            logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 3 - Login Hotmail")
            try:
                hot_ok = login_hotmail(
                    driver,
                    parsed['hotmail_email'],
                    parsed['hotmail_password'],
                    recovery_email,
                    new_hotmail_pass,
                    target_domain=rec_target_domain,
                )
            except BrowserClosedError:
                raise
            except Exception as e:
                if is_browser_closed_exception(e):
                    raise BrowserClosedError(str(e)) from e
                logger.error(f"Dòng {row_index} ({profile_name}): Login Hotmail lỗi - {e}")
                hot_ok = False

            if hot_ok:
                logger.info(f"Dòng {row_index} ({profile_name}): Login Hotmail thành công.")
            else:
                logger.error(f"Dòng {row_index} ({profile_name}): Login Hotmail thất bại.")

        if hot_ok and (want_change_recovery or want_change_pass):
            # 3a. Thay mail khôi phục về @<rec_target_domain> TRƯỚC (cùng trang account.live.com/proofs/Manage/additional)
            if want_change_recovery:
                check_browser_alive(driver)
                logger.info(
                    f"Dòng {row_index} ({profile_name}): Tiến hành kiểm tra / thay mail khôi phục Hotmail về @{rec_target_domain}..."
                )
                try:
                    rec_ok = replace_hotmail_recovery_email(
                        driver,
                        parsed['hotmail_email'],
                        recovery_email,
                        parsed.get('hotmail_password', ''),
                        new_hotmail_pass,
                        target_domain=rec_target_domain,
                    )
                except BrowserClosedError:
                    raise
                except Exception as e:
                    if is_browser_closed_exception(e):
                        raise BrowserClosedError(str(e)) from e
                    logger.error(f"Dòng {row_index} ({profile_name}): Thay mail khôi phục Hotmail lỗi - {e}")
                    rec_ok = False

                if rec_ok:
                    email_prefix = parsed['hotmail_email'].split('@')[0].strip().lower()
                    recovery_email = f"{email_prefix}@{rec_target_domain}"
                    logger.info(f"Dòng {row_index} ({profile_name}): Hoàn tất kiểm tra / thay mail khôi phục Hotmail ({recovery_email}).")
                else:
                    logger.error(f"Dòng {row_index} ({profile_name}): Thay mail khôi phục Hotmail thất bại.")

            # 3b. Đổi mật khẩu Hotmail SAU (bấm trực tiếp Change password ngay trên trang Security/Manage nếu đang mở sẵn)
            if want_change_pass:
                if not (new_hotmail_pass or "").strip():
                    logger.warning(
                        f"Dòng {row_index} ({profile_name}): Bỏ qua đổi mật khẩu Hotmail vì 'New Hotmail Password' đang để trắng."
                    )
                else:
                    check_browser_alive(driver)
                    logger.info(f"Dòng {row_index} ({profile_name}): Tiến hành đổi mật khẩu Hotmail...")
                    try:
                        pwd_ok = change_hotmail_password(
                            driver, parsed['hotmail_password'], new_hotmail_pass, parsed['hotmail_email'], recovery_email
                        )
                    except BrowserClosedError:
                        raise
                    except Exception as e:
                        if is_browser_closed_exception(e):
                            raise BrowserClosedError(str(e)) from e
                        logger.error(f"Dòng {row_index} ({profile_name}): Đổi mật khẩu Hotmail lỗi - {e}")
                        pwd_ok = False

                    if pwd_ok:
                        logger.info(f"Dòng {row_index} ({profile_name}): Đổi mật khẩu Hotmail thành công.")
                    else:
                        logger.error(f"Dòng {row_index} ({profile_name}): Đổi mật khẩu Hotmail thất bại.")

        # Bước 4: Thêm Email forwarding (@nguyenmaucole.io.vn hoặc @fviainboxes.com)
        sheet_fwd = (row.get('forward_email') or '').strip()
        fwd_email = sheet_fwd if '@' in sheet_fwd else ''
        if 4 in selected_steps:
            check_browser_alive(driver)
            if want_login_hotmail and not hot_ok:
                logger.warning(f"Dòng {row_index} ({profile_name}): Bỏ qua Bước 4 (Forwarding) vì Login Hotmail thất bại.")
            else:
                fwd_label = fwd_target_domain if '@' in fwd_target_domain else f"@{fwd_target_domain}"
                logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 4 - Thêm Email forwarding về {fwd_label}")
                try:
                    res_fwd = setup_hotmail_forwarding(
                        driver,
                        parsed['hotmail_email'],
                        recovery_email,
                        new_hotmail_pass,
                        parsed.get('hotmail_password', ''),
                        target_domain=fwd_target_domain,
                    )
                except BrowserClosedError:
                    raise
                except Exception as e:
                    if is_browser_closed_exception(e):
                        raise BrowserClosedError(str(e)) from e
                    logger.error(f"Dòng {row_index} ({profile_name}): Thêm forwarding mail lỗi - {e}")
                    res_fwd = ""

                if res_fwd:
                    fwd_str = (
                        res_fwd
                        if isinstance(res_fwd, str)
                        else (
                            fwd_target_domain
                            if '@' in fwd_target_domain
                            else f"{parsed['hotmail_email'].split('@')[0].strip().lower()}@{fwd_target_domain}"
                        )
                    )
                    fwd_email = fwd_str
                    col_h = getattr(config, 'COL_FORWARD_EMAIL', 'H')
                    if write_cell(sheet_url, sheet_name, row_index, col_h, fwd_str, sa_file):
                        logger.info(
                            f"Dòng {row_index} ({profile_name}): Thêm forwarding mail thành công ({fwd_str}) -> Đã ghi vào cột {col_h}."
                        )
                    else:
                        logger.error(
                            f"Dòng {row_index} ({profile_name}): Forwarding thành công nhưng KHÔNG ghi được cột {col_h} "
                            f"(kiểm tra quyền Editor của Service Account)."
                        )
                else:
                    logger.error(f"Dòng {row_index} ({profile_name}): Thêm forwarding mail thất bại.")

        # Bước 5: Reg aff Shopee theo thị trường chọn ở bước 2
        if 5 in selected_steps:
            check_browser_alive(driver)
            is_my_or_id = region in ("Shopee MY", "Shopee ID")
            is_vn_or_th = region in ("Shopee VN", "Shopee TH")
            skip_social_for_region = region in ("Shopee.PH", "Shopee VN", "Shopee TH")
            skip_note = (
                " [Chọn Shopee]" if is_my_or_id
                else (" [Chọn Shopee / Bỏ qua MXH]" if is_vn_or_th else (" [Bỏ qua thêm FB]" if skip_social_for_region else ""))
            )
            logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 5 - Reg Aff Shopee ({region}){skip_note}")
            aff_username, aff_id = "", ""
            shopee_err_msg = f"reg Shopee lỗi {region_code}"
            try:
                res = register_shopee_affiliate(
                    driver,
                    parsed['fb_uid'],
                    parsed['fb_password'],
                    region,
                    parsed.get('hotmail_email', ''),
                    fwd_target_domain,
                    skip_social_link=skip_social_for_region,
                    forward_email=fwd_email,
                )
                if isinstance(res, tuple):
                    aff_ok, aff_username, aff_id = res
                else:
                    aff_ok = bool(res)
            except BrowserClosedError:
                raise
            except LoginFailedError as e:
                if is_browser_closed_exception(e):
                    raise BrowserClosedError(str(e)) from e
                logger.error(f"Dòng {row_index} ({profile_name}): Reg Aff Shopee {region} lỗi - {e}")
                if "Mobile Phone Verification" in str(e) or "Lỗi đăng ký SP Mobile" in str(e):
                    shopee_err_msg = f"Lỗi đăng ký SP Mobile {region_code}"
                elif "Thiếu SĐT Affiliate" in str(e):
                    shopee_err_msg = f"Thiếu SĐT Aff {region_code}"
                aff_ok = False

            if not aff_ok:
                check_browser_alive(driver)
                logger.error(f"Dòng {row_index} ({profile_name}): Reg Aff Shopee {region} thất bại. Đánh dấu '{shopee_err_msg}'.")
                write_status_cell(sheet_url, sheet_name, row_index, status_col, shopee_err_msg, sa_file)
                if 6 in selected_steps and not shopee_err_msg.startswith("Lỗi đăng ký SP Mobile"):
                    logger.info(
                        f"Dòng {row_index} ({profile_name}): Bỏ qua ghi AFF -> Vẫn tiếp tục Bước 6 (Đổi Pass Shopee)."
                    )
                else:
                    return
            else:
                result_cols = getattr(config, 'SHOPEE_RESULT_COLS', {}).get(
                    region,
                    (getattr(config, 'COL_USERNAME', 'F'), getattr(config, 'COL_AFFILIATE_ID', 'G')),
                )
                col_u, col_a = result_cols
                if aff_username:
                    if write_cell(sheet_url, sheet_name, row_index, col_u, aff_username, sa_file):
                        logger.info(f"Dòng {row_index} ({profile_name}): Đã ghi Username {region} ('{aff_username}') vào cột {col_u}.")
                    else:
                        logger.error(
                            f"Dòng {row_index} ({profile_name}): KHÔNG ghi được Username {region} vào cột {col_u} "
                            f"(kiểm tra Service Account đã được chia sẻ quyền Editor chưa)."
                        )
                if aff_id:
                    if write_cell(sheet_url, sheet_name, row_index, col_a, aff_id, sa_file):
                        logger.info(f"Dòng {row_index} ({profile_name}): Đã ghi Affiliate ID {region} ('{aff_id}') vào cột {col_a}.")
                    else:
                        logger.error(
                            f"Dòng {row_index} ({profile_name}): KHÔNG ghi được Affiliate ID {region} vào cột {col_a} "
                            f"(kiểm tra Service Account đã được chia sẻ quyền Editor chưa)."
                        )
                if 2 not in selected_steps:
                    _mark_shopee_account_ok(sheet_url, sheet_name, row_index, region, profile_name, sa_file)

                logger.info(f"Dòng {row_index} ({profile_name}): Reg Aff Shopee {region} thành công.")

        # Bước 6: Đổi Pass Shopee
        if 6 in selected_steps:
            check_browser_alive(driver)
            logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 6 - Đổi Pass Shopee ({region})")
            # Form đổi pass dài -> thu nhỏ trang cho thấy hết (mặc định 80%).
            _set_zoom_percent(driver, int(getattr(config, "PASSWORD_STEP_ZOOM", 80) or 0))
            try:
                sp_pass_ok = change_shopee_password(
                    driver,
                    shopee_url,
                    new_shopee_pass,
                    parsed.get('hotmail_email', ''),
                    fwd_target_domain,
                    forward_email=fwd_email,
                )
            except BrowserClosedError:
                raise
            except Exception as e:
                if is_browser_closed_exception(e):
                    raise BrowserClosedError(str(e)) from e
                logger.error(f"Dòng {row_index} ({profile_name}): Đổi pass Shopee lỗi - {e}")
                sp_pass_ok = False

            _set_zoom_percent(driver, float(getattr(config, "PROFILE_ZOOM", 1.0) or 1.0) * 100.0, force_reset=True)

            if sp_pass_ok:
                click_chrome_save_password(driver, timeout=1.0)
                logger.info(f"Dòng {row_index} ({profile_name}): Đổi pass Shopee thành công.")
            else:
                logger.error(f"Dòng {row_index} ({profile_name}): Đổi pass Shopee thất bại.")

        # Bước 7: Check captcha trắng (ghi 'Captcha trắng' vào cột C nếu dính /verify/traffic/error - Page Unavailable)
        if 7 in selected_steps:
            check_browser_alive(driver)
            if white_captcha_marked:
                logger.info(
                    f"Dòng {row_index} ({profile_name}): Đã phát hiện & đánh dấu 'Captcha trắng' vào cột C ở bước trước."
                )
            else:
                logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 7 - Check captcha trắng ({region})")
                # Chạy riêng bước này -> tự đăng nhập bằng username cột F/I/L
                login_state = (
                    _login_for_white_captcha(driver, row, region, profile_name, row_index)
                    if only_white_captcha_clone else "skip"
                )
                col_c = getattr(config, "COL_WHITE_CAPTCHA", "C")
                if login_state == "bad_password":
                    # CHỈ ghi "sai mật khẩu" khi Shopee thật sự báo sai tài khoản/mật khẩu
                    try:
                        append_tag_cell(sheet_url, sheet_name, row_index, col_c,
                                        "sai mật khẩu", sa_file)
                        logger.error(
                            f"Dòng {row_index} ({profile_name}): Shopee báo SAI MẬT KHẨU "
                            f"-> đã ghi 'sai mật khẩu' vào cột {col_c}, bỏ qua check captcha trắng."
                        )
                    except Exception as exc:
                        logger.error(f"Dòng {row_index}: không ghi được 'sai mật khẩu' - {exc}")
                    return True
                if login_state == "blocked":
                    # Bị chặn / captcha trắng ngay lúc đăng nhập: KHÔNG phải sai mật khẩu
                    try:
                        append_tag_cell(sheet_url, sheet_name, row_index, col_c,
                                        "Captcha trắng", sa_file)
                        logger.warning(
                            f"Dòng {row_index} ({profile_name}): bị CHẶN/CAPTCHA TRẮNG khi đăng nhập "
                            f"-> đã ghi 'Captcha trắng' vào cột {col_c} (không ghi sai mật khẩu)."
                        )
                    except Exception as exc:
                        logger.error(f"Dòng {row_index}: không ghi được 'Captcha trắng' - {exc}")
                    white_captcha_marked = True
                    return True
                if check_shopee_white_captcha(driver, region):
                    _mark_white_captcha()
                else:
                    logger.info(f"Dòng {row_index} ({profile_name}): ✅ Không bị Captcha trắng ({region}).")

        return True

    except BrowserClosedError:
        logger.warning(
            f"🛑 Dòng {row_index} ({profile_name}): Trình duyệt đã bị đóng bởi người dùng -> Bỏ qua luồng này và mở luồng tiếp theo."
        )
        try:
            write_status_cell(sheet_url, sheet_name, row_index, status_col,
                              f"Đóng trình duyệt {region_code}", sa_file)
        except Exception:
            pass
    except Exception as e:
        if is_browser_closed_exception(e, driver):
            logger.warning(
                f"🛑 Dòng {row_index} ({profile_name}): Trình duyệt đã bị đóng bởi người dùng -> Bỏ qua luồng này và mở luồng tiếp theo."
            )
            try:
                write_status_cell(sheet_url, sheet_name, row_index, status_col,
                                  f"Đóng trình duyệt {region_code}", sa_file)
            except Exception:
                pass
        else:
            logger.error(f"Dòng {row_index} ({profile_name}): Lỗi không xác định trong quá trình chạy - {e}")
            try:
                write_status_cell(sheet_url, sheet_name, row_index, status_col,
                                  f"Lỗi không xác định {region_code}", sa_file)
            except Exception:
                pass
    finally:
        if driver:
            if not _HARD_STOP.is_set():
                try:
                    click_chrome_save_password(driver)
                except Exception:
                    pass
            try:
                _unregister_driver(driver)
            except Exception:
                pass
            try:
                if getattr(driver, "service", None) and getattr(driver.service, "process", None):
                    driver.service.process.kill()
            except Exception:
                pass
        if profile_id:
            logger.info(f"Dòng {row_index} ({profile_name}): Đóng profile.")
            try:
                stop_profile(profile_id)
            except Exception as e:
                logger.error(f"Dòng {row_index} ({profile_name}): Lỗi khi đóng profile - {e}")


def _process_single_row_gmail(row, gui_config, selected_steps, stop_flag, window_slot=None):
    """
    Luồng xử lý 1 dòng cho Tab 'Reg Gmail' (4 bước):
      1. Login Gmail - Thêm Forwarding mail về @nguyenmaucole.io.vn (hoặc @fviainboxes.com)
      2. Login Shopee bằng Gmail (PH / MY / ID)
      3. Reg AFF Shopee theo thị trường chọn ở bước 2 (bỏ qua Media Information)
      4. Change Pass Shopee
    """
    logger = get_logger()
    if stop_flag.is_set():
        return

    sheet_url = gui_config['GOOGLE_SHEET_URL']
    sheet_name = gui_config['SHEET_NAME']
    sa_file = gui_config['GOOGLE_SERVICE_ACCOUNT_FILE']
    new_shopee_pass = gui_config.get('NEW_SHOPEE_PASSWORD', getattr(config, 'NEW_SHOPEE_PASSWORD', ''))

    row_index = row['row_index']
    raw_data = row['raw_data']
    profile_name = row['profile_name']

    if not profile_name:
        logger.error(f"Dòng {row_index}: Thiếu tên profile Gemlogin (cột E). Bỏ qua dòng này.")
        return False

    logger.info(f"[Reg Gmail] Đang xử lý dòng {row_index} - Profile: {profile_name}")

    only_white_captcha_gmail = (list(selected_steps) == [5])
    try:
        parsed = parse_gmail_column_b(raw_data) if (raw_data or not only_white_captcha_gmail) else {}
        if not validate_gmail_parsed_data(parsed, selected_steps):
            logger.error(f"Dòng {row_index} ({profile_name}): Dữ liệu Gmail không hợp lệ. Bỏ qua dòng này.")
            return False
    except Exception as e:
        if only_white_captcha_gmail:
            parsed = {}
        else:
            logger.error(f"Dòng {row_index} ({profile_name}): Lỗi parse dữ liệu Gmail - {e}")
            return False

    if stop_flag.is_set() or _HARD_STOP.is_set():
        return True

    shopee_urls = getattr(config, 'SHOPEE_URLS', {})
    region = gui_config.get('SHOPEE_REGION', 'Shopee.PH')
    if region not in shopee_urls:
        region = 'Shopee.PH'
    region_code = _shopee_region_code(region)
    status_col = _shopee_status_col(region)
    shopee_url = shopee_urls.get(region, 'https://shopee.ph/buyer/login')

    if (
        only_white_captcha_gmail
        and get_browser_provider() == "aptmbrowser"
        and bool(gui_config.get('FAST_WHITE_CAPTCHA_HEADLESS', getattr(config, 'FAST_WHITE_CAPTCHA_HEADLESS', True)))
    ):
        return _process_white_captcha_fast_row(row, gui_config, region, stop_flag)

    driver = None
    profile_id = None
    step1_no_proxy = bool(
        gui_config.get('GMAIL_STEP1_NO_PROXY', getattr(config, 'GMAIL_STEP1_NO_PROXY', False))
    ) and (1 in selected_steps)
    manual_gmail_login = bool(
        gui_config.get('GMAIL_MANUAL_LOGIN', getattr(config, 'GMAIL_MANUAL_LOGIN', False))
    ) and (1 in selected_steps)
    manual_login_completed = False
    already_reopened_with_proxy = False

    gmail_email = parsed.get('gmail_email', '')
    gmail_password = parsed.get('gmail_password', '')
    recovery_email = parsed.get('recovery_email', '')
    twofa_secret = parsed.get('gmail_2fa_secret', '')

    try:
        profile_id = find_profile_by_name(profile_name)
    except Exception as e:
        logger.error(f"Dòng {row_index} ({profile_name}): Không tìm thấy profile - {e}")
        return False

    if manual_gmail_login:
        # Chế độ đăng nhập Gmail thủ công (mở trình duyệt thường, KHÔNG CDP / KHÔNG Selenium).
        # Xếp hàng lần lượt từng profile qua _MANUAL_GMAIL_LOCK để người dùng thao tác gọn gàng.
        manual_prompt_fn = gui_config.get('MANUAL_LOGIN_PROMPT')
        with _MANUAL_GMAIL_LOCK:
            if stop_flag.is_set() or _HARD_STOP.is_set():
                return True
            try:
                manual_info = start_profile_manual(
                    profile_id,
                    start_url=GOOGLE_LOGIN_URL,
                    skip_proxy=step1_no_proxy,
                )
            except Exception as e:
                logger.error(f"Dòng {row_index} ({profile_name}): Lỗi mở profile chế độ thủ công - {e}")
                return False

            manual_pid = manual_info.get("browser_pid")
            logger.info(
                f"👤 Dòng {row_index} ({profile_name}): Đang chờ bạn đăng nhập Gmail thủ công ({gmail_email})..."
            )
            if callable(manual_prompt_fn):
                manual_action = manual_prompt_fn(
                    row_index=row_index,
                    profile_name=profile_name,
                    gmail_email=gmail_email,
                    gmail_password=gmail_password,
                    recovery_email=recovery_email,
                    twofa_secret=twofa_secret,
                    browser_pid=manual_pid,
                    stop_flag=stop_flag,
                )
            else:
                wait_profile_closed(profile_id, pid=manual_pid, timeout=600.0)
                manual_action = "done"

            # Đóng trình duyệt thường lịch sự để Chrome lưu toàn bộ cookie Gmail xuống profile
            try:
                stop_profile(profile_id)
            except Exception:
                pass
            wait_profile_closed(profile_id, pid=manual_pid, timeout=8.0)

        if manual_action == "stop" or stop_flag.is_set() or _HARD_STOP.is_set():
            logger.info(f"Dòng {row_index} ({profile_name}): Đã dừng sau bước đăng nhập Gmail thủ công.")
            return True
        if manual_action == "skip":
            logger.info(f"⏭️ Dòng {row_index} ({profile_name}): Đã bỏ qua theo yêu cầu ở bước đăng nhập Gmail thủ công.")
            return True

        manual_login_completed = True
        need_fwd_after_manual = bool(getattr(config, "GMAIL_FORWARDING_ENABLED", True))
        post_step1_after_manual = [s for s in selected_steps if s in (2, 3, 4, 5)]

        # Sau khi đăng nhập email/pass thủ công: mở lại profile để tự bấm 'I understand'
        # (nếu Google còn dừng ở màn hình chào mừng/điều khoản) rồi chạy tiếp Forwarding / Shopee.
        next_skip_proxy = bool(step1_no_proxy and (need_fwd_after_manual or not post_step1_after_manual))
        already_reopened_with_proxy = not next_skip_proxy
        try:
            profile_info = start_profile(
                profile_id,
                window_slot=window_slot,
                total_windows=_WINDOW_COUNT,
                start_url=GMAIL_INBOX_URL,
                skip_proxy=next_skip_proxy,
            )
            profile_info["_region"] = region_code
            driver = connect_selenium(profile_info)
            _register_driver(driver, profile_id)
        except Exception as e:
            logger.error(f"Dòng {row_index} ({profile_name}): Lỗi mở lại profile sau khi đăng nhập thủ công - {e}")
            try:
                stop_profile(profile_id)
            except Exception:
                pass
            return False

        # Tự bấm 'I understand' nếu Google hiển thị màn hình điều khoản sau khi login email/pass thủ công
        try:
            accepted_ok = accept_google_i_understand_if_present(driver, gmail_email=gmail_email)
            if not accepted_ok:
                logger.warning(
                    f"Dòng {row_index} ({profile_name}): Chưa xác nhận vào được hộp thư Gmail sau bước kiểm tra 'I understand' -> tiếp tục luồng hiện tại."
                )
        except Exception as e:
            if is_browser_closed_exception(e):
                logger.warning(
                    f"🛑 Dòng {row_index} ({profile_name}): Trình duyệt đã bị đóng trong lúc tự bấm 'I understand'."
                )
                try:
                    _unregister_driver(driver)
                except Exception:
                    pass
                try:
                    stop_profile(profile_id)
                except Exception:
                    pass
                return True
            logger.warning(f"Dòng {row_index} ({profile_name}): Lỗi khi tự bấm 'I understand' - {e}")

        if not need_fwd_after_manual and not post_step1_after_manual:
            logger.info(
                f"✅ Dòng {row_index} ({profile_name}): Đã lưu phiên đăng nhập Gmail thủ công (và kiểm tra 'I understand') vào profile!"
            )
            try:
                _unregister_driver(driver)
            except Exception:
                pass
            try:
                if getattr(driver, "service", None) and getattr(driver.service, "process", None):
                    driver.service.process.kill()
            except Exception:
                pass
            try:
                stop_profile(profile_id)
            except Exception:
                pass
            return True
    else:
        initial_url = _initial_profile_start_url(region, "gmail", selected_steps)
        try:
            profile_info = start_profile(
                profile_id,
                window_slot=window_slot,
                total_windows=_WINDOW_COUNT,
                start_url=initial_url,
                skip_proxy=step1_no_proxy,
            )
            profile_info["_region"] = region_code
            driver = connect_selenium(profile_info)   # rect theo slot do start_profile tính
            _register_driver(driver, profile_id)
        except Exception as e:
            logger.error(f"Dòng {row_index} ({profile_name}): Lỗi mở profile - {e}")
            if profile_id:
                try:
                    stop_profile(profile_id)
                except Exception:
                    pass
            return False

    white_captcha_marked = False

    def _mark_white_captcha():
        nonlocal white_captcha_marked
        if white_captcha_marked:
            return
        white_captcha_marked = True
        col_c = getattr(config, 'COL_WHITE_CAPTCHA', 'C')
        if append_tag_cell(sheet_url, sheet_name, row_index, col_c, 'Captcha trắng', sa_file):
            logger.warning(
                f"Dòng {row_index} ({profile_name}): ⚠️ Phát hiện Captcha trắng Shopee -> Đã đánh dấu 'Captcha trắng' vào cột {col_c}."
            )
        else:
            logger.error(
                f"Dòng {row_index} ({profile_name}): Phát hiện Captcha trắng nhưng KHÔNG ghi được vào cột {col_c}."
            )

    try:
        try:
            driver._on_white_captcha = _mark_white_captcha
        except Exception:
            pass
        fwd_target_domain = (
            gui_config.get('GMAIL_FORWARDING_DOMAIN') or 'nguyenmaucole.io.vn'
        ).strip().lstrip('@').lower()

        gmail_email = parsed.get('gmail_email', '')
        gmail_password = parsed.get('gmail_password', '')
        recovery_email = parsed.get('recovery_email', '')
        twofa_secret = parsed.get('gmail_2fa_secret', '')
        hupsms_enabled = bool(gui_config.get('HUPSMS_ENABLED', getattr(config, 'HUPSMS_ENABLED', False)))
        hupsms_api_key = (
            str(gui_config.get('HUPSMS_API_KEY') or getattr(config, 'HUPSMS_API_KEY', '') or '').strip()
            if hupsms_enabled
            else ''
        )
        try:
            hupsms_service_id = int(
                str(
                    gui_config.get('HUPSMS_SERVICE_ID')
                    if gui_config.get('HUPSMS_SERVICE_ID') not in (None, '')
                    else getattr(config, 'HUPSMS_SERVICE_ID', 0)
                ).strip()
                or 0
            )
        except ValueError:
            hupsms_service_id = 0

        sheet_fwd_email = (row.get('forward_email') or '').strip()
        fwd_email = sheet_fwd_email if '@' in sheet_fwd_email else ''

        # Bước 1: Login Gmail + Thêm Forwarding mail về @nguyenmaucole.io.vn / @fviainboxes.com / admin@nguyenmaucole.io.vn
        if 1 in selected_steps:
            check_browser_alive(driver)
            fwd_label = fwd_target_domain if '@' in fwd_target_domain else f"@{fwd_target_domain}"
            logger.info(
                f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 1 - Login Gmail & Thêm Forwarding về {fwd_label}"
            )

            def _save_verified_gmail_phone(phone_num: str):
                col_c = getattr(config, 'COL_GMAIL_VERIFY_PHONE', 'C')
                ok_phone = append_tag_cell(
                    sheet_url, sheet_name, row_index, col_c, phone_num, sa_file, raw=True
                )
                if ok_phone:
                    logger.info(
                        f"Dòng {row_index} ({profile_name}): Đã lưu SĐT verify Gmail '{phone_num}' vào cột {col_c}."
                    )

            if manual_login_completed:
                logger.info(
                    f"Dòng {row_index} ({profile_name}): ✅ Đã đăng nhập Gmail thủ công xong -> sử dụng phiên đã lưu trong profile."
                )
                gm_ok = True
            else:
                try:
                    gm_ok = login_gmail(
                        driver,
                        gmail_email,
                        gmail_password,
                        recovery_email,
                        twofa_secret,
                        hupsms_api_key=hupsms_api_key,
                        hupsms_service_id=hupsms_service_id,
                        on_phone_verified=_save_verified_gmail_phone,
                        hupsms_enabled=hupsms_enabled,
                    )
                except BrowserClosedError:
                    raise
                except LoginFailedError as e:
                    if is_browser_closed_exception(e):
                        raise BrowserClosedError(str(e)) from e
                    logger.error(f"Dòng {row_index} ({profile_name}): Login Gmail lỗi - {e}")
                    gm_ok = False

            if not gm_ok:
                check_browser_alive(driver)
                logger.error(f"Dòng {row_index} ({profile_name}): Login Gmail thất bại. Đánh dấu 'Gmail die'.")
                write_status_cell(sheet_url, sheet_name, row_index, status_col, 'Gmail die', sa_file)
                return

            if not bool(getattr(config, "GMAIL_FORWARDING_ENABLED", True)):
                # FWMail tắt: bỏ hẳn bước cài forwarding để tiết kiệm thời gian.
                # Các bước sau đọc OTP/link ngay trong hộp thư Gmail của tài khoản.
                logger.info(
                    f"Dòng {row_index} ({profile_name}): Login Gmail thành công, FWMail TẮT "
                    f"-> bỏ qua cài forwarding, dùng OTP/link trực tiếp từ Gmail."
                )
                fwd_email = ""
            else:
                logger.info(f"Dòng {row_index} ({profile_name}): Login Gmail thành công -> Cài đặt Forwarding về {fwd_label}...")

                            # Forwarding là ĐIỀU KIỆN BẮT BUỘC trước khi chạy các bước sau.
                # Lý do: mọi bước sau (OTP, link xác nhận, đổi pass) đều đọc thư; tên miền email
                # nguồn có thể chết bất cứ lúc nào nên phải có bản sao chuyển tiếp ở tên miền khác.
                # Vì vậy thử nhiều lần (lỗi UI Gmail thường chỉ tạm thời) rồi mới kết luận thất bại.
                try:
                    fwd_retries = max(1, int(getattr(config, "GMAIL_FORWARDING_RETRIES", 3) or 3))
                except (TypeError, ValueError):
                    fwd_retries = 3

                detected_fwd = ""
                for fwd_attempt in range(1, fwd_retries + 1):
                    try:
                        detected_fwd = setup_gmail_forwarding(
                            driver,
                            gmail_email,
                            gmail_password,
                            target_domain=fwd_target_domain,
                            recovery_email=recovery_email,
                            twofa_secret=twofa_secret,
                            hupsms_api_key=hupsms_api_key,
                            hupsms_service_id=hupsms_service_id,
                            on_phone_verified=_save_verified_gmail_phone,
                            hupsms_enabled=hupsms_enabled,
                        )
                    except BrowserClosedError:
                        raise
                    except Exception as e:
                        if is_browser_closed_exception(e):
                            raise BrowserClosedError(str(e)) from e
                        logger.error(
                            f"Dòng {row_index} ({profile_name}): Cài đặt Gmail Forwarding lỗi "
                            f"(lần {fwd_attempt}/{fwd_retries}) - {e}"
                        )
                        detected_fwd = ""

                    if detected_fwd:
                        break
                    if fwd_attempt < fwd_retries:
                        logger.warning(
                            f"Dòng {row_index} ({profile_name}): Forwarding chưa xong "
                            f"(lần {fwd_attempt}/{fwd_retries}) -> thử lại sau 5s..."
                        )
                        check_browser_alive(driver)
                        time.sleep(5)

                if detected_fwd:
                    fwd_email = detected_fwd.strip()
                    col_h = getattr(config, 'COL_FORWARD_EMAIL', 'H')
                    if write_cell(sheet_url, sheet_name, row_index, col_h, fwd_email, sa_file):
                        logger.info(
                            f"Dòng {row_index} ({profile_name}): ✅ CỔNG FORWARDING ĐẠT ({fwd_email}) -> "
                            f"đã ghi cột {col_h}, được phép chạy các bước tiếp theo."
                        )
                    else:
                        logger.error(
                            f"Dòng {row_index} ({profile_name}): Forwarding thành công nhưng KHÔNG ghi được cột {col_h} "
                            f"(kiểm tra quyền Editor của Service Account)."
                        )
                else:
                    check_browser_alive(driver)
                    # Forwarding hỏng (vd Google trả "Lỗi tạm thời (400)" cho link vf-) thì
                    # KHÔNG bỏ dòng: chuyển sang đọc OTP/link trực tiếp trong hộp thư Gmail.
                    logger.warning(
                        f"Dòng {row_index} ({profile_name}): Cài đặt Gmail Forwarding thất bại "
                        f"-> chuyển sang đọc OTP/link TRỰC TIẾP từ Gmail cho dòng này "
                        f"(không dừng dòng)."
                    )
                    try:
                        driver._dsh_fwd_enabled = False
                    except Exception:
                        pass
                    fwd_email = ""

            # Nếu Bước 1 chạy chế độ "Không fake proxy" và còn các bước sau (2/3/4/5):
            # đóng phiên không-proxy để Chrome lưu cookie Gmail xuống đĩa rồi mở lại profile CÓ proxy.
            post_step1_steps = [s for s in selected_steps if s in (2, 3, 4, 5)]
            if step1_no_proxy and post_step1_steps and not already_reopened_with_proxy:
                fwd_disabled_for_row = (getattr(driver, "_dsh_fwd_enabled", True) is False)
                logger.info(
                    f"Dòng {row_index} ({profile_name}): ✅ Xong Bước 1 (không fake proxy) -> "
                    f"Đóng trình duyệt và mở lại CÓ PROXY cho các bước tiếp theo {post_step1_steps}..."
                )
                try:
                    click_chrome_save_password(driver, timeout=0.5)
                except Exception:
                    pass
                try:
                    _unregister_driver(driver)
                except Exception:
                    pass
                try:
                    if getattr(driver, "service", None) and getattr(driver.service, "process", None):
                        driver.service.process.kill()
                except Exception:
                    pass
                driver = None
                try:
                    stop_profile(profile_id)
                except Exception as stop_exc:
                    logger.warning(f"Dòng {row_index} ({profile_name}): Lỗi đóng profile trước khi bật lại proxy - {stop_exc}")
                time.sleep(2.0)

                if stop_flag.is_set() or _HARD_STOP.is_set():
                    return True

                next_start_url = _initial_profile_start_url(region, "gmail", post_step1_steps)
                profile_info = start_profile(
                    profile_id,
                    window_slot=window_slot,
                    total_windows=_WINDOW_COUNT,
                    start_url=next_start_url,
                    skip_proxy=False,
                )
                profile_info["_region"] = region_code
                driver = connect_selenium(profile_info)
                _register_driver(driver, profile_id)
                try:
                    driver._on_white_captcha = _mark_white_captcha
                    if fwd_disabled_for_row:
                        driver._dsh_fwd_enabled = False
                except Exception:
                    pass
                logger.info(
                    f"Dòng {row_index} ({profile_name}): 🌐 Đã mở lại profile CÓ PROXY -> tiếp tục các bước sau."
                )
        elif fwd_email:
            logger.info(f"Dòng {row_index} ({profile_name}): Dùng email Forwarding sẵn ở Cột H: {fwd_email}")

        # Cổng chặn bổ sung: nếu KHÔNG chạy bước 1 (không login Gmail/cài forwarding) mà vẫn bật
        # cổng bắt buộc, thì phải có sẵn địa chỉ forwarding ở cột H — nếu không, các bước sau
        # (đọc OTP/link) sẽ chết giữa đường khi tên miền nguồn không truy cập được.
        needs_mail = any(step in selected_steps for step in (3, 4))
        if (bool(getattr(config, "GMAIL_FORWARDING_REQUIRED", True))
                and bool(getattr(config, "GMAIL_FORWARDING_ENABLED", True))
                and 1 not in selected_steps and needs_mail and not fwd_email):
            check_browser_alive(driver)
            logger.error(
                f"Dòng {row_index} ({profile_name}): Thiếu email Forwarding (cột "
                f"{getattr(config, 'COL_FORWARD_EMAIL', 'H')}) trong khi bước 1 không được chọn "
                f"-> Dừng, không chạy tiếp vì không có nguồn đọc OTP/link dự phòng."
            )
            write_status_cell(sheet_url, sheet_name, row_index, status_col, 'Thiếu Forwarding', sa_file)
            return

        # Bước 2: Login Shopee bằng Gmail (PH / MY / ID)
        if 2 in selected_steps:
            check_browser_alive(driver)
            blocked_reason = ""
            try:
                blocked_reason = check_shopee_access(driver, shopee_url)
            except Exception as exc:
                logger.debug(f"Kiểm tra chặn Shopee lỗi: {exc}")
            if blocked_reason:
                logger.error(
                    f"Dòng {row_index} ({profile_name}): Shopee đang CHẶN ({blocked_reason}) — "
                    f"không có ô nhập nào để thao tác. Dừng dòng, không đốt thêm lượt."
                )
                write_status_cell(sheet_url, sheet_name, row_index, status_col,
                           f"Shopee chặn IP {region_code}", sa_file)
                return
            logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 2 - Login {region} bằng Gmail")
            shopee_err_msg = f"reg Shopee lỗi {region_code}"
            try:
                shopee_login_ok = login_shopee_account_via_google(
                    driver,
                    gmail_email,
                    gmail_password,
                    shopee_url,
                    region,
                    recovery_email,
                    twofa_secret,
                )
            except BrowserClosedError:
                raise
            except LoginFailedError as e:
                if is_browser_closed_exception(e):
                    raise BrowserClosedError(str(e)) from e
                logger.error(f"Dòng {row_index} ({profile_name}): Login {region} bằng Gmail lỗi - {e}")
                if "Mobile Phone Verification" in str(e) or "Lỗi đăng ký SP Mobile" in str(e):
                    shopee_err_msg = f"Lỗi đăng ký SP Mobile {region_code}"
                shopee_login_ok = False

            if not shopee_login_ok:
                check_browser_alive(driver)
                logger.error(f"Dòng {row_index} ({profile_name}): Login {region} bằng Gmail thất bại. Đánh dấu '{shopee_err_msg}'.")
                write_status_cell(sheet_url, sheet_name, row_index, status_col, shopee_err_msg, sa_file)
                return
            logger.info(f"Dòng {row_index} ({profile_name}): Login {region} bằng Gmail thành công.")
            _mark_shopee_account_ok(sheet_url, sheet_name, row_index, region, profile_name, sa_file)

        # Bước 3: Reg AFF Shopee theo thị trường chọn ở bước 2 (Shopee MY/ID chọn Shopee; Shopee.PH bỏ qua MXH; Shopee VN/TH tự chọn Shopee hoặc bỏ qua MXH)
        if 3 in selected_steps:
            check_browser_alive(driver)
            is_my_or_id = region in ("Shopee MY", "Shopee ID")
            is_vn_or_th = region in ("Shopee VN", "Shopee TH")
            skip_social_for_gmail = not is_my_or_id
            step3_note = (
                "[Chọn Shopee]" if is_my_or_id
                else ("[Chọn Shopee / Bỏ qua MXH]" if is_vn_or_th else "[Bỏ qua MXH]")
            )
            logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 3 - Reg AFF Shopee ({region}) {step3_note}")
            aff_username, aff_id = "", ""
            shopee_err_msg = f"reg Shopee lỗi {region_code}"
            try:
                res = register_shopee_affiliate(
                    driver,
                    "",
                    "",
                    region,
                    gmail_email,
                    fwd_target_domain,
                    skip_social_link=skip_social_for_gmail,
                    login_method="google",
                    gmail_password=gmail_password,
                    recovery_email=recovery_email,
                    twofa_secret=twofa_secret,
                    forward_email=fwd_email,
                )
                if isinstance(res, tuple):
                    aff_ok, aff_username, aff_id = res
                else:
                    aff_ok = bool(res)
            except BrowserClosedError:
                raise
            except LoginFailedError as e:
                if is_browser_closed_exception(e):
                    raise BrowserClosedError(str(e)) from e
                logger.error(f"Dòng {row_index} ({profile_name}): Reg AFF Shopee {region} lỗi - {e}")
                if "Mobile Phone Verification" in str(e) or "Lỗi đăng ký SP Mobile" in str(e):
                    shopee_err_msg = f"Lỗi đăng ký SP Mobile {region_code}"
                elif "Thiếu SĐT Affiliate" in str(e):
                    shopee_err_msg = f"Thiếu SĐT Aff {region_code}"
                aff_ok = False

            if not aff_ok:
                check_browser_alive(driver)
                logger.error(f"Dòng {row_index} ({profile_name}): Reg AFF Shopee {region} thất bại. Đánh dấu '{shopee_err_msg}'.")
                write_status_cell(sheet_url, sheet_name, row_index, status_col, shopee_err_msg, sa_file)
                if 4 in selected_steps and not shopee_err_msg.startswith("Lỗi đăng ký SP Mobile"):
                    logger.info(
                        f"Dòng {row_index} ({profile_name}): Reg AFF thất bại -> Vẫn tiếp tục Bước 4 (Đổi Pass Shopee)."
                    )
                else:
                    return
            else:
                result_cols = getattr(config, 'SHOPEE_RESULT_COLS', {}).get(
                    region,
                    (getattr(config, 'COL_USERNAME', 'F'), getattr(config, 'COL_AFFILIATE_ID', 'G')),
                )
                col_u, col_a = result_cols
                if aff_username:
                    if write_cell(sheet_url, sheet_name, row_index, col_u, aff_username, sa_file):
                        logger.info(f"Dòng {row_index} ({profile_name}): Đã ghi Username {region} ('{aff_username}') vào cột {col_u}.")
                    else:
                        logger.error(
                            f"Dòng {row_index} ({profile_name}): KHÔNG ghi được Username {region} vào cột {col_u} "
                            f"(kiểm tra Service Account đã được chia sẻ quyền Editor chưa)."
                        )
                if aff_id:
                    if write_cell(sheet_url, sheet_name, row_index, col_a, aff_id, sa_file):
                        logger.info(f"Dòng {row_index} ({profile_name}): Đã ghi Affiliate ID {region} ('{aff_id}') vào cột {col_a}.")
                    else:
                        logger.error(
                            f"Dòng {row_index} ({profile_name}): KHÔNG ghi được Affiliate ID {region} vào cột {col_a} "
                            f"(kiểm tra Service Account đã được chia sẻ quyền Editor chưa)."
                        )
                if 2 not in selected_steps:
                    _mark_shopee_account_ok(sheet_url, sheet_name, row_index, region, profile_name, sa_file)

                logger.info(f"Dòng {row_index} ({profile_name}): Reg AFF Shopee {region} thành công.")

        # Bước 4: Change Pass Shopee
        if 4 in selected_steps:
            check_browser_alive(driver)
            logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 4 - Đổi Pass Shopee ({region})")
            # Form đổi pass dài -> thu nhỏ trang cho thấy hết (mặc định 80%).
            _set_zoom_percent(driver, int(getattr(config, "PASSWORD_STEP_ZOOM", 80) or 0))
            try:
                sp_pass_ok = change_shopee_password(
                    driver,
                    shopee_url,
                    new_shopee_pass,
                    gmail_email,
                    fwd_target_domain,
                    forward_email=fwd_email,
                )
            except BrowserClosedError:
                raise
            except Exception as e:
                if is_browser_closed_exception(e):
                    raise BrowserClosedError(str(e)) from e
                logger.error(f"Dòng {row_index} ({profile_name}): Đổi pass Shopee lỗi - {e}")
                sp_pass_ok = False

            _set_zoom_percent(driver, float(getattr(config, "PROFILE_ZOOM", 1.0) or 1.0) * 100.0, force_reset=True)

            if sp_pass_ok:
                click_chrome_save_password(driver, timeout=1.0)
                logger.info(f"Dòng {row_index} ({profile_name}): Đổi pass Shopee thành công.")
            else:
                logger.error(f"Dòng {row_index} ({profile_name}): Đổi pass Shopee thất bại.")

        # Bước 5: Check captcha trắng (ghi 'Captcha trắng' vào cột C nếu dính /verify/traffic/error - Page Unavailable)
        if 5 in selected_steps:
            check_browser_alive(driver)
            if white_captcha_marked:
                logger.info(
                    f"Dòng {row_index} ({profile_name}): Đã phát hiện & đánh dấu 'Captcha trắng' vào cột C ở bước trước."
                )
            else:
                logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 5 - Check captcha trắng ({region})")
                # Chạy riêng bước này (không qua Bước 2) -> tự đăng nhập bằng username cột F/I/L
                login_state = (
                    _login_for_white_captcha(driver, row, region, profile_name, row_index)
                    if only_white_captcha_gmail else "skip"
                )
                col_c = getattr(config, "COL_WHITE_CAPTCHA", "C")
                if login_state == "bad_password":
                    # CHỈ ghi "sai mật khẩu" khi Shopee thật sự báo sai tài khoản/mật khẩu
                    try:
                        append_tag_cell(sheet_url, sheet_name, row_index, col_c,
                                        "sai mật khẩu", sa_file)
                        logger.error(
                            f"Dòng {row_index} ({profile_name}): Shopee báo SAI MẬT KHẨU "
                            f"-> đã ghi 'sai mật khẩu' vào cột {col_c}, bỏ qua check captcha trắng."
                        )
                    except Exception as exc:
                        logger.error(f"Dòng {row_index}: không ghi được 'sai mật khẩu' - {exc}")
                    return True
                if login_state == "blocked":
                    # Bị chặn / captcha trắng ngay lúc đăng nhập: KHÔNG phải sai mật khẩu
                    try:
                        append_tag_cell(sheet_url, sheet_name, row_index, col_c,
                                        "Captcha trắng", sa_file)
                        logger.warning(
                            f"Dòng {row_index} ({profile_name}): bị CHẶN/CAPTCHA TRẮNG khi đăng nhập "
                            f"-> đã ghi 'Captcha trắng' vào cột {col_c} (không ghi sai mật khẩu)."
                        )
                    except Exception as exc:
                        logger.error(f"Dòng {row_index}: không ghi được 'Captcha trắng' - {exc}")
                    white_captcha_marked = True
                    return True
                if check_shopee_white_captcha(driver, region):
                    _mark_white_captcha()
                else:
                    logger.info(f"Dòng {row_index} ({profile_name}): ✅ Không bị Captcha trắng ({region}).")

        return True

    except BrowserClosedError:
        logger.warning(
            f"🛑 Dòng {row_index} ({profile_name}): Trình duyệt đã bị đóng bởi người dùng -> Bỏ qua luồng này và mở luồng tiếp theo."
        )
        try:
            write_status_cell(sheet_url, sheet_name, row_index, status_col,
                              f"Đóng trình duyệt {region_code}", sa_file)
        except Exception:
            pass
    except Exception as e:
        if is_browser_closed_exception(e, driver):
            logger.warning(
                f"🛑 Dòng {row_index} ({profile_name}): Trình duyệt đã bị đóng bởi người dùng -> Bỏ qua luồng này và mở luồng tiếp theo."
            )
            try:
                write_status_cell(sheet_url, sheet_name, row_index, status_col,
                                  f"Đóng trình duyệt {region_code}", sa_file)
            except Exception:
                pass
        else:
            logger.error(f"Dòng {row_index} ({profile_name}): Lỗi không xác định trong quá trình chạy - {e}")
            try:
                write_status_cell(sheet_url, sheet_name, row_index, status_col,
                                  f"Lỗi không xác định {region_code}", sa_file)
            except Exception:
                pass
    finally:
        if driver:
            if not _HARD_STOP.is_set():
                try:
                    click_chrome_save_password(driver)
                except Exception:
                    pass
            try:
                _unregister_driver(driver)
            except Exception:
                pass
            try:
                if getattr(driver, "service", None) and getattr(driver.service, "process", None):
                    driver.service.process.kill()
            except Exception:
                pass
        if profile_id:
            logger.info(f"Dòng {row_index} ({profile_name}): Đóng profile.")
            try:
                stop_profile(profile_id)
            except Exception as e:
                logger.error(f"Dòng {row_index} ({profile_name}): Lỗi khi đóng profile - {e}")


def _generate_fone_email(profile_name: str, row_index: int, region_code: str, email_domain: str) -> str:
    """Tạo địa chỉ email tự động nhận OTP/link cho Tab Reg Fone (VD: ph812a3f9@nguyenmaucole.io.vn)."""
    dom = (email_domain or "nguyenmaucole.io.vn").strip().lstrip("@").lower()
    if "@" in dom:
        return dom
    clean_prof = re.sub(r"[^a-z0-9]", "", (profile_name or "").lower())[:14]
    if not clean_prof:
        clean_prof = f"sp{(region_code or 'ph').lower()}{row_index}"
    suffix = "".join(random.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=5))
    return f"{clean_prof}{suffix}@{dom}"


def _process_single_row_fone(row, gui_config, selected_steps, stop_flag, window_slot=None):
    """
    Luồng xử lý 1 dòng cho Tab 'Reg Fone' (4 bước theo đúng thứ tự):
      1. Reg Shopee theo thị trường (thuê SĐT theo quốc gia PH/MY/ID/VN từ https://otpgmail.net/)
      2. Reg AFF Shopee theo thị trường bước 1
      3. Thêm Email cho tài khoản Shopee (ghi email vào cột H)
      4. Đổi Pass Shopee
    """
    logger = get_logger()
    if stop_flag.is_set() or _HARD_STOP.is_set():
        return True

    sheet_url = gui_config['GOOGLE_SHEET_URL']
    sheet_name = gui_config['SHEET_NAME']
    sa_file = gui_config['GOOGLE_SERVICE_ACCOUNT_FILE']
    new_shopee_pass = (gui_config.get('NEW_SHOPEE_PASSWORD') or getattr(config, 'NEW_SHOPEE_PASSWORD', 'Khoa01@c')).strip()

    row_index = row['row_index']
    profile_name = row['profile_name']
    if not profile_name:
        logger.error(f"Dòng {row_index}: Thiếu tên profile (cột E). Bỏ qua dòng này.")
        return False

    shopee_urls = getattr(config, 'SHOPEE_URLS', {})
    region = gui_config.get('SHOPEE_REGION', 'Shopee.PH')
    if region not in shopee_urls:
        region = 'Shopee.PH'
    region_code = _shopee_region_code(region)
    status_col = _shopee_status_col(region)
    shopee_url = shopee_urls.get(region, 'https://shopee.ph/buyer/login')

    email_domain = (gui_config.get('FONE_EMAIL_DOMAIN') or 'nguyenmaucole.io.vn').strip().lstrip('@').lower()
    otpgmail_api_key = (
        gui_config.get('OTPGMAIL_API_KEY') or getattr(config, 'OTPGMAIL_API_KEY', '') or ''
    ).strip()
    try:
        otpgmail_max_price = max(0, int(gui_config.get('OTPGMAIL_MAX_PRICE_VND', getattr(config, 'OTPGMAIL_MAX_PRICE_VND', 0)) or 0))
    except (TypeError, ValueError):
        otpgmail_max_price = 0
    otpgmail_service = (
        gui_config.get('OTPGMAIL_SHOPEE_SERVICE') or getattr(config, 'OTPGMAIL_SHOPEE_SERVICE', '') or ''
    ).strip()

    if 1 in selected_steps and not otpgmail_api_key:
        logger.error(f"Dòng {row_index} ({profile_name}): Chưa nhập OTPGmail API Key -> không thể thuê SĐT.")
        write_status_cell(sheet_url, sheet_name, row_index, status_col, f"Thiếu API Key OTPGmail {region_code}", sa_file)
        return False

    logger.info(f"[Reg Fone] Đang xử lý dòng {row_index} - Profile: {profile_name} ({region})")

    driver = None
    profile_id = None
    otpgmail_client = OtpGmailPhoneClient(api_key=otpgmail_api_key) if otpgmail_api_key else None
    phone_order_info = {}
    stop_check_fn = lambda: stop_flag.is_set() or _HARD_STOP.is_set()

    initial_url = _initial_profile_start_url(region, "fone", selected_steps)
    try:
        profile_id = find_profile_by_name(profile_name)
        profile_info = start_profile(
            profile_id,
            window_slot=window_slot,
            total_windows=_WINDOW_COUNT,
            start_url=initial_url,
        )
        profile_info["_region"] = region_code
        driver = connect_selenium(profile_info)
        _register_driver(driver, profile_id)
    except Exception as e:
        logger.error(f"Dòng {row_index} ({profile_name}): Lỗi mở profile - {e}")
        if profile_id:
            try:
                stop_profile(profile_id)
            except Exception:
                pass
        return False

    white_captcha_marked = False

    def _mark_white_captcha():
        nonlocal white_captcha_marked
        if white_captcha_marked:
            return
        white_captcha_marked = True
        col_c = getattr(config, 'COL_WHITE_CAPTCHA', 'C')
        if append_tag_cell(sheet_url, sheet_name, row_index, col_c, 'Captcha trắng', sa_file):
            logger.warning(
                f"Dòng {row_index} ({profile_name}): ⚠️ Phát hiện Captcha trắng Shopee -> Đã đánh dấu 'Captcha trắng' vào cột {col_c}."
            )

    try:
        try:
            driver._on_white_captcha = _mark_white_captcha
        except Exception:
            pass

        # Xác định email mục tiêu cho B2/B3/B4: ưu tiên email đã có ở Cột H, nếu chưa có thì sinh mới theo domain đã chọn
        existing_col_h = (row.get('forward_email') or '').strip().lower()
        target_email = (
            existing_col_h
            if (existing_col_h and "@" in existing_col_h)
            else _generate_fone_email(profile_name, row_index, region_code, email_domain)
        )
        logger.info(f"Dòng {row_index} ({profile_name}): Email sử dụng cho B2/B3/B4: {target_email}")

        # ----------------------------------------------------------
        # BƯỚC 1: Reg Shopee theo thị trường (thuê SĐT từ otpgmail.net)
        # ----------------------------------------------------------
        if 1 in selected_steps:
            check_browser_alive(driver)
            blocked_reason = check_shopee_access(driver, region)
            if blocked_reason:
                logger.error(
                    f"Dòng {row_index} ({profile_name}): Shopee đang CHẶN ({blocked_reason}) -> dừng dòng, không đốt tiền thuê SĐT."
                )
                write_status_cell(sheet_url, sheet_name, row_index, status_col, f"Shopee chặn IP {region_code}", sa_file)
                return False

            logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 1 - Reg {region} bằng SĐT (otpgmail.net)")
            try:
                reg_ok, order_info = register_shopee_by_phone(
                    driver,
                    region,
                    otpgmail_client,
                    new_shopee_password=new_shopee_pass,
                    service_code=otpgmail_service,
                    max_price_vnd=otpgmail_max_price,
                    sms_timeout=int(getattr(config, "OTPGMAIL_SMS_TIMEOUT", 180) or 180),
                    max_number_attempts=int(getattr(config, "OTPGMAIL_MAX_RETRIES", 2) or 2),
                    stop_check=stop_check_fn,
                )
                if isinstance(order_info, dict):
                    phone_order_info.update(order_info)
            except BrowserClosedError:
                raise
            except OtpGmailInsufficientBalanceError as exc:
                logger.error(f"Dòng {row_index} ({profile_name}): Tài khoản otpgmail.net HẾT TIỀN - {exc}")
                write_status_cell(sheet_url, sheet_name, row_index, status_col, f"Hết tiền OTPGmail {region_code}", sa_file)
                return False
            except OtpGmailPriceChangedError as exc:
                logger.error(f"Dòng {row_index} ({profile_name}): Giá số vượt giới hạn - {exc}")
                write_status_cell(sheet_url, sheet_name, row_index, status_col, f"Giá số cao {region_code}", sa_file)
                return False
            except OtpGmailOutOfStockError as exc:
                logger.error(f"Dòng {row_index} ({profile_name}): Hết số {region} trên otpgmail.net - {exc}")
                write_status_cell(sheet_url, sheet_name, row_index, status_col, f"Hết số OTPGmail {region_code}", sa_file)
                return False
            except OtpGmailPhoneError as exc:
                logger.error(f"Dòng {row_index} ({profile_name}): Lỗi API otpgmail.net - {exc}")
                write_status_cell(sheet_url, sheet_name, row_index, status_col, f"Lỗi OTPGmail {region_code}", sa_file)
                return False
            except LoginFailedError as exc:
                if is_browser_closed_exception(exc):
                    raise BrowserClosedError(str(exc)) from exc
                logger.error(f"Dòng {row_index} ({profile_name}): Reg {region} bằng SĐT lỗi - {exc}")
                write_status_cell(sheet_url, sheet_name, row_index, status_col, f"reg Shopee lỗi {region_code}", sa_file)
                return False

            if not reg_ok:
                check_browser_alive(driver)
                logger.error(f"Dòng {row_index} ({profile_name}): Reg {region} bằng SĐT thất bại.")
                write_status_cell(sheet_url, sheet_name, row_index, status_col, f"reg Shopee lỗi {region_code}", sa_file)
                return False

            rented_phone_disp = (phone_order_info.get("phone_display") or phone_order_info.get("phone") or "").strip()
            if rented_phone_disp:
                col_c = getattr(config, 'COL_GMAIL_VERIFY_PHONE', 'C')
                append_tag_cell(sheet_url, sheet_name, row_index, col_c, f"SĐT {region_code}: {rented_phone_disp}", sa_file)
                logger.info(f"Dòng {row_index} ({profile_name}): Đã ghi SĐT thuê ({rented_phone_disp}) vào cột {col_c}.")

            _mark_shopee_account_ok(sheet_url, sheet_name, row_index, region, profile_name, sa_file)
            logger.info(f"Dòng {row_index} ({profile_name}): Bước 1 Reg {region} bằng SĐT thành công.")

        # ----------------------------------------------------------
        # BƯỚC 2: Reg AFF Shopee theo thị trường bước 1
        # ----------------------------------------------------------
        if 2 in selected_steps:
            check_browser_alive(driver)
            is_my_or_id = region in ("Shopee MY", "Shopee ID")
            skip_social_for_fone = not is_my_or_id
            logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 2 - Reg AFF Shopee ({region})")
            aff_username, aff_id = "", ""
            shopee_err_msg = f"reg Shopee lỗi {region_code}"
            try:
                res = register_shopee_affiliate(
                    driver,
                    "",
                    "",
                    region,
                    target_email,
                    email_domain,
                    skip_social_link=skip_social_for_fone,
                    login_method="phone",
                    forward_email=target_email,
                    phone_number_override=(
                        phone_order_info.get("phone_national")
                        or phone_order_info.get("phone_local")
                        or ""
                    ),
                    otpgmail_client=otpgmail_client,
                    phone_order_info=phone_order_info if phone_order_info.get("id") else None,
                    shopee_password=phone_order_info.get("current_password") or new_shopee_pass,
                    stop_check=stop_check_fn,
                )
                if isinstance(res, tuple):
                    aff_ok, aff_username, aff_id = res
                else:
                    aff_ok = bool(res)
            except BrowserClosedError:
                raise
            except LoginFailedError as e:
                if is_browser_closed_exception(e):
                    raise BrowserClosedError(str(e)) from e
                logger.error(f"Dòng {row_index} ({profile_name}): Reg AFF Shopee {region} lỗi - {e}")
                if "Thiếu SĐT Affiliate" in str(e):
                    shopee_err_msg = f"Thiếu SĐT Aff {region_code}"
                aff_ok = False

            if not aff_ok:
                check_browser_alive(driver)
                logger.error(f"Dòng {row_index} ({profile_name}): Reg AFF Shopee {region} thất bại -> '{shopee_err_msg}'.")
                write_status_cell(sheet_url, sheet_name, row_index, status_col, shopee_err_msg, sa_file)
                if not (3 in selected_steps or 4 in selected_steps):
                    return False
                logger.info(f"Dòng {row_index} ({profile_name}): Reg AFF thất bại -> Vẫn tiếp tục Bước 3/4.")
            else:
                result_cols = getattr(config, 'SHOPEE_RESULT_COLS', {}).get(
                    region,
                    (getattr(config, 'COL_USERNAME', 'F'), getattr(config, 'COL_AFFILIATE_ID', 'G')),
                )
                col_u, col_a = result_cols
                if aff_username:
                    if write_cell(sheet_url, sheet_name, row_index, col_u, aff_username, sa_file):
                        logger.info(f"Dòng {row_index} ({profile_name}): Đã ghi Username {region} ('{aff_username}') vào cột {col_u}.")
                if aff_id:
                    if write_cell(sheet_url, sheet_name, row_index, col_a, aff_id, sa_file):
                        logger.info(f"Dòng {row_index} ({profile_name}): Đã ghi Affiliate ID {region} ('{aff_id}') vào cột {col_a}.")
                if 1 not in selected_steps:
                    _mark_shopee_account_ok(sheet_url, sheet_name, row_index, region, profile_name, sa_file)
                logger.info(f"Dòng {row_index} ({profile_name}): Bước 2 Reg AFF Shopee {region} thành công.")

        # ----------------------------------------------------------
        # BƯỚC 3: Thêm Email cho tài khoản Shopee
        # ----------------------------------------------------------
        if 3 in selected_steps:
            check_browser_alive(driver)
            logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 3 - Thêm Email '{target_email}' cho Shopee ({region})")
            try:
                email_ok, bound_email = add_email_to_shopee_account(
                    driver,
                    shopee_url,
                    target_email,
                    email_domain,
                    current_password=phone_order_info.get("current_password") or new_shopee_pass,
                    otpgmail_client=otpgmail_client,
                    phone_order_info=phone_order_info if phone_order_info.get("id") else None,
                    stop_check=stop_check_fn,
                )
            except BrowserClosedError:
                raise
            except Exception as e:
                if is_browser_closed_exception(e):
                    raise BrowserClosedError(str(e)) from e
                logger.error(f"Dòng {row_index} ({profile_name}): Thêm Email Shopee lỗi - {e}")
                email_ok, bound_email = False, ""

            if email_ok and bound_email:
                target_email = bound_email
                col_h = getattr(config, 'COL_FORWARD_EMAIL', 'H')
                if write_cell(sheet_url, sheet_name, row_index, col_h, bound_email, sa_file):
                    logger.info(f"Dòng {row_index} ({profile_name}): Đã ghi Email Shopee ('{bound_email}') vào cột {col_h}.")
                logger.info(f"Dòng {row_index} ({profile_name}): Bước 3 Thêm Email Shopee thành công.")
            else:
                logger.error(f"Dòng {row_index} ({profile_name}): Bước 3 Thêm Email Shopee thất bại.")

        # ----------------------------------------------------------
        # BƯỚC 4: Đổi Pass Shopee
        # ----------------------------------------------------------
        if 4 in selected_steps:
            check_browser_alive(driver)
            if (
                phone_order_info.get("password_set_during_signup")
                and (phone_order_info.get("current_password") or "") == new_shopee_pass
            ):
                logger.info(
                    f"Dòng {row_index} ({profile_name}): ✅ Mật khẩu Shopee đã được đặt sẵn thành mật khẩu mục tiêu ở Bước 1 -> hoàn tất Bước 4."
                )
            else:
                logger.info(f"Dòng {row_index} ({profile_name}): Bắt đầu Bước 4 - Đổi Pass Shopee ({region})")
                try:
                    sp_pass_ok = change_shopee_password(
                        driver,
                        shopee_url,
                        new_shopee_pass,
                        target_email,
                        email_domain,
                        forward_email=target_email,
                        current_password=phone_order_info.get("current_password") or "",
                        otpgmail_client=otpgmail_client,
                        phone_order_info=phone_order_info if phone_order_info.get("id") else None,
                        stop_check=stop_check_fn,
                    )
                except BrowserClosedError:
                    raise
                except Exception as e:
                    if is_browser_closed_exception(e):
                        raise BrowserClosedError(str(e)) from e
                    logger.error(f"Dòng {row_index} ({profile_name}): Đổi pass Shopee lỗi - {e}")
                    sp_pass_ok = False

                if sp_pass_ok:
                    click_chrome_save_password(driver, timeout=1.0)
                    logger.info(f"Dòng {row_index} ({profile_name}): Bước 4 Đổi pass Shopee thành công.")
                else:
                    logger.error(f"Dòng {row_index} ({profile_name}): Bước 4 Đổi pass Shopee thất bại.")

        return True

    except BrowserClosedError:
        logger.warning(
            f"🛑 Dòng {row_index} ({profile_name}): Trình duyệt đã bị đóng bởi người dùng -> Bỏ qua luồng này và mở luồng tiếp theo."
        )
        try:
            write_status_cell(sheet_url, sheet_name, row_index, status_col, f"Đóng trình duyệt {region_code}", sa_file)
        except Exception:
            pass
    except Exception as e:
        if is_browser_closed_exception(e, driver):
            logger.warning(
                f"🛑 Dòng {row_index} ({profile_name}): Trình duyệt đã bị đóng bởi người dùng -> Bỏ qua luồng này và mở luồng tiếp theo."
            )
            try:
                write_status_cell(sheet_url, sheet_name, row_index, status_col, f"Đóng trình duyệt {region_code}", sa_file)
            except Exception:
                pass
        else:
            logger.error(f"Dòng {row_index} ({profile_name}): Lỗi không xác định trong quá trình chạy Reg Fone - {e}")
            try:
                write_status_cell(sheet_url, sheet_name, row_index, status_col, f"Lỗi không xác định {region_code}", sa_file)
            except Exception:
                pass
    finally:
        # Đóng/hoàn tiền đơn thuê số otpgmail.net nếu vẫn đang mở
        order_id_open = phone_order_info.get("id") if isinstance(phone_order_info, dict) else ""
        if otpgmail_client and order_id_open:
            try:
                otpgmail_client.close_order_safely(
                    order_id_open,
                    received_any_code=bool(phone_order_info.get("received_any_code")),
                )
            except Exception as close_exc:
                logger.debug(f"Dòng {row_index} ({profile_name}): Lỗi đóng đơn OTPGmail {order_id_open}: {close_exc}")

        if driver:
            if not _HARD_STOP.is_set():
                try:
                    click_chrome_save_password(driver)
                except Exception:
                    pass
            try:
                _unregister_driver(driver)
            except Exception:
                pass
            try:
                if getattr(driver, "service", None) and getattr(driver.service, "process", None):
                    driver.service.process.kill()
            except Exception:
                pass
        if profile_id:
            logger.info(f"Dòng {row_index} ({profile_name}): Đóng profile.")
            try:
                stop_profile(profile_id)
            except Exception as e:
                logger.error(f"Dòng {row_index} ({profile_name}): Lỗi khi đóng profile - {e}")


def process_all_rows(gui_config, selected_steps, stop_flag, progress_callback, log_callback):
    logger = get_logger()
    _HARD_STOP.clear()
    mode = gui_config.get('MODE', 'clone')
    mode_label = "Reg Fone" if mode == "fone" else ("Reg Gmail" if mode == "gmail" else "Reg Clone")
    browser_provider = str(
        gui_config.get('BROWSER_PROVIDER') or getattr(config, 'BROWSER_PROVIDER', 'aptmbrowser')
    ).strip().lower()
    if browser_provider == "shardbrowser":
        browser_provider = "aptmbrowser"
    if browser_provider not in ("aptmbrowser", "gemlogin"):
        browser_provider = "aptmbrowser"
    config.BROWSER_PROVIDER = browser_provider
    config.FAST_WHITE_CAPTCHA_HEADLESS = bool(
        gui_config.get('FAST_WHITE_CAPTCHA_HEADLESS', getattr(config, 'FAST_WHITE_CAPTCHA_HEADLESS', True))
    )
    browser_label = (
        f"APTMBrowser ({getattr(config, 'APTMBROWSER_API_URL', getattr(config, 'SHARDBROWSER_API_URL', 'http://127.0.0.1:40325'))})"
        if browser_provider == "aptmbrowser"
        else f"GemLogin (http://127.0.0.1:{getattr(config, 'GEMLOGIN_API_PORT', 1010)})"
    )
    logger.info(f"🌐 Nguồn trình duyệt: {browser_label}")
    if browser_provider == "aptmbrowser" and (
        (mode == "gmail" and list(selected_steps) == [5])
        or (mode == "clone" and list(selected_steps) == [7])
    ):
        logger.info(
            f"⚡ Chế độ Check captcha trắng: "
            f"{'NHANH (APTMBrowser Headless + CDP thuần)' if config.FAST_WHITE_CAPTCHA_HEADLESS else 'Thường (Selenium có cửa sổ)'}"
        )
    max_threads = max(1, int(gui_config.get('MAX_THREADS', getattr(config, 'MAX_THREADS', 4))))
    global _WINDOW_COUNT
    _WINDOW_COUNT = max_threads
    if mode == "gmail":
        try:
            config.GMAIL_FORWARDING_ENABLED = bool(
                gui_config.get('GMAIL_FORWARDING_ENABLED', getattr(config, 'GMAIL_FORWARDING_ENABLED', True))
            )
            logger.info(f"📮 Cài Forwarding mail: {'BẬT' if config.GMAIL_FORWARDING_ENABLED else 'TẮT (đọc OTP/link trực tiếp từ Gmail)'}")
        except Exception:
            config.GMAIL_FORWARDING_ENABLED = True
        config.GMAIL_STEP1_NO_PROXY = bool(
            gui_config.get('GMAIL_STEP1_NO_PROXY', getattr(config, 'GMAIL_STEP1_NO_PROXY', False))
        )
        config.GMAIL_MANUAL_LOGIN = bool(
            gui_config.get('GMAIL_MANUAL_LOGIN', getattr(config, 'GMAIL_MANUAL_LOGIN', False))
        )
        logger.info(
            f"🌐 Bước 1 Login Gmail - Không fake proxy: "
            f"{'BẬT (Bước 1 chạy IP trực tiếp, các bước sau tự bật lại proxy)' if config.GMAIL_STEP1_NO_PROXY else 'TẮT (dùng proxy của profile)'}"
        )
        if config.GMAIL_MANUAL_LOGIN:
            logger.info(
                "👤 Bước 1 Login Gmail thủ công: BẬT (mở trình duyệt thường KHÔNG CDP từng profile một để bạn tự đăng nhập lưu phiên)"
            )
        config.HUPSMS_ENABLED = bool(gui_config.get('HUPSMS_ENABLED', getattr(config, 'HUPSMS_ENABLED', False)))
        logger.info(f"📱 Thuê SIM HupSMS tự động: {'BẬT' if config.HUPSMS_ENABLED else 'TẮT (không tự thuê SIM)'}")
    elif mode == "fone":
        otpgmail_key = (gui_config.get('OTPGMAIL_API_KEY') or getattr(config, 'OTPGMAIL_API_KEY', '') or '').strip()
        config.OTPGMAIL_API_KEY = otpgmail_key
        try:
            config.OTPGMAIL_MAX_PRICE_VND = max(0, int(gui_config.get('OTPGMAIL_MAX_PRICE_VND', 0) or 0))
        except (TypeError, ValueError):
            config.OTPGMAIL_MAX_PRICE_VND = 0
        config.OTPGMAIL_SHOPEE_SERVICE = (gui_config.get('OTPGMAIL_SHOPEE_SERVICE') or '').strip()
        fone_region = gui_config.get('SHOPEE_REGION', 'Shopee.PH')
        fone_iso, fone_cc = get_country_for_shopee_region(fone_region)
        logger.info(
            f"📱 OTPGmail Phone API (otpgmail.net): {'có key' if otpgmail_key else 'THIẾU KEY'} | "
            f"thị trường={fone_region} ({fone_iso}, +{fone_cc}) | "
            f"giá max={config.OTPGMAIL_MAX_PRICE_VND if config.OTPGMAIL_MAX_PRICE_VND else 'Auto'}đ | "
            f"service={config.OTPGMAIL_SHOPEE_SERVICE or 'Auto (shopee)'}"
        )
    logger.info(f"Bắt đầu xử lý [{mode_label}] (Số luồng chạy song song: {max_threads})...")

    # Cấu hình giải captcha: giá trị trên GUI thắng .env
    config.SHOPEE_CAPTCHA_AUTO = bool(
        gui_config.get('SHOPEE_CAPTCHA_AUTO', getattr(config, 'SHOPEE_CAPTCHA_AUTO', True))
    )
    _provider = str(
        gui_config.get('CAPTCHA_PROVIDER') or getattr(config, 'CAPTCHA_PROVIDER', 'auto')
    ).strip().lower()
    config.CAPTCHA_PROVIDER = _provider if _provider in ('local', 'omocaptcha') else 'local'
    config.CAPTCHA_FALLBACK_MANUAL = bool(
        gui_config.get('CAPTCHA_FALLBACK_MANUAL', getattr(config, 'CAPTCHA_FALLBACK_MANUAL', True))
    )
    try:
        config.SHOPEE_LOCAL_MIN_CONFIDENCE = float(
            gui_config.get('SHOPEE_LOCAL_MIN_CONFIDENCE', config.SHOPEE_LOCAL_MIN_CONFIDENCE)
        )
    except (TypeError, ValueError):
        pass
    try:
        config.SHOPEE_SOLVE_ATTEMPTS = max(
            1, int(gui_config.get('SHOPEE_SOLVE_ATTEMPTS', config.SHOPEE_SOLVE_ATTEMPTS))
        )
    except (TypeError, ValueError):
        pass

    omo_key = str(
        gui_config.get('omocaptcha_api_key') or getattr(config, 'OMOCAPTCHA_API_KEY', '') or ''
    ).strip()
    config.OMOCAPTCHA_API_KEY = omo_key
    reset_drag_ratio()

    logger.info(
        f"Giải captcha: {'bật' if config.SHOPEE_CAPTCHA_AUTO else 'tắt'} | "
        f"nguồn={config.CAPTCHA_PROVIDER} | ngưỡng={config.SHOPEE_LOCAL_MIN_CONFIDENCE} | "
        f"lượt kéo={config.SHOPEE_SOLVE_ATTEMPTS} | "
        f"chờ tay={'có' if config.CAPTCHA_FALLBACK_MANUAL else 'không'} | "
        f"OmoCaptcha={'có key' if omo_key else 'không key'}"
    )
    if config.CAPTCHA_PROVIDER == 'omocaptcha' and not omo_key:
        logger.warning("OmoCaptcha: đang chọn 'chỉ OmoCaptcha' nhưng chưa có key -> sẽ phải giải tay.")

    sheet_url = gui_config['GOOGLE_SHEET_URL']
    sheet_name = gui_config['SHEET_NAME']
    start_row = gui_config['START_ROW']
    end_row = gui_config['END_ROW']
    row_list = [int(x) for x in (gui_config.get('ROW_LIST') or []) if str(x).strip().isdigit()]
    if row_list:
        # Đọc trọn khoảng nhỏ nhất..lớn nhất rồi lọc lại đúng danh sách -> 1 request Sheet.
        start_row, end_row = min(row_list), max(row_list)
        logger.info(f"Chế độ chọn dòng cụ thể: {row_list} (đọc {start_row}-{end_row} rồi lọc)")
    sa_file = gui_config['GOOGLE_SERVICE_ACCOUNT_FILE']
    
    only_white_captcha_mode = (
        (mode == "gmail" and list(selected_steps) == [5])
        or (
            mode == "clone"
            and list(selected_steps) == [7]
            and not gui_config.get('HOTMAIL_CHANGE_PASSWORD')
            and not gui_config.get('HOTMAIL_CHANGE_RECOVERY')
        )
    )
    target_region = gui_config.get('SHOPEE_REGION', 'Shopee.PH')
    target_status_col = _shopee_status_col(target_region)
    try:
        rows_data = read_sheet_data(
            sheet_url=sheet_url,
            sheet_name=sheet_name,
            start_row=start_row,
            end_row=end_row,
            col_data=config.COL_DATA,
            col_profile=config.COL_PROFILE,
            service_account_file=sa_file,
            col_forward_email=getattr(config, 'COL_FORWARD_EMAIL', 'H'),
            include_empty_data=(only_white_captcha_mode or mode == "fone"),
            username_cols={
                "Shopee.PH": getattr(config, "COL_USERNAME", "F"),
                "Shopee MY": getattr(config, "COL_USERNAME_MY", "I"),
                "Shopee ID": getattr(config, "COL_USERNAME_ID", "L"),
                "Shopee VN": getattr(config, "COL_USERNAME_VN", "P"),
                "Shopee TH": getattr(config, "COL_USERNAME_TH", "S"),
            },
            col_status=target_status_col,
        )
    except Exception as e:
        logger.error(f"Lỗi đọc Google Sheet: {e}")
        return

    if row_list:
        wanted = set(row_list)
        before = len(rows_data)
        rows_data = [row for row in rows_data if int(row.get('row_index') or 0) in wanted]
        logger.info(f"Lọc theo danh sách: {before} -> {len(rows_data)} dòng")

    filtered_rows = []
    skipped_count = 0
    for row in rows_data:
        skip_reason = _should_skip_row_for_region(row, target_region, mode, selected_steps)
        if skip_reason:
            skipped_count += 1
            logger.info(
                f"⏭️ Bỏ qua dòng {row.get('row_index')} ({row.get('profile_name') or '?'}): "
                f"{skip_reason} [{target_region}]"
            )
        else:
            filtered_rows.append(row)
    if skipped_count:
        logger.info(
            f"⏭️ Đã bỏ qua {skipped_count}/{len(rows_data)} dòng theo điều kiện {target_region} "
            f"-> còn {len(filtered_rows)} dòng cần chạy."
        )
    rows_data = filtered_rows

    total_rows = len(rows_data)
    if total_rows == 0:
        logger.warning("Không có dữ liệu để xử lý.")
        return

    if not ensure_gemlogin_running(stop_flag=stop_flag):
        provider_name = "APTMBrowser" if config.BROWSER_PROVIDER in ("aptmbrowser", "shardbrowser") else "GemLogin"
        logger.error(f"{provider_name} chưa bật và không thể tự động khởi động. Đã dừng tiến trình.")
        return

    completed_count = 0
    progress_lock = threading.Lock()
    slot_pool = queue.Queue()
    for slot_i in range(max_threads):
        # Mỗi luồng một slot riêng (0..max_threads-1) để chia lưới đủ chỗ,
        # không dồn 8-10 luồng vào 4 góc như trước.
        slot_pool.put(slot_i)

    def _worker(row_item):
        nonlocal completed_count
        window_slot = slot_pool.get()
        row_no = int(row_item.get('row_index') or 0)
        profile_of_row = row_item.get('profile_name') or ""
        region_raw_row = gui_config.get('SHOPEE_REGION', 'Shopee.PH')
        region_of_row = _shopee_region_code(region_raw_row)
        status_col_row = _shopee_status_col(region_raw_row)
        try:
            from modules import google_sheets as _gs
            _gs.reset_status_marker()
        except Exception:
            _gs = None
        if _HARD_STOP.is_set() or stop_flag.is_set():
            # Đã bấm DỪNG: dòng này chưa bắt đầu -> bỏ, nhường dòng đang chạy hoàn tất.
            logger.info(f"Dòng {row_no} ({profile_of_row}): đã bấm DỪNG -> bỏ qua dòng này")
            slot_pool.put(window_slot)
            with progress_lock:
                completed_count += 1
                progress_callback(completed_count, total_rows)
            return
        row_completed = False
        try:
            if mode == "fone":
                row_completed = bool(
                    _process_single_row_fone(
                        row_item, gui_config, selected_steps, stop_flag, window_slot=window_slot
                    )
                )
            elif mode == "gmail":
                row_completed = bool(
                    _process_single_row_gmail(
                        row_item, gui_config, selected_steps, stop_flag, window_slot=window_slot
                    )
                )
            else:
                row_completed = bool(
                    _process_single_row(
                        row_item, gui_config, selected_steps, stop_flag, window_slot=window_slot
                    )
                )
        except Exception as exc:
            # Lỗi văng ra ngoài hàm xử lý dòng -> trước đây chỉ ghi log, cột trạng thái trống.
            logger.error(f"Dòng {row_no} ({profile_of_row}): Lỗi luồng - {exc}")
            try:
                write_status_cell(
                    gui_config['GOOGLE_SHEET_URL'], gui_config['SHEET_NAME'], row_no,
                    status_col_row,
                    f"Lỗi luồng {region_of_row}: {type(exc).__name__}",
                    gui_config['GOOGLE_SERVICE_ACCOUNT_FILE'],
                )
            except Exception as werr:
                logger.error(f"Dòng {row_no}: không ghi được trạng thái lỗi luồng - {werr}")
        finally:
            # Chỉ ghi bù cột trạng thái khi dòng thoát sớm/lỗi mà chưa có trạng thái (tránh tô đỏ các bước chạy riêng thành công).
            try:
                if (
                    not row_completed
                    and not only_white_captcha_mode
                    and not stop_flag.is_set()
                    and not _HARD_STOP.is_set()
                    and (_gs is None or _gs.last_status_row() != row_no)
                ):
                    write_status_cell(
                        gui_config['GOOGLE_SHEET_URL'], gui_config['SHEET_NAME'], row_no,
                        status_col_row,
                        f"Không cập nhật trạng thái {region_of_row}",
                        gui_config['GOOGLE_SERVICE_ACCOUNT_FILE'],
                    )
                    logger.warning(
                        f"Dòng {row_no} ({profile_of_row}): không có trạng thái -> đã ghi bù cột {status_col_row} "
                        f"'Không cập nhật trạng thái {region_of_row}'"
                    )
            except Exception:
                pass
            slot_pool.put(window_slot)
            with progress_lock:
                completed_count += 1
                progress_callback(completed_count, total_rows)

    with ThreadPoolExecutor(max_workers=max_threads) as executor:
        futures = [executor.submit(_worker, row) for row in rows_data]
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as e:
                logger.error(f"Lỗi trong luồng xử lý: {e}")

    logger.info("Hoàn thành danh sách!")

if __name__ == "__main__":
    setup_logger(getattr(config, 'LOG_DIR', 'logs'), getattr(config, 'LOG_LEVEL', 'INFO'))
    logger = get_logger()

    root = tk.Tk()
    app = AutoLoginApp(root)

    # Inject hàm xử lý vào GUI (tránh circular import)
    app.process_func = process_all_rows
    app.force_stop_callback = force_stop_all

    # Thêm loguru sink để ghi log vào GUI
    def gui_log_sink(message):
        record = message.record
        text = f"{record['time']:HH:mm:ss} | {record['level'].name: <8} | {record['message']}"
        app.add_log(text)

    logger.add(gui_log_sink, level="INFO", format="{message}")
    logger.info(f"Phiên bản phần mềm: {config.get_app_version()}")

    root.mainloop()
