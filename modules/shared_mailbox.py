"""
Đọc hộp thư DÙNG CHUNG (vd `admin@nguyenmaucole.io.vn`) — nơi Workspace default-routing đổ bản sao
mọi thư của tên miền về một chỗ.

An toàn đa luồng & múi giờ:
  - Phân tích `received_at` từ Cloudflare D1 theo UTC (`calendar.timegm` / ISO-8601) thay vì giờ máy cục bộ.
  - Khóa `_CLAIM_LOCK` + tập `_CLAIMED_IDS` dùng chung giữa các luồng để 2 luồng không cướp cùng 1 OTP/link.
  - Khớp chủ thư theo địa chỉ đầy đủ hoặc local-part có ranh giới từ (tránh `user1` khớp `user10`).
  - Trích link từ `body_html` gốc trước khi bóc tag HTML (giữ nguyên `<a href="...">` và `shp.ee/dlink/...`).
"""
import calendar
import datetime
import html
import json
import re
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import List, Optional, Sequence, Set, Tuple

from utils.logger import get_logger

logger = get_logger()

API_BASE = "https://tempmail-backend.thincole.workers.dev/api/emails"
DEFAULT_SHARED_MAILBOXES = ("admin@nguyenmaucole.io.vn",)

_CLAIM_LOCK = threading.Lock()
_CLAIMED_IDS: Set[int] = set()
_MAILBOX_CACHE_LOCK = threading.Lock()
_MAILBOX_CACHE: dict = {}
_MAILBOX_FETCH_LOCKS: dict = {}


@dataclass
class SharedMail:
    id: int
    recipient: str
    sender: str
    subject: str
    text: str
    received_at: str
    raw: dict


def _plain(html_text: str) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html_text or "", flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _parse_utc_stamp(received_at: str) -> float:
    raw = (received_at or "").strip()
    if not raw:
        return 0.0
    try:
        iso = raw.replace("Z", "+00:00") if raw.endswith("Z") else raw
        if "T" in iso or "+" in iso[10:]:
            dt = datetime.datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return float(calendar.timegm(time.strptime(raw, fmt)))
        except Exception:
            continue
    return 0.0


def fetch_mailbox(address: str, timeout: float = 12.0, max_age: float = 2.5) -> List[SharedMail]:
    addr_key = (address or "").strip().lower()
    now = time.monotonic()
    if max_age > 0 and addr_key:
        with _MAILBOX_CACHE_LOCK:
            cached = _MAILBOX_CACHE.get(addr_key)
            if cached and (now - cached[0]) <= max_age:
                return list(cached[1])
            addr_lock = _MAILBOX_FETCH_LOCKS.setdefault(addr_key, threading.Lock())
    else:
        addr_lock = None

    def _do_fetch() -> List[SharedMail]:
        url = API_BASE + "?" + urllib.parse.urlencode({"address": address})
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", errors="ignore"))
        mails: List[SharedMail] = []
        for item in payload if isinstance(payload, list) else []:
            if not isinstance(item, dict):
                continue
            try:
                body_src = item.get("body_html") or item.get("body") or item.get("body_text") or ""
                mails.append(SharedMail(
                    id=int(item.get("id") or 0),
                    recipient=(item.get("recipient") or "").strip().lower(),
                    sender=(item.get("sender") or "").strip(),
                    subject=(item.get("subject") or "").strip(),
                    text=_plain(body_src),
                    received_at=(item.get("received_at") or "").strip(),
                    raw=item,
                ))
            except Exception:
                continue
        return mails

    if addr_lock is None:
        return _do_fetch()

    with addr_lock:
        now2 = time.monotonic()
        with _MAILBOX_CACHE_LOCK:
            cached = _MAILBOX_CACHE.get(addr_key)
            if cached and (now2 - cached[0]) <= max_age:
                return list(cached[1])
        mails = _do_fetch()
        with _MAILBOX_CACHE_LOCK:
            _MAILBOX_CACHE[addr_key] = (time.monotonic(), mails)
        return list(mails)


def snapshot_ids(mailboxes: Sequence[str] = DEFAULT_SHARED_MAILBOXES) -> Set[int]:
    """Chụp danh sách ID thư hiện có trong hộp thư chung trước khi gửi yêu cầu OTP/link."""
    ids: Set[int] = set()
    for box in mailboxes:
        try:
            for mail in fetch_mailbox(box):
                if mail.id:
                    ids.add(mail.id)
        except Exception as exc:
            logger.debug(f"Không chụp được snapshot hộp chung {box}: {exc}")
    return ids


def _join_split_digits(text: str) -> str:
    for m in re.finditer(r"(?<!\d)(\d(?:[ \t]{1,2}\d){5})(?!\d)", text or ""):
        joined = re.sub(r"\D", "", m.group(1))
        if len(joined) == 6:
            return joined
    return ""


def _extract_code(text: str) -> str:
    """Mã OTP 6 chữ số: ưu tiên đứng cạnh từ khoá có ranh giới từ, sau đó tách rời, cuối cùng 6 số độc lập."""
    src = text or ""
    low = src.lower()
    for pattern in (
        r"\b(?:mã|code|otp|pin|verification\s+code|kode)\b\D{0,24}(?<!#)\b(\d{6})\b",
        r"(?:รหัสยืนยัน|รหัส|ยืนยันอีเมล)\D{0,40}(?<!#)\b(\d{6})\b",
        r"(?<!#)\b(\d{6})\b\D{0,18}\b(?:is your|as your|là mã)\b",
    ):
        match = re.search(pattern, low)
        if match:
            return match.group(1)
    joined = _join_split_digits(src)
    if joined:
        return joined
    match = re.search(r"(?<!#)\b(\d{6})\b", low)
    return match.group(1) if match else ""


