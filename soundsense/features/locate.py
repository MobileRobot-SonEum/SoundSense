import math

import numpy as np

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sound import SAMPLE_RATE, BAND, bandpass

SPACING = 0.165
SPEED_OF_SOUND = 343.0
NFFT = 1024
HOP = NFFT // 2
PHAT_EPS = 0.02
LAG_MARGIN = 6
HARM_MAX_HZ = 4000.0
HARM_BINS = 2
HARM_SIGMA = 1.5
HARM_MIN_COV = 0.05
F0_OK = (250.0, 800.0)
ENV_FRAME = 256
ENV_HOP = 128
ONSET_WIN = NFFT
ONSET_RISE_DB = 12.0
ONSET_MIN_N = 2
ONSET_RISE_LAG = 3
ONSET_FLOOR_DB = 25.0
ONSET_MIN_GAP = 0.100
ONSET_MAX = 60
CALIB_EXTRA = 160
CALIB_TOL = 3.0
POL_MIN_PEAK = 0.30
SAME_BUS = [(0, 1), (2, 3)]
CROSS_BUS = [(0, 2), (1, 3), (0, 3), (1, 2)]
PAIRS = SAME_BUS + CROSS_BUS

D = SPACING
C_SOUND = SPEED_OF_SOUND

SIGN_X = 1.0
SIGN_Y = 1.0


def harmonic_weight(f0, fs, mode="soft", nfft=NFFT):
    if mode == "none" or not f0 or f0 <= 0:
        return None, 1.0
    freq = np.fft.rfftfreq(nfft, 1.0 / fs)
    binhz = fs / nfft
    w = np.zeros(len(freq))
    k = 1
    while k * f0 <= min(HARM_MAX_HZ, fs / 2):
        c = k * f0 / binhz
        if mode == "soft":

            d = (np.arange(len(freq)) - c) / HARM_SIGMA
            w = np.maximum(w, np.exp(-0.5 * d * d))
        else:
            lo = int(math.floor(c)) - HARM_BINS
            hi = int(math.ceil(c)) + HARM_BINS
            w[max(0, lo):min(len(w), hi + 1)] = 1.0
        k += 1

    band = (freq >= BAND[0]) & (freq <= BAND[1])
    cov = float(w[band].sum() / max(1, band.sum()))
    if cov < HARM_MIN_COV:
        return None, cov
    return w, cov

def onset_starts(xf, fs):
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

    gap = max(1, int(ONSET_MIN_GAP * fs / ENV_HOP))
    picked = []
    for i in sorted(cand, key=lambda j: -rise[j]):
        if all(abs(i - j) >= gap for j in picked):
            picked.append(i)
        if len(picked) >= ONSET_MAX:
            break

    starts = []
    for i in sorted(picked):
        s = max(0, (i - ONSET_RISE_LAG) * ENV_HOP)
        if s + ONSET_WIN <= len(mono):
            starts.append(s)
    return starts

def full_starts(n, nfft=NFFT, hop=HOP):
    return list(range(0, n - nfft + 1, hop))

def window_starts(xf, fs, mode):
    if mode == "onset":
        s = onset_starts(xf, fs)
        if len(s) >= ONSET_MIN_N:
            return s, "onset"

        return full_starts(len(xf)), f"full(onset {len(s)}개뿐)"
    return full_starts(len(xf)), "full"

