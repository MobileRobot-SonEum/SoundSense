"""
check_array.py — 어레이가 제대로 달렸는지 녹음만 보고 확인합니다.

각도를 믿기 전에 이걸 먼저 돌리세요. 방향 계산은 네 마이크가 **어디에 있고
어느 채널인지**를 전제로 하는데, 그 전제가 틀리면 각도는 그럴듯한 쓰레기가 됩니다.

    python tools/check_array.py data/*.wav
    python tools/check_array.py data/ --spacing 15

정답 각도가 없어도 됩니다. 물리 법칙만으로 확인할 수 있습니다.

## 무엇을 보는가

정사각 배치에서 ①② 와 ③④ 는 **같은 좌우 축**입니다. 그러니 어떤 방향에서
소리가 와도 τ12 와 τ34 는 거의 같아야 합니다. ①③ 과 ②④ 도 마찬가지입니다.
그리고 어떤 시간차도 **마이크 간격 ÷ 음속**을 넘을 수 없습니다.

    15cm, 48kHz  →  축 쌍 최대 ±21.0 샘플

이 셋 중 하나라도 깨지면 각도를 계산해도 의미가 없습니다.

## 채널 순서까지 찾아 줍니다

배선을 바꿔 꽂았을 수 있습니다. 24가지 순서를 전부 넣어 보고 **물리적으로
가장 말이 되는 순서**를 알려 줍니다. 지금 순서가 1등이 아니면 배선이 틀린 겁니다.
"""

import argparse
import glob
import itertools
import os
import sys
import wave

import numpy as np

C_SOUND = 343.0
BAND_LO, BAND_HI = 300.0, 1500.0
SEARCH = 48          # 탐색 범위(샘플). 물리 한계보다 넉넉히 둬야 '한계 초과'가 보입니다
LIMIT_SLACK = 1.15   # 한계의 15% 까지는 측정 오차로 봐줍니다


def read4(path):
    with wave.open(path, "rb") as w:
        ch, sw, sr, n = (w.getnchannels(), w.getsampwidth(),
                         w.getframerate(), w.getnframes())
        raw = w.readframes(n)
    if sw != 2:
        raise ValueError(f"16bit 가 아닙니다 (sampwidth={sw})")
    if ch != 4:
        raise ValueError(f"4채널이 아닙니다 ({ch}채널)")
    return np.frombuffer(raw, "<i2").astype(np.float64).reshape(-1, 4), sr


def bandpass(y, sr):
    Y = np.fft.rfft(y)
    f = np.fft.rfftfreq(len(y), 1.0 / sr)
    Y[(f < BAND_LO) | (f > BAND_HI)] = 0
    return np.fft.irfft(Y, len(y))


def gcc_tau(a, b, maxlag):
    """GCC-PHAT 으로 시간차(샘플)와 봉우리 선명도를 구합니다."""
    n = 1 << int(np.ceil(np.log2(len(a) * 2)))
    A, B = np.fft.rfft(a, n), np.fft.rfft(b, n)
    cs = A * np.conj(B)
    mx = np.abs(cs).max()
    cs /= (np.abs(cs) + 0.02 * mx + 1e-20)      # 상대 epsilon
    r = np.fft.irfft(cs, n)
    r = np.concatenate([r[-maxlag:], r[:maxlag + 1]])
    p = int(np.argmax(r))
    sharp = float(r[p] / (np.mean(np.abs(r)) + 1e-12))
    if 0 < p < len(r) - 1:
        y1, y2, y3 = r[p - 1], r[p], r[p + 1]
        den = y1 - 2 * y2 + y3
        if abs(den) > 1e-12:
            p = p + 0.5 * (y1 - y3) / den
    return float(p - maxlag), sharp


def taus(ch):
    """여섯 쌍 전부. 키는 0-기준 인덱스."""
    out = {}
    for i, j in itertools.combinations(range(4), 2):
        out[(i, j)] = gcc_tau(ch[i], ch[j], SEARCH)
    return out


