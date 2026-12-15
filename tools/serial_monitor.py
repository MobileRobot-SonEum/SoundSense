"""
serial_monitor.py — ESP32 시리얼 모니터 (치면서 볼 수 있습니다)

    python tools/serial_monitor.py              # COM3 · 115200
    python tools/serial_monitor.py --port COM5
    python tools/serial_monitor.py --all        # 반복되는 전송 보고도 전부 보기

arduino-cli monitor 보다 나은 점
  · 타이핑한 글자가 **화면에 보입니다** (펌웨어가 에코를 안 해서 거기선 안 보입니다)
  · 2초마다 올라오는 `[전송] … 실패 750` 을 10초에 한 번으로 묶습니다
  · `[WiFi]` · `[설정]` 같은 중요한 줄은 그대로 다 보여줍니다

자주 쓰는 명령
    NETCFG                      지금 저장된 설정 보기
    WIFI <ssid> <비밀번호>       저장하고 바로 접속 (재부팅해도 남습니다)
    SERVER <ip>                 보낼 곳
    MIC                         채널별 음량 — 마이크를 쳐서 번호 확인
    AUTO / STREAM / OFF         전송 모드
    QUIET / GO                  측정 중단 / 재개

Ctrl-C 로 끝냅니다.
"""

import argparse
import sys
import threading
import time

try:
    import serial
except ImportError:
    sys.exit("pyserial 이 없습니다:  pip install pyserial")

# 이 말머리로 시작하는 줄은 10초에 한 번만 (2초마다 올라와서 화면을 덮습니다)
NOISY = ("[전송]",)
NOISY_EVERY = 10.0
# 이 말머리는 무슨 일이 있어도 전부 보여줍니다
ALWAYS = ("[WiFi]", "[설정]", "[정렬]", "[프리롤]", "[오류]", "[MIC]")


def reader(ser, show_all):
    buf = b""
    last_noisy = 0.0
    skipped = 0
    while True:
        try:
            chunk = ser.read(ser.in_waiting or 1)
        except Exception as e:
            print(f"\n[모니터] 포트가 끊겼습니다: {e}")
            return
        if not chunk:
            continue
        buf += chunk
        while b"\n" in buf:
            raw, buf = buf.split(b"\n", 1)
            line = raw.decode("utf-8", "replace").rstrip("\r")
            if not line:
                continue
            if not show_all and line.startswith(NOISY) \
                    and not line.startswith(ALWAYS):
                now = time.time()
                if now - last_noisy < NOISY_EVERY:
                    skipped += 1
                    continue
                last_noisy = now
                if skipped:
                    line += f"   (같은 줄 {skipped}개 생략)"
                    skipped = 0
            print(line, flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="COM3")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--all", action="store_true",
                    help="반복되는 전송 보고도 전부 보기")
    args = ap.parse_args()

    try:
        ser = serial.Serial(args.port, args.baud, timeout=0.2)
    except Exception as e:
        sys.exit(f"{args.port} 를 못 엽니다: {e}\n"
                 "다른 프로그램(아두이노 IDE 시리얼 모니터 등)이 잡고 있는지 보세요.")

    print(f"=== {args.port} {args.baud} 연결됨 ===")
    print("명령을 치고 엔터를 누르세요.  NETCFG 로 지금 설정을 봅니다.  Ctrl-C 로 끝냅니다.")
    if not args.all:
        print("(2초마다 올라오는 [전송] 줄은 10초에 한 번만 보여줍니다 — 전부 보려면 --all)")
    print()

    threading.Thread(target=reader, args=(ser, args.all), daemon=True).start()

    try:
        for line in sys.stdin:
            cmd = line.rstrip("\n")
            if not cmd:
                continue
            ser.write((cmd + "\n").encode())
            ser.flush()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            ser.close()
        except Exception:
            pass
        print("\n=== 끝 ===")


if __name__ == "__main__":
    main()
