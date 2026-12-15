"""학교망에서 UDP 가 밖으로 나가는지 확인합니다. 서버를 안 세워도 됩니다.

공개 STUN 서버에 바인딩 요청을 보내고 답이 오는지 봅니다. STUN 은 UDP 로만
동작하고 53(DNS)이 아닌 포트를 쓰므로, 답이 오면 **그 망이 임의 포트의
나가는 UDP 를 막지 않는다**는 뜻입니다. ESP32 가 공인 서버로 소리를 쏠 수
있는지가 이걸로 갈립니다.

덤으로 NAT 이 만든 공인 주소와 포트를 알려 줍니다. 안쪽 포트와 바깥쪽 포트가
다르면, 서버는 **소리가 온 주소 그대로** 답해야 명령이 돌아갑니다
(doa.py 의 send_cmd 가 그렇게 돼 있습니다).

    python tools/udp_check.py
    python tools/udp_check.py --port 5005     보낼 때 쓸 출발지 포트를 지정
"""

import argparse
import os
import random
import socket
import struct
import sys
import time

# 공개 STUN 서버들. 한 곳이 죽어 있어도 판단이 되게 여러 곳에 묻습니다.
SERVERS = [
    ("stun.l.google.com", 19302),
    ("stun1.l.google.com", 19302),
    ("stun.cloudflare.com", 3478),
    ("stun.nextcloud.com", 443),
]

MAGIC = 0x2112A442
BIND_REQ = 0x0001
BIND_RESP = 0x0101


def _request():
    tid = bytes(random.randrange(256) for _ in range(12))
    return struct.pack(">HHI12s", BIND_REQ, 0, MAGIC, tid), tid


def _parse(data, tid):
    """XOR-MAPPED-ADDRESS 를 꺼냅니다. 못 꺼내면 None."""
    if len(data) < 20:
        return None
    typ, ln, magic, got = struct.unpack_from(">HHI12s", data, 0)
    if typ != BIND_RESP or magic != MAGIC or got != tid:
        return None
    i, end = 20, min(len(data), 20 + ln)
    while i + 4 <= end:
        atyp, alen = struct.unpack_from(">HH", data, i)
        val = data[i + 4:i + 4 + alen]
        i += 4 + alen + ((4 - alen % 4) % 4)
        if atyp == 0x0020 and len(val) >= 8:          # XOR-MAPPED-ADDRESS
            port = struct.unpack_from(">H", val, 2)[0] ^ (MAGIC >> 16)
            ip = bytes(b ^ m for b, m in
                       zip(val[4:8], struct.pack(">I", MAGIC)))
            return socket.inet_ntoa(ip), port
        if atyp == 0x0001 and len(val) >= 8:          # MAPPED-ADDRESS (구형)
            return socket.inet_ntoa(val[4:8]), struct.unpack_from(">H", val, 2)[0]
    return None


def check(src_port=0, timeout=3.0):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.bind(("0.0.0.0", src_port))
    except OSError as e:
        print(f"출발지 포트 {src_port} 를 못 엽니다 ({e}) — 아무 포트나 씁니다")
        s.bind(("0.0.0.0", 0))
    inner = s.getsockname()[1]
    print(f"안쪽 포트 {inner} 에서 내보냅니다\n")

    ok = []
    for host, port in SERVERS:
        try:
            ip = socket.gethostbyname(host)
        except OSError as e:
            print(f"  {host:24} 이름을 못 찾습니다 ({e})")
            continue
        req, tid = _request()
        t0 = time.time()
        try:
            s.sendto(req, (ip, port))
            while time.time() - t0 < timeout:
                data, src = s.recvfrom(2048)
                got = _parse(data, tid)
                if got:
                    rtt = (time.time() - t0) * 1000
                    print(f"  {host:24} 응답  {rtt:5.0f}ms   "
                          f"바깥에서 보이는 주소 {got[0]}:{got[1]}")
                    ok.append((host, port, got, inner))
                    break
        except socket.timeout:
            print(f"  {host:24} 응답 없음 (포트 {port})")
        except OSError as e:
            print(f"  {host:24} 보내기 실패 ({e})")
    s.close()
    return ok, inner


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0, metavar="N",
                    help="보낼 때 쓸 출발지 포트 (예: 5005). 기본은 아무 포트")
    ap.add_argument("--timeout", type=float, default=3.0)
    args = ap.parse_args()

    print("나가는 UDP 가 열려 있는지 봅니다 (STUN)\n")
    ok, inner = check(args.port, args.timeout)

    print()
    if not ok:
        print("판정: 이 망은 임의 포트의 나가는 UDP 를 막는 것으로 보입니다.")
        print("      ESP32 가 공인 서버로 소리를 쏠 수 없습니다.")
        print("      (DNS 가 됐는데 여기서 막혔다면 53 만 열어 둔 망입니다)")
        return 1

    print(f"판정: 나가는 UDP 가 열려 있습니다 ({len(ok)}/{len(SERVERS)} 응답).")
    print("      ESP32 가 공인 서버로 소리를 쏠 수 있습니다.")

    outers = {g[1] for _, _, g, _ in ok}
    if len(outers) > 1:
        print()
        print(f"      다만 NAT 이 서버마다 포트를 다르게 줍니다 {sorted(outers)}.")
        print("      이런 NAT(symmetric)에서는 서버가 '소리가 온 주소 그대로'")
        print("      답해야 명령이 돌아갑니다. doa.py 는 그렇게 돼 있습니다.")
    else:
        outer = outers.pop()
        print(f"      바깥 포트 {outer}, 안쪽 포트 {inner}"
              f"{' — 같습니다' if outer == inner else ' — 다릅니다'}.")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
