"""
doa.py — 4채널 마이크 어레이로 소리 방향(방위각) 계산

KinderMicArray 노드가 UDP 로 보내는 4채널 PCM 을 받아 GCC-PHAT 로 각도를 냅니다.

    python doa.py                         # 받으면서 각도 계산
    python doa.py --calib                 # ⚠️ 버스 간 보정 (소리를 정면에 두고)
    python doa.py --save rec              # 버스트를 4채널 WAV 로도 저장
    python doa.py --wav rec/burst.wav     # 저장한 WAV 로 오프라인 재분석
    python doa.py --window both           # onset 창 vs 전체 창 각도 비교
    python doa.py --mask none             # 하모닉 가중 끄기

실행 중 키
    s  노드를 STREAM 으로 (지금 바로 전송)
    a  노드를 AUTO 으로 (게이트 열릴 때만)
    q  종료

numpy 는 필수, scipy 는 있으면 대역통과가 더 깔끔해집니다(없어도 돕니다).
같은 폴더에 cry_detect.py 가 있으면 울음으로 판정된 버스트만 계산하고, 그 판별기가
추정한 F0 로 하모닉 가중까지 씁니다. 없으면 전부 계산하고 가중은 끕니다.

─ 좌표 약속 ────────────────────────────────────────────────
  +x = 오른쪽,  +y = 정면(화면 쪽).  방위각 θ: 0° = 정면, 시계방향(오른쪽)이 양수.
      ① 앞왼 (-d/2, +d/2)      ② 앞오 (+d/2, +d/2)
      ③ 뒤왼 (-d/2, -d/2)      ④ 뒤오 (+d/2, -d/2)
  τ_ij = (마이크 i 도달 시각) − (마이크 j 도달 시각) 이면
      τ_12 = τ_34 =  d·sin(θ)/c      τ_13 = τ_24 = -d·cos(θ)/c
      θ = atan2(τ_x, -τ_y)
"""

import argparse
import json
import math
import os
import socket
import struct
import sys
import threading
import time
import wave

import numpy as np

# scipy 는 이 PC 에서 임포트에만 30초 넘게 걸립니다. 자체 필터 경로도
# 합성 시험에서 최대 0.11° 라 실용상 차이가 없으니, 급할 때는 건너뛸 수 있게 둡니다.
#   $env:DOA_NO_SCIPY = '1'   또는   --no-scipy
if os.environ.get("DOA_NO_SCIPY") or "--no-scipy" in sys.argv:
    HAVE_SCIPY = False
else:
    try:
        from scipy.signal import butter, sosfilt
        HAVE_SCIPY = True
    except ImportError:
        HAVE_SCIPY = False

HDR = struct.Struct("<2sBBIIHHHBB")   # 20 bytes — .ino 의 Header 와 같아야 합니다
HDR_SIZE = HDR.size
NODE_CMD_PORT = 5006
BEACON_SEC = 2.0          # 서버 위치를 브로드캐스트하는 주기 (초)
BEACON_RESCAN_SEC = 15.0  # 노트북 IP 가 바뀌었는지 다시 훑는 주기 (초)
SAMPLE_RATE = 48000
CHANNELS = 4

# 정사각형 한 변 (m) — 마이크 **구멍** 사이 간격입니다.
# 150mm 는 제가 만든 A4 템플릿 값이었는데, 실물은 브레드보드 세 장을 이어
# 165×165mm 로 만들고 네 모서리에 붙였습니다 (사용자 확인, 12/8).
# 10퍼센트 틀리면 각도가 10퍼센트 치우치므로 --spacing 으로 바꿀 수 있습니다.
D = 0.165
C_SOUND = 343.0           # 음속 (m/s)
BAND = (300.0, 1500.0)    # 대역통과
NFFT = 1024               # GCC 창 길이 (48kHz 에서 21ms)
HOP = NFFT // 2           # 50% 겹침
PHAT_EPS = 0.02           # 백색화 epsilon (교차스펙트럼 최대 크기에 대한 비율)
LAG_MARGIN = 6            # 최대 지연에 더할 여유 샘플

# ── 하모닉 가중 ──
HARM_MAX_HZ = 4000.0      # 이 주파수까지의 배음에 가중
HARM_BINS = 2             # hard 마스크에서 배음마다 ±몇 bin
HARM_SIGMA = 1.5          # soft 마스크 가우시안 폭 (bin)
HARM_MIN_COV = 0.05       # 통과 대역에서 이만큼도 못 덮으면 마스크를 버립니다
F0_OK = (250.0, 800.0)    # 이 밖의 F0 는 울음 것이 아니라고 보고 마스크를 끕니다
                          # (250Hz = cry_detect 의 F0_SOFT_LO — 그 아래는 어른 목소리)

# ── onset 기반 창 선택 ──
ONSET_WIN = NFFT          # onset 직후 쓸 창 길이 (21ms — 직접음만)
ENV_FRAME, ENV_HOP = 256, 128      # 포락선 프레임 (5.3ms / 2.7ms)
ONSET_RISE_DB = 12.0      # 이만큼 급히 오르면 onset. 울음의 어택은 이보다 훨씬
                          # 크고, 연속음(잡음)의 출렁임은 6~8dB 라 여기서 갈립니다
ONSET_MIN_N = 2           # onset 이 이보다 적으면 평균이 모자라 full 로 후퇴
ONSET_RISE_LAG = 3        # 상승을 재는 간격 (ENV_HOP 단위, 3 = 8ms)
ONSET_FLOOR_DB = 25.0     # 최대 레벨에서 이만큼 아래는 무시
ONSET_MIN_GAP = 0.100     # 중복 제거 최소 간격 (초)
ONSET_MAX = 60            # 너무 많으면 센 것부터 이만큼만
CALIB_EXTRA = 160         # 보정 모드에서 버스 간 지연을 찾을 추가 범위
CALIB_TOL = 3.0           # 중복 쌍 불일치 허용치 (샘플)
TURN_SIGN = -1            # temi turnBy 는 양수가 반시계(왼쪽) → θ 와 부호가 반대

ARROWS = "↑↗→↘↓↙←↖"

# 쌍 목록. 0-기반 색인이고 (1,2)(3,4) 는 같은 버스, 나머지는 버스를 건넙니다.
SAME_BUS = [(0, 1), (2, 3)]
CROSS_BUS = [(0, 2), (1, 3), (0, 3), (1, 2)]
PAIRS = SAME_BUS + CROSS_BUS
CALIB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "doa_calib.json")

# 울음 판별기가 같은 폴더에 있으면 울음 버스트만 계산합니다.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ego_noise import CONF_OK, EgoNoise          # temi 자체 소음 빼기

try:
    from cry_detect import CryDetector
    HAVE_CRY = True
except ImportError:
    CryDetector = None
    HAVE_CRY = False


# ───────────────────────── 전처리 ─────────────────────────

def _onepole(x, a, b):
    """y[n] = a·y[n-1] + b·x[n] 을 벡터로 계산 (충격응답 h[k] = b·a^k)."""
    n = max(8, min(len(x), int(math.ceil(math.log(1e-6) / math.log(a))) + 1))
    h = b * np.power(a, np.arange(n, dtype=np.float64))
    return np.convolve(x, h)[:len(x)]


def bandpass(x, fs):
    """300~1500Hz 대역통과 + DC 제거. 채널(열)마다 같은 필터라 지연은 보존됩니다."""
    x = np.asarray(x, dtype=np.float64)
    x = x - x.mean(axis=0, keepdims=True)
    if HAVE_SCIPY:
        sos = butter(4, [BAND[0], BAND[1]], btype="band", fs=fs, output="sos")
        return sosfilt(sos, x, axis=0)

    # scipy 가 없을 때: 1차 고역·저역 필터를 각각 2단으로
    hp_a = math.exp(-2 * math.pi * BAND[0] / fs)        # 고역: y = a(y₋₁ + x − x₋₁)
    lp_b = 1.0 - math.exp(-2 * math.pi * BAND[1] / fs)  # 저역: y += b(x − y)
    out = np.empty_like(x)
    for ch in range(x.shape[1]):
        v = x[:, ch]
        for _ in range(2):
            v = _onepole(np.diff(v, prepend=v[0]), hp_a, hp_a)
        for _ in range(2):
            v = _onepole(v, 1.0 - lp_b, lp_b)
        out[:, ch] = v
    return out


# ───────────────── 하모닉 가중 W(f) ─────────────────

def harmonic_weight(f0, fs, mode="soft", nfft=NFFT):
    """
    울음 F0 와 그 배음에만 가중치를 주는 W(f). 음원 분리가 아니라 상관함수에
    곱하는 가중치일 뿐입니다. (W, 통과대역 덮은 비율) 을 돌려주고,
    마스크를 쓰지 않을 때는 (None, 1.0) 입니다.
    """
    if mode == "none" or not f0 or f0 <= 0:
        return None, 1.0
    freq = np.fft.rfftfreq(nfft, 1.0 / fs)
    binhz = fs / nfft
    w = np.zeros(len(freq))
    k = 1
    while k * f0 <= min(HARM_MAX_HZ, fs / 2):
        c = k * f0 / binhz                     # 배음의 bin 위치 (실수)
        if mode == "soft":
            # F0 추정이 조금 틀려도 버티게 배음마다 가우시안 모양으로
            d = (np.arange(len(freq)) - c) / HARM_SIGMA
            w = np.maximum(w, np.exp(-0.5 * d * d))
        else:
            lo = int(math.floor(c)) - HARM_BINS
            hi = int(math.ceil(c)) + HARM_BINS
            w[max(0, lo):min(len(w), hi + 1)] = 1.0
        k += 1
    # 덮은 비율은 '통과 대역 안'에서 셉니다. 대역 밖 칸은 300~1500Hz 대역통과를
    # 지난 뒤라 어차피 신호가 없어서, 전체로 세면 늘 미달이 나옵니다.
    band = (freq >= BAND[0]) & (freq <= BAND[1])
    cov = float(w[band].sum() / max(1, band.sum()))
    if cov < HARM_MIN_COV:
        return None, cov                       # 너무 좁다 → W(f)=1 로 되돌림
    return w, cov


# ───────────────── 창 고르기 (onset / full) ─────────────────

def onset_starts(xf, fs):
    """
    대역 에너지 포락선이 급히 오르는 지점. 소리가 시작된 직후 20ms 쯤은 직접음만
    들어 있어 잔향에 덜 오염됩니다 (벽 반사음은 보통 10~15ms 뒤에 도착).
    """
    mono = xf.mean(axis=1)
    n = (len(mono) - ENV_FRAME) // ENV_HOP + 1
    if n < ONSET_RISE_LAG + 2:
        return []
    cs = np.cumsum(np.concatenate([[0.0], mono * mono]))
    idx = np.arange(n) * ENV_HOP
    e = (cs[idx + ENV_FRAME] - cs[idx]) / ENV_FRAME
    edb = 10.0 * np.log10(e + 1e-9)

    rise = np.full(n, -99.0)
    rise[ONSET_RISE_LAG:] = edb[ONSET_RISE_LAG:] - edb[:-ONSET_RISE_LAG]
    loud = edb >= edb.max() - ONSET_FLOOR_DB
    cand = [i for i in range(1, n - 1)
            if rise[i] >= ONSET_RISE_DB and loud[i]
            and rise[i] >= rise[i - 1] and rise[i] >= rise[i + 1]]

    # 센 것부터 최소 간격 ONSET_MIN_GAP 로 중복 제거
    gap = max(1, int(ONSET_MIN_GAP * fs / ENV_HOP))
    picked = []
    for i in sorted(cand, key=lambda j: -rise[j]):
        if all(abs(i - j) >= gap for j in picked):
            picked.append(i)
        if len(picked) >= ONSET_MAX:
            break

    starts = []
    for i in sorted(picked):
        s = max(0, (i - ONSET_RISE_LAG) * ENV_HOP)   # 상승이 시작된 쪽으로 되돌림
        if s + ONSET_WIN <= len(mono):
            starts.append(s)
    return starts


def full_starts(n, nfft=NFFT, hop=HOP):
    return list(range(0, n - nfft + 1, hop))


def window_starts(xf, fs, mode):
    """(창 시작 목록, 실제로 쓴 방식 이름)."""
    if mode == "onset":
        s = onset_starts(xf, fs)
        if len(s) >= ONSET_MIN_N:
            return s, "onset"
        # 시작점이 없는 소리(연속음)에서는 창이 너무 적어 오히려 불리합니다
        return full_starts(len(xf)), f"full(onset {len(s)}개뿐)"
    return full_starts(len(xf)), "full"


# ──────────────────────── GCC-PHAT ────────────────────────

