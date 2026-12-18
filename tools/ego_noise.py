"""
ego_noise.py — temi 가 스스로 내는 소리(팬, 라이다, 바퀴)를 서버에서 빼는 부품.

사람이 버튼을 누를 필요가 없습니다. 울음이 아닌 동안 들린 소리를 1초 토막으로
계속 담아 두고, 지금 깔려 있는 소음과 **가장 닮은 토막들**을 골라 빼는 데 씁니다.
서 있을 때와 달릴 때의 소음이 달라도, 둘 다 한 번씩 들었으면 알아서 갈아탑니다.

두 군데에 씁니다.
    feed()     울음 판별에 넣는 소리에서 소음을 줄입니다. 마이크 4개를 함께 써서
               temi 쪽에서 오는 소리를 누릅니다 (PMWF 빔포밍 + 스펙트럼 빼기)
    locate()   마이크 4개의 상관행렬에서 소음 몫을 빼고 방향을 찾습니다

소음 상관행렬을 빼는 방식은 DSVD-PHAT(arXiv:1907.12621)과 같은 생각입니다.

못 하는 것
    temi 가 말하는 소리, 옆 사람 말소리처럼 계속 바뀌는 소리는 못 뺍니다.
    담아 둔 적 없는 소음도 못 뺍니다 (처음 달릴 때 첫 몇 초).
"""

import math
import threading
from collections import deque

import numpy as np

NFFT, HOP = 1024, 512           # 48kHz 에서 21ms / 10.7ms
LO_HZ, HI_HZ = 300.0, 4000.0    # 방향 계산에 쓰는 범위
BLOCK_SEC = 1.0                 # 소음 토막 하나의 길이
HOLD_BLOCKS = 3                 # 울음 판정은 1~2초 늦게 나옵니다. 그만큼 미뤘다 담습니다
CRY_GUARD_SEC = 5.0             # 울음으로 본 뒤 이만큼은 담지 않습니다
KEEP_BLOCKS = 600               # 최근 10분치 (약 15MB)
PICK_BLOCKS = 8                 # 닮은 토막 몇 개를 평균 내는가
MIN_BLOCKS = 3                  # 이보다 적게 담겼으면 아직 빼지 않습니다
FLOOR_PCT = 25                  # '깔린 소음' = 시간 칸 중 이 백분위의 크기
OVER = 3.0                      # 소음보다 이 배수 이상 큰 칸만 방향에 씁니다
GAIN_MIN = 0.10                 # 판별용 소리에서 소음을 이 아래로는 안 줄입니다
MIX = 0.0                       # 원래 소리를 이만큼 남깁니다
OVERSUB = 1.0                   # 판별용 소리에서 남은 소음을 얼마나 뺄지
WIDE_HZ = 8000.0                # 판별용 소리를 거르는 범위 (YAMNet 은 8kHz 까지 봅니다)
MU = 1.0                        # 클수록 소음을 더 줄이고 울음도 조금 깎입니다
FAST_SEC = 0.35                 # 지금 들리는 소리의 상관행렬을 재는 시간
WEIGHT_EVERY = 4                # 필터는 몇 칸마다(약 43ms) 다시 계산합니다
# 모의실험 800번에서 이 값 이상이면 오차 20도 안에 100% 들었습니다(합성 소리).
CONF_OK = 0.40
# 방향 품질(quality, 0~1). 봉우리 높이(conf)는 소음을 빼면 늘 0.3 안팎이라 맞는 방향과
# 라이다 잔여물을 못 가릅니다. 실측(12/18 녹음 5개)에서 가른 것은 이 둘이었습니다.
#   봉우리 폭       맞음 16~22°  / 라이다·흐린 소리 54~88°
#   두 번째와의 차  맞음 0.24~0.32 / 라이다·흐린 소리 0.10~0.13
Q_GAP_LO, Q_GAP_HI = 0.10, 0.30       # 차가 이 사이에서 0 → 1
Q_W_GOOD, Q_W_BAD = 20.0, 70.0        # 폭이 이 사이에서 1 → 0

PI, PJ = np.triu_indices(4, 1)


