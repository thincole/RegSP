"""
Quản lý Gemlogin profiles qua Local API.
API base: http://127.0.0.1:{port}

Endpoints (tất cả dùng GET):
  - GET /api/profiles              -> Danh sách profiles {"success":true, "data":[...]}
  - GET /api/profiles/start/{id}   -> Khởi động profile {"success":true, "data":{"remote_debugging_address":"127.0.0.1:xxxxx"}}
  - GET /api/profiles/close/{id}   -> Đóng profile {"success":true}

Tham khảo: E:\\0- Get Cookie\\getcookies.md
"""
import ctypes
import io
import json
import os
import re
import subprocess
import time
import zipfile
import threading
import urllib.parse
import urllib.request
from typing import Optional, Dict, Tuple

import requests
from selenium import webdriver
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.chrome.service import Service as ChromeService

import config
from utils.logger import get_logger
from utils.error_handler import ProfileNotFoundError, ProfileStartError, retry

logger = get_logger()

# API base URL
API_BASE = f"http://127.0.0.1:{config.GEMLOGIN_API_PORT}"
_start_profile_lock = threading.Lock()
_ensure_gemlogin_lock = threading.Lock()
_driver_download_lock = threading.Lock()
_profile_paths: Dict[str, str] = {}
_active_profile_providers: Dict[str, str] = {}
_aptm_native_skip_proxy_supported: Optional[bool] = None


def get_browser_provider() -> str:
    """Trả về nguồn trình duyệt hiện tại: 'aptmbrowser' (mặc định) hoặc 'gemlogin'."""
    val = str(getattr(config, "BROWSER_PROVIDER", "aptmbrowser") or "aptmbrowser").strip().lower()
    if val == "shardbrowser":
        val = "aptmbrowser"
    return val if val in ("aptmbrowser", "gemlogin") else "aptmbrowser"


def _gemlogin_api_base() -> str:
    port = int(getattr(config, "GEMLOGIN_API_PORT", 1010) or 1010)
    return f"http://127.0.0.1:{port}"


def _shard_api_base() -> str:
    url = str(
        getattr(config, "APTMBROWSER_API_URL", "")
        or getattr(config, "SHARDBROWSER_API_URL", "")
        or ""
    ).strip().rstrip("/")
    if url:
        return url
    port = int(
        getattr(config, "APTMBROWSER_API_PORT", 0)
        or getattr(config, "SHARDBROWSER_API_PORT", 40325)
        or 40325
    )
    return f"http://127.0.0.1:{port}"


def _shard_headers() -> Dict[str, str]:
    headers: Dict[str, str] = {"Accept": "application/json"}
    token = str(
        getattr(config, "APTMBROWSER_API_TOKEN", "")
        or getattr(config, "SHARDBROWSER_API_TOKEN", "")
        or ""
    ).strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _shard_get(endpoint: str, timeout: int = 15) -> dict:
    url = f"{_shard_api_base()}{endpoint}"
    try:
        resp = requests.get(url, headers=_shard_headers(), timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except requests.RequestException as e:
        logger.error(f"APTMBrowser API error: GET {url} -> {e}")
        raise


def _shard_post(endpoint: str, payload: Optional[dict] = None, timeout: int = 45) -> dict:
    url = f"{_shard_api_base()}{endpoint}"
    try:
        resp = requests.post(url, json=payload if payload is not None else {}, headers=_shard_headers(), timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except requests.RequestException as e:
        logger.error(f"APTMBrowser API error: POST {url} -> {e}")
        raise


def _shard_patch(endpoint: str, payload: Optional[dict] = None, timeout: int = 15) -> dict:
    url = f"{_shard_api_base()}{endpoint}"
    try:
        resp = requests.patch(url, json=payload if payload is not None else {}, headers=_shard_headers(), timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except requests.RequestException as e:
        logger.error(f"APTMBrowser API error: PATCH {url} -> {e}")
        raise


def is_aptmbrowser_api_ready(timeout: float = 2.0) -> bool:
    """Kiểm tra APTMBrowser Local API (127.0.0.1:40325/health) đã sẵn sàng chưa."""
    try:
        resp = requests.get(f"{_shard_api_base()}/health", timeout=timeout)
        if resp.status_code == 200:
            data = resp.json()
            return isinstance(data, dict) and data.get("ok") is True
    except Exception:
        pass
    return False


is_shardbrowser_api_ready = is_aptmbrowser_api_ready


def _find_aptmbrowser_dir() -> Optional[str]:
    """Tìm thư mục cài đặt APTMBrowser (mặc định E:\\1 -APTMBrowser)."""
    candidates = [
        str(getattr(config, "APTMBROWSER_DIR", "") or getattr(config, "SHARDBROWSER_DIR", "") or "").strip(),
        r"E:\1 -APTMBrowser",
        r"E:\1 - APTMBrowser",
        r"D:\1 -APTMBrowser",
        r"C:\1 -APTMBrowser",
        r"E:\1 - ShardBrowser",
    ]
    for path in candidates:
        if path and os.path.isfile(os.path.join(path, "server", "index.mjs")):
            return path
    return None


_find_shardbrowser_dir = _find_aptmbrowser_dir


def _launch_detached_aptmbrowser(app_dir: str) -> None:
    """Khởi chạy server API APTMBrowser nền, tách khỏi tiến trình tool."""
    index_mjs = os.path.join(app_dir, "server", "index.mjs")
    if os.name == "nt":
        detached = 0x00000008
        new_group = 0x00000200
        no_window = 0x08000000
        breakaway = 0x01000000
        cmd = ["node", "--no-warnings", index_mjs]
        for flags in (breakaway | detached | new_group | no_window, detached | new_group | no_window):
            try:
                subprocess.Popen(
                    cmd,
                    cwd=app_dir,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                    close_fds=True,
                )
                return
            except OSError:
                continue
        vbs_path = os.path.join(app_dir, "APTMBrowser.vbs")
        if os.path.isfile(vbs_path):
            subprocess.Popen(
                ["wscript.exe", vbs_path],
                cwd=app_dir,
                creationflags=detached | new_group,
                close_fds=True,
            )
            return
        raise FileNotFoundError(f"Không thể khởi chạy node cho APTMBrowser tại {app_dir}")
    subprocess.Popen(
        ["node", "--no-warnings", index_mjs],
        cwd=app_dir,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def ensure_aptmbrowser_running(wait_timeout: int = 30, stop_flag=None) -> bool:
    """Kiểm tra APTMBrowser API; nếu chưa chạy thì tự khởi động nền server/index.mjs."""
    if is_aptmbrowser_api_ready(timeout=2.0):
        logger.debug("APTMBrowser API đã đang chạy sẵn.")
        return True

    with _ensure_gemlogin_lock:
        if is_aptmbrowser_api_ready(timeout=2.0):
            return True

        app_dir = _find_aptmbrowser_dir()
        if not app_dir:
            logger.error(
                f"Không tìm thấy thư mục APTMBrowser ({getattr(config, 'APTMBROWSER_DIR', r'E:\\1 -APTMBrowser')})!"
            )
            return False

        logger.info(f"APTMBrowser chưa bật -> Đang tự động khởi động API nền tại: {app_dir}")
        try:
            _launch_detached_aptmbrowser(app_dir)
        except Exception as e:
            logger.error(f"Không thể khởi động APTMBrowser ({app_dir}): {e}")
            return False

        deadline = time.time() + max(5, int(wait_timeout))
        while time.time() < deadline:
            if stop_flag is not None and stop_flag.is_set():
                logger.warning("Đã dừng chờ khởi động APTMBrowser theo yêu cầu.")
                return False
            if is_aptmbrowser_api_ready(timeout=2.0):
                logger.info(f"✅ APTMBrowser API đã sẵn sàng ({_shard_api_base()})!")
                return True
            time.sleep(0.8)

        logger.error(f"Đã chờ {wait_timeout}s nhưng APTMBrowser API ({_shard_api_base()}) vẫn chưa phản hồi.")
        return False


ensure_shardbrowser_running = ensure_aptmbrowser_running


def is_gemlogin_api_ready(timeout: float = 2.0) -> bool:
    """Kiểm tra Local API của trình duyệt đang chọn (APTMBrowser hoặc GemLogin) đã sẵn sàng chưa."""
    if get_browser_provider() == "aptmbrowser":
        return is_aptmbrowser_api_ready(timeout=timeout)
    try:
        resp = requests.get(f"{_gemlogin_api_base()}/api/profiles?per_page=1", timeout=timeout)
        if resp.status_code == 200:
            data = resp.json()
            return isinstance(data, dict) and data.get("success") is True
    except Exception:
        pass
    return False


def _is_gemlogin_process_running() -> bool:
    """Kiểm tra tiến trình GemLogin.exe đang chạy hay chưa (Windows)."""
    if os.name != "nt":
        return False
    try:
        res = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq GemLogin.exe", "/NH"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=0x08000000,
        )
        return "gemlogin.exe" in (res.stdout or "").lower()
    except Exception:
        return False


def _find_gemlogin_executable() -> Optional[str]:
    """Tự động tìm file GemLogin.exe qua config, đường dẫn cài đặt phổ biến và shortcut (.lnk)."""
    cfg_path = getattr(config, "GEMLOGIN_EXE_PATH", "")
    candidates = []
    if cfg_path:
        candidates.append(cfg_path)

    for env_key, rel_parts in (
        ("ProgramFiles", ("GemLogin", "GemLogin.exe")),
        ("ProgramFiles(x86)", ("GemLogin", "GemLogin.exe")),
        ("LOCALAPPDATA", ("Programs", "GemLogin", "GemLogin.exe")),
        ("LOCALAPPDATA", ("Programs", "gemlogin", "GemLogin.exe")),
    ):
        base = os.environ.get(env_key, "")
        if base:
            candidates.append(os.path.join(base, *rel_parts))

    candidates.extend([
        r"C:\Program Files\GemLogin\GemLogin.exe",
        r"D:\GemLogin\GemLogin.exe",
        r"E:\GemLogin\GemLogin.exe",
    ])

    for path in candidates:
        if path and os.path.isfile(path):
            return path

    if os.name == "nt":
        shortcut_dirs = [
            os.path.join(os.environ.get("PUBLIC", r"C:\Users\Public"), "Desktop"),
            os.path.join(os.environ.get("USERPROFILE", ""), "Desktop"),
            os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs"),
            os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "Microsoft", "Windows", "Start Menu", "Programs"),
        ]
        lnk_files = []
        for sdir in shortcut_dirs:
            if not sdir or not os.path.isdir(sdir):
                continue
            for root, _dirs, files in os.walk(sdir):
                for fn in files:
                    if "gemlogin" in fn.lower() and fn.lower().endswith(".lnk"):
                        lnk_files.append(os.path.join(root, fn))

        for lnk in lnk_files:
            try:
                ps_cmd = (
                    "$sh = New-Object -ComObject WScript.Shell; "
                    f"$s = $sh.CreateShortcut('{lnk.replace(chr(39), chr(39)*2)}'); "
                    "Write-Output $s.TargetPath"
                )
                res = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps_cmd],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    creationflags=0x08000000,
                )
                target = (res.stdout or "").strip().splitlines()
                target_path = target[-1].strip() if target else ""
                if target_path and os.path.isfile(target_path):
                    return target_path
            except Exception:
                pass

    return None


