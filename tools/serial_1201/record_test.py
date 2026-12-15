"""
record_test.py — 테스트 소리를 녹화하고 결과를 HTML 그림으로 냅니다.

  1) ESP32 데이터 모드로 N초 동안 방위각·신뢰도·레벨을 모읍니다
  2) 원본 오디오 0.25초를 WAV 로 받습니다
  3) 신뢰도를 색으로 칠한 리포트 HTML 을 만듭니다

    python record_test.py --seconds 25
"""

import argparse
import csv
import math
import os
import struct
import sys
import time
import wave

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    sys.exit("pyserial 이 없습니다.   pip install pyserial")

try:
    import numpy as np
    HAVE_NUMPY = True
except ImportError:
    HAVE_NUMPY = False

MIC = ["① 앞왼", "② 앞오", "③ 뒤왼", "④ 뒤오"]
BAND = (300.0, 1500.0)


# ── 색 ────────────────────────────────────────────────
STOPS = [(0.00, (120, 130, 150)), (0.30, (40, 120, 200)),
         (0.55, (20, 180, 160)), (0.75, (240, 180, 40)),
         (1.00, (220, 50, 50))]


def qcolor(q):
    q = max(0.0, min(1.0, q))
    for i in range(len(STOPS) - 1):
        a, ca = STOPS[i]
        b, cb = STOPS[i + 1]
        if a <= q <= b:
            t = 0 if b == a else (q - a) / (b - a)
            return "#%02x%02x%02x" % tuple(int(ca[j] + (cb[j] - ca[j]) * t) for j in range(3))
    return "#dc3232"


def find_port():
    c = list(list_ports.comports())
    for p in c:
        if "CP210" in f"{p.description}" or "Silicon Labs" in f"{p.manufacturer}":
            return p.device
    return c[0].device if len(c) == 1 else None


# ── 수집 ──────────────────────────────────────────────
def collect(ser, seconds):
    ser.reset_input_buffer()
    ser.write(b"d"); ser.flush()
    rows, t0 = [], time.time()
    print(f"{seconds}초 동안 모으는 중…", end="", flush=True)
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
            rows.append({
                "t": time.time() - t0,
                "valid": int(p[1]), "tx": float(p[2]), "ty": float(p[3]),
                "deg": float(p[4]), "q": float(p[5]),
                "r": [float(v) for v in p[6:10]],
            })
        except ValueError:
            pass
        if len(rows) % 25 == 0:
            print(".", end="", flush=True)
    ser.write(b"d"); ser.flush()
    time.sleep(0.3)
    print(f"  {len(rows)}개")
    return rows


def grab_wav(ser, out_dir):
    ser.reset_input_buffer()
    ser.write(b"g"); ser.flush()
    deadline = time.time() + 10
    meta = None
    while time.time() < deadline:
        line = ser.readline().decode("utf-8", "replace").strip()
        if line.startswith("<<KSWV"):
            meta = {k: int(v) for k, v in
                    (tok.split("=", 1) for tok in line.split()[1:] if "=" in tok)}
            break
    if not meta:
        print("원본 오디오는 못 받았습니다.")
        return None
    total = meta["frames"] * meta["ch"] * 2
    buf = bytearray()
    while len(buf) < total and time.time() < deadline + 15:
        buf += ser.read(total - len(buf))
    if len(buf) < total:
        print("오디오 전송이 모자랍니다.")
        return None
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, time.strftime("test_%m%d_%H%M%S.wav"))
    with wave.open(path, "wb") as w:
        w.setnchannels(meta["ch"]); w.setsampwidth(2); w.setframerate(meta["rate"])
        w.writeframes(bytes(buf))
    print(f"원본 오디오 저장  {path}")
    return path