def gcc_corr(a, b, starts, weight=None, nfft=NFFT):
    win = np.hanning(nfft)
    acc = np.zeros(nfft // 2 + 1, dtype=np.complex128)
    nwin = 0
    for s in starts:
        fa = np.fft.rfft(a[s:s + nfft] * win)
        fb = np.fft.rfft(b[s:s + nfft] * win)
        cs = fa * np.conj(fb)
        mag = np.abs(cs)

        w = cs / (mag + PHAT_EPS * mag.max() + 1e-12)
        if weight is not None:
            w = w * weight
        acc += w
        nwin += 1
    if nwin == 0:
        return np.zeros(nfft), 0
    return np.roll(np.fft.irfft(acc / nwin, nfft), nfft // 2), nwin

def peak_lag(corr, lo, hi):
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

    mask = np.ones(i1 - i0 + 1, dtype=bool)
    mask[max(0, k - i0 - 3):k - i0 + 4] = False
    floor = float(np.mean(np.abs(seg[mask]))) if mask.any() else 0.0
    sharp = float(y1) / floor if floor > 1e-12 else 0.0
    return (k - center) + frac, sharp

def srp_map(x, fs=SAMPLE_RATE, offsets=None, n_ang=180):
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
    if len(x) < NFFT:
        return None
    xf = bandpass(x, fs)
    max_lag = math.ceil(D * math.sqrt(2) / C_SOUND * fs) + LAG_MARGIN
    offsets = offsets or {}

    starts, used = window_starts(xf, fs, mode)
    if not starts:
        return None
    weight, cov = harmonic_weight(f0, fs, mask)

    mask_dropped = (mask != "none" and f0 > 0 and weight is None)

    tau, sharp = {}, {}
    for (i, j) in PAIRS:
        corr, nwin = gcc_corr(xf[:, i], xf[:, j], starts, weight)
        if nwin == 0:
            return None
        off = offsets.get(f"{i}{j}", 0.0)
        span = max_lag + (CALIB_EXTRA if (wide and (i, j) in CROSS_BUS) else 0)
        lag, sh = peak_lag(corr, off - span, off + span)
        tau[(i, j)] = lag - off
        sharp[(i, j)] = sh

    t12, t34 = tau[(0, 1)], tau[(2, 3)]
    t13, t24 = tau[(0, 2)], tau[(1, 3)]
    t14, t23 = tau[(0, 3)], tau[(1, 2)]

    tau_x = (t12 + t34) / 2.0
    tau_y = (t13 + t24) / 2.0

    theta = math.degrees(math.atan2(SIGN_X * tau_x, -SIGN_Y * tau_y))

    s_sharp = float(np.clip((np.mean(list(sharp.values())) - 1.5) / 2.5, 0, 1))
    mism = (abs(t12 - t34) + abs(t13 - t24)) / 2.0
    s_red = float(math.exp(-mism / CALIB_TOL))
    diag = (abs(t14 - (tau_x + tau_y)) + abs(t23 - (-tau_x + tau_y))) / 2.0
    s_diag = float(math.exp(-diag / CALIB_TOL))
    conf = 0.4 * s_sharp + 0.3 * s_red + 0.3 * s_diag

    r = math.hypot(tau_x, tau_y) / (D / C_SOUND * fs)
    if r > 1.4 or r < 0.25:
        conf *= 0.3

    uncal = not offsets
    if uncal:
        conf *= 0.5
    if mask_dropped:
        conf *= 0.85

    return {

        "radius": float(r), "spacing_mm": float(D * r * 1000.0),
        "theta": theta, "conf": float(np.clip(conf, 0, 1)), "uncal": uncal,
        "tau_x": tau_x, "tau_y": tau_y, "tau": tau, "sharp": sharp,
        "parts": (s_sharp, s_red, s_diag), "mismatch": mism, "diag": diag,
        "max_lag": max_lag, "window": used, "nwin": len(starts),
        "mask": ("none" if weight is None else mask), "f0": f0, "cov": cov,
        "mask_dropped": mask_dropped,
    }

def tau_impossible(res, fs=SAMPLE_RATE):
    lim = D / C_SOUND * fs
    out = []
    for (i, j), v in res.get("tau", {}).items():
        f = math.sqrt(2.0) if (i, j) in ((0, 3), (1, 2)) else 1.0
        if abs(float(v)) > lim * f * 1.15:
            out.append((f"{i + 1}{j + 1}", round(float(v), 2)))
    return out

def polarity_check(x, sr):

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

        if not rs or max(abs(v) for v in rs) < POL_MIN_PEAK:
            return []
        if all(v < -POL_MIN_PEAK for v in rs):
            bad.append((0, max(rs)))
        else:
            bad = [(i + 1, v) for i, v in enumerate(rs) if v < -POL_MIN_PEAK]
    except Exception:
        pass
    return bad
def side_of(deg):
    if abs(deg) < 25:
        return "앞"
    if abs(deg) > 155:
        return "뒤"
    return "오른쪽" if deg > 0 else "왼쪽"
