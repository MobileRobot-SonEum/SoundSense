#!/usr/bin/env bash
# 새 커밋이 있으면 받아서 서버를 다시 띄웁니다.
#
#   bash deploy/update.sh
#   bash deploy/update.sh --dry-run      받을 게 있는지만 봅니다
#   bash deploy/update.sh --forget       실패 기록을 지우고 다시 시도하게 합니다
#
# 맥 기본 bash 3.2 에서 돕니다. 자동으로 돌리는 법은 deploy/README.md 를 보세요.
#
# 원칙: **돌던 서버를 깨진 코드로 바꾸지 않습니다.**
#   받은 코드가 설치되고 import 되는 것까지 확인한 뒤에만 서버를 바꿉니다.
#   확인에 실패하면 받기 전 커밋으로 되돌립니다. 작업 폴더에 깨진 코드를
#   남기면, 그때는 서버가 살아 있어도 나중에 재시동이나 KeepAlive 가
#   그 코드로 띄웁니다.

set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

BRANCH="${BRANCH:-main}"
PIDFILE=".soundsense.pid"
FAILFILE=".deploy-failed"
LOGDIR="${LOGDIR:-logs}"
LOG_MAX_KB="${LOG_MAX_KB:-20480}"
MODEL="${MODEL:-models/yamnet.tflite}"
WS_PORT="${WS_PORT:-8081}"
WEB_PORT="${WEB_PORT:-8080}"
VENV="${VENV:-.venv}"
SERVICE="${SERVICE:-com.soundsense.server}"

mkdir -p "$LOGDIR"
say() { printf '[%s] %s\n' "$(date '+%H:%M:%S')" "$1"; }

use_launchd() {
  command -v launchctl >/dev/null 2>&1 || return 1
  launchctl print "gui/$(id -u)/$SERVICE" >/dev/null 2>&1
}

# 서버가 실제로 쓰는 로그. launchd 가 띄우면 plist 가 정한 곳입니다.
server_log() {
  if [ -n "${SERVER_LOG:-}" ]; then echo "$SERVER_LOG"
  elif use_launchd; then echo "$HOME/Library/Logs/SoundSense/server.log"
  else echo "$LOGDIR/soundsense.log"; fi
}
LOG=$(server_log)

pick_python() {
  if [ -n "${PY:-}" ]; then echo "$PY"; return; fi
  if [ -x "$VENV/bin/python" ]; then echo "$VENV/bin/python"; return; fi
  if [ -x "$VENV/Scripts/python.exe" ]; then echo "$VENV/Scripts/python.exe"; return; fi
  command -v python3 >/dev/null 2>&1 && { echo python3; return; }
  echo python
}

venv_python() {   # $1 = venv 경로
  [ -x "$1/bin/python" ] && { echo "$1/bin/python"; return; }
  [ -x "$1/Scripts/python.exe" ] && { echo "$1/Scripts/python.exe"; return; }
  return 1
}

make_venv() {     # $1 = 만들 경로
  local base
  base=$(command -v python3 || command -v python) || { say "파이썬이 없습니다"; return 1; }
  rm -rf "$1"
  "$base" -m venv "$1" || { say "venv 생성 실패 ($1)"; return 1; }
  "$(venv_python "$1")" -m pip install -q --upgrade pip >/dev/null 2>&1
}

# 받은 코드가 쓸 만한지 — import 가 되는가
import_ok() {     # $1 = 쓸 파이썬
  "$1" -c "import sys; sys.path.insert(0,'tools'); import doa, soundsense, cry_detect" \
       >>"$LOGDIR/update.log" 2>&1
}

running() {
  use_launchd && return 0            # launchd 가 알아서 살려 둡니다
  [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE" 2>/dev/null)" 2>/dev/null
}

# ── 뜬 뒤에 진짜로 도는지 ──
# import 가 되는 것과 실제로 뜨는 것은 다릅니다. 모델 로드 실패, 포트 충돌,
# run_live 안의 예외는 import 검사를 통과하고 실행할 때 죽습니다.
# launchd 는 그런 서버를 10초마다 영원히 다시 띄웁니다.

HEALTH_SEC="${HEALTH_SEC:-30}"      # 뜰 때까지 기다리는 시간
STABLE_SEC="${STABLE_SEC:-15}"      # 떴다가 바로 죽는지 보는 시간

port_open() {       # $1 = 포트
  if (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; then
    exec 3<&- 2>/dev/null; exec 3>&- 2>/dev/null
    return 0
  fi
  command -v nc >/dev/null 2>&1 && nc -z 127.0.0.1 "$1" >/dev/null 2>&1
}

server_pid() {
  if use_launchd; then
    launchctl print "gui/$(id -u)/$SERVICE" 2>/dev/null \
      | awk '/^[[:space:]]*pid =/ {print $3; exit}'
  else
    cat "$PIDFILE" 2>/dev/null
  fi
}

# 마이크 노드가 안 붙은 것은 실패가 아닙니다. 노드가 꺼져 있을 때 멀쩡한
# 배포를 되돌리면 안 됩니다. 그래서 sensor.ok 나 소리 유무는 보지 않습니다.
http_ok() {
  local body
  body=$(curl -fsS --max-time 3 "http://127.0.0.1:$WEB_PORT/api/cry" 2>/dev/null) || return 1
  case "$body" in
    *'"error"'*) return 1 ;;              # snapshot 이 예외를 냈습니다
    *'"schema"'*) return 0 ;;
    *) return 1 ;;
  esac
}

