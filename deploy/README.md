# 자동 갱신

`git push` 하면 서버가 새 코드를 받아 다시 뜨게 합니다.

```
bash deploy/update.sh              받을 게 있으면 받고 다시 띄움
bash deploy/update.sh --dry-run    받을 게 있는지만 확인
```

받을 게 없고 서버가 돌고 있으면 아무것도 안 하고 끝납니다. 1분마다 돌려도 됩니다.

## 작업을 둘로 나눕니다

launchd 는 작업이 끝날 때 같은 프로세스 그룹에 남은 프로세스를 정리합니다. 그래서 갱신 작업 안에서 `nohup` 으로 서버를 띄우면 **스크립트가 끝날 때 서버도 같이 죽습니다.**

| 작업 | 무엇 | 언제 |
|---|---|---|
| `com.soundsense.server` | 서버 본체 | `KeepAlive`, 죽으면 다시 뜸 |
| `com.soundsense.update` | 새 커밋 받기 | `StartInterval` 60초 |

갱신 작업은 코드를 받은 뒤 `launchctl kickstart -k` 로 서버 작업을 재시작합니다. PID 파일을 쓰지 않습니다.

launchd 작업이 없으면 `update.sh` 가 `nohup` 으로 직접 띄우고 PID 파일로 관리합니다. 손으로 돌릴 때는 그쪽입니다.

## 맥에 등록하기

```
git clone -b deploy https://github.com/MobileRobot-SonEum/SoundSense.git ~/SoundSense
cd ~/SoundSense
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
curl -o models/yamnet.tflite https://storage.googleapis.com/mediapipe-models/audio_classifier/yamnet/float32/1/yamnet.tflite
mkdir -p ~/Library/Logs/SoundSense
```

plist 두 개를 복사하면서 `__HOME__` 을 홈 경로로 바꿉니다.

```
for f in server update; do
  sed "s#__HOME__#$HOME#g" deploy/launchd/com.soundsense.$f.plist \
    > ~/Library/LaunchAgents/com.soundsense.$f.plist
done
launchctl load ~/Library/LaunchAgents/com.soundsense.server.plist
launchctl load ~/Library/LaunchAgents/com.soundsense.update.plist
```

확인

```
launchctl list | grep soundsense
tail -f ~/Library/Logs/SoundSense/server.log
```

끄기

```
launchctl unload ~/Library/LaunchAgents/com.soundsense.update.plist
launchctl unload ~/Library/LaunchAgents/com.soundsense.server.plist
```

## 파이썬

맥의 Homebrew 파이썬은 `EXTERNALLY-MANAGED` 라 `pip install` 이 거부됩니다(PEP 668). `update.sh` 가 저장소 안에 `.venv` 를 만들어 씁니다. 없으면 만들고, 있으면 그걸 씁니다.

`PY` 로 직접 지정할 수도 있습니다.

## 환경변수

| 이름 | 기본값 | 무엇 |
|---|---|---|
| `BRANCH` | `main` | 따라갈 브랜치 |
| `WS_PORT` | `8081` | WebSocket |
| `WEB_PORT` | `8080` | 대시보드. 맥에서 8080 이 차 있으면 `18080` |
| `MODEL` | `models/yamnet.tflite` | YAMNet |
| `VENV` | `.venv` | 가상환경 경로 |
| `PY` | 자동 | 파이썬. 지정하면 venv 보다 우선 |
| `SERVICE` | `com.soundsense.server` | 재시작할 launchd 작업 |
| `LOGDIR` | `logs` | 직접 띄울 때 로그 폴더 |
| `LOG_MAX_KB` | `20480` | 이보다 커지면 한 번 굴립니다 |
| `RETRY_MAX` | `3` | 설치 실패를 몇 번까지 다시 해 볼지 |
| `SERVER_LOG` | 자동 | 서버가 쓰는 로그. launchd 면 `~/Library/Logs/SoundSense/server.log` |

launchd 로 쓸 때는 plist 의 `EnvironmentVariables` 에 넣으세요. `PATH` 도 넣어야 합니다. launchd 는 로그인 셸의 PATH 를 물려받지 않아서 `git` 과 `python3` 를 못 찾습니다.

## 배포 전용 브랜치

`main` 을 그대로 따라가면 **올리는 즉시 서버에서 실행됩니다.** 쓰기 권한자가 여럿이고 `main` 보호가 없으면 위험합니다.

`deploy` 브랜치를 따로 두고 그걸 따라가는 쪽을 권합니다. plist 예시에 `BRANCH=deploy` 로 넣어 뒀습니다.

```
git checkout -b deploy
git push -u origin deploy
```

**clone 할 때 `-b deploy` 를 빼면 안 됩니다.** `main` 에 떨어진 채로 `deploy` 를 따라가면, `main` 이 앞서 있을 때 `merge --ff-only` 가 "Already up to date" 로 성공해서 1분마다 서버를 껐다 켭니다. 스크립트가 HEAD 가 안 움직인 것을 보고 막지만, 처음부터 맞춰 두는 게 낫습니다.

올릴 준비가 되면

```
git checkout deploy && git merge --ff-only main && git push
```

## 멈추는 경우

멈출 때는 **돌던 서버를 그대로 둡니다.** 멀쩡히 돌던 것을 죽이고 깨진 코드로 띄우지 않습니다.

| 메시지 | 뜻 |
|---|---|
| `로컬에 커밋 안 된 변경이 있어 멈춥니다` | 서버에서 직접 고친 게 있습니다 |
| `빨리감기가 안 됩니다` | 갈라졌습니다. 사람이 봐야 합니다 |
| `git fetch 실패` | 망 문제 |
| `설치 실패 (n/3)` | 망 문제일 수 있어 다음 번에 다시 합니다 |
| `n 번 실패했습니다` | 그래도 안 돼서 이 커밋은 접었습니다 |
| `받은 코드가 import 되지 않습니다` | 새 코드가 깨졌습니다 |
| `HEAD 가 안 움직였습니다` | 지금 브랜치가 따라가는 브랜치와 다릅니다 |

검사에 실패하면 **받기 전 커밋으로 되돌립니다.** 작업 폴더에 깨진 코드를 남기면, 그때는 서버가 살아 있어도 나중에 재시동이나 `KeepAlive` 가 그 코드로 띄웁니다.

실패를 두 가지로 나눕니다.

| 무엇 | 어떻게 |
|---|---|
| 코드가 깨짐 (`import` 실패) | 바로 `.deploy-failed` 에 적고 다시 시도하지 않습니다 |
| 설치 실패 (`pip`, venv) | 망이 잠깐 끊긴 것일 수 있어 `RETRY_MAX` (기본 3) 번까지 다시 해 봅니다 |

구분하지 않으면 망이 1초 끊긴 탓에 멀쩡한 커밋이 영구 실패로 남습니다.

고친 커밋이 올라오면 SHA 가 달라서 자동으로 다시 갑니다. 같은 커밋을 다시 시도하게 하려면

```
bash deploy/update.sh --forget
```

`requirements.txt` 가 바뀌면 **새 venv 에서 설치와 import 를 확인한 뒤 교체합니다.** 설치는 `git reset` 으로 안 되돌아갑니다.

## 한 번에 한 대만

`doa.py` 는 UDP 5005 를 잡고, 노드에 "서버 여기 있다"를 브로드캐스트합니다. **두 대에서 동시에 켜면 노드가 두 서버를 오갑니다.** 맥에서 켜기 전에 다른 쪽을 끄세요.
