"""집 밖의 노드가 WebSocket 으로 보낸 소리를 받아 UDP 로 넘기는 중계기.

공유기에 포트를 열지 않고 소리를 받으려고 만들었습니다. 노드가 Cloudflare 로
wss 연결을 걸면 터널을 타고 여기로 들어옵니다. doa.py 는 고치지 않습니다.
노드가 UDP 로 보내던 패킷을 그대로 꺼내 같은 기계의 UDP 5005 에 넣고, doa.py 가
노드에 보내는 명령(STREAM, GAIN ...)은 받아서 같은 WebSocket 으로 돌려줍니다.

    NODE_KEY=<32자 이상> python tools/node_ws.py --port 8082 --udp 5005

노드는 X-Node-Key 머리글로 키를 보냅니다. 키가 없거나 짧으면 켜지지 않습니다.
한 프레임에는 패킷이 1개 이상 이어 붙어 있습니다. 패킷 길이는 머리 20바이트의 n 으로 압니다.
소리는 저장하지 않습니다.
"""
import argparse
import asyncio
import hmac
import os
import struct
import sys
import time

from websockets.asyncio.server import serve

HDR = struct.Struct("<2sBBIIHHHBB")      # doa.py 의 HDR 과 같아야 합니다
FRAME_BYTES = 8                          # 4채널 × int16
MAX_FRAMES = 128
MAX_MESSAGE = 8192
MAX_BYTES = 1_500_000                    # 1초에 받는 최대. 정상은 약 392,000 입니다
MAX_NODES = 4
COMMANDS = ("STREAM", "AUTO", "OFF", "QUIET", "GO", "GAIN ")

nodes = {}                               # 노드 번호 -> 연결
_tasks = set()                           # 붙잡아 두지 않으면 도는 중에 지워질 수 있습니다


def later(coro):
    task = asyncio.ensure_future(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def split(data):
    """이어 붙은 패킷을 나눕니다. 하나라도 이상하면 ValueError."""
    out, at = [], 0
    while at < len(data):
        if len(data) - at < HDR.size:
            raise ValueError("머리가 잘림")
        magic, nid, kind, _seq, _t, n, *_ = HDR.unpack_from(data, at)
        if magic != b"KA" or kind not in (0, 2) or n > MAX_FRAMES or (kind == 0 and n):
            raise ValueError("노드 패킷이 아님")
        end = at + HDR.size + n * FRAME_BYTES
        if end > len(data):
            raise ValueError("소리가 잘림")
        out.append((nid, data[at:end]))
        at = end
    return out


class Back(asyncio.DatagramProtocol):
    """doa.py 가 보낸 명령을 노드에 돌려줍니다."""

    def __init__(self, ws):
        self.ws = ws

    def datagram_received(self, data, _addr):
        text = data[:60].decode("ascii", "ignore")
        if text.startswith(COMMANDS):
            later(self.send(text))

    async def send(self, text):
        try:
            await self.ws.send(text)
        except Exception:
            pass

    def error_received(self, _exc):
        pass                             # doa.py 가 다시 켜지는 중


def make_handler(udp):
    async def handler(ws):
        udp_out, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: Back(ws), remote_addr=udp)
        me, packets, second, size = None, 0, 0, 0
        try:
            async for data in ws:
                if isinstance(data, str):
                    continue
                now = int(time.monotonic())
                if now != second:
                    second, size = now, 0
                size += len(data)
                if size > MAX_BYTES:
                    await ws.close(1008, "too fast")
                    break
                try:
                    found = split(data)
                except ValueError as e:
                    print(f"[노드WS] 끊습니다: {e}")
                    await ws.close(1008, "bad packet")
                    break
                for nid, packet in found:
                    if me is None:
                        if nid not in nodes and len(nodes) >= MAX_NODES:
                            await ws.close(1013, "full")
                            return
                        me, old = nid, nodes.get(nid)
                        nodes[nid] = ws
                        print(f"[노드WS] {nid}번이 붙었습니다")
                        if old:          # 노드가 다시 붙었는데 옛 연결이 아직 남은 경우
                            later(old.close(1000, "replaced"))
                    if nid == me:
                        udp_out.sendto(packet)
                        packets += 1
        except Exception as e:
            if me is not None:
                print(f"[노드WS] {me}번 연결 오류: {type(e).__name__}")
        finally:
            udp_out.close()
            if me is not None:
                if nodes.get(me) is ws:
                    del nodes[me]
                print(f"[노드WS] {me}번이 끊겼습니다 (패킷 {packets}개)")
    return handler


async def run(port, udp, key, path="/ws/node", ready=None):
    def gate(conn, request):
        if request.path == "/healthz":
            return conn.respond(200, "ok\n")
        if request.path != path:
            return conn.respond(404, "not found\n")
        got = request.headers.get_all("X-Node-Key")
        if len(got) != 1 or not hmac.compare_digest(got[0].encode(), key.encode()):
            return conn.respond(401, "key required\n")

    async with serve(make_handler(udp), "0.0.0.0", port, process_request=gate, compression=None,
                     max_size=MAX_MESSAGE, ping_interval=10, ping_timeout=20, close_timeout=2):
        print(f"[노드WS] ws://0.0.0.0:{port}{path} → udp {udp[0]}:{udp[1]}")
        if ready:
            ready.set()
        await asyncio.Future()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8082)
    ap.add_argument("--udp", type=int, default=5005)
    args = ap.parse_args()
    key = os.environ.get("NODE_KEY", "")
    if len(key) < 32:
        sys.exit("NODE_KEY 환경변수에 32자 이상의 키를 넣어 주세요")
    asyncio.run(run(args.port, ("127.0.0.1", args.udp), key))


if __name__ == "__main__":
    main()
