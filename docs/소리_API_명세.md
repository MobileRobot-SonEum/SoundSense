# SoundSense API 명세

울음 방향 인식 서버
담당: 박기용 (소리)
적용 버전: `kinder.cry.v2`
작성일: 2026-12-15

## 1. 범위

SoundSense 는 **센서**입니다. 울음이 있는지, 어느 쪽인지, 가까운지 먼지를 알려 줍니다.

하지 않는 것

```
로봇을 돌리거나 움직이지 않음
무엇을 할지 정하지 않음
먼저 연결을 걸지 않음
```

판단 근거를 같이 내려보내므로 받는 쪽이 자기 기준으로 다시 판단할 수 있습니다.

```
마이크 어레이 → SoundSense (노트북)
                     ▲
                     │ temi 앱이 붙습니다
                temi 안드로이드 앱
```

temi 앱은 연결 두 개를 들고 있게 됩니다.

| 연결 | 상대 | 오가는 것 |
|---|---|---|
| `/ws/robot` | RuleEngine 8000 | 로봇 명령을 받음 |
| `/ws/cry` | SoundSense 8081 | 울음 정보를 받음 |

둘을 나눈 이유: 울음 정보와 로봇 명령이 섞이지 않습니다. 앱이 울음을 받아서 스스로 판단하거나, RuleEngine 에 물어보거나 고를 수 있습니다.

마이크와 SoundSense 사이는 내부 구현입니다. `node_firmware/README_어레이.md` 를 보십시오.

## 2. 공통 규칙

주소

```
ws://<서버>:8081/ws/cry      실시간
http://<서버>:8080/api/cry   한 번만
```

**포트는 어디에 띄우느냐에 따라 다릅니다.** 컨테이너로 돌리면 바깥 포트가 바뀝니다. 지금 돌고 있는 곳은 이렇습니다.

| 어디 | 대시보드와 `/api/cry` | WebSocket | 노드 소리 |
|---|---|---|---|
| 노트북 (윈도우) | 8080 | 8081 | UDP 5005 |
| 맥미니 (Docker) | **20000** | 8081 | UDP 5005 |

주소를 코드에 박지 말고 설정으로 빼십시오.

좌표: 로봇 정면이 0도, 오른쪽이 +, 범위 -180 ~ +180

시각: 유닉스 초(소수점 포함)

문자: UTF-8, JSON

빠진 값: 필드를 생략하지 않고 `null` 로 보냅니다

temi 의 `turnBy` 는 양수가 반시계입니다. 돌릴 때는 `-theta` 를 넣으십시오. SoundSense 는 회전값을 계산해 주지 않습니다.

## 3. WebSocket

### 붙기

```
ws://<노트북>:8081/ws/cry
```

경로가 다르면 코드 1008 로 닫습니다.

붙자마자 현재 상태를 한 번 받습니다. 그래야 다음 울음까지 아무것도 모르는 채로 기다리지 않습니다.

### 받는 시점

| 시점 | `cry.phase` |
|---|---|
| 붙었을 때 | 마지막 울음의 phase, 없으면 `cry` 가 `null` |
| 울음 확정 | `final` |
| 울고 있는 동안 | `track` |
| 울음 끊김 | `end` |

`track` 은 **같은 `event_id` 와 `started` 를 유지**하고 `updated`, `theta`, `conf` 만 바뀝니다. 알림을 새로 띄우지 말고 하나를 갱신하십시오.

갱신 주기는 약 1초입니다. 울음을 한 번 잡을 때마다 판별기를 초기화하고 YAMNet 이 다시 판단할 때까지 그만큼 걸립니다. 0.25초마다 갱신하는 것이 목표였지만 아직입니다.

조용할 때는 아무것도 보내지 않습니다.

### 끊김 확인

15초마다 WebSocket 핑이 나갑니다. 라이브러리가 자동으로 처리하므로 앱에서 따로 할 일은 없습니다. 30초 안에 핑도 메시지도 없으면 끊어진 것으로 보고 다시 붙으십시오.

### 보내는 것

없습니다. 앱이 무엇을 보내도 무시합니다. 연결을 열어 두는 용도입니다.

## 4. 메시지

WebSocket 메시지와 `GET /api/cry` 응답이 같은 모양입니다.

```json
{
  "schema":  "kinder.cry.v2",
  "server":  "SoundSense",
  "now":     1797320455.8,
  "crying":  true,
  "cry": {
    "event_id":  "cry_1797320450_9",
    "phase":     "final",
    "started":   1797320450.412,
    "updated":   1797320455.6,
    "duration":  5.2,

    "score":     0.86,
    "yamnet":    0.41,

    "theta":     39.8,
    "side":      "오른쪽",
    "conf":      0.72,
    "width_deg": 50.0,

    "dist":      "unknown",
    "dist_conf": 0.0,
    "spl_est":   null,
    "sharpness": null,

    "warn":      []
  },
  "sensor": {
    "ok":              true,
    "last_audio_sec":  0.1,
    "calibrated":      true,
    "peak_pct":        18.31,
    "model":           "mediapipe",
    "noise_ready":     true,
    "model_err":       null
  }
}
```

