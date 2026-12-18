"""SoundSense — 울음 정보를 밖으로 내보내는 통로.

이 모듈은 **센서의 입** 입니다. 로봇을 돌리지 않고, 무엇을 할지 정하지 않고,
먼저 연락하지 않습니다. 묻는 쪽이 붙으면 그 연결로 흘려보낼 뿐입니다.

두 가지를 합니다.

    snapshot(web)   내부 상태를 명세(kinder.cry.v2) 모양으로 바꿉니다
    start(port, web)  WebSocket 서버를 띄웁니다. 돌려주는 함수로 알립니다

대시보드(doa_web.py, 8080)는 그대로 둡니다. 거기 쓰는 ThreadingHTTPServer 가
WebSocket 을 못 해서 포트를 따로 씁니다(기본 8081).

보내는 시점
    울음 확정      바로 한 번            phase=final
    울고 있는 동안  바뀔 때              phase=track   (아직 미구현)
    울음 끊김      한 번                phase=end
    조용할 때      안 보냄 (핑만 오감)

docs/소리_API_명세.md 가 이 모듈의 명세입니다. 필드를 고치면 거기도 고치세요.
"""

from __future__ import annotations

import json
import threading
import time

SCHEMA = "kinder.cry.v2"
SERVER = "SoundSense"
# 울음이라고 본 뒤 이만큼은 crying 을 true 로 둡니다. 창 하나의 is_cry 는
# 몇십 ms 만 서 있어서, 주기적으로 물어보는 쪽이 통째로 놓칩니다.
# 판별을 멈추는 게 아니라 **내보내는 값만** 붙잡는 것입니다.
#
# 3초에서 10초로 바꿨습니다(사용자 결정). 아기가 흐느끼다 쉬는 것을 다른
# 울음으로 보지 않으려는 것입니다. 대신 **울음이 그친 것을 그만큼 늦게**
# 압니다 — end 가 마지막 판정에서 10초 뒤에 나갑니다.
CRY_HOLD_SEC = 10.0
CLIP_HOLD_SEC = 10.0    # 소리가 깨진 뒤 이만큼만 clipped 로 알립니다
CAND_HOLD_SEC = 3.0      # 후보 한 번 보이면 이만큼 true 로 둡니다
DEFAULT_PORT = 8081
PING_SEC = 15.0

# 품질 경고 기준 — 명세 7장과 같은 값이어야 합니다
CONF_LOW = 0.40
WIDTH_WIDE = 120.0
LOST_MAX = 0.25


# ────────────────────────── 스냅샷 ──────────────────────────

def _side(deg):
    if deg is None:
        return None
    if abs(deg) < 25:
        return "앞"
    if abs(deg) > 155:
        return "뒤"
    return "오른쪽" if deg > 0 else "왼쪽"


def _warn(ev, web):
    """받는 쪽이 기계로 읽을 수 있는 경고. 지금은 터미널에만 찍혀서 안 보입니다."""
    out = []
    conf = ev.get("conf")
    if conf is not None and conf < CONF_LOW:
        out.append("low_conf")
    w = ev.get("width_deg")
    if w is not None and w > WIDTH_WIDE:
        out.append("wide_peak")
    if not web.get("calib_ok"):
        out.append("no_calib")
    # 예전에는 한 번이라도 깨진 적이 있으면 영원히 clipped 였습니다. 최근 것만 봅니다.
    clip_t = web.get("clip") or 0.0
    if clip_t and time.time() - clip_t < CLIP_HOLD_SEC:
        out.append("clipped")
    pkt = web.get("pkt") or 0
    lost = web.get("lost") or 0
    if pkt + lost > 0 and lost / (pkt + lost) > LOST_MAX:
        out.append("packet_loss")
    # 배선 이상은 둘 다 같은 뜻입니다 — 받는 쪽에 둘로 나눠 줄 이유가 없습니다
    if web.get("bad_pol") or ev.get("impossible"):
        out.append("hardware")
    return out


