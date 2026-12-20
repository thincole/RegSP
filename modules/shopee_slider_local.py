"""
Engine giải captcha slider Shopee **tại máy** — v3 (2026-11-25).

Nhận 2 ảnh: mảnh ghép (PNG có alpha, hoặc ảnh chụp phần tử) và ảnh nền có lỗ khuyết.
Trả vị trí (x, y) của mảnh ghép trên ảnh nền, đơn vị pixel của ảnh nền.

## Tín hiệu nào thật sự dùng được (đo, không đoán)

Chữ ký của lỗ Shopee là vùng **mờ hơn** vùng quanh, đúng hình dạng mảnh ghép. Đo trên 280 ca
dựng nhãn từ ảnh thật (mỗi chiến lược chạy một mình, chọn đỉnh cao nhất):

| chiến lược     | hit@1 |
|----------------|-------|
| `hole_smooth`  | 66.4% |
| `hole_flat`    | 33.9% |
| `hole_dark`    | 12.1% |
| `template_ncc` | 12.9% |

Đo trên captcha SỐNG (2026-11-25, `captcha_live_eval.py`): tỉ lệ Shopee nhận mỗi cú kéo ~35%,
và **support** (số chiến lược cùng chỉ một chỗ) dự đoán được thành công:

| support | Shopee nhận |
|---------|-------------|
| 1       | 27.8%       |
| 2       | 40.0%       |
| 3       | 50.0%       |

Vì vậy `rank_mode="support"` (mặc định) xếp theo (support, z) thay vì chỉ z.

## Ba cái bẫy đã vấp, ghi lại để không vấp lại

1. **Kernel vành phải đệm ra ngoài mảng mask.** Mảnh ghép phẳng phủ kín canvas 44x44; lấy
   `dilate(mask) - mask` trên chính mảng đó thì vành rỗng, mọi điểm bằng 0.
2. **Gốc kernel lệch đúng `ring + 2`.** Cắt bản đồ điểm phải bù `pad - (ring + 2)`; lệch một
   nhịp là toạ độ trôi 24px (hit@1 rơi từ 66% xuống 0.4%).
3. **Đừng làm mờ trước khi so.** `blur=3, erode=5` cho NCC 0.93–1.00 ở *mọi* vị trí — bản đồ
   phẳng lì, trông như thành công. Luôn kiểm tra **margin giữa đỉnh 1 và đỉnh 2**.

## Những thứ đã thử và KHÔNG dùng (đừng bật lại nếu chưa có bằng chứng mới)

- `hole_outline` (chamfer trên đường viền): loại 9/24 ca, đúng ~1/3 so với ~2/3 của
  `hole_smooth`. Code còn nhưng **mặc định tắt**. Xem CAPTCHA_SHOPEE.md mục 3m.
- `y_hint` (giới hạn dải y theo mảnh ghép): 25% vs 39% khi không dùng. Tham số còn, không dùng.
- Học tỉ lệ kéo giữa các lượt: phép đo bị reset/nhiễu. Cú kéo đúng nằm ở
  `shopee_captcha_solver._human_drag_closed_loop` (vòng phản hồi trong MỘT cú kéo).

Chỉ cần numpy + Pillow. Không phụ thuộc OpenCV, không gọi mạng.
"""
import base64
import hashlib
import io
import logging
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

_EPS = 1e-9
_DEFAULT_SCALES: Tuple[float, ...] = (1.0, 0.95, 1.05)

# Trọng số khi gộp phiếu (0 = tắt).
# hole_smooth: tìm cả 2 lỗ tốt, nhưng luôn rank lỗ nhử cao hơn → trọng số thấp.
# Targeted shape re-rank (inline trong solve_local) là kẻ phân biệt chính.
_DEFAULT_WEIGHTS: Dict[str, float] = {
    "template_ncc": 1.0,
    "signed_normal": 0.5,
    "hole_continuity": 0.4,
    "hole_smooth": 0.3,
    "hole_dark": 0.3,
    "hole_flat": 0.2,
    "edge_shape": 0.3,
    "border_ncc": 0.0,       # disabled: thin ring → nhiều false match
    "shape_iou": 0.5,        # shape binary match: finds real hole by silhouette
}

# Chiến lược mặc định. hole_outline KHÔNG có trong danh sách — đã thử và thua (mục 3m).
_DEFAULT_STRATEGIES: Tuple[str, ...] = (
    "template_ncc",
    "hole_smooth",
    "hole_continuity",
    "signed_normal",
    "hole_flat",
    "hole_dark",
    "edge_shape",
)


@dataclass
class Candidate:
    """Một phương án vị trí do một chiến lược đề xuất."""

    strategy: str
    x: int
    y: int
    score: float
    confidence: float
    support: int = 0


@dataclass
class LocalSolution:
    """Kết quả giải tại máy."""

    x: int
    y: int
    strategy: str
    score: float
    confidence: float
    candidates: List[Candidate] = field(default_factory=list)
    piece_size: Tuple[int, int] = (0, 0)
    puzzle_size: Tuple[int, int] = (0, 0)
    note: str = ""


# ----------------------------------------------------------------------
# Nạp ảnh
# ----------------------------------------------------------------------
def _load_image(data) -> Optional[Image.Image]:
    """Nhận base64 / data-uri / bytes / đường dẫn -> PIL Image (RGBA)."""
    try:
        if isinstance(data, Image.Image):
            return data.convert("RGBA")
        if isinstance(data, (bytes, bytearray)):
            return Image.open(io.BytesIO(bytes(data))).convert("RGBA")
        text = str(data or "").strip()
        if not text:
            return None
        if text.startswith("data:"):
            marker = text.find(";base64,")
            if marker == -1:
                return None
            text = text[marker + len(";base64,"):]
        if text.startswith("iVBOR") or text.startswith("/9j/") or len(text) > 2048:
            return Image.open(io.BytesIO(base64.b64decode(text, validate=False))).convert("RGBA")
        return Image.open(text).convert("RGBA")
    except Exception:
        return None


