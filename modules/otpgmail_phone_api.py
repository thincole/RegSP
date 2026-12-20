"""
Client gọi API Thuê số điện thoại (SMS OTP) của https://otpgmail.net/
Tài liệu chính thức: https://otpgmail.net/app/docs?tab=phone

Quy trình chuẩn:
  1. GET  /v1/balance                                     - Kiểm tra số dư (VND)
  2. GET  /v1/phone/services?q=shopee                     - Tìm mã dịch vụ Shopee
  3. GET  /v1/phone/services/{code}/countries?sort=price  - Kiểm tra giá & tồn kho theo mã nước ISO-2 (PH, MY, ID, VN)
  4. POST /v1/phone/orders  (header Idempotency-Key: UUID) - Thuê số điện thoại
  5. GET  /v1/phone/orders/{id}                           - Polling lấy mã OTP (khuyến nghị 5s/lần)
  6. POST /v1/phone/orders/{id}/next                      - Xin thêm mã OTP trên CÙNG số (miễn phí khi canRequestNextCode=true)
  7. POST /v1/phone/orders/{id}/cancel                    - Huỷ khi chưa có mã (hoàn 100% tiền)
  8. POST /v1/phone/orders/{id}/finish                    - Đóng đơn sau khi đã nhận mã (giải phóng slot đơn mở)
"""
from __future__ import annotations

import re
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

import config
from utils.logger import get_logger

logger = get_logger()

DEFAULT_BASE_URL = "https://otpgmail.net"

# Ánh xạ thị trường Shopee -> (ISO-2 country code, calling code)
SHOPEE_REGION_TO_COUNTRY: Dict[str, Tuple[str, str]] = {
    "Shopee.PH": ("PH", "63"),
    "Shopee MY": ("MY", "60"),
    "Shopee ID": ("ID", "62"),
    "Shopee VN": ("VN", "84"),
    "Shopee TH": ("TH", "66"),
    "PH": ("PH", "63"),
    "MY": ("MY", "60"),
    "ID": ("ID", "62"),
    "VN": ("VN", "84"),
    "TH": ("TH", "66"),
}

_SERVICE_CACHE_LOCK = threading.Lock()
_SERVICE_CODE_CACHE: Dict[str, str] = {}