def gcc_corr(a, b, starts, weight=None, nfft=NFFT):
    """
    쌍 하나의 GCC-PHAT 상관함수. 창마다 각도를 내지 않고 상관함수를 모두 누적합니다
    (교차스펙트럼 누적 후 IFFT 한 번 = 창별 상관함수의 합, SNR 이 올라갑니다).
    weight 가 있으면 백색화한 교차스펙트럼에 W(f) 를 곱합니다.
    반환값은 lag 0 이 가운데(nfft//2)에 오도록 돌려놓은 배열입니다.
    """
    win = np.hanning(nfft)
    acc = np.zeros(nfft // 2 + 1, dtype=np.complex128)
    nwin = 0
    for s in starts:
        fa = np.fft.rfft(a[s:s + nfft] * win)
        fb = np.fft.rfft(b[s:s + nfft] * win)
        cs = fa * np.conj(fb)
        mag = np.abs(cs)
        # 백색화. epsilon 은 그 창의 최대 크기에 비례하게 잡습니다 — 고정값으로 두면
        # 대역 밖의 거의 0 인 칸까지 크기 1 로 부풀려져 잡음 위상이 피크를 가립니다.
        w = cs / (mag + PHAT_EPS * mag.max() + 1e-12)
        if weight is not None:
            w = w * weight
        acc += w
        nwin += 1
    if nwin == 0:
        return np.zeros(nfft), 0
    return np.roll(np.fft.irfft(acc / nwin, nfft), nfft // 2), nwin


def peak_lag(corr, lo, hi):
    """±범위 안에서만 피크를 찾고 포물선 보간으로 서브샘플까지. (지연, 선명도)"""
    center = len(corr) // 2
    i0 = max(1, center + int(math.floor(lo)))
    i1 = min(len(corr) - 2, center + int(math.ceil(hi)))
    if i1 <= i0:
        return 0.0, 0.0
    seg = corr[i0:i1 + 1]
    k = i0 + int(np.argmax(seg))
    y0, y1, y2 = corr[k - 1], corr[k], corr[k + 1]
    den = y0 - 2 * y1 + y2
    frac = 0.5 * (y0 - y2) / den if abs(den) > 1e-20 else 0.0
    frac = max(-1.0, min(1.0, frac))

    # 선명도: 피크 높이 ÷ 주변(피크 ±3 제외) 평균 크기
    mask = np.ones(i1 - i0 + 1, dtype=bool)
    mask[max(0, k - i0 - 3):k - i0 + 4] = False
    floor = float(np.mean(np.abs(seg[mask]))) if mask.any() else 0.0
    sharp = float(y1) / floor if floor > 1e-12 else 0.0
    return (k - center) + frac, sharp


def srp_map(x, fs=SAMPLE_RATE, offsets=None, n_ang=180):
    """각도마다 '얼마나 그럴듯한가' 를 뿌린 지도 (SRP-PHAT).

    한 각도를 고르는 대신 **360도 전부를 점수로** 봅니다. 봉우리가 추정값이고,
    봉우리의 폭이 불확실성, 다른 봉우리가 모호함입니다. 숫자 하나보다 훨씬
    많은 걸 말해 줍니다 — 배선이 틀리면 봉우리가 아예 안 서거나 둘로 갈립니다.

    각 쌍의 GCC-PHAT 상관함수를 구해 두고, 후보 각도가 만들어 낼 지연 위치의
    상관값을 더합니다. 상관함수는 이미 계산해 둔 것을 다시 읽기만 합니다.
    """
    offsets = offsets or {}
    y = bandpass(np.asarray(x, dtype=np.float64), fs)
    n = len(y)
    if n < NFFT:
        return None
    starts = list(range(0, n - NFFT + 1, NFFT // 2))
    if not starts:
        return None

    mid = NFFT // 2
    maxlag = D * math.sqrt(2.0) / C_SOUND * fs + 3
    corr = {}
    for (i, j) in ((0, 1), (2, 3), (0, 2), (1, 3)):
        c, _ = gcc_corr(y[:, i], y[:, j], starts)
        off = offsets.get(f"{i}{j}", 0.0)
        corr[(i, j)] = (c, off)

    def at(pair, tau):
        """lag tau(샘플) 에서의 상관값 — 선형 보간."""
        c, off = corr[pair]
        t = tau + off + mid
        if t < 1 or t > len(c) - 2:
            return 0.0
        k = int(t)
        f = t - k
        return float(c[k] * (1 - f) + c[k + 1] * f)

    angs = np.linspace(-180.0, 180.0, n_ang, endpoint=False)
    pw = np.empty(n_ang)
    for k, a_ in enumerate(angs):
        th = math.radians(a_)
        tx = SIGN_X * D * math.sin(th) / C_SOUND * fs
        ty = -SIGN_Y * D * math.cos(th) / C_SOUND * fs
        pw[k] = (at((0, 1), tx) + at((2, 3), tx)
                 + at((0, 2), ty) + at((1, 3), ty))
    lo, hi = float(pw.min()), float(pw.max())
    norm = (pw - lo) / (hi - lo) if hi > lo else np.zeros_like(pw)
    peak = int(np.argmax(pw))
    # 봉우리 폭 — 최고값의 70% 를 넘는 각도 범위 (좁을수록 또렷합니다)
    wide_n = int((norm > 0.7).sum())
    return {
        "ang": [round(float(a_), 1) for a_ in angs],
        "p": [round(float(v), 4) for v in norm],
        "peak": round(float(angs[peak]), 1),
        "width": round(360.0 * wide_n / n_ang, 1),
        "maxlag": round(float(maxlag), 1),
    }


def analyze(x, fs=SAMPLE_RATE, offsets=None, wide=False,
            mode="onset", mask="soft", f0=0.0):
    """
    4채널 블록 → 방위각. x 는 (프레임, 4) 배열.
    offsets: 버스를 건너는 쌍에 섞인 상수 지연(샘플). None 이면 보정 없음.
    wide=True 면 보정 모드용으로 넓게 찾습니다.
    mode: "onset" = 시작점 직후 창만, "full" = 전체 50% 겹침.
    mask/f0: 하모닉 가중 W(f) 설정 (f0=0 이면 가중 없음).
    """
    if len(x) < NFFT:
        return None
    xf = bandpass(x, fs)
    max_lag = math.ceil(D * math.sqrt(2) / C_SOUND * fs) + LAG_MARGIN
    offsets = offsets or {}

    starts, used = window_starts(xf, fs, mode)
    if not starts:
        return None
    weight, cov = harmonic_weight(f0, fs, mask)
    # 마스크를 쓰려 했는데 너무 좁아서 되돌린 경우 — 신뢰도에 반영합니다
    mask_dropped = (mask != "none" and f0 > 0 and weight is None)

    tau, sharp = {}, {}
    for (i, j) in PAIRS:
        corr, nwin = gcc_corr(xf[:, i], xf[:, j], starts, weight)
        if nwin == 0:
            return None
        off = offsets.get(f"{i}{j}", 0.0)
        span = max_lag + (CALIB_EXTRA if (wide and (i, j) in CROSS_BUS) else 0)
        lag, sh = peak_lag(corr, off - span, off + span)
        tau[(i, j)] = lag - off           # 버스 간 상수 오프셋을 뺍니다
        sharp[(i, j)] = sh

    t12, t34 = tau[(0, 1)], tau[(2, 3)]
    t13, t24 = tau[(0, 2)], tau[(1, 3)]
    t14, t23 = tau[(0, 3)], tau[(1, 2)]

    tau_x = (t12 + t34) / 2.0
    tau_y = (t13 + t24) / 2.0
    # 부호는 코드에 박지 않고 --orient 로 실측해서 정합니다. 좌우가 뒤집히는
    # 원인이 둘(라벨을 보는 사람 기준으로 붙였는가, I2S 슬롯 순서) 있는데
    # 둘 다 같은 방향으로 뒤집어서, 추측하면 맞출 확률이 반반입니다.
    theta = math.degrees(math.atan2(SIGN_X * tau_x, -SIGN_Y * tau_y))

    # ① 피크 선명도  ② 중복 쌍 일치도  ③ 대각 쌍 교차검증
    s_sharp = float(np.clip((np.mean(list(sharp.values())) - 1.5) / 2.5, 0, 1))
    mism = (abs(t12 - t34) + abs(t13 - t24)) / 2.0
    s_red = float(math.exp(-mism / CALIB_TOL))
    diag = (abs(t14 - (tau_x + tau_y)) + abs(t23 - (-tau_x + tau_y))) / 2.0
    s_diag = float(math.exp(-diag / CALIB_TOL))
    conf = 0.4 * s_sharp + 0.3 * s_red + 0.3 * s_diag

    # 지연 크기가 기하학적으로 불가능하면 신뢰도를 깎습니다
    r = math.hypot(tau_x, tau_y) / (D / C_SOUND * fs)
    if r > 1.4 or r < 0.25:
        conf *= 0.3

    # 보정이 없으면 네 쌍이 같은 오프셋을 함께 갖고 있어 중복·대각 검사까지 모두
    # 통과합니다 (자기모순이 없는 채로 각도만 틀어짐). 그래서 점수를 절반으로 깎습니다.
    uncal = not offsets
    if uncal:
        conf *= 0.5
    if mask_dropped:
        conf *= 0.85

    return {
        # radius: 측정된 지연 크기 / 기하학적 최대. 멀리 있는 음원이면 1.0 이어야 합니다.
        # 그래서 D * radius 가 **소리로 역산한 간격**입니다 — 자 없이 기하를 검증합니다.
        "radius": float(r), "spacing_mm": float(D * r * 1000.0),
        "theta": theta, "conf": float(np.clip(conf, 0, 1)), "uncal": uncal,
        "tau_x": tau_x, "tau_y": tau_y, "tau": tau, "sharp": sharp,
        "parts": (s_sharp, s_red, s_diag), "mismatch": mism, "diag": diag,
        "max_lag": max_lag, "window": used, "nwin": len(starts),
        "mask": ("none" if weight is None else mask), "f0": f0, "cov": cov,
        "mask_dropped": mask_dropped,
    }


# ───────────────────────── 보정 ─────────────────────────

# 극성 판정에 쓸 최소 피크. 이보다 약하면 부호가 잡음이라 판단을 보류합니다.
# 165mm 간격이면 반파장이 약 1040Hz — 팬·모니터 소음이 그 근처면 멀쩡한 채널도
# 음수가 나옵니다. 실제로 같은 배선에서 부팅마다 -0.41 / +0.91 / -0.49 가 나왔습니다.
POL_MIN_PEAK = 0.30

LIVE_RING = 3.0            # 흘려듣기가 들고 있는 최근 길이(초)
LIVE_DOA_SEC = 0.40        # 방위각을 이 간격으로 계속 재서 화면에 보냅니다
LIVE_DOA_WIN = 1.0         # 그때 쓰는 최근 길이(초) — 짧게 잡아야 부담이 없습니다
# 소리가 이만큼 끊기면 링을 비웁니다. 패킷은 2.667ms 마다 오니 0.2초면
# 75개가 빈 것이고, 그건 이어진 소리로 볼 수 없습니다.
RING_GAP_SEC = float(os.environ.get("DOA_RING_GAP", "0.20"))
# 실물 노드의 끊김 정도에 맞춰 조절할 수 있게 환경변수로 뺐습니다.
# 크게 주면 끄는 것과 같습니다 (시험용).
#
# 이걸 넣기 전후를 맥 세션이 A/B 로 쟀습니다. 같은 패킷(ESC-50 1-211527)을
# -60도와 +60도로 번갈아 16번씩, 5초 보내고 6초 쉬며 보냈습니다.
#   넣기 전   첫 값이 반대쪽으로 나온 것 8번 / 16번 (conf 0.44 — 안 걸러짐)
#   넣은 뒤   0번 / 16번, "링 비움" 15번 (쉰 횟수와 일치)
# 한 파일로만 한 시험이고 합성 소리입니다.
#
# 남는 한계: **패킷이 끊길 때만** 듣습니다. STREAM 으로 계속 받는 중에
# 3초 안에 다른 방향에서 소리가 나면 여전히 섞입니다. 그건 간섭음 문제라
# onset 을 YAMNet 이 가리킨 시각에 맞추는 쪽으로 풀어야 합니다.

ORIENT_STEP = (("정면", "1단계 — 로봇 정면(화면 쪽)에서 소리를 내세요"),
               ("오른쪽", "2단계 — 로봇의 오른쪽에서 소리를 내세요"))

# 어레이 방향 부호. --orient 로 실측해 doa_calib.json 에 저장합니다.
SIGN_X, SIGN_Y = 1.0, 1.0


def load_signs(path=CALIB_PATH):
    """저장된 방향 부호를 전역에 싣습니다. 없으면 둘 다 +1(지금 동작 그대로)."""
    global SIGN_X, SIGN_Y
    d = load_calib(path) or {}
    SIGN_X = float(d.get("x_sign", 1.0))
    SIGN_Y = float(d.get("y_sign", 1.0))
    return "x_sign" in d and "y_sign" in d


def save_signs(x_sign, y_sign, path=CALIB_PATH):
    """버스 오프셋과 같은 파일에 얹습니다. 기존 값은 보존합니다."""
    d = load_calib(path) or {}
    d["x_sign"], d["y_sign"] = float(x_sign), float(y_sign)
    d["orient_saved"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    return d


def load_calib(path=CALIB_PATH):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_calib(samples, path=CALIB_PATH):
    """정면(θ=0°) 이론값은 버스 간 네 쌍 모두 τ = -d/c 입니다."""
    theory = -D / C_SOUND * SAMPLE_RATE
    per_pair, flat = {}, []
    for (i, j) in CROSS_BUS:
        vals = [s[(i, j)] for s in samples]
        off = float(np.median(vals)) - theory
        per_pair[f"{i}{j}"] = off
        flat.append(off)
    data = {
        "fs": SAMPLE_RATE, "d": D, "c": C_SOUND,
        "theory_samples": theory,
        "bus_offset": float(np.median(flat)),
        "offsets": per_pair,
        "n_bursts": len(samples),
        "saved": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    # 이미 저장된 방향 부호(x_sign, y_sign)를 지우지 않습니다. 예전에는 통째로 덮어써서
    # --orient 다음에 --calib 을 하면 부호가 사라졌습니다.
    merged = load_calib(path) or {}
    merged.update(data)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)
    return merged


# ───────────────────────── 출력 ─────────────────────────

def side_of(deg):
    if abs(deg) < 25:
        return "앞"
    if abs(deg) > 155:
        return "뒤"
    return "오른쪽" if deg > 0 else "왼쪽"


def bar(v, full, width=18):
    n = max(0, min(width, int(width * v / full)))
    return "#" * n + "." * (width - n)


def compass(deg):
    """-180 ~ +180 을 한 줄에 펼친 간단한 나침반."""
    w = 41
    i = int(round((deg + 180.0) / 360.0 * (w - 1)))
    row = ["·"] * w
    for t in (0, (w - 1) // 2, w - 1):
        row[t] = "|"
    row[max(0, min(w - 1, i))] = ARROWS[int(((deg % 360) + 22.5) // 45) % 8]
    return ["   뒤-180      좌-90      정면0      우+90      뒤+180",
            "   " + "".join(row)]


def judge_cry(detector, x):
    """(울음 여부, F0) — 판별기가 없거나 실패하면 (None, 0.0)."""
    if detector is None:
        return None, 0.0
    try:
        detector.reset()
        # 한 번에 통째로 밀면 안 됩니다. YAMNet 은 0.975초 조각마다 점수를 갱신하는데,
        # 5초를 한 번에 넣으면 '마지막 조각'의 점수만 남아 전 구간에 적용됩니다.
        # 클립 끝이 조용하면 울음 전체가 탈락합니다. 조금씩 나눠 넣어야 합니다.
        # 4채널을 평균내면 안 됩니다. 서로 수백 µs 어긋난 복사본을 더하는 거라
        # 빗살 간섭이 생겨 스펙트럼이 뭉개지고 YAMNet 점수가 10배 넘게 떨어집니다
        # (실측 0.148 → 0.012). '무슨 소리냐' 는 마이크 하나로 충분합니다.
        mono = np.asarray(x[:, 0], dtype=np.float64)
        step = max(1024, getattr(detector, "hop", 1024) * 4)
        rs = []
        for i in range(0, len(mono), step):
            rs.extend(detector.push_windows(mono[i:i + step]))
        cry = any(r.get("is_cry") for r in rs)
        f0s = [r["f0"] for r in rs if r.get("is_cry") and r.get("f0", 0) > 0]
        if not f0s:                       # 울음 판정이 없으면 전체 창에서
            f0s = [r["f0"] for r in rs if r.get("f0", 0) > 0]
        f0 = float(np.median(f0s)) if f0s else 0.0
        # 울음 F0 로 말이 안 되는 값이면 (예: 어른 목소리 150Hz 가 더 크게 들어와
        # 그쪽에 물린 경우) 마스크를 끕니다. 엉뚱한 배음에 가중하는 것보다 낫습니다.
        if not (F0_OK[0] <= f0 <= F0_OK[1]):
            f0 = 0.0
        return cry, f0
    except Exception as e:
        print(f"[울음 판별 실패] {e}")
        return None, 0.0


def polarity_check(x, sr):
    """각도를 믿기 전에 배선을 확인합니다. 뒤집힌 채널 목록을 돌려줍니다.

    네 마이크는 **같은 소리**를 듣습니다. 어긋남은 수백 µs 뿐이라 파형 자체는
    거의 같고, 대역통과 뒤의 상관은 모두 크게 **양수**여야 합니다.
    음수가 나오면 그 채널의 +/− 가 뒤집혀 연결됐다는 뜻입니다. 그러면
    GCC-PHAT 가 봉우리 대신 **골짜기**를 집어 각도가 통째로 틀어집니다.

    12/1 실측 녹음 20개에서 실제로 ② 가 뒤집혀 있었고(corr ①② = −0.93),
    축 쌍 불일치가 27샘플 — 물리 한계 21샘플보다 커서 각도가 전부 무의미했습니다.
    숫자는 그럴듯하게 나오므로 이 검사가 없으면 알아채지 못합니다.
    """
    # 0 지연의 상관을 보면 안 됩니다. ①② 는 최대 281µs 어긋나 있어서
    # 극성이 멀쩡해도 상관이 −0.05 까지 떨어집니다(실측). 어긋남을 맞춘
    # **최적 지연에서의 상관 부호**를 봐야 합니다.
    bad = []
    try:
        y = bandpass(np.asarray(x, dtype=np.float64), sr)
        y = y - y.mean(axis=0, keepdims=True)
        maxlag = int(np.ceil(D * np.sqrt(2) / C_SOUND * sr)) + 2
        nfft = 1 << int(np.ceil(np.log2(2 * len(y))))
        Y = np.fft.rfft(y, nfft, axis=0)
        e = np.sqrt((y * y).sum(axis=0)) + 1e-12
        rs = []
        for i in range(1, y.shape[1]):
            r = np.fft.irfft(Y[:, 0] * np.conj(Y[:, i]), nfft)
            r = np.concatenate([r[-maxlag:], r[:maxlag + 1]]) / (e[0] * e[i])
            rs.append(float(r[int(np.argmax(np.abs(r)))]))
        bad = polarity_from(rs)
    except Exception:
        pass                       # 검사 때문에 측정이 죽으면 안 됩니다
    return bad


def polarity_from(rs):
    """①과 ②③④ 의 상관 부호 세 개 → 뒤집힌 채널 목록."""
    # 피크가 약하면 부호가 잡음입니다 — 판단을 보류합니다.
    # 팬·모니터 같은 웅웅거리는 정상 소음에서는 뚜렷한 피크가 안 섭니다.
    # 믿을 만한 판정은 박수처럼 **광대역·충격음**이 들어왔을 때만 나옵니다.
    if not rs or max(abs(v) for v in rs) < POL_MIN_PEAK:
        return []
    if all(v < -POL_MIN_PEAK for v in rs):
        return [(0, max(rs))]                 # 기준 채널 ① 이 뒤집힌 경우
    return [(i + 1, v) for i, v in enumerate(rs) if v < -POL_MIN_PEAK]


def tau_impossible(res, fs=SAMPLE_RATE):
    """물리적으로 불가능한 시간차를 가진 쌍. 전송을 막는 기준은 이걸 씁니다.

    간격 D 로 낼 수 있는 최대 지연은 이웃 쌍 D/c, 대각 쌍 D·√2/c 입니다.
    **어떤 음원도 이걸 넘을 수 없습니다.** 상관 부호와 달리 주파수에 흔들리지
    않아서, 막는 기준으로는 이쪽이 맞습니다.
    """
    lim = D / C_SOUND * fs
    out = []
    for (i, j), v in res.get("tau", {}).items():
        f = math.sqrt(2.0) if (i, j) in ((0, 3), (1, 2)) else 1.0
        if abs(float(v)) > lim * f * 1.15:          # 15% 는 보간·잡음 여유
            out.append((f"{i + 1}{j + 1}", round(float(v), 2)))
    return out


def warn_impossible(bad, fs=SAMPLE_RATE):
    if not bad:
        return
    lim = D / C_SOUND * fs
    names = ", ".join(f"{k} {v:+.1f}" for k, v in bad)
    print(f"\n   ‼ 불가능한 시간차: {names}  (이웃 한계 ±{lim:.1f} 샘플)")
    print("     간격으로 낼 수 있는 최대 지연을 넘었습니다. 실제 소리로는 못 나옵니다.")


def warn_polarity(bad):
    if not bad:
        return
    names = ", ".join(f"{i + 1}번(corr {r:+.2f})" for i, r in bad)
    print(f"\n   ‼ 극성이 뒤집힌 듯한 채널: {names}")
    print("     박수처럼 광대역 소리가 들어왔을 때만 믿을 만한 판정입니다.")
    print("     펌웨어 DIAG 로 확인하세요 (INV 를 바꿔가며 상관을 비교).")
    print("     펌웨어가 이미 보정 중이면(기동 보고의 극성반전 마스크) 또 뒤집지 마세요.")


def post_async(url, res, node, cry):
    """전송은 뒤에서 합니다. 서버가 /api/doa 에서 로봇을 돌리며 최대 3초를 쓰는데,
    여기서 기다리면 그동안 UDP 수신이 멈춰 패킷을 놓치고 화면이 죽은 것처럼 보입니다."""
    if not url:
        return
    threading.Thread(target=post_result, args=(url, res, node, cry),
                     daemon=True).start()


def post_result(url, res, node, cry):
    """확정된 각도를 서버로 보냅니다 (RuleEngine → temi turnBy).

    **울음으로 확정된 것만** 보냅니다. ESP32 게이트는 거칠어서 웃음·기침·문소리에도
    열리는데, 확인 전에 보내면 로봇이 아무 쪽으로나 돌게 됩니다.
    실패해도 죽지 않습니다 — 서버가 꺼져 있어도 측정은 계속돼야 합니다.
    """
    if not url:
        return
    import urllib.error
    import urllib.request
    body = json.dumps({
        "phase": "final",
        "node": int(node),
        "theta": round(float(res["theta"]), 1),
        "turn_by": round(TURN_SIGN * float(res["theta"]), 1),
        "conf": round(float(res["conf"]), 3),
        "cry": bool(cry),
        "ts": time.time(),
    }).encode()
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=1.5) as r:
            print(f"   [전송] {url} → {r.status}")
    except Exception as e:                  # 서버가 없어도 계속 돕니다
        print(f"   [전송 실패] {type(e).__name__}: {e}")


def report_ego(w, label=""):
    """소음을 빼고 구한 방향을 한 묶음으로 찍습니다."""
    deg, conf = w["theta"], w["conf"]
    out = [f"\n  ▶ {label}"] + compass(deg)
    out.append(f"   방위각 {deg:+7.1f}°  {side_of(deg)}" if conf >= CONF_OK
               else f"   방위각 불확실 ({deg:+.0f}° 추정)")
    out.append(f"   신뢰도 {bar(conf, 1.0, 12)} {conf:4.2f}   "
               f"울음/소음 {w['snr_db']:+.0f}dB   "
               + ("temi 소음 뺌" if w["learned"] else "** temi 소음을 아직 못 배움 **"))
    print("\n".join(out))


def report(res, label="", cry=None, extra=None):
    deg, conf = res["theta"], res["conf"]
    ok = conf >= CONF_OK
    out = [""]
    out.append(f"  ▶ {label}" if label else "  ▶ 버스트")
    out.extend(compass(deg))
    verdict = f"{deg:+7.1f}°  {side_of(deg)}" if ok else f"불확실 ({deg:+.0f}° 추정)"
    out.append(f"   방위각 {verdict}      turnBy {TURN_SIGN * deg:+.0f}°")
    out.append(f"   신뢰도 {bar(conf, 1.0, 12)} {conf:4.2f}"
               f"   (선명 {res['parts'][0]:.2f} / 중복 {res['parts'][1]:.2f}"
               f" / 대각 {res['parts'][2]:.2f})")
    out.append(f"   시간차  X {res['tau_x']:+6.2f}  Y {res['tau_y']:+6.2f} 샘플"
               f"   불일치 {res['mismatch']:4.2f}  대각오차 {res['diag']:4.2f}")
    f0 = res.get("f0") or 0.0
    if res["mask"] != "none":
        tail = f" (F0 {f0:.0f}Hz, 대역 {res['cov'] * 100:.0f}% 덮음)"
    else:
        tail = f" (F0 {f0:.0f}Hz)" if f0 > 0 else ""
    out.append(f"   창 {res['window']} {res['nwin']}개   마스크 {res['mask']}{tail}")
    if res.get("mask_dropped"):
        out.append(f"   ** 배음이 통과대역을 {res['cov'] * 100:.1f}% 밖에 못 덮어 "
                   "마스크를 껐습니다 **")
    if extra:
        out.append(f"   [비교] {extra}")
    if cry is not None:
        out.append(f"   울음 판정 {'울음' if cry else '울음 아님'}")
    if not ok:
        out.append("   ** 불확실 — 소리가 약하거나 반사음이 많습니다 **")
    if res.get("uncal"):
        out.append("   ** 보정 안 됨 — 앞·뒤가 틀어질 수 있습니다 "
                   "(python doa.py --calib). 신뢰도는 절반으로 깎은 값입니다 **")
    print("\n".join(out))


# ───────────────────── WAV 입출력 ─────────────────────

def save_wav(path, frames):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with wave.open(path, "wb") as w:
        w.setnchannels(CHANNELS)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(frames)


# 울음이 시작돼도 바로 각도를 내지 않고, 울음이 이만큼 이어지는 동안 모은 방향 표본으로
# 정확한 각도를 내서 한 번 보냅니다(앱이 처음 받은 각도만 쓰기 때문입니다). 0 이면 예전처럼
# 울음이 시작되는 순간 바로 보냅니다.
SETTLE_SEC = float(os.environ.get("SS_SETTLE", "10"))
# 보정값(오프셋)이 없어도 API 의 calibrated 를 true 로 내보냅니다 (사용자 결정, 2026-12-18).
# 라이다가 도는 중에 잰 오프셋이 오히려 방향을 망가뜨려서 오프셋 없이 쓰기로 했습니다.
FORCE_CALIBRATED = os.environ.get("SS_FORCE_CALIBRATED", "") == "1"
SETTLE_EVERY = 1.0       # 울고 있는 동안 이 간격(초)으로 방향 표본을 냅니다
SETTLE_MIN_N = 3         # 표본이 이보다 적으면 각도를 내지 않습니다
SETTLE_CONF = 0.5        # 이보다 품질이 낮은 표본은 뺍니다 (라이다 잔여물은 대개 0.0~0.4)
# 좋은 표본이 전체의 절반은 넘어야 각도를 냅니다. 라이다 잔여물도 가끔 0.6 까지 튀지만
# 10개 중 3개 정도라 여기서 걸러집니다 (12/18 녹음: 맞는 소리는 9~11개 중 9~11개).
SETTLE_MIN_FRAC = 0.5
SETTLE_END_GAP = 4.0     # 확정 전에 울음이 이만큼 끊기면 그 울음은 끝난 것으로 봅니다
REC_MAX_SEC = 1200       # 한 번에 이보다 길게는 안 받습니다 (1분 23MB → 최대 약 460MB)
REPLAY_NODE = 99         # 저장한 녹음을 되틀 때 패킷에 싣는 노드 번호


class StreamRecorder:
    """웹에서 누르면 4채널 원본을 WAV 로 받아 적습니다 (start/stop).

    저장한 파일은 서버 안에서 다시 틀어(replay) 같은 경로로 분석할 수 있습니다.
    헤더를 1초마다 고쳐 쓰므로 컨테이너가 갑자기 꺼져도 파일이 열립니다.
    """

    def __init__(self, folder):
        self.folder, self.f, self.n, self.t_patch = folder, None, 0, 0.0
        self.path, self.label, self.t0, self.target = None, "", 0.0, 0.0
        self.filled = 0
        os.makedirs(folder, exist_ok=True)

    @property
    def armed(self):
        return self.f is not None

    def sec(self):
        return self.n / float(SAMPLE_RATE * CHANNELS * 2)

    def start(self, label="", target=0.0):
        if self.f is not None:
            self.stop()
        safe = "".join(ch for ch in label.strip().replace(" ", "_")
                       if ch not in '\\/:*?"<>|')[:40]
        name = "rec_" + time.strftime("%Y%m%d_%H%M%S") + (f"_{safe}" if safe else "") + ".wav"
        self.path = os.path.join(self.folder, name)
        self.f, self.n = open(self.path, "wb"), 0
        self.label, self.t0, self.target = label.strip(), time.time(), float(target)
        self.filled = 0
        self.marks = []
        self.f.write(b"RIFF" + struct.pack("<I", 36) + b"WAVEfmt " +
                     struct.pack("<IHHIIHH", 16, 1, CHANNELS, SAMPLE_RATE,
                                 SAMPLE_RATE * CHANNELS * 2, CHANNELS * 2, 16) +
                     b"data" + struct.pack("<I", 0))
        print(f"\n[녹음 시작] {self.path}")

    def _patch(self):
        pos = self.f.tell()
        self.f.seek(4)
        self.f.write(struct.pack("<I", 36 + self.n))
        self.f.seek(40)
        self.f.write(struct.pack("<I", self.n))
        self.f.seek(pos)
        self.f.flush()
        self.t_patch = time.time()

    def stop(self, extra=None):
        """멈추고 옆에 .json 으로 메모를 남깁니다. 반환: 메모 dict"""
        if self.f is None:
            return None
        self._patch()
        self.f.close()
        self.f = None
        meta = {"file": os.path.basename(self.path), "label": self.label,
                "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.t0)),
                "seconds": round(self.sec(), 2), "fs": SAMPLE_RATE, "channels": CHANNELS,
                "filled_seconds": round(self.filled / float(SAMPLE_RATE * CHANNELS * 2), 2),
                "marks": list(getattr(self, "marks", []))}
        meta.update(extra or {})
        try:
            with open(self.path[:-4] + ".json", "w", encoding="utf-8") as g:
                json.dump(meta, g, ensure_ascii=False, indent=2)
        except OSError:
            pass
        print(f"\n[녹음 끝] {self.path}  {meta['seconds']}초")
        return meta

    def write(self, blk, miss=0):
        """miss: 이 블록 바로 앞에서 빠진 프레임 수. 그만큼 0 으로 채워 시간축을 지킵니다
        (안 채우면 파일의 1초가 실제 1초보다 짧아져 녹음 시간이 느리게 흐릅니다)."""
        if self.f is None:
            return
        if 0 < miss <= SAMPLE_RATE:
            fill = np.zeros((miss, CHANNELS), "<i2")
            self.f.write(fill.tobytes())
            self.n += fill.nbytes
            self.filled += fill.nbytes
        data = np.asarray(blk, dtype="<i2").tobytes()
        self.f.write(data)
        self.n += len(data)
        if time.time() - self.t_patch > 1.0:
            self._patch()

    def status(self):
        on = self.f is not None
        return {"on": on, "file": os.path.basename(self.path) if self.path and on else None,
                "label": self.label if on else "", "sec": round(self.sec(), 1) if on else 0.0,
                "wall": round(time.time() - self.t0, 1) if on else 0.0,
                "marks": len(getattr(self, "marks", [])) if on else 0,
                "target": self.target if on else 0.0}


def find_onset(x, fs=SAMPLE_RATE, frame=0.02):
    """링(최근 몇 초)의 끝에서 거슬러 올라가, 지금 이어지는 큰 소리가 시작된 곳(초)을 찾습니다.
    울음 판정(YAMNet)은 소리가 나고 약 1초 뒤에 나오므로 실제 시작은 그보다 앞입니다."""
    x = np.asarray(x, dtype=np.float64)
    hop = max(1, int(frame * fs))
    n = len(x) // hop
    if n < 5:
        return None
    e = np.sqrt((x[:n * hop].reshape(n, hop, -1) ** 2).mean(axis=(1, 2)))
    floor = float(np.percentile(e, 20)) + 1e-9
    loud = e > floor * 3.0
    i = n - 1
    while i >= 0 and not loud[i]:          # 끝의 조용한 틈은 건너뜁니다
        i -= 1
    if i < 0:
        return None
    gap = 0
    j = i
    while j >= 0 and gap < int(0.3 / frame):   # 0.3초 넘게 조용하면 거기가 시작 전입니다
        gap = 0 if loud[j] else gap + 1
        j -= 1
    return round((j + 1 + gap) * hop / float(fs), 3)


def list_recordings(folder, limit=40):
    """저장된 녹음 목록 (새것부터). 길이는 파일 크기로 셉니다."""
    out = []
    try:
        names = [n for n in os.listdir(folder) if n.lower().endswith(".wav")]
    except OSError:
        return out
    for n in names:
        fp = os.path.join(folder, n)
        try:
            st = os.stat(fp)
        except OSError:
            continue
        meta = {}
        try:
            with open(fp[:-4] + ".json", encoding="utf-8") as g:
                meta = json.load(g)
        except (OSError, ValueError):
            pass
        out.append({"file": n, "label": meta.get("label", ""),
                    "marks": len(meta.get("marks") or []),
                    "started": meta.get("started") or time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
                    "sec": round(max(0, st.st_size - 44) / float(SAMPLE_RATE * CHANNELS * 2), 1),
                    "mb": round(st.st_size / 1e6, 1), "mtime": st.st_mtime})
    out.sort(key=lambda r: -r["mtime"])
    return out[:limit]


def load_wav(path):
    with wave.open(path, "rb") as w:
        ch, sw, fs = w.getnchannels(), w.getsampwidth(), w.getframerate()
        raw = w.readframes(w.getnframes())
    if ch != CHANNELS or sw != 2:
        sys.exit(f"4채널 16비트 WAV 라야 합니다 (받은 값: {ch}채널 {sw * 8}비트)")
    return np.frombuffer(raw, dtype="<i2").reshape(-1, CHANNELS).astype(np.float64), fs


# ───────────────────── 버스트 조립 ─────────────────────

class Burst:
    """게이트가 열린(또는 type 2 가 연속으로 오는) 구간 하나."""

    def __init__(self, node=0):
        self.node = node
        self.chunks = []
        self.frames = 0
        self.lost = 0
        self.packets = 0
        self.last_seq = None
        self.t0 = time.time()
        self.last = self.t0

    def feed(self, seq, raw, n):
        if self.last_seq is not None:
            gap = (seq - self.last_seq) & 0xFFFFFFFF
            if 1 < gap < 1000:
                self.lost += gap - 1
        self.last_seq = seq
        if raw:
            self.chunks.append(raw)
            self.frames += n
        self.packets += 1
        self.last = time.time()

    def array(self):
        raw = b"".join(self.chunks)
        a = np.frombuffer(raw, dtype="<i2")
        a = a[:(len(a) // CHANNELS) * CHANNELS]
        return a.reshape(-1, CHANNELS).astype(np.float64)


def send_cmd(sock, addrs, cmd):
    """노드에 명령을 보냅니다. **소리가 온 그 주소로 그대로** 답합니다.

    addrs 는 {노드번호: (ip, port)} 입니다. 세 번 바뀌었습니다.

    1. (ip, 5006) 고정 — 같은 랜에서만 맞습니다. 노드가 5006 에 바인딩한
       소켓으로 소리도 보내서 출발지 포트가 5006 이거든요. NAT 을 건너면
       매핑된 포트가 5006 이 아니라 아무 데도 안 갑니다.
    2. 출발지 (ip, port) 를 집합으로 — NAT 은 넘었는데, 같은 NAT 뒤에 노드가
       두 대면 IP 가 같아서 한 대로 합쳐집니다.
    3. 지금 — 노드 번호로 키를 잡습니다. 같은 공유기 뒤에 여러 대가 있어도
       각자에게 갑니다.

    주의: 전송이 멈춘 동안(OFF)에는 NAT 매핑이 만료돼 명령이 안 닿을 수
    있습니다. 노드 쪽에서 15~20초마다 작은 패킷을 보내 줘야 합니다.
    """
    for nid in sorted(addrs):
        a = addrs[nid]
        ip, port = a if isinstance(a, tuple) else (a, NODE_CMD_PORT)
        sock.sendto(cmd.encode(), (ip, port))
    print(f"\n[명령] {cmd} → 노드 {len(addrs)}대")


# ───────────────── 증폭 자동 조절 ─────────────────
# GAIN_SHIFT 는 작을수록 크게 들립니다 (int16 = raw32 >> shift).
#
# 기준은 '작음' 이 아니라 '포화' 입니다. shift 를 내려도 SNR 은 1dB 도 안
# 좋아집니다 — 24비트 안에 이미 있는 비트를 위로 미는 것뿐입니다. 대신 깨지면
# 각도가 틀어집니다: 가까운 쪽 마이크가 먼저 깨져서 파형 꼭대기가 잘리고,
# 그게 채널마다 다르게 일어나 시간차에 치우침이 생깁니다.
#
# 그래서 자동 조절은 **깨짐에는 빠르게, 키우는 데는 느리게** 갑니다.
AG_MIN, AG_MAX = 12, 16   # 12 미만은 얻는 게 없고(이미 안 잘림) 여유만 깎입니다.
AG_START = 13             # 포화가 102dB SPL — 트레이 앞 울음도 안 깨집니다
AG_CLIP = 31800           # 이 값을 넘은 표본은 깨진 것으로 봅니다 (32768의 97%)
AG_CLIP_WIN = 2.0         # 깨짐을 세는 시간창 (초)
AG_CLIP_HITS = 3          # 창 안에 이만큼 깨지면 증폭을 줄입니다

# ── 세 구역 ──
# 유지: 피크가 목표대 안이거나, 아예 소리가 없을 때. 아무것도 안 합니다.
# 내림(증폭을 키움): **소리는 있는데** 계속 작을 때만.
# 올림(증폭을 줄임): 깨질 때.
#
# AG_FLOOR 가 핵심입니다. 이게 없으면 조용한 방에서 피크 3% 가 '작다'로 읽혀서
# 소리도 없는데 하한까지 걸어 내려갑니다. 그러다 큰 소리 한 번에 도로 올라오고,
# 그게 12-13-14-13-12 진동의 정체였습니다. 소리가 없으면 판단을 안 합니다.
AG_BAND_LO = 0.25         # 목표대 아래 끝 (이 위면 유지)
AG_BAND_HI = 0.75         # 목표대 위 끝 (참고용 — 실제 하향은 깨짐으로 판단)
AG_FLOOR = 0.02           # 이보다 작으면 '소리가 없다'고 보고 판단 보류
AG_LOW_SEC = 30.0         # 작은 상태가 이만큼 이어져야 키웁니다
AG_HOLD_UP = 3.0          # 줄인 뒤 다시 판단할 때까지 (초)
AG_HOLD_DOWN = 15.0       # 키운 뒤 (키우는 쪽이 위험해서 더 깁니다)
AG_BUDGET = 3             # 이 시간 안에 바꿀 수 있는 횟수
AG_BUDGET_SEC = 60.0      # 그 시간창 (초)
AG_BUSY_HOLD = 2.0        # 울음을 분석한 뒤 이만큼은 안 건드립니다 (초)
AG_CONFIRM_SEC = 5.0      # 보낸 값을 노드가 이 안에 확인하면 정상, 넘으면 샌 것


class AutoGain:
    """노드의 GAIN_SHIFT 를 피크를 보며 스스로 맞춥니다.

    노드는 지금 몇으로 돌고 있는지 패킷에 안 실어 보냅니다. 그래서 켤 때
    시작값을 한 번 명시적으로 보내서 양쪽을 맞춘 뒤, 거기서부터 움직입니다.
    """

    def __init__(self, send, lo=AG_MIN, hi=AG_MAX, start=AG_START):
        self.send = send              # send(shift) — 노드에 "GAIN n" 을 보냄
        self.lo, self.hi = lo, hi
        self.start = min(max(start, lo), hi)
        self.on = False
        self.shift = None             # 우리가 마지막으로 보낸 값
        self.clips = []               # 깨진 시각들
        self.loud_t = 0.0             # 마지막으로 목표대 안에 들었던 시각
        self.sig_t = 0.0              # 마지막으로 '소리'라 할 만한 게 있던 시각
        self.busy_t = 0.0             # 마지막으로 울음을 분석하던 시각
        self.changed = []             # 바꾼 시각들 (횟수 제한용)
        self.hold = 0.0               # 이 시각까지는 판단을 쉽니다
        self.zone = "off"             # off / down / up / band / silent / busy
        self.why = ""
        self.log = []                 # [(시각, 값, 이유)] 최근 것부터
        self._seen = 0                # 노드가 헤더로 알려 준 값 (0 = 옛 펌웨어)
        self._seen_t = 0.0
        self.pending = None           # 보냈는데 노드가 아직 확인 안 한 값
        self.pending_t = 0.0

    def enable(self, on, now=None):
        now = now or time.time()
        self.on = bool(on)
        self.clips.clear()
        self.changed.clear()
        self.loud_t = self.sig_t = now
        self.busy_t = 0.0
        self.hold = now + AG_HOLD_UP
        if self.on:
            # 노드 값을 모르니 시작값을 보내 맞춥니다
            n = self.shift if self.shift is not None else self.start
            self._set(min(max(n, self.lo), self.hi), "자동 조절 시작", now,
                      budget=False)
        else:
            self.why = "꺼짐"

    def _set(self, n, why, now, budget=True):
        self.shift = n
        self.why = why
        self.pending, self.pending_t = n, now
        self.send(n)
        if budget:        # 켤 때 맞추는 시작값은 보정이 아니라 초기화입니다
            self.changed.append(now)
            del self.changed[:-16]
        self.log.insert(0, (now, n, why))
        del self.log[8:]
        print(f"\n[증폭 자동] GAIN_SHIFT {n} ({why})")

    def _judge(self, now):
        """지금이 어느 구역인지. (구역, 사람이 읽을 사유)

        올림  = 증폭을 줄임 (shift+1). 깨질 때만.
        내림  = 증폭을 키움 (shift-1). **소리는 있는데** 계속 작을 때만.
        유지  = 나머지 전부. 목표대 안, 소리 없음, 울음 분석 중, 한계 도달.
        """
        if not self.on:
            return "off", "꺼짐"
        if self.shift is None:
            return "band", "노드 값을 아직 모름"

        recent = len([t for t in self.clips if now - t <= AG_CLIP_WIN])
        if recent >= AG_CLIP_HITS:
            if self.shift >= self.hi:
                return "band", f"깨지는데 더 줄일 수 없음 (상한 {self.hi})"
            return "down", f"{AG_CLIP_WIN:.0f}초에 깨짐 {recent}번"

        # 유지 1 — 울음을 분석하는 중에는 안 건드립니다. 중간에 증폭이 바뀌면
        # 한 울음 안에서 음량이 튀어서 onset 창과 시간차 계산이 어긋납니다.
        if now - self.busy_t < AG_BUSY_HOLD:
            return "busy", "울음 분석 중 — 유지"

        # 유지 2 — 소리가 없으면 판단하지 않습니다. 이게 진동을 막는 핵심입니다.
        if now - self.sig_t > AG_LOW_SEC:
            return "silent", f"소리 없음 (피크 {AG_FLOOR * 100:.0f}% 미만) — 유지"

        # 유지 3 — 최근에 목표대 안에 든 적이 있으면 그대로 둡니다.
        if now - self.loud_t <= AG_LOW_SEC:
            return "band", (f"목표대 {AG_BAND_LO * 100:.0f}~"
                            f"{AG_BAND_HI * 100:.0f}% — 유지")

        if self.shift <= self.lo:
            return "band", f"작은데 더 키울 수 없음 (하한 {self.lo})"
        return "up", (f"{AG_LOW_SEC:.0f}초 동안 소리는 있는데 "
                      f"{AG_BAND_LO * 100:.0f}% 미만")

    def feed(self, peak, now=None, busy=False):
        """네 채널 최대값(0~32768). busy 면 울음을 분석하는 중입니다."""
        now = now or time.time()
        if peak >= AG_CLIP:
            self.clips.append(now)
            del self.clips[:-64]
        if peak >= AG_BAND_LO * 32768:
            self.loud_t = now
        if peak >= AG_FLOOR * 32768:
            self.sig_t = now
        if busy:
            self.busy_t = now

        self.zone, why = self._judge(now)
        if self.zone in ("off", "band", "silent", "busy"):
            self.why = why
            return
        if now < self.hold:
            self.why = f"{why} (대기 {self.hold - now:.1f}초)"
            return
        # 횟수 제한 — 자주 바뀌는 것 자체가 불안정입니다
        spent = len([t for t in self.changed if now - t <= AG_BUDGET_SEC])
        if spent >= AG_BUDGET:
            self.why = (f"{why} — 그런데 {AG_BUDGET_SEC:.0f}초에 "
                        f"{AG_BUDGET}번을 다 써서 유지")
            self.hold = now + AG_HOLD_DOWN
            return

        if self.zone == "down":                 # 깨짐 → 증폭을 줄입니다
            self._set(self.shift + 1, why, now)
            # 줄였으니 피크가 절반이 됩니다. 옛 깨짐으로 또 줄이면 안 됩니다.
            self.clips.clear()
            self.loud_t = self.sig_t = now
            self.hold = now + AG_HOLD_UP
        else:                                   # 작음 → 증폭을 키웁니다
            self._set(self.shift - 1, why, now)
            self.loud_t = self.sig_t = now      # 키웠으니 피크가 두 배가 됩니다
            self.hold = now + AG_HOLD_DOWN

    def observe(self, node_shift, now=None):
        """노드가 헤더로 알려 준 제 GAIN_SHIFT. 옛 펌웨어는 0 을 보냅니다.

        노드가 재부팅하면 펌웨어 기본값으로 돌아가는데 노트북은 그걸 모릅니다.
        그래서 노드가 말해 주는 값을 믿되, **바로** 믿지는 않습니다. 명령을 보낸
        직후에는 아직 옛 값을 실은 패킷이 날아오고 있기 때문입니다. 같은 값이
        잠시 이어지고 대기도 끝났을 때만 받아들입니다.
        """
        now = now or time.time()
        if not (self.lo - 2 <= node_shift <= self.hi) or node_shift == 0:
            return                      # 0 = 옛 펌웨어, 범위 밖 = 쓰레기값
        if node_shift != self._seen:
            self._seen, self._seen_t = node_shift, now
            return

        # 보낸 명령이 아직 확인 안 됐으면, 노드가 말하는 옛 값을 믿지 않습니다.
        # 노드가 새 값을 적용해 보고하기까지 몇 초 걸립니다(패킷이 쌓여 있고
        # 노드 쪽 명령 처리도 한 박자 늦습니다). 그 틈에 옛 값을 따라가면
        # 노트북이 자기 명령을 스스로 취소해서 13-12-13 으로 왔다갔다 합니다.
        # 실제로 그렇게 세 번 되돌렸습니다.
        if self.pending is not None:
            if node_shift == self.pending:
                self.pending = None                 # 노드가 확인했습니다
            elif now - self.pending_t < AG_CONFIRM_SEC:
                return                              # 아직 가는 중
            else:
                print(f"\n[증폭] GAIN {self.pending} 이 전달되지 않은 것 같습니다 "
                      f"({AG_CONFIRM_SEC:.0f}초 무응답) — 노드 값을 따릅니다")
                self.pending = None

        if (node_shift != self.shift and now - self._seen_t > 0.5
                and now >= self.hold):
            print(f"\n[증폭] 노드가 {node_shift} 로 돌고 있습니다 "
                  f"(우리가 알던 값 {self.shift}) — 노드 쪽을 따릅니다")
            self.shift = node_shift
            self.why = "노드 값에 맞춤 (재부팅 추정)"
            self.log.insert(0, (now, node_shift, "노드가 알려 줌"))
            del self.log[8:]

    def state(self, now=None):
        now = now or time.time()
        return {
            "on": self.on,
            "shift": self.shift,
            "node_shift": self._seen,
            "pending": self.pending,
            "lo": self.lo, "hi": self.hi,
            "zone": self.zone,
            "clips": len([t for t in self.clips if now - t <= AG_CLIP_WIN]),
            "hits": AG_CLIP_HITS, "win": AG_CLIP_WIN,
            "quiet_sec": round(now - self.loud_t, 1) if self.on else 0.0,
            "silent_sec": round(now - self.sig_t, 1) if self.on else 0.0,
            "left": max(0, AG_BUDGET - len(
                [t for t in self.changed if now - t <= AG_BUDGET_SEC])),
            "budget": AG_BUDGET, "budget_sec": AG_BUDGET_SEC,
            "band": [AG_BAND_LO * 100, AG_BAND_HI * 100],
            "low_sec": AG_LOW_SEC, "low_pct": AG_BAND_LO * 100,
            "hold": max(0.0, round(self.hold - now, 1)),
            "why": self.why,
            "log": [{"t": time.strftime("%H:%M:%S", time.localtime(t)),
                     "n": n, "why": w} for t, n, w in self.log],
        }


def local_ips():
    """이 노트북의 IPv4 주소들. 169.254(링크 로컬)와 127 은 뺍니다."""
    out = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith(("127.", "169.254.")) and ip not in out:
                out.append(ip)
    except OSError:
        pass
    return out


_PREFIX_CACHE = (None, {})


def prefix_map(ips):
    """IPv4 주소 → 프리픽스 길이.

    **/24 로 가정하면 안 됩니다.** 아이폰 핫스팟은 /28 이라 직접 브로드캐스트가
    x.x.x.255 가 아니라 x.x.x.15 입니다. .255 로 보내면 서브넷 밖이라 게이트웨이로
    가서 버려집니다 (Firmware 세션이 Get-NetIPAddress 로 확인해 줬습니다).

    넷마스크를 파이썬 표준 라이브러리로 얻을 방법이 없어서 OS 도구를 한 번
    부릅니다. 윈도우는 PowerShell, 맥과 리눅스는 ifconfig 입니다. 주소 목록이
    그대로면 캐시를 씁니다.
    """
    global _PREFIX_CACHE
    key = tuple(sorted(ips))
    if _PREFIX_CACHE[0] == key:
        return _PREFIX_CACHE[1]
    out = {}
    try:
        import subprocess
        if sys.platform == "win32":
            p = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-NetIPAddress -AddressFamily IPv4 | "
                 'ForEach-Object { "$($_.IPAddress) $($_.PrefixLength)" }'],
                capture_output=True, text=True, timeout=8)
            for line in p.stdout.splitlines():
                part = line.split()
                if len(part) == 2 and part[1].isdigit():
                    out[part[0]] = int(part[1])
        else:
            # 맥과 리눅스 — ifconfig 의 "inet A netmask 0xffffff00" 꼴.
            # 리눅스는 netmask 를 점 표기로 내기도 해서 둘 다 받습니다.
            p = subprocess.run(["ifconfig"], capture_output=True,
                               text=True, timeout=8)
            for line in p.stdout.splitlines():
                t = line.split()
                if len(t) < 4 or t[0] != "inet":
                    continue
                ip = t[1]
                mask = None
                for k, w in enumerate(t):
                    if w in ("netmask", "mask") and k + 1 < len(t):
                        mask = t[k + 1]
                        break
                if mask is None:
                    continue
                try:
                    if mask.startswith("0x"):
                        bits = bin(int(mask, 16)).count("1")
                    elif "." in mask:
                        bits = sum(bin(int(o)).count("1")
                                   for o in mask.split("."))
                    else:
                        bits = int(mask)
                    out[ip] = bits
                except ValueError:
                    continue
    except Exception as e:
        print(f"\n[알림] 넷마스크를 못 읽었습니다 ({type(e).__name__}) — "
              "전체 브로드캐스트만 씁니다")
    _PREFIX_CACHE = (key, out)
    return out


def bcast_addrs():
    """이 노트북이 붙어 있는 망의 브로드캐스트 주소들.

    프리픽스를 모르는 주소는 **직접 브로드캐스트를 만들지 않습니다.** 틀린
    주소로 보내 봐야 버려지고, 운 나쁘면 엉뚱한 망으로 나갑니다. 그런 경우엔
    255.255.255.255 하나로 갑니다.
    """
    ips = local_ips()
    pref = prefix_map(ips)
    out = set()
    for ip in ips:
        n = pref.get(ip)
        if n is None or not (8 <= n <= 30):
            continue
        try:
            v = struct.unpack("!I", socket.inet_aton(ip))[0]
        except OSError:
            continue
        mask = (0xFFFFFFFF << (32 - n)) & 0xFFFFFFFF
        out.add(socket.inet_ntoa(struct.pack("!I", v | (~mask & 0xFFFFFFFF))))
    out.add("255.255.255.255")        # 직접 브로드캐스트가 막힐 때의 보루
    return sorted(out)


def send_beacon(sock, targets, port):
    """'서버 여기 있다' 를 브로드캐스트합니다.

    노드가 받으면 **보낸 쪽 IP** 를 서버 주소로 씁니다. 그래서 노트북 IP 가
    바뀌어도, 공유기가 바뀌어도, 사람이 시리얼에 아무것도 안 쳐도 따라옵니다.
    노드는 이미 5006 에서 명령을 듣고 있어서 포트를 새로 열 필요가 없습니다.

    ⚠️ 인증이 없습니다. UDP 출발지 IP 는 **위조할 수 있고**, 같은 망의 누구든
    KASRV 를 뿌려서 노드가 소리를 자기 쪽으로 보내게 할 수 있습니다. 전에
    여기 '위조할 수 없다'고 적어 뒀는데 사실이 아니었습니다.

    지금은 조별 과제 수준이라 그대로 둡니다. 실제로 쓰려면 노드와 나눠 가진
    키로 서명해야 하고, 공인 서버를 쓸 때는 노드에서 KASRV 를 아예 무시하고
    SERVER 로 넣은 주소만 쓰게 해야 합니다 (브로드캐스트는 인터넷을 못 건넙니다).
    """
    msg = f"KASRV {port}".encode()
    for ip in targets:
        try:
            sock.sendto(msg, (ip, NODE_CMD_PORT))
        except OSError:
            pass                      # 꽂혀 있지 않은 어댑터 — 조용히 넘깁니다


def read_key():
    """눌린 키 하나를 가져옵니다. 없으면 None. 막히지 않습니다.

    윈도우는 msvcrt, 맥과 리눅스는 select 로 봅니다. 예전에는 msvcrt 뿐이라
    맥에서 s/a/q 가 통째로 안 먹었습니다. 화면으로도 같은 일을 할 수 있지만,
    터미널만 보고 있을 때 키가 안 되면 멈춘 줄 압니다.

    터미널이 아닐 때(nohup, launchd, 파이프)는 그냥 None 을 냅니다.
    """
    try:
        import msvcrt
        if msvcrt.kbhit():
            return msvcrt.getch().decode(errors="ignore").lower()
        return None
    except ImportError:
        pass

    # 맥과 리눅스 — 한 글자씩 받게 터미널을 cbreak 로 바꿨다 되돌립니다
    try:
        import select
        import termios
        import tty
    except ImportError:
        return None
    if not sys.stdin.isatty():
        return None
    fd = sys.stdin.fileno()
    try:
        old = termios.tcgetattr(fd)
    except Exception:
        return None
    try:
        tty.setcbreak(fd)
        if select.select([sys.stdin], [], [], 0)[0]:
            return sys.stdin.read(1).lower()
    except Exception:
        return None
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        except Exception:
            pass
    return None


# ───────────────────────── 실행 ─────────────────────────

def analyze_as_asked(x, fs, offsets, args, f0=0.0):
    """
    --window 설정대로 계산. both 면 onset 과 full 을 둘 다 내서 비교 문구까지.
    (주 결과, 비교 문구 또는 None)
    """
    if args.window != "both":
        return analyze(x, fs, offsets, args.calib, args.window, args.mask, f0), None
    a = analyze(x, fs, offsets, args.calib, "onset", args.mask, f0)
    b = analyze(x, fs, offsets, args.calib, "full", args.mask, f0)
    if a is None or b is None:
        return a or b, None
    gap = abs((a["theta"] - b["theta"] + 180) % 360 - 180)
    extra = (f"onset {a['theta']:+.1f}° (신뢰 {a['conf']:.2f}, 창 {a['nwin']}개)"
             f"  vs  full {b['theta']:+.1f}° (신뢰 {b['conf']:.2f}, 창 {b['nwin']}개)"
             f"  차이 {gap:.1f}°")
    return (a if a["conf"] >= b["conf"] else b), extra


def run_offline(args, offsets):
    x, fs = load_wav(args.wav)
    print(f"[오프라인] {args.wav}  {len(x)}프레임 {len(x) / fs:.2f}초 {fs}Hz")

    cry, f0 = None, 0.0
    if HAVE_CRY and not args.all:
        try:
            cry, f0 = judge_cry(CryDetector(fs, model=args.model), x)
        except Exception as e:
            print(f"[울음 판별] CryDetector 를 못 만들었습니다 ({e})")

    res, extra = analyze_as_asked(x, fs, offsets, args, f0)
    bad_pol = polarity_check(x, fs)
    if res is None:
        sys.exit("너무 짧습니다 (창 1024샘플 이상 필요)")
    if args.calib:
        data = save_calib([res["tau"]])
        print(f"[보정 저장] {CALIB_PATH}  버스 오프셋 {data['bus_offset']:+.2f} 샘플")
    report(res, os.path.basename(args.wav), cry, extra)
    warn_polarity(bad_pol)


def run_live(args, offsets):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 21)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.bind(("0.0.0.0", args.port))
    sock.settimeout(0.2)
    try:                                   # 처리가 잠깐 늦어도 패킷이 버려지지 않게
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
    except OSError:
        pass
    # 윈도우에서 노드 명령(5006)을 보냈는데 받는 쪽이 없으면 ICMP 가 되돌아오고,
    # 그 다음 recvfrom 이 WinError 10054 로 죽습니다. 수신 루프가 통째로 멈춰서
    # 화면이 '멈춘 것처럼' 보입니다 — 실제로 한 번 당했습니다.
    # (SIO_UDP_CONNRESET 로 끄는 방법은 파이썬 socket.ioctl 이 받지 않습니다.
    #  그래서 아래 recvfrom 에서 ConnectionResetError 를 그냥 넘깁니다.)

    detector = None
    model_kind, model_err = None, None
    if HAVE_CRY and not args.all:
        try:
            detector = CryDetector(SAMPLE_RATE, model=args.model)
            yam = getattr(detector, "yam", None)
            model_kind = getattr(yam, "kind", None) if yam else None
            model_err = getattr(yam, "err", None) if yam else None
            if not args.model:
                print("[울음 판별] ⚠ YAMNet 없이 규칙 기반만 — "
                      "웃음소리를 울음과 구분하지 못합니다. --model 로 주세요")
            elif model_kind:
                print(f"[울음 판별] YAMNet 켜짐 ({model_kind})")
        except Exception as e:                      # 생성자 모양이 다를 수 있습니다
            print(f"[울음 판별] CryDetector 를 못 만들었습니다 ({e}) — 전부 계산합니다")
            model_err = f"{type(e).__name__}: {e}"
    elif not HAVE_CRY:
        print("[울음 판별] cry_detect.py 가 없어 모든 버스트의 각도를 계산합니다")

    global SIGN_X, SIGN_Y
    addrs, burst, calib_samples = {}, None, []      # {노드번호: (ip, port)}
    _greeted = set()        # STREAM 과 GAIN 을 보낸 노드. 주소만 바뀌면 다시 안 보냅니다
    orient_n, orient_i, orient_hold = [], 0, 0.0
    # 흘려듣기 상태 — 최근 몇 초를 링으로 들고 있다가 울음이 뜨면 바로 씁니다
    live = bool(args.live) and not args.calib and not args.orient
    ring, ring_n, live_t0 = [], 0, time.time()
    was_cry = False
    last_doa = 0.0
    # temi 가 내는 소리를 울음이 없는 동안 배워 두고 뺍니다
    ego = EgoNoise(SAMPLE_RATE, D, C_SOUND) if live and not args.no_denoise else None
    rec = StreamRecorder(args.rec) if (live and args.rec) else None
    if rec:
        print(f"[녹음] 쓸 수 있음 — 웹 /rec 에서 시작/중지. 저장 위치 {args.rec} (1분 약 23MB)")
    net = {"rx": 0, "lost": 0, "gaps": 0, "gaps_lost": 0, "max_gap_ms": 0,
           "stalls": 0, "max_proc_ms": 0, "since": time.time(),
           "holes": 0, "hole_ms": 0.0, "audio_ms": 0.0}
    net_seq = {}          # 노드별 마지막 seq 와 도착 시각
    rp_ctl = {"stop": False, "thread": None}
    src_prev = [False]    # 직전 패킷이 재생분이었나
    if ego:
        print("[소음 빼기] 켜짐 — 조용한 동안 temi 소음을 스스로 배웁니다 (약 7초)")

    # ── 실시간 화면 ──  UDP 는 한 프로세스만 잡을 수 있어서 여기 안에서 띄웁니다
    web = {"node": None, "ip": "", "mode": "AUTO", "level": [], "ch": [0, 0, 0, 0],
           "pkt": 0, "lost": 0, "bad_pol": [], "burst": None,
           "last_rx": 0.0, "port": args.port,
           "live": None, "cryhist": [], "cryhits": [], "live_on": False,
           "live_rx": 0.0, "quiet": False,
           "doa": None, "doahist": [], "map": None,
           "wave": [], "peak": 0.0, "clip": 0.0, "gain": None, "beacon": 0.0,
           "ag": None, "noise": ego.state() if ego else None,
           # SoundSense 가 내보낼 때 쓰는 값
           "event": None, "calib_ok": FORCE_CALIBRATED or (bool(offsets) and bool(load_signs())),
           "cal": None, "signs": [SIGN_X, SIGN_Y],
           "rec": None, "recs": [], "replay": None, "net": None,
           # 방위각 화면의 소음 빼기. 기본으로 켭니다 — 더 정확하고(12/18 녹음), 끈 상태의
           # 일반 계산+지도가 무거워 울음이 잡히면 수신이 밀렸습니다. SS_DENOISE_DOA=0 이면 끕니다.
           "denoise": os.environ.get("SS_DENOISE_DOA", "1") != "0", "doa_note": "",
           "signs_ok": bool((load_calib() or {}).get("x_sign") is not None),
           # 모델이 안 올라왔는데 /api/cry 가 멀쩡해 보이면 배포 확인이 못
           # 잡습니다. 규칙만 남으면 웃음소리를 울음으로 보니까요.
           "model": model_kind, "model_err": model_err,
           "cry_last": 0.0}
    web["live_on"] = live

    # ── SoundSense: 울음 정보 내보내기 (WebSocket) ──
    # 대시보드(8080)와 포트를 나눕니다. 거기 쓰는 ThreadingHTTPServer 가
    # WebSocket 을 못 해서입니다. 안 띄우면 publish 는 빈 함수가 됩니다.
    publish = lambda *_a, **_k: None                       # noqa: E731
    soundsense_snapshot = lambda _w, phase=None: None      # noqa: E731
    SS_HOLD = 3.0          # soundsense.CRY_HOLD_SEC 와 같아야 합니다
    if args.ws:
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import soundsense
            publish = soundsense.start(args.ws, web)
            soundsense_snapshot = soundsense.snapshot
            SS_HOLD = soundsense.CRY_HOLD_SEC
        except Exception as e:
            print(f"[SoundSense] 못 띄웠습니다 ({e}) — 측정은 계속합니다")

    # ── 방향 계산 (별도 스레드) ──
    # 방향 계산은 무겁다. 수신 루프에서 하면 그 시간 동안 오디오 수신과 화면 갱신이
    # 같이 멈춘다. 그래서 일꾼 스레드 둘에 맡긴다. 하나는 울음 계산, 하나는 라이브
    # 방위각이다. 라이브 방위각은 이전 계산이 안 끝났으면 건너뛴다(쌓이지 않게).
    from concurrent.futures import ThreadPoolExecutor
    import traceback
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="doa")
    live_job = [None]

    def cry_job(x, dur, ego_now, nid, ep=None):
        try:
            if ep is not None and ego_now is not None and ego_now.ready:
                # 방향을 모으는 중이고 소음 학습이 끝났으면, 쓰는 값인 '소음 뺀 계산'(약 50ms)만
                # 합니다. 예전에는 일반 계산 두 번과 극성 검사(약 600ms)까지 1초마다 해서
                # 수신이 밀리고 버퍼가 넘쳐 패킷을 버렸습니다.
                try:
                    sep = ego_now.locate(x, offsets, (SIGN_X, SIGN_Y))
                except Exception as e:
                    print(f"\n[소음 빼기] 방향 계산 실패 ({e})")
                    sep = None
                if sep is not None:
                    ep["samples"].append({"t": time.time(), "theta": float(sep["theta"]),
                                          "conf": float(sep["quality"]), "width": sep["width"],
                                          "imp": False, "pol": False})
                    print(f"\n[방향 표본] {sep['theta']:+.1f}°  품질 {sep['quality']:.2f}  "
                          f"폭 {sep['width']:.0f}°  ({len(ep['samples'])}번째)")
                return                  # 소음보다 큰 소리가 없으면 표본을 안 남깁니다
            res, extra = analyze_as_asked(
                x, SAMPLE_RATE, offsets, args, 0.0)
            sep = None
            if ego_now:
                try:
                    sep = ego_now.locate(x, offsets, (SIGN_X, SIGN_Y))
                except Exception as e:
                    print(f"\n[소음 빼기] 방향 계산 실패 ({e})")
            if res is not None:
                stamp = time.strftime("%H:%M:%S") + "  흘려듣기"
                if sep:
                    # 방위각 화면(일반 계산)과 소음 뺀 계산이 다르게 나오는 일이 있어
                    # 둘을 나란히 찍습니다. 쓰는 것은 소음 뺀 쪽입니다.
                    gap = abs((res["theta"] - sep["theta"] + 180) % 360 - 180)
                    print(f"\n[방향 비교] 일반 {res['theta']:+.1f}° (신뢰 {res['conf']:.2f})"
                          f"  /  소음 뺀 {sep['theta']:+.1f}° (신뢰 {sep['conf']:.2f})"
                          f"  차이 {gap:.0f}°" + ("  ⚠ 크게 다름" if gap > 60 else ""))
                    # 배선 점검도 소음을 뺀 값으로 합니다. 안 그러면
                    # temi 소음 때문에 배선 이상이라고 잘못 알립니다.
                    bad_pol = polarity_from(sep["pol"])
                    res.update(theta=sep["theta"], conf=sep["conf"])
                    res["tau"] = {
                        k: v - float(offsets.get(f"{k[0]}{k[1]}", 0.0))
                        for k, v in sep["tau"].items()}
                    report_ego(sep, stamp)
                else:
                    bad_pol = polarity_check(x, SAMPLE_RATE)
                    if ego_now:
                        # 소음보다 큰 소리가 없었다는 뜻이라 못 믿습니다
                        res["conf"] = min(res["conf"], 0.2)
                    report(res, stamp, True, extra)
                warn_polarity(bad_pol)
                web["bad_pol"] = [[i, round(v, 2)] for i, v in bad_pol]
                web["burst"] = {
                    "t": time.strftime("%H:%M:%S"),
                    "dur": round(dur, 2),
                    "cry": True, "has_angle": True,
                    "theta": round(float(res["theta"]), 1),
                    "turn_by": round(TURN_SIGN * float(res["theta"]), 1),
                    "conf": round(float(res["conf"]), 2),
                    "side": side_of(res["theta"]),
                    "onsets": int(res.get("nwin", -1)),
                    "tau": {f"{i + 1}{j + 1}": round(float(v), 2)
                            for (i, j), v in res["tau"].items()},
                    "sent": bool(args.post and not bad_pol),
                    "why": "배선 이상" if bad_pol else "",
                }
                imp = tau_impossible(res)
                warn_impossible(imp)
                if imp:
                    print("   [전송 보류] 불가능한 시간차")
                elif args.post:
                    post_async(args.post, res, nid, True)

                if ep is not None:
                    # 모으는 중 — 알리지 않고 표본만 남깁니다. 확정은 ep_tick 이 합니다.
                    th_, cf_, wd_ = ((sep["theta"], sep["quality"], sep["width"]) if sep
                                     else (res["theta"], res["conf"], (web.get("map") or {}).get("width")))
                    ep["samples"].append({"t": time.time(), "theta": float(th_),
                                          "conf": float(cf_), "width": wd_,
                                          "imp": bool(imp), "pol": bool(bad_pol)})
                    return
                # ── SoundSense 로 알립니다 ──
                # 막지 않습니다. 배선이 이상하면 각도 대신
                # warn 에 hardware 를 실어 보내고, 쓸지 말지는
                # 받는 쪽이 정합니다. 우리는 판단하지 않습니다.
                t_now = time.time()
                lv = web.get("live") or {}
                mp = web.get("map") or {}
                # 아직 안 끝난 울음이 있으면 **그걸 갱신**합니다.
                # 새로 만들면 한 번 우는 동안 event_id 가 여러
                # 개로 쪼개져서, 받는 쪽이 알림을 여러 번 띄웁니다
                # (맥 세션 실측: 5초 울음이 39.6도와 39.9도
                #  두 건으로 나뉨). 이어지는 동안은 track 입니다.
                prev = web.get("event")
                cont = bool(prev and prev.get("phase") != "end")
                ph = "track" if cont else "final"
                web["event"] = {
                    "event_id": (prev["event_id"] if cont
                                 else f"cry_{int(t_now)}_{nid}"),
                    "phase": ph,
                    "started": prev["started"] if cont else t_now,
                    "updated": t_now,
                    "score": lv.get("score"),
                    "yamnet": lv.get("yam"),
                    "theta": round(float(res["theta"]), 1),
                    "conf": round(float(res["conf"]), 3),
                    "width_deg": (sep["width"] if sep
                                  else mp.get("width")),
                    "impossible": bool(imp),
                }
                publish(soundsense_snapshot(web, phase=ph))
        except Exception:
            print("\n[울음 방향 계산 실패]\n" + traceback.format_exc())

    # ── 웹에서 하는 보정 ──
    # 대시보드(/calib)에서 단추를 누르고 박수를 치면, 라이브 방위각 계산(live_doa)이 낸
    # 지연을 모아 방향 부호와 버스 오프셋을 정합니다. 결과는 '적용' 을 눌러야
    # doa_calib.json 에 저장되고 서버를 끄지 않고 바로 쓰입니다.
    CAL_NEED = 15            # 단계마다 모을 표본 수
    CAL_MIN_PEAK = 1500.0    # 이보다 작은 소리는 표본으로 안 칩니다 (만점 32768)
    CAL_MIN_SHARP = 2.0      # 피크가 이만큼 또렷해야 표본으로 칩니다
    cal_buf = []
    cal_off = []             # 오프셋 단계에서 모은 표본(적용할 때까지 보관)

    # ── 울음 방향 확정 (SETTLE_SEC) ──
    # 울음이 시작되면 에피소드를 열고, 울고 있는 동안 SETTLE_EVERY 마다 방향 표본을
    # 모읍니다. SETTLE_SEC 가 지나면(또는 그 전에 울음이 끝나면) 표본을 합쳐 각도를
    # 한 번 확정해 final 로 보내고, 그 뒤에는 track 으로 갱신합니다.
    ep_box = [None]

    def settle_pick(samples):
        """표본들에서 각도 하나를 고릅니다.
        각도: 원형 중앙값(다른 표본들과의 각도 차 합이 가장 작은 표본). 튀는 값에 강합니다.
        신뢰도: 표본 신뢰도의 중앙값 × 일관성(R, 방향이 한곳에 모인 정도)."""
        good = [q for q in samples if q["conf"] >= SETTLE_CONF and not q["imp"]]
        if len(good) < max(SETTLE_MIN_N, SETTLE_MIN_FRAC * len(samples)):
            return None

        def dist(a, b):
            return abs((a - b + 180.0) % 360.0 - 180.0)

        def cmedian(items):
            return min((q["theta"] for q in items),
                       key=lambda t: sum(dist(t, q["theta"]) for q in items))
        th = cmedian(good)
        keep = [q for q in good if dist(q["theta"], th) <= 60.0]
        if len(keep) >= SETTLE_MIN_N:
            good = keep
            th = cmedian(good)
        a_ = np.radians([q["theta"] for q in good])
        R = float(math.hypot(np.sin(a_).mean(), np.cos(a_).mean()))
        conf = float(np.median([q["conf"] for q in good])) * R
        ws = [q["width"] for q in good if q.get("width") is not None]
        return {"theta": float(th), "conf": float(np.clip(conf, 0.0, 1.0)),
                "width": float(np.median(ws)) if ws else None,
                "n": len(good), "all": len(samples),
                "imp": all(q["imp"] for q in samples)}

    def ep_publish(ep, pick, phase):
        now = time.time()
        lv = web.get("live") or {}
        web["event"] = {
            "event_id": f"cry_{int(ep['t0'])}_{ep['nid']}", "phase": phase,
            "started": ep["t0"], "updated": now,
            "score": lv.get("score"), "yamnet": lv.get("yam"),
            "theta": round(pick["theta"], 1), "conf": round(pick["conf"], 3),
            "width_deg": pick["width"], "impossible": bool(pick["imp"]),
        }
        ep["pub"], ep["pub_t"] = True, now
        web["ep_pending"] = False
        if phase == "final" and rec is not None and rec.armed:
            rec.marks.append({"kind": "방향 확정", "at": round(rec.sec(), 2),
                              "theta": round(pick["theta"], 1), "conf": round(pick["conf"], 3)})
        publish(soundsense_snapshot(web, phase=phase))
        print(f"\n[울음 각도 확정] {phase}  {pick['theta']:+.1f}°  신뢰 {pick['conf']:.2f}  "
              f"(표본 {pick['n']}/{pick['all']}개, {now - ep['t0']:.1f}초)")

    def ep_tick():
        """0.25초마다. 확정할 때가 됐는지 봅니다."""
        ep = ep_box[0]
        if ep is None:
            web["ep_pending"] = False
            return
        now = time.time()
        last = web.get("cry_last") or 0.0
        if not ep["pub"]:
            web["ep_pending"] = True
            pick = settle_pick(ep["samples"])
            over = (now - last) >= SETTLE_END_GAP
            if pick and ((now - ep["t0"]) >= SETTLE_SEC or over):
                ep_publish(ep, pick, "final")
            elif over:
                print(f"\n[울음 취소] 표본이 모자라 각도를 못 냈습니다 ({len(ep['samples'])}개)")
                ep_box[0] = None
                web["ep_pending"] = False
        else:
            ev = web.get("event")
            if ev and ev.get("phase") == "end":
                ep_box[0] = None                        # 울음이 끝났습니다
            elif now - ep["pub_t"] >= 1.0 and ep["samples"] and ep["samples"][-1]["t"] > ep["pub_t"]:
                pick = settle_pick(ep["samples"])
                if pick:
                    ep_publish(ep, pick, "track")

    # ── 웹에서 녹음/재생 ──
    rec_log = []

    def rec_cmd(raw):
        """REC START <초> <이름> / REC STOP / PLAY <파일> / PLAY STOP"""
        p = raw.strip().split(None, 3)
        head = p[0].upper() if p else ""
        act = p[1].upper() if len(p) > 1 else ""
        if head == "REC" and rec is not None:
            if act == "START":
                if web.get("replay"):
                    return
                try:
                    target = max(0.0, min(float(p[2]), REC_MAX_SEC)) if len(p) > 2 else 0.0
                except ValueError:
                    target = 0.0
                rec.net0 = dict(web.get("net") or {})
                rec.start(p[3] if len(p) > 3 else "", target or REC_MAX_SEC)
            elif act == "STOP" and rec.armed:
                n1, n0 = dict(web.get("net") or {}), getattr(rec, "net0", {}) or {}
                net_now = {k: round(n1.get(k, 0) - n0.get(k, 0), 1)
                           for k in ("rx", "lost", "holes", "hole_ms", "audio_ms", "stalls")}
                meta = rec.stop({"wall_seconds": round(time.time() - rec.t0, 1),
                                 "align_ok": web.get("align_ok"),
                                 "net": net_now, "gain_shift": web.get("gain"),
                                 "signs": [SIGN_X, SIGN_Y], "offsets": dict(offsets)})
                if meta:
                    rec_log.insert(0, {"t": time.strftime("%H:%M:%S"),
                                       "file": meta["file"], "sec": meta["seconds"]})
                    del rec_log[8:]
        elif head == "PLAY" and rec is not None:
            if act == "STOP":
                rp_ctl["stop"] = True
                return
            name = os.path.basename(p[1]) if len(p) > 1 else ""
            path = os.path.join(args.rec, name)
            if not (name.lower().endswith(".wav") and os.path.isfile(path)):
                return
            if rec.armed or web.get("replay"):
                return
            try:
                start_at = float(p[2]) if len(p) > 2 else 0.0
            except ValueError:
                start_at = 0.0
            rp_ctl["stop"] = False
            th = threading.Thread(target=replay_run, args=(path, start_at), daemon=True)
            rp_ctl["thread"] = th
            web["replay"] = {"file": name, "sec": 0.0, "total": 0.0, "state": "열는 중"}
            th.start()

    def replay_run(path, start_at):
        """저장한 4채널 녹음을 노드 번호 99 의 UDP 패킷으로 자기 자신에게 쏩니다.
        실제 노드와 같은 경로(수신 → 흘려듣기 → 울음 판별 → 방향)를 그대로 지납니다."""
        FR = 128
        try:
            with wave.open(path, "rb") as w:
                if w.getnchannels() != CHANNELS or w.getsampwidth() != 2 \
                        or w.getframerate() != SAMPLE_RATE:
                    web["replay"] = {"file": os.path.basename(path), "sec": 0.0, "total": 0.0,
                                     "state": "48kHz 4채널 16비트 파일만 됩니다"}
                    time.sleep(3.0)
                    web["replay"] = None
                    return
                total = w.getnframes() / float(SAMPLE_RATE)
                w.setpos(min(int(start_at * SAMPLE_RATE), w.getnframes()))
                tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                seq, t0 = 0, time.perf_counter()
                web["replay"] = {"file": os.path.basename(path), "sec": start_at,
                                 "total": round(total, 1), "state": "재생 중"}
                while not rp_ctl["stop"]:
                    raw = w.readframes(FR)
                    if len(raw) < FR * CHANNELS * 2:
                        break
                    a = np.frombuffer(raw, "<i2").reshape(-1, CHANNELS)
                    rb = int(np.sqrt(np.mean(a[:, 0].astype(np.float64) ** 2)))
                    tx.sendto(HDR.pack(b"KA", REPLAY_NODE, 2, seq, int((time.perf_counter() - t0) * 1e6),
                                       FR, rb, rb, 1, 0) + raw, ("127.0.0.1", args.port))
                    seq += 1
                    # 5ms 이상 앞서면 그만큼 잡니다. 패킷마다 0.5ms 씩 깨어나면 파이썬 잠금(GIL)을
                    # 초당 2000번 빼앗아 수신 루프가 밀립니다.
                    ahead = seq * FR / float(SAMPLE_RATE) - (time.perf_counter() - t0)
                    if ahead > 0.005:
                        time.sleep(ahead - 0.002)
                    if seq % 100 == 0:
                        web["replay"]["sec"] = round(start_at + seq * FR / float(SAMPLE_RATE), 1)
                tx.close()
        except Exception as e:
            print(f"\n[재생 실패] {e}")
        finally:
            time.sleep(1.0)          # 꼬리에 남은 소리가 분석되도록 잠깐 둡니다
            web["replay"] = None

    def cal_state():
        if web.get("cal") is None:
            web["cal"] = {"step": None, "n": 0, "need": CAL_NEED, "msg": "",
                          "res": {}, "applied": None}
        return web["cal"]

    def cal_circ(angles):
        """각도 목록의 원형 평균(°)과 흩어짐(°). ±180 근처에서도 안 틀립니다."""
        a = np.radians(np.asarray(angles, dtype=np.float64))
        sx, cx = float(np.sin(a).mean()), float(np.cos(a).mean())
        R = math.hypot(sx, cx)
        sd = math.degrees(math.sqrt(-2.0 * math.log(max(R, 1e-6))))
        return math.degrees(math.atan2(sx, cx)), sd

    def cal_feed(xs, rr):
        """live_doa 가 계산할 때마다 부릅니다. 보정 중일 때만 표본을 모읍니다."""
        cs = web.get("cal")
        if not cs or not cs.get("step"):
            return
        step = cs["step"]
        if float(np.abs(xs).max()) < CAL_MIN_PEAK:
            cs["msg"] = "소리가 너무 작습니다 — 더 크게, 어레이 가까이에서"
            return
        if step == "offset":
            r2 = analyze(xs, SAMPLE_RATE, {}, True, "full", args.mask, 0.0)
            if r2 is None or float(np.mean(list(r2["sharp"].values()))) < CAL_MIN_SHARP:
                cs["msg"] = "소리가 흐립니다 — 박수처럼 또렷한 소리로"
                return
            cal_buf.append({k: float(r2["tau"][k]) for k in CROSS_BUS})
        else:
            if rr.get("den"):
                blurry = rr["conf"] < 0.25          # 소음 뺀 계산은 그 신뢰도로 거릅니다
            else:
                blurry = float(np.mean(list(rr["sharp"].values()))) < CAL_MIN_SHARP
            if blurry:
                cs["msg"] = "소리가 흐립니다 — 박수처럼 또렷한 소리로"
                return
            ys = cs["res"].get("y_sign", 1.0) if step == "right" else 1.0
            cal_buf.append(math.degrees(math.atan2(rr["tau_x"], -ys * rr["tau_y"])))
        cs["n"], cs["msg"] = len(cal_buf), "측정 중 — 계속 소리를 내세요"
        if len(cal_buf) < CAL_NEED:
            return
        res = cs["res"]
        if step == "offset":
            theory = -D / C_SOUND * SAMPLE_RATE
            per = {f"{i}{j}": float(np.median([s[(i, j)] for s in cal_buf])) - theory
                   for (i, j) in CROSS_BUS}
            res["offsets"] = per
            res["bus_offset"] = float(np.median(list(per.values())))
            cal_off[:] = list(cal_buf)
            cs["msg"] = "오프셋 측정 완료 — 아래 '적용' 을 누르세요"
        else:
            med, sd = cal_circ(cal_buf)
            if step == "front":
                res.update(front_med=med, front_sd=sd, y_sign=1.0 if abs(med) < 90 else -1.0)
                cs["msg"] = "정면 측정 완료 — 이어서 '오른쪽에서 측정'"
            else:
                res.update(right_med=med, right_sd=sd, x_sign=1.0 if med > 0 else -1.0)
                cs["msg"] = "오른쪽 측정 완료 — 아래 '적용' 을 누르세요"
        cal_buf.clear()
        cs["step"] = None

    def cal_cmd(c):
        """대시보드 명령: CAL START FRONT|RIGHT|OFFSET, CAL CANCEL, CAL CLEAR, CAL APPLY"""
        cs = cal_state()
        p = c.split()
        act = p[1] if len(p) > 1 else ""
        res = cs["res"]
        if act == "START" and len(p) > 2:
            st = p[2].lower()
            have_signs = ("x_sign" in (load_calib() or {})) or ("x_sign" in res)
            if st == "right" and "y_sign" not in res:
                cs["msg"] = "정면 측정을 먼저 하세요"
                return
            if st == "offset" and not have_signs:
                cs["msg"] = "방향 부호(정면·오른쪽)를 먼저 정하고 적용하세요 — 안 하면 오프셋이 틀리게 저장됩니다"
                return
            if st in ("front", "right", "offset"):
                cal_buf.clear()
                cs.update(step=st, n=0, msg="측정 시작 — 박수를 치세요")
        elif act == "CANCEL":
            cal_buf.clear()
            cs.update(step=None, n=0, msg="취소했습니다")
        elif act == "CLEAR":
            cal_buf.clear()
            cal_off.clear()
            cs.update(step=None, n=0, msg="측정 결과를 버렸습니다")
            res.clear()
        elif act == "APPLY":
            have_dir = "x_sign" in res and "y_sign" in res
            have_off = bool(cal_off) and "offsets" in res
            if not have_dir and not have_off:
                cs["msg"] = "적용할 측정 결과가 없습니다 (정면+오른쪽, 또는 오프셋을 먼저 측정)"
                return
            try:
                if have_dir:
                    save_signs(res["x_sign"], res["y_sign"])
                if have_off:
                    data = save_calib(list(cal_off))
                    offsets.clear()
                    offsets.update(data["offsets"])
                signs_ok = load_signs()           # 파일에서 다시 읽어 전역에 싣습니다
                web["signs"] = [SIGN_X, SIGN_Y]
                web["signs_ok"] = bool(signs_ok)
                web["calib_ok"] = FORCE_CALIBRATED or (bool(offsets) and bool(signs_ok))
                what = ("방향 부호" if have_dir else "") + (" + " if have_dir and have_off else "") \
                    + ("버스 오프셋" if have_off else "")
                cs.update(step=None, n=0, applied=time.strftime("%H:%M:%S"),
                          msg=f"적용했습니다 ({what}) — 서버를 끄지 않고 바로 쓰입니다")
                res.clear()
                cal_off.clear()
                print(f"\n[보정 적용] {what}  x_sign {SIGN_X:+.0f} y_sign {SIGN_Y:+.0f}  "
                      f"오프셋 {'있음' if offsets else '없음'}")
            except OSError as e:
                cs["msg"] = f"저장하지 못했습니다: {e}"

    def live_doa(xs):
        try:
            # 소음 빼기 중에는 일반 계산(약 80~90ms)과 지도(약 60ms)를 건너뜁니다. 화면은 소음 뺀
            # 값만 보여 주므로 안 쓰는 계산입니다. 이걸 같이 돌리면 울음이 잡혔을 때 수신이 밀립니다.
            use_den = bool(web.get("denoise")) and ego is not None
            rr = None
            if not use_den:
                rr, _ = analyze_as_asked(
                    xs, SAMPLE_RATE, offsets, args, 0.0)
            sep = None
            if use_den:
                # 방위각 화면의 '소음 빼기'. 라이다처럼 계속 도는 소음을 배워 뺀 뒤 방향을 냅니다.
                try:
                    sep = ego.locate(xs, offsets, (SIGN_X, SIGN_Y))
                except Exception as e:
                    print(f"\n[소음 빼기] 방위각 계산 실패 ({e})")
                if sep is None:
                    web["doa"], web["map"] = None, None
                    web["doa_note"] = ("소음보다 큰 소리가 없습니다" if ego.ready
                                       else "소음을 배우는 중입니다 (조용한 동안 약 7초)")
                    return
                web["doa_note"] = ""
                tau_d = {k: v - float(offsets.get(f"{k[0]}{k[1]}", 0.0))
                         for k, v in sep["tau"].items()}
                t12, t34, t13, t24 = tau_d[(0, 1)], tau_d[(2, 3)], tau_d[(0, 2)], tau_d[(1, 3)]
                t14, t23 = tau_d[(0, 3)], tau_d[(1, 2)]
                tx_, ty_ = (t12 + t34) / 2.0, (t13 + t24) / 2.0
                mism_ = (abs(t12 - t34) + abs(t13 - t24)) / 2.0
                diag_ = (abs(t14 - (tx_ + ty_)) + abs(t23 - (-tx_ + ty_))) / 2.0
                rad_ = math.hypot(tx_, ty_) / (D / C_SOUND * SAMPLE_RATE)
                rr = dict(theta=sep["theta"], conf=sep["quality"], tau=tau_d,
                          tau_x=tx_, tau_y=ty_, mismatch=mism_, diag=diag_,
                          radius=rad_, spacing_mm=D * rad_ * 1000.0,
                          parts=(sep["quality"], math.exp(-mism_ / CALIB_TOL),
                                 math.exp(-diag_ / CALIB_TOL)),
                          nwin=0, window="소음 뺌", uncal=not offsets, sharp={},
                          den=True)
            elif web.get("denoise") is not True:
                web["doa_note"] = ""
            if rr is not None:
                lim = D / C_SOUND * SAMPLE_RATE
                tau = {f"{i + 1}{j + 1}": round(float(v), 2)
                       for (i, j), v in rr["tau"].items()}
                web["doa"] = {
                    "theta": round(float(rr["theta"]), 1),
                    "turn_by": round(TURN_SIGN * float(rr["theta"]), 1),
                    "conf": round(float(rr["conf"]), 3),
                    "parts": [round(float(v), 2) for v in rr["parts"]],
                    "tau_x": round(float(rr["tau_x"]), 2),
                    "tau_y": round(float(rr["tau_y"]), 2),
                    "mismatch": round(float(rr["mismatch"]), 2),
                    "diag": round(float(rr["diag"]), 2),
                    "tau": tau,
                    "limit": round(lim, 1),
                    "over": [k for k, v in tau.items()
                             if abs(v) > lim * 1.1],
                    "radius": round(float(rr["radius"]), 3),
                    "spacing_mm": round(float(rr["spacing_mm"]), 0),
                    "d_mm": round(D * 1000.0, 0),
                    "nwin": int(rr.get("nwin", 0)),
                    "window": rr.get("window", ""),
                    "uncal": bool(rr.get("uncal", True)),
                    "peak": round(float(max(rr["sharp"].values())), 2)
                            if rr.get("sharp") else 0.0,
                    "t": time.strftime("%H:%M:%S"),
                    "den": bool(rr.get("den")),
                }
                # 각도마다 그럴듯함을 뿌린 지도
                if sep is not None:
                    _a = np.radians(sep["ang"])
                    _o = np.degrees(np.arctan2(SIGN_X * np.sin(_a), SIGN_Y * np.cos(_a)))
                    _i = np.argsort(_o)
                    web["map"] = {"ang": [round(float(v), 1) for v in _o[_i]],
                                  "p": [round(float(v), 4) for v in sep["norm"][_i]],
                                  "peak": round(float(sep["theta"]), 1),
                                  "width": round(float(sep["width"]), 1),
                                  "maxlag": round(float(D * math.sqrt(2.0) / C_SOUND * SAMPLE_RATE + 3), 1)}
                else:
                    web["map"] = srp_map(xs, SAMPLE_RATE, offsets)
                web["doahist"].append(
                    [round(float(rr["theta"]), 1),
                     round(float(rr["conf"]), 2)])
                del web["doahist"][:-150]
                cal_feed(xs, rr)
        except Exception:
            print("\n[라이브 방위각 실패]\n" + traceback.format_exc())

    # ── 증폭 자동 조절 ──
    def gain_send(n):
        send_cmd(sock, addrs, f"GAIN {n}")
        web["gain"] = n

    autogain = AutoGain(gain_send, args.gain_min, args.gain_max, args.gain_start)

    def web_cmd(c):
        """대시보드에서 온 명령. 증폭 관련은 AutoGain 이 단일 창구입니다."""
        raw = c
        c = c.upper().strip()
        if c.startswith("REC ") or c.startswith("PLAY "):
            rec_cmd(raw)
        elif c in ("DENOISE ON", "DENOISE OFF"):
            web["denoise"] = (c == "DENOISE ON")
            web["doa_note"] = ""
            print(f"\n[소음 빼기] 방위각 화면 {'켬' if web['denoise'] else '끔'}")
        elif c == "NET RESET":
            net.update(rx=0, lost=0, gaps=0, gaps_lost=0, max_gap_ms=0,
                       stalls=0, max_proc_ms=0, since=time.time(),
                       holes=0, hole_ms=0.0, audio_ms=0.0)
            net_seq.clear()
        elif c.startswith("GAIN "):
            autogain.enable(False)          # 손으로 만지면 자동은 꺼집니다
            autogain.shift = int(c.split()[1])
            gain_send(autogain.shift)
            autogain.why = "손으로 맞춤"
        elif c == "AGC ON":
            autogain.enable(True)
        elif c == "AGC OFF":
            autogain.enable(False)
        elif c.startswith("CAL "):
            cal_cmd(c)
        else:
            send_cmd(sock, addrs, c)
        web["ag"] = autogain.state()

    if args.auto_gain:
        autogain.enable(True)
    web["ag"] = autogain.state()

    if args.web:
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import doa_web
            doa_web.start(args.web, web, web_cmd)
            print(f"[화면] http://127.0.0.1:{args.web}")
        except Exception as e:
            print(f"[화면] 못 띄웠습니다 ({e}) — 터미널 출력만 씁니다")
    print(f"UDP {args.port} 에서 대기 중…   [s]스트림 [a]자동 [q]종료")
    if live:
        print("[흘려듣기] 게이트 없이 계속 듣습니다 — "
              f"최근 {LIVE_RING:.0f}초 보관, 울음이 시작될 때마다 한 번씩 계산")
    if args.calib:
        print("\n*** 보정 모드 — 소리를 로봇 정면(θ=0°)에 두고 "
              f"{args.calib_n}번 울리세요 ***")
    elif not offsets:
        print("\n*** 경고: 보정값이 없습니다 (doa_calib.json). "
              "앞·뒤 구분이 틀어질 수 있습니다 — python doa.py --calib 먼저 ***")
    if args.orient:
        print(f"\n*** 방향 보정 모드 — 단계마다 {args.calib_n}번씩 소리를 내세요 ***")
        print(f"*** {ORIENT_STEP[0][1]} ***")

    # 컨테이너 안에서는 브로드캐스트가 NAT 밖으로 못 나갑니다. 그런데도
    # "노드가 IP 를 스스로 찾습니다" 라고 찍으면 사실과 다릅니다. 끌 수 있게
    # 해 두고, 그때는 노드에 SERVER 로 주소를 넣어야 한다고 알려 줍니다.
    if args.no_beacon:
        beacons = []
        print("[알림] 서버 위치 알림을 끕니다 (--no-beacon). "
              "노드에 \"SERVER <이 서버 주소>\" 를 넣어 두세요")
    else:
        beacons = bcast_addrs()
        print(f"[알림] 서버 위치를 {BEACON_SEC:.0f}초마다 알립니다 → "
              f"{', '.join(beacons)}:{NODE_CMD_PORT}  (노드가 IP 를 스스로 찾습니다)")
    last_beacon, last_scan, last_ag = 0.0, time.time(), 0.0

    try:
        while True:
            key = read_key()
            if key == "q":
                break
            elif key == "s":
                send_cmd(sock, addrs, "STREAM")
            elif key == "a":
                send_cmd(sock, addrs, "AUTO")

            # 서버 위치 알림 — 사람이 시리얼에 IP 를 칠 필요가 없게.
            # 노드를 이미 찾았어도 계속 보냅니다: 그래야 중간에 노트북 IP 가
            # 바뀌어도(공유기 교체, 핫스팟↔교실 Wi-Fi) 노드가 따라옵니다.
            if time.time() - last_beacon > BEACON_SEC:
                last_beacon = time.time()
                send_beacon(sock, beacons, args.port)
                web["beacon"] = last_beacon

            # 울음이 끊겼으면 한 번 알립니다. 창 하나가 false 가 되는 순간이
            # 아니라 **붙잡는 시간이 지났을 때** 보냅니다. 창 단위로 보내면
            # 울음 하나에 end 가 여러 번 나갑니다.
            ev = web.get("event")
            if (ev and ev.get("phase") != "end"
                    and web.get("cry_last")
                    and time.time() - web["cry_last"] >= SS_HOLD):
                ev["updated"] = time.time()
                ev["phase"] = "end"
                publish(soundsense_snapshot(web, phase="end"))
                print(f"\n[울음 끝] {ev.get('event_id')} "
                      f"({ev['updated'] - ev.get('started', ev['updated']):.1f}초)")
            # 자동 조절 상태는 시간이 흐르면 바뀝니다(조용한 시간, 남은 대기).
            # 패킷마다 만들면 초당 375번이라 낭비라서 0.25초마다만 갱신합니다.
            if time.time() - last_ag > 0.25:
                last_ag = time.time()
                web["ag"] = autogain.state()
                if SETTLE_SEC > 0:
                    ep_tick()
                if rec is not None:
                    web["rec"] = dict(rec.status(), log=rec_log)
                    # 목표는 '받은 소리' 길이 기준입니다. 노드가 소리를 건너뛰면 벽시계보다
                    # 느리게 차므로, 너무 오래 끌지 않게 벽시계 한도(목표의 3배+30초)를 둡니다.
                    if rec.armed and rec.target and (
                            rec.sec() >= rec.target or time.time() - rec.t0 >= 3 * rec.target + 30):
                        rec_cmd("REC STOP")
                    if time.time() - web.get("_recs_t", 0.0) > 2.0:
                        web["_recs_t"] = time.time()
                        web["recs"] = list_recordings(args.rec)
                tot_ = net["rx"] + net["lost"]
                web["net"] = dict(net, hole_ms=round(net["hole_ms"]), audio_ms=round(net["audio_ms"]),
                                  loss_pct=round(100.0 * net["lost"] / tot_, 3) if tot_ else 0.0,
                                  secs=int(time.time() - net["since"]))
                if ego:
                    try:
                        web["noise"] = ego.state()
                    except Exception as e:      # 화면 표시 때문에 수신이 멈추면 안 됩니다
                        print(f"\n[소음 빼기] 상태 표시 실패 ({e})")
            # 노트북이 다른 망으로 옮겨가면 뿌릴 주소도 달라집니다
            # (교실 Wi-Fi ↔ 아이폰 핫스팟). 돌리는 중에 바뀌어도 따라가도록
            # 주기적으로 다시 훑습니다 — 재시작할 필요가 없게.
            if not args.no_beacon and time.time() - last_scan > BEACON_RESCAN_SEC:
                last_scan = time.time()
                now_b = bcast_addrs()
                if now_b != beacons:
                    beacons = now_b
                    print(f"\n[알림] 망이 바뀌었습니다 → {', '.join(beacons)}"
                          f":{NODE_CMD_PORT} 로 뿌립니다")
                    send_beacon(sock, beacons, args.port)

            t_pre = time.time()
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                data = None
            except ConnectionResetError:
                data = None            # 위 ioctl 이 안 먹는 환경 대비 — 죽지 않습니다
            except OSError as e:
                print(f"\n[수신 오류] {e} — 계속합니다")
                data = None

            if data and len(data) >= HDR_SIZE:
                (magic, nid, typ, seq, _t_us, n,
                 _rb, _rf, flags, node_gain) = HDR.unpack_from(data)
                # 마지막 바이트는 옛 펌웨어에서 pad(항상 0) 였고, 지금은 노드의
                # GAIN_SHIFT 입니다. 0 이면 옛 펌웨어라 그냥 무시합니다.
                if magic == b"KA":
                    # 저장한 녹음을 되트는 동안에는 실제 노드를 무시하고, 평소에는
                    # 재생용 패킷을 무시합니다. 둘이 섞이면 링이 엉킵니다.
                    is_rp = (nid == REPLAY_NODE)
                    miss_ = 0              # 이 오디오 블록 바로 앞에서 빠진 프레임 수 (녹음에서 빈칸을 메웁니다)
                    if is_rp != bool(web.get("replay")):
                        continue
                    if is_rp != src_prev[0]:        # 소리 출처가 바뀌면 링과 판별기를 비웁니다
                        src_prev[0] = is_rp
                        net_seq.clear()             # 재생 중 건너뛴 구간을 유실로 세지 않게
                        ring.clear()
                        ring_n = 0
                        was_cry = False
                        if ego:
                            ego.gap()
                        if detector is not None:
                            detector.reset()
                    if not is_rp:
                        # 네트워크 계측 — seq 가 건너뛰면 망에서 잃은 것이고, seq 는
                        # 이어지는데 읽는 간격만 벌어지면 우리가 늦게 읽은 것입니다.
                        t_now_ = time.time()
                        net["rx"] += 1
                        net["max_proc_ms"] = max(net["max_proc_ms"], int(1000 * (t_pre - net_seq.get("t_end", t_pre))))
                        if t_pre - net_seq.get("t_end", t_pre) > 0.1:
                            net["stalls"] += 1
                        st_ = net_seq.get(nid)
                        if st_:
                            d_ = (seq - st_[0]) & 0xFFFFFFFF
                            lost_ = d_ - 1 if 1 < d_ < 100000 else 0
                            net["lost"] += lost_
                            if t_now_ - st_[1] > 0.1:
                                net["gaps"] += 1
                                net["gaps_lost"] += 1 if lost_ else 0
                                net["max_gap_ms"] = max(net["max_gap_ms"], int(1000 * (t_now_ - st_[1])))
                        net_seq[nid] = (seq, t_now_)
                        if typ == 2 and n > 0:
                            # 노드가 적어 보낸 '잡힌 시각'(t_us) 이 연속하는데 seq 도 이어지면
                            # 그 사이 소리는 노드 안에서(I2S 넘침 등) 빠진 것입니다.
                            exp_us = n * 1e6 / SAMPLE_RATE
                            net["audio_ms"] += exp_us / 1000.0
                            tu_ = net_seq.get("tus")
                            if tu_ is not None:
                                dt_ = (_t_us - tu_[0]) & 0xFFFFFFFF
                                if 1.5 * exp_us < dt_ < 1e6:
                                    # 잡힌 시각이 건너뛴 만큼이 이 앞에서 빠진 소리입니다
                                    miss_ = int(round((dt_ - exp_us) * SAMPLE_RATE / 1e6))
                                    if ((seq - tu_[1]) & 0xFFFFFFFF) == 1:
                                        net["holes"] += 1       # seq 는 이어지니 노드 안에서 빠진 것
                                        net["hole_ms"] += (dt_ - exp_us) / 1000.0
                            net_seq["tus"] = (_t_us, seq)
                        net_seq["t_end"] = time.time()
                    # 포트까지 들고 있어야 NAT 뒤의 노드에도 명령이 갑니다.
                    # 랜에서는 어차피 5006 이라 달라지는 게 없습니다.
                    # 노드 번호로 들고 있습니다. NAT 매핑은 포트가 바뀔 수
                    # 있으니 올 때마다 최신 주소로 갱신합니다.
                    if addrs.get(nid) != addr and not is_rp:
                        first = nid not in addrs
                        addrs[nid] = addr
                        if first:
                            print(f"\n[새 노드] {nid}번  {addr[0]}:{addr[1]}")
                        else:
                            print(f"\n[노드 주소 바뀜] {nid}번  {addr[0]}:{addr[1]}")
                    if addrs.get(nid) == addr and nid not in _greeted:
                        _greeted.add(nid)
                        if live:
                            # 흘려듣기는 원본이 계속 와야 합니다. AUTO 로 두면
                            # 게이트가 열릴 때만 와서 화면이 멈춘 것처럼 보입니다.
                            send_cmd(sock, addrs, "STREAM")
                            web["mode"] = "STREAM"
                        # 자동 조절을 켤 때는 노드를 아직 몰라서 "노드 0대" 로
                        # 샙니다. 노드가 나타난 지금 다시 보냅니다 — 안 그러면
                        # 5초 뒤 '전달 안 됨' 으로 노드 값에 끌려갑니다.
                        if autogain.on and autogain.shift is not None:
                            gain_send(autogain.shift)
                            autogain.pending = autogain.shift
                            autogain.pending_t = time.time()
                    web["node"], web["ip"], web["pkt"] = nid, addr[0], web["pkt"] + 1
                    web["last_rx"] = time.time()
                    web["quiet"] = bool(flags & 2)
                    # 노드가 켜질 때 두 I2S 버스(①② / ③④)를 맞춥니다. 실패하면 앞뒤 마이크
                    # 사이 시간차가 부팅마다 달라져 방향이 통째로 돌아갑니다.
                    if not is_rp:
                        al_ = bool(flags & 4)
                        if web.get("align_ok") is not None and al_ != web["align_ok"]:
                            print(f"\n[노드] 버스 정렬 {'성공' if al_ else '실패'}로 바뀜 — 노드가 다시 켜졌을 수 있습니다")
                        web["align_ok"] = al_
                    autogain.observe(node_gain)
                    if ego:
                        ego.set_gain(node_gain)     # 증폭이 바뀌면 다시 배웁니다
                    if _rb:
                        web["level"].append(int(_rb))
                        del web["level"][:-400]
                    if typ == 2 and n > 0:
                        blk = np.frombuffer(data[HDR_SIZE:HDR_SIZE + n * CHANNELS * 2],
                                            dtype="<i2")
                        if blk.size == n * CHANNELS:
                            blk = blk.reshape(-1, CHANNELS).astype(np.float64)
                            web["ch"] = [round(float(np.sqrt((blk[:, k] ** 2).mean())), 1)
                                         for k in range(CHANNELS)]
                    active = (typ == 2) or (flags & 1)
                    # 흘려듣기에서는 버스트를 쓰지 않습니다(아래에서 닫지도 않음).
                    # 모으면 초당 390KB 씩 쌓여 25분쯤 뒤 메모리가 모자라 죽습니다.
                    if active and not live:
                        if burst is None:
                            burst = Burst(nid)
                        raw = (data[HDR_SIZE:HDR_SIZE + n * CHANNELS * 2]
                               if typ == 2 and n > 0 else b"")
                        burst.feed(seq, raw, n)

                    # ── 흘려듣기 ──  버스트가 닫히길 기다리지 않습니다.
                    # 울음은 YAMNet 이 0.975초를 모으면 바로 판정되므로,
                    # 패킷마다 조금씩 밀어 넣으면 그 시점에 곧장 각도를 냅니다.
                    if live and typ == 2 and n > 0:
                        blk = np.frombuffer(
                            data[HDR_SIZE:HDR_SIZE + n * CHANNELS * 2], dtype="<i2")
                        if blk.size == n * CHANNELS:
                            if rec is not None:
                                try:
                                    rec.write(blk, miss_)
                                except OSError:
                                    rec = None      # 디스크 문제로 녹음만 끕니다
                            # 소리가 끊겼다 다시 오면 링을 비웁니다.
                            #
                            # 링은 3초를 들고 있다가 통째로 이어 붙여 분석합니다.
                            # 그런데 중간에 시간 공백이 있으면 이어 붙인 배열에
                            # 이음매가 생깁니다. **공백 앞의 옛 소리가 그대로
                            # 남아** 첫 판정에 쓰입니다. 그 소리가 다른 방향에서
                            # 왔다면 엉뚱한 각도가, 그것도 **깨끗한 신뢰도를 달고**
                            # 나옵니다. 맥 세션 실측: +60도 소리를 보냈는데 바로
                            # 앞에 보낸 -60도가 -60.7도로, 신뢰도 0.44 중복 0.99
                            # 대각오차 0.03 으로 나왔습니다. low_conf 도 안 붙습니다.
                            #
                            # 감지할 때는 비우고 있었지만, 그 뒤에 들어온 소리와
                            # 노드가 잠깐 끊겼다 붙는 경우는 안 보고 있었습니다.
                            prev_rx = web.get("live_rx") or 0.0
                            now_rx = time.time()
                            # 판별기는 **건드리지 않습니다.** 울음 판별은
                            # ring[-1] 하나만 보고 가니 링을 비워도 잃는 게
                            # 없습니다. 반대로 reset 하면 YAMNet 이 다시 말할
                            # 때까지 1초를 버리고, 짧은 끊김이 잦으면 그동안
                            # 울음을 통째로 놓칩니다 (실측으로 그렇게 됐습니다).
                            # 공백이 망치는 것은 각도뿐이라 각도 쪽만 버립니다.
                            if ring and prev_rx and now_rx - prev_rx > RING_GAP_SEC:
                                print(f"\n[링 비움] 소리가 {now_rx - prev_rx:.2f}초 "
                                      "끊겼습니다 — 옛 소리로 각도를 내지 않습니다")
                                ring.clear()
                                ring_n = 0
                                if ego:
                                    ego.gap()
                            web["live_rx"] = now_rx        # 원본이 들어온 시각
                            if not ring:
                                live_t0 = time.time()   # 이번 구간이 시작된 때
                            bl = blk.reshape(-1, CHANNELS)
                            if args.gain != 1.0:
                                bl = np.clip(bl.astype(np.float64) * args.gain,
                                             -32768, 32767)
                            ring.append(bl)
                            # 증폭 조절용 — 최근 파형과 피크 (ch1 기준)
                            c0 = np.asarray(bl)[:, 0].astype(np.float64)
                            k = max(1, len(c0) // 32)
                            web["wave"].extend(
                                int(v) for v in c0[:len(c0) // k * k]
                                .reshape(-1, k).mean(1))
                            del web["wave"][:-320]
                            pk = float(np.abs(c0).max())
                            web["peak"] = max(pk, web["peak"] * 0.92)
                            # 깨짐은 **네 채널 전부**를 봅니다. 가까운 쪽 마이크가
                            # 먼저 깨지는데, 1번이 그 채널이라는 보장이 없습니다.
                            pk_all = float(np.abs(np.asarray(bl)).max())
                            if pk_all > 32000:
                                web["clip"] = time.time()
                            autogain.feed(pk_all, busy=was_cry)
                            ring_n += n
                            while ring_n > LIVE_RING * SAMPLE_RATE and len(ring) > 1:
                                ring_n -= len(ring.pop(0))
                            # ── 라이브 방위각 ──  울음과 무관하게 계속 잽니다.
                            # 짧은 창(1초)이라 한 번에 50ms 안쪽이고, 0.4초마다라
                            # 수신을 막지 않습니다. 각도가 흔들리는 정도를 눈으로
                            # 보려면 이게 있어야 합니다.
                            if (time.time() - last_doa > LIVE_DOA_SEC
                                    and ring_n >= LIVE_DOA_WIN * SAMPLE_RATE):
                                last_doa = time.time()
                                xs = np.concatenate(ring).astype(np.float64)
                                xs = xs[-int(LIVE_DOA_WIN * SAMPLE_RATE):]
                                if live_job[0] is None or live_job[0].done():
                                    live_job[0] = pool.submit(live_doa, xs)

                            # 판별에 넣을 소리. 소음 빼기가 켜져 있으면 마이크 4개로
                            # temi 쪽 소리를 누른 것, 아니면 예전처럼 1번 마이크.
                            mono = ring[-1][:, 0].astype(np.float64)
                            if ego:
                                try:
                                    mono = ego.feed(ring[-1])
                                except Exception as e:
                                    print(f"\n[소음 빼기] 실패해서 끕니다 ({e})")
                                    ego = None
                                    web["noise"] = None
                            hit = False
                            # 울음이 **시작되는 순간**에만 한 번 쏩니다.
                            # 시간으로 막으면(쿨다운) 그동안 화면이 멈추고, 길이를
                            # 몇 초로 할지도 근거가 없습니다. 올라가는 모서리만 보면
                            # 울음 하나에 정확히 한 번 — 계속 울어도 한 번입니다.
                            if detector is not None:
                                try:
                                    for r in detector.push_windows(mono):
                                        now_cry = bool(r.get("is_cry"))
                                        if now_cry and not was_cry:
                                            hit = True
                                        was_cry = now_cry
                                        # 울고 있다고 **본 마지막 시각**. crying
                                        # 은 이걸로 냅니다. 창 하나하나의 is_cry
                                        # 를 그대로 내보내면 몇십 ms 만 true 라서,
                                        # 0.3초마다 물어보는 쪽은 통째로 놓칩니다
                                        # (맥 세션 실측: 5초 울음에 true 0회).
                                        if now_cry:
                                            web["cry_last"] = time.time()
                                            if ego:
                                                ego.mark_cry()   # 울음은 소음으로 안 배웁니다
                                        # 후보: 느슨한 판정. 오탐 허용.
                                        if r.get("candidate"):
                                            web["cand_last"] = time.time()
                                            web["cand_why"] = r.get("cand_why", "")
                                            # YAMNet 이 울음 같다고 본 소리는 확정 전이라도 소음으로
                                            # 배우지 않습니다. 규칙만으로 된 후보는 라이다에도 자주 켜져서
                                            # 그것까지 막으면 소음을 아예 못 배웁니다.
                                            if ego and str(r.get("cand_why", "")).startswith("YAMNet"):
                                                ego.mark_cry()
                                        # 판정 전용 화면(/cry)이 보는 값
                                        web["live"] = {
                                            "score": round(float(r.get("score", 0)), 3),
                                            "yam": (round(float(detector._yam_score), 3)
                                                    if getattr(detector, "_yam_score", None)
                                                    is not None else None),
                                            "is_cry": bool(r.get("is_cry")),
                                            "band": round(float(r.get("band_ratio", 0)), 2),
                                            "f0": round(float(r.get("f0", 0))),
                                            "per": round(float(r.get("periodicity", 0)), 2),
                                            "reason": r.get("reason", ""),
                                            "cand": bool(r.get("candidate")),
                                        }
                                        web["cryhist"].append(
                                            round(float(r.get("score", 0)), 3))
                                        del web["cryhist"][:-300]
                                        if r.get("is_cry"):
                                            web["cryhits"].insert(0, {
                                                "t": time.strftime("%H:%M:%S"),
                                                "score": round(float(r.get("score", 0)), 2)})
                                            del web["cryhits"][20:]
                                except Exception as e:
                                    print(f"\n[흘려듣기] 판별 실패 ({e})")
                                    detector = None
                            if SETTLE_SEC > 0:
                                _now = time.time()
                                if hit and ep_box[0] is None:
                                    ep_box[0] = {"t0": _now, "nid": nid, "samples": [],
                                                 "pub": False, "pub_t": 0.0, "last": 0.0}
                                    if rec is not None and rec.armed and ring:
                                        # 첫 울음 표시 — 판정 시각과, 링에서 거슬러 찾은 실제 시작
                                        xr_ = np.concatenate(ring)
                                        on_ = find_onset(xr_)
                                        ring_s_ = len(xr_) / float(SAMPLE_RATE)
                                        rec.marks.append({
                                            "kind": "첫 울음",
                                            "detected_at": round(rec.sec(), 2),
                                            "onset_at": (round(rec.sec() - (ring_s_ - on_), 2)
                                                         if on_ is not None else None)})
                                    print(f"\n▶▶ 울음 감지 — 방향은 {SETTLE_SEC:.0f}초 모아서 확정합니다")
                                _ep = ep_box[0]
                                if (_ep is not None and ring_n >= NFFT
                                        and _now - _ep["last"] >= SETTLE_EVERY
                                        and _now - (web.get("cry_last") or 0.0) < 1.0):
                                    _ep["last"] = _now
                                    pool.submit(cry_job, np.concatenate(ring).astype(np.float64),
                                                ring_n / SAMPLE_RATE, ego, nid, _ep)
                            elif hit and ring_n >= NFFT:
                                x = np.concatenate(ring).astype(np.float64)
                                t_ms = (time.time() - live_t0) * 1000.0  # 구간 시작 → 판정
                                print(f"\n▶▶ 울음 감지 — 쌓인 {ring_n / SAMPLE_RATE:.2f}초로 "
                                      f"즉시 계산 (대기 {t_ms:.0f}ms)")
                                # 방향 계산은 무거워서 수신 루프에서 하면 그동안 오디오 수신과 화면 갱신이
                                # 멈춥니다. 복사본을 넘기고 바로 돌아옵니다.
                                pool.submit(cry_job, x, ring_n / SAMPLE_RATE, ego, nid)
                                ring.clear()
                                ring_n = 0
                                if detector is not None:
                                    detector.reset()

            # 조용해지면 버스트를 닫고 계산합니다.
            # STREAM 모드에서는 패킷이 끊기지 않아 영원히 안 닫히므로,
            # 길이로도 끊어 줍니다 (연속 전송으로 시험할 때 필요).
            if burst and not live and (time.time() - burst.last > args.gap
                                       or burst.frames >= args.max_burst * SAMPLE_RATE):
                b, burst = burst, None
                dur = b.frames / SAMPLE_RATE
                if b.frames < NFFT:
                    print(f"\n[버스트 버림] 너무 짧습니다 ({b.frames}프레임)")
                    continue
                # 유실 1개에 통째로 버리면 핫스팟에서 거의 아무것도 안 남습니다
                # (Firmware 실측: 간헐적으로 20~28퍼센트가 송신 큐에 못 들어감).
                # 비율로 보고 심할 때만 버립니다.
                lost_r = b.lost / max(1, b.packets + b.lost)
                if lost_r > args.max_lost and not args.keep_lost:
                    print(f"\n[버스트 버림] 유실 {100 * lost_r:.0f}퍼센트 ({dur:.2f}초)")
                    continue
                if b.lost:
                    print(f"\n[유실 {100 * lost_r:.0f}퍼센트] 그래도 계산합니다")

                x = b.array()
                if args.gain != 1.0:
                    x = np.clip(np.asarray(x, dtype=np.float64) * args.gain,
                                -32768, 32767)
                stamp = time.strftime("%m%d_%H%M%S")
                if args.save:
                    p = os.path.join(args.save, f"burst_{stamp}.wav")
                    save_wav(p, b"".join(b.chunks))
                    print(f"\n[저장] {p}")

                cry, f0 = judge_cry(detector, x)
                if cry is False and not args.calib and not args.orient:
                    print(f"\n[건너뜀] 울음이 아닙니다 ({dur:.2f}초)")
                    # 각도는 안 내지만 화면에는 남깁니다 — '왜 안 움직였나' 가 보여야 합니다
                    web["lost"] = b.lost
                    web["burst"] = {
                        "t": time.strftime("%H:%M:%S"), "dur": round(dur, 2),
                        "cry": False, "has_angle": False, "theta": 0.0,
                        "turn_by": 0.0, "conf": 0.0, "side": "—", "onsets": -1,
                        "tau": {}, "sent": False, "why": "울음 아님 — 각도 계산 안 함",
                    }
                    continue

                res, extra = analyze_as_asked(x, SAMPLE_RATE, offsets, args, f0)
                if res is None:
                    continue
                bad_pol = polarity_check(x, SAMPLE_RATE)
                label = f"{stamp}  {dur:.2f}초  유실 {b.lost}"
                if args.orient:
                    # 단계가 바뀌면 잠시 무시합니다. 앞 단계에서 남은 버스트가
                    # 다음 단계로 새면 엉뚱한 부호가 저장됩니다(실제로 당했습니다).
                    if time.time() < orient_hold:
                        print(f"\n   (이동 중 — {orient_hold - time.time():.0f}초 뒤부터 셉니다)")
                        continue
                    orient_n.append(float(res["theta"]))
                    print(f"\n[{ORIENT_STEP[orient_i][0]} {len(orient_n)}/{args.calib_n}]"
                          f"  측정 {res['theta']:+.1f}°  신뢰도 {res['conf']:.2f}")
                    if len(orient_n) < args.calib_n:
                        continue
                    med = float(np.median(orient_n))
                    orient_n.clear()
                    if orient_i == 0:                       # 정면 — 앞뒤(y) 부호
                        SIGN_Y = 1.0 if abs(med) < 90 else -1.0
                        print(f"\n   중앙값 {med:+.1f}°  →  y_sign = {SIGN_Y:+.0f}"
                              f"  ({'앞뒤 그대로' if SIGN_Y > 0 else '앞뒤 뒤집음'})")
                        orient_i = 1
                        orient_hold = time.time() + args.orient_move
                        print(f"\n*** {ORIENT_STEP[1][1]} ***")
                    else:                                   # 오른쪽 — 좌우(x) 부호
                        SIGN_X = 1.0 if med > 0 else -1.0
                        print(f"\n   중앙값 {med:+.1f}°  →  x_sign = {SIGN_X:+.0f}"
                              f"  ({'좌우 그대로' if SIGN_X > 0 else '좌우 뒤집음'})")
                        save_signs(SIGN_X, SIGN_Y)
                        print(f"\n[방향 저장] {CALIB_PATH}")
                        print(f"   x_sign {SIGN_X:+.0f}   y_sign {SIGN_Y:+.0f}")
                        print("   이제 --calib 으로 버스 오프셋을 재세요.")
                        break
                    continue
                if args.calib:
                    calib_samples.append(res["tau"])
                    t13, t24 = res["tau"][(0, 2)], res["tau"][(1, 3)]
                    print(f"\n[보정 {len(calib_samples)}/{args.calib_n}] "
                          f"τ13 {t13:+7.2f}  τ24 {t24:+7.2f} 샘플 "
                          f"(이론 {-D / C_SOUND * SAMPLE_RATE:+.2f})")
                    if len(calib_samples) >= args.calib_n:
                        d = save_calib(calib_samples)
                        print(f"\n[보정 저장] {CALIB_PATH}")
                        print(f"   버스 오프셋 {d['bus_offset']:+.2f} 샘플 "
                              f"({d['bus_offset'] / SAMPLE_RATE * 1e6:+.0f}µs)")
                        break
                else:
                    report(res, label, cry, extra)
                    warn_polarity(bad_pol)
                    web["bad_pol"] = [[i, round(v, 2)] for i, v in bad_pol]
                    web["lost"] = b.lost
                    web["burst"] = {
                        "t": time.strftime("%H:%M:%S"), "dur": round(dur, 2),
                        "cry": cry, "has_angle": True, "theta": round(float(res["theta"]), 1),
                        "turn_by": round(TURN_SIGN * float(res["theta"]), 1),
                        "conf": round(float(res["conf"]), 2),
                        "side": side_of(res["theta"]),
                        "onsets": int(res.get("nwin", -1)),
                        "tau": {f"{i + 1}{j + 1}": round(float(v), 2)
                                for (i, j), v in res["tau"].items()},
                        "sent": bool(args.post and not bad_pol and cry is not False),
                        "why": "배선 이상" if bad_pol else
                               ("울음 아님" if cry is False else ""),
                    }
                    # 울음으로 확정된 것만, 그리고 배선이 정상일 때만 보냅니다.
                    # 극성이 뒤집힌 각도를 보내면 로봇이 엉뚱한 쪽으로 갑니다.
                    imp = tau_impossible(res)
                    warn_impossible(imp)
                    if imp:
                        print("   [전송 보류] 불가능한 시간차")
                    elif args.post and cry is not False:
                        post_async(args.post, res, b.node, cry)
                    print("\n   [s]스트림  [a]자동  [q]종료")

    except KeyboardInterrupt:
        pass
    finally:
        sock.close()
        print("\n종료했습니다.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5005)
    ap.add_argument("--max-burst", type=float, default=4.0, metavar="SEC",
                    help="버스트가 이보다 길어지면 끊어서 분석합니다")
    ap.add_argument("--no-beacon", action="store_true",
                    help="서버 위치 브로드캐스트를 끕니다. 컨테이너 안에서는 "
                         "밖으로 못 나가니 꺼 두고, 노드에 SERVER 로 주소를 "
                         "넣으세요")
    ap.add_argument("--ws", type=int, metavar="PORT", nargs="?", const=8081,
                    help="SoundSense WebSocket 을 이 포트로 띄웁니다 (기본 8081). "
                         "temi 앱이 ws://<노트북>:8081/ws/cry 로 붙습니다")
    ap.add_argument("--web", type=int, metavar="PORT",
                    help="실시간 화면을 이 포트로 띄웁니다 (예: --web 8080)")
    ap.add_argument("--no-scipy", action="store_true",
                    help="scipy 를 안 씁니다 (임포트가 느릴 때)")
    ap.add_argument("--post", metavar="URL",
                    help="확정된 각도를 이 주소로 POST 합니다 "
                         "(예: http://127.0.0.1:8000/api/doa). "
                         "울음으로 확정된 것만 보냅니다")
    ap.add_argument("--model", metavar="PATH",
                    default=os.environ.get("CRY_YAMNET_MODEL"),
                    help="YAMNet 모델 경로 (예: models/yamnet.tflite). "
                         "없으면 규칙 기반만 — 웃음소리를 못 거릅니다")
    ap.add_argument("--save", metavar="DIR", help="버스트를 4채널 WAV 로 저장할 폴더")
    ap.add_argument("--rec", metavar="DIR", default=os.environ.get("SS_REC") or None,
                    help="--live 에서 들어오는 4채널 원본을 계속 WAV 로 녹음할 폴더 "
                         "(환경변수 SS_REC 로도 켭니다). fake_node.py 로 다시 쏠 수 있습니다")
    ap.add_argument("--wav", metavar="FILE", help="저장한 WAV 로 오프라인 재분석")
    ap.add_argument("--orient", action="store_true",
                    help="어레이 방향 부호를 실측해 정합니다 — 정면·오른쪽에서 소리를 냅니다")
    ap.add_argument("--calib", action="store_true",
                    help="버스 간 보정 — 소리를 정면(θ=0°)에 두고 실행")
    ap.add_argument("--gain", type=float, default=1.0, metavar="X",
                    help="받은 소리를 이만큼 키웁니다. 마이크가 작게 잡힐 때 2~8. "
                         "양자화 해상도는 안 늘어나니 펌웨어 GAIN_SHIFT 가 먼저입니다")
    ap.add_argument("--auto-gain", action="store_true",
                    help="노드 GAIN_SHIFT 를 피크를 보며 스스로 맞춥니다 "
                         "(화면에서 켜고 끌 수도 있습니다)")
    ap.add_argument("--gain-min", type=int, default=AG_MIN, metavar="N",
                    help=f"자동 조절이 내려갈 수 있는 하한 (기본 {AG_MIN}. "
                         "그 아래는 얻는 게 없고 포화 여유만 깎입니다)")
    ap.add_argument("--gain-max", type=int, default=AG_MAX, metavar="N",
                    help=f"자동 조절이 올라갈 수 있는 상한 (기본 {AG_MAX})")
    ap.add_argument("--gain-start", type=int, default=AG_START, metavar="N",
                    help=f"자동 조절을 켤 때 먼저 맞출 값 (기본 {AG_START})")
    ap.add_argument("--live", action="store_true",
                    help="게이트를 안 쓰고 계속 들으며 울음이 뜨는 즉시 각도를 냅니다")
    ap.add_argument("--no-denoise", action="store_true",
                    help="temi 소음 빼기를 끄고 예전 방식으로 돕니다 (--live)")
    ap.add_argument("--orient-move", type=float, default=8.0, metavar="SEC",
                    help="--orient 단계 사이에 이동할 시간")
    ap.add_argument("--calib-n", type=int, default=5, metavar="N",
                    help="보정에 쓸 버스트 수 (기본 5)")
    ap.add_argument("--gap", type=float, default=0.25, metavar="SEC",
                    help="이만큼 조용하면 버스트를 닫습니다 (기본 0.25초)")
    ap.add_argument("--max-lost", type=float, default=0.25, metavar="R",
                    help="유실이 이 비율을 넘으면 버스트를 버립니다 (기본 0.25)")
    ap.add_argument("--spacing", type=float, metavar="MM",
                    help="마이크 구멍 사이 간격(mm). 자로 재서 넣으세요 — "
                         "10퍼센트 틀리면 각도에 그만큼 치우침이 생깁니다")
    ap.add_argument("--keep-lost", action="store_true",
                    help="유실이 섞인 버스트도 계산 (기본은 버림)")
    ap.add_argument("--all", action="store_true",
                    help="울음 판별을 건너뛰고 모든 버스트를 계산")
    ap.add_argument("--mask", choices=["none", "harmonic", "soft"], default="soft",
                    help="하모닉 가중 W(f): none=안 씀, harmonic=0/1, soft=가우시안")
    ap.add_argument("--window", choices=["onset", "full", "both"], default="onset",
                    help="창 선택: onset=시작점 직후만, full=전체 겹침, both=둘 다 비교")
    args = ap.parse_args()

    if args.spacing:
        globals()["D"] = float(args.spacing) / 1000.0
        print(f"[간격] 마이크 구멍 {args.spacing:.0f}mm "
              f"— 이웃 쌍 최대 지연 ±{D / C_SOUND * SAMPLE_RATE:.1f} 샘플")
    else:
        print(f"[간격] 기본 {D * 1000:.0f}mm 로 계산합니다. "
              "실물이 다르면 --spacing 으로 주세요")

    cal = load_calib()
    offsets = {}
    if cal and not args.calib:
        offsets = cal.get("offsets", {})
        print(f"[보정] {CALIB_PATH} — 버스 오프셋 "
              f"{cal.get('bus_offset', 0):+.2f} 샘플 ({cal.get('saved', '?')})")
    # ── 순서 함정 ──
    # --calib 은 "정면이면 τ₁₃ = -d/c" 를 전제로 오프셋을 뺍니다. 그런데 어레이가
    # 앞뒤로 뒤집혀 꽂혀 있으면 실측이 +d/c 로 나와, 오프셋을 2·d/c(165mm 면 46샘플)
    # 쯤으로 저장해 버립니다. 그 값은 그럴듯해 보여서 아무도 눈치채지 못합니다.
    # 그래서 방향을 먼저 정하지 않으면 --calib 을 아예 막습니다.
    if args.calib and not args.orient and not load_signs():
        sys.exit(
            "\n[중단] 방향 보정(--orient)을 먼저 해야 합니다.\n"
            "   --calib 은 '정면이면 τ₁₃ 가 음수' 라는 전제로 오프셋을 계산합니다.\n"
            "   어레이가 앞뒤로 뒤집혀 있으면 오프셋을 "
            f"{2 * D / C_SOUND * SAMPLE_RATE:.0f}샘플쯤으로 잘못 저장하고,\n"
            "   그 뒤 각도가 전부 틀어집니다. 값이 그럴듯해서 알아채기도 어렵습니다.\n\n"
            "   python tools/doa.py --orient   을 먼저 돌리세요.")

    # 방향 부호 — --orient 로 실측한 값이 있으면 싣습니다
    if args.orient:
        SIGN_X_ = SIGN_Y_ = 1.0            # 측정 중에는 중립에서 시작합니다
        globals()["SIGN_X"], globals()["SIGN_Y"] = SIGN_X_, SIGN_Y_
        print("[방향] 측정 모드 — 부호를 새로 정합니다")
    elif load_signs():
        print(f"[방향] x_sign {SIGN_X:+.0f}  y_sign {SIGN_Y:+.0f}  "
              f"({'좌우 그대로' if SIGN_X > 0 else '좌우 뒤집음'}, "
              f"{'앞뒤 그대로' if SIGN_Y > 0 else '앞뒤 뒤집음'})")
    else:
        print("[방향] ⚠ 방향 보정 안 됨 — 좌우·앞뒤가 뒤집혀 있을 수 있습니다. "
              "python doa.py --orient 로 한 번 맞추세요")
    if args.gain != 1.0:
        print(f"[증폭] 받은 소리를 {args.gain:g}배 — 소프트웨어 증폭입니다. "
              "해상도가 늘지는 않습니다")
    print(f"[필터] {'scipy butter' if HAVE_SCIPY else '자체 1차 2단'}  "
          f"{BAND[0]:.0f}~{BAND[1]:.0f}Hz   창 {NFFT}  "
          f"방식 {args.window}  마스크 {args.mask}")
    if args.mask != "none" and not HAVE_CRY:
        print("[마스크] cry_detect.py 가 없어 F0 를 모릅니다 — W(f)=1 로 돕니다")

    if args.wav:
        run_offline(args, offsets)
    else:
        run_live(args, offsets)


if __name__ == "__main__":
    main()
