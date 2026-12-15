#!/usr/bin/env bash
# 새 커밋이 있으면 받아서 서버를 다시 띄웁니다.
#
# 1분마다 돌려도 됩니다. 받을 게 없으면 아무것도 안 하고 끝납니다.
# 서버가 죽어 있으면 커밋이 없어도 다시 띄웁니다.
#
#   bash deploy/update.sh
#   bash deploy/update.sh --dry-run      받을 게 있는지만 봅니다
#
# 자동으로 돌리는 법은 deploy/README.md 를 보세요.

set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

BRANCH="${BRANCH:-main}"
PIDFILE=".soundsense.pid"
LOGDIR="logs"
LOG="$LOGDIR/soundsense.log"
MODEL="${MODEL:-models/yamnet.tflite}"
WS_PORT="${WS_PORT:-8081}"
WEB_PORT="${WEB_PORT:-8080}"
PY="${PY:-python3}"

say() { printf '[%s] %s\n' "$(date '+%H:%M:%S')" "$1"; }

running() {
  [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE" 2>/dev/null)" 2>/dev/null
}

stop() {
  if running; then
    local pid; pid=$(cat "$PIDFILE")
    say "멈춥니다 (pid $pid)"
    kill "$pid" 2>/dev/null
    for _ in $(seq 1 20); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.5
    done
    kill -0 "$pid" 2>/dev/null && { say "안 죽어서 강제 종료"; kill -9 "$pid" 2>/dev/null; }
  fi
  rm -f "$PIDFILE"
}

start() {
  mkdir -p "$LOGDIR"
  if [ ! -f "$MODEL" ]; then
    # 모델이 없어도 돕니다. 다만 규칙만으로는 웃음소리를 못 거릅니다.
    say "경고: $MODEL 이 없습니다. README 의 주소로 받으세요"
    MODEL_ARG=()
  else
    MODEL_ARG=(--model "$MODEL")
  fi
  say "띄웁니다  ws:$WS_PORT  web:$WEB_PORT"
  nohup "$PY" -u tools/doa.py --live --ws "$WS_PORT" --web "$WEB_PORT" \
        "${MODEL_ARG[@]}" >> "$LOG" 2>&1 &
  echo $! > "$PIDFILE"
  sleep 3
  if running; then
    say "올라왔습니다 (pid $(cat "$PIDFILE"))"
  else
    say "바로 죽었습니다. $LOG 끝부분:"
    tail -n 15 "$LOG"
    return 1
  fi
}

# ── 받을 게 있나 ──
if ! git fetch --quiet origin "$BRANCH" 2>/dev/null; then
  say "git fetch 실패 — 망을 확인하세요. 돌던 서버는 그대로 둡니다"
  exit 1
fi

LOCAL=$(git rev-parse HEAD)
REMOTE=$(git rev-parse "origin/$BRANCH")

if [ "$1" = "--dry-run" ] 2>/dev/null; then
  if [ "$LOCAL" = "$REMOTE" ]; then say "최신입니다 ($(git rev-parse --short HEAD))"
  else say "받을 게 있습니다: $(git log --oneline "HEAD..origin/$BRANCH" | wc -l)개"; fi
  exit 0
fi

if [ "$LOCAL" = "$REMOTE" ]; then
  if running; then
    exit 0                      # 할 일 없음. 조용히 끝냅니다
  fi
  say "커밋은 최신인데 서버가 죽어 있습니다"
  start
  exit $?
fi

# 로컬에 커밋 안 된 변경이 있으면 덮지 않습니다.
# 서버에서 직접 고친 게 있을 수 있고, 그걸 말없이 날리면 안 됩니다.
if ! git diff --quiet || ! git diff --cached --quiet; then
  say "로컬에 커밋 안 된 변경이 있어 멈춥니다. git status 를 보세요"
  exit 1
fi

say "새 커밋 $(git log --oneline "HEAD..origin/$BRANCH" | wc -l)개를 받습니다"
git log --oneline "HEAD..origin/$BRANCH" | sed 's/^/        /'

REQ_BEFORE=$(git rev-parse HEAD:requirements.txt 2>/dev/null || echo none)
if ! git merge --ff-only "origin/$BRANCH"; then
  say "빨리감기가 안 됩니다 (갈라졌습니다). 사람이 봐야 합니다"
  exit 1
fi
REQ_AFTER=$(git rev-parse HEAD:requirements.txt 2>/dev/null || echo none)

if [ "$REQ_BEFORE" != "$REQ_AFTER" ]; then
  say "requirements.txt 가 바뀌어 다시 설치합니다"
  "$PY" -m pip install -q -r requirements.txt || say "설치 실패 — 그래도 띄워 봅니다"
fi

stop
start