def _recover_silhouette(rgb: np.ndarray) -> Optional[np.ndarray]:
    """
    Lấy lại hình dạng mảnh ghép khi ảnh bị chụp phẳng trên nền trắng.

    Vùng trắng nối với viền = trong suốt; phần còn lại là mảnh ghép. Trả None nếu không
    tách được (ảnh không có nền trắng bao quanh).
    """
    white = (rgb.min(axis=2) > 230) & ((rgb.max(axis=2) - rgb.min(axis=2)) < 24)
    reached = np.zeros_like(white, dtype=bool)
    stack: List[Tuple[int, int]] = []
    height, width = white.shape
    for x in range(width):
        if white[0, x]:
            stack.append((0, x))
        if white[height - 1, x]:
            stack.append((height - 1, x))
    for y in range(height):
        if white[y, 0]:
            stack.append((y, 0))
        if white[y, width - 1]:
            stack.append((y, width - 1))
    while stack:
        y, x = stack.pop()
        if reached[y, x] or not white[y, x]:
            continue
        reached[y, x] = True
        if y > 0:
            stack.append((y - 1, x))
        if y + 1 < height:
            stack.append((y + 1, x))
        if x > 0:
            stack.append((y, x - 1))
        if x + 1 < width:
            stack.append((y, x + 1))
    recovered = ~reached
    if 0.05 < float(recovered.mean()) < 0.98:
        return recovered
    return None


def _piece_from_image(image: Image.Image) -> Tuple[np.ndarray, np.ndarray]:
    """Tách mảnh ghép khỏi ảnh, crop về bbox của mask. Trả (mask 0..1, gray)."""
    alpha = np.asarray(image.getchannel("A"), dtype=np.float64)
    solid = alpha > 115.0
    rgb = np.asarray(image.convert("RGB"), dtype=np.float64)

    if solid.mean() > 0.98:
        recovered = _recover_silhouette(rgb)
        solid = recovered if recovered is not None else np.ones(alpha.shape, dtype=bool)

    ys, xs = np.where(solid)
    if ys.size == 0:
        solid = np.ones(alpha.shape, dtype=bool)
        ys, xs = np.where(solid)

    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    mask = solid[y0:y1, x0:x1].astype(np.float64)
    gray = np.asarray(image.convert("L"), dtype=np.float64)[y0:y1, x0:x1]
    return mask, gray


# ----------------------------------------------------------------------
# Tương quan / hình thái / làm mờ
# ----------------------------------------------------------------------
def _corr_valid(image: np.ndarray, kernel: np.ndarray) -> np.ndarray:
    """Tương quan chéo 'valid' bằng FFT: shape (H-h+1, W-w+1)."""
    h, w = kernel.shape
    ih, iw = image.shape
    if h > ih or w > iw:
        return np.zeros((0, 0))
    fh, fw = ih + h, iw + w
    img_f = np.fft.rfft2(image, (fh, fw))
    ker_f = np.fft.rfft2(kernel[::-1, ::-1], (fh, fw))
    full = np.fft.irfft2(img_f * ker_f, (fh, fw))
    return full[h - 1:ih, w - 1:iw][: ih - h + 1, : iw - w + 1]


def _box_blur(array: np.ndarray, radius: int) -> np.ndarray:
    """Làm mờ hộp bằng integral image (biên lặp). radius <= 0 trả nguyên bản."""
    if radius <= 0:
        return array
    arr = np.asarray(array, dtype=np.float64)
    pad = np.pad(arr, ((radius + 1, radius), (radius + 1, radius)), mode="edge")
    integral = pad.cumsum(0).cumsum(1)
    k = 2 * radius + 1
    h, w = arr.shape
    total = (
        integral[k:k + h, k:k + w]
        - integral[0:h, k:k + w]
        - integral[k:k + h, 0:w]
        + integral[0:h, 0:w]
    )
    return total / (k * k)


def _dilate(mask: np.ndarray, radius: int = 1) -> np.ndarray:
    """Giãn nở nhị phân (không cần scipy)."""
    out = mask.astype(bool).copy()
    for _ in range(max(0, radius)):
        shifted = out.copy()
        shifted[1:, :] |= out[:-1, :]
        shifted[:-1, :] |= out[1:, :]
        shifted[:, 1:] |= out[:, :-1]
        shifted[:, :-1] |= out[:, 1:]
        out = shifted
    return out


def _erode(mask: np.ndarray, radius: int = 1) -> np.ndarray:
    """Ăn mòn nhị phân (không cần scipy)."""
    out = mask.astype(bool).copy()
    for _ in range(max(0, radius)):
        shifted = out.copy()
        shifted[1:, :] &= out[:-1, :]
        shifted[:-1, :] &= out[1:, :]
        shifted[:, 1:] &= out[:, :-1]
        shifted[:, :-1] &= out[:, 1:]
        out = shifted
    return out


# ----------------------------------------------------------------------
# Trường tín hiệu: chỗ nào "giống lỗ" thì điểm cao
# ----------------------------------------------------------------------
def _field_hf(gray: np.ndarray) -> np.ndarray:
    """Năng lượng tần số cao, đã bỏ thành phần biến thiên chậm."""
    hf = np.abs(gray - _box_blur(gray, 1))
    return hf - _box_blur(hf, 24)


