"""
live_spectrum.py — 마이크 스펙트럼을 실시간으로 봅니다.

ESP32 가 1024점 FFT 를 돌려 24개 대역 레벨만 보냅니다(오디오 원본을 보내는 게 아닙니다).
TDOA 에 쓰는 300~1500Hz 구간을 표시해 두었습니다.

    python live_spectrum.py              # 1번 마이크
    python live_spectrum.py --ch 3

    실행 중  1 2 3 4 채널 바꾸기 |  a 네 채널 비교 |  q 종료
"""

import argparse
import os
import sys
import time

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    sys.exit("pyserial 이 없습니다.   pip install pyserial")

MIC = ["① 앞왼", "② 앞오", "③ 뒤왼", "④ 뒤오"]
TDOA_LO, TDOA_HI = 300.0, 1500.0
DB_MIN, DB_MAX = -100.0, -10.0


def enable_ansi():
    if os.name == "nt":
        try:
            import ctypes
            k = ctypes.windll.kernel32
            k.SetConsoleMode(k.GetStdHandle(-11), 7)
        except Exception:
            pass


def find_port():
    c = list(list_ports.comports())
    for p in c:
        if "CP210" in f"{p.description}" or "Silicon Labs" in f"{p.manufacturer}":
            return p.device
    return c[0].device if len(c) == 1 else None


def key():
    try:
        import msvcrt
        if msvcrt.kbhit():
            return msvcrt.getch().decode("utf-8", "ignore").lower()
    except ImportError:
        pass
    return None


def bar(db, width=34):
    f = (db - DB_MIN) / (DB_MAX - DB_MIN)
    n = max(0, min(width, int(width * f)))
    return "#" * n + "." * (width - n)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--ch", type=int, default=1)
    args = ap.parse_args()

    port = args.port or find_port()
    if not port:
        sys.exit("시리얼 포트를 못 찾았습니다.")
    enable_ansi()

    freqs = []
    spec = {1: [], 2: [], 3: [], 4: []}
    show = args.ch
    compare = False
    peak_hold = {}
    t0 = time.time()
    frames = 0

    with serial.Serial(port, args.baud, timeout=1) as ser:
        time.sleep(0.3)
        ser.reset_input_buffer()
        ser.write(b"s")
        ser.flush()
        print("스펙트럼 모드 요청…")

        try:
            while True:
                k = key()
                if k == "q":
                    break
                if k and k in "1234":
                    show, compare = int(k), False
                if k == "a":
                    compare = not compare

                raw = ser.readline()
                if not raw:
                    continue
                line = raw.decode("utf-8", "replace").strip()

                if line.startswith("SB,"):
                    p = line.split(",")
                    freqs = [float(x) for x in p[2:]]
                    peak_hold = {}
                    continue
                if not line.startswith("S,") or not freqs:
                    continue
                p = line.split(",")
                try:
                    c = int(p[1])
                    vals = [float(x) for x in p[2:]]
                except ValueError:
                    continue
                if len(vals) != len(freqs):
                    continue
                spec[c] = vals
                if c != 4:
                    continue
                frames += 1

                for ci in (1, 2, 3, 4):
                    ph = peak_hold.setdefault(ci, [DB_MIN] * len(freqs))
                    for i, v in enumerate(spec[ci] or []):
                        ph[i] = max(v - 0.4, v) if v > ph[i] else ph[i] - 0.5

                out = ["\033[H\033[J"]
                out.append(f"  마이크 스펙트럼      {time.strftime('%H:%M:%S')}"
                           f"      {frames / max(0.001, time.time() - t0):4.1f} Hz")
                out.append("")

                if compare:
                    out.append("   주파수        ① 앞왼    ② 앞오    ③ 뒤왼    ④ 뒤오")
                    for i, f in enumerate(freqs):
                        row = f"   {f:6.0f} Hz "
                        for ci in (1, 2, 3, 4):
                            v = spec[ci][i] if spec[ci] else DB_MIN
                            row += f"  {v:7.0f}"
                        mark = "  <" if TDOA_LO <= f <= TDOA_HI else ""
                        out.append(row + mark)
                else:
                    vals = spec[show] or [DB_MIN] * len(freqs)
                    top = max(range(len(vals)), key=lambda i: vals[i])
                    out.append(f"   {MIC[show-1]}        ( 1 2 3 4 채널,  a 비교,  q 종료 )")
                    out.append("")
                    for i, f in enumerate(freqs):
                        inband = TDOA_LO <= f <= TDOA_HI
                        edge = "|" if inband else " "
                        star = " *" if i == top else "  "
                        out.append(f"   {f:6.0f} Hz {edge}{bar(vals[i])}{edge}"
                                   f" {vals[i]:6.0f} dB{star}")
                    out.append("")
                    out.append(f"   가장 센 대역 {freqs[top]:.0f} Hz ({vals[top]:.0f} dB)")
                    out.append(f"   | | 안쪽이 방향 계산에 쓰는 {TDOA_LO:.0f}~{TDOA_HI:.0f} Hz")

                out.append("")
                sys.stdout.write("\n".join(out) + "\n")
                sys.stdout.flush()
        except KeyboardInterrupt:
            pass
        finally:
            try:
                ser.write(b"s")
                ser.flush()
            except Exception:
                pass
    print("\n종료했습니다.")


if __name__ == "__main__":
    main()
