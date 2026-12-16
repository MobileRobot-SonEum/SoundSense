import math
import os

import numpy as np

SAMPLE_RATE = 48000
CHANNELS = 4
BAND = (300.0, 1500.0)
FULL_SCALE = 32768.0

if os.environ.get("SOUNDSENSE_NO_SCIPY"):
    HAVE_SCIPY = False
else:
    try:
        from scipy.signal import butter, sosfilt
        HAVE_SCIPY = True
    except ImportError:
        HAVE_SCIPY = False


def _onepole(x, a, b):
    n = max(8, min(len(x), int(math.ceil(math.log(1e-6) / math.log(a))) + 1))
    h = b * np.power(a, np.arange(n, dtype=np.float64))
    return np.convolve(x, h)[:len(x)]

def bandpass(x, fs):
    x = np.asarray(x, dtype=np.float64)
    x = x - x.mean(axis=0, keepdims=True)
    if HAVE_SCIPY:
        sos = butter(4, [BAND[0], BAND[1]], btype="band", fs=fs, output="sos")
        return sosfilt(sos, x, axis=0)

    hp_a = math.exp(-2 * math.pi * BAND[0] / fs)
    lp_b = 1.0 - math.exp(-2 * math.pi * BAND[1] / fs)
    out = np.empty_like(x)
    for ch in range(x.shape[1]):
        v = x[:, ch]
        for _ in range(2):
            v = _onepole(np.diff(v, prepend=v[0]), hp_a, hp_a)
        for _ in range(2):
            v = _onepole(v, 1.0 - lp_b, lp_b)
        out[:, ch] = v
    return out


class Ring:
    def __init__(self, seconds, sample_rate=SAMPLE_RATE):
        self.limit = int(seconds * sample_rate)
        self.blocks = []
        self.frames = 0

    def push(self, samples):
        self.blocks.append(samples)
        self.frames += len(samples)
        while self.frames > self.limit and len(self.blocks) > 1:
            self.frames -= len(self.blocks.pop(0))

    def clear(self):
        self.blocks.clear()
        self.frames = 0

    def all(self):
        if not self.blocks:
            return np.zeros((0, CHANNELS), dtype=np.int16)
        return np.concatenate(self.blocks)

    def recent(self, seconds):
        return self.all()[-int(seconds * SAMPLE_RATE):]


def peak(samples):
    if not len(samples):
        return 0.0
    return float(np.abs(samples).max()) / FULL_SCALE


def clipped(samples, limit=31800):
    if not len(samples):
        return 0
    return int((np.abs(samples) >= limit).sum())
