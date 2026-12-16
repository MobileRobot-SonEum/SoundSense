import time

MIN_SHIFT = 10
MAX_SHIFT = 16
START_SHIFT = 13
AG_MIN = MIN_SHIFT
AG_MAX = MAX_SHIFT
AG_START = START_SHIFT
AG_CLIP = 31800
AG_CLIP_WIN = 2.0
AG_CLIP_HITS = 3
AG_BAND_LO = 0.25
AG_BAND_HI = 0.75
AG_FLOOR = 0.02
AG_LOW_SEC = 30.0
AG_HOLD_UP = 3.0
AG_HOLD_DOWN = 15.0
AG_BUDGET = 3
AG_BUDGET_SEC = 60.0
AG_BUSY_HOLD = 2.0
AG_CONFIRM_SEC = 5.0


class AutoGain:

    def __init__(self, send, lo=AG_MIN, hi=AG_MAX, start=AG_START):
        self.send = send
        self.lo, self.hi = lo, hi
        self.start = min(max(start, lo), hi)
        self.on = False
        self.shift = None
        self.clips = []
        self.loud_t = 0.0
        self.sig_t = 0.0
        self.busy_t = 0.0
        self.changed = []
        self.hold = 0.0
        self.zone = "off"
        self.why = ""
        self.log = []
        self._seen = 0
        self._seen_t = 0.0
        self.pending = None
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
        if budget:
            self.changed.append(now)
            del self.changed[:-16]
        self.log.insert(0, (now, n, why))
        del self.log[8:]
        print(f"\n[증폭 자동] GAIN_SHIFT {n} ({why})")

    def _judge(self, now):
        if not self.on:
            return "off", "꺼짐"
        if self.shift is None:
            return "band", "노드 값을 아직 모름"

        recent = len([t for t in self.clips if now - t <= AG_CLIP_WIN])
        if recent >= AG_CLIP_HITS:
            if self.shift >= self.hi:
                return "band", f"깨지는데 더 줄일 수 없음 (상한 {self.hi})"
            return "down", f"{AG_CLIP_WIN:.0f}초에 깨짐 {recent}번"

        if now - self.busy_t < AG_BUSY_HOLD:
            return "busy", "울음 분석 중 — 유지"

        if now - self.sig_t > AG_LOW_SEC:
            return "silent", f"소리 없음 (피크 {AG_FLOOR * 100:.0f}% 미만) — 유지"

        if now - self.loud_t <= AG_LOW_SEC:
            return "band", (f"목표대 {AG_BAND_LO * 100:.0f}~"
                            f"{AG_BAND_HI * 100:.0f}% — 유지")

        if self.shift <= self.lo:
            return "band", f"작은데 더 키울 수 없음 (하한 {self.lo})"
        return "up", (f"{AG_LOW_SEC:.0f}초 동안 소리는 있는데 "
                      f"{AG_BAND_LO * 100:.0f}% 미만")

    def feed(self, peak, now=None, busy=False):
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

        spent = len([t for t in self.changed if now - t <= AG_BUDGET_SEC])
        if spent >= AG_BUDGET:
            self.why = (f"{why} — 그런데 {AG_BUDGET_SEC:.0f}초에 "
                        f"{AG_BUDGET}번을 다 써서 유지")
            self.hold = now + AG_HOLD_DOWN
            return

        if self.zone == "down":
            self._set(self.shift + 1, why, now)

            self.clips.clear()
            self.loud_t = self.sig_t = now
            self.hold = now + AG_HOLD_UP
        else:
            self._set(self.shift - 1, why, now)
            self.loud_t = self.sig_t = now
            self.hold = now + AG_HOLD_DOWN

    def observe(self, node_shift, now=None):
        now = now or time.time()
        if not (self.lo - 2 <= node_shift <= self.hi) or node_shift == 0:
            return
        if node_shift != self._seen:
            self._seen, self._seen_t = node_shift, now
            return

        if self.pending is not None:
            if node_shift == self.pending:
                self.pending = None
            elif now - self.pending_t < AG_CONFIRM_SEC:
                return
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
