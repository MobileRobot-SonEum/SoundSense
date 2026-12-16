import math
import os

import numpy as np

WIN_SEC, MIN_CRY_SEC, MIN_RMS = 0.040, 0.30, 40.0
BAND_LO, BAND_HI, TOTAL_LO = 300.0, 1500.0, 40.0
F0_CRY_LO, F0_CRY_HI = 300.0, 600.0
F0_SOFT_LO, F0_SOFT_HI = 250.0, 700.0

F0_SEARCH_LO, F0_SEARCH_HI, SUBHARM_TOL = 80.0, 700.0, 0.85
BAND_R0, BAND_R1 = 0.20, 0.60
PER_R0, PER_R1 = 0.30, 0.85
W_BAND, W_F0, W_PER = 0.30, 0.35, 0.35
PER_MIN, GATE_PER, GATE_F0 = 0.35, 0.30, 0.25
GATE_IMPULSE, IMPULSE_FLATNESS, IMPULSE_NBLOCK = 0.20, 3.5, 8
IMPULSE_ONSET, IMPULSE_DECAY, IMPULSE_HOLD = 8.0, 0.25, 0.10
TH_OPEN, TH_CLOSE = 0.60, 0.45
YAMNET_CLASS_IDX, YAMNET_PATCH = 20, 15600
YAMNET_CRY = ("Baby cry, infant cry", "Crying, sobbing", "Whimper")

YAM_LO, YAM_HI = 0.04, 0.09
YAM_KEEP = 3

YAM_RMS = 0.05
MODEL_HINT = ("[YAMNet 없음] 규칙 기반만 씁니다. 쓰려면 "
              "tfhub.dev/google/yamnet 에서 받아 --model 로 경로를 주세요")

def _ramp(x, lo, hi):
    return 0.0 if hi <= lo else float(min(1.0, max(0.0, (x - lo) / (hi - lo))))

def _f0_score(f0):
    if f0 <= 0.0:
        return 0.0
    if F0_CRY_LO <= f0 <= F0_CRY_HI:
        return 1.0
    if f0 < F0_CRY_LO:
        return _ramp(f0, F0_SOFT_LO, F0_CRY_LO)
    return 1.0 - _ramp(f0, F0_CRY_HI, F0_SOFT_HI)

class _To16k:

    def __init__(self, sr, ntap=63):
        self.factor = sr // 16000 if sr % 16000 == 0 else 0
        self.ok, self.phase = self.factor >= 1, 0
        if self.factor > 1:
            fc = 0.45 / self.factor
            n = np.arange(ntap) - (ntap - 1) / 2.0
            h = 2 * fc * np.sinc(2 * fc * n) * np.hamming(ntap)
            self.taps = (h / h.sum()).astype(np.float32)
            self.tail = np.zeros(ntap - 1, np.float32)

    def push(self, x):
        if not self.ok or self.factor == 1:
            return x if self.ok else np.zeros(0, np.float32)
        y = np.convolve(np.concatenate([self.tail, x]), self.taps, "valid")
        self.tail = np.concatenate([self.tail, x])[1 - len(self.taps):]
        out, self.phase = y[self.phase::self.factor], \
            (self.phase - len(y)) % self.factor
        return out.astype(np.float32)

