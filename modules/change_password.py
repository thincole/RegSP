"""
Bước 3: Đổi mật khẩu Hotmail trên Tab 2.
CHỈ chạy khi Bước 2 (Hotmail login) thành công.
Vẫn ở Tab 2, navigate tới account.live.com/proofs/Manage/ để đổi pass.
"""
import time

from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.common.by import By

import config
from modules.hotmail_login import handle_microsoft_prompts, _submit_password_with_fallbacks, _enter_email
from utils.logger import get_logger
from utils.wait_helpers import (
    wait_for_element, wait_for_page_load, safe_click, safe_send_keys, zero_implicit_wait,
)
from utils.error_handler import (
    PasswordChangeError,
    BrowserClosedError,
    is_browser_closed_exception,
)

logger = get_logger()


def _handle_reverify(driver: WebDriver, current_password: str, new_password: str = "") -> str:
    """
    Xử lý nếu trang yêu cầu nhập lại mật khẩu để xác minh (chỉ khi có đúng 1 ô password).
    Trả về mật khẩu thực tế đã được Microsoft chấp nhận (để dùng làm Old Password nếu cần).
    """
    time.sleep(1)

    pwd_inputs = [
        el for el in driver.find_elements(By.CSS_SELECTOR, "input[type='password'], #i0118, #passwordEntry, input[name='passwd']")
        if el.is_displayed()
    ]
    if len(pwd_inputs) == 1:
        logger.info("Trang yêu cầu xác minh lại mật khẩu trước khi đổi pass...")
        candidates = [
            current_password,
            new_password,
            getattr(config, "NEW_HOTMAIL_PASSWORD", "Khoa01@@c"),
            "Khoa01@@c",
            "Khoa01@c",
        ]
        if _submit_password_with_fallbacks(driver, candidates):
            matched = getattr(driver, "_dsh_matched_hotmail_pwd", "")
            if matched:
                return matched
    else:
        logger.debug("Không cần xác minh lại mật khẩu")
    return current_password


def _click_change_password_link(driver: WebDriver) -> bool:
    """
    Tìm và click nút/link 'Change password' ngay trên trang account.live.com/proofs/Manage/additional.
    """
    selectors = [
        (By.CSS_SELECTOR, "#ChangePassword, button[data-mp-control='PasswordPullout.ChangePassword'], #changePasswordLink, a[href*='password/Change']"),
        (By.XPATH, "//button[normalize-space()='Change password' or normalize-space()='Thay đổi mật khẩu'] | //a[contains(., 'Change password') or contains(., 'Thay đổi mật khẩu')]"),
    ]

    for by, value in selectors:
        link = wait_for_element(driver, by, value, timeout=3, condition="clickable")
        if link:
            link_text = (link.text or link.get_attribute("id") or "Change password").strip()
            logger.info(f"Bấm nút đổi mật khẩu trực tiếp trên trang Manage: '{link_text}'")
            if not safe_click(link, delay=2.5):
                driver.execute_script("arguments[0].click();", link)
                time.sleep(2.5)
            return True

    # Nếu thẻ Password đang đóng thu gọn thì mở ra rồi bấm #ChangePassword
    pwd_toggle = wait_for_element(
        driver,
        By.CSS_SELECTOR,
        "#Password a[data-mp-control='Pullout.Toggle'], #Password .pullout-link",
        timeout=2,
        condition="clickable",
    )
    if pwd_toggle:
        if not safe_click(pwd_toggle, delay=1.0):
            driver.execute_script("arguments[0].click();", pwd_toggle)
            time.sleep(1.0)
        btn = wait_for_element(
            driver,
            By.CSS_SELECTOR,
            "#ChangePassword, button[data-mp-control='PasswordPullout.ChangePassword']",
            timeout=3,
            condition="clickable",
        )
        if btn:
            if not safe_click(btn, delay=2.5):
                driver.execute_script("arguments[0].click();", btn)
                time.sleep(2.5)
            return True

    return False


def _fill_password_form(
    driver: WebDriver, old_password: str, new_password: str,
) -> bool:
    """
    Điền form đổi mật khẩu: (Old password nếu có), New password, Confirm.
    """
    wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
    wait_for_element(
        driver, By.CSS_SELECTOR, "#iPassword, input[type='password']",
        timeout=10, condition="visible",
    )
    time.sleep(1)

    pwd_inputs = [
        el for el in driver.find_elements(By.CSS_SELECTOR, "input[type='password']")
        if el.is_displayed()
    ]

    if len(pwd_inputs) == 2:
        logger.info("Form đổi mật khẩu có 2 ô (không yêu cầu Old Password)")
        safe_click(pwd_inputs[0], delay=0.3)
        if not safe_send_keys(pwd_inputs[0], new_password, delay=0.5):
            return False
        logger.info("Đã nhập New Password")

        safe_click(pwd_inputs[1], delay=0.3)
        if not safe_send_keys(pwd_inputs[1], new_password, delay=0.5):
            pwd_inputs[1].send_keys(new_password)
            time.sleep(0.5)
        if not (pwd_inputs[1].get_attribute("value") or ""):
            return False
        logger.info("Đã nhập Confirm Password")
        return True

    if len(pwd_inputs) >= 3:
        safe_click(pwd_inputs[0], delay=0.3)
        if not safe_send_keys(pwd_inputs[0], old_password, delay=0.5):
            return False
        logger.info("Đã nhập Old Password")

        safe_click(pwd_inputs[1], delay=0.3)
        if not safe_send_keys(pwd_inputs[1], new_password, delay=0.5):
            return False
        logger.info("Đã nhập New Password")

        safe_click(pwd_inputs[2], delay=0.3)
        if not safe_send_keys(pwd_inputs[2], new_password, delay=0.5):
            pwd_inputs[2].send_keys(new_password)
            time.sleep(0.5)
        if not (pwd_inputs[2].get_attribute("value") or ""):
            return False
        logger.info("Đã nhập Confirm Password")
        return True

    logger.error(f"Không tìm thấy đủ ô password trên form (tìm thấy {len(pwd_inputs)} ô)")
    return False


