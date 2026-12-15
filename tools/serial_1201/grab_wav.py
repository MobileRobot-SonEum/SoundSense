"""
grab_wav.py — ESP32 마이크 어레이에서 녹음을 받아 WAV 로 저장하고 방위각을 계산합니다.

UART 로 4채널 48kHz 를 계속 흘리는 건 불가능합니다(384KB/s 필요, 92KB/s 가능).
그래서 ESP32 가 0.25초를 메모리에 떠서 통째로 보냅니다. 전송에 약 1초 걸립니다.

    python grab_wav.py                      # 한 번 떠서 저장
    python grab_wav.py --angle 45           # 실제 각도를 같이 기록 (360도 측정용)
    python grab_wav.py --listen             # ESP32 가 자동으로 뜨는 걸 계속 받기
    python grab_wav.py --count 5            # 5번 반복

    pip install pyserial          (필수)
    pip install numpy             (방위각 계산에 필요. 없으면 WAV 저장만)
"""

import argparse
import csv
import math
import os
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

SPEED_OF_SOUND = 343.0
BAND_LO, BAND_HI = 300.0, 1500.0
MIC_NAMES = ["① 앞왼", "② 앞오", "③ 뒤왼", "④ 뒤오"]


# ── 시리얼 ────────────────────────────────────────────
def find_port():
    cands = list(list_ports.comports())
    for p in cands:
        blob = f"{p.description} {p.manufacturer}"
        if "CP210" in blob or "Silicon Labs" in blob:
            return p.device
    if len(cands) == 1:
        return cands[0].device
    if cands:
        print("포트가 여러 개입니다. --port 로 골라주세요:")
        for p in cands:
            print(f"   {p.device}  {p.description}")
    else:
        print("시리얼 포트를 못 찾았습니다. USB 연결과 CP210x 드라이버를 확인하세요.")
    return None


def read_exact(ser, n):
    buf = bytearray()
    deadline = time.time() + 20
    while len(buf) < n and time.time() < deadline:
        chunk = ser.read(n - len(buf))
        if chunk:
            buf += chunk
    return bytes(buf)


def wait_dump(ser, echo=True):
    """<<KSWV 머리말이 올 때까지 기다렸다가 한 덩어리를 통째로 읽습니다."""
    while True:
        line = ser.readline()
        if not line:
            return None
        try:
            text = line.decode("utf-8", "replace").strip()
        except Exception:
            continue
        if text.startswith("<<KSWV"):
            break
        if echo and text:
            print("   " + text)

    meta = {}
    for tok in text.split()[1:]:
        if "=" in tok:
            k, v = tok.split("=", 1)
            meta[k] = int(v)
    ch, rate, frames = meta.get("ch", 4), meta.get("rate", 48000), meta.get("frames", 0)
    total = frames * ch * 2
    if total <= 0:
        print("   프레임 수가 0 입니다.")
        return None

    print(f"   받는 중… {total/1024:.0f} KB", end="", flush=True)
    raw = read_exact(ser, total)
    print(f"  ({len(raw)/1024:.0f} KB 수신)")
    if len(raw) != total:
        print("   ** 데이터가 모자랍니다. baud 를 460800 으로 낮춰보세요 **")
        return None

    got_sum = None
    for _ in range(5):
        line = ser.readline().decode("utf-8", "replace").strip()
        if line.startswith(">>KSWV"):
            for tok in line.split()[1:]:
                if tok.startswith("sum="):
                    got_sum = int(tok[4:])
            break
    if got_sum is not None and got_sum != sum(raw):
        print("   ** 체크섬 불일치 — 전송이 깨졌습니다 **")
        return None

    return {"ch": ch, "rate": rate, "frames": frames, "raw": raw}


# ── 분석 ──────────────────────────────────────────────
def gcc_phat(a, b, fs, max_lag):
    """b 가 a 보다 몇 샘플 늦게 도착했는지. 양수면 b 가 늦습니다."""
    n = 1 << int(math.ceil(math.log2(len(a) + len(b))))
    A = np.fft.rfft(a, n)
    B = np.fft.rfft(b, n)
    freqs = np.fft.rfftfreq(n, 1.0 / fs)
    band = (freqs >= BAND_LO) & (freqs <= BAND_HI)

    R = np.conj(A) * B
    R /= np.abs(R) + 1e-12
    R[~band] = 0

    cc = np.fft.irfft(R, n)
    cc = np.concatenate((cc[-max_lag:], cc[: max_lag + 1]))
    k = int(np.argmax(cc))
    frac = 0.0
    if 0 < k < len(cc) - 1:
        y0, y1, y2 = cc[k - 1], cc[k], cc[k + 1]
        den = y0 - 2 * y1 + y2
        if abs(den) > 1e-12:
            frac = 0.5 * (y0 - y2) / den
            frac = max(-1.0, min(1.0, frac))
    peak = float(cc[k])
    rng = float(np.max(np.abs(cc))) + 1e-12
    return (k - max_lag) + frac, peak / rng


