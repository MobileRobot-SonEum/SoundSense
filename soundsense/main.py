import argparse
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "features"))

import esp32
import sound
import web
import cry
import gain
import locate

RING_SEC = 3.0
LOCATE_WIN = 1.0
LOCATE_EVERY = 0.4
GAP_SEC = 0.20

parser = argparse.ArgumentParser()
parser.add_argument("--web-port", type=int, default=8090)
parser.add_argument("--udp-port", type=int, default=5005)
parser.add_argument("--model", default=os.environ.get("SOUNDSENSE_MODEL"))
args = parser.parse_args()

mic = esp32.Mic(args.udp_port)
ring = sound.Ring(RING_SEC)
watch = cry.Watch(cry.CryDetector(sound.SAMPLE_RATE, args.model))
autogain = gain.AutoGain(mic.send)
autogain.enable(True)
web.start(args.web_port)

if not watch.detector.use_yam:
    print(f"[경고] YAMNet 이 꺼져 있습니다 ({watch.detector.yam.err})")
    print("       규칙만으로는 웃음소리를 울음으로 봅니다")
print(f"UDP {args.udp_port} / http://127.0.0.1:{args.web_port}")

packets = lost = 0
last_seq = None
last_rx = located_at = located_last = 0.0
located = {}

try:
    while True:
        block = mic.read()
        now = time.time()

        if block is not None:
            if last_rx and now - last_rx > GAP_SEC:
                ring.clear()
            last_rx = now
            if last_seq is not None:
                step = (block.seq - last_seq) & 0xFFFFFFFF
                if 1 < step < 1000:
                    lost += step - 1
            last_seq = block.seq
            packets += 1
            ring.push(block.samples)
            autogain.feed(float(np.abs(block.samples).max()), now)
            autogain.observe(block.gain_shift, now)
            watch.push(block.samples[:, 0].astype(np.float64), now)
            web.state["mic"] = {
                "node": block.node, "packets": packets, "lost": lost,
                "peak_pct": round(sound.peak(block.samples) * 100, 2),
                "bus_aligned": block.bus_aligned,
                "age_sec": 0.0,
            }

        if last_rx and "mic" in web.state:
            web.state["mic"]["age_sec"] = round(now - last_rx, 2)

        if not watch.crying(now):
            located = {}
        elif now - located_last > LOCATE_EVERY:
            located_last = now
            found = locate.analyze(ring.recent(LOCATE_WIN))
            if found:
                located_at = now
                located = {
                    "theta": round(float(found["theta"]), 1),
                    "side": locate.side_of(found["theta"]),
                    "conf": round(float(found["conf"]), 2),
                    "windows": int(found["nwin"]),
                    "mismatch": round(float(found["mismatch"]), 2),
                }
        if located:
            located["age_sec"] = round(now - located_at, 1)

        web.state["cry"] = watch.state(now)
        web.state["locate"] = located
        web.state["gain"] = autogain.state(now)
except KeyboardInterrupt:
    pass
finally:
    mic.close()