def _launch_detached_gemlogin(exe_path: str) -> None:
    """
    Khởi chạy GemLogin hoàn toàn tách biệt (ngoài Job Object / process tree của tool)
    để khi tắt tool thì GemLogin không bị tắt theo.
    """
    work_dir = os.path.dirname(exe_path) or None
    if os.name == "nt":
        detached = 0x00000008  # DETACHED_PROCESS
        new_group = 0x00000200  # CREATE_NEW_PROCESS_GROUP
        breakaway = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB
        try:
            subprocess.Popen(
                ["explorer.exe", os.path.normpath(exe_path)],
                creationflags=detached | new_group,
                close_fds=True,
            )
            return
        except Exception as e:
            logger.debug(f"explorer.exe khởi chạy GemLogin lỗi ({e}), thử Popen tách Job...")

        for flags in (breakaway | detached | new_group, detached | new_group):
            try:
                subprocess.Popen(
                    [exe_path],
                    cwd=work_dir,
                    creationflags=flags,
                    close_fds=True,
                )
                return
            except OSError:
                continue
        os.startfile(exe_path)
    else:
        subprocess.Popen(
            [exe_path],
            cwd=work_dir,
            start_new_session=True,
            close_fds=True,
        )


def ensure_gemlogin_running(wait_timeout: int = 60, stop_flag=None) -> bool:
    """
    Kiểm tra trình duyệt quản lý profile (APTMBrowser hoặc GemLogin) đã bật chưa;
    nếu chưa bật thì tự động khởi động và chờ Local API sẵn sàng.
    """
    if get_browser_provider() == "aptmbrowser":
        return ensure_aptmbrowser_running(wait_timeout=min(wait_timeout, 30), stop_flag=stop_flag)

    if is_gemlogin_api_ready(timeout=2.0):
        logger.debug("GemLogin API đã đang chạy sẵn.")
        return True

    with _ensure_gemlogin_lock:
        if is_gemlogin_api_ready(timeout=2.0):
            return True

        logger.info("GemLogin chưa bật (API không phản hồi) -> Đang kiểm tra & tự khởi động GemLogin...")
        if _is_gemlogin_process_running():
            logger.info("Phát hiện tiến trình GemLogin.exe đang khởi chạy -> Chờ API sẵn sàng...")
        else:
            exe_path = _find_gemlogin_executable()
            if not exe_path:
                logger.error("Không tìm thấy GemLogin.exe để tự động bật! Vui lòng mở GemLogin thủ công.")
                return False

            logger.info(f"Đang tự động bật GemLogin: {exe_path}")
            try:
                _launch_detached_gemlogin(exe_path)
            except Exception as e:
                logger.error(f"Không thể khởi động GemLogin ({exe_path}): {e}")
                return False

        deadline = time.time() + max(5, int(wait_timeout))
        while time.time() < deadline:
            if stop_flag is not None and stop_flag.is_set():
                logger.warning("Đã dừng chờ khởi động GemLogin theo yêu cầu.")
                return False
            if is_gemlogin_api_ready(timeout=2.0):
                logger.info("✅ GemLogin đã khởi động và API sẵn sàng!")
                return True
            time.sleep(1.5)

        logger.error(f"Đã chờ {wait_timeout}s nhưng GemLogin API ({API_BASE}) vẫn chưa phản hồi.")
        return False


def _api_get(endpoint: str, timeout: int = 15) -> dict:
    """Gửi GET request tới Gemlogin API."""
    url = f"{_gemlogin_api_base()}{endpoint}"
    try:
        response = requests.get(url, timeout=timeout)
        response.raise_for_status()
        data = response.json()
        return data
    except requests.RequestException as e:
        logger.error(f"Gemlogin API error: GET {url} -> {e}")
        raise


def _get_candidate_profile_names(profile_name: str) -> list[str]:
    """
    Sinh danh sách tên profile ứng viên (ưu tiên tên chính xác trước).
    Xử lý trường hợp tạo hàng loạt trên Gemlogin với tiền tố 'PH40' + số thứ tự 1..100
    khiến profile từ thứ 10..100 bị đặt tên là 'PH4010'..'PH4099', 'PH40100'
    thay vì 'PH410'..'PH499', 'PH500'.
    """
    import re
    clean = profile_name.strip()
    candidates = [clean]

    # Trường hợp Sheet ghi 'PH410'..'PH499' -> thêm ứng viên 'PH4010'..'PH4099'
    # Trường hợp Sheet ghi 'PH500' -> thêm ứng viên 'PH40100'
    m = re.match(r"^([A-Za-z]+)(\d)(\d{2})$", clean)
    if m:
        prefix, hundreds, rest = m.group(1), int(m.group(2)), m.group(3)
        if rest == "00" and hundreds > 0:
            alt = f"{prefix}{hundreds - 1}0100"
        else:
            alt = f"{prefix}{hundreds}0{rest}"
        if alt not in candidates:
            candidates.append(alt)

    return candidates


def _find_aptmbrowser_profile_by_name(profile_name: str) -> str:
    """Tìm profile ID theo tên trên APTMBrowser (GET /api/profiles)."""
    logger.info(f"Đang tìm profile trên APTMBrowser: '{profile_name}'")
    if not is_aptmbrowser_api_ready(timeout=2.0):
        if not ensure_aptmbrowser_running():
            raise ProfileNotFoundError("APTMBrowser chưa sẵn sàng và không thể tự động khởi động.")

    candidates = _get_candidate_profile_names(profile_name)
    cand_lowers = [c.lower() for c in candidates]
    try:
        # Bước 1: tìm qua ?search=
        for cand in candidates:
            try:
                res = _shard_get(f"/api/profiles?search={urllib.parse.quote(cand)}")
                profiles = res.get("profiles", []) if isinstance(res, dict) else []
                for profile in profiles:
                    p_id = str(profile.get("id", "")).strip()
                    name = str(profile.get("name", "")).strip()
                    if p_id and name == cand:
                        logger.info(f"Tìm thấy trên APTMBrowser: '{profile_name}' -> ID: {p_id}")
                        return p_id
            except Exception:
                pass

        # Bước 2: lấy toàn bộ danh sách để đối khớp chính xác (và fallback không phân biệt hoa/thường)
        res = _shard_get("/api/profiles")
        profiles = res.get("profiles", []) if isinstance(res, dict) else []
        logger.info(f"APTMBrowser API trả về tổng cộng {len(profiles)} profiles")

        for cand in candidates:
            for profile in profiles:
                name = str(profile.get("name", "")).strip()
                if name == cand:
                    p_id = str(profile.get("id", "")).strip()
                    if cand != profile_name.strip():
                        logger.info(
                            f"Tìm thấy trên APTMBrowser: '{profile_name}' (khớp '{cand}') -> ID: {p_id}"
                        )
                    else:
                        logger.info(f"Tìm thấy trên APTMBrowser: '{profile_name}' -> ID: {p_id}")
                    return p_id

        for cand_low in cand_lowers:
            for profile in profiles:
                name = str(profile.get("name", "")).strip()
                if name.lower() == cand_low:
                    p_id = str(profile.get("id", "")).strip()
                    logger.info(
                        f"Tìm thấy trên APTMBrowser (không phân biệt hoa/thường): '{profile_name}' -> '{name}' (ID: {p_id})"
                    )
                    return p_id

        logger.error(f"Không tìm thấy '{profile_name}' trong {len(profiles)} profiles trên APTMBrowser")
        raise ProfileNotFoundError(f"Không tìm thấy profile trên APTMBrowser: '{profile_name}'")
    except requests.RequestException as e:
        raise ProfileNotFoundError(f"Lỗi APTMBrowser API khi tìm '{profile_name}': {e}")


