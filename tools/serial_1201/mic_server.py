"""
mic_server.py — 마이크 어레이 녹화·분석 서버

브라우저에서 버튼 하나로 녹화하고, 저장된 파일을 직접 들어보고,
방향 계산 결과를 그림으로 봅니다.

    pip install fastapi uvicorn pyserial numpy
    python tools/mic_server.py                 → http://127.0.0.1:8100

녹화하는 동안만 시리얼 포트를 잡습니다. 다른 도구와 같이 쓰지 마세요.
"""

import json
import math
import os
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np
import serial
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel
from serial.tools import list_ports

HERE = Path(__file__).resolve().parent
DATA = HERE.parent / "data"
DATA.mkdir(exist_ok=True)

BAND = (300.0, 1500.0)
SPEED = 343.0
MIC = ["① 앞왼", "② 앞오", "③ 뒤왼", "④ 뒤오"]

PORT_HINT = os.environ.get("MIC_PORT")
BAUD = int(os.environ.get("MIC_BAUD", "921600"))
SPACING = float(os.environ.get("MIC_SPACING", "0.15"))

lock = threading.Lock()
state = {"busy": False, "msg": "대기 중"}


# ── 시리얼 ────────────────────────────────────────────
def find_port():
    if PORT_HINT:
        return PORT_HINT
    c = list(list_ports.comports())
    for p in c:
        if "CP210" in f"{p.description}" or "Silicon Labs" in f"{p.manufacturer}":
            return p.device
    return c[0].device if len(c) == 1 else None


def capture(seconds: float):
    port = find_port()
    if not port:
        raise RuntimeError("시리얼 포트를 못 찾았습니다. USB 연결을 확인하세요.")

    rows = []
    with serial.Serial(port, BAUD, timeout=1) as ser:
        time.sleep(0.3)
        ser.reset_input_buffer()
        ser.write(b"d"); ser.flush()
        state["msg"] = f"{seconds:.0f}초 녹화 중…"
        t0 = time.time()
        while time.time() - t0 < seconds:
            raw = ser.readline()
            if not raw:
                continue
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("D,"):
                continue
            p = line.split(",")
            if len(p) < 10:
                continue
            try:
                rows.append({"t": round(time.time() - t0, 3), "valid": int(p[1]),
                             "tx": float(p[2]), "ty": float(p[3]),
                             "deg": float(p[4]), "q": float(p[5]),
                             "r": [float(v) for v in p[6:10]]})
            except ValueError:
                pass
        ser.write(b"d"); ser.flush()
        time.sleep(0.3)

        state["msg"] = "원본 오디오 받는 중…"
        ser.reset_input_buffer()
        ser.write(b"g"); ser.flush()
        meta, deadline = None, time.time() + 10
        while time.time() < deadline:
            line = ser.readline().decode("utf-8", "replace").strip()
            if line.startswith("<<KSWV"):
                meta = {k: int(v) for k, v in
                        (t.split("=", 1) for t in line.split()[1:] if "=" in t)}
                break
        pcm = None
        if meta:
            total = meta["frames"] * meta["ch"] * 2
            buf = bytearray()
            end = time.time() + 20
            while len(buf) < total and time.time() < end:
                buf += ser.read(total - len(buf))
            if len(buf) == total:
                pcm = (bytes(buf), meta)
    return rows, pcm


# ── 분석 ──────────────────────────────────────────────
def gcc(x, y, fs, max_lag):
    n = 1 << int(math.ceil(math.log2(2 * len(x))))
    X, Y = np.fft.rfft(x, n), np.fft.rfft(y, n)
    f = np.fft.rfftfreq(n, 1.0 / fs)
    R = np.conj(X) * Y
    R /= np.abs(R) + 1e-12
    R[(f < BAND[0]) | (f > BAND[1])] = 0
    cc = np.fft.irfft(R, n)
    cc = np.concatenate((cc[-max_lag:], cc[: max_lag + 1]))
    k = int(np.argmax(cc))
    frac = 0.0
    if 0 < k < len(cc) - 1:
        y0, y1, y2 = cc[k - 1], cc[k], cc[k + 1]
        den = y0 - 2 * y1 + y2
        if abs(den) > 1e-12:
            frac = float(np.clip(0.5 * (y0 - y2) / den, -1, 1))
    psr = float((cc[k] - cc.mean()) / (cc.std() + 1e-12))
    return (k - max_lag) + frac, psr