### 최상위

| 이름 | 형 | 뜻 |
|---|---|---|
| `schema` | string | 고정 `kinder.cry.v2`. 받는 쪽은 이 값으로 갈라 읽습니다 |
| `server` | string | 고정 `SoundSense` |
| `now` | float | 메시지를 만든 시각 |
| `crying` | bool | **지금** 울고 있는지. 마지막 판정에서 10초 안이면 `true` |
| `cry` | object | 지금 울음, 또는 마지막으로 끝난 울음. 한 번도 없었으면 `null` |
| `sensor` | object | SoundSense 자신의 상태 |

`crying` 이 `false` 일 때 `cry` 는 과거 기록입니다. 지금 울고 있는지는 **반드시 `crying` 으로** 판단하십시오.

`crying` 은 마지막으로 울음이라고 본 시각에서 **10초 동안 `true` 로 머뭅니다.** 판별은 40ms 창마다 계속 돌지만, 창 하나의 결과를 그대로 내보내면 몇십 ms 만 서 있어서 주기적으로 물어보는 쪽이 통째로 놓칩니다(실측: 5초 울음을 0.3초마다 물었는데 `true` 가 한 번도 안 잡힘). 판별을 멈추는 것이 아니라 내보내는 값만 붙잡는 것입니다.

그래서 `crying` 이 `true` 라고 해서 바로 그 순간 소리가 나는 중이라는 뜻은 아닙니다. **최대 10초 전까지입니다.** `end` 도 마지막 판정에서 10초 뒤에 나갑니다.

10초로 잡은 것은 아기가 흐느끼다 쉬는 것을 다른 울음으로 보지 않기 위해서입니다. 대신 **10초 안에 다른 방향에서 난 울음도 같은 `event_id` 로 묶입니다.** 그때 `theta` 는 새 값으로 갱신되므로, 한 사건의 방향이 크게 움직일 수 있습니다. 아이 둘이 각각 울면 한 건으로 보입니다. 방향이 갑자기 멀리 뛰면 다른 아이일 수 있다고 보십시오.

### cry

| 이름 | 형 | 뜻 |
|---|---|---|
| `event_id` | string | 울음 한 번의 식별자. 이어지는 동안 바뀌지 않습니다 |
| `phase` | string | `final`, `track`, `end` |
| `started` | float | 울음이 확정된 시각 |
| `updated` | float | 방향을 마지막으로 다시 잰 시각 |
| `duration` | float | `updated - started` |
| `score` | float | 0 ~ 1. 규칙 점수와 YAMNet 문지기를 곱한 값 |
| `yamnet` | float | 0 ~ 1. 모델이 없으면 `null` |
| `theta` | float | 방위각 -180 ~ +180 |
| `side` | string | `앞`(25도 이내), `오른쪽`, `왼쪽`, `뒤`(155도 바깥) |
| `conf` | float | 0 ~ 1. 방향을 얼마나 믿을 수 있는지 |
| `width_deg` | float | 방향 분포의 봉우리 폭. 좁을수록 믿을 만합니다 |
| `dist` | string | `near`, `far`, `unknown` (6장) |
| `dist_conf` | float | 0 ~ 1 |
| `spl_est` | float | 어레이 위치에서 추정한 음압 dB SPL |
| `sharpness` | float | 0 ~ 1. 직접음이 잔향보다 얼마나 센지 |
| `warn` | string[] | 품질 경고 (7장). 빈 배열이면 이상 없음 |

같은 `event_id` 가 계속 오면 같은 울음입니다. 알림을 새로 띄우지 말고 하나를 갱신하십시오.

### sensor

| 이름 | 형 | 뜻 |
|---|---|---|
| `ok` | bool | 최근 2초 안에 소리가 들어왔는지. **보정은 안 봅니다** |
| `last_audio_sec` | float | 마지막으로 소리가 들어온 지 몇 초 지났는지. 2초를 넘으면 끊긴 것 |
| `calibrated` | bool | 방향 보정이 끝났는지. `false` 면 `theta` 를 믿지 마십시오 |
| `peak_pct` | float | 최근 음량 백분율. 0 에 가까우면 마이크가 안 잡히는 것 |
| `model` | string | 울음 판별 모델. `mediapipe`, `tflite`, 또는 `null` |
| `noise_ready` | bool | temi 자체 소음을 배워서 빼고 있는지. 켜진 뒤 약 7초는 `false`, 기능을 껐으면 `null` |
| `model_err` | string | 모델이 안 올라온 이유. 정상이면 `null` |