def find_profile_by_name(profile_name: str) -> str:
    """
    Tìm profile ID từ tên profile (tự động định tuyến theo APTMBrowser hoặc GemLogin).
    """
    if get_browser_provider() == "aptmbrowser":
        return _find_aptmbrowser_profile_by_name(profile_name)

    logger.info(f"Đang tìm profile: '{profile_name}'")
    if not is_gemlogin_api_ready(timeout=2.0):
        if not ensure_gemlogin_running():
            raise ProfileNotFoundError("GemLogin chưa sẵn sàng và không thể tự động khởi động.")
    candidates = _get_candidate_profile_names(profile_name)

    try:
        # Cách 1: Thử search parameter
        for cand in candidates:
            try:
                res = _api_get(f"/api/profiles?search={cand}&per_page=1000")
                if res.get("success"):
                    profiles = res.get("data", [])
                    logger.debug(f"Search API ('{cand}') trả về {len(profiles)} profiles")
                    for profile in profiles:
                        p_id = str(profile.get("id", ""))
                        p_path = profile.get("profile_path", "")
                        if p_id and p_path:
                            _profile_paths[p_id] = p_path
                        name = profile.get("name", "").strip()
                        if name == cand:
                            profile_id = p_id
                            if cand != profile_name.strip():
                                logger.info(
                                    f"Tìm thấy: '{profile_name}' (khớp tên Gemlogin '{cand}') -> ID: {profile_id}"
                                )
                            else:
                                logger.info(f"Tìm thấy: '{profile_name}' -> ID: {profile_id}")
                            return profile_id
            except Exception:
                pass

        # Cách 2: Lấy toàn bộ danh sách (per_page=1000 để không bị giới hạn 50 profiles mặc định)
        res = _api_get("/api/profiles?per_page=1000")

        if not res.get("success"):
            raise ProfileNotFoundError(f"API trả lỗi: {res.get('message', 'Unknown')}")

        profiles = res.get("data", [])
        logger.info(f"API trả về tổng cộng {len(profiles)} profiles")

        for profile in profiles:
            p_id = str(profile.get("id", ""))
            p_path = profile.get("profile_path", "")
            if p_id and p_path:
                _profile_paths[p_id] = p_path

        # Log vài tên đầu tiên để debug
        if profiles:
            sample_names = [p.get("name", "?") for p in profiles[:5]]
            logger.debug(f"Mẫu tên: {sample_names}")

        for cand in candidates:
            for profile in profiles:
                name = profile.get("name", "").strip()
                if name == cand:
                    profile_id = str(profile.get("id", ""))
                    if cand != profile_name.strip():
                        logger.info(
                            f"Tìm thấy: '{profile_name}' (khớp tên Gemlogin '{cand}') -> ID: {profile_id}"
                        )
                    else:
                        logger.info(f"Tìm thấy: '{profile_name}' -> ID: {profile_id}")
                    return profile_id

        # Không tìm thấy — log tất cả tên để debug
        all_names = [p.get("name", "?") for p in profiles]
        logger.error(f"Không tìm thấy '{profile_name}' (ứng viên: {candidates}) trong {len(profiles)} profiles")
        logger.debug(f"Danh sách tên: {all_names}")
        raise ProfileNotFoundError(f"Không tìm thấy profile: '{profile_name}'")

    except requests.RequestException as e:
        raise ProfileNotFoundError(f"Lỗi API khi tìm '{profile_name}': {e}")


def _disable_save_password_popup(profile_id: str) -> None:
    """
    Tự động tắt hộp thoại 'Save password?' (Offer to save passwords), 'Restore pages?'
    và cảnh báo lộ mật khẩu trong file Default/Preferences của profile Gemlogin trước khi mở.
    """
    profile_path = _profile_paths.get(str(profile_id), "")
    if not profile_path:
        base_profiles_dir = os.getenv("GEMLOGIN_PROFILES_DIR", r"F:\gemlogin\profiles")
        default_dir = os.path.join(base_profiles_dir, str(profile_id))
        if os.path.isdir(default_dir):
            profile_path = default_dir

    if not profile_path:
        return

    pref_dir = os.path.join(os.path.normpath(profile_path), "Default")
    pref_file = os.path.join(pref_dir, "Preferences")
    try:
        os.makedirs(pref_dir, exist_ok=True)
        prefs = {}
        if os.path.isfile(pref_file):
            with open(pref_file, "r", encoding="utf-8") as f:
                prefs = json.load(f)

        prefs["credentials_enable_service"] = False
        prefs["credentials_enable_autosignin"] = False

        prof_cfg = prefs.setdefault("profile", {})
        if isinstance(prof_cfg, dict):
            prof_cfg["password_manager_enabled"] = False
            prof_cfg["password_manager_leak_detection"] = False
            prof_cfg["exit_type"] = "Normal"
            prof_cfg["exited_cleanly"] = True

        autofill_cfg = prefs.setdefault("autofill", {})
        if isinstance(autofill_cfg, dict):
            autofill_cfg["profile_enabled"] = False
            autofill_cfg["credit_card_enabled"] = False

        with open(pref_file, "w", encoding="utf-8") as f:
            json.dump(prefs, f, ensure_ascii=False)
    except Exception as e:
        logger.debug(f"Không thể cập nhật Preferences cho profile {profile_id}: {e}")


def _get_aptmbrowser_profile_dir(profile_id: str) -> str:
    """Tìm thư mục user-data của profile trên APTMBrowser (nếu đã giải nén trên đĩa)."""
    app_dir = _find_aptmbrowser_dir() or str(getattr(config, "APTMBROWSER_DIR", "") or getattr(config, "SHARDBROWSER_DIR", "") or "")
    if not app_dir:
        return ""
    candidate = os.path.join(os.path.normpath(app_dir), "data", "user-data", str(profile_id))
    return candidate if os.path.isdir(candidate) else ""


def _prepare_clean_profile_tabs(profile_id: str, provider: str = "aptmbrowser") -> None:
    """
    Xoá danh sách tab đã lưu từ phiên trước (chỉ xoá file Session_*/Tabs_* trong Default/Sessions
    và đặt restore_on_startup=5 trong Default/Preferences) để trình duyệt mở lên KHÔNG khôi phục
    tab cũ. Không đụng tới Cookies, Local Storage, IndexedDB hay Login Data.
    """
    if provider in ("aptmbrowser", "shardbrowser"):
        profile_path = _get_aptmbrowser_profile_dir(profile_id)
    else:
        profile_path = _profile_paths.get(str(profile_id), "")
        if not profile_path:
            base_profiles_dir = os.getenv("GEMLOGIN_PROFILES_DIR", r"F:\gemlogin\profiles")
            default_dir = os.path.join(base_profiles_dir, str(profile_id))
            if os.path.isdir(default_dir):
                profile_path = default_dir

    if not profile_path:
        return

    default_dir = os.path.join(os.path.normpath(profile_path), "Default")
    if not os.path.isdir(default_dir):
        return

    # 1. Xoá file lưu danh sách tab cũ (Default/Sessions/Session_* và Tabs_*)
    sessions_dir = os.path.join(default_dir, "Sessions")
    if os.path.isdir(sessions_dir):
        try:
            for fname in os.listdir(sessions_dir):
                if fname.startswith(("Session_", "Tabs_")):
                    fpath = os.path.join(sessions_dir, fname)
                    if os.path.isfile(fpath):
                        try:
                            os.remove(fpath)
                        except OSError:
                            pass
        except Exception as exc:
            logger.debug(f"Không thể dọn Default/Sessions cho profile {profile_id}: {exc}")

    # 2. Tắt khôi phục phiên cũ & cờ crash trong Default/Preferences
    pref_file = os.path.join(default_dir, "Preferences")
    if os.path.isfile(pref_file):
        try:
            with open(pref_file, "r", encoding="utf-8") as f:
                prefs = json.load(f)
            if isinstance(prefs, dict):
                prof_cfg = prefs.setdefault("profile", {})
                if isinstance(prof_cfg, dict):
                    prof_cfg["exit_type"] = "Normal"
                    prof_cfg["exited_cleanly"] = True
                sess_cfg = prefs.setdefault("session", {})
                if isinstance(sess_cfg, dict):
                    # 5 = Open New Tab page (không restore tab phiên trước, không mở startup_urls cũ)
                    sess_cfg["restore_on_startup"] = 5
                    sess_cfg["startup_urls"] = []
                with open(pref_file, "w", encoding="utf-8") as f:
                    json.dump(prefs, f, ensure_ascii=False)
        except Exception as exc:
            logger.debug(f"Không thể cập nhật session Preferences cho profile {profile_id}: {exc}")


def _reset_to_single_tab(driver: webdriver.Chrome, initial_url: str = "") -> None:
    """
    Đóng toàn bộ tab thừa/tab cũ từ phiên trước, chỉ giữ đúng 1 tab duy nhất.
    - Nếu truyền `initial_url` (HTTP/HTTPS, vd URL Shopee thị trường đang chạy): ưu tiên giữ tab
      đang mở đúng domain đó, đóng sạch mọi tab khác; nếu tab giữ lại không thuộc domain đó thì
      điều hướng thẳng sang `initial_url`.
    - Nếu `initial_url` rỗng hoặc `about:blank`: đóng sạch tab thừa và đưa tab duy nhất về
      `about:blank` nếu nó đang chứa trang cũ.
    """
    handles = list(driver.window_handles or [])
    if not handles:
        return

    target_url = (initial_url or "").strip()
    target_host = ""
    if target_url.lower().startswith(("http://", "https://")):
        try:
            target_host = (urllib.parse.urlparse(target_url).netloc or "").lower()
            if target_host.startswith("www."):
                target_host = target_host[4:]
        except Exception:
            target_host = ""

    keep_handle = None
    keep_url = ""
    if target_host:
        for h in reversed(handles):
            try:
                driver.switch_to.window(h)
                cur = (driver.current_url or "").strip().lower()
                cur_host = (urllib.parse.urlparse(cur).netloc or "").lower()
                if cur_host.startswith("www."):
                    cur_host = cur_host[4:]
                if cur_host == target_host or cur_host.endswith("." + target_host):
                    keep_handle = h
                    keep_url = cur
                    break
            except Exception:
                continue

    if not keep_handle:
        keep_handle = handles[-1]
        try:
            driver.switch_to.window(keep_handle)
            keep_url = (driver.current_url or "").strip().lower()
        except Exception:
            keep_url = ""

    for h in handles:
        if h == keep_handle:
            continue
        try:
            driver.switch_to.window(h)
            driver.close()
        except Exception:
            pass

    try:
        driver.switch_to.window(keep_handle)
    except Exception:
        remaining = list(driver.window_handles or [])
        if remaining:
            driver.switch_to.window(remaining[0])

    try:
        cur_now = (driver.current_url or "").strip().lower()
    except Exception:
        cur_now = keep_url

    if target_host:
        cur_host = (urllib.parse.urlparse(cur_now).netloc or "").lower()
        if cur_host.startswith("www."):
            cur_host = cur_host[4:]
        if cur_host != target_host and not cur_host.endswith("." + target_host):
            try:
                driver.get(target_url)
            except Exception as exc:
                logger.debug(f"Không thể điều hướng tab khởi đầu tới {target_url}: {exc}")
    else:
        if cur_now and not cur_now.startswith(("about:blank", "chrome://newtab", "chrome-search://")):
            try:
                driver.get("about:blank")
            except Exception:
                pass


_gemcaptcha_cleaned = False