def _field_dark(gray: np.ndarray) -> np.ndarray:
    """Độ tối cục bộ (blur - ảnh), bỏ biến thiên chậm."""
    dark = _box_blur(gray, 12) - gray
    return dark - _box_blur(dark, 30)


def _field_lstd(gray: np.ndarray) -> np.ndarray:
    """Độ lệch chuẩn cục bộ (vùng phẳng), bỏ biến thiên chậm."""
    mean = _box_blur(gray, 6)
    var = _box_blur(gray * gray, 6) - mean * mean
    std = np.sqrt(np.maximum(var, 0.0))
    return std - _box_blur(std, 24)


def _continuity_map(rgb: np.ndarray, mask: np.ndarray, ring: int = 5) -> Optional[np.ndarray]:
    """
    Bản đồ "liền mạch màu": lỗ của Shopee là vùng được NỘI SUY — màu bên trong tiếp nối màu
    vành ngoài. Với một vị trí đặt mảnh, so màu trung bình trong mask với màu trung bình ở
    vành bao quanh; chênh càng nhỏ thì càng giống lỗ thật.

    Khác `hole_smooth` (đo độ mờ) và `hole_dark` (đo độ tối): cái này đo TÍNH LIÊN TỤC MÀU,
    thứ mà phép nội suy để lại dù độ mờ/độ tối không rõ.
    """
    if mask.size == 0:
        return None
    m = mask.astype(np.float64)
    padb = int(ring) + 2
    padded = np.pad(m > 0.5, padb, mode="constant", constant_values=False)
    ring_mask = _dilate(padded, int(ring)).astype(np.float64) - padded.astype(np.float64)
    n_in = float(padded.sum())
    n_ring = float(ring_mask.sum())
    if n_in <= 8 or n_ring <= 8:
        return None

    ih, iw = rgb.shape[:2]
    hm, wm = mask.shape
    if hm + 2 * padb >= ih or wm + 2 * padb >= iw:
        return None

    # tương quan từng kênh với mask (đã đệm) và vành -> trung bình màu trong/vành ở mọi vị trí
    diff_sq = None
    for channel in range(3):
        plane = rgb[:, :, channel].astype(np.float64)
        inside_sum = _corr_valid(plane, padded.astype(np.float64))
        ring_sum = _corr_valid(plane, ring_mask)
        if inside_sum.size == 0 or ring_sum.size == 0:
            return None
        inside_mean = inside_sum / n_in
        ring_mean = ring_sum / n_ring
        delta = inside_mean - ring_mean
        term = delta * delta
        diff_sq = term if diff_sq is None else diff_sq + term

    # cắt về hệ toạ độ gốc của mảnh ghép (kernel đã đệm padb mỗi phía)
    oy, ox = padb, padb
    diff = np.sqrt(np.maximum(diff_sq, 0.0))[oy:oy + (ih - hm + 1), ox:ox + (iw - wm + 1)]
    if diff.size == 0 or diff.shape[0] < 2 or diff.shape[1] < 2:
        return None
    score = -diff
    return (score - float(score.mean())) / (float(score.std()) + _EPS)


def _shape_match(field: np.ndarray, mask: np.ndarray, ring: int = 10) -> Optional[np.ndarray]:
    """
    Lọc khớp hình dạng: +trung bình trong mask, -trung bình ở vành ngoài.

    Kernel được đệm ra ngoài mảng mask (bẫy 1) và bản đồ điểm được cắt bù đúng độ lệch
    gốc `pad - (ring + 2)` (bẫy 2). Chỉ lấy các vị trí mảnh ghép nằm trọn trong ảnh.
    """
    if mask.size == 0:
        return None
    padb = int(ring) + 2
    padded = np.pad(mask.astype(bool), padb, mode="constant", constant_values=False)
    m = padded.astype(np.float64)
    outside = _dilate(padded, int(ring)).astype(np.float64) - m
    n_in = float(m.sum())
    n_ring = float(outside.sum())
    if n_in <= 8 or n_ring <= 8:
        return None
    kernel = m / n_in - outside / n_ring
    kh, kw = kernel.shape

    pad = kh + kw
    f = np.pad(field, ((pad, pad), (pad, pad)), mode="edge")
    raw = _corr_valid(f, kernel) / m.size
    if raw.size == 0:
        return None
    local_energy = _corr_valid(f * f, np.ones_like(kernel)) / (m.size * m.size)
    raw = raw / np.sqrt(np.maximum(local_energy, 1e-12))

    h, w = field.shape
    hm, wm = mask.shape
    oy = pad - padb
    ox = pad - padb
    score = raw[oy:oy + (h - hm + 1), ox:ox + (w - wm + 1)]
    if score.size == 0 or score.shape[0] < 2 or score.shape[1] < 2:
        return None
    return (score - float(score.mean())) / (float(score.std()) + _EPS)


def _strategy_template_ncc(gray: np.ndarray, piece_gray: np.ndarray, mask: np.ndarray) -> Optional[np.ndarray]:
    """
    NCC giữa nội dung mảnh ghép và ảnh nền (chỉ đúng khi mảnh được CẮT từ nền).

    Chỉ có nghĩa khi mảnh ghép có alpha thật: vùng trong suốt mà tính vào thì chúng thành
    màu đen và phá hỏng điểm khớp. Dùng mask đã ăn mòn để bỏ viền mềm.
    """
    if float((mask < 0.5).mean()) < 0.05:
        return None
    inner = _erode(mask > 0.5, 3)
    weights = inner.astype(np.float64) if inner.sum() > 40 else np.clip(mask, 0.0, 1.0)
    h, w = piece_gray.shape
    ih, iw = gray.shape
    if h >= ih or w >= iw:
        return None
    n = float(weights.sum())
    if n <= _EPS:
        return None
    mean = float((weights * piece_gray).sum() / n)
    template = weights * (piece_gray - mean)
    energy = float((template * template).sum())
    if energy <= _EPS:
        return None
    numerator = _corr_valid(gray, template)
    sum_i = _corr_valid(gray, weights)
    sum_i2 = _corr_valid(gray * gray, weights)
    sse = np.maximum(sum_i2 - (sum_i * sum_i) / n, 0.0)
    denominator = np.sqrt(sse * energy)
    return np.where(denominator > 1e-6, numerator / np.maximum(denominator, _EPS), 0.0)


