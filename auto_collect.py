"""
Thu thập dữ liệu captcha bằng cách giải tay để lấy nhãn x_true chính xác.

Luồng mỗi ca:
  1. Login sai vài lần -> trigger captcha slider
  2. Beep + in thông báo -> Operator giải tay trên trình duyệt
  3. Nếu Shopee nhận (captcha biến mất) -> đo x_true -> ghi vào captcha_labels.jsonl
  4. Lặp đến đủ --count ca thành công

Yêu cầu:
  - APTMBrowser đang mở, profile tồn tại
  - Người ngồi cạnh để giải captcha tay

    python auto_collect.py --profile PH884 --count 100
    python auto_collect.py --profile PH884 --count 200 --timeout 90
"""
import argparse
import os
import sys
import time

APP = os.path.dirname(os.path.abspath(__file__))
if APP not in sys.path:
    sys.path.insert(0, APP)

import config
from modules import captcha_learning, shopee_captcha_selectors as sel
from modules.gemlogin_manager import (
    connect_selenium,
    ensure_gemlogin_running,
    find_profile_by_name,
    start_profile,
    stop_profile,
)
from modules.shopee_login import _measure_piece_x_in_bg, _save_manual_captcha_pair
from utils.wait_helpers import safe_send_keys, safe_click, wait_for_element
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from utils.logger import get_logger

logger = get_logger()

REGION = "Shopee.PH"
LOGIN_URL = config.SHOPEE_URLS.get(REGION, "https://shopee.ph/buyer/login")


def captcha_present(driver) -> bool:
    try:
        url = (driver.current_url or "").lower()
        if "/verify/captcha" in url:
            return True
        elements = sel.find_slider_elements(driver)
        return bool(elements and elements.get("bg") is not None and elements.get("piece") is not None)
    except Exception:
        return False


def _open(driver, url: str) -> None:
    try:
        driver.get(url)
    except Exception:
        try:
            driver.execute_script("window.stop();")
        except Exception:
            pass


def trigger_captcha(driver, max_attempts: int = 8) -> bool:
    """Login sai liên tục cho tới khi captcha slider hiện. Trả True nếu thấy."""
    for attempt in range(1, max_attempts + 1):
        print(f"  → login sai lần {attempt}/{max_attempts}...", end=" ", flush=True)
        try:
            _open(driver, LOGIN_URL)
            time.sleep(2.0)
            if captcha_present(driver):
                print("captcha hiện!", flush=True)
                return True

            user_inp = wait_for_element(
                driver, By.CSS_SELECTOR,
                "input[name='loginKey'], input[name='username'], input[type='text']",
                timeout=8, condition="visible",
            )
            pwd_inp = wait_for_element(
                driver, By.CSS_SELECTOR,
                "input[name='password'], input[type='password']",
                timeout=6, condition="visible",
            )
            if not user_inp or not pwd_inp:
                print("không thấy form login", flush=True)
                time.sleep(2)
                continue

            safe_click(user_inp, delay=0.15)
            user_inp.send_keys(Keys.CONTROL, "a")
            user_inp.send_keys(Keys.BACKSPACE)
            safe_send_keys(user_inp, f"trigger{attempt}@autotest.x", delay=0.15)

            safe_click(pwd_inp, delay=0.15)
            pwd_inp.send_keys(Keys.CONTROL, "a")
            pwd_inp.send_keys(Keys.BACKSPACE)
            safe_send_keys(pwd_inp, f"WrongPass{attempt}!", delay=0.15)

            login_btn = wait_for_element(
                driver, By.XPATH,
                "//button[contains(., 'Log In') or contains(., 'LOG IN') or contains(., 'Đăng nhập')]",
                timeout=5, condition="clickable",
            )
            if login_btn:
                safe_click(login_btn, delay=0.3)
            else:
                pwd_inp.send_keys(Keys.RETURN)

            deadline = time.time() + 8
            while time.time() < deadline:
                time.sleep(0.6)
                if captcha_present(driver):
                    print("captcha hiện!", flush=True)
                    return True
            print("chưa hiện", flush=True)
        except Exception as exc:
            print(f"lỗi: {exc}", flush=True)
            time.sleep(1)
    return False


def _beep_alert():
    try:
        import winsound
        winsound.Beep(1000, 300)
        time.sleep(0.15)
        winsound.Beep(1300, 300)
    except Exception:
        pass


