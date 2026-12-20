"""
Module đọc/ghi dữ liệu Google Sheets.
Hỗ trợ 2 phương thức: Service Account (gspread, có cache worksheet) và Public CSV export.
"""
import csv
import io
import os
import re
import threading
import time
from typing import Dict, List, Optional, Tuple

import requests

from utils.logger import get_logger
from utils.error_handler import SheetReadError

logger = get_logger()
_sheet_write_lock = threading.Lock()

# Cache client & worksheet theo (sa_file, sheet_id, sheet_name) để tránh xác thực lặp mỗi ô
_CLIENT_CACHE: Dict[str, Tuple[object, float]] = {}
_WS_CACHE: Dict[Tuple[str, str, str], Tuple[object, float]] = {}
_CACHE_TTL_SEC = 1800.0  # 30 phút


def _extract_sheet_id(url: str) -> str:
    """Trích xuất Sheet ID từ URL."""
    match = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", url)
    if not match:
        raise SheetReadError(f"Không thể trích xuất Sheet ID từ URL: {url}")
    return match.group(1)


def _extract_gid(url: str) -> str:
    """Trích xuất GID (tab ID) từ URL."""
    match = re.search(r"gid=(\d+)", url)
    return match.group(1) if match else "0"


def _col_letter_to_index(col_letter: str) -> int:
    """Chuyển ký tự cột (A, B, E...) sang index 0-based."""
    col_letter = col_letter.upper()
    result = 0
    for char in col_letter:
        result = result * 26 + (ord(char) - ord("A") + 1)
    return result - 1


def read_via_service_account(
    sheet_url: str,
    sheet_name: str,
    service_account_file: str,
    start_row: int,
    end_row: int,
    col_data: str,
    col_profile: str,
    col_forward_email: Optional[str] = None,
    include_empty_data: bool = False,
    username_cols: Optional[Dict[str, str]] = None,
    col_status: Optional[str] = None,
) -> List[Dict]:
    """Đọc Google Sheets qua Service Account (gspread)."""
    try:
        import gspread
        from google.oauth2.service_account import Credentials

        scopes = [
            "https://www.googleapis.com/auth/spreadsheets.readonly",
            "https://www.googleapis.com/auth/drive.readonly",
        ]
        creds = Credentials.from_service_account_file(service_account_file, scopes=scopes)
        client = gspread.authorize(creds)

        sheet_id = _extract_sheet_id(sheet_url)
        spreadsheet = client.open_by_key(sheet_id)
        worksheet = spreadsheet.worksheet(sheet_name)
        all_values = worksheet.get_all_values()

        col_data_idx = _col_letter_to_index(col_data)
        col_profile_idx = _col_letter_to_index(col_profile)
        col_fwd_idx = _col_letter_to_index(col_forward_email) if col_forward_email else None
        col_status_idx = _col_letter_to_index(col_status) if col_status else None
        user_idx = {
            region: _col_letter_to_index(letter)
            for region, letter in (username_cols or {}).items() if letter
        }

        rows = []
        actual_end = end_row if end_row > 0 else len(all_values)

        for i in range(max(0, start_row - 1), min(actual_end, len(all_values))):
            row = all_values[i]
            raw_data = row[col_data_idx] if col_data_idx < len(row) else ""
            profile_name = row[col_profile_idx] if col_profile_idx < len(row) else ""
            forward_email = (
                row[col_fwd_idx].strip()
                if col_fwd_idx is not None and col_fwd_idx < len(row) and row[col_fwd_idx]
                else ""
            )
            status_text = (
                row[col_status_idx].strip()
                if col_status_idx is not None and col_status_idx < len(row) and row[col_status_idx]
                else ""
            )

            pname = profile_name.strip() if profile_name else ""
            if raw_data or (include_empty_data and pname):
                usernames = {}
                for region_key, idx_col in user_idx.items():
                    usernames[region_key] = (
                        row[idx_col].strip() if idx_col < len(row) and row[idx_col] else ""
                    )
                rows.append({
                    "row_index": i + 1,
                    "raw_data": raw_data,
                    "profile_name": pname,
                    "forward_email": forward_email,
                    "status": status_text,
                    "usernames": usernames,
                })

        logger.info(f"Đọc được {len(rows)} dòng hợp lệ (hàng {start_row} đến {actual_end})")
        return rows

    except ImportError:
        raise SheetReadError("Thư viện gspread chưa cài. Chạy: pip install gspread google-auth")
    except Exception as e:
        raise SheetReadError(f"Lỗi đọc Sheet via Service Account: {e}")


