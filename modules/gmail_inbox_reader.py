"""
Đọc OTP và link xác nhận TRỰC TIẾP trong hộp thư Gmail của chính tài khoản.

Vì sao cần: hộp thư nông trại chỉ nhận được thư nhờ chuyển tiếp (forwarding), mà tenant Google
Workspace của `2anh18.online` có thể chặn hoặc lỗi tạm thời (400) khi cài forwarding. Tool
đã đăng nhập được Gmail của từng tài khoản, nên đọc thẳng ở đó là đường không cần quyền admin và
không phụ thuộc bên thứ ba.
"""
import logging
import re
import time
import urllib.parse
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By

from utils.error_handler import BrowserClosedError, check_browser_alive, is_browser_closed_exception

logger = logging.getLogger(__name__)

try:  # tool có sẵn các helper này
    from utils.wait_helpers import safe_click, wait_for_element, zero_implicit_wait
except Exception:  # pragma: no cover
    from contextlib import contextmanager

    @contextmanager
    def zero_implicit_wait(driver, restore_seconds: float = 5.0):
        yield driver

    def safe_click(element, delay: float = 0.5):
        element.click()
        time.sleep(delay)
        return True

    def wait_for_element(driver, by, value, timeout=10, condition=None):
        start = time.time()
        while time.time() - start < timeout:
            elements = driver.find_elements(by, value)
            for element in elements:
                if element.is_displayed():
                    return element
            time.sleep(0.3)
        return None

MAIL_HOME = "https://mail.google.com/mail/u/0/"
SEARCH_URL = MAIL_HOME + "#search/{}"

# Thư nào đáng đọc
_LINK_HINTS = ("confirm", "verify", "verification", "activate", "validation", "token",
               "shopee", "google.com/vf-", "magic", "reset")
_CODE_PATTERNS = (
    r"\b(?:mã|code|otp|pin)\b\D{0,24}\b(\d{4,6})\b",
    r"(?:รหัสยืนยัน|รหัส|ยืนยันอีเมล)\D{0,40}\b(\d{6})\b",
    r"\b(\d{6})\b\D{0,12}\b(?:là mã|is your|as your)\b",
)


@dataclass
class MailResult:
    code: Optional[str] = None
    link: Optional[str] = None
    subject: str = ""
    sender: str = ""
    snippet: str = ""
    matched_query: str = ""


JS_DISMISS = r"""
(function () {
  const norm = (s) => (s || '').normalize('NFC').replace(/\s+/g, ' ').trim().toLowerCase();
  const visible = (el) => {
    if (!el) return false;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 2 && r.height > 2;
  };
  const TARGETS = ['pause mobile notifications', 'tạm dừng thông báo', 'thông báo trên thiết bị di động',
                   'chat mobile', 'notifications while you'];
  const LABELS = ['no thanks', 'no, thanks', 'không, cảm ơn', 'không cảm ơn', 'not now',
                  'để sau', 'got it', 'đã hiểu', 'dismiss', 'bỏ qua'];
  let closed = 0;

  const boxes = document.querySelectorAll('div[role="dialog"], div[role="alertdialog"], div[role="alert"]');
  for (const box of boxes) {
    const text = norm(box.innerText).slice(0, 400);
    if (!TARGETS.some(t => text.includes(t))) continue;
    for (const el of box.querySelectorAll('button, div[role="button"], span[role="button"], a')) {
      const label = norm(el.innerText || el.getAttribute('aria-label'));
      if (LABELS.includes(label) && visible(el)) { el.click(); closed++; break; }
    }
    if (!closed) {
      const x = box.querySelector('[aria-label="Close"], [data-tooltip="Close"], [role="button"][aria-label*="lose"]');
      if (x && visible(x)) { x.click(); closed++; }
    }
  }

  if (!closed) {
    for (const el of document.querySelectorAll('button, div[role="button"], span[role="button"]')) {
      const label = norm(el.innerText);
      if (LABELS.includes(label) && visible(el) && el.closest('div[role="dialog"], div[role="alertdialog"]')) {
        el.click(); closed++; break;
      }
    }
  }
  return closed;
})()
"""


