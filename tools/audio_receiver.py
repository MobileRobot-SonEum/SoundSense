"""
audio_receiver.py — 소리 노드(ESP32 + INMP441) 수신기

    python audio_receiver.py              # 음량만 보기
    python audio_receiver.py --save rec   # 원본도 WAV 로 저장
    python audio_receiver.py --play 1     # 1번 노드 소리를 스피커로 듣기

실행 중 키
    s  모든 노드를 STREAM 으로 (원본 전송)
    l  모든 노드를 LEVEL 으로 (음량만)
    q  종료

표준 라이브러리만으로 돕니다.
--play 를 쓸 때만  pip install sounddevice  가 필요합니다.
"""

import argparse
import math
import os
import queue
import socket
import struct
import sys
import time
import wave
from collections import defaultdict

HDR = struct.Struct("<2sBBIIHHHHBB")   # 22 bytes — .ino 의 Header 와 같아야 합니다
HDR_SIZE = HDR.size
NODE_CMD_PORT = 5006
SAMPLE_RATE = 16000

# 구역 판정 기준
QUIET = 300          # 이보다 작으면 "조용함"
AMBIGUOUS = 1.3      # 1위가 2위의 1.3배가 안 되면 "불확실"


class Node:
    def __init__(self, nid):
        self.id = nid
        self.addr = None
        self.rms = 0
        self.band = 0
        self.peak = 0
        self.packets = 0
        self.lost = 0
        self.last_seq = None
        self.last_seen = 0.0
        self.ch = 1
        self.wav = None

    def feed(self, seq, rms, band, peak, ch, addr):
        if self.last_seq is not None:
            gap = (seq - self.last_seq) & 0xFFFFFFFF
            if 1 < gap < 1000:
                self.lost += gap - 1
        self.last_seq = seq
        self.rms, self.band, self.peak = rms, band, peak
        self.ch, self.addr = ch, addr
        self.packets += 1
        self.last_seen = time.time()

    def writer(self, save_dir):
        if self.wav is None:
            os.makedirs(save_dir, exist_ok=True)
            path = os.path.join(
                save_dir, f"node{self.id}_{time.strftime('%m%d_%H%M%S')}.wav")
            w = wave.open(path, "wb")
            w.setnchannels(self.ch)
            w.setsampwidth(2)
            w.setframerate(SAMPLE_RATE)
            self.wav = w
            print(f"\n[저장 시작] {path}")
        return self.wav

    def close(self):
        if self.wav:
            self.wav.close()
            self.wav = None


def bar(v, width=28, full=6000):
    n = min(width, int(width * v / full))
    return "█" * n + "·" * (width - n)


def db(v):
    return 20 * math.log10(v / 32768.0) if v > 0 else -99.0


def send_cmd(sock, nodes, cmd):
    sent = 0
    for n in nodes.values():
        if n.addr:
            sock.sendto(cmd.encode(), (n.addr[0], NODE_CMD_PORT))
            sent += 1
    print(f"\n[명령] {cmd} → 노드 {sent}대")


def read_key():
    """Windows 에서 키 하나 읽기. 없으면 None."""
    try:
        import msvcrt
        if msvcrt.kbhit():
            return msvcrt.getch().decode(errors="ignore").lower()
    except ImportError:
        pass
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5005)
    ap.add_argument("--save", metavar="DIR",
                    help="원본 PCM 을 노드별 WAV 로 저장할 폴더")
    ap.add_argument("--play", type=int, metavar="NODE",
                    help="이 노드 소리를 스피커로 재생 (pip install sounddevice)")
    args = ap.parse_args()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
    sock.bind(("0.0.0.0", args.port))
    sock.settimeout(0.2)

    stream = None
    pcmq = queue.Queue(maxsize=200)
    if args.play is not None:
        try:
            import numpy as np
            import sounddevice as sd

            def cb(outdata, frames, t, status):
                try:
                    chunk = pcmq.get_nowait()
                except queue.Empty:
                    outdata[:] = 0
                    return
                n = min(len(chunk), frames)
                outdata[:n, 0] = chunk[:n]
                if n < frames:
                    outdata[n:] = 0

            stream = sd.OutputStream(samplerate=SAMPLE_RATE, channels=1,
                                     dtype="int16", blocksize=256, callback=cb)
            stream.start()
            print(f"[재생] 노드 {args.play} — STREAM 모드여야 소리가 납니다")
        except ImportError:
            print("[재생 불가] pip install sounddevice numpy 후 다시 실행하세요")
            args.play = None

    nodes = defaultdict(lambda: None)
    print(f"UDP {args.port} 에서 대기 중…   [s]스트림 [l]음량만 [q]종료\n")

    last_draw = 0.0
    try:
        while True:
            key = read_key()
            if key == "q":
                break
            elif key == "s":
                send_cmd(sock, nodes, "STREAM")
            elif key == "l":
                send_cmd(sock, nodes, "LEVEL")

            try:
                data, addr = sock.recvfrom(2048)
            except socket.timeout:
                data = None

            if data and len(data) >= HDR_SIZE:
                (magic, nid, typ, seq, t_ms, n,
                 rms, band, peak, ch, _pad) = HDR.unpack_from(data)
                if magic == b"KS":
                    if nodes[nid] is None:
                        nodes[nid] = Node(nid)
                        print(f"[새 노드] {nid}번  {addr[0]}")
                    node = nodes[nid]
                    node.feed(seq, rms, band, peak, ch, addr)

                    if typ == 1 and n > 0:
                        raw = data[HDR_SIZE:HDR_SIZE + n * ch * 2]
                        if args.save:
                            node.writer(args.save).writeframes(raw)
                        if args.play == nid and stream:
                            import numpy as np
                            a = np.frombuffer(raw, dtype="<i2")
                            if ch > 1:
                                a = a[::ch]
                            try:
                                pcmq.put_nowait(a.copy())
                            except queue.Full:
                                pass

            now = time.time()
            if now - last_draw < 0.2:
                continue
            last_draw = now

            live = [n for n in nodes.values()
                    if n and now - n.last_seen < 2.0]
            if not live:
                continue

            sys.stdout.write("\033[H\033[J")
            print("노드   음량(전대역)                    300~1k    dBFS   유실")
            for nd in sorted(live, key=lambda x: x.id):
                print(f" {nd.id:<3}  {bar(nd.rms)} {nd.band:>6}  "
                      f"{db(nd.peak):>6.1f}  {nd.lost:>5}")

            ranked = sorted(live, key=lambda x: x.band, reverse=True)
            top = ranked[0]
            if top.band < QUIET:
                verdict = "조용함"
            elif len(ranked) > 1 and top.band < ranked[1].band * AMBIGUOUS:
                verdict = (f"불확실 — {top.id}번 또는 {ranked[1].id}번 "
                           f"({top.band} vs {ranked[1].band})")
            else:
                verdict = f"{top.id}번 구역  (대역음량 {top.band})"
            print(f"\n  ▶ {verdict}")
            print("\n  [s]스트림  [l]음량만  [q]종료")

    except KeyboardInterrupt:
        pass
    finally:
        for nd in nodes.values():
            if nd:
                nd.close()
        if stream:
            stream.stop()
            stream.close()
        sock.close()
        print("\n종료했습니다.")


if __name__ == "__main__":
    main()