class _Yamnet:

    def __init__(self, path):
        self.ready, self.kind, self.err = False, None, None
        if not path:
            self.err = "모델 경로가 없습니다"
            return
        if not os.path.exists(path):
            self.err = f"{path} 가 없습니다"
            return
        mp_err = None
        try:
            if path.endswith(".tflite"):

                try:
                    from mediapipe.tasks import python as mpy
                    from mediapipe.tasks.python import audio as mpa
                    from mediapipe.tasks.python.components import containers as mpc
                    self._mpc = mpc
                    self.clf = mpa.AudioClassifier.create_from_options(
                        mpa.AudioClassifierOptions(
                            base_options=mpy.BaseOptions(
                                model_asset_buffer=open(path, 'rb').read()),
                            max_results=521))
                    self.kind, self.ready = "mediapipe", True
                    return
                except ImportError as e:

                    mp_err = e
                try:
                    from tflite_runtime.interpreter import Interpreter
                except ImportError:
                    from tensorflow.lite import Interpreter
                self.ip = Interpreter(model_path=path)
                self.ip.allocate_tensors()
                self.inp = self.ip.get_input_details()[0]
                self.out = self.ip.get_output_details()[0]
                self.kind = "tflite"
            else:
                import tensorflow as tf
                self.model = tf.saved_model.load(path)
                self.kind = "saved_model"
            self.ready = True
        except Exception as e:

            if mp_err is not None:
                self.err = f"mediapipe: {type(mp_err).__name__}: {mp_err}"
                print(f"[YAMNet 건너뜀] {self.err}")
                print(f"[YAMNet 건너뜀] 그 다음 {type(e).__name__}: {e}")
            else:
                self.err = f"{type(e).__name__}: {e}"
                print(f"[YAMNet 건너뜀] {self.err}")
            print("   ⚠️ 규칙만으로는 웃음소리를 울음으로 봅니다. "
                  "모델 없이 운영하지 마세요")

    def score(self, wav, sr=16000):
        try:
            x = wav.astype(np.float32)
            if self.kind == "mediapipe":
                best = 0.0
                for r in self.clf.classify(
                        self._mpc.AudioData.create_from_array(x, sr)):
                    d = {c.category_name: c.score
                         for c in r.classifications[0].categories}
                    best = max(best, max((d.get(n, 0.0) for n in YAMNET_CRY),
                                         default=0.0))
                return float(best)
            if self.kind == "tflite":
                self.ip.resize_tensor_input(self.inp["index"], [len(x)])
                self.ip.allocate_tensors()
                self.ip.set_tensor(self.inp["index"], x)
                self.ip.invoke()
                sc = np.asarray(self.ip.get_tensor(self.out["index"]))
            else:
                sc = np.asarray(self.model(x)[0])
            sc = sc.reshape(-1, sc.shape[-1])
            return float(sc[:, YAMNET_CLASS_IDX].max())
        except Exception as e:
            print(f"[YAMNet 추론 실패] {e}")
            self.ready = False
            return None