def _cleanup_gemcaptcha_extension() -> None:
    """
    Gỡ bỏ extension GemCaptcha (nếu từng được đăng ký trước đó) khỏi
    ~/.gemlogin/extensions/extension.json để tránh xung đột/chặn anti-bot.
    """
    global _gemcaptcha_cleaned
    if _gemcaptcha_cleaned:
        return

    try:
        gem_ext_json = os.path.join(os.path.expanduser("~"), ".gemlogin", "extensions", "extension.json")
        if os.path.isfile(gem_ext_json):
            with open(gem_ext_json, "r", encoding="utf-8") as f:
                ext_list = json.load(f)
            if isinstance(ext_list, list):
                filtered = [
                    item
                    for item in ext_list
                    if not (
                        isinstance(item, dict)
                        and (
                            item.get("id") == "gemcaptcha_auto_solve"
                            or "gemcaptcha" in (item.get("id") or "").lower()
                            or "gemcaptcha" in (item.get("name") or "").lower()
                            or "gemcaptcha" in (item.get("path") or "").lower()
                        )
                    )
                ]
                if len(filtered) != len(ext_list):
                    with open(gem_ext_json, "w", encoding="utf-8") as f:
                        json.dump(filtered, f, ensure_ascii=False)
                    logger.info("Đã gỡ extension GemCaptcha khỏi cấu hình Gemlogin")
        _gemcaptcha_cleaned = True
    except Exception as e:
        logger.debug(f"Lỗi khi dọn extension GemCaptcha: {e}")


def get_screen_work_area() -> Tuple[int, int, int, int]:
    """
    Lấy vùng làm việc (trừ thanh Taskbar) của màn hình chính dạng (left, top, width, height)
    theo đơn vị tọa độ logic của Windows để chia 4 góc trình duyệt chính xác.
    """
    if os.name == "nt":
        try:
            from ctypes import wintypes

            rect = wintypes.RECT()
            # SPI_GETWORKAREA = 0x0030
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                w = rect.right - rect.left
                h = rect.bottom - rect.top
                if w >= 640 and h >= 480:
                    return int(rect.left), int(rect.top), int(w), int(h)
        except Exception:
            pass
        try:
            u32 = ctypes.windll.user32
            w = int(u32.GetSystemMetrics(0))
            h = int(u32.GetSystemMetrics(1))
            if w >= 640 and h >= 480:
                return 0, 0, w, max(480, h - 40)
        except Exception:
            pass
    return 0, 0, 1920, 1040


def get_quadrant_window_rect(
    slot: int,
    work_area: Optional[Tuple[int, int, int, int]] = None,
) -> Dict[str, int]:
    """
    Tính tọa độ & kích thước = 1/4 màn hình cho 4 vị trí cố định:
      - slot 0: Góc trên - trái
      - slot 1: Góc trên - phải
      - slot 2: Góc dưới - trái
      - slot 3: Góc dưới - phải
    """
    left, top, work_w, work_h = work_area if work_area is not None else get_screen_work_area()
    half_w = work_w // 2
    half_h = work_h // 2
    idx = int(slot) % 4

    col = idx % 2       # 0 = trái, 1 = phải
    row = idx // 2      # 0 = trên, 1 = dưới

    x = left + (half_w if col == 1 else 0)
    y = top + (half_h if row == 1 else 0)
    w = (work_w - half_w) if col == 1 else half_w
    h = (work_h - half_h) if row == 1 else half_h

    return {"slot": idx, "x": int(x), "y": int(y), "width": int(w), "height": int(h)}


def get_grid_window_rect(slot: int, total: int = 4, scope: str = "auto") -> Dict[str, int]:
    """
    Vị trí cửa sổ theo LƯỚI động cho `total` cửa sổ (4, 6, 8, 10...).

    Khác `get_quadrant_window_rect` (cố định 4 góc của 1 màn): hàm này dùng cả 2 màn khi số
    cửa sổ nhiều, để mỗi cửa sổ vẫn đủ rộng đọc form.
    """
    try:
        from utils.screens import grid_rects
        rects = grid_rects(max(int(total or 1), int(slot) + 1), scope=scope)
        rect = rects[int(slot) % len(rects)]
        rect = dict(rect)
        rect["slot"] = int(slot)
        return rect
    except Exception as exc:
        logger.debug(f"Không chia được lưới ({exc}) -> lùi về 1/4 màn hình")
        return get_quadrant_window_rect(slot)


def apply_browser_window_rect(driver: webdriver.Chrome, window_rect: Dict[str, int]) -> bool:
    """Đặt vị trí & kích thước cửa sổ Chrome về đúng góc 1/4 màn hình (kể cả nếu đang maximize)."""
    if not window_rect:
        return False
    x = int(window_rect["x"])
    y = int(window_rect["y"])
    w = int(window_rect["width"])
    h = int(window_rect["height"])
    slot = window_rect.get("slot", "?")

    applied = False
    try:
        win_info = driver.execute_cdp_cmd("Browser.getWindowForTarget", {}) or {}
        win_id = win_info.get("windowId")
        if win_id is not None:
            # Đưa về trạng thái normal trước nếu profile cũ từng lưu maximized/fullscreen
            cur_state = (win_info.get("bounds") or {}).get("windowState", "normal")
            if cur_state != "normal":
                driver.execute_cdp_cmd(
                    "Browser.setWindowBounds",
                    {"windowId": win_id, "bounds": {"windowState": "normal"}},
                )
            driver.execute_cdp_cmd(
                "Browser.setWindowBounds",
                {
                    "windowId": win_id,
                    "bounds": {
                        "left": x,
                        "top": y,
                        "width": w,
                        "height": h,
                        "windowState": "normal",
                    },
                },
            )
            applied = True
    except Exception as e:
        logger.debug(f"CDP setWindowBounds không áp dụng được: {e}")

    if not applied:
        try:
            driver.set_window_rect(x=x, y=y, width=w, height=h)
            applied = True
        except Exception as e:
            logger.debug(f"Selenium set_window_rect lỗi: {e}")

    if applied:
        logger.info(f"Đã bố trí cửa sổ trình duyệt ở góc 1/4 (slot {slot}: x={x}, y={y}, {w}x{h})")
    return applied


def _extract_cdp_address_from_shard_response(data: dict) -> str:
    """Trích xuất '127.0.0.1:<port>' từ phản hồi POST /api/profiles/:id/start?cdp=true."""
    if not isinstance(data, dict):
        return ""
    cdp_port = data.get("cdpPort")
    if cdp_port:
        try:
            port_int = int(cdp_port)
            if port_int > 0:
                return f"127.0.0.1:{port_int}"
        except (TypeError, ValueError):
            pass
    cdp_url = str(data.get("cdpUrl") or "").strip()
    if cdp_url:
        try:
            parsed = urllib.parse.urlparse(cdp_url)
            if parsed.port:
                host = parsed.hostname or "127.0.0.1"
                return f"{host}:{parsed.port}"
        except Exception:
            pass
        m = re.search(r"(\d+\.\d+\.\d+\.\d+|localhost):(\d+)", cdp_url)
        if m:
            return f"{m.group(1)}:{m.group(2)}"
    return ""


def _detect_chromium_version_for_shard(remote_address: str = "") -> str:
    """Đọc phiên bản Chromium thực tế (VD: 158.0.8127.36) qua /json/version hoặc manifest.json."""
    if remote_address:
        try:
            resp = requests.get(f"http://{remote_address}/json/version", timeout=5)
            if resp.status_code == 200:
                info = resp.json() or {}
                browser_str = str(info.get("Browser") or "")
                m = re.search(r"(\d+\.\d+\.\d+\.\d+)", browser_str)
                if m:
                    return m.group(1)
        except Exception:
            pass

    shard_dir = _find_aptmbrowser_dir() or str(getattr(config, "APTMBROWSER_DIR", "") or getattr(config, "SHARDBROWSER_DIR", "") or "")
    app_data = os.environ.get("APPDATA", "")
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    manifest_candidates = [
        os.path.join(shard_dir, "data", "runtime", "manifest.json") if shard_dir else "",
        os.path.join(app_data, "shardx-launcher", "runtime", "manifest.json") if app_data else "",
        os.path.join(local_app_data, "shardx-sdk", "runtime", "manifest.json") if local_app_data else "",
    ]
    for mf in manifest_candidates:
        if mf and os.path.isfile(mf):
            try:
                with open(mf, "r", encoding="utf-8") as f:
                    data = json.load(f) or {}
                ver = str(
                    data.get("installed_chromium_version")
                    or (data.get("applied_target") or {}).get("chromium_version")
                    or ""
                ).strip()
                if re.match(r"^\d+\.\d+\.\d+\.\d+$", ver):
                    return ver
            except Exception:
                continue
    return ""


def _download_chromedriver_to(full_version: str, target_path: str) -> str:
    """Tải chromedriver-win64 đúng phiên bản (hoặc cùng major version) về target_path một cách an toàn đa luồng."""
    if not full_version or not target_path:
        return ""
    norm_path = os.path.normpath(target_path)
    if os.path.isfile(norm_path):
        return norm_path

    with _driver_download_lock:
        if os.path.isfile(norm_path):
            return norm_path

        os.makedirs(os.path.dirname(norm_path), exist_ok=True)
        download_urls = [
            f"https://storage.googleapis.com/chrome-for-testing-public/{full_version}/win64/chromedriver-win64.zip"
        ]
        tmp_path = f"{norm_path}.tmp.{os.getpid()}"

        def _try_fetch(url: str) -> bool:
            try:
                data = urllib.request.urlopen(url, timeout=45).read()
                with zipfile.ZipFile(io.BytesIO(data)) as zf:
                    with open(tmp_path, "wb") as f:
                        f.write(zf.read("chromedriver-win64/chromedriver.exe"))
                os.replace(tmp_path, norm_path)
                return True
            except Exception:
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except Exception:
                    pass
                return False

        logger.info(f"Đang tự động tải ChromeDriver {full_version} -> {norm_path}...")
        if _try_fetch(download_urls[0]):
            logger.info(f"✅ Đã tải xong ChromeDriver {full_version}: {norm_path}")
            return norm_path

        # Fallback: tìm bản gần nhất cùng major version trên Chrome-for-Testing
        major = full_version.split(".", 1)[0]
        try:
            resp = requests.get(
                "https://googlechromelabs.github.io/chrome-for-testing/known-good-versions-with-downloads.json",
                timeout=20,
            )
            if resp.status_code == 200:
                versions = resp.json().get("versions") or []
                for item in reversed(versions):
                    v = str(item.get("version") or "")
                    if not v.startswith(f"{major}."):
                        continue
                    cd_list = (item.get("downloads") or {}).get("chromedriver") or []
                    win_entry = next((x for x in cd_list if x.get("platform") == "win64" and x.get("url")), None)
                    if win_entry and _try_fetch(win_entry["url"]):
                        logger.info(f"✅ Đã tải xong ChromeDriver tương thích ({v}): {norm_path}")
                        return norm_path
        except Exception as e:
            logger.debug(f"Lỗi tra cứu Chrome-for-Testing major {major}: {e}")

        logger.error(f"Không thể tự động tải ChromeDriver cho phiên bản {full_version}")
        return ""