def dismiss_popups(driver, attempts: int = 2) -> int:
    """Đóng các popup của Gmail (Pause mobile notifications, v.v.)."""
    closed = 0
    for _ in range(max(1, attempts)):
        try:
            from modules.gmail_login import _dismiss_gmail_popups
            _dismiss_gmail_popups(driver)
        except Exception:
            pass
        try:
            closed += int(driver.execute_script(JS_DISMISS) or 0)
        except Exception:
            pass
        time.sleep(0.3)
    if closed:
        logger.info("🧹 Đã đóng %d popup Gmail", closed)
    return closed


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _is_english_ui() -> bool:
    return True


def _extract_row_preview(row) -> Tuple[str, str]:
    """Đọc nhanh (sender, subject) trực tiếp từ hàng tr.zA trước khi click mở thư."""
    sender = ""
    subject = ""
    try:
        for sel in ("span[email]", "span.zF", "span.yP"):
            els = row.find_elements(By.CSS_SELECTOR, sel)
            for el in els:
                val = _normalise(el.get_attribute("email") or el.get_attribute("name") or el.text or "")
                if val:
                    sender = val
                    break
            if sender:
                break
    except Exception:
        pass
    try:
        for sel in ("span.bog", "span.bqe", "div.y6"):
            els = row.find_elements(By.CSS_SELECTOR, sel)
            for el in els:
                val = _normalise(el.text or "")
                if val:
                    subject = val
                    break
            if subject:
                break
    except Exception:
        pass
    return sender, subject


def _infer_sender_keywords(query: str) -> Tuple[str, ...]:
    """Suy ra từ khoá lọc người gửi từ query (VD 'from:shopee' -> ('shopee',))."""
    q = (query or "").strip().lower()
    if "shopee" in q:
        return ("shopee",)
    m = re.search(r"from:([^\s]+)", q)
    if m:
        tok = m.group(1).strip('"\'<>')
        if tok:
            return (tok,)
    return ()


def _first_message_rows(driver, limit: int = 8) -> List:
    """
    Chỉ trả về các hàng thư `tr.zA` ĐANG THỰC SỰ HIỂN THỊ trong vùng nhìn hiện tại
    (loại bỏ hàng cũ nằm trong div.ae4 bị ẩn của tab #inbox khi đang ở #search/...).
    """
    try:
        rows = driver.execute_script(
            """
            const out = [];
            const all = document.querySelectorAll('tr.zA');
            for (const r of all) {
                if (!r.offsetParent) continue;
                const rect = r.getBoundingClientRect();
                if (rect.width > 40 && rect.height > 12) {
                    out.push(r);
                }
            }
            return out;
            """
        ) or []
        return list(rows)[:limit]
    except Exception:
        try:
            rows = driver.find_elements(By.CSS_SELECTOR, "tr.zA")
            return [r for r in rows if r.is_displayed()][:limit]
        except Exception:
            return []


def _wait_message_pane_open(driver, timeout: float = 5.5) -> bool:
    """Chờ tới khi giao diện nội dung thư (h2.hP hoặc div.a3s) hiển thị thật sự."""
    deadline = time.time() + max(1.0, float(timeout))
    while time.time() < deadline:
        check_browser_alive(driver)
        try:
            ready = bool(
                driver.execute_script(
                    """
                    const hs = document.querySelectorAll('h2.hP');
                    for (const h of hs) {
                        if (h.offsetParent && (h.innerText || '').trim().length > 0) {
                            const bs = document.querySelectorAll('div.a3s');
                            for (const b of bs) {
                                if (b.offsetParent && (b.innerText || '').trim().length > 0) return true;
                            }
                        }
                    }
                    const bs = document.querySelectorAll('div.a3s');
                    for (const b of bs) {
                        if (b.offsetParent && (b.innerText || '').trim().length > 10) return true;
                    }
                    return false;
                    """
                )
            )
            if ready:
                return True
        except BrowserClosedError:
            raise
        except Exception:
            pass
        time.sleep(0.25)
    return False


