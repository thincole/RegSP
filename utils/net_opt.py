"""
Tăng tốc bằng cách CHẶN tài nguyên không cần thiết qua CDP (`Network.setBlockedURLs`).

Quản lý theo nhóm luật (rule groups) trên từng `driver` để các module (`net_opt`,
`shopee_login._enable_shopee_antibot_bypass`, v.v.) KHÔNG ghi đè xóa mất danh sách của nhau.
"""
import logging
from typing import Iterable, List

logger = logging.getLogger(__name__)

# Không chặn facebook.net / connect.facebook.com vì Shopee "Continue with Facebook" cần Facebook JS SDK.
TRACKER_PATTERNS = [
    "*google-analytics.com*",
    "*googletagmanager.com*",
    "*doubleclick.net*",
    "*hotjar.com*",
    "*clarity.ms*",
    "*sentry.io*",
    "*bugsnag*",
    "*newrelic*",
    "*segment.io*",
    "*amplitude.com*",
    "*mixpanel.com*",
    "*criteo*",
    "*taboola*",
    "*outbrain*",
    "*adservice*",
    "*pagead*",
    "*adsystem*",
]

IMAGE_PATTERNS = [
    "*.png*",
    "*.jpg*",
    "*.jpeg*",
    "*.webp*",
    "*.gif*",
    "*.avif*",
    "*.svg*",
]


def _get_groups(driver) -> dict:
    groups = getattr(driver, "_dsh_blocked_groups", None)
    if not isinstance(groups, dict):
        groups = {}
        try:
            driver._dsh_blocked_groups = groups
        except Exception:
            pass
    return groups


def _sync_blocked_urls(driver) -> List[str]:
    groups = _get_groups(driver)
    merged: List[str] = []
    seen = set()
    for pats in groups.values():
        for pat in pats:
            if pat and pat not in seen:
                seen.add(pat)
                merged.append(pat)
    driver.execute_cdp_cmd("Network.enable", {})
    driver.execute_cdp_cmd("Network.setBlockedURLs", {"urls": merged})
    return merged


def set_rule_group(driver, group_name: str, patterns: Iterable[str]) -> List[str]:
    """Đặt danh sách pattern cho một nhóm luật và đồng bộ hợp nhất lên CDP."""
    groups = _get_groups(driver)
    clean = [p for p in patterns if p]
    if clean:
        groups[group_name] = clean
    else:
        groups.pop(group_name, None)
    try:
        return _sync_blocked_urls(driver)
    except Exception as exc:
        logger.debug("Không đồng bộ được rule group '%s': %s", group_name, exc)
        return []


def clear_rule_group(driver, group_name: str) -> List[str]:
    """Gỡ một nhóm luật chặn mà vẫn giữ nguyên các nhóm luật khác."""
    return set_rule_group(driver, group_name, ())


def reapply(driver) -> List[str]:
    """Áp lại toàn bộ các nhóm luật đang bật trên `driver` cho tab mới mở."""
    try:
        return _sync_blocked_urls(driver)
    except Exception as exc:
        logger.debug("Không reapply được danh sách chặn tài nguyên: %s", exc)
        return []


def apply(driver, mode: str = "off") -> list:
    """
    Bật/tắt nhóm chặn tài nguyên `net_opt` theo chế độ (`off` | `trackers` | `trackers+img`).
    Không ghi đè các nhóm luật khác (như `shopee_antibot`).
    """
    mode = (mode or "off").strip().lower()
    patterns: List[str] = []
    if mode in ("trackers", "trackers+img", "trackers_img"):
        patterns += TRACKER_PATTERNS
    if mode in ("trackers+img", "trackers_img"):
        patterns += IMAGE_PATTERNS

    try:
        merged = set_rule_group(driver, "net_opt", patterns)
        if patterns:
            logger.info("⚡ Chặn %d mẫu tài nguyên (%s, tổng %d luật)", len(patterns), mode, len(merged))
        return patterns
    except Exception as exc:
        logger.debug("Không bật được chặn tài nguyên (%s): %s", mode, exc)
        return []


def captcha_uses_img(driver) -> bool:
    """Kiểm tra widget captcha hiện tại có dùng <img draggable> không (để tránh chặn ảnh)."""
    try:
        return bool(driver.execute_script(
            "return !!document.querySelector('img[draggable=\"true\"]');"
        ))
    except Exception:
        return False


def describe(mode: str) -> str:
    mode = (mode or "off").strip().lower()
    if mode == "off":
        return "không chặn"
    if mode == "trackers":
        return "chặn analytics/tracking"
    return "chặn analytics + ảnh"
