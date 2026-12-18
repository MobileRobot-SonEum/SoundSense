"""
cry_detect.py — 아기·유아 울음소리 검출 (교실 잡음 속에서 골라내기)

    python cry_detect.py --wav 녹음.wav [--plot]   # 시간축 점수 (+그래프)
    python cry_detect.py --selftest               # 합성 신호로 동작 확인
    python cry_detect.py --wav 녹음.wav --model yamnet.tflite   # 2단계 함께

판정 근거 (규칙 기반, numpy 만 필요)
    대역 에너지 비  300~1500Hz / 전대역      — 울음은 이 대역에 에너지가 몰립니다
    F0              자기상관 + 포물선 보간    — 울음 300~600Hz, 성인 말 100~200Hz
    주기성          정규화 자기상관 피크      — 충격음·마찰음은 비주기적
    지속시간 게이트 연속 0.3초 + 히스테리시스 — 문 닫힘·물건 떨어짐을 걸러냅니다
    충격음 배제     창 안 에너지 쏠림 + 급감

로봇이 이 판정을 보고 움직이므로 오경보를 줄이는 쪽으로 기울여 두었습니다.
임계값·가중치는 아래 상수라서 현장에서 바로 조정할 수 있습니다. 창마다
FFT 1회 + 자기상관 1회만 써서 실시간의 30배 넘는 속도로 돕니다.
"""

import argparse
import math
import os
import sys
import wave

import numpy as np