def analyse(dump, spacing):
    rate, ch, frames = dump["rate"], dump["ch"], dump["frames"]
    a = np.frombuffer(dump["raw"], dtype="<i2").astype(np.float64)
    a = a.reshape(frames, ch).T              # [채널][샘플]
    a -= a.mean(axis=1, keepdims=True)

    rms = [float(np.sqrt(np.mean(x * x))) for x in a]
    print()
    for i in range(ch):
        bar = "#" * min(24, int(rms[i] / 120))
        print(f"   {MIC_NAMES[i]}  {rms[i]:8.0f}  {bar}")

    # 같은 신호가 들어오는지 (L/R 배선 확인)
    for p, q in ((0, 1), (2, 3)):
        if ch > q and np.array_equal(a[p], a[q]):
            print(f"   ** {MIC_NAMES[p]} 와 {MIC_NAMES[q]} 가 완전히 같습니다 — L/R 핀 확인 **")

    if ch < 4 or min(rms[:4]) < 5:
        print("   채널이 모자라 방위각은 건너뜁니다.")
        return None

    max_lag = int(spacing * 1.5 / SPEED_OF_SOUND * rate) + 4
    t12, q12 = gcc_phat(a[0], a[1], rate, max_lag)   # 앞 좌 → 앞 우
    t34, q34 = gcc_phat(a[2], a[3], rate, max_lag)   # 뒤 좌 → 뒤 우
    t31, q31 = gcc_phat(a[2], a[0], rate, max_lag)   # 뒤 좌 → 앞 좌
    t42, q42 = gcc_phat(a[3], a[1], rate, max_lag)   # 뒤 우 → 앞 우

    tx = 0.5 * (t12 + t34)
    ty = 0.5 * (t31 + t42)
    full = spacing / SPEED_OF_SOUND * rate           # 한 변 최대 지연(샘플)

    sx = max(-1.0, min(1.0, -tx / full))
    sy = max(-1.0, min(1.0, -ty / full))
    deg = math.degrees(math.atan2(sx, sy))
    qual = (q12 + q34 + q31 + q42) / 4.0

    side = "앞" if abs(deg) < 25 else ("뒤" if abs(deg) > 155 else ("오른쪽" if deg > 0 else "왼쪽"))
    print(f"\n   시간차  X {tx:+7.2f}   Y {ty:+7.2f}  샘플   (한 변 최대 {full:.1f})")
    print(f"   ▶ 방위각 {deg:+7.1f}°  ({side})    신뢰도 {qual:.2f}")
    if qual < 0.3:
        print("   신뢰도가 낮습니다 — 반사음이 많거나 소리가 약합니다.")

    return {"rms": rms, "tx": tx, "ty": ty, "deg": deg, "quality": qual}


# ── 저장 ──────────────────────────────────────────────
def save_wav(dump, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, time.strftime("grab_%m%d_%H%M%S.wav"))
    with wave.open(path, "wb") as w:
        w.setnchannels(dump["ch"])
        w.setsampwidth(2)
        w.setframerate(dump["rate"])
        w.writeframes(dump["raw"])
    print(f"   저장  {path}")
    return path


def log_row(out_dir, path, res, true_angle):
    os.makedirs(out_dir, exist_ok=True)
    csv_path = os.path.join(out_dir, "measurements.csv")
    new = not os.path.exists(csv_path)
    with open(csv_path, "a", newline="", encoding="utf-8-sig") as f:
        wr = csv.writer(f)
        if new:
            wr.writerow(["시각", "파일", "실제각도", "측정각도", "오차",
                         "tx샘플", "ty샘플", "신뢰도",
                         "rms1", "rms2", "rms3", "rms4", "메모"])
        err = ""
        if res and true_angle is not None:
            d = (res["deg"] - true_angle + 180) % 360 - 180
            err = f"{d:.1f}"
        wr.writerow([
            time.strftime("%Y-%m-%d %H:%M:%S"),
            os.path.basename(path),
            "" if true_angle is None else true_angle,
            f"{res['deg']:.1f}" if res else "",
            err,
            f"{res['tx']:.2f}" if res else "",
            f"{res['ty']:.2f}" if res else "",
            f"{res['quality']:.2f}" if res else "",
            *([f"{v:.0f}" for v in res["rms"]] if res else ["", "", "", ""]),
            "",
        ])
    print(f"   기록  {csv_path}")


# ── main ─────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--out", default="data")
    ap.add_argument("--spacing", type=float, default=0.15, help="마이크 간격(m)")
    ap.add_argument("--angle", type=float, help="실제 각도. 360도 측정할 때 같이 기록합니다")
    ap.add_argument("--count", type=int, default=1)
    ap.add_argument("--listen", action="store_true",
                    help="명령을 보내지 않고 ESP32 자동 녹음을 계속 받습니다")
    args = ap.parse_args()

    port = args.port or find_port()
    if not port:
        return 1

    print(f"포트 {port} @ {args.baud}")
    with serial.Serial(port, args.baud, timeout=2) as ser:
        time.sleep(0.3)
        ser.reset_input_buffer()

        n = 0
        while args.listen or n < args.count:
            if not args.listen:
                print(f"\n[{n + 1}/{args.count}] 녹음 요청…")
                ser.write(b"g")
                ser.flush()
            else:
                print("\n자동 녹음 대기 중…  (ESP32 에서 a 로 켜두세요, Ctrl+C 종료)")

            dump = wait_dump(ser, echo=not args.listen)
            if dump is None:
                if args.listen:
                    continue
                n += 1
                continue

            path = save_wav(dump, args.out)
            res = analyse(dump, args.spacing) if HAVE_NUMPY else None
            if not HAVE_NUMPY:
                print("   numpy 가 없어 방위각은 건너뜁니다.  pip install numpy")
            log_row(args.out, path, res, args.angle)
            n += 1
            if not args.listen and n < args.count:
                time.sleep(0.5)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n종료했습니다.")