def read_via_public_csv(
    sheet_url: str,
    start_row: int,
    end_row: int,
    col_data: str,
    col_profile: str,
    col_forward_email: Optional[str] = None,
    include_empty_data: bool = False,
    username_cols: Optional[Dict[str, str]] = None,
    col_status: Optional[str] = None,
) -> List[Dict]:
    """Đọc Google Sheets qua URL công khai (CSV export)."""
    sheet_id = _extract_sheet_id(sheet_url)
    gid = _extract_gid(sheet_url)
    csv_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"

    logger.info("Đang tải dữ liệu từ Google Sheets (CSV)...")

    try:
        response = requests.get(csv_url, timeout=30)
        response.raise_for_status()
        response.encoding = "utf-8"

        reader = csv.reader(io.StringIO(response.text))
        all_rows = list(reader)

        col_data_idx = _col_letter_to_index(col_data)
        col_profile_idx = _col_letter_to_index(col_profile)
        col_fwd_idx = _col_letter_to_index(col_forward_email) if col_forward_email else None
        col_status_idx = _col_letter_to_index(col_status) if col_status else None
        user_idx = {
            region: _col_letter_to_index(letter)
            for region, letter in (username_cols or {}).items() if letter
        }

        rows = []
        actual_end = end_row if end_row > 0 else len(all_rows)

        for i in range(max(0, start_row - 1), min(actual_end, len(all_rows))):
            row = all_rows[i]
            raw_data = row[col_data_idx] if col_data_idx < len(row) else ""
            profile_name = row[col_profile_idx] if col_profile_idx < len(row) else ""
            forward_email = (
                row[col_fwd_idx].strip()
                if col_fwd_idx is not None and col_fwd_idx < len(row) and row[col_fwd_idx]
                else ""
            )
            status_text = (
                row[col_status_idx].strip()
                if col_status_idx is not None and col_status_idx < len(row) and row[col_status_idx]
                else ""
            )

            pname = profile_name.strip() if profile_name else ""
            if raw_data or (include_empty_data and pname):
                usernames = {}
                for region_key, idx_col in user_idx.items():
                    usernames[region_key] = (
                        row[idx_col].strip() if idx_col < len(row) and row[idx_col] else ""
                    )
                rows.append({
                    "row_index": i + 1,
                    "raw_data": raw_data,
                    "profile_name": pname,
                    "forward_email": forward_email,
                    "status": status_text,
                    "usernames": usernames,
                })

        logger.info(f"Đọc được {len(rows)} dòng hợp lệ (hàng {start_row} đến {actual_end})")
        return rows

    except requests.RequestException as e:
        raise SheetReadError(f"Lỗi tải CSV từ Google Sheets: {e}")


def read_sheet_data(
    sheet_url: str,
    sheet_name: str,
    start_row: int,
    end_row: int,
    col_data: str,
    col_profile: str,
    service_account_file: Optional[str] = None,
    col_forward_email: Optional[str] = None,
    include_empty_data: bool = False,
    username_cols: Optional[Dict[str, str]] = None,
    col_status: Optional[str] = None,
) -> List[Dict]:
    """
    Hàm chính đọc dữ liệu từ Google Sheets.
    Ưu tiên Service Account, fallback sang Public CSV.

    Returns:
        List[{row_index, raw_data, profile_name, forward_email, status, usernames}]
    """
    if service_account_file and os.path.exists(service_account_file):
        logger.info("Sử dụng Google Service Account")
        return read_via_service_account(
            sheet_url,
            sheet_name,
            service_account_file,
            start_row,
            end_row,
            col_data,
            col_profile,
            col_forward_email=col_forward_email,
            include_empty_data=include_empty_data,
            username_cols=username_cols,
            col_status=col_status,
        )

    logger.info("Không tìm thấy Service Account, dùng Public CSV")
    return read_via_public_csv(
        sheet_url,
        start_row,
        end_row,
        col_data,
        col_profile,
        col_forward_email=col_forward_email,
        include_empty_data=include_empty_data,
        username_cols=username_cols,
        col_status=col_status,
    )