def _strategy_edge_shape(gray: np.ndarray, mask: np.ndarray) -> Optional[np.ndarray]:
    """Khớp đường biên mảnh ghép với bản đồ cạnh của ảnh nền (cần alpha thật)."""
    if float((mask < 0.5).mean()) < 0.05:
        return None
    boundary = _dilate(mask > 0.5, 1).astype(np.float64) - mask
    if boundary.sum() <= _EPS:
        return None
    gy, gx = np.gradient(gray)
    magnitude = np.hypot(gx, gy)
    magnitude = magnitude / (magnitude.mean() + _EPS)
    h, w = mask.shape
    ih, iw = gray.shape
    if h >= ih or w >= iw:
        return None
    return _corr_valid(magnitude, boundary) / boundary.sum()


def _strategy_border_ncc(gray: np.ndarray, piece_gray: np.ndarray, mask: np.ndarray) -> Optional[np.ndarray]:
    """
    NCC chỉ trên vùng NGOÀI mask (outer border ring, không bị tối hóa bởi Shopee).

    Vùng trong mask (lỗ tối): piece=sáng, bg=tối → NCC thấp cho cả 2 lỗ → vô dụng.
    Vùng ngoài mask (texture sát lỗ): piece=texture gốc, bg=texture gốc → NCC cao
    tại vị trí ĐÚNG (cùng nguồn), thấp hơn tại lỗ nhử (nguồn khác).
    """
    bm = mask > 0.5
    if float(bm.mean()) < 0.05 or float((~bm).mean()) < 0.05:
        return None
    # Ring ngay ngoài silhouette: dilate 4px trừ đi mask gốc
    outer = _dilate(bm, 4).astype(np.float64) - bm.astype(np.float64)
    outer = np.clip(outer, 0.0, 1.0)
    if outer.sum() < 20:
        return None
    h, w = piece_gray.shape
    ih, iw = gray.shape
    if h >= ih or w >= iw:
        return None
    n = float(outer.sum())
    mean_t = float((outer * piece_gray).sum() / n)
    template = outer * (piece_gray - mean_t)
    energy = float((template * template).sum())
    if energy <= _EPS:
        return None
    numerator = _corr_valid(gray, template)
    sum_i = _corr_valid(gray, outer)
    sum_i2 = _corr_valid(gray * gray, outer)
    sse = np.maximum(sum_i2 - (sum_i * sum_i) / n, 0.0)
    denominator = np.sqrt(sse * energy)
    return np.where(denominator > 1e-6, numerator / np.maximum(denominator, _EPS), 0.0)


def _strategy_shape_iou(gray: np.ndarray, mask: np.ndarray) -> Optional[np.ndarray]:
    """
    IoU giữa binary mask của mảnh và vùng tối (lỗ) trong ảnh nền.

    Lỗ đúng: silhouette mảnh khớp dark blob → IoU cao.
    Lỗ nhử: hình dạng khác → IoU thấp hơn.
    Dùng threshold rất cao (top 3% tối nhất) để chỉ bắt LỖ, không bắt bóng/kết cấu tối.
    Morphological open (erode→dilate) loại bỏ noise nhỏ, giữ lại blob lớn.
    """
    ph, pw = mask.shape
    ih, iw = gray.shape
    if ph >= ih or pw >= iw:
        return None

    bm = (mask > 0.5).astype(np.float32)
    n_mask = float(bm.sum())
    if n_mask < 16:
        return None

    mn, mx = float(gray.min()), float(gray.max())
    if mx - mn < 1e-6:
        return None
    g = (gray.astype(np.float64) - mn) / (mx - mn)

    # Aggressive local contrast: lỗ tối HƠN NHIỀU so với láng giềng (radius=20px)
    local_mean = _box_blur(g, 20)
    local_dark = np.maximum(0.0, local_mean - g)

    # Chỉ lấy top 3% tối nhất (loại bỏ bóng/kết cấu tối tự nhiên)
    thresh = max(float(np.percentile(local_dark, 97)), 0.12)
    dark_bin = (local_dark >= thresh).astype(bool)

    # Morphological open: loại pixel lẻ, chỉ giữ blob lớn (kích thước ≥ lỗ)
    if dark_bin.sum() > 0:
        dark_bin = _dilate(_erode(dark_bin, 2), 3)
    dark_f = dark_bin.astype(np.float32)

    if dark_f.sum() < 4:
        return None

    # Sliding IoU tại mỗi vị trí mảnh có thể đặt vào
    intersection = _corr_valid(dark_f, bm)
    ones = np.ones((ph, pw), dtype=np.float32)
    dark_in_window = _corr_valid(dark_f, ones)
    union = n_mask + dark_in_window - intersection + 1e-6
    iou = intersection / union

    if iou.size == 0:
        return None
    mu, sigma = float(iou.mean()), float(iou.std())
    if sigma < 1e-9:
        return None
    return (iou - mu) / sigma