`sensor.ok` 가 `false` 면 소리가 안 들어오고 있다는 뜻이라 `cry` 안의 값은 전부 믿을 수 없습니다. **먼저 이것을 보십시오.**

`ok` 는 보정을 보지 않습니다. 울음 판별은 마이크 하나로 하는 일이라 보정과 무관하기 때문입니다. 방향을 쓸지는 `calibrated` 와 `warn` 으로 따로 판단하십시오.

`model` 이 `null` 이면 울음 판별이 규칙만으로 돌고 있습니다. **웃음소리를 울음으로 봅니다**(실측: 웃음 40개 중 40개). 겉보기에는 멀쩡해서 이 필드가 없으면 알아챌 수 없습니다.

**이 필드는 맥 자동 배포의 통과 조건입니다.** 이름이나 값을 바꾸면 배포가 실패로 처리됩니다. 바꾸기 전에 배포 담당과 맞추십시오.

배포 확인은 값을 비교하지 말고 **`null` 이 아닌지**로 보십시오. 나중에 `tflite` 로 바뀌어도 멀쩡한 배포가 실패로 처리되지 않습니다.

## 5. GET /api/cry

한 번만 물을 때 씁니다. 응답은 4장과 같습니다.

```http
GET http://<노트북>:8080/api/cry
```

폴링 주기

| 쓰는 곳 | 주기 |
|---|---|
| 같은 랜 | 1초 |
| 인터넷 건너 | 3 ~ 5초 |

실시간이 필요하면 폴링 주기를 줄이지 말고 WebSocket 을 쓰십시오. 0.25초보다 자주 부르면 분석에 쓸 CPU 를 가져갑니다.

`http://<노트북>:8080/data` 도 열려 있지만 그쪽은 화면용입니다. 내부 값이 다 들어 있고 모양이 언제든 바뀝니다. 밖에서 쓰는 쪽은 `/api/cry` 만 보십시오.

## 6. 거리 판정

`near` 는 2m 이내, `far` 는 그 바깥입니다. 두 단계만 냅니다.

### 왜 두 단계인가

165mm 어레이로는 파면 곡률을 읽을 수 없습니다. 0.5m 바깥에서는 평면파와 구분되지 않습니다.

절대 음량만으로도 안 됩니다. 울음의 1m 음압이 아기와 상태에 따라 75 ~ 110 dB 로 벌어집니다.

쓰는 신호는 직접음 대 잔향 비입니다. 직접음은 거리의 제곱으로 줄고 잔향은 거의 일정합니다. 실습실(240 세제곱미터, 잔향 0.6초) 기준 임계거리가 1.1m 라서 두 단계의 경계로 쓸 수 있습니다.

### 입력

| 신호 | 필드 | 가까울수록 |
|---|---|---|
| 절대 음량 | `spl_est` | 큼 |
| 봉우리 폭 | `width_deg` | 좁음 |
| 봉우리 선명도 | `sharpness` | 높음 |

세 값을 그대로 내려보냅니다. 받는 쪽이 `dist` 를 안 믿고 직접 판단해도 됩니다.

### 눈금

1m 에서 다섯 번, 4m 에서 다섯 번 울음을 내면 경계가 정해지고 `tools/doa_dist.json` 에 저장됩니다.

눈금 파일이 없으면 `dist` 는 항상 `unknown`, `dist_conf` 는 `0.0` 입니다. 눈금 없이 그럴듯한 값을 내보내지 않습니다.

## 7. 품질 경고

| 값 | 뜻 |
|---|---|
| `low_conf` | `conf` 가 0.40 미만 |
| `wide_peak` | 봉우리 폭 120도 초과 |
| `no_calib` | 방향 보정 안 됨. 앞뒤가 뒤집힐 수 있음 |
| `clipped` | 포화. 각도에 치우침이 생김 |
| `packet_loss` | 소리 유실 25% 초과 |
| `hardware` | 배선 이상. 시간차가 물리적으로 불가능하거나 극성이 뒤집힘 |

SoundSense 는 경고가 있어도 보냅니다. 막지 않습니다. 쓸지 말지는 받는 쪽이 정합니다.

권장 기준

```
돌릴 만함    warn 이 비었고 conf 0.5 이상
방향만 참고  warn 에 low_conf 나 wide_peak
쓰지 않음    warn 에 hardware, no_calib, clipped
```

## 8. 앱에서 붙기

OkHttp 기준입니다.