health_ok() {
  # 반복 횟수가 아니라 **벽시계**로 셉니다. curl 왕복이 1초 가까이 걸릴 때가
  # 있어서, 횟수로 세면 실제로 흐른 시간과 어긋납니다.
  local t0 http_seen=0
  t0=$(date +%s)
  while [ $(( $(date +%s) - t0 )) -lt "$HEALTH_SEC" ]; do
    if http_ok; then
      http_seen=1
      if [ -z "$WS_PORT" ] || [ "$WS_PORT" = "0" ] || port_open "$WS_PORT"; then
        say "응답 확인 ($(( $(date +%s) - t0 ))초)"
        return 0
      fi
      # 웹은 떴는데 WebSocket 이 아직입니다. **기다립니다.**
      # 바로 실패로 보면, 둘을 여는 순서나 간격이 바뀔 때 멀쩡한 버전이
      # 되돌려집니다 (맥 세션 실측: 5초 늦게 여는 정상판이 복귀당함).
    fi
    sleep 1
  done
  if [ "$http_seen" = "1" ]; then
    say "웹은 떴는데 WebSocket $WS_PORT 가 ${HEALTH_SEC}초 동안 안 열렸습니다"
  else
    say "${HEALTH_SEC}초 동안 http://127.0.0.1:$WEB_PORT/api/cry 가 응답하지 않습니다"
  fi
  return 1
}

stable_ok() {
  local p0 p1
  p0=$(server_pid)
  [ -n "$p0" ] || { say "서버 pid 를 못 찾습니다"; return 1; }
  sleep "$STABLE_SEC"
  p1=$(server_pid)
  if [ "$p0" != "$p1" ]; then
    say "떴다가 죽었습니다 (pid $p0 → ${p1:-없음}) — 계속 재시작되는 중입니다"
    return 1
  fi
  http_ok || { say "${STABLE_SEC}초 뒤에 응답이 끊겼습니다"; return 1; }
  say "${STABLE_SEC}초 동안 pid $p1 유지"
  return 0
}

bring_up_and_verify() {
  stop
  start || return 1
  health_ok || return 1
  stable_ok || return 1
  return 0
}

# 로그 굴리기 — launchd 가 연 파일은 mv 해도 계속 그 fd 에 쓰입니다.
# 그래서 복사한 뒤 비웁니다 (copytruncate).
roll_log() {
  [ -f "$LOG" ] || return 0
  local kb
  kb=$(du -k "$LOG" 2>/dev/null | awk '{print $1}')
  [ -n "$kb" ] || return 0
  [ "$kb" -gt "$LOG_MAX_KB" ] || return 0
  say "로그가 ${kb}KB 라 굴립니다 ($LOG)"
  cp -f "$LOG" "$LOG.1" 2>/dev/null && : > "$LOG"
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
      sleep 0.5; i=$((i + 1))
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
  if [ -f "$MODEL" ]; then MODEL_ARG=(--model "$MODEL")
  else say "경고: $MODEL 이 없습니다. 규칙만으로는 웃음소리를 못 거릅니다"; fi
  say "띄웁니다  ws:$WS_PORT  web:$WEB_PORT  ($PYBIN)"
  nohup "$PYBIN" -u tools/doa.py --live --ws "$WS_PORT" --web "$WEB_PORT" \
        ${MODEL_ARG[@]+"${MODEL_ARG[@]}"} >> "$LOG" 2>&1 &
  echo $! > "$PIDFILE"
  sleep 3
  if kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    say "올라왔습니다 (pid $(cat "$PIDFILE"))"
  else
    say "바로 죽었습니다. $LOG 끝부분:"; tail -n 15 "$LOG"; return 1
  fi
}

# ── 실패 기록 ──
# 같은 커밋으로 1분마다 영원히 재시도하지 않게 적어 둡니다.
#
# 두 가지를 구분합니다.
#   코드가 깨짐 (import 실패)  — 다시 해도 같습니다. 바로 기록합니다.
#   설치 실패 (pip)            — 망이 잠깐 끊긴 것일 수 있습니다. 몇 번 더
#                               해 보고 그래도 안 되면 기록합니다.
# 구분하지 않으면 망이 1초 끊긴 탓에 멀쩡한 커밋이 영구 실패로 남습니다.
RETRY_MAX="${RETRY_MAX:-3}"
TRYFILE=".deploy-attempts"

