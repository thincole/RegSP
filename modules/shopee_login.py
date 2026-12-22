"""
Bước 3/4/5: Đăng nhập/Đăng ký Shopee bằng Facebook.
Hỗ trợ nhiều vùng: Shopee.PH, Shopee MY, Shopee ID, Shopee VN.
CHỈ chạy khi các bước trước đã thành công.
"""
import os
import time
import random
import re
import json
import html
import threading
import urllib.request
import urllib.parse
from typing import List, Optional, Tuple

import requests
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.action_chains import ActionChains

import config
from utils.logger import get_logger
from modules.totp_generator import generate_2fa_code, get_remaining_seconds
from utils.wait_helpers import (
    wait_for_element, wait_for_page_load, wait_for_new_window,
    safe_click, safe_send_keys, zero_implicit_wait,
)
from utils.error_handler import (
    LoginFailedError,
    BrowserClosedError,
    is_browser_closed_exception,
    check_browser_alive,
    ensure_valid_window,
)

logger = get_logger()


def _is_shopee_phone_verification(driver: WebDriver) -> bool:
    """
    Kiểm tra xem Shopee có đang hiện màn hình 'Mobile Phone Verification'
    (URL chứa 'signup-bind-phone' / 'bind-phone' hoặc nội dung 'For account security, please add your phone number to sign up')
    hay không. Nếu có thì bỏ qua luồng này ngay lập tức.
    Trong luồng Reg Fone (driver._allow_phone_verification = True), bỏ qua cảnh báo này vì đang chủ động xác minh bằng SĐT thuê.
    """
    if getattr(driver, "_allow_phone_verification", False):
        return False
    check_browser_alive(driver)
    ensure_valid_window(driver, url_hint="shopee")
    driver.implicitly_wait(0)
    try:
        cur_url = (driver.current_url or "").lower()
        if "signup-bind-phone" in cur_url or "bind-phone" in cur_url or "bind_phone" in cur_url:
            return True
        body_txt = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
        if (
            "mobile phone verification" in body_txt
            or "please add your phone number to sign up" in body_txt
            or "send otp to phone number" in body_txt
            or "xác minh số điện thoại" in body_txt
            or "vui lòng thêm số điện thoại" in body_txt
            or "gửi mã otp đến số điện thoại" in body_txt
        ):
            return True
    except BrowserClosedError:
        raise
    except Exception as e:
        if is_browser_closed_exception(e, driver):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
    finally:
        try:
            driver.implicitly_wait(5)
        except Exception:
            pass
    return False


def _try_auto_solve_captcha(driver: WebDriver, probe, tag: str = "shopee") -> bool:
    """
    Thử giải captcha Shopee tự động bằng solver tại máy (không gọi API ngoài).

    probe(): callable trả (found, reason, hard_block) — dùng lại chính logic nhận diện
    của _wait_for_captcha để không lệch định nghĩa "captcha còn hiển thị hay không".

    Trả True nếu captcha đã biến mất, False nếu không giải được (để rơi về giải tay).
    """
    if not bool(getattr(config, "SHOPEE_CAPTCHA_AUTO", True)):
        return False

    try:
        from modules.shopee_captcha_solver import solve_shopee_captcha
    except Exception as e:
        logger.error(f"❌ Không nạp được module giải captcha: {e}")
        return False

    try:
        attempts = max(1, int(getattr(config, "SHOPEE_SOLVE_ATTEMPTS", 2) or 2))
    except (TypeError, ValueError):
        attempts = 2

    for attempt in range(1, attempts + 1):
        check_browser_alive(driver)

        found, reason, is_hard_block = probe()
        if not found:
            return True
        if is_hard_block:
            return False

        logger.warning(
            f"🤖 [{attempt}/{attempts}] Thử giải captcha Shopee tại máy... ({reason})"
        )
        try:
            solved, detail = solve_shopee_captcha(driver, tag=f"{tag}_{attempt}")
        except (LoginFailedError, BrowserClosedError):
            raise
        except Exception as e:
            if is_browser_closed_exception(e):
                raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
            logger.error(f"❌ Lỗi khi giải captcha tự động: {e}")
            return False

        if not solved:
            try:
                from modules import captcha_learning

                captcha_learning.mark_outcome(False)
            except Exception:
                pass
            logger.warning(f"⚠️ Không giải được captcha tự động: {detail}")
            # Thiếu thư viện / lỗi cấu hình -> dừng, không thử lại vô ích
            if ("thiếu thư viện" in detail) or ("không nhận diện được vùng captcha" in detail):
                return False
            time.sleep(1.5)
            continue

        logger.info(f"🖱️ Đã kéo captcha ({detail}) -> chờ Shopee xác nhận...")

        # Chờ captcha biến mất (Shopee có thể verify thêm vài giây sau khi thả chuột)
        deadline = time.time() + 15.0
        while time.time() < deadline:
            time.sleep(1.5)
            check_browser_alive(driver)
            found, reason, is_hard_block = probe()
            if not found:
                try:
                    from modules import captcha_learning

                    captcha_learning.mark_outcome(True)
                except Exception:
                    pass
                logger.info("✅ Captcha Shopee đã được giải tự động!")
                time.sleep(1)
                return True
            if is_hard_block:
                try:
                    from modules import captcha_learning

                    captcha_learning.mark_outcome(False)
                except Exception:
                    pass
                logger.warning(f"⚠️ Shopee chuyển sang màn hình chặn ({reason}) -> dừng giải tự động.")
                return False

        try:
            from modules import captcha_learning

            captcha_learning.mark_outcome(False)
        except Exception:
            pass
        logger.warning("⚠️ Đã kéo nhưng captcha vẫn còn hiển thị, thử lại lượt khác...")
        time.sleep(1.0)

    return False


def _row_fwd_enabled(driver) -> bool:
    """
    Dòng này có dùng forwarding không? Ưu tiên cờ gắn trên driver (main đặt khi forwarding
    hỏng giữa dòng), sau đó tới cấu hình chung.
    """
    try:
        flag = getattr(driver, "_dsh_fwd_enabled", None)
        if flag is not None:
            return bool(flag)
    except Exception:
        pass
    return bool(getattr(config, "GMAIL_FORWARDING_ENABLED", True))


def _notify_white_captcha(driver: WebDriver) -> None:
    """Gọi callback đánh dấu 'Captcha trắng' vào cột C nếu đã được gắn trên driver."""
    try:
        cb = getattr(driver, "_on_white_captcha", None)
        if callable(cb):
            cb()
    except Exception as exc:
        logger.debug(f"Lỗi khi gọi callback _on_white_captcha: {exc}")


def is_shopee_white_captcha(driver: WebDriver, notify: bool = True) -> bool:
    """
    Kiểm tra trang Shopee hiện tại có đang ở giao diện 'Captcha trắng' hay không:
      - URL chứa '/verify/traffic/error'
      - Hoặc trang hiện 'Page Unavailable' ('Sorry, something went wrong... Back to Home Page')
    """
    try:
        cur_url = (driver.current_url or "").lower()
        body_low = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
    except Exception:
        return False

    matched = False
    if "/verify/traffic/error" in cur_url:
        matched = True
    elif (
        ("page unavailable" in body_low or "trang không khả dụng" in body_low)
        and (
            "something went wrong" in body_low
            or "back to home page" in body_low
            or "đã xảy ra lỗi" in body_low
            or "quay lại trang chủ" in body_low
            or "verify/traffic" in cur_url
        )
    ):
        matched = True

    if matched and notify:
        _notify_white_captcha(driver)
    return matched


def _login_page_state(driver: WebDriver) -> str:
    """
    Đọc trạng thái trang sau khi bấm đăng nhập.

      "blocked"         - Shopee chặn / captcha trắng / bắt xác minh -> KHÔNG phải sai mật khẩu
      "bad_credentials" - có thông báo sai tài khoản/mật khẩu
      "login_page"      - vẫn ở trang login, chưa có thông báo gì
      "gone"            - đã rời trang login (coi như vào được)
    """
    try:
        cur = (driver.current_url or "").lower()
        body = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
    except Exception:
        return "login_page"

    if "/verify/traffic/error" in cur or "page unavailable" in body or "trang không khả dụng" in body:
        return "blocked"
    if (
        "please try again later" in body
        or "verification can't be completed" in body
        or "không thể hoàn tất xác minh" in body
    ):
        return "blocked"
    if "/verify/captcha" in cur or "/verify/ivs" in cur:
        return "blocked"

    for hint in (
        "sai mật khẩu", "mật khẩu không đúng", "tài khoản hoặc mật khẩu",
        "incorrect", "wrong password", "invalid login", "không tồn tại",
        "tên đăng nhập hoặc mật khẩu", "username or password",
    ):
        if hint in body:
            return "bad_credentials"

    if "/buyer/login" not in cur and "/login" not in cur:
        return "gone"
    return "login_page"


def login_shopee_by_username(
    driver: WebDriver,
    username: str,
    passwords,
    region_name: str = "Shopee.PH",
) -> str:
    """
    Đăng nhập Shopee bằng USERNAME + MẬT KHẨU (không qua Google/Facebook).

    Dùng cho bước "Check captcha trắng" khi chạy độc lập: username lấy từ cột F (PH),
    I (MY), K (ID); mật khẩu thử lần lượt các ứng viên (mặc định Khoa01@c / Khoa01@@c).

    Trả về chuỗi trạng thái (KHÔNG phải bool) để phân biệt "sai mật khẩu" với "bị chặn":
      "ok"              - đăng nhập được
      "bad_password"    - Shopee báo sai tài khoản/mật khẩu ở mọi lần thử
      "blocked"         - bị chặn / captcha trắng / bắt xác minh -> không phải sai mật khẩu
      "unknown"         - thử hết mà không rõ kết quả
    """
    username = (username or "").strip()
    if not username:
        logger.error("Thiếu username Shopee để đăng nhập (cột F/I/L)")
        return "unknown"

    candidates = []
    for item in (passwords if isinstance(passwords, (list, tuple)) else [passwords]):
        value = (item or "").strip()
        if value and value not in candidates:
            candidates.append(value)
    if not candidates:
        logger.error("Không có mật khẩu ứng viên nào để đăng nhập Shopee")
        return "unknown"

    login_url = getattr(config, "SHOPEE_URLS", {}).get(region_name, "https://shopee.ph/buyer/login")
    home_urls = getattr(config, "SHOPEE_HOME_URLS", {}) or {}
    home_url = home_urls.get(region_name) or (login_url.split("/buyer/login")[0].rstrip("/") + "/")
    logger.info(f"=== Đăng nhập Shopee bằng username '{username}' ({region_name}) ===")
    _switch_to_shopee_tab(driver, target_url=home_url, region_name=region_name)

    # Pre-check phiên hiện tại trên trang chủ TRƯỚC khi vào /buyer/login:
    # tránh mở /buyer/login khi profile đã đăng nhập sẵn (bị redirect về '/' rồi timeout 18s báo oan).
    try:
        driver.get(home_url)
        wait_for_page_load(driver, timeout=min(15, config.PAGE_LOAD_TIMEOUT))
        time.sleep(1.5)
        pre_state = _login_page_state(driver)
        if pre_state == "blocked" or is_shopee_white_captcha(driver, notify=False):
            logger.warning(
                "⚠️ Shopee chặn / captcha trắng ngay trên trang chủ -> không thử đăng nhập"
            )
            return "blocked"
        logged_existing = _check_shopee_logged_in_user(driver)
        if not logged_existing:
            try:
                api_user = driver.execute_script(
                    """
                    try {
                        var xhr = new XMLHttpRequest();
                        xhr.open('GET', '/api/v4/account/basic/get_account_info', false);
                        xhr.withCredentials = true;
                        xhr.send(null);
                        if (xhr.status === 200) {
                            var j = JSON.parse(xhr.responseText || '{}');
                            if (j && j.error === 0 && j.data && (j.data.username || j.data.userid)) {
                                return String(j.data.username || ('uid_' + j.data.userid));
                            }
                        }
                    } catch (e) {}
                    return '';
                    """
                ) or ""
                logged_existing = str(api_user).strip()
            except Exception:
                logged_existing = ""
        if logged_existing:
            logger.info(
                f"✅ Profile đã đăng nhập sẵn Shopee (user='{logged_existing}') -> bỏ qua trang login"
            )
            return "ok"
    except BrowserClosedError:
        raise
    except Exception as exc:
        if is_browser_closed_exception(exc):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {exc}") from exc
        logger.debug(f"Pre-check phiên đăng nhập Shopee bỏ qua do lỗi: {exc}")

    saw_bad_credentials = False
    for attempt, password in enumerate(candidates, 1):
        try:
            driver.get(login_url)
            wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
            time.sleep(2)
            _enable_shopee_antibot_bypass(driver)

            # Trang có thể đã bị chặn ngay từ đầu -> KHÔNG thử mật khẩu, trả "blocked"
            state_before = _login_page_state(driver)
            if state_before == "blocked" or is_shopee_white_captcha(driver, notify=False):
                logger.warning(
                    "⚠️ Shopee chặn / captcha trắng ngay khi mở trang login "
                    "-> không phải sai mật khẩu, dừng thử"
                )
                return "blocked"
            if state_before == "gone":
                logged_now = _check_shopee_logged_in_user(driver)
                if logged_now:
                    logger.info(
                        f"✅ Shopee tự chuyển khỏi trang login (đã đăng nhập user='{logged_now}') -> bỏ qua nhập mật khẩu"
                    )
                    return "ok"

            cap_ok = _wait_for_captcha(driver)
            if not cap_ok:
                logger.warning("⚠️ Captcha không qua được trước khi đăng nhập -> coi như bị chặn")
                return "blocked"
            if _is_shopee_captcha_or_blocked(driver):
                logger.warning("⚠️ Shopee chặn ngay sau khi qua captcha -> dừng thử mật khẩu")
                return "blocked"

            user_inp = wait_for_element(
                driver, By.CSS_SELECTOR,
                "input[name='loginKey'], input[name='username'], input[type='text']",
                timeout=10, condition="visible",
            )
            pwd_inp = wait_for_element(
                driver, By.CSS_SELECTOR,
                "input[name='password'], input[type='password']",
                timeout=8, condition="visible",
            )
            if not user_inp or not pwd_inp:
                logged_fallback = _check_shopee_logged_in_user(driver)
                if logged_fallback:
                    logger.info(
                        f"✅ Không thấy ô đăng nhập vì đã đăng nhập sẵn (user='{logged_fallback}')"
                    )
                    return "ok"
                logger.warning("Không thấy ô đăng nhập Shopee (loginKey/password) -> có thể bị chặn")
                return "blocked"

            safe_click(user_inp, delay=0.2)
            user_inp.send_keys(Keys.CONTROL, "a")
            user_inp.send_keys(Keys.BACKSPACE)
            safe_send_keys(user_inp, username, delay=0.3)
            safe_click(pwd_inp, delay=0.2)
            pwd_inp.send_keys(Keys.CONTROL, "a")
            pwd_inp.send_keys(Keys.BACKSPACE)
            safe_send_keys(pwd_inp, password, delay=0.3)

            login_btn = wait_for_element(
                driver, By.XPATH,
                "//button[contains(., 'Log In') or contains(., 'LOG IN') or contains(., 'Đăng nhập')]",
                timeout=6, condition="clickable",
            )
            if login_btn:
                if not safe_click(login_btn, delay=3.0):
                    driver.execute_script("arguments[0].click();", login_btn)
            else:
                pwd_inp.send_keys(Keys.RETURN)
            time.sleep(3.0)
            wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
            if _accept_shopee_consent_modal_if_present(driver):
                wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
                time.sleep(1.5)

            state = _login_page_state(driver)

            if state == "blocked":
                logger.warning(
                    "⚠️ Sau khi bấm đăng nhập, Shopee chuyển sang trang chặn/captcha trắng "
                    "-> KHÔNG kết luận sai mật khẩu"
                )
                return "blocked"

            if state == "gone":
                logged = _check_shopee_logged_in_user(driver)
                logger.info(
                    f"✅ Đăng nhập Shopee thành công bằng username (mật khẩu thử {attempt}"
                    f"{', user=' + logged if logged else ''})"
                )
                return "ok"

            if logged := _check_shopee_logged_in_user(driver):
                logger.info(f"✅ Đăng nhập Shopee thành công bằng username (user='{logged}')")
                return "ok"

            if state == "bad_credentials":
                saw_bad_credentials = True
                logger.warning(f"⚠️ Mật khẩu thử {attempt} bị Shopee báo sai, thử ứng viên tiếp theo...")
                continue

            logger.warning(f"⚠️ Mật khẩu thử {attempt} chưa vào được (trang chưa báo gì), thử tiếp...")
        except BrowserClosedError:
            raise
        except Exception as exc:
            if is_browser_closed_exception(exc):
                raise BrowserClosedError(f"Trình duyệt đã bị đóng: {exc}") from exc
            logger.warning(f"Lỗi khi đăng nhập bằng username (mật khẩu thử {attempt}): {exc}")

    if saw_bad_credentials:
        logger.error(
            f"❌ SAI MẬT KHẨU: đã thử {len(candidates)} mật khẩu cho username '{username}' "
            f"và Shopee đều báo sai"
        )
        return "bad_password"
    logger.warning(
        f"⚠️ Không xác định được kết quả đăng nhập cho '{username}' sau {len(candidates)} lần thử"
    )
    return "unknown"


def check_shopee_white_captcha(driver: WebDriver, region_name: str = "Shopee.PH") -> bool:
    """
    Sau khi ĐÃ ĐĂNG NHẬP: đứng yên ở TRANG CHỦ Shopee 15–20 giây rồi kết luận.

      - Không chuyển sang màn "Captcha trắng"  -> OK (trả False)
      - Chuyển sang captcha CÓ ẢNH (kéo mảnh) -> cũng OK (trả False, chỉ log)
      - Chuyển sang captcha trắng (/verify/traffic/error, "Page Unavailable") -> dính (trả True)

    Vì sao phải đứng chờ: captcha trắng hiện SAU khi trang chủ tải xong vài giây (Shopee chạy
    kiểm tra nền), nên quét sớm 3–5 giây như trước là bỏ sót.
    """
    try:
        wait_seconds = float(getattr(config, "WHITE_CAPTCHA_WAIT_SECONDS", 18) or 18)
    except (TypeError, ValueError):
        wait_seconds = 18.0

    home_urls = getattr(config, "SHOPEE_HOME_URLS", {}) or {}
    home_url = home_urls.get(region_name)
    if not home_url:
        login_url = getattr(config, "SHOPEE_URLS", {}).get(region_name, "https://shopee.ph/buyer/login")
        home_url = login_url.split("/buyer/login")[0].rstrip("/") + "/"

    try:
        _enable_shopee_antibot_bypass(driver)
    except Exception:
        pass

    logger.info(f"=== Check Captcha trắng ({region_name}): đứng ở {home_url} chờ {wait_seconds:.0f}s ===")
    try:
        driver.get(home_url)
    except TimeoutException:
        try:
            driver.execute_script("window.stop();")
        except Exception:
            pass
    except Exception as exc:
        if is_browser_closed_exception(exc):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {exc}") from exc
        logger.warning(f"Lỗi khi mở {home_url}: {exc}")

    deadline = time.time() + wait_seconds
    saw_image_captcha = False
    while time.time() < deadline:
        time.sleep(1.0)
        check_browser_alive(driver)

        if is_shopee_white_captcha(driver, notify=True):
            logger.warning(
                f"⚠️ Dính Captcha TRẮNG sau khi đăng nhập ({(driver.current_url or '')[:90]})"
            )
            return True

        # Captcha có ảnh (kéo mảnh) = giải được -> coi như OK, chỉ ghi nhận một lần
        if not saw_image_captcha:
            try:
                cur = (driver.current_url or "").lower()
                has_slider = bool(driver.execute_script(
                    "return !!document.querySelector('canvas[draggable=\"true\"], img[draggable=\"true\"]');"
                ))
                if has_slider or ("/verify/captcha" in cur and not is_shopee_white_captcha(driver, notify=False)):
                    saw_image_captcha = True
                    logger.info(
                        "ℹ️ Gặp captcha CÓ ẢNH (kéo mảnh ghép) -> coi như OK, không phải captcha trắng."
                    )
            except Exception:
                pass

    logger.info(
        f"✅ Sau {wait_seconds:.0f}s ở trang chủ không thấy Captcha trắng ({region_name})"
        + (" — có gặp captcha ảnh (bình thường)" if saw_image_captcha else "")
    )
    return False


def check_shopee_access(driver: WebDriver, url: str) -> str:
    """
    Kiểm tra nhanh Shopee có đang CHẶN IP/phiên hay không, TRƯỚC khi vào luồng đăng nhập.

    Vì sao cần: khi bị chặn, Shopee điều hướng mọi URL về `verify/captcha` hoặc `verify/traffic/error`
    ("Page Unavailable" / "Please Try Again Later") — trang không có ô nhập nào, nên mọi bước sau chỉ tốn thời gian
    và dễ bị hiểu nhầm là "cửa sổ nhỏ nên không thấy nút".

    Trả "" nếu vào được, hoặc mô tả lý do chặn.
    """
    try:
        _switch_to_shopee_tab(driver, target_url=url)
        driver.get(url)
        time.sleep(3.0)
    except BrowserClosedError:
        raise
    except Exception as exc:
        if is_browser_closed_exception(exc):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {exc}") from exc
        return ""
    if is_shopee_white_captcha(driver, notify=True):
        return "Captcha trắng"
    try:
        body = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
        current = (driver.current_url or "").lower()
    except Exception:
        return ""
    if "please try again later" in body or "verification can't be completed" in body:
        return "Shopee tạm chặn (Please Try Again Later)"
    return ""


def _fit_zoom_to_show(driver, element=None, target_percent: int = 80) -> bool:
    """No-op: đã bỏ tự động zoom để không làm lệch hiển thị và không cướp focus."""
    return False


def handle_security_check_ivs(driver: WebDriver, log_prefix: str = "") -> bool:
    """
    Trang "Security check" của Shopee (`/verify/ivs`) bắt xác minh danh tính bằng nhiều cách.
    Tool đọc được email nên chọn "Verify by Email Link".
    """
    prefix = f"{log_prefix}: " if log_prefix else ""
    try:
        url = (driver.current_url or "").lower()
        body = (driver.execute_script(
            "return document.body ? document.body.innerText : '';") or "")
    except Exception:
        return False
    body_low = body.lower()
    is_ivs = (
        ("/verify/ivs" in url)
        or ("security check" in body_low)
        or ("kiểm tra bảo mật" in body_low)
        or ("xác minh bảo mật" in body_low)
    )
    has_email_btn = any(
        k in body_low
        for k in (
            "verify by email link",
            "verify by email",
            "xác minh bằng đường dẫn email",
            "xác minh bằng liên kết email",
            "xác minh qua email",
            "xác minh bằng email",
        )
    )
    if not is_ivs:
        return True
    if not has_email_btn:
        if "verify by password" in body_low or "xác minh bằng mật khẩu" in body_low:
            logger.warning(f"{prefix}Trang Security check chỉ cho Verify by Password (không có Email Link)")
            return False
        logger.warning(f"{prefix}Trang Security check nhưng không có nút Verify by Email Link")
        return False

    selectors = [
        (By.XPATH, "//button[contains(., 'Verify by Email Link') or contains(., 'Xác minh bằng đường dẫn email') or contains(., 'Xác minh bằng liên kết Email') or contains(., 'Xác minh bằng liên kết email')]"),
        (By.XPATH, "//*[contains(text(), 'Verify by Email Link') or contains(text(), 'Xác minh bằng đường dẫn email') or contains(text(), 'Xác minh bằng liên kết')]"),
        (By.XPATH, "//button[contains(., 'Verify by Email') or contains(., 'Xác minh qua Email') or contains(., 'Xác minh bằng Email') or contains(., 'Xác minh qua email') or contains(., 'Xác minh bằng email')]"),
    ]
    for by, value in selectors:
        try:
            button = wait_for_element(driver, by, value, timeout=8, condition="clickable")
            if not button:
                continue
            driver.execute_script("arguments[0].scrollIntoView({block: 'center', inline: 'center'});", button)
            time.sleep(0.3)
            if not safe_click(button, delay=2.5):
                driver.execute_script("arguments[0].click();", button)
                time.sleep(2.5)
            logger.info(f"{prefix}✅ Đã bấm 'Verify by Email Link' ở trang Security check")
            return True
        except Exception:
            continue
    logger.warning(f"{prefix}Không bấm được nút Verify by Email Link")
    return False


def _measure_piece_x_in_bg(driver) -> Optional[int]:
    """
    Đo vị trí hiện tại của MẢNH GHÉP quy về hệ toạ độ ảnh nền (0..280).

    Vì sao không dùng translateX: translateX là phép biến đổi CSS của phần tử hiển thị,
    còn solver dự đoán toạ độ trong ảnh nền. Hai hệ khác nhau -> đáp án lệch hàng chục px
    (đo thật: dự đoán 217 / translateX 83). Lấy rect của mảnh trừ rect của nền rồi nhân
    tỉ lệ ảnh nền/độ rộng hiển thị là ra cùng hệ với solver.
    """
    try:
        from modules import shopee_captcha_selectors as sel
        elements = sel.find_slider_elements(driver)
    except Exception:
        return None

    bg = (elements or {}).get("bg")
    piece = (elements or {}).get("piece")
    if bg is None or piece is None:
        return None

    try:
        data = driver.execute_script(
            r"""
            const bg = arguments[0], piece = arguments[1];
            if (!bg || !piece) return null;
            const rb = bg.getBoundingClientRect();
            const rp = piece.getBoundingClientRect();
            const natW = bg.naturalWidth || bg.width || rb.width;
            return [rb.left, rb.width, rp.left, rp.width, natW];
            """,
            bg,
            piece,
        )
    except Exception:
        return None

    if not data:
        return None
    try:
        bg_left, bg_width, piece_left, piece_width, nat_w = [float(v) for v in data]
    except Exception:
        return None
    if bg_width <= 0 or nat_w <= 0:
        return None

    scale = nat_w / bg_width
    x_in_image = (piece_left - bg_left) * scale
    return int(round(max(0.0, min(nat_w, x_in_image))))


def _save_manual_captcha_pair(driver, tag: str = "manual") -> str:
    """
    Lưu cặp (mảnh ghép, ảnh nền) của captcha hiện tại để làm ĐÁP ÁN học, kèm kiểm tra chất lượng.

    Dùng đúng đường lấy ảnh của solver (`_acquire_captcha_images`: ưu tiên selector thật) thay vì
    đoán theo hình học — đoán sai cho ra "mask" hình vuông đặc alpha=1.0, vô dụng khi học.

    Trả prefix (để ghép _mask.png/_background.png) hoặc "" nếu ảnh không đạt.
    """
    try:
        from modules import shopee_captcha_solver as solver
    except Exception as exc:
        logger.debug(f"Không nạp được solver: {exc}")
        return ""

    try:
        mask_b64, bg_b64, _geom, _elements, source = solver._acquire_captcha_images(driver, tag)
    except BrowserClosedError:
        raise
    except Exception as exc:
        logger.debug(f"Không lấy được ảnh captcha: {exc}")
        return ""

    if not mask_b64 or not bg_b64:
        logger.debug("Ảnh captcha rỗng -> không lưu đáp án")
        return ""

    try:
        prefix = solver._dump_debug(driver, tag, [], mask_b64, bg_b64)
    except Exception as exc:
        logger.debug(f"Không ghi được file ảnh captcha: {exc}")
        return ""
    if not prefix:
        return ""

    # ── Kiểm tra chất lượng: mask phải có alpha hình khối, nền phải có nội dung ──
    try:
        import base64 as _b64
        import io as _io
        import numpy as _np
        from PIL import Image as _Image

        mask_img = _Image.open(_io.BytesIO(_b64.b64decode(mask_b64))).convert("RGBA")
        bg_img = _Image.open(_io.BytesIO(_b64.b64decode(bg_b64))).convert("RGBA")
        m_arr = _np.asarray(mask_img)
        b_arr = _np.asarray(bg_img)[:, :, :3]

        alpha_ratio = float((m_arr[:, :, 3] > 40).mean()) if m_arr.shape[2] == 4 else 1.0
        w, h = mask_img.size
        problems = []
        if not (30 <= w <= 70 and 30 <= h <= 70):
            problems.append(f"mask {w}x{h} lạ")
        if alpha_ratio > 0.97:
            problems.append(f"mask đặc kín (alpha={alpha_ratio:.2f})")
        if alpha_ratio < 0.25:
            problems.append(f"mask gần như trong suốt (alpha={alpha_ratio:.2f})")
        if bg_img.size[0] < 240 or bg_img.size[1] < 130:
            problems.append(f"nền {bg_img.size} nhỏ")
        if float(b_arr.std()) < 12:
            problems.append(f"nền phẳng (std={float(b_arr.std()):.1f})")
        if problems:
            logger.debug(f"Ảnh captcha không đạt ({source}): " + "; ".join(problems))
            return ""
        logger.info(
            f"🖼️ Ảnh captcha đạt chuẩn ({source}): mask {w}x{h} alpha={alpha_ratio:.2f}, "
            f"nền {bg_img.size[0]}x{bg_img.size[1]} std={float(b_arr.std()):.1f}"
        )
    except BrowserClosedError:
        raise
    except Exception as exc:
        logger.debug(f"Không kiểm tra được chất lượng ảnh: {exc}")

    return prefix


def _read_piece_translate_x(driver) -> float:
    """
    Đọc quãng đã kéo của mảnh ghép (translateX) — dùng để ghi ĐÁP ÁN khi giải tay.

    Shopee cập nhật translateX của phần tử bọc theo tay kéo; khi người dùng kéo đúng và
    captcha biến mất, giá trị cuối cùng chính là x_true của ảnh đó.
    """
    try:
        value = driver.execute_script(
            r"""
            const cands = document.querySelectorAll(
              "[class*='captcha'] [style*='transform'], [class*='slider'] [style*='transform'], [style*='translateX']"
            );
            let best = 0;
            for (const el of cands) {
              const t = el.style && el.style.transform ? el.style.transform : '';
              const m = t.match(/translateX\(\s*(-?\d+(?:\.\d+)?)px/);
              if (m) {
                const v = Math.abs(parseFloat(m[1]));
                if (v > best) best = v;
              }
            }
            return best;
            """
        )
        return float(value or 0.0)
    except Exception:
        return 0.0


def _accept_shopee_consent_modal_if_present(driver: WebDriver, delay: float = 2.0) -> bool:
    """
    Tự động bấm 'Accept' / 'Agree' / 'ยอมรับ' trên hộp thoại điều khoản / Marketing sau khi đăng nhập
    hoặc giải captcha trên Shopee (đặc biệt Shopee Thái Lan):
      - 'Marketing and communications from Shopee' ('การตลาดและการสื่อสารจาก Shopee') -> bấm 'Accept' / 'ยอมรับ'
      - 'Review Shopee Account Policies' ('นโยบายบัญชี Shopee') -> bấm 'Agree' / 'Accept' / 'ยอมรับ'
    Hoạt động ổn định cả trên cửa sổ chia nhỏ (951x511) khi nút Accept bị khuất dưới đáy viewport,
    không phụ thuộc is_displayed() của Selenium và tuyệt đối không bấm 'Decline' / 'Cancel' / 'ปฏิเสธ'.
    """
    js_click_consent = r"""
        const marketingKeys = [
            'marketing and communications from shopee',
            'marketing and communication activities',
            'withdraw your consent at any time',
            'marketing and communications page',
            'การตลาดและการสื่อสารจาก shopee',
            'กิจกรรมการตลาดและการสื่อสาร',
            'หน้าการตลาดและการสื่อสาร',
            'ถอนความยินยอม'
        ];
        const policyKeys = [
            'review shopee account policies',
            'tinjau kebijakan akun shopee',
            'นโยบายบัญชี shopee'
        ];
        const acceptExact = new Set([
            'accept', 'accept all', 'agree', 'i agree',
            'ยอมรับ', 'ยินยอม', 'ตกลง', 'setuju', 'đồng ý', 'chấp nhận'
        ]);
        const rejectWords = ['decline', 'cancel', 'reject', 'disagree', 'ปฏิเสธ', 'ยกเลิก', 'hủy', 'từ chối'];

        const collectDocs = () => {
            const docs = [document];
            for (const f of document.querySelectorAll('iframe')) {
                try {
                    const d = f.contentDocument || (f.contentWindow && f.contentWindow.document);
                    if (d && d.body) docs.push(d);
                } catch (e) {}
            }
            return docs;
        };

        const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();

        for (const doc of collectDocs()) {
            const bodyLow = ((doc.body && doc.body.innerText) ? doc.body.innerText : '').toLowerCase();
            let modalKind = '';
            if (marketingKeys.some(k => bodyLow.includes(k))) {
                modalKind = 'Marketing & Communications';
            } else if (policyKeys.some(k => bodyLow.includes(k))) {
                modalKind = 'Account Policies';
            } else {
                continue;
            }

            // Quét mọi button / [role="button"] / a (kể cả khi bị cắt khỏi đáy viewport 511px)
            const allNodes = [];
            const walk = (root) => {
                if (!root || !root.querySelectorAll) return;
                for (const el of root.querySelectorAll('button, [role="button"], a')) {
                    allNodes.push(el);
                }
                for (const el of root.querySelectorAll('*')) {
                    if (el.shadowRoot) walk(el.shadowRoot);
                }
            };
            walk(doc);

            for (const el of allNodes) {
                try {
                    const st = doc.defaultView ? doc.defaultView.getComputedStyle(el) : getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') continue;
                    if (el.disabled || el.hasAttribute('disabled')) continue;
                    if ((el.getAttribute('aria-disabled') || '').trim().toLowerCase() === 'true') continue;
                    let hiddenParent = false;
                    let p = el.parentElement;
                    while (p && p !== doc.body) {
                        const pst = doc.defaultView ? doc.defaultView.getComputedStyle(p) : getComputedStyle(p);
                        if (pst.display === 'none' || pst.visibility === 'hidden') {
                            hiddenParent = true;
                            break;
                        }
                        p = p.parentElement;
                    }
                    if (hiddenParent) continue;

                    const txt = norm(el.innerText || el.textContent || '');
                    const txtLow = txt.toLowerCase();
                    if (!txtLow || txtLow.length > 30) continue;
                    if (rejectWords.some(rw => txtLow.includes(rw))) continue;
                    if (!acceptExact.has(txtLow)) continue;

                    // Nếu modal đang cao quá viewport 951x511 làm nút bị cắt ở đáy -> kéo gọn vào khung nhìn
                    try {
                        let box = el.parentElement;
                        for (let depth = 0; depth < 8 && box && box !== doc.body; depth++) {
                            const bst = doc.defaultView ? doc.defaultView.getComputedStyle(box) : getComputedStyle(box);
                            const r = box.getBoundingClientRect();
                            if ((bst.position === 'fixed' || bst.position === 'absolute') && r.height > (doc.defaultView.innerHeight - 20)) {
                                box.style.maxHeight = '95vh';
                                box.style.overflowY = 'auto';
                                box.scrollTop = box.scrollHeight;
                                break;
                            }
                            box = box.parentElement;
                        }
                        el.scrollIntoView({block: 'center', inline: 'center'});
                    } catch (e) {}

                    try { el.focus(); } catch (e) {}
                    try { el.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true, cancelable: true})); } catch (e) {}
                    try { el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true})); } catch (e) {}
                    try { el.dispatchEvent(new PointerEvent('pointerup', {bubbles: true, cancelable: true})); } catch (e) {}
                    try { el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true})); } catch (e) {}
                    el.click();
                    return {clicked: true, label: txt, kind: modalKind};
                } catch (e) {}
            }
        }
        return null;
    """
    try:
        res = driver.execute_script(js_click_consent)
        if isinstance(res, dict) and res.get("clicked"):
            lbl = res.get("label") or "Accept"
            kind = res.get("kind") or "Consent"
            logger.info(f"✅ Đã bấm '{lbl}' trên hộp thoại Shopee ({kind})!")
            if delay > 0:
                time.sleep(delay)
            return True
    except Exception:
        pass

    # Fallback Selenium thuần (phòng môi trường mock / driver không chạy JS DOM)
    marketing_keys = (
        "marketing and communications from shopee",
        "marketing and communication activities",
        "withdraw your consent at any time",
        "marketing and communications page",
        "การตลาดและการสื่อสารจาก shopee",
        "กิจกรรมการตลาดและการสื่อสาร",
        "หน้าการตลาดและการสื่อสาร",
        "ถอนความยินยอม",
    )
    policy_keys = (
        "review shopee account policies",
        "tinjau kebijakan akun shopee",
        "นโยบายบัญชี shopee",
    )
    accept_exact = {
        "accept", "accept all", "agree", "i agree",
        "ยอมรับ", "ยินยอม", "ตกลง", "setuju", "đồng ý", "chấp nhận",
    }
    reject_words = ("decline", "cancel", "reject", "disagree", "ปฏิเสธ", "ยกเลิก", "hủy", "từ chối")
    try:
        body_low = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
    except Exception:
        return False
    if any(k in body_low for k in marketing_keys):
        modal_kind = "Marketing & Communications"
    elif any(k in body_low for k in policy_keys):
        modal_kind = "Account Policies"
    else:
        return False

    with zero_implicit_wait(driver):
        try:
            candidates = driver.find_elements(By.CSS_SELECTOR, "button, [role='button'], a")
        except Exception:
            candidates = []
        for el in candidates:
            try:
                if el.get_attribute("disabled") is not None:
                    continue
                if (el.get_attribute("aria-disabled") or "").strip().lower() == "true":
                    continue
                txt = (el.text or el.get_attribute("textContent") or "").strip()
                txt_low = " ".join(txt.lower().split())
                if not txt_low or len(txt_low) > 30:
                    continue
                if any(rw in txt_low for rw in reject_words):
                    continue
                if txt_low in accept_exact:
                    try:
                        driver.execute_script("arguments[0].scrollIntoView({block: 'center', inline: 'center'});", el)
                    except Exception:
                        pass
                    if not safe_click(el, delay=delay):
                        driver.execute_script("arguments[0].click();", el)
                        if delay > 0:
                            time.sleep(delay)
                    logger.info(f"✅ Đã bấm '{txt}' trên hộp thoại Shopee ({modal_kind})!")
                    return True
            except Exception:
                continue
    return False


