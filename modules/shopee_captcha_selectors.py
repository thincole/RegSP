"""
Selector DOM thật của captcha Shopee.

Nguồn: đối chiếu với repo gbiz123/shopee-captcha-solver (client của SadCaptcha)
+ selector đã dùng trong shopee_login.py của mình.

Shopee có 2 biến thể slider:
  1. PUZZLE  — modal `aside[aria-modal=true]`, có ảnh nền `img[draggable=false]`,
               mảnh ghép `img[draggable=true]`, tay kéo là div 40x40 translateX(0px).
  2. CRAWL   — khối `#NEW_CAPTCHA` / `#captchaMask`, ảnh nền `.DfwepB`,
               mảnh ghép `#puzzleImgComponent`, tay kéo `#sliderContainer > div > div`.
               (biến thể mảnh ghép chạy theo quỹ đạo cong — khó, cần model)

File này chỉ chứa DỮ LIỆU selector + hàm query, không chứa logic giải.
"""
from contextlib import contextmanager
from typing import List, Optional

from selenium.webdriver.common.by import By

# --- Biến thể PUZZLE (modal) ------------------------------------------------
PUZZLE_SCOPE = "aside[aria-modal=true]"
PUZZLE_BG_SELECTORS = [
    "aside[aria-modal=true] div[aria-hidden=true] > div > div > img[draggable=false]",
    "aside[aria-modal=true] img[draggable=false]",
    "aside[aria-modal=true] img:not([draggable=true])",
]
PUZZLE_PIECE_SELECTORS = [
    "aside[aria-modal=true] div[aria-hidden=true] > div > div > img[draggable=true]",
    "aside[aria-modal=true] img[draggable=true]",
]
PUZZLE_HANDLE_SELECTORS = [
    'aside[aria-modal=true] div[style*="40px"][style*="translateX"]',
    'aside[aria-modal=true] div[style*="width: 40px"]',
    "aside[aria-modal=true] [class*='slider'] [class*='button']",
]

# --- Biến thể CANVAS (DOM Shopee hiện tại, xác nhận từ ca chạy 24/11) --------
# <canvas class="huStQl" draggable="false">  = ảnh nền
# <canvas class="d-dJ1R" draggable="true">   = mảnh ghép (nằm trong div translateX)
# <div class="_3vcFqg ... style="width: 40px; height: 40px; transform: translateX(0px)"> = tay kéo
# Class có hash đổi theo build -> bám vào thuộc tính, không bám class.
CANVAS_BG_SELECTORS = [
    'canvas[draggable="false"]',
    "canvas[width][height]:not([draggable='true'])",
]
CANVAS_PIECE_SELECTORS = [
    'canvas[draggable="true"]',
    'div[style*="translateX"] canvas',
]
CANVAS_HANDLE_SELECTORS = [
    'div[style*="translateX"][style*="40px"]',
    'div[style*="width: 40px"]',
    'div[style*="height: 40px"]',
]

# --- Biến thể CRAWL (mảnh ghép chạy quỹ đạo cong) ---------------------------
CRAWL_SCOPE_SELECTORS = ["#NEW_CAPTCHA", "#captchaMask"]
CRAWL_BG_SELECTORS = [
    ".DfwepB",
    "#puzzleContainer img",
    "#puzzleContainer",
    "#captchaMask img",
]
CRAWL_PIECE_SELECTORS = [
    "#puzzleImgComponent",
    "#puzzleContainer img[draggable=true]",
]
CRAWL_HANDLE_SELECTORS = [
    "#sliderContainer > div > div",
    "#sliderContainer div[style*='translateX']",
    "#sliderContainer div",
]

# --- Dấu hiệu "đang có captcha" -------------------------------------------
CAPTCHA_PRESENCE_SELECTORS = [
    PUZZLE_SCOPE,
    "#NEW_CAPTCHA",
    "#captchaMask",
    "#puzzleContainer",
    'canvas[draggable="true"]',
]