failed_before() { [ -f "$FAILFILE" ] && grep -qx "$1" "$FAILFILE"; }
mark_failed()   { echo "$1" >> "$FAILFILE"; rm -f "$TRYFILE"; }

attempts() {    # $1 = sha → 지금까지 시도 횟수
  [ -f "$TRYFILE" ] || { echo 0; return; }
  local n
  n=$(awk -v s="$1" '$1==s {print $2}' "$TRYFILE" | tail -1)
  [ -n "$n" ] && echo "$n" || echo 0
}

bump_attempt() {    # $1 = sha → 횟수를 올리고 새 값을 냅니다
  local n
  n=$(( $(attempts "$1") + 1 ))
  # 커밋이 바뀌면 옛 기록은 쓸모없으니 파일을 통째로 새로 씁니다
  printf '%s %s\n' "$1" "$n" > "$TRYFILE"
  echo "$n"
}

# 설치가 실패했을 때 — 몇 번째인지 보고 기록할지 정합니다
soft_fail() {   # $1 = sha, $2 = 무엇이 실패했나
  local n
  n=$(bump_attempt "$1")
  if [ "$n" -ge "$RETRY_MAX" ]; then
    say "$2 가 $n 번 실패했습니다. 이 커밋은 더 시도하지 않습니다"
    mark_failed "$1"
  else
    say "$2 실패 ($n/$RETRY_MAX) — 망 문제일 수 있어 다음 번에 다시 해 봅니다"
  fi
}

if [ "${1:-}" = "--forget" ]; then
  rm -f "$FAILFILE"; say "실패 기록을 지웠습니다"; exit 0
fi

# ── 받을 게 있나 ──
if ! git fetch --quiet origin "$BRANCH" 2>/dev/null; then
  say "git fetch 실패 — 망을 확인하세요. 돌던 서버는 그대로 둡니다"
  exit 1
fi

LOCAL=$(git rev-parse HEAD)
REMOTE=$(git rev-parse "origin/$BRANCH")

if [ "${1:-}" = "--dry-run" ]; then
  if [ "$LOCAL" = "$REMOTE" ]; then say "최신입니다 ($(git rev-parse --short HEAD))"
  else say "받을 게 있습니다: $(git log --oneline "HEAD..origin/$BRANCH" | wc -l | tr -d ' ')개"; fi
  failed_before "$REMOTE" && say "⚠️ 그 커밋은 전에 실패했습니다. --forget 으로 다시 시도"
  use_launchd && say "launchd 작업 $SERVICE 로 돕니다" || say "직접 띄우는 방식입니다"
  say "서버 로그 $LOG"
  exit 0
fi

if [ "$LOCAL" = "$REMOTE" ]; then
  running && exit 0
  say "커밋은 최신인데 서버가 죽어 있습니다"
  venv_python "$VENV" >/dev/null 2>&1 || make_venv "$VENV" || exit 1
  # 되돌릴 데가 없습니다 (코드가 이미 최신). 확인만 하고 알려 줍니다.
  start && health_ok && exit 0
  say "서버가 안 뜹니다 — 받을 코드는 없습니다. 사람이 봐야 합니다"
  exit 1
fi

# 전에 실패한 커밋이면 받지 않습니다. 1분마다 같은 실패를 반복하지 않게.
if failed_before "$REMOTE"; then
  exit 0
fi

if ! git diff --quiet || ! git diff --cached --quiet; then
  say "로컬에 커밋 안 된 변경이 있어 멈춥니다. git status 를 보세요"
  exit 1
fi

BEFORE=$(git rev-parse HEAD)
say "새 커밋 $(git log --oneline "HEAD..origin/$BRANCH" | wc -l | tr -d ' ')개를 받습니다"
git log --oneline "HEAD..origin/$BRANCH" | sed 's/^/        /'

REQ_BEFORE=$(git rev-parse "HEAD:requirements.txt" 2>/dev/null || echo none)
if ! git merge --ff-only "origin/$BRANCH"; then
  say "빨리감기가 안 됩니다 (갈라졌습니다). 사람이 봐야 합니다"
  exit 1
fi
AFTER=$(git rev-parse HEAD)
REQ_AFTER=$(git rev-parse "HEAD:requirements.txt" 2>/dev/null || echo none)