def _wait_for_captcha(
    driver: WebDriver,
    timeout: int = None,
    *,
    auto_handle_ivs: bool = True,
    allow_phone_verification: bool = False,
) -> bool:
    """
    Phát hiện captcha Shopee và chờ người dùng giải bằng tay trên trình duyệt.
    Captcha có text 'Verify to Continue', 'slide to complete the puzzle',
    hoặc URL chứa 'verify/captcha' / 'verify/traffic'.
    Nếu người dùng đóng trình duyệt hoặc xuất hiện 'Mobile Phone Verification' thì thoát ngay lập tức.
    """
    if timeout is None:
        timeout = getattr(config, "CAPTCHA_TIMEOUT", 300)
    check_interval = getattr(config, "CAPTCHA_CHECK_INTERVAL", 5)

    time.sleep(1)
    check_browser_alive(driver)
    ensure_valid_window(driver, url_hint="shopee")
    if not allow_phone_verification and _is_shopee_phone_verification(driver):
        logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
        raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")

    _traffic_first_seen_at = [0.0]

    def _is_hard_blocked(txt_low: str, cur_url: str, has_slider_dom: bool) -> bool:
        if "/verify/traffic/error" in cur_url:
            return True
        if (
            ("page unavailable" in txt_low or "trang không khả dụng" in txt_low)
            and (
                "something went wrong" in txt_low
                or "back to home page" in txt_low
                or "đã xảy ra lỗi" in txt_low
                or "quay lại trang chủ" in txt_low
                or "verify/traffic" in cur_url
            )
        ):
            return True
        if (
            "please try again later" in txt_low
            or "verification can't be completed" in txt_low
            or "không thể hoàn tất xác minh" in txt_low
        ):
            return True
        if "verify/traffic" in cur_url and not has_slider_dom:
            # Cho trang /verify/traffic tối đa 6s để render khung kéo captcha (tránh báo chặn oan khi slider đang tải)
            now = time.time()
            if _traffic_first_seen_at[0] == 0.0:
                _traffic_first_seen_at[0] = now
                return False
            if now - _traffic_first_seen_at[0] >= 6.0:
                return True
            return False
        _traffic_first_seen_at[0] = 0.0
        return False

    def _collect_page_text_lower() -> str:
        js = """
            const parts = [];
            if (document.body && document.body.innerText) {
                parts.push(document.body.innerText);
            }
            const walkShadows = (root) => {
                if (!root || !root.querySelectorAll) return;
                for (const el of root.querySelectorAll('*')) {
                    if (el.shadowRoot) {
                        parts.push(el.shadowRoot.textContent || '');
                        walkShadows(el.shadowRoot);
                    }
                }
            };
            walkShadows(document);
            for (const f of document.querySelectorAll('iframe')) {
                try {
                    const doc = f.contentDocument || (f.contentWindow && f.contentWindow.document);
                    if (doc && doc.body && doc.body.innerText) {
                        parts.push(doc.body.innerText);
                    }
                } catch (e) {}
            }
            return parts.join('\\n');
        """
        return (driver.execute_script(js) or "").lower()

    def _is_captcha_present() -> Tuple[bool, str, bool]:
        check_browser_alive(driver)
        ensure_valid_window(driver, url_hint="shopee")
        if not allow_phone_verification and _is_shopee_phone_verification(driver):
            logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
            raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
        try:
            cur_url = (driver.current_url or "").lower()
            txt = _collect_page_text_lower()
            has_dom_captcha = bool(driver.execute_script(
                """
                return Boolean(document.querySelector(
                    '[id*="captchaMask"], [id*="puzzleContainer"], [id*="NEW_CAPTCHA"], '
                    + 'canvas[draggable="true"], img[draggable="true"], '
                    + 'iframe[src*="captcha"], [class*="captcha"] canvas'
                ));
                """
            ))
            has_captcha_kw = any(
                kw in txt
                for kw in (
                    "verify to continue",
                    "slide to complete",
                    "please slide",
                    "xác minh để tiếp tục",
                    "kéo thanh trượt để hoàn thành",
                    "trượt để hoàn thành",
                )
            )
            if _is_hard_blocked(txt, cur_url, has_dom_captcha or has_captcha_kw):
                return True, "Please Try Again Later / verify/traffic", True
            if "verify/captcha" in cur_url or "verify/traffic" in cur_url:
                return True, f"URL={cur_url[:60]}", False
            if has_captcha_kw:
                for kw in (
                    "verify to continue",
                    "slide to complete",
                    "please slide",
                    "xác minh để tiếp tục",
                    "kéo thanh trượt để hoàn thành",
                    "trượt để hoàn thành",
                ):
                    if kw in txt:
                        return True, kw, False
            if has_dom_captcha:
                return True, "DOM=captchaMask/puzzleContainer", False
        except (BrowserClosedError, LoginFailedError):
            raise
        except Exception as e:
            if is_browser_closed_exception(e, driver):
                raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
            ensure_valid_window(driver, url_hint="shopee")
        return False, "", False

    driver.implicitly_wait(0)

    # Trang Security check (/verify/ivs) có thể xuất hiện ở bất kỳ bước nào. Xử lý ngay tại đây
    # thay vì chỉ ở đầu luồng Affiliate/đăng nhập.
    if auto_handle_ivs:
        try:
            if "/verify/ivs" in (driver.current_url or "").lower():
                logger.warning("⚠️ Gặp trang Security check (/verify/ivs) -> xử lý nút Verify by Email Link")
                handle_security_check_ivs(driver, log_prefix="wait_for_captcha")
                time.sleep(1.0)
        except Exception as _ivs_exc:
            logger.debug(f"Không xử lý được trang IVS: {_ivs_exc}")

    try:
        captcha_found, matched_reason, is_hard_block = _is_captcha_present()
        if not captcha_found:
            _accept_shopee_consent_modal_if_present(driver)
            return True
        if is_hard_block:
            is_shopee_white_captcha(driver, notify=True)
            logger.warning(
                f"⚠️ Shopee đang báo chặn ({matched_reason}) không có ô kéo captcha -> Không thể tự động giải."
            )
            return False

        logger.warning(f"⚠️ CAPTCHA Shopee phát hiện! ({matched_reason})")

        # Nâng cửa sổ lên trên + đổi tiêu đề tab thành "⚠️ GIẢI CAPTCHA" để Operator thấy ngay
        # giữa 8-10 cửa sổ đang chạy. Không nâng được cũng không sao, chỉ mất phần làm nổi bật.
        try:
            from utils.window_focus import focus_if_captcha
            focus_if_captcha(driver, reason=matched_reason)
        except Exception as exc:
            logger.debug(f"Không nâng được cửa sổ captcha: {exc}")

        # 1) Thử giải tự động bằng solver tại máy
        if _try_auto_solve_captcha(driver, _is_captcha_present, tag="shopee"):
            _accept_shopee_consent_modal_if_present(driver)
            return True
        if not bool(getattr(config, "CAPTCHA_FALLBACK_MANUAL", True)):
            logger.error("❌ Không giải được captcha tự động và chế độ giải tay đang tắt.")
            return False

        # 2) Fallback: chờ người dùng giải tay như trước
        logger.warning("⚠️ Chuyển sang chế độ giải Captcha bằng tay trên trình duyệt...")

        # Lưu ảnh của lượt này + theo dõi quãng kéo để lấy ĐÁP ÁN THẬT khi Operator kéo đúng.
        manual_debug_prefix = _save_manual_captcha_pair(
            driver, tag=f"manual_{int(time.time() * 1000) % 1000000}"
        )
        if manual_debug_prefix:
            logger.info(f"📸 Đã lưu ảnh captcha lượt giải tay: {manual_debug_prefix}")

        last_tx = 0.0
        last_piece_x = -1
        _last_dump_at = 0.0
        start_time = time.time()
        alerted_manual = False

        while time.time() - start_time < timeout:
            elapsed = int(time.time() - start_time)
            # Trong 30s đầu quét nhanh 2s/lần để nhận biết ngay khi captcha qua
            poll_sleep = 2 if elapsed < 30 else check_interval
            time.sleep(poll_sleep)

            still_visible, reason, still_hard_block = _is_captcha_present()
            if not still_visible:
                # Chống thoát sớm khi người dùng vừa kéo trượt và Shopee đang nạp mảnh ghép mới (~1-2s):
                # Nếu chưa rời khỏi trang login/verify thì chờ thêm 2s xác nhận chắc chắn captcha đã tắt hẳn.
                cur_after_cap = (driver.current_url or "").lower()
                left_login_or_verify = (
                    "shopee." in cur_after_cap
                    and "buyer/login" not in cur_after_cap
                    and "verify/" not in cur_after_cap
                ) or bool(_check_shopee_logged_in_user(driver))
                if not left_login_or_verify:
                    time.sleep(2.0)
                    re_visible, re_reason, re_hard_block = _is_captcha_present()
                    if re_hard_block:
                        is_shopee_white_captcha(driver, notify=True)
                        logger.warning(f"⚠️ Shopee chuyển sang màn hình chặn ({re_reason}) -> Dừng chờ captcha.")
                        return False
                    if re_visible:
                        logger.debug(f"Captcha vừa nạp lại mảnh ghép mới ({re_reason}) -> Tiếp tục chờ giải tay...")
                        continue
                logger.info("✅ Captcha Shopee đã được giải thành công! Tiếp tục sang bước tiếp theo...")
                # Ghi ĐÁP ÁN: quãng kéo cuối cùng Operator đã kéo = x_true của ảnh này
                try:
                    _answered_x = last_piece_x if last_piece_x > 8 else int(round(last_tx))
                    if _answered_x >= 8 and manual_debug_prefix:
                        from modules import captcha_learning
                        captcha_learning.record_attempt(
                            mask_path=manual_debug_prefix + "_mask.png",
                            bg_path=manual_debug_prefix + "_background.png",
                            x=int(_answered_x),
                            y=0,
                            strategy="manual_operator",
                            confidence=99.0,
                            moved=float(_answered_x),
                            source="manual",
                            candidates=[],
                            drag_px=float(_answered_x),
                            ratio=0.0,
                            turn=0,
                        )
                        captcha_learning.mark_outcome(True, x_true=float(_answered_x))
                        logger.info(
                            f"💾 Đã ghi đáp án giải tay: x_true={_answered_x}px "
                            f"({manual_debug_prefix.split(chr(92))[-1] if manual_debug_prefix else ''})"
                        )
                    else:
                        logger.debug(f"Không ghi được đáp án giải tay (x={_answered_x})")
                except Exception as exc:
                    logger.debug(f"Lỗi ghi đáp án giải tay: {exc}")
                time.sleep(1)
                if not _accept_shopee_consent_modal_if_present(driver):
                    if "buyer/login" in (driver.current_url or "").lower():
                        time.sleep(1.2)
                        _accept_shopee_consent_modal_if_present(driver)
                return True
            if still_hard_block:
                is_shopee_white_captcha(driver, notify=True)
                logger.warning(f"⚠️ Shopee chuyển sang màn hình chặn ({reason}) -> Dừng chờ captcha.")
                return False
            if _accept_shopee_consent_modal_if_present(driver):
                continue

            elapsed = int(time.time() - start_time)
            manual_wait = int(getattr(config, "CAPTCHA_MANUAL_WAIT_SECONDS", 30) or 30)
            if elapsed >= manual_wait and not alerted_manual:
                alerted_manual = True
                logger.warning("=" * 50)
                logger.warning(
                    f"⚠️ Captcha chưa qua sau {manual_wait}s! Vui lòng kiểm tra trên trình duyệt (chờ tối đa {timeout}s)!"
                )
                logger.warning("=" * 50)
                try:
                    from utils.window_focus import focus_if_captcha
                    focus_if_captcha(driver, reason=reason)
                except Exception:
                    pass
                try:
                    import winsound
                    winsound.Beep(1000, 350)
                    winsound.Beep(1300, 350)
                except Exception:
                    pass

            try:
                # Ưu tiên toạ độ mảnh trong ảnh nền (cùng hệ với solver)
                _px_now = _measure_piece_x_in_bg(driver)
                if _px_now is not None and _px_now > last_piece_x:
                    last_piece_x = _px_now
                _tx_now = _read_piece_translate_x(driver)
                if _tx_now > last_tx:
                    last_tx = _tx_now
            except Exception:
                pass

            # Shopee cấp ảnh MỚI sau mỗi lần kéo sai. Lưu lại ảnh mỗi 6s để ảnh cuối cùng
            # trước khi captcha biến mất đúng là ảnh Operator vừa giải (đáp án mới khớp).
            if time.time() - _last_dump_at >= 6.0:
                _last_dump_at = time.time()
                _new_prefix = _save_manual_captcha_pair(
                    driver, tag=f"manual_{int(time.time() * 1000) % 1000000}"
                )
                if _new_prefix:
                    manual_debug_prefix = _new_prefix

            logger.info(f"⏳ Đang chờ giải captcha... ({elapsed}s / {timeout}s) [{reason}]")

        logger.error(f"⏰ Hết thời gian chờ captcha ({timeout}s)")
        return False
    finally:
        try:
            from utils.window_focus import clear_title
            clear_title(driver)
        except Exception:
            pass
        try:
            driver.implicitly_wait(5)
        except Exception:
            pass

def _extract_shopee_root_domain(url_or_region: str = "") -> str:
    """Lấy root domain Shopee theo URL hoặc tên thị trường (shopee.ph / shopee.com.my / shopee.co.id / shopee.vn / shopee.co.th)."""
    val = (url_or_region or "").strip().lower()
    if not val:
        return ""
    for root in ("shopee.com.my", "shopee.co.id", "shopee.ph", "shopee.vn", "shopee.co.th"):
        if root in val:
            return root
    if val in ("shopee my", "my") or val.endswith(" my"):
        return "shopee.com.my"
    if val in ("shopee id", "id") or val.endswith(" id"):
        return "shopee.co.id"
    if val in ("shopee.ph", "shopee ph", "ph") or val.endswith(" ph"):
        return "shopee.ph"
    if val in ("shopee vn", "shopee.vn", "vn") or val.endswith(" vn"):
        return "shopee.vn"
    if val in ("shopee th", "shopee.th", "th") or val.endswith(" th"):
        return "shopee.co.th"
    return ""


def _ensure_single_shopee_tab(
    driver: WebDriver,
    target_url: str = "",
    region_name: str = "",
    navigate: bool = False,
) -> str:
    """
    Đóng toàn bộ tab không phải Shopee của thị trường đang chạy (Gmail, FB, Hotmail, Shopee vùng cũ...),
    chỉ giữ ĐÚNG 1 tab duy nhất cho thị trường Shopee mục tiêu.
    """
    wanted_root = _extract_shopee_root_domain(target_url) or _extract_shopee_root_domain(region_name)
    handles = list(driver.window_handles or [])
    if not handles:
        return ""

    try:
        cur_handle = driver.current_window_handle
    except Exception:
        cur_handle = handles[0]

    matching = []
    for handle in handles:
        try:
            driver.switch_to.window(handle)
            cur = (driver.current_url or "").strip().lower()
        except Exception:
            continue
        if wanted_root:
            if wanted_root in cur:
                matching.append((handle, cur))
        elif "shopee." in cur:
            matching.append((handle, cur))

    keep_handle = None
    if matching:
        want_aff = "affiliate.shopee" in (target_url or "").lower()
        want_login = "/buyer/login" in (target_url or "").lower()

        def _rank(item):
            u = item[1]
            if want_aff:
                return 0 if "affiliate.shopee" in u else 1
            if want_login:
                if "/buyer/login" in u:
                    return 0
                return 1 if "affiliate.shopee" not in u else 2
            return 0 if "affiliate.shopee" not in u else 1

        matching.sort(key=_rank)
        keep_handle = matching[0][0]
    else:
        keep_handle = cur_handle if cur_handle in handles else handles[0]

    for handle in handles:
        if handle == keep_handle:
            continue
        try:
            driver.switch_to.window(handle)
            driver.close()
        except Exception:
            pass

    try:
        driver.switch_to.window(keep_handle)
    except Exception:
        rem = list(driver.window_handles or [])
        if rem:
            keep_handle = rem[0]
            driver.switch_to.window(keep_handle)

    if navigate and target_url:
        try:
            _enable_shopee_antibot_bypass(driver)
            driver.get(target_url)
            logger.info(f"♻️ Dùng 1 tab duy nhất cho Shopee -> {target_url}")
        except Exception as exc:
            if is_browser_closed_exception(exc):
                raise BrowserClosedError(f"Trình duyệt đã bị đóng: {exc}") from exc
            logger.debug(f"Không thể điều hướng tab Shopee tới {target_url}: {exc}")

    return keep_handle


def _reuse_or_open_shopee_tab(driver: WebDriver, url: str) -> str:
    """
    Chỉ giữ đúng 1 tab duy nhất cho thị trường Shopee của `url` (đóng toàn bộ tab khác như
    Gmail/FB/Shopee thị trường cũ) rồi mở `url` ngay trên tab đó.
    """
    return _ensure_single_shopee_tab(driver, target_url=url, navigate=True)


def _open_new_tab(driver: WebDriver, url: str) -> bool:
    """Mở tab mới và navigate tới URL."""
    try:
        # Lưu lại số tab hiện tại
        old_handles = set(driver.window_handles)

        # Cách 1: Dùng JavaScript
        driver.execute_script("window.open('about:blank', '_blank');")
        time.sleep(1)

        new_handles = set(driver.window_handles)
        new_tab = new_handles - old_handles

        if new_tab:
            driver.switch_to.window(new_tab.pop())
            driver.get(url)
            logger.info(f"Đã mở Tab mới và navigate tới: {url}")
        else:
            # Cách 2: Fallback — mở trực tiếp trên tab hiện tại
            logger.warning("Không mở được tab mới, mở trên tab hiện tại")
            driver.get(url)

        # Chờ trang Shopee load (SPA React cần thời gian render)
        time.sleep(5)
        wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
        # Chờ thêm cho React render xong
        time.sleep(5)

        return True
    except Exception as e:
        logger.error(f"Lỗi mở tab: {e}")
        return False


def _select_shopee_english_language(driver: WebDriver, region_name: str = "") -> bool:
    """
    Chuyển ngôn ngữ sang English cho Shopee MY / Shopee ID / Shopee TH (popup + header Affiliate)
    và header Affiliate của Shopee VN (nếu có dropdown Tiếng Việt -> English).
    Shopee.PH mặc định đã là tiếng Anh nên bỏ qua hoàn toàn.
    """
    if region_name == "Shopee.PH":
        return False
    if region_name and region_name not in ("Shopee MY", "Shopee ID", "Shopee VN", "Shopee TH"):
        return False

    driver.implicitly_wait(0)
    try:
        cur_url = (driver.current_url or "").lower()
        if "shopee.ph" in cur_url:
            return False
        if (
            "shopee.com.my" not in cur_url
            and "shopee.co.id" not in cur_url
            and "shopee.co.th" not in cur_url
            and "affiliate.shopee.vn" not in cur_url
        ):
            return False

        # 1. Hộp thoại popup chọn ngôn ngữ trên Shopee MY / ID / TH (Pilih bahasa Anda / เลือกภาษา / Select Your Language)
        if "shopee.com.my" in cur_url or "shopee.co.id" in cur_url or "shopee.co.th" in cur_url:
            lang_xpaths = [
                "//*[contains(normalize-space(), 'Pilih bahasa') or contains(normalize-space(), 'Pilih Bahasa') or contains(normalize-space(), 'Select Your Language') or contains(normalize-space(), 'เลือกภาษา')]"
                "/following::button[normalize-space()='English'][1]",
                "//*[contains(normalize-space(), 'Pilih bahasa') or contains(normalize-space(), 'Pilih Bahasa') or contains(normalize-space(), 'Select Your Language') or contains(normalize-space(), 'เลือกภาษา')]"
                "/following::*[normalize-space()='English' and not(*[normalize-space()='English']) and not(ancestor::footer)][1]",
                "//div[contains(@class, 'language-selection') or contains(@class, 'shopee-popup') or contains(@class, 'modal') or @role='dialog']"
                "//*[self::button or @role='button' or contains(@class, 'item') or contains(@class, 'btn')][normalize-space()='English']",
                "//button[normalize-space()='English' and not(ancestor::footer)]",
            ]
            for xp in lang_xpaths:
                btns = [b for b in driver.find_elements(By.XPATH, xp) if b.is_displayed()]
                if btns:
                    btn = btns[0]
                    logger.info(f"🌐 Phát hiện hộp thoại chọn ngôn ngữ trên {region_name or 'Shopee MY/ID/TH'} -> Chọn 'English'...")
                    if not safe_click(btn, delay=2.0):
                        driver.execute_script("arguments[0].click();", btn)
                        time.sleep(2.0)
                    try:
                        if btn.is_displayed():
                            driver.execute_script("arguments[0].click();", btn)
                            time.sleep(1.5)
                    except Exception:
                        pass
                    logger.info("✅ Đã chọn ngôn ngữ 'English' trên Shopee!")
                    return True

        # 2. Dropdown ngôn ngữ trên thanh <header> trang Shopee Affiliate MY / ID / VN / TH (chỉ tìm trong header, không đụng link footer)
        if (
            "affiliate.shopee.com.my" in cur_url
            or "affiliate.shopee.co.id" in cur_url
            or "affiliate.shopee.vn" in cur_url
            or "affiliate.shopee.co.th" in cur_url
        ):
            aff_lang_triggers = [
                e for e in driver.find_elements(
                    By.XPATH,
                    "//header//*[normalize-space()='Bahasa Indonesia' or normalize-space()='Bahasa Malaysia' "
                    "or normalize-space()='Bahasa Melayu' or normalize-space()='Tiếng Việt' or normalize-space()='ไทย'][not(*) and not(self::a[@href])]",
                )
                if e.is_displayed()
            ]
            if aff_lang_triggers:
                logger.info("🌐 Phát hiện ngôn ngữ Header Affiliate chưa phải English -> Chuyển sang 'English'...")
                try:
                    driver.execute_script("arguments[0].click();", aff_lang_triggers[0])
                    time.sleep(1.0)
                    en_opts = [
                        e for e in driver.find_elements(
                            By.XPATH,
                            "//li[normalize-space()='English' and not(ancestor::footer)] "
                            "| //*[contains(@class, 'dropdown') or contains(@class, 'menu')]//*[normalize-space()='English' and not(self::a[@href])]",
                        )
                        if e.is_displayed()
                    ]
                    if en_opts:
                        driver.execute_script("arguments[0].click();", en_opts[0])
                        time.sleep(2.0)
                        logger.info("✅ Đã chuyển ngôn ngữ trang Affiliate sang 'English'!")
                        return True
                except Exception:
                    pass
    except Exception as e:
        logger.debug(f"Lỗi khi kiểm tra hộp thoại ngôn ngữ Shopee: {e}")
    finally:
        try:
            driver.implicitly_wait(5)
        except Exception:
            pass
    return False


def _click_facebook_login_button(driver: WebDriver, region_name: str = "Shopee.PH") -> bool:
    """
    Tìm và click nút đăng nhập bằng Facebook trên trang Shopee.
    Shopee dùng React + dynamic class names nên phải tìm bằng text/XPath.
    """
    logger.info("Đang tìm nút 'Facebook' trên Shopee Login...")

    _wait_for_captcha(driver)
    if region_name in ("Shopee MY", "Shopee ID", "Shopee TH"):
        _select_shopee_english_language(driver, region_name)

    if _is_shopee_captcha_or_blocked(driver) or _check_shopee_logged_in_user(driver):
        return False

    # Chờ Facebook JS SDK (window.FB) khởi tạo xong trên trang buyer/login (tối đa 5s)
    for _ in range(10):
        if region_name in ("Shopee MY", "Shopee ID", "Shopee TH"):
            _select_shopee_english_language(driver, region_name)
        try:
            if driver.execute_script("return typeof window.FB !== 'undefined';"):
                break
        except Exception:
            pass
        time.sleep(0.5)

    if region_name in ("Shopee MY", "Shopee ID", "Shopee TH"):
        _select_shopee_english_language(driver, region_name)

    selectors = [
        # Ưu tiên thẻ <button> chứa 'Facebook' trước tiên
        (By.XPATH, "//button[contains(., 'Facebook')]"),
        (By.XPATH, "//*[contains(text(), 'Facebook')]"),
        (By.XPATH, "//div[contains(., 'Facebook') and not(descendant::div[contains(., 'Facebook')])]"),
        # Tìm bằng class chứa 'facebook'
        (By.CSS_SELECTOR, "[class*='facebook']"),
        (By.CSS_SELECTOR, "[class*='Facebook']"),
        # Tìm bằng aria/data attributes
        (By.CSS_SELECTOR, "[aria-label*='Facebook']"),
        (By.CSS_SELECTOR, "[data-net='facebook']"),
        # Tìm bằng img/svg icon Facebook
        (By.XPATH, "//img[contains(@src, 'facebook') or contains(@alt, 'Facebook')]/.."),
        (By.XPATH, "//img[contains(@src, 'fb')]/.."),
        # Class cố định (nếu có)
        (By.CSS_SELECTOR, ".social-login-btn--facebook"),
        (By.CSS_SELECTOR, ".social-login__btn--facebook"),
    ]

    for by, value in selectors:
        if _is_shopee_captcha_or_blocked(driver) or _check_shopee_logged_in_user(driver):
            return False
        try:
            btn = wait_for_element(driver, by, value, timeout=5, condition="clickable")
            if btn:
                btn_text = btn.text.strip()
                logger.info(f"Tìm thấy nút Facebook: '{btn_text}' (selector: {value})")
                # Di chuyển chuột tự nhiên qua form đăng nhập trước khi bấm nút Facebook
                try:
                    actions = ActionChains(driver)
                    body_el = driver.find_element(By.TAG_NAME, "body")
                    actions.move_to_element_with_offset(body_el, random.randint(-120, 120), random.randint(-80, 80))
                    actions.pause(random.uniform(0.25, 0.45))
                    actions.move_to_element_with_offset(btn, random.randint(-15, 15), random.randint(-6, 6))
                    actions.pause(random.uniform(0.35, 0.65))
                    actions.click()
                    actions.perform()
                    time.sleep(3.0)
                    logger.info("Đã click nút Facebook (ActionChains)")
                    return True
                except Exception:
                    if safe_click(btn, delay=3.0):
                        logger.info("Đã click nút Facebook")
                        return True
        except Exception:
            continue

    # Cuối cùng: thử tìm bất kỳ element nào có text Facebook và click
    try:
        elements = driver.find_elements(By.XPATH, "//*[text()='Facebook']")
        if not elements:
            elements = driver.find_elements(By.XPATH, "//*[contains(text(),'Facebook')]")
        for el in elements:
            if el.is_displayed():
                logger.info(f"Tìm thấy element text 'Facebook': tag={el.tag_name}")
                el.click()
                time.sleep(3)
                return True
    except Exception as e:
        logger.debug(f"Fallback search failed: {e}")

    logger.error("Không tìm thấy nút 'Facebook' trên trang Shopee")
    return False


def _click_fb_oauth_steps(driver: WebDriver, popup_handle: str) -> bool:
    """
    Xử lý tuần tự tất cả các bước trong popup Facebook OAuth (hỗ trợ Tiếng Việt, Tiếng Anh, ID/MY):
      1. 'Continue as [Name]' / 'Tiếp tục dưới tên [Name]' / 'Tiếp tục với tư cách [Name]' / 'Continue' / 'Tiếp tục'
      2. 'Next' / 'Tiếp' ('Bạn muốn sử dụng Trang nào cùng Shopee?')
      3. 'Done' / 'Xong' / 'Save' / 'Lưu' ('Shopee được phép làm gì?')
      4. 'OK' ('Bạn hiện đã liên kết Shopee với Facebook')
    """
    any_clicked = False
    empty_rounds = 0
    driver.implicitly_wait(0)
    try:
        for step_idx in range(8):
            if popup_handle not in driver.window_handles:
                break
            driver.switch_to.window(popup_handle)
            cur_u = (driver.current_url or "").lower()
            if "facebook.com" not in cur_u:
                break

            step_xpaths = [
                # Bước 1: Continue as / Tiếp tục dưới tên
                (
                    "//*[@role='button' or self::button]["
                    "contains(., 'Continue as') or contains(., 'Tiếp tục dưới tên') or contains(., 'Tiếp tục với tư cách') "
                    "or contains(., 'Lanjutkan sebagai') or contains(., 'Teruskan sebagai') "
                    "or contains(@aria-label, 'Continue as') or contains(@aria-label, 'Tiếp tục dưới tên') or contains(@aria-label, 'Tiếp tục')"
                    "] | //button[@name='__CONFIRM__']"
                ),
                (
                    "//span[contains(text(), 'Continue as') or contains(text(), 'Tiếp tục dưới tên') or contains(text(), 'Tiếp tục với tư cách')]"
                    "/ancestor::*[@role='button' or self::button][1]"
                ),
                # Bước 2: Next / Tiếp
                (
                    "//*[@role='button' or self::button]["
                    "@aria-label='Next' or @aria-label='Tiếp' or @aria-label='Selanjutnya' or @aria-label='Seterusnya' "
                    "or normalize-space()='Next' or normalize-space()='Tiếp' or normalize-space()='Selanjutnya' or normalize-space()='Seterusnya' "
                    "or .//span[normalize-space()='Next' or normalize-space()='Tiếp' or normalize-space()='Selanjutnya' or normalize-space()='Seterusnya']"
                    "]"
                ),
                # Bước 3: Done / Xong / Save / Lưu
                (
                    "//*[@role='button' or self::button]["
                    "@aria-label='Done' or @aria-label='Xong' or @aria-label='Save' or @aria-label='Lưu' or @aria-label='Selesai' "
                    "or normalize-space()='Done' or normalize-space()='Xong' or normalize-space()='Save' or normalize-space()='Lưu' or normalize-space()='Selesai' "
                    "or .//span[normalize-space()='Done' or normalize-space()='Xong' or normalize-space()='Save' or normalize-space()='Lưu' or normalize-space()='Selesai']"
                    "]"
                ),
                # Bước 4: OK
                (
                    "//*[@role='button' or self::button]["
                    "@aria-label='OK' or normalize-space()='OK' or .//span[normalize-space()='OK']"
                    "]"
                ),
                # Fallback: Continue / Tiếp tục (không bấm Cancel / Hủy / Tạo Trang / Quay lại)
                (
                    "//*[@role='button' or self::button][contains(., 'Continue') or contains(., 'Tiếp tục')]"
                    "[not(contains(., 'Cancel')) and not(contains(., 'Hủy')) and not(contains(., 'Back')) and not(contains(., 'Quay lại'))]"
                ),
            ]

            clicked_in_round = False
            for xp in step_xpaths:
                try:
                    els = [e for e in driver.find_elements(By.XPATH, xp) if e.is_displayed()]
                    if els:
                        target_btn = els[0]
                        btn_label = (target_btn.text or target_btn.get_attribute("aria-label") or "FB OAuth button").strip()
                        logger.info(f"Click nút FB OAuth (bước {step_idx + 1}): '{btn_label}'")
                        if not safe_click(target_btn, delay=2.5):
                            driver.execute_script("arguments[0].click();", target_btn)
                            time.sleep(2.5)
                        any_clicked = True
                        clicked_in_round = True
                        empty_rounds = 0
                        break
                except Exception:
                    continue

            if not clicked_in_round:
                empty_rounds += 1
                time.sleep(1.5)
                if popup_handle not in driver.window_handles:
                    break
                if any_clicked and empty_rounds >= 2:
                    break
    finally:
        try:
            driver.implicitly_wait(5)
        except Exception:
            pass
    return any_clicked


def _handle_facebook_popup(
    driver: WebDriver, fb_uid: str, fb_password: str,
    handles_before_click: set = None, shopee_handle: str = None,
    hotmail_email: str = "", hotmail_password: str = "",
    recovery_email: str = "", new_hotmail_pass: str = "",
    region_name: str = "Shopee.PH",
    _retry_depth: int = 0,
) -> bool:
    """
    Xử lý popup Facebook OAuth (consent / đăng nhập / mở khóa 956 nếu xuất hiện trong popup).
    Popup hiện nút "Continue as [Name]" — cần click vào đó.
    """
    logger.info("Đang xử lý popup Facebook...")

    # Lưu handle Shopee
    if not shopee_handle:
        shopee_handle = driver.current_window_handle
    if not handles_before_click:
        handles_before_click = {shopee_handle}

    # Chờ popup MỚI xuất hiện (window chưa có trước khi click)
    fb_popup_handle = None
    for attempt_idx in range(15):
        time.sleep(1)
        current_handles = set(driver.window_handles)
        new_handles = current_handles - handles_before_click
        if new_handles:
            # Tìm popup Facebook trong các window mới
            for handle in new_handles:
                driver.switch_to.window(handle)
                current_url = driver.current_url
                logger.debug(f"Window mới: {current_url}")
                if "facebook.com" in current_url:
                    fb_popup_handle = handle
                    logger.info(f"Phát hiện popup Facebook MỚI: {current_url}")
                    break
            if fb_popup_handle:
                break
        elif attempt_idx in (4, 8):
            # Nếu sau 5s chưa mở popup (do SDK FB vừa mới nạp xong), bấm lại nút <button>Facebook</button>
            try:
                driver.switch_to.window(shopee_handle)
                fb_btns = [
                    b for b in driver.find_elements(By.XPATH, "//button[contains(., 'Facebook')]")
                    if b.is_displayed()
                ]
                if fb_btns:
                    logger.info("Popup FB chưa mở, click lại nút <button>Facebook</button>...")
                    safe_click(fb_btns[0], delay=1.0)
            except Exception:
                pass

    if fb_popup_handle:
        driver.switch_to.window(fb_popup_handle)
        time.sleep(3)

        # Nếu popup Facebook OAuth bị nhảy vào checkpoint 956 ('confirm this is your Meta Account to unlock it')
        if "828281030927956" in (driver.current_url or "").lower():
            from modules.facebook_login import _handle_checkpoint_956
            unlocked = _handle_checkpoint_956(
                driver, hotmail_email, hotmail_password, recovery_email, new_hotmail_pass
            )
            if unlocked and _retry_depth < 1:
                if fb_popup_handle in driver.window_handles:
                    driver.switch_to.window(fb_popup_handle)
                    u_after = (driver.current_url or "").lower()
                    if "oauth" not in u_after and "privacy/consent" not in u_after:
                        try:
                            driver.close()
                        except Exception:
                            pass
                        driver.switch_to.window(shopee_handle)
                        time.sleep(1.5)
                        handles_retry = set(driver.window_handles)
                        if _click_facebook_login_button(driver, region_name):
                            return _handle_facebook_popup(
                                driver, fb_uid, fb_password, handles_retry, shopee_handle,
                                hotmail_email, hotmail_password, recovery_email, new_hotmail_pass,
                                region_name=region_name,
                                _retry_depth=_retry_depth + 1,
                            )
            elif not unlocked:
                try:
                    if fb_popup_handle in driver.window_handles and len(driver.window_handles) > 1:
                        driver.close()
                except Exception:
                    pass
                try:
                    driver.switch_to.window(shopee_handle)
                except Exception:
                    pass
                return False

        # Kiểm tra cần nhập credentials không
        email_input = wait_for_element(
            driver, By.ID, "email", timeout=3, condition="visible",
        )
        if email_input:
            logger.info("Popup FB yêu cầu đăng nhập")
            safe_send_keys(email_input, fb_uid, delay=0.5)
            pass_input = wait_for_element(
                driver, By.ID, "pass", timeout=3, condition="visible",
            )
            if pass_input:
                safe_send_keys(pass_input, fb_password, delay=0.5)
            login_btn = wait_for_element(
                driver, By.CSS_SELECTOR,
                "button[name='login'], #loginbutton",
                timeout=3, condition="clickable",
            )
            if login_btn:
                safe_click(login_btn, delay=5.0)
                time.sleep(3)

        # Xử lý tuần tự các bước trong popup Facebook OAuth (Continue as / Tiếp tục dưới tên -> Tiếp -> Xong -> OK)
        _click_fb_oauth_steps(driver, fb_popup_handle)

        # Chờ popup tự đóng (tối đa 10s)
        popup_closed = False
        for _ in range(10):
            if fb_popup_handle not in driver.window_handles:
                logger.info("Popup Facebook đã tự đóng.")
                popup_closed = True
                break
            time.sleep(1)

        if not popup_closed and fb_popup_handle in driver.window_handles and len(driver.window_handles) > 1:
            try:
                driver.switch_to.window(fb_popup_handle)
                driver.close()
            except Exception:
                pass

        # Quay lại tab Shopee
        try:
            driver.switch_to.window(shopee_handle)
            logger.info("Đã quay lại tab Shopee")
        except Exception:
            for h in driver.window_handles:
                driver.switch_to.window(h)
                if "shopee" in driver.current_url.lower():
                    break

        return popup_closed or "buyer/login" not in (driver.current_url or "").lower() or bool(_check_shopee_logged_in_user(driver))

    else:
        # Không có popup → có thể redirect flow hoặc tự động approve
        logger.info("Không có popup FB riêng, kiểm tra redirect...")
        time.sleep(5)

        # Quay lại tab Shopee
        time.sleep(3)
        handles = driver.window_handles
        for handle in handles:
            driver.switch_to.window(handle)
            if "shopee" in driver.current_url.lower():
                logger.info("Đã quay lại tab Shopee")
                break

        cur_after = (driver.current_url or "").lower()
        return ("shopee." in cur_after and "buyer/login" not in cur_after and "verify/" not in cur_after) or bool(_check_shopee_logged_in_user(driver))