def _open_mail(driver, row, delay: float = 0.6) -> bool:
    """
    Click trực tiếp vào ô tiêu đề trong hàng `tr.zA` (tránh click trúng checkbox/ngôi sao)
    và chờ tới khi khung nội dung thư (`h2.hP` / `div.a3s`) thật sự mở ra.
    """
    target = row
    try:
        with zero_implicit_wait(driver):
            for sel in ("span.bog", "span.bqe", "td.a4W", "td.xY .y6"):
                found = row.find_elements(By.CSS_SELECTOR, sel)
                for el in found:
                    if el.is_displayed():
                        target = el
                        break
                if target is not row:
                    break
    except Exception:
        target = row

    for attempt in range(2):
        try:
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", target)
        except Exception:
            pass
        clicked = False
        if attempt == 0:
            try:
                clicked = bool(safe_click(target, delay=delay))
            except WebDriverException:
                clicked = False
        if not clicked:
            try:
                driver.execute_script(
                    "arguments[0].click();",
                    target,
                )
                time.sleep(delay)
                clicked = True
            except Exception:
                clicked = False
        if clicked and _wait_message_pane_open(driver, timeout=4.5 if attempt == 0 else 3.5):
            return True
        # Lần 2 thử click thẳng vào td.a4W hoặc chính tr.zA bằng sự kiện chuột
        try:
            driver.execute_script(
                """
                const el = arguments[0];
                el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true}));
                el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true}));
                el.dispatchEvent(new MouseEvent('click', {bubbles: true}));
                """,
                target,
            )
            if _wait_message_pane_open(driver, timeout=3.0):
                return True
        except Exception:
            pass
    return False


def _read_open_message(driver, fallback_subject: str = "", fallback_sender: str = "") -> tuple:
    """Đọc thư MỚI NHẤT trong luồng đang mở: (subject, sender, body_text, links, msg_sig)."""
    subject = sender = body = msg_sig = ""
    links: List[dict] = []
    with zero_implicit_wait(driver):
        try:
            hs = [h for h in driver.find_elements(By.CSS_SELECTOR, "h2.hP") if h.is_displayed()]
            el = hs[-1] if hs else driver.find_element(By.CSS_SELECTOR, "h2.hP")
            subject = _normalise(el.text)
        except Exception:
            pass
        if not subject:
            subject = _normalise(fallback_subject)
        try:
            gds = [g for g in driver.find_elements(By.CSS_SELECTOR, "span.gD") if g.is_displayed()]
            el = gds[-1] if gds else driver.find_element(By.CSS_SELECTOR, "span.gD")
            sender = _normalise(el.get_attribute("email") or el.text)
        except Exception:
            pass
        if not sender:
            sender = _normalise(fallback_sender)
        try:
            bodies = [b for b in driver.find_elements(By.CSS_SELECTOR, "div.a3s") if b.is_displayed()]
            body_el = bodies[-1] if bodies else driver.find_element(By.CSS_SELECTOR, "div.a3s")
            body = _normalise(body_el.text)
            msg_container = None
            try:
                msg_container = body_el.find_element(By.XPATH, "./ancestor::*[@data-legacy-message-id or @data-message-id][1]")
            except Exception:
                pass
            if msg_container is not None:
                msg_sig = (
                    msg_container.get_attribute("data-legacy-message-id")
                    or msg_container.get_attribute("data-message-id")
                    or ""
                ).strip()
            for anchor in body_el.find_elements(By.CSS_SELECTOR, "a[href]"):
                href = anchor.get_attribute("href") or ""
                if not href.startswith("http"):
                    continue
                try:
                    text = _normalise(anchor.text or "")
                except Exception:
                    text = ""
                links.append({"href": href, "text": text})
        except Exception:
            pass
    if not msg_sig:
        msg_sig = f"{subject}|{sender}|{body[:120]}"
    return subject, sender, body, links, msg_sig