```kotlin
val req = Request.Builder().url("ws://192.168.x.x:8081/ws/cry").build()
client.newWebSocket(req, object : WebSocketListener() {
    override fun onMessage(ws: WebSocket, text: String) {
        val m = JSONObject(text)
        if (m.getString("schema") != "kinder.cry.v2") return
        if (!m.getJSONObject("sensor").getBoolean("ok")) return
        if (!m.getBoolean("crying")) return
        val cry = m.getJSONObject("cry")
        if (cry.getJSONArray("warn").length() > 0) return
        val theta = cry.getDouble("theta")
        // 돌릴지 말지는 여기서 정합니다
    }
})
```

읽는 순서를 지키십시오.

```
1  schema 가 맞는가
2  sensor.ok 가 true 인가
3  crying 이 true 인가
4  warn 이 비었는가
5  그제서야 theta
```

### 노트북 주소 찾기

앱이 노트북 주소를 알아야 붙습니다. 지금은 손으로 넣어야 합니다.

SoundSense 는 2초마다 `<서브넷>.255:5006` 으로 `KASRV 5005` 를 브로드캐스트합니다. 마이크 노드가 서버를 찾는 데 쓰는 것인데, 앱도 같은 것을 주워서 보낸 쪽 IP 를 쓸 수 있습니다. 안드로이드 `NsdManager` 로 mDNS 를 쓰는 방법도 있습니다.

앱 담당자와 정해야 할 부분입니다.

## 9. 상태

### 되는 것

전부 **합성 소리**(`fake_node.py` + ESC-50)로 확인한 것입니다.

| 항목 | 확인 |
|---|---|
| WebSocket `/ws/cry` | 맥 Docker 에서 가동 중 |
| `GET /api/cry` | 같음 |
| `phase` `final`, `track`, `end` | 울음 하나가 같은 `event_id` 로 묶이고 `theta` 가 갱신됨 |
| `end` 시점 | 마지막 판정에서 10.0초 뒤, `crying` false |
| 울음과 웃음 구분 | 울음 2개 감지, 웃음 2개 미감지. 평가셋 기준 오경보 3% |
| 각도 | 40도 → 40.5, -60도 → -60.4, +120도 → 121.5 |
| 끊겼다 온 소리 | 막았음. 패킷 사이 0.2초 넘으면 링을 비움 (8/16 → 0/16) |
| 노드 수신 | 유실 0 (누적 73,091 및 52,112패킷) |

### 아직 안 되는 것

| 항목 | 상태 |
|---|---|
| **실제 사람 울음** | **한 번도 안 해 봤습니다.** 위는 전부 합성 소리입니다 |
| 방향 보정 | `--calib` 미실행. `calibrated` 가 `false` 라 `theta` 를 쓰면 안 됩니다 |
| 거리 2단계 | 필드만 확정, 눈금 절차 미구현. `dist` 는 항상 `unknown` |
| `spl_est`, `sharpness` | 항상 `null` |
| `track` 갱신 주기 | 약 1초. 목표였던 0.25초는 아직 |
| 큰 소리가 섞일 때 | 간섭음이 분석 창 안에서 시작되면 그쪽 방향이 나옴. 끊김이 없으면 위의 링 비움으로도 안 막힙니다 |
| temi 자체 소음 | 팬, 라이다, 바퀴처럼 이어지는 소리는 스스로 배워서 뺌(`tools/ego_noise.py`). 실제 temi 소음으로는 아직 확인 전. temi 가 **말하는** 소리는 못 뺌 |
| 사람 말소리 구분 | 어른은 갈림(F0 85 ~ 255Hz 대 300 ~ 600Hz). 아이 목소리(250 ~ 350Hz)는 겹침 |
| 아이 둘이 동시에 | 10초 안이면 한 사건으로 묶입니다. `theta` 가 크게 뛰는 것으로만 짐작 가능 |
| 증폭 자동 조절 | 12와 14 사이를 오가서 껐습니다. 13 고정 |

## 10. 띄우기

```
python tools/doa.py --live --ws 8081 --web 8080 --model models/yamnet.tflite
```

| 옵션 | 뜻 |
|---|---|
| `--ws PORT` | WebSocket. 생략하면 안 띄웁니다. 값 없이 `--ws` 면 8081 |
| `--web PORT` | 대시보드와 `GET /api/cry` |
| `--live` | 계속 들으며 울음이 뜨는 즉시 방향을 냄 |
| `--model PATH` | YAMNet. 없으면 웃음소리를 못 거릅니다 |

## 11. 버전

| 버전 | 바뀐 것 |
|---|---|
| `kinder.cry.v1` | 분석 모듈이 `POST /api/doa` 로 각도를 올리고 서버가 받는 즉시 로봇을 돌림 |
| `kinder.cry.v2` | 받는 쪽이 붙는 구조로 바꿈. 회전값 `turn_by` 를 뺌. `dist`, `warn`, `sensor` 추가 |

v1 과 호환되지 않습니다. v1 은 분석 모듈이 회전을 지시하는 구조였습니다.