def _click_google_login_button(driver: WebDriver, region_name: str = "Shopee.PH") -> bool:
    """
    Tìm và click nút đăng nhập bằng Google trên trang Shopee Login.
    """
    logger.info("Đang tìm nút 'Google' trên Shopee Login...")

    _wait_for_captcha(driver)
    if region_name in ("Shopee MY", "Shopee ID", "Shopee TH"):
        _select_shopee_english_language(driver, region_name)

    if _is_shopee_captcha_or_blocked(driver) or _check_shopee_logged_in_user(driver):
        return False

    selectors = [
        (
            By.XPATH,
            "//button[contains(., 'Google') and not(contains(., 'Google Play')) and not(contains(., 'Play Store'))]",
        ),
        (By.CSS_SELECTOR, ".social-login-btn--google"),
        (By.CSS_SELECTOR, ".social-login__btn--google"),
        (By.CSS_SELECTOR, "[data-net='google']"),
        (By.CSS_SELECTOR, "[aria-label*='Google']"),
        (
            By.XPATH,
            "//*[@role='button'][contains(., 'Google') and not(contains(., 'Google Play'))]",
        ),
        (
            By.XPATH,
            "//div[normalize-space()='Google' and not(ancestor::footer)]",
        ),
    ]

    for by, value in selectors:
        if _is_shopee_captcha_or_blocked(driver) or _check_shopee_logged_in_user(driver):
            return False
        try:
            btn = wait_for_element(driver, by, value, timeout=5, condition="clickable")
            if btn:
                btn_text = (btn.text or "").strip()
                if "google play" in btn_text.lower():
                    continue
                logger.info(f"Tìm thấy nút Google: '{btn_text or 'Google'}' (selector: {value})")
                try:
                    actions = ActionChains(driver)
                    body_el = driver.find_element(By.TAG_NAME, "body")
                    actions.move_to_element_with_offset(body_el, random.randint(-120, 120), random.randint(-80, 80))
                    actions.pause(random.uniform(0.25, 0.45))
                    actions.move_to_element_with_offset(btn, random.randint(-12, 12), random.randint(-5, 5))
                    actions.pause(random.uniform(0.3, 0.6))
                    actions.click()
                    actions.perform()
                    time.sleep(3.0)
                    logger.info("Đã click nút Google (ActionChains)")
                    return True
                except Exception:
                    if safe_click(btn, delay=3.0):
                        logger.info("Đã click nút Google")
                        return True
        except Exception:
            continue

    logger.error("Không tìm thấy nút 'Google' trên trang Shopee")
    return False


def _complete_shopee_social_signup_if_prompted(driver: WebDriver) -> None:
    """
    Sau khi Google OAuth đóng popup, một số tài khoản mới trên Shopee hiện hộp thoại xác nhận
    Marketing/Policies ('Accept' / 'Agree' / 'ยอมรับ') hoặc màn hình xác nhận tạo tài khoản
    (Create Account / Sign Up / Continue - KHÔNG phải xác minh SĐT).
    """
    if _accept_shopee_consent_modal_if_present(driver):
        time.sleep(1.0)
    driver.implicitly_wait(0)
    try:
        if _is_shopee_phone_verification(driver):
            return
        cur_u = (driver.current_url or "").lower()
        if "signup" not in cur_u and "register" not in cur_u and "social" not in cur_u:
            return
        btns = [
            b for b in driver.find_elements(
                By.XPATH,
                "//button[normalize-space()='Create Account' or normalize-space()='Sign Up' or normalize-space()='Continue' or normalize-space()='Confirm'"
                " or normalize-space()='Buat Akun' or normalize-space()='Lanjutkan' or normalize-space()='Teruskan'"
                " or normalize-space()='Tạo tài khoản' or normalize-space()='Đăng ký' or normalize-space()='Tiếp tục' or normalize-space()='Xác nhận' or normalize-space()='Hoàn tất']",
            )
            if b.is_displayed() and b.is_enabled()
        ]
        if btns:
            lbl = (btns[0].text or "").strip()
            logger.info(f"Bấm xác nhận hoàn tất đăng ký Shopee qua Google ('{lbl}')...")
            if not safe_click(btns[0], delay=3.0):
                driver.execute_script("arguments[0].click();", btns[0])
                time.sleep(3.0)
    except Exception:
        pass
    finally:
        try:
            driver.implicitly_wait(5)
        except Exception:
            pass


def _handle_google_popup(
    driver: WebDriver,
    gmail_email: str,
    gmail_password: str = "",
    handles_before_click: set = None,
    shopee_handle: str = None,
    recovery_email: str = "",
    twofa_secret: str = "",
) -> bool:
    """
    Xử lý popup Google OAuth khi bấm đăng nhập Shopee bằng Google:
      1. Chọn tài khoản Gmail đã đăng nhập sẵn (Choose an account) hoặc nhập Email + Password + 2FA.
      2. Bấm Continue / Tiếp tục / Allow / Cho phép trên màn hình cấp quyền Shopee.
      3. Chờ popup tự đóng và quay về tab Shopee.
    """
    gmail_clean = (gmail_email or "").strip()
    gmail_low = gmail_clean.lower()
    logger.info(f"Đang xử lý popup Google OAuth ({gmail_clean})...")

    if not shopee_handle:
        shopee_handle = driver.current_window_handle
    if not handles_before_click:
        handles_before_click = {shopee_handle}

    google_popup_handle = None
    same_tab_redirect = False

    for attempt_idx in range(15):
        time.sleep(1)
        check_browser_alive(driver)
        current_handles = set(driver.window_handles)
        new_handles = current_handles - handles_before_click
        if new_handles:
            for handle in new_handles:
                try:
                    driver.switch_to.window(handle)
                    cur_url = (driver.current_url or "").lower()
                    if "google.com" in cur_url or "youtube.com" in cur_url or cur_url.startswith("about:blank"):
                        google_popup_handle = handle
                        logger.info(f"Phát hiện popup Google OAuth: {driver.current_url[:80]}")
                        break
                except Exception:
                    continue
            if google_popup_handle:
                break
        else:
            try:
                driver.switch_to.window(shopee_handle)
                cur_main = (driver.current_url or "").lower()
                if "accounts.google.com" in cur_main:
                    google_popup_handle = shopee_handle
                    same_tab_redirect = True
                    logger.info(f"Phát hiện Google OAuth mở trực tiếp trên tab hiện tại: {driver.current_url[:80]}")
                    break
                if "buyer/login" not in cur_main and "verify/" not in cur_main and _check_shopee_logged_in_user(driver):
                    logger.info("✅ Shopee đã tự động đăng nhập bằng Google không cần popup!")
                    return True
                # Nếu Shopee bật slider captcha ngay sau khi bấm nút Google (trước khi mở popup) -> chờ người dùng giải!
                has_cap_before_popup = (
                    "verify/captcha" in cur_main
                    or "verify/traffic" in cur_main
                    or bool(driver.execute_script(
                        """
                        const t = (document.body ? document.body.innerText : '').toLowerCase();
                        if (t.includes('verify to continue') || t.includes('slide to complete')
                            || t.includes('xác minh để tiếp tục') || t.includes('kéo thanh trượt')) return true;
                        return Boolean(document.querySelector(
                            '[id*="captchaMask"], [id*="puzzleContainer"], [id*="NEW_CAPTCHA"], '
                            + 'canvas[draggable="true"], img[draggable="true"], iframe[src*="captcha"]'
                        ));
                        """
                    ))
                )
                if has_cap_before_popup:
                    logger.info("⚠️ Shopee bật Captcha ngay khi bấm Google -> Chờ giải Captcha trước khi mở popup...")
                    if not _wait_for_captcha(driver):
                        return False
                    # Sau khi giải captcha xong, kiểm tra popup đã tự mở hay đã login chưa
                    cur_after_cap = (driver.current_url or "").lower()
                    if ("shopee." in cur_after_cap and "buyer/login" not in cur_after_cap and "verify/" not in cur_after_cap) or _check_shopee_logged_in_user(driver):
                        return True
                    new_after_cap = set(driver.window_handles) - handles_before_click
                    if new_after_cap:
                        continue
            except (BrowserClosedError, LoginFailedError):
                raise
            except Exception:
                pass

            if attempt_idx in (4, 8):
                try:
                    driver.switch_to.window(shopee_handle)
                    g_btns = [
                        b for b in driver.find_elements(
                            By.XPATH,
                            "//button[contains(., 'Google') and not(contains(., 'Google Play'))]",
                        )
                        if b.is_displayed()
                    ]
                    if g_btns:
                        logger.info("Popup Google chưa mở, click lại nút <button>Google</button>...")
                        safe_click(g_btns[0], delay=1.5)
                except BrowserClosedError:
                    raise
                except Exception:
                    pass

    if not google_popup_handle:
        logger.warning("Không thấy popup Google OAuth mở ra, kiểm tra lại trạng thái tab Shopee...")
        ensure_valid_window(driver, preferred_handle=shopee_handle, url_hint="shopee")
        _wait_for_captcha(driver)
        time.sleep(3)
        cur_now = (driver.current_url or "").lower()
        return (
            ("buyer/login" not in cur_now and "verify/" not in cur_now)
            or bool(_check_shopee_logged_in_user(driver))
            or "verify/captcha" in cur_now
        )

    def _popup_already_closed_cleanly() -> bool:
        if same_tab_redirect:
            return False
        try:
            handles_now = driver.window_handles
            return bool(handles_now) and (google_popup_handle not in handles_now)
        except Exception:
            return False

    account_selected = False
    popup_closed_in_loop = False
    for round_idx in range(25):
        check_browser_alive(driver)
        if _popup_already_closed_cleanly():
            logger.info("Popup Google OAuth đã tự đóng.")
            popup_closed_in_loop = True
            break

        try:
            driver.switch_to.window(google_popup_handle)
            cur_u = (driver.current_url or "").lower()
            if same_tab_redirect and "shopee." in cur_u and "accounts.google.com" not in cur_u:
                logger.info("Đã hoàn tất Google OAuth và quay lại Shopee.")
                popup_closed_in_loop = True
                break
        except Exception:
            if _popup_already_closed_cleanly():
                logger.info("Popup Google OAuth đã tự đóng.")
                popup_closed_in_loop = True
            break

        driver.implicitly_wait(0)
        try:
            # 1. Màn hình 'Choose an account' (Chọn tài khoản Google)
            if not account_selected:
                tiles = []
                if gmail_low:
                    tiles = [
                        el for el in driver.find_elements(
                            By.XPATH,
                            f"//*[@data-identifier='{gmail_low}' or @data-email='{gmail_low}']"
                            f" | //li[.//*[contains(translate(normalize-space(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{gmail_low}')]]",
                        )
                        if el.is_displayed()
                    ]
                if not tiles:
                    # Nếu chỉ có 1 tài khoản Google duy nhất trong profile thì chọn luôn
                    all_tiles = [
                        el for el in driver.find_elements(By.CSS_SELECTOR, "[data-identifier]")
                        if el.is_displayed() and (el.get_attribute("data-identifier") or "").strip()
                    ]
                    if len(all_tiles) == 1:
                        tiles = all_tiles

                if tiles:
                    try:
                        from modules.gmail_login import _wait_google_page_fully_loaded
                        _wait_google_page_fully_loaded(driver, timeout=18.0)
                    except Exception:
                        pass
                    ident = (tiles[0].get_attribute("data-identifier") or gmail_clean).strip()
                    logger.info(f"Chọn tài khoản Google trong popup: {ident}")
                    if not safe_click(tiles[0], delay=2.5):
                        if _popup_already_closed_cleanly():
                            logger.info("Popup Google OAuth đã tự đóng sau khi chọn tài khoản.")
                            popup_closed_in_loop = True
                            break
                        driver.execute_script("arguments[0].click();", tiles[0])
                        time.sleep(2.5)
                    account_selected = True
                    continue

                use_other = [
                    el for el in driver.find_elements(
                        By.XPATH,
                        "//*[contains(normalize-space(), 'Use another account') or contains(normalize-space(), 'Sử dụng một tài khoản khác')]",
                    )
                    if el.is_displayed()
                ]
                email_vis = [
                    el for el in driver.find_elements(By.CSS_SELECTOR, "input#identifierId, input[type='email']")
                    if el.is_displayed()
                ]
                if use_other and not email_vis:
                    if not safe_click(use_other[-1], delay=2.0):
                        if _popup_already_closed_cleanly():
                            popup_closed_in_loop = True
                            break
                        driver.execute_script("arguments[0].click();", use_other[-1])
                        time.sleep(2.0)
                    continue

            # 2. Ô nhập Email Google (nếu chưa đăng nhập sẵn)
            email_inps = [
                el for el in driver.find_elements(By.CSS_SELECTOR, "input#identifierId, input[type='email']")
                if el.is_displayed()
            ]
            if email_inps and gmail_clean:
                logger.info(f"Popup Google yêu cầu nhập email: {gmail_clean}")
                try:
                    from modules.gmail_login import _wait_google_signin_fully_loaded, _human_type_google_input
                    _wait_google_signin_fully_loaded(driver, label="Popup Google Email", timeout=15.0, settle_seconds=2.0)
                    _human_type_google_input(email_inps[0], gmail_clean, post_delay=0.8)
                except Exception:
                    safe_send_keys(email_inps[0], gmail_clean, delay=0.6)
                next_btns = [
                    b for b in driver.find_elements(By.CSS_SELECTOR, "#identifierNext button, #identifierNext")
                    if b.is_displayed()
                ]
                if next_btns:
                    safe_click(next_btns[0], delay=2.5)
                else:
                    email_inps[0].send_keys(Keys.RETURN)
                    time.sleep(2.5)
                account_selected = True
                continue

            # 3. Ô nhập Password Google
            pwd_inps = [
                el for el in driver.find_elements(By.CSS_SELECTOR, "input[name='Passwd'], input[type='password']")
                if el.is_displayed()
            ]
            if pwd_inps and gmail_password:
                logger.info("Popup Google yêu cầu nhập mật khẩu...")
                try:
                    from modules.gmail_login import _wait_google_signin_fully_loaded, _human_type_google_input
                    _wait_google_signin_fully_loaded(driver, label="Popup Google Password", timeout=15.0, settle_seconds=2.0)
                    _human_type_google_input(pwd_inps[0], gmail_password, post_delay=0.8)
                except Exception:
                    safe_send_keys(pwd_inps[0], gmail_password, delay=0.6)
                pwd_next = [
                    b for b in driver.find_elements(By.CSS_SELECTOR, "#passwordNext button, #passwordNext")
                    if b.is_displayed()
                ]
                if pwd_next:
                    safe_click(pwd_next[0], delay=3.0)
                else:
                    pwd_inps[0].send_keys(Keys.RETURN)
                    time.sleep(3.0)
                continue

            # 4. Ô nhập 2FA TOTP (nếu có)
            totp_inps = [
                el for el in driver.find_elements(By.CSS_SELECTOR, "input#totpPin, input[name='totpPin']")
                if el.is_displayed()
            ]
            if totp_inps and twofa_secret:
                rem = get_remaining_seconds(twofa_secret)
                if rem < 5:
                    time.sleep(rem + 1)
                code = generate_2fa_code(twofa_secret)
                safe_send_keys(totp_inps[0], code, delay=0.6)
                totp_inps[0].send_keys(Keys.RETURN)
                time.sleep(2.5)
                continue

            # 5. Nút cấp quyền OAuth ('Continue' / 'Tiếp tục' / 'Allow' / 'Cho phép' / 'Confirm')
            consent_btns = [
                b for b in driver.find_elements(
                    By.XPATH,
                    "//button["
                    "(.//span[normalize-space()='Continue' or normalize-space()='Tiếp tục' or normalize-space()='Allow' or normalize-space()='Cho phép'"
                    " or normalize-space()='Lanjutkan' or normalize-space()='Teruskan' or normalize-space()='Confirm' or normalize-space()='Xác nhận']"
                    " or normalize-space()='Continue' or normalize-space()='Tiếp tục' or normalize-space()='Allow' or normalize-space()='Cho phép')"
                    " and not(contains(., 'Cancel')) and not(contains(., 'Hủy')) and not(contains(., 'Back')) and not(contains(., 'Quay lại'))"
                    "]"
                    " | //div[@id='submit_approve_access']//button",
                )
                if b.is_displayed() and b.is_enabled()
            ]
            if consent_btns:
                target_b = consent_btns[-1]
                lbl = (target_b.text or "Continue").strip()
                logger.info(f"Click nút xác nhận Google OAuth: '{lbl}'")
                if not safe_click(target_b, delay=2.5):
                    if _popup_already_closed_cleanly():
                        logger.info("Popup Google OAuth đã tự đóng ngay sau khi bấm xác nhận.")
                        popup_closed_in_loop = True
                        break
                    driver.execute_script("arguments[0].click();", target_b)
                    time.sleep(2.5)
                continue

        except BrowserClosedError:
            if _popup_already_closed_cleanly():
                logger.info("Popup Google OAuth đã tự đóng (trình duyệt chính vẫn đang mở).")
                popup_closed_in_loop = True
                break
            raise
        except Exception as e:
            if _popup_already_closed_cleanly():
                logger.info("Popup Google OAuth đã tự đóng giữa thao tác (trình duyệt chính vẫn đang mở).")
                popup_closed_in_loop = True
                break
            if is_browser_closed_exception(e, driver):
                raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
            logger.debug(f"Google popup round {round_idx} check: {e}")
        finally:
            try:
                if not _popup_already_closed_cleanly():
                    driver.implicitly_wait(5)
            except Exception:
                pass

        time.sleep(1.5)

    # Chờ popup tự đóng thêm tối đa 12s
    popup_closed = same_tab_redirect or popup_closed_in_loop
    if not same_tab_redirect:
        if not popup_closed:
            for _ in range(12):
                check_browser_alive(driver)
                if google_popup_handle not in driver.window_handles:
                    logger.info("Popup Google OAuth đã tự đóng.")
                    popup_closed = True
                    break
                time.sleep(1)

        if not popup_closed and google_popup_handle in driver.window_handles and len(driver.window_handles) > 1:
            try:
                driver.switch_to.window(google_popup_handle)
                driver.close()
            except Exception:
                pass

        ensure_valid_window(driver, preferred_handle=shopee_handle, url_hint="shopee")
        try:
            driver.implicitly_wait(5)
        except Exception:
            pass
        logger.info("Đã quay lại tab Shopee sau Google OAuth")

    time.sleep(2)
    ensure_valid_window(driver, preferred_handle=shopee_handle, url_hint="shopee")
    _complete_shopee_social_signup_if_prompted(driver)
    cur_after = (driver.current_url or "").lower()
    if same_tab_redirect and "accounts.google.com" in cur_after:
        return False
    # Nếu tab Shopee đang hiện captcha xác minh -> KHÔNG báo lỗi sớm, để vòng chờ captcha ở caller xử lý!
    if "verify/captcha" in cur_after or "verify/traffic" in cur_after:
        return True
    try:
        has_cap_now = bool(driver.execute_script(
            """
            const t = (document.body ? document.body.innerText : '').toLowerCase();
            if (t.includes('verify to continue') || t.includes('slide to complete')
                || t.includes('xác minh để tiếp tục') || t.includes('kéo thanh trượt')) return true;
            return Boolean(document.querySelector(
                '[id*="captchaMask"], [id*="puzzleContainer"], [id*="NEW_CAPTCHA"], '
                + 'canvas[draggable="true"], img[draggable="true"], iframe[src*="captcha"]'
            ));
            """
        ))
        if has_cap_now:
            return True
    except Exception:
        pass
    return popup_closed or ("shopee." in cur_after and "buyer/login" not in cur_after and "verify/" not in cur_after) or bool(_check_shopee_logged_in_user(driver))


def _extract_shopee_confirm_link(body_html: str) -> str:
    """Trích xuất link xác nhận (Verify by Email Link) của Shopee từ HTML email (gồm cả link bọc qua SendGrid)."""
    if not body_html:
        return ""

    raw_links = re.findall(r'href=["\'](https?://[^"\']+)["\']', body_html, flags=re.IGNORECASE)
    for raw_link in raw_links:
        link = html.unescape(raw_link).strip()
        low = link.lower()
        if "shp.ee/dlink" in low or "verify/email-link" in low or "dlink" in low:
            return link

    confirm_anchor_texts = {
        "here", "click here", "confirm", "verify", "confirm now", "verify now",
        "di sini", "sini", "klik di sini", "konfirmasi", "sahkan",
        "tại đây", "đây", "bấm vào đây", "xác nhận",
        "ที่นี่", "คลิกที่นี่", "ยืนยัน", "ตกลง",
    }
    anchor_re = re.compile(
        r'<a\b[^>]*href=["\'](https?://[^"\']+)["\'][^>]*>(.*?)</a>',
        flags=re.IGNORECASE | re.DOTALL,
    )
    for m in anchor_re.finditer(body_html):
        link = html.unescape(m.group(1)).strip()
        low = link.lower()
        if any(
            bad in low
            for bad in (
                "help.shopee", "universal-link", "privacy", "terms",
                "tracking.newsletter", "/tracking/click", "unsubscribe", "list-manage",
                "facebook.com", "instagram.com", "twitter.com", "tiktok.com", "youtube.com",
            )
        ):
            continue
        anchor_txt = re.sub(
            r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", m.group(2)))
        ).strip().lower()
        if not anchor_txt or any(bad in anchor_txt for bad in ("privacy", "terms", "help", "support", "http")):
            continue
        if anchor_txt in confirm_anchor_texts:
            ctx_raw = body_html[max(0, m.start() - 220):min(len(body_html), m.end() + 220)]
            ctx_txt = html.unescape(re.sub(r"<[^>]+>", " ", ctx_raw)).lower()
            if (
                any(k in ctx_txt for k in ("confirm", "verify", "click", "password", "xác nhận", "mật khẩu", "konfirmasi", "sahkan", "kata sandi"))
                or "sendgrid.net/ls/click" in low
                or "shopee" in low
            ):
                return link
    return ""