_CONFIRM_TEXT = ("here", "click here", "confirm", "verify", "xác nhận", "tại đây",
                 "bấm vào đây", "klik", "sini", "konfirmasi",
                 "ที่นี่", "คลิกที่นี่", "ยืนยัน", "กดที่นี่")
_BAD_HREF = ("unsubscribe", "privacy", "terms", "help.shopee", "universal-link",
             "play.google.com", "apps.apple.com", "app.appsflyer", "careers.shopee",
             "facebook.com", "instagram.com", "twitter.com", "tiktok.com", "youtube.com",
             "tracking.newsletter", "/open/", "/tracking/click", "list-manage")
_GOOD_HREF = ("dlink", "verify/email-link", "email-link", "/verify", "confirm", "token",
              "shp.ee", "shope.ee")


def _score_link(item, extra_hints: Sequence[str] = ()) -> int:
    """Chấm điểm một link; càng cao càng giống link xác nhận thật."""
    if isinstance(item, dict):
        href, text = item.get("href", ""), (item.get("text") or "").lower()
    else:
        href, text = str(item), ""
    low = href.lower()
    if not low.startswith("http"):
        return -99
    score = 0
    score += sum(3 for hint in _GOOD_HREF if hint in low)
    score += sum(2 for hint in _CONFIRM_TEXT if hint in text)
    if extra_hints:
        score += sum(2 for hint in extra_hints if str(hint).strip().lower() in low or str(hint).strip().lower() in text)
    score -= sum(4 for bad in _BAD_HREF if bad in low)
    if "shopee" in low or "shp.ee" in low:
        score += 1
    return score


def _pick_link(links: Sequence, extra_hints: Sequence[str] = ()) -> Optional[str]:
    """
    Chọn link xác nhận: ưu tiên href dạng `dlink`/`verify/email-link`/`token` và anchor
    có chữ "here"/"confirm"; loại link unsubscribe/privacy/tracking/logo app.
    """
    if not links:
        return None
    ranked = []
    for item in links:
        score = _score_link(item, extra_hints=extra_hints)
        href = item.get("href") if isinstance(item, dict) else str(item)
        ranked.append((score, href))
    ranked.sort(key=lambda pair: -pair[0])
    logger.info("🔗 Link ứng viên: " + " | ".join(f"{s}:{h[:70]}" for s, h in ranked[:4]))
    # Yêu cầu score >= 2 để tránh chọn nhầm link chỉ chứa chữ "shopee" (+1) như logo/trang chủ
    if ranked and ranked[0][0] >= 2:
        return ranked[0][1]
    return None


def _join_split_digits(text: str) -> str:
    """
    Ghép mã bị tách rời thành từng ô một (VD '5 8 3 4 8 2' -> '583482').
    """
    working = text or ""
    pattern = re.compile(r"(?<!\d)(\d(?:[ \t]{1,2}\d){5,7})(?!\d)")
    for match in pattern.finditer(working):
        digits = re.sub(r"\D", "", match.group(1))
        if 4 <= len(digits) <= 8:
            return digits
    return ""


def _pick_code(text: str) -> Optional[str]:
    low = (text or "").lower()
    for pattern in _CODE_PATTERNS:
        for match in re.finditer(pattern, low):
            value = match.group(1)
            if len(value) >= 4:
                return value
    joined = _join_split_digits(text or "")
    if joined:
        logger.info("🔢 Mã OTP bị tách rời trong thư -> ghép lại thành %s", joined)
        return joined
    for match in re.finditer(r"(?<!#)\b(\d{6})\b", low):
        return match.group(1)
    return None