class CryDetector:

    def __init__(self, sr: int = 48000, model: str = None, **kw):
        self.sr = int(sr)
        self.win = 1 << int(math.ceil(math.log2(max(256, self.sr * WIN_SEC))))
        self.hop, self.nfft = self.win // 2, self.win * 2
        self.hop_sec = self.hop / self.sr
        self._hann = np.hanning(self.win).astype(np.float64)

        wa = np.fft.irfft(np.abs(np.fft.rfft(self._hann, self.nfft)) ** 2,
                          self.nfft)[:self.win]
        self._wac = np.maximum(wa / wa[0], 0.1)
        f = np.fft.rfftfreq(self.nfft, 1.0 / self.sr)
        self._m_band = (f >= BAND_LO) & (f <= BAND_HI)
        self._m_total = f >= TOTAL_LO
        self._lag_lo = max(2, int(self.sr / F0_SEARCH_HI))
        self._lag_hi = min(self.win - 2, int(self.sr / F0_SEARCH_LO))
        self.yam = _Yamnet(model or os.environ.get("CRY_YAMNET_MODEL"))
        self.use_yam = self.yam.ready

        self._res = (_To16k(self.sr)
                     if self.use_yam and self.yam.kind != "mediapipe" else None)
        if self._res is not None and not self._res.ok:
            print(f"[YAMNet 끔] {self.sr}Hz 는 16kHz 의 정수배가 아닙니다. "
                  "mediapipe 를 설치하면 어떤 샘플레이트든 됩니다.")
            self.use_yam = False
        self.reset()

    def reset(self):
        self._buf = np.zeros(0, np.float32)
        self._on, self._run, self._imp_hold = False, 0.0, 0.0
        self._e_hist, self._onset_peak, self._onset_age = [], 0.0, 99.0
        self._y16, self._yam_score = np.zeros(0, np.float32), None
        self._yam_hist = []
        self._last = {"score": 0.0, "is_cry": False, "f0": 0.0,
                      "band_ratio": 0.0, "periodicity": 0.0,
                      "reason": "버퍼 채우는 중"}

    def push(self, mono: np.ndarray) -> dict:
        for r in self.push_windows(mono):
            self._last = r
        return self._last

    def push_windows(self, mono):
        x = np.asarray(mono)
        x = (x[:, 0] if x.ndim > 1 else x).astype(np.float32, copy=False)
        self._buf = np.concatenate([self._buf, x]) if self._buf.size else x.copy()
        if self.use_yam:
            self._feed_yamnet(x)
        out = []
        while self._buf.size >= self.win:
            out.append(self._judge(self._buf[:self.win]))
            self._buf = self._buf[self.hop:]
        return out

    def _feed_yamnet(self, x):
        if self.yam.kind == "mediapipe":

            self._y16 = np.concatenate(
                [self._y16, (x / 32768.0).astype(np.float32)])
            patch = int(self.sr * 0.975)
            while self._y16.size >= patch:
                seg = self._y16[:patch]
                if YAM_RMS > 0:
                    r = float(np.sqrt(np.mean(seg.astype(np.float64) ** 2)))
                    if r > 1e-6:
                        seg = np.clip(seg * (YAM_RMS / r), -1.0, 1.0)
                s = self.yam.score(seg, self.sr)
                if s is None:
                    self.use_yam = False
                    return

                self._yam_hist.append(s)
                del self._yam_hist[:-YAM_KEEP]
                self._yam_score = max(self._yam_hist)
                self._y16 = self._y16[patch // 2:]
            return
        y = self._res.push(x / 32768.0)
        if y.size:
            self._y16 = np.concatenate([self._y16, y])
        while self._y16.size >= YAMNET_PATCH:
            s = self.yam.score(self._y16[:YAMNET_PATCH])
            if s is None:
                self.use_yam = False
                return
            self._yam_score = s
            self._y16 = self._y16[YAMNET_PATCH // 2:]

    def _judge(self, frame):
        f = frame.astype(np.float64)
        rms = float(np.sqrt(np.mean(f * f)))
        X = np.fft.rfft(f * self._hann, self.nfft)
        mag2 = X.real ** 2 + X.imag ** 2
        band_ratio = (float(mag2[self._m_band].sum())
                      / (float(mag2[self._m_total].sum()) + 1e-12))
        ac = np.fft.irfft(mag2, self.nfft)[:self.win]
        f0, per = self._pitch(ac / ac[0] / self._wac) if ac[0] > 0 else (0.0, 0.0)
        flat = self._flatness(f)
        impulse = self._impulse(rms * rms, flat)

        raw = (W_BAND * _ramp(band_ratio, BAND_R0, BAND_R1)
               + W_F0 * _f0_score(f0) + W_PER * _ramp(per, PER_R0, PER_R1))
        reason = ""
        if rms < MIN_RMS:
            raw, reason = 0.0, f"소리가 너무 작음 (RMS {rms:.0f})"
        elif impulse:
            raw, reason = raw * GATE_IMPULSE, f"충격음 — 에너지 쏠림 {flat:.1f}"
        elif per < PER_MIN:
            raw, reason = raw * GATE_PER, f"주기성 약함 {per:.2f} — 잡음·마찰음"
        elif not (F0_SOFT_LO <= f0 <= F0_SOFT_HI):
            raw, reason = raw * GATE_F0, f"F0 {f0:.0f}Hz — 울음 대역 밖"
        score = float(min(1.0, max(0.0, raw)))
        if self.use_yam:

            score *= (_ramp(self._yam_score, YAM_LO, YAM_HI)
                      if self._yam_score is not None else 0.0)

        if self._on:
            self._on = score >= TH_CLOSE and not impulse
            self._run = self._run + self.hop_sec if self._on else 0.0
        elif score >= TH_OPEN and not impulse:
            self._on, self._run = True, self.hop_sec
        is_cry = self._on and self._run >= MIN_CRY_SEC

        if is_cry:
            reason = f"울음 — {self._run:.2f}초 이어짐"
        elif not reason:
            reason = (
                f"지속 {self._run:.2f}s / {MIN_CRY_SEC:.2f}s 필요" if self._on else
                f"대역 에너지 비 {band_ratio:.2f} 낮음" if band_ratio < BAND_R1 else
                f"점수 {score:.2f} < 임계값 {TH_OPEN:.2f}")
        return {"score": score, "is_cry": is_cry, "f0": float(f0),
                "band_ratio": band_ratio, "periodicity": float(per),
                "reason": reason}

    def _pitch(self, acn):
        seg = acn[self._lag_lo:self._lag_hi + 1]
        if seg.size < 3 or seg.max() <= 0:
            return 0.0, 0.0
        mid = seg[1:-1]
        cand = np.where((mid >= float(seg.max()) * SUBHARM_TOL)
                        & (mid >= seg[:-2]) & (mid >= seg[2:]))[0]
        k = self._lag_lo + 1 + int(cand[0]) if cand.size \
            else self._lag_lo + int(np.argmax(seg))
        k = min(max(k, 1), self.win - 2)
        a, b, c = float(acn[k - 1]), float(acn[k]), float(acn[k + 1])
        d = a - 2 * b + c
        delta = 0.5 * (a - c) / d if abs(d) > 1e-12 else 0.0
        return self.sr / (k + min(0.5, max(-0.5, delta))), min(1.0, max(0.0, b))

    def _flatness(self, f):
        blk = f[:(len(f) // IMPULSE_NBLOCK) * IMPULSE_NBLOCK]
        e = (blk.reshape(IMPULSE_NBLOCK, -1) ** 2).mean(axis=1)
        return float(e.max() / (e.mean() + 1e-12))

    def _impulse(self, energy, flat):
        self._imp_hold = max(0.0, self._imp_hold - self.hop_sec)
        base = float(np.median(self._e_hist)) if self._e_hist else 0.0
        self._e_hist = (self._e_hist + [energy])[-4:]
        if base > 0 and energy > base * IMPULSE_ONSET:
            self._onset_peak, self._onset_age = energy, 0.0
        else:
            self._onset_age += self.hop_sec
        if (self._onset_peak > 0 and self._onset_age <= 0.10
                and energy < self._onset_peak * IMPULSE_DECAY):
            self._imp_hold, self._onset_peak = IMPULSE_HOLD, 0.0
        return flat >= IMPULSE_FLATNESS or self._imp_hold > 0


HOLD_SEC = 10.0


class Watch:
    def __init__(self, detector, hold=HOLD_SEC):
        self.detector = detector
        self.hold = hold
        self.last_cry = 0.0
        self.started = 0.0
        self.verdict = {"score": 0.0, "is_cry": False, "f0": 0.0,
                        "band_ratio": 0.0, "periodicity": 0.0, "reason": "기다리는 중"}

    def push(self, mono, now):
        self.verdict = self.detector.push(mono)
        if self.verdict["is_cry"]:
            if not self.crying(now):
                self.started = now
            self.last_cry = now
        return self.state(now)

    def crying(self, now):
        return bool(self.last_cry and now - self.last_cry < self.hold)

    def state(self, now):
        crying = self.crying(now)
        return {
            "crying": crying,
            "score": round(float(self.verdict["score"]), 3),
            "f0": round(float(self.verdict["f0"]), 1),
            "band_ratio": round(float(self.verdict["band_ratio"]), 3),
            "periodicity": round(float(self.verdict["periodicity"]), 3),
            "reason": self.verdict["reason"],
            "for_sec": round(now - self.started, 1) if crying else 0.0,
            "quiet_sec": round(now - self.last_cry, 1) if self.last_cry else None,
            "model": self.detector.yam.kind,
        }
