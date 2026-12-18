"""
fake_node.py — 로봇 없이 doa.py 를 시험하는 가짜 소리 노드.

실제 울음 WAV 를 읽어 지정한 각도에서 들린 것처럼 4채널로 만들고,
KinderMicArray 펌웨어와 똑같은 UDP 패킷으로 쏩니다.

    python tools/fake_node.py --wav dataset/cry/1-187207-A-20.wav --angle 40
    python tools/fake_node.py --wav ... --angle 40 --offset 17   # 버스 어긋남 흉내

    # 서버가 --rec 로 받아 적은 4채널 녹음을 그대로 다시 쏩니다 (각도·배선 그대로)
    python tools/fake_node.py --wav rec/rec_20261218_153000.wav --realtime
    python tools/fake_node.py --wav rec/rec_....wav --start 30 --seconds 20 --realtime --loop
"""
import argparse, math, socket, struct, time, wave
import numpy as np

HDR = struct.Struct("<2sBBIIHHHBB")
SR, FRAME, C, D = 48000, 128, 343.0, 0.15


def load(path):
    with wave.open(path, "rb") as w:
        sr, ch = w.getframerate(), w.getnchannels()
        a = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float64)
    if ch > 1:
        a = a[::ch]
    n = int(len(a) * SR / sr)
    return np.interp(np.arange(n) * sr / SR, np.arange(len(a)), a)


def channels(path):
    with wave.open(path, "rb") as w:
        return w.getnchannels(), w.getframerate(), w.getsampwidth()


def load4(path, start=0.0, seconds=0.0):
    """4채널 녹음을 합성 없이 그대로 읽습니다. 48kHz 16비트만 받습니다."""
    with wave.open(path, "rb") as w:
        sr, sw = w.getframerate(), w.getsampwidth()
        if sr != SR or sw != 2:
            raise SystemExit(f"48kHz 16비트 녹음만 됩니다 (받은 값: {sr}Hz {sw * 8}비트)")
        w.setpos(min(int(start * sr), w.getnframes()))
        n = int(seconds * sr) if seconds > 0 else w.getnframes()
        a = np.frombuffer(w.readframes(n), "<i2")
    a = a[:len(a) // 4 * 4].reshape(-1, 4).T
    return a.copy()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wav", required=True)
    ap.add_argument("--angle", type=float, default=40.0, help="참값 방위각 (0=정면, +=오른쪽)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5005)
    ap.add_argument("--node", type=int, default=9)
    ap.add_argument("--offset", type=int, default=0, help="버스 어긋남 흉내 (샘플)")
    ap.add_argument("--gain", type=float, default=1.0)
    ap.add_argument("--invert", type=int, metavar="CH",
                    help="이 채널(1~4)의 +/- 를 뒤집습니다 — 배선 실수 재현")
    ap.add_argument("--realtime", action="store_true", help="실제 속도로 보냅니다")
    ap.add_argument("--start", type=float, default=0.0, help="4채널 녹음에서 시작할 초")
    ap.add_argument("--seconds", type=float, default=0.0, help="4채널 녹음에서 보낼 길이(초). 0 이면 끝까지")
    ap.add_argument("--loop", action="store_true", help="끝나면 처음부터 계속 반복합니다 (Ctrl+C 로 멈춤)")
    a = ap.parse_args()

    if channels(a.wav)[0] == 4:
        # 서버가 녹음한 4채널 원본 — 마이크 사이 시간차가 이미 들어 있으니 합성하지 않습니다.
        ch = load4(a.wav, a.start, a.seconds)
        if a.gain != 1.0:
            ch = np.clip(ch.astype(np.float64) * a.gain, -32768, 32767).astype(np.int16)
        print(f"가짜 노드 {a.node}번 → {a.host}:{a.port}")
        print(f"  {a.wav}  {ch.shape[1]/SR:.2f}초  4채널 녹음 그대로"
              + ("  (반복)" if a.loop else ""))
    else:
        x = load(a.wav)
        x = x / (np.abs(x).max() + 1e-9) * 12000 * a.gain

        th = math.radians(a.angle)
        u = np.array([math.sin(th), math.cos(th)])
        P = np.array([[-D/2, D/2], [D/2, D/2], [-D/2, -D/2], [D/2, -D/2]])
        F = np.fft.rfft(x); f = np.fft.rfftfreq(len(x), 1.0 / SR)
        ch = np.stack([np.fft.irfft(F * np.exp(-2j*np.pi*f*(-float(p @ u)/C)), len(x)) for p in P])
        if a.offset:                       # ③④ 를 통째로 밀어 두 버스가 어긋난 것처럼
            ch[2:] = np.roll(ch[2:], a.offset, axis=1)
        if a.invert:                       # 12/1 실측에서 ②가 이랬습니다
            ch[a.invert - 1] *= -1.0
        ch += np.random.default_rng(0).normal(0, 60, ch.shape)
        ch = np.clip(ch, -32768, 32767).astype(np.int16)

        print(f"가짜 노드 {a.node}번 → {a.host}:{a.port}")
        print(f"  {a.wav}  {len(x)/SR:.2f}초  참값 {a.angle:+.1f}°"
              + (f"  버스 어긋남 {a.offset:+d}샘플" if a.offset else ""))
    if ch.shape[1] <= FRAME:
        raise SystemExit("보낼 소리가 너무 짧습니다")

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    seq, t0 = 0, time.perf_counter()
    try:
        while True:
            for i in range(0, ch.shape[1] - FRAME, FRAME):
                blk = ch[:, i:i+FRAME]
                rb = int(np.sqrt(np.mean(blk[0].astype(np.float64) ** 2)))
                pcm = blk.T.reshape(-1).astype("<i2").tobytes()
                s.sendto(HDR.pack(b"KA", a.node, 2, seq, int((time.perf_counter()-t0)*1e6),
                                  FRAME, rb, rb, 1, 0) + pcm, (a.host, a.port))
                seq += 1
                if a.realtime:
                    while time.perf_counter() - t0 < seq * FRAME / SR:
                        time.sleep(0.0005)
                elif seq % 8 == 0:
                    time.sleep(0.001)          # 수신 버퍼가 넘치지 않게
            if not a.loop:
                break
    except KeyboardInterrupt:
        print("  중단")
    # 버스트를 닫도록 조용한 음량 패킷 몇 개
    for _ in range(40):
        s.sendto(HDR.pack(b"KA", a.node, 0, seq, 0, 0, 5, 5, 0, 0), (a.host, a.port))
        seq += 1; time.sleep(0.01)
    print(f"  {seq} 패킷 전송 완료")


if __name__ == "__main__":
    main()