def _click_gmail_refresh(driver) -> bool:
    """Bấm nút Refresh trên thanh công cụ Gmail để kéo thư mới mà không cần reload cả trang."""
    try:
        return bool(
            driver.execute_script(
                """
                const sels = [
                    'div[role="button"][aria-label="Refresh"]',
                    'div[role="button"][data-tooltip="Refresh"]',
                    'div[role="button"][aria-label="Làm mới"]',
                    'div[role="button"][data-tooltip="Làm mới"]'
                ];
                for (const s of sels) {
                    const el = document.querySelector(s);
                    if (el && el.offsetParent) { el.click(); return true; }
                }
                return false;
                """
            )
        )
    except Exception:
        return False


def _wait_list_ready(driver, timeout: float = 8.0) -> bool:
    """Chờ danh sách thư hiển thị (`tr.zA`) hoặc thông báo không có kết quả."""
    deadline = time.time() + max(1.5, float(timeout))
    while time.time() < deadline:
        check_browser_alive(driver)
        if _first_message_rows(driver, limit=1):
            return True
        try:
            empty = bool(
                driver.execute_script(
                    """
                    const m = document.querySelector('div[role="main"]');
                    if (!m) return false;
                    const t = (m.innerText || '').toLowerCase();
                    return t.includes('no messages matched your search')
                        || t.includes('không có thư nào khớp')
                        || t.includes('no conversations')
                        || t.includes('your primary tab is empty');
                    """
                )
            )
            if empty:
                return False
        except Exception:
            pass
        time.sleep(0.35)
    return bool(_first_message_rows(driver, limit=1))


def _search(driver, query: str, refresh: bool = True) -> bool:
    q = (query or "").strip()
    try:
        if not q or q.lower() in ("in:inbox", "#inbox", "inbox"):
            cur = (driver.current_url or "").lower()
            if "mail.google.com/mail" in cur and "#inbox" in cur:
                if refresh:
                    _click_gmail_refresh(driver)
                    time.sleep(1.2)
            else:
                driver.get(MAIL_HOME + "#inbox")
                time.sleep(1.8 if refresh else 1.0)
            return _wait_list_ready(driver, timeout=8.0)

        url = SEARCH_URL.format(urllib.parse.quote(q))
        driver.get(url)
        time.sleep(1.8 if refresh else 1.0)
        return _wait_list_ready(driver, timeout=8.0)
    except BrowserClosedError:
        raise
    except Exception as exc:
        if is_browser_closed_exception(exc):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {exc}") from exc
        logger.debug("Không mở được search Gmail '%s': %s", query, exc)
        return False


def subject_matches(subject: str, keywords: Sequence[str]) -> bool:
    """Tiêu đề có chứa một trong các từ khoá (không phân biệt hoa thường)?"""
    if not keywords:
        return True
    low = (subject or "").lower()
    return any(str(k).strip().lower() in low for k in keywords if str(k).strip())


def _return_to_list(driver, query: str) -> None:
    """Quay lại danh sách thư sau khi đọc 1 thư chưa khớp."""
    try:
        clicked_back = bool(
            driver.execute_script(
                """
                const sels = [
                    'div[role="button"][aria-label^="Back to"]',
                    'div[role="button"][data-tooltip^="Back to"]',
                    'div[role="button"][aria-label^="Quay lại"]',
                    'div[role="button"][data-tooltip^="Quay lại"]'
                ];
                for (const s of sels) {
                    const el = document.querySelector(s);
                    if (el && el.offsetParent) { el.click(); return true; }
                }
                return false;
                """
            )
        )
        if not clicked_back:
            driver.back()
        time.sleep(0.8)
        if not _first_message_rows(driver, limit=1):
            _search(driver, query, refresh=False)
    except Exception:
        pass


