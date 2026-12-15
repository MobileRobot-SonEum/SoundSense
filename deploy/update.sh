#!/usr/bin/env bash
# 새 커밋이 있으면 받아서 서버를 다시 띄웁니다.
#
#   bash deploy/update.sh
#   bash deploy/update.sh --dry-run      받을 게 있는지만 봅니다
#
# 맥 기본 bash 3.2 에서 돕니다. 자동으로 돌리는 법은 deploy/README.md 를 보세요.
#
# 서버를 띄우는 방식이 두 가지입니다.
#   launchd 작업이 등록돼 있으면  launchctl kickstart -k 로 재시작합니다.
#   없으면                       nohup 으로 직접 띄우고 PID 파일로 관리합니다.
# launchd 는 작업이 끝날 때 같은 프로세스 그룹을 정리하므로, 이 스크립트가
# launchd 작업으로 돌면서 nohup 으로 서버를 띄우면 서버가 같이 죽습니다.

set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

BRANCH="${BRANCH:-main}"
PIDFILE=".soundsense.pid"
LOGDIR="${LOGDIR:-logs}"
LOG="$LOGDIR/soundsense.log"
LOG_MAX_KB="${LOG_MAX_KB:-20480}"           # 20MB 넘으면 한 번 굴립니다
MODEL="${MODEL:-models/yamnet.tflite}"
WS_PORT="${WS_PORT:-8081}"
WEB_PORT="${WEB_PORT:-8080}"
VENV="${VENV:-.venv}"
SERVICE="${SERVICE:-com.soundsense.server}"  # launchd 작업 이름. 없으면 직접 띄웁니다

mkdir -p "$LOGDIR"

say() { printf '[%s] %s\n' "$(date '+%H:%M:%S')" "$1"; }

# ── 파이썬 ──
# 맥의 Homebrew 파이썬은 EXTERNALLY-MANAGED 라 pip install 이 거부됩니다
# (PEP 668). 그래서 저장소 안에 .venv 를 만들어 씁니다.
pick_python() {
  if [ -n "${PY:-}" ]; then echo "$PY"; return; fi
  if [ -x "$VENV/bin/python" ]; then echo "$VENV/bin/python"; return; fi
  if [ -x "$VENV/Scripts/python.exe" ]; then echo "$VENV/Scripts/python.exe"; return; fi
  command -v python3 >/dev/null 2>&1 && { echo python3; return; }
  echo python
}

ensure_venv() {
  [ -x "$VENV/bin/python" ] && return 0
  [ -x "$VENV/Scripts/python.exe" ] && return 0
  local base
  base=$(command -v python3 || command -v python) || {
    say "파이썬이 없습니다"; return 1; }
  say "$VENV 를 만듭니다"
  "$base" -m venv "$VENV" || { say "venv 생성 실패"; return 1; }
  "$(pick_python)" -m pip install -q --upgrade pip
}

# ── launchd 를 쓰는가 ──
use_launchd() {
  command -v launchctl >/dev/null 2>&1 || return 1
  launchctl print "gui/$(id -u)/$SERVICE" >/dev/null 2>&1
}

