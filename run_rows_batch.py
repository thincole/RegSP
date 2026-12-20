"""
Chạy THẬT nhiều dòng liên tiếp qua đúng luồng phần mềm để đo tỉ lệ qua cổng captcha.

    python run_rows_batch.py 269 270 271 272 273

Mỗi dòng: đọc sheet -> mở profile GemLogin -> login Gmail -> login/đăng ký Shopee (captcha tự
giải). Không đụng bước 3 (Affiliate) và bước 4 (đổi pass).

Kết quả ghi `logs/batch_<ts>.json`, kèm số lần phải kéo captcha (đếm từ log của chính lượt chạy).
"""
import json
import os
import re
import sys
import time

sys.path.insert(0, r"E:\0-regSP")
import config
from utils.logger import get_logger, setup_logger
from modules.google_sheets import _extract_sheet_id, _get_gspread_client
from modules.data_parser import parse_gmail_column_b
from modules.gemlogin_manager import connect_selenium, ensure_gemlogin_running, find_profile_by_name, start_profile, stop_profile
from modules.gmail_login import login_gmail
from modules.shopee_login import login_shopee_account_via_google
from modules.shopee_captcha_solver import reset_drag_ratio
from modules.shopee_slider_local import reset_tried_positions

APP = r"E:\0-regSP"
REGION = "Shopee.PH"
RESULT_DIR = os.path.join(APP, "logs")


def _newest_log():
    logs = [os.path.join(RESULT_DIR, n) for n in os.listdir(RESULT_DIR) if n.startswith("run_") and n.endswith(".log")]
    return max(logs, key=os.path.getmtime) if logs else ""


def _log_offset(log_path: str) -> int:
    """Vị trí byte cuối file log — mốc để chỉ đọc phần log MỚI của từng dòng."""
    try:
        return os.path.getsize(log_path)
    except Exception:
        return 0


def _log_since(log_path: str, offset: int) -> str:
    """Đọc phần log sinh ra sau offset (không đọc lại toàn file)."""
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            fh.seek(max(0, int(offset)))
            return fh.read()
    except Exception:
        return ""


def _captcha_stats(log_path: str, offset: int = 0) -> dict:
    """Đếm từ PHẦN LOG MỚI (từ byte `offset`) để không tính nhầm của dòng trước."""
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            if offset:
                fh.seek(offset)
            text = fh.read()
    except Exception:
        return {}
    return {
        "pulls": len(re.findall(r"🖱️ Kéo ", text)),
        "closed_loop": len(re.findall(r"🧲 vòng kín", text)),
        "captcha_solved": len(re.findall(r"✅ Captcha Shopee đã được giải", text)),
        "captcha_still": len(re.findall(r"Đã kéo nhưng captcha vẫn còn", text)),
        "drag_swallowed": len(re.findall(r"mảnh ghép không di chuyển", text)),
    }


def run_row(row_number: int, rows_cache, settings) -> dict:
    logger = get_logger()
    log_offset_start = _log_offset(_newest_log())
    result = {"row": row_number, "t": time.strftime("%H:%M:%S")}
    values = rows_cache[row_number - 1] if row_number - 1 < len(rows_cache) else []
    raw = values[1] if len(values) > 1 else ""
    profile_name = values[4] if len(values) > 4 else ""
    parsed = parse_gmail_column_b(raw) if raw else {}
    email = parsed.get("gmail_email", "")
    password = parsed.get("gmail_password", "")
    result.update({"email": email, "profile": profile_name})
    if not email or not password or not profile_name:
        result["error"] = "thiếu dữ liệu dòng"
        return result

    try:
        profile_id = find_profile_by_name(profile_name)
        info = start_profile(profile_id)
        from utils.screens import auto_rect
        driver = connect_selenium(info, window_rect=auto_rect() or None)
    except Exception as exc:
        result["error"] = f"không mở được profile: {exc}"
        return result

    ok_gmail = ok_shopee = False
    try:
        t0 = time.time()
        try:
            ok_gmail = bool(login_gmail(driver, email, password, parsed.get("recovery_email", ""),
                                        parsed.get("gmail_2fa_secret", ""),
                                        hupsms_api_key=getattr(config, "HUPSMS_API_KEY", ""),
                                        hupsms_service_id=getattr(config, "HUPSMS_SERVICE_ID", 0)))
        except Exception as exc:
            logger.error(f"[dòng {row_number}] Gmail lỗi: {exc}")
        result["gmail_ok"] = ok_gmail
        result["gmail_s"] = round(time.time() - t0, 1)

        if ok_gmail:
            t0 = time.time()
            try:
                ok_shopee = bool(login_shopee_account_via_google(
                    driver, email, password,
                    config.SHOPEE_URLS.get(REGION, "https://shopee.ph/buyer/login"),
                    REGION, parsed.get("recovery_email", ""), parsed.get("gmail_2fa_secret", "")))
            except Exception as exc:
                logger.error(f"[dòng {row_number}] Shopee lỗi: {exc}")
            result["shopee_ok"] = ok_shopee
            result["shopee_s"] = round(time.time() - t0, 1)
        result["ok"] = bool(ok_gmail and ok_shopee)
        result.update(_captcha_stats(_newest_log(), log_offset_start))
        return result
    finally:
        try:
            driver.quit()
        except Exception:
            pass
        try:
            stop_profile(profile_id)
        except Exception:
            pass


