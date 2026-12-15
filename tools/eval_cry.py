"""
eval_cry.py — 울음 판별기를 실제 녹음으로 채점합니다.

합성 신호로 통과하는 건 당연합니다. 실제 소리에서 **울음과 헷갈리는 소리를
얼마나 구분하는지** 숫자로 내는 게 이 도구의 목적입니다.
시연에서 "말소리와 구분됩니까" 라는 질문에 이 표로 답하면 됩니다.

    python tools/eval_cry.py              # dataset/ 전체 채점
    python tools/eval_cry.py --sweep      # 임계값을 훑어 최적점 찾기
    python tools/eval_cry.py --dir 내폴더

폴더 구조
    dataset/
      cry/      울음            (양성)
      noncry/   웃음·기침·발소리 (음성)  ← ESC-50 에서 받아둔 것
      speech/   말소리           (음성)  ← 직접 녹음해 넣으세요

ESC-50 파일이면 `esc50.csv` 를 읽어 소리 종류별로 나눠 보여줍니다.
"""

import argparse
import csv
import os
import sys
import wave

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cry_detect import CryDetector, run_detector, TH_OPEN, bar   # noqa: E402

POS_DIRS = ("cry",)
NEG_DIRS = ("noncry", "speech")


def read_wav(path):
    """16bit WAV 를 (int16 모노, 샘플레이트) 로. 다채널이면 첫 채널."""
    with wave.open(path, "rb") as w:
        sw, ch, sr, n = w.getsampwidth(), w.getnchannels(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if sw != 2:
        raise ValueError(f"16bit 가 아닙니다 (sampwidth={sw})")
    a = np.frombuffer(raw, dtype="<i2")
    if ch > 1:
        a = a[::ch]
    return a, sr


def esc50_labels(root):
    """esc50.csv 가 있으면 {파일명: 소리종류} 를 돌려줍니다."""
    path = os.path.join(root, "esc50.csv")
    if not os.path.isfile(path):
        return {}
    out = {}
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            out[row["filename"]] = row["category"]
    return out


def score_file(path, model=None):
    """파일 하나를 흘려 넣고 최고 점수와 판정을 돌려줍니다."""
    x, sr = read_wav(path)
    if x.size < sr // 10:
        return None
    det = CryDetector(sr=sr, model=model)
    res = run_detector(det, x.astype(np.float32))
    if not res:
        return None
    best = max(res, key=lambda r: r["score"])
    return {
        "max": float(best["score"]),
        "cry": any(r["is_cry"] for r in res),
        "f0": float(best["f0"]),
        "band": float(best["band_ratio"]),
        "per": float(best["periodicity"]),
        "reason": best["reason"],
        "nwin": len(res),
    }


def collect(root, model):
    """dataset/ 밑을 돌며 파일마다 점수를 매깁니다."""
    labels = esc50_labels(root)
    items = []
    for d in POS_DIRS + NEG_DIRS:
        folder = os.path.join(root, d)
        if not os.path.isdir(folder):
            continue
        files = sorted(f for f in os.listdir(folder) if f.lower().endswith(".wav"))
        for i, fn in enumerate(files, 1):
            sys.stdout.write(f"\r채점 중… {d}/{fn[:28]:<28} ({i}/{len(files)})")
            sys.stdout.flush()
            try:
                s = score_file(os.path.join(folder, fn), model)
            except Exception as e:                      # 깨진 파일은 건너뜁니다
                print(f"\n  [건너뜀] {fn}: {e}")
                continue
            if s is None:
                continue
            s["file"], s["dir"] = fn, d
            s["kind"] = labels.get(fn, d)
            s["pos"] = d in POS_DIRS
            items.append(s)
    sys.stdout.write("\r" + " " * 70 + "\r")
    return items


def metrics(items, th):
    """임계값 th 에서의 혼동 행렬."""
    tp = sum(1 for s in items if s["pos"] and s["max"] >= th)
    fn = sum(1 for s in items if s["pos"] and s["max"] < th)
    fp = sum(1 for s in items if not s["pos"] and s["max"] >= th)
    tn = sum(1 for s in items if not s["pos"] and s["max"] < th)
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    return tp, fn, fp, tn, prec, rec, f1


def main():
    ap = argparse.ArgumentParser()
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--dir", default=os.path.join(here, "dataset"))
    ap.add_argument("--model", help="YAMNet 모델 경로 (없으면 규칙 기반만)")
    ap.add_argument("--sweep", action="store_true", help="임계값 훑기")
    ap.add_argument("--th", type=float, default=TH_OPEN)
    args = ap.parse_args()

    root = args.dir
    if not os.path.isdir(root):
        print(f"폴더가 없습니다: {root}")
        print("dataset/fetch.sh 를 먼저 돌려 ESC-50 클립을 받으세요.")
        return 1

    items = collect(root, args.model)
    if not items:
        print("채점할 WAV 가 없습니다.")
        return 1

    pos = [s for s in items if s["pos"]]
    neg = [s for s in items if not s["pos"]]
    th = args.th

    print(f"\n울음 판별 채점 — {root}   임계값 {th:.2f}\n")

    # ── 양성 ──
    hit = [s for s in pos if s["max"] >= th]
    miss = [s for s in pos if s["max"] < th]
    print(f"[울음]  {len(pos)}개 중 {len(hit)}개 검출  "
          f"= {100.0 * len(hit) / max(1, len(pos)):.1f}%")
    for s in sorted(miss, key=lambda s: s["max"])[:5]:
        print(f"    못 잡음  {s['file'][:34]:<34} {s['max']:.2f}  {s['reason']}")

    # ── 음성 ──
    print(f"\n[울음 아님]  {len(neg)}개 중 {sum(1 for s in neg if s['max'] >= th)}개 오경보  "
          f"= {100.0 * sum(1 for s in neg if s['max'] >= th) / max(1, len(neg)):.1f}%")

    kinds = {}
    for s in neg:
        k = kinds.setdefault(s["kind"], [0, 0])
        k[1] += 1
        if s["max"] >= th:
            k[0] += 1
    print("\n    소리 종류별 오경보")
    for k, (bad, tot) in sorted(kinds.items(), key=lambda kv: -kv[1][0] / max(1, kv[1][1])):
        r = bad / max(1, tot)
        mark = "  ← 제일 헷갈림" if r == max(b / max(1, t) for b, t in kinds.values()) and bad else ""
        print(f"      {k:<18} {bad:>3}/{tot:<3} {100 * r:>5.1f}%  {bar(r, 14)}{mark}")

    worst = sorted([s for s in neg if s["max"] >= th], key=lambda s: -s["max"])[:5]
    if worst:
        print("\n    점수가 높았던 오경보 (들어보세요)")
        for s in worst:
            print(f"      {s['kind']:<14} {s['file'][:30]:<30} {s['max']:.2f}  "
                  f"F0 {s['f0']:.0f}Hz 대역 {s['band']:.2f} 주기 {s['per']:.2f}")

    # ── 혼동 행렬 ──
    tp, fn, fp, tn, prec, rec, f1 = metrics(items, th)
    print(f"\n혼동 행렬 (임계값 {th:.2f})")
    print("                판정:울음   판정:아님")
    print(f"    실제 울음     {tp:>6}      {fn:>6}")
    print(f"    실제 아님     {fp:>6}      {tn:>6}")
    print(f"\n    정밀도 {prec:.3f}   재현율 {rec:.3f}   F1 {f1:.3f}")

    # ── 임계값 훑기 ──
    if args.sweep:
        print("\n임계값 훑기 (파일 최고 점수 기준)")
        print("    임계   재현율  오경보율    F1")
        best = (0.0, None)
        for t in [i / 20.0 for i in range(4, 20)]:
            tp, fn, fp, tn, prec, rec, f1 = metrics(items, t)
            far = fp / max(1, fp + tn)
            cur = "  ← 지금" if abs(t - th) < 1e-9 else ""
            if f1 > best[0]:
                best = (f1, t)
            print(f"    {t:.2f}   {rec:.3f}    {far:.3f}   {f1:.3f}{cur}")
        print(f"\n    F1 이 가장 높은 임계값: {best[1]:.2f}  (F1 {best[0]:.3f})")
        print("    cry_detect.py 의 TH_OPEN 을 이 값으로 바꾸면 됩니다.")

    if not any(s["dir"] == "speech" for s in items):
        print("\n⚠ speech/ 폴더가 비어 있습니다.")
        print("  말소리와의 구분이 이번 채점에 안 들어갔습니다.")
        print("  교실에서 아이들·선생님 말소리를 녹음해 dataset/speech/ 에 넣고 다시 돌리세요.")
        print("  시연에서 지적받을 수 있는 부분이라 이 숫자가 꼭 필요합니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