class EgoNoise:
    def __init__(self, fs, spacing, c_sound=343.0):
        self.fs, self.d, self.c = fs, float(spacing), c_sound
        self.win = np.sqrt(np.hanning(NFFT + 1)[:NFFT])      # 나눠서 곱해 합이 1
        self.freq = np.fft.rfftfreq(NFFT, 1.0 / fs)
        self.wide = int((self.freq <= WIDE_HZ).sum())      # 0 ~ WIDE_HZ
        self.band = (self.freq >= LO_HZ) & (self.freq <= HI_HZ)
        h = self.d / 2.0
        mic = np.array([[-h, h], [h, h], [-h, -h], [h, -h]])
        self.ang = np.arange(-180.0, 180.0, 2.0)
        th = np.radians(self.ang)
        tau = -(np.stack([np.sin(th), np.cos(th)], 1) @ mic.T) / self.c
        a = np.exp(-2j * np.pi * self.freq[self.band][:, None, None] * tau[None])
        self.steer = (a[:, :, PI] * a[:, :, PJ].conj()).conj()   # 주파수, 각도, 쌍
        self.per_block = max(1, int(round(BLOCK_SEC * fs / HOP)))
        self.gain_shift = None
        self.clear()

    # ── 담기 ──

    def clear(self):
        """배운 소음을 모두 버립니다. 마이크 증폭이 바뀌면 크기가 안 맞습니다."""
        # locate() 는 별도 스레드에서 돕니다. 그동안 feed() 가 blocks 를 바꾸므로
        # 담는 곳과 읽는 곳을 이 자물쇠로 묶습니다 (짧게만 잡습니다).
        self._lock = getattr(self, "_lock", None) or threading.Lock()
        self.blocks = deque(maxlen=KEEP_BLOCKS)
        self.wait = deque()
        self.guard, self.tick = 0.0, 0
        self.psd = None             # 지금 쓰는 소음 크기 (주파수별)
        self.Rn = self.Ri = None    # 지금 쓰는 소음 상관행렬과 그 역행렬
        self.recent = deque(maxlen=3 * self.per_block)   # 최근 3초의 주파수별 크기
        self.cur = []               # 끊겨도 남깁니다. 핫스팟은 1초도 안 돼 자주 끊깁니다
        self.gap()

    def gap(self):
        """소리가 끊겼을 때. 배운 것은 남기고 이음매가 생길 조각만 버립니다."""
        self.buf = np.zeros((0, 4))
        self.tail = np.zeros(NFFT - HOP)
        self.smooth = None
        self.Rx = self.W = None
        self.since = 0

    def set_gain(self, shift):
        """노드의 GAIN_SHIFT 가 바뀌면 처음부터 다시 배웁니다."""
        if not shift:
            return
        if self.gain_shift is not None and shift != self.gain_shift:
            self.clear()
        self.gain_shift = shift

    def mark_cry(self):
        """지금 울음이 들린다고 알려 줍니다. 최근 소리는 소음으로 담지 않습니다."""
        self.guard = CRY_GUARD_SEC
        self.wait.clear()
        self.cur = []

    @property
    def ready(self):
        return len(self.blocks) >= MIN_BLOCKS

    def state(self):
        return {"ready": self.ready, "sec": len(self.blocks),
                "db": (round(float(10 * np.log10(self.psd[self.band[:self.wide]].mean() + 1e-9)), 1)
                       if self.psd is not None else None)}

    def feed(self, x):
        """4채널 소리를 넣으면 소음을 줄인 마이크 1번 소리를 돌려줍니다.

        512샘플씩 모아 처리하므로 나오는 길이가 매번 다릅니다. 10~20ms 늦습니다.
        """
        self.buf = np.concatenate([self.buf, np.asarray(x, dtype=np.float64)])
        out = []
        while len(self.buf) >= NFFT:
            X = np.fft.rfft(self.buf[:NFFT] * self.win[:, None], axis=0)
            self.buf = self.buf[HOP:]
            out.append(self._clean(X))
            self._learn(X)
        return np.concatenate(out) if out else np.zeros(0)

    def _learn(self, X):
        self.recent.append((np.abs(X) ** 2).mean(1))
        self.guard = max(0.0, self.guard - HOP / self.fs)
        if self.guard > 0:
            self.cur = []
        else:
            self.cur.append(X)
            if len(self.cur) >= self.per_block:
                B = np.stack(self.cur)
                self.cur = []
                b = B[:, :self.wide]
                p = (np.abs(B) ** 2).mean(2)
                self.wait.append({
                    "cov": (np.einsum("tfi,tfj->fij", b, b.conj()) / len(b)
                            ).astype(np.complex64),
                    "floor": np.log(np.percentile(p, FLOOR_PCT, axis=0) + 1.0
                                    ).astype(np.float32)})
                with self._lock:
                    while len(self.wait) > HOLD_BLOCKS:
                        self.blocks.append(self.wait.popleft())
        self.tick += 1
        if self.ready and self.tick >= self.per_block // 2 \
                and len(self.recent) >= self.per_block:        # 0.5초마다 다시 고릅니다
            self.tick = 0
            Rn = self._mean_cov(np.stack(self.recent))
            tr = np.einsum("fii->f", Rn).real / 4.0
            self.psd = tr
            self.Rn = Rn
            self.Ri = np.linalg.inv(Rn + (0.01 * tr + 1.0)[:, None, None] * np.eye(4))

    def _mean_cov(self, power):
        return np.mean([b["cov"] for b in self._pick(power)], axis=0).astype(np.complex128)

    def _pick(self, power):
        """지금 깔린 소음과 가장 닮은 토막들. power 는 (시간, 주파수).

        울음이 섞여 있어도 되도록 시간으로는 낮은 백분위를, 주파수로는 중앙값을
        봅니다. 울음은 배음 자리 몇 칸만 올리고 사이사이 쉬기 때문입니다.
        """
        now = np.log(np.percentile(power, FLOOR_PCT, axis=0) + 1.0)[self.band]
        with self._lock:
            blocks = list(self.blocks)
        F = np.stack([b["floor"] for b in blocks])[:, self.band]
        dist = np.median(np.abs(F - now), axis=1)
        return [blocks[i] for i in np.argsort(dist, kind="stable")[:PICK_BLOCKS]]

    # ── 판별용 소리에서 소음 줄이기 ──

    def _clean(self, X):
        X0 = X[:, 0].copy()
        if self.Ri is not None:
            V = X[:self.wide]
            now = np.einsum("fi,fj->fij", V, V.conj())
            a = HOP / self.fs / FAST_SEC
            self.Rx = now if self.Rx is None else (1 - a) * self.Rx + a * now
            if self.W is None or self.since >= WEIGHT_EVERY:
                # 1번 마이크에 들린 울음은 그대로 두고 소음만 누르는 필터.
                # 소음보다 큰 게 없으면 저절로 0 에 가까워집니다.
                self.since = 0
                G = self.Ri @ (self.Rx - self.Rn)
                snr = np.einsum("fii->f", G).real.clip(0.0)
                self.W = G[:, :, 0] / (MU + snr)[:, None]
                self.left = np.einsum("fi,fij,fj->f", self.W.conj(), self.Rn, self.W).real
            self.since += 1
            Y = np.einsum("fi,fi->f", self.W.conj(), V)
            p = np.convolve(np.abs(Y) ** 2, [0.25, 0.5, 0.25], "same")
            self.smooth = p if self.smooth is None else 0.5 * self.smooth + 0.5 * p
            g = np.clip(1.0 - OVERSUB * self.left / (self.smooth + 1e-9), GAIN_MIN, 1.0)
            X0[:self.wide] = Y * g + MIX * V[:, 0]
            X0[self.wide:] *= GAIN_MIN
        y = np.fft.irfft(X0, NFFT) * self.win
        y[:NFFT - HOP] += self.tail
        self.tail = y[HOP:].copy()
        return y[:HOP]

    # ── 방향 ──

    def locate(self, x, offsets=None, signs=(1.0, 1.0)):
        """4채널 소리에서 소음 몫을 빼고 방향을 찾습니다. 못 구하면 None.

        theta 0=정면, +=오른쪽. conf 는 0~1 이고 CONF_OK 아래면 믿지 마세요.
        """
        x = np.asarray(x, dtype=np.float64)
        n = (len(x) - NFFT) // HOP + 1
        if n < 8:
            return None
        X = np.fft.rfft(np.stack([x[i * HOP:i * HOP + NFFT] for i in range(n)])
                        * self.win[None, :, None], axis=1)
        pall = (np.abs(X) ** 2).mean(2)
        Xb, p = X[:, self.band], pall[:, self.band]
        if self.ready:
            Rn = self._mean_cov(pall)[self.band[:self.wide]]
        else:       # 아직 배운 게 없으면 이 소리에서 가장 조용한 칸을 소음으로 봅니다
            q = p <= np.percentile(p, FLOOR_PCT, axis=0)
            Rn = (np.einsum("tf,tfi,tfj->fij", q, Xb, Xb.conj())
                  / (q.sum(0)[:, None, None] + 1e-9))
        pn = np.einsum("fii->f", Rn).real / 4.0
        m = (p > OVER * pn).astype(np.float64)
        w = m.mean(0)
        if w.sum() < 0.02 * len(w):
            return None                     # 소음보다 큰 소리가 없습니다
        R = np.einsum("tf,tfi,tfj->fij", m, Xb, Xb.conj()) / (m.sum(0)[:, None, None] + 1e-9)
        S = R - Rn                          # 소음을 뺀 상관행렬
        C = S[:, PI, PJ]
        tau, pol = self._pairs(C, w)
        C = C / (np.abs(C) + 1e-12)
        if offsets:                         # 두 I2S 버스가 어긋나 시작한 만큼 되돌립니다
            o = np.array([float(offsets.get(f"{i}{j}", 0.0)) for i, j in zip(PI, PJ)])
            C = C * np.exp(2j * np.pi * self.freq[self.band][:, None] * o[None] / self.fs)
        v = np.einsum("fp,fap->fa", C, self.steer).real
        v = (v * w[:, None]).sum(0) / (len(PI) * w.sum())
        k = int(np.argmax(v))
        a, b, c = v[k - 1], v[k], v[(k + 1) % len(v)]
        den = a - 2 * b + c
        th = math.radians(self.ang[k] + (0.5 * (a - c) / den * 2.0 if abs(den) > 1e-12 else 0.0))
        theta = math.degrees(math.atan2(signs[0] * math.sin(th), signs[1] * math.cos(th)))
        lo, hi = float(v.min()), float(v.max())
        norm = (v - lo) / (hi - lo + 1e-12)
        far = np.abs((self.ang - self.ang[k] + 180.0) % 360.0 - 180.0) > 30.0
        gap = float(1.0 - norm[far].max()) if far.any() else 0.0     # 두 번째 봉우리와의 차
        width = float((norm > 0.7).sum() * 2.0)
        quality = 0.5 * float(np.clip((gap - Q_GAP_LO) / (Q_GAP_HI - Q_GAP_LO), 0, 1)) \
            + 0.5 * float(np.clip((Q_W_BAD - width) / (Q_W_BAD - Q_W_GOOD), 0, 1))
        return {"theta": theta, "conf": float(np.clip(b, 0.0, 1.0)),
                "ang": self.ang.copy(), "norm": norm,       # 방향 지도(부호 적용 전)
                "width": width, "gap": gap, "quality": quality, "learned": self.ready,
                "tau": tau, "pol": pol,
                "snr_db": float(10 * np.log10(max(1e-3, ((p.mean(0) - pn).clip(0).sum())
                                                  / (pn.sum() + 1e-9))))}

    def _pairs(self, C, w):
        """쌍마다의 시간차(샘플)와, 1번 마이크 기준 상관 부호. 배선 점검에 씁니다."""
        full = np.zeros((len(self.freq), len(PI)), dtype=complex)
        full[self.band] = C / (np.abs(C) + 1e-12) * w[:, None]
        up = 8                              # 8배 촘촘히 봅니다 (1/8 샘플)
        n = NFFT * up
        span = int((self.d * math.sqrt(2.0) / self.c * self.fs + 6) * up)
        idx = np.arange(-span, span + 1)
        r = np.fft.irfft(full, n, axis=0)[idx]
        r *= n / (2.0 * w.sum() + 1e-9)     # 완전히 맞으면 1
        tau, pol = {}, []
        for k, (i, j) in enumerate(zip(PI, PJ)):
            tau[(int(i), int(j))] = float(idx[int(np.argmax(r[:, k]))] / up)
            if i == 0:
                # 울음은 같은 파형이 되풀이돼 골짜기도 깊습니다. 골짜기가 봉우리보다
                # **확실히** 깊을 때만 선이 뒤집힌 것으로 봅니다.
                up_, dn = float(r[:, k].max()), float(-r[:, k].min())
                pol.append(-dn if dn > 1.4 * up_ else up_)
        return tau, pol