def _get_gspread_client(service_account_file: str, force_refresh: bool = False):
    """Tạo/tái sử dụng gspread client từ Service Account (có TTL cache)."""
    now = time.time()
    norm_sa = os.path.normpath(service_account_file)
    if not force_refresh:
        cached = _CLIENT_CACHE.get(norm_sa)
        if cached and (now - cached[1]) < _CACHE_TTL_SEC:
            return cached[0]

    import gspread
    from google.oauth2.service_account import Credentials

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(service_account_file, scopes=scopes)
    client = gspread.authorize(creds)
    _CLIENT_CACHE[norm_sa] = (client, now)
    return client


def _get_cached_worksheet(
    sheet_url: str,
    sheet_name: str,
    service_account_file: str,
    force_refresh: bool = False,
):
    """Lấy worksheet từ cache (gọi bên trong `_sheet_write_lock`)."""
    now = time.time()
    norm_sa = os.path.normpath(service_account_file)
    sheet_id = _extract_sheet_id(sheet_url)
    key = (norm_sa, sheet_id, sheet_name)
    if not force_refresh:
        cached = _WS_CACHE.get(key)
        if cached and (now - cached[1]) < _CACHE_TTL_SEC:
            return cached[0]

    client = _get_gspread_client(service_account_file, force_refresh=force_refresh)
    spreadsheet = client.open_by_key(sheet_id)
    worksheet = spreadsheet.worksheet(sheet_name)
    _WS_CACHE[key] = (worksheet, now)
    return worksheet


def _invalidate_sheet_cache(sheet_url: str, sheet_name: str, service_account_file: str) -> None:
    try:
        norm_sa = os.path.normpath(service_account_file)
        sheet_id = _extract_sheet_id(sheet_url)
        _WS_CACHE.pop((norm_sa, sheet_id, sheet_name), None)
        _CLIENT_CACHE.pop(norm_sa, None)
    except Exception:
        pass


# Từ khoá nhận diện trạng thái trong cột D để tô màu
_STATUS_ERROR_HINTS = (
    "lỗi", "die", "chặn", "thất bại", "thiếu", "không", "timeout", "hết hạn", "đóng trình duyệt", "captcha", "bị khóa",
)
_STATUS_OK_HINTS = ("tao ok giỏ", "ok giỏ")

# Dòng cuối cùng đã được ghi trạng thái, riêng cho từng thread
_status_local = threading.local()


def reset_status_marker() -> None:
    _status_local.last_row = None


def last_status_row():
    return getattr(_status_local, "last_row", None)


RED = {"red": 1.0, "green": 0.80, "blue": 0.80}
GREEN = {"red": 0.82, "green": 1.0, "blue": 0.82}
CLEAR = {"red": 1.0, "green": 1.0, "blue": 1.0}


def _status_color(value: str):
    """Đỏ cho trạng thái lỗi, xanh cho trạng thái tạo tài khoản OK, còn lại xoá nền."""
    low = (value or "").strip().lower()
    if not low:
        return CLEAR
    if any(hint in low for hint in _STATUS_OK_HINTS):
        return GREEN
    if any(hint in low for hint in _STATUS_ERROR_HINTS):
        return RED
    return CLEAR


def _write_cell_on_ws(worksheet, row_index: int, col_letter: str, value: str, raw: bool = False) -> None:
    if raw:
        cell_ref = f"{col_letter.upper()}{row_index}"
        worksheet.update(values=[[str(value)]], range_name=cell_ref, raw=True)
    else:
        col_index = _col_letter_to_index(col_letter) + 1
        worksheet.update_cell(row_index, col_index, value)