def _resolve_shardbrowser_driver_path(remote_address: str) -> str:
    """Tìm hoặc tự tải ChromeDriver khớp với ShardX Chromium đang chạy."""
    full_version = _detect_chromium_version_for_shard(remote_address)
    if not full_version:
        return ""
    drivers_dir = os.path.join(getattr(config, "APP_DIR", os.getcwd()), "drivers")
    target_path = os.path.join(drivers_dir, f"chromedriver_{full_version}.exe")
    return _download_chromedriver_to(full_version, target_path)


def _apply_window_rect_cdp(remote_address: str, win_rect: Dict[str, int]) -> bool:
    """
    Đặt ngay vị trí & kích thước cửa sổ Chrome qua CDP Browser WS (KHÔNG gắn Selenium / KHÔNG Runtime.enable / KHÔNG cướp focus).
    Giúp các cửa sổ vào đúng ô lưới 2x2 ngay từ lúc mở, trước cả bước Stealth Gmail Login.
    """
    if not remote_address or not win_rect:
        return False
    ws = None
    try:
        import websocket

        ver = requests.get(f"http://{remote_address}/json/version", timeout=4).json() or {}
        browser_ws = str(ver.get("webSocketDebuggerUrl") or "").strip()
        if not browser_ws:
            return False

        target_id = ""
        try:
            tabs = requests.get(f"http://{remote_address}/json/list", timeout=4).json() or []
            page = next((t for t in tabs if isinstance(t, dict) and t.get("type") == "page" and t.get("id")), None)
            if page:
                target_id = str(page["id"])
        except Exception:
            pass

        ws = websocket.create_connection(browser_ws, timeout=5)
        cid = 0

        def _send(method: str, params: dict) -> dict:
            nonlocal cid
            cid += 1
            ws.send(json.dumps({"id": cid, "method": method, "params": params}))
            while True:
                msg = json.loads(ws.recv())
                if msg.get("id") == cid:
                    return msg.get("result") or {}

        win_info = _send("Browser.getWindowForTarget", {"targetId": target_id} if target_id else {})
        win_id = win_info.get("windowId")
        if win_id is None:
            return False

        x = int(win_rect["x"])
        y = int(win_rect["y"])
        w = int(win_rect["width"])
        h = int(win_rect["height"])
        cur_state = (win_info.get("bounds") or {}).get("windowState", "normal")
        if cur_state != "normal":
            _send("Browser.setWindowBounds", {"windowId": win_id, "bounds": {"windowState": "normal"}})
        _send(
            "Browser.setWindowBounds",
            {
                "windowId": win_id,
                "bounds": {
                    "left": x,
                    "top": y,
                    "width": w,
                    "height": h,
                    "windowState": "normal",
                },
            },
        )
        slot = win_rect.get("slot", "?")
        logger.info(f"Đã sắp xếp cửa sổ ngay khi mở (slot {slot}: x={x}, y={y}, {w}x{h})")
        return True
    except Exception as exc:
        logger.debug(f"Không thể setWindowBounds qua CDP browser WS: {exc}")
        return False
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass


def _start_aptmbrowser_profile(
    profile_id: str,
    win_rect: Optional[Dict[str, int]] = None,
    start_url: Optional[str] = None,
    skip_proxy: bool = False,
) -> Dict:
    """Khởi động profile trên APTMBrowser (POST /api/profiles/:id/start?cdp=true[&skipProxy=true])."""
    global _aptm_native_skip_proxy_supported
    if not is_aptmbrowser_api_ready(timeout=2.0):
        if not ensure_aptmbrowser_running():
            raise ProfileStartError("APTMBrowser chưa sẵn sàng và không thể tự động khởi động.")

    try:
        encoded_id = urllib.parse.quote(str(profile_id), safe="")
        effective_start_url = (start_url or "").strip() or "about:blank"
        payload = {"cdp": True, "startUrl": effective_start_url}
        if win_rect:
            payload["windowBounds"] = {
                "x": int(win_rect["x"]),
                "y": int(win_rect["y"]),
                "width": int(win_rect["width"]),
                "height": int(win_rect["height"]),
            }
        start_endpoint = f"/api/profiles/{encoded_id}/start?cdp=true"
        if skip_proxy:
            payload["skipProxy"] = True
            start_endpoint = f"/api/profiles/{encoded_id}/start?cdp=true&skipProxy=true"

        def _prep_before_launch() -> None:
            _prepare_clean_profile_tabs(profile_id, provider="aptmbrowser")
            if win_rect:
                _patch_profile_window_placement(profile_id, win_rect, provider="aptmbrowser")

        def _launch_with_temp_clear_proxy() -> dict:
            """
            Dự phòng khi tiến trình APTMBrowser đang chạy chưa được khởi động lại để nhận cờ skipProxy:
            tạm tháo proxyId ngay trước khi mở Chrome rồi khôi phục lại proxyId ngay lập tức sau khi mở.
            """
            orig_proxy_id = None
            try:
                prof = _shard_get(f"/api/profiles/{encoded_id}", timeout=10)
                if isinstance(prof, dict):
                    orig_proxy_id = prof.get("proxyId") or None
            except Exception as exc:
                logger.warning(f"Không đọc được proxyId hiện tại của profile {profile_id}: {exc}")

            if orig_proxy_id:
                _shard_patch(f"/api/profiles/{encoded_id}", payload={"proxyId": None}, timeout=15)
            try:
                with _start_profile_lock:
                    _prep_before_launch()
                    time.sleep(0.2)
                return _shard_post(start_endpoint, payload=payload, timeout=60)
            finally:
                if orig_proxy_id:
                    try:
                        _shard_patch(f"/api/profiles/{encoded_id}", payload={"proxyId": orig_proxy_id}, timeout=15)
                    except Exception as restore_exc:
                        logger.error(
                            f"⚠️ Không khôi phục được proxyId='{orig_proxy_id}' cho profile {profile_id}: {restore_exc}"
                        )

        if skip_proxy and _aptm_native_skip_proxy_supported is False:
            data = _launch_with_temp_clear_proxy()
        else:
            # Chỉ giữ lock ngắn 0.2s để giãn nhịp gửi lệnh, KHÔNG giữ lock suốt 3-7s chờ Chrome khởi động
            # (APTMBrowser quản lý trạng thái starting và --remote-debugging-port=0 độc lập theo từng profile).
            with _start_profile_lock:
                _prep_before_launch()
                time.sleep(0.2)

            data = _shard_post(start_endpoint, payload=payload, timeout=60)

            if skip_proxy:
                if isinstance(data, dict) and data.get("skipProxy") is True:
                    _aptm_native_skip_proxy_supported = True
                elif isinstance(data, dict) and not data.get("alreadyRunning"):
                    # APTMBrowser đang chạy phiên bản server cũ (chưa restart sau cập nhật skipProxy)
                    # -> kiểm tra xem profile có đang gắn proxy không; nếu có thì dừng & mở lại bằng fallback an toàn
                    _aptm_native_skip_proxy_supported = False
                    try:
                        prof_check = _shard_get(f"/api/profiles/{encoded_id}", timeout=10)
                        has_bound_proxy = bool(isinstance(prof_check, dict) and prof_check.get("proxyId"))
                    except Exception:
                        has_bound_proxy = False
                    if has_bound_proxy:
                        logger.info(
                            f"Profile {profile_id}: APTMBrowser đang chạy chưa bật cờ skipProxy native -> "
                            f"khởi động lại tạm không proxy (giữ nguyên proxy gốc trong cấu hình profile)..."
                        )
                        try:
                            _shard_post(f"/api/profiles/{encoded_id}/stop", timeout=15)
                        except Exception:
                            pass
                        time.sleep(1.5)
                        data = _launch_with_temp_clear_proxy()

        remote_address = _extract_cdp_address_from_shard_response(data)

        # Nếu profile đã mở sẵn trước đó bằng UI (không có ?cdp=true) -> đóng và mở lại với CDP
        if not remote_address and data.get("alreadyRunning"):
            logger.warning(
                f"Profile APTMBrowser {profile_id} đang mở không có CDP -> đóng và khởi động lại với CDP..."
            )
            try:
                _shard_post(f"/api/profiles/{encoded_id}/stop", timeout=15)
            except Exception:
                pass
            time.sleep(1.5)
            if skip_proxy and _aptm_native_skip_proxy_supported is False:
                data = _launch_with_temp_clear_proxy()
            else:
                _prep_before_launch()
                data = _shard_post(start_endpoint, payload=payload, timeout=60)
            remote_address = _extract_cdp_address_from_shard_response(data)

        if not remote_address:
            raise ProfileStartError(f"APTMBrowser không trả về cdpUrl/cdpPort cho profile {profile_id}: {data}")

        _active_profile_providers[str(profile_id)] = "aptmbrowser"
        driver_path = _resolve_shardbrowser_driver_path(remote_address)

        # Đảm bảo cửa sổ nằm đúng ô lưới 2x2 ngay từ giây đầu (kể cả khi chạy Stealth Gmail trước Selenium)
        if win_rect:
            if not _apply_window_rect_cdp(remote_address, win_rect):
                move_process_window_to_rect(
                    data.get("pid"), win_rect, timeout=3.0, bring_to_front=False
                )

        proxy_mode_tag = " [KHÔNG FAKE PROXY]" if skip_proxy else ""
        logger.info(f"APTMBrowser profile started{proxy_mode_tag}. Debug address: {remote_address}")
        result = {
            "remote_debugging_address": remote_address,
            "driver_path": driver_path,
            "profile_id": profile_id,
            "provider": "aptmbrowser",
            "is_patched_engine": bool(data.get("isPatchedEngine", True)),
            "start_url": effective_start_url,
            "browser_pid": data.get("pid"),
            "skip_proxy": bool(skip_proxy),
        }
        if win_rect:
            result["window_rect"] = win_rect
        return result
    except requests.RequestException as e:
        raise ProfileStartError(f"Lỗi khởi động profile APTMBrowser {profile_id}: {e}")


