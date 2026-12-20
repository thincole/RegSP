"""
Hiệu chỉnh bộ giải captcha LOCAL bằng ĐÁP ÁN THẬT thu được khi giải tay.

Đọc logs/captcha_labels.jsonl:
  - "attempt": lượt kéo (mask/bg/x/strategy/confidence)
  - "outcome": kết quả (ok, x_true) — x_true chỉ có khi Shopee NHẬN

Với mỗi ca có đáp án, chạy lại solver trên đúng cặp ảnh và so:
  - top-1 có đúng không (dung sai 4px)
  - nếu đúng thì confidence bao nhiêu; nếu sai thì confidence bao nhiêu
  -> chọn ngưỡng conf tối ưu (auto hoá mà vẫn an toàn)

    python calibrate_local_solver.py
    python calibrate_local_solver.py --tol 4 --min-samples 20
"""
import argparse
import json
import os
import sys

APP = os.path.dirname(os.path.abspath(__file__))
if APP not in sys.path:
    sys.path.insert(0, APP)

from PIL import Image

from modules import shopee_slider_local as ssl

LABELS = os.path.join(APP, "logs", "captcha_labels.jsonl")
SEARCH_DIRS = [
    os.path.join(APP, "logs", "captcha_corpus"),
    os.path.join(APP, "logs", "captcha_debug"),
]


def _find(name: str) -> str:
    """Tìm ảnh theo tên file (bỏ qua đường dẫn cũ trong labels, file có thể đã đổi chỗ)."""
    if not name:
        return ""
    clean = str(name).replace("\\", "/").split("/")[-1]
    for base in SEARCH_DIRS:
        path = os.path.join(base, clean)
        if os.path.exists(path):
            return path
    # quét sâu toàn bộ logs/ (phòng khi file nằm trong thư mục con khác)
    root = os.path.join(APP, "logs")
    for dirpath, _dirs, files in os.walk(root):
        if clean in files:
            return os.path.join(dirpath, clean)
    return ""


def load_ground_truth():
    attempts, outcomes = {}, {}
    with open(LABELS, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if rec.get("kind") == "attempt":
                attempts[rec.get("id")] = rec
            else:
                outcomes[rec.get("id")] = rec

    gt = []
    for oid, out in outcomes.items():
        if not out.get("ok"):
            continue
        x_true = out.get("x_true")
        if x_true is None:
            continue
        att = attempts.get(oid) or {}
        mask = att.get("mask") or ""
        bg = att.get("bg") or ""
        if not mask or not bg:
            continue
        mask_path, bg_path = _find(mask), _find(bg)
        if not mask_path or not bg_path:
            continue
        gt.append({
            "mask": mask_path,
            "bg": bg_path,
            "x_true": float(x_true),
            "strategy_logged": att.get("strategy"),
            "x_logged": att.get("x"),
        })
    return gt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tol", type=float, default=4.0, help="dung sai px coi là đúng")
    ap.add_argument("--min-samples", type=int, default=20, help="số ca tối thiểu để kết luận")
    args = ap.parse_args()

    gt = load_ground_truth()
    print(f"ca có ĐÁP ÁN THẬT: {len(gt)}")
    if not gt:
        raise SystemExit("Chưa có ca nào — chạy giải tay vài dòng rồi quay lại.")

    rows = []
    correct = 0
    for item in gt:
        try:
            piece = Image.open(item["mask"]).convert("RGBA")
            puzzle = Image.open(item["bg"]).convert("RGBA")
        except Exception:
            continue
        sol = ssl.solve_local(piece, puzzle, rotate=False)
        if sol is None:
            rows.append({**item, "x_pred": None, "conf": 0.0, "strategy": None, "ok": False})
            continue
        dx = abs(sol.x - item["x_true"])
        good = dx <= args.tol
        correct += good
        rows.append({
            **item,
            "x_pred": int(sol.x),
            "dx": round(dx, 1),
            "conf": float(sol.confidence),
            "strategy": sol.strategy,
            "ok": good,
        })

    ran = [r for r in rows if r.get("x_pred") is not None]
    if not ran:
        raise SystemExit("Không chạy được ca nào")

    acc = 100.0 * correct / len(ran)
    print(f"top-1 đúng (±{args.tol}px): {correct}/{len(ran)} = {acc:.1f}%")

    ok_confs = sorted(r["conf"] for r in ran if r["ok"])
    bad_confs = sorted(r["conf"] for r in ran if not r["ok"])
    if ok_confs:
        print(f"conf khi ĐÚNG : min {ok_confs[0]:.2f} | p50 {ok_confs[len(ok_confs)//2]:.2f} | max {ok_confs[-1]:.2f}")
    if bad_confs:
        print(f"conf khi SAI  : min {bad_confs[0]:.2f} | p50 {bad_confs[len(bad_confs)//2]:.2f} | max {bad_confs[-1]:.2f}")

    # quét ngưỡng: chọn ngưỡng cho tỉ lệ đúng cao nhất với tỉ lệ auto chấp nhận được
    print()
    print(f"{'ngưỡng':>7} | {'auto':>6} | {'đúng':>6} | {'tỉ lệ đúng khi auto':>20}")
    best = None
    for threshold in (0.0, 1.0, 1.5, 2.0, 2.5, 3.0, 3.2, 3.5, 4.0):
        auto = [r for r in ran if r["conf"] >= threshold]
        if not auto:
            continue
        good = sum(1 for r in auto if r["ok"])
        rate = 100.0 * good / len(auto)
        print(f"{threshold:7.1f} | {len(auto):6d} | {good:6d} | {rate:19.1f}%")
        if rate >= 90.0 and (best is None or len(auto) > best[1]):
            best = (threshold, len(auto), rate)

    print()
    if best and len(ran) >= args.min_samples:
        print(f"👉 Đề xuất: đặt CAPTCHA_LOCAL_MIN_CONFIDENCE={best[0]} "
              f"(auto {best[1]}/{len(ran)} ca, đúng {best[2]:.1f}%)")
    elif len(ran) < args.min_samples:
        print(f"⚠️ Mới có {len(ran)} ca (<{args.min_samples}) — chưa đủ để chốt ngưỡng, chạy tay thêm.")
    else:
        print("⚠️ Chưa có ngưỡng nào đạt >=90% đúng — cần thu thêm đáp án hoặc cải thuật toán.")

    top_bad = sorted([r for r in ran if not r["ok"]], key=lambda r: -r["conf"])[:5]
    if top_bad:
        print()
        print("ca SAI mà tự tin cao (cần soi):")
        for r in top_bad:
            print(f"  {os.path.basename(r['mask'])[:34]:34} đoán {r['x_pred']:>3} cần {int(r['x_true']):>3} "
                  f"| conf {r['conf']:.2f} | {r['strategy']}")


if __name__ == "__main__":
    main()