# Câu chữ trên trang captcha (dùng cho nhận diện mềm khi DOM đổi)
CAPTCHA_TEXT_HINTS = (
    "verify to continue",
    "slide to complete",
    "please slide",
    "verify that you are human",
)


@contextmanager
def _no_implicit_wait(driver):
    """
    Tạm tắt implicit wait khi dò selector.

    Với một số bản ChromeDriver, find_elements vẫn chờ hết implicit wait khi selector
    không khớp -> 5s/selector trượt. Dò captcha phải tức thời nên tắt rồi khôi phục.
    """
    try:
        previous = driver.timeouts.implicit_wait
    except Exception:
        previous = None
    try:
        driver.implicitly_wait(0)
        yield
    finally:
        if previous is not None:
            try:
                driver.implicitly_wait(previous)
            except Exception:
                pass


def _first_displayed(driver, selectors: List[str], scope=None):
    """Trả element hiển thị đầu tiên khớp danh sách selector (trong scope nếu có)."""
    roots = [scope] if scope is not None else [None]
    for root in roots:
        for selector in selectors:
            try:
                elements = (root or driver).find_elements(By.CSS_SELECTOR, selector)
            except Exception:
                continue
            for element in elements:
                try:
                    if element.is_displayed():
                        return element
                except Exception:
                    continue
    return None


CANVAS_PRESENCE_SELECTORS = [
    'canvas[draggable="true"]',
    'canvas[draggable="false"]',
]


def find_scope(driver):
    """Tìm khối chứa captcha (modal puzzle, khối crawl, hoặc khối canvas). Trả (scope, kind)."""
    for selector in CANVAS_PRESENCE_SELECTORS:
        try:
            elements = driver.find_elements(By.CSS_SELECTOR, selector)
        except Exception:
            continue
        for element in elements:
            try:
                if element.is_displayed():
                    return element, "canvas"
            except Exception:
                continue

    for selector in [PUZZLE_SCOPE] + CRAWL_SCOPE_SELECTORS:
        try:
            elements = driver.find_elements(By.CSS_SELECTOR, selector)
        except Exception:
            continue
        for element in elements:
            try:
                if element.is_displayed():
                    kind = "puzzle" if selector == PUZZLE_SCOPE else "crawl"
                    return element, kind
            except Exception:
                continue
    return None, ""


def find_slider_elements(driver) -> dict:
    """
    Tìm (scope, kind, nền, mảnh ghép, tay kéo) theo selector thật của Shopee.

    Trả dict: {scope, kind, bg, piece, handle} — phần tử nào không thấy thì None.
    """
    with _no_implicit_wait(driver):
        scope, kind = find_scope(driver)
        if scope is None:
            return {"scope": None, "kind": "", "bg": None, "piece": None, "handle": None}

        if kind == "canvas":
            bg = _first_displayed(driver, CANVAS_BG_SELECTORS)
            piece = _first_displayed(driver, CANVAS_PIECE_SELECTORS)
            handle = _first_displayed(driver, CANVAS_HANDLE_SELECTORS)
        elif kind == "puzzle":
            bg = _first_displayed(driver, PUZZLE_BG_SELECTORS, scope)
            piece = _first_displayed(driver, PUZZLE_PIECE_SELECTORS, scope)
            handle = _first_displayed(driver, PUZZLE_HANDLE_SELECTORS, scope)
        else:
            bg = _first_displayed(driver, CRAWL_BG_SELECTORS, scope)
            piece = _first_displayed(driver, CRAWL_PIECE_SELECTORS, scope)
            handle = _first_displayed(driver, CRAWL_HANDLE_SELECTORS, scope)

    return {"scope": scope, "kind": kind, "bg": bg, "piece": piece, "handle": handle}


def captcha_present(driver) -> bool:
    """True nếu có dấu hiệu DOM của captcha Shopee."""
    with _no_implicit_wait(driver):
        for selector in CAPTCHA_PRESENCE_SELECTORS:
            try:
                for element in driver.find_elements(By.CSS_SELECTOR, selector):
                    if element.is_displayed():
                        return True
            except Exception:
                continue
    return False