# MIN_RMS 를 180 으로 두니 실물(ESP32 GAIN_SHIFT=14)에서 울음 RMS 가 143~740 이라
# 임계값이 신호 한가운데에 걸려 절반이 '너무 작음' 으로 탈락했습니다. 40 으로 내립니다.
# (진짜 해법은 펌웨어 증폭을 올리는 것입니다 — RMS 200 이면 ADC 범위의 0.6% 입니다.)
WIN_SEC, MIN_CRY_SEC, MIN_RMS = 0.040, 0.30, 40.0   # 창 길이·연속 시간·최소 음량
BAND_LO, BAND_HI, TOTAL_LO = 300.0, 1500.0, 40.0    # 울음 대역 / 전대역 하한
F0_CRY_LO, F0_CRY_HI = 300.0, 600.0     # 여기 들면 F0 만점
F0_SOFT_LO, F0_SOFT_HI = 250.0, 700.0   # 점수가 0 이 되는 바깥 경계
# 자기상관은 80Hz 까지 넓게 봅니다. 성인 목소리(150Hz)를 2배인 300Hz 로 잘못
# 읽는 옥타브 오류를 막으려고, 넓은 구간에서 '가장 짧은' 봉우리를 고릅니다.
F0_SEARCH_LO, F0_SEARCH_HI, SUBHARM_TOL = 80.0, 700.0, 0.85
BAND_R0, BAND_R1 = 0.20, 0.60           # 대역비 0.2 이하 0점, 0.6 이상 만점
PER_R0, PER_R1 = 0.30, 0.85             # 주기성 매핑
W_BAND, W_F0, W_PER = 0.30, 0.35, 0.35  # 가중합 (합 1.0)
PER_MIN, GATE_PER, GATE_F0 = 0.35, 0.30, 0.25       # 탈락 게이트: 점수를 깎습니다
GATE_IMPULSE, IMPULSE_FLATNESS, IMPULSE_NBLOCK = 0.20, 3.5, 8
IMPULSE_ONSET, IMPULSE_DECAY, IMPULSE_HOLD = 8.0, 0.25, 0.10
TH_OPEN, TH_CLOSE = 0.60, 0.45          # 히스테리시스 (열릴 때 > 닫힐 때)
YAMNET_CLASS_IDX, YAMNET_PATCH = 20, 15600  # AudioSet 'Baby cry', 16kHz×0.975초
YAMNET_CRY = ("Baby cry, infant cry", "Crying, sobbing", "Whimper")
# YAMNet 은 가중합이 아니라 **문지기**로 씁니다.
# 규칙 기반은 웃음소리를 울음과 전혀 구분하지 못합니다(ESC-50 웃음 40개 중 40개 오판).
# 가중합으로 섞으면 웃음이 0.6×1.0 + 0.4×0.02 = 0.61 로 임계값을 넘어버립니다.
# 그래서 곱해서, YAMNet 이 아니라고 하면 점수를 눌러버립니다.
# 창 단위로 다시 쟀습니다. 앞 값(0.03/0.12)은 '파일 전체의 최댓값' 통계에서 나온
# 숫자라 창 하나에 적용하면 울음 40개 중 8개가 문을 못 넘었습니다.
# ESC-50 울음 40 / 잡음 100, 창 단위 임계 훑기 → 0.09 에서 검출 97.5% 오경보 2.0%.
YAM_LO, YAM_HI = 0.04, 0.09
YAM_KEEP = 3                    # 최근 조각 몇 개의 최댓값을 쓰는가 (약 2초)
# YAMNet 은 입력이 작으면 점수가 같이 떨어집니다 (실측: RMS 5218→0.586, 200→0.414,
# 120→0.332). 조각마다 음량을 맞춰 넣으면 0.668 로 일정해집니다. 마이크 증폭이
# 모자란 지금 상황에서 이게 검출률을 크게 좌우합니다.
YAM_RMS = 0.05                  # YAMNet 에 넣기 전 맞출 RMS (0 이면 정규화 안 함)
# ── 울음 '후보' (느슨한 판정) ─────────────────────────────────────────────
# is_cry 는 오경보를 줄이는 쪽이라 실제 울음도 자주 놓칩니다. 후보는 반대로,
# 오탐이 있어도 울음일 수 있는 소리를 빠뜨리지 않는 쪽입니다. 게이트(주기성·F0·
# 충격음·YAMNet 곱)를 쓰지 않고, 아래 셋 중 하나만 맞으면 후보로 봅니다.
#   규칙 점수 CAND_RULE 이상 / YAMNet 이 CAND_YAM 이상 / 울음 대역에 에너지가 몰림
# 후보가 CAND_MIN_SEC 이어지면 cand 가 켜집니다. 현장에서 이 숫자만 만지세요.
CAND_MIN_RMS, CAND_MIN_SEC = 25.0, 0.12
CAND_RULE, CAND_YAM, CAND_BAND = 0.30, 0.03, 0.45
# YAMNet 이 이 값 이상으로 '아기 울음'이라 하면 규칙 점수·0.3초 지속 게이트를 기다리지
# 않고 바로 is_cry 로 봅니다. 값은 YAM_HI 와 같습니다(ESC-50 에서 검출 97.5%,
# 오경보 2.0%). 0 으로 두면 이 경로를 끕니다.
YAM_DIRECT = 0.09
MODEL_HINT = ("[YAMNet 없음] 규칙 기반만 씁니다. 쓰려면 "
              "tfhub.dev/google/yamnet 에서 받아 --model 로 경로를 주세요")


def _ramp(x, lo, hi):
    """lo 에서 0, hi 에서 1 로 올라가는 1차 함수."""
    return 0.0 if hi <= lo else float(min(1.0, max(0.0, (x - lo) / (hi - lo))))

def _f0_score(f0):
    """울음 대역(300~600Hz) 안이면 1, 250/700Hz 바깥이면 0."""
    if f0 <= 0.0:
        return 0.0
    if F0_CRY_LO <= f0 <= F0_CRY_HI:
        return 1.0
    if f0 < F0_CRY_LO:
        return _ramp(f0, F0_SOFT_LO, F0_CRY_LO)
    return 1.0 - _ramp(f0, F0_CRY_HI, F0_SOFT_HI)


