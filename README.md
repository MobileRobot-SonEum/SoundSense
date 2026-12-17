# SoundSense

어린이집 보조 temi 의 울음 방향 인식 서버.

마이크 4개로 아기 울음을 가려내고 방향을 재서, 묻는 쪽에 알려 줍니다. 로봇을 돌리지 않고, 무엇을 할지 정하지 않습니다.

한양대 ERICA 모바일로봇의이해 IC-PBL 4조, 소리 담당.

## 무엇을 하나

```
INMP441 x4 → ESP32 → (Wi-Fi) → SoundSense → temi 안드로이드 앱
```

1. ESP32 가 4채널 48kHz 소리를 UDP 로 보냅니다
2. YAMNet 으로 울음인지 가려냅니다 (웃음소리와 기침을 걸러야 합니다)
3. GCC-PHAT 로 마이크 사이 도착 시간차를 재서 방향을 구합니다
4. WebSocket 으로 알려 줍니다

## 쓰는 법

```
pip install -r requirements.txt
bash dataset/fetch.sh                 # 평가용 오디오 (선택)
python tools/doa.py --live --ws 8081 --web 8080 --model models/yamnet.tflite
```

YAMNet 모델은 용량이 커서 안 들어 있습니다. 받으세요.

```
curl -o models/yamnet.tflite https://storage.googleapis.com/mediapipe-models/audio_classifier/yamnet/float32/1/yamnet.tflite
```

모델 없이도 돕니다. 다만 규칙만으로는 웃음소리를 못 거릅니다 (실측: 웃음 40개를 40개 다 울음이라고 했습니다).

| 주소 | 무엇 |
|---|---|
| `ws://<노트북>:8081/ws/cry` | 울음 정보 실시간 |
| `http://<노트북>:8080/api/cry` | 울음 정보 한 번 |
| `http://<노트북>:8080/` | 대시보드 |
| `http://<노트북>:8080/calib` | 보정 |

API 는 `docs/소리_API_명세.md` 를 보세요.

## ⚠️ 켜기 전에 읽으세요

`doa.py` 는 켜질 때 **"서버 여기 있다"를 2초마다 브로드캐스트합니다.** 노드가 그걸 받으면 보내는 곳을 그쪽으로 바꿉니다. 그래서

**이미 다른 곳에서 돌고 있으면, 여러분이 켜는 순간 노드를 뺏어 옵니다.**

지금은 맥미니(`192.168.219.113`)가 노드 소리를 받고 있습니다. 거기에 조원들이 붙어 씁니다. 여러분 노트북에서 시험하려면 둘 중 하나를 하세요.

```
python tools/doa.py --live --no-beacon ...    브로드캐스트를 끕니다 (권장)
python tools/fake_node.py --wav ... --angle 40 --realtime   노드 없이 WAV 로
```

`--no-beacon` 으로 켜면 노드를 안 건드립니다. 대신 여러분 쪽으로는 소리가 안 옵니다. 실물 노드가 필요하면 먼저 조원들에게 말하세요.

노드를 돌려놓는 방법은 노드에 이 한 줄을 보내는 것입니다 (시리얼 또는 UDP 5006).

```
SERVER <받을 서버 주소>
```

## 증폭

노드의 `GAIN_SHIFT` 는 **13** 으로 두고 씁니다. 자동 조절(`--auto-gain`)은 12와 14 사이를 오가는 문제가 있어 맥에서는 켜지 않았습니다.

| 값 | 포화 | 자체 잡음이 int16 에서 |
|---|---|---|
| 12 | 96 dB SPL | 26카운트 |
| **13** | **102 dB SPL** | **13카운트** |
| 14 | 108 dB SPL | 6.5카운트 |

12 미만은 얻는 게 없고(이미 안 잘림) 가까운 울음에서 깨집니다. 15 이상은 멀리 있는 울음이 아래쪽에서 잘립니다. 노드를 재부팅하면 12로 돌아가니 다시 넣어야 합니다.

## 처음 맞출 것

순서대로 해야 합니다. 앞 단계가 틀리면 뒷 단계가 의미가 없습니다.

```
1  증폭      보정 화면에서 피크가 10 ~ 60% 에 오게
2  어레이    박수 한 번. 시간차가 물리 한계 안에 들어오는지
3  간격 역산  소리로 되짚은 간격이 실측과 맞는지 (반지름 0.9 ~ 1.1)
4  방향 부호  python tools/doa.py --orient
5  버스 보정  python tools/doa.py --calib
```

4번을 안 하면 `sensor.calibrated` 가 `false` 로 나가고, 받는 쪽은 방향을 쓰면 안 됩니다.

## 구조

| 파일 | 하는 일 |
|---|---|
| `tools/doa.py` | 수신, 울음 판별, 방향 계산, 보정 |
| `tools/cry_detect.py` | 울음 판별. 규칙 점수에 YAMNet 을 곱셈 문지기로 씁니다 |
| `tools/soundsense.py` | 밖으로 내보내기. WebSocket 과 스냅샷 |
| `tools/doa_web.py` | 대시보드 네 화면과 `GET /api/cry` |
| `tools/eval_cry.py` | 판별 성능 측정. 혼동행렬과 임계값 훑기 |
| `tools/fake_node.py` | 노드 없이 WAV 로 시험 |
| `tools/check_array.py` | 어레이 배선 점검 |
| `node_firmware/KinderMicArray/` | ESP32 펌웨어 |

## 어레이

```
간격      165mm 정사각
위치      temi 트레이 아래
마이크    INMP441 x4, I2S0 마스터 + I2S1 슬레이브가 BCLK/WS 공유
```

머리에 달지 않은 이유: 고개가 움직여서 방향 계산이 틀어집니다.

165mm 에서 이웃 쌍의 최대 지연은 23.1샘플, 대각은 32.7샘플입니다. 이 값을 넘으면 어떤 음원으로도 설명이 안 되므로 배선 이상으로 봅니다.

## 아직 못 하는 것

| 항목 | 상태 |
|---|---|
| 거리 2단계 | 필드만 있고 눈금 미구현 |
| 울음 중 방향 갱신 | 미구현. 지금은 확정 시점 한 번만 |
| 큰 소리가 섞일 때 | 간섭음이 분석 창 안에서 시작되면 그쪽 방향이 나옴 |
| temi 자체 소음 | 이어지는 소리는 스스로 배워서 뺌(`tools/ego_noise.py`). 실제 temi 소음으로는 아직 확인 전. temi 말소리는 못 뺌 |
| 빔포밍 | 보류 |

## 관련 리포

RuleEngine: https://github.com/MobileRobot-SonEum/RuleEngine