def _distance_to_edges(edgeness: np.ndarray, iters: int = 40) -> np.ndarray:
    """
    Xấp xỉ khoảng cách tới cạnh mạnh nhất (0 tại cạnh), lan truyền 4 hướng.

    Giữ lại cho `hole_outline` — chiến lược đã thử và thua, không nằm trong mặc định.
    """
    inf = 1e6
    dist = np.where(edgeness > 0.5, 0.0, inf)
    for _ in range(max(4, int(iters))):
        shifted = np.minimum(
            np.minimum(np.vstack([dist[1:, :], dist[-1:, :]]), np.vstack([dist[0:1, :], dist[:-1, :]])),
            np.minimum(np.hstack([dist[:, 1:], dist[:, -1:]]), np.hstack([dist[:, 0:1], dist[:, :-1]])),
        )
        new = np.minimum(dist, shifted + 1.0)
        if np.allclose(new, dist):
            break
        dist = new
    return dist


def _strategy_signed_normal(gray: np.ndarray, mask: np.ndarray) -> Optional[np.ndarray]:
    """
    Khớp PHÁP TUYẾN CÓ DẤU: chiếu vector gradient của ảnh nền lên pháp tuyến của biên mảnh.

    Ý lấy từ changelog CaptchaPro v2.3.0 ("gradient pháp tuyến đúng dấu"). So với chamfer
    (chỉ dùng |grad|), cách này có dấu: với lỗ tối bên trong, gradient ảnh hướng RA ngoài, tức
    cùng chiều pháp tuyến của mask -> tổng dương. Texture ngẫu nhiên thì dấu đảo lộn nên triệt
    tiêu, đúng chỗ mà `hole_outline` trước đây thua.

    Trả bản đồ điểm đã z-chuẩn hoá, hoặc None nếu mảnh không có biên rõ.
    """
    if mask.size == 0:
        return None
    m = mask > 0.5
    if m.sum() < 16:
        return None

    # pháp tuyến hướng RA của biên: gradient của mask nhị phân
    my, mx = np.gradient(_box_blur(m.astype(np.float64), 1))
    magnitude = np.hypot(mx, my)
    edge = magnitude > (magnitude.max() * 0.25 + _EPS)
    n_edge = float(edge.sum())
    if n_edge < 12:
        return None
    nx = np.where(edge, mx / (magnitude + _EPS), 0.0)
    ny = np.where(edge, my / (magnitude + _EPS), 0.0)

    h, w = mask.shape
    ih, iw = gray.shape
    if h >= ih or w >= iw:
        return None

    gy, gx = np.gradient(_box_blur(gray, 1))
    # chiếu gradient ảnh lên pháp tuyến biên (cả hai chiều của tensor gradient)
    score = (_corr_valid(gx, nx) + _corr_valid(gy, ny)) / n_edge
    if score.size == 0:
        return None

    # chuẩn hoá theo năng lượng cạnh cục bộ: vùng nền phẳng không được điểm cao giả
    energy = (_corr_valid(np.abs(gx), np.abs(nx)) + _corr_valid(np.abs(gy), np.abs(ny))) / n_edge
    score = score / (np.abs(energy) + 1e-6)
    return (score - float(score.mean())) / (float(score.std()) + _EPS)


def _strategy_hole_outline(gray: np.ndarray, mask: np.ndarray, ring: int = 1) -> Optional[np.ndarray]:
    """
    Chamfer trên đường viền mảnh ghép — ĐÃ THỬ VÀ THUA (xem CAPTCHA_SHOPEE.md mục 3m).

    Nền có texture mạnh (cỏ, vỏ cây, lá) làm "khoảng cách tới cạnh mạnh" ≈ 0 ở mọi chỗ,
    nên tín hiệu mất phân biệt đúng ở những ca khó nhất. Không dùng mặc định.
    """
    if mask.size == 0 or float((mask < 0.5).mean()) < 0.02:
        return None
    m = mask > 0.5
    boundary = _dilate(m, ring).astype(np.float64) - m.astype(np.float64)
    n = float(boundary.sum())
    if n <= 8:
        return None
    h, w = mask.shape
    ih, iw = gray.shape
    if h >= ih or w >= iw:
        return None

    smooth = _box_blur(gray, 1)
    gy, gx = np.gradient(smooth)
    magnitude = np.hypot(gx, gy)
    magnitude = magnitude / (float(np.percentile(magnitude, 99)) + _EPS)
    magnitude = np.clip(magnitude, 0.0, 1.5)

    dist = _distance_to_edges(magnitude)
    near = -_corr_valid(dist, boundary) / n
    strong = _corr_valid(magnitude, boundary) / n
    flat = -_corr_valid(_field_hf(gray), m.astype(np.float64)) / max(float(m.sum()), 1.0)
    score = near + 0.6 * strong + 0.8 * flat
    if score.size == 0:
        return None
    return (score - float(score.mean())) / (float(score.std()) + _EPS)


# ----------------------------------------------------------------------
# Đỉnh / gộp phiếu
# ----------------------------------------------------------------------
def _peaks(score_map: np.ndarray, count: int = 3, min_gap: int = 10) -> List[Tuple[float, int, int]]:
    """Lấy `count` đỉnh tách biệt (non-maximum suppression)."""
    if score_map is None or score_map.size == 0:
        return []
    work = score_map.astype(np.float64).copy()
    peaks: List[Tuple[float, int, int]] = []
    for _ in range(max(0, count)):
        index = int(np.argmax(work))
        value = float(work.ravel()[index])
        if not np.isfinite(value):
            break
        y, x = np.unravel_index(index, work.shape)
        peaks.append((value, int(x), int(y)))
        work[max(0, y - min_gap):y + min_gap + 1, max(0, x - min_gap):x + min_gap + 1] = -np.inf
    return peaks