# merge 가 성공했는데 HEAD 가 그대로일 수 있습니다. 지금 브랜치가 $BRANCH 가
# 아니고 그보다 앞서 있으면 "Already up to date" 로 성공합니다. 그때 재시작하면
# 1분마다 서버를 껐다 켭니다.
if [ "$BEFORE" = "$AFTER" ]; then
  say "받을 게 있다고 나왔지만 HEAD 가 안 움직였습니다 — 재시작하지 않습니다"
  say "  지금 브랜치 $(git rev-parse --abbrev-ref HEAD), 따라가는 브랜치 $BRANCH"
  say "  git checkout $BRANCH 로 맞추세요"
  if ! running; then
    venv_python "$VENV" >/dev/null 2>&1 || make_venv "$VENV"
    start && health_ok || say "서버가 안 뜹니다 — 사람이 봐야 합니다"
  fi
  exit 0
fi

# ── 검사 ──  실패하면 받기 전으로 되돌립니다
# 받기 전으로 되돌립니다. hard=1 이면 '코드가 깨졌다'로 바로 기록하고,
# hard=0 이면 설치 실패로 보고 몇 번 더 시도하게 둡니다.
revert() {      # $1 = hard(1) 인지, $2 = 무엇이 실패했나
  say "$BEFORE 로 되돌립니다"
  git reset --hard --quiet "$BEFORE"
  if [ "$1" = "1" ]; then
    mark_failed "$AFTER"
    say "$AFTER 를 실패로 적었습니다. 고친 커밋이 올라오면 다시 시도합니다"
  else
    soft_fail "$AFTER" "$2"
  fi
}

if [ "$REQ_BEFORE" != "$REQ_AFTER" ]; then
  # 설치는 git 으로 안 되돌아갑니다. 새 venv 에서 확인한 뒤 바꿉니다.
  say "requirements.txt 가 바뀌어 새 venv 에서 확인합니다"
  if ! make_venv "$VENV.new"; then revert 0 "venv 생성"; exit 1; fi
  NEWPY=$(venv_python "$VENV.new")
  if ! "$NEWPY" -m pip install -q -r requirements.txt; then
    rm -rf "$VENV.new"; revert 0 "패키지 설치"; exit 1
  fi
  if ! import_ok "$NEWPY"; then
    say "새 venv 에서 import 되지 않습니다"; tail -n 15 "$LOGDIR/update.log"
    rm -rf "$VENV.new"; revert 1; exit 1
  fi
  say "확인됐습니다. venv 를 바꿉니다"
  # .venv.old 는 **여기서 지우지 않습니다.** 실행 확인이 끝나야 지웁니다.
  # 되돌릴 때 이전 코드가 이전 패키지로 돌아야 하니까요.
  rm -rf "$VENV.old" && mv "$VENV" "$VENV.old" 2>/dev/null
  mv "$VENV.new" "$VENV" || { revert 0 "venv 교체"; exit 1; }
  VENV_SWAPPED=1
else
  venv_python "$VENV" >/dev/null 2>&1 || make_venv "$VENV" \
    || { revert 0 "venv 생성"; exit 1; }
  if ! import_ok "$(pick_python)"; then
    say "받은 코드가 import 되지 않습니다"; tail -n 15 "$LOGDIR/update.log"
    revert 1; exit 1
  fi
fi
# ── 새 코드로 띄워 보고, 안 되면 되던 버전으로 돌아갑니다 ──
if bring_up_and_verify; then
  rm -f "$TRYFILE"
  [ "${VENV_SWAPPED:-0}" = "1" ] && rm -rf "$VENV.old"
  say "배포 완료  $(git rev-parse --short HEAD)"
  exit 0
fi

say "새 코드가 제대로 안 뜹니다. 되던 버전으로 돌아갑니다"
say "서버 로그 $LOG 끝부분:"
tail -n 20 "$LOG" 2>/dev/null | sed 's/^/        /'

git reset --hard --quiet "$BEFORE"
if [ "${VENV_SWAPPED:-0}" = "1" ] && [ -d "$VENV.old" ]; then
  say "venv 도 되돌립니다"
  rm -rf "$VENV.broken" && mv "$VENV" "$VENV.broken" 2>/dev/null
  mv "$VENV.old" "$VENV" && rm -rf "$VENV.broken"
fi
mark_failed "$AFTER"
say "$AFTER 를 실패로 적었습니다"

# 이전 버전으로 한 번만 다시 확인합니다. 이것도 실패하면 반복하지 않고
# 로그만 남깁니다 — 1분마다 서버를 껐다 켜는 게 더 나쁩니다.
if bring_up_and_verify; then
  say "이전 버전 $(git rev-parse --short HEAD) 로 돌아왔습니다"
  exit 1
fi
say "⚠️ 이전 버전도 안 뜹니다. 더 시도하지 않습니다 — 사람이 봐야 합니다"
say "    $LOG 와 $LOGDIR/update.log 를 보세요"
exit 1
