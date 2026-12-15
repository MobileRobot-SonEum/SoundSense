# 자동 갱신

`git push` 하면 서버가 새 코드를 받아 다시 뜨게 합니다.

```
bash deploy/update.sh              받을 게 있으면 받고 다시 띄움
bash deploy/update.sh --dry-run    받을 게 있는지만 확인
```

받을 게 없고 서버가 돌고 있으면 아무것도 안 하고 끝납니다. 1분마다 돌려도 됩니다.
서버가 죽어 있으면 새 커밋이 없어도 다시 띄웁니다.

## 맥에서 1분마다 (launchd)

`~/Library/LaunchAgents/com.soundsense.update.plist`

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.soundsense.update</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>/Users/사용자이름/SoundSense/deploy/update.sh</string>
  </array>
  <key>StartInterval</key><integer>60</integer>
  <key>StandardOutPath</key><string>/Users/사용자이름/SoundSense/logs/update.log</string>
  <key>StandardErrorPath</key><string>/Users/사용자이름/SoundSense/logs/update.log</string>
  <key>WorkingDirectory</key><string>/Users/사용자이름/SoundSense</string>
</dict>
</plist>
```

```
launchctl load ~/Library/LaunchAgents/com.soundsense.update.plist
launchctl list | grep soundsense
```

끄기

```
launchctl unload ~/Library/LaunchAgents/com.soundsense.update.plist
```

## 환경변수

| 이름 | 기본값 | 무엇 |
|---|---|---|
| `BRANCH` | `main` | 따라갈 브랜치 |
| `WS_PORT` | `8081` | WebSocket |
| `WEB_PORT` | `8080` | 대시보드. 맥에서 8080 이 차 있으면 `18080` 처럼 바꾸세요 |
| `MODEL` | `models/yamnet.tflite` | YAMNet |
| `PY` | `python3` | 파이썬 |

```
WEB_PORT=18080 bash deploy/update.sh
```

launchd 로 쓸 때는 plist 의 `EnvironmentVariables` 에 넣으세요.

## 멈추는 경우

| 메시지 | 뜻 |
|---|---|
| `로컬에 커밋 안 된 변경이 있어 멈춥니다` | 서버에서 직접 고친 게 있습니다. 말없이 날리지 않습니다 |
| `빨리감기가 안 됩니다` | 갈라졌습니다. 사람이 봐야 합니다 |
| `git fetch 실패` | 망 문제. 돌던 서버는 그대로 둡니다 |

## 한 번에 한 대만

`doa.py` 는 UDP 5005 를 잡고, 노드에 "서버 여기 있다"를 브로드캐스트합니다.
**두 대에서 동시에 켜면 노드가 두 서버를 오갑니다.** 맥에서 켜기 전에 다른 쪽을 끄세요.
