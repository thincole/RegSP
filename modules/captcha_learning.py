"""
Nhật ký học của solver captcha + nhãn lấy từ chính các lượt kéo THẬT.

Mỗi lượt kéo ghi một dòng JSONL trong `logs/captcha_labels.jsonl`:

  {"kind":"attempt", "id":…, "mask":…, "bg":…, "x":…, "y":…, "strategy":…,
   "conf":…, "moved":…, "source":…, "cands":[[x,z,strategy],…],
   "drag":…, "ratio":…, "turn":n}

Khi biết kết quả:

  {"kind":"outcome", "id":…, "ok":true/false, "x_true": …}

`x_true` chỉ có khi Shopee chấp nhận lượt đó: lúc ấy vị trí mảnh ghép lúc thả chính là
đáp án đúng (±5px). Từ một lượt đúng, **toàn bộ** danh sách `cands` của lượt đó trở
thành mẫu có nhãn — nên một lượt thắng cho biết cả 6 phương án đúng/sai, không chỉ một.

Vì sao cần `cands`: trước đây nhật ký chỉ lưu phương án được chọn, nên phải thắng nhiều
lượt mới đủ dữ liệu để so chiến lược. Lưu cả danh sách thì mỗi lượt thắng là một mẫu
đánh giá đầy đủ cho hit@k.

API giữ nguyên chữ ký cũ để các call site hiện có không phải sửa.
"""
import json
import os
import threading
import time
from typing import Dict, List, Optional

import config

_LABELS_PATH = os.path.join(
    getattr(config, "APP_DIR", os.getcwd()), getattr(config, "LOG_DIR", "logs"),
    "captcha_labels.jsonl",
)
_local = threading.local()
TOLERANCE = 6