def snapshot(web, now=None, phase=None):
    """내부 상태 → 명세 모양. 이 함수 하나만 명세를 알면 됩니다."""
    now = now or time.time()
    live = web.get("live") or {}
    ev = web.get("event")
    # 울고 있나 — 마지막으로 울음이라고 본 시각에서 CRY_HOLD_SEC 안인지.
    # 창 하나의 is_cry 를 그대로 쓰면 몇십 ms 만 true 라서 주기적으로 물어보는
    # 쪽이 통째로 놓칩니다. 판별 자체는 계속 돕니다 — 내보내는 값만 붙잡습니다.
    cry_last = web.get("cry_last") or 0.0
    crying = bool(cry_last and (now - cry_last) < CRY_HOLD_SEC)
    # 방향을 모으는 중(울음 시작 ~ SETTLE 초)에는 각도가 없으니 아직 울음 확정으로 내보내지 않습니다.
    cry_pending = bool(web.get("ep_pending"))
    if cry_pending:
        crying = False
    # 울음 후보 — 느슨한 판정이라 오탐이 있습니다. crying 이 놓칠 때를 위한 보조 신호.
    cand_last = web.get("cand_last") or 0.0
    cry_candidate = bool(cand_last and (now - cand_last) < CAND_HOLD_SEC)

    cry = None
    if ev:
        started = ev.get("started") or now
        updated = ev.get("updated") or started
        cry = {
            "event_id": ev.get("event_id"),
            "phase": phase or ev.get("phase") or "final",
            "started": round(float(started), 3),
            "updated": round(float(updated), 3),
            "duration": round(float(updated) - float(started), 2),

            "score": ev.get("score"),
            "yamnet": ev.get("yamnet"),

            "theta": ev.get("theta"),
            "side": _side(ev.get("theta")),
            "conf": ev.get("conf"),
            "width_deg": ev.get("width_deg"),

            # 거리는 눈금(doa_dist.json)이 없으면 추측하지 않습니다.
            # 그럴듯한 값을 내보내면 받는 쪽이 그걸 믿습니다.
            "dist": ev.get("dist") or "unknown",
            "dist_conf": ev.get("dist_conf") or 0.0,
            "spl_est": ev.get("spl_est"),
            "sharpness": ev.get("sharpness"),

            "warn": _warn(ev, web),
        }

    last_rx = web.get("last_rx") or 0.0
    age = (now - last_rx) if last_rx else None
    calib = bool(web.get("calib_ok"))
    peak = round(100.0 * (web.get("peak") or 0.0) / 32768.0, 2)

    return {
        "schema": SCHEMA,
        "server": "SoundSense",
        "now": round(now, 3),
        "crying": crying,
        "cry_pending": cry_pending,
        "cry_candidate": cry_candidate,
        "cry_candidate_why": web.get("cand_why") if cry_candidate else None,
        "cry": cry,
        "sensor": {
            # ok 는 **소리가 들어오고 있나** 만 봅니다. 보정을 여기 묶었더니
            # 보정 전에는 울음 감지까지 못 쓰게 돼서 떼어 냈습니다.
            # 울음 판별은 마이크 하나로 하는 일이라 보정과 아무 상관이 없습니다.
            # 보정이 거는 것은 방향뿐이고, 그건 calibrated 와 warn 이 말합니다.
            "ok": bool(age is not None and age < 2.0),
            "last_audio_sec": round(age, 2) if age is not None else None,
            "calibrated": calib,
            "peak_pct": peak,
            # 모델이 안 올라왔으면 울음 판별이 규칙만으로 돕니다. 그 상태는
            # 겉보기에 멀쩡해서, 내보내지 않으면 받는 쪽도 배포 확인도
            # 못 잡습니다. "mediapipe", "tflite", 또는 null.
            "model": web.get("model"),
            # temi 자체 소음을 배워서 빼고 있나. 꺼져 있으면 null.
            "noise_ready": (web.get("noise") or {}).get("ready"),
            "model_err": web.get("model_err"),
        },
    }


# ────────────────────────── WebSocket ──────────────────────────

_clients = set()
_loop = None
_lock = threading.Lock()


def _dump(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def start(port, web, path="/ws/cry"):
    """WebSocket 서버를 데몬 스레드로 띄우고, 알림 함수를 돌려줍니다.

    돌려받은 함수는 아무 스레드에서나 불러도 됩니다 (UDP 수신 루프에서 부릅니다).
    서버를 못 띄우면 아무것도 안 하는 함수를 돌려줍니다 — 측정은 계속돼야 하니까요.
    """
    global _loop
    try:
        import asyncio

        from websockets.asyncio.server import serve
    except Exception as e:
        print(f"[SoundSense] WebSocket 을 못 띄웠습니다 ({e})")
        return lambda *_a, **_k: None

    ready = threading.Event()

    async def handler(ws):
        req = getattr(ws, "request", None)
        got = getattr(req, "path", path) or path
        if got.rstrip("/") not in ("", path.rstrip("/")):
            await ws.close(1008, f"경로가 다릅니다. {path} 로 붙으세요")
            return
        with _lock:
            _clients.add(ws)
        peer = getattr(ws, "remote_address", ("?",))[0]
        print(f"\n[SoundSense] 붙었습니다  {peer}  (지금 {len(_clients)}대)")
        try:
            # 붙자마자 현재 상태를 한 번 줍니다. 안 그러면 다음 울음까지
            # 받는 쪽이 아무것도 모르는 채로 기다립니다.
            await ws.send(_dump(snapshot(web)))
            # 받는 건 없습니다. 끊길 때까지 열어 두기만 합니다.
            async for _ in ws:
                pass
        except Exception:
            pass
        finally:
            with _lock:
                _clients.discard(ws)
            print(f"\n[SoundSense] 끊겼습니다  {peer}  (남은 {len(_clients)}대)")

    def run():
        global _loop
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        _loop = loop

        async def main():
            async with serve(handler, "0.0.0.0", port,
                             ping_interval=PING_SEC, ping_timeout=PING_SEC * 2):
                ready.set()
                await asyncio.Future()

        try:
            loop.run_until_complete(main())
        except Exception as e:
            print(f"[SoundSense] WebSocket 이 멈췄습니다 ({e})")
            ready.set()

    threading.Thread(target=run, daemon=True, name="soundsense-ws").start()
    if not ready.wait(5.0):
        print("[SoundSense] WebSocket 이 5초 안에 안 떴습니다 — 계속합니다")
        return lambda *_a, **_k: None
    print(f"[SoundSense] ws://0.0.0.0:{port}{path}")

    def publish(obj):
        """붙어 있는 모두에게 보냅니다. 아무도 없으면 아무 일도 안 합니다."""
        if _loop is None:
            return
        with _lock:
            targets = list(_clients)
        if not targets:
            return
        msg = _dump(obj)

        async def go():
            for ws in targets:
                try:
                    await ws.send(msg)
                except Exception:
                    with _lock:
                        _clients.discard(ws)

        try:
            import asyncio
            asyncio.run_coroutine_threadsafe(go(), _loop)
        except Exception:
            pass                      # 보내기 실패로 측정이 멈추면 안 됩니다

    return publish


def client_count():
    with _lock:
        return len(_clients)
