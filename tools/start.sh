#!/bin/sh
# 컨테이너가 켜질 때 부르는 파일. 붙인 옵션은 그대로 doa.py 로 간다.
# NODE_KEY 가 있을 때만 집 밖의 노드를 받는 중계기(node_ws.py)를 같이 켠다.
# 중계기가 죽어도 doa.py 는 계속 돌고, 중계기는 10초 뒤 다시 켜진다.
if [ -n "${NODE_KEY:-}" ]; then
  (while :; do
    python -u tools/node_ws.py --port 8082 --udp 5005
    echo "[노드WS] 중계기가 꺼져 10초 뒤 다시 켭니다"
    sleep 10
  done) &
fi
unset NODE_KEY
exec python -u tools/doa.py "$@"