def _rank_candidates(
    maps: Dict[str, List[Tuple[float, int, int]]],
    weights: Dict[str, float],
    bucket: int = 8,
) -> List[Dict]:
    """Gộp phiếu theo trục x: vị trí được nhiều chiến lược chỉ vào thì xếp trước."""
    votes: Dict[int, Dict] = {}
    for name, peaks in maps.items():
        weight = float(weights.get(name, 0.0))
        if weight <= 0:
            continue
        for rank, (z, x, y) in enumerate(peaks[:3]):
            if z <= 0:
                continue
            slot = votes.setdefault(
                x // bucket,
                {"x": int(x), "y": int(y), "names": set(), "score": 0.0, "z": 0.0},
            )
            slot["score"] += weight * (1.0 + z) / (1.0 + rank)
            slot["z"] += weight * z
            slot["names"].add(name)
    ordered = sorted(votes.values(), key=lambda d: (-len(d["names"]), -d["score"], -d["z"]))
    for slot in ordered:
        slot["support"] = len(slot["names"])
        slot["strategy"] = "+".join(sorted(slot["names"]))
    return ordered


# ----------------------------------------------------------------------
# Xoay phương án giữa các lượt thử
# ----------------------------------------------------------------------
_tried_positions: Dict[str, List[Tuple[int, int]]] = {}


def reset_tried_positions() -> None:
    """Xoá lịch sử phương án đã thử (mỗi mẻ chạy mới)."""
    _tried_positions.clear()


