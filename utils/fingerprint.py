"""
Đồng bộ VÂN TAY trình duyệt với vị trí proxy (múi giờ & ngôn ngữ theo thị trường PH/MY/ID...).
Giữ nguyên Client Hints (`userAgentMetadata`) của Chrome và hỗ trợ `reapply(driver)` cho tab mới.
"""
import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)

GEO_DEFAULTS = {
    "PH": ("Asia/Manila", "en-PH,en;q=0.9"),
    "MY": ("Asia/Kuala_Lumpur", "en-MY,en;q=0.9,ms;q=0.8"),
    "ID": ("Asia/Jakarta", "id-ID,id;q=0.9,en;q=0.8"),
    "SG": ("Asia/Singapore", "en-SG,en;q=0.9"),
    "TH": ("Asia/Bangkok", "th-TH,th;q=0.9,en;q=0.8"),
    "VN": ("Asia/Ho_Chi_Minh", "vi-VN,vi;q=0.9,en;q=0.8"),
}

# Patch trực tiếp lên Navigator.prototype + Object.freeze(langs) để tránh dấu vết own-property trên navigator.
JS_LANG_PATCH = """
(function (wanted) {
  try {
    const langs = Object.freeze(
      String(wanted).split(',').map(function (s) { return s.split(';')[0].trim(); }).filter(Boolean)
    );
    const proto = Object.getPrototypeOf(navigator) || Navigator.prototype;
    Object.defineProperty(proto, 'language', { get: function () { return langs[0] || 'en-US'; }, configurable: true });
    Object.defineProperty(proto, 'languages', { get: function () { return langs; }, configurable: true });
  } catch (e) {}
})(%s);
"""


def geo_for_region(region: str) -> tuple:
    """'Shopee.PH' / 'Shopee MY' / 'shopee-id' -> ('Asia/Manila', 'en-PH,en;q=0.9')."""
    text = str(region or "PH").strip().upper()
    parts = [p for p in re.split(r"[\.\s\-_]+", text) if p]
    code = parts[-1] if parts else "PH"
    return GEO_DEFAULTS.get(code, GEO_DEFAULTS["PH"])


def _read_ua_and_metadata(driver) -> tuple:
    """Đọc UA hiện tại và userAgentMetadata (Client Hints) để không làm mất Sec-CH-UA."""
    try:
        data = driver.execute_script(
            """
            const uad = navigator.userAgentData;
            return {
              ua: navigator.userAgent || '',
              platform: navigator.platform || '',
              brands: uad && Array.isArray(uad.brands) ? uad.brands.map(b => ({brand: b.brand, version: b.version})) : null,
              mobile: uad ? Boolean(uad.mobile) : false,
              uadPlatform: uad ? (uad.platform || '') : ''
            };
            """
        ) or {}
        ua = str(data.get("ua") or "")
        meta = None
        if data.get("brands"):
            meta = {
                "brands": data["brands"],
                "fullVersion": "",
                "platform": data.get("uadPlatform") or "Windows",
                "platformVersion": "10.0.0",
                "architecture": "x86",
                "model": "",
                "mobile": bool(data.get("mobile", False)),
            }
        return ua, meta
    except Exception:
        return "", None


def apply(driver, timezone: Optional[str] = None, accept_language: Optional[str] = None,
          region: str = "PH") -> dict:
    """
    Bơm override múi giờ + ngôn ngữ lên tab hiện tại. Lưu tham số trên driver để gọi `reapply(driver)` cho tab mới.
    """
    default_tz, default_lang = geo_for_region(region)
    tz = timezone or default_tz
    lang = accept_language or default_lang
    try:
        driver._dsh_fingerprint = (tz, lang, region)
    except Exception:
        pass
    done = {}

    try:
        driver.execute_cdp_cmd("Emulation.setTimezoneOverride", {"timezoneId": tz})
        done["timezone"] = tz
    except Exception as exc:
        logger.debug("Không đặt được timezone: %s", exc)

    locale = lang.split(",")[0].split(";")[0].strip()
    try:
        driver.execute_cdp_cmd("Emulation.setLocaleOverride", {"locale": locale})
        done["locale"] = locale
    except Exception as exc:
        logger.debug("Không đặt được locale: %s", exc)

    current_ua, ua_meta = _read_ua_and_metadata(driver)
    if current_ua:
        try:
            params = {"userAgent": current_ua, "acceptLanguage": lang}
            if ua_meta:
                params["userAgentMetadata"] = ua_meta
            driver.execute_cdp_cmd("Network.setUserAgentOverride", params)
            done["accept_language"] = lang
        except Exception as exc:
            logger.debug("Không đặt được accept-language: %s", exc)

    source = JS_LANG_PATCH % (
        "'" + lang.replace("\\", "\\\\").replace("'", "\\'") + "'"
    )
    try:
        driver.execute_script(source)
        done["lang_now"] = True
    except Exception as exc:
        logger.debug("Không patch được navigator.language (trang hiện tại): %s", exc)

    prev_sid = getattr(driver, "_dsh_lang_script_id", None)
    if prev_sid:
        try:
            driver.execute_cdp_cmd("Page.removeScriptToEvaluateOnNewDocument", {"identifier": prev_sid})
        except Exception:
            pass
    try:
        res = driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": source}) or {}
        if res.get("identifier"):
            driver._dsh_lang_script_id = res["identifier"]
        done["lang_new_docs"] = True
    except Exception as exc:
        logger.debug("Không chèn được script ngôn ngữ: %s", exc)

    if done:
        logger.info("🧬 Đồng bộ vân tay (%s): %s", region, done)
    return done


def reapply(driver) -> dict:
    """Áp lại vân tay đã lưu trên `driver` cho tab mới mở."""
    saved = getattr(driver, "_dsh_fingerprint", None)
    if not saved:
        return {}
    tz, lang, region = saved
    return apply(driver, timezone=tz, accept_language=lang, region=region)


def verify(driver) -> dict:
    """Đọc lại giá trị thật trong trình duyệt để biết override có ăn không."""
    try:
        return driver.execute_script(
            """
            return {
              tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
              lang: navigator.language,
              langs: (navigator.languages || []).join(','),
              webdriver: navigator.webdriver,
            };
            """
        ) or {}
    except Exception:
        return {}