# ── 그림 ──────────────────────────────────────────────
def polar_svg(rows, size=420):
    cx = cy = size / 2
    R = size / 2 - 52
    s = [f'<svg viewBox="0 0 {size} {size}" width="{size}" height="{size}">']
    s.append(f'<circle cx="{cx}" cy="{cy}" r="{R}" fill="#fbfbfd" stroke="#d6d8de"/>')
    for f in (0.25, 0.5, 0.75):
        s.append(f'<circle cx="{cx}" cy="{cy}" r="{R*f:.1f}" fill="none" '
                 f'stroke="#e6e8ee" stroke-dasharray="3 4"/>')
    for ang, lab in ((0, "정면 0°"), (90, "오른쪽 +90°"), (180, "뒤 ±180°"), (270, "왼쪽 -90°")):
        a = math.radians(ang)
        x2, y2 = cx + math.sin(a) * R, cy - math.cos(a) * R
        s.append(f'<line x1="{cx}" y1="{cy}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="#e0e2e8"/>')
        lx, ly = cx + math.sin(a) * (R + 26), cy - math.cos(a) * (R + 26)
        s.append(f'<text x="{lx:.0f}" y="{ly+4:.0f}" font-size="12" fill="#5f6368" '
                 f'text-anchor="middle">{lab}</text>')
    for r in rows:
        if not r["valid"]:
            continue
        a = math.radians(r["deg"])
        rad = R * max(0.06, min(1.0, r["q"]))
        x, y = cx + math.sin(a) * rad, cy - math.cos(a) * rad
        op = 0.25 + 0.65 * min(1.0, r["q"])
        s.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{3.2+3*r["q"]:.1f}" '
                 f'fill="{qcolor(r["q"])}" fill-opacity="{op:.2f}"/>')
    good = [r for r in rows if r["valid"] and r["q"] >= 0.5]
    if good:
        sx = sum(r["q"] * math.sin(math.radians(r["deg"])) for r in good)
        sy = sum(r["q"] * math.cos(math.radians(r["deg"])) for r in good)
        m = math.degrees(math.atan2(sx, sy))
        a = math.radians(m)
        s.append(f'<line x1="{cx}" y1="{cy}" x2="{cx+math.sin(a)*R:.1f}" '
                 f'y2="{cy-math.cos(a)*R:.1f}" stroke="#111" stroke-width="2.5"/>')
        s.append(f'<text x="{cx}" y="{cy-6}" font-size="15" font-weight="bold" '
                 f'text-anchor="middle" fill="#111">{m:+.0f}°</text>')
        s.append(f'<text x="{cx}" y="{cy+12}" font-size="11" text-anchor="middle" '
                 f'fill="#5f6368">신뢰 0.5 이상 가중평균</text>')
    s.append("</svg>")
    return "".join(s)


def timeline_svg(rows, w=620, h=250):
    L, T, RM, B = 46, 14, 14, 26
    pw, ph = w - L - RM, h - T - B
    tmax = max((r["t"] for r in rows), default=1) or 1
    s = [f'<svg viewBox="0 0 {w} {h}" width="{w}" height="{h}">']
    s.append(f'<rect x="{L}" y="{T}" width="{pw}" height="{ph}" fill="#fbfbfd" stroke="#d6d8de"/>')
    for d in (-180, -90, 0, 90, 180):
        y = T + ph * (180 - d) / 360
        s.append(f'<line x1="{L}" y1="{y:.1f}" x2="{L+pw}" y2="{y:.1f}" '
                 f'stroke="{"#c9ccd4" if d==0 else "#eceef3"}"/>')
        s.append(f'<text x="{L-6}" y="{y+4:.1f}" font-size="11" fill="#5f6368" '
                 f'text-anchor="end">{d:+d}°</text>')
    for r in rows:
        if not r["valid"]:
            continue
        x = L + pw * r["t"] / tmax
        y = T + ph * (180 - max(-180, min(180, r["deg"]))) / 360
        s.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{2.2+2.6*r["q"]:.1f}" '
                 f'fill="{qcolor(r["q"])}" fill-opacity="{0.3+0.6*r["q"]:.2f}"/>')
    s.append(f'<text x="{L+pw/2}" y="{h-6}" font-size="11" fill="#5f6368" '
             f'text-anchor="middle">시간 (초) — 0 에서 {tmax:.0f}</text>')
    s.append("</svg>")
    return "".join(s)


