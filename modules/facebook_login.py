"""
Bước 1: Tự động đăng nhập Facebook trên Tab 1.
Phải thành công mới được chuyển sang bước tiếp theo.
"""
import html
import re
import time
import requests

from selenium.common.exceptions import StaleElementReferenceException
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys

import config
from modules.totp_generator import generate_2fa_code, get_remaining_seconds
from utils.logger import get_logger
from utils.wait_helpers import (
    wait_for_element, wait_for_page_load, safe_click, safe_send_keys, zero_implicit_wait,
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

logger = get_logger()


def _is_displayed_safe(el) -> bool:
    try:
        return bool(el.is_displayed())
    except StaleElementReferenceException:
        return False
    except Exception:
        return False


def _has_c_user_cookie(driver: WebDriver) -> bool:
    """Kiểm tra trình duyệt đã có cookie c_user của Facebook chưa."""
    try:
        for cookie in driver.get_cookies():
            if cookie.get("name") == "c_user" and cookie.get("value"):
                return True
    except BrowserClosedError:
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
    return False


def _dismiss_automated_behavior_warning(driver: WebDriver) -> bool:
    """
    Xử lý cảnh báo 'Chúng tôi nghi là tài khoản của bạn có hành vi tự động' /
    'We suspect automated behavior on your account' (URL thường chứa /checkpoint/601051028565049).
    Tự động tìm và bấm nút 'Bỏ qua' / 'Dismiss'.
    """
    driver.implicitly_wait(0)
    try:
        cur_url = (driver.current_url or "").lower()
        body_txt = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()

        is_auto_warning = (
            "601051028565049" in cur_url
            or "hành vi tự động" in body_txt
            or "automated behavior" in body_txt
            or "perilaku otomatis" in body_txt
            or "tingkah laku automatik" in body_txt
            or "temporarily restricted or permanently disabled" in body_txt
        )
        if not is_auto_warning:
            return False

        logger.info("⚠️ Phát hiện cảnh báo 'hành vi tự động' (checkpoint 601051028565049) -> Tự động bấm 'Bỏ qua' / 'Dismiss'...")
        dismiss_xp = (
            "//*[@role='button'][normalize-space()='Bỏ qua' or normalize-space()='Dismiss' or normalize-space()='Abaikan' "
            "or normalize-space()='Continue' or normalize-space()='Tiếp tục' or normalize-space()='Lanjutkan' or normalize-space()='Teruskan'] | "
            "//span[normalize-space()='Bỏ qua' or normalize-space()='Dismiss' or normalize-space()='Abaikan' "
            "or normalize-space()='Continue' or normalize-space()='Tiếp tục' or normalize-space()='Lanjutkan' or normalize-space()='Teruskan']/ancestor::*[@role='button' or self::button][1] | "
            "//button[normalize-space()='Bỏ qua' or normalize-space()='Dismiss' or normalize-space()='Abaikan' "
            "or normalize-space()='Continue' or normalize-space()='Tiếp tục' or normalize-space()='Lanjutkan' or normalize-space()='Teruskan'] | "
            "//div[@role='button'][contains(., 'Bỏ qua') or contains(., 'Dismiss') or contains(., 'Abaikan')]"
        )
        for _ in range(8):
            els = [e for e in driver.find_elements(By.XPATH, dismiss_xp) if e.is_displayed()]
            if els:
                if not safe_click(els[0], delay=2.0):
                    driver.execute_script("arguments[0].click();", els[0])
                    time.sleep(2.0)
                logger.info("✅ Đã bấm 'Bỏ qua' (Dismiss) cảnh báo hành vi tự động!")
                return True
            time.sleep(0.5)
    except BrowserClosedError:
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.debug(f"Lỗi khi kiểm tra cảnh báo hành vi tự động: {e}")
    finally:
        try:
            driver.implicitly_wait(5)
        except Exception:
            pass
    return False


def _check_already_logged_in(driver: WebDriver) -> bool:
    """Kiểm tra xem Facebook đã đăng nhập sẵn chưa (bắt buộc phải có cookie c_user)."""
    try:
        _dismiss_automated_behavior_warning(driver)
        current_url = driver.current_url.lower()
        blocked_paths = ["login", "/checkpoint", "two_step_verification", "two_factor", "recover"]
        if "facebook.com" in current_url and not any(p in current_url for p in blocked_paths):
            if _has_c_user_cookie(driver):
                logger.info("Facebook đã đăng nhập sẵn (có c_user cookie)")
                return True
    except BrowserClosedError:
        raise
    except Exception:
        pass
    return False


_FB_EXPLICIT_CAPTCHA_PHRASES = (
    # English
    "security check",
    "confirm you're human",
    "confirm you’re human",
    "verify that you are human",
    "confirm you are not a robot",
    "i'm not a robot",
    "i’m not a robot",
    "enter the characters",
    "type the characters",
    "enter the code you see",
    "enter the code from the image",
    "select all images",
    "audio challenge",
    "try another image",
    "try another code",
    "can't read",
    "cannot read",
    "hear the code",
    "generate a new code",
    # Vietnamese
    "nhập các ký tự",
    "nhập mã bạn thấy",
    "nhập mã trong hình",
    "không đọc được",
    "xác nhận bạn là người thật",
    "xác nhận không phải rô-bốt",
    "tôi không phải là người máy",
    "kiểm tra bảo mật",
    "chọn tất cả hình ảnh",
    # Indonesian
    "konfirmasi bahwa anda manusia",
    "konfirmasi anda manusia",
    "pastikan anda manusia",
    "saya bukan robot",
    "bukan robot",
    "masukkan karakter",
    "masukkan teks",
    "masukkan kode yang anda lihat",
    "kode yang anda lihat",
    "tidak dapat membaca",
    "pemeriksaan keamanan",
    "pilih semua gambar",
    "coba gambar lain",
    "dengarkan kode",
    # Malay
    "sahkan bahawa anda manusia",
    "sahkan anda manusia",
    "masukkan aksara",
    "pemeriksaan keselamatan",
    "pilih semua imej",
    # Tagalog
    "kumpirmahing tao ka",
    "hindi ako robot",
    "ilagay ang mga karakter",
    # Polish
    "potwierdź, że jesteś człowiekiem",
    "nie jestem robotem",
    "wpisz znaki",
    "wpisz kod z obrazka",
    "zaznacz wszystkie obrazy",
)

_FB_SOFT_PREAUTH_CAPTCHA_PHRASES = (
    "matchkey",
    "recaptcha enterprise",
    "combat harmful conduct",
    "chống lại hành vi có hại",
    "zwalczamy przypadki szkodliwego zachowania",
)

_FB_CONFIRM_FALLBACK_PHRASES = (
    "confirm your identity",
    "help us confirm it's you",
    "help us confirm it’s you",
    "bantu kami mengonfirmasi bahwa ini anda",
    "konfirmasi identitas anda",
    "xác nhận danh tính",
    "pomóż nam potwierdzić, że to ty",
    "potwierdź swoją tożsamość",
)

_FB_2FA_PHRASES = (
    # English
    "go to your authentication app",
    "authentication app",
    "enter the 6-digit code",
    "6-digit code",
    "two-factor authentication",
    "check your notifications on another device",
    "waiting for approval",
    "choose a way to confirm it's you",
    "choose a way to confirm it’s you",
    "choose a way to confirm",
    "try another way",
    "trust this device",
    "login code",
    "code generator",
    "google authenticator",
    "duo mobile",
    # Vietnamese
    "kiểm tra thông báo trên thiết bị khác",
    "đang chờ phê duyệt",
    "mã xác thực",
    "ứng dụng xác thực",
    "mã 6 chữ số",
    "mã gồm 6 chữ số",
    "xác thực 2 yếu tố",
    "xác thực hai yếu tố",
    "chọn cách xác nhận",
    "thử cách khác",
    "tin cậy thiết bị này",
    "mã đăng nhập",
    # Indonesian
    "buka aplikasi autentikasi",
    "aplikasi autentikasi",
    "masukkan kode 6 digit",
    "kode 6 digit",
    "autentikasi dua faktor",
    "periksa notifikasi",
    "di perangkat lain",
    "menunggu persetujuan",
    "pilih cara untuk mengonfirmasi",
    "coba cara lain",
    "percayai perangkat ini",
    "kode login",
    "kode masuk",
    "kode autentikasi",
    "masukkan kode dari aplikasi",
    # Malay
    "buka aplikasi pengesahan",
    "aplikasi pengesahan",
    "masukkan kod 6 digit",
    "kod 6 digit",
    "pengesahan dua faktor",
    "semak pemberitahuan",
    "pada peranti lain",
    "menunggu kelulusan",
    "pilih cara untuk mengesahkan",
    "cuba cara lain",
    "percayai peranti ini",
    "kod log masuk",
    # Tagalog
    "6-digit na code",
    "two-factor",
    "subukan ang ibang paraan",
    "pagkatiwalaan ang device na ito",
    # Polish
    "aplikacja uwierzytelniająca",
    "aplikacji uwierzytelniającej",
    "uwierzytelnianie dwuskładnikowe",
    "6-cyfrowy kod",
    "kod logowania",
    "kod uwierzytelniający",
    "wypróbuj inny sposób",
    "zaufaj temu urządzeniu",
    "sprawdź powiadomienia na innym urządzeniu",
    "oczekiwanie na zatwierdzenie",
    "wybierz sposób potwierdzenia",
)


def _iframe_is_visually_significant(driver: WebDriver, iframe, min_w: int = 80, min_h: int = 50) -> bool:
    """Kiểm tra iframe thật sự hiển thị với kích thước đủ lớn (loại trừ iframe ẩn/1x1/offscreen)."""
    try:
        if not iframe.is_displayed():
            return False
        rect = driver.execute_script(
            "const r = arguments[0].getBoundingClientRect();"
            "return {w: Math.round(r.width || 0), h: Math.round(r.height || 0)};",
            iframe,
        ) or {}
        return int(rect.get("w", 0)) >= min_w and int(rect.get("h", 0)) >= min_h
    except StaleElementReferenceException:
        return False
    except Exception:
        return False


def _detect_explicit_fb_captcha(driver: WebDriver, body_text: str = "") -> str:
    """
    Phát hiện dấu hiệu CAPTCHA trực quan rõ ràng (iframe captcha thực sự, ảnh captcha tfbimage,
    hoặc text xác minh người thật). KHÔNG tính riêng `referer_frame` ẩn/nhỏ hay silent pre-auth
    để tránh nhận nhầm màn hình nhập mã 2FA (hoặc đang tự chuyển sang 2FA) thành Captcha FB.
    Trả về chuỗi lý do nếu chắc chắn là Captcha, ngược lại "".
    """
    with zero_implicit_wait(driver):
        try:
            for iframe in driver.find_elements(By.TAG_NAME, "iframe"):
                try:
                    src = (iframe.get_attribute("src") or "").lower()
                    if not any(k in src for k in ("captcha", "recaptcha", "hcaptcha", "arkose", "funcaptcha")):
                        continue
                    if _iframe_is_visually_significant(driver, iframe, min_w=80, min_h=50):
                        return f"Iframe captcha ({src[:45]})"
                except StaleElementReferenceException:
                    continue

            for img in driver.find_elements(By.TAG_NAME, "img"):
                try:
                    if not img.is_displayed():
                        continue
                    src = (img.get_attribute("src") or "").lower()
                    alt = (img.get_attribute("alt") or "").lower()
                    if "tfbimage" in src or "/captcha/" in src or "captcha_img" in src or "captcha" in alt:
                        return f"Ảnh captcha ({src[:45] or alt[:30]})"
                except StaleElementReferenceException:
                    continue
        except BrowserClosedError:
            raise
        except Exception as e:
            if is_browser_closed_exception(e):
                raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e

    body_low = (body_text or "").lower()
    if body_low:
        for kw in _FB_EXPLICIT_CAPTCHA_PHRASES:
            if kw in body_low:
                return f"Text chứa '{kw}'"
    return ""


def _detect_soft_fb_captcha_frame(driver: WebDriver, body_text: str = "") -> str:
    """
    Phát hiện iframe `common/referer_frame` (MatchKey / reCAPTCHA Enterprise) sau khi trang đã
    chờ ổn định xong mà KHÔNG tự chuyển sang 2FA và KHÔNG có dấu hiệu 2FA.
    """
    with zero_implicit_wait(driver):
        try:
            for iframe in driver.find_elements(By.TAG_NAME, "iframe"):
                try:
                    src = (iframe.get_attribute("src") or "").lower()
                    if "referer_frame" in src and _iframe_is_visually_significant(driver, iframe, min_w=100, min_h=80):
                        return f"Iframe captcha ({src[:45]})"
                except StaleElementReferenceException:
                    continue
        except BrowserClosedError:
            raise
        except Exception as e:
            if is_browser_closed_exception(e):
                raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e

    body_low = (body_text or "").lower()
    if body_low:
        for kw in _FB_SOFT_PREAUTH_CAPTCHA_PHRASES:
            if kw in body_low:
                return f"Text chứa '{kw}'"
    return ""


def _is_2fa_page(driver: WebDriver) -> bool:
    """
    Kiểm tra xem trang hiện tại có phải là màn hình nhập mã 2FA, chờ phê duyệt thiết bị (Try another way),
    hoặc Remember Browser của Facebook hay không (hỗ trợ EN / VI / ID / MS / TL / PL).
    """
    with zero_implicit_wait(driver):
        try:
            cur_url = (driver.current_url or "").lower()
            body_txt = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()

            # Nếu có ảnh/iframe/text CAPTCHA rõ ràng thì KHÔNG phải trang 2FA
            if _detect_explicit_fb_captcha(driver, body_text=body_txt):
                return False

            if "two_step_verification/two_factor" in cur_url or "flow=two_factor" in cur_url or "two_factor/remember_browser" in cur_url:
                return True
            if [
                e for e in driver.find_elements(
                    By.CSS_SELECTOR, "#approvals_code, input[name='approvals_code'], input[autocomplete='one-time-code']"
                )
                if _is_displayed_safe(e)
            ]:
                return True
            if any(p in body_txt for p in _FB_2FA_PHRASES):
                return True

            # Fallback trên URL two_step_verification (kể cả flow=pre_authentication):
            # nếu có ô nhập mã 6 số hiển thị và KHÔNG có dấu hiệu captcha/confirm -> là màn hình nhập mã 2FA
            if "two_step_verification" in cur_url and not any(p in body_txt for p in _FB_CONFIRM_FALLBACK_PHRASES):
                code_inputs = [
                    e for e in driver.find_elements(
                        By.CSS_SELECTOR,
                        "input[type='text']:not([name='email']):not([name='pass']), input[type='tel'], input[type='number']",
                    )
                    if _is_displayed_safe(e)
                ]
                if code_inputs:
                    inp = code_inputs[0]
                    hint = " ".join(
                        filter(
                            None,
                            [
                                inp.get_attribute("placeholder") or "",
                                inp.get_attribute("aria-label") or "",
                                inp.get_attribute("name") or "",
                                inp.get_attribute("maxlength") or "",
                            ],
                        )
                    ).lower()
                    if (
                        any(k in hint for k in ("code", "kode", "kod", "mã", "otp", "auth", "6", "8"))
                        or ("6" in body_txt and any(k in body_txt for k in ("digit", "cyfrow", "chữ số", "code", "kode", "kod", "mã")))
                    ):
                        return True
        except BrowserClosedError:
            raise
        except Exception as e:
            if is_browser_closed_exception(e):
                raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
    return False


def _handle_post_2fa_prompts(driver: WebDriver) -> None:
    """
    Xử lý các hộp thoại xuất hiện sau khi nhập mã 2FA thành công:
    0. Cảnh báo 'Chúng tôi nghi là tài khoản của bạn có hành vi tự động' -> Bấm 'Bỏ qua' / 'Dismiss'.
    1. Popup 'You're back on Facebook' -> Bấm nút X (aria-label='Close').
    2. Màn hình 'You’re logged in. Trust this device?' (two_factor/remember_browser) -> Bấm 'Trust this device'.
    3. Hộp thoại 'Remember Password' trên trang chủ Facebook -> Bấm 'OK'.
    """
    close_xp = "//*[@role='button' and (@aria-label='Close' or @aria-label='Đóng' or @aria-label='Tutup' or @aria-label='Isara' or @aria-label='Zamknij')]"
    trust_xp = (
        "//*[@role='button'][normalize-space()='Trust this device' or normalize-space()='Tin cậy thiết bị này' "
        "or normalize-space()='Percayai perangkat ini' or normalize-space()='Percayai peranti ini' "
        "or normalize-space()='Zaufaj temu urządzeniu' or normalize-space()='Zapisz przeglądarkę' "
        "or normalize-space()='Save browser' or normalize-space()='Lưu trình duyệt' "
        "or normalize-space()='Simpan browser' or normalize-space()='Simpan pelayar'] | "
        "//span[normalize-space()='Trust this device' or normalize-space()='Tin cậy thiết bị này' "
        "or normalize-space()='Percayai perangkat ini' or normalize-space()='Percayai peranti ini' "
        "or normalize-space()='Zaufaj temu urządzeniu' or normalize-space()='Zapisz przeglądarkę' "
        "or normalize-space()='Save browser' or normalize-space()='Lưu trình duyệt' "
        "or normalize-space()='Simpan browser' or normalize-space()='Simpan pelayar']/ancestor::*[@role='button'][1] | "
        "//button[contains(., 'Trust this device') or contains(., 'Percayai perangkat ini') "
        "or contains(., 'Zaufaj temu urządzeniu') or contains(., 'Kontynuuj') "
        "or contains(., 'Save browser') or contains(., 'Simpan browser') or contains(., 'Continue') or contains(., 'Lanjutkan')]"
    )
    ok_xp = (
        "//*[@role='button'][normalize-space()='OK' or normalize-space()='Oke'] | "
        "//span[normalize-space()='OK' or normalize-space()='Oke']/ancestor::*[@role='button'][1] | "
        "//button[normalize-space()='OK' or normalize-space()='Oke']"
    )

    driver.implicitly_wait(0)
    try:
        for _ in range(10):
            _dismiss_automated_behavior_warning(driver)
            click_chrome_save_password(driver)
            driver.implicitly_wait(0)

            cur_u = (driver.current_url or "").lower()
            if _is_fb_disabled_checkpoint(cur_u, ""):
                break

            # 1. Đóng popup "You're back on Facebook" bằng nút X (aria-label='Close') nếu có
            els = [e for e in driver.find_elements(By.XPATH, close_xp) if e.is_displayed()]
            if els:
                logger.info("Đóng popup thông báo bằng nút X (Close)...")
                if not safe_click(els[0], delay=1.0):
                    driver.execute_script("arguments[0].click();", els[0])
                    time.sleep(1.0)

            # 2. Bấm "Trust this device" trên màn hình two_factor/remember_browser
            els = [e for e in driver.find_elements(By.XPATH, trust_xp) if e.is_displayed()]
            if els:
                logger.info("✅ Bấm nút 'Trust this device'...")
                if not safe_click(els[0], delay=2.0):
                    driver.execute_script("arguments[0].click();", els[0])
                    time.sleep(2.0)
                continue

            # 3. Bấm "OK" ở khung "Remember Password" nếu có
            els = [e for e in driver.find_elements(By.XPATH, ok_xp) if e.is_displayed()]
            if els:
                logger.info("✅ Bấm nút 'OK' (Remember Password)...")
                if not safe_click(els[0], delay=1.5):
                    driver.execute_script("arguments[0].click();", els[0])
                    time.sleep(1.5)

            # Nếu đã nhận c_user và đã vào trang chủ Facebook (không còn ở trang trung gian) -> thoát ngay!
            cur_u = (driver.current_url or "").lower()
            if _is_fb_disabled_checkpoint(cur_u, ""):
                break
            if _has_c_user_cookie(driver) and not any(
                k in cur_u for k in ("two_step_verification", "remember_browser", "checkpoint", "login")
            ):
                break

            time.sleep(0.6)
    except BrowserClosedError:
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.debug(f"Lỗi khi xử lý prompt sau 2FA: {e}")
    finally:
        try:
            driver.implicitly_wait(5)
        except Exception:
            pass


def _enter_credentials(driver: WebDriver, fb_uid: str, fb_password: str) -> bool:
    """Nhập thông tin đăng nhập Facebook."""
    # Tìm ô email (dùng name vì Gemlogin có ID ngẫu nhiên)
    email_input = wait_for_element(
        driver, By.CSS_SELECTOR, "input[name='email']",
        timeout=config.ELEMENT_WAIT_TIMEOUT, condition="visible",
    )
    if not email_input:
        email_input = wait_for_element(
            driver, By.ID, "email",
            timeout=5, condition="visible",
        )
    if not email_input:
        logger.error("Không tìm thấy ô Email trên Facebook")
        return False

    if not safe_send_keys(email_input, fb_uid, delay=0.5):
        return False
    logger.info(f"Đã nhập Facebook UID: {fb_uid}")

    # Tìm ô password (dùng name vì Gemlogin có ID ngẫu nhiên)
    pass_input = wait_for_element(
        driver, By.CSS_SELECTOR, "input[name='pass']",
        timeout=config.ELEMENT_WAIT_TIMEOUT, condition="visible",
    )
    if not pass_input:
        pass_input = wait_for_element(
            driver, By.ID, "pass",
            timeout=5, condition="visible",
        )
    if not pass_input:
        logger.error("Không tìm thấy ô Password trên Facebook")
        return False

    if not safe_send_keys(pass_input, fb_password, delay=0.5):
        return False
    logger.info("Đã nhập Facebook Password")
    return True


def _click_login_button(driver: WebDriver) -> bool:
    """Click nút đăng nhập Facebook.
    Trên Gemlogin, nút Login là <input type='submit'> bị ẩn → dùng Enter key.
    """
    # Cách 1 (chính): Nhấn Enter trên ô password
    try:
        pass_input = driver.find_element(By.CSS_SELECTOR, "input[name='pass']")
        pass_input.send_keys(Keys.RETURN)
        time.sleep(3)
        logger.info("✅ Đã nhấn Enter để đăng nhập")
        return True
    except BrowserClosedError:
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.warning(f"Enter trên password thất bại: {e}")

    # Cách 2: JavaScript click input[type=submit]
    try:
        submit = driver.find_element(By.CSS_SELECTOR, "input[type='submit']")
        driver.execute_script("arguments[0].click();", submit)
        time.sleep(3)
        logger.info("✅ Đã click Login (JavaScript)")
        return True
    except BrowserClosedError:
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.warning(f"JS click submit thất bại: {e}")

    # Cách 3: Nhấn Enter trên ô email
    try:
        email_input = driver.find_element(By.CSS_SELECTOR, "input[name='email']")
        email_input.send_keys(Keys.RETURN)
        time.sleep(3)
        logger.info("✅ Đã nhấn Enter (email) để đăng nhập")
        return True
    except BrowserClosedError:
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e

    logger.error("Không thể đăng nhập Facebook")
    return False


def _switch_to_auth_app_if_needed(driver: WebDriver) -> bool:
    """
    Xử lý màn hình 'Check your notifications on another device' (Waiting for approval):
    1. Bấm nút 'Try another way' / 'Thử cách khác'.
    2. Trong popup 'Choose a way to confirm it's you', tích chọn 'Authentication app' / 'Ứng dụng xác thực'.
    3. Bấm 'Continue' / 'Tiếp tục' để chuyển sang màn hình nhập mã 6 số.
    """
    driver.implicitly_wait(0)
    try:
        # Kiểm tra xem đã có ô nhập mã 6 số hiển thị sẵn chưa
        existing_inputs = [
            e for e in driver.find_elements(
                By.CSS_SELECTOR,
                "#approvals_code, input[name='approvals_code'], input[autocomplete='one-time-code'], "
                "input[type='text']:not([name='email']), input[type='tel'], input[type='number']"
            )
            if e.is_displayed()
        ]
        body_txt = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
        needs_switch = (
            not existing_inputs
            or "check your notifications on another device" in body_txt
            or "waiting for approval" in body_txt
            or "kiểm tra thông báo trên thiết bị khác" in body_txt
            or "đang chờ phê duyệt" in body_txt
            or "periksa notifikasi" in body_txt
            or "menunggu persetujuan" in body_txt
            or "semak pemberitahuan" in body_txt
            or "menunggu kelulusan" in body_txt
            or "choose a way to confirm" in body_txt
            or "chọn cách xác nhận" in body_txt
            or "pilih cara untuk mengonfirmasi" in body_txt
            or "pilih cara untuk mengesahkan" in body_txt
            or "sprawdź powiadomienia" in body_txt
            or "oczekiwanie na zatwierdzenie" in body_txt
            or "wybierz sposób potwierdzenia" in body_txt
        )
        if not needs_switch:
            return False

        # Bước 1: Nếu chưa mở hộp thoại chọn phương thức, bấm "Try another way" / "Thử cách khác" / "Coba cara lain" / "Wypróbuj inny sposób"
        try_another_xpaths = [
            "//*[@role='button'][normalize-space()='Try another way' or normalize-space()='Thử cách khác' "
            "or normalize-space()='Choose another way' or normalize-space()='Coba cara lain' "
            "or normalize-space()='Cuba cara lain' or normalize-space()='Subukan ang ibang paraan' "
            "or normalize-space()='Wypróbuj inny sposób']",
            "//span[normalize-space()='Try another way' or normalize-space()='Thử cách khác' "
            "or normalize-space()='Choose another way' or normalize-space()='Coba cara lain' "
            "or normalize-space()='Cuba cara lain' or normalize-space()='Subukan ang ibang paraan' "
            "or normalize-space()='Wypróbuj inny sposób']/ancestor::*[@role='button' or self::button][1]",
            "//div[@role='button'][contains(., 'Try another way') or contains(., 'Thử cách khác') or contains(., 'Coba cara lain') or contains(., 'Cuba cara lain') or contains(., 'Wypróbuj inny sposób')]",
            "//button[contains(., 'Try another way') or contains(., 'Thử cách khác') or contains(., 'Coba cara lain') or contains(., 'Cuba cara lain') or contains(., 'Wypróbuj inny sposób')]",
        ]
        clicked_try_another = False
        for xp in try_another_xpaths:
            els = [e for e in driver.find_elements(By.XPATH, xp) if e.is_displayed()]
            if els:
                logger.info("Phát hiện màn hình chờ phê duyệt thiết bị -> Bấm 'Try another way'...")
                if not safe_click(els[0], delay=2.0):
                    driver.execute_script("arguments[0].click();", els[0])
                    time.sleep(2.0)
                clicked_try_another = True
                break

        # Bước 2: Trong hộp thoại "Choose a way to confirm it's you", chọn "Authentication app" / "Ứng dụng xác thực" / "Aplikasi autentikasi" / "Aplikacja uwierzytelniająca"
        auth_app_xpaths = [
            "//div[@role='dialog']//*[normalize-space()='Authentication app' or normalize-space()='Ứng dụng xác thực' "
            "or normalize-space()='Aplikasi autentikasi' or normalize-space()='Aplikasi pengesahan' or normalize-space()='Aplikacja uwierzytelniająca']/ancestor::label[1]",
            "//div[@role='dialog']//*[normalize-space()='Authentication app' or normalize-space()='Ứng dụng xác thực' "
            "or normalize-space()='Aplikasi autentikasi' or normalize-space()='Aplikasi pengesahan' or normalize-space()='Aplikacja uwierzytelniająca']/ancestor::*[@role='radio' or @role='button' or @tabindex='0'][1]",
            "//div[@role='dialog']//*[contains(text(), 'Authentication app') or contains(text(), 'Ứng dụng xác thực') "
            "or contains(text(), 'authentication app') or contains(text(), 'Aplikasi autentikasi') or contains(text(), 'Aplikasi pengesahan') or contains(text(), 'Aplikacja uwierzytelniająca')]",
            "//*[normalize-space()='Authentication app' or normalize-space()='Ứng dụng xác thực' "
            "or normalize-space()='Aplikasi autentikasi' or normalize-space()='Aplikasi pengesahan' or normalize-space()='Aplikacja uwierzytelniająca']/ancestor::label[1]",
            "//*[normalize-space()='Authentication app' or normalize-space()='Ứng dụng xác thực' "
            "or normalize-space()='Aplikasi autentikasi' or normalize-space()='Aplikasi pengesahan' or normalize-space()='Aplikacja uwierzytelniająca']",
        ]
        selected_auth_app = False
        for _ in range(3):
            for xp in auth_app_xpaths:
                els = [e for e in driver.find_elements(By.XPATH, xp) if e.is_displayed()]
                if els:
                    logger.info("Chọn phương thức 'Authentication app' (Ứng dụng xác thực)...")
                    if not safe_click(els[0], delay=1.2):
                        driver.execute_script("arguments[0].click();", els[0])
                        time.sleep(1.2)
                    selected_auth_app = True
                    break
            if selected_auth_app:
                break
            if not clicked_try_another:
                break
            time.sleep(1.0)

        if not (clicked_try_another or selected_auth_app):
            return False

        # Bước 3: Bấm nút "Continue" / "Tiếp tục" / "Lanjutkan" / "Teruskan" / "Kontynuuj" trong hộp thoại
        continue_xpaths = [
            "//div[@role='dialog']//*[@role='button'][normalize-space()='Continue' or normalize-space()='Tiếp tục' or normalize-space()='Lanjutkan' or normalize-space()='Teruskan' or normalize-space()='Magpatuloy' or normalize-space()='Kontynuuj']",
            "//div[@role='dialog']//span[normalize-space()='Continue' or normalize-space()='Tiếp tục' or normalize-space()='Lanjutkan' or normalize-space()='Teruskan' or normalize-space()='Magpatuloy' or normalize-space()='Kontynuuj']/ancestor::*[@role='button' or self::button][1]",
            "//*[@role='button'][normalize-space()='Continue' or normalize-space()='Tiếp tục' or normalize-space()='Lanjutkan' or normalize-space()='Teruskan' or normalize-space()='Magpatuloy' or normalize-space()='Kontynuuj']",
            "//span[normalize-space()='Continue' or normalize-space()='Tiếp tục' or normalize-space()='Lanjutkan' or normalize-space()='Teruskan' or normalize-space()='Magpatuloy' or normalize-space()='Kontynuuj']/ancestor::*[@role='button' or self::button][1]",
        ]
        for xp in continue_xpaths:
            els = [e for e in driver.find_elements(By.XPATH, xp) if e.is_displayed()]
            if els:
                logger.info("✅ Bấm 'Continue' để mở màn hình nhập mã 6 số Authentication app...")
                if not safe_click(els[0], delay=2.5):
                    driver.execute_script("arguments[0].click();", els[0])
                    time.sleep(2.5)
                return True
    except BrowserClosedError:
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.debug(f"Lỗi khi chuyển sang Authentication app: {e}")
    finally:
        try:
            driver.implicitly_wait(5)
        except Exception:
            pass
    return False


def _handle_2fa(driver: WebDriver, fb_2fa_secret: str) -> bool:
    """Xử lý trang nhập mã 2FA nếu Facebook yêu cầu (hỗ trợ cả giao diện cũ và giao diện two_step_verification/two_factor mới)."""
    time.sleep(3)

    # Nếu đã có cookie c_user và đang ở trang remember_browser hoặc trang chủ thì chỉ cần xử lý prompt sau 2FA
    if _has_c_user_cookie(driver) and "two_step_verification/two_factor" not in (driver.current_url or "").lower():
        _handle_post_2fa_prompts(driver)
        return True

    if not _is_2fa_page(driver):
        logger.info("Không phát hiện yêu cầu 2FA")
        return True

    # Nếu Facebook hiện màn hình "Check your notifications on another device" -> bấm "Try another way" -> chọn "Authentication app" -> "Continue"
    _switch_to_auth_app_if_needed(driver)

    two_fa_css = (
        "#approvals_code, input[name='approvals_code'], input[autocomplete='one-time-code'], "
        "input[type='text']:not([name='email']):not([name='pass']), input[type='tel'], input[type='number']"
    )

    code_input = wait_for_element(driver, By.CSS_SELECTOR, two_fa_css, timeout=4, condition="visible")

    # Thử chuyển sang Authentication app lần nữa nếu lần đầu trang load chậm chưa hiện ô input
    if not code_input and _switch_to_auth_app_if_needed(driver):
        code_input = wait_for_element(driver, By.CSS_SELECTOR, two_fa_css, timeout=4, condition="visible")

    if not code_input:
        if not _is_2fa_page(driver):
            return True
        logger.warning("Trang 2FA nhưng không tìm thấy ô nhập mã 6 số")
        return False

    if not fb_2fa_secret:
        wait_s = int(getattr(config, "CAPTCHA_TIMEOUT", 60) or 60)
        logger.warning(f"⚠️ Facebook yêu cầu 2FA nhưng thiếu secret key -> chờ nhập tay tối đa {wait_s}s...")
        t0 = time.time()
        while time.time() - t0 < wait_s:
            time.sleep(3)
            check_browser_alive(driver)
            if _has_c_user_cookie(driver) and not _is_2fa_page(driver):
                _handle_post_2fa_prompts(driver)
                return True
        logger.error("Facebook yêu cầu 2FA nhưng không có secret key")
        return False

    logger.info("Facebook yêu cầu mã 2FA, đang tạo mã...")

    # Chờ mã mới nếu sắp hết hạn
    remaining = get_remaining_seconds(fb_2fa_secret)
    if remaining < 5:
        logger.info(f"Mã 2FA sắp hết hạn ({remaining}s), chờ mã mới...")
        time.sleep(remaining + 1)

    code = generate_2fa_code(fb_2fa_secret)
    logger.info("Đã tạo mã 2FA Facebook")

    if not safe_send_keys(code_input, code, delay=1.0):
        return False

    # Submit: hỗ trợ cả thẻ <div role="button">Continue/Lanjutkan/Kontynuuj</div> trên giao diện mới và button[type='submit'] cũ
    submit_xp = (
        "//*[@role='button'][normalize-space()='Continue' or normalize-space()='Tiếp tục' or normalize-space()='Submit' "
        "or normalize-space()='Lanjutkan' or normalize-space()='Kirim' or normalize-space()='Teruskan' "
        "or normalize-space()='Magpatuloy' or normalize-space()='Kontynuuj' or normalize-space()='Wyślij'] | "
        "//span[normalize-space()='Continue' or normalize-space()='Tiếp tục' or normalize-space()='Lanjutkan' "
        "or normalize-space()='Teruskan' or normalize-space()='Magpatuloy' or normalize-space()='Kontynuuj']/ancestor::*[@role='button'][1] | "
        "//button[@type='submit' or @id='checkpointSubmitButton']"
    )
    submit_btn = wait_for_element(driver, By.XPATH, submit_xp, timeout=4, condition="clickable")
    if submit_btn:
        if not safe_click(submit_btn, delay=3.0):
            driver.execute_script("arguments[0].click();", submit_btn)
            time.sleep(3.0)
        logger.info("✅ Đã click 'Continue' submit mã 2FA")
    else:
        code_input.send_keys(Keys.RETURN)
        time.sleep(3.0)
        logger.info("Đã nhấn Enter để submit 2FA")

    # Xử lý các màn hình sau khi nhập 2FA: đóng popup X -> bấm 'Trust this device' -> bấm 'OK' (Remember Password)
    _handle_post_2fa_prompts(driver)
    return True


def _is_fb_disabled_checkpoint(current_url: str, body_text: str) -> bool:
    """Nhận diện tài khoản Facebook bị khóa / vô hiệu hóa (/checkpoint/disabled, 282...)."""
    url_low = (current_url or "").lower()
    if (
        "1501092823525282" in url_low
        or "/checkpoint/disabled" in url_low
        or "disabled_checkpoint" in url_low
    ):
        return True
    body_low = (body_text or "").lower()
    disabled_phrases = (
        # Vietnamese
        "chúng tôi đã vô hiệu hóa tài khoản của bạn",
        "tài khoản của bạn đã bị vô hiệu hóa",
        "chúng tôi đã đình chỉ tài khoản của bạn",
        "tài khoản của bạn đã bị đình chỉ",
        "tài khoản của bạn bị đình chỉ",
        # English
        "we disabled your account",
        "your account has been disabled",
        "we suspended your account",
        "your account has been suspended",
        "account disabled",
        # Indonesian
        "kami menonaktifkan akun anda",
        "akun anda telah dinonaktifkan",
        "kami menangguhkan akun anda",
        "akun anda telah ditangguhkan",
        "akun anda ditangguhkan",
        # Malay
        "kami telah melumpuhkan akaun anda",
        "akaun anda telah dilumpuhkan",
        "kami menggantung akaun anda",
        "akaun anda telah digantung",
        # Polish
        "wyłączyliśmy twoje konto",
        "twoje konto zostało wyłączone",
        "zawiesiliśmy twoje konto",
        "twoje konto zostało zawieszone",
    )
    return any(p in body_low for p in disabled_phrases)


def _check_fb_disabled_or_raise(driver: WebDriver) -> None:
    """Nếu đang ở màn hình FB bị vô hiệu hóa / đình chỉ -> raise FacebookLockedError ngay."""
    try:
        cur_url = (driver.current_url or "").lower()
        body_txt = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
    except BrowserClosedError:
        raise
    except Exception as exc:
        if is_browser_closed_exception(exc):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {exc}") from exc
        cur_url = ""
        body_txt = ""
    if _is_fb_disabled_checkpoint(cur_url, body_txt):
        logger.warning(f"🔒 Tài khoản Facebook bị khóa / vô hiệu hóa ({driver.current_url}) -> FB bị khóa!")
        raise FacebookLockedError("FB bị khóa")


def _wait_for_fb_captcha(driver: WebDriver, timeout: int = None, skip_captcha: bool = False) -> None:
    """
    Kiểm tra và chờ người dùng giải captcha Facebook (mặc định 5 phút = 300s, quét 5s/lần).
    Nếu `skip_captcha=True`, phát hiện captcha/confirm sẽ raise `FacebookCaptchaError` ngay lập tức
    (không chờ giải tay) để caller đánh dấu 'Captcha FB' vào cột D và chuyển sang dòng tiếp theo.
    Lưu ý: URL `/two_step_verification/authentication/?...&flow=pre_authentication` có thể là
    màn hình 2FA (nhập mã 6 số / chọn Authentication app bằng EN/VI/ID/MS) HOẶC Captcha thực sự,
    nên luôn chờ trang render tối đa ~4s để phân biệt đúng 2FA với Captcha trước khi kết luận.
    """
    if timeout is None:
        timeout = getattr(config, "FB_CAPTCHA_WAIT_SECONDS", getattr(config, "CAPTCHA_TIMEOUT", 300))
    check_interval = getattr(config, "CAPTCHA_CHECK_INTERVAL", 5)

    captcha_keywords = list(_FB_EXPLICIT_CAPTCHA_PHRASES) + list(_FB_CONFIRM_FALLBACK_PHRASES)

    try:
        # Nếu đang ở cảnh báo hành vi tự động (checkpoint/601051028565049) thì tự bấm 'Bỏ qua' trước
        if _dismiss_automated_behavior_warning(driver):
            time.sleep(1.5)

        # Chờ nhanh tối đa 8s nếu vừa chuyển sang two_step_verification/authentication hoặc trang đang trắng
        # (Facebook thường chạy silent check trong referer_frame vài giây rồi tự chuyển sang two_factor 2FA)
        # để không nhận nhầm màn hình 2FA (hoặc bước chuyển tiếp sang 2FA) thành Captcha FB.
        has_captcha = False
        reason = ""
        current_url = ""
        body_text = ""

        settle_deadline = time.time() + 8.0
        while True:
            check_browser_alive(driver)
            if _dismiss_automated_behavior_warning(driver):
                time.sleep(1.0)

            current_url = (driver.current_url or "").lower()
            try:
                body_text = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
            except Exception:
                try:
                    body_text = driver.find_element(By.TAG_NAME, "body").text.lower()
                except Exception:
                    body_text = ""

            # Tài khoản bị đình chỉ/vô hiệu hóa (/checkpoint/disabled, 282) -> FB bị khóa
            if _is_fb_disabled_checkpoint(current_url, body_text):
                logger.warning(f"🔒 Tài khoản Facebook bị khóa / vô hiệu hóa ({driver.current_url}) -> FB bị khóa!")
                raise FacebookLockedError("FB bị khóa")

            # 1. Ưu tiên nhận diện trang 2FA (nhập 6 số Authenticator / Try another way / Remember Browser) trước!
            #    (_is_2fa_page đã tự kiểm tra _detect_explicit_fb_captcha nên không nhầm ảnh/text captcha)
            if _is_2fa_page(driver):
                return

            # 2. Kiểm tra dấu hiệu Captcha trực quan chắc chắn (ảnh tfbimage / iframe captcha thực / text xác minh người thật)
            explicit_reason = _detect_explicit_fb_captcha(driver, body_text=body_text)
            if explicit_reason:
                has_captcha = True
                reason = explicit_reason
                break

            # 3. Đã đăng nhập xong (có c_user và rời các URL xác minh)
            if _has_c_user_cookie(driver) and not any(
                kw in current_url for kw in ("captcha", "/checkpoint", "security", "pre_authentication", "two_step_verification", "login")
            ):
                return

            # 4. Nếu đang ở URL pre_authentication / two_step_verification/authentication hoặc trang chưa render chữ
            #    (silent check MatchKey / reCAPTCHA Enterprise trong referer_frame đang chạy), chờ tối đa 8s
            #    xem Facebook có tự chuyển sang màn hình nhập mã 2FA không trước khi kết luận Captcha!
            is_ambiguous_auth_url = (
                "pre_authentication" in current_url
                or "two_step_verification/authentication" in current_url
            )
            if (is_ambiguous_auth_url or not body_text.strip()) and time.time() < settle_deadline:
                time.sleep(0.5)
                continue
            break

        # Kiểm tra lại 2FA lần cuối sau khi trang ổn định
        if not has_captcha and _is_2fa_page(driver):
            return

        # Sau khi hết cửa sổ chờ mà vẫn mắc kẹt ở pre_authentication / referer_frame (MatchKey/reCAPTCHA), mới kết luận Captcha
        if not has_captcha:
            soft_reason = _detect_soft_fb_captcha_frame(driver, body_text=body_text)
            if soft_reason:
                has_captcha = True
                reason = soft_reason

        if not has_captcha and body_text:
            for kw in _FB_CONFIRM_FALLBACK_PHRASES:
                if kw in body_text:
                    has_captcha = True
                    reason = f"Text chứa '{kw}'"
                    break

        if not has_captcha:
            for kw in ("captcha", "/checkpoint", "security", "pre_authentication", "two_step_verification/authentication"):
                if kw in current_url:
                    has_captcha = True
                    reason = f"URL chứa '{kw}'"
                    break

        if not has_captcha:
            return  # Không có captcha → tiếp tục bình thường

        body_snippet = " ".join((body_text or "").split())[:160]
        if skip_captcha:
            logger.warning(
                f"⏭️ Facebook yêu cầu Captcha/Confirm ({reason}) -> Bỏ qua theo tùy chọn 'Bỏ qua Captcha'! "
                f"URL: {driver.current_url} | Text: {body_snippet!r}"
            )
            raise FacebookCaptchaError(f"Captcha FB ({reason})")

        logger.warning(
            f"⚠️ Facebook yêu cầu xác minh/CAPTCHA ({reason})! URL: {driver.current_url} | Text: {body_snippet!r}"
        )

        logger.warning(
            f"⚠️ Vui lòng xử lý trên trình duyệt (chờ tối đa {timeout}s, quét {check_interval}s/lần)..."
        )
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

        # Chờ captcha được giải (quét mỗi check_interval giây)
        start_time = time.time()
        while time.time() - start_time < timeout:
            time.sleep(check_interval)
            check_browser_alive(driver)
            try:
                if _dismiss_automated_behavior_warning(driver):
                    time.sleep(1.5)

                # Nếu sau khi giải Captcha, Facebook chuyển sang màn hình nhập mã 2FA -> thoát ngay để _handle_2fa điền code!
                if _is_2fa_page(driver):
                    logger.info("✅ Đã vượt qua Captcha, chuyển sang màn hình nhập mã 2FA!")
                    time.sleep(1)
                    return

                new_url = driver.current_url.lower()

                if _has_c_user_cookie(driver) and not any(
                    kw in new_url for kw in ["captcha", "/checkpoint", "security", "pre_authentication", "login"]
                ):
                    logger.info("✅ Đã vượt qua bước xác minh/captcha (đã nhận c_user cookie)! Tiếp tục sang bước tiếp theo...")
                    time.sleep(1)
                    return

                still_captcha = False
                if any(kw in new_url for kw in ["captcha", "/checkpoint", "security", "pre_authentication", "two_step_verification/authentication"]):
                    still_captcha = True
                else:
                    try:
                        new_body_text = driver.find_element(By.TAG_NAME, "body").text.lower()
                    except Exception:
                        new_body_text = ""
                    if new_body_text:
                        for kw in captcha_keywords:
                            if kw in new_body_text:
                                still_captcha = True
                                break

                if not still_captcha:
                    # Chờ thêm 2s kiểm tra lại xem có phải đang redirect sang trang captcha tiếp theo không
                    time.sleep(2)
                    if _is_2fa_page(driver):
                        logger.info("✅ Đã vượt qua Captcha, chuyển sang màn hình nhập mã 2FA!")
                        return
                    recheck_url = driver.current_url.lower()
                    if any(kw in recheck_url for kw in ["captcha", "/checkpoint", "security", "pre_authentication", "two_step_verification/authentication"]):
                        continue
                    logger.info("✅ Captcha Facebook đã được giải! Tiếp tục sang bước tiếp theo...")
                    time.sleep(1)
                    return

                elapsed = int(time.time() - start_time)
                logger.info(f"⏳ Đang chờ giải captcha Facebook... ({elapsed}s/{timeout}s) | URL: {new_url[:60]}")

            except BrowserClosedError:
                raise
            except Exception as e:
                if is_browser_closed_exception(e):
                    raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e

        logger.warning(f"⏰ Hết thời gian chờ captcha ({timeout}s). Tiếp tục...")

    except (BrowserClosedError, FacebookCaptchaError, FacebookLockedError):
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.debug(f"Lỗi kiểm tra captcha: {e}")


def _handle_checkpoint_956(
    driver: WebDriver,
    hotmail_email: str = "",
    hotmail_password: str = "",
    recovery_email: str = "",
    new_hotmail_pass: str = "",
    recovery_domain: str = "",
    forwarding_domain: str = "",
    allow_change_hotmail_pass: bool = False,
    allow_change_hotmail_recovery: bool = False,
) -> bool:
    """
    Tự động mở khóa màn hình khóa tài khoản 'confirm this is your Meta Account to unlock it'
    (facebook.com/checkpoint/828281030927956):
      1. Bấm 'Get started' ('Bắt đầu').
      2. Bấm 'Get a code by email' ('Nhận mã qua email').
      3. Nếu chưa cài Forwarding cho Hotmail -> tự động đăng nhập Hotmail & cài Forwarding về @nguyenmaucole.io.vn.
      4. Chọn email radio và bấm 'Next' để gửi mã xác nhận về email.
      5. Đọc mã 6–8 số từ @nguyenmaucole.io.vn, điền mã và bấm 'Next'.
      6. Đặt mật khẩu mới ('Khoa01@@c') tại màn hình 'Now, create a new password' và bấm 'Save changes'.
    """
    cur_url = (driver.current_url or "").lower()
    if "828281030927956" not in cur_url:
        return False

    logger.info("🔓 Phát hiện checkpoint 828281030927956 ('confirm this is your Meta Account to unlock it') -> Tự động mở khóa...")
    fb_handle = driver.current_window_handle
    prefix = hotmail_email.split("@")[0].strip().lower() if hotmail_email and "@" in hotmail_email else ""
    new_fb_pass = new_hotmail_pass or getattr(config, "NEW_HOTMAIL_PASSWORD", "Khoa01@@c")

    driver.implicitly_wait(0)
    try:
        # Bước 1: Bấm 'Get started' / 'Bắt đầu' / 'Next' (nếu có)
        for _ in range(3):
            get_started_xp = (
                "//*[@role='button' or self::button or self::a]["
                "contains(translate(normalize-space(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'get started') "
                "or contains(normalize-space(), 'Bắt đầu') "
                "or normalize-space()='Next' or normalize-space()='Tiếp'"
                "]"
            )
            btns = [e for e in driver.find_elements(By.XPATH, get_started_xp) if e.is_displayed()]
            if not btns:
                break
            btn_txt = (btns[0].text or btns[0].get_attribute("aria-label") or "Get started").strip()
            # Nếu đã tới bước chọn phương thức liên hệ (có radio button) thì dừng vòng lặp bước 1
            if driver.find_elements(By.CSS_SELECTOR, "input[type='radio']"):
                break
            logger.info(f"Bấm nút '{btn_txt}' trên màn hình mở khóa 956...")
            if not safe_click(btns[0], delay=4.0):
                driver.execute_script("arguments[0].click();", btns[0])
                time.sleep(4.0)

        # Bước 2: Bấm 'Get a code by email' / 'Nhận mã qua email'
        email_opt_xp = (
            "//*[@role='button' or self::button]["
            "contains(translate(normalize-space(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'get a code by email') "
            "or contains(normalize-space(), 'Nhận mã qua email') "
            "or contains(translate(normalize-space(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'code by email')"
            "]"
        )
        email_opts = [e for e in driver.find_elements(By.XPATH, email_opt_xp) if e.is_displayed()]
        if email_opts:
            logger.info("Chọn phương thức 'Get a code by email'...")
            if not safe_click(email_opts[0], delay=4.0):
                driver.execute_script("arguments[0].click();", email_opts[0])
                time.sleep(4.0)

        # Bước 3: Trước khi bấm 'Next' gửi mã về Hotmail, đảm bảo Hotmail đã được cài đặt Forwarding
        rec_dom = ""
        fwd_dom = ""
        if prefix and hotmail_password:
            from modules.hotmail_login import (
                TEMPMAIL_API_URL,
                TEMPMAIL_DOMAIN,
                login_hotmail,
                replace_hotmail_recovery_email,
                setup_hotmail_forwarding,
            )
            from modules.change_password import change_hotmail_password

            rec_dom = (recovery_domain or TEMPMAIL_DOMAIN).strip().lstrip("@").lower()
            fwd_dom = (forwarding_domain or TEMPMAIL_DOMAIN).strip().lstrip("@").lower()
            fwd_disp = fwd_dom if "@" in fwd_dom else f"@{fwd_dom}"
            logger.info(f"Đảm bảo Hotmail ({hotmail_email}) đã đăng nhập & cài Forwarding về {fwd_disp} trước khi nhận mã mở khóa FB...")
            driver.implicitly_wait(5)
            opened_temp_tab = False
            hot_handle = None
            try:
                for h in driver.window_handles:
                    if h == fb_handle:
                        continue
                    try:
                        driver.switch_to.window(h)
                        hu = (driver.current_url or "").lower()
                        if any(k in hu for k in ("live.com", "microsoft", "office.com")):
                            hot_handle = h
                            break
                    except Exception:
                        continue
                if not hot_handle:
                    try:
                        driver.switch_to.new_window("tab")
                        hot_handle = driver.current_window_handle
                        opened_temp_tab = True
                    except Exception:
                        pass

                hot_ok = login_hotmail(
                    driver, hotmail_email, hotmail_password, recovery_email, new_hotmail_pass, target_domain=rec_dom
                )
                if hot_ok:
                    effective_rec = recovery_email
                    if allow_change_hotmail_recovery:
                        if replace_hotmail_recovery_email(
                            driver, hotmail_email, recovery_email, hotmail_password, new_hotmail_pass, target_domain=rec_dom
                        ):
                            effective_rec = f"{prefix}@{rec_dom}"
                    if allow_change_hotmail_pass and (new_hotmail_pass or "").strip():
                        change_hotmail_password(
                            driver,
                            hotmail_password,
                            new_hotmail_pass.strip(),
                            hotmail_email,
                            effective_rec,
                        )
                    setup_hotmail_forwarding(
                        driver,
                        hotmail_email,
                        effective_rec,
                        new_hotmail_pass,
                        hotmail_password,
                        target_domain=fwd_dom,
                    )
            except BrowserClosedError:
                raise
            except Exception as e:
                if is_browser_closed_exception(e):
                    raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
                logger.warning(f"Cảnh báo khi chuẩn bị Hotmail cho 956 unlock: {e}")
            finally:
                if opened_temp_tab and hot_handle and hot_handle in driver.window_handles and len(driver.window_handles) > 1:
                    try:
                        driver.switch_to.window(hot_handle)
                        driver.close()
                    except Exception:
                        pass
                try:
                    if fb_handle in driver.window_handles:
                        driver.switch_to.window(fb_handle)
                except Exception:
                    pass
                driver.implicitly_wait(0)
                time.sleep(1.5)

        # Lấy min_id / fvia_seen_ids hiện tại để chỉ bắt thư mới gửi tới
        min_id = 0
        fvia_seen_ids = set()
        if prefix:
            from modules.hotmail_login import (
                TEMPMAIL_API_URL,
                TEMPMAIL_DOMAIN,
                FVIA_DOMAIN,
                _get_existing_fviainboxes_ids,
            )
            if not fwd_dom:
                fwd_dom = (forwarding_domain or TEMPMAIL_DOMAIN).strip().lstrip("@").lower()
            snap_addr = fwd_dom if ("@" in fwd_dom and TEMPMAIL_DOMAIN in fwd_dom) else f"{prefix}@{TEMPMAIL_DOMAIN}"
            try:
                r0 = requests.get(TEMPMAIL_API_URL, params={"address": snap_addr}, timeout=10)
                if r0.status_code == 200 and isinstance(r0.json(), list) and r0.json():
                    min_id = int(r0.json()[0].get("id", 0))
            except Exception:
                pass
            try:
                fvia_check_dom = fwd_dom if (fwd_dom and ("fvia" in fwd_dom or "dropinboxes" in fwd_dom)) else FVIA_DOMAIN
                fvia_seen_ids = _get_existing_fviainboxes_ids(prefix, domain=fvia_check_dom)
            except Exception:
                pass

        # Bước 4: Chọn radio email và bấm 'Next' để gửi mã xác nhận
        radios = [e for e in driver.find_elements(By.CSS_SELECTOR, "input[type='radio']") if _is_displayed_safe(e)]
        if radios:
            driver.execute_script("arguments[0].click();", radios[0])
            time.sleep(1.0)
            next_btns = [
                e for e in driver.find_elements(
                    By.XPATH,
                    "//*[@role='button' or self::button][normalize-space()='Next' or normalize-space()='Tiếp' or @aria-label='Next' or @aria-label='Tiếp']",
                )
                if _is_displayed_safe(e)
            ]
            if next_btns:
                logger.info("Đã chọn email và bấm 'Next' gửi mã xác nhận mở khóa FB...")
                if not safe_click(next_btns[0], delay=4.0):
                    driver.execute_script("arguments[0].click();", next_btns[0])
                    time.sleep(4.0)

        # Bước 5: Chờ mã xác nhận Facebook từ email chuyển tiếp (@nguyenmaucole.io.vn hoặc @fviainboxes.com) và điền vào ô code
        code_inps = [
            e for e in driver.find_elements(By.CSS_SELECTOR, "input[type='text'], input[type='tel'], input[type='number']")
            if _is_displayed_safe(e)
        ]
        if code_inps and prefix:
            from modules.hotmail_login import (
                TEMPMAIL_API_URL,
                TEMPMAIL_DOMAIN,
                FVIA_DOMAIN,
                FVIA_MESSAGES_API,
                FVIA_MESSAGE_API,
                _is_boxnt_domain,
                _is_getnada_domain,
                _fetch_code_from_boxnt,
                _fetch_code_from_getnada,
            )
            full_target = fwd_dom if "@" in fwd_dom else f"{prefix}@{fwd_dom or TEMPMAIL_DOMAIN}"
            full_tempmail = fwd_dom if ("@" in fwd_dom and TEMPMAIL_DOMAIN in fwd_dom) else f"{prefix}@{TEMPMAIL_DOMAIN}"
            is_shared_admin_956 = (full_tempmail == f"admin@{TEMPMAIL_DOMAIN}")
            fvia_check_dom = fwd_dom if (fwd_dom and ("@" not in fwd_dom) and ("fvia" in fwd_dom or "dropinboxes" in fwd_dom)) else FVIA_DOMAIN
            logger.info(f"Đang chờ mã mở khóa Facebook gửi về {full_target} (tối đa 90s)...")
            fb_code = None
            if fwd_dom and "@" not in fwd_dom and _is_boxnt_domain(fwd_dom):
                fb_code = _fetch_code_from_boxnt(driver, prefix, domain=fwd_dom, seen_ids=set(), timeout=90)
            elif fwd_dom and "@" not in fwd_dom and _is_getnada_domain(fwd_dom):
                fb_code = _fetch_code_from_getnada(driver, prefix, domain=fwd_dom, seen_ids=set(), timeout=90)
            t0 = time.time()
            while not fb_code and time.time() - t0 < 90:
                check_browser_alive(driver)
                try:
                    resp = requests.get(TEMPMAIL_API_URL, params={"address": full_tempmail}, timeout=10)
                    if resp.status_code == 200 and isinstance(resp.json(), list):
                        for m in resp.json():
                            mid = int(m.get("id", 0))
                            if mid <= min_id:
                                continue
                            subj = str(m.get("subject", "") or "")
                            frm = str(m.get("from", "") or m.get("sender", "") or "")
                            body = str(m.get("body_html", "") or m.get("body_text", "") or m.get("body", "") or "")
                            if is_shared_admin_956 and prefix:
                                owner_blob = (frm + " " + subj + " " + body).lower()
                                if prefix not in owner_blob and (not hotmail_email or hotmail_email.lower() not in owner_blob):
                                    continue
                            if "facebook" in (frm + subj + body).lower() or "security" in (subj + body).lower():
                                no_style = re.sub(r"<(style|script)\b[^>]*>.*?</\1>", " ", body, flags=re.IGNORECASE | re.DOTALL)
                                clean_b = html.unescape(re.sub(r"<[^>]+>", " ", no_style))
                                m_code = re.search(r"(?<!#)\b(\d{6,8})\b", subj) or re.search(r"(?<!#)\b(\d{6,8})\b", clean_b)
                                if m_code:
                                    fb_code = m_code.group(1)
                                    break
                    if fb_code:
                        break
                except Exception:
                    pass

                try:
                    f_resp = requests.get(
                        FVIA_MESSAGES_API,
                        params={"username": prefix, "domain": fvia_check_dom},
                        headers={"User-Agent": "Mozilla/5.0"},
                        timeout=10,
                    )
                    if f_resp.status_code == 200:
                        for msg in (f_resp.json().get("result") or []):
                            mid_str = str(msg.get("id", ""))
                            if not mid_str or mid_str in fvia_seen_ids:
                                continue
                            subj = str(msg.get("subject", "") or "")
                            frm = str(msg.get("from", "") or msg.get("sender", "") or "")
                            b_resp = requests.get(
                                FVIA_MESSAGE_API,
                                params={"username": prefix, "domain": fvia_check_dom, "id": mid_str},
                                headers={"User-Agent": "Mozilla/5.0"},
                                timeout=10,
                            )
                            if b_resp.status_code != 200:
                                continue
                            body = b_resp.text
                            if "facebook" in (frm + subj + body).lower() or "security" in (subj + body).lower():
                                no_style = re.sub(r"<(style|script)\b[^>]*>.*?</\1>", " ", body, flags=re.IGNORECASE | re.DOTALL)
                                clean_b = html.unescape(re.sub(r"<[^>]+>", " ", no_style))
                                m_code = re.search(r"(?<!#)\b(\d{6,8})\b", subj) or re.search(r"(?<!#)\b(\d{6,8})\b", clean_b)
                                if m_code:
                                    fb_code = m_code.group(1)
                                    break
                            fvia_seen_ids.add(mid_str)
                    if fb_code:
                        break
                except Exception:
                    pass
                time.sleep(3)

            if not fb_code:
                logger.error("❌ Không nhận được mã mở khóa Facebook 956 từ email")
                return False

            logger.info(f"✅ Đã lấy được mã mở khóa Facebook: {fb_code}")
            safe_send_keys(code_inps[0], fb_code, delay=1.0)
            next_btns = [
                e for e in driver.find_elements(
                    By.XPATH,
                    "//*[@role='button' or self::button][normalize-space()='Next' or normalize-space()='Tiếp' or @aria-label='Next' or @aria-label='Tiếp']",
                )
                if e.is_displayed()
            ]
            if next_btns:
                if not safe_click(next_btns[0], delay=5.0):
                    driver.execute_script("arguments[0].click();", next_btns[0])
                    time.sleep(5.0)

        # Bước 6: Xử lý các bước tiếp theo ('Next' -> 'Now, create a new password' -> 'Save changes' -> 'Back to Facebook')
        for _ in range(8):
            if "checkpoint" not in (driver.current_url or "").lower():
                logger.info("✅ Đã mở khóa thành công checkpoint 828281030927956!")
                return True

            pwd_inps = [
                e for e in driver.find_elements(By.CSS_SELECTOR, "input[type='password'], input[type='text']")
                if e.is_displayed()
            ]
            body_low = (driver.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
            if pwd_inps and ("create a new password" in body_low or "new password" in body_low or "mật khẩu mới" in body_low):
                logger.info("Điền mật khẩu mới Facebook trên màn hình mở khóa 956...")
                safe_send_keys(pwd_inps[0], new_fb_pass, delay=1.0)
                save_btns = [
                    e for e in driver.find_elements(
                        By.XPATH,
                        "//*[@role='button' or self::button]["
                        "contains(translate(normalize-space(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'save changes') "
                        "or contains(normalize-space(), 'Lưu thay đổi') "
                        "or normalize-space()='Next' or normalize-space()='Tiếp'"
                        "]",
                    )
                    if e.is_displayed()
                ]
                if save_btns:
                    if not safe_click(save_btns[0], delay=5.0):
                        driver.execute_script("arguments[0].click();", save_btns[0])
                        time.sleep(5.0)
                continue

            action_btns = [
                e for e in driver.find_elements(
                    By.XPATH,
                    "//*[@role='button' or self::button or self::a]["
                    "normalize-space()='Next' or normalize-space()='Tiếp' "
                    "or contains(translate(normalize-space(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'back to facebook') "
                    "or contains(normalize-space(), 'Quay lại Facebook') "
                    "or normalize-space()='Continue' or normalize-space()='Tiếp tục'"
                    "]",
                )
                if e.is_displayed()
            ]
            if action_btns:
                if not safe_click(action_btns[0], delay=4.0):
                    driver.execute_script("arguments[0].click();", action_btns[0])
                    time.sleep(4.0)
            else:
                time.sleep(2.0)

        return "checkpoint" not in (driver.current_url or "").lower()
    except BrowserClosedError:
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.error(f"Lỗi khi xử lý checkpoint 956: {e}")
        return False
    finally:
        try:
            driver.implicitly_wait(5)
        except Exception:
            pass


def _import_facebook_cookie(
    driver: WebDriver,
    fb_cookie: str,
    hotmail_email: str = "",
    hotmail_password: str = "",
    recovery_email: str = "",
    new_hotmail_pass: str = "",
    recovery_domain: str = "",
    forwarding_domain: str = "",
    allow_change_hotmail_pass: bool = False,
    allow_change_hotmail_recovery: bool = False,
) -> str:
    """
    Đăng nhập Facebook bằng cách nạp trực tiếp chuỗi Cookie (cơ chế giống hệt extension 'Get Token Cookie'):
    - Xóa toàn bộ cookie facebook.com cũ.
    - Nạp từng cặp name=value từ chuỗi cookie ('c_user=...;xs=...;fr=...;datr=...;')
      vào domain '.facebook.com' trên toàn bộ các subdomain của Facebook qua CDP Network.setCookie & WebDriver.
    - Reload trang https://www.facebook.com và kiểm tra trạng thái đăng nhập.

    Returns:
        "SUCCESS": Đăng nhập thành công (có c_user và vào thẳng Facebook).
        "CHECKPOINT": Tài khoản bị khóa / checkpoint (FB die).
        "EXPIRED": Cookie không hợp lệ hoặc hết hạn (cần fallback sang UID + Password).
    """
    if not fb_cookie or "c_user=" not in fb_cookie:
        return "EXPIRED"

    # Nếu chuỗi truyền vào vô tình chứa dấu '|', tách phần có 'c_user=' (giống hàm g() trong popup.js)
    raw_cookie = fb_cookie.strip()
    if "|" in raw_cookie:
        for seg in raw_cookie.split("|"):
            if "c_user=" in seg:
                raw_cookie = seg.strip()
                break

    cookie_pairs = []
    for item in raw_cookie.split(";"):
        item = item.strip()
        if not item or "=" not in item:
            continue
        name, val = item.split("=", 1)
        name, val = name.strip(), val.strip()
        if name and val:
            cookie_pairs.append((name, val))

    if not any(k == "c_user" for k, _ in cookie_pairs):
        return "EXPIRED"

    logger.info(f"🍪 Đang import Cookie Facebook ({len(cookie_pairs)} trường: {[k for k, _ in cookie_pairs]})...")

    fb_urls = [
        "https://www.facebook.com",
        "https://upload.facebook.com",
        "https://business.facebook.com",
        "https://web.facebook.com",
        "https://m.facebook.com",
        "https://mbasic.facebook.com",
        "https://developers.facebook.com",
        "https://mobile.facebook.com",
    ]

    # 1. Xóa sạch cookie facebook.com cũ (giống hàm b() trong popup.js của Get Token Cookie)
    try:
        driver.delete_all_cookies()
    except Exception:
        pass
    try:
        existing = driver.execute_cdp_cmd("Network.getCookies", {"urls": fb_urls}).get("cookies", [])
        for c in existing:
            if "facebook.com" in c.get("domain", ""):
                driver.execute_cdp_cmd(
                    "Network.deleteCookies",
                    {"name": c["name"], "domain": c["domain"], "path": c.get("path", "/")},
                )
    except Exception:
        pass

    # 2. Set từng cookie cho .facebook.com một lần qua CDP (domain=.facebook.com phủ mọi subdomain)
    for name, value in cookie_pairs:
        cdp_ok = False
        try:
            driver.execute_cdp_cmd(
                "Network.setCookie",
                {
                    "url": "https://www.facebook.com",
                    "name": name,
                    "value": value,
                    "domain": ".facebook.com",
                    "path": "/",
                    "secure": True,
                },
            )
            cdp_ok = True
        except Exception:
            pass

        if not cdp_ok:
            try:
                driver.add_cookie(
                    {
                        "name": name,
                        "value": value,
                        "domain": ".facebook.com",
                        "path": "/",
                        "secure": True,
                    }
                )
            except Exception as e:
                logger.debug(f"Không thể set cookie {name}: {e}")

    # 3. Reload lại trang Facebook để áp dụng cookie vừa import
    driver.get(config.FACEBOOK_URL)
    wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
    time.sleep(2.5)

    # 4. Xử lý cảnh báo hành vi tự động ('Bỏ qua' / 'Dismiss'), mở khóa 956 ('Get started'), hoặc popup sau đăng nhập nếu có
    _dismiss_automated_behavior_warning(driver)
    _check_fb_disabled_or_raise(driver)
    if "828281030927956" in (driver.current_url or "").lower():
        if not _handle_checkpoint_956(
            driver,
            hotmail_email,
            hotmail_password,
            recovery_email,
            new_hotmail_pass,
            recovery_domain,
            forwarding_domain,
            allow_change_hotmail_pass=allow_change_hotmail_pass,
            allow_change_hotmail_recovery=allow_change_hotmail_recovery,
        ):
            return "CHECKPOINT"
    _handle_post_2fa_prompts(driver)

    cur_url = (driver.current_url or "").lower()
    if "/checkpoint" in cur_url:
        logger.warning(f"⚠️ Tài khoản Facebook bị checkpoint ({driver.current_url}) — FB die!")
        return "CHECKPOINT"

    if _check_already_logged_in(driver):
        logger.info("✅ Import Cookie Facebook thành công — Đã đăng nhập thẳng vào Facebook!")
        return "SUCCESS"

    logger.warning(f"⚠️ Import Cookie không giữ được phiên đăng nhập (URL: {driver.current_url})")
    return "EXPIRED"


def login_facebook(
    driver: WebDriver, fb_uid: str, fb_password: str,
    fb_2fa_secret: str = "", fb_cookie: str = "",
    hotmail_email: str = "", hotmail_password: str = "",
    recovery_email: str = "", new_hotmail_pass: str = "",
    recovery_domain: str = "", forwarding_domain: str = "",
    allow_change_hotmail_pass: bool = False,
    allow_change_hotmail_recovery: bool = False,
    skip_captcha: bool = False,
) -> bool:
    """
    Đăng nhập Facebook:
    - Ưu tiên 1: Kiểm tra profile đã login sẵn chưa.
    - Ưu tiên 2: Import trực tiếp Cookie Facebook (nếu trong data có sẵn c_user=...;xs=...).
    - Ưu tiên 3 (Fallback): Đăng nhập bằng UID + Password + 2FA nếu Cookie hết hạn hoặc không có.

    Returns:
        True nếu đăng nhập thành công.
    """
    logger.info(f"=== BƯỚC 1: Đăng nhập Facebook (UID: {fb_uid}) ===")

    try:
        # Mở trang Facebook kiểm tra đã login sẵn chưa
        driver.get(config.FACEBOOK_URL)
        wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
        time.sleep(2.5)
        _check_fb_disabled_or_raise(driver)

        if "828281030927956" in (driver.current_url or "").lower():
            _handle_checkpoint_956(
                driver,
                hotmail_email,
                hotmail_password,
                recovery_email,
                new_hotmail_pass,
                recovery_domain,
                forwarding_domain,
                allow_change_hotmail_pass=allow_change_hotmail_pass,
                allow_change_hotmail_recovery=allow_change_hotmail_recovery,
            )

        if _check_already_logged_in(driver):
            logger.info("✅ Facebook đã đăng nhập sẵn trên profile này!")
            return True

        # Ưu tiên đăng nhập nhanh bằng Cookie (cơ chế từ extension Get Token Cookie)
        if fb_cookie and "c_user=" in fb_cookie:
            cookie_status = _import_facebook_cookie(
                driver, fb_cookie, hotmail_email, hotmail_password, recovery_email, new_hotmail_pass,
                recovery_domain, forwarding_domain,
                allow_change_hotmail_pass=allow_change_hotmail_pass,
                allow_change_hotmail_recovery=allow_change_hotmail_recovery,
            )
            if cookie_status == "SUCCESS":
                return True
            if cookie_status == "CHECKPOINT":
                if skip_captcha and "828281030927956" not in (driver.current_url or "").lower():
                    _wait_for_fb_captcha(driver, skip_captcha=True)
                return False
            logger.info("Chuyển sang đăng nhập dự phòng bằng UID + Password...")

        # Mở trang đăng nhập Facebook
        logger.info("Đăng nhập bằng UID + Password...")
        driver.get("https://www.facebook.com/login/")
        wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
        time.sleep(3)

        if _check_already_logged_in(driver):
            logger.info("✅ Facebook đã đăng nhập sẵn!")
            return True

        # Nếu vừa vào /login/ đã bị Facebook đẩy sang pre_authentication captcha trước khi hiện ô email
        if any(kw in driver.current_url.lower() for kw in ["two_step_verification", "pre_authentication", "captcha", "security"]):
            _wait_for_fb_captcha(driver, skip_captcha=skip_captcha)
            time.sleep(2)
            if _check_already_logged_in(driver):
                logger.info("✅ Đăng nhập Facebook thành công sau khi giải Captcha!")
                return True
            if "login" not in driver.current_url.lower():
                driver.get("https://www.facebook.com/login/")
                wait_for_page_load(driver, timeout=config.PAGE_LOAD_TIMEOUT)
                time.sleep(2)

        # Nhập UID và Password
        if not _enter_credentials(driver, fb_uid, fb_password):
            raise LoginFailedError("Không thể nhập thông tin Facebook")

        # Nhấn Enter để login
        if not _click_login_button(driver):
            raise LoginFailedError("Không thể đăng nhập")

        time.sleep(2.5)
        if not click_chrome_save_password(driver, timeout=2.5):
            pass

        if "828281030927956" in (driver.current_url or "").lower():
            _handle_checkpoint_956(
                driver,
                hotmail_email,
                hotmail_password,
                recovery_email,
                new_hotmail_pass,
                recovery_domain,
                forwarding_domain,
                allow_change_hotmail_pass=allow_change_hotmail_pass,
                allow_change_hotmail_recovery=allow_change_hotmail_recovery,
            )

        if "828281030927956" not in (driver.current_url or "").lower():
            _wait_for_fb_captcha(driver, skip_captcha=skip_captcha)

        url_path = (driver.current_url or "").lower().split("?")[0]
        if not _has_c_user_cookie(driver) and not _is_2fa_page(driver) and "/login" in url_path:
            logger.info("Facebook chuyển về trang Login -> Nhập lại thông tin đăng nhập...")
            time.sleep(2)
            if _enter_credentials(driver, fb_uid, fb_password):
                _click_login_button(driver)
                time.sleep(2.5)
                click_chrome_save_password(driver, timeout=2.5)
                if "828281030927956" not in (driver.current_url or "").lower():
                    _wait_for_fb_captcha(driver, skip_captcha=skip_captcha)

        # Xử lý 2FA (nếu đang ở trang 2FA hoặc có cấu hình secret)
        if fb_2fa_secret or _is_2fa_page(driver):
            if not _handle_2fa(driver, fb_2fa_secret):
                raise LoginFailedError("Xử lý 2FA thất bại")

        if not _has_c_user_cookie(driver) and "828281030927956" not in (driver.current_url or "").lower():
            _wait_for_fb_captcha(driver, skip_captcha=skip_captcha)

        # Xác nhận có cookie c_user (chờ tối đa 10s nếu trang đang redirect hoàn tất login)
        for _ in range(5):
            if _has_c_user_cookie(driver):
                break
            time.sleep(2)

        # Kiểm tra nhanh cảnh báo hành vi tự động hoặc checkpoint 956
        _dismiss_automated_behavior_warning(driver)
        if "828281030927956" in (driver.current_url or "").lower():
            _handle_checkpoint_956(
                driver,
                hotmail_email,
                hotmail_password,
                recovery_email,
                new_hotmail_pass,
                recovery_domain,
                forwarding_domain,
                allow_change_hotmail_pass=allow_change_hotmail_pass,
                allow_change_hotmail_recovery=allow_change_hotmail_recovery,
            )

        _check_fb_disabled_or_raise(driver)
        current_url = driver.current_url.lower()

        if "/checkpoint" in current_url:
            logger.warning(f"Facebook yêu cầu checkpoint ({driver.current_url}) — FB die!")
            return False

        if _has_c_user_cookie(driver):
            click_chrome_save_password(driver, timeout=1.0)
            logger.info("✅ Đăng nhập Facebook thành công (đã nhận c_user cookie)!")
            return True
        else:
            logger.error(f"❌ Đăng nhập Facebook thất bại — chưa có c_user cookie (URL: {driver.current_url})")
            return False

    except (BrowserClosedError, LoginFailedError):
        raise
    except Exception as e:
        if is_browser_closed_exception(e):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {e}") from e
        logger.error(f"Lỗi đăng nhập Facebook: {e}")
        raise LoginFailedError(f"Lỗi đăng nhập Facebook: {e}")