running() {
  if use_launchd; then return 0; fi          # launchd 가 알아서 살려 둡니다
  [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE" 2>/dev/null)" 2>/dev/null
}

roll_log() {
  [ -f "$LOG" ] || return 0
  local kb
  kb=$(du -k "$LOG" 2>/dev/null | awk '{print $1}')
  [ -n "$kb" ] && [ "$kb" -gt "$LOG_MAX_KB" ] && {
    say "로그가 ${kb}KB 라 굴립니다"
    mv -f "$LOG" "$LOG.1"
  }
  return 0
}

stop() {
  use_launchd && return 0
  if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE" 2>/dev/null)" 2>/dev/null; then
    pid=$(cat "$PIDFILE")
    say "멈춥니다 (pid $pid)"
    kill "$pid" 2>/dev/null
    i=0
    while [ $i -lt 20 ]; do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.5
      i=$((i + 1))
    done
    kill -0 "$pid" 2>/dev/null && { say "안 죽어서 강제 종료"; kill -9 "$pid" 2>/dev/null; }
  fi
  rm -f "$PIDFILE"
}

start() {
  roll_log
  if use_launchd; then
    say "launchd 작업 $SERVICE 를 재시작합니다"
    launchctl kickstart -k "gui/$(id -u)/$SERVICE"
    return $?
  fi

  PYBIN=$(pick_python)
  MODEL_ARG=()
  if [ -f "$MODEL" ]; then
    MODEL_ARG=(--model "$MODEL")
  else
    say "경고: $MODEL 이 없습니다. 규칙만으로는 웃음소리를 못 거릅니다"
  fi

  say "띄웁니다  ws:$WS_PORT  web:$WEB_PORT  ($PYBIN)"
  # bash 3.2 는 빈 배열 "${A[@]}" 를 set -u 아래서 미정의로 봅니다.
  nohup "$PYBIN" -u tools/doa.py --live --ws "$WS_PORT" --web "$WEB_PORT" \
        ${MODEL_ARG[@]+"${MODEL_ARG[@]}"} >> "$LOG" 2>&1 &
  echo $! > "$PIDFILE"
  sleep 3
  if kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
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

# set -u 아래서 인자 없이 "$1" 을 읽으면 죽습니다. launchd 가 그렇게 부릅니다.
if [ "${1:-}" = "--dry-run" ]; then
  if [ "$LOCAL" = "$REMOTE" ]; then
    say "최신입니다 ($(git rev-parse --short HEAD))"
  else
    say "받을 게 있습니다: $(git log --oneline "HEAD..origin/$BRANCH" | wc -l | tr -d ' ')개"
  fi
  use_launchd && say "launchd 작업 $SERVICE 로 돕니다" || say "직접 띄우는 방식입니다"
  exit 0
fi

if [ "$LOCAL" = "$REMOTE" ]; then
  running && exit 0                  # 할 일 없음. 조용히 끝냅니다
  say "커밋은 최신인데 서버가 죽어 있습니다"
  ensure_venv && start
  exit $?
fi

# 로컬에 커밋 안 된 변경이 있으면 덮지 않습니다.
# 서버에서 직접 고친 게 있을 수 있고, 그걸 말없이 날리면 안 됩니다.
if ! git diff --quiet || ! git diff --cached --quiet; then
  say "로컬에 커밋 안 된 변경이 있어 멈춥니다. git status 를 보세요"
  exit 1
fi

say "새 커밋 $(git log --oneline "HEAD..origin/$BRANCH" | wc -l | tr -d ' ')개를 받습니다"
git log --oneline "HEAD..origin/$BRANCH" | sed 's/^/        /'

REQ_BEFORE=$(git rev-parse "HEAD:requirements.txt" 2>/dev/null || echo none)
if ! git merge --ff-only "origin/$BRANCH"; then
  say "빨리감기가 안 됩니다 (갈라졌습니다). 사람이 봐야 합니다"
  exit 1
fi
REQ_AFTER=$(git rev-parse "HEAD:requirements.txt" 2>/dev/null || echo none)

ensure_venv || { say "venv 를 못 만들어 멈춥니다. 돌던 서버는 그대로 둡니다"; exit 1; }
PYBIN=$(pick_python)

if [ "$REQ_BEFORE" != "$REQ_AFTER" ]; then
  say "requirements.txt 가 바뀌어 다시 설치합니다"
  if ! "$PYBIN" -m pip install -q -r requirements.txt; then
    say "설치 실패 — 돌던 서버를 그대로 둡니다. 사람이 봐야 합니다"
    exit 1
  fi
fi

# 받은 코드가 import 라도 되는지 보고 나서 바꿉니다. 안 그러면 멀쩡히 돌던
# 서버를 죽이고 깨진 코드로 띄우게 됩니다.
if ! "$PYBIN" -c "import sys; sys.path.insert(0, 'tools'); import doa, soundsense, cry_detect" 2>>"$LOG"; then
  say "받은 코드가 import 되지 않습니다 — 돌던 서버를 그대로 둡니다"
  say "$LOG 끝부분:"
  tail -n 15 "$LOG"
  exit 1
fi

stop
start