def spectrum_svg(wav_path, w=620, h=250):
    if not (HAVE_NUMPY and wav_path):
        return ""
    with wave.open(wav_path, "rb") as f:
        ch, fr, n = f.getnchannels(), f.getframerate(), f.getnframes()
        a = np.frombuffer(f.readframes(n), dtype="<i2").reshape(n, ch).T.astype(float)
    L, T, RM, B = 46, 14, 14, 30
    pw, ph = w - L - RM, h - T - B
    s = [f'<svg viewBox="0 0 {w} {h}" width="{w}" height="{h}">']
    s.append(f'<rect x="{L}" y="{T}" width="{pw}" height="{ph}" fill="#fbfbfd" stroke="#d6d8de"/>')
    f0, f1 = 40.0, 8000.0

    def fx(fq):
        return L + pw * math.log10(max(f0, fq) / f0) / math.log10(f1 / f0)

    s.append(f'<rect x="{fx(BAND[0]):.1f}" y="{T}" width="{fx(BAND[1])-fx(BAND[0]):.1f}" '
             f'height="{ph}" fill="#1a73e8" fill-opacity="0.07"/>')
    for g in (-100, -80, -60, -40, -20):
        y = T + ph * (0 - g) / 100.0
        if T <= y <= T + ph:
            s.append(f'<line x1="{L}" y1="{y:.1f}" x2="{L+pw}" y2="{y:.1f}" stroke="#eceef3"/>')
            s.append(f'<text x="{L-6}" y="{y+4:.1f}" font-size="11" fill="#5f6368" '
                     f'text-anchor="end">{g}</text>')
    for fq in (100, 300, 1000, 1500, 3000):
        s.append(f'<text x="{fx(fq):.0f}" y="{h-8}" font-size="11" fill="#5f6368" '
                 f'text-anchor="middle">{fq}</text>')
    cols = ["#1a73e8", "#e8710a", "#188038", "#9334e6"]
    win = np.hanning(len(a[0]))
    freqs = np.fft.rfftfreq(len(a[0]), 1.0 / fr)
    for c in range(min(4, ch)):
        S = np.abs(np.fft.rfft((a[c] - a[c].mean()) * win)) / (len(a[c]) / 2)
        db = 20 * np.log10(S / 32768.0 + 1e-9)
        pts = []
        for i in range(1, len(freqs)):
            if freqs[i] < f0 or freqs[i] > f1:
                continue
            y = T + ph * (0 - max(-100.0, min(0.0, db[i]))) / 100.0
            pts.append(f"{fx(freqs[i]):.1f},{y:.1f}")
        if pts:
            s.append(f'<polyline points="{" ".join(pts[::3])}" fill="none" '
                     f'stroke="{cols[c]}" stroke-width="1.2" stroke-opacity="0.85"/>')
    s.append(f'<text x="{(fx(BAND[0])+fx(BAND[1]))/2:.0f}" y="{T+14}" font-size="11" '
             f'fill="#1a73e8" text-anchor="middle">방향 계산에 쓰는 300~1500 Hz</text>')
    s.append("</svg>")
    return "".join(s)


def build_html(rows, wav_path, out_dir, spacing):
    ok = [r for r in rows if r["valid"]]
    good = [r for r in ok if r["q"] >= 0.5]
    mean_deg = sd = None
    if good:
        sx = sum(r["q"] * math.sin(math.radians(r["deg"])) for r in good)
        sy = sum(r["q"] * math.cos(math.radians(r["deg"])) for r in good)
        wsum = sum(r["q"] for r in good)
        mean_deg = math.degrees(math.atan2(sx, sy))
        Rbar = math.hypot(sx, sy) / wsum
        sd = math.degrees(math.sqrt(max(0.0, -2 * math.log(max(1e-9, Rbar)))))
    lv = [sum(r["r"][i] for r in rows) / max(1, len(rows)) for i in range(4)]

    def card(t, v, sub=""):
        return (f'<div class="card"><div class="k">{t}</div><div class="v">{v}</div>'
                f'<div class="s">{sub}</div></div>')

    legend = "".join(
        f'<span class="sw" style="background:{qcolor(q/10)}"></span>'
        f'<span class="sl">{q/10:.1f}</span>' for q in range(0, 11, 2))

    bars = "".join(
        f'<div class="mrow"><span class="mn">{MIC[i]}</span>'
        f'<span class="mb"><i style="width:{min(100, lv[i]/300):.0f}%"></i></span>'
        f'<span class="mv">{lv[i]:.0f}</span></div>' for i in range(4))

    html = f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<title>소리 방향 측정</title><style>