def main() -> int:
    rows = [int(a) for a in sys.argv[1:] if a.isdigit()] or list(range(269, 274))
    setup_logger(getattr(config, "LOG_DIR", "logs"), "INFO")
    logger = get_logger()

    config.SHOPEE_CAPTCHA_AUTO = True
    config.CAPTCHA_PROVIDER = "local"
    config.SHOPEE_SOLVE_ATTEMPTS = int(os.getenv("BATCH_ATTEMPTS", "3"))
    config.CAPTCHA_FALLBACK_MANUAL = False
    config.CAPTCHA_DEBUG_IMAGES = True
    reset_drag_ratio()
    reset_tried_positions()

    if not ensure_gemlogin_running():
        print("GemLogin không sẵn sàng")
        return 1

    settings = json.load(open(os.path.join(APP, "settings.json"), encoding="utf-8"))
    client = _get_gspread_client(settings["sa_file"])
    ws = client.open_by_key(_extract_sheet_id(settings["sheet_url"])).worksheet(settings["sheet_name"])
    rows_cache = ws.get_all_values()

    print(f"Chạy {len(rows)} dòng: {rows} | attempts={config.SHOPEE_SOLVE_ATTEMPTS} | provider=local")
    results = []
    started = time.time()
    for row_number in rows:
        print(f"\n=== dòng {row_number} ===", flush=True)
        offset_before = _log_offset(_newest_log())
        row_result = run_row(row_number, rows_cache, settings)
        results.append(row_result)
        print(f"  -> {json.dumps(row_result, ensure_ascii=False)}", flush=True)
        # Chặn cứng là theo IP/phiên, không phải theo dòng: chạy tiếp chỉ làm nặng thêm.
        try:
            tail = _log_since(_newest_log(), offset_before).lower()
        except Exception:
            tail = ""
        if "please try again later" in tail:
            print("⛔ HARD BLOCK trong log — dừng cả mẻ (chờ 30-120 phút rồi chạy lại).", flush=True)
            row_result["hard_block"] = True
            break

    path = os.path.join(RESULT_DIR, "batch_" + time.strftime("%Y%m%d_%H%M%S") + ".json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"rows": rows, "seconds": round(time.time() - started, 1),
                   "attempts": config.SHOPEE_SOLVE_ATTEMPTS, "results": results}, fh,
                  ensure_ascii=False, indent=1)

    ok = sum(1 for r in results if r.get("ok"))
    gmail_ok = sum(1 for r in results if r.get("gmail_ok"))
    pulls = sum(r.get("pulls", 0) for r in results)
    solved = sum(r.get("captcha_solved", 0) for r in results)
    still = sum(r.get("captcha_still", 0) for r in results)
    print("\n=== TỔNG HỢP ===")
    print(f"dòng            : {len(results)}  ({time.time()-started:.0f}s)")
    print(f"Gmail ok        : {gmail_ok}/{len(results)}")
    print(f"Shopee ok (qua) : {ok}/{len(results)} = {100*ok/max(1,len(results)):.0f}%")
    print(f"lượt kéo        : {pulls}  | Shopee nhận: {solved} | còn captcha: {still}")
    print(f"file            : {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