def _get_existing_tempmail_ids(tempmail_address: str) -> set:
    """Lấy danh sách ID các email hiện có trên cả nguyenmaucole.io.vn và fviainboxes.com để tránh đọc lại code/link cũ."""
    addr = (tempmail_address or "").strip().lower()
    if not addr or "@" not in addr:
        return set()
    prefix, dom = addr.split("@", 1)
    seen = set()

    # 1. Snapshot nguyenmaucole.io.vn
    nmc_addr = f"{prefix}@nguyenmaucole.io.vn"
    nmc_url = f"https://tempmail-backend.thincole.workers.dev/api/emails?address={urllib.parse.quote(nmc_addr)}"
    try:
        req = urllib.request.Request(nmc_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        if isinstance(data, list):
            for m in data:
                if isinstance(m, dict) and m.get("id") is not None:
                    seen.add(f"nmc:{m.get('id')}")
                    seen.add(m.get("id"))
    except Exception:
        pass

    # 2. Snapshot fviainboxes.com (bỏ qua nếu là hộp chung admin@nguyenmaucole.io.vn)
    if prefix != "admin":
        fvia_dom = dom if "fvia" in dom or "dropinboxes" in dom else "fviainboxes.com"
        try:
            resp = requests.get(
                "https://fviainboxes.com/messages",
                params={"username": prefix, "domain": fvia_dom},
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=8,
            )
            if resp.status_code == 200:
                for msg in (resp.json().get("result") or []):
                    if isinstance(msg, dict) and msg.get("id") is not None:
                        seen.add(f"fvia:{msg.get('id')}")
        except Exception:
            pass

    # 3. Snapshot hộp thư chung (admin@nguyenmaucole.io.vn) TRƯỚC khi bấm gửi OTP/link
    # để KHÔNG bị bỏ sót thư đến nhanh (1-2s) khi _fetch_shopee_email_otp/_link chạy sau đó.
    if bool(getattr(config, "SHARED_MAILBOX_ENABLED", True)):
        shared_box = str(getattr(config, "SHARED_MAILBOX", "admin@nguyenmaucole.io.vn") or "").strip()
        if shared_box:
            try:
                from modules import shared_mailbox
                for sid in shared_mailbox.snapshot_ids((shared_box,)):
                    seen.add(f"shared:{sid}")
            except Exception:
                pass

    return seen


def _resolve_tempmail_address(
    forward_email: str = "",
    fallback_email: str = "",
    forwarding_domain: str = "nguyenmaucole.io.vn",
) -> str:
    """Ưu tiên email Forwarding đầy đủ (từ Cột H / Gmail Forwarding / địa chỉ cố định như admin@nguyenmaucole.io.vn); fallback về <prefix>@<forwarding_domain>."""
    fwd = (forward_email or "").strip().lower()
    if fwd and "@" in fwd:
        return fwd
    dom = (forwarding_domain or "nguyenmaucole.io.vn").strip().lstrip("@").lower()
    if "@" in dom:
        return dom
    prefix = (fallback_email or "").split("@")[0].strip().lower()
    return f"{prefix}@{dom}" if prefix else ""


def _nmc_sender_matches_expected(
    sender: str,
    body_html: str,
    expected_account_emails: Optional[List[str]] = None,
    subject: str = "",
) -> Optional[bool]:
    """
    Kiểm tra email forward qua Gmail (+caf_=...), Hotmail (+SRS=...) hoặc hộp chung ([prefix@...])
    có khớp tài khoản đang xử lý không:
      - True: khớp chính xác prefix/email tài khoản đang xử lý
      - None: email gửi thẳng (không có nhãn chủ tài khoản) hoặc không truyền expected_account_emails
      - False: có nhãn forward thuộc tài khoản khác (tránh luồng song song lấy nhầm OTP/link)
    """
    exp_emails = {e.strip().lower() for e in (expected_account_emails or []) if e and "@" in e}
    exp_prefixes = {e.split("@", 1)[0] for e in exp_emails if e.split("@", 1)[0]}
    if not exp_prefixes:
        return None
    s_low = (sender or "").strip().lower()
    b_low = (body_html or "").lower()
    subj_low = (subject or "").strip().lower()

    # 1. Gmail (+caf_=) hoặc Hotmail/Outlook (+srs=) envelope sender
    for sep in ("+caf_=", "+srs="):
        if sep in s_low:
            fwd_prefix = s_low.split(sep, 1)[0].strip().lower()
            if fwd_prefix in exp_prefixes:
                return True
            if any(e in b_low for e in exp_emails):
                return True
            return False

    # 2. Nhãn hộp thư gốc ở đầu tiêu đề: "[prefix@domain] ..."
    m_tag = re.search(r"\[([a-z0-9._%+\-]+)@[^\]]+\]", subj_low)
    if m_tag:
        tag_prefix = m_tag.group(1).strip().lower()
        if tag_prefix in exp_prefixes:
            return True
        if any(e in b_low for e in exp_emails):
            return True
        return False

    return None


def _html_to_plain_for_otp(body_html: str) -> str:
    """Loại bỏ <style>/<script>, giải mã HTML entity và chuẩn hoá khoảng trắng trước khi quét OTP."""
    if not body_html:
        return ""
    cleaned = re.sub(r"<(style|script)\b[^>]*>.*?</\1>", " ", body_html, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _is_google_hosted_email(email_addr: str) -> bool:
    """Nhận diện email Gmail hoặc Google Workspace (loại trừ Hotmail/Outlook/Live/MSN và tempmail)."""
    low = (email_addr or "").strip().lower()
    if "@" not in low:
        return False
    dom = low.split("@", 1)[1]
    non_google = (
        "hotmail.", "outlook.", "live.", "msn.",
        "nguyenmaucole.io.vn", "fviainboxes.com", "dropinboxes.com",
        "fviamail.work", "knmcadibav.com", "boxfi.uk", "getnada.com", "guerrillamail.",
    )
    return not any(dom == ng.rstrip(".") or dom.startswith(ng) for ng in non_google)


def _check_nmc_for_shopee_otp(
    prefix: str,
    seen_ids: set,
    expected_account_emails: Optional[List[str]] = None,
    allow_foreign_caf: bool = False,
) -> str:
    """Kiểm tra hộp thư nguyenmaucole.io.vn tìm mã OTP 6 chữ số của Shopee."""
    nmc_addr = f"{prefix}@nguyenmaucole.io.vn"
    api_url = f"https://tempmail-backend.thincole.workers.dev/api/emails?address={urllib.parse.quote(nmc_addr)}"
    has_expected = bool([e for e in (expected_account_emails or []) if e and "@" in e])
    effective_allow_foreign = allow_foreign_caf and not has_expected
    try:
        req = urllib.request.Request(api_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        if isinstance(data, list):
            foreign_fallback = ""
            for m in data:
                if not isinstance(m, dict):
                    continue
                msg_id = m.get("id")
                if msg_id in seen_ids or f"nmc:{msg_id}" in seen_ids:
                    continue
                subj = (m.get("subject") or "").lower()
                sender = (m.get("sender") or "").lower()
                body_html = m.get("body_html") or m.get("body") or m.get("body_text") or ""
                body_low = body_html.lower()
                is_shopee_mail = (
                    "shopee" in subj
                    or "shopee" in sender
                    or "shopee" in body_low
                    or any(
                        k in subj
                        for k in (
                            "verification", "kode", "mã xác minh", "xác minh", "otp",
                            "การย", "ยืนยัน", "รหัส",
                        )
                    )
                )
                if is_shopee_mail:
                    owner_match = _nmc_sender_matches_expected(sender, body_html, expected_account_emails, subject=subj)
                    if owner_match is False and not effective_allow_foreign:
                        if prefix != "admin":
                            seen_ids.add(f"nmc:{msg_id}")
                        continue
                    text = _html_to_plain_for_otp(body_html)
                    codes = re.findall(r"(?<!#)\b(\d{6})\b", text)
                    if not codes:
                        # Mã có thể bị tách từng ô: "5 8 3 4 8 2" -> ghép lại (chỉ nhận dấu cách/tab giữa TỪNG chữ số, tránh khớp ngày '20-12-2026')
                        for mt in re.finditer(r"(?<!\d)(\d(?:[ \t]{1,2}\d){5})(?!\d)", text):
                            joined = re.sub(r"\D", "", mt.group(1))
                            if len(joined) == 6:
                                codes = [joined]
                                logger.info(f"🔢 Mã OTP tách rời trong mail -> ghép lại: {joined}")
                                break
                    if codes:
                        seen_ids.add(f"nmc:{msg_id}")
                        if owner_match is False:
                            if not foreign_fallback:
                                foreign_fallback = codes[0]
                            continue
                        logger.info(f"✅ Đã lấy được mã OTP Shopee từ {nmc_addr}: {codes[0]}")
                        return codes[0]
                seen_ids.add(f"nmc:{msg_id}")
            if effective_allow_foreign and foreign_fallback:
                logger.info(f"✅ Đã lấy được mã OTP Shopee từ {nmc_addr} (fallback): {foreign_fallback}")
                return foreign_fallback
    except Exception as e:
        logger.debug(f"Lỗi gọi API nguyenmaucole.io.vn: {e}")
    return ""


def _check_fvia_for_shopee_otp(prefix: str, fvia_dom: str, seen_ids: set) -> Tuple[str, bool]:
    """
    Kiểm tra hộp thư fviainboxes.com tìm mã OTP 6 chữ số của Shopee.
    Trả về (otp_code, need_browser_turnstile).
    """
    full_addr = f"{prefix}@{fvia_dom}"
    try:
        resp = requests.get(
            "https://fviainboxes.com/messages",
            params={"username": prefix, "domain": fvia_dom},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=10,
        )
        if resp.status_code == 403:
            return "", True
        if resp.status_code == 200:
            messages = resp.json().get("result") or []
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                msg_id = str(msg.get("id", ""))
                if not msg_id or f"fvia:{msg_id}" in seen_ids or msg_id in seen_ids:
                    continue
                subj = str(msg.get("subject") or "").lower()
                sender = str(msg.get("from") or msg.get("sender") or "").lower()
                if any(k in subj for k in ("shopee", "verification", "kode", "code", "mã xác minh", "xác minh", "otp", "การย", "ยืนยัน", "รหัส")) or "shopee" in sender:
                    body_resp = requests.get(
                        "https://fviainboxes.com/message",
                        params={"username": prefix, "domain": fvia_dom, "id": msg_id},
                        headers={"User-Agent": "Mozilla/5.0"},
                        timeout=10,
                    )
                    if body_resp.status_code != 200:
                        continue
                    try:
                        raw_json = body_resp.json()
                        if isinstance(raw_json, str):
                            body_html = raw_json
                        elif isinstance(raw_json, dict):
                            body_html = str(raw_json.get("result", "") or "")
                        else:
                            body_html = body_resp.text
                    except Exception:
                        body_html = body_resp.text
                    text = _html_to_plain_for_otp(body_html)
                    codes = re.findall(r"(?<!#)\b(\d{6})\b", text + " " + subj)
                    if codes:
                        seen_ids.add(f"fvia:{msg_id}")
                        logger.info(f"✅ Đã lấy được mã OTP Shopee từ {full_addr}: {codes[0]}")
                        return codes[0], False
                seen_ids.add(f"fvia:{msg_id}")
    except Exception as e:
        logger.debug(f"Lỗi gọi API fviainboxes.com: {e}")
    return "", False


def _fetch_fvia_browser_content(driver: WebDriver, prefix: str, fvia_dom: str, mode: str = "otp") -> str:
    """Fallback mở tab https://fviainboxes.com/ trên trình duyệt để lấy mã OTP hoặc link Shopee khi API bật Turnstile."""
    logger.info(f"Mở tab https://fviainboxes.com/ trên trình duyệt để lấy {mode.upper()} Shopee cho {prefix}@{fvia_dom}...")
    main_handle = driver.current_window_handle
    try:
        driver.switch_to.new_window("tab")
        driver.get("https://fviainboxes.com/")
        wait_for_page_load(driver, timeout=15)
        time.sleep(2)

        user_inp = wait_for_element(
            driver,
            By.CSS_SELECTOR,
            "input#username, input[name='username'], input[placeholder*='username']",
            timeout=10,
            condition="visible",
        )
        if user_inp:
            safe_send_keys(user_inp, prefix, delay=0.5)
            try:
                domain_btn = wait_for_element(
                    driver,
                    By.CSS_SELECTOR,
                    "button[id^='headlessui-listbox-button'], button[aria-haspopup='listbox']",
                    timeout=3,
                    condition="clickable",
                )
                if domain_btn and fvia_dom not in (domain_btn.text or "").lower():
                    if not safe_click(domain_btn, delay=0.8):
                        driver.execute_script("arguments[0].click();", domain_btn)
                        time.sleep(0.8)
                    opt = wait_for_element(
                        driver,
                        By.XPATH,
                        f"//li[contains(normalize-space(), '{fvia_dom}')] | //*[@role='option'][contains(normalize-space(), '{fvia_dom}')]",
                        timeout=3,
                        condition="clickable",
                    )
                    if opt:
                        if not safe_click(opt, delay=0.8):
                            driver.execute_script("arguments[0].click();", opt)
                            time.sleep(0.8)
            except Exception:
                pass

            get_btn = wait_for_element(driver, By.XPATH, "//button[contains(., 'Get Email')]", timeout=5, condition="clickable")
            if get_btn:
                safe_click(get_btn, delay=3.0)

            for _ in range(10):
                mail_items = [
                    el for el in driver.find_elements(By.CSS_SELECTOR, "ul li.group, main ul li")
                    if el.is_displayed() and ("shopee" in (el.text or "").lower() or "verification" in (el.text or "").lower())
                ]
                target_item = mail_items[0] if mail_items else wait_for_element(
                    driver, By.CSS_SELECTOR, "ul li.group, main ul li", timeout=3, condition="clickable"
                )
                if target_item:
                    safe_click(target_item, delay=2.0)
                    iframe_el = wait_for_element(
                        driver, By.CSS_SELECTOR, "iframe[title='Email content'], article iframe, iframe",
                        timeout=5, condition="presence",
                    )
                    if iframe_el:
                        srcdoc = iframe_el.get_attribute("srcdoc") or ""
                        if not srcdoc:
                            try:
                                driver.switch_to.frame(iframe_el)
                                srcdoc = driver.page_source or driver.find_element(By.TAG_NAME, "body").text
                                driver.switch_to.default_content()
                            except Exception:
                                driver.switch_to.default_content()
                        if mode == "link":
                            link = _extract_shopee_confirm_link(srcdoc)
                            if link:
                                logger.info(f"✅ Đã lấy được link xác nhận Shopee từ UI fviainboxes.com: {link}")
                                return link
                        else:
                            text_clean = _html_to_plain_for_otp(srcdoc)
                            codes = re.findall(r"(?<!#)\b(\d{6})\b", text_clean)
                            if codes:
                                logger.info(f"✅ Đã lấy được mã OTP Shopee từ UI fviainboxes.com: {codes[0]}")
                                return codes[0]
                refresh_btn = wait_for_element(driver, By.XPATH, "//button[contains(., 'Get Email')]", timeout=2, condition="clickable")
                if refresh_btn:
                    safe_click(refresh_btn, delay=3.0)
                else:
                    time.sleep(3)
    except BrowserClosedError:
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.warning(f"Fallback UI fviainboxes.com lỗi: {e}")
    finally:
        try:
            if driver.current_window_handle != main_handle and len(driver.window_handles) > 1:
                driver.close()
        except Exception:
            pass
        try:
            driver.switch_to.window(main_handle)
        except Exception:
            pass
    return ""


def _fetch_shopee_email_otp(
    driver: WebDriver,
    tempmail_address: str,
    seen_ids: set = None,
    timeout: int = 180,
    expected_account_emails: Optional[List[str]] = None,
    explicit_address: bool = False,
) -> str:
    """
    Lấy mã OTP 6 chữ số của Shopee từ hộp thư chuyển tiếp (@nguyenmaucole.io.vn hoặc @fviainboxes.com).
    Tự động kiểm tra cả domain chính lẫn domain phụ để tránh trượt mã nếu mail được forward sang bên còn lại.
    """
    addr = tempmail_address.strip().lower()
    prefix, dom = addr.split("@", 1) if "@" in addr else (addr, "nguyenmaucole.io.vn")
    is_fvia_primary = "fvia" in dom or "dropinboxes" in dom
    fvia_dom = dom if is_fvia_primary else "fviainboxes.com"
    if seen_ids is None:
        seen_ids = set()

    logger.info(f"Đang lấy mã OTP Shopee từ {addr} (tối đa {timeout}s)...")

    # ƯU TIÊN 1: đọc thẳng hộp thư Gmail của chính tài khoản (không cần forwarding).
    # Lý do: tenant Google Workspace của 2anh18.online chặn forwarding ra ngoài, nên hộp thư
    # chuyển tiếp không bao giờ nhận được thư; trong khi tool đã đăng nhập được Gmail.
    gmail_account = ""
    for candidate in (expected_account_emails or []):
        low = (candidate or "").strip().lower()
        if _is_google_hosted_email(low):
            gmail_account = low
            break
    # Nếu dòng đã có địa chỉ forwarding ở cột H -> đọc chính hộp đó TRƯỚC (bỏ qua Gmail riêng),
    # vì thư OTP của mọi thị trường đều được chuyển về đó.
    if explicit_address and tempmail_address and "@" in tempmail_address:
        logger.info(f"📮 Dùng địa chỉ cột H để lấy OTP: {tempmail_address}")
    elif gmail_account and bool(getattr(config, "GMAIL_INBOX_FIRST", True)):
        try:
            from modules import gmail_inbox_reader
            direct = gmail_inbox_reader.read_in_new_tab(
                driver,
                queries=("in:inbox", "from:shopee", "in:anywhere from:shopee"),
                timeout=min(45, timeout),
                require_subject=("otp", "verification code", "mã xác minh", "code",
                                "verification", "email verification", "การย", "ยืนยัน", "รหัส"),
                want="code",
                sender_keywords=("shopee",),
            )
            if direct and direct.code:
                logger.info(f"✅ OTP Shopee lấy TRỰC TIẾP từ hộp thư {gmail_account}: {direct.code}")
                return direct.code
        except BrowserClosedError:
            raise
        except Exception as exc:
            logger.debug(f"Đọc trực tiếp hộp thư Gmail lỗi: {exc}")

    fwd_enabled = _row_fwd_enabled(driver)
    shared_box_enabled = bool(getattr(config, "SHARED_MAILBOX_ENABLED", True))
    shared_box = str(getattr(config, "SHARED_MAILBOX", "admin@nguyenmaucole.io.vn") or "").strip()
    shared_candidates = []
    for _cand in list(expected_account_emails or []) + ([addr] if addr and prefix != "admin" else []):
        _cl = (_cand or "").strip().lower()
        if _cl and "@" in _cl and _cl not in shared_candidates:
            shared_candidates.append(_cl)
    # Dùng lại snapshot shared: đã chụp TRƯỚC khi bấm gửi OTP; KHÔNG chụp lại lúc này kẻo bỏ lỡ thư đến sớm (1-2s).
    shared_seen: set = set()
    for _sid in (seen_ids or set()):
        if isinstance(_sid, str) and _sid.startswith("shared:"):
            try:
                shared_seen.add(int(_sid.split(":", 1)[1]))
            except ValueError:
                pass
        elif isinstance(_sid, int):
            shared_seen.add(_sid)

    start_time = time.time()
    fvia_blocked = False
    fvia_ui_tried = False

    while time.time() - start_time < timeout:
        check_browser_alive(driver)
        elapsed = int(time.time() - start_time)
        allow_foreign_caf = elapsed >= 20

        # ƯU TIÊN 2: hộp thư dùng chung — chỉ gọi API mỗi ~6s cho nhẹ, và chỉ nhận thư <= 15 phút.
        if shared_box_enabled and shared_box and shared_candidates and elapsed % 6 < 3:
            try:
                from modules import shared_mailbox
                for candidate in shared_candidates:
                    value, mail = shared_mailbox.fetch_for_account(
                        candidate,
                        seen_ids=shared_seen,
                        mailboxes=(shared_box,),
                        newer_than=start_time - 60,
                        want="code",
                    )
                    if value:
                        if mail is not None:
                            shared_seen.add(mail.id)
                        logger.info(f"✅ OTP Shopee lấy từ hộp thư chung {shared_box} cho {candidate}: {value}")
                        return value
            except Exception as exc:
                logger.debug(f"Hộp thư chung lỗi: {exc}")

        if not fwd_enabled and not explicit_address:
            if gmail_account:
                try:
                    from modules import gmail_inbox_reader
                    direct = gmail_inbox_reader.read_in_new_tab(
                        driver,
                        queries=("in:inbox", "from:shopee", "in:anywhere from:shopee"),
                        timeout=min(30, max(12, int(timeout - (time.time() - start_time)))),
                        require_subject=("otp", "verification code", "mã xác minh", "code",
                                    "verification", "email verification", "การย", "ยืนยัน", "รหัส"),
                        want="code",
                        sender_keywords=("shopee",),
                    )
                    if direct and direct.code:
                        logger.info(f"✅ OTP Shopee lấy trực tiếp từ Gmail: {direct.code}")
                        return direct.code
                except BrowserClosedError:
                    raise
                except Exception as exc:
                    logger.debug(f"Đọc OTP từ Gmail lỗi: {exc}")
            if not (shared_box_enabled and shared_box and shared_candidates):
                return ""
            time.sleep(3)
            continue

        if is_fvia_primary:
            if not fvia_blocked:
                code, blocked = _check_fvia_for_shopee_otp(prefix, fvia_dom, seen_ids)
                if code:
                    return code
                if blocked:
                    fvia_blocked = True
            if fvia_blocked and not fvia_ui_tried and (time.time() - start_time >= 8):
                fvia_ui_tried = True
                ui_code = _fetch_fvia_browser_content(driver, prefix, fvia_dom, mode="otp")
                if ui_code:
                    return ui_code
            code_alt = _check_nmc_for_shopee_otp(
                prefix,
                seen_ids,
                expected_account_emails=expected_account_emails,
                allow_foreign_caf=allow_foreign_caf,
            )
            if code_alt:
                return code_alt
        else:
            code = _check_nmc_for_shopee_otp(
                prefix,
                seen_ids,
                expected_account_emails=expected_account_emails,
                allow_foreign_caf=allow_foreign_caf,
            )
            if code:
                return code
            if not fvia_blocked and prefix != "admin":
                code_alt, blocked = _check_fvia_for_shopee_otp(prefix, fvia_dom, seen_ids)
                if code_alt:
                    return code_alt
                if blocked:
                    fvia_blocked = True

        if elapsed > 0 and elapsed % 9 == 0:
            logger.info(f"Đang chờ email OTP Shopee gửi về {addr}... ({elapsed}s/{timeout}s)")
        time.sleep(3)

    if is_fvia_primary:
        return _fetch_fvia_browser_content(driver, prefix, fvia_dom, mode="otp")

    # Fallback: mở tab https://mail.nguyenmaucole.io.vn trên trình duyệt
    logger.info("Thử mở tab https://mail.nguyenmaucole.io.vn trên trình duyệt để lấy code...")
    main_handle = driver.current_window_handle
    try:
        driver.switch_to.new_window("tab")
        driver.get("https://mail.nguyenmaucole.io.vn")
        time.sleep(4)
        inp = wait_for_element(driver, By.CSS_SELECTOR, "input[type='text'], input", timeout=5, condition="visible")
        if inp:
            inp.clear()
            inp.send_keys(prefix)
            btns = driver.find_elements(By.TAG_NAME, "button")
            for b in btns:
                if b.is_displayed():
                    b.click()
                    break
            time.sleep(4)
            body_text = driver.find_element(By.TAG_NAME, "body").text
            codes = re.findall(r"\b(\d{6})\b", body_text)
            if codes:
                logger.info(f"✅ Đã lấy được mã OTP Shopee từ UI trình duyệt: {codes[0]}")
                return codes[0]
    except Exception as e:
        logger.warning(f"Fallback UI mail.nguyenmaucole.io.vn lỗi: {e}")
    finally:
        try:
            if driver.current_window_handle != main_handle and len(driver.window_handles) > 1:
                driver.close()
            driver.switch_to.window(main_handle)
        except Exception:
            pass

    return ""


def _get_affiliate_account_setting(driver: WebDriver, affiliate_url: str) -> Tuple[str, str]:
    """
    Truy cập https://affiliate.shopee.ph/account_setting và lấy Username (Cột F) + Affiliate ID (Cột G).
    Ưu tiên click điều hướng nội bộ trong SPA (nếu đang ở affiliate.shopee.*) trước khi dùng URL trực tiếp,
    và dừng báo lỗi rõ ràng nếu Shopee chặn bằng màn hình /verify/captcha ('Please Try Again Later').
    """
    setting_url = f"{affiliate_url.rstrip('/')}/account_setting"
    logger.info(f"Truy cập trang Account Setting: {setting_url}")
    driver.implicitly_wait(0)
    try:
        # Ưu tiên click menu/link nội bộ trong trang affiliate.shopee.* nếu đã có sẵn để giảm nguy cơ reload kích hoạt verify/captcha
        navigated_in_spa = False
        cur_u = (driver.current_url or "").lower()
        if "affiliate.shopee." in cur_u and "account_setting" not in cur_u:
            try:
                spa_links = [
                    el for el in driver.find_elements(
                        By.XPATH,
                        "//a[contains(@href, 'account_setting')] | //*[self::a or self::li or self::div or self::span]["
                        "normalize-space()='Account Setting' or normalize-space()='Account Settings'"
                        " or normalize-space()='Cài đặt tài khoản' or normalize-space()='Thiết lập tài khoản']",
                    )
                    if el.is_displayed()
                ]
                if spa_links:
                    if not safe_click(spa_links[0], delay=2.5):
                        driver.execute_script("arguments[0].click();", spa_links[0])
                        time.sleep(2.5)
                    if "account_setting" in (driver.current_url or "").lower():
                        navigated_in_spa = True
                        logger.info("Đã điều hướng nội bộ tới Account Setting trong trang Affiliate.")
            except Exception:
                pass

        if not navigated_in_spa and "account_setting" not in (driver.current_url or "").lower():
            driver.get(setting_url)
            time.sleep(3)
            wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)

        # Kiểm tra nếu có slider captcha -> chờ người dùng xử lý; nếu bị chặn cứng 'Please Try Again Later' -> báo rõ lỗi
        _wait_for_captcha(driver)
        if _is_shopee_captcha_or_blocked(driver) or "verify/captcha" in (driver.current_url or "").lower():
            logger.error(
                "❌ Shopee chặn truy cập trang /account_setting bằng màn hình Verification / 'Please Try Again Later' "
                f"(URL: {(driver.current_url or '')[:90]})"
            )
            raise LoginFailedError("Shopee chặn captcha 'Please Try Again Later' khi vào /account_setting")

        username = ""
        affiliate_id = ""
        for attempt in range(12):
            try:
                if _is_shopee_captcha_or_blocked(driver) or "verify/captcha" in (driver.current_url or "").lower():
                    logger.error("❌ Shopee chuyển hướng sang /verify/captcha khi đang đọc /account_setting!")
                    raise LoginFailedError("Shopee chặn captcha 'Please Try Again Later' khi vào /account_setting")

                if "account_setting" not in (driver.current_url or "").lower() and attempt == 4:
                    driver.get(setting_url)
                    time.sleep(3)
                    _wait_for_captcha(driver)

                if not username:
                    u_els = driver.find_elements(
                        By.XPATH,
                        "//*[normalize-space()='Username' or normalize-space()='Tên đăng nhập' or normalize-space()='Tên người dùng' or normalize-space()='Tên tài khoản']/following::input[1]"
                        " | //label[contains(normalize-space(), 'Username') or contains(normalize-space(), 'Tên đăng nhập') or contains(normalize-space(), 'Tên tài khoản')]/following::input[1]",
                    )
                    for el in u_els:
                        val = (el.get_attribute("value") or driver.execute_script("return arguments[0].value || '';", el) or "").strip()
                        if val:
                            username = val
                            break

                if not affiliate_id:
                    a_els = driver.find_elements(
                        By.XPATH,
                        "//*[normalize-space()='Affiliate ID' or normalize-space()='ID tiếp thị liên kết' or normalize-space()='Mã tiếp thị liên kết']/following::input[1]"
                        " | //label[contains(normalize-space(), 'Affiliate ID') or contains(normalize-space(), 'ID tiếp thị')]/following::input[1]",
                    )
                    for el in a_els:
                        val = (el.get_attribute("value") or driver.execute_script("return arguments[0].value || '';", el) or "").strip()
                        if val:
                            affiliate_id = val
                            break

                if username and affiliate_id:
                    break
            except (BrowserClosedError, LoginFailedError):
                raise
            except Exception:
                pass
            time.sleep(1.5)

        logger.info(f"✅ Account Setting -> Username: '{username}', Affiliate ID: '{affiliate_id}'")
        return username, affiliate_id
    except (BrowserClosedError, LoginFailedError):
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.error(f"Lỗi khi lấy thông tin từ {setting_url}: {e}")
        return "", ""
    finally:
        try:
            driver.implicitly_wait(5)
        except Exception:
            pass


def _check_nmc_for_shopee_link(
    prefix: str,
    seen_ids: set,
    expected_account_emails: Optional[List[str]] = None,
    allow_foreign_caf: bool = False,
) -> str:
    """Kiểm tra hộp thư nguyenmaucole.io.vn tìm link xác nhận Shopee."""
    nmc_addr = f"{prefix}@nguyenmaucole.io.vn"
    api_url = f"https://tempmail-backend.thincole.workers.dev/api/emails?address={urllib.parse.quote(nmc_addr)}"
    has_expected = bool([e for e in (expected_account_emails or []) if e and "@" in e])
    effective_allow_foreign = allow_foreign_caf and not has_expected
    try:
        req = urllib.request.Request(api_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        if isinstance(data, list):
            foreign_fallback = ""
            for m in data:
                if not isinstance(m, dict):
                    continue
                msg_id = m.get("id")
                if msg_id in seen_ids or f"nmc:{msg_id}" in seen_ids:
                    continue
                subj = (m.get("subject") or "").lower()
                sender = (m.get("sender") or "").lower()
                body_html = m.get("body_html") or m.get("body") or m.get("body_text") or ""
                body_low = body_html.lower()
                if (
                    "shopee" in subj
                    or "shopee" in sender
                    or "shopee" in body_low
                    or "shp.ee" in body_low
                    or any(
                        k in subj
                        for k in (
                            "verification", "password", "verifikasi", "xác minh", "xác nhận", "mật khẩu",
                            "การย", "ยืนยัน", "ต้องการ", "รหัสผ่าน",
                        )
                    )
                ):
                    owner_match = _nmc_sender_matches_expected(sender, body_html, expected_account_emails, subject=subj)
                    if owner_match is False and not effective_allow_foreign:
                        if prefix != "admin":
                            seen_ids.add(f"nmc:{msg_id}")
                        continue
                    link = _extract_shopee_confirm_link(body_html)
                    if link:
                        seen_ids.add(f"nmc:{msg_id}")
                        if owner_match is False:
                            if not foreign_fallback:
                                foreign_fallback = link
                            continue
                        logger.info(f"✅ Đã lấy được link xác nhận Shopee từ {nmc_addr}: {link}")
                        return link
                seen_ids.add(f"nmc:{msg_id}")
            if effective_allow_foreign and foreign_fallback:
                logger.info(f"✅ Đã lấy được link xác nhận Shopee từ {nmc_addr} (fallback): {foreign_fallback}")
                return foreign_fallback
    except Exception as e:
        logger.debug(f"Lỗi gọi API nguyenmaucole.io.vn tìm link: {e}")
    return ""


def _check_fvia_for_shopee_link(prefix: str, fvia_dom: str, seen_ids: set) -> Tuple[str, bool]:
    """Kiểm tra hộp thư fviainboxes.com tìm link xác nhận Shopee."""
    full_addr = f"{prefix}@{fvia_dom}"
    try:
        resp = requests.get(
            "https://fviainboxes.com/messages",
            params={"username": prefix, "domain": fvia_dom},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=10,
        )
        if resp.status_code == 403:
            return "", True
        if resp.status_code == 200:
            messages = resp.json().get("result") or []
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                msg_id = str(msg.get("id", ""))
                if not msg_id or f"fvia:{msg_id}" in seen_ids or msg_id in seen_ids:
                    continue
                subj = str(msg.get("subject") or "").lower()
                sender = str(msg.get("from") or msg.get("sender") or "").lower()
                if (
                    "shopee" in subj
                    or "shopee" in sender
                    or any(k in subj for k in ("verification", "password", "verifikasi", "xác minh", "xác nhận", "mật khẩu", "การย", "ยืนยัน", "ต้องการ", "รหัสผ่าน"))
                ):
                    body_resp = requests.get(
                        "https://fviainboxes.com/message",
                        params={"username": prefix, "domain": fvia_dom, "id": msg_id},
                        headers={"User-Agent": "Mozilla/5.0"},
                        timeout=10,
                    )
                    if body_resp.status_code != 200:
                        continue
                    try:
                        raw_json = body_resp.json()
                        if isinstance(raw_json, str):
                            body_html = raw_json
                        elif isinstance(raw_json, dict):
                            body_html = str(raw_json.get("result", "") or "")
                        else:
                            body_html = body_resp.text
                    except Exception:
                        body_html = body_resp.text
                    link = _extract_shopee_confirm_link(body_html)
                    if link:
                        seen_ids.add(f"fvia:{msg_id}")
                        logger.info(f"✅ Đã lấy được link xác nhận Shopee từ {full_addr}: {link}")
                        return link, False
                seen_ids.add(f"fvia:{msg_id}")
    except Exception as e:
        logger.debug(f"Lỗi gọi API fviainboxes.com tìm link: {e}")
    return "", False


def _fetch_shopee_email_link(
    driver: WebDriver,
    tempmail_address: str,
    seen_ids: set = None,
    timeout: int = 180,
    expected_account_emails: Optional[List[str]] = None,
    explicit_address: bool = False,
) -> str:
    """
    Lấy link xác nhận (Verify by Email Link) của Shopee từ @nguyenmaucole.io.vn hoặc @fviainboxes.com.
    Ví dụ: <a href="https://ph.shp.ee/dlink/..." ...>here</a> to confirm.
    """
    addr = tempmail_address.strip().lower()
    prefix, dom = addr.split("@", 1) if "@" in addr else (addr, "nguyenmaucole.io.vn")
    is_fvia_primary = "fvia" in dom or "dropinboxes" in dom
    fvia_dom = dom if is_fvia_primary else "fviainboxes.com"
    if seen_ids is None:
        seen_ids = set()

    gmail_account = ""
    for candidate in (expected_account_emails or []):
        low = (candidate or "").strip().lower()
        if _is_google_hosted_email(low):
            gmail_account = low
            break

    fwd_enabled = _row_fwd_enabled(driver)
    if explicit_address and tempmail_address and "@" in tempmail_address:
        logger.info(f"📮 Dùng địa chỉ cột H để lấy link xác nhận: {tempmail_address}")
    elif gmail_account and (not fwd_enabled or bool(getattr(config, "GMAIL_INBOX_FIRST", True))):
        logger.info("📧 Đọc link xác nhận Shopee trực tiếp trong hộp thư Gmail")
        try:
            from modules import gmail_inbox_reader
            result = gmail_inbox_reader.read_in_new_tab(
                driver,
                queries=("in:inbox", "from:shopee", "in:anywhere from:shopee"),
                timeout=min(60, timeout),
                require_subject=(
                    "verification required", "add password", "verify", "confirm", "email link",
                    "xác minh", "xác nhận", "mật khẩu", "đặt mật khẩu",
                    "การย", "ยืนยัน", "ต้องการ", "รหัสผ่าน",
                ),
                want="link",
                sender_keywords=("shopee",),
            )
            if result and result.link:
                logger.info(f"✅ Link xác nhận Shopee lấy từ Gmail: {result.link[:90]}")
                return result.link
        except BrowserClosedError:
            raise
        except Exception as exc:
            logger.debug(f"Đọc link từ Gmail lỗi: {exc}")
        if not fwd_enabled and not bool(getattr(config, "SHARED_MAILBOX_ENABLED", True)):
            return ""

    shared_box_enabled = bool(getattr(config, "SHARED_MAILBOX_ENABLED", True))
    shared_box = str(getattr(config, "SHARED_MAILBOX", "admin@nguyenmaucole.io.vn") or "").strip()
    shared_candidates = []
    for _cand in list(expected_account_emails or []) + ([addr] if addr and prefix != "admin" else []):
        _cl = (_cand or "").strip().lower()
        if _cl and "@" in _cl and _cl not in shared_candidates:
            shared_candidates.append(_cl)
    shared_seen: set = set()
    for _sid in (seen_ids or set()):
        if isinstance(_sid, str) and _sid.startswith("shared:"):
            try:
                shared_seen.add(int(_sid.split(":", 1)[1]))
            except ValueError:
                pass
        elif isinstance(_sid, int):
            shared_seen.add(_sid)

    logger.info(f"Đang chờ link xác nhận Shopee gửi về {addr} (tối đa {timeout}s)...")
    start_time = time.time()
    fvia_blocked = False
    fvia_ui_tried = False
    gmail_fallback_tried = False

    while time.time() - start_time < timeout:
        check_browser_alive(driver)
        elapsed = int(time.time() - start_time)
        allow_foreign_caf = elapsed >= 20

        # Nếu hộp thư cột H chưa thấy link sau 35s và profile có Gmail đăng nhập -> fallback đọc trực tiếp tab Gmail
        if (
            not gmail_fallback_tried
            and elapsed >= 35
            and gmail_account
            and explicit_address
        ):
            gmail_fallback_tried = True
            logger.info(f"📧 Sau {elapsed}s chưa thấy link ở {addr} -> thử đọc trực tiếp trong hộp thư Gmail ({gmail_account})")
            try:
                from modules import gmail_inbox_reader
                g_res = gmail_inbox_reader.read_in_new_tab(
                    driver,
                    queries=("in:inbox", "from:shopee", "in:anywhere from:shopee"),
                    timeout=25,
                    require_subject=(
                    "verification required", "add password", "verify", "confirm", "email link",
                    "xác minh", "xác nhận", "mật khẩu", "đặt mật khẩu",
                    "การย", "ยืนยัน", "ต้องการ", "รหัสผ่าน",
                ),
                    want="link",
                    sender_keywords=("shopee",),
                )
                if g_res and g_res.link:
                    logger.info(f"✅ Link xác nhận Shopee lấy từ Gmail fallback: {g_res.link[:90]}")
                    return g_res.link
            except BrowserClosedError:
                raise
            except Exception as exc:
                logger.debug(f"Đọc link từ Gmail fallback lỗi: {exc}")

        if shared_box_enabled and shared_box and shared_candidates and elapsed % 6 < 3:
            try:
                from modules import shared_mailbox
                for candidate in shared_candidates:
                    value, mail = shared_mailbox.fetch_for_account(
                        candidate,
                        seen_ids=shared_seen,
                        mailboxes=(shared_box,),
                        newer_than=start_time - 60,
                        want="link",
                    )
                    if value:
                        if mail is not None:
                            shared_seen.add(mail.id)
                        logger.info(f"✅ Link xác nhận Shopee lấy từ hộp thư chung {shared_box} cho {candidate}: {value}")
                        return value
            except Exception as exc:
                logger.debug(f"Hộp thư chung tìm link lỗi: {exc}")

        if not fwd_enabled and not explicit_address:
            if not (shared_box_enabled and shared_box and shared_candidates):
                return ""
            time.sleep(3)
            continue

        if is_fvia_primary:
            if not fvia_blocked:
                link, blocked = _check_fvia_for_shopee_link(prefix, fvia_dom, seen_ids)
                if link:
                    return link
                if blocked:
                    fvia_blocked = True
            if fvia_blocked and not fvia_ui_tried and (time.time() - start_time >= 8):
                fvia_ui_tried = True
                ui_link = _fetch_fvia_browser_content(driver, prefix, fvia_dom, mode="link")
                if ui_link:
                    return ui_link
            link_alt = _check_nmc_for_shopee_link(
                prefix,
                seen_ids,
                expected_account_emails=expected_account_emails,
                allow_foreign_caf=allow_foreign_caf,
            )
            if link_alt:
                return link_alt
        else:
            link = _check_nmc_for_shopee_link(
                prefix,
                seen_ids,
                expected_account_emails=expected_account_emails,
                allow_foreign_caf=allow_foreign_caf,
            )
            if link:
                return link
            if not fvia_blocked and prefix != "admin":
                link_alt, blocked = _check_fvia_for_shopee_link(prefix, fvia_dom, seen_ids)
                if link_alt:
                    return link_alt
                if blocked:
                    fvia_blocked = True

        if elapsed > 0 and elapsed % 9 == 0:
            logger.info(f"Đang chờ email chứa link xác nhận Shopee tại {addr}... ({elapsed}s/{timeout}s)")
        time.sleep(3)

    if is_fvia_primary:
        return _fetch_fvia_browser_content(driver, prefix, fvia_dom, mode="link")

    return ""


def _enable_shopee_antibot_bypass(driver: WebDriver) -> None:
    """
    Chặn các request nền không cần thiết trên thanh điều hướng & trang chủ Shopee
    (flash_sale, search_prefills, search_suggestion, cart/mini, recommend, homepage, banner)
    vốn bị Shopee trả về mã lỗi 90309999 (app_key=FlashSale.PC / Cart.PC / Search, scene=crawler_item)
    và tự động ép chuyển hướng toàn trang sang /verify/traffic -> /verify/captcha.
    """
    try:
        driver.execute_cdp_cmd("Network.enable", {})
        driver.execute_cdp_cmd(
            "Network.setBlockedURLs",
            {
                "urls": [
                    "*api/v4/flash_sale/*",
                    "*api/v2/flash_sale/*",
                    "*api/v4/search/search_prefills*",
                    "*api/v4/search/search_suggestion*",
                    "*api/v4/search/*",
                    "*api/v4/cart/mini*",
                    "*api/v4/pages/get_popular_search*",
                    "*api/v4/pages/get_category_tree*",
                    "*api/v4/recommend/*",
                    "*api/v4/homepage/*",
                    "*api/v4/banner/*",
                ]
            },
        )
    except Exception:
        pass


def _switch_to_shopee_tab(
    driver: WebDriver,
    target_url: str = "",
    region_name: str = "",
) -> None:
    """Đóng sạch mọi tab ngoài Shopee thị trường đang chạy, chỉ giữ đúng 1 tab Shopee."""
    try:
        _ensure_single_shopee_tab(
            driver,
            target_url=target_url,
            region_name=region_name,
            navigate=False,
        )
    except BrowserClosedError:
        raise
    except Exception:
        pass


def change_shopee_password(
    driver: WebDriver,
    shopee_url: str,
    new_shopee_password: str,
    hotmail_email: str,
    forwarding_domain: str = "nguyenmaucole.io.vn",
    forward_email: str = "",
    *,
    current_password: str = "",
    otpgmail_client=None,
    phone_order_info: Optional[dict] = None,
    stop_check=None,
) -> bool:
    """
    Bước 6: Đổi mật khẩu Shopee:
    1. Truy cập https://shopee.ph/user/account/password (hoặc domain tương ứng).
    2. Nếu hiện Security check -> click 'Verify by Email Link'.
    3. Lấy link xác nhận từ <prefix>@<forwarding_domain> -> mở link trong tab mới để approve.
    4. Quay lại tab chính (tự chuyển về /user/account/password), điền mật khẩu mới Shopee vào
       ô New Password + Confirm Password -> click Confirm.
    """
    if not new_shopee_password:
        new_shopee_password = getattr(config, "NEW_SHOPEE_PASSWORD", "Khoa01@c")

    # Lấy base domain từ shopee_url (VD: https://shopee.ph/buyer/login -> https://shopee.ph)
    base_domain = "https://shopee.ph"
    m_dom = re.match(r"^(https?://[^/]+)", shopee_url.strip())
    if m_dom:
        base_domain = m_dom.group(1)

    password_url = f"{base_domain}/user/account/password"
    logger.info(f"=== Đặt mật khẩu mới Shopee ({password_url}) ===")

    try:
        _switch_to_shopee_tab(driver, target_url=password_url)
        _enable_shopee_antibot_bypass(driver)

        tempmail_address = _resolve_tempmail_address(forward_email, hotmail_email, forwarding_domain)
        if forward_email and "@" in forward_email:
            logger.info(f"Sử dụng Email Forwarding (Cột H) để lấy link đổi pass Shopee: {tempmail_address}")
        expected_acc_emails = [hotmail_email] if hotmail_email else None
        seen_ids = _get_existing_tempmail_ids(tempmail_address) if tempmail_address else set()

        is_my_or_id = (
            "shopee.com.my" in base_domain.lower()
            or "shopee.co.id" in base_domain.lower()
            or "shopee.co.th" in base_domain.lower()
        )
        try:
            driver.get(password_url)
        except TimeoutException:
            logger.warning(f"Trang {password_url} tải chậm quá timeout -> dừng nạp phụ và tiếp tục kiểm tra...")
            try:
                driver.execute_script("window.stop();")
            except Exception:
                pass
        time.sleep(5)
        wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
        if is_my_or_id:
            _select_shopee_english_language(driver)
        # Nếu trang đã hiện sẵn 2 ô mật khẩu thì KHÔNG chờ captcha nữa.
        # Đo thật: captcha vô hình trên trang /user/account/password làm luồng đứng im
        # tới 300s dù form đã sẵn sàng, 4 profile kẹt cùng lúc ở bước này.
        form_ready = False
        try:
            pwd_visible = [
                el for el in driver.find_elements(By.CSS_SELECTOR, "input[type='password']")
                if el.is_displayed()
            ]
            form_ready = len(pwd_visible) >= 2
        except Exception:
            form_ready = False

        if form_ready:
            logger.info(
                "⚡ Trang đặt mật khẩu đã sẵn sàng (thấy 2 ô mật khẩu) -> bỏ qua chờ captcha, điền luôn"
            )
            cap_ok = True
        else:
            logger.info("⏳ Chưa thấy form mật khẩu, chờ captcha/tải trang (tối đa 60s)...")
            cap_ok = _wait_for_captcha(driver)
        if (
            not cap_ok
            or _is_shopee_captcha_or_blocked(driver)
            or "verify/captcha" in (driver.current_url or "").lower()
        ):
            logger.error(
                f"❌ Shopee chặn trang đổi mật khẩu bằng Verification / Captcha ({(driver.current_url or '')[:90]})"
            )
            return False
        if is_my_or_id:
            _select_shopee_english_language(driver)

        # Kiểm tra xem _wait_for_captcha (handle_security_check_ivs) ĐÃ bấm 'Verify by Email Link'
        # và đưa trang sang /verify/email-link rồi hay chưa.
        # QUAN TRỌNG: nếu đã ở /verify/email-link thì KHÔNG gọi lại _get_existing_tempmail_ids()
        # (sẽ nuốt luôn email xác nhận vừa tới vào seen_ids!) và KHÔNG click nhầm tiêu đề trang.
        clicked_verify_link = False
        try:
            cur_u_after = (driver.current_url or "").lower()
            body_after = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
            if (
                "/verify/email-link" in cur_u_after
                or "please respond to the notification" in body_after
                or "respond on email" in body_after
                or "vui lòng phản hồi thông báo" in body_after
                or "xác nhận qua email" in body_after
            ):
                logger.info(
                    "✅ Trang đã chuyển sẵn sang /verify/email-link (đã bấm Verify by Email Link ở bước trước) -> giữ nguyên seen_ids cũ để đọc link ngay"
                )
                clicked_verify_link = True
        except Exception:
            pass

        # Nếu vẫn đang ở trang Security check (/verify/ivs) -> tìm đúng nút bấm 'Verify by Email Link'
        if not clicked_verify_link:
            verify_link_selectors = [
                (By.XPATH, "//button[contains(., 'Verify by Email Link') or contains(., 'Xác minh bằng đường dẫn email') or contains(., 'Xác minh bằng liên kết Email') or contains(., 'Xác minh bằng liên kết email')]"),
                (By.XPATH, "//*[@role='button' and (contains(., 'Verify by Email Link') or contains(., 'Xác minh bằng đường dẫn email') or contains(., 'Xác minh bằng liên kết'))]"),
                (By.XPATH, "//button[contains(., 'Verify by Email') or contains(., 'Xác minh qua Email') or contains(., 'Xác minh bằng Email') or contains(., 'Xác minh qua email') or contains(., 'Xác minh bằng email')]"),
            ]
            for by, value in verify_link_selectors:
                try:
                    vbtn = wait_for_element(driver, by, value, timeout=10, condition="clickable")
                    if vbtn:
                        seen_ids = _get_existing_tempmail_ids(tempmail_address) if tempmail_address else set()
                        safe_click(vbtn, delay=3.0)
                        logger.info("✅ Đã click 'Verify by Email Link'")
                        clicked_verify_link = True
                        break
                except Exception:
                    continue

        if not clicked_verify_link:
            try:
                body_txt = driver.execute_script("return document.body ? document.body.innerText : '';") or ""
                body_low_pw = body_txt.lower()
                has_email_link_opt = (
                    "verify by email link" in body_low_pw
                    or "xác minh bằng đường dẫn email" in body_low_pw
                    or "xác minh bằng liên kết" in body_low_pw
                )
                has_pwd_opt = (
                    "verify by password" in body_low_pw
                    or "xác minh bằng mật khẩu" in body_low_pw
                    or "verifikasi dengan kata sandi" in body_low_pw
                )
                has_sms_opt = (
                    "verify by sms" in body_low_pw
                    or "xác minh bằng sms" in body_low_pw
                    or "xác minh qua sms" in body_low_pw
                    or "verifikasi melalui sms" in body_low_pw
                )
                if has_pwd_opt and not has_email_link_opt:
                    if current_password and current_password == new_shopee_password:
                        logger.info("ℹ️ Tài khoản Shopee đã được đặt sẵn mật khẩu mục tiêu (hiện Verify by Password) -> bỏ qua đổi lại!")
                        return True
                    if current_password:
                        ivs_ok, ivs_via = _handle_shopee_ivs_flexible(
                            driver,
                            current_password=current_password,
                            tempmail_address=tempmail_address,
                            expected_account_emails=expected_acc_emails,
                            explicit_address=bool((forward_email or "").strip()),
                            otpgmail_client=otpgmail_client,
                            phone_order_info=phone_order_info,
                            stop_check=stop_check,
                            log_prefix="ChangePass",
                        )
                        if not ivs_ok:
                            logger.error("❌ Không qua được Security check Verify by Password khi đổi pass Shopee.")
                            return False
                        logger.info(f"✅ Đã qua Security check đổi pass Shopee qua {ivs_via}")
                    elif has_sms_opt and otpgmail_client and phone_order_info:
                        ivs_ok, ivs_via = _handle_shopee_ivs_flexible(
                            driver,
                            otpgmail_client=otpgmail_client,
                            phone_order_info=phone_order_info,
                            stop_check=stop_check,
                            log_prefix="ChangePass",
                        )
                        if not ivs_ok:
                            logger.error("❌ Không qua được Security check Verify by SMS khi đổi pass Shopee.")
                            return False
                        logger.info(f"✅ Đã qua Security check đổi pass Shopee qua {ivs_via}")
                    else:
                        logger.info("ℹ️ Tài khoản Shopee đã được đặt mật khẩu từ trước (hiện Verify by Password)!")
                        return True
                elif has_sms_opt and not has_email_link_opt and otpgmail_client and phone_order_info:
                    ivs_ok, ivs_via = _handle_shopee_ivs_flexible(
                        driver,
                        otpgmail_client=otpgmail_client,
                        phone_order_info=phone_order_info,
                        stop_check=stop_check,
                        log_prefix="ChangePass",
                    )
                    if not ivs_ok:
                        logger.error("❌ Không qua được Security check Verify by SMS khi đổi pass Shopee.")
                        return False
                    logger.info(f"✅ Đã qua Security check đổi pass Shopee qua {ivs_via}")
            except BrowserClosedError:
                raise
            except Exception:
                pass

        if clicked_verify_link and not tempmail_address:
            logger.error("Đã bấm 'Verify by Email Link' nhưng không có địa chỉ email để nhận link xác nhận")
            return False

        if clicked_verify_link and tempmail_address:
            logger.info(
                f"📮 Đang chờ thư chứa link đặt lại mật khẩu gửi về {tempmail_address} (tối đa 180s)..."
            )
            confirm_link = _fetch_shopee_email_link(
                driver,
                tempmail_address,
                seen_ids=seen_ids,
                timeout=180,
                expected_account_emails=expected_acc_emails,
                explicit_address=bool((forward_email or "").strip()),
            )
            if confirm_link:
                main_handle = driver.current_window_handle
                try:
                    driver.switch_to.new_window("tab")
                    _enable_shopee_antibot_bypass(driver)
                    logger.info(f"Mở link xác nhận Shopee trên tab mới: {confirm_link}")
                    driver.get(confirm_link)
                    time.sleep(5)
                    wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
                    _wait_for_captcha(driver)
                    time.sleep(3)
                except Exception as e:
                    logger.warning(f"Lỗi khi mở tab xác nhận link Shopee: {e}")
                finally:
                    try:
                        if driver.current_window_handle != main_handle and len(driver.window_handles) > 1:
                            driver.close()
                        driver.switch_to.window(main_handle)
                    except Exception:
                        pass

                # Kiểm tra xem link vừa mở có thực sự xác nhận được không.
                # Nếu hiện lại đúng màn "Respond on Email" thì link đã chọn không phải link xác nhận
                # (thường là link tracking/unsubscribe trong thư) -> log rõ để khỏi đoán.
                try:
                    page_txt = (driver.execute_script(
                        "return document.body ? document.body.innerText : '';") or "").lower()
                    if "respond on email" in page_txt or "please respond to the notification" in page_txt:
                        logger.error(
                            "❌ Link vừa mở KHÔNG phải link xác nhận (trang vẫn là 'Respond on Email') "
                            "-> lần sau cần chọn đúng anchor 'click here'. Link đã dùng: "
                            + (confirm_link or "")[:120]
                        )
                        return False
                except Exception:
                    pass
                logger.info("Đã xác nhận link Email! Chờ trang chính tự chuyển về Set Password...")
                for _ in range(10):
                    _wait_for_captcha(driver)
                    cur_u = (driver.current_url or "").lower()
                    if "user/account/password" in cur_u and "verify/" not in cur_u:
                        break
                    with zero_implicit_wait(driver):
                        try:
                            if any(
                                el.is_displayed()
                                for el in driver.find_elements(By.CSS_SELECTOR, "input[name='newPassword'], input[type='password']")
                            ):
                                break
                        except Exception:
                            pass
                    time.sleep(2)

                cur_u = (driver.current_url or "").lower()
                if "user/account/password" not in cur_u or "verify/" in cur_u:
                    try:
                        driver.get(password_url)
                    except TimeoutException:
                        try:
                            driver.execute_script("window.stop();")
                        except Exception:
                            pass
                    time.sleep(4)
                    wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
                    _wait_for_captcha(driver)
            else:
                logger.error(f"Không lấy được link xác nhận Shopee từ {tempmail_address}")
                return False

        if not _wait_for_captcha(driver) or _is_shopee_captcha_or_blocked(driver) or "verify/captcha" in (driver.current_url or "").lower():
            logger.error(
                f"❌ Shopee chặn trang đặt mật khẩu mới ({(driver.current_url or '')[:90]})"
            )
            return False
        # Điền mật khẩu mới Shopee vào New Password & Confirm Password
        wait_for_element(
            driver, By.CSS_SELECTOR, "input[name='newPassword'], input[type='password']", timeout=12, condition="visible"
        )
        pwd_els = [el for el in driver.find_elements(By.CSS_SELECTOR, "input[type='password']") if el.is_displayed()]
        if len(pwd_els) >= 2:
            inp1, inp2 = pwd_els[0], pwd_els[1]
        else:
            inp1 = wait_for_element(
                driver, By.CSS_SELECTOR, "input[name='newPassword'], input[type='password']", timeout=5, condition="visible"
            )
            inp2 = wait_for_element(
                driver, By.CSS_SELECTOR, "input[name='newPasswordRepeat']", timeout=3, condition="visible"
            )
        if not inp1 or not inp2:
            logger.error("Không tìm thấy ô nhập New Password trên Shopee")
            return False

        inp1.click()
        inp1.clear()
        safe_send_keys(inp1, new_shopee_password, delay=0.5)

        inp2.click()
        inp2.clear()
        safe_send_keys(inp2, new_shopee_password, delay=0.5)
        logger.info("✅ Đã điền mật khẩu mới Shopee vào 2 ô")
        time.sleep(1)

        confirm_btn_selectors = [
            (By.XPATH, "//button[normalize-space()='confirm' or normalize-space()='Confirm' or normalize-space()='Xác nhận']"),
            (By.CSS_SELECTOR, "button.btn-solid-primary.btn--m"),
            (By.XPATH, "//button[contains(., 'Confirm') or contains(., 'confirm') or contains(., 'Xác nhận')]"),
            (By.XPATH, "//button[contains(., 'Lưu') or contains(., 'Save')]"),
        ]

        def _verify_password_saved(wait_seconds: float = 8.0) -> bool:
            """
            Sau khi bấm Confirm, kiểm tra kết quả lưu mật khẩu thực tế.
            """
            deadline = time.time() + wait_seconds
            while time.time() < deadline:
                try:
                    low = (driver.execute_script(
                        "return document.body ? document.body.innerText : '';") or "").lower()
                    url = (driver.current_url or "").lower()
                except Exception:
                    return False

                if any(k in low for k in ("password set successfully", "password successfully set",
                                          "set successfully", "thành công", "password changed",
                                          "đã cập nhật", "đổi mật khẩu thành công",
                                          "successfully updated", "password has been set",
                                          "password updated")):
                    logger.info("✅ Shopee xác nhận đổi mật khẩu thành công -> đóng ngay")
                    time.sleep(0.5)
                    return True
                if "/user/account/password" not in url and "verify/" not in url:
                    logger.info(f"✅ Đã rời trang đổi mật khẩu ({url[:60]}) -> coi như thành công")
                    time.sleep(0.5)
                    return True
                try:
                    err_txt = (driver.execute_script(
                        """
                        const nodes = document.querySelectorAll('[class*="error"], [role="alert"], .shopee-form-item__error');
                        const out = [];
                        for (const n of nodes) {
                            const st = window.getComputedStyle(n);
                            if (st.display !== 'none' && st.visibility !== 'hidden') {
                                const t = (n.innerText || '').trim();
                                if (t) out.push(t);
                            }
                        }
                        return out.join(' | ');
                        """
                    ) or "").strip()
                    if err_txt:
                        logger.error(f"❌ Shopee báo lỗi mật khẩu: {err_txt[:160]}")
                        return False
                except Exception:
                    pass
                for err in ("mật khẩu không khớp", "passwords do not match", "do not match",
                            "mật khẩu không hợp lệ", "invalid password"):
                    if err in low:
                        logger.error(f"❌ Shopee báo lỗi mật khẩu ({err}): {low[:160]}")
                        return False
                time.sleep(0.4)

            with zero_implicit_wait(driver):
                try:
                    still_pwd = any(
                        el.is_displayed()
                        for el in driver.find_elements(By.CSS_SELECTOR, "input[name='newPassword'], input[type='password']")
                    )
                    if still_pwd:
                        logger.error("❌ Hết thời gian chờ nhưng ô nhập mật khẩu vẫn hiển thị (chưa lưu thành công)")
                        return False
                except Exception:
                    return False
            return True

        clicked = False
        for by, value in confirm_btn_selectors:
            try:
                cbtn = wait_for_element(driver, by, value, timeout=5, condition="clickable")
                if not cbtn:
                    continue
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", cbtn)
                time.sleep(0.3)
                if not safe_click(cbtn, delay=0.5):
                    driver.execute_script("arguments[0].click();", cbtn)
                    time.sleep(0.5)
                clicked = True
                logger.info("✅ Đã bấm 'Confirm' lưu mật khẩu mới Shopee")
                break
            except Exception:
                continue

        if not clicked:
            # Không thấy nút -> gửi Enter trong ô thứ hai (nhiều form submit theo Enter)
            try:
                inp2.send_keys(Keys.RETURN)
                time.sleep(0.5)
                clicked = True
                logger.info("↩️ Không thấy nút Confirm -> đã gửi Enter trong ô mật khẩu thứ hai")
            except Exception:
                pass

        if not clicked:
            logger.error("Không click được nút Confirm lưu mật khẩu Shopee")
            return False

        return _verify_password_saved()
    except BrowserClosedError:
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.error(f"Lỗi khi đặt mật khẩu mới Shopee: {e}")
        return False


def _is_shopee_ph_region(region_name: str = "", affiliate_url: str = "") -> bool:
    reg = (region_name or "").strip().lower()
    url = (affiliate_url or "").strip().lower()
    return reg in ("shopee.ph", "shopee ph") or "affiliate.shopee.ph" in url


def _is_shopee_my_or_id_region(region_name: str = "", affiliate_url: str = "") -> bool:
    reg = (region_name or "").strip().lower()
    url = (affiliate_url or "").strip().lower()
    return (
        reg in ("shopee my", "shopee.my", "shopee id", "shopee.id")
        or "affiliate.shopee.com.my" in url
        or "affiliate.shopee.co.id" in url
    )


def _is_shopee_vn_region(region_name: str = "", affiliate_url: str = "") -> bool:
    reg = (region_name or "").strip().lower()
    url = (affiliate_url or "").strip().lower()
    return reg in ("shopee vn", "shopee.vn", "vn") or "affiliate.shopee.vn" in url or "shopee.vn" in url


def _is_shopee_th_region(region_name: str = "", affiliate_url: str = "") -> bool:
    reg = (region_name or "").strip().lower()
    url = (affiliate_url or "").strip().lower()
    return reg in ("shopee th", "shopee.th", "th") or "affiliate.shopee.co.th" in url or "shopee.co.th" in url


def _has_shopee_promotion_card(driver: WebDriver) -> bool:
    """Kiểm tra trang đăng ký Affiliate có card liên kết nền tảng 'Shopee' hay không."""
    try:
        return bool(
            driver.execute_script(
                """
                const cards = Array.from(document.querySelectorAll('.social-media-platforms-item-container, .social-media-platforms-item-wrapper'));
                return cards.some(c => {
                    const st = getComputedStyle(c);
                    if (st.display === 'none' || st.visibility === 'hidden') return false;
                    if (c.querySelector('[type="social_media/ic-media-shopee"]')) return true;
                    const nm = c.querySelector('.social-media-platforms-name');
                    return nm && (nm.textContent || '').trim().toLowerCase() === 'shopee';
                });
                """
            )
        )
    except Exception:
        return False


def _is_shopee_platform_linked(driver: WebDriver) -> bool:
    """Kiểm tra xem nền tảng Shopee đã được liên kết trên trang Affiliate auth?step=1 chưa."""
    try:
        return bool(
            driver.execute_script(
                """
                const accounts = document.querySelector('.social-media-accounts');
                if (accounts) {
                    const items = accounts.querySelectorAll('.social-media-accounts-item, [type="social_media/ic-media-shopee"]');
                    for (const it of items) {
                        const st = getComputedStyle(it);
                        if (st.display !== 'none' && st.visibility !== 'hidden') return true;
                    }
                    const tip = accounts.querySelector('.social-media-accounts-success-tip');
                    if (tip && (tip.innerText || '').trim().length > 0) return true;
                }
                const cards = Array.from(document.querySelectorAll('.social-media-platforms-item-container, .social-media-platforms-item-wrapper'));
                const shopeeCard = cards.find(c => {
                    if (c.querySelector('[type="social_media/ic-media-shopee"]')) return true;
                    const nm = c.querySelector('.social-media-platforms-name');
                    return nm && (nm.textContent || '').trim().toLowerCase() === 'shopee';
                });
                if (shopeeCard && accounts) {
                    const addEl = shopeeCard.querySelector('.social-media-platforms-add-text, .social-media-platforms-add');
                    if (!addEl) return true;
                }
                return false;
                """
            )
        )
    except Exception:
        return False


def _link_shopee_promotion_platform(driver: WebDriver, region_name: str) -> bool:
    """
    Liên kết nền tảng 'Shopee' (+ Add) trên trang đăng ký Affiliate cho Shopee MY / Shopee ID
    (thay thế bước thêm Facebook).
    """
    if _is_shopee_platform_linked(driver):
        logger.info(f"✅ {region_name}: Nền tảng Shopee đã được liên kết sẵn trong Promotion Platform!")
        return True

    logger.info(f"Đang tìm nút '+ Add' ở mục Shopee ({region_name})...")
    shopee_add_selectors = [
        (
            By.XPATH,
            "//div[contains(@class, 'social-media-platforms-item-wrapper')]"
            "[.//*[@type='social_media/ic-media-shopee'] or .//*[contains(@class, 'social-media-platforms-name') and normalize-space()='Shopee']]"
            "//*[contains(@class, 'social-media-platforms-add-text') or contains(@class, 'social-media-platforms-add')]",
        ),
        (
            By.XPATH,
            "//div[contains(@class, 'social-media-platforms-item-container')]"
            "[.//*[@type='social_media/ic-media-shopee'] or .//*[normalize-space()='Shopee']]"
            "//*[contains(@class, 'social-media-platforms-add-text') or normalize-space()='Add' or normalize-space()='+ Add' or normalize-space()='Tambah' or normalize-space()='Thêm' or normalize-space()='+ Thêm']",
        ),
    ]

    clicked = False
    for by, value in shopee_add_selectors:
        try:
            btn = wait_for_element(driver, by, value, timeout=5, condition="clickable")
            if btn:
                logger.info(f"Tìm thấy nút + Add Shopee: '{btn.text.strip()}' (selector: {value})")
                try:
                    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", btn)
                    time.sleep(0.3)
                except Exception:
                    pass
                if not safe_click(btn, delay=1.5):
                    driver.execute_script("arguments[0].click();", btn)
                    time.sleep(1.5)
                clicked = True
                break
        except Exception:
            continue

    if not clicked:
        # Fallback JS: chỉ click nút Add bên trong đúng card Shopee (tuyệt đối không nhảy sang Tiktok/FB)
        try:
            js_res = driver.execute_script(
                """
                const containers = Array.from(document.querySelectorAll('.social-media-platforms-item-container, .social-media-platforms-item-wrapper'));
                const card = containers.find(c => {
                    if (c.querySelector('[type="social_media/ic-media-shopee"]')) return true;
                    const nm = c.querySelector('.social-media-platforms-name');
                    return nm && (nm.textContent || '').trim().toLowerCase() === 'shopee';
                });
                if (!card) return 'NO_SHOPEE_CARD';
                const addBtn = card.querySelector('.social-media-platforms-add-text, .social-media-platforms-add, button, a');
                if (!addBtn) return 'NO_ADD_BTN';
                addBtn.scrollIntoView({block: 'center'});
                addBtn.click();
                return 'CLICKED';
                """
            )
            if js_res == "CLICKED":
                logger.info("✅ Đã click nút + Add Shopee (JS fallback)")
                clicked = True
                time.sleep(1.5)
            elif js_res == "NO_ADD_BTN" and _is_shopee_platform_linked(driver):
                logger.info(f"✅ {region_name}: Nền tảng Shopee đã được liên kết sẵn!")
                return True
        except Exception as e:
            logger.debug(f"Lỗi JS fallback khi click + Add Shopee: {e}")

    if not clicked:
        if _is_shopee_platform_linked(driver):
            logger.info(f"✅ {region_name}: Nền tảng Shopee đã được liên kết sẵn!")
            return True
        logger.error(f"❌ Không tìm thấy nút '+ Add' Shopee trên {region_name}")
        return False

    # Chờ xác nhận liên kết thành công (và tự bấm Confirm nếu có modal xác nhận phát sinh trên MY/ID)
    for _ in range(16):
        if _is_shopee_platform_linked(driver):
            logger.info(f"✅ Đã liên kết nền tảng Shopee thành công ({region_name})!")
            time.sleep(1.0)
            return True

        driver.implicitly_wait(0)
        try:
            confirm_btns = [
                b for b in driver.find_elements(
                    By.XPATH,
                    "//div[contains(@class, 'ant-modal')]//button[contains(@class, 'ant-btn-primary') "
                    "or contains(., 'Confirm') or contains(., 'Konfirmasi') or contains(., 'Xác nhận') or contains(., 'Đồng ý') or normalize-space()='OK']",
                )
                if b.is_displayed() and b.is_enabled()
            ]
            if confirm_btns:
                logger.info(f"Phát hiện modal xác nhận khi liên kết Shopee -> Click '{confirm_btns[0].text.strip()}'...")
                if not safe_click(confirm_btns[0], delay=1.5):
                    driver.execute_script("arguments[0].click();", confirm_btns[0])
                    time.sleep(1.5)
                continue
        except Exception:
            pass
        finally:
            driver.implicitly_wait(5)

        time.sleep(0.5)

    logger.warning(f"⚠️ Đã click '+ Add' Shopee trên {region_name} nhưng chưa thấy xác nhận Linked Account, vẫn tiếp tục...")
    return True


_YOUTUBE_TH_POOL_LOCK = threading.Lock()
_YOUTUBE_TH_POOL: List[str] = []
_YOUTUBE_TH_CACHE_MTIME: float = -1.0
_YOUTUBE_TH_FALLBACK_CHANNELS = (
    "https://www.youtube.com/@ct168shop5",
    "https://www.youtube.com/@readyreview",
    "https://www.youtube.com/@Taluyriwiwsinkha",
    "https://www.youtube.com/@coolcamp2097",
    "https://www.youtube.com/@salome_paii_yah",
    "https://www.youtube.com/@Chalothonjoy",
    "https://www.youtube.com/@sujiraati",
    "https://www.youtube.com/@payya.khongdeeboktor",
    "https://www.youtube.com/@NongMaiPaiya",
    "https://www.youtube.com/@Paiya555",
    "https://www.youtube.com/@TheerachaiSaejong",
    "https://www.youtube.com/@PigHappyTime",
    "https://www.youtube.com/@hvgroupchannel",
    "https://www.youtube.com/@jibreview",
    "https://www.youtube.com/@BeautyMouthsy",
)


def _load_real_thai_youtube_channels() -> List[str]:
    """Đọc danh sách kênh YouTube Thái Lan thật từ data/youtube_th_channels.txt (fallback danh sách có sẵn)."""
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates = [
        os.path.join(base_dir, "data", "youtube_th_channels.txt"),
        os.path.join(getattr(config, "APP_DIR", base_dir), "data", "youtube_th_channels.txt"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            try:
                urls: List[str] = []
                seen_low = set()
                with open(path, "r", encoding="utf-8") as f:
                    for raw_line in f:
                        line = raw_line.strip()
                        if not line or line.startswith("#"):
                            continue
                        if "youtube.com/" not in line.lower():
                            continue
                        key = line.lower()
                        if key not in seen_low:
                            seen_low.add(key)
                            urls.append(line)
                if urls:
                    return urls
            except Exception as exc:
                logger.debug(f"Không đọc được danh sách kênh YouTube TH tại {path}: {exc}")
    return list(_YOUTUBE_TH_FALLBACK_CHANNELS)


def _generate_random_youtube_url() -> str:
    """
    Lấy ngẫu nhiên 1 link kênh YouTube Thái Lan THẬT từ data/youtube_th_channels.txt
    theo cơ chế xáo bài xoay vòng (không trùng lặp cho tới khi dùng hết 200 kênh).
    """
    global _YOUTUBE_TH_POOL, _YOUTUBE_TH_CACHE_MTIME
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    txt_path = os.path.join(base_dir, "data", "youtube_th_channels.txt")
    try:
        cur_mtime = os.path.getmtime(txt_path) if os.path.isfile(txt_path) else 0.0
    except OSError:
        cur_mtime = 0.0

    with _YOUTUBE_TH_POOL_LOCK:
        if not _YOUTUBE_TH_POOL or cur_mtime != _YOUTUBE_TH_CACHE_MTIME:
            channels = _load_real_thai_youtube_channels()
            random.shuffle(channels)
            _YOUTUBE_TH_POOL = channels
            _YOUTUBE_TH_CACHE_MTIME = cur_mtime
        return _YOUTUBE_TH_POOL.pop()


def _is_youtube_platform_linked(driver: WebDriver) -> bool:
    """Kiểm tra xem nền tảng Youtube (hoặc tài khoản MXH) đã được liên kết trên trang Affiliate auth?step=1 chưa."""
    try:
        return bool(
            driver.execute_script(
                """
                const accounts = document.querySelector('.social-media-accounts');
                if (accounts) {
                    const items = accounts.querySelectorAll('.social-media-accounts-item, [type*="youtube"]');
                    for (const it of items) {
                        const st = getComputedStyle(it);
                        if (st.display !== 'none' && st.visibility !== 'hidden') return true;
                    }
                    const tip = accounts.querySelector('.social-media-accounts-success-tip');
                    if (tip && (tip.innerText || '').trim().length > 0) return true;
                    const txt = (accounts.innerText || '').toLowerCase();
                    if (txt.includes('youtube.com/')) return true;
                }
                const bodyTxt = (document.body ? document.body.innerText : '').toLowerCase();
                if (bodyTxt.includes('youtube.com/@') || bodyTxt.includes('youtube.com/channel/') || bodyTxt.includes('youtube.com/c/')) {
                    const modalOpen = Array.from(document.querySelectorAll('.ant-modal-content, [role="dialog"]')).some(m => {
                        const st = getComputedStyle(m);
                        return st.display !== 'none' && st.visibility !== 'hidden' && m.offsetParent !== null;
                    });
                    if (!modalOpen) return true;
                }
                return false;
                """
            )
        )
    except Exception:
        return False


def _link_youtube_promotion_platform(driver: WebDriver, region_name: str, youtube_url: str = "") -> bool:
    """
    Liên kết nền tảng 'Youtube' (+ Add) trên trang đăng ký Affiliate (dùng cho Shopee TH):
      1. Bấm '+ Add' trên thẻ Youtube.
      2. Trong hộp thoại 'Add Youtube', điền 1 link YouTube hợp lệ (mặc định tạo ngẫu nhiên).
      3. Bấm nút 'Confirm' và chờ liên kết thành công.
    """
    if _is_youtube_platform_linked(driver):
        logger.info(f"✅ {region_name}: Nền tảng Youtube đã được liên kết sẵn trong Promotion Platform!")
        return True

    yt_url = (youtube_url or "").strip() or _generate_random_youtube_url()
    logger.info(f"Đang tìm nút '+ Add' ở mục Youtube ({region_name})...")

    yt_add_selectors = [
        (
            By.XPATH,
            "//div[contains(@class, 'social-media-platforms-item-wrapper')]"
            "[.//*[contains(@type, 'youtube')] or .//*[contains(@class, 'social-media-platforms-name') and (contains(translate(normalize-space(.), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'youtube') or contains(., 'ยูทูบ'))]]"
            "//*[contains(@class, 'social-media-platforms-add-text') or contains(@class, 'social-media-platforms-add')]",
        ),
        (
            By.XPATH,
            "//div[contains(@class, 'social-media-platforms-item-container')]"
            "[.//*[contains(@type, 'youtube')] or .//*[contains(translate(normalize-space(.), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'youtube') or contains(., 'ยูทูบ')]]"
            "//*[contains(@class, 'social-media-platforms-add-text') or contains(@class, 'social-media-platforms-add') or normalize-space()='Add' or normalize-space()='+ Add' or normalize-space()='เพิ่ม' or normalize-space()='+ เพิ่ม']",
        ),
    ]

    clicked = False
    for by, value in yt_add_selectors:
        try:
            btn = wait_for_element(driver, by, value, timeout=5, condition="clickable")
            if btn:
                logger.info(f"Tìm thấy nút + Add Youtube: '{btn.text.strip()}'")
                try:
                    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", btn)
                    time.sleep(0.3)
                except Exception:
                    pass
                if not safe_click(btn, delay=1.5):
                    driver.execute_script("arguments[0].click();", btn)
                    time.sleep(1.5)
                clicked = True
                break
        except Exception:
            continue

    if not clicked:
        try:
            js_res = driver.execute_script(
                """
                const isVis = (el) => {
                    if (!el) return false;
                    const st = getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const containers = Array.from(document.querySelectorAll('.social-media-platforms-item-container, .social-media-platforms-item-wrapper'));
                let card = containers.find(c => {
                    if (!isVis(c)) return false;
                    if (c.querySelector('[type*="youtube"]')) return true;
                    const nm = c.querySelector('.social-media-platforms-name');
                    const txt = (nm ? nm.textContent : c.innerText || '').trim().toLowerCase();
                    return txt.includes('youtube') || txt.includes('ยูทูบ');
                });
                if (!card) {
                    const allDivs = Array.from(document.querySelectorAll('div')).filter(isVis);
                    card = allDivs.find(d => {
                        const t = (d.innerText || '').trim().toLowerCase();
                        return t.length > 0 && t.length <= 40
                            && (t.includes('youtube') || t.includes('ยูทูบ'))
                            && (t.includes('add') || t.includes('เพิ่ม'))
                            && !t.includes('tiktok') && !t.includes('instagram') && !t.includes('facebook');
                    });
                }
                if (!card) return 'NO_YOUTUBE_CARD';
                const addBtn = card.querySelector('.social-media-platforms-add-text, .social-media-platforms-add, button, a') || card;
                addBtn.scrollIntoView({block: 'center'});
                addBtn.click();
                return 'CLICKED';
                """
            )
            if js_res == "CLICKED":
                logger.info("✅ Đã click nút + Add Youtube (JS fallback)")
                clicked = True
                time.sleep(1.5)
        except Exception as e:
            logger.debug(f"Lỗi JS fallback khi click + Add Youtube: {e}")

    if not clicked:
        logger.error(f"❌ Không tìm thấy nút '+ Add' Youtube trên {region_name}")
        return False

    # Điền link YouTube THẬT vào hộp thoại 'Add Youtube' và bấm 'Confirm'
    # Nếu Shopee từ chối 1 link (VD đã có người dùng trước) và hộp thoại vẫn mở -> tự thử link thật khác (tối đa 3 lần)
    url_input_selectors = [
        (By.CSS_SELECTOR, ".ant-modal input.ant-input"),
        (By.CSS_SELECTOR, ".ant-modal input[type='text']"),
        (By.CSS_SELECTOR, ".ant-modal input:not([type='hidden']):not([type='checkbox']):not([type='radio'])"),
        (By.CSS_SELECTOR, ".ant-modal textarea.ant-input"),
        (By.XPATH, "//div[contains(@class, 'ant-modal') or @role='dialog']//input[not(@type='hidden')]"),
        (By.XPATH, "//div[contains(@class, 'ant-modal') or @role='dialog']//textarea"),
        (By.CSS_SELECTOR, "[class*='modal'] input:not([type='hidden']):not([type='checkbox']):not([type='radio'])"),
    ]
    confirm_selectors = [
        (By.CSS_SELECTOR, ".ant-modal button.ant-btn-primary"),
        (
            By.XPATH,
            "//div[contains(@class, 'ant-modal') or @role='dialog']//button["
            "contains(., 'Confirm') or contains(., 'ยืนยัน') or contains(., 'ตกลง') or contains(., 'Xác nhận') or normalize-space()='OK']",
        ),
        (By.XPATH, "//button[normalize-space()='Confirm' or normalize-space()='ยืนยัน']"),
    ]

    max_url_tries = 1 if (youtube_url or "").strip() else 3
    for url_try in range(max_url_tries):
        if url_try > 0:
            yt_url = _generate_random_youtube_url()
            logger.warning(f"🔄 Thử link YouTube Thái Lan thật khác (lần {url_try + 1}/{max_url_tries}): {yt_url}")

        logger.info(f"Điền link Youtube vào hộp thoại Add Youtube: {yt_url}")
        url_filled = False
        for by, value in url_input_selectors:
            try:
                inp = wait_for_element(driver, by, value, timeout=4, condition="visible")
                if not inp:
                    continue
                safe_click(inp, delay=0.2)
                try:
                    inp.send_keys(Keys.CONTROL, "a")
                    inp.send_keys(Keys.BACKSPACE)
                except Exception:
                    pass
                safe_send_keys(inp, yt_url, delay=0.4)
                cur_val = (inp.get_attribute("value") or "").strip()
                if cur_val != yt_url:
                    _set_react_input_value(driver, inp, yt_url)
                    cur_val = (inp.get_attribute("value") or "").strip()
                if cur_val == yt_url:
                    logger.info(f"✅ Đã điền link Youtube: {yt_url}")
                    url_filled = True
                    break
            except Exception:
                continue

        if not url_filled:
            logger.error(f"❌ Không tìm thấy/không điền được ô nhập URL trong hộp thoại Add Youtube ({region_name})")
            return False

        time.sleep(0.6)

        confirm_clicked = False
        for by, value in confirm_selectors:
            try:
                btn = wait_for_element(driver, by, value, timeout=5, condition="clickable")
                if btn:
                    btn_label = ""
                    try:
                        btn_label = (btn.text or "").strip()
                    except Exception:
                        pass
                    btn_label = btn_label or "Confirm"
                    try:
                        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", btn)
                        time.sleep(0.2)
                    except Exception:
                        pass
                    if not safe_click(btn, delay=1.5):
                        driver.execute_script("arguments[0].click();", btn)
                        time.sleep(1.5)
                    logger.info(f"✅ Đã bấm '{btn_label}' trong hộp thoại Add Youtube")
                    confirm_clicked = True
                    break
            except Exception:
                continue

        if not confirm_clicked:
            logger.error(f"❌ Không tìm thấy nút 'Confirm' trong hộp thoại Add Youtube ({region_name})")
            return False

        # Chờ hộp thoại đóng & xác nhận nền tảng Youtube đã được liên kết (tối đa 5s mỗi lượt thử)
        for _ in range(10):
            if _is_youtube_platform_linked(driver):
                logger.info(f"✅ Đã liên kết nền tảng Youtube ({yt_url}) thành công ({region_name})!")
                time.sleep(0.8)
                return True
            modal_still_open = False
            try:
                modal_still_open = bool(
                    driver.execute_script(
                        """
                        return Array.from(document.querySelectorAll('.ant-modal-content, [role="dialog"]')).some(m => {
                            const st = getComputedStyle(m);
                            return st.display !== 'none' && st.visibility !== 'hidden' && m.offsetParent !== null;
                        });
                        """
                    )
                )
            except Exception:
                pass
            if not modal_still_open:
                time.sleep(0.8)
                logger.info(f"✅ Đã đóng hộp thoại Add Youtube ({yt_url}) trên {region_name}, tiếp tục điền form!")
                return True
            time.sleep(0.5)

    logger.warning(f"⚠️ Hộp thoại Add Youtube trên {region_name} chưa đóng hẳn sau {max_url_tries} lần thử, vẫn tiếp tục...")
    return True


def _register_affiliate(
    driver: WebDriver, affiliate_url: str, fb_profile_url: str,
    fb_uid: str, fb_password: str, region_name: str,
    hotmail_email: str = "",
    forwarding_domain: str = "nguyenmaucole.io.vn",
    skip_social_link: bool = False,
    login_method: str = "facebook",
    gmail_password: str = "",
    recovery_email: str = "",
    twofa_secret: str = "",
    forward_email: str = "",
    phone_number_override: str = "",
    otpgmail_client=None,
    phone_order_info: Optional[dict] = None,
    shopee_password: str = "",
    stop_check=None,
) -> Tuple[str, str]:
    """
    Đăng ký Shopee Affiliate:
    1. Truy cập trang affiliate
    2. Promotion Platform:
       - Shopee MY / Shopee ID: Click "+ Add" ở mục Shopee (thay thế bước thêm Facebook)
       - Shopee.PH: Bỏ qua bước thêm liên kết MXH
       - Thị trường khác (nếu skip_social_link=False): Click "+ Add" Facebook → popup FB OAuth → điền link FB → Confirm
    3. Điền số điện thoại → click "Verify & Submit"
    4. Chọn "Verify with Email" → click "Confirm"
    5. Lấy mã OTP từ <prefix>@<forwarding_domain> → điền mã → click "Next"
    6. Vào /account_setting lấy Username và Affiliate ID.
    """
    logger.info(f"=== Đăng ký Affiliate {region_name} ===")

    try:
        _enable_shopee_antibot_bypass(driver)
        # 1. Truy cập trang affiliate
        logger.info(f"Truy cập ngay trang Affiliate: {affiliate_url}")
        try:
            driver.get(affiliate_url)
        except TimeoutException:
            logger.warning(f"Trang Affiliate ({affiliate_url}) tải chậm quá timeout -> dừng nạp tài nguyên phụ và tiếp tục...")
            try:
                driver.execute_script("window.stop();")
            except Exception:
                pass
        time.sleep(4)
        wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
        try:
            handle_security_check_ivs(driver, log_prefix="Affiliate")
        except Exception:
            pass
        time.sleep(2)
        if region_name in ("Shopee MY", "Shopee ID", "Shopee VN", "Shopee TH"):
            _select_shopee_english_language(driver, region_name)
        logger.info(f"Đã mở trang Affiliate: {driver.current_url}")

        def _click_enter_if_present() -> bool:
            enter_selectors = [
                (By.CSS_SELECTOR, "a.home-btn"),
                (By.XPATH, "//a[normalize-space()='Enter' or normalize-space()='ENTER' or normalize-space()='Tham gia ngay' or normalize-space()='Đăng ký ngay' or normalize-space()='Bắt đầu' or normalize-space()='Vào ngay']"),
                (By.XPATH, "//button[normalize-space()='Enter' or normalize-space()='ENTER' or normalize-space()='Tham gia ngay' or normalize-space()='Đăng ký ngay' or normalize-space()='Bắt đầu' or normalize-space()='Vào ngay']"),
                (By.XPATH, "//*[normalize-space()='Enter' or normalize-space()='Tham gia ngay' or normalize-space()='Đăng ký ngay'][contains(@class, 'btn') or @role='button']"),
            ]
            driver.implicitly_wait(0)
            try:
                for by, val in enter_selectors:
                    els = [e for e in driver.find_elements(by, val) if e.is_displayed()]
                    if els:
                        el = els[0]
                        logger.info(f"Tìm thấy nút 'Enter' trên trang Affiliate ({val}) -> Click...")
                        if not safe_click(el, delay=3.0):
                            driver.execute_script("arguments[0].click();", el)
                            time.sleep(3.0)
                        wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
                        time.sleep(2)
                        return True
            except Exception as e:
                logger.debug(f"Lỗi khi kiểm tra nút Enter: {e}")
            finally:
                driver.implicitly_wait(5)
            return False

        # Nếu hiện nút "Enter" ở trang giới thiệu Affiliate thì bấm "Enter"
        _click_enter_if_present()
        if region_name in ("Shopee MY", "Shopee ID", "Shopee VN", "Shopee TH"):
            _select_shopee_english_language(driver, region_name)

        if _is_shopee_phone_verification(driver):
            logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
            raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")

        # Nếu truy cập Affiliate (hoặc sau khi bấm Enter) bị redirect về buyer/login, thực hiện login ngay tại đây
        if "buyer/login" in (driver.current_url or "").lower():
            handles_before_login = set(driver.window_handles)
            login_handle = driver.current_window_handle
            logged_in_here = False
            if login_method == "google":
                logger.info("Trang Affiliate yêu cầu đăng nhập Shopee -> Thực hiện login bằng Google...")
                if _click_google_login_button(driver, region_name):
                    _handle_google_popup(
                        driver, hotmail_email, gmail_password, handles_before_login, login_handle,
                        recovery_email, twofa_secret,
                    )
                    logged_in_here = True
            elif login_method == "phone":
                logger.info("Trang Affiliate yêu cầu đăng nhập Shopee (chế độ Reg Fone) -> thử đăng nhập bằng SĐT/mật khẩu...")
                login_candidates = []
                if isinstance(phone_order_info, dict):
                    for cand in (
                        phone_order_info.get("shopee_username"),
                        phone_order_info.get("phone_local"),
                        phone_order_info.get("phone"),
                        phone_order_info.get("phone_national"),
                    ):
                        if cand and str(cand).strip() and str(cand).strip() not in login_candidates:
                            login_candidates.append(str(cand).strip())
                if phone_number_override and phone_number_override.strip() not in login_candidates:
                    login_candidates.append(phone_number_override.strip())
                pw_candidates = []
                for pw_c in (shopee_password, getattr(config, "NEW_SHOPEE_PASSWORD", ""), "Khoa01@c"):
                    if pw_c and str(pw_c).strip() and str(pw_c).strip() not in pw_candidates:
                        pw_candidates.append(str(pw_c).strip())
                if login_candidates and pw_candidates:
                    for login_key in login_candidates:
                        state = login_shopee_by_username(driver, login_key, pw_candidates, region_name=region_name)
                        if state == "ok":
                            logged_in_here = True
                            break
                if not logged_in_here:
                    logger.error("❌ Không thể đăng nhập lại tài khoản Shopee Phone trên trang Affiliate.")
                    return "", ""
            else:
                logger.info("Trang Affiliate yêu cầu đăng nhập Shopee -> Thực hiện login bằng Facebook...")
                if _click_facebook_login_button(driver, region_name):
                    _handle_facebook_popup(driver, fb_uid, fb_password, handles_before_login, login_handle)
                    logged_in_here = True

            if logged_in_here:
                time.sleep(2)
                if _is_shopee_phone_verification(driver):
                    logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' sau khi login -> Bỏ qua luồng này!")
                    raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
                _wait_for_captcha(driver)
                _accept_shopee_consent_modal_if_present(driver)
                time.sleep(2)
                if _is_shopee_phone_verification(driver):
                    logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' sau khi giải Captcha -> Bỏ qua luồng này!")
                    raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
                if "affiliate.shopee" not in (driver.current_url or "").lower():
                    driver.get(affiliate_url)
                    time.sleep(4)
                    wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
                    time.sleep(2)
                # Nếu quay lại Affiliate mà vẫn còn nút Enter thì bấm tiếp
                _click_enter_if_present()

        # Kiểm tra xác minh SĐT hoặc captcha
        if _is_shopee_phone_verification(driver):
            logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
            raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
        _wait_for_captcha(driver)
        if _is_shopee_captcha_or_blocked(driver) or "verify/captcha" in (driver.current_url or "").lower():
            logger.error(
                "❌ Shopee chặn trang Affiliate bằng Verification / 'Please Try Again Later' "
                f"(URL: {(driver.current_url or '')[:90]})"
            )
            raise LoginFailedError("Shopee chặn captcha 'Please Try Again Later' trên trang Affiliate")

        # Kiểm tra nếu tài khoản đã đăng ký Affiliate rồi (ví dụ step=3 hoặc dashboard)
        body_text = ""
        try:
            body_text = driver.execute_script("return document.body ? document.body.innerText : '';") or ""
        except Exception:
            pass

        cur_aff_url = (driver.current_url or "").lower()
        body_text_low = body_text.lower()
        if (
            "registration submitted successfully" in body_text_low
            or "đăng ký thành công" in body_text_low
            or "gửi đơn đăng ký thành công" in body_text_low
            or "step=3" in cur_aff_url
            or "/dashboard" in cur_aff_url
            or "/offer" in cur_aff_url
        ):
            logger.info("Tài khoản đã hoàn tất đăng ký Affiliate trước đó! Chuyển sang lấy Account Setting...")
            return _get_affiliate_account_setting(driver, affiliate_url)

        is_shopee_ph = _is_shopee_ph_region(region_name, affiliate_url)
        is_shopee_my_or_id = _is_shopee_my_or_id_region(region_name, affiliate_url)
        is_shopee_vn = _is_shopee_vn_region(region_name, affiliate_url)
        is_shopee_th = _is_shopee_th_region(region_name, affiliate_url)
        auto_has_shopee_card = is_shopee_vn and (_is_shopee_platform_linked(driver) or _has_shopee_promotion_card(driver))
        effective_skip_social = (
            (skip_social_link or is_shopee_ph or is_shopee_vn)
            and not is_shopee_my_or_id
            and not auto_has_shopee_card
            and not is_shopee_th
        )

        if is_shopee_th:
            if not _link_youtube_promotion_platform(driver, region_name):
                return "", ""
        elif is_shopee_my_or_id or auto_has_shopee_card:
            if not _link_shopee_promotion_platform(driver, region_name):
                return "", ""
        elif not effective_skip_social:
            # Lưu handles TRƯỚC khi click "+ Add" Facebook vì popup FB OAuth sẽ mở ngay khi click!
            handles_before = set(driver.window_handles)
            affiliate_handle = driver.current_window_handle

            # 2. Click "+ Add" bên cạnh Facebook
            logger.info("Đang tìm nút '+ Add' Facebook...")
            fb_add_clicked = False

            fb_add_selectors = [
                (By.XPATH, "//*[normalize-space()='Facebook']/following::*[normalize-space()='Add'][1]"),
                (By.XPATH, "//div[contains(., 'Facebook') and not(contains(., 'Instagram'))]//*[contains(text(), 'Add')]"),
                (By.XPATH, "//*[contains(text(), 'Facebook')]/ancestor::div[1]//*[contains(text(), 'Add')]"),
                (By.XPATH, "//*[contains(text(), 'Facebook')]/following::*[contains(text(), 'Add')][1]"),
                (By.XPATH, "//span[contains(text(), 'Facebook')]/ancestor::div[contains(@class, 'platform')]//span[contains(text(), 'Add')]"),
            ]

            for by, value in fb_add_selectors:
                try:
                    btn = wait_for_element(driver, by, value, timeout=5, condition="clickable")
                    if btn:
                        logger.info(f"Tìm thấy nút + Add Facebook: '{btn.text}' (selector: {value})")
                        safe_click(btn, delay=2.0)
                        fb_add_clicked = True
                        break
                except Exception:
                    continue

            if not fb_add_clicked:
                try:
                    add_buttons = driver.find_elements(By.XPATH, "//*[contains(text(), 'Add')]")
                    for btn in add_buttons:
                        parent_text = btn.find_element(By.XPATH, "..").text
                        if "Facebook" in parent_text:
                            btn.click()
                            fb_add_clicked = True
                            logger.info("Clicked + Add Facebook (fallback)")
                            break
                except Exception:
                    pass

            if not fb_add_clicked:
                logger.error("Không tìm thấy nút + Add Facebook")
                return "", ""

            # 3. Xử lý popup FB OAuth MỞ RA NGAY SAU KHI CLICK "+ Add" Facebook
            fb_popup = None
            for _ in range(15):
                time.sleep(1)
                new_handles = set(driver.window_handles) - handles_before
                for h in new_handles:
                    driver.switch_to.window(h)
                    if "facebook.com" in driver.current_url:
                        fb_popup = h
                        break
                if fb_popup:
                    break

            if fb_popup:
                logger.info(f"Phát hiện popup FB OAuth trên trang Affiliate: {driver.current_url[:80]}")
                driver.switch_to.window(fb_popup)
                time.sleep(3)

                _click_fb_oauth_steps(driver, fb_popup)

                # Chờ popup tự đóng sau khi bấm OK (tối đa 6s), nếu vẫn mở thì đóng
                for _ in range(6):
                    if fb_popup not in driver.window_handles:
                        break
                    time.sleep(1)

                try:
                    if fb_popup in driver.window_handles and len(driver.window_handles) > 1:
                        driver.switch_to.window(fb_popup)
                        driver.close()
                except Exception:
                    pass

                try:
                    driver.switch_to.window(affiliate_handle)
                    logger.info("Đã quay lại trang Affiliate")
                except Exception:
                    for h in driver.window_handles:
                        driver.switch_to.window(h)
                        if "affiliate" in driver.current_url.lower():
                            break
            else:
                logger.info("Không có popup FB OAuth mới (có thể đã tự xác nhận)")

            time.sleep(2)

            # 4. Dialog "Add Facebook" trên trang Affiliate → điền link FB → click Confirm
            logger.info(f"Điền link FB profile vào hộp thoại Add Facebook: {fb_profile_url}")

            url_input_selectors = [
                (By.CSS_SELECTOR, ".ant-modal textarea.ant-input"),
                (By.CSS_SELECTOR, "textarea[placeholder*='profile URL']"),
                (By.XPATH, "//textarea[contains(@placeholder, 'profile')]"),
                (By.XPATH, "//input[contains(@placeholder, 'profile URL')]"),
                (By.XPATH, "//input[contains(@placeholder, 'paste')]"),
                (By.CSS_SELECTOR, ".ant-modal input.ant-input"),
            ]

            url_filled = False
            for by, value in url_input_selectors:
                try:
                    inp = wait_for_element(driver, by, value, timeout=3, condition="visible")
                    if inp:
                        inp.clear()
                        safe_send_keys(inp, fb_profile_url, delay=0.5)
                        logger.info("✅ Đã điền link FB profile")
                        url_filled = True
                        break
                except Exception:
                    continue

            if not url_filled:
                logger.error("Không tìm thấy ô nhập URL Facebook trong hộp thoại Add Facebook")
                return "", ""

            time.sleep(1)

            # Click "Confirm" trong modal Add Facebook
            confirm_selectors = [
                (By.CSS_SELECTOR, ".ant-modal button.ant-btn-primary"),
                (By.XPATH, "//div[contains(@class, 'ant-modal')]//button[contains(., 'Confirm')]"),
                (By.XPATH, "//button[contains(., 'Confirm')]"),
                (By.XPATH, "//span[contains(text(), 'Confirm')]"),
            ]
            for by, value in confirm_selectors:
                try:
                    btn = wait_for_element(driver, by, value, timeout=5, condition="clickable")
                    if btn:
                        safe_click(btn, delay=2.0)
                        logger.info("✅ Đã click Confirm hộp thoại Add Facebook")
                        break
                except Exception:
                    continue

            time.sleep(2)
        else:
            if is_shopee_ph and not skip_social_link:
                logger.info("ℹ️ Shopee.PH: Bỏ qua bước thêm liên kết Facebook (không cần thêm FB)...")
            else:
                logger.info(f"ℹ️ {region_name}: Bỏ qua mục liên kết mạng xã hội (Media Information)...")
            # Nếu trang đăng ký chia nhiều bước (chưa hiện ô SĐT mà có nút Next / Skip) thì bấm chuyển sang bước Contact Info
            driver.implicitly_wait(0)
            try:
                for _ in range(2):
                    phone_vis = [
                        e for e in driver.find_elements(
                            By.CSS_SELECTOR,
                            "input[placeholder*='phone'], input[placeholder*='điện thoại'], input[placeholder*='Số điện thoại']",
                        )
                        if e.is_displayed()
                    ]
                    if phone_vis:
                        break
                    step_next_btns = [
                        b for b in driver.find_elements(
                            By.XPATH,
                            "//button[normalize-space()='Skip' or normalize-space()='Next' or normalize-space()='Bỏ qua' or normalize-space()='Tiếp theo'"
                            " or .//span[normalize-space()='Skip' or normalize-space()='Next' or normalize-space()='Bỏ qua' or normalize-space()='Tiếp theo']]",
                        )
                        if b.is_displayed() and b.is_enabled()
                    ]
                    if step_next_btns:
                        lbl = (step_next_btns[0].text or "").strip()
                        logger.info(f"Bấm '{lbl}' chuyển sang phần Contact Information...")
                        if not safe_click(step_next_btns[0], delay=2.0):
                            driver.execute_script("arguments[0].click();", step_next_btns[0])
                            time.sleep(2.0)
                    else:
                        break
            except Exception:
                pass
            finally:
                driver.implicitly_wait(5)

        # 5. Điền số điện thoại theo đầu số di động của thị trường tương ứng (+84 VN / +63 PH / +60 MY / +62 ID)
        detected_dial = ""
        try:
            prefix_txt = driver.execute_script(
                """
                const sel = document.querySelector('.ant-input-group-addon, .phone-prefix, [class*="phone-prefix"], [class*="area-code"]');
                return sel ? (sel.innerText || '') : '';
                """
            ) or ""
            for dial_code in ("+84", "+66", "+60", "+62", "+63"):
                if dial_code in prefix_txt:
                    detected_dial = dial_code
                    break
        except Exception:
            pass

        override_digits = re.sub(r"\D", "", str(phone_number_override or "")).lstrip("0")
        if override_digits:
            # Nếu truyền số có kèm calling code (VD: 63917..., 8498..., 6681...) thì cắt bỏ mã nước để khớp addon +63/+60/+62/+84/+66
            for dial_digits in ("63", "60", "62", "84", "66"):
                if override_digits.startswith(dial_digits) and len(override_digits) >= len(dial_digits) + 8:
                    if not detected_dial or detected_dial == f"+{dial_digits}":
                        override_digits = override_digits[len(dial_digits):].lstrip("0")
                        break
            phone_number = override_digits
            logger.info(f"Điền số điện thoại thật đã thuê ({detected_dial or region_name}): {phone_number}")
        elif detected_dial == "+66" or (not detected_dial and _is_shopee_th_region(region_name, affiliate_url)):
            th_prefixes = [
                "61", "62", "63", "64", "65", "66",
                "80", "81", "82", "83", "84", "85", "86", "87", "88", "89",
                "90", "91", "92", "93", "94", "95", "96", "97", "98", "99",
            ]
            chosen_prefix = random.choice(th_prefixes)
            phone_number = chosen_prefix + "".join([str(random.randint(0, 9)) for _ in range(7)])
            logger.info(f"Điền số điện thoại Thái Lan (+66 {chosen_prefix}xxxxxxx): {phone_number}")
        elif detected_dial == "+84" or (not detected_dial and _is_shopee_vn_region(region_name, affiliate_url)):
            vn_prefixes = [
                # Viettel
                "32", "33", "34", "35", "36", "37", "38", "39", "86", "96", "97", "98",
                # Vinaphone
                "81", "82", "83", "84", "85", "88", "91", "94",
                # Mobifone
                "70", "76", "77", "78", "79", "89", "90", "93",
            ]
            chosen_prefix = random.choice(vn_prefixes)
            phone_number = chosen_prefix + "".join([str(random.randint(0, 9)) for _ in range(7)])
            logger.info(f"Điền số điện thoại Việt Nam (+84 {chosen_prefix}xxxxxxx): {phone_number}")
        elif detected_dial == "+60" or (not detected_dial and _is_shopee_my_or_id_region(region_name, affiliate_url) and ("my" in region_name.lower() or "shopee.com.my" in affiliate_url.lower())):
            my_prefixes = ["12", "13", "14", "16", "17", "18", "19"]
            chosen_prefix = random.choice(my_prefixes)
            phone_number = chosen_prefix + "".join([str(random.randint(0, 9)) for _ in range(7)])
            logger.info(f"Điền số điện thoại Malaysia (+60 {chosen_prefix}xxxxxxx): {phone_number}")
        elif detected_dial == "+62" or (not detected_dial and region_name == "Shopee ID"):
            id_prefixes = ["812", "813", "821", "822", "852", "853", "857", "877", "878"]
            chosen_prefix = random.choice(id_prefixes)
            phone_number = chosen_prefix + "".join([str(random.randint(0, 9)) for _ in range(8)])
            logger.info(f"Điền số điện thoại Indonesia (+62 {chosen_prefix}xxxxxxxx): {phone_number}")
        else:
            ph_prefixes = [
                # Globe / TM
                "905", "906", "915", "916", "917", "926", "927", "935", "936",
                "945", "955", "956", "965", "966", "967", "975", "977", "995", "997",
                # Smart / TNT / Sun
                "907", "908", "909", "910", "912", "918", "919", "920", "921", "922",
                "923", "928", "929", "930", "938", "939", "946", "947", "948", "949",
                "950", "951", "961", "968", "969", "970", "998", "999",
                # DITO
                "895", "896", "897", "898", "991", "992", "993", "994",
            ]
            chosen_prefix = random.choice(ph_prefixes)
            phone_number = chosen_prefix + "".join([str(random.randint(0, 9)) for _ in range(7)])
            logger.info(f"Điền số điện thoại (+63 {chosen_prefix}xxxxxxx): {phone_number}")

        phone_selectors = [
            (By.CSS_SELECTOR, "input[placeholder*='phone number']"),
            (By.CSS_SELECTOR, "input[placeholder*='phone']"),
            (By.CSS_SELECTOR, "input[placeholder*='số điện thoại']"),
            (By.CSS_SELECTOR, "input[placeholder*='Số điện thoại']"),
            (By.CSS_SELECTOR, "input[placeholder*='điện thoại']"),
            (By.XPATH, "//input[contains(@placeholder, 'phone') or contains(@placeholder, 'điện thoại')]"),
            (By.XPATH, "//*[contains(text(), 'Contact Phone') or contains(text(), 'Số điện thoại')]/following::input[1]"),
        ]

        # Điền SĐT: form React của Affiliate là controlled-input — gõ phím có thể bị state
        # ghi đè (ô trống lại) và khi bấm Next sẽ báo "Phone number is required!".
        # Vì vậy điền xong phải ĐỌC LẠI giá trị, nếu rỗng thì set bằng JS + bắn sự kiện,
        # và kiểm tra lại ngay trước khi submit. Không điền được -> báo lỗi rõ, không đi tiếp.
        def _read_phone(inp_el) -> str:
            try:
                return (inp_el.get_attribute("value") or "").strip()
            except Exception:
                return ""

        def _set_phone(inp_el, number: str) -> bool:
            try:
                inp_el.clear()
            except Exception:
                pass
            try:
                safe_send_keys(inp_el, number, delay=0.3)
            except Exception:
                pass
            if _read_phone(inp_el) == number:
                return True
            # Dự phòng: gán value bằng JS rồi bắn input/change để React nhận
            try:
                driver.execute_script(
                    """
                    const el = arguments[0], val = arguments[1];
                    const setter = Object.getOwnPropertyDescriptor(
                        window.HTMLInputElement.prototype, 'value').set;
                    setter.call(el, val);
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                    el.dispatchEvent(new Event('blur', {bubbles: true}));
                    """,
                    inp_el, number,
                )
            except Exception as exc:
                logger.debug(f"Không set được SĐT bằng JS: {exc}")
            return _read_phone(inp_el) == number

        phone_filled = False
        for attempt in range(2):
            for by, value in phone_selectors:
                try:
                    inp = wait_for_element(driver, by, value, timeout=3, condition="visible")
                    if not inp:
                        continue
                    if _set_phone(inp, phone_number):
                        logger.info(f"✅ Đã điền SĐT: {phone_number}")
                        phone_filled = True
                        break
                except Exception:
                    continue
            if phone_filled:
                break
            time.sleep(1.0)

        if not phone_filled:
            logger.error(
                "❌ Không điền được số điện thoại Affiliate (ô nhập trống sau khi gõ) "
                "-> dừng dòng này thay vì bấm Next để ăn lỗi 'Phone number is required!'"
            )
            raise LoginFailedError("Thiếu SĐT Affiliate")
        else:
            # Kiểm tra lần cuối ngay trước khi submit: React có thể đã xoá giá trị
            for by, value in phone_selectors:
                try:
                    inp = driver.find_element(by, value)
                    if inp.is_displayed() and _read_phone(inp) == "":
                        if not _set_phone(inp, phone_number):
                            raise LoginFailedError("Thiếu SĐT Affiliate")
                        break
                except LoginFailedError:
                    raise
                except Exception:
                    continue

        # Kiểm tra ô Contact Email
        contact_email = hotmail_email
        try:
            email_inp = wait_for_element(
                driver, By.CSS_SELECTOR, "input[placeholder*='email address'], input[placeholder*='email'], input[placeholder*='Email']",
                timeout=2, condition="visible"
            )
            if email_inp:
                current_email_val = (email_inp.get_attribute("value") or "").strip()
                if current_email_val:
                    contact_email = current_email_val
                elif hotmail_email:
                    email_inp.clear()
                    safe_send_keys(email_inp, hotmail_email, delay=0.3)
                    contact_email = hotmail_email
        except Exception:
            pass

        # Đảm bảo checkbox điều khoản đã được tick
        try:
            cbs = driver.find_elements(By.CSS_SELECTOR, ".ant-checkbox")
            for cb in cbs:
                if cb.is_displayed() and "ant-checkbox-checked" not in (cb.get_attribute("class") or ""):
                    cb.click()
                    time.sleep(0.5)
        except Exception:
            pass

        time.sleep(1)

        # Chuẩn bị snapshot tempmail TRƯỚC khi bấm Submit/Send để không lỡ thư OTP đến nhanh
        tempmail_address = _resolve_tempmail_address(forward_email, contact_email or hotmail_email, forwarding_domain)
        if forward_email and "@" in forward_email:
            logger.info(f"Sử dụng Email Forwarding (Cột H) để lấy OTP Shopee Affiliate: {tempmail_address}")
        expected_acc_emails = [e for e in (contact_email, hotmail_email) if e and "@" in e]
        seen_ids = _get_existing_tempmail_ids(tempmail_address) if tempmail_address else set()

        # 6. Click "Verify & Submit" (hoặc "Send Verification Code" / tiếng Việt)
        submit_selectors = [
            (By.XPATH, "//button[contains(., 'Verify & Submit') or contains(., 'Xác minh & Gửi') or contains(., 'Xác minh và Gửi')]"),
            (By.CSS_SELECTOR, "button.mkt-btn.ant-btn-primary"),
            (By.XPATH, "//button[contains(., 'Send Verification Code') or contains(., 'Gửi mã xác minh') or contains(., 'Gửi mã')]"),
            (By.XPATH, "//span[contains(text(), 'Verify & Submit') or contains(text(), 'Xác minh & Gửi') or contains(text(), 'Gửi mã xác minh')]"),
        ]

        submit_clicked = False
        for by, value in submit_selectors:
            try:
                btn = wait_for_element(driver, by, value, timeout=5, condition="clickable")
                if btn:
                    btn_label = ""
                    try:
                        btn_label = (btn.text or "").strip()
                    except Exception:
                        pass
                    btn_label = btn_label or "Verify & Submit"
                    if not safe_click(btn, delay=2.5):
                        driver.execute_script("arguments[0].click();", btn)
                        time.sleep(2.5)
                    logger.info(f"✅ Đã click '{btn_label}'")
                    submit_clicked = True
                    break
            except Exception:
                continue

        if not submit_clicked:
            logger.error("❌ Không tìm thấy nút 'Verify & Submit' / 'Send Verification Code' trên form Affiliate")
            return "", ""

        # 7. Xử lý popup "Select verification method" → ưu tiên "Verify with Email" (nếu có) hoặc "Verify with Phone / SMS" (khi dùng Reg Fone)

        verify_email_selectors = [
            (By.XPATH, "//button[contains(., 'Verify with Email') or contains(., 'Xác minh bằng Email') or contains(., 'Xác minh qua Email') or contains(., 'Xác minh bằng email') or contains(., 'Xác minh qua email')]"),
            (By.XPATH, "//*[contains(@class, 'contact-verification-method-popup__option')][contains(., 'Email') or contains(., 'email')]"),
            (By.XPATH, "//*[contains(text(), 'Verify with Email') or contains(text(), 'Xác minh bằng Email') or contains(text(), 'Xác minh qua Email')]"),
        ]
        verify_sms_selectors = [
            (By.XPATH, "//button[contains(., 'Verify with Phone') or contains(., 'Verify by SMS') or contains(., 'Verify with SMS') or contains(., 'Xác minh bằng SMS') or contains(., 'Xác minh qua SMS') or contains(., 'Xác minh qua điện thoại') or contains(., 'Xác minh bằng số điện thoại')]"),
            (By.XPATH, "//*[contains(@class, 'contact-verification-method-popup__option')][contains(., 'Phone') or contains(., 'SMS') or contains(., 'điện thoại') or contains(., 'Telepon')]"),
            (By.XPATH, "//*[contains(text(), 'Verify with Phone') or contains(text(), 'Verify with SMS') or contains(text(), 'Xác minh bằng SMS') or contains(text(), 'Xác minh qua điện thoại')]"),
        ]
        email_method_clicked = False
        sms_method_clicked = False
        sms_prev_codes_count = 0
        sms_prev_code = ""
        can_use_sms = bool(otpgmail_client and isinstance(phone_order_info, dict) and phone_order_info.get("id"))

        if tempmail_address:
            for by, value in verify_email_selectors:
                try:
                    opt = wait_for_element(driver, by, value, timeout=5, condition="clickable")
                    if opt:
                        safe_click(opt, delay=1.0)
                        logger.info("✅ Đã chọn 'Verify with Email'")
                        email_method_clicked = True
                        break
                except Exception:
                    continue

        if not email_method_clicked and can_use_sms:
            for by, value in verify_sms_selectors:
                try:
                    opt = wait_for_element(driver, by, value, timeout=4, condition="clickable")
                    if opt:
                        # Gọi /next TRƯỚC khi bấm Confirm gửi SMS để nhà cung cấp mở đón mã mới
                        order_id_aff = phone_order_info.get("id", "")
                        existing_codes = phone_order_info.get("codes") or []
                        sms_prev_codes_count = len(existing_codes)
                        sms_prev_code = str(phone_order_info.get("code") or (existing_codes[-1] if existing_codes else "") or "")
                        if phone_order_info.get("received_any_code") or sms_prev_codes_count > 0:
                            try:
                                upd_ord = otpgmail_client.request_next_code(order_id_aff, region_name=region_name)
                                phone_order_info.update(upd_ord)
                                sms_prev_codes_count = len(phone_order_info.get("codes") or [])
                                sms_prev_code = str(phone_order_info.get("code") or sms_prev_code or "")
                            except Exception as next_exc:
                                logger.warning(f"Không gọi được /next trước khi chọn Verify with SMS: {next_exc}")
                        safe_click(opt, delay=1.0)
                        logger.info("✅ Đã chọn 'Verify with Phone / SMS'")
                        sms_method_clicked = True
                        break
                except Exception:
                    continue

        if email_method_clicked or sms_method_clicked:
            confirm_method_selectors = [
                (By.CSS_SELECTOR, "button.contact-verification-method-popup__confirm"),
                (By.XPATH, "//div[contains(@class, 'ant-modal')]//button[contains(@class, 'ant-btn-primary') and (contains(., 'Confirm') or contains(., 'Xác nhận'))]"),
                (By.CSS_SELECTOR, ".ant-modal button.ant-btn-primary"),
            ]
            for by, value in confirm_method_selectors:
                try:
                    cbtn = wait_for_element(driver, by, value, timeout=5, condition="clickable")
                    if cbtn:
                        safe_click(cbtn, delay=3.0)
                        logger.info(
                            f"✅ Đã click 'Confirm' chọn xác minh bằng {'Email' if email_method_clicked else 'SMS'}"
                        )
                        break
                except Exception:
                    continue

        # 8. Trang "Enter Verification Code" → lấy OTP qua Email hoặc SMS (OTPGmail)
        time.sleep(2)
        _wait_for_captcha(driver, allow_phone_verification=(login_method == "phone"))

        cur_verify_url = (driver.current_url or "").lower()
        try:
            cur_verify_body = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
        except Exception:
            cur_verify_body = ""
        is_sms_verify_page = (
            sms_method_clicked
            or (
                can_use_sms
                and not email_method_clicked
                and (
                    "/verify/sms" in cur_verify_url
                    or "/verify/otp" in cur_verify_url
                    or "sent via sms" in cur_verify_body
                    or "gửi qua sms" in cur_verify_body
                    or "tin nhắn sms" in cur_verify_body
                )
            )
        )

        otp_inp = wait_for_element(
            driver,
            By.CSS_SELECTOR,
            "input[autocomplete='one-time-code'], input[maxlength='6'], input[maxlength='1'], input[type='tel']",
            timeout=10,
            condition="visible",
        )
        if otp_inp and is_sms_verify_page and can_use_sms:
            order_id_aff = phone_order_info.get("id", "")
            if not sms_method_clicked and (phone_order_info.get("received_any_code") or len(phone_order_info.get("codes") or []) > 0):
                sms_prev_codes_count = len(phone_order_info.get("codes") or [])
                sms_prev_code = str(phone_order_info.get("code") or "")
                try:
                    upd_ord = otpgmail_client.request_next_code(order_id_aff, region_name=region_name)
                    phone_order_info.update(upd_ord)
                    sms_prev_codes_count = len(phone_order_info.get("codes") or [])
                except Exception as next_exc:
                    logger.debug(f"Bỏ qua lỗi /next khi trang đã ở verify/sms: {next_exc}")
            otp_code, latest_ord = otpgmail_client.wait_for_otp(
                order_id_aff,
                timeout=int(getattr(config, "OTPGMAIL_SMS_TIMEOUT", 180) or 180),
                poll_interval=5.0,
                previous_codes_count=sms_prev_codes_count,
                previous_code=sms_prev_code,
                auto_cancel_on_timeout=False,
                region_name=region_name,
                stop_check=stop_check,
            )
            if latest_ord:
                phone_order_info.update(latest_ord)
            if otp_code:
                phone_order_info["received_any_code"] = True
                if not _fill_shopee_otp_code(driver, otp_code):
                    otp_inp.click()
                    otp_inp.clear()
                    otp_inp.send_keys(otp_code)
                logger.info(f"✅ Đã điền mã OTP SMS Shopee Affiliate: {otp_code}")
                time.sleep(1.5)
                _click_shopee_action_button(
                    driver,
                    ("Next", "NEXT", "Verify", "Confirm", "Tiếp theo", "TIẾP THEO", "Xác nhận", "XÁC NHẬN", "Lanjut"),
                    timeout=6,
                )
            else:
                logger.error("❌ Không lấy được mã OTP SMS Shopee Affiliate từ otpgmail.net")
                return "", ""
        elif otp_inp and tempmail_address:
            otp_code = _fetch_shopee_email_otp(
                driver,
                tempmail_address,
                seen_ids=seen_ids,
                timeout=180,
                expected_account_emails=expected_acc_emails,
                explicit_address=bool((forward_email or "").strip()),
            )
            if otp_code:
                if not _fill_shopee_otp_code(driver, otp_code):
                    otp_inp.click()
                    otp_inp.clear()
                    otp_inp.send_keys(otp_code)
                logger.info(f"✅ Đã điền mã OTP Shopee Affiliate: {otp_code}")
                time.sleep(1.2)

                def _click_otp_next_btn() -> bool:
                    # Ưu tiên cuộn nút NEXT vào giữa màn hình (tránh bị cắt đáy ở cửa sổ 951x511) + fallback JS click
                    next_btn_selectors = [
                        (
                            By.XPATH,
                            "//button[normalize-space()='Next' or normalize-space()='NEXT'"
                            " or normalize-space()='Verify' or normalize-space()='Confirm'"
                            " or normalize-space()='Tiếp theo' or normalize-space()='TIẾP THEO'"
                            " or normalize-space()='Xác nhận' or normalize-space()='XÁC NHẬN'"
                            " or normalize-space()='ถัดไป' or normalize-space()='ยืนยัน' or normalize-space()='ตกลง']",
                        ),
                        (
                            By.XPATH,
                            "//button[contains(., 'Next') or contains(., 'NEXT') or contains(., 'Tiếp theo')"
                            " or contains(., 'Xác nhận') or contains(., 'ถัดไป') or contains(., 'ยืนยัน')]",
                        ),
                    ]
                    for by, value in next_btn_selectors:
                        try:
                            nbtn = wait_for_element(driver, by, value, timeout=4, condition="visible")
                            if not nbtn:
                                continue
                            if nbtn.get_attribute("disabled") is not None:
                                continue
                            try:
                                driver.execute_script(
                                    "arguments[0].scrollIntoView({block: 'center', inline: 'center'});",
                                    nbtn,
                                )
                                time.sleep(0.25)
                            except Exception:
                                pass
                            clicked_ok = safe_click(nbtn, delay=2.5)
                            if not clicked_ok:
                                driver.execute_script(
                                    """
                                    const el = arguments[0];
                                    try { el.scrollIntoView({block: 'center', inline: 'center'}); } catch (e) {}
                                    try { el.focus(); } catch (e) {}
                                    try { el.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true, cancelable: true})); } catch (e) {}
                                    try { el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true})); } catch (e) {}
                                    try { el.dispatchEvent(new PointerEvent('pointerup', {bubbles: true, cancelable: true})); } catch (e) {}
                                    try { el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true})); } catch (e) {}
                                    el.click();
                                    """,
                                    nbtn,
                                )
                                time.sleep(2.5)
                            logger.info("✅ Đã click 'NEXT' xác minh Email Shopee Affiliate!")
                            return True
                        except Exception:
                            continue
                    # Fallback JS thuần khi nút bị cắt khỏi viewport
                    try:
                        js_lbl = driver.execute_script(
                            """
                            const targets = new Set(['next', 'verify', 'confirm', 'tiếp theo', 'xác nhận', 'ถัดไป', 'ยืนยัน', 'ตกลง']);
                            for (const b of document.querySelectorAll('button, [role="button"]')) {
                                const st = getComputedStyle(b);
                                if (st.display === 'none' || st.visibility === 'hidden') continue;
                                if (b.disabled || b.hasAttribute('disabled')) continue;
                                const t = (b.innerText || b.textContent || '').replace(/\\s+/g, ' ').trim();
                                if (targets.has(t.toLowerCase())) {
                                    b.scrollIntoView({block: 'center', inline: 'center'});
                                    b.click();
                                    return t;
                                }
                            }
                            return '';
                            """
                        )
                        if js_lbl:
                            time.sleep(2.5)
                            logger.info(f"✅ Đã click '{js_lbl}' (JS fallback) xác minh Email Shopee Affiliate!")
                            return True
                    except Exception:
                        pass
                    return False

                _click_otp_next_btn()
            else:
                logger.error(f"Không lấy được mã OTP Shopee Affiliate từ {tempmail_address}")
                return "", ""
        elif not tempmail_address and otp_inp:
            logger.error("❌ Hiện ô nhập OTP Shopee Affiliate nhưng thiếu địa chỉ email / đơn SMS để lấy mã")
            return "", ""

        # 9. Chờ hiện thông báo "Registration Submitted Successfully!" rồi mới chuyển qua lấy Username + Affiliate ID
        logger.info("Đang chờ thông báo 'Registration Submitted Successfully!'...")
        reg_success = False
        wait_start = time.time()
        max_wait_success = getattr(config, "CAPTCHA_TIMEOUT", 300)

        driver.implicitly_wait(0)
        last_log_Bucket = 0
        last_retry_next_at = wait_start
        try:
            while time.time() - wait_start < max_wait_success:
                check_browser_alive(driver)
                if _is_shopee_phone_verification(driver):
                    logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
                    raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
                try:
                    cur_u = (driver.current_url or "").lower()
                    body_txt = driver.execute_script("return document.body ? document.body.innerText : '';") or ""
                    body_low = body_txt.lower()

                    if (
                        "registration submitted successfully" in body_low
                        or "thank you for signing up to our affiliate program" in body_low
                        or "learn more about shopee affiliates" in body_low
                        or "đăng ký thành công" in body_low
                        or "gửi đơn đăng ký thành công" in body_low
                        or "đã gửi đăng ký" in body_low
                        or "cảm ơn bạn đã đăng ký" in body_low
                        or "step=3" in cur_u
                        or "/dashboard" in cur_u
                        or "/offer" in cur_u
                    ):
                        logger.info("✅ Đã hiện thông báo 'Registration Submitted Successfully!' — Đăng ký Affiliate thành công!")
                        reg_success = True
                        break

                    # Nếu vẫn đang kẹt trên /verify/email hoặc /verify/sms mà đã điền đủ 6 số OTP và nút NEXT đang bật -> tự bấm lại!
                    if (
                        ("/verify/email" in cur_u or "/verify/sms" in cur_u)
                        and (time.time() - last_retry_next_at >= 6.0)
                    ):
                        retried_lbl = driver.execute_script(
                            """
                            const inps = Array.from(document.querySelectorAll("input[maxlength='1'], input[maxlength='6'], input[autocomplete='one-time-code'], input[type='tel']"));
                            const totalLen = inps.map(i => (i.value || '').trim()).join('').length;
                            if (totalLen < 6) return '';
                            const targets = new Set(['next', 'verify', 'confirm', 'tiếp theo', 'xác nhận', 'ถัดไป', 'ยืนยัน', 'ตกลง']);
                            for (const b of document.querySelectorAll('button, [role="button"]')) {
                                const st = getComputedStyle(b);
                                if (st.display === 'none' || st.visibility === 'hidden') continue;
                                if (b.disabled || b.hasAttribute('disabled')) continue;
                                if ((b.getAttribute('aria-disabled') || '').toLowerCase() === 'true') continue;
                                const t = (b.innerText || b.textContent || '').replace(/\\s+/g, ' ').trim();
                                if (targets.has(t.toLowerCase())) {
                                    b.scrollIntoView({block: 'center', inline: 'center'});
                                    b.click();
                                    return t;
                                }
                            }
                            return '';
                            """
                        )
                        if retried_lbl:
                            last_retry_next_at = time.time()
                            logger.info(f"🔄 Trang vẫn ở /verify/email với đủ 6 số OTP -> tự bấm lại nút '{retried_lbl}'!")
                except (BrowserClosedError, LoginFailedError):
                    raise
                except Exception as e:
                    if is_browser_closed_exception(e):
                        raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e

                elapsed = int(time.time() - wait_start)
                if elapsed // 10 > last_log_Bucket:
                    last_log_Bucket = elapsed // 10
                    logger.info(f"⏳ Đang chờ màn hình 'Registration Submitted Successfully!'... ({elapsed}s/{max_wait_success}s)")
                time.sleep(2)
        finally:
            try:
                driver.implicitly_wait(5)
            except Exception:
                pass

        if not reg_success:
            logger.error("❌ Chưa thấy thông báo 'Registration Submitted Successfully!' sau khi chờ. Dừng lấy Account Setting.")
            return "", ""

        time.sleep(2)
        logger.info("=== Đang chuyển qua lấy thông tin Username + Affiliate ID tại Account Setting ===")

        # 10. Truy cập /account_setting để lấy Username (Cột F) và Affiliate ID (Cột G)
        return _get_affiliate_account_setting(driver, affiliate_url)

    except (BrowserClosedError, LoginFailedError):
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.error(f"Lỗi đăng ký Affiliate: {e}")
        return "", ""


def _check_shopee_logged_in_user(driver: WebDriver) -> str:
    """
    Kiểm tra xem trang Shopee hiện tại đã đăng nhập sẵn chưa (có username ở góc phải trên cùng
    hoặc đã tự redirect khỏi /buyer/login về trang chủ).
    Trả về username nếu đã đăng nhập, hoặc chuỗi rỗng "" nếu chưa.
    """
    with zero_implicit_wait(driver):
        try:
            user_selectors = [
                (By.CSS_SELECTOR, ".navbar__username"),
                (By.CSS_SELECTOR, ".navbar__link--account"),
                (By.CSS_SELECTOR, "a[href*='/user/account']"),
                (By.XPATH, "//header//*[contains(@class, 'navbar__username')]"),
            ]
            for by, val in user_selectors:
                elems = driver.find_elements(by, val)
                for el in elems:
                    try:
                        txt = (el.text or "").strip()
                        if txt and txt.lower() not in ("log in", "login", "sign up", "đăng nhập", "đăng ký"):
                            return txt
                    except Exception:
                        continue

            cur_url = (driver.current_url or "").lower()
            if "buyer/login" not in cur_url and "buyer/signup" not in cur_url and "verify/" not in cur_url and "shopee." in cur_url:
                login_links = driver.find_elements(
                    By.XPATH,
                    "//header//a[normalize-space()='Log In' or normalize-space()='Login' or normalize-space()='Sign Up'"
                    " or normalize-space()='Đăng Nhập' or normalize-space()='Đăng nhập' or normalize-space()='Đăng Ký' or normalize-space()='Đăng ký']",
                )
                visible_login = [el for el in login_links if el.is_displayed()]
                if not visible_login:
                    for c in driver.get_cookies():
                        if c.get("name") in ("SPC_U", "SPC_ST"):
                            val = str(c.get("value") or "").strip()
                            if val and val.lower() not in ("-", "0", "null", "none", '""'):
                                return f"uid_{val}"
        except BrowserClosedError:
            raise
        except Exception as e:
            if is_browser_closed_exception(e):
                raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
            logger.debug(f"Lỗi khi kiểm tra trạng thái đã login Shopee: {e}")
    return ""


def _is_shopee_captcha_or_blocked(driver: WebDriver) -> bool:
    """
    Kiểm tra xem trang Shopee hiện tại có đang ở màn hình chặn traffic ('verify/traffic' / 'verify/traffic/error')
    hoặc thông báo 'Page Unavailable' / 'Please Try Again Later' / 'Verification can't be completed' hay không.
    """
    if is_shopee_white_captcha(driver, notify=True):
        return True
    with zero_implicit_wait(driver):
        try:
            cur_url = (driver.current_url or "").lower()
            if "verify/traffic" in cur_url:
                return True
            body_txt = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
            if (
                "please try again later" in body_txt
                or "verification can't be completed" in body_txt
                or "không thể hoàn tất xác minh" in body_txt
            ):
                return True
        except BrowserClosedError:
            raise
        except Exception as e:
            if is_browser_closed_exception(e):
                raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
    return False


def login_shopee_account_via_facebook(
    driver: WebDriver,
    fb_uid: str,
    fb_password: str,
    shopee_url: str,
    region_name: str = "Shopee.PH",
    hotmail_email: str = "",
    hotmail_password: str = "",
    recovery_email: str = "",
    new_hotmail_pass: str = "",
) -> bool:
    """
    Bước 2: Đăng nhập tài khoản Shopee (PH / MY / ID) bằng Facebook.
    Chỉ thực hiện đăng nhập tài khoản Shopee (chưa đăng ký Affiliate).

    Returns:
        True nếu đăng nhập tài khoản Shopee thành công.
    """
    logger.info(f"=== BƯỚC 2: Login tài khoản {region_name} bằng Facebook (URL: {shopee_url}) ===")

    try:
        _enable_shopee_antibot_bypass(driver)

        affiliate_url = config.SHOPEE_AFFILIATE_URLS.get(region_name, "")
        target_login_url = shopee_url
        if affiliate_url and "next=" not in shopee_url:
            sep = "&" if "?" in shopee_url else "?"
            target_login_url = f"{shopee_url}{sep}next={urllib.parse.quote(affiliate_url, safe='')}"

        _reuse_or_open_shopee_tab(driver, target_login_url)
        try:
            time.sleep(1.5)
            handle_security_check_ivs(driver, log_prefix="Facebook")
        except Exception:
            pass


        existing_user = ""
        already_logged_in = False
        need_affiliate_fallback = False
        need_lang_select = region_name in ("Shopee MY", "Shopee ID", "Shopee TH")
        for poll_idx in range(12):  # Tối đa 6s (12 * 0.5s)
            time.sleep(0.5)
            check_browser_alive(driver)
            if need_lang_select:
                _select_shopee_english_language(driver, region_name)
            if _is_shopee_phone_verification(driver):
                logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
                raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
            existing_user = _check_shopee_logged_in_user(driver)
            if existing_user:
                logger.info(
                    f"✅ Phát hiện nhanh đã đăng nhập sẵn {region_name} (user: '{existing_user}')!"
                )
                already_logged_in = True
                break
            if _is_shopee_captcha_or_blocked(driver):
                logger.info(
                    f"⚠️ Phát hiện trang Captcha / 'Please Try Again Later' ({driver.current_url[:60]}) "
                    f"-> Thử đăng nhập qua trang Affiliate..."
                )
                need_affiliate_fallback = True
                break
            # Với Shopee MY/ID: chờ ít nhất 2s (poll_idx >= 4) để hộp thoại chọn ngôn ngữ kịp render; Shopee.PH kiểm tra ngay
            if not need_lang_select or poll_idx >= 4:
                driver.implicitly_wait(0)
                try:
                    fb_btns = driver.find_elements(By.XPATH, "//button[contains(., 'Facebook')]")
                    if fb_btns and any(b.is_displayed() for b in fb_btns):
                        if need_lang_select:
                            _select_shopee_english_language(driver, region_name)
                        break
                except Exception:
                    pass
                finally:
                    try:
                        driver.implicitly_wait(5)
                    except Exception:
                        pass

        if already_logged_in:
            return True

        if not need_affiliate_fallback:
            handles_before_click = set(driver.window_handles)
            shopee_handle = driver.current_window_handle

            if not _click_facebook_login_button(driver, region_name):
                if _is_shopee_phone_verification(driver):
                    logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
                    raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
                existing_user = _check_shopee_logged_in_user(driver)
                if existing_user:
                    logger.info(f"✅ Đã đăng nhập sẵn {region_name} (username: '{existing_user}')!")
                    return True
                elif _is_shopee_captcha_or_blocked(driver):
                    logger.info(
                        f"⚠️ Phát hiện trang Captcha / 'Please Try Again Later' ({driver.current_url[:60]}) "
                        f"-> Thử đăng nhập qua trang Affiliate..."
                    )
                    need_affiliate_fallback = True
                else:
                    raise LoginFailedError(f"Không tìm thấy nút Facebook trên {region_name}")
            else:
                if _is_shopee_phone_verification(driver):
                    logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
                    raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
                # Nếu sau khi bấm nút Facebook mà Shopee bật Captcha kéo hình trước khi mở popup FB -> chờ giải captcha
                if not (set(driver.window_handles) - handles_before_click):
                    _wait_for_captcha(driver)
                    if not (set(driver.window_handles) - handles_before_click) and "buyer/login" in (driver.current_url or "").lower():
                        _click_facebook_login_button(driver, region_name)
                if _is_shopee_captcha_or_blocked(driver):
                    logger.info(
                        "⚠️ Phát hiện 'Please Try Again Later' sau khi bấm FB -> Thử đăng nhập qua trang Affiliate..."
                    )
                    need_affiliate_fallback = True
                else:
                    if not _handle_facebook_popup(
                        driver, fb_uid, fb_password, handles_before_click, shopee_handle,
                        hotmail_email, hotmail_password, recovery_email, new_hotmail_pass,
                        region_name=region_name,
                    ):
                        raise LoginFailedError(f"Xử lý popup Facebook thất bại ({region_name})")

        if need_affiliate_fallback and affiliate_url:
            logger.info(f"Truy cập trang Affiliate để thực hiện login FB: {affiliate_url}")
            driver.get(affiliate_url)
            time.sleep(4)
            wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
            time.sleep(2)
            # Click nút Enter nếu có
            driver.implicitly_wait(0)
            try:
                enter_els = [
                    e for e in driver.find_elements(
                        By.XPATH,
                        "//a[contains(@class,'home-btn') or normalize-space()='Enter' or normalize-space()='ENTER' or normalize-space()='Tham gia ngay' or normalize-space()='Đăng ký ngay' or normalize-space()='Bắt đầu' or normalize-space()='Vào ngay']"
                        " | //button[normalize-space()='Enter' or normalize-space()='ENTER' or normalize-space()='Tham gia ngay' or normalize-space()='Đăng ký ngay' or normalize-space()='Bắt đầu' or normalize-space()='Vào ngay']",
                    )
                    if e.is_displayed()
                ]
                if enter_els:
                    if not safe_click(enter_els[0], delay=3.0):
                        driver.execute_script("arguments[0].click();", enter_els[0])
                        time.sleep(3.0)
                    wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
                    time.sleep(2)
            except Exception:
                pass
            finally:
                driver.implicitly_wait(5)

            if _is_shopee_phone_verification(driver):
                logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
                raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")

            if "buyer/login" in (driver.current_url or "").lower():
                handles_before_login = set(driver.window_handles)
                login_handle = driver.current_window_handle
                if _click_facebook_login_button(driver, region_name):
                    _handle_facebook_popup(
                        driver, fb_uid, fb_password, handles_before_login, login_handle,
                        hotmail_email, hotmail_password, recovery_email, new_hotmail_pass,
                        region_name=region_name,
                    )

        time.sleep(2)
        ensure_valid_window(driver, url_hint="shopee")
        _accept_shopee_consent_modal_if_present(driver)
        if _is_shopee_phone_verification(driver):
            logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' sau khi login FB -> Bỏ qua luồng này!")
            raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
        if not _wait_for_captcha(driver):
            raise LoginFailedError(f"Không qua được màn hình xác minh/captcha trên {region_name}")

        post_fb_deadline = time.time() + 55.0
        while time.time() < post_fb_deadline:
            check_browser_alive(driver)
            ensure_valid_window(driver, url_hint="shopee")
            if _accept_shopee_consent_modal_if_present(driver):
                post_fb_deadline = max(post_fb_deadline, time.time() + 25.0)
                continue
            if _is_shopee_phone_verification(driver):
                logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
                raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
            if is_shopee_white_captcha(driver, notify=True):
                logger.error(f"❌ Phát hiện Captcha trắng trên {region_name} (URL: {driver.current_url})")
                raise LoginFailedError("Captcha trắng")
            cur_u = (driver.current_url or "").lower()
            if ("shopee." in cur_u and "buyer/login" not in cur_u and "verify/" not in cur_u and "facebook.com" not in cur_u) or _check_shopee_logged_in_user(driver):
                break
            t_cap = time.time()
            if not _wait_for_captcha(driver):
                raise LoginFailedError(f"Không qua được màn hình xác minh/captcha trên {region_name}")
            if time.time() - t_cap >= 3.0:
                post_fb_deadline = max(post_fb_deadline, time.time() + 30.0)
            time.sleep(1)

        if _is_shopee_phone_verification(driver):
            logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
            raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
        if is_shopee_white_captcha(driver, notify=True):
            logger.error(f"❌ Phát hiện Captcha trắng trên {region_name} (URL: {driver.current_url})")
            raise LoginFailedError("Captcha trắng")

        current_url = driver.current_url or ""
        cur_low = current_url.lower()
        logged_user = _check_shopee_logged_in_user(driver)
        is_auth_shopee_page = (
            "shopee." in cur_low
            and "buyer/login" not in cur_low
            and "verify/" not in cur_low
            and "facebook.com" not in cur_low
            and ("affiliate.shopee." in cur_low or bool(logged_user))
        )
        if logged_user or is_auth_shopee_page:
            logger.info(f"✅ Bước 2: Đăng nhập tài khoản {region_name} bằng Facebook thành công! URL: {current_url}")
            return True

        logger.error(f"❌ Bước 2: Chưa xác nhận đăng nhập thành công trên {region_name}. URL: {current_url}")
        return False

    except (BrowserClosedError, LoginFailedError):
        raise
    except Exception as e:
        if is_browser_closed_exception(e, driver):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.error(f"Lỗi login {region_name}: {e}")
        raise LoginFailedError(f"Lỗi login {region_name}: {e}")


def login_shopee_account_via_google(
    driver: WebDriver,
    gmail_email: str,
    gmail_password: str,
    shopee_url: str,
    region_name: str = "Shopee.PH",
    recovery_email: str = "",
    twofa_secret: str = "",
) -> bool:
    """
    Bước 2 (Tab Reg Gmail): Đăng nhập tài khoản Shopee (PH / MY / ID) bằng Google (Gmail).

    Returns:
        True nếu đăng nhập tài khoản Shopee thành công.
    """
    logger.info(f"=== BƯỚC 2: Login tài khoản {region_name} bằng Gmail (URL: {shopee_url}) ===")

    try:
        _enable_shopee_antibot_bypass(driver)

        affiliate_url = config.SHOPEE_AFFILIATE_URLS.get(region_name, "")
        target_login_url = shopee_url
        if affiliate_url and "next=" not in shopee_url:
            sep = "&" if "?" in shopee_url else "?"
            target_login_url = f"{shopee_url}{sep}next={urllib.parse.quote(affiliate_url, safe='')}"

        _reuse_or_open_shopee_tab(driver, target_login_url)
        try:
            time.sleep(1.5)
            handle_security_check_ivs(driver, log_prefix="Gmail")
        except Exception:
            pass

        already_logged_in = False
        need_affiliate_fallback = False
        need_lang_select = region_name in ("Shopee MY", "Shopee ID", "Shopee TH")
        for poll_idx in range(12):  # Tối đa 6s (12 * 0.5s)
            time.sleep(0.5)
            check_browser_alive(driver)
            if need_lang_select:
                _select_shopee_english_language(driver, region_name)
            if _is_shopee_phone_verification(driver):
                logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
                raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
            existing_user = _check_shopee_logged_in_user(driver)
            if existing_user:
                logger.info(f"✅ Phát hiện nhanh đã đăng nhập sẵn {region_name} (user: '{existing_user}')!")
                already_logged_in = True
                break
            if _is_shopee_captcha_or_blocked(driver):
                logger.info(
                    f"⚠️ Phát hiện trang Captcha / 'Please Try Again Later' ({driver.current_url[:60]}) "
                    f"-> Thử đăng nhập Google qua trang Affiliate..."
                )
                need_affiliate_fallback = True
                break
            if not need_lang_select or poll_idx >= 4:
                driver.implicitly_wait(0)
                try:
                    g_btns = driver.find_elements(
                        By.XPATH, "//button[contains(., 'Google') and not(contains(., 'Google Play'))]"
                    )
                    if g_btns and any(b.is_displayed() for b in g_btns):
                        if need_lang_select:
                            _select_shopee_english_language(driver, region_name)
                        break
                except Exception:
                    pass
                finally:
                    try:
                        driver.implicitly_wait(5)
                    except Exception:
                        pass

        if already_logged_in:
            return True

        if not need_affiliate_fallback:
            handles_before_click = set(driver.window_handles)
            shopee_handle = driver.current_window_handle

            if not _click_google_login_button(driver, region_name):
                if _is_shopee_phone_verification(driver):
                    logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
                    raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
                existing_user = _check_shopee_logged_in_user(driver)
                if existing_user:
                    logger.info(f"✅ Đã đăng nhập sẵn {region_name} (username: '{existing_user}')!")
                    return True
                elif _is_shopee_captcha_or_blocked(driver):
                    logger.info(
                        f"⚠️ Phát hiện trang Captcha / 'Please Try Again Later' ({driver.current_url[:60]}) "
                        f"-> Thử đăng nhập Google qua trang Affiliate..."
                    )
                    need_affiliate_fallback = True
                else:
                    raise LoginFailedError(f"Không tìm thấy nút Google trên {region_name}")
            else:
                if _is_shopee_phone_verification(driver):
                    logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
                    raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
                if not (set(driver.window_handles) - handles_before_click):
                    _wait_for_captcha(driver)
                    if (
                        not (set(driver.window_handles) - handles_before_click)
                        and "buyer/login" in (driver.current_url or "").lower()
                    ):
                        _click_google_login_button(driver, region_name)
                if _is_shopee_captcha_or_blocked(driver):
                    logger.info(
                        "⚠️ Phát hiện 'Please Try Again Later' sau khi bấm Google -> Thử đăng nhập qua trang Affiliate..."
                    )
                    need_affiliate_fallback = True
                else:
                    if not _handle_google_popup(
                        driver, gmail_email, gmail_password, handles_before_click, shopee_handle,
                        recovery_email, twofa_secret,
                    ):
                        raise LoginFailedError(f"Xử lý popup Google thất bại ({region_name})")

        if need_affiliate_fallback and affiliate_url:
            logger.info(f"Truy cập trang Affiliate để thực hiện login Google: {affiliate_url}")
            try:
                driver.get(affiliate_url)
            except TimeoutException:
                try:
                    driver.execute_script("window.stop();")
                except Exception:
                    pass
            time.sleep(4)
            wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
            time.sleep(2)
            if need_lang_select:
                _select_shopee_english_language(driver, region_name)

            driver.implicitly_wait(0)
            try:
                enter_els = [
                    e for e in driver.find_elements(
                        By.XPATH,
                        "//a[contains(@class,'home-btn') or normalize-space()='Enter' or normalize-space()='ENTER' or normalize-space()='Tham gia ngay' or normalize-space()='Đăng ký ngay' or normalize-space()='Bắt đầu' or normalize-space()='Vào ngay']"
                        " | //button[normalize-space()='Enter' or normalize-space()='ENTER' or normalize-space()='Tham gia ngay' or normalize-space()='Đăng ký ngay' or normalize-space()='Bắt đầu' or normalize-space()='Vào ngay']",
                    )
                    if e.is_displayed()
                ]
                if enter_els:
                    if not safe_click(enter_els[0], delay=3.0):
                        driver.execute_script("arguments[0].click();", enter_els[0])
                        time.sleep(3.0)
                    wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
                    time.sleep(2)
            except Exception:
                pass
            finally:
                driver.implicitly_wait(5)

            if _is_shopee_phone_verification(driver):
                logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
                raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")

            if "buyer/login" in (driver.current_url or "").lower():
                handles_before_login = set(driver.window_handles)
                login_handle = driver.current_window_handle
                if _click_google_login_button(driver, region_name):
                    _handle_google_popup(
                        driver, gmail_email, gmail_password, handles_before_login, login_handle,
                        recovery_email, twofa_secret,
                    )

        time.sleep(2)
        ensure_valid_window(driver, url_hint="shopee")
        _complete_shopee_social_signup_if_prompted(driver)
        if _is_shopee_phone_verification(driver):
            logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' sau khi login Gmail -> Bỏ qua luồng này!")
            raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
        if not _wait_for_captcha(driver):
            raise LoginFailedError(f"Không qua được màn hình xác minh/captcha trên {region_name}")

        # Chờ tối đa 55s để Shopee hoàn tất điều hướng sau Google OAuth hoặc bật captcha chậm (nếu giải captcha xong thì gia hạn thêm 30s)
        post_oauth_deadline = time.time() + 55.0
        while time.time() < post_oauth_deadline:
            check_browser_alive(driver)
            ensure_valid_window(driver, url_hint="shopee")
            if _accept_shopee_consent_modal_if_present(driver):
                post_oauth_deadline = max(post_oauth_deadline, time.time() + 25.0)
                continue
            _complete_shopee_social_signup_if_prompted(driver)
            if _is_shopee_phone_verification(driver):
                logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
                raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
            if is_shopee_white_captcha(driver, notify=True):
                logger.error(f"❌ Phát hiện Captcha trắng trên {region_name} (URL: {driver.current_url})")
                raise LoginFailedError("Captcha trắng")
            cur_u = (driver.current_url or "").lower()
            if ("shopee." in cur_u and "buyer/login" not in cur_u and "verify/" not in cur_u and "accounts.google.com" not in cur_u) or _check_shopee_logged_in_user(driver):
                break
            t_cap = time.time()
            if not _wait_for_captcha(driver):
                raise LoginFailedError(f"Không qua được màn hình xác minh/captcha trên {region_name}")
            if time.time() - t_cap >= 3.0:
                post_oauth_deadline = max(post_oauth_deadline, time.time() + 30.0)
            time.sleep(1)

        if _is_shopee_phone_verification(driver):
            logger.warning("⚠️ Phát hiện màn hình 'Mobile Phone Verification' trên Shopee -> Bỏ qua luồng này!")
            raise LoginFailedError("Shopee yêu cầu xác minh SĐT (Mobile Phone Verification)")
        if is_shopee_white_captcha(driver, notify=True):
            logger.error(f"❌ Phát hiện Captcha trắng trên {region_name} (URL: {driver.current_url})")
            raise LoginFailedError("Captcha trắng")

        current_url = driver.current_url or ""
        cur_low = current_url.lower()
        logged_user = _check_shopee_logged_in_user(driver)
        is_auth_shopee_page = (
            "shopee." in cur_low
            and "buyer/login" not in cur_low
            and "verify/" not in cur_low
            and "accounts.google.com" not in cur_low
            and ("affiliate.shopee." in cur_low or bool(logged_user))
        )
        if logged_user or is_auth_shopee_page:
            logger.info(f"✅ Bước 2: Đăng nhập tài khoản {region_name} bằng Gmail thành công! URL: {current_url}")
            return True

        logger.error(f"❌ Bước 2: Chưa xác nhận đăng nhập thành công trên {region_name}. URL: {current_url}")
        return False

    except (BrowserClosedError, LoginFailedError):
        raise
    except Exception as e:
        if is_browser_closed_exception(e, driver):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.error(f"Lỗi login Gmail trên {region_name}: {e}")
        raise LoginFailedError(f"Lỗi login Gmail trên {region_name}: {e}")


def register_shopee_affiliate(
    driver: WebDriver,
    fb_uid: str,
    fb_password: str,
    region_name: str = "Shopee.PH",
    hotmail_email: str = "",
    forwarding_domain: str = "nguyenmaucole.io.vn",
    skip_social_link: bool = False,
    login_method: str = "facebook",
    gmail_password: str = "",
    recovery_email: str = "",
    twofa_secret: str = "",
    forward_email: str = "",
    phone_number_override: str = "",
    otpgmail_client=None,
    phone_order_info: Optional[dict] = None,
    shopee_password: str = "",
    stop_check=None,
) -> Tuple[bool, str, str]:
    """
    Đăng ký Shopee Affiliate theo thị trường đã chọn (hỗ trợ Tab Reg Clone, Tab Reg Gmail và Tab Reg Fone).

    Returns:
        Tuple (success, username, affiliate_id)
    """
    logger.info(f"=== Reg Aff Shopee ({region_name}) ===")
    try:
        affiliate_url = config.SHOPEE_AFFILIATE_URLS.get(region_name, "")
        if not affiliate_url:
            logger.error(f"Không tìm thấy URL Affiliate cho thị trường {region_name}")
            return False, "", ""
        _switch_to_shopee_tab(driver, target_url=affiliate_url, region_name=region_name)
        _enable_shopee_antibot_bypass(driver)

        is_shopee_ph = _is_shopee_ph_region(region_name, affiliate_url)
        is_shopee_my_or_id = _is_shopee_my_or_id_region(region_name, affiliate_url)
        is_shopee_vn = _is_shopee_vn_region(region_name, affiliate_url)
        is_shopee_th = _is_shopee_th_region(region_name, affiliate_url)
        effective_skip_social = (skip_social_link or is_shopee_ph or is_shopee_vn or is_shopee_th) and not is_shopee_my_or_id

        fb_profile_url = (
            f"https://www.facebook.com/profile.php?id={fb_uid}"
            if fb_uid and not effective_skip_social and not is_shopee_my_or_id and not is_shopee_vn and not is_shopee_th
            else ""
        )
        if fb_profile_url:
            logger.info(f"FB Profile URL: {fb_profile_url}")

        username, affiliate_id = _register_affiliate(
            driver,
            affiliate_url,
            fb_profile_url,
            fb_uid,
            fb_password,
            region_name,
            hotmail_email,
            forwarding_domain,
            skip_social_link=effective_skip_social,
            login_method=login_method,
            gmail_password=gmail_password,
            recovery_email=recovery_email,
            twofa_secret=twofa_secret,
            forward_email=forward_email,
            phone_number_override=phone_number_override,
            otpgmail_client=otpgmail_client,
            phone_order_info=phone_order_info,
            shopee_password=shopee_password,
            stop_check=stop_check,
        )
        if username or affiliate_id:
            return True, username, affiliate_id
        return False, "", ""

    except (BrowserClosedError, LoginFailedError):
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.error(f"Lỗi đăng ký Affiliate {region_name}: {e}")
        raise LoginFailedError(f"Lỗi đăng ký Affiliate {region_name}: {e}")


def login_shopee_via_facebook(
    driver: WebDriver,
    fb_uid: str,
    fb_password: str,
    shopee_url: str,
    region_name: str = "Shopee",
    new_shopee_password: str = "",
    hotmail_email: str = "",
    forwarding_domain: str = "nguyenmaucole.io.vn",
    forward_email: str = "",
) -> Tuple[bool, str, str]:
    """
    Hàm tương thích gộp cả Login Shopee bằng Facebook + Đăng ký Shopee Affiliate.
    """
    ok = login_shopee_account_via_facebook(driver, fb_uid, fb_password, shopee_url, region_name)
    if not ok:
        return False, "", ""
    return register_shopee_affiliate(
        driver,
        fb_uid,
        fb_password,
        region_name,
        hotmail_email,
        forwarding_domain,
        forward_email=forward_email,
    )


# ============================================================
# TAB REG FONE: ĐĂNG KÝ SHOPEE BẰNG SĐT (OTPGMAIL) & THÊM EMAIL
# ============================================================

def _set_react_input_value(driver: WebDriver, el, value: str) -> bool:
    """Điền giá trị vào ô React controlled-input an toàn (gõ phím trước, dự phòng JS native setter)."""
    target = str(value or "")
    try:
        driver.execute_script("arguments[0].scrollIntoView({block: 'center', inline: 'center'});", el)
        time.sleep(0.15)
    except Exception:
        pass
    try:
        el.click()
        time.sleep(0.1)
    except Exception:
        pass
    try:
        el.send_keys(Keys.CONTROL, "a")
        el.send_keys(Keys.BACKSPACE)
    except Exception:
        try:
            el.clear()
        except Exception:
            pass
    try:
        safe_send_keys(el, target, delay=0.2)
    except Exception:
        pass
    try:
        cur = (el.get_attribute("value") or "").strip()
        if cur == target or (re.sub(r"\D", "", cur) == re.sub(r"\D", "", target) and target.isdigit()):
            return True
    except Exception:
        pass
    try:
        driver.execute_script(
            """
            const el = arguments[0], val = arguments[1];
            const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
            setter.call(el, val);
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            el.dispatchEvent(new Event('blur', {bubbles: true}));
            """,
            el,
            target,
        )
        time.sleep(0.2)
        cur = (el.get_attribute("value") or "").strip()
        return cur == target or (bool(target) and cur != "")
    except Exception:
        return False


def _fill_shopee_otp_code(driver: WebDriver, otp_code: str) -> bool:
    """
    Điền mã OTP 6 số lên Shopee — hỗ trợ cả 2 kiểu giao diện:
      - 6 ô rời (input[maxlength='1'] x 6)
      - 1 ô gộp (input[autocomplete='one-time-code'] / input[maxlength='6'] / input[type='tel'])
    """
    code = re.sub(r"\D", "", str(otp_code or ""))
    if not code:
        return False

    with zero_implicit_wait(driver):
        try:
            single_boxes = [
                el for el in driver.find_elements(By.CSS_SELECTOR, "input[maxlength='1']")
                if el.is_displayed() and el.is_enabled()
            ]
            if len(single_boxes) >= len(code):
                try:
                    single_boxes[0].click()
                    time.sleep(0.15)
                    for idx, ch in enumerate(code):
                        box = single_boxes[idx]
                        box.click()
                        box.send_keys(Keys.CONTROL, "a")
                        box.send_keys(ch)
                        time.sleep(0.08)
                    entered = "".join((single_boxes[i].get_attribute("value") or "") for i in range(len(code)))
                    if entered == code:
                        return True
                except Exception:
                    pass
                # Fallback JS từng ô
                try:
                    for idx, ch in enumerate(code):
                        _set_react_input_value(driver, single_boxes[idx], ch)
                    entered = "".join((single_boxes[i].get_attribute("value") or "") for i in range(len(code)))
                    if entered == code:
                        return True
                except Exception:
                    pass
        except Exception:
            pass

    otp_selectors = [
        (By.CSS_SELECTOR, "input[autocomplete='one-time-code']"),
        (By.CSS_SELECTOR, "input[maxlength='6']"),
        (By.CSS_SELECTOR, "input[name*='otp' i], input[name*='code' i], input[name*='vcode' i]"),
        (By.CSS_SELECTOR, "input[type='tel'], input[inputmode='numeric']"),
        (By.XPATH, "//input[contains(@placeholder, 'code') or contains(@placeholder, 'OTP') or contains(@placeholder, 'mã') or contains(@placeholder, 'Mã') or contains(@placeholder, 'Kode')]"),
    ]
    for by, val in otp_selectors:
        try:
            el = wait_for_element(driver, by, val, timeout=3, condition="visible")
            if el and _set_react_input_value(driver, el, code):
                return True
        except Exception:
            continue
    return False


def _click_shopee_action_button(
    driver: WebDriver,
    labels: Tuple[str, ...],
    timeout: float = 5.0,
    delay: float = 2.0,
) -> Optional[str]:
    """Tìm và bấm nút bấm đầu tiên khớp danh sách nhãn (ưu tiên khớp chính xác, fallback contains)."""
    if not labels:
        return None
    deadline = time.time() + max(0.5, float(timeout))
    low_labels = [lb.strip().lower() for lb in labels if lb and lb.strip()]

    with zero_implicit_wait(driver):
        while time.time() < deadline:
            try:
                candidates = driver.find_elements(
                    By.CSS_SELECTOR,
                    "button, [role='button'], a.btn, a[class*='btn']",
                )
                exact_el = None
                partial_el = None
                exact_txt = ""
                partial_txt = ""
                for el in candidates:
                    try:
                        if not el.is_displayed():
                            continue
                        if el.get_attribute("disabled") is not None:
                            continue
                        cls = (el.get_attribute("class") or "").lower()
                        if "disabled" in cls and "btn" in cls:
                            continue
                        txt = " ".join((el.text or "").split()).strip()
                        if not txt:
                            continue
                        txt_low = txt.lower()
                        if txt_low in low_labels and exact_el is None:
                            exact_el = el
                            exact_txt = txt
                            break
                        if partial_el is None and any(lb in txt_low for lb in low_labels):
                            partial_el = el
                            partial_txt = txt
                    except Exception:
                        continue

                chosen = exact_el or partial_el
                chosen_txt = exact_txt or partial_txt
                if chosen is not None:
                    try:
                        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", chosen)
                        time.sleep(0.2)
                    except Exception:
                        pass
                    if not safe_click(chosen, delay=delay):
                        driver.execute_script("arguments[0].click();", chosen)
                        time.sleep(delay)
                    return chosen_txt
            except Exception:
                pass
            time.sleep(0.4)
    return None


def _try_select_sms_delivery_modal(driver: WebDriver) -> bool:
    """
    Xử lý các hộp thoại trung gian khi Shopee đăng ký bằng SĐT:
      0. Hộp thoại "Review Shopee Account Policies" (Terms of Service & Privacy Policy) -> bấm 'Agree' / 'Setuju' / 'Đồng ý' / 'ยอมรับ'
      1. Hộp thoại chọn kênh nhận OTP (WhatsApp / Zalo / Cuộc gọi / SMS) -> luôn ưu tiên chọn SMS
      2. Hộp thoại xác nhận gửi OTP qua SMS -> bấm OK / Continue / Confirm / Send via SMS
    Trả về True nếu đã bấm một nút trong hộp thoại.
    """
    # -1. Hộp thoại Marketing / Policies ('Accept' / 'Agree' / 'ยอมรับ') trên Shopee TH & các thị trường
    if _accept_shopee_consent_modal_if_present(driver):
        return True

    try:
        body_low = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
    except Exception:
        return False

    # 0. Hộp thoại "Review Shopee Account Policies" -> bấm Agree (nút cam chính)
    if any(
        k in body_low
        for k in (
            "review shopee account policies",
            "terms of service & privacy policy",
            "terms of service and privacy policy",
            "tinjau kebijakan akun shopee",
            "kebijakan privasi",
            "syarat layanan",
            "điều khoản dịch vụ",
            "chính sách bảo mật",
            "นโยบายบัญชี shopee",
            "เงื่อนไขการให้บริการ",
        )
    ):
        clicked_agree = _click_shopee_action_button(
            driver,
            ("agree", "i agree", "accept", "setuju", "đồng ý", "chấp nhận", "ยอมรับ", "ตกลง"),
            timeout=2.5,
            delay=2.0,
        )
        if clicked_agree:
            logger.info(f"✅ Đã bấm '{clicked_agree}' chấp nhận Shopee Account Policies")
            return True

    # 1. Nếu Shopee mặc định Zalo/WhatsApp và hiện link "Other methods" / "Các phương thức khác" -> mở ra chọn SMS
    if any(k in body_low for k in ("whatsapp", "zalo", "phone call", "cuộc gọi", "โทร")):
        clicked_sms = _click_shopee_action_button(
            driver,
            (
                "send via sms",
                "verify via sms",
                "receive via sms",
                "use sms",
                "sms",
                "gửi qua sms",
                "gửi mã qua sms",
                "nhận mã qua sms",
                "xác minh qua sms",
                "kirim melalui sms",
                "hantar melalui sms",
                "ส่งผ่าน sms",
                "ส่งรหัสผ่าน sms",
            ),
            timeout=1.5,
            delay=2.0,
        )
        if clicked_sms:
            logger.info(f"✅ Đã chọn nhận OTP qua SMS ('{clicked_sms}')")
            return True
        clicked_other = _click_shopee_action_button(
            driver,
            (
                "other methods",
                "other verification methods",
                "try another way",
                "các phương thức khác",
                "phương thức xác minh khác",
                "cách khác",
                "metode lain",
                "cara lain",
                "วิธีอื่น",
            ),
            timeout=1.5,
            delay=1.5,
        )
        if clicked_other:
            logger.info(f"ℹ️ Đã bấm '{clicked_other}' để mở danh sách chọn kênh SMS...")
            clicked_sms2 = _click_shopee_action_button(
                driver,
                (
                    "sms",
                    "send via sms",
                    "gửi qua sms",
                    "nhận mã qua sms",
                    "kirim melalui sms",
                    "hantar melalui sms",
                    "ส่งผ่าน sms",
                ),
                timeout=3.0,
                delay=2.0,
            )
            if clicked_sms2:
                logger.info(f"✅ Đã chọn kênh SMS ('{clicked_sms2}')")
                return True

    # 2. Hộp thoại xác nhận gửi OTP ("We will send a verification code via SMS to ...") -> OK / Continue / Confirm
    if any(
        k in body_low
        for k in (
            "send a verification code",
            "send verification code",
            "verification code will be sent",
            "gửi mã xác minh",
            "gửi mã xác thực",
            "kode verifikasi akan dikirim",
            "kod pengesahan akan dihantar",
            "ส่งรหัสยืนยัน",
        )
    ):
        clicked_ok = _click_shopee_action_button(
            driver,
            ("send via sms", "gửi qua sms", "ส่งผ่าน sms", "ok", "continue", "confirm", "tiếp tục", "xác nhận", "đồng ý", "lanjut", "teruskan", "ตกลง", "ยืนยัน", "ดำเนินการต่อ"),
            timeout=2.0,
            delay=2.0,
        )
        if clicked_ok:
            logger.info(f"✅ Đã xác nhận hộp thoại gửi SMS ('{clicked_ok}')")
            return True

    return False


def _handle_shopee_ivs_flexible(
    driver: WebDriver,
    *,
    current_password: str = "",
    tempmail_address: str = "",
    expected_account_emails: Optional[List[str]] = None,
    explicit_address: bool = False,
    otpgmail_client=None,
    phone_order_info: Optional[dict] = None,
    stop_check=None,
    log_prefix: str = "",
) -> Tuple[bool, str]:
    """
    Xử lý linh hoạt trang Security Check (`/verify/ivs`) của Shopee cho cả 3 phương thức:
      1. Verify by Password (nếu truyền `current_password` và trang có nút Verify by Password)
      2. Verify by SMS (nếu truyền `otpgmail_client` + `phone_order_info` — tự gọi `/next` lấy mã miễn phí)
      3. Verify by Email Link (nếu truyền `tempmail_address`)
    Trả về `(ok, method_used)`.
    """
    prefix = f"{log_prefix}: " if log_prefix else ""
    try:
        url = (driver.current_url or "").lower()
        body = driver.execute_script("return document.body ? document.body.innerText : '';") or ""
    except Exception:
        return False, "error"
    body_low = body.lower()

    is_ivs = (
        "/verify/ivs" in url
        or "security check" in body_low
        or "kiểm tra bảo mật" in body_low
        or "xác minh bảo mật" in body_low
        or "pemeriksaan keamanan" in body_low
        or "pemeriksaan keselamatan" in body_low
    )
    if not is_ivs:
        return True, "not_ivs"

    has_pwd_btn = any(
        k in body_low
        for k in ("verify by password", "xác minh bằng mật khẩu", "verifikasi dengan kata sandi", "sahkan dengan kata laluan")
    )
    has_sms_btn = any(
        k in body_low
        for k in ("verify by sms", "xác minh bằng sms", "xác minh qua sms", "verifikasi melalui sms", "sahkan melalui sms", "verify by phone")
    )
    has_email_btn = any(
        k in body_low
        for k in (
            "verify by email link",
            "verify by email",
            "xác minh bằng đường dẫn email",
            "xác minh bằng liên kết email",
            "xác minh qua email",
            "xác minh bằng email",
        )
    )

    # 1. Ưu tiên Verify by Password nếu biết mật khẩu hiện tại (nhanh nhất, không cần đợi SMS/Email)
    if current_password and has_pwd_btn:
        clicked = _click_shopee_action_button(
            driver,
            ("verify by password", "xác minh bằng mật khẩu", "verifikasi dengan kata sandi", "sahkan dengan kata laluan"),
            timeout=5,
            delay=2.0,
        )
        if clicked:
            logger.info(f"{prefix}✅ Đã chọn '{clicked}' trên trang Security check")
            pwd_inp = wait_for_element(driver, By.CSS_SELECTOR, "input[type='password']", timeout=10, condition="visible")
            if pwd_inp and _set_react_input_value(driver, pwd_inp, current_password):
                time.sleep(0.5)
                if not _click_shopee_action_button(
                    driver,
                    ("confirm", "verify", "next", "xác nhận", "tiếp theo", "konfirmasi", "sahkan"),
                    timeout=5,
                    delay=2.5,
                ):
                    try:
                        pwd_inp.send_keys(Keys.RETURN)
                        time.sleep(2.5)
                    except Exception:
                        pass
                _wait_for_captcha(driver, auto_handle_ivs=False, allow_phone_verification=True)
                time.sleep(1.5)
                if "/verify/ivs" not in (driver.current_url or "").lower():
                    return True, "password"

    # 2. Verify by SMS dùng cùng đơn OTPGmail (xin mã tiếp theo miễn phí qua /next)
    if otpgmail_client and isinstance(phone_order_info, dict) and phone_order_info.get("id") and has_sms_btn:
        order_id = phone_order_info.get("id", "")
        prev_codes = phone_order_info.get("codes") or []
        prev_count = len(prev_codes)
        prev_code = str(phone_order_info.get("code") or (prev_codes[-1] if prev_codes else "") or "")
        if phone_order_info.get("received_any_code") or prev_count > 0:
            try:
                upd = otpgmail_client.request_next_code(order_id)
                phone_order_info.update(upd)
                prev_count = len(phone_order_info.get("codes") or [])
                prev_code = str(phone_order_info.get("code") or prev_code or "")
            except Exception as next_exc:
                logger.warning(f"{prefix}Không gọi được /next cho đơn {order_id}: {next_exc}")

        clicked = _click_shopee_action_button(
            driver,
            ("verify by sms", "xác minh bằng sms", "xác minh qua sms", "verifikasi melalui sms", "sahkan melalui sms", "verify by phone"),
            timeout=5,
            delay=2.5,
        )
        if clicked:
            logger.info(f"{prefix}✅ Đã chọn '{clicked}' trên trang Security check")
            _try_select_sms_delivery_modal(driver)
            _wait_for_captcha(driver, auto_handle_ivs=False, allow_phone_verification=True)
            otp_code, latest_ord = otpgmail_client.wait_for_otp(
                order_id,
                timeout=int(getattr(config, "OTPGMAIL_SMS_TIMEOUT", 180) or 180),
                poll_interval=5.0,
                previous_codes_count=prev_count,
                previous_code=prev_code,
                auto_cancel_on_timeout=False,
                stop_check=stop_check,
            )
            if latest_ord:
                phone_order_info.update(latest_ord)
            if otp_code:
                phone_order_info["received_any_code"] = True
                if _fill_shopee_otp_code(driver, otp_code):
                    time.sleep(1.0)
                    _click_shopee_action_button(
                        driver,
                        ("next", "verify", "confirm", "tiếp theo", "xác nhận", "lanjut", "sahkan"),
                        timeout=6,
                        delay=2.5,
                    )
                    _wait_for_captcha(driver, auto_handle_ivs=False, allow_phone_verification=True)
                    time.sleep(1.5)
                    return True, "sms"
            logger.error(f"{prefix}❌ Không nhận hoặc không điền được OTP SMS ở Security check")
            return False, "sms_failed"

    # 3. Verify by Email Link (fallback khi đã có email)
    if tempmail_address and has_email_btn:
        seen_ids = _get_existing_tempmail_ids(tempmail_address)
        if handle_security_check_ivs(driver, log_prefix=log_prefix):
            confirm_link = _fetch_shopee_email_link(
                driver,
                tempmail_address,
                seen_ids=seen_ids,
                timeout=180,
                expected_account_emails=expected_account_emails,
                explicit_address=explicit_address,
            )
            if confirm_link:
                main_handle = driver.current_window_handle
                try:
                    driver.switch_to.new_window("tab")
                    _enable_shopee_antibot_bypass(driver)
                    driver.get(confirm_link)
                    time.sleep(5)
                    wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
                    _wait_for_captcha(driver, auto_handle_ivs=False, allow_phone_verification=True)
                    time.sleep(2)
                finally:
                    try:
                        if driver.current_window_handle != main_handle and len(driver.window_handles) > 1:
                            driver.close()
                        driver.switch_to.window(main_handle)
                    except Exception:
                        pass
                time.sleep(3)
                return True, "email_link"

    logger.warning(f"{prefix}Không có phương thức Security check khả dụng (pwd={has_pwd_btn}, sms={has_sms_btn}, email={has_email_btn})")
    return False, "unsupported"


def register_shopee_by_phone(
    driver: WebDriver,
    region_name: str,
    otpgmail_client,
    new_shopee_password: str = "",
    *,
    service_code: str = "",
    max_price_vnd: int = 0,
    sms_timeout: int = 180,
    max_number_attempts: int = 2,
    stop_check=None,
) -> Tuple[bool, dict]:
    """
    Tab Reg Fone - Bước 1: Đăng ký tài khoản Shopee bằng số điện thoại thuê từ https://otpgmail.net/
    theo đúng thị trường đã chọn (Shopee.PH / Shopee MY / Shopee ID / Shopee VN).

    Quy trình:
      1. Mở trang https://shopee.<tld>/buyer/signup.
      2. Thuê SĐT ứng với thị trường (PH/MY/ID/VN) trên otpgmail.net.
      3. Nhập SĐT -> Next -> xử lý Captcha / hộp thoại chọn gửi SMS.
      4. Nếu SĐT đã tồn tại trên Shopee -> huỷ đơn (hoàn 100%) và thuê số khác (tối đa max_number_attempts).
      5. Chờ OTP SMS từ otpgmail.net -> điền OTP -> bấm Next/Verify.
      6. Nếu Shopee yêu cầu đặt mật khẩu ngay sau OTP -> đặt `new_shopee_password`.
      7. Xác nhận đã đăng nhập thành công và trả về `(True, order_info)` (giữ đơn mở để B2/B3/B4 dùng `/next` nếu cần).
    """
    if not new_shopee_password:
        new_shopee_password = getattr(config, "NEW_SHOPEE_PASSWORD", "Khoa01@c")

    signup_urls = getattr(config, "SHOPEE_SIGNUP_URLS", {}) or {}
    home_urls = getattr(config, "SHOPEE_HOME_URLS", {}) or {}
    signup_url = signup_urls.get(region_name) or (
        (config.SHOPEE_URLS.get(region_name, "https://shopee.ph/buyer/login")).replace("/buyer/login", "/buyer/signup")
    )
    home_url = home_urls.get(region_name, "https://shopee.ph/")

    logger.info(f"=== BƯỚC 1 (Reg Fone): Đăng ký tài khoản {region_name} bằng SĐT ({signup_url}) ===")
    prev_allow_phone = getattr(driver, "_allow_phone_verification", False)
    driver._allow_phone_verification = True
    last_order: dict = {}

    try:
        _switch_to_shopee_tab(driver, target_url=signup_url, region_name=region_name)
        _enable_shopee_antibot_bypass(driver)

        try:
            driver.get(signup_url)
        except TimeoutException:
            logger.warning(f"Trang {signup_url} tải chậm quá timeout -> dừng nạp phụ và tiếp tục...")
            try:
                driver.execute_script("window.stop();")
            except Exception:
                pass
        time.sleep(4)
        wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
        if region_name in ("Shopee MY", "Shopee ID", "Shopee TH"):
            _select_shopee_english_language(driver, region_name)

        # Kiểm tra xem profile đã đăng nhập Shopee từ trước chưa
        existing_user = _check_shopee_logged_in_user(driver)
        if existing_user:
            logger.info(f"✅ Profile đã đăng nhập sẵn tài khoản {region_name} ('{existing_user}') -> bỏ qua thuê số mới.")
            return True, {"already_logged_in": True, "shopee_username": existing_user, "received_any_code": False}

        if not _wait_for_captcha(driver, auto_handle_ivs=False, allow_phone_verification=True) or _is_shopee_captcha_or_blocked(driver):
            logger.error(f"❌ Shopee chặn trang đăng ký ({(driver.current_url or '')[:90]})")
            return False, last_order

        attempts = max(1, int(max_number_attempts or 1))
        for attempt_idx in range(1, attempts + 1):
            check_browser_alive(driver)
            if stop_check and stop_check():
                logger.info("Đã nhận tín hiệu dừng trước khi thuê số điện thoại.")
                return False, last_order

            if attempt_idx > 1:
                logger.info(f"🔄 Thử thuê số mới lần {attempt_idx}/{attempts} cho {region_name}...")
                try:
                    driver.get(signup_url)
                except TimeoutException:
                    try:
                        driver.execute_script("window.stop();")
                    except Exception:
                        pass
                time.sleep(3)
                wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
                if region_name in ("Shopee MY", "Shopee ID", "Shopee TH"):
                    _select_shopee_english_language(driver, region_name)
                if not _wait_for_captcha(driver, auto_handle_ivs=False, allow_phone_verification=True) or _is_shopee_captcha_or_blocked(driver):
                    return False, last_order

            # 1. Thuê số từ otpgmail.net theo đúng thị trường
            order = otpgmail_client.rent_shopee_number(
                region_name,
                service_code=service_code,
                max_price_vnd=max_price_vnd,
                wait=True,
                stop_check=stop_check,
            )
            order["received_any_code"] = False
            order["password_set_during_signup"] = False
            order["current_password"] = ""
            last_order = order
            order_id = order.get("id", "")

            try:
                # 2. Tìm ô nhập số điện thoại trên /buyer/signup
                phone_inp = None
                phone_input_selectors = [
                    (By.CSS_SELECTOR, "input[name='phone']"),
                    (By.CSS_SELECTOR, "input[autocomplete='tel']"),
                    (By.CSS_SELECTOR, "input[type='tel']"),
                    (By.XPATH, "//input[contains(@placeholder, 'Phone') or contains(@placeholder, 'phone') or contains(@placeholder, 'Số điện thoại') or contains(@placeholder, 'Nomor') or contains(@placeholder, 'Nombor')]"),
                ]
                for by, sel in phone_input_selectors:
                    el = wait_for_element(driver, by, sel, timeout=6, condition="visible")
                    if el:
                        phone_inp = el
                        break

                if not phone_inp:
                    logger.error("❌ Không tìm thấy ô nhập số điện thoại trên trang đăng ký Shopee.")
                    otpgmail_client.close_order_safely(order_id, received_any_code=False)
                    return False, order

                # Xác định định dạng SĐT phù hợp (nếu có tiền tố mã nước (+63/+60/+62/+84) thì nhập national, ngược lại nhập local 0xxx)
                has_cc_prefix = False
                try:
                    prefix_text = driver.execute_script(
                        """
                        const inp = arguments[0];
                        const form = inp ? (inp.closest('form') || inp.parentElement) : document.body;
                        const txt = form ? (form.innerText || '') : '';
                        return txt.slice(0, 300);
                        """,
                        phone_inp,
                    ) or ""
                    cc = order.get("calling_code") or ""
                    if cc and (f"+{cc}" in prefix_text or f"(+{cc})" in prefix_text):
                        has_cc_prefix = True
                except Exception:
                    pass

                phone_candidates = (
                    [order.get("phone_national"), order.get("phone_local"), order.get("phone")]
                    if has_cc_prefix
                    else [order.get("phone_local"), order.get("phone"), order.get("phone_national")]
                )
                phone_candidates = [p for p in phone_candidates if p]

                submitted_ok = False
                phone_already_used = False
                for p_val in phone_candidates:
                    if not _set_react_input_value(driver, phone_inp, p_val):
                        continue
                    logger.info(f"📱 Đã nhập SĐT thuê vào form đăng ký Shopee: {p_val}")
                    time.sleep(0.8)

                    clicked_next = _click_shopee_action_button(
                        driver,
                        ("next", "sign up", "tiếp theo", "đăng ký", "lanjut", "daftar", "seterusnya", "ถัดไป", "สมัครใหม่", "ลงทะเบียน"),
                        timeout=6,
                        delay=2.5,
                    )
                    if not clicked_next:
                        try:
                            phone_inp.send_keys(Keys.RETURN)
                            time.sleep(2.5)
                        except Exception:
                            pass

                    # Kiểm tra nhanh lỗi định dạng SĐT không hợp lệ
                    try:
                        body_check = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
                    except Exception:
                        body_check = ""
                    if any(
                        bad in body_check
                        for bad in (
                            "invalid phone number",
                            "số điện thoại không hợp lệ",
                            "nomor telepon tidak valid",
                            "nombor telefon tidak sah",
                        )
                    ):
                        logger.warning(f"⚠️ Shopee báo định dạng SĐT '{p_val}' không hợp lệ -> thử định dạng khác...")
                        continue

                    submitted_ok = True
                    break

                if not submitted_ok:
                    logger.error("❌ Không nhập/gửi được số điện thoại lên form đăng ký Shopee.")
                    otpgmail_client.close_order_safely(order_id, received_any_code=False)
                    continue

                # 3. Xử lý lần lượt hộp thoại chính sách ("Review Shopee Account Policies" -> Agree), hộp thoại chọn kênh SMS & Captcha
                for _ in range(3):
                    if _try_select_sms_delivery_modal(driver):
                        time.sleep(1.5)
                    else:
                        break
                if not _wait_for_captcha(driver, auto_handle_ivs=False, allow_phone_verification=True) or _is_shopee_captcha_or_blocked(driver):
                    logger.error("❌ Shopee chặn Captcha sau khi nhập số điện thoại đăng ký.")
                    otpgmail_client.close_order_safely(order_id, received_any_code=False)
                    return False, order
                time.sleep(1.5)
                for _ in range(3):
                    if _try_select_sms_delivery_modal(driver):
                        time.sleep(1.5)
                    else:
                        break
                time.sleep(1.0)

                # 4. Kiểm tra xem SĐT đã được đăng ký trước đó trên Shopee chưa
                try:
                    after_next_body = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
                except Exception:
                    after_next_body = ""
                if any(
                    used_kw in after_next_body
                    for used_kw in (
                        "already registered",
                        "already been registered",
                        "already associated with an account",
                        "đã được đăng ký",
                        "số điện thoại này đã được sử dụng",
                        "tài khoản đã tồn tại",
                        "sudah terdaftar",
                        "telah didaftarkan",
                        "log in instead",
                    )
                ):
                    phone_already_used = True
                    logger.warning(
                        f"⚠️ SĐT {order.get('phone_display')} đã được đăng ký trên Shopee -> huỷ đơn {order_id} (hoàn 100%) để thuê số khác."
                    )
                    otpgmail_client.close_order_safely(order_id, received_any_code=False)
                    continue

                # 5. Chờ hiện ô nhập mã OTP trên Shopee (tối đa 15s, kiểm tra thêm modal SMS nếu có)
                otp_screen_ready = False
                for _ in range(8):
                    with zero_implicit_wait(driver):
                        try:
                            otp_boxes = driver.find_elements(
                                By.CSS_SELECTOR,
                                "input[maxlength='1'], input[autocomplete='one-time-code'], input[maxlength='6']",
                            )
                            if any(el.is_displayed() for el in otp_boxes):
                                otp_screen_ready = True
                                break
                        except Exception:
                            pass
                    if _try_select_sms_delivery_modal(driver):
                        time.sleep(1.5)
                        continue
                    _wait_for_captcha(driver, auto_handle_ivs=False, allow_phone_verification=True)
                    time.sleep(1.5)

                if not otp_screen_ready:
                    # Kiểm tra lại xem có báo số đã đăng ký hoặc lỗi hạn mức gửi SMS không
                    try:
                        cur_txt = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
                    except Exception:
                        cur_txt = ""
                    if any(k in cur_txt for k in ("already registered", "đã được đăng ký", "sudah terdaftar", "telah didaftarkan")):
                        logger.warning(f"⚠️ SĐT {order.get('phone_display')} đã đăng ký trước -> huỷ hoàn tiền.")
                        otpgmail_client.close_order_safely(order_id, received_any_code=False)
                        continue
                    logger.warning(
                        f"⚠️ Chưa thấy ô nhập OTP sau khi gửi SĐT (url={(driver.current_url or '')[:80]}) -> vẫn chờ OTP SMS từ otpgmail.net..."
                    )

                # 6. Chờ OTP SMS từ otpgmail.net
                otp_code, latest_ord = otpgmail_client.wait_for_otp(
                    order_id,
                    timeout=int(sms_timeout or getattr(config, "OTPGMAIL_SMS_TIMEOUT", 180) or 180),
                    poll_interval=5.0,
                    previous_codes_count=0,
                    auto_cancel_on_timeout=True,
                    region_name=region_name,
                    stop_check=stop_check,
                )
                if latest_ord:
                    order.update(latest_ord)
                if not otp_code:
                    logger.warning(
                        f"⚠️ Không nhận được OTP SMS cho SĐT {order.get('phone_display')} (đã huỷ hoàn tiền nếu chưa có mã)."
                    )
                    continue

                order["received_any_code"] = True

                # 7. Điền mã OTP lên Shopee và bấm Next / Verify
                if not _fill_shopee_otp_code(driver, otp_code):
                    logger.error(f"❌ Không điền được mã OTP {otp_code} vào trang Shopee.")
                    return False, order
                logger.info(f"✅ Đã điền mã OTP đăng ký Shopee: {otp_code}")
                time.sleep(1.2)

                _click_shopee_action_button(
                    driver,
                    ("next", "verify", "confirm", "tiếp theo", "xác nhận", "lanjut", "sahkan"),
                    timeout=6,
                    delay=2.5,
                )
                _wait_for_captcha(driver, auto_handle_ivs=False, allow_phone_verification=True)
                time.sleep(2.0)

                # 8. Nếu Shopee yêu cầu đặt mật khẩu ngay trong quá trình đăng ký SĐT -> điền mật khẩu
                pwd_inputs = []
                for _ in range(5):
                    with zero_implicit_wait(driver):
                        try:
                            pwd_inputs = [
                                el for el in driver.find_elements(By.CSS_SELECTOR, "input[type='password']")
                                if el.is_displayed()
                            ]
                        except Exception:
                            pwd_inputs = []
                    if pwd_inputs:
                        break
                    if _check_shopee_logged_in_user(driver):
                        break
                    time.sleep(1.0)

                if pwd_inputs:
                    logger.info(f"🔑 Shopee yêu cầu đặt mật khẩu lúc đăng ký ({len(pwd_inputs)} ô) -> điền mật khẩu mới...")
                    for pinp in pwd_inputs:
                        _set_react_input_value(driver, pinp, new_shopee_password)
                    time.sleep(0.8)
                    clicked_signup = _click_shopee_action_button(
                        driver,
                        ("sign up", "confirm", "next", "đăng ký", "xác nhận", "tiếp theo", "daftar", "sahkan", "save", "lưu"),
                        timeout=6,
                        delay=3.0,
                    )
                    if not clicked_signup:
                        try:
                            pwd_inputs[-1].send_keys(Keys.RETURN)
                            time.sleep(3.0)
                        except Exception:
                            pass
                    _wait_for_captcha(driver, auto_handle_ivs=False, allow_phone_verification=True)
                    order["password_set_during_signup"] = True
                    order["current_password"] = new_shopee_password

                # 9. Chờ hoàn tất đăng ký & xác nhận đã đăng nhập
                logged_user = ""
                finish_deadline = time.time() + 25.0
                while time.time() < finish_deadline:
                    check_browser_alive(driver)
                    if _accept_shopee_consent_modal_if_present(driver):
                        time.sleep(1.0)
                        continue
                    logged_user = _check_shopee_logged_in_user(driver)
                    if logged_user:
                        break
                    # Nếu hiện trang "Account Created / Back to Shopee" -> bấm nút về Shopee
                    _click_shopee_action_button(
                        driver,
                        ("back to shopee", "go to shopee", "continue", "về trang chủ", "mua sắm ngay", "kembali ke shopee"),
                        timeout=1.0,
                        delay=2.0,
                    )
                    time.sleep(1.5)

                if not logged_user:
                    # Điều hướng về trang chủ để kiểm tra cookie phiên SPC_U / navbar__username
                    try:
                        driver.get(home_url)
                    except TimeoutException:
                        try:
                            driver.execute_script("window.stop();")
                        except Exception:
                            pass
                    time.sleep(3)
                    wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
                    logged_user = _check_shopee_logged_in_user(driver)

                if logged_user:
                    order["shopee_username"] = logged_user
                    logger.info(
                        f"✅ Đăng ký tài khoản {region_name} bằng SĐT {order.get('phone_display')} THÀNH CÔNG "
                        f"(user='{logged_user}', set_pass={order.get('password_set_during_signup')})."
                    )
                    return True, order

                logger.error(
                    f"❌ Đã xác minh OTP cho SĐT {order.get('phone_display')} nhưng chưa thấy phiên đăng nhập Shopee "
                    f"(url={(driver.current_url or '')[:90]})."
                )
                return False, order

            except BrowserClosedError:
                otpgmail_client.close_order_safely(order_id, received_any_code=bool(order.get("received_any_code")))
                raise
            except Exception as attempt_exc:
                if is_browser_closed_exception(attempt_exc, driver):
                    otpgmail_client.close_order_safely(order_id, received_any_code=bool(order.get("received_any_code")))
                    raise BrowserClosedError(f"Trình duyệt đã bị đóng: {attempt_exc}") from attempt_exc
                logger.error(f"❌ Lỗi đăng ký Shopee bằng SĐT {order.get('phone_display')}: {attempt_exc}")
                otpgmail_client.close_order_safely(order_id, received_any_code=bool(order.get("received_any_code")))
                if attempt_idx >= attempts:
                    return False, order

        return False, last_order
    finally:
        driver._allow_phone_verification = prev_allow_phone


def add_email_to_shopee_account(
    driver: WebDriver,
    shopee_url: str,
    target_email: str,
    forwarding_domain: str = "nguyenmaucole.io.vn",
    *,
    current_password: str = "",
    otpgmail_client=None,
    phone_order_info: Optional[dict] = None,
    stop_check=None,
) -> Tuple[bool, str]:
    """
    Tab Reg Fone - Bước 3: Thêm (liên kết) Email cho tài khoản Shopee.

    Quy trình:
      1. Vào `{base_domain}/user/account/profile` (hoặc trực tiếp `/user/account/email`).
      2. Bấm `Add` / `Thêm` (hoặc `Change` / `Thay đổi`) tại dòng Email.
      3. Nếu gặp Security Check (`/verify/ivs`) -> xác minh qua Password (nếu đã đặt lúc B1)
         hoặc SMS (dùng cùng đơn OTPGmail qua `/next` miễn phí).
      4. Snapshot thư cũ trên `target_email` -> điền `target_email` -> bấm `Next` / `Confirm` / `Save`.
      5. Xử lý xác nhận Email (hỗ trợ cả 2 kiểu: nhập 6 số OTP từ Email HOẶC bấm link xác nhận trong Email).
      6. Kiểm tra đã liên kết thành công và trả về `(True, target_email)`.
    """
    email_addr = (target_email or "").strip().lower()
    if not email_addr or "@" not in email_addr:
        logger.error("❌ Thiếu địa chỉ email hợp lệ để thêm vào tài khoản Shopee.")
        return False, ""

    base_domain = "https://shopee.ph"
    m_dom = re.match(r"^(https?://[^/]+)", (shopee_url or "").strip())
    if m_dom:
        base_domain = m_dom.group(1)

    profile_url = f"{base_domain}/user/account/profile"
    email_page_url = f"{base_domain}/user/account/email"
    logger.info(f"=== BƯỚC 3 (Reg Fone): Thêm Email '{email_addr}' cho tài khoản Shopee ({email_page_url}) ===")

    prev_allow_phone = getattr(driver, "_allow_phone_verification", False)
    driver._allow_phone_verification = True

    try:
        _switch_to_shopee_tab(driver, target_url=profile_url)
        _enable_shopee_antibot_bypass(driver)

        # 1. Mở trang hồ sơ tài khoản (/user/account/profile)
        try:
            driver.get(profile_url)
        except TimeoutException:
            try:
                driver.execute_script("window.stop();")
            except Exception:
                pass
        time.sleep(4)
        wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
        if "shopee.com.my" in base_domain.lower() or "shopee.co.id" in base_domain.lower() or "shopee.co.th" in base_domain.lower():
            _select_shopee_english_language(driver)
        if not _wait_for_captcha(driver, auto_handle_ivs=False, allow_phone_verification=True) or _is_shopee_captcha_or_blocked(driver):
            logger.error("❌ Shopee chặn trang Hồ sơ tài khoản khi thêm Email.")
            return False, ""

        # Tìm nút Add / Thêm (hoặc Change / Thay đổi) ở dòng Email trên Profile
        clicked_add_email = False
        email_link_selectors = [
            (By.CSS_SELECTOR, "a[href*='/user/account/email']"),
            (By.XPATH, "//tr[contains(., 'Email') or contains(., 'email')]//*[self::a or self::button][contains(., 'Add') or contains(., 'Thêm') or contains(., 'Tambah') or contains(., 'Change') or contains(., 'Thay đổi') or contains(., 'Ubah')]"),
            (By.XPATH, "//*[normalize-space()='Email']/following::*[self::a or self::button][position()<=3][contains(., 'Add') or contains(., 'Thêm') or contains(., 'Tambah') or contains(., 'Change') or contains(., 'Thay đổi')]"),
        ]
        for by, sel in email_link_selectors:
            try:
                btn = wait_for_element(driver, by, sel, timeout=4, condition="clickable")
                if btn:
                    logger.info(f"✅ Tìm thấy nút thêm/đổi Email trên Profile ('{(btn.text or '').strip()}') -> click...")
                    if not safe_click(btn, delay=2.5):
                        driver.execute_script("arguments[0].click();", btn)
                        time.sleep(2.5)
                    clicked_add_email = True
                    break
            except Exception:
                continue

        if not clicked_add_email:
            logger.info(f"ℹ️ Không thấy link Email trên Profile -> truy cập thẳng {email_page_url}")
            try:
                driver.get(email_page_url)
            except TimeoutException:
                try:
                    driver.execute_script("window.stop();")
                except Exception:
                    pass
            time.sleep(4)
            wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)

        if not _wait_for_captcha(driver, auto_handle_ivs=False, allow_phone_verification=True) or _is_shopee_captcha_or_blocked(driver):
            logger.error("❌ Shopee chặn trang thêm Email (/user/account/email).")
            return False, ""

        # 2. Nếu Shopee bật Security check (/verify/ivs) -> xử lý bằng Password hoặc SMS (/next)
        ivs_ok, ivs_via = _handle_shopee_ivs_flexible(
            driver,
            current_password=current_password,
            tempmail_address="",
            otpgmail_client=otpgmail_client,
            phone_order_info=phone_order_info,
            stop_check=stop_check,
            log_prefix="AddEmail",
        )
        if not ivs_ok:
            logger.error(f"❌ Không vượt qua được Security Check khi thêm Email (status={ivs_via}).")
            return False, ""
        if ivs_via != "not_ivs":
            logger.info(f"✅ Đã qua Security Check thêm Email bằng '{ivs_via}'")
            time.sleep(2)
            # Nếu sau IVS chưa ở trang nhập email -> mở lại /user/account/email
            if "/user/account/email" not in (driver.current_url or "").lower():
                with zero_implicit_wait(driver):
                    has_email_inp = bool(
                        [
                            e for e in driver.find_elements(By.CSS_SELECTOR, "input[name='email'], input[type='email']")
                            if e.is_displayed()
                        ]
                    )
                if not has_email_inp:
                    try:
                        driver.get(email_page_url)
                    except TimeoutException:
                        try:
                            driver.execute_script("window.stop();")
                        except Exception:
                            pass
                    time.sleep(3)

        # 3. Tìm ô nhập Email mới
        email_inp = None
        email_input_selectors = [
            (By.CSS_SELECTOR, "input[name='email']"),
            (By.CSS_SELECTOR, "input[type='email']"),
            (By.XPATH, "//input[contains(@placeholder, 'Email') or contains(@placeholder, 'email')]"),
            (By.CSS_SELECTOR, "form input[type='text']"),
        ]
        for by, sel in email_input_selectors:
            el = wait_for_element(driver, by, sel, timeout=8, condition="visible")
            if el:
                email_inp = el
                break

        if not email_inp:
            logger.error(f"❌ Không tìm thấy ô nhập Email trên trang {(driver.current_url or '')[:90]}")
            return False, ""

        # Snapshot hộp thư TRƯỚC khi bấm gửi để không đọc nhầm thư cũ
        seen_ids = _get_existing_tempmail_ids(email_addr)

        if not _set_react_input_value(driver, email_inp, email_addr):
            logger.error(f"❌ Không điền được Email '{email_addr}' vào ô nhập.")
            return False, ""
        logger.info(f"📧 Đã điền Email mới: {email_addr}")
        time.sleep(0.8)

        clicked_next = _click_shopee_action_button(
            driver,
            ("next", "confirm", "save", "tiếp theo", "xác nhận", "lưu", "lanjut", "simpan", "hantar"),
            timeout=6,
            delay=2.5,
        )
        if not clicked_next:
            try:
                email_inp.send_keys(Keys.RETURN)
                time.sleep(2.5)
            except Exception:
                pass

        if not _wait_for_captcha(driver, auto_handle_ivs=False, allow_phone_verification=True) or _is_shopee_captcha_or_blocked(driver):
            logger.error("❌ Shopee chặn Captcha sau khi gửi Email mới.")
            return False, ""

        time.sleep(2.0)

        # Kiểm tra xem Shopee có chuyển sang Security Check sau khi bấm Next không
        if "/verify/ivs" in (driver.current_url or "").lower():
            ivs_ok2, ivs_via2 = _handle_shopee_ivs_flexible(
                driver,
                current_password=current_password,
                tempmail_address=email_addr,
                expected_account_emails=[email_addr],
                explicit_address=True,
                otpgmail_client=otpgmail_client,
                phone_order_info=phone_order_info,
                stop_check=stop_check,
                log_prefix="AddEmail-Post",
            )
            if not ivs_ok2:
                logger.error(f"❌ Không qua được Security Check sau khi nhập Email ({ivs_via2}).")
                return False, ""
            time.sleep(2.0)

        # 4. Xác nhận Email qua OTP 6 số HOẶC qua Link xác nhận (tuỳ thị trường Shopee)
        cur_u = (driver.current_url or "").lower()
        try:
            body_low = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
        except Exception:
            body_low = ""

        # Kiểm tra lỗi trùng email / email không hợp lệ
        if any(
            err_kw in body_low
            for err_kw in (
                "email is already used",
                "email has been used",
                "already registered",
                "email đã được sử dụng",
                "email đã tồn tại",
                "email sudah digunakan",
                "invalid email",
                "email không hợp lệ",
            )
        ):
            logger.error(f"❌ Shopee từ chối Email '{email_addr}': {body_low[:180]}")
            return False, ""

        # Kiểm tra đã có ô nhập OTP Email chưa
        otp_visible = False
        with zero_implicit_wait(driver):
            try:
                otp_els = driver.find_elements(
                    By.CSS_SELECTOR,
                    "input[maxlength='1'], input[autocomplete='one-time-code'], input[maxlength='6'], input[name*='otp' i], input[name*='code' i]",
                )
                otp_visible = any(e.is_displayed() for e in otp_els)
            except Exception:
                otp_visible = False

        if otp_visible or any(k in body_low for k in ("verification code", "mã xác minh", "mã xác thực", "kode verifikasi", "kod pengesahan")):
            logger.info(f"📮 Shopee yêu cầu mã OTP xác nhận Email -> đang đọc hộp thư {email_addr}...")
            otp_code = _fetch_shopee_email_otp(
                driver,
                email_addr,
                seen_ids=seen_ids,
                timeout=180,
                expected_account_emails=[email_addr],
                explicit_address=True,
            )
            if not otp_code:
                logger.error(f"❌ Không nhận được mã OTP xác minh Email tại {email_addr}.")
                return False, ""
            if not _fill_shopee_otp_code(driver, otp_code):
                logger.error(f"❌ Không điền được mã OTP Email {otp_code}.")
                return False, ""
            logger.info(f"✅ Đã điền mã OTP xác minh Email: {otp_code}")
            time.sleep(1.0)
            _click_shopee_action_button(
                driver,
                ("next", "confirm", "verify", "tiếp theo", "xác nhận", "lanjut", "sahkan"),
                timeout=6,
                delay=2.5,
            )
            _wait_for_captcha(driver, auto_handle_ivs=False, allow_phone_verification=True)
            time.sleep(2.5)
        elif (
            "/verify/email" in cur_u
            or "check your email" in body_low
            or "verification link" in body_low
            or "confirm your email" in body_low
            or "respond on email" in body_low
            or "kiểm tra email" in body_low
            or "đường dẫn xác nhận" in body_low
            or "liên kết xác nhận" in body_low
            or "tautan verifikasi" in body_low
        ):
            logger.info(f"📮 Shopee gửi link xác nhận Email -> đang đọc hộp thư {email_addr}...")
            confirm_link = _fetch_shopee_email_link(
                driver,
                email_addr,
                seen_ids=seen_ids,
                timeout=180,
                expected_account_emails=[email_addr],
                explicit_address=True,
            )
            if not confirm_link:
                logger.error(f"❌ Không nhận được link xác nhận Email tại {email_addr}.")
                return False, ""
            main_handle = driver.current_window_handle
            try:
                driver.switch_to.new_window("tab")
                _enable_shopee_antibot_bypass(driver)
                logger.info(f"Mở link xác nhận thêm Email Shopee: {confirm_link}")
                driver.get(confirm_link)
                time.sleep(5)
                wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
                _wait_for_captcha(driver, auto_handle_ivs=False, allow_phone_verification=True)
                time.sleep(2)
            finally:
                try:
                    if driver.current_window_handle != main_handle and len(driver.window_handles) > 1:
                        driver.close()
                    driver.switch_to.window(main_handle)
                except Exception:
                    pass
            time.sleep(2.5)

        # 5. Xác minh lại kết quả trên trang hiện tại hoặc /user/account/profile
        cur_after = (driver.current_url or "").lower()
        try:
            body_after = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
        except Exception:
            body_after = ""

        if (
            "/user/account/profile" in cur_after
            or any(
                ok_kw in body_after
                for ok_kw in (
                    "successfully",
                    "thành công",
                    "berhasil",
                    "berjaya",
                    "email updated",
                    "email added",
                    "đã cập nhật email",
                    "đã thêm email",
                )
            )
        ):
            logger.info(f"✅ Đã thêm Email '{email_addr}' cho tài khoản Shopee thành công!")
            return True, email_addr

        # Kiểm tra lại trên /user/account/profile xem email đã xuất hiện (dạng masked như ab***@nguyenmaucole.io.vn) chưa
        try:
            driver.get(profile_url)
        except TimeoutException:
            try:
                driver.execute_script("window.stop();")
            except Exception:
                pass
        time.sleep(3)
        wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
        try:
            prof_body = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
        except Exception:
            prof_body = ""
        dom_part = email_addr.split("@", 1)[1]
        if dom_part in prof_body or email_addr in prof_body or ("@" in prof_body and ("change" in prof_body or "thay đổi" in prof_body or "ubah" in prof_body)):
            logger.info(f"✅ Xác nhận trên Profile: đã liên kết Email '{email_addr}' thành công!")
            return True, email_addr

        logger.warning(f"⚠️ Chưa xác nhận chắc chắn Email '{email_addr}' đã được lưu trên trang Profile.")
        return False, ""
    except BrowserClosedError:
        raise
    except Exception as e:
        if is_browser_closed_exception(e, driver):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.error(f"Lỗi thêm Email cho tài khoản Shopee: {e}")
        return False, ""
    finally:
        driver._allow_phone_verification = prev_allow_phone