class _To16k:
    """48kHz → 16kHz 데시메이션. 앨리어싱을 막으려고 먼저 저역통과합니다."""

    def __init__(self, sr, ntap=63):
        self.factor = sr // 16000 if sr % 16000 == 0 else 0
        self.ok, self.phase = self.factor >= 1, 0
        if self.factor > 1:
            fc = 0.45 / self.factor         # 창 씌운 sinc 저역통과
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
    """2단계(선택). 있으면 쓰고 없으면 조용히 빠집니다. 직접 학습하지 않습니다."""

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
                # mediapipe 가 있으면 그쪽이 제일 쉽습니다. TensorFlow 가 필요 없습니다.
                try:
                    from mediapipe.tasks import python as mpy
                    from mediapipe.tasks.python import audio as mpa
                    from mediapipe.tasks.python.components import containers as mpc
                    self._mpc = mpc
                    self.clf = mpa.AudioClassifier.create_from_options(
                        mpa.AudioClassifierOptions(
                            base_options=mpy.BaseOptions(model_asset_path=path),
                            max_results=521))
                    self.kind, self.ready = "mediapipe", True
                    return
                except ImportError as e:
                    # 여기를 그냥 pass 로 넘기고 있었습니다. 그러면 뒤에서
                    # tensorflow 가 없다는 말만 찍혀서, **진짜 원인이 묻힙니다.**
                    # slim 이미지에 libGL.so.1 이 없어 모델이 안 올라왔는데
                    # 로그에는 tensorflow 탓만 나왔습니다 (맥 세션 실측).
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
            # 선택 부품이라 죽지는 않습니다. 다만 **조용히 빠지면 안 됩니다** —
            # 규칙만 남으면 웃음소리를 못 거릅니다 (실측: 웃음 40개 중 40개를
            # 울음이라고 했습니다).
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
        """-1~1 로 정규화한 조각 하나 → 울음 확률.
        mediapipe 경로는 어떤 샘플레이트든 받아 안에서 16kHz 로 바꿉니다."""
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
        except Exception as e:          # 모델 구조가 달라도 죽지 않게
            print(f"[YAMNet 추론 실패] {e}")
            self.ready = False
            return None