def start_profile_headless_cdp(profile_id: str, start_url: str = "about:blank") -> Dict:
    """
    Khởi động profile APTMBrowser ở chế độ --headless=new + CDP thuần (không tải/khởi tạo ChromeDriver).
    Dùng cho chế độ Check Captcha trắng nhanh.
    """
    if not is_aptmbrowser_api_ready(timeout=2.0):
        if not ensure_aptmbrowser_running():
            raise ProfileStartError("APTMBrowser chưa sẵn sàng và không thể tự động khởi động.")

    try:
        encoded_id = urllib.parse.quote(str(profile_id), safe="")
        payload = {"cdp": True, "headless": True}
        if start_url:
            payload["startUrl"] = start_url

        # Chỉ giữ lock rất ngắn (0.2s) để giãn nhịp gửi lệnh; không giữ lock suốt 7s chờ launch
        # vì APTMBrowser quản lý `starting` và `--remote-debugging-port=0` độc lập theo từng profile.
        with _start_profile_lock:
            time.sleep(0.2)

        data = _shard_post(
            f"/api/profiles/{encoded_id}/start?cdp=true&headless=true",
            payload=payload,
            timeout=60,
        )
        remote_address = _extract_cdp_address_from_shard_response(data)

        if not remote_address and data.get("alreadyRunning"):
            logger.warning(
                f"Profile APTMBrowser {profile_id} đang mở không có CDP -> đóng và mở lại headless CDP..."
            )
            try:
                _shard_post(f"/api/profiles/{encoded_id}/stop", timeout=15)
            except Exception:
                pass
            time.sleep(1.5)
            data = _shard_post(
                f"/api/profiles/{encoded_id}/start?cdp=true&headless=true",
                payload=payload,
                timeout=60,
            )
            remote_address = _extract_cdp_address_from_shard_response(data)

        if not remote_address:
            raise ProfileStartError(f"APTMBrowser headless không trả về cdpUrl cho profile {profile_id}: {data}")

        _active_profile_providers[str(profile_id)] = "aptmbrowser"
        logger.info(f"APTMBrowser profile {profile_id} started [headless CDP]. Debug address: {remote_address}")
        return {
            "remote_debugging_address": remote_address,
            "cdp_url": data.get("cdpUrl", ""),
            "profile_id": profile_id,
            "provider": "aptmbrowser",
            "headless": True,
            "is_patched_engine": bool(data.get("isPatchedEngine", True)),
        }
    except requests.RequestException as e:
        raise ProfileStartError(f"Lỗi khởi động APTMBrowser headless {profile_id}: {e}")


@retry(max_retries=2, delay=3.0, exceptions=(ProfileStartError,))
def start_profile(
    profile_id: str,
    window_slot: Optional[int] = None,
    total_windows: Optional[int] = None,
    start_url: Optional[str] = None,
    skip_proxy: bool = False,
) -> Dict:
    """
    Khởi động profile trên nguồn trình duyệt đang chọn (APTMBrowser hoặc GemLogin).

    Args:
        profile_id: ID profile.
        window_slot: Vị trí góc 1/4 màn hình hoặc ô lưới.
        start_url: URL khởi đầu cho tab duy nhất (mặc định 'about:blank' để không khôi phục tab cũ).
        skip_proxy: True để mở trình duyệt KHÔNG fake proxy (chạy IP trực tiếp của máy).

    Returns:
        Dict chứa remote_debugging_address, driver_path, provider và window_rect (nếu có).
    """
    if window_slot is None:
        win_rect = None
    elif total_windows is not None and int(total_windows) > 4:
        win_rect = get_grid_window_rect(int(window_slot), int(total_windows), scope="all")
    else:
        win_rect = get_grid_window_rect(int(window_slot), int(total_windows or 4), scope="secondary")
        if win_rect and win_rect.get("width", 0) < 400:
            win_rect = get_quadrant_window_rect(window_slot)
    slot_info = (
        f" [slot {win_rect['slot']}: {win_rect['width']}x{win_rect['height']} @({win_rect['x']},{win_rect['y']})]"
        if win_rect
        else ""
    )
    provider = get_browser_provider()
    proxy_note = " [KHÔNG FAKE PROXY]" if skip_proxy else ""
    logger.info(f"Đang khởi động profile ID: {profile_id} [{provider}]{proxy_note}{slot_info}")

    if provider == "aptmbrowser":
        return _start_aptmbrowser_profile(
            profile_id,
            win_rect=win_rect,
            start_url=start_url,
            skip_proxy=skip_proxy,
        )

    try:
        with _start_profile_lock:
            _disable_save_password_popup(profile_id)
            _prepare_clean_profile_tabs(profile_id, provider="gemlogin")
            _cleanup_gemcaptcha_extension()
            # Truyền đơn lẻ 1 flag không chứa khoảng trắng vì Gemlogin bỏ qua addination_args nếu có khoảng trắng;
            # Khi skip_proxy=True truyền --no-proxy-server để Chromium bỏ qua proxy của profile và đi trực tiếp.
            extra_args = "--no-proxy-server" if skip_proxy else "--disable-extensions"
            query_parts = [f"addination_args={urllib.parse.quote(extra_args)}"]
            if win_rect:
                query_parts.append(f"win_pos={win_rect['x']},{win_rect['y']}")
                query_parts.append(f"win_size={win_rect['width']},{win_rect['height']}")
            res = _api_get(
                f"/api/profiles/start/{profile_id}?{'&'.join(query_parts)}",
                timeout=30,
            )
            time.sleep(1.5)

        if not res.get("success"):
            raise ProfileStartError(f"API trả lỗi: {res.get('message', 'Unknown')}")

        data = res.get("data", {})
        remote_address = data.get("remote_debugging_address", "")
        driver_path = data.get("driver_path", "")

        if not remote_address:
            raise ProfileStartError(f"Không nhận được remote_debugging_address: {res}")

        _active_profile_providers[str(profile_id)] = "gemlogin"
        logger.info(f"Profile started{proxy_note}. Debug address: {remote_address}")
        result = {
            "remote_debugging_address": remote_address,
            "driver_path": driver_path,
            "profile_id": profile_id,
            "provider": "gemlogin",
            "start_url": (start_url or "").strip() or "about:blank",
            "skip_proxy": bool(skip_proxy),
        }
        if win_rect:
            result["window_rect"] = win_rect
        return result

    except requests.RequestException as e:
        raise ProfileStartError(f"Lỗi khởi động profile {profile_id}: {e}")


def stop_profile(profile_id: str) -> bool:
    """
    Đóng profile trên đúng nguồn trình duyệt đã mở (APTMBrowser hoặc GemLogin).
    """
    provider = _active_profile_providers.pop(str(profile_id), None) or get_browser_provider()
    if provider in ("aptmbrowser", "shardbrowser"):
        try:
            encoded_id = urllib.parse.quote(str(profile_id), safe="")
            res = _shard_post(f"/api/profiles/{encoded_id}/stop", timeout=15)
            if isinstance(res, dict) and (res.get("stopped") or res.get("reason") == "not_running"):
                logger.info(f"APTMBrowser profile {profile_id} đã đóng")
                return True
            logger.warning(f"APTMBrowser API đóng profile phản hồi: {res}")
            return False
        except Exception as e:
            logger.warning(f"Lỗi đóng APTMBrowser profile {profile_id}: {e}")
            return False

    try:
        res = _api_get(f"/api/profiles/close/{profile_id}", timeout=10)
        if res.get("success"):
            logger.info(f"Profile {profile_id} đã đóng")
            return True
        else:
            logger.warning(f"API đóng profile trả lỗi: {res.get('message')}")
            return False
    except Exception as e:
        logger.warning(f"Lỗi đóng profile {profile_id}: {e}")
        return False


def is_process_alive(pid: Optional[int]) -> bool:
    """Kiểm tra tiến trình trình duyệt theo PID có còn đang chạy không (Windows & POSIX)."""
    try:
        pid_int = int(pid or 0)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    if os.name == "nt":
        SYNCHRONIZE = 0x00100000
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return kernel32.WaitForSingleObject(handle, 0) != 0
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid_int, 0)
        return True
    except OSError:
        return False


def wait_profile_closed(profile_id: str, pid: Optional[int] = None, timeout: float = 8.0) -> None:
    """Chờ tiến trình trình duyệt tắt hẳn + đệm 1.0s để Chrome ghi sạch cookie xuống đĩa."""
    deadline = time.time() + max(1.0, float(timeout))
    if pid:
        while time.time() < deadline and is_process_alive(pid):
            time.sleep(0.25)
    # Đệm thêm 1.0s cho hook sau khi tắt của APTMBrowser (650ms) và flush SQLite Cookies
    time.sleep(1.0)