def analyse_wav(path, spacing):
    with wave.open(str(path), "rb") as w:
        ch, fr, n = w.getnchannels(), w.getframerate(), w.getnframes()
        a = np.frombuffer(w.readframes(n), dtype="<i2").reshape(n, ch).T.astype(float)
    a -= a.mean(axis=1, keepdims=True)
    full = spacing / SPEED * fr
    max_lag = int(full * 1.6) + 4

    win, hop = 4096, 2048
    frames = []
    for s in range(0, max(1, n - win + 1), hop):
        sl = slice(s, s + win)
        seg = a[:, sl]
        if seg.shape[1] < win:
            break
        t12, p12 = gcc(seg[0], seg[1], fr, max_lag)
        t34, p34 = gcc(seg[2], seg[3], fr, max_lag)
        t31, p31 = gcc(seg[2], seg[0], fr, max_lag)
        t42, p42 = gcc(seg[3], seg[1], fr, max_lag)
        tx, ty = 0.5 * (t12 + t34), 0.5 * (t31 + t42)
        sx = float(np.clip(-tx / full, -1, 1))
        sy = float(np.clip(-ty / full, -1, 1))
        psr = (p12 + p34 + p31 + p42) / 4.0
        frames.append({"t": round(s / fr, 3),
                       "deg": round(math.degrees(math.atan2(sx, sy)), 1),
                       "psr": round(psr, 2),
                       "q": round(min(1.0, max(0.0, psr / 12.0)), 3),
                       "tx": round(tx, 2), "ty": round(ty, 2),
                       "rms": [round(float(np.sqrt((seg[c] ** 2).mean())), 1) for c in range(4)]})

    # 스펙트럼 (로그 간격으로 솎아서)
    wnd = np.hanning(n)
    F = np.fft.rfftfreq(n, 1.0 / fr)
    edges = np.logspace(math.log10(40), math.log10(8000), 121)
    spec = []
    for c in range(ch):
        S = np.abs(np.fft.rfft((a[c]) * wnd)) / (n / 2)
        pts = []
        for i in range(len(edges) - 1):
            m = (F >= edges[i]) & (F < edges[i + 1])
            v = float(np.sqrt((S[m] ** 2).sum())) if m.any() else 0.0
            pts.append(round(20 * math.log10(v / 32768.0 + 1e-9), 1))
        spec.append(pts)
    bands = {}
    for lo, hi in ((20, 100), (100, 300), (300, 700), (700, 1500), (1500, 3000), (3000, 8000)):
        m = (F >= lo) & (F < hi)
        S = np.abs(np.fft.rfft(a[0] * wnd)) / (n / 2)
        bands[f"{lo}-{hi}"] = round(20 * math.log10(float(np.sqrt((S[m] ** 2).sum())) / 32768 + 1e-9), 1)

    return {"ch": ch, "rate": fr, "ms": round(n / fr * 1000),
            "frames": frames, "spec": spec,
            "specFreq": [round(float(x)) for x in (edges[:-1] + edges[1:]) / 2],
            "bands": bands,
            "maxLagSamples": round(full, 1)}


