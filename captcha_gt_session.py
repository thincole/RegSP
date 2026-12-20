"""
Thu đáp án captcha NHANH: mở 1 profile, đứng ở Shopee, Operator kéo tay từng lượt,
tool chụp ảnh + ghi x_true rồi tự nạp lượt captcha mới cho tới khi đủ số.

Nhanh hơn chạy cả dòng vì bỏ qua Gmail/Forwarding/đăng ký: mỗi lượt chỉ là
"captcha hiện -> Operator kéo -> ghi đáp án -> nạp lượt mới".

    python captcha_gt_session.py --profile PH836 --count 40
    python captcha_gt_session.py --profile PH836 --count 10 --url https://shopee.ph/buyer/login

Phím tắt trong lúc chờ kéo:
    p  -> bỏ qua lượt hiện tại (không ghi đáp án)
    q  -> dừng và đóng profile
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


def _keys_pressed():
    """Đọc phím bấm không chặn (Windows dùng msvcrt)."""
    try:
        import msvcrt
        if msvcrt.kbhit():
            return msvcrt.getwch().lower()
    except Exception:
        pass
    return ""


def captcha_present(driver) -> bool:
    """Captcha slider đang hiện? (đủ cả nền + mảnh ghép, hoặc URL /verify/captcha)."""
    try:
        url = (driver.current_url or "").lower()
        if "/verify/captcha" in url:
            return True
        elements = sel.find_slider_elements(driver)
        return bool(elements and elements.get("bg") is not None and elements.get("piece") is not None)
    except Exception:
        return False


def open_page(driver, url: str) -> None:
    try:
        driver.get(url)
    except Exception:
        try:
            driver.execute_script("window.stop();")
        except Exception:
            pass


def _type_bad_login(driver, login_url: str) -> bool:
    """
    Nhập user/pass sai 1 lần rồi bấm login.
    Trả True nếu captcha xuất hiện sau khi submit.
    """
    try:
        open_page(driver, login_url)
        time.sleep(2.5)
        if captcha_present(driver):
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
            return False

        safe_click(user_inp, delay=0.2)
        user_inp.send_keys(Keys.CONTROL, "a")
        user_inp.send_keys(Keys.BACKSPACE)
        safe_send_keys(user_inp, "wronguser_trigger@x.com", delay=0.2)

        safe_click(pwd_inp, delay=0.2)
        pwd_inp.send_keys(Keys.CONTROL, "a")
        pwd_inp.send_keys(Keys.BACKSPACE)
        safe_send_keys(pwd_inp, "WrongPass123!", delay=0.2)

        login_btn = wait_for_element(
            driver, By.XPATH,
            "//button[contains(., 'Log In') or contains(., 'LOG IN') or contains(., 'Đăng nhập')]",
            timeout=5, condition="clickable",
        )
        if login_btn:
            safe_click(login_btn, delay=0.5)
        else:
            pwd_inp.send_keys(Keys.RETURN)

        deadline = time.time() + 10
        while time.time() < deadline:
            time.sleep(0.8)
            if captcha_present(driver):
                return True
    except Exception:
        pass
    return False


def wait_for_captcha(driver, url: str, attempts: int = 6) -> bool:
    """
    Trigger captcha bằng cách login sai vài lần, rồi chờ slider hiện.
    Mỗi lượt thử: mở trang login -> nhập user/pass sai -> bấm đăng nhập.
    Shopee thường hiện captcha slider sau 2-3 lần thất bại.
    """
    login_url = url  # thường là /buyer/login
    for attempt in range(1, attempts + 1):
        print(f"  ↻ login sai lần {attempt}/{attempts} để trigger captcha...", flush=True)
        if _type_bad_login(driver, login_url):
            print("  ✓ captcha xuất hiện!", flush=True)
            return True
        if _keys_pressed() == "q":
            raise KeyboardInterrupt
        time.sleep(1.0)
    return False


def solve_one(driver, index: int, total: int) -> bool:
    """
    Chờ Operator kéo 1 lượt, rồi ghi đáp án.

    Ảnh được chụp NGAY ĐẦU (trước khi kéo) là cố ý: đáp án cần cặp ảnh lúc captcha còn
    nguyên. Nhưng ĐÁP ÁN chỉ được ghi khi:
      - mảnh ghép ĐÃ DỊCH ít nhất 8px so với vị trí đầu, và
      - captcha BIẾN MẤT ổn định (2 lần liên tiếp), và
      - đã chờ tối thiểu 2 giây.
    Trước đây chỉ cần captcha_present() trả False một nhịp là ghi luôn, nên có ca ghi
    x=200 dù Operator chưa kéo.
    """
    prefix = _save_manual_captcha_pair(driver, tag=f"gt_{int(time.time() * 1000) % 1000000}")
    if not prefix:
        print("  ✗ ảnh không đạt chuẩn -> bỏ lượt này", flush=True)
        return False

    # Mốc xuất phát của mảnh ghép: dùng để biết Operator đã kéo hay chưa
    start_x = _measure_piece_x_in_bg(driver)
    started = time.time()

    print()
    print("  " + "=" * 58)
    print(f"  LƯỢT {index}/{total} — KÉO CAPTCHA TRÊN TRÌNH DUYỆT")
    print(f"  ảnh: {os.path.basename(prefix)}  (mốc: x={start_x})")
    print("  [p] bỏ qua lượt này   [q] dừng")
    print("  " + "=" * 58, flush=True)

    last_seen = start_x if start_x is not None else -1
    gone_streak = 0
    deadline = time.time() + 180
    while time.time() < deadline:
        time.sleep(0.6)
        key = _keys_pressed()
        if key == "q":
            raise KeyboardInterrupt
        if key == "p":
            print("  → bỏ qua lượt", flush=True)
            return False

        x_now = _measure_piece_x_in_bg(driver)
        if x_now is not None:
            last_seen = x_now

        if captcha_present(driver):
            gone_streak = 0
        else:
            gone_streak += 1
            if gone_streak >= 2 and (time.time() - started) >= 2.0:
                break
    else:
        print("  ✗ quá 180s chưa thấy captcha biến mất -> bỏ lượt", flush=True)
        return False

    # Đã kéo chưa? So với mốc đầu.
    if start_x is None or last_seen is None or last_seen < 0:
        print("  ✗ không đo được vị trí mảnh -> bỏ lượt", flush=True)
        return False
    moved = abs(last_seen - start_x)
    if moved < 8:
        print(
            f"  ✗ mảnh chỉ dịch {moved}px (mốc {start_x} -> {last_seen}) -> "
            f"chưa kéo đúng, không ghi đáp án",
            flush=True,
        )
        return False

    try:
        captcha_learning.record_attempt(
            mask_path=prefix + "_mask.png",
            bg_path=prefix + "_background.png",
            x=int(last_seen),
            y=0,
            strategy="manual_operator",
            confidence=99.0,
            moved=float(moved),
            source="gt_session",
            candidates=[],
            drag_px=float(moved),
            ratio=0.0,
            turn=index,
            note=f"start={start_x}",
        )
        captcha_learning.mark_outcome(True, x_true=float(last_seen))
    except Exception as exc:
        print(f"  ✗ lỗi ghi đáp án: {exc}", flush=True)
        return False

    print(
        f"  💾 ĐÃ GHI: x_true={last_seen}px (dịch {moved}px)  ({index}/{total})",
        flush=True,
    )
    return True

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default="PH836", help="tên profile trong GemLogin/APTMBrowser")
    ap.add_argument("--count", type=int, default=40, help="số ca cần thu")
    ap.add_argument("--url", default=config.SHOPEE_URLS.get(REGION, "https://shopee.ph/buyer/login"))
    ap.add_argument("--keep-open", action="store_true", help="không đóng profile khi xong")
    args = ap.parse_args()

    if not ensure_gemlogin_running():
        raise SystemExit("Không kết nối được GemLogin/APTMBrowser — mở app trước rồi chạy lại.")

    try:
        profile_id = find_profile_by_name(args.profile)
    except Exception as exc:
        raise SystemExit(
            f"Không tìm thấy profile '{args.profile}' trong GemLogin/APTMBrowser ({exc})\n"
            f"  Kiểm tra tên profile trong app rồi chạy lại."
        )
    if not profile_id:
        raise SystemExit(f"Không tìm thấy profile '{args.profile}'")

    print(f"mở profile {args.profile} ({profile_id})...", flush=True)
    info = start_profile(profile_id)
    driver = None
    got = 0
    skipped = 0
    started = time.time()
    try:
        driver = connect_selenium(info, skip_fingerprint=False)
        # Thu nhỏ để thấy trọn captcha trong cửa sổ nhỏ
        try:
            from utils import browser_zoom
            browser_zoom.set_zoom(driver, 80)
        except Exception:
            pass

        while got < args.count:
            if not wait_for_captcha(driver, args.url):
                print("  ✗ không tạo được captcha — thử lại sau 3s...", flush=True)
                time.sleep(3)
                skipped += 1
                if skipped >= 6:
                    print("  ✗ 6 lần liền không ra captcha — dừng (Shopee đang thả, chạy lại sau).", flush=True)
                    break
                continue
            skipped = 0
            if solve_one(driver, got + 1, args.count):
                got += 1
                if got and got % 5 == 0:
                    per = (time.time() - started) / got
                    print(f"  ⏱️ {got} ca | {per:.1f}s/ca | còn ~{per*(args.count-got)/60:.0f} phút", flush=True)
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
        print(f"\nTỔNG: {got} ca đáp án. Chạy lại: python captcha_gt_session.py --profile {args.profile}", flush=True)
        print("Kiểm tra: python calibrate_local_solver.py", flush=True)


if __name__ == "__main__":
    main()