def write_status_cell(
    sheet_url: str,
    sheet_name: str,
    row_index: int,
    col_letter: str,
    value: str,
    service_account_file: str,
) -> bool:
    """
    Ghi trạng thái vào cột (mặc định D) VÀ tô nền theo trạng thái trong cùng 1 phiên worksheet cache.
    """
    written = False
    ws = None
    for attempt in range(2):
        try:
            with _sheet_write_lock:
                ws = _get_cached_worksheet(
                    sheet_url, sheet_name, service_account_file, force_refresh=(attempt > 0)
                )
                _write_cell_on_ws(ws, row_index, col_letter, value, raw=False)
            logger.info(f"Đã ghi '{value}' vào ô {col_letter}{row_index}")
            written = True
            break
        except Exception as exc:
            _invalidate_sheet_cache(sheet_url, sheet_name, service_account_file)
            if attempt == 1:
                logger.error(f"Lỗi ghi vào Sheet {col_letter}{row_index}: {exc}")
                return False

    if not written:
        return False

    try:
        _status_local.last_row = int(row_index)
    except Exception:
        pass

    try:
        with _sheet_write_lock:
            ws_fmt = ws or _get_cached_worksheet(sheet_url, sheet_name, service_account_file)
            cell = f"{col_letter.upper()}{row_index}"
            ws_fmt.format(cell, {"backgroundColor": _status_color(value)})
    except Exception as exc:
        logger.warning(f"Đã ghi '{value}' nhưng không tô được màu {col_letter}{row_index}: {exc}")
    return True


def write_cell(
    sheet_url: str,
    sheet_name: str,
    row_index: int,
    col_letter: str,
    value: str,
    service_account_file: str,
    raw: bool = False,
) -> bool:
    """
    Ghi giá trị vào ô cụ thể trên Google Sheet (dùng worksheet cache, tự thử lại 1 lần nếu token/cache cũ).
    """
    for attempt in range(2):
        try:
            with _sheet_write_lock:
                worksheet = _get_cached_worksheet(
                    sheet_url, sheet_name, service_account_file, force_refresh=(attempt > 0)
                )
                _write_cell_on_ws(worksheet, row_index, col_letter, value, raw=raw)
            logger.info(f"Đã ghi '{value}' vào ô {col_letter}{row_index}")
            return True
        except Exception as e:
            _invalidate_sheet_cache(sheet_url, sheet_name, service_account_file)
            if attempt == 1:
                logger.error(f"Lỗi ghi vào Sheet {col_letter}{row_index}: {e}")
                return False
    return False


def append_tag_cell(
    sheet_url: str,
    sheet_name: str,
    row_index: int,
    col_letter: str,
    tag: str,
    service_account_file: str,
    raw: bool = False,
) -> bool:
    """
    Ghi `tag` vào ô nhưng KHÔNG xóa đè dữ liệu khác đang có sẵn (VD giữ nguyên SĐT verify Gmail
    ở cột C khi bổ sung 'Captcha trắng' -> '<SĐT> | Captcha trắng').
    """
    tag_clean = (tag or "").strip()
    if not tag_clean:
        return False
    for attempt in range(2):
        try:
            with _sheet_write_lock:
                worksheet = _get_cached_worksheet(
                    sheet_url, sheet_name, service_account_file, force_refresh=(attempt > 0)
                )
                cell_ref = f"{col_letter.upper()}{row_index}"
                cur = (worksheet.acell(cell_ref).value or "").strip()
                if cur:
                    parts = [p.strip() for p in cur.split("|") if p.strip()]
                    if any(p.lower() == tag_clean.lower() for p in parts):
                        logger.info(f"Ô {cell_ref} đã có sẵn '{tag_clean}' -> giữ nguyên")
                        return True
                    new_val = f"{cur} | {tag_clean}"
                else:
                    new_val = tag_clean
                _write_cell_on_ws(worksheet, row_index, col_letter, new_val, raw=raw or bool(cur))
            logger.info(f"Đã ghi '{new_val}' vào ô {col_letter}{row_index}")
            return True
        except Exception as e:
            _invalidate_sheet_cache(sheet_url, sheet_name, service_account_file)
            if attempt == 1:
                logger.error(f"Lỗi ghi tag '{tag_clean}' vào Sheet {col_letter}{row_index}: {e}")
                return False
    return False
