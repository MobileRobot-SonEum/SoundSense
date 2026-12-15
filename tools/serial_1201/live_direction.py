"""
live_direction.py — 마이크 4개 배치도 위에 소리 방향을 실시간으로 그립니다.

ESP32 에 'd' 를 보내 데이터 모드로 바꾸고, 초당 10번 오는 값으로 그림을 갱신합니다.

    python live_direction.py                 # 포트 자동 탐색
    python live_direction.py --port COM3 --spacing 15

    Ctrl+C 로 종료 (나갈 때 ESP32 를 원래 모드로 되돌립니다)
"""

import argparse
import math
import os
import statistics
import sys
import time
from collections import deque

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    sys.exit("pyserial 이 없습니다.   pip install pyserial")

MIC = ["① 앞왼", "② 앞오", "③ 뒤왼", "④ 뒤오"]
GLYPH = ["①", "②", "③", "④"]
# 화면 좌표(열, 행).  x=오른쪽, y=앞.  글자 칸이 세로로 길어 가로를 2배로 씁니다.
UNIT = [(-1, 1), (1, 1), (-1, -1), (1, -1)]
FULL_SCALE = 32768.0
ARROWS = "↑↗→↘↓↙←↖"

W, H = 49, 19
CX, CY = W // 2, H // 2
DX, DY = 11, 5          # 중심에서 마이크까지 (열, 행)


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


def put(g, x, y, text):
    if 0 <= y < H:
        for i, ch in enumerate(text):
            if 0 <= x + i < W:
                g[y][x + i] = ch


def arena(deg, valid, levels, spacing_cm, nearest):
    g = [[" "] * W for _ in range(H)]

    x1, x2 = CX - DX, CX + DX
    y1, y2 = CY - DY, CY + DY

    for x in range(x1 + 2, x2 - 1):          # 위·아래 변
        g[y1][x] = "-"
        g[y2][x] = "-"
    for y in range(y1 + 1, y2):              # 좌·우 변
        g[y][x1] = "|"
        g[y][x2] = "|"

    put(g, CX - 3, CY, "[ESP32]")

    pos = {0: (x1, y1), 1: (x2, y1), 2: (x1, y2), 3: (x2, y2)}
    for i, (px, py) in pos.items():
        g[py][px] = GLYPH[i]
        tag = f"{levels[i]:.0f}"
        if i == nearest and valid:
            tag = "<" + tag + ">"
        if px == x1:
            put(g, px - len(tag) - 1, py, tag)
        else:
            put(g, px + 2, py, tag)

    put(g, CX - 4, y1 - 2, "정면 0°")
    put(g, CX - 3, y1 - 1, "▲")
    put(g, CX - 4, y2 + 2, f"{spacing_cm:.0f} cm")

    if valid:
        a = math.radians(deg)
        sx, sy = math.sin(a), math.cos(a)
        for t in range(2, 14):
            px = int(round(CX + sx * t * 1.9))
            py = int(round(CY - sy * t * 0.95))
            if 0 <= py < H and 0 <= px < W:
                g[py][px] = "o" if t < 13 else "o"
        head = ARROWS[int(((deg % 360) + 22.5) // 45) % 8]
        px = int(round(CX + sx * 14 * 1.9))
        py = int(round(CY - sy * 14 * 0.95))
        px = max(0, min(W - 1, px))
        py = max(0, min(H - 1, py))
        g[py][px] = head

    return ["   " + "".join(r).rstrip() for r in g]


def bar(v, full, width=18):
    n = max(0, min(width, int(width * v / full)))
    return "#" * n + "." * (width - n)


def side_of(deg):
    if abs(deg) < 25:
        return "앞"
    if abs(deg) > 155:
        return "뒤"
    return "오른쪽" if deg > 0 else "왼쪽"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--spacing", type=float, default=15.0, help="마이크 간격(cm)")
    args = ap.parse_args()

    port = args.port or find_port()
    if not port:
        sys.exit("시리얼 포트를 못 찾았습니다. --port 로 지정하세요.")

    enable_ansi()
    peak, frames, t0 = 0.0, 0, time.time()
    hist = deque(maxlen=12)
    last_deg, last_valid, last_near = 0.0, False, -1

    with serial.Serial(port, args.baud, timeout=1) as ser:
        time.sleep(0.3)
        ser.reset_input_buffer()
        ser.write(b"d")
        ser.flush()
        print("데이터 모드 요청… 잠시만요")

        try:
            while True:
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
                    valid = int(p[1])
                    tx, ty, deg, qual = (float(v) for v in p[2:6])
                    r = [float(v) for v in p[6:10]]
                except ValueError:
                    continue

                frames += 1
                peak = max(peak, max(r))
                nearest = -1
                if valid:
                    hist.append(deg)
                    a = math.radians(deg)
                    nearest = max(range(4),
                                  key=lambda i: UNIT[i][0] * math.sin(a) + UNIT[i][1] * math.cos(a))
                    last_deg, last_valid, last_near = deg, True, nearest
                elif not hist:
                    last_valid = False

                show_deg = deg if valid else last_deg
                show_val = valid or (last_valid and len(hist) > 0)
                show_near = nearest if valid else last_near

                out = ["\033[H\033[J"]
                out.append(f"  소리 방향      {time.strftime('%H:%M:%S')}"
                           f"      {frames / max(0.001, time.time() - t0):4.1f} Hz")
                out.append("")
                out.extend(arena(show_deg, show_val, r, args.spacing, show_near))
                out.append("")

                if valid:
                    sd = statistics.pstdev(hist) if len(hist) >= 4 else 0.0
                    out.append(f"   방위각 {deg:+7.1f}°  {side_of(deg):4s}"
                               f"   가까운 마이크 {GLYPH[nearest]}"
                               f"   흔들림 ±{sd:4.0f}°")
                    out.append(f"   신뢰도 {bar(qual, 1.0, 12)} {qual:4.2f}"
                               f"    시간차  X {tx:+6.2f}  Y {ty:+6.2f} 샘플")
                    if qual < 0.4 or sd > 25:
                        out.append("   ** 값이 불안정합니다 — 소리가 약하거나 반사음이 많습니다 **")
                    else:
                        out.append("")
                else:
                    out.append("   [조용함]  손뼉을 치거나 소리를 내보세요")
                    out.append(f"   {'(마지막 방향 ' + f'{last_deg:+.0f}°)' if last_valid else ''}")
                    out.append("")

                out.append("")
                for i in range(4):
                    db = -99 if r[i] <= 0 else 20 * math.log10(r[i] / FULL_SCALE)
                    flag = "  <= 신호 없음" if r[i] < 5 else ""
                    out.append(f"   {MIC[i]} {bar(r[i], 6000)} {r[i]:7.0f}  {db:6.1f} dB{flag}")

                out.append("")
                out.append(f"   최대 기록 {peak:8.0f}        Ctrl+C 종료")
                sys.stdout.write("\n".join(out) + "\n")
                sys.stdout.flush()

        except KeyboardInterrupt:
            pass
        finally:
            try:
                ser.write(b"d")
                ser.flush()
            except Exception:
                pass
    print("\n종료했습니다.")


if __name__ == "__main__":
    main()