def read_latest(
    driver,
    query: str,
    extra_link_hints: Sequence[str] = (),
    open_first: int = 5,
    require_subject: Sequence[str] = (),
    allow_any_subject: bool = False,
    skip_ids: Optional[set] = None,
    want: str = "any",
    sender_keywords: Sequence[str] = (),
) -> Optional[MailResult]:
    """
    Mở `query` (hoặc `#inbox`), lọc trước theo người gửi, đọc tối đa `open_first` thư mới nhất,
    trả thư đầu tiên có dữ liệu phù hợp với `want` ('code' | 'link' | 'any').
    """
    check_browser_alive(driver)
    dismiss_popups(driver, attempts=1)
    if not _search(driver, query):
        return None

    rows = _first_message_rows(driver, open_first)
    if not rows:
        return None

    eff_sender_kw = tuple(k.strip().lower() for k in (sender_keywords or _infer_sender_keywords(query)) if str(k).strip())
    want_mode = (want or "any").strip().lower()

    # Quét danh sách hàng đang hiển thị; chọn các chỉ số phù hợp người gửi trước
    candidate_indices = []
    previews = {}
    for idx, row in enumerate(rows):
        p_sender, p_subj = _extract_row_preview(row)
        previews[idx] = (p_sender, p_subj)
        if eff_sender_kw:
            hay = f"{p_sender} {p_subj}".lower()
            if not any(k in hay for k in eff_sender_kw):
                continue
        candidate_indices.append(idx)

    if not candidate_indices:
        return None

    for index in candidate_indices:
        check_browser_alive(driver)
        rows_now = _first_message_rows(driver, open_first)
        if index >= len(rows_now):
            break
        p_sender, p_subj = _extract_row_preview(rows_now[index])
        if not _open_mail(driver, rows_now[index]):
            logger.debug("Không mở được hàng thư #%d ('%s' / '%s') -> bỏ qua hàng này", index, p_sender[:30], p_subj[:45])
            continue

        subject, sender, body, links, msg_sig = _read_open_message(
            driver, fallback_subject=p_subj, fallback_sender=p_sender
        )
        if not subject and not body:
            logger.debug("Khung thư #%d rỗng sau khi mở -> thử hàng kế tiếp", index)
            _return_to_list(driver, query)
            continue

        if skip_ids is not None and msg_sig and msg_sig in skip_ids:
            _return_to_list(driver, query)
            continue

        if require_subject and not allow_any_subject and not subject_matches(subject, require_subject):
            logger.info("⏭️ Bỏ qua thư '%s' (tiêu đề không khớp %s)", (subject or "")[:60], list(require_subject))
            _return_to_list(driver, query)
            continue

        code = _pick_code(f"{subject} {body}")
        link = _pick_link(links, extra_link_hints)

        matched = (
            bool(code) if want_mode == "code"
            else bool(link) if want_mode == "link"
            else bool(code or link)
        )
        if matched:
            if skip_ids is not None and msg_sig:
                skip_ids.add(msg_sig)
            result = MailResult(
                code=code,
                link=link,
                subject=subject,
                sender=sender,
                snippet=body[:200],
                matched_query=query,
            )
            logger.info(
                "📧 Gmail (%s): '%s' | code=%s | link=%s",
                query, subject, code, (link or "")[:80],
            )
            return result

        _return_to_list(driver, query)
    return None


def wait_for_code_and_link(
    driver,
    queries: Sequence[str] = ("in:inbox", "from:shopee", "shopee"),
    timeout: float = 120.0,
    poll: float = 6.0,
    extra_link_hints: Sequence[str] = (),
    skip_ids: Optional[set] = None,
    require_subject: Sequence[str] = (),
    subject_fallback_after: float = 30.0,
    want: str = "any",
    sender_keywords: Sequence[str] = (),
) -> Optional[MailResult]:
    """
    Chờ tới khi có thư khớp một trong `queries` và bóc được dữ liệu theo `want` ('code' | 'link' | 'any').
    """
    started = time.time()
    deadline = started + max(10.0, float(timeout))
    inferred_sender = tuple(sender_keywords) if sender_keywords else ()
    if not inferred_sender:
        for q in queries:
            inf = _infer_sender_keywords(q)
            if inf:
                inferred_sender = inf
                break

    while time.time() < deadline:
        check_browser_alive(driver)
        allow_any = bool(require_subject) and (time.time() - started) >= float(subject_fallback_after)
        if allow_any:
            logger.warning("⚠️ Không thấy thư có tiêu đề khớp %s sau %.0fs -> cho phép thư cùng người gửi bất kỳ",
                           list(require_subject), time.time() - started)
        for query in queries:
            if time.time() >= deadline:
                break
            result = read_latest(
                driver,
                query,
                extra_link_hints=extra_link_hints,
                require_subject=require_subject,
                allow_any_subject=allow_any,
                skip_ids=skip_ids,
                want=want,
                sender_keywords=inferred_sender,
            )
            if result:
                if want == "code" and result.code:
                    return result
                if want == "link" and result.link:
                    return result
                if want == "any" and (result.code or result.link):
                    return result
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        time.sleep(min(max(2.0, float(poll)), remaining))
    return None