def score(t, limit):
    """작을수록 좋습니다. 같은 축 쌍의 불일치 + 한계 초과 벌점."""
    ax = abs(t[(0, 1)][0] - t[(2, 3)][0])       # ①② vs ③④  (좌우 축)
    ay = abs(t[(0, 2)][0] - t[(1, 3)][0])       # ①③ vs ②④  (앞뒤 축)
    over = sum(max(0.0, abs(t[k][0]) - limit * LIMIT_SLACK)
               for k in ((0, 1), (2, 3), (0, 2), (1, 3)))
    return ax + ay + 3.0 * over, ax, ay, over


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="+", help="4채널 WAV 파일 또는 폴더")
    ap.add_argument("--spacing", type=float, default=15.0, help="마이크 간격(cm)")
    ap.add_argument("--perm", action="store_true",
                    help="채널 순서 24가지를 전부 시험합니다")
    args = ap.parse_args()

    files = []
    for p in args.paths:
        files.extend(sorted(glob.glob(os.path.join(p, "*.wav")))
                     if os.path.isdir(p) else sorted(glob.glob(p)))
    if not files:
        print("WAV 를 못 찾았습니다.")
        return 1

    d = args.spacing / 100.0
    data, sr = [], None
    for p in files:
        try:
            x, s = read4(p)
        except Exception as e:
            print(f"  [건너뜀] {os.path.basename(p)}: {e}")
            continue
        sr = s
        ch = [bandpass(x[:, i] - x[:, i].mean(), s) for i in range(4)]
        data.append((os.path.basename(p), x, ch))
    if not data:
        return 1

    limit = d / C_SOUND * sr
    print(f"\n파일 {len(data)}개 · {sr}Hz · 간격 {args.spacing:.1f}cm")
    print(f"축 쌍 시간차의 물리 한계 = ±{limit:.1f} 샘플 "
          f"(±{d / C_SOUND * 1e6:.0f}µs)\n")

    # ── 채널별 레벨 ──
    print("채널별 레벨 (RMS)")
    lv = np.array([[np.sqrt(np.mean(x[:, i] ** 2)) for i in range(4)]
                   for _, x, _ in data])
    m = lv.mean(0)
    for i in range(4):
        rel = m[i] / (m.mean() + 1e-9)
        flag = ""
        if rel > 2.5:
            flag = "  ← 너무 큽니다. 이득이나 배선을 보세요"
        elif rel < 0.4:
            flag = "  ← 너무 작습니다. 구멍이 막혔거나 연결 불량"
        print(f"   {'①②③④'[i]}  {m[i]:8.1f}   평균 대비 {rel:4.2f}배{flag}")

    # ── 극성·중복 검사 ──
    # GCC-PHAT 은 봉우리의 최댓값을 찾습니다. 한 채널의 극성이 뒤집혀 있으면
    # 봉우리가 골짜기가 되어 엉뚱한 자리를 집습니다. 각도가 통째로 망가집니다.
    print("\n채널 건강 검사")
    # 극성은 **물리적으로 가능한 지연 안에서만** 봅니다. GCC-PHAT 이 찾아 준
    # 최적 지연에 맞춘 뒤 보면, 반전된 채널은 이미 엉뚱한 자리를 집은 뒤라
    # 상관이 양수로 나와 반전이 가려집니다.
    lim = int(np.ceil(limit * 1.2))
    cors = np.zeros((4, 4))
    tmat = {k: [] for k in itertools.combinations(range(4), 2)}
    for _, _, ch in data:
        norm = [c / (np.sqrt(np.sum(c * c)) + 1e-12) for c in ch]
        for i, j in itertools.combinations(range(4), 2):
            t, _ = gcc_tau(ch[i], ch[j], SEARCH)
            tmat[(i, j)].append(t)
            r = np.correlate(norm[i], norm[j], "full")
            mid = len(norm[j]) - 1
            w = r[max(0, mid - lim):mid + lim + 1]
            c = float(w[np.argmax(np.abs(w))])     # 부호를 살린 최대 상관
            cors[i, j] += c
            cors[j, i] += c
    cors /= max(1, len(data))

    flipped = []
    for i in range(4):
        others = [cors[i, j] for j in range(4) if j != i]
        if np.mean(others) < -0.15:
            flipped.append(i)
    if flipped:
        print("   ❌ 극성이 뒤집힌 채널: "
              + ", ".join("①②③④"[i] for i in flipped))
        print("      다른 채널과의 상관이 음수입니다. 파형이 위아래로 뒤집혀 있습니다.")
        print("      GCC-PHAT 은 봉우리를 찾는데 골짜기가 되어 각도가 망가집니다.")
        print("      펌웨어의 그 채널 부호·비트 정렬을 보세요. 배선 문제가 아닙니다.")
    else:
        print("   ✅ 극성 이상 없음")

    dup = []
    for i, j in itertools.combinations(range(4), 2):
        v = np.array(tmat[(i, j)])
        # 탐색 한계에 붙은 값(봉우리가 없는 경우)은 빼고 봅니다.
        v = v[np.abs(v) < SEARCH - 1]
        if len(v) < 3:
            continue
        # 표준편차는 이상치 하나에 휘둘립니다. 중앙값 기준 흔들림으로 봅니다.
        med = float(np.median(v))
        mad = float(np.median(np.abs(v - med)))
        if mad < 1.0 and abs(cors[i, j]) > 0.85:
            dup.append((i, j, med, mad, cors[i, j]))
    if dup:
        print("   ❌ 사실상 같은 신호인 쌍:")
        for i, j, m, s, c in dup:
            print(f"      {chr(9312+i)}{chr(9312+j)}  시간차가 항상 {m:+.2f}샘플 "
                  f"(흔들림 {s:.2f})  상관 {c:+.2f}")
        print("      진짜로 15cm 떨어져 있으면 소리 방향에 따라 ±"
              f"{limit:.0f}샘플 안에서 움직여야 합니다.")
        print("      한 마이크가 복제되고 있거나 둘이 같은 자리에 있습니다.")
    else:
        print("   ✅ 네 채널이 서로 다른 신호")

    # ── 파일별 일치도 ──
    print(f"\n{'파일':<22}{'τ12':>8}{'τ34':>8}{'차이':>7}"
          f"{'τ13':>8}{'τ24':>8}{'차이':>7}  한계초과")
    tot, bad = [], 0
    for name, _, ch in data:
        t = taus(ch)
        s, ax, ay, over = score(t, limit)
        tot.append((s, ax, ay))
        names = {(0, 1): "τ12", (2, 3): "τ34", (0, 2): "τ13", (1, 3): "τ24"}
        ov = "".join(n for k, n in names.items()
                     if abs(t[k][0]) > limit * LIMIT_SLACK)
        if ov:
            bad += 1
        print(f"{name[:21]:<22}{t[(0,1)][0]:+8.2f}{t[(2,3)][0]:+8.2f}{ax:7.2f}"
              f"{t[(0,2)][0]:+8.2f}{t[(1,3)][0]:+8.2f}{ay:7.2f}  {ov}")

    tot = np.array(tot)
    ax_m, ay_m = tot[:, 1].mean(), tot[:, 2].mean()
    print(f"\n같은 축 쌍 평균 불일치   좌우 {ax_m:5.2f}   앞뒤 {ay_m:5.2f} 샘플")
    print(f"한계를 넘은 파일        {bad} / {len(data)}")

    # ── 판정 ──
    print()
    if ax_m < 2.0 and ay_m < 2.0 and bad == 0:
        print("  ✅ 기하가 맞습니다. 각도를 믿어도 됩니다.")
        print("     남은 건 버스 오프셋 보정뿐입니다 — python tools/doa.py --calib")
    elif ax_m > 6.0 or ay_m > 6.0:
        print("  ❌ 같은 축 쌍이 서로 다른 값을 냅니다. 각도는 의미가 없습니다.")
        print("     ①② 와 ③④ 는 같은 좌우 축이라 거의 같아야 하는데 그렇지 않습니다.")
        print("     아래 중 하나입니다:")
        print("       · 채널 순서가 배선과 다릅니다      → --perm 으로 확인하세요")
        print("       · 마이크가 정사각으로 안 붙었습니다 → A4 템플릿으로 다시")
        print("       · 소리가 짧거나 잔향이 심합니다    → 가까이서 짧고 또렷한 소리로")
        print("       · 두 I2S 버스가 어긋났습니다       → 펌웨어 정렬 확인")
    else:
        print("  ⚠ 애매합니다. 각도가 나오긴 하지만 오차가 큽니다.")
        print("     더 또렷한 소리(박수 등)를 1~2m 거리에서 다시 녹음해 보세요.")

    # ── 채널 순서 찾기 ──
    if args.perm:
        print("\n채널 순서 24가지 — 점수가 낮을수록 물리적으로 말이 됩니다")
        res = []
        for pm in itertools.permutations(range(4)):
            ss = [score(taus([ch[k] for k in pm]), limit)[0] for _, _, ch in data]
            res.append((float(np.mean(ss)), pm))
        res.sort()
        cur = next(i for i, (_, pm) in enumerate(res) if pm == (0, 1, 2, 3))
        for rank, (s, pm) in enumerate(res[:5], 1):
            tag = "  ← 지금 순서" if pm == (0, 1, 2, 3) else ""
            lab = " ".join(f"{'①②③④'[k]}" for k in pm)
            print(f"   {rank}위  점수 {s:6.2f}   위치①②③④ ← 채널 {lab}{tag}")
        if cur == 0:
            print("\n   지금 순서가 1등입니다. 배선은 맞습니다.")
        else:
            best = res[0][1]
            print(f"\n   지금 순서는 {cur + 1}위입니다. 1등과 점수가 뚜렷이 다르면")
            print(f"   배선이 바뀐 것입니다. 1등 순서: 위치①②③④ 자리에 "
                  f"채널 {' '.join(str(k + 1) for k in best)} 번이 와야 합니다.")
    else:
        print("\n   채널 순서가 의심되면 --perm 을 붙여 다시 돌리세요.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