def collect_one(driver, index: int, total: int, manual_timeout: int = 90) -> bool:
    """
    Thu 1 ca bằng giải tay: trigger captcha -> beep -> chờ Operator giải -> ghi x_true.
    Trả True nếu Shopee đã nhận (ca thành công = có nhãn x_true).
    """
    print(f"\n{'='*60}", flush=True)
    print(f"CA {index}/{total}", flush=True)

    if not trigger_captcha(driver):
        print("  ✗ không trigger được captcha (Shopee thả?) -> bỏ ca", flush=True)
        return False

    if not captcha_present(driver):
        print("  captcha biến mất trước khi giải tay -> bỏ ca", flush=True)
        return False

    # Lưu ảnh debug để có pair bg+mask nếu cần sau
    tag = f"ac_{index}_{int(time.time() * 1000) % 1_000_000}"
    try:
        _save_manual_captcha_pair(driver, tag=tag)
    except Exception:
        pass

    # Beep + thông báo
    _beep_alert()
    print(f"  🖐  GIẢI TAY ĐI! (tối đa {manual_timeout}s)", flush=True)

    # Chờ captcha biến mất, đo x_true liên tục mỗi tick
    # (element bị xóa ngay khi captcha pass -> phải đo trước khi nó biến)
    deadline = time.time() + manual_timeout
    last_x = None
    while time.time() < deadline:
        try:
            x = _measure_piece_x_in_bg(driver)
            if x and x > 5:
                last_x = x
        except Exception:
            pass
        time.sleep(0.3)
        if not captcha_present(driver):
            break
    else:
        print(f"  ✗ hết {manual_timeout}s chưa giải xong -> bỏ ca", flush=True)
        captcha_learning.mark_outcome(False)
        return False

    x_true = last_x

    if x_true and x_true > 5:
        captcha_learning.mark_outcome(True, x_true=float(x_true))
        print(f"  ✅ PASS — x_true={x_true:.0f}px  ({index}/{total})", flush=True)
    else:
        captcha_learning.mark_outcome(True)
        print(f"  ✅ PASS — x_true không đo được, ghi outcome=True thôi", flush=True)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default="PH884")
    ap.add_argument("--count", type=int, default=100, help="số ca x_true cần thu")
    ap.add_argument("--max-fail", type=int, default=5,
                    help="dừng nếu liên tiếp N ca không trigger được captcha")
    ap.add_argument("--timeout", type=int, default=90,
                    help="giây tối đa chờ Operator giải tay mỗi ca")
    ap.add_argument("--keep-open", action="store_true")
    ap.add_argument("--label-file", default="",
                    help="file JSONL ghi nhãn (mặc định: logs/captcha_labels_<profile>.jsonl)")
    args = ap.parse_args()

    print("Mode: GIẢI TAY — Operator kéo captcha, script ghi x_true", flush=True)

    import modules.captcha_learning as _cl
    label_file = args.label_file or _cl._LABELS_PATH
    _cl._LABELS_PATH = label_file
    print(f"Label file: {label_file}", flush=True)

    if not ensure_gemlogin_running():
        raise SystemExit("Không kết nối được APTMBrowser.")

    profile_id = find_profile_by_name(args.profile)
    if not profile_id:
        raise SystemExit(f"Không tìm thấy profile '{args.profile}'")

    print(f"mở profile {args.profile}...", flush=True)
    info = start_profile(profile_id)
    driver = connect_selenium(info, skip_fingerprint=False)

    try:
        from utils import browser_zoom
        browser_zoom.set_zoom(driver, 80)
    except Exception:
        pass

    got = 0
    consecutive_fail = 0
    total_attempts = 0
    started = time.time()

    try:
        while got < args.count:
            total_attempts += 1
            success = collect_one(driver, got + 1, args.count, manual_timeout=args.timeout)

            if success:
                got += 1
                consecutive_fail = 0
                if got % 10 == 0:
                    per = (time.time() - started) / got
                    print(
                        f"\n⏱  {got} ca | {per:.1f}s/ca | còn ~{per*(args.count-got)/60:.0f} phút",
                        flush=True,
                    )
            else:
                consecutive_fail += 1
                if consecutive_fail >= args.max_fail:
                    print(
                        f"\n{consecutive_fail} ca liên tiếp thất bại -> Shopee đang thả captcha. "
                        "Dừng và chạy lại sau.",
                        flush=True,
                    )
                    break

    except KeyboardInterrupt:
        print("\nđã dừng theo yêu cầu.", flush=True)
    finally:
        if driver and not args.keep_open:
            try:
                driver.quit()
            except Exception:
                pass
        if not args.keep_open:
            try:
                stop_profile(profile_id)
            except Exception:
                pass

        elapsed = time.time() - started
        print(f"\n{'='*60}", flush=True)
        print(f"TỔNG: {got} ca có nhãn / {total_attempts} lần thử ({elapsed/60:.1f} phút)", flush=True)
        print(f"Dataset: logs/captcha_labels.jsonl", flush=True)
        print(f"Bước tiếp: python calibrate_local_solver.py", flush=True)


if __name__ == "__main__":
    main()