:root{{color-scheme:light}}
body{{font-family:'Malgun Gothic',system-ui,sans-serif;margin:0;padding:28px;
background:#f5f6f8;color:#202124}}
h1{{font-size:21px;margin:0 0 4px}} .sub{{color:#5f6368;font-size:13px;margin-bottom:20px}}
.cards{{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:20px}}
.card{{background:#fff;border:1px solid #e3e5ea;border-radius:10px;padding:13px 17px;min-width:132px}}
.k{{font-size:12px;color:#5f6368}} .v{{font-size:23px;font-weight:700;margin-top:3px}}
.s{{font-size:11px;color:#80868b;margin-top:2px}}
.grid{{display:flex;gap:16px;flex-wrap:wrap;align-items:flex-start}}
.panel{{background:#fff;border:1px solid #e3e5ea;border-radius:10px;padding:16px}}
.pt{{font-size:14px;font-weight:700;margin-bottom:10px}}
.pd{{font-size:12px;color:#5f6368;margin-top:8px;line-height:1.6}}
.sw{{display:inline-block;width:20px;height:11px;border-radius:2px;margin-left:8px;
vertical-align:middle}} .sl{{font-size:11px;color:#5f6368;margin-left:3px}}
.mrow{{display:flex;align-items:center;gap:9px;margin:6px 0;font-size:13px}}
.mn{{width:62px;color:#3c4043}} .mb{{flex:1;height:11px;background:#eceef3;border-radius:6px;
overflow:hidden;min-width:170px}} .mb i{{display:block;height:100%;background:#1a73e8}}
.mv{{width:56px;text-align:right;color:#5f6368;font-variant-numeric:tabular-nums}}
@media(prefers-color-scheme:dark){{:root:not([data-theme="light"]) body{{background:#17181b;color:#e8eaed}}
:root:not([data-theme="light"]) .card,:root:not([data-theme="light"]) .panel
{{background:#202124;border-color:#3c4043}}}}
</style></head><body>
<h1>소리 방향 측정 — 아기 울음</h1>
<div class="sub">{time.strftime('%Y-%m-%d %H:%M')} · 마이크 4개 정사각 {spacing:.0f}cm · 48kHz · 표본 {len(rows)}개</div>
<div class="cards">
{card("추정 방향", f"{mean_deg:+.0f}°" if mean_deg is not None else "—", "신뢰 0.5 이상만")}
{card("흔들림", f"±{sd:.0f}°" if sd is not None else "—", "작을수록 좋음")}
{card("쓸 만한 표본", f"{len(good)} / {len(rows)}", f"{100*len(good)/max(1,len(rows)):.0f}% 가 신뢰 0.5 이상")}
{card("평균 신뢰도", f"{sum(r['q'] for r in ok)/max(1,len(ok)):.2f}", "0.5 넘어야 씁니다")}
</div>
<div class="grid">
  <div class="panel"><div class="pt">방향 분포 — 색이 신뢰도{legend}</div>
  {polar_svg(rows)}
  <div class="pd">점 하나가 측정 한 번입니다. <b>중심에서 멀수록 신뢰도가 높습니다.</b><br>
  빨간 점들이 한 방향에 뭉쳐 있으면 제대로 잡은 겁니다.</div></div>
  <div class="panel"><div class="pt">시간에 따른 방위각</div>
  {timeline_svg(rows)}
  <div class="pd">가로가 시간, 세로가 방위각입니다. 한 줄로 쭉 이어지면 안정적인 것이고,
  위아래로 흩어지면 측정이 튀고 있는 것입니다.</div>
  <div class="pt" style="margin-top:18px">마이크별 평균 레벨</div>{bars}
  <div class="pd">15cm 간격이라 <b>레벨 차이는 원래 거의 없습니다.</b> 방향은 시간차로 구합니다.</div>
  </div>
</div>
<div class="panel" style="margin-top:16px"><div class="pt">주파수 분포 (원본 0.25초)</div>
{spectrum_svg(wav_path) or '<div class="pd">원본 오디오를 못 받아 생략했습니다.</div>'}
<div class="pd">파란 칸이 방향 계산에 쓰는 구간입니다.
<b>이 구간에 에너지가 있어야</b> 방향이 제대로 나옵니다.</div></div>
</body></html>"""

    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, time.strftime("report_%m%d_%H%M%S.html"))
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    return path, mean_deg, sd, len(good)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--seconds", type=float, default=25)
    ap.add_argument("--spacing", type=float, default=15)
    ap.add_argument("--out", default="data")
    args = ap.parse_args()

    port = args.port or find_port()
    if not port:
        sys.exit("시리얼 포트를 못 찾았습니다.")

    with serial.Serial(port, args.baud, timeout=1) as ser:
        time.sleep(0.3)
        rows = collect(ser, args.seconds)
        wav = grab_wav(ser, args.out)

    if not rows:
        sys.exit("데이터를 못 받았습니다.")

    os.makedirs(args.out, exist_ok=True)
    csv_path = os.path.join(args.out, time.strftime("session_%m%d_%H%M%S.csv"))
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        wr = csv.writer(f)
        wr.writerow(["t", "valid", "tx", "ty", "deg", "quality", "r1", "r2", "r3", "r4"])
        for r in rows:
            wr.writerow([f"{r['t']:.2f}", r["valid"], f"{r['tx']:.2f}", f"{r['ty']:.2f}",
                         f"{r['deg']:.1f}", f"{r['q']:.2f}", *[f"{v:.0f}" for v in r["r"]]])
    print(f"원시 데이터 저장  {csv_path}")

    path, mean_deg, sd, ngood = build_html(rows, wav, args.out, args.spacing)
    print(f"리포트 저장  {path}")
    if mean_deg is not None:
        print(f"→ 추정 방향 {mean_deg:+.0f}°   흔들림 ±{sd:.0f}°   쓸 만한 표본 {ngood}개")
    else:
        print("→ 신뢰도 0.5 넘는 표본이 없습니다.")
    print(path)


if __name__ == "__main__":
    main()