def _extract_link(raw_html: str, fallback_text: str = "") -> str:
    """Trích link xác nhận từ HTML gốc (giữ href) rồi mới tới plain text."""
    sources = []
    if raw_html:
        hrefs = re.findall(r"""href=["'](https?://[^"'<>]+)["']""", raw_html, flags=re.I)
        for u in hrefs:
            sources.append(html.unescape(u))
        sources.append(html.unescape(raw_html))
    if fallback_text:
        sources.append(fallback_text)

    bad_href_hints = (
        "tracking.newsletter",
        "/tracking/click",
        "unsubscribe",
        "optout",
        "universal-link",
        "play.google.com",
        "apps.apple.com",
    )
    patterns = (
        r"https?://[^\s\"'<>]*shp\.ee/dlink/[^\s\"'<>]+",
        r"https?://[^\s\"'<>]*email_verification[^\s\"'<>]*",
        r"https?://[^\s\"'<>]*verify[^\s\"'<>]*",
        r"https?://[^\s\"'<>]*confirm[^\s\"'<>]*",
    )
    for pat in patterns:
        for src in sources:
            for match in re.finditer(pat, src, flags=re.I):
                cand = match.group(0).rstrip(".,);")
                low_cand = cand.lower()
                if any(b in low_cand for b in bad_href_hints):
                    continue
                return cand
    return ""


def _mail_matches_account(mail: SharedMail, account: str) -> bool:
    if not account:
        return False
    acc_low = account.strip().lower()
    sender_low = (mail.sender or "").strip().lower()
    local = acc_low.split("@", 1)[0].strip()
    if local and (sender_low.startswith(f"{local}+srs=") or sender_low.startswith(f"{local}+caf_=")):
        return True
    blob = f"{mail.sender} {mail.recipient} {mail.subject} {mail.text}".lower()
    if acc_low in blob:
        return True
    if len(local) >= 4:
        pat = r"(?<![a-z0-9._\-])" + re.escape(local) + r"(?![a-z0-9._\-])"
        if re.search(pat, blob):
            return True
    return False


def _select_candidates(
    mails: Sequence[SharedMail],
    account_email: str,
    seen_ids: Optional[Set[int]] = None,
    newer_than: float = 0.0,
    accept_unlabelled_single: bool = False,
) -> List[SharedMail]:
    with _CLAIM_LOCK:
        blocked = set(seen_ids or set()) | set(_CLAIMED_IDS)

    account = (account_email or "").strip().lower()
    fresh = [m for m in mails if m.id not in blocked]
    if newer_than:
        fresh = [m for m in fresh if _parse_utc_stamp(m.received_at) >= newer_than]
    if not fresh:
        return []

    labelled = [m for m in fresh if _mail_matches_account(m, account)]
    if labelled:
        labelled.sort(key=lambda m: (-_parse_utc_stamp(m.received_at), -m.id))
        return labelled

    if accept_unlabelled_single and len(fresh) == 1:
        only = fresh[0]
        if (only.subject or "").strip():
            logger.info(f"Hộp chung: chỉ có 1 thư mới chưa đọc -> nhận (subject={only.subject})")
            return [only]
    return []


def select_for_account(
    mails: Sequence[SharedMail],
    account_email: str,
    seen_ids: Optional[Set[int]] = None,
    newer_than: float = 0.0,
    accept_unlabelled_single: bool = False,
) -> Optional[SharedMail]:
    """Chọn thư mới nhất thuộc về `account_email`."""
    cands = _select_candidates(
        mails,
        account_email,
        seen_ids=seen_ids,
        newer_than=newer_than,
        accept_unlabelled_single=accept_unlabelled_single,
    )
    return cands[0] if cands else None


def fetch_for_account(
    account_email: str,
    seen_ids: Optional[Set[int]] = None,
    mailboxes: Sequence[str] = DEFAULT_SHARED_MAILBOXES,
    newer_than: float = 0.0,
    want: str = "code",
    accept_unlabelled_single: bool = False,
) -> Tuple[str, Optional[SharedMail]]:
    """
    Trả `(giá trị, SharedMail)` với `want` = "code" hoặc "link"; `("", None)` nếu không có.
    Duyệt lần lượt mọi ứng viên mới nhất của tài khoản cho tới khi tách được giá trị hợp lệ
    và khóa ID thư nguyên tử để luồng khác không lấy trùng.
    """
    for box in mailboxes:
        try:
            mails = fetch_mailbox(box)
        except Exception as exc:
            logger.debug(f"Hộp chung {box} lỗi: {exc}")
            continue

        candidates = _select_candidates(
            mails,
            account_email,
            seen_ids=seen_ids,
            newer_than=newer_than,
            accept_unlabelled_single=accept_unlabelled_single,
        )
        for picked in candidates:
            raw_html = (picked.raw or {}).get("body_html") or (picked.raw or {}).get("body") or ""
            if want == "link":
                value = _extract_link(raw_html, f"{picked.subject} {picked.text}")
            else:
                value = _extract_code(f"{picked.subject} {picked.text}")
            if not value:
                continue
            with _CLAIM_LOCK:
                if picked.id in _CLAIMED_IDS:
                    continue
                if picked.id:
                    _CLAIMED_IDS.add(picked.id)
                    if len(_CLAIMED_IDS) > 5000:
                        _CLAIMED_IDS.clear()
            logger.info(f"📬 Hộp chung {box}: id={picked.id} '{picked.subject}' -> {want}={value}")
            return value, picked
    return "", None