class OtpGmailPhoneError(Exception):
    """Lỗi trả về từ OTPGmail Phone API."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        status_code: int = 0,
        retryable: bool = False,
        retry_after: int = 0,
        details: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.code = code or ""
        self.status_code = int(status_code or 0)
        self.retryable = bool(retryable)
        self.retry_after = int(retry_after or 0)
        self.details = details or {}


class OtpGmailInsufficientBalanceError(OtpGmailPhoneError):
    """Số dư tài khoản OTPGmail không đủ."""


class OtpGmailOutOfStockError(OtpGmailPhoneError):
    """Hết số điện thoại cho dịch vụ/quốc gia yêu cầu."""


class OtpGmailPriceChangedError(OtpGmailPhoneError):
    """Giá hiện tại cao hơn maxPriceVnd gửi lên (không trừ tiền)."""


def get_country_for_shopee_region(region_name: str) -> Tuple[str, str]:
    """Trả về (iso2, calling_code) ứng với thị trường Shopee (PH/MY/ID/VN/TH)."""
    key = (region_name or "").strip()
    if key in SHOPEE_REGION_TO_COUNTRY:
        return SHOPEE_REGION_TO_COUNTRY[key]
    low = key.lower()
    if "my" in low or "malay" in low:
        return ("MY", "60")
    if "id" in low or "indo" in low:
        return ("ID", "62")
    if "vn" in low or "viet" in low:
        return ("VN", "84")
    if "th" in low or "thai" in low:
        return ("TH", "66")
    return ("PH", "63")


def extract_otp_from_text(code_value: Any = None, sms_text: Any = None) -> Optional[str]:
    """
    Trích mã OTP từ trường `code` hoặc `smsText` trả về bởi OTPGmail.
    Ưu tiên mã 6 chữ số (chuẩn OTP Shopee), fallback 4-8 chữ số.
    """
    for raw in (code_value, sms_text):
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        if re.fullmatch(r"\d{4,8}", text):
            return text
        m6 = re.search(r"(?<!\d)(\d{6})(?!\d)", text)
        if m6:
            return m6.group(1)
        m_any = re.search(r"(?<!\d)(\d{4,8})(?!\d)", text)
        if m_any:
            return m_any.group(1)
    return None


def format_shopee_phone_variants(
    phone: str = "",
    phone_national: str = "",
    calling_code: str = "",
    region_name: str = "Shopee.PH",
) -> Dict[str, str]:
    """
    Chuẩn hoá các biến thể SĐT cho các form Shopee (signup / affiliate):
      - e164:       +639171234567
      - national:   9171234567   (không có mã nước, không có số 0 đầu — dùng cho ô có sẵn +63/+60/+62/+84)
      - local_zero: 09171234567  (có số 0 đầu — dùng cho ô nhập SĐT nội địa Shopee)
      - calling_code: 63
    """
    iso, default_cc = get_country_for_shopee_region(region_name)
    cc = re.sub(r"\D", "", str(calling_code or "")) or default_cc

    raw_e164_digits = re.sub(r"\D", "", str(phone or ""))
    raw_nat_digits = re.sub(r"\D", "", str(phone_national or ""))

    national = ""
    if raw_nat_digits:
        national = raw_nat_digits.lstrip("0")
        if cc and national.startswith(cc) and len(national) >= len(cc) + 8:
            # Phòng trường hợp provider trả phoneNational vẫn kèm callingCode
            national = national[len(cc):].lstrip("0")
    elif raw_e164_digits:
        if cc and raw_e164_digits.startswith(cc):
            national = raw_e164_digits[len(cc):].lstrip("0")
        else:
            national = raw_e164_digits.lstrip("0")

    e164 = f"+{cc}{national}" if (cc and national) else (f"+{raw_e164_digits}" if raw_e164_digits else "")
    local_zero = f"0{national}" if national else ""
    return {
        "iso": iso,
        "calling_code": cc,
        "e164": e164,
        "national": national,
        "local_zero": local_zero,
        "display": e164 or local_zero or str(phone or ""),
    }


def _normalize_order_payload(data: Dict[str, Any], region_name: str = "") -> Dict[str, Any]:
    """Chuẩn hoá object đơn thuê số trả về từ OTPGmail."""
    if not isinstance(data, dict):
        return {}
    country_obj = data.get("country") if isinstance(data.get("country"), dict) else {}
    service_obj = data.get("service") if isinstance(data.get("service"), dict) else {}
    iso = str(country_obj.get("iso") or "").strip().upper()
    calling_code = str(country_obj.get("callingCode") or "").strip()
    phone = str(data.get("phone") or "").strip()
    phone_national = str(data.get("phoneNational") or "").strip()
    variants = format_shopee_phone_variants(
        phone=phone,
        phone_national=phone_national,
        calling_code=calling_code,
        region_name=region_name or iso or "Shopee.PH",
    )
    codes_raw = data.get("codes")
    codes = [str(c).strip() for c in codes_raw if c is not None and str(c).strip()] if isinstance(codes_raw, list) else []
    return {
        "id": str(data.get("id") or "").strip(),
        "status": str(data.get("status") or "").strip().lower(),
        "service_code": str(service_obj.get("code") or "").strip(),
        "service_name": str(service_obj.get("name") or "").strip(),
        "country_iso": iso or variants["iso"],
        "country_name": str(country_obj.get("name") or "").strip(),
        "calling_code": calling_code or variants["calling_code"],
        "provider_key": str(data.get("providerKey") or "").strip(),
        "rank": str(data.get("rank") or "").strip(),
        "phone": phone or variants["e164"],
        "phone_national": variants["national"],
        "phone_local": variants["local_zero"],
        "phone_display": variants["display"],
        "code": str(data.get("code") or "").strip() or None,
        "codes": codes,
        "sms_text": str(data.get("smsText") or "").strip() or None,
        "waiting_next_code": bool(data.get("waitingNextCode", False)),
        "can_request_next_code": bool(data.get("canRequestNextCode", False)),
        "can_cancel": bool(data.get("canCancel", False)),
        "can_finish": bool(data.get("canFinish", False)),
        "price_vnd": int(data.get("priceVnd") or 0),
        "refund_vnd": int(data.get("refundVnd") or 0),
        "created_at": data.get("createdAt"),
        "expires_at": data.get("expiresAt"),
        "cancelable_at": data.get("cancelableAt"),
        "cancel_scheduled": bool(data.get("cancelScheduled", False)),
        "seek_until": data.get("seekUntil"),
        "error": data.get("error"),
        "raw": data,
    }


class OtpGmailPhoneClient:
    """REST client cho https://otpgmail.net/v1/phone/*."""

    def __init__(
        self,
        api_key: str = "",
        base_url: str = "",
        session: Optional[requests.Session] = None,
    ):
        self.api_key = (api_key or getattr(config, "OTPGMAIL_API_KEY", "") or "").strip()
        raw_base = (base_url or getattr(config, "OTPGMAIL_API_BASE", DEFAULT_BASE_URL) or DEFAULT_BASE_URL).strip()
        self.base_url = raw_base.rstrip("/")
        self._session = session or requests.Session()
        self._session.headers.update(
            {
                "User-Agent": "RegSP-OtpGmailPhone/1.0",
                "Accept": "application/json",
            }
        )

    def _redact(self, text: str) -> str:
        s = str(text or "")
        if self.api_key and len(self.api_key) >= 6:
            s = s.replace(self.api_key, "***")
        return s

    def _ensure_key(self) -> None:
        if not self.api_key:
            raise OtpGmailPhoneError(
                "Chưa cấu hình API Key cho otpgmail.net (nhập ở tab Reg Fone hoặc OTPGMAIL_API_KEY trong .env).",
                code="MISSING_API_KEY",
            )

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        timeout: float = 30.0,
        max_retries: int = 2,
    ) -> Any:
        self._ensure_key()
        url = f"{self.base_url}{path if path.startswith('/') else '/' + path}"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)

        last_exc: Optional[Exception] = None
        for attempt in range(max_retries + 1):
            try:
                resp = self._session.request(
                    method=method.upper(),
                    url=url,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=timeout,
                )
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < max_retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise OtpGmailPhoneError(
                    f"Lỗi kết nối otpgmail.net ({method} {path}): {self._redact(exc)}",
                    code="NETWORK_ERROR",
                    retryable=True,
                ) from exc

            try:
                payload = resp.json()
            except ValueError:
                snippet = (resp.text or "").strip()[:240]
                if resp.status_code >= 500 and attempt < max_retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise OtpGmailPhoneError(
                    f"otpgmail.net trả phản hồi không phải JSON (HTTP {resp.status_code}): {self._redact(snippet)}",
                    code="INVALID_JSON",
                    status_code=resp.status_code,
                    retryable=resp.status_code >= 500,
                )

            if isinstance(payload, dict) and payload.get("success") is True:
                return payload.get("data")

            err = payload.get("error") if isinstance(payload, dict) else {}
            if not isinstance(err, dict):
                err = {}
            err_code = str(err.get("code") or f"HTTP_{resp.status_code}").strip().upper()
            err_msg = self._redact(str(err.get("message") or f"HTTP {resp.status_code}"))
            retryable = bool(err.get("retryable", False))
            retry_after = int(err.get("retryAfterSec") or 0)
            details = err.get("details") if isinstance(err.get("details"), dict) else {}

            if (resp.status_code == 429 or err_code == "RATE_LIMITED" or (retryable and resp.status_code >= 500)) and attempt < max_retries:
                sleep_s = max(1.0, min(float(retry_after or (2 * (attempt + 1))), 15.0))
                logger.warning(
                    f"[OTPGmail] {err_code} (HTTP {resp.status_code}) tại {method} {path} -> thử lại sau {sleep_s:.1f}s"
                )
                time.sleep(sleep_s)
                continue

            exc_cls = OtpGmailPhoneError
            if resp.status_code == 402 or err_code == "INSUFFICIENT_BALANCE":
                exc_cls = OtpGmailInsufficientBalanceError
            elif err_code in ("OUT_OF_STOCK", "PHONE_OUT_OF_STOCK"):
                exc_cls = OtpGmailOutOfStockError
            elif err_code == "PHONE_PRICE_CHANGED":
                exc_cls = OtpGmailPriceChangedError

            raise exc_cls(
                f"OTPGmail [{err_code}]: {err_msg}",
                code=err_code,
                status_code=resp.status_code,
                retryable=retryable,
                retry_after=retry_after,
                details=details,
            )

        raise OtpGmailPhoneError(f"Gọi otpgmail.net thất bại: {self._redact(last_exc)}")

    # ------------------------------------------------------------------
    # Endpoints cơ bản
    # ------------------------------------------------------------------
    def get_balance(self) -> int:
        """GET /v1/balance -> trả về số dư integer VND."""
        data = self._request("GET", "/v1/balance", timeout=15.0)
        if isinstance(data, dict):
            return int(data.get("balance") or 0)
        return 0

    def get_config(self) -> Dict[str, Any]:
        """GET /v1/phone/config -> thông số vận hành thuê số."""
        data = self._request("GET", "/v1/phone/config", timeout=15.0)
        return data if isinstance(data, dict) else {}

    def get_services(self, q: str = "", popular: bool = False) -> List[Dict[str, Any]]:
        """GET /v1/phone/services -> danh sách dịch vụ thuê số."""
        params: Dict[str, Any] = {}
        if (q or "").strip():
            params["q"] = q.strip()
        if popular:
            params["popular"] = "true"
        data = self._request("GET", "/v1/phone/services", params=params or None, timeout=20.0)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return data["items"]
        if isinstance(data, list):
            return data
        return []

    def resolve_shopee_service_code(self, override_code: str = "") -> str:
        """
        Tự động dò mã dịch vụ Shopee qua GET /v1/phone/services?q=shopee
        (mã dịch vụ Phone tách biệt với mã dịch vụ Mail).
        """
        override = (override_code or "").strip()
        if override:
            return override

        with _SERVICE_CACHE_LOCK:
            cached = _SERVICE_CODE_CACHE.get(self.base_url)
            if cached:
                return cached

        items = self.get_services(q="shopee")
        if not items:
            raise OtpGmailPhoneError(
                "Không tìm thấy dịch vụ 'Shopee' trong danh sách /v1/phone/services?q=shopee.",
                code="SERVICE_NOT_FOUND",
            )

        def _rank_item(item: Dict[str, Any]) -> Tuple[int, int, int]:
            name = str(item.get("name") or "").strip().lower()
            code = str(item.get("code") or "").strip().lower()
            countries = int(item.get("countries") or 0)
            exact_shopee = 1 if name == "shopee" else 0
            starts_shopee = 1 if name.startswith("shopee") else 0
            # Ưu tiên đúng tên "Shopee", còn quốc gia có hàng, không phải ShopeePay/ShopeeFood
            not_sub = 1 if ("pay" not in name and "food" not in name and "seller" not in name) else 0
            has_stock = 1 if countries > 0 else 0
            return (exact_shopee, has_stock, (not_sub * 2 + starts_shopee + (1 if code == "ka" else 0)))

        best = max(items, key=_rank_item)
        code = str(best.get("code") or "").strip()
        if not code:
            raise OtpGmailPhoneError(
                "Dịch vụ Shopee trả về không có trường code hợp lệ.",
                code="SERVICE_NOT_FOUND",
            )

        logger.info(
            f"[OTPGmail] Tự động nhận diện dịch vụ Shopee: code='{code}' "
            f"(name='{best.get('name')}', countries={best.get('countries')}, fromPrice={best.get('fromPriceVnd')}đ)"
        )
        with _SERVICE_CACHE_LOCK:
            _SERVICE_CODE_CACHE[self.base_url] = code
        return code

    def get_countries(self, service_code: str, sort: str = "price") -> List[Dict[str, Any]]:
        """GET /v1/phone/services/{code}/countries?sort=price."""
        params = {"sort": sort} if sort else None
        data = self._request(
            "GET",
            f"/v1/phone/services/{service_code}/countries",
            params=params,
            timeout=20.0,
        )
        if isinstance(data, dict) and isinstance(data.get("countries"), list):
            return data["countries"]
        if isinstance(data, list):
            return data
        return []

    def find_country_offer(
        self,
        service_code: str,
        country_iso: str,
        prefer_real: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Tìm thông tin giá/tồn kho của 1 quốc gia ISO-2 (PH/MY/ID/VN) cho dịch vụ."""
        iso_upper = (country_iso or "").strip().upper()
        countries = self.get_countries(service_code, sort="price")
        exact_matches = [c for c in countries if str(c.get("iso") or "").strip().upper() == iso_upper]
        if not exact_matches:
            return None
        if prefer_real:
            real_matches = [c for c in exact_matches if not bool(c.get("virtual", False))]
            if real_matches:
                exact_matches = real_matches
        exact_matches.sort(key=lambda c: (0 if int(c.get("stock") or 0) > 0 else 1, int(c.get("priceVnd") or 10**9)))
        return exact_matches[0]

    def get_order(self, order_id: str, region_name: str = "") -> Dict[str, Any]:
        """GET /v1/phone/orders/{id}."""
        data = self._request("GET", f"/v1/phone/orders/{order_id}", timeout=20.0)
        return _normalize_order_payload(data, region_name=region_name)

    def rent_number(
        self,
        service_code: str,
        country_iso: str,
        *,
        max_price_vnd: Optional[int] = None,
        provider: str = "",
        wait: bool = True,
        pending_timeout: float = 75.0,
        poll_interval: float = 5.0,
        region_name: str = "",
        stop_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """
        POST /v1/phone/orders — thuê 1 số điện thoại.
        - Bắt buộc gửi header `Idempotency-Key` (UUIDv4), timeout >= 65s theo khuyến nghị docs.
        - Nếu đơn về ở trạng thái `pending` ("đang lấy số"), tự poll `GET /v1/phone/orders/{id}`
          đến khi sang `waiting` (có số) hoặc `failed`/`cancelled`/hết timeout (tự huỷ để hoàn 100%).
        """
        body: Dict[str, Any] = {
            "service": str(service_code).strip(),
            "country": str(country_iso).strip().upper(),
            "quantity": 1,
            "wait": bool(wait),
        }
        if max_price_vnd is not None and int(max_price_vnd) > 0:
            body["maxPriceVnd"] = int(max_price_vnd)
        if (provider or "").strip():
            body["provider"] = provider.strip()

        idem_key = str(uuid.uuid4())
        data = self._request(
            "POST",
            "/v1/phone/orders",
            json_body=body,
            extra_headers={"Idempotency-Key": idem_key},
            timeout=65.0,
            max_retries=2,
        )
        if isinstance(data, list):
            data = data[0] if data else {}
        order = _normalize_order_payload(data, region_name=region_name or country_iso)
        order_id = order.get("id", "")
        if not order_id:
            raise OtpGmailPhoneError("OTPGmail không trả về mã đơn (id) khi thuê số.", code="INVALID_ORDER")

        # Nếu nhà tạm hết số và server đang tự tìm số (status='pending'), poll cho đến khi có số
        if order.get("status") == "pending" or (order.get("status") == "waiting" and not order.get("phone")):
            logger.info(
                f"[OTPGmail] Đơn {order_id} đang ở trạng thái 'pending' (đang tìm số {country_iso}) -> chờ tối đa {int(pending_timeout)}s..."
            )
            deadline = time.time() + max(10.0, float(pending_timeout))
            interval = max(3.0, float(poll_interval))
            while time.time() < deadline:
                if stop_check and stop_check():
                    logger.info(f"[OTPGmail] Dừng chờ tìm số cho đơn {order_id} -> huỷ hoàn tiền.")
                    self.cancel_order(order_id, ignore_errors=True)
                    raise OtpGmailOutOfStockError(f"Đã dừng khi đang chờ cấp số {country_iso}", code="STOPPED")
                time.sleep(interval)
                try:
                    order = self.get_order(order_id, region_name=region_name or country_iso)
                except OtpGmailPhoneError as exc:
                    logger.debug(f"[OTPGmail] Lỗi poll đơn pending {order_id}: {exc}")
                    continue

                st = order.get("status", "")
                if st in ("waiting", "received") and order.get("phone"):
                    break
                if st in ("failed", "cancelled", "expired"):
                    err_info = order.get("error") or st
                    raise OtpGmailOutOfStockError(
                        f"Đơn {order_id} không lấy được số {country_iso} (status={st}, error={err_info}, đã hoàn tiền).",
                        code="OUT_OF_STOCK",
                    )

            if not order.get("phone"):
                logger.warning(f"[OTPGmail] Hết {int(pending_timeout)}s chờ cấp số cho đơn {order_id} -> huỷ hoàn tiền.")
                self.cancel_order(order_id, ignore_errors=True)
                raise OtpGmailOutOfStockError(
                    f"Hết thời gian chờ cấp số {country_iso} trên otpgmail.net (đã gửi huỷ hoàn tiền).",
                    code="OUT_OF_STOCK",
                )

        if not order.get("phone"):
            self.cancel_order(order_id, ignore_errors=True)
            raise OtpGmailOutOfStockError(
                f"Đơn {order_id} không có số điện thoại (status={order.get('status')}).",
                code="NO_PHONE",
            )

        logger.info(
            f"[OTPGmail] ✅ Đã thuê số Shopee ({order.get('country_iso')}): {order.get('phone_display')} "
            f"| giá={order.get('price_vnd')}đ | order_id={order_id}"
        )
        return order

    def rent_shopee_number(
        self,
        region_name: str = "Shopee.PH",
        *,
        service_code: str = "",
        max_price_vnd: int = 0,
        provider: str = "",
        wait: bool = True,
        pending_timeout: float = 75.0,
        stop_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """Hàm mức cao: tự xác định mã dịch vụ Shopee + mã nước ISO theo thị trường và thuê 1 số."""
        country_iso, _ = get_country_for_shopee_region(region_name)
        resolved_service = self.resolve_shopee_service_code(override_code=service_code)

        # Kiểm tra trước tồn kho/giá để log rõ và chặn sớm nếu vượt giá tối đa
        try:
            offer = self.find_country_offer(resolved_service, country_iso, prefer_real=True)
            if offer:
                price_vnd = int(offer.get("priceVnd") or 0)
                stock = int(offer.get("stock") or 0)
                logger.info(
                    f"[OTPGmail] Báo giá Shopee {country_iso} (service={resolved_service}): "
                    f"{price_vnd}đ | tồn kho={stock} | rank={offer.get('rank', '?')}"
                )
                if max_price_vnd and int(max_price_vnd) > 0 and price_vnd > int(max_price_vnd):
                    raise OtpGmailPriceChangedError(
                        f"Giá số Shopee {country_iso} hiện là {price_vnd}đ > giới hạn {int(max_price_vnd)}đ.",
                        code="PHONE_PRICE_CHANGED",
                        details={"priceVnd": price_vnd, "maxPriceVnd": int(max_price_vnd)},
                    )
                if stock <= 0 and not wait:
                    raise OtpGmailOutOfStockError(
                        f"Hết số Shopee {country_iso} trên otpgmail.net (stock=0).",
                        code="OUT_OF_STOCK",
                    )
            else:
                logger.warning(
                    f"[OTPGmail] Không thấy quốc gia '{country_iso}' trong /v1/phone/services/{resolved_service}/countries -> vẫn thử gọi POST /v1/phone/orders."
                )
        except (OtpGmailPriceChangedError, OtpGmailOutOfStockError):
            raise
        except OtpGmailPhoneError as exc:
            logger.debug(f"[OTPGmail] Bỏ qua lỗi đọc bảng giá trước khi thuê: {exc}")

        return self.rent_number(
            service_code=resolved_service,
            country_iso=country_iso,
            max_price_vnd=int(max_price_vnd) if max_price_vnd and int(max_price_vnd) > 0 else None,
            provider=provider,
            wait=wait,
            pending_timeout=pending_timeout,
            region_name=region_name,
            stop_check=stop_check,
        )

    def request_next_code(self, order_id: str, region_name: str = "") -> Dict[str, Any]:
        """
        POST /v1/phone/orders/{id}/next — xin thêm 1 mã OTP nữa trên CÙNG số điện thoại (miễn phí).
        Gọi trước (hoặc ngay khi) bấm gửi lại / yêu cầu SMS OTP thứ 2 trên Shopee.
        """
        data = self._request("POST", f"/v1/phone/orders/{order_id}/next", timeout=20.0)
        order = _normalize_order_payload(data, region_name=region_name)
        logger.info(
            f"[OTPGmail] 🔄 Đã yêu cầu mã OTP tiếp theo trên đơn {order_id} "
            f"(số mã đã nhận trước đó: {len(order.get('codes') or [])}, waitingNextCode={order.get('waiting_next_code')})"
        )
        return order

    def wait_for_otp(
        self,
        order_id: str,
        *,
        timeout: int = 180,
        poll_interval: float = 5.0,
        previous_codes_count: int = 0,
        previous_code: str = "",
        auto_cancel_on_timeout: bool = True,
        region_name: str = "",
        stop_check: Optional[Callable[[], bool]] = None,
    ) -> Tuple[Optional[str], Dict[str, Any]]:
        """
        Poll `GET /v1/phone/orders/{id}` cho đến khi nhận được mã OTP mới.
        - `previous_codes_count`: số lượng mã đã nhận trước lần chờ này (0 cho lần đầu, >=1 sau khi gọi `/next`).
        - Trả về `(otp_code, latest_order_dict)` — `otp_code` là None nếu hết hạn/lỗi/bị dừng.
        """
        interval = max(3.0, float(poll_interval))
        deadline = time.time() + max(10, int(timeout))
        last_order: Dict[str, Any] = {"id": order_id}
        last_log_bucket = -1
        start_ts = time.time()

        logger.info(
            f"[OTPGmail] ⏳ Đang chờ mã OTP SMS cho đơn {order_id} (tối đa {int(timeout)}s, mỗi {interval:.0f}s kiểm tra 1 lần)..."
        )

        while time.time() < deadline:
            if stop_check and stop_check():
                logger.info(f"[OTPGmail] Dừng chờ OTP cho đơn {order_id} theo tín hiệu dừng.")
                if auto_cancel_on_timeout and previous_codes_count == 0:
                    self.cancel_order(order_id, ignore_errors=True)
                return None, last_order

            try:
                order = self.get_order(order_id, region_name=region_name)
                last_order = order
            except OtpGmailPhoneError as exc:
                logger.warning(f"[OTPGmail] Lỗi kiểm tra đơn {order_id}: {exc}")
                time.sleep(interval)
                continue

            status = order.get("status", "")
            codes = order.get("codes") or []
            latest_code = order.get("code")
            sms_text = order.get("sms_text")
            waiting_next = bool(order.get("waiting_next_code", False))

            # Trường hợp có mã mới trong mảng `codes`
            if len(codes) > previous_codes_count:
                otp = extract_otp_from_text(codes[-1], sms_text)
                if otp:
                    logger.info(f"[OTPGmail] ✅ Nhận được mã OTP SMS (lần #{len(codes)}): {otp} (order={order_id})")
                    return otp, order

            # Trường hợp lần đầu nhận mã và server điền `code` / `smsText`
            if previous_codes_count == 0 and status in ("received", "completed"):
                otp = extract_otp_from_text(latest_code, sms_text)
                if otp:
                    logger.info(f"[OTPGmail] ✅ Nhận được mã OTP SMS: {otp} (order={order_id})")
                    return otp, order

            # Trường hợp chờ mã tiếp theo (`/next`) và `code` đổi khác `previous_code` khi `waitingNextCode=false`
            if previous_codes_count > 0 and not waiting_next and latest_code:
                otp = extract_otp_from_text(latest_code, sms_text)
                if otp and otp != (previous_code or "").strip():
                    logger.info(f"[OTPGmail] ✅ Nhận được mã OTP SMS tiếp theo: {otp} (order={order_id})")
                    return otp, order

            if status in ("cancelled", "expired", "failed"):
                logger.warning(
                    f"[OTPGmail] Đơn {order_id} đã kết thúc ở trạng thái '{status}' "
                    f"(refund={order.get('refund_vnd')}đ, error={order.get('error')})."
                )
                return None, order

            elapsed = int(time.time() - start_ts)
            bucket = elapsed // 15
            if bucket > last_log_bucket and elapsed >= 15:
                last_log_bucket = bucket
                logger.info(
                    f"[OTPGmail] ⏳ Vẫn đang chờ OTP SMS cho đơn {order_id}... "
                    f"({elapsed}s/{int(timeout)}s, status={status}, codes={len(codes)})"
                )

            remaining = deadline - time.time()
            if remaining <= 0:
                break
            time.sleep(min(interval, remaining))

        logger.warning(f"[OTPGmail] ⏱️ Hết {int(timeout)}s chờ OTP SMS cho đơn {order_id}.")
        if auto_cancel_on_timeout and previous_codes_count == 0:
            self.cancel_order(order_id, ignore_errors=True)
        return None, last_order

    def cancel_order(self, order_id: str, *, ignore_errors: bool = False) -> Optional[Dict[str, Any]]:
        """POST /v1/phone/orders/{id}/cancel — huỷ đơn chưa có mã để hoàn 100% tiền."""
        if not order_id:
            return None
        try:
            data = self._request("POST", f"/v1/phone/orders/{order_id}/cancel", timeout=20.0, max_retries=1)
            order = _normalize_order_payload(data)
            logger.info(
                f"[OTPGmail] ↩️ Đã huỷ đơn {order_id} (status={order.get('status')}, "
                f"refund={order.get('refund_vnd')}đ, cancelScheduled={order.get('cancel_scheduled')})"
            )
            return order
        except OtpGmailPhoneError as exc:
            if exc.code == "PHONE_CANCEL_TOO_EARLY":
                logger.info(
                    f"[OTPGmail] ⏳ Đơn {order_id} chưa đủ thời gian huỷ tối thiểu -> server đã hẹn tự huỷ + hoàn tiền "
                    f"(cancelableAt={exc.details.get('cancelableAt')})."
                )
                return {"id": order_id, "cancel_scheduled": True, "details": exc.details}
            if exc.code == "PHONE_ACTION_NOT_ALLOWED" and ignore_errors:
                logger.debug(f"[OTPGmail] Đơn {order_id} không ở trạng thái huỷ được ({exc.details}).")
                return None
            if ignore_errors:
                logger.warning(f"[OTPGmail] Không huỷ được đơn {order_id}: {exc}")
                return None
            raise

    def finish_order(self, order_id: str, *, ignore_errors: bool = True) -> Optional[Dict[str, Any]]:
        """POST /v1/phone/orders/{id}/finish — đóng đơn đã nhận mã để giải phóng slot."""
        if not order_id:
            return None
        try:
            data = self._request("POST", f"/v1/phone/orders/{order_id}/finish", timeout=20.0, max_retries=1)
            order = _normalize_order_payload(data)
            logger.info(f"[OTPGmail] ✅ Đã đóng đơn {order_id} (status={order.get('status')}).")
            return order
        except OtpGmailPhoneError as exc:
            if ignore_errors:
                logger.debug(f"[OTPGmail] Bỏ qua lỗi finish đơn {order_id}: {exc}")
                return None
            raise

    def close_order_safely(self, order_id: str, received_any_code: bool = False) -> None:
        """
        Dọn dẹp đơn an toàn trong khối `finally`:
          - Nếu đã nhận ít nhất 1 mã -> gọi `/finish` để giải phóng slot đơn mở.
          - Nếu chưa nhận mã nào -> gọi `/cancel` để hoàn 100% tiền (nếu vừa có mã về đúng lúc huỷ thì `/finish`).
        """
        if not order_id:
            return
        if received_any_code:
            self.finish_order(order_id, ignore_errors=True)
            return
        try:
            res = self.cancel_order(order_id, ignore_errors=False)
            if res is not None:
                return
        except OtpGmailPhoneError as exc:
            if exc.code == "PHONE_ACTION_NOT_ALLOWED" and str(exc.details.get("status") or "").lower() == "received":
                self.finish_order(order_id, ignore_errors=True)
            else:
                logger.debug(f"[OTPGmail] close_order_safely({order_id}): {exc}")
        except Exception as exc:
            logger.debug(f"[OTPGmail] close_order_safely({order_id}) lỗi: {exc}")