def summarise(wav_frames):
    good = [f for f in wav_frames if f["q"] >= 0.5]
    if not good:
        return {"deg": None, "sd": None, "good": 0, "total": len(wav_frames),
                "psr": round(sum(f["psr"] for f in wav_frames) / max(1, len(wav_frames)), 2)}
    sx = sum(f["q"] * math.sin(math.radians(f["deg"])) for f in good)
    sy = sum(f["q"] * math.cos(math.radians(f["deg"])) for f in good)
    wsum = sum(f["q"] for f in good)
    Rbar = math.hypot(sx, sy) / wsum
    return {"deg": round(math.degrees(math.atan2(sx, sy)), 1),
            "sd": round(math.degrees(math.sqrt(max(0.0, -2 * math.log(max(1e-9, Rbar))))), 1),
            "good": len(good), "total": len(wav_frames),
            "psr": round(sum(f["psr"] for f in wav_frames) / max(1, len(wav_frames)), 2)}


# ── API ──────────────────────────────────────────────
app = FastAPI(title="마이크 어레이 녹화 서버")


class RecReq(BaseModel):
    seconds: float = 10.0
    note: str = ""


@app.get("/api/status")
def api_status():
    return {"busy": state["busy"], "msg": state["msg"], "port": find_port()}


@app.get("/api/sessions")
def api_sessions():
    out = []
    for p in sorted(DATA.glob("rec_*.json"), reverse=True):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            out.append({"id": d["id"], "when": d["when"], "note": d.get("note", ""),
                        "seconds": d["seconds"], "summary": d["summary"]})
        except Exception:
            pass
    return out


@app.get("/api/session/{sid}")
def api_session(sid: str):
    p = DATA / f"{sid}.json"
    if not p.exists():
        raise HTTPException(404, "없는 세션입니다")
    return json.loads(p.read_text(encoding="utf-8"))


@app.get("/wav/{sid}")
def api_wav(sid: str):
    p = DATA / f"{sid}.wav"
    if not p.exists():
        raise HTTPException(404, "오디오가 없습니다")
    return FileResponse(p, media_type="audio/wav", filename=f"{sid}.wav")


@app.post("/api/record")
def api_record(req: RecReq):
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "이미 녹화 중입니다")
    state["busy"] = True
    try:
        rows, pcm = capture(max(2.0, min(60.0, req.seconds)))
        sid = time.strftime("rec_%m%d_%H%M%S")
        wav_path = None
        if pcm:
            raw, meta = pcm
            wav_path = DATA / f"{sid}.wav"
            with wave.open(str(wav_path), "wb") as w:
                w.setnchannels(meta["ch"]); w.setsampwidth(2); w.setframerate(meta["rate"])
                w.writeframes(raw)

        state["msg"] = "분석 중…"
        wav = analyse_wav(wav_path, SPACING) if wav_path else None
        summary = summarise(wav["frames"]) if wav else {"deg": None, "sd": None,
                                                        "good": 0, "total": 0, "psr": 0}
        live_lv = [round(sum(r["r"][i] for r in rows) / max(1, len(rows))) for i in range(4)] \
            if rows else [0, 0, 0, 0]

        doc = {"id": sid, "when": time.strftime("%Y-%m-%d %H:%M:%S"),
               "seconds": req.seconds, "note": req.note,
               "spacing_cm": SPACING * 100,
               "live": [{"t": r["t"], "deg": r["deg"], "q": r["q"], "valid": r["valid"]}
                        for r in rows],
               "liveLevels": live_lv, "wav": wav, "summary": summary,
               "hasAudio": wav_path is not None}
        (DATA / f"{sid}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        state["msg"] = "완료"
        return doc
    except Exception as e:
        state["msg"] = f"실패: {e}"
        raise HTTPException(500, str(e))
    finally:
        state["busy"] = False
        lock.release()


@app.get("/", response_class=HTMLResponse)
def index():
    return (HERE / "mic_server.html").read_text(encoding="utf-8")


if __name__ == "__main__":
    print("\n  http://127.0.0.1:8100   브라우저에서 여세요\n")
    uvicorn.run(app, host="127.0.0.1", port=8100, log_level="warning")