class CryDetector:
    """int16 모노 샘플을 밀어 넣으면 창마다 울음 여부를 판정합니다."""

    def __init__(self, sr: int = 48000, model: str = None, **kw):
        self.sr = int(sr)
        self.win = 1 << int(math.ceil(math.log2(max(256, self.sr * WIN_SEC))))
        self.hop, self.nfft = self.win // 2, self.win * 2
        self.hop_sec = self.hop / self.sr
        self._hann = np.hanning(self.win).astype(np.float64)
        # 창 함수 자체의 자기상관. 이걸로 나눠 테이퍼 영향을 지웁니다.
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
        # mediapipe 는 자체 변환이 있어 리샘플러가 필요 없습니다.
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
        self._cand_run = 0.0
        self._last = {"score": 0.0, "is_cry": False, "f0": 0.0,
                      "candidate": False, "cand_why": "",
                      "band_ratio": 0.0, "periodicity": 0.0,
                      "reason": "버퍼 채우는 중"}

    def push(self, mono: np.ndarray) -> dict:
        """임의 길이의 int16 묶음. 내부 버퍼가 찰 때마다 판정합니다."""
        for r in self.push_windows(mono):
            self._last = r
        return self._last

    def push_windows(self, mono):
        """창마다의 판정을 전부 돌려줍니다 (CLI 용). push 는 마지막 것만 씁니다."""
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
            # mediapipe 가 안에서 16kHz 로 바꿔 줍니다. 44.1kHz 같은 비정수배도 됩니다.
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
                # 한 조각만 보면 울음이 튀는 순간을 놓칩니다 — 최근 몇 개의 최댓값.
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

    # 창 하나 판정 — FFT 1회 + 자기상관(역FFT) 1회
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
        # 후보는 게이트로 깎이기 전 점수(rule_raw)를 봅니다. 임계값은 위 상수.
        rule_raw = float(min(1.0, max(0.0, (W_BAND * _ramp(band_ratio, BAND_R0, BAND_R1)
                          + W_F0 * _f0_score(f0) + W_PER * _ramp(per, PER_R0, PER_R1)))))
        cand_why = ""
        if rms >= CAND_MIN_RMS:
            if self.use_yam and (self._yam_score or 0.0) >= CAND_YAM:
                cand_why = f"YAMNet {self._yam_score:.2f}"
            elif rule_raw >= CAND_RULE:
                cand_why = f"규칙 점수 {rule_raw:.2f}"
            elif band_ratio >= CAND_BAND:
                cand_why = f"울음 대역 에너지 {band_ratio:.2f}"
        self._cand_run = self._cand_run + self.hop_sec if cand_why else 0.0
        candidate = self._cand_run >= CAND_MIN_SEC
        if self.use_yam:
            # 아직 한 조각도 못 들었으면 0. YAMNet 은 0.975초가 모여야 판정합니다.
            # 그 1초 동안 규칙 점수만으로 통과시키면 웃음이 그대로 새어 나갑니다.
            score *= (_ramp(self._yam_score, YAM_LO, YAM_HI)
                      if self._yam_score is not None else 0.0)

        if self._on:                    # 지속시간 게이트 + 히스테리시스
            self._on = score >= TH_CLOSE and not impulse
            self._run = self._run + self.hop_sec if self._on else 0.0
        elif score >= TH_OPEN and not impulse:
            self._on, self._run = True, self.hop_sec
        is_cry = self._on and self._run >= MIN_CRY_SEC
        yam_hit = (YAM_DIRECT > 0 and self.use_yam and self._yam_score is not None
                   and self._yam_score >= YAM_DIRECT and rms >= MIN_RMS)
        if yam_hit and not is_cry:
            is_cry = True
            score = max(score, _ramp(self._yam_score, YAM_LO, YAM_HI))

        if is_cry and yam_hit and self._run < MIN_CRY_SEC:
            reason = f"울음 — YAMNet {self._yam_score:.2f} 가 바로 인식"
        elif is_cry:
            reason = f"울음 — {self._run:.2f}초 이어짐"
        elif not reason:
            reason = (
                f"지속 {self._run:.2f}s / {MIN_CRY_SEC:.2f}s 필요" if self._on else
                f"대역 에너지 비 {band_ratio:.2f} 낮음" if band_ratio < BAND_R1 else
                f"점수 {score:.2f} < 임계값 {TH_OPEN:.2f}")
        return {"score": score, "is_cry": is_cry, "f0": float(f0),
                "candidate": candidate, "cand_why": cand_why if candidate else "",
                "band_ratio": band_ratio, "periodicity": float(per),
                "reason": reason}

    def _pitch(self, acn):
        """가장 '짧은' 봉우리를 고릅니다 — 옥타브 오류 방지의 핵심."""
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
        delta = 0.5 * (a - c) / d if abs(d) > 1e-12 else 0.0   # 포물선 보간
        return self.sr / (k + min(0.5, max(-0.5, delta))), min(1.0, max(0.0, b))

    def _flatness(self, f):
        """창을 8등분했을 때 한 칸 에너지 / 평균. 타격음은 한 칸에 몰립니다."""
        blk = f[:(len(f) // IMPULSE_NBLOCK) * IMPULSE_NBLOCK]
        e = (blk.reshape(IMPULSE_NBLOCK, -1) ** 2).mean(axis=1)
        return float(e.max() / (e.mean() + 1e-12))

    def _impulse(self, energy, flat):
        """한 칸에 몰렸거나, 치솟았다가 100ms 안에 꺼진 소리는 울음이 아닙니다."""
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


# ── 합성 신호 (selftest 용) ────────────────────────────────────────────────
def _env(n, sr):
    e, k = np.ones(n), min(n // 2, int(sr * 0.03))      # 앞뒤 30ms 를 매끄럽게
    if k > 1:
        e[:k], e[-k:] = np.linspace(0, 1, k), np.linspace(1, 0, k)
    return e

def synth_cry(sr, dur=1.0, f0=400.0, amp=8000.0):
    """400Hz 기본파 + 하모닉. 울음처럼 음높이를 살짝 흔듭니다."""
    t = np.arange(int(sr * dur)) / sr
    ph = 2 * np.pi * f0 * np.cumsum(1.0 + 0.03 * np.sin(2 * np.pi * 5 * t)) / sr
    s = (np.sin(ph) + 0.5 * np.sin(2 * ph)
         + 0.35 * np.sin(3 * ph) + 0.2 * np.sin(4 * ph))
    return amp * _env(len(t), sr) * s / 2.1

def synth_voice(sr, dur=1.0, f0=150.0, amp=8000.0):
    """성인 남성 목소리 흉내 — 150Hz 에 1/k 로 떨어지는 하모닉."""
    ph = 2 * np.pi * f0 * np.arange(int(sr * dur)) / sr
    s = sum(np.sin(k * ph) / k for k in range(1, 11))
    return amp * _env(len(ph), sr) * s / 1.6

def synth_noise(sr, dur=1.0, amp=4000.0):
    return amp * np.random.default_rng(0).standard_normal(int(sr * dur))

def synth_clicks(sr, dur=1.0, amp=20000.0):
    """문 닫힘·물건 떨어짐 — 2ms 짜리 타격 세 번."""
    rng, x, n = np.random.default_rng(1), np.zeros(int(sr * dur)), int(0.002 * sr)
    for at in (0.15, 0.45, 0.75):
        i = int(at * sr)
        if i + n > len(x):          # 짧은 버퍼에는 들어가는 것만
            break
        x[i:i + n] = amp * rng.standard_normal(n) * np.exp(-np.arange(n) / (n / 3))
    return x

def mix_snr(sig, noise, snr_db):
    rs, rn = np.sqrt(np.mean(sig ** 2)), np.sqrt(np.mean(noise ** 2)) + 1e-9
    return sig + noise * (rs / rn) / (10 ** (snr_db / 20.0))


# ── CLI ───────────────────────────────────────────────────────────────────
def run_detector(det, x):
    """신호 전체를 흘려 넣고 창별 결과 목록을 돌려줍니다."""
    det.reset()
    res, step = [], det.hop * 4
    for i in range(0, len(x), step):
        res.extend(det.push_windows(np.round(x[i:i + step]).astype(np.int16)))
    return res

def bar(v, width=20):
    n = min(width, int(round(width * v)))
    return "█" * n + "·" * (width - n)

def selftest(sr=48000, model=None):
    det = CryDetector(sr=sr, model=model)
    print(f"창 {det.win} 샘플 ({det.win / sr * 1000:.0f}ms), 홉 "
          f"{det.hop_sec * 1000:.0f}ms, 임계값 {TH_OPEN}/{TH_CLOSE}, "
          f"지속 {MIN_CRY_SEC}s")
    if not det.use_yam:
        print(MODEL_HINT)
    cry = synth_cry(sr)
    cases = [("400Hz 울음 흉내 1초", cry, True),
             ("백색잡음", synth_noise(sr), False),
             ("150Hz 성인 목소리", synth_voice(sr), False),
             ("짧은 클릭 3회", synth_clicks(sr), False)]
    cases += [(f"울음 + 잡음 SNR {d:+d}dB", mix_snr(cry, synth_noise(sr), d), True)
              for d in (10, 5, 0)]

    print("\n입력                        최고점수  판정   F0     대역비 주기성  기대")
    ok = True
    for name, x, want in cases:
        res = run_detector(det, x)
        best = max(res, key=lambda r: r["score"])
        hit = any(r["is_cry"] for r in res)
        ok = ok and hit == want
        print(f"  {name:<24}  {best['score']:.2f} {bar(best['score'], 8)} "
              f"{'울음' if hit else '아님':<4} {best['f0']:>6.0f} "
              f"{best['band_ratio']:>6.2f} {best['periodicity']:>6.2f}   "
              f"{'검출' if want else '무시':<4} {'○' if hit == want else '×'}")
        if not hit:
            print(f"      └ {best['reason']}")

    limit = None        # 잡음에 어디까지 버티는지
    for d in (20, 15, 10, 5, 0, -3, -5, -8, -10):
        if any(r["is_cry"] for r in
               run_detector(det, mix_snr(cry, synth_noise(sr), d))):
            limit = d
    print(f"\n잡음 내성: SNR {limit:+d}dB 까지 검출" if limit is not None
          else "\n잡음 내성: 측정 실패")
    print("전체 결과: " + ("통과" if ok else "실패 — × 표시를 보세요"))
    return ok

def _spans(res, hop_sec):
    """is_cry 가 켜진 구간을 (시작, 끝) 목록으로 묶습니다."""
    out, st = [], None
    for i, r in enumerate(res):
        if r["is_cry"] and st is None:
            st = max(0.0, i * hop_sec - MIN_CRY_SEC)
        elif not r["is_cry"] and st is not None:
            out.append((st, i * hop_sec))
            st = None
    return out + ([(st, len(res) * hop_sec)] if st is not None else [])

def analyze_wav(path, model=None, plot=False):
    with wave.open(path, "rb") as w:
        ch, sw, sr = w.getnchannels(), w.getsampwidth(), w.getframerate()
        if sw != 2:
            print(f"[중단] 16bit PCM 만 지원합니다 (이 파일은 {sw * 8}bit)")
            return
        raw = w.readframes(w.getnframes())
    x = np.frombuffer(raw, dtype="<i2")[::ch]       # 다채널이면 첫 채널만
    print(f"{os.path.basename(path)} — {sr}Hz, {ch}채널, "
          f"{len(x) / sr:.2f}초 (첫 채널만 씁니다)")
    det = CryDetector(sr=sr, model=model)
    if not det.use_yam:
        print(MODEL_HINT)
    res = run_detector(det, x.astype(np.float32))
    if not res:
        print("[중단] 창 하나를 채울 만큼 길지 않습니다")
        return

    stride, prev = max(1, len(res) // 60), False
    print("\n  시각     점수                  F0     대역비 주기성  비고")
    for i, r in enumerate(res):
        flip, prev = r["is_cry"] != prev, r["is_cry"]   # 바뀐 창은 항상 보여줍니다
        if i % stride and not flip:
            continue
        print(f" {i * det.hop_sec:6.2f}s  {bar(r['score'])} {r['score']:.2f} "
              f"{r['f0']:>6.0f} {r['band_ratio']:>6.2f} {r['periodicity']:>6.2f}  "
              f"{'◀ 울음' if r['is_cry'] else r['reason']}")

    spans = _spans(res, det.hop_sec)
    print()
    for a, b in spans:
        print(f"  ▶ 울음 {a:.2f}s ~ {b:.2f}s  ({b - a:.2f}초)")
    if not spans:
        print("  ▶ 울음 없음")
    if plot:
        _plot(path, res, spans, det.hop_sec)

def _plot(path, res, spans, hop_sec):
    """matplotlib 이 없으면 그래프만 건너뜁니다. 라벨은 한글 폰트 문제로 영문."""
    try:
        import matplotlib.pyplot as plt
    except ImportError:
        print("\n[그래프 생략] pip install matplotlib 후 다시 쓰세요")
        return
    plt.figure(figsize=(11, 4))
    plt.plot(np.arange(len(res)) * hop_sec, [r["score"] for r in res],
             lw=1, label="score")
    for y, ls in ((TH_OPEN, "--"), (TH_CLOSE, ":")):
        plt.axhline(y, ls=ls, lw=0.8, label=f"th {y}")
    for a, b in spans:
        plt.axvspan(a, b, alpha=0.25, color="tab:red")
    plt.gca().set(xlabel="time (s)", ylabel="cry score", ylim=(0, 1),
                  title=os.path.basename(path))
    plt.legend(loc="upper right", fontsize=8)
    plt.tight_layout()
    plt.show()

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wav", metavar="FILE", help="분석할 WAV (16bit PCM)")
    ap.add_argument("--plot", action="store_true", help="점수 그래프 (선택)")
    ap.add_argument("--selftest", action="store_true", help="합성 신호로 확인")
    ap.add_argument("--sr", type=int, default=48000, help="selftest 샘플레이트")
    ap.add_argument("--model", metavar="PATH", help="YAMNet 모델 경로")
    args = ap.parse_args()
    if args.selftest:
        sys.exit(0 if selftest(args.sr, args.model) else 1)
    elif args.wav:
        analyze_wav(args.wav, args.model, args.plot)
    else:
        print(__doc__.strip())


if __name__ == "__main__":
    main()