def _pick_untried(puzzle_gray: np.ndarray, ranked: Sequence[Dict], gap: int = 10) -> Dict:
    """
    Chọn phương án tốt nhất CHƯA THỬ cho cùng một ảnh nền.

    Lưu ý thực tế: mỗi lần kéo sai Shopee cấp captcha MỚI, nên cơ chế này chỉ có tác dụng
    khi ảnh nền không đổi (đã gặp). Nó không thay thế được cho việc chọn đúng ngay lượt đầu.
    """
    signature = hashlib.md5((puzzle_gray // 8).astype(np.uint8).tobytes()).hexdigest()[:16]
    tried = _tried_positions.setdefault(signature, [])
    for cand in ranked:
        if all(abs(cand["x"] - tx) > gap for tx, _ty in tried):
            tried.append((int(cand["x"]), int(cand["y"])))
            return cand
    best = dict(ranked[0])
    best["note"] = "hết phương án mới"
    return best


# ----------------------------------------------------------------------
# API chính
# ----------------------------------------------------------------------
def _resize_piece(mask: np.ndarray, gray: np.ndarray, scale: float):
    """Đổi tỉ lệ mảnh ghép về cùng một kích thước."""
    if abs(scale - 1.0) < 1e-3:
        return mask, gray
    h, w = gray.shape
    nh, nw = max(8, int(round(h * scale))), max(8, int(round(w * scale)))
    gray_img = Image.fromarray(np.clip(gray, 0, 255).astype(np.uint8))
    mask_img = Image.fromarray((np.clip(mask, 0, 1) * 255).astype(np.uint8))
    return (
        np.asarray(mask_img.resize((nw, nh), Image.BILINEAR), dtype=np.float64) / 255.0,
        np.asarray(gray_img.resize((nw, nh), Image.BILINEAR), dtype=np.float64),
    )


def solve_local(
    piece_image,
    puzzle_image,
    strategies: Sequence[str] = _DEFAULT_STRATEGIES,
    scales: Sequence[float] = _DEFAULT_SCALES,
    min_confidence: float = 1.5,
    use_continuity: bool = True,
    continuity_margin: float = 0.10,
    weights: Optional[Dict[str, float]] = None,
    rotate: bool = True,
    y_hint: Optional[int] = None,
    y_band: int = 6,
    rank_mode: str = "z",
) -> Optional[LocalSolution]:
    """
    Giải captcha slider tại máy.

    Trả `LocalSolution` nếu tìm được phương án, ngược lại None.

    - `min_confidence`: ngưỡng z tối thiểu của đỉnh thắng (mặc định 1.5).
    - `rank_mode`: "support" xếp theo (số chiến lược đồng ý, z) — mặc định, có bằng chứng
      trên captcha sống; "z" xếp thuần theo z (cách cũ, để so sánh A/B).
    - `rotate`: bỏ qua phương án đã kéo cho cùng ảnh nền.
    - `y_hint`: giới hạn dải y — đã thử, KHÔNG giúp (25% vs 39%), để trống.
    - `use_continuity` / `continuity_margin`: giữ cho tương thích chữ ký cũ, không dùng.
    """
    piece_img = _load_image(piece_image)
    puzzle_img = _load_image(puzzle_image)
    if piece_img is None or puzzle_img is None:
        return None

    puzzle_gray = np.asarray(puzzle_img.convert("L"), dtype=np.float64)
    puzzle_rgb = np.asarray(puzzle_img.convert("RGB"), dtype=np.float64)
    base_mask, base_gray = _piece_from_image(piece_img)
    if base_mask.size == 0 or base_mask.sum() < 16:
        return None

    weight_map = dict(_DEFAULT_WEIGHTS)
    if weights:
        weight_map.update({k: float(v) for k, v in weights.items()})

    per_strategy: Dict[str, List[Tuple[float, int, int]]] = {}
    ncc_peaks: List[Tuple[float, int, int]] = []
    piece_wh = (int(base_mask.shape[1]), int(base_mask.shape[0]))

    for scale in scales:
        mask, piece_gray = _resize_piece(base_mask, base_gray, float(scale))
        if mask.shape[0] >= puzzle_gray.shape[0] or mask.shape[1] >= puzzle_gray.shape[1]:
            continue
        inner = _erode(mask > 0.45, 1)
        if inner.sum() < 16:
            inner = mask > 0.45

        fields = {
            "hole_smooth": (-_field_hf(puzzle_gray), 10),
            "hole_flat": (-_field_lstd(puzzle_gray), 8),
            "hole_dark": (_field_dark(puzzle_gray), 8),
        }
        if "hole_outline" in strategies:
            outline = _strategy_hole_outline(puzzle_gray, mask)
            if outline is not None and outline.size:
                for z, x, y in _peaks(outline, 3, 10):
                    per_strategy.setdefault("hole_outline", []).append((z, x, y))

        for name in ("hole_smooth", "hole_flat", "hole_dark"):
            if name not in strategies:
                continue
            field, ring = fields[name]
            score = _shape_match(field, inner, ring)
            if score is None:
                continue
            for z, x, y in _peaks(score, 3, 10):
                per_strategy.setdefault(name, []).append((z, x, y))

        if "signed_normal" in strategies:
            signed = _strategy_signed_normal(puzzle_gray, mask)
            if signed is not None and signed.size:
                for z, x, y in _peaks(signed, 3, 10):
                    per_strategy.setdefault("signed_normal", []).append((z, x, y))

        if "hole_continuity" in strategies:
            continuity = _continuity_map(puzzle_rgb, mask)
            if continuity is not None and continuity.size:
                for z, x, y in _peaks(continuity, 3, 10):
                    per_strategy.setdefault("hole_continuity", []).append((z, x, y))

        if "template_ncc" in strategies:
            ncc = _strategy_template_ncc(puzzle_gray, piece_gray, mask)
            if ncc is not None and ncc.size:
                raw = float(np.max(ncc))
                py, px = np.unravel_index(int(np.argmax(ncc)), ncc.shape)
                ncc_peaks.append((raw, int(px), int(py)))
                ncc_z = (ncc - float(ncc.mean())) / (float(ncc.std()) + _EPS)
                for z, x, y in _peaks(ncc_z, 3, 10):
                    per_strategy.setdefault("template_ncc", []).append((z, x, y))

        if "edge_shape" in strategies:
            edge = _strategy_edge_shape(puzzle_gray, mask)
            if edge is not None and edge.size:
                z = (edge - float(edge.mean())) / (float(edge.std()) + _EPS)
                for zz, x, y in _peaks(z, 2, 10):
                    per_strategy.setdefault("edge_shape", []).append((zz, x, y))

        if "border_ncc" in strategies:
            bncc = _strategy_border_ncc(puzzle_gray, piece_gray, mask)
            if bncc is not None and bncc.size:
                bz = (bncc - float(bncc.mean())) / (float(bncc.std()) + _EPS)
                for zz, x, y in _peaks(bz, 3, 10):
                    per_strategy.setdefault("border_ncc", []).append((zz, x, y))

        if "shape_iou" in strategies:
            siou = _strategy_shape_iou(puzzle_gray, mask)
            if siou is not None and siou.size:
                for zz, x, y in _peaks(siou, 4, 10):
                    per_strategy.setdefault("shape_iou", []).append((zz, x, y))

    if y_hint is not None:
        # Đã thử: không giúp. Giữ để thí nghiệm sau.
        lo, hi = int(y_hint) - int(max(2, y_band)), int(y_hint) + int(max(2, y_band))
        filtered = {name: [pk for pk in peaks if lo <= pk[2] <= hi] for name, peaks in per_strategy.items()}
        kept = {name: peaks for name, peaks in filtered.items() if peaks}
        if kept:
            per_strategy = kept

    if not per_strategy:
        return None

    trimmed = {name: sorted(peaks, reverse=True)[:4] for name, peaks in per_strategy.items()}
    fused = _rank_candidates(trimmed, weight_map)

    def _support_for(x: int) -> int:
        return 1 + sum(
            1 for name in ("hole_flat", "hole_dark", "template_ncc", "edge_shape", "hole_outline")
            if any(abs(px - x) <= 8 for _pz, px, _py in trimmed.get(name, []))
        )

    smooth_peaks = sorted(trimmed.get("hole_smooth", []), reverse=True)
    deduped: List[Tuple[float, int, int]] = []
    for z, x, y in smooth_peaks:
        if any(abs(x - px) <= 10 for _pz, px, _py in deduped):
            continue
        deduped.append((z, x, y))

    ranked: List[Dict] = []
    for z, x, y in deduped:
        ranked.append({"x": int(x), "y": int(y), "z": float(z), "score": float(z),
                       "support": _support_for(int(x)), "strategy": "hole_smooth",
                       "names": {"hole_smooth"}})
    if rank_mode == "support":
        ranked.sort(key=lambda item: (-item["support"], -item["z"]))
    elif rank_mode == "normal":
        normal_peaks = sorted(trimmed.get("signed_normal", []), reverse=True)

        def _normal_score(x: int) -> float:
            best = -9.9
            for nz, nx_, _ny_ in normal_peaks:
                if abs(nx_ - x) <= 8 and nz > best:
                    best = nz
            return best

        ranked.sort(key=lambda item: (-_normal_score(item["x"]), -item["z"]))
    elif rank_mode == "continuity":
        cont_peaks = sorted(trimmed.get("hole_continuity", []), reverse=True)

        def _cont_score(x: int) -> float:
            best = -9.9
            for cz, cx, _cy in cont_peaks:
                if abs(cx - x) <= 8 and cz > best:
                    best = cz
            return best

        ranked.sort(key=lambda item: (-_cont_score(item["x"]), -item["z"]))
    for item in fused:
        if any(abs(item["x"] - got["x"]) <= 8 for got in ranked):
            continue
        ranked.append(item)

    # Pixel-level re-rank: contrast (hole darker than surround) + boundary gradient + smoothness.
    if len(ranked) >= 2:
        _bm = (base_mask > 0.5).astype(np.float64)
        _bm_neg = 1.0 - _bm
        _ph, _pw = int(base_mask.shape[0]), int(base_mask.shape[1])
        _ih, _iw = int(puzzle_gray.shape[0]), int(puzzle_gray.shape[1])
        _boundary = (_dilate(base_mask > 0.5, 2).astype(np.float64) - _bm)
        _n_bdry = float(_boundary.sum())
        _n_in = float(_bm.sum())
        _n_out = float(_bm_neg.sum())

        def _combined_score(item_x: int, item_y: int) -> float:
            x0 = max(0, item_x)
            x1 = min(_iw, x0 + _pw)
            y0 = max(0, item_y)
            y1 = min(_ih, y0 + _ph)
            if x1 - x0 < _pw // 2 or y1 - y0 < _ph:
                return 0.0
            crop = puzzle_gray[y0:y1, x0:x1].astype(np.float64)
            if crop.shape != (_ph, _pw):
                padded = np.zeros((_ph, _pw), dtype=np.float64)
                padded[:crop.shape[0], :crop.shape[1]] = crop
                crop = padded
            contrast = 0.0
            if _n_in > 0 and _n_out > 0:
                mean_in = float((crop * _bm).sum()) / _n_in
                mean_out = float((crop * _bm_neg).sum()) / _n_out
                denom = mean_out + mean_in
                if denom > 1e-6:
                    contrast = (mean_out - mean_in) / denom
            bdry = 0.0
            if _n_bdry >= 5:
                gy, gx = np.gradient(crop)
                gmag = np.hypot(gx, gy)
                bdry = float((gmag * _boundary).sum()) / _n_bdry / 30.0
            smooth = 0.0
            if _n_in > 0:
                e_x2 = float(((crop ** 2) * _bm).sum()) / _n_in
                mean_in_v = float((crop * _bm).sum()) / _n_in
                var_in = max(0.0, e_x2 - mean_in_v ** 2)
                smooth = 1.0 / (1.0 + var_in / 400.0)
            return contrast + bdry + smooth * 0.4

        ranked.sort(key=lambda item: -_combined_score(item["x"], item["y"]))

    # NCC rất mạnh = mảnh được CẮT từ nền -> tin ngay.
    # Hạ ngưỡng 0.85→0.70: Shopee compress ảnh nên NCC thật hiếm đạt 0.85.
    strong_ncc = max(ncc_peaks, default=None)
    if strong_ncc is not None and strong_ncc[0] >= 0.70:
        raw, sx, sy = strong_ncc
        logger.debug("template_ncc mạnh (%.2f) tại x=%s — chọn thẳng", raw, sx)
        return LocalSolution(
            x=int(sx), y=int(sy), strategy="template_ncc@%.2f" % raw,
            score=float(raw), confidence=float(raw),
            candidates=[Candidate("template_ncc", int(sx), int(sy), float(raw), float(raw), 1)],
            piece_size=piece_wh, puzzle_size=(puzzle_gray.shape[1], puzzle_gray.shape[0]),
            note="ncc manh",
        )

    if not ranked:
        return None

    winner = _pick_untried(puzzle_gray, ranked) if rotate else dict(ranked[0])

    candidates = [
        Candidate(
            strategy=str(item.get("strategy", "?")),
            x=int(item["x"]),
            y=int(item["y"]),
            score=float(item.get("score", 0.0)),
            confidence=float(item.get("z", 0.0)),
            support=int(item.get("support", 0)),
        )
        for item in ranked[:8]
    ]

    confidence = float(winner.get("z", 0.0))
    if confidence < float(min_confidence):
        logger.debug("local: đỉnh yếu (z=%.2f < %.2f) -> bỏ", confidence, min_confidence)
        return None

    return LocalSolution(
        x=int(winner["x"]),
        y=int(winner["y"]),
        strategy="%s[%d]" % (winner.get("strategy", "?"), int(winner.get("support", 0))),
        score=float(winner.get("score", 0.0)),
        confidence=confidence,
        candidates=candidates,
        piece_size=piece_wh,
        puzzle_size=(puzzle_gray.shape[1], puzzle_gray.shape[0]),
        note=str(winner.get("note", "")),
    )


def annotate(puzzle_image, solution: LocalSolution):
    """Vẽ khung vị trí tìm được lên ảnh nền để soi bằng mắt."""
    from PIL import ImageDraw

    image = _load_image(puzzle_image)
    if image is None:
        return None
    draw = ImageDraw.Draw(image)
    w, h = solution.piece_size
    draw.rectangle([solution.x, solution.y, solution.x + w, solution.y + h], outline=(0, 255, 0), width=2)
    for cand in solution.candidates[1:4]:
        draw.rectangle([cand.x, cand.y, cand.x + w, cand.y + h], outline=(255, 200, 0), width=1)
    return image


def summarise(solution: Optional[LocalSolution]) -> str:
    """Chuỗi mô tả ngắn để log."""
    if solution is None:
        return "local: không tìm được phương án"
    top = ", ".join(
        "%s=%.1f(x=%d,sup=%d)" % (c.strategy, c.confidence, c.x, c.support)
        for c in solution.candidates[:3]
    )
    return "local: x=%d y=%d [%s] z=%.1f | top: %s" % (
        solution.x, solution.y, solution.strategy, solution.confidence, top
    )