def _append(record: Dict) -> None:
    try:
        os.makedirs(os.path.dirname(_LABELS_PATH), exist_ok=True)
        with open(_LABELS_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def record_attempt(
    mask_path: str,
    bg_path: str,
    x: int,
    y: int,
    strategy: str,
    confidence: float,
    moved: Optional[float],
    source: str,
    candidates: Optional[List] = None,
    drag_px: Optional[float] = None,
    ratio: Optional[float] = None,
    turn: Optional[int] = None,
    note: str = "",
) -> str:
    """Ghi một lượt kéo và nhớ id của lượt này cho thread hiện tại."""
    attempt_id = f"{int(time.time() * 1000)}-{os.getpid()}"
    _local.last_id = attempt_id
    _local.last_x = int(x)
    cands = []
    for item in candidates or []:
        try:
            if isinstance(item, dict):
                cands.append([int(item.get("x", -1)), round(float(item.get("z", 0.0)), 2),
                              str(item.get("strategy", ""))])
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                cands.append([int(item[0]), round(float(item[1]), 2),
                              str(item[2]) if len(item) > 2 else ""])
        except Exception:
            continue
    _append(
        {
            "kind": "attempt",
            "id": attempt_id,
            "t": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mask": os.path.basename(mask_path or ""),
            "bg": os.path.basename(bg_path or ""),
            "x": int(x),
            "y": int(y),
            "strategy": strategy,
            "conf": round(float(confidence), 3),
            "moved": None if moved is None else round(float(moved), 1),
            "source": source,
            "cands": cands,
            "drag": None if drag_px is None else round(float(drag_px), 1),
            "ratio": None if ratio is None else round(float(ratio), 3),
            "turn": turn,
            "note": note,
        }
    )
    return attempt_id


def mark_outcome(ok: bool, x_true: Optional[float] = None) -> Optional[str]:
    """
    Ghi kết quả cho lượt vừa kéo của thread hiện tại.

    `x_true` = vị trí mảnh ghép (pixel ảnh nền) lúc Shopee chấp nhận; bỏ trống thì
    nhãn được suy ra từ `x` của lượt đó.
    """
    attempt_id = getattr(_local, "last_id", None)
    if not attempt_id:
        return None
    resolved = x_true
    if resolved is None and ok:
        resolved = getattr(_local, "last_x", None)
    _append(
        {
            "kind": "outcome",
            "id": attempt_id,
            "ok": bool(ok),
            "x_true": None if resolved is None else round(float(resolved), 1),
        }
    )
    _local.last_id = None
    _local.last_x = None
    return attempt_id


def load_records() -> List[Dict]:
    if not os.path.exists(_LABELS_PATH):
        return []
    out = []
    try:
        with open(_LABELS_PATH, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        pass
    return out


def build_dataset() -> List[Dict]:
    """Ghép attempt + outcome thành danh sách mẫu đã có kết quả."""
    records = load_records()
    attempts: Dict[str, Dict] = {}
    outcomes: Dict[str, Dict] = {}
    for rec in records:
        if rec.get("kind") == "attempt":
            attempts[rec.get("id")] = rec
        elif rec.get("kind") == "outcome":
            outcomes[rec.get("id")] = rec

    dataset = []
    for attempt_id, attempt in attempts.items():
        outcome = outcomes.get(attempt_id)
        if outcome is None:
            continue
        item = dict(attempt)
        item["ok"] = bool(outcome.get("ok"))
        item["x_true"] = outcome.get("x_true")
        dataset.append(item)
    dataset.sort(key=lambda r: r.get("t", ""))
    return dataset


def confirmed_labels() -> List[Dict]:
    """
    Bộ nhãn dương tính thật: mỗi lượt Shopee chấp nhận là một (ảnh, x đúng).

    Đây là thứ dùng để đo hit@k của solver trên dữ liệu thật, không phải dữ liệu dựng.
    """
    labels = []
    for item in build_dataset():
        if not item.get("ok"):
            continue
        x_true = item.get("x_true")
        if x_true is None:
            continue
        labels.append(
            {
                "mask": item.get("mask"),
                "bg": item.get("bg"),
                "x_true": float(x_true),
                "x_attempt": int(item.get("x", -1)),
                "strategy": item.get("strategy"),
                "cands": item.get("cands") or [],
                "t": item.get("t"),
            }
        )
    return labels


def strategy_scores() -> Dict[str, Dict[str, int]]:
    """
    Đếm đúng/sai theo chiến lược trên các lượt đã có kết quả.

    Một lượt FAIL cũng là dữ liệu: phương án đã kéo sai, và mọi phương án trùng vị trí
    với nó đều sai. Dùng để hạ ưu tiên chiến lược hay đoán vào cùng một chỗ.
    """
    scores: Dict[str, Dict[str, int]] = {}
    for item in build_dataset():
        # Lượt kéo hỏng (mảnh ghép không dịch) không nói gì về chất lượng phương án:
        # toạ độ có thể đúng mà cú kéo sai. Đếm nó là miss sẽ dạy solver sai.
        if item.get("note") == "drag-fail":
            continue
        cands = item.get("cands") or []
        if not cands:
            cands = [[item.get("x", -1), item.get("conf", 0.0), item.get("strategy", "")]]
        x_true = item.get("x_true")
        for entry in cands:
            try:
                cx = int(entry[0]); name = str(entry[2] or "?")
            except Exception:
                continue
            bucket = scores.setdefault(name, {"hit": 0, "miss": 0})
            if item.get("ok") and x_true is not None and abs(cx - float(x_true)) <= TOLERANCE:
                bucket["hit"] += 1
            elif not item.get("ok"):
                bucket["miss"] += 1
    return scores


def priors() -> Dict[str, float]:
    """
    Trọng số chiến lược suy ra từ dữ liệu thật.

    Chưa đủ mẫu (dưới 10 lượt có kết quả) thì trả {} để solver dùng trọng số mặc định —
    thà không học còn hơn học từ 3 lượt.
    """
    dataset = build_dataset()
    if len(dataset) < 10:
        return {}
    scores = strategy_scores()
    out: Dict[str, float] = {}
    for name, bucket in scores.items():
        total = bucket["hit"] + bucket["miss"]
        if total < 4:
            continue
        rate = bucket["hit"] / total
        out[name] = round(0.3 + 1.2 * rate, 3)
    return out


def summarise() -> str:
    """Báo cáo nhanh: bao nhiêu lượt, bao nhiêu nhãn đúng, chiến lược nào ăn."""
    dataset = build_dataset()
    labels = confirmed_labels()
    lines = [f"Nhật ký: {_LABELS_PATH}"]
    lines.append(f"  lượt đã có kết quả : {len(dataset)}")
    lines.append(f"  lượt Shopee nhận   : {len(labels)}")
    if labels:
        lines.append("  nhãn x (10 lượt cuối): " + ", ".join(f"{d['x_true']:.0f}" for d in labels[-10:]))
    scores = strategy_scores()
    if scores:
        lines.append("  theo chiến lược:")
        for name, bucket in sorted(scores.items(), key=lambda kv: -(kv[1]["hit"])):
            total = bucket["hit"] + bucket["miss"]
            if total == 0:
                continue
            lines.append(f"    {name:28} {bucket['hit']:3}/{total:<3} {100*bucket['hit']/total:5.1f}%")
    weights = priors()
    if weights:
        lines.append("  trọng số đề xuất: " + json.dumps(weights, ensure_ascii=False))
    return "\n".join(lines)


if __name__ == "__main__":
    print(summarise())