def _patch_profile_window_placement(
    profile_id: str,
    win_rect: Dict,
    provider: str = "aptmbrowser",
) -> None:
    """
    Ghi sẵn vị trí & kích thước cửa sổ (`browser.window_placement`) vào Default/Preferences
    của profile trước khi mở, giúp Chrome không khôi phục vị trí cũ ở Màn 2.
    """
    if not win_rect:
        return
    if provider in ("aptmbrowser", "shardbrowser"):
        profile_path = _get_aptmbrowser_profile_dir(profile_id)
    else:
        profile_path = _profile_paths.get(str(profile_id), "")
        if not profile_path:
            base_profiles_dir = os.getenv("GEMLOGIN_PROFILES_DIR", r"F:\gemlogin\profiles")
            default_dir = os.path.join(base_profiles_dir, str(profile_id))
            if os.path.isdir(default_dir):
                profile_path = default_dir

    if not profile_path:
        return

    pref_file = os.path.join(os.path.normpath(profile_path), "Default", "Preferences")
    if not os.path.isfile(pref_file):
        return

    try:
        with open(pref_file, "r", encoding="utf-8") as f:
            prefs = json.load(f)
        if not isinstance(prefs, dict):
            return

        bx = int(win_rect["x"])
        by = int(win_rect["y"])
        bw = int(win_rect["width"])
        bh = int(win_rect["height"])

        browser_cfg = prefs.setdefault("browser", {})
        if not isinstance(browser_cfg, dict):
            browser_cfg = {}
            prefs["browser"] = browser_cfg

        wp = browser_cfg.get("window_placement")
        wp = dict(wp) if isinstance(wp, dict) else {}
        wa = win_rect.get("workArea")
        if isinstance(wa, dict) and all(k in wa for k in ("x", "y", "width", "height")):
            wp["work_area_left"] = int(wa["x"])
            wp["work_area_top"] = int(wa["y"])
            wp["work_area_right"] = int(wa["x"]) + int(wa["width"])
            wp["work_area_bottom"] = int(wa["y"]) + int(wa["height"])
        wp.update({
            "left": bx,
            "top": by,
            "right": bx + bw,
            "bottom": by + bh,
            "maximized": False,
            "docked": False,
        })
        browser_cfg["window_placement"] = wp

        with open(pref_file, "w", encoding="utf-8") as f:
            json.dump(prefs, f, ensure_ascii=False)
    except Exception as exc:
        logger.debug(f"Không thể cập nhật window_placement cho profile {profile_id}: {exc}")


def move_process_window_to_rect(
    pid: Optional[int],
    win_rect: Dict,
    timeout: float = 5.0,
    bring_to_front: bool = True,
) -> bool:
    """
    Tìm cửa sổ trình duyệt thuộc tiến trình `pid` trên Windows và đặt thẳng về tọa độ `win_rect`
    (không dùng CDP/Selenium). Hoạt động ngay cả khi profile cũ từng lưu vị trí ở Màn 2 hoặc maximized.
    """
    if os.name != "nt" or not pid or not win_rect:
        return False
    try:
        target_pid = int(pid)
    except (TypeError, ValueError):
        return False
    if target_pid <= 0 or not is_process_alive(target_pid):
        return False

    try:
        from ctypes import wintypes

        u32 = ctypes.WinDLL("user32", use_last_error=True)
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        u32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
        u32.EnumWindows.restype = wintypes.BOOL
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.IsWindowVisible.restype = wintypes.BOOL
        u32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        u32.GetWindow.restype = wintypes.HWND
        u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u32.GetWindowThreadProcessId.restype = wintypes.DWORD
        u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.GetClassNameW.restype = ctypes.c_int
        u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u32.GetWindowRect.restype = wintypes.BOOL
        u32.IsZoomed.argtypes = [wintypes.HWND]
        u32.IsZoomed.restype = wintypes.BOOL
        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL
        u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindow.restype = wintypes.BOOL
        u32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        u32.SetWindowPos.restype = wintypes.BOOL
        u32.SetForegroundWindow.argtypes = [wintypes.HWND]
        u32.SetForegroundWindow.restype = wintypes.BOOL

        GW_OWNER = 4
        SW_SHOW = 5
        SW_RESTORE = 9
        SWP_NOZORDER = 0x0004
        SWP_SHOWWINDOW = 0x0040

        x = int(win_rect["x"])
        y = int(win_rect["y"])
        w = int(win_rect["width"])
        h = int(win_rect["height"])

        def _find_main_hwnd() -> Optional[int]:
            candidates = []

            def _cb(hwnd, _lparam):
                if not u32.IsWindowVisible(hwnd):
                    return True
                if u32.GetWindow(hwnd, GW_OWNER):
                    return True
                win_pid = wintypes.DWORD(0)
                u32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
                if win_pid.value != target_pid:
                    return True
                rc = wintypes.RECT()
                if not u32.GetWindowRect(hwnd, ctypes.byref(rc)):
                    return True
                rw = rc.right - rc.left
                rh = rc.bottom - rc.top
                if rw < 200 or rh < 150:
                    return True
                cls_buf = ctypes.create_unicode_buffer(128)
                u32.GetClassNameW(hwnd, cls_buf, 128)
                cls_name = cls_buf.value or ""
                is_chrome = 1 if cls_name.startswith("Chrome_WidgetWin") else 0
                candidates.append(((is_chrome, rw * rh), int(hwnd)))
                return True

            u32.EnumWindows(WNDENUMPROC(_cb), 0)
            if not candidates:
                return None
            candidates.sort(key=lambda item: item[0], reverse=True)
            return candidates[0][1]

        def _apply(hwnd: int) -> None:
            if u32.IsZoomed(hwnd) or u32.IsIconic(hwnd):
                u32.ShowWindow(hwnd, SW_RESTORE)
            flags = SWP_NOZORDER | (SWP_SHOWWINDOW if bring_to_front else 0x0010)  # 0x0010 = SWP_NOACTIVATE
            u32.SetWindowPos(hwnd, 0, x, y, w, h, flags)
            if bring_to_front:
                u32.ShowWindow(hwnd, SW_SHOW)
                try:
                    u32.SetForegroundWindow(hwnd)
                except Exception:
                    pass

        deadline = time.time() + max(0.5, float(timeout))
        found_hwnd = None
        while time.time() < deadline:
            if not is_process_alive(target_pid):
                return False
            found_hwnd = _find_main_hwnd()
            if found_hwnd:
                break
            time.sleep(0.15)

        if not found_hwnd:
            return False

        _apply(found_hwnd)

        # Kiểm tra lại sau 0.35s phòng trường hợp Chrome vừa mở xong tự áp lại window_placement cũ
        for _ in range(2):
            time.sleep(0.35)
            if not is_process_alive(target_pid):
                break
            rc = wintypes.RECT()
            if u32.GetWindowRect(found_hwnd, ctypes.byref(rc)):
                cur_w = int(rc.right) - int(rc.left)
                cur_h = int(rc.bottom) - int(rc.top)
                drifted = (
                    abs(int(rc.left) - x) > 30
                    or abs(int(rc.top) - y) > 30
                    or abs(cur_w - w) > 50
                    or abs(cur_h - h) > 50
                    or bool(u32.IsZoomed(found_hwnd))
                )
                if drifted:
                    _apply(found_hwnd)
                else:
                    break

        logger.info(
            f"👤 Đã đặt cửa sổ đăng nhập thủ công lên Màn hình 1: {w}x{h} @({x},{y})"
        )
        return True
    except Exception as exc:
        logger.debug(f"Không thể di chuyển cửa sổ PID {pid} về Màn hình 1: {exc}")
        return False