def _click_save_button(driver: WebDriver) -> bool:
    """Click nút Save / Lưu."""
    save_selectors = [
        (By.CSS_SELECTOR, "#UpdatePasswordAction, #idSIButton9, input[type='submit'][value='Save'], button[type='submit'], input[type='submit']"),
        (By.XPATH, "//button[contains(text(), 'Save') or contains(text(), 'Lưu')] | //input[@value='Save']"),
    ]

    for by, value in save_selectors:
        btn = wait_for_element(driver, by, value, timeout=3, condition="clickable")
        if btn:
            if not safe_click(btn, delay=2.5):
                driver.execute_script("arguments[0].click();", btn)
                time.sleep(2.5)
            logger.info("Đã click nút Save")
            return True

    logger.error("Không tìm thấy nút Save")
    return False


def change_hotmail_password(
    driver: WebDriver, current_password: str, new_password: str,
    hotmail_email: str = "", recovery_email: str = "",
) -> bool:
    """
    Đổi mật khẩu Hotmail trên Tab 2.
    CHỈ chạy khi Bước 2 (Hotmail login) thành công.
    """
    new_pwd_clean = (new_password or "").strip()
    if not new_pwd_clean:
        logger.error("Mật khẩu mới Hotmail rỗng -> từ chối đổi mật khẩu")
        return False

    logger.info("=== BƯỚC 3: Đổi mật khẩu Hotmail ===")
    effective_old_pwd = current_password

    try:
        cur_url_low = (driver.current_url or "").lower()
        clicked_on_manage = False
        if "proofs/manage" in cur_url_low:
            clicked_on_manage = _click_change_password_link(driver)
            if clicked_on_manage:
                wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
                time.sleep(2)

        if not clicked_on_manage and "password/change" not in (driver.current_url or "").lower():
            if hotmail_email or recovery_email:
                handle_microsoft_prompts(driver, hotmail_email, recovery_email, current_password=effective_old_pwd)

            logger.info("Mở trang đổi mật khẩu: https://account.live.com/password/Change")
            driver.get("https://account.live.com/password/Change")
            wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
            time.sleep(2)

        for _ in range(4):
            pwd_inputs = [
                el for el in driver.find_elements(By.CSS_SELECTOR, "input[type='password']")
                if el.is_displayed()
            ]
            if len(pwd_inputs) >= 2:
                break
            elif len(pwd_inputs) == 1:
                effective_old_pwd = _handle_reverify(driver, effective_old_pwd, new_pwd_clean)
                wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
                time.sleep(2)
            else:
                email_inputs = [
                    el for el in driver.find_elements(
                        By.CSS_SELECTOR, "input[type='email'], #i0116, #usernameEntry, input[name='loginfmt']"
                    )
                    if el.is_displayed()
                ]
                if email_inputs and hotmail_email:
                    _enter_email(driver, hotmail_email)
                    effective_old_pwd = _handle_reverify(driver, effective_old_pwd, new_pwd_clean)
                if hotmail_email or recovery_email:
                    handle_microsoft_prompts(driver, hotmail_email, recovery_email, current_password=effective_old_pwd)
                if "password/change" not in driver.current_url.lower():
                    driver.get("https://account.live.com/password/Change")
                    wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
                    time.sleep(2)

        if not _fill_password_form(driver, effective_old_pwd, new_pwd_clean):
            raise PasswordChangeError("Không thể điền form đổi mật khẩu")

        if not _click_save_button(driver):
            raise PasswordChangeError("Không thể click nút Save")

        # Chờ xác nhận đổi mật khẩu thực sự (rời trang /password/Change hoặc hết ô password và không có alert lỗi)
        for _ in range(8):
            time.sleep(1.0)
            with zero_implicit_wait(driver):
                error_elements = driver.find_elements(
                    By.CSS_SELECTOR,
                    ".alert-error, .error, #iError, .pError, [role='alert'], [id$='Error'], .fui-Field__validationMessage",
                )
                for err in error_elements:
                    try:
                        if err.is_displayed() and (err.text or "").strip():
                            err_txt = err.text.strip()
                            err_low = err_txt.lower()
                            if "you used an old password" in err_low or "mật khẩu cũ" in err_low:
                                logger.info("ℹ️ Mật khẩu Hotmail đã trùng mật khẩu mới sẵn từ trước!")
                                return True
                            logger.error(f"Lỗi đổi mật khẩu: {err_txt}")
                            return False
                    except Exception:
                        continue

                cur_after = (driver.current_url or "").lower()
                still_pwd_boxes = [
                    el for el in driver.find_elements(By.CSS_SELECTOR, "input[type='password']")
                    if el.is_displayed()
                ]
                if "password/change" not in cur_after or len(still_pwd_boxes) < 2:
                    logger.info("✅ Đổi mật khẩu Hotmail thành công!")
                    return True

        logger.error("❌ Hết thời gian chờ nhưng vẫn còn trên form đổi mật khẩu Hotmail (chưa lưu thành công)")
        return False

    except (BrowserClosedError, PasswordChangeError):
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.error(f"Lỗi đổi mật khẩu Hotmail: {e}")
        raise PasswordChangeError(f"Lỗi đổi mật khẩu: {e}")