def is_logged_in(driver, timeout: float = 6.0) -> bool:
    """Mở Gmail và cho biết trình duyệt đã đăng nhập sẵn hay chưa."""
    try:
        driver.get(MAIL_HOME + "#inbox")
        deadline = time.time() + timeout
        with zero_implicit_wait(driver):
            while time.time() < deadline:
                if "accounts.google.com" in (driver.current_url or ""):
                    return False
                if driver.find_elements(By.CSS_SELECTOR, "tr.zA") or \
                        driver.find_elements(By.CSS_SELECTOR, "div[role='main']"):
                    return True
                time.sleep(0.4)
        return "accounts.google.com" not in (driver.current_url or "")
    except BrowserClosedError:
        raise
    except Exception as exc:
        if is_browser_closed_exception(exc):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {exc}") from exc
        return False


def read_in_new_tab(
    driver,
    queries: Sequence[str] = ("in:inbox", "from:shopee", "shopee"),
    timeout: float = 30.0,
    extra_link_hints: Sequence[str] = (),
    require_subject: Sequence[str] = (),
    skip_ids: Optional[set] = None,
    want: str = "any",
    sender_keywords: Sequence[str] = (),
) -> Optional[MailResult]:
    """
    Mở Gmail trong TAB MỚI để không phá trang Shopee đang làm việc, đọc code/link, rồi đóng tab.

    Trả None nếu chưa đăng nhập Gmail hoặc không thấy thư khớp.
    """
    check_browser_alive(driver)
    try:
        main_handle = driver.current_window_handle
    except Exception as exc:
        if is_browser_closed_exception(exc):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {exc}") from exc
        return None
    new_handle = None
    try:
        driver.switch_to.new_window("tab")
        new_handle = driver.current_window_handle
        if not is_logged_in(driver, timeout=8.0):
            logger.info("📧 Gmail chưa đăng nhập trong trình duyệt này -> bỏ qua đọc trực tiếp")
            return None
        dismiss_popups(driver, attempts=2)
        return wait_for_code_and_link(
            driver,
            queries=queries,
            timeout=min(float(timeout), 90.0),
            poll=5.0,
            extra_link_hints=extra_link_hints,
            skip_ids=skip_ids,
            require_subject=require_subject,
            want=want,
            sender_keywords=sender_keywords,
        )
    except BrowserClosedError:
        raise
    except Exception as exc:
        if is_browser_closed_exception(exc):
            raise BrowserClosedError(f"Trình duyệt đã bị đóng: {exc}") from exc
        logger.debug("read_in_new_tab lỗi: %s", exc)
        return None
    finally:
        if new_handle and new_handle != main_handle:
            try:
                if new_handle in driver.window_handles and len(driver.window_handles) > 1:
                    driver.switch_to.window(new_handle)
                    driver.close()
            except Exception:
                pass
        try:
            if main_handle in driver.window_handles:
                driver.switch_to.window(main_handle)
        except Exception:
            pass


def reset_gmail_ui(driver) -> None:
    """Đưa Gmail về hộp thư chính (dùng sau khi lỡ mở thư khác)."""
    try:
        driver.get(MAIL_HOME + "#inbox")
        time.sleep(1.5)
    except Exception:
        pass