def start_profile_manual(
    profile_id: str,
    start_url: Optional[str] = None,
    skip_proxy: bool = False,
) -> Dict:
    """
    Mở profile ở CHẾ ĐỘ THƯỜNG (KHÔNG gắn CDP / KHÔNG Selenium / KHÔNG --shardx-automation),
    giống hệt thao tác bấm mở tay trên giao diện APTMBrowser để người dùng tự đăng nhập Gmail.
    Cửa sổ trình duyệt LUÔN được đặt trên Màn hình 1 (màn hình chính).
    """
    global _aptm_native_skip_proxy_supported
    provider = get_browser_provider()
    effective_start_url = (start_url or "").strip() or "https://accounts.google.com/ServiceLogin?service=mail&passive=true&continue=https%3A%2F%2Fmail.google.com%2Fmail%2Fu%2F0%2F"
    proxy_note = " [KHÔNG FAKE PROXY]" if skip_proxy else ""

    manual_rect: Optional[Dict] = None
    try:
        from utils.screens import manual_login_monitor1_layout
        manual_rect = manual_login_monitor1_layout().get("browser")
    except Exception:
        left, top, work_w, work_h = get_screen_work_area()
        manual_rect = {
            "x": int(left + 540 if work_w >= 1500 else left + 20),
            "y": int(top + 20),
            "width": int(max(900, work_w - 556) if work_w >= 1500 else max(640, work_w - 40)),
            "height": int(max(640, work_h - 40)),
            "workArea": {"x": int(left), "y": int(top), "width": int(work_w), "height": int(work_h)},
        }

    rect_note = (
        f" [Màn 1: {manual_rect['width']}x{manual_rect['height']} @({manual_rect['x']},{manual_rect['y']})]"
        if manual_rect
        else ""
    )
    logger.info(f"👤 Mở profile chế độ THỦ CÔNG (không CDP): {profile_id} [{provider}]{proxy_note}{rect_note}")

    if manual_rect:
        _patch_profile_window_placement(profile_id, manual_rect, provider=provider)

    if provider == "aptmbrowser":
        if not is_aptmbrowser_api_ready(timeout=2.0):
            if not ensure_aptmbrowser_running():
                raise ProfileStartError("APTMBrowser chưa sẵn sàng và không thể tự động khởi động.")
        encoded_id = urllib.parse.quote(str(profile_id), safe="")
        payload = {"cdp": False, "startUrl": effective_start_url, "skipProxy": bool(skip_proxy)}
        if manual_rect:
            payload["windowBounds"] = manual_rect
        endpoint = f"/api/profiles/{encoded_id}/start?skipProxy=true" if skip_proxy else f"/api/profiles/{encoded_id}/start"

        def _launch_manual_temp_clear() -> dict:
            orig_proxy_id = None
            try:
                prof = _shard_get(f"/api/profiles/{encoded_id}", timeout=10)
                if isinstance(prof, dict):
                    orig_proxy_id = prof.get("proxyId") or None
            except Exception:
                pass
            if orig_proxy_id:
                _shard_patch(f"/api/profiles/{encoded_id}", payload={"proxyId": None}, timeout=15)
            try:
                with _start_profile_lock:
                    if manual_rect:
                        _patch_profile_window_placement(profile_id, manual_rect, provider="aptmbrowser")
                    time.sleep(0.2)
                return _shard_post(endpoint, payload=payload, timeout=60)
            finally:
                if orig_proxy_id:
                    try:
                        _shard_patch(f"/api/profiles/{encoded_id}", payload={"proxyId": orig_proxy_id}, timeout=15)
                    except Exception as restore_exc:
                        logger.error(f"⚠️ Không khôi phục được proxyId='{orig_proxy_id}' cho {profile_id}: {restore_exc}")

        try:
            if skip_proxy and _aptm_native_skip_proxy_supported is False:
                data = _launch_manual_temp_clear()
            else:
                with _start_profile_lock:
                    time.sleep(0.2)
                data = _shard_post(endpoint, payload=payload, timeout=60)
                if isinstance(data, dict) and data.get("alreadyRunning"):
                    try:
                        _shard_post(f"/api/profiles/{encoded_id}/stop", timeout=15)
                    except Exception:
                        pass
                    time.sleep(1.5)
                    if manual_rect:
                        _patch_profile_window_placement(profile_id, manual_rect, provider="aptmbrowser")
                    data = _launch_manual_temp_clear() if (skip_proxy and _aptm_native_skip_proxy_supported is False) else _shard_post(endpoint, payload=payload, timeout=60)

                if skip_proxy and isinstance(data, dict):
                    if data.get("skipProxy") is True:
                        _aptm_native_skip_proxy_supported = True
                    else:
                        _aptm_native_skip_proxy_supported = False
                        try:
                            prof_check = _shard_get(f"/api/profiles/{encoded_id}", timeout=10)
                            has_bound_proxy = bool(isinstance(prof_check, dict) and prof_check.get("proxyId"))
                        except Exception:
                            has_bound_proxy = False
                        if has_bound_proxy:
                            try:
                                _shard_post(f"/api/profiles/{encoded_id}/stop", timeout=15)
                            except Exception:
                                pass
                            time.sleep(1.5)
                            data = _launch_manual_temp_clear()

            _active_profile_providers[str(profile_id)] = "aptmbrowser"
            pid = data.get("pid") if isinstance(data, dict) else None
            logger.info(f"👤 APTMBrowser đã mở profile thủ công (không CDP){proxy_note}. PID: {pid}")
            if pid and manual_rect:
                move_process_window_to_rect(pid, manual_rect, timeout=8.0)
            return {
                "profile_id": profile_id,
                "provider": "aptmbrowser",
                "browser_pid": pid,
                "start_url": effective_start_url,
                "skip_proxy": bool(skip_proxy),
                "manual": True,
                "window_rect": manual_rect,
            }
        except requests.RequestException as e:
            raise ProfileStartError(f"Lỗi mở thủ công profile APTMBrowser {profile_id}: {e}")

    # Fallback GemLogin (mở trình duyệt KHÔNG gắn Selenium/ChromeDriver)
    try:
        query_parts = []
        if skip_proxy:
            query_parts.append(f"addination_args={urllib.parse.quote('--no-proxy-server')}")
        if manual_rect:
            query_parts.append(f"win_pos={manual_rect['x']},{manual_rect['y']}")
            query_parts.append(f"win_size={manual_rect['width']},{manual_rect['height']}")
        qs = f"?{'&'.join(query_parts)}" if query_parts else ""
        res = _api_get(f"/api/profiles/start/{profile_id}{qs}", timeout=30)
        if not res.get("success"):
            raise ProfileStartError(f"API trả lỗi: {res.get('message', 'Unknown')}")
        _active_profile_providers[str(profile_id)] = "gemlogin"
        return {
            "profile_id": profile_id,
            "provider": "gemlogin",
            "browser_pid": None,
            "start_url": effective_start_url,
            "skip_proxy": bool(skip_proxy),
            "manual": True,
            "window_rect": manual_rect,
        }
    except requests.RequestException as e:
        raise ProfileStartError(f"Lỗi mở thủ công profile GemLogin {profile_id}: {e}")


def _ensure_driver_exists(driver_path: str) -> str:
    """
    Kiểm tra xem file gemlogindriver.exe của Gemlogin có tồn tại không.
    Nếu Gemlogin tải thiếu gemlogindriver.exe (ví dụ bản browser 150),
    tự động lấy đúng phiên bản từ thư mục Chrome-bin và tải chromedriver-win64 về.
    """
    if not driver_path:
        return ""
    norm_path = os.path.normpath(driver_path)
    if os.path.isfile(norm_path):
        return norm_path

    with _driver_download_lock:
        if os.path.isfile(norm_path):
            return norm_path

        chrome_bin_dir = os.path.dirname(norm_path)
        if not os.path.isdir(chrome_bin_dir):
            return ""

        # Tìm thư mục con có tên dạng phiên bản đầy đủ (VD: 150.0.7871.46)
        full_version = ""
        for item in os.listdir(chrome_bin_dir):
            if re.match(r"^\d+\.\d+\.\d+\.\d+$", item) and os.path.isdir(os.path.join(chrome_bin_dir, item)):
                full_version = item
                break

        if not full_version:
            return ""

        url = f"https://storage.googleapis.com/chrome-for-testing-public/{full_version}/win64/chromedriver-win64.zip"
        logger.info(f"Thiếu {norm_path} -> Đang tự động tải ChromeDriver {full_version}...")
        tmp_path = f"{norm_path}.tmp.{os.getpid()}"
        try:
            data = urllib.request.urlopen(url, timeout=45).read()
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                with open(tmp_path, "wb") as f:
                    f.write(zf.read("chromedriver-win64/chromedriver.exe"))
            os.replace(tmp_path, norm_path)
            logger.info(f"✅ Đã tự động tải xong: {norm_path}")
            return norm_path
        except Exception as e:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
            logger.error(f"Không thể tự động tải ChromeDriver {full_version}: {e}")
            return ""


def connect_selenium(
    profile_info: Dict,
    window_rect: Optional[Dict[str, int]] = None,
    skip_fingerprint: bool = False,
) -> webdriver.Chrome:
    """
    Kết nối Selenium tới browser profile đã mở qua debuggerAddress.

    Args:
        profile_info: Dict từ start_profile(), chứa remote_debugging_address, driver_path và window_rect (nếu có).
        window_rect: Tọa độ/kích thước cửa sổ tùy chọn ghi đè profile_info['window_rect'].
        skip_fingerprint: True để bỏ qua bước ghi đè múi giờ/ngôn ngữ (dùng cho script kiểm tra vân tay gốc).

    Returns:
        WebDriver instance đã kết nối tới browser.
    """
    remote_address = profile_info["remote_debugging_address"]
    driver_path = _ensure_driver_exists(profile_info.get("driver_path", ""))

    logger.info(f"Kết nối Selenium tới: {remote_address}")

    driver = None
    try:
        chrome_options = ChromeOptions()
        chrome_options.page_load_strategy = "eager"
        chrome_options.add_experimental_option("debuggerAddress", remote_address)

        # Dùng driver_path từ Gemlogin nếu có
        if driver_path:
            service = ChromeService(executable_path=driver_path)
            if os.name == "nt":
                service.creation_flags = 0x08000000  # CREATE_NO_WINDOW
            driver = webdriver.Chrome(service=service, options=chrome_options)
        else:
            driver = webdriver.Chrome(options=chrome_options)

        try:
            driver.command_executor._client_config.timeout = 90
        except Exception:
            pass
        driver.set_page_load_timeout(config.PAGE_LOAD_TIMEOUT)
        driver.implicitly_wait(5)
        if profile_info.get("browser_pid"):
            try:
                driver._dsh_browser_pid = int(profile_info["browser_pid"])
            except Exception:
                pass

        # Đóng toàn bộ tab cũ/tab sẵn từ phiên chạy trước, chỉ giữ đúng 1 tab sạch (hoặc tab Shopee mục tiêu)
        try:
            _reset_to_single_tab(driver, initial_url=str(profile_info.get("start_url") or ""))
        except Exception as e:
            logger.debug(f"Không thể dọn tab thừa: {e}")

        target_rect = window_rect or profile_info.get("window_rect")
        if target_rect:
            apply_browser_window_rect(driver, target_rect)

        logger.info("Kết nối Selenium thành công")

        # Đồng bộ vân tay (múi giờ/ngôn ngữ) cho khớp thị trường đang chạy (PH / MY / ID...).
        # Với APTMBrowser (ShardX patched engine), engine đã tự bơm --fingerprint-profile + geo proxy ở tầng C++,
        # nên bỏ qua ghi đè JS fingerprint để không phá vân tay gốc.
        is_shard_patched = (
            profile_info.get("provider") in ("aptmbrowser", "shardbrowser")
            and bool(profile_info.get("is_patched_engine", True))
        )
        try:
            if is_shard_patched:
                logger.info("🧬 Dùng vân tay gốc của APTMBrowser (bỏ qua ghi đè JS fingerprint)")
            elif profile_info.get("skip_proxy"):
                logger.info("🌐 Đang chạy chế độ Không fake proxy -> bỏ qua đồng bộ múi giờ/ngôn ngữ theo proxy")
            elif not skip_fingerprint and bool(getattr(config, "FINGERPRINT_ALIGN_TO_PROXY", True)):
                from utils import fingerprint as _fp
                _fp.apply(driver, region=str(profile_info.get("_region") or "PH"))
                logger.info(f"🧬 Vân tay sau khi đồng bộ: {_fp.verify(driver)}")
        except Exception as _exc:
            logger.debug(f"Không đồng bộ được vân tay: {_exc}")

        # Tăng tốc: chặn analytics/ảnh không cần (config PROFILE_BLOCK_MODE).
        try:
            if not skip_fingerprint:
                from utils import net_opt
                net_opt.apply(driver, str(getattr(config, "PROFILE_BLOCK_MODE", "off")))
        except Exception as _opt_exc:
            logger.debug(f"Không bật được chặn tài nguyên: {_opt_exc}")

        return driver

    except Exception as e:
        if driver is not None:
            try:
                if getattr(driver, "service", None) and getattr(driver.service, "process", None):
                    driver.service.process.kill()
            except Exception:
                pass
        raise ProfileStartError(f"Không thể kết nối Selenium: {e}")
