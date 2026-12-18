/*
 * KinderMicArray — temi 소리 어레이 (INMP441 ×4, 한 ESP32)
 *
 *   I2S0 (마스터)  BCLK·WS 를 내보냄 + 마이크 ①② 읽음
 *   I2S1 (슬레이브) 같은 BCLK·WS 를 받아   마이크 ③④ 읽음
 *   → 4채널이 같은 클럭으로 돌아 샘플이 정렬됩니다. 이게 방향 계산의 전제입니다.
 *
 *   평소   : 대역 음량만 보냄            (작음, 음성 저장 안 됨)
 *   울음 때: 4채널 원본을 1.5초 보냄     → 노트북이 GCC-PHAT 로 각도 계산
 *
 *   노트북 명령 (UDP, LOCAL_PORT)
 *     AUTO    게이트가 열릴 때만 전송 (기본)
 *     STREAM  지금 바로 전송 (시험용)
 *     OFF     음량만
 *     QUIET   측정 중단  ← 로봇이 말하거나 움직이는 동안
 *     GO      측정 재개
 *     LOG <n> n번째 바이트부터의 로그를 물어본 쪽으로 돌려줌 (아래 '무선 로그')
 *     VIA WS  WebSocket 으로 집 밖의 서버에 보내기 (아래 'WebSocket 으로 보내기')
 *
 *   ⚠️ 보드 패키지는 esp32 by Espressif **2.0.17**.  3.x 는 I2S 드라이버가 달라 컴파일 안 됩니다.
 */

#include <WiFi.h>
#include <WiFiUdp.h>
#include <WiFiClientSecure.h>   // VIA WS
#include <mbedtls/base64.h>
#include <driver/i2s.h>
#include <driver/gpio.h>
#include <rom/gpio.h>
#include <soc/gpio_sig_map.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <esp_heap_caps.h>
#include <Preferences.h>
#include <esp_wpa2.h>          // 학교망(WPA2-Enterprise). 코어 2.x 의 레거시 EAP API
#include <ArduinoOTA.h>        // 무선으로 펌웨어 올리기 — USB 를 안 꽂아도 됩니다

/* ── 무선 로그 ───────────────────────────────────────────────────────
 * USB 로 찍는 것을 그대로 찍으면서 메모리에도 남깁니다. USB 를 빼 두고도
 * 같은 망에서 로그를 보려고 넣었습니다.
 *
 * 노드가 먼저 뿌리지 않습니다. LOCAL_PORT 로 "LOG <n>" 이 올 때만, 로그의
 * n번째 바이트(부팅부터 센 것)부터 한 패킷을 물어본 쪽에 돌려줍니다:
 *     KALOG <부팅번호> <시작위치> <지금까지 총량> <켜진 지 ms>\n + 내용(최대 1024B)
 * 패킷이 사라지면 받는 쪽이 같은 n 으로 다시 물으면 됩니다. 노드는 누가 보는지
 * 기억하지 않아도 되고, 아무도 안 보면 전송량이 0 입니다.
 *
 * 버퍼를 둘로 나눈 이유: 보낼 곳이 꺼져 있으면 [전송] 실패 줄이 2초마다 찍혀서
 * 링 하나로는 1분쯤이면 부팅 로그(I2S 자기점검 등, 실측 약 2.4KB)가 밀려납니다.
 * 그래서 처음 4KB 는 재부팅할 때까지 지우지 않습니다.
 *
 * ⚠️ 암호화도 인증도 없습니다. 같은 망이면 누구나 볼 수 있으니
 *    **비밀번호를 Serial 로 찍지 마세요** (지금은 글자 수만 찍습니다).
 *
 * loop() 와 같은 태스크에서만 씁니다(OTA 콜백 포함). ISR 이나 다른 태스크에서
 * 찍게 되면 잠금이 필요합니다.
 */
#define LOG_BOOT  4096            // 부팅 직후 — 계속 보관
#define LOG_RING  4096            // 최근 — 오래된 것부터 덮어씀
#define LOG_CHUNK 1024            // 한 패킷에 싣는 양

class LogTee : public Print {
 public:
  void begin(unsigned long baud) { Serial.begin(baud); bootId = esp_random(); }
  int  available()               { return Serial.available(); }
  int  read()                    { return Serial.read(); }
  using Print::write;
  size_t write(uint8_t ch) override { keep(ch); return Serial.write(ch); }
  size_t write(const uint8_t *p, size_t len) override {
    for (size_t i = 0; i < len; i++) keep(p[i]);
    return Serial.write(p, len);
  }
  // from 부터 꺼냅니다. 이미 덮어쓴 자리면 from 을 남아 있는 곳으로 당깁니다.
  size_t copy(uint32_t &from, uint8_t *out, size_t cap) const {
    if (from > total) from = total;
    uint32_t oldest = total > LOG_RING ? total - LOG_RING : 0;
    uint32_t end = total;
    bool inBoot = from < LOG_BOOT;
    if (inBoot) { if (end > LOG_BOOT) end = LOG_BOOT; }
    else if (from < oldest) from = oldest;
    size_t n = end - from;
    if (n > cap) n = cap;
    for (size_t i = 0; i < n; i++)
      out[i] = inBoot ? boot[from + i] : ring[(from + i) % LOG_RING];
    return n;
  }
  uint32_t total = 0, bootId = 0;
 private:
  void keep(uint8_t ch) {
    if (total < LOG_BOOT) boot[total] = ch;
    ring[total % LOG_RING] = ch;
    total++;
  }
  uint8_t boot[LOG_BOOT], ring[LOG_RING];
};
LogTee logTee;
#define Serial logTee             // 이 아래의 Serial.print 는 모두 USB + 메모리로 갑니다

// ───────── 설정 ─────────

// 0 = 공유기·핫스팟에 접속 (STA). 시연용 — temi 까지 같은 망에 둘 때.
// 1 = ESP32 가 직접 AP. 벤치 점검용 — 노트북 하나만 붙입니다.
//
// 왜 점검에는 SoftAP 인가:
//   학교 WiFi(WPA2-Enterprise/EAP-TTLS)는 ESP32 가 접속 자체를 못 하고,
//   캠퍼스망의 클라이언트 격리와 iOS 18+ 핫스팟의 클라이언트 간 IPv4 차단도 겹칩니다.
//   이 셋은 모두 "클라이언트끼리 통신"을 막는 정책입니다.
//   SoftAP 에서는 ESP32 가 AP 이면서 보내는 당사자이고 노트북이 유일한 클라이언트라
//   그 상황이 아예 생기지 않습니다. 정렬·보정 점검에는 temi 가 필요 없으니 이걸로 충분합니다.
#define USE_SOFTAP   0

// 컴파일 기본값입니다. **실제로 쓰는 값은 NVS(플래시)에 저장된 것이 우선**입니다 —
// 노드에 "WIFI <ssid> <pass>" 를 시리얼로 보내면 저장되고 재부팅해도 남습니다.
// 그래서 **비밀번호를 소스에 적지 않아도 됩니다.** 여기 적힌 건 NVS 가 비었을 때의 예비값입니다.
// 네트워크가 바뀔 때마다 다시 빌드·플래시하지 않으려고 이렇게 했습니다
// (핫스팟 -> 공유기로 한 번 겪었고, 시연장에서 또 바뀔 수 있습니다).
#define WIFI_SSID    ""                      // 공개 저장소라 비워 둡니다 — 시리얼 "WIFI" 명령으로 넣으세요
#define WIFI_PASS    ""                      // 비워 둡니다 — 시리얼 "WIFI" 명령으로 넣으세요
// ⚠️ 아이폰 핫스팟을 쓸 때는 아이폰에서
//    설정 → 개인용 핫스팟 → "최대 호환성" 을 **켜야** 합니다.
//    최신 아이폰은 핫스팟을 5GHz 로 띄우는데 ESP32 classic 은 2.4GHz 전용이라
//    이걸 안 켜면 SSID 가 아예 안 보입니다.
// ⚠️ iOS 18 이상은 핫스팟에 붙은 클라이언트끼리의 IPv4 통신을 막는다는 보고가 있습니다.
//    ESP32 와 노트북이 둘 다 클라이언트라 여기에 걸릴 수 있습니다.
//    노트북에서 ESP32 로 ping 이 안 가면 그게 원인입니다 → USE_SOFTAP 1 로 바꾸세요.

#define AP_SSID      "KinderMic"     // USE_SOFTAP 1 일 때 ESP32 가 띄울 AP
#define AP_PASS      "kinder1234"    // WPA2 라 8자 이상이어야 합니다

// 노트북(수신측) 주소. 노트북에서 ipconfig 로 확인해 맞추세요 — 틀리면 패킷이 사라집니다.
#if USE_SOFTAP
  // ESP32 가 AP: 자기는 192.168.4.1, DHCP 를 .2 부터 내주므로 노트북이 보통 .2
  #define SERVER_IP  "192.168.4.2"
#else
  // 아이폰 핫스팟은 172.20.10.0/28 을 씁니다 (게이트웨이 .1, 클라이언트 .2~.14)
  // 공유기를 쓸 때는 그 망에서의 노트북 주소로 바꾸세요 (예: "192.168.0.11")
  #define SERVER_IP  "172.20.10.2"       // 아이폰 핫스팟에서의 노트북 주소 (172.20.10.0/28)
#endif

#define SERVER_PORT  5005
#define LOCAL_PORT   5006
#define NODE_ID      9            // 로봇 어레이는 9번

#define PIN_BCK   14              // I2S0 가 내보내고 I2S1 이 받습니다
#define PIN_WS    15              // 〃
// 데이터선 2개에 마이크 2개씩. 한 선의 두 마이크는 L/R 핀으로 번갈아 말합니다
// (하나는 GND, 하나는 3V3 — 같으면 충돌합니다. reportChannels() 가 잡아냅니다).
//
// ⚠️ 어느 쌍이 로봇 **앞**인지는 여기에 적지 않습니다.
//    그건 펌웨어가 아는 사실이 아니라 **설치할 때 정해지는 사실**이고, 실제로 바뀐
//    적이 있습니다(처음엔 32 를 앞으로 정했다가 배선을 꽂아 둔 채로 33 을 앞으로 바꿈).
//    주석에 방향을 박아 두면 그때부터 주석이 거짓말을 하기 시작합니다.
//    물리 방향은 노트북이 정합니다 — doa.py --orient 가 doa_calib.json 에
//    x_sign/y_sign 으로 기록합니다. 펌웨어는 "32 쌍 / 33 쌍" 까지만 말합니다.
#define PIN_SD_A  32              // 32 쌍 → I2S0 (마스터), ch1·ch2
#define PIN_SD_B  33              // 33 쌍 → I2S1 (슬레이브), ch3·ch4

#define SR          48000         // 방향 계산은 48kHz 라야 분해능이 납니다
#define FRAME       128           // 한 패킷 = 128프레임 × 4채널 = 1024바이트
// INMP441 은 24비트를 32비트 슬롯에 실어 보냅니다. 그걸 int16 으로 줄이려면
// 오른쪽으로 밀어야 하는데, 얼마나 미느냐가 그대로 '증폭'이 됩니다.
//
// 14 에서 12 로 내렸습니다(= 4배). 근거: 1.5m 거리 울음을 실물 녹음으로 재 보니
// RMS 중앙 143~226, 최대 451~740 이었습니다. int16 범위(32768)의 **0.6%** 입니다.
// 그래서 노트북 판별기의 음량 하한에 걸리고, YAMNet 점수도 같이 떨어졌습니다
// (실측: RMS 400 -> 0.586 인데 200 -> 0.414, 120 -> 0.332. 문지기 임계 0.09).
// 12 면 4배가 되어 중앙 572~904 가 되고, RMS 400 이상에서는 YAMNet 점수가
// 포화하므로 충분합니다. 최대도 1804~2960 이라 포화(32767)까지 11배 여유가 있습니다.
// 11(8배)도 쓸 수 있지만 큰 소리에서 깨질 여유가 줄어서 기본은 12 로 둡니다.
#define GAIN_SHIFT  12            // 기본값. 런타임에 노드 명령 "GAIN <n>" 으로 바꿀 수 있습니다

// 런타임에 바꿀 수 있게 변수로 둡니다 — 교실이 시끄러우면 현장에서 줄여야 합니다.
int  gainShift = GAIN_SHIFT;

/* 채널별 부호 반전 ("INV <마스크>"). bit0=ch1, bit1=ch2, bit2=ch3, bit3=ch4.
 *
 * 왜 필요한가: 이 보드에서 ch1 이 **극성이 뒤집힌 채로** 읽힙니다. 세 번의 부팅에서
 * 재현됐습니다 — ch1-ch2 의 양의 상관이 0.00 이고 음의 극값이 -0.53~-0.65 입니다.
 * ±200샘플까지 넓혀 봐도 양의 피크가 0.21 을 못 넘으니 '밀린 것'이 아니라
 * '부호가 반대'입니다. 마이크 자체는 살아 있습니다(긁으면 그 채널만 반응).
 *
 * ■ 확정된 실측 (같은 보드, 30초 간격, invMask 만 바꿈 — DIAG 명령으로 A/B)
 *
 *     INV 0 :  ch1-ch2  +피크 0.00     -극값 -0.75 @+19
 *     INV 1 :  ch1-ch2  +피크 +0.86 @+10   -극값 0.00
 *     (손대지 않은 ch3-ch4 는 양쪽에서 +0.87 / +0.99 로 건강)
 *
 * 양의 상관이 0.00 에서 +0.86 으로 올라오고 lag 도 +10 으로 물리 한계(23.1) 안에
 * 들어옵니다. ch3-ch4 와 같은 수준입니다. 그래서 **기본값을 1 로 둡니다.**
 *
 * ■ 왜 뒤집혀 있는지는 모릅니다
 *   디지털 마이크라 신호선을 거꾸로 꽂아서 생기는 일이 아닙니다. 이 INMP441
 *   모듈의 소자 배치나 보드 배선 문제로 보이지만 확인하지 못했습니다.
 *   즉 이 반전은 **원인 치료가 아니라 이 보드에 맞춘 실측 보정**입니다.
 *   마이크를 교체하면 다시 재야 합니다.
 *
 * ■ 다시 확인하는 방법 (리셋 없이, 30초)
 *     노드에 DIAG      → 기준선
 *     노드에 INV 0     → 반전 끔
 *     노드에 DIAG      → ch1-ch2 양의 피크가 0 으로 떨어지면 반전이 필요한 상태
 *     노드에 INV 1     → 되돌리기
 */
#define INV_DEFAULT  1            // bit0 = ch1 반전 (위 실측 근거)
uint8_t invMask = INV_DEFAULT;
static inline int32_t applyInv(int32_t v, int ch) {
  return (invMask & (1 << ch)) ? -v : v;
}
#define GAIN_MIN  10              // 이보다 작으면 큰 소리에서 깨집니다
#define GAIN_MAX  16

#define GATE_ON     900           // 대역 RMS 가 이보다 크면 울음 후보
#define GATE_OFF    500           // 이보다 작아지면 닫힘 (히스테리시스)
#define GATE_HOLD   40            // 연속 몇 프레임이어야 여는가 (40×2.7ms ≈ 107ms)
#define BURST_MS    1500          // 한 번에 보낼 길이

// ── 프리롤 (게이트가 열리기 *전* 구간도 보냅니다) ──
//  게이트는 GATE_HOLD(40) 프레임을 **확인한 뒤에** 열립니다 = 40 × 2.67ms ≈ 107ms.
//  확인이 끝난 순간 onset 은 이미 107ms 전에 지나갔습니다. 그런데 노트북 분석기는
//  바로 그 onset 창에서 각도를 계산합니다(doa.py 의 --window onset, 기본값).
//  그래서 그 이전 구간을 링버퍼에 담아 두고, 게이트가 열리면 거기서부터 보냅니다.
#define PREROLL_MS      200       // 거슬러 보낼 길이 (왜 200인지는 setupPreroll() 주석)
#define PREROLL_MIN_MS  120       // 메모리가 모자라면 여기까지 줄여 봅니다
#define PREROLL_DRAIN   3         // 한 루프에 보낼 최대 패킷 수 (**2 이상**이어야 따라잡습니다)

/* 어레이 간격 — **165mm 로 확정됐습니다** (사용자가 실물에서 확인).
 *
 * 경위를 남겨 둡니다: 원래 A4 템플릿이 150mm 기준이었고 doa.py 의 D 도 0.15 였는데,
 * 실물은 브레드보드 세 장을 이어 165x165mm 로 만들고 **네 모서리에 대서** 붙였습니다.
 * 즉 구멍 간격이 165mm 입니다. doa.py 쪽도 0.165 로 맞췄습니다.
 *
 * 이 값은 '물리적으로 가능한 최대 지연' 을 정합니다 — 틀리면 진단이 거짓말을 합니다.
 *     이웃 쌍  165mm/343 x 48000 = ±23.1 샘플
 *     대각 쌍  x sqrt(2)          = ±32.7 샘플
 * 어레이를 다시 만들거나 temi 에 옮겨 달아 간격이 바뀌면, 노드에 "SPACING 150" 처럼
 * 보내고 doa.py 에도 --spacing 으로 **같은 값**을 주세요. 두 쪽이 다르면 각도에
 * 축척 오차가 남습니다.
 */
#define ARRAY_MM_DEFAULT  165     // 실물 확인됨 (모서리 기준 165mm)
int arrayMm = ARRAY_MM_DEFAULT;

// 이웃 쌍의 최대 지연(샘플). 간격이 바뀌면 같이 바뀝니다.
static inline double sideLagMax() { return (double)arrayMm / 1000.0 / 343.0 * (double)SR; }
static inline double diagLagMax() { return sideLagMax() * 1.41421356; }

// 상관을 훑을 창. 가능한 최대 간격(400mm = 56샘플)까지 덮어 둡니다.
#define DIAG_MAXLAG  60
// ────────────────────────

// 한 번의 i2s_read 로 읽어야 하는 바이트 수 = DMA 버퍼 하나와 정확히 같습니다
//   dma_buf_len(128프레임) × 2채널 × 4바이트 = 1024바이트
#define BUS_BYTES   (FRAME * 2 * sizeof(int32_t))

enum Mode { M_OFF, M_AUTO, M_STREAM };

// 기본은 **연속 전송(STREAM)** 입니다.
//
// 왜 AUTO(게이트가 열릴 때만)가 기본이 아닌가:
//   게이트는 울음 감지기가 아닙니다 — '300~1500Hz 음량이 GATE_ON 을 GATE_HOLD 프레임
//   연속으로 넘는가' 일 뿐입니다. 어린이집처럼 시끄러운 곳에서는 말소리·의자·장난감에도
//   열려서 사실상 거의 항상 열려 있습니다(조용한 실험실에서도 계속 열렸습니다).
//   그러면 '아껴 보내는' 이득은 거의 없는데, 게이트가 닫혀 있던 순간의 울음은
//   통째로 사라지는 손해만 남습니다. 울음인지 가리는 일은 노트북(YAMNet)이 합니다.
//
//   대역폭은 4채널 × 48kHz × int16 = 384 KB/s 입니다. 노드와 노트북이 같은 AP 안에
//   있으면 전부 로컬 트래픽이라 셀룰러(모바일 데이터)를 쓰지 않습니다.
//
// ⚠️ 노트북 쪽에 영향이 있습니다:
//   doa.py 는 '0.25초 조용해지면 버스트를 닫고 각도를 계산' 하는 구조입니다
//   (BurstCollector + --gap). 연속으로 보내면 그 조건이 영원히 안 와서
//   **각도가 안 나옵니다.** 분절은 노트북 쪽에서 해야 합니다.
//   대역폭이 문제가 되거나 예전 방식이 필요하면 노드에 AUTO 를 보내면 됩니다
//   (프리롤 링버퍼는 그대로 살아 있어서 그때 onset 부터 보냅니다).
Mode mode = M_STREAM;
bool quiet = false;               // 로봇이 말하거나 주행 중

/* ── 네트워크 설정은 NVS(플래시)에 둡니다 ───────────────────────────────
 * 왜: SSID·비번·노트북 주소가 소스에 박혀 있으면 네트워크가 바뀔 때마다
 * 다시 빌드하고 플래시해야 합니다. 이미 한 번 겪었고(핫스팟 -> 공유기),
 * 시연장에서 또 바뀔 가능성이 큽니다. 그때 노트북에 빌드 환경이 없으면 막힙니다.
 *
 * 시리얼로 넣습니다 (UDP 가 아니라 **시리얼**인 이유: Wi-Fi 가 안 붙은 상태에서
 * 고쳐야 하는데 UDP 로는 못 보냅니다. 그리고 비번이 망에 떠다니지 않습니다):
 *     WIFI <ssid> <pass>      예) WIFI MyRouter mypassword
 *     SERVER <ip>             예) SERVER 192.168.0.10
 *     NETCFG                  지금 값 보기 (비번은 길이만)
 *     TCPTEST <ip> <port>     노드에서 그 주소로 TCP 가 열리는지 시험 (OTA 진단용)
 *     WIFICLR                 저장된 망을 전부 지웁니다
 *     EAP <ssid> <id> <user> <pw>   학교망(HY-WiFi·eduroam). 비번은 마지막에 통째로
 *     EAPM PEAP | TTLS | PAP  학교망 방식 (기본 PEAP/MSCHAPv2. PAP 는 TTLS/PAP)
 *     EAPCLEAR                학교망 계정 삭제 — 시연 끝나면 꼭 하세요
 * 망은 3개까지 쌓입니다. 새 망을 넣어도 먼저 쓰던 망은 남고, 부팅할 때마다
 * 스캔해서 그중 잡히는 것에 붙습니다 — 핫스팟과 공유기를 오갈 때 손댈 게 없습니다.
 * 저장 즉시 재접속을 시도하고, 재부팅해도 남습니다.
 */
Preferences prefs;

// 망을 여러 개 저장합니다. 칸이 하나뿐이면 WIFI 명령 한 번에 먼저 쓰던 망이
// 날아갑니다 — 시연장에서 핫스팟과 교실 공유기를 오가는데 그때마다 비번을
// 다시 쳐야 했습니다. 이제 부팅할 때와 재시도할 때마다 **스캔해서 지금
// 잡히는 것 중 가장 센 것** 에 붙습니다. 사람이 할 일이 없습니다.
#define WIFI_SLOTS 3
String cfgSsid[WIFI_SLOTS], cfgPass[WIFI_SLOTS];
int    cfgCount = 0;                       // 앞 칸부터 채웁니다
String cfgServer;

#define EAP_PEAP  0
#define EAP_TTLS  1
#define EAP_TTLS_PAP 2             // TTLS 안에서 PAP. PEAP/GTC 는 코어 2.0.17 에 없어서 못 씁니다
String eapSsid, eapId, eapUser, eapPass;
int    eapMethod = EAP_PEAP;        // 국내 대학망은 대개 PEAP/MSCHAPv2


static void cfgSaveWifiAll() {
  prefs.begin("kinder", false);
  prefs.putInt("wn", cfgCount);
  for (int k = 0; k < WIFI_SLOTS; k++) {
    char ks[8], kp[8];
    snprintf(ks, sizeof(ks), "ssid%d", k);
    snprintf(kp, sizeof(kp), "pass%d", k);
    prefs.putString(ks, k < cfgCount ? cfgSsid[k] : String(""));
    prefs.putString(kp, k < cfgCount ? cfgPass[k] : String(""));
  }
  prefs.end();
}

String cfgWsUrl, cfgWsKey;        // 'WebSocket 으로 보내기' 참고
bool   cfgViaWs = false;          // 저장된 선택
bool   wsOn     = false;          // 이번 부팅에서 실제로 쓰는가
static void cfgSaveStr(const char *k, const String &v) {
  prefs.begin("kinder", false); prefs.putString(k, v); prefs.end();
}
static void cfgLoad() {
  prefs.begin("kinder", true);
  cfgServer = prefs.getString("srv", SERVER_IP);
  cfgWsUrl  = prefs.getString("wsurl", "");
  cfgWsKey  = prefs.getString("wskey", "");
  cfgViaWs  = prefs.getString("via", "UDP") == "WS";
  eapSsid   = prefs.getString("eap_ssid", "");
  eapId     = prefs.getString("eap_id",   "");
  eapUser   = prefs.getString("eap_user", "");
  eapPass   = prefs.getString("eap_pw",   "");
  eapMethod = prefs.getInt("eap_m", EAP_PEAP);
  cfgCount  = prefs.getInt("wn", -1);
  if (cfgCount < 0) {
    // 예전 형식(칸 하나)에서 올라온 보드 — 쓰던 망을 0번 칸으로 옮깁니다.
    // 이게 없으면 펌웨어를 올리는 순간 저장해 둔 비번이 사라집니다.
    String s0 = prefs.getString("ssid", ""), p0 = prefs.getString("pass", "");
    prefs.end();
    cfgCount = 0;
    if (s0.length()) { cfgSsid[0] = s0; cfgPass[0] = p0; cfgCount = 1; }
    else if (String(WIFI_SSID).length()) { cfgSsid[0] = WIFI_SSID; cfgPass[0] = WIFI_PASS; cfgCount = 1; }
    cfgSaveWifiAll();
    return;
  }
  if (cfgCount > WIFI_SLOTS) cfgCount = WIFI_SLOTS;
  for (int k = 0; k < cfgCount; k++) {
    char ks[8], kp[8];
    snprintf(ks, sizeof(ks), "ssid%d", k);
    snprintf(kp, sizeof(kp), "pass%d", k);
    cfgSsid[k] = prefs.getString(ks, "");
    cfgPass[k] = prefs.getString(kp, "");
  }
  prefs.end();
  if (cfgCount == 0 && String(WIFI_SSID).length()) {
    cfgSsid[0] = WIFI_SSID; cfgPass[0] = WIFI_PASS; cfgCount = 1;
  }
}

// 같은 SSID 면 비번만 갈고, 새 망이면 뒤에 붙입니다. 세 칸이 다 차면 가장
// 오래된 0번을 밀어냅니다 — 최근에 쓴 망일수록 남습니다.
static void cfgAddWifi(const String &ss, const String &pw) {
  for (int k = 0; k < cfgCount; k++)
    if (cfgSsid[k] == ss) { cfgPass[k] = pw; cfgSaveWifiAll(); return; }
  if (cfgCount == WIFI_SLOTS) {
    for (int k = 1; k < WIFI_SLOTS; k++) { cfgSsid[k-1] = cfgSsid[k]; cfgPass[k-1] = cfgPass[k]; }
    cfgCount--;
  }
  cfgSsid[cfgCount] = ss; cfgPass[cfgCount] = pw; cfgCount++;
  cfgSaveWifiAll();
}

static void cfgClearWifi() { cfgCount = 0; cfgSaveWifiAll(); }

// ── 학교망(WPA2-Enterprise) ─────────────────────────────────────────
// HY-WiFi·eduroam 은 비번 하나로 안 붙습니다. 아이디와 비번을 TLS 터널 안에서
// 주고받는 방식이라 접속 절차 자체가 다릅니다.
//
// ⚠️ 학번과 포털 비밀번호가 **NVS 에 평문으로** 들어갑니다. 보드를 주우면
//    읽을 수 있습니다. 시연이 끝나면 EAPCLEAR 로 지우세요.
//    시리얼에는 길이만 찍습니다 (NETCFG).
static const char *eapName() {
  return eapMethod == EAP_TTLS_PAP ? "TTLS/PAP" : eapMethod == EAP_TTLS ? "TTLS/MSCHAPv2" : "PEAP/MSCHAPv2";
}
static void cfgSaveEap() {
  prefs.begin("kinder", false);
  prefs.putString("eap_ssid", eapSsid); prefs.putString("eap_id",   eapId);
  prefs.putString("eap_user", eapUser); prefs.putString("eap_pw",   eapPass);
  prefs.putInt("eap_m", eapMethod);
  prefs.end();
}
static void cfgClearEap() {
  eapSsid = ""; eapId = ""; eapUser = ""; eapPass = ""; eapMethod = EAP_PEAP;
  cfgSaveEap();
  esp_wifi_sta_wpa2_ent_clear_identity();
  esp_wifi_sta_wpa2_ent_clear_username();
  esp_wifi_sta_wpa2_ent_clear_password();
  esp_wifi_sta_wpa2_ent_disable();
}


static void cfgSaveServer(const String &ip) {
  prefs.begin("kinder", false); prefs.putString("srv", ip); prefs.end();
  cfgServer = ip;
}
static void cfgPrint() {
  Serial.printf("[설정] 저장된 망 %d개 — 스캔해서 잡히는 것 중 가장 센 곳에 붙습니다\r\n", cfgCount);
  for (int k = 0; k < cfgCount; k++) {
    Serial.print("   "); Serial.print(k); Serial.print(") \"");
    Serial.print(cfgSsid[k]);
    Serial.print("\"  비번 ");
    Serial.println(cfgPass[k].length() == 0 ? String("(비어 있음)")
                                            : String(cfgPass[k].length()) + "자");
  }
  if (cfgCount == 0) Serial.println("   (없음) — WIFI <ssid> <pass> 로 넣으세요");
  if (eapSsid.length())
    Serial.printf("[설정] 학교망 \"%s\"  id %d자  user %d자  비번 %d자  방식 %s  (EAPCLEAR 로 삭제)\r\n",
                  eapSsid.c_str(), eapId.length(), eapUser.length(), eapPass.length(),
                  eapName());
  Serial.print("[설정] 보낼곳 "); Serial.print(cfgServer);
  Serial.print(":"); Serial.println(SERVER_PORT);
  Serial.printf("[설정] 보내는 길 %s · WSURL %s · WSKEY %d자\r\n", cfgViaWs ? "WS" : "UDP",
                cfgWsUrl.length() ? cfgWsUrl.c_str() : "(없음)", cfgWsKey.length());
}

// 저장된 망 중 지금 전파가 잡히는 것을 고릅니다. 없는 망에 WiFi.begin 을
// 걸면 매번 수 초를 버리는데, 스캔 한 번이 더 빠르고 어느 걸 왜 골랐는지
// 시리얼에 남아서 시연장에서 원인을 바로 압니다.
// 스캔은 1~2초 동안 루프를 막습니다 — 그동안 DMA 가 넘쳐 재정렬이 한 번
// 찍힙니다. Wi-Fi 가 끊긴 동안에는 어차피 보내지 않으니 손해가 없습니다.
#define PICK_EAP 99               // pickNetwork 가 학교망을 골랐다는 표시
static int pickNetwork() {
  int n = WiFi.scanNetworks(false, false, false, 120);
  int best = -1, bestRssi = -999;
  for (int i = 0; i < n; i++) {
    for (int k = 0; k < cfgCount; k++)
      if (WiFi.SSID(i) == cfgSsid[k] && WiFi.RSSI(i) > bestRssi) {
        bestRssi = WiFi.RSSI(i); best = k;
      }
    if (eapSsid.length() && WiFi.SSID(i) == eapSsid && WiFi.RSSI(i) > bestRssi) {
      bestRssi = WiFi.RSSI(i); best = PICK_EAP;
    }
  }
  if (best == PICK_EAP)
    Serial.printf("[WiFi] 스캔 %d개 — \"%s\" %ddBm 선택 (학교망)\r\n",
                  n, eapSsid.c_str(), bestRssi);
  else if (best >= 0)
    Serial.printf("[WiFi] 스캔 %d개 — \"%s\" %ddBm 선택\r\n",
                  n, cfgSsid[best].c_str(), bestRssi);
  else {
    Serial.printf("[WiFi] 스캔 %d개 — 저장된 망이 안 잡힙니다:", n);
    for (int k = 0; k < cfgCount; k++) { Serial.print(" \""); Serial.print(cfgSsid[k]); Serial.print("\""); }
    if (eapSsid.length()) { Serial.print(" \""); Serial.print(eapSsid); Serial.print("\"(학교망)"); }
    Serial.println();
  }
  WiFi.scanDelete();
  return best;
}

// 스캔해서 고른 망에 붙습니다. 못 찾으면 0번 칸으로 한 번은 시도합니다
// (SSID 를 숨긴 망은 스캔에 안 나오니까요).
// 학교망에 붙습니다. 서버 인증서 검증은 하지 않습니다 — 붙는지부터 봐야 하고,
// 루트 CA 를 심으려면 학교가 쓰는 인증서를 먼저 알아야 합니다.
// 그래서 이 경로는 **가짜 AP 에 속을 수 있습니다.** 시연용으로만 쓰세요.
static void eapConnect() {
  esp_wifi_sta_wpa2_ent_clear_ca_cert();
  esp_wifi_sta_wpa2_ent_set_identity((const unsigned char *)eapId.c_str(),   eapId.length());
  esp_wifi_sta_wpa2_ent_set_username((const unsigned char *)eapUser.c_str(), eapUser.length());
  esp_wifi_sta_wpa2_ent_set_password((const unsigned char *)eapPass.c_str(), eapPass.length());
  if (eapMethod == EAP_TTLS)
    esp_wifi_sta_wpa2_ent_set_ttls_phase2_method(ESP_EAP_TTLS_PHASE2_MSCHAPV2);
  else if (eapMethod == EAP_TTLS_PAP)
    esp_wifi_sta_wpa2_ent_set_ttls_phase2_method(ESP_EAP_TTLS_PHASE2_PAP);
  esp_err_t e = esp_wifi_sta_wpa2_ent_enable();
  Serial.printf("[WiFi] 학교망 \"%s\" %s 로 접속합니다 (EAP %s)\r\n",
                eapSsid.c_str(), eapName(),
                e == ESP_OK ? "켬" : "켜기 실패");
  WiFi.begin(eapSsid.c_str());        // 비번 없이 — 인증은 EAP 가 합니다
}

// 마지막으로 끊긴 이유 (esp_wifi_types.h 의 wifi_err_reason_t). 콜백은 다른
// 태스크에서 불리므로 값만 적어 두고, 찍는 것은 loop() 쪽에서 합니다.
static volatile uint8_t wifiWhy = 0;
static void wifiWhyBegin() {
  WiFi.onEvent([](WiFiEvent_t, WiFiEventInfo_t info) {
    uint8_t r = info.wifi_sta_disconnected.reason;
    if (r != WIFI_REASON_ASSOC_LEAVE) wifiWhy = r;      // 우리가 끊은 것은 뺍니다
  }, ARDUINO_EVENT_WIFI_STA_DISCONNECTED);
}
static void wifiWhyPrint() {
  uint8_t r = wifiWhy;
  if (!r) return;
  wifiWhy = 0;
  const char *t = r == WIFI_REASON_NO_AP_FOUND ? "망을 찾지 못함"
                : r == WIFI_REASON_802_1X_AUTH_FAILED ? "학교망 인증 거절 (학번, 비번, 방식)"
                : r == WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT || r == WIFI_REASON_HANDSHAKE_TIMEOUT ? "비번이 틀린 듯함"
                : r == WIFI_REASON_AUTH_FAIL || r == WIFI_REASON_AUTH_EXPIRE ? "인증 실패"
                : r == WIFI_REASON_BEACON_TIMEOUT ? "신호가 끊김" : "기타";
  Serial.printf("[WiFi] 못 붙은 이유 %u — %s · 여유 힙 %u B (연속 %u B)\r\n", r, t,
                ESP.getFreeHeap(), ESP.getMaxAllocHeap());
}

static void wifiKick() {
  if (cfgCount == 0 && eapSsid.length() == 0) {
    Serial.println("[WiFi] 저장된 망이 없습니다 — WIFI <ssid> <pass> / EAP <ssid> <id> <user> <pw>");
    return;
  }
  int k = pickNetwork();
  if (k == PICK_EAP) { eapConnect(); return; }
  if (k < 0) {                        // 스캔에 안 잡혔을 때의 차선
    if (cfgCount > 0) k = 0;
    else { eapConnect(); return; }
  }
  // 일반 망입니다. 앞서 학교망을 켰다면 반드시 꺼야 합니다 —
  // EAP 가 켜진 채로는 비번 방식 접속이 조용히 실패합니다.
  esp_wifi_sta_wpa2_ent_disable();
  WiFi.begin(cfgSsid[k].c_str(), cfgPass[k].c_str());
}


// "MIC" 명령으로 켜는 실시간 채널 음량 — 멀티미터 없이 배선을 찾기 위한 것입니다.
// 마이크를 하나씩 톡톡 치면서 그 번호만 뛰는지 봅니다.
bool     micLive = false;
uint32_t micNext = 0;

WiFiUDP udp;

// I2S 드라이버 이벤트 큐 — RX 큐 넘침(= 버퍼 유실)을 잡기 위해 받습니다.
QueueHandle_t evtA = NULL, evtB = NULL;

int32_t rawA[FRAME * 2], rawB[FRAME * 2];
int16_t ch4[FRAME * 4];

struct __attribute__((packed)) Header {
  char     magic[2];   // 'K','A'
  uint8_t  node;
  uint8_t  type;       // 0 = 음량,  2 = 4채널 PCM
  uint32_t seq;
  uint32_t t_us;
  uint16_t n;          // 채널당 프레임 수 (음량 패킷이면 0)
  uint16_t rmsBand;    // 300~1500Hz
  uint16_t rmsFull;
  uint8_t  flags;      // bit0 게이트 열림, bit1 quiet, bit2 버스 정렬 성공
  // pad 였던 자리. 노트북이 노드의 실제 증폭을 알아야 자동 조절이 어긋나지
  // 않습니다 — 노드가 재부팅하면 기본값으로 돌아가는데, 노트북은 자기가
  // 마지막에 보낸 값을 계속 믿고 피크를 해석하게 됩니다.
  // 0 = 이 필드가 없던 옛 펌웨어. 그래서 버전 플래그가 따로 필요 없습니다.
  uint8_t  gainShift;  // 지금 쓰는 GAIN_SHIFT (10~16), 0 = 옛 펌웨어
};                      // 20 bytes

uint32_t seq = 0;
uint8_t  packet[sizeof(Header) + FRAME * 4 * sizeof(int16_t)];

// 블록 = 한 번의 i2s_read 로 나오는 128프레임 × 4채널 int16 = 1024바이트 = 2.6667ms
#define BLOCK_BYTES   (FRAME * 4 * sizeof(int16_t))

// ── 컴파일 때 잡는 계약 검사 ──
// 패킷 머리의 크기와 배치가 doa.py 의 struct "<2sBBIIHHHBB" 와 **정확히** 같아야 합니다.
// 한 바이트만 어긋나도 노트북이 엉뚱한 값을 읽고, 증상은 "각도가 이상하다"로만 보입니다.
static_assert(sizeof(Header) == 20,            "Header 가 20바이트가 아닙니다 — doa.py 의 HDR 과 어긋납니다");
static_assert(offsetof(Header, node)    == 2,  "node 위치가 틀렸습니다");
static_assert(offsetof(Header, type)    == 3,  "type 위치가 틀렸습니다");
static_assert(offsetof(Header, seq)     == 4,  "seq 위치가 틀렸습니다");
static_assert(offsetof(Header, t_us)    == 8,  "t_us 위치가 틀렸습니다");
static_assert(offsetof(Header, n)       == 12, "n 위치가 틀렸습니다");
static_assert(offsetof(Header, rmsBand) == 14, "rmsBand 위치가 틀렸습니다");
static_assert(offsetof(Header, rmsFull) == 16, "rmsFull 위치가 틀렸습니다");
static_assert(offsetof(Header, flags)   == 18, "flags 위치가 틀렸습니다");
static_assert(offsetof(Header, gainShift) == 19, "gainShift 위치가 틀렸습니다 — doa.py 의 마지막 B 자리입니다");

// 한 패킷이 packet[] 에 들어가야 합니다.
static_assert(sizeof(Header) + BLOCK_BYTES <= sizeof(packet), "packet[] 이 작습니다");

// PREROLL_DRAIN 이 1 이면 **버스트가 끝날 때까지** 밀린 양이 줄지 않습니다:
// 루프마다 새 블록 1개가 들어오고 1개만 나가므로 밀린 양이 그대로 유지되고,
// 전송이 버스트 내내 프리롤 길이(200ms)만큼 늦습니다. 게이트가 닫힌 뒤에야 비워집니다.
// 그리고 그동안 링이 꽉 찬 채로 돌아 여유 슬롯이 2칸뿐이라, 루프가 한 번만
// 밀려도 아직 안 보낸 블록을 덮어쓸 위험이 생깁니다.
// 2 이상이면 버스트 도중에 따라잡고 여유 슬롯도 계속 늘어납니다.
static_assert(PREROLL_DRAIN >= 2, "PREROLL_DRAIN 은 2 이상이어야 버스트 도중에 따라잡습니다");

struct PreMeta { uint32_t t_us; uint16_t rmsBand; uint16_t rmsFull;
                 volatile uint32_t gen; };      // 슬롯당 12바이트. gen 은 쓸 때마다 바뀝니다

int16_t  *preBuf   = NULL;      // 링버퍼 PCM (preSlots × 1024바이트)
PreMeta  *preMeta  = NULL;      // 슬롯별 '잡힌 시각'과 음량
int  preSlots   = 0;            // 링 슬롯 수
int  preDepth   = 0;            // 게이트가 열릴 때 거슬러 보낼 블록 수
int  preHead    = 0;            // 다음에 쓸 슬롯
int  preFill    = 0;            // 채워진 슬롯 수 (최대 preSlots)
int  preTail    = 0;            // 다음에 보낼 슬롯
int  prePending = 0;            // 아직 안 보낸 블록 수
bool streaming  = false;        // 버스트를 쏟아내는 중인가
int  prerollMs  = 0;            // 실제로 확보한 프리롤 길이 (0 = 없음)

// t_us 는 '잡힌 시각'이어야 합니다 (보내는 시각이 아닙니다).
// 프리롤은 최대 200ms 전 데이터를 지금 보내므로, 보낼 때 micros() 를 찍으면
// 노트북이 시간 순서를 못 세웁니다. 그래서 샘플 클럭에서 역산합니다:
// 정렬 직후를 0 으로 두고 블록 번호 × (FRAME/SR) 를 더합니다.
// BLOCK 길이가 2666.67µs 로 정수가 아니므로 µs 를 정수 나눗셈 한 번으로 계산해
// 누적 오차가 쌓이지 않게 합니다 (2666 을 더하면 1.5초에 375µs ≈ 18샘플 밀립니다).
uint32_t alignT0us = 0;
uint64_t blockIdx  = 0;
static inline uint32_t captureTimeUs() {
  return alignT0us + (uint32_t)((blockIdx * (uint64_t)FRAME * 1000000ULL) / (uint64_t)SR);
}

// 300~1500Hz 1차 필터 (48kHz)
float hpIn = 0, hpOut = 0, lpOut = 0;
const float HP_A = 0.9615f;   // 300Hz
const float LP_B = 0.1639f;   // 1500Hz
static inline float band(float x) {
  float hp = HP_A * (hpOut + x - hpIn);
  hpIn = x; hpOut = hp;
  lpOut += LP_B * (hp - lpOut);
  return lpOut;
}

// ── I2S0 : 마스터, 마이크 ①② ──
void setupMaster() {
  i2s_config_t c = {
    .mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_RX),
    .sample_rate = SR,
    .bits_per_sample = I2S_BITS_PER_SAMPLE_32BIT,
    .channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT,
    .communication_format = I2S_COMM_FORMAT_STAND_I2S,
    .intr_alloc_flags = ESP_INTR_FLAG_LEVEL1,
    .dma_buf_count = 8, .dma_buf_len = FRAME,
    .use_apll = true,                 // 클럭 지터를 줄입니다
    .tx_desc_auto_clear = false, .fixed_mclk = 0
  };
  i2s_pin_config_t p = { .bck_io_num = PIN_BCK, .ws_io_num = PIN_WS,
                         .data_out_num = I2S_PIN_NO_CHANGE, .data_in_num = PIN_SD_A };
  i2s_driver_install(I2S_NUM_0, &c, 16, &evtA);   // 이벤트 큐를 받습니다 (넘침 감시용)
  i2s_set_pin(I2S_NUM_0, &p);
  // ⚠️ 이 시점에 I2S0 는 이미 '돌고 있습니다'. 아래 alignBuses() 가 다시 세웁니다.
  //    i2s_driver_install() 은 마지막 단계에서 스스로 버스를 start 합니다.
}

// ── I2S1 : 슬레이브, 같은 BCLK·WS 를 받아 마이크 ③④ ──
void setupSlave() {
  i2s_config_t c = {
    .mode = (i2s_mode_t)(I2S_MODE_SLAVE | I2S_MODE_RX),
    .sample_rate = SR,                       // 슬레이브라 실제로는 무시됩니다
    .bits_per_sample = I2S_BITS_PER_SAMPLE_32BIT,
    .channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT,
    .communication_format = I2S_COMM_FORMAT_STAND_I2S,
    .intr_alloc_flags = ESP_INTR_FLAG_LEVEL1,
    .dma_buf_count = 8, .dma_buf_len = FRAME,
    .use_apll = false, .tx_desc_auto_clear = false, .fixed_mclk = 0
  };
  i2s_pin_config_t p = { .bck_io_num = I2S_PIN_NO_CHANGE, .ws_io_num = I2S_PIN_NO_CHANGE,
                         .data_out_num = I2S_PIN_NO_CHANGE, .data_in_num = PIN_SD_B };
  i2s_driver_install(I2S_NUM_1, &c, 16, &evtB);   // 〃
  i2s_set_pin(I2S_NUM_1, &p);
}

// ── BCLK·WS 핀 하나를 I2S0 이 내보내면서 I2S1 도 읽도록 GPIO 매트릭스를 엮습니다 ──
//   i2s_set_pin() 이 건 배선을 덮어쓰는 것이므로 두 드라이버 설치가 끝난 뒤에 불러야 합니다.
void wireSharedClock() {
  gpio_set_direction((gpio_num_t)PIN_BCK, GPIO_MODE_INPUT_OUTPUT);
  gpio_set_direction((gpio_num_t)PIN_WS,  GPIO_MODE_INPUT_OUTPUT);
  gpio_matrix_out(PIN_BCK, I2S0I_BCK_OUT_IDX, false, false);
  gpio_matrix_out(PIN_WS,  I2S0I_WS_OUT_IDX,  false, false);
  gpio_matrix_in (PIN_BCK, I2S1I_BCK_IN_IDX, false);
  gpio_matrix_in (PIN_WS,  I2S1I_WS_IN_IDX,  false);
}

/* ══════════════════════════════════════════════════════════════════════════
 *  버스 정렬 — 노트북 --calib 없이도 4채널이 맞게 하려는 부분
 * ══════════════════════════════════════════════════════════════════════════
 *
 * ■ 무엇이 어긋나는가
 *   두 버스는 BCLK·WS 를 공유하므로 '속도'는 이미 같습니다. 어긋나는 건
 *   각 버스가 **캡처를 시작한 프레임**입니다. 각 버스의 DMA 버퍼 경계는
 *   'start 직후 들어온 첫 샘플'에 고정되고, 그 뒤로는 둘 다 128프레임마다
 *   한 버퍼씩 같은 속도로 넘어갑니다. 그래서 두 스트림 사이에는
 *       (I2S1 시작 프레임) − (I2S0 시작 프레임)
 *   만큼의 **정수 샘플 상수 오프셋**이 생깁니다.
 *   48kHz 에서 1샘플 = 20.8µs 이고 15cm 어레이의 최대 지연은 437µs(21샘플)뿐이라,
 *   몇 ms(수백 샘플) 어긋나면 각도가 통째로 틀어집니다.
 *
 * ■ 지금까지 왜 어긋났는가  ← 근거 있음
 *   `i2s_driver_install()` 이 **설치 끝에 버스를 스스로 start 합니다.**
 *     ESP-IDF v4.4.7 components/driver/i2s.c, i2s_driver_install():
 *       Step 7 의 주석 그대로: "Set I2S clocks and start." 그리고 바로 아래
 *       ESP_GOTO_ON_ERROR(i2s_set_clk(i2s_num, 0, 0, 0), err, TAG, ...);
 *     그 i2s_set_clk() 안에 i2s_stop() … "I2S start" 주석 … i2s_start() 가 있습니다.
 *     i2s_start() 의 문서 주석도 같은 말을 합니다:
 *       "It is not necessary to call this function after i2s_driver_install()
 *        (it is started automatically)"
 *   그래서 setupMaster() 가 끝나는 순간 I2S0 가 벌써 클럭을 내보내며 캡처를 시작하고,
 *   setupSlave() 가 끝나는 (수 ms 뒤) 순간 I2S1 이 따로 시작했습니다.
 *   게다가 wireSharedClock() 은 그보다 더 뒤라서, I2S1 은 '클럭이 중간에 들어오는'
 *   상태로 출발했습니다. 어긋남이 크고, 또 **매번 달라집니다** —
 *   Wi-Fi 접속·드라이버 설치에 걸리는 시간이 부팅마다 조금씩 다르기 때문입니다.
 *   (그래서 전원을 껐다 켤 때마다 오프셋이 달라지고, 상수로 박아둘 수 없습니다.)
 *
 * ■ 어떻게 막는가
 *   ① 두 드라이버를 설치하고 클럭 배선까지 끝낸 뒤 **둘 다 i2s_stop()**
 *   ② 멈춘 동안 두 큐를 **완전히 비웁니다** (정렬 전 버퍼가 섞이지 않게)
 *   ③ **슬레이브(I2S1) 를 먼저 i2s_start()** → 클럭을 기다리는 상태로 장전
 *   ④ **마스터(I2S0) 를 마지막에 i2s_start()** → 이때 BCLK·WS 가 처음 나옴
 *   둘이 같은 첫 프레임부터 받으므로 오프셋이 0 이 됩니다.
 *
 * ■ 이 방법이 통하는 근거 (확인된 것)
 *   · i2s_stop() → i2s_rx_stop() → i2s_hal_stop_rx() → i2s_ll_rx_stop() 은
 *     `hw->conf.rx_start = 0` 한 줄입니다.
 *     (설치된 코어 2.0.17 의 tools/sdk/esp32/include/hal/esp32/include/hal/i2s_ll.h:514)
 *     i2s_start() 쪽은 같은 비트를 1 로 씁니다 (같은 파일 470).
 *   · 그 `rx_start` 비트가 마스터의 클럭 출력을 여닫는다는 것은 Espressif 자신의
 *     API 문서에 적혀 있습니다 (새 드라이버가 같은 칩의 같은 비트를 씁니다):
 *       "Disable the channel can stop the I2S communication on hardware.
 *        It will stop BCLK and WS signal but not MCLK signal"
 *       "Enable the channel can start the I2S communication on hardware.
 *        It will start outputting BCLK and WS signal."
 *       — esp-idf/components/esp_driver_i2s/include/driver/i2s_common.h
 *         (i2s_channel_disable / i2s_channel_enable 주석)
 *     새 드라이버의 i2s_channel_disable() → handle->stop() → i2s_rx_channel_stop()
 *     → i2s_hal_rx_stop() → i2s_ll_rx_stop() → 같은 `conf.rx_start = 0` 입니다.
 *     여기서는 MCLK 를 쓰지 않고 BCLK·WS 만 내보내므로 그대로 적용됩니다.
 *   · i2s_start() 가 DMA 경계를 새로 잡아 준다는 것도 소스에 있습니다.
 *     i2s_start() → i2s_rx_reset(): rw_pos = 0, curr_ptr = NULL, rx_reset,
 *     rxdma reset, rx_fifo reset → i2s_rx_start(): in_link 을 desc[0] 에 다시 걸고
 *     rx_start = 1. (v4.4.7 driver/i2s.c 의 i2s_rx_reset / i2s_rx_start / i2s_start)
 *
 * ■ 실물에서 확인해야 하는 것 (하드웨어가 없어 여기서는 확인 못 했습니다)
 *   · `rx_start = 0` 일 때 GPIO14·15 에 BCLK·WS 가 **정말 안 나오는지.**
 *     위 인용은 Espressif 의 API 문서이지 ESP32 TRM 의 레지스터 설명 자체는
 *     아닙니다. 오실로스코프나 로직 분석기로 보면 1분이면 끝납니다.
 *   · 만약 클럭이 멈추지 않더라도 **이 코드가 지금보다 낫습니다.** 그 경우
 *     남는 오프셋은 ③과 ④ 사이의 시간(= i2s_start() 한 번, 수 µs)뿐이고,
 *     한 프레임 20.8µs 와 비슷한 크기라 **0 또는 ±1 샘플**로 묶입니다
 *     (지금은 수백 샘플, 부팅마다 달라짐). ±1 샘플은 정면에서 약 ±3° 입니다.
 *     vTaskSuspendAll() 로 두 호출 사이에 태스크 전환이 끼는 것까지 막아 둡니다.
 *   · 정렬이 맞았는지는 노트북이 재 줍니다 — `--calib` 의 측정 오프셋이
 *     **0 ± 1 샘플**로 나와야 합니다. README_어레이.md 5절 참고.
 *
 * ■ 보정 경로는 그대로 둡니다
 *   구조적 정렬이 실패할 때의 안전망입니다. `--calib` 로 재서 빼는 방식은
 *   건드리지 않았습니다. 정렬이 성공하면 그 측정값이 0 근처로 나올 뿐입니다.
 */

bool     alignOK    = false;      // 마지막 정렬에서 슬레이브가 살아 있었는가
int      alignDropA = 0, alignDropB = 0;
uint32_t alignCount = 0;          // 정렬을 몇 번 했는가 (재정렬 포함)
uint32_t shortReads = 0;          // 부분 읽기가 몇 번 났는가
uint32_t overflows  = 0;          // RX 큐 넘침이 몇 번 났는가

// 멈춘 버스의 큐를 끝까지 비웁니다. 멈춰 있으니 새 버퍼가 더 안 들어와 확실히 끝납니다.
// i2s_read() 는 큐가 비면 ESP_OK + bytes_read = 0 으로 돌아옵니다
// (v4.4.7 driver/i2s.c 의 i2s_read: xQueueReceive 실패 시 while 루프를 break).
static int drainQueue(i2s_port_t port, void *buf) {
  int dropped = 0;
  for (int guard = 0; guard < 64; guard++) {
    size_t got = 0;
    if (i2s_read(port, buf, BUS_BYTES, &got, 0) != ESP_OK || got == 0) break;
    dropped++;
  }
  return dropped;
}

// 이벤트 큐를 비우면서 '넘침'이 있었는지 봅니다.
// RX_DONE 이 버퍼마다 하나씩 들어오므로 매 루프에서 비워 줘야 큐가 막히지 않습니다
// (큐가 막히면 정작 중요한 RX_Q_OVF 알림이 버려집니다).
static bool drainEvents(QueueHandle_t q) {
  bool ovf = false;
  i2s_event_t e;
  while (q && xQueueReceive(q, &e, 0) == pdTRUE) {
    if (e.type == I2S_EVENT_RX_Q_OVF) ovf = true;
  }
  return ovf;
}

// 양쪽을 반드시 둘 다 비웁니다 (|| 로 단축평가되면 한쪽이 안 비워집니다)
static bool busOverflowed() {
  bool a = drainEvents(evtA);
  bool b = drainEvents(evtB);
  return a || b;
}

// 경고 출력 throttle — 같은 경고를 2초에 한 줄만 찍습니다.
// 출력 자체가 느려서(115200 baud) 경고를 매번 찍으면 그 사이에 DMA 가 또 넘칩니다.
uint32_t lastWarnMs = 0;
static bool warnDue() {
  uint32_t now = millis();
  if (now - lastWarnMs < 2000) return false;
  lastWarnMs = now;
  return true;
}

// verbose=true  : 기동 때. 자기점검 8버퍼 + 보고 출력.
// verbose=false : 런타임 재정렬. 점검도 출력도 없이 빠르게 끝냅니다.
//                 런타임에 점검·출력을 하면 그 수십 ms 동안 DMA(8버퍼 ≈ 21ms)가
//                 또 넘쳐서 재정렬이 스스로를 불러오는 무한 루프가 됩니다.
bool alignBuses(bool verbose) {
  alignCount++;

  // ① 둘 다 멈춤 — 마스터를 먼저 멈춰 클럭부터 끊습니다
  i2s_stop(I2S_NUM_0);
  i2s_stop(I2S_NUM_1);

  // ② 정렬 전 버퍼를 버립니다. 두 큐에 쌓인 개수가 서로 다르기 때문에
  //    "같은 개수만 버리기" 로는 안 되고 양쪽을 각각 끝까지 비워야 합니다.
  alignDropA = drainQueue(I2S_NUM_0, rawA);
  alignDropB = drainQueue(I2S_NUM_1, rawB);

  // ③④ 슬레이브 먼저 장전, 마스터 마지막
  vTaskSuspendAll();            // 두 호출 사이에 태스크 전환이 끼지 않게
  i2s_start(I2S_NUM_1);         // 슬레이브: 클럭을 기다리는 상태
  i2s_start(I2S_NUM_0);         // 마스터: 여기서 BCLK·WS 가 처음 나옴
  xTaskResumeAll();

  bool ok  = alignOK;        // 조용한 재정렬은 이전 판정을 그대로 유지합니다
  int  okA = 0, okB = 0;

  if (verbose) {
    // 슬레이브가 실제로 클럭을 받고 있는지 확인합니다 (각도는 노트북이 봅니다).
    // 양쪽에서 같은 개수(8개)를 똑같이 걷어내므로 상대 정렬은 유지됩니다.
    for (int i = 0; i < 8; i++) {
      size_t gA = 0, gB = 0;
      i2s_read(I2S_NUM_0, rawA, BUS_BYTES, &gA, 50 / portTICK_PERIOD_MS);
      i2s_read(I2S_NUM_1, rawB, BUS_BYTES, &gB, 50 / portTICK_PERIOD_MS);
      if (gA == BUS_BYTES) okA++;
      if (gB == BUS_BYTES) okB++;
    }
    ok = (okA == 8 && okB == 8);
  }

  // t_us 의 기준점을 여기로 다시 잡습니다. 재정렬하면 스트림이 새로 시작하므로
  // 블록 번호도 0 으로 돌립니다. 링버퍼에 남아 있던 과거 블록은 정렬 이전 것이라
  // 보내면 안 됩니다 — 그래서 preFill 도 비웁니다.
  alignT0us  = micros();
  blockIdx   = 0;
  preHead    = 0;
  preFill    = 0;
  preTail    = 0;
  prePending = 0;
  streaming  = false;

  if (verbose) {
    Serial.println();
    Serial.printf("[정렬] 순서     I2S1(슬레이브) -> I2S0(마스터)\r\n");
    Serial.printf("[정렬] 비운버퍼 I2S0 %d / I2S1 %d\r\n", alignDropA, alignDropB);
    Serial.printf("[정렬] 자기점검 I2S0 %d/8 · I2S1 %d/8\r\n", okA, okB);
    if (ok)           Serial.println("[정렬] OK   두 버스 모두 수신 중");
    else if (okB < 8) Serial.println("[정렬] 실패 I2S1(슬레이브) 수신 없음 - GPIO14/15 확인");
    else              Serial.println("[정렬] 실패 I2S0(마스터) 수신 없음 - GPIO32 확인");
    Serial.println();
  }

  // ★ 이벤트 큐 초기화는 반드시 '맨 마지막' 입니다.
  //   위 자기점검과 출력에 수십 ms 가 걸리는데 DMA 버퍼는 8개(약 21ms)뿐이라
  //   그 사이에 넘침이 또 생깁니다. 이 초기화를 출력 앞에 두면 그때 생긴 이벤트가
  //   남아서, 다음 루프가 또 재정렬하고 또 출력하는 무한 루프가 됩니다.
  //   (실물에서 누적 977회까지 올라가는 걸 확인하고 고쳤습니다.)
  if (evtA) xQueueReset(evtA);
  if (evtB) xQueueReset(evtB);
  return ok;
}

/* ── 프리롤 링버퍼 확보 ──────────────────────────────────────────────
 *
 * ■ 왜 200ms 인가
 *   덮어야 하는 것: 게이트 지연 = GATE_HOLD(40) × 2.6667ms ≈ **107ms**.
 *   onset 은 그 107ms 전에 지나갔으므로 최소 107ms 는 거슬러야 하고,
 *   게이트가 임계값을 몇 프레임 놓쳤다 다시 잡는 경우까지 보면 여유가 필요합니다.
 *   200ms 는 107ms 의 약 2배입니다.
 *
 * ■ 메모리 계산 (48kHz · 4채널 · int16 = 384,000 B/s)
 *     블록 하나 = 1024 B = 2.6667ms
 *     200ms → 75블록, 링은 77슬롯 →  78,848 B  (77 KiB)
 *     250ms → 93블록, 링은 95슬롯 →  97,280 B  (95 KiB)
 *     150ms → 56블록, 링은 58슬롯 →  59,392 B  (58 KiB)
 *     120ms → 45블록, 링은 47슬롯 →  48,128 B  (47 KiB)
 *
 * ■ 왜 링이 '보낼 깊이 + 2' 로 충분한가  ← 처음엔 더 크게 잡아야 한다고 봤는데 아닙니다
 *   쏟아내는 동안 머리(쓰기)는 루프마다 1칸, 꼬리(보내기)는 PREROLL_DRAIN 칸
 *   나아갑니다. 꼬리가 더 빠르므로 **빈 슬롯은 매 루프 (DRAIN−1)칸씩 늘어납니다.**
 *   즉 머리가 꼬리를 덮칠 일이 없고, 시작할 때 쓸 빈 슬롯 1칸만 있으면 됩니다.
 *   (여유 2칸은 off-by-one 보험입니다.)
 *
 * ■ 왜 250ms 를 기본으로 안 했는가
 *   WROOM-32D 는 PSRAM 이 없고, Wi-Fi 스택이 힙을 상당히 먹습니다. 중요한 건
 *   남은 총량이 아니라 **한 번에 잡을 수 있는 연속 블록**인데, 95 KiB 를 통째로
 *   잡는 건 실패할 수 있습니다. 그래서 200ms 를 기본으로 두고 아래로 줄여 봅니다.
 *   기동 로그에 '가장 큰 연속 블록'을 찍으니, 여유가 넉넉하면 PREROLL_MS 를
 *   250 으로 올리세요. **실물에서 확인해야 하는 수치입니다** (여기서는 못 쟀습니다).
 *
 * ■ Wi-Fi 다음에 할당하는 이유
 *   먼저 잡으면 연속 블록은 크게 얻지만 Wi-Fi 가 메모리 부족으로 못 뜰 수 있습니다.
 *   프리롤은 없어도 동작하지만 네트워크가 없으면 아무것도 못 합니다. 그래서 뒤로.
 */
bool setupPreroll() {
  Serial.printf("[프리롤] 여유 힙 %u B · 가장 큰 연속 블록 %u B\r\n",
                (unsigned)heap_caps_get_free_size(MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL),
                (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL));

  for (int ms = wsOn ? PREROLL_MIN_MS : PREROLL_MS; ms >= PREROLL_MIN_MS; ms -= 40) {
    int depth = (ms * SR / 1000) / FRAME;     // 보낼 블록 수
    int slots = depth + (wsOn ? 10 : 2);      // 링 크기 (위 주석, 'WebSocket 으로 보내기' 참고)
    size_t pcmBytes = (size_t)slots * BLOCK_BYTES;

    int16_t *b = (int16_t *)heap_caps_malloc(pcmBytes,
                                             MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL);
    if (!b) {
      Serial.printf("[프리롤] %dms (%u B) 할당 실패 — 줄여 봅니다\r\n",
                    ms, (unsigned)pcmBytes);
      continue;
    }
    PreMeta *m = (PreMeta *)heap_caps_malloc(sizeof(PreMeta) * slots,
                                             MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL);
    if (!m) { heap_caps_free(b); continue; }

    memset(m, 0, sizeof(PreMeta) * slots);
    preBuf = b; preMeta = m; preSlots = slots; preDepth = depth; prerollMs = ms;
    Serial.printf("[프리롤] ✅ %dms 확보 — %d블록 / 링 %d슬롯 / %u B\r\n",
                  ms, depth, slots, (unsigned)pcmBytes);
    Serial.printf("[프리롤]    게이트 지연 %dms 를 덮습니다 (GATE_HOLD %d프레임)\r\n",
                  (int)((uint32_t)GATE_HOLD * FRAME * 1000 / SR), GATE_HOLD);
    Serial.printf("[프리롤]    쏟아낼 때 루프당 최대 %d패킷 — 다 보내는 데 약 %dms\r\n",
                  PREROLL_DRAIN,
                  (int)((uint32_t)depth / (PREROLL_DRAIN - 1) * FRAME * 1000 / SR));
    return true;
  }

  // 안전하게 빠지는 경로 — 프리롤 없이 예전처럼 동작합니다 (onset 은 놓칩니다).
  Serial.printf("[프리롤] ❌ %dms 조차 확보 못 했습니다 — 프리롤 없이 돌아갑니다\r\n",
                PREROLL_MIN_MS);
  Serial.println("[프리롤]    각도는 나오지만 onset 창을 놓쳐 정확도가 떨어집니다.");
  Serial.println("[프리롤]    FRAME 을 줄이거나 Wi-Fi 버퍼를 줄여 다시 보세요.");
  return false;
}

/* ── WebSocket 으로 보내기 ("VIA WS") ───────────────────────────────
 * 공유기에 포트를 열지 않고 집 밖의 서버로 소리를 보내는 길입니다. 노드가 먼저
 * wss 로 연결을 걸고, UDP 로 보내던 패킷을 **그대로** 이어 붙여 보냅니다. 서버의
 * tools/node_ws.py 가 풀어서 doa.py 에 넘기고, doa.py 의 명령은 같은 연결로 옵니다.
 *
 *   WSURL wss://주소[:포트]/경로     보낼 곳 (저장됨)
 *   WSKEY <키>                       서버의 NODE_KEY 와 같은 값 (저장됨, 화면에 안 찍음)
 *   VIA WS | VIA UDP                 길 바꾸기 (저장하고 재부팅). 기본은 UDP
 *
 * ■ 연결이 없는 동안은 저절로 UDP 로 보냅니다. 그래서 같은 망이면 소리가 안 끊깁니다.
 *
 * ■ 복사본을 쌓지 않습니다. TCP 는 100ms 씩 막힐 수 있는데 그만큼을 따로 담을
 *   메모리가 없습니다. 그래서 큐에는 머리와 '링의 몇 번 칸' 만 넣고, 소리는 보내기
 *   직전에 링에서 꺼냅니다. 그사이 덮어써진 칸은 gen 이 달라져서 알아채고 버립니다.
 *
 * ■ 메모리: TLS 가 16KB 짜리 연속 버퍼를 두 개 씁니다. 프리롤 200ms(78KB)와 같이는
 *   못 잡아서(실측: 남은 연속 블록 32756B), 이 모드에서는 프리롤 120ms + 여유 10칸 =
 *   링 55칸(56KB)으로 줄입니다. 게이트 지연 106ms 는 여전히 덮습니다.
 *
 * ■ 네트워크 일은 코어 0 의 태스크가 합니다. loop() 에서 하면 I2S 가 넘칩니다.
 *   태스크는 Serial 을 쓰지 않고 wsNoteQ 로 넘겨 loop() 가 찍습니다(LogTee 참고).
 */
#define WS_BLOCK   (sizeof(Header) + BLOCK_BYTES)
#define WS_BATCH   3              // 한 프레임에 담을 블록 (8ms)
#define WS_WAIT_MS 10             // 덜 찼어도 이만큼 지나면 보냄
#define WS_PING_MS 10000
#define WS_DEAD_MS 30000          // 아무것도 안 오면 끊고 다시 붙음

// pages.dev, workers.dev, trycloudflare.com 이 쓰는 발급처(Google, Let's Encrypt)의 루트.
// macOS 의 시스템 루트에서 꺼냈습니다. 가장 이른 것이 2036년에 끝납니다. 같은 발급처의 RSA 루트는
// 뺐습니다. 이 노드는 ECDSA 인증서를 받고, 둘을 더 넣으면 힙을 그만큼 더 씁니다.
static const char WS_ROOTS[] =
  // GTS Root R4
  "-----BEGIN CERTIFICATE-----\n"
  "MIICCTCCAY6gAwIBAgINAgPlwGjvYxqccpBQUjAKBggqhkjOPQQDAzBHMQswCQYD\n"
  "VQQGEwJVUzEiMCAGA1UEChMZR29vZ2xlIFRydXN0IFNlcnZpY2VzIExMQzEUMBIG\n"
  "A1UEAxMLR1RTIFJvb3QgUjQwHhcNMTYwNjIyMDAwMDAwWhcNMzYwNjIyMDAwMDAw\n"
  "WjBHMQswCQYDVQQGEwJVUzEiMCAGA1UEChMZR29vZ2xlIFRydXN0IFNlcnZpY2Vz\n"
  "IExMQzEUMBIGA1UEAxMLR1RTIFJvb3QgUjQwdjAQBgcqhkjOPQIBBgUrgQQAIgNi\n"
  "AATzdHOnaItgrkO4NcWBMHtLSZ37wWHO5t5GvWvVYRg1rkDdc/eJkTBa6zzuhXyi\n"
  "QHY7qca4R9gq55KRanPpsXI5nymfopjTX15YhmUPoYRlBtHci8nHc8iMai/lxKvR\n"
  "HYqjQjBAMA4GA1UdDwEB/wQEAwIBhjAPBgNVHRMBAf8EBTADAQH/MB0GA1UdDgQW\n"
  "BBSATNbrdP9JNqPV2Py1PsVq8JQdjDAKBggqhkjOPQQDAwNpADBmAjEA6ED/g94D\n"
  "9J+uHXqnLrmvT/aDHQ4thQEd0dlq7A/Cr8deVl5c1RxYIigL9zC2L7F8AjEA8GE8\n"
  "p/SgguMh1YQdc4acLa/KNJvxn7kjNuK8YAOdgLOaVsjh4rsUecrNIdSUtUlD\n"
  "-----END CERTIFICATE-----\n"
  // ISRG Root X2
  "-----BEGIN CERTIFICATE-----\n"
  "MIICGzCCAaGgAwIBAgIQQdKd0XLq7qeAwSxs6S+HUjAKBggqhkjOPQQDAzBPMQsw\n"
  "CQYDVQQGEwJVUzEpMCcGA1UEChMgSW50ZXJuZXQgU2VjdXJpdHkgUmVzZWFyY2gg\n"
  "R3JvdXAxFTATBgNVBAMTDElTUkcgUm9vdCBYMjAeFw0yMDA5MDQwMDAwMDBaFw00\n"
  "MDA5MTcxNjAwMDBaME8xCzAJBgNVBAYTAlVTMSkwJwYDVQQKEyBJbnRlcm5ldCBT\n"
  "ZWN1cml0eSBSZXNlYXJjaCBHcm91cDEVMBMGA1UEAxMMSVNSRyBSb290IFgyMHYw\n"
  "EAYHKoZIzj0CAQYFK4EEACIDYgAEzZvVn4CDCuwJSvMWSj5cz3es3mcFDR0HttwW\n"
  "+1qLFNvicWDEukWVEYmO6gbf9yoWHKS5xcUy4APgHoIYOIvXRdgKam7mAHf7AlF9\n"
  "ItgKbppbd9/w+kHsOdx1ymgHDB/qo0IwQDAOBgNVHQ8BAf8EBAMCAQYwDwYDVR0T\n"
  "AQH/BAUwAwEB/zAdBgNVHQ4EFgQUfEKWrt5LSDv6kviejM9ti6lyN5UwCgYIKoZI\n"
  "zj0EAwMDaAAwZQIwe3lORlCEwkSHRhtFcP9Ymd70/aTSVaYgLXTWNLxBo1BfASdW\n"
  "tL4ndQavEi51mI38AjEAi/V3bNTIZargCyzuFJ0nN6T5U6VR5CmD1/iQMVtCnwr1\n"
  "/q4AaOeMSQ+2b1tbFfLn\n"
  "-----END CERTIFICATE-----\n"
;

struct WsItem { Header h; int16_t slot; uint32_t gen; };
static QueueHandle_t wsQ = NULL, wsCmdQ = NULL, wsNoteQ = NULL;
static String   wsHost, wsPath;
static uint16_t wsPort = 443;
static uint8_t *wsBuf = NULL;
static volatile bool     wsUp = false;
static TaskHandle_t wsHandle = NULL;
static volatile uint32_t wsSent = 0, wsLost = 0, wsMaxMs = 0;
RTC_NOINIT_ATTR static uint32_t wsCrash, wsCrashMark;   // 재부팅해도 남고, 전원을 빼면 사라집니다

static void wsNote(const char *fmt, ...) {
  char m[112];
  va_list a; va_start(a, fmt); vsnprintf(m, sizeof(m), fmt, a); va_end(a);
  xQueueSend(wsNoteQ, m, 0);
}

static bool wsParse(const String &url) {
  if (!url.startsWith("wss://")) return false;
  String rest = url.substring(6);
  int sl = rest.indexOf('/');
  String host = sl < 0 ? rest : rest.substring(0, sl);
  wsPath = sl < 0 ? String("/") : rest.substring(sl);
  int co = host.indexOf(':');
  wsPort = co < 0 ? 443 : host.substring(co + 1).toInt();
  wsHost = co < 0 ? host : host.substring(0, co);
  return wsHost.length() > 3 && wsPort > 0;
}

// loop() 에서: 보낼 패킷을 큐에 넣습니다. slot 이 -1 이면 머리만(음량) 보냅니다.
// (인자가 Header 가 아닌 이유: 아두이노가 함수 선언을 Header 정의보다 앞에 만들어 넣습니다)
static void wsPut(const void *head, int slot) {
  WsItem it;
  memcpy(&it.h, head, sizeof(Header));
  it.slot = slot;
  it.gen  = slot < 0 ? 0 : preMeta[slot].gen;
  if (xQueueSend(wsQ, &it, 0) != pdTRUE) wsLost++;
}

static bool wsWrite(WiFiClientSecure &c, const uint8_t *p, size_t len) {
  uint32_t t0 = millis();
  while (len) {
    size_t n = c.write(p, len);      // 일부만 쓰고 돌아올 수 있습니다
    if (n == 0 || n > len) return false;
    p += n; len -= n;
  }
  uint32_t dt = millis() - t0;
  if (dt > wsMaxMs) wsMaxMs = dt;
  return true;
}

// buf 앞 8바이트를 비워 두고 부릅니다. 클라이언트는 반드시 가려서(mask) 보내야 합니다.
static bool wsFrame(WiFiClientSecure &c, uint8_t op, uint8_t *buf, size_t len) {
  uint32_t mask = esp_random();
  uint8_t *body = buf + 8, *at = body;
  for (size_t i = 0; i < len; i++) body[i] ^= ((uint8_t *)&mask)[i & 3];
  memcpy(at -= 4, &mask, 4);
  if (len > 125) { *--at = len & 0xff; *--at = len >> 8; *--at = 0x80 | 126; }
  else           { *--at = 0x80 | len; }
  *--at = 0x80 | op;
  return wsWrite(c, at, body + len - at);
}

// 서버가 보낸 것: 명령(글자), ping, 닫기. 우리 서버는 짧은 것만 보냅니다.
static const char *wsPoll(WiFiClientSecure &c, uint8_t *rx, size_t &have, uint32_t &heard) {
  int av;
  while ((av = c.available()) > 0) {
    int r = c.read(rx + have, min((size_t)av, (size_t)136 - have));
    if (r <= 0) break;
    have += r; heard = millis();
    while (have >= 2) {
      size_t len = rx[1] & 0x7f;
      if ((rx[1] & 0x80) || len > 125) return "모르는 프레임";
      if (have < 2 + len) break;
      uint8_t op = rx[0] & 0x0f;
      if (op == 8) return "서버가 닫음";
      if (op == 9) {
        uint8_t pong[8 + 125];
        memcpy(pong + 8, rx + 2, len);
        if (!wsFrame(c, 10, pong, len)) return "보내다 끊김";
      }
      if (op == 1 && len < 64) {
        char cmd[64] = {0};
        memcpy(cmd, rx + 2, len);
        // 밖에서 오는 명령은 이것만 받습니다. Wi-Fi 나 보낼 곳은 같은 망에서만 바꿉니다.
        static const char *ok[] = {"STREAM", "AUTO", "OFF", "QUIET", "GO", "GAIN "};
        for (const char *k : ok)
          if (!strncmp(cmd, k, strlen(k))) { xQueueSend(wsCmdQ, cmd, 0); break; }
      }
      have -= 2 + len;
      memmove(rx, rx + 2 + len, have);
    }
  }
  return c.connected() ? NULL : "끊김";
}

static const char *wsSession(WiFiClientSecure &c) {
  uint32_t t0 = millis();
  c.setCACert(WS_ROOTS);
  c.setHandshakeTimeout(20);
  disableCore0WDT();                 // 인증서 확인은 코어 0 을 몇 초 붙잡습니다
  int ok = c.connect(wsHost.c_str(), wsPort, 10000);
  enableCore0WDT();
  if (!ok) {
    static char why[80]; char e[56] = "";
    int code = c.lastError(e, sizeof(e));
    snprintf(why, sizeof(why), "연결 실패 (%d %s)", code, e);
    return why;
  }
  uint8_t rnd[16], k64[32]; size_t kn = 0;
  esp_fill_random(rnd, sizeof(rnd));
  mbedtls_base64_encode(k64, sizeof(k64), &kn, rnd, sizeof(rnd));
  int n = snprintf((char *)wsBuf, WS_BLOCK, "GET %s HTTP/1.1\r\nHost: %s\r\nUser-Agent: kinder-mic\r\n"
                   "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                   "Sec-WebSocket-Key: %.*s\r\nX-Node-Key: %s\r\n\r\n",
                   wsPath.c_str(), wsHost.c_str(), (int)kn, k64, cfgWsKey.c_str());
  if (n >= (int)WS_BLOCK || !wsWrite(c, wsBuf, n)) return "요청 실패";
  size_t got = 0;
  while (got < 2 * WS_BLOCK) {
    if (millis() - t0 > 30000) return "응답 없음";
    if (c.available() <= 0) { if (!c.connected()) return "응답 전에 끊김"; vTaskDelay(1); continue; }
    if (c.read(wsBuf + got, 1) == 1) got++;
    if (got >= 4 && !memcmp(wsBuf + got - 4, "\r\n\r\n", 4)) break;
  }
  if (got < 12 || memcmp(wsBuf + 9, "101", 3)) {
    static char why[40];
    snprintf(why, sizeof(why), "서버가 거절 (%.3s)", got >= 12 ? (char *)wsBuf + 9 : "?");
    return why;
  }
  xQueueReset(wsQ);
  wsNote("[WS] 붙었습니다 — %s (%lums, 여유 힙 %lu)", wsHost.c_str(),
         (unsigned long)(millis() - t0), (unsigned long)esp_get_free_heap_size());
  wsUp = true;

  uint8_t rx[136]; size_t have = 0;
  uint32_t heard = millis(), pinged = millis(), rested = millis();
  const char *why;
  for (;;) {
    size_t len = 0; uint32_t first = 0;
    uint8_t *body = wsBuf + 8;
    while (len + WS_BLOCK <= WS_BATCH * WS_BLOCK) {
      uint32_t age = len ? millis() - first : 0;
      TickType_t wait = len ? (age < WS_WAIT_MS ? pdMS_TO_TICKS(WS_WAIT_MS - age) : 0) : pdMS_TO_TICKS(20);
      WsItem it;
      if (xQueueReceive(wsQ, &it, wait) != pdTRUE) { rested = millis(); break; }
      if (!len) first = millis();
      memcpy(body + len, &it.h, sizeof(Header));
      if (it.slot < 0) { len += sizeof(Header); continue; }
      const PreMeta &m = preMeta[it.slot];
      if (m.gen == it.gen) memcpy(body + len + sizeof(Header), preBuf + (size_t)it.slot * FRAME * 4, BLOCK_BYTES);
      __sync_synchronize();
      if (m.gen != it.gen) { wsLost++; continue; }       // 꺼내기 전이나 도중에 덮어써짐
      len += WS_BLOCK;
      wsSent++;
    }
    if (len && !wsFrame(c, 2, wsBuf, len)) return "보내다 끊김";
    if ((why = wsPoll(c, rx, have, heard))) return why;
    // 서버나 중간의 Cloudflare 가 반드시 답하므로 살아 있는지 알 수 있습니다
    if (millis() - pinged > WS_PING_MS) {
      pinged = millis();
      if (!wsFrame(c, 9, wsBuf, 0)) return "보내다 끊김";
    }
    if (millis() - heard > WS_DEAD_MS) return "답이 없음";
    if (millis() - rested > 200) { vTaskDelay(1); rested = millis(); }   // 밀렸을 때도 코어 0 을 잠깐 놓습니다
  }
}

static void wsTask(void *) {
  uint32_t pause = 2000;
  for (;;) {
    if (WiFi.status() != WL_CONNECTED) { vTaskDelay(pdMS_TO_TICKS(500)); continue; }
    uint32_t t0 = millis();
    {
      WiFiClientSecure c;
      const char *why = wsSession(c);
      wsUp = false;
      c.stop();
      if (millis() - t0 > 60000) pause = 2000;
      wsNote("[WS] %s — %lu초 뒤 다시 붙습니다. 그동안 UDP 로 보냅니다", why, (unsigned long)(pause / 1000));
    }
    vTaskDelay(pdMS_TO_TICKS(pause));
    pause = min(pause * 2, (uint32_t)60000);
  }
}

// setup() 첫머리: 이번에 WebSocket 으로 갈지 정합니다. 프리롤 크기가 여기에 달렸습니다.
static void wsDecide() {
  esp_reset_reason_t r = esp_reset_reason();
  bool bad = r == ESP_RST_PANIC || r == ESP_RST_INT_WDT || r == ESP_RST_TASK_WDT || r == ESP_RST_WDT;
  if (wsCrashMark != 0x57534F4B || !bad) { wsCrashMark = 0x57534F4B; wsCrash = 0; }
  else wsCrash++;
  wsOn = cfgViaWs && wsParse(cfgWsUrl) && cfgWsKey.length();
  if (cfgViaWs && !wsOn) Serial.println("[WS] WSURL 과 WSKEY 가 필요합니다 — UDP 로 보냅니다");
  if (wsOn && wsCrash >= 3) {
    wsOn = false;
    Serial.println("[WS] 비정상 재부팅이 3번 이어져 이번에는 UDP 로 보냅니다. 다시 하려면 VIA WS");
  }
}

static void wsBegin() {             // setup() 끝
  if (!wsOn) return;
  wsBuf   = (uint8_t *)malloc(8 + WS_BATCH * WS_BLOCK);
  wsQ     = xQueueCreate(64, sizeof(WsItem));
  wsCmdQ  = xQueueCreate(4, 64);
  wsNoteQ = xQueueCreate(4, 112);
  if (!preBuf || !wsBuf || !wsQ || !wsCmdQ || !wsNoteQ ||
      xTaskCreatePinnedToCore(wsTask, "ws", 8192, NULL, 2, &wsHandle, 0) != pdPASS) {
    wsOn = false;
    Serial.println("[WS] 메모리가 모자라 UDP 로 보냅니다");
    return;
  }
  Serial.printf("[WS] %s 로 연결합니다\r\n", wsHost.c_str());
}

static void wsLoop() {              // loop() 에서
  if (!wsOn) return;
  char m[112];
  while (xQueueReceive(wsNoteQ, m, 0) == pdTRUE) { Serial.print(m); Serial.print("\r\n"); }
  if (wsUp && millis() > 120000) wsCrash = 0;      // 잘 돌고 있으니 다시 셉니다
  static uint32_t next = 0;
  if (wsUp && (int32_t)(millis() - next) >= 0) {
    next = millis() + 20000;
    Serial.printf("[WS] 보냄 %lu블록 · 버림 %lu · 쓰기 최대 %lums · 여유 힙 %lu (최저 %lu) · 남은 스택 %u\r\n",
                  (unsigned long)wsSent, (unsigned long)wsLost, (unsigned long)wsMaxMs,
                  (unsigned long)esp_get_free_heap_size(), (unsigned long)esp_get_minimum_free_heap_size(),
                  (unsigned)uxTaskGetStackHighWaterMark(wsHandle));
    wsSent = wsLost = wsMaxMs = 0;
  }
}

/* ── UDP 전송 + 실측 ────────────────────────────────────────────────
 * 100% 연속 전송(384 KB/s)에서 ESP32 가 병목인지 아닌지는 **재 봐야** 압니다.
 * 추측으로 두지 않기 위해 여기서 세 가지를 잡습니다:
 *   · 전송 실패 횟수 — endPacket() 이 0 을 돌려주면 Wi-Fi 송신 큐가 찬 것입니다
 *   · 전송에 걸린 최대 시간 — 이게 **2667µs(한 블록 주기)** 를 넘으면 루프가 밀립니다
 *     DMA 여유는 버퍼 8개 = 약 21ms 라, 그 안이면 버티고 넘으면 넘침이 납니다
 *   · 평균 시간
 * 2초에 한 줄만 찍습니다(warnDue). 숫자는 조용히 계속 쌓입니다.
 */
uint32_t txOk = 0, txFail = 0, txMaxUs = 0, txNext = 0, txFailNext = 0;
uint64_t txSumUs = 0;

static void txSend(size_t len) {
  // VIA WS 로 다시 붙는 몇 초 동안은 TLS 와 힙을 나눠 씁니다. Wi-Fi 전송 버퍼는 밀리면
  // 남은 힙을 다 쓸 때까지 늘어나므로, 여유가 적으면 이 패킷을 포기합니다.
  if (wsOn && esp_get_free_heap_size() < 16000) { txFail++; return; }
  uint32_t t0 = micros();
  udp.beginPacket(cfgServer.c_str(), SERVER_PORT);
  udp.write(packet, len);
  int ok = udp.endPacket();
  uint32_t dt = micros() - t0;

  if (ok) txOk++; else txFail++;
  txSumUs += dt;
  if (dt > txMaxUs) txMaxUs = dt;
}

// 전송 상태를 한 줄로. 연속 전송이 버티는지 보는 창입니다.
static void txReport() {
  uint32_t n = txOk + txFail;
  if (!n) return;
  Serial.printf("[전송] %lu개 중 실패 %lu · 평균 %luus · 최대 %luus "
                "(블록주기 %dus, DMA여유 약 21000us)%s\r\n",
                (unsigned long)n, (unsigned long)txFail,
                (unsigned long)(txSumUs / n), (unsigned long)txMaxUs,
                (int)((uint32_t)FRAME * 1000000UL / SR),
                (txFail || txMaxUs > 21000) ? "  <-- 볼 것" : "");
  txOk = txFail = 0; txMaxUs = 0; txSumUs = 0;
}

/* ── 박수 한 번으로 네 쌍의 시간차를 재는 기능 ("CLAP") ──────────────
 *
 * 왜 박수인가: 기동 때 재는 생 교차상관은 **백색화를 안 하므로** 에너지가 큰
 * 주파수에 끌려다닙니다. 주변 웅웅거림은 좁은 대역이라 상관 곡선이 출렁이고
 * lag 이 엉뚱하게 잡힙니다. 박수는
 *   · 광대역이라 피크가 뾰족해지고 (PHAT 없이도)
 *   · 충격음이라 자기상관이 좁은 스파이크여서 lag 이 1~2샘플로 특정되고
 *   · 첫 파면이 반사보다 먼저 와서 직접음만 보게 되고
 *   · 커서 한 번으로 충분합니다.
 *
 * 쓰는 법: 노드에 CLAP 을 보내고 손뼉을 칩니다. 한 번 재고 스스로 꺼집니다.
 * 알고 있는 방향(예: 정면)에서 치면 기하까지 같이 확인됩니다.
 *
 * 과거 구간은 프리롤 링버퍼에서 가져옵니다 — 박수를 감지한 뒤에 녹음을 시작할
 * 수는 없으니, 이미 담아 둔 것을 쓰는 게 유일한 방법입니다.
 *
 * 누적은 int64 로 합니다. ESP32 의 FPU 는 단정밀도라 double 연산이 소프트웨어로
 * 돌아 느립니다 — 6쌍 × 53lag × 460샘플을 double 로 하면 루프가 밀려 DMA 가
 * 넘칩니다. int16 곱은 int32 에 들어가고 그 합은 int64 에 넉넉히 들어갑니다.
 */
// 박수 검사는 **일부러 창을 아주 넓게** 봅니다 (±200샘플 = ±4.2ms).
// 물리적으로 가능한 지연은 23샘플(변)·33샘플(대각)뿐이지만, 어떤 채널이
// 그 밖으로 밀려 있는지를 알아내려면 한계 밖도 봐야 합니다.
//   · 큰 lag 에서 피크가 0.9 이상으로 뜨면 → 그 채널은 **단순히 밀린 것**이고
//     그 lag 이 밀린 양입니다 (마이크는 정상, 읽기 경로 문제)
//   · 어느 lag 에서도 0.5 를 못 넘으면 → 그 채널의 **샘플 자체가 뒤틀린 것**입니다
// 긁기 테스트에서 네 채널이 각각 분리되는데도 상관이 0.5 에 머무는 상황을
// 가리기 위한 것입니다.
#define CLAP_MAXLAG  200
#define CLAP_BLOCKS  8                                  // 8블록 = 1024샘플 = 21.3ms
static int16_t *clapBuf = NULL;   // 8KB. 잴 때만 잡습니다 — 늘 잡아 두면 VIA WS 로 다시 붙을 때
                                  // 힙이 1.8KB 까지 내려갔습니다(실측)
static bool clapMem(bool on) {
  if (on && !clapBuf) clapBuf = (int16_t *)malloc(CLAP_BLOCKS * FRAME * 4 * sizeof(int16_t));
  if (!on) { free(clapBuf); clapBuf = NULL; }
  if (on && !clapBuf) Serial.println("[메모리] 8KB 를 못 잡아 이번 측정은 건너뜁니다");
  return on == (clapBuf != NULL);
}
bool     clapArm  = false;
int      clapWait = -1;                                 // -1 = 대기 안 함
double   clapBase = 0;                                  // rmsFull 의 느린 평균

// clapBuf 안에서 두 채널의 +피크 lag 을 찾습니다.
// 부호 규약: L 이 양수면 b 가 a 보다 **늦게** 들린 것입니다
// (a[i] 와 b[i+L] 을 맞췄다는 뜻). doa.py 의 부호와 다를 수 있으니 값만 보세요.
static int clapLag(int ca, int cb, double *peakOut) {
  const int W = CLAP_MAXLAG;
  const int n = CLAP_BLOCKS * FRAME;
  int64_t best = 0, bestAbsRef = 0;
  int bestLag = 0;
  int64_t ea = 0, eb = 0;
  for (int i = W; i < n - W; i++) {
    int32_t va = clapBuf[i*4 + ca], vb = clapBuf[i*4 + cb];
    ea += (int64_t)va * va; eb += (int64_t)vb * vb;
  }
  for (int L = -W; L <= W; L++) {
    int64_t s = 0;
    for (int i = W; i < n - W; i++)
      s += (int64_t)clapBuf[i*4 + ca] * (int64_t)clapBuf[(i+L)*4 + cb];
    if (s > best) { best = s; bestLag = L; }
  }
  bestAbsRef = (int64_t)sqrt((double)ea * (double)eb);
  *peakOut = (bestAbsRef > 0) ? (double)best / (double)bestAbsRef : 0.0;
  return bestLag;
}

static void clapReport() {
  // 변 쌍 4개 + 대각 2개. doa.py 의 PAIRS 와 같은 묶음입니다.
  const int pa[6] = {0, 2, 0, 1, 0, 1};
  const int pb[6] = {1, 3, 2, 3, 3, 2};
  const char *nm[6] = {"12", "34", "13", "24", "14", "23"};
  double sideMax = sideLagMax();
  double diagMax = diagLagMax();

  Serial.printf("[박수] 창 +-%d샘플 (물리한계 변 %.1f / 대각 %.1f)\r\n",
                CLAP_MAXLAG, sideMax, diagMax);
  for (int k = 0; k < 6; k++) {
    double pv = 0;
    int L = clapLag(pa[k], pb[k], &pv);
    double lim = (k < 4) ? sideMax : diagMax;
    bool over = fabs((double)L) > lim;
    const char *tag = "";
    if (over && pv > 0.85) tag = "  <-- 한계 밖인데 피크가 뚜렷: 그만큼 밀려 있습니다";
    else if (over)         tag = "  <-- 한계 밖 + 피크도 약함";
    else if (pv < 0.60)    tag = "  <-- 한계 안인데 피크가 약함: 파형이 안 맞습니다";
    Serial.printf("[박수]  tau%s %+4d샘플  피크 %+.2f%s\r\n", nm[k], L, pv, tag);
  }
  Serial.println("[박수] 읽는 법: tau12~tau34, tau13~tau24 가 서로 비슷해야 합니다.");
  Serial.println("       한 채널이 든 쌍만 전부 이상하면 그 채널의 읽기가 어긋난 것입니다");
  Serial.println("       (마이크 유무가 아닙니다 — 긁어서 분리되면 마이크는 살아 있습니다)");
}

/* ── "CURVE" : 여섯 쌍의 상관 곡선 **전체**를 시리얼로 뱉습니다 ────────
 *
 * 왜 곡선 전체인가: 지금까지 저는 피크값과 lag 숫자만 보여드렸습니다. 그게
 * 문제였습니다 — 피크가 뾰족한지, 아니면 곡선이 평평해서 lag 이 의미 없는지
 * 구분할 수 없습니다. 실제로 그 때문에 같은 배선에서 판정이 엇갈렸습니다.
 * 곡선을 그려 보면 한눈에 보입니다.
 *
 * 왜 8블록(1024샘플)인가: 블록 하나(128샘플) 안에서 ±60샘플을 훑으면 안쪽이
 * 8샘플밖에 안 남아 통계가 안 됩니다. 8블록을 연속으로 읽으면 안쪽이 904샘플
 * 남습니다.
 *
 * 처프와 함께 쓰면 전환음 감지가 필요 없습니다 — 휴대폰으로 처프를 계속 틀어
 * 두고 아무 때나 CURVE 를 보내면 됩니다. 처프는 정합필터처럼 피크를 세웁니다.
 *
 * 출력은 노트북에서 그래프로 그릴 수 있게 한 줄에 쌍 하나씩 CSV 로 찍습니다.
 */
static void curveDump() {
  const int W = 60;
  const int NB = CLAP_BLOCKS;              // 8블록
  const int n  = NB * FRAME;               // 1024샘플

  /* 신호가 올 때까지 기다립니다 — 이게 없으면 침묵을 재고 끝납니다.
   *
   * 실패 경험: 처프를 0.5초 스윕 + 0.4초 침묵으로 만들었더니 측정 창(21ms)이
   * 침묵 구간에 떨어질 확률이 44% 였습니다. 실제로 그렇게 돼서 RMS 200,
   * 모든 lag 이 0 근처인 쓸모없는 곡선이 나왔습니다. 조용한 걸 재고
   * '정상 범위' 라고 찍으면 최악입니다.
   *
   * 그래서 최대 3초 동안 블록을 흘려보내며 기다리고, 레벨이 올라온 블록부터
   * 잡습니다. 못 기다리면 그 사실을 분명히 말하고 멈춥니다.
   */
  const uint32_t WANT_RMS = 1200;        // 이보다 커야 방향 정보가 있다고 봅니다
  uint32_t waited = 0, lvl = 0;
  while (waited < 1125) {                // 1125블록 = 약 3초
    size_t gA = 0, gB = 0;
    i2s_read(I2S_NUM_0, rawA, BUS_BYTES, &gA, 50 / portTICK_PERIOD_MS);
    i2s_read(I2S_NUM_1, rawB, BUS_BYTES, &gB, 50 / portTICK_PERIOD_MS);
    if (gA != BUS_BYTES || gB != BUS_BYTES) { Serial.println("[곡선] 읽기 실패"); return; }
    double s2 = 0;
    for (int i = 0; i < FRAME; i++) {
      double v = (double)applyInv(rawA[i*2+0] >> gainShift, 0);
      s2 += v * v;
    }
    lvl = (uint32_t)sqrt(s2 / FRAME);
    if (lvl >= WANT_RMS) break;
    waited++;
  }
  if (lvl < WANT_RMS) {
    Serial.print("[곡선] 3초 기다렸지만 신호가 약합니다 (ch1 RMS ");
    Serial.print(lvl);
    Serial.print(", 필요 ");
    Serial.print(WANT_RMS);
    Serial.println("). 소리를 키우거나 가까이 하고 다시 CURVE 를 주세요");
    Serial.println("[곡선] 끝");
    return;
  }
  Serial.print("[곡선] 신호 잡음 — ch1 RMS ");
  Serial.print(lvl);
  Serial.print(" (");
  Serial.print(waited);
  Serial.println("블록 기다림)");

  // 8블록을 나란히 읽어 ch 인터리브로 담습니다 (증폭·반전 적용 = 서버가 받는 것과 동일)
  for (int b = 0; b < NB; b++) {
    size_t gA = 0, gB = 0;
    i2s_read(I2S_NUM_0, rawA, BUS_BYTES, &gA, 50 / portTICK_PERIOD_MS);
    i2s_read(I2S_NUM_1, rawB, BUS_BYTES, &gB, 50 / portTICK_PERIOD_MS);
    if (gA != BUS_BYTES || gB != BUS_BYTES) { Serial.println("[곡선] 읽기 실패"); return; }
    for (int i = 0; i < FRAME; i++) {
      int idx = (b * FRAME + i) * 4;
      clapBuf[idx + 0] = (int16_t)constrain(applyInv(rawA[i*2+0] >> gainShift, 0), -32768, 32767);
      clapBuf[idx + 1] = (int16_t)constrain(applyInv(rawA[i*2+1] >> gainShift, 1), -32768, 32767);
      clapBuf[idx + 2] = (int16_t)constrain(applyInv(rawB[i*2+0] >> gainShift, 2), -32768, 32767);
      clapBuf[idx + 3] = (int16_t)constrain(applyInv(rawB[i*2+1] >> gainShift, 3), -32768, 32767);
    }
  }

  const int pa[6] = {0, 2, 0, 1, 0, 1};
  const int pb[6] = {1, 3, 2, 3, 3, 2};
  const char *nm[6] = {"12", "34", "13", "24", "14", "23"};

  // 잡은 구간의 채널별 RMS — 침묵을 쟀는지, 클리핑했는지 바로 보입니다
  {
    double q[4] = {0, 0, 0, 0};
    for (int i = 0; i < n; i++)
      for (int ch = 0; ch < 4; ch++) {
        double v = (double)clapBuf[i*4 + ch];
        q[ch] += v * v;
      }
    Serial.print("[곡선] 잡은구간 RMS ");
    for (int ch = 0; ch < 4; ch++) {
      Serial.print("ch");
      Serial.print(ch + 1);
      Serial.print(" ");
      Serial.print((int)sqrt(q[ch] / n));
      Serial.print(ch < 3 ? "  " : "");
    }
    Serial.println("   (32767 근처면 클리핑 — GAIN 을 올리세요)");
  }

  Serial.print("[곡선] 간격 ");
  Serial.print(arrayMm);
  Serial.print("mm 이웃한계 ");
  Serial.print(sideLagMax(), 1);
  Serial.print(" 대각한계 ");
  Serial.println(diagLagMax(), 1);
  Serial.print("[곡선] lag ");
  Serial.print(-W);
  Serial.print(" .. ");
  Serial.println(W);

  for (int k = 0; k < 6; k++) {
    int ca = pa[k], cb = pb[k];
    int64_t ea = 0, eb = 0;
    for (int i = W; i < n - W; i++) {
      int32_t va = clapBuf[i*4 + ca], vb = clapBuf[i*4 + cb];
      ea += (int64_t)va * va; eb += (int64_t)vb * vb;
    }
    double den = sqrt((double)ea * (double)eb);
    if (den < 1.0) den = 1.0;

    Serial.print("[곡선] tau");
    Serial.print(nm[k]);
    Serial.print(",");
    for (int L = -W; L <= W; L++) {
      int64_t s = 0;
      for (int i = W; i < n - W; i++)
        s += (int64_t)clapBuf[i*4 + ca] * (int64_t)clapBuf[(i+L)*4 + cb];
      Serial.print((double)s / den, 3);
      if (L < W) Serial.print(",");
    }
    Serial.println();
  }
  Serial.println("[곡선] 끝");
}

// 링의 한 슬롯을 4채널 PCM 패킷으로 보냅니다 (type 2).
// t_us 는 그 슬롯에 적어 둔 '잡힌 시각'을 씁니다 — 지금 시각이 아닙니다.
static void sendSlot(int slot, bool gate) {
  Header h;
  h.magic[0] = 'K'; h.magic[1] = 'A';
  h.node = NODE_ID;
  h.type = 2;
  h.seq = seq++;                      // 단조 증가 — 노트북이 이걸로 유실을 셉니다
  h.t_us = preMeta[slot].t_us;
  h.n = FRAME;
  h.rmsBand = preMeta[slot].rmsBand;
  h.rmsFull = preMeta[slot].rmsFull;
  h.flags = (gate ? 1 : 0) | (quiet ? 2 : 0) | (alignOK ? 4 : 0);
  h.gainShift = (uint8_t)gainShift;   // GAIN 명령이 10~16 으로 묶어 둡니다

  if (wsUp) { wsPut(&h, slot); return; }
  memcpy(packet, &h, sizeof(h));
  memcpy(packet + sizeof(h), preBuf + (size_t)slot * FRAME * 4, BLOCK_BYTES);
  txSend(sizeof(h) + BLOCK_BYTES);
}

// 음량만 보냅니다 (type 0).
static void sendRms(uint32_t t_us, uint16_t rmsBand, uint16_t rmsFull, bool gate) {
  Header h;
  h.magic[0] = 'K'; h.magic[1] = 'A';
  h.node = NODE_ID;
  h.type = 0;
  h.seq = seq++;
  h.t_us = t_us;
  h.n = 0;
  h.rmsBand = rmsBand;
  h.rmsFull = rmsFull;
  h.flags = (gate ? 1 : 0) | (quiet ? 2 : 0) | (alignOK ? 4 : 0);
  h.gainShift = (uint8_t)gainShift;   // GAIN 명령이 10~16 으로 묶어 둡니다

  if (wsUp) { wsPut(&h, -1); return; }
  memcpy(packet, &h, sizeof(h));
  txSend(sizeof(h));
}

/* ── 채널별 배선 진단 (기동 때 한 번) ───────────────────────────────
 *
 * 왜 필요한가: 정렬과 프리롤이 다 맞아도 **배선이 틀리면 각도는 의미가 없습니다.**
 * doa.py 가 "극성이 뒤집힌 채널" 을 잡아 주지만, 그건 노트북까지 가야 보입니다.
 * 보드에서 바로 보이면 배선을 고치는 동안 왕복이 줄어듭니다.
 *
 * 무엇을 보는가:
 *   · 채널별 RMS — 한 채널만 유독 작으면 그 마이크의 SD/VDD/GND 문제
 *   · 같은 버스 짝(①-② , ③-④)의 영지연 상관
 *       INMP441 은 자기 WS 반주기에만 데이터를 내보내고 나머지엔 손을 뗍니다.
 *       그래서 짝 중 하나가 안 붙어 있거나 L/R 핀이 짝과 같게 묶여 있으면,
 *       빈 슬롯이 옆 마이크의 '유령'처럼 읽혀 상관이 크게 음수로 나옵니다.
 *       15cm 떨어진 두 마이크의 실제 소리는 영지연에서 보통 양의 상관입니다.
 *
 * 주의: 이건 **힌트이지 판정이 아닙니다.**
 */
void reportChannels() {
  const int N = 16;                       // 약 43ms
  const int W = DIAG_MAXLAG;
  double sq[4] = {0, 0, 0, 0};
  double isq[4] = {0, 0, 0, 0};           // 교차상관과 같은 구간의 제곱합
  double xc01[2*DIAG_MAXLAG + 1] = {0};
  double xc23[2*DIAG_MAXLAG + 1] = {0};
  long   cnt = 0, icnt = 0;

  for (int k = 0; k < N; k++) {
    size_t gA = 0, gB = 0;
    i2s_read(I2S_NUM_0, rawA, BUS_BYTES, &gA, 50 / portTICK_PERIOD_MS);
    i2s_read(I2S_NUM_1, rawB, BUS_BYTES, &gB, 50 / portTICK_PERIOD_MS);
    if (gA != BUS_BYTES || gB != BUS_BYTES) continue;

    // 음량은 전체 구간, 정규화용 RMS 는 교차상관과 **같은 안쪽 구간**에서 잡습니다.
    // (구간이 다르면 정규화가 어긋나 상관이 1 을 넘는 값으로 나옵니다)
    for (int i = 0; i < FRAME; i++) {
      // 반전을 **반영합니다** — 안 그러면 INV 로 고쳤는지 여기서 확인할 수 없습니다
      double v0 = (double)applyInv(rawA[i*2+0] >> gainShift, 0);
      double v1 = (double)applyInv(rawA[i*2+1] >> gainShift, 1);
      double v2 = (double)applyInv(rawB[i*2+0] >> gainShift, 2);
      double v3 = (double)applyInv(rawB[i*2+1] >> gainShift, 3);
      sq[0] += v0*v0; sq[1] += v1*v1; sq[2] += v2*v2; sq[3] += v3*v3;
      if (i >= W && i < FRAME - W) {
        isq[0] += v0*v0; isq[1] += v1*v1; isq[2] += v2*v2; isq[3] += v3*v3;
        icnt++;
      }
      cnt++;
    }
    // 짝의 교차상관. 블록 경계를 넘지 않게 안쪽만 씁니다.
    for (int L = -W; L <= W; L++) {
      double s1 = 0, s2 = 0;
      for (int i = W; i < FRAME - W; i++) {
        s1 += (double)applyInv(rawA[i*2+0] >> gainShift, 0)
            * (double)applyInv(rawA[(i+L)*2+1] >> gainShift, 1);
        s2 += (double)applyInv(rawB[i*2+0] >> gainShift, 2)
            * (double)applyInv(rawB[(i+L)*2+1] >> gainShift, 3);
      }
      xc01[L+W] += s1;
      xc23[L+W] += s2;
    }
  }
  if (cnt == 0) { Serial.println("[채널] 읽기 실패 — 정렬 메시지를 보세요"); return; }

  double r[4];
  for (int ch = 0; ch < 4; ch++) r[ch] = sqrt(sq[ch] / (double)cnt);
  Serial.printf("[채널] RMS   GPIO32: ch1 %.0f  ch2 %.0f   |   GPIO33: ch3 %.0f  ch4 %.0f\r\n",
                r[0], r[1], r[2], r[3]);

  // 피크를 찾습니다. 정규화는 대략적입니다(창 길이로 나눔) — 판정이 아니라 눈대중용.
  long  win = (icnt > 0) ? icnt : 1;
  double ir[4];
  for (int ch = 0; ch < 4; ch++) ir[ch] = sqrt(isq[ch] / (double)win);
  // 양의 피크와 음의 피크를 **따로** 찾습니다.
  // 진짜 마이크 두 개라면 참 지연에서 **양의** 피크가 섭니다. 음의 극값은
  // 주변 소음의 주파수 탓에 생기는 것이라 그 자체로는 뜻이 없습니다.
  // 예전엔 |값| 이 큰 쪽만 골라서 음의 극값을 '피크'로 보고했습니다.
  struct { int lag; double val; } pk[2] = { {0, 0}, {0, 0} };     // 양의 피크
  struct { int lag; double val; } ng[2] = { {0, 0}, {0, 0} };     // 음의 극값
  double *xc[2] = { xc01, xc23 };
  double den[2] = { ir[0]*ir[1], ir[2]*ir[3] };
  for (int p = 0; p < 2; p++) {
    for (int L = -W; L <= W; L++) {
      double v = (den[p] > 1.0) ? xc[p][L+W] / ((double)win * den[p]) : 0.0;
      if (v > pk[p].val) { pk[p].val = v; pk[p].lag = L; }
      if (v < ng[p].val) { ng[p].val = v; ng[p].lag = L; }
    }
  }
  double z0 = (den[0] > 1.0) ? xc01[W] / ((double)win * den[0]) : 0.0;
  double z1 = (den[1] > 1.0) ? xc23[W] / ((double)win * den[1]) : 0.0;

  for (int p = 0; p < 2; p++) {
    Serial.printf("[채널] %s  +피크 %+.2f@%+d  -극값 %+.2f@%+d  영지연 %+.2f\r\n",
                  p == 0 ? "GPIO32 ch1-ch2" : "GPIO33 ch3-ch4",
                  pk[p].val, pk[p].lag, ng[p].val, ng[p].lag,
                  p == 0 ? z0 : z1);
  }

  /* 읽는 법 — **영지연 값의 부호로는 아무것도 판단하지 마세요.**
   * 두 마이크가 떨어져 있으면 소리가 한쪽에 먼저 닿고, 영지연 상관은 대략
   * cos(2*pi*f*tau) 로 움직입니다. 반파장이 어레이 간격이 되는 주파수
   * (16.5cm 면 약 1040Hz) 근처 소음이 우세하면 **정상인데도** 영지연이 -1 에
   * 가까워집니다. 그래서 이 값은 주변 소음에 따라 부팅마다 부호가 바뀝니다.
   * (실제로 이 보드에서 -0.41 / +0.91 / -0.49 가 번갈아 나왔습니다. 배선은 그대로였습니다.)
   *
   * 봐야 하는 것은 **피크가 물리적으로 가능한 범위 안에 있고 뚜렷한가** 입니다.
   * 어레이 간격 d 의 최대 지연은 d/c 이고, DIAG_MAXLAG 가 그 범위입니다.
   * 피크가 그 안에서 뚜렷하면 두 마이크가 같은 소리를 제대로 듣고 있는 것입니다.
   * 피크가 거의 없으면(|값| 이 작으면) 둘이 무관한 신호를 보고 있다는 뜻이고,
   * 그때가 배선·L/R·충돌을 의심할 때입니다.
   */
  bool bad = false;
  for (int ch = 0; ch < 4; ch++)
    if (r[ch] < 20.0) {
      Serial.printf("[채널] ch%d 거의 무음 — 그 마이크의 SD/VDD/GND 확인\r\n", ch + 1);
      bad = true;
    }
  /* 판정 — 전에 여기서 틀렸습니다. 기록해 둡니다.
   *
   * 165mm 떨어진 **진짜 마이크 두 개**는 상관 피크가 1.00 이 나올 수 없습니다.
   * 위치가 다르고 소자 잡음이 독립이므로 보통 0.3~0.9 사이에서, **창 안쪽의
   * 어느 lag 에** 뾰족하게 섭니다.
   *
   * 피크가 1.00 에 붙고 곡선이 평평하면(피크가 창 가장자리 ±W) 그건 건강한 게
   * 아니라 **한 신호가 다른 신호의 복사**라는 뜻입니다. 한 슬롯이 비어서 옆
   * 마이크의 유령이 읽히는 경우가 그렇습니다. 예전 판정은 이걸 OK 로 읽었습니다.
   *
   * 그래서 OK 조건을 세 개로 바꿉니다:
   *   · 피크가 창 **안쪽**에 있다 (가장자리면 지연을 가리지 못한 것)
   *   · 피크가 너무 약하지 않다 (|peak| >= 0.15 — 아니면 무관한 신호)
   *   · 피크가 너무 완벽하지 않다 (|peak| <= 0.98 — 복사 의심)
   * 셋 중 하나라도 어긋나면 **판정 불가**로 내놓고 사람이 보게 합니다.
   */
  /* 판정은 하지 않습니다 — 여기서 두 번 틀렸습니다. 기록해 둡니다.
   *
   * 1) 처음엔 '영지연 상관이 음수면 L/R 배선 이상' 으로 봤습니다. 틀렸습니다.
   *    영지연 상관은 대략 cos(2*pi*f*tau) 로 움직여서, 반파장이 어레이 간격이 되는
   *    주파수(165mm 면 약 1040Hz) 근처 소음이 우세하면 정상인데도 음수가 됩니다.
   *    같은 보드에서 -0.41 / +0.91 / -0.49 가 번갈아 나왔고 배선은 그대로였습니다.
   * 2) 다음엔 '창 안쪽에 큰 피크가 있으면 OK' 로 봤습니다. 이것도 틀렸습니다.
   *    노트북 GCC-PHAT 는 같은 시점에 tau12=+30.3 (물리한계 23.1 초과) 를 내고
   *    있었는데 여기서는 OK 를 찍었습니다.
   *
   * 왜 여기서는 못 가리는가: 이 측정은 **백색화를 하지 않은** 생 교차상관이고,
   * 정수 lag 뿐이고, 기동 순간 43ms 의 주변 소음만 봅니다. 그래서 에너지가 큰
   * 주파수에 끌려다닙니다. 노트북은 교차스펙트럼의 크기를 눌러(PHAT) 위상만 쓰므로
   * 훨씬 안정적입니다. 같은 일을 더 나쁘게 하는 지표로 판정까지 하면 해롭습니다.
   *
   * 그래서 이 함수는 **숫자만 내놓습니다.** 읽는 법:
   *   · 어느 채널이 거의 무음인지 (이건 확실한 고장 신호입니다)
   *   · +피크가 창 안쪽(|lag| < 23)에 적당한 크기로 서는가 — 그러면 그럴듯함
   *   · +피크가 1.00 에 붙고 lag 이 가장자리면 한 슬롯이 다른 슬롯의 복사일 수 있음
   * 배선 판정은 노트북의 tau 검사로 하세요. tau 가 23.1샘플을 넘으면 그 채널은
   * 독립된 마이크가 아닙니다.
   */
  for (int p = 0; p < 2; p++) {
    const char *nm = (p == 0) ? "GPIO32 ch1-ch2" : "GPIO33 ch3-ch4";
    // 가장자리 판정을 정확히 ±W 로만 봤더니, W=60 일 때 +59 가 빠져나가
    // 경고가 안 떴습니다(실제로 그렇게 지나쳤습니다). 끝에서 3칸 안쪽까지
    // 가장자리로 봅니다 — 그 근처면 곡선이 평평해서 lag 이 의미 없습니다.
    bool edge = (pk[p].lag <= -(W - 3) || pk[p].lag >= (W - 3));
    if (pk[p].val > 0.95 && edge) {
      Serial.printf("[채널] %s +피크 %.2f@%+d — 창 가장자리라 곡선이 평평합니다.\r\n",
                    nm, pk[p].val, pk[p].lag);
      Serial.println("       lag 은 의미 없습니다. 박수처럼 넓은 대역 소리로 다시 재세요");
      bad = true;
    } else if (edge) {
      Serial.printf("[채널] %s +피크가 창 가장자리(%+d)입니다 — 저역만 있어 판정 불가\r\n",
                    nm, pk[p].lag);
      bad = true;
    } else if (pk[p].val < 0.15) {
      Serial.printf("[채널] %s +피크가 약합니다(%.2f) — 조용해서일 수도, 충돌이어서일 수도\r\n",
                    nm, pk[p].val);
      bad = true;
    }
  }
  if (!bad) Serial.println("[채널] 수치상 눈에 걸리는 건 없습니다 (판정은 아닙니다)");
  Serial.printf("[채널] 물리한계: 한 변 165mm -> %.1f샘플. 노트북 tau 가 이걸 넘으면 배선입니다\r\n",
                0.165 / 343.0 * (double)SR);
}

// Wi-Fi 가 안 붙어도 30초 뒤에는 포기하고 넘어갑니다.
// 예전에는 붙을 때까지 무한히 기다려서, SSID 가 틀리면 아래 정렬 보고를
// 시리얼에서 아예 볼 수 없었습니다. 보고를 보는 게 이 펌웨어의 목적 중 하나입니다.
/* ── 무선 펌웨어 올리기 (OTA) ──────────────────────────────────────────
 * 넣은 이유 두 가지입니다.
 *   ① COM3 를 놓지 않아도 됩니다. 콘솔이 켜져 있으면 USB 업로드가 막히고,
 *      업로드하려고 콘솔을 죽이면 새 펌웨어가 부팅하는 장면을 놓칩니다.
 *      이 작업 중에 PermissionError 13 으로 실제로 두 번 당했습니다.
 *   ② 어레이를 로봇 안에 붙이고 나면 USB 꽂기가 번거로워집니다.
 *
 * 파티션은 손대지 않았습니다. 기본 default.csv 가 이미 app0 / app1 두 칸
 * (각 0x140000 = 1,310,720 바이트) 을 갖고 있어 그대로 씁니다.
 * 파티션을 바꾸면 NVS 가 밀려서 저장해 둔 Wi-Fi 가 날아갑니다.
 *
 * OTA_PASS 는 **비밀이 아닙니다.** 같은 망의 누군가가 실수로 이 노드를 다시
 * 플래시하는 것을 막는 용도라 소스에 적어 둡니다. 모르는 사람이 많은 망
 * (학교망 등) 에 붙일 거면 바꾸세요.
 *
 * USB 길은 그대로 둡니다 — Wi-Fi 가 망가진 이미지를 올리면 OTA 를 스스로
 * 잃어버리는데, 그때 돌아갈 곳이 COM3 입니다.
 */
#define OTA_HOST "kinder-mic"
// ⚠️ 공개 저장소라 실제 값을 적지 않습니다. 플래시 전에 자기 값으로 바꾸세요.
//    비워 두면 같은 망의 누구나 인증 없이 이 노드를 다시 플래시할 수 있습니다.
#define OTA_PASS "changeme"

static bool otaReady = false;

static void otaStart() {
  if (otaReady) return;                   // begin() 을 두 번 부르지 않습니다
  ArduinoOTA.setHostname(OTA_HOST);
  ArduinoOTA.setPassword(OTA_PASS);

  ArduinoOTA.onStart([]() {
    // I2S 를 먼저 멈춥니다. 플래시를 쓰는 동안 DMA 가 계속 돌면 RX 큐가
    // 넘치는데, 넘침 처리는 재정렬을 부릅니다 — 곧 재부팅할 참이라 의미가
    // 없을 뿐 아니라 쓰기 도중에 인터럽트를 더 태우는 셈입니다.
    i2s_stop(I2S_NUM_0);
    i2s_stop(I2S_NUM_1);
    Serial.println("\r\n[OTA] 새 펌웨어를 받습니다 — I2S 를 멈췄습니다");
  });

  ArduinoOTA.onProgress([](unsigned int cur, unsigned int total) {
    static int lastTen = -1;
    int pct = total ? (int)(((uint64_t)cur * 100) / total) : 0;
    if (pct / 10 != lastTen) {            // 10% 마다 한 줄만
      lastTen = pct / 10;
      Serial.printf("[OTA] %d%%  (%u / %u 바이트)\r\n", pct, cur, total);
    }
  });

  ArduinoOTA.onEnd([]() {
    Serial.println("[OTA] 다 받았습니다 — 재부팅합니다");
  });

  ArduinoOTA.onError([](ota_error_t e) {
    // 실패해도 **지금 돌고 있는 펌웨어는 멀쩡합니다.** 쓰다 만 것은 다른 칸이고,
    // otadata 는 다 받고 검증까지 끝나야 바뀝니다.
    const char *why = "알 수 없음";
    switch (e) {
      case OTA_AUTH_ERROR:    why = "비밀번호가 틀렸습니다";                break;
      case OTA_BEGIN_ERROR:   why = "시작 실패 — 이미지가 칸보다 큽니까?";  break;
      case OTA_CONNECT_ERROR: why = "연결하지 못했습니다";                  break;
      case OTA_RECEIVE_ERROR: why = "받는 중에 끊겼습니다";                 break;
      case OTA_END_ERROR:     why = "마무리에서 실패했습니다";              break;
    }
    Serial.printf("[OTA] 실패: %s — 지금 펌웨어는 그대로입니다\r\n", why);

    // **I2S 를 반드시 되살립니다.**
    // 라이브러리 순서가 이렇습니다 (2.0.17 ArduinoOTA.cpp 250~274행):
    //     Update.begin() -> _start_callback() -> client.connect()
    // 즉 onStart 는 TCP 역접속보다 **먼저** 불립니다. 접속이 실패하면 위의
    // onStart 가 멈춰 둔 두 버스가 멈춘 채로 남고, 노드는 ping 에는 답하면서
    // 소리를 하나도 안 보냅니다. 실제로 그렇게 됐습니다 — /data 가
    // node:null, pkt:0 이었습니다. 재부팅 전까지 스스로 못 돌아옵니다.
    alignOK = alignBuses(false);
    Serial.println(alignOK ? "[OTA] I2S 를 다시 정렬했습니다 — 전송을 재개합니다"
                           : "[OTA] ⚠️ I2S 재정렬 실패 — 재부팅하세요");
  });

  ArduinoOTA.begin();
  otaReady = true;
#if USE_SOFTAP
  String ip = WiFi.softAPIP().toString();
#else
  String ip = WiFi.localIP().toString();
#endif
  Serial.printf("[OTA] 준비됐습니다 — %s\r\n", ip.c_str());   // 비번은 찍지 않습니다
}

bool connectWiFi() {
#if USE_SOFTAP
  // ── ESP32 가 직접 AP (벤치 점검용) ──
  // 노트북이 유일한 클라이언트이고 ESP32 가 AP 이자 송신자라,
  // "클라이언트끼리 통신" 을 막는 정책(캠퍼스 격리, iOS 18+ IPv4 차단)에 걸리지 않습니다.
  WiFi.mode(WIFI_AP);
  WiFi.setSleep(false);
  if (!WiFi.softAP(AP_SSID, AP_PASS)) {
    Serial.println("⚠️ SoftAP 시작 실패");
    return false;
  }
  Serial.printf("SoftAP \"%s\"  비번 %s\r\n", AP_SSID, AP_PASS);
  Serial.printf("  ESP32  %s\r\n", WiFi.softAPIP().toString().c_str());
  Serial.printf("  노트북을 이 AP 에 붙이고, 노트북 주소가 %s 인지 ipconfig 로 확인하세요\r\n", cfgServer.c_str());
  return true;
#else
  // ── 공유기·핫스팟에 접속 ──
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.setAutoReconnect(true);          // 끊기면 스택이 알아서 다시 붙습니다
  WiFi.persistent(false);
  wifiWhyBegin();
  wifiKick();                           // 스캔 -> 저장망 중 가장 센 곳
  Serial.print("WiFi 접속");
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < 30000) {
    delay(300);
    Serial.print(".");
  }
  if (WiFi.status() == WL_CONNECTED) {
    Serial.printf("\r\n  ESP32  %s\r\n", WiFi.localIP().toString().c_str());
    Serial.printf("  보낼 곳 %s:%d — 노트북 주소와 같은지 확인하세요\r\n", cfgServer.c_str(), SERVER_PORT);
    Serial.println("  패킷이 안 보이면 노트북에서 ESP32 로 ping 을 먼저 해보세요.");
    Serial.println("  ping 이 안 가면 AP 가 클라이언트끼리를 막는 것입니다 → USE_SOFTAP 1");
    return true;
  }
  Serial.println();
  wifiWhyPrint();
  Serial.println("\n⚠️ Wi-Fi 접속 실패 — 패킷은 안 나가지만 아래 정렬 점검은 그대로 합니다");
  Serial.println("   아이폰 핫스팟이면 「최대 호환성」(2.4GHz)이 켜져 있는지 보세요.");
  Serial.println("   시리얼로 \"WIFI <ssid> <pass>\" 를 보내면 저장되고 바로 다시 붙습니다");
#endif
  return false;
}

void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.printf("\r\n[KinderMicArray] 노드 %d · 4채널 · %dHz\r\n", NODE_ID, SR);
  cfgLoad();                 // NVS 에 저장된 SSID·비번·보낼곳이 있으면 그걸 씁니다
  cfgPrint();
  wsDecide();
  bool wifiOK = connectWiFi();
  udp.begin(LOCAL_PORT);
  if (wifiOK) otaStart();          // Wi-Fi 가 없으면 아래 감시가 붙는 즉시 켭니다

  // 순서가 중요합니다 —
  //   설치(자동으로 start 됨) → 클럭 배선 → 멈추고 → 같은 프레임에서 다시 출발
  // Wi-Fi 를 먼저 붙이는 이유: 정렬이 끝난 뒤 곧바로 loop() 로 들어가야
  // 두 버스가 읽히지 않고 쌓이는 시간이 짧아집니다 (쌓이면 버퍼 유실 위험).
  setupPreroll();          // 실패해도 계속 갑니다 (프리롤 없이 동작)
  setupMaster();
  setupSlave();
  wireSharedClock();
  alignOK = alignBuses(true);  // 링버퍼 인덱스도 여기서 0 으로 맞춰집니다

  // 채널별 진단을 찍고 **다시 정렬합니다.**
  // 읽기·출력을 하는 동안 DMA 큐가 쌓이므로, 그대로 loop() 로 들어가면
  // 넘침이 나서 어차피 재정렬됩니다. 여기서 깨끗하게 맞춰 두는 게 낫습니다.
  if (clapMem(true)) { reportChannels(); clapMem(false); }
  wsBegin();
  alignOK = alignBuses(false);

  Serial.println(alignOK ? "준비 완료 (AUTO · 4채널 정렬됨)"
                         : "준비 완료 (AUTO · ⚠️ 정렬 실패 — 위 메시지 확인)");
  Serial.printf("※ 증폭 GAIN_SHIFT %d (작을수록 큼, %d~%d) — 노드에 \"GAIN 11\" 처럼 보내면 바뀝니다\r\n",
                gainShift, GAIN_MIN, GAIN_MAX);
  Serial.printf("※ 극성반전 마스크 %u (ch1%s ch2%s ch3%s ch4%s) — 이 보드 실측 보정입니다\r\n",
                invMask, (invMask & 1) ? "O" : "-", (invMask & 2) ? "O" : "-",
                (invMask & 4) ? "O" : "-", (invMask & 8) ? "O" : "-");
  Serial.println("   확인: 노드에 DIAG / INV 0 / DIAG — ch1-ch2 양의 피크가 무너지면 반전이 맞습니다");
  if (prerollMs) Serial.printf("※ 프리롤 %dms — 울음 onset 부터 보냅니다\r\n", prerollMs);
  else           Serial.println("※ 프리롤 없음 — onset 을 놓칩니다 (위 [프리롤] 메시지 확인)");
  if (!wifiOK) Serial.println("※ Wi-Fi 가 없어 UDP 전송은 되지 않습니다");
  if (otaReady) Serial.println("※ OTA 로 올릴 수 있습니다 — USB 를 빼도 됩니다 (실패하면 COM3 로 돌아오세요)");
}

/* 명령은 **두 경로**로 받습니다 — UDP(5006) 와 **시리얼**.
 *
 * 시리얼을 넣은 이유: Wi-Fi 가 끊기면 UDP 명령도 못 보냅니다. 그런데 진단
 * (DIAG / CURVE / INV / GAIN / SPACING) 은 네트워크와 아무 상관이 없는데
 * 네트워크가 죽으면 같이 못 쓰게 되는 상황이 실제로 났습니다.
 * 시리얼은 USB 선만 꽂혀 있으면 되니 벤치 작업에는 이게 맞습니다.
 */
void checkCommand() {
  char b[192] = {0};               // WSURL 의 긴 주소까지 들어가게
  bool got = false;

  // 1) 시리얼 한 줄
  static char sbuf[192];          // 학교망 계정 한 줄이 들어가게 (64 로는 모자랍니다)
  static int  slen = 0;
  while (Serial.available() > 0) {
    char ch = (char)Serial.read();
    if (ch == '\r') continue;
    if (ch == '\n') {
      if (slen > 0) { sbuf[slen] = 0; strncpy(b, sbuf, sizeof(b) - 1); got = true; }
      slen = 0;
      if (got) break;
    } else if (slen < (int)sizeof(sbuf) - 1) {
      sbuf[slen++] = ch;
    }
  }

  // 2) WebSocket 으로 온 명령 (허용한 것만 큐에 들어옵니다)
  if (!got && wsCmdQ && xQueueReceive(wsCmdQ, b, 0) == pdTRUE) got = true;

  // 3) UDP 한 줄
  IPAddress from;
  uint16_t  fromPort = 0;
  if (!got) {
    int sz = udp.parsePacket();
    if (sz <= 0) return;
    from = udp.remoteIP();          // read() 전에 받아야 합니다
    fromPort = udp.remotePort();
    if (udp.read(b, sizeof(b) - 1) <= 0) return;
  }

  String c = String(b); c.trim(); c.toUpperCase();
  if (c.length() == 0) return;
  if (c.startsWith("LOG")) {
    if (!fromPort) return;          // 시리얼로 왔으면 이미 화면에 다 나오고 있습니다
    static uint8_t chunk[LOG_CHUNK];
    uint32_t at = strtoul(c.c_str() + 3, NULL, 10);
    size_t   n  = logTee.copy(at, chunk, sizeof(chunk));
    udp.beginPacket(from, fromPort);
    udp.printf("KALOG %08lx %lu %lu %lu\n", (unsigned long)logTee.bootId,
               (unsigned long)at, (unsigned long)logTee.total, (unsigned long)millis());
    udp.write(chunk, n);
    udp.endPacket();
    return;                         // 여기서 찍으면 물을 때마다 로그가 늘어납니다
  }
  if      (c.startsWith("AUTO"))   { mode = M_AUTO;   Serial.println("AUTO"); }
  else if (c.startsWith("STREAM")) { mode = M_STREAM; Serial.println("STREAM"); }
  else if (c.startsWith("OFF"))    { mode = M_OFF;    Serial.println("OFF"); }
  else if (c.startsWith("QUIET"))  { quiet = true;    Serial.println("측정 중단"); }
  else if (c.startsWith("GO"))     { quiet = false;   Serial.println("측정 재개"); }
  else if (c.startsWith("KASRV")) {
    /* 노트북이 2초마다 <서브넷>.255:5006 으로 "KASRV 5005" 를 뿌립니다.
     * **페이로드가 아니라 보낸 쪽 IP** 를 서버 주소로 씁니다 — 출발지 IP 는
     * 위조할 수 없고, 노트북이 자기 IP 를 알 필요도 없고, 공유기가 바뀌어도
     * 그냥 따라옵니다. 사용자가 주소를 손으로 넣지 않아도 됩니다.
     *
     * RAM 과 NVS 를 나눠 씁니다:
     *   · RAM(cfgServer) 은 **즉시** 갱신 — 바로 다음 패킷부터 새 주소로 갑니다
     *   · NVS 는 **60초에 한 번만** — 조별 작업에서 두 노트북이 번갈아 뿌리면
     *     "바뀔 때만 쓰기" 로도 2초마다 플래시에 쓰게 됩니다. 수명을 아끼려고
     *     간격을 둡니다. NVS 는 '노트북이 안 켜졌을 때의 첫 추정값' 용도라
     *     조금 늦게 반영돼도 괜찮습니다.
     */
    static uint32_t srvSaveNext = 0;
    String ip = from.toString();
    if (ip.length() >= 7 && ip != cfgServer) {
      Serial.print("[설정] 서버를 스스로 찾았습니다 → ");
      Serial.print(ip);
      Serial.print("  (이전 ");
      Serial.print(cfgServer);
      Serial.println(")");
      cfgServer = ip;                         // RAM 즉시
      if ((int32_t)(millis() - srvSaveNext) >= 0) {
        srvSaveNext = millis() + 60000;
        cfgSaveServer(ip);                    // NVS 는 가끔
      }
    }
  }
  else if (c.startsWith("TCPTEST")) {
    /* TCPTEST [ip] [port] — 노드에서 노트북으로 TCP 를 열어 봅니다.
     *
     * 넣은 이유: OTA 가 OTA_CONNECT_ERROR 로 죽는데, 그게 노드 탓인지
     * 노트북이 인바운드를 막는 탓인지 가를 방법이 없었습니다. 노트북 쪽에서는
     * 접속이 안 왔다는 것밖에 못 보고, 방화벽 규칙은 관리자 권한이 있어야
     * 읽힙니다. 노드가 직접 찔러 보면 한 번에 갈립니다.
     *
     * 포트를 바꿔 가며 쏘면 "포트별 차단" 인지 "프로그램별 차단" 인지도
     * 구분됩니다 — 같은 포트에 어떤 프로그램을 올려 두느냐만 바꾸면 되니까요.
     *
     * 주의: connect() 는 최대 몇 초 막힙니다. 그동안 DMA 가 쌓여서 RX 큐가
     * 넘치는데, loop() 의 넘침 감시가 알아서 재정렬하니 그냥 두면 됩니다.
     * 인자를 비우면 지금 저장된 보낼곳과 48266 을 씁니다.
     */
    String a = c.substring(7); a.trim();
    String ipStr = cfgServer;
    int    port  = 48266;
    int sp = a.indexOf(' ');
    if (a.length()) {
      if (sp > 0) { ipStr = a.substring(0, sp); port = a.substring(sp + 1).toInt(); }
      else        { ipStr = a; }
    }
    IPAddress ip;
    if (!ip.fromString(ipStr)) {
      Serial.printf("[진단] 주소를 못 읽었습니다: \"%s\" — TCPTEST <ip> <port>\r\n", ipStr.c_str());
    } else if (WiFi.status() != WL_CONNECTED) {
      Serial.println("[진단] Wi-Fi 가 안 붙어 있어 시험할 수 없습니다");
    } else {
      WiFiClient t;
      Serial.printf("[진단] %s:%d 로 TCP 접속을 시도합니다...\r\n", ipStr.c_str(), port);
      uint32_t t0 = millis();
      bool ok = t.connect(ip, (uint16_t)port);
      uint32_t ms = millis() - t0;
      if (ok) {
        // 뭔가 보내 봐야 상대가 실제로 받는지까지 확인됩니다.
        t.print("KinderMicArray TCPTEST\r\n");
        Serial.printf("[진단] ✅ 열렸습니다 (%lums) — 노트북이 이 포트의 인바운드를 받습니다\r\n",
                      (unsigned long)ms);
        t.stop();
      } else {
        Serial.printf("[진단] ❌ 실패했습니다 (%lums) — 노트북까지 TCP 가 닿지 않습니다\r\n",
                      (unsigned long)ms);
      }
    }
  }
  else if (c.startsWith("NETCFG")) {
    cfgPrint();
    Serial.println("       바꾸려면: WIFI <ssid> <pass>  (3개까지 저장) / WIFICLR / SERVER <ip>");
    Serial.println("       학교망:   EAP <ssid> <id> <user> <pw> / EAPM PEAP|TTLS|PAP / EAPCLEAR");
  }
  else if (c.startsWith("EAPCLEAR")) {
    cfgClearEap();
    Serial.println("[설정] 학교망 계정을 지웠습니다 (NVS 에서도 사라집니다)");
  }
  else if (c.startsWith("EAPM")) {
    String raw = String(b); raw.toUpperCase();
    if (raw.indexOf("PAP") >= 0)       eapMethod = EAP_TTLS_PAP;
    else if (raw.indexOf("TTLS") >= 0) eapMethod = EAP_TTLS;
    else if (raw.indexOf("PEAP") >= 0) eapMethod = EAP_PEAP;
    else { Serial.println("[설정] 형식: EAPM PEAP  또는  EAPM TTLS  또는  EAPM PAP"); return; }
    cfgSaveEap();
    Serial.printf("[설정] 학교망 방식 = %s. 다시 붙여 보려면 WIFI 재시도를 기다리거나 보드를 리셋하세요\r\n",
                  eapName());
  }
  else if (c.startsWith("EAP ")) {
    // EAP <ssid> <identity> <username> <password>
    // 비번은 마지막에 통째로 받습니다 — 공백이 들어 있어도 됩니다.
    // identity 와 username 을 따로 받는 이유: eduroam 은 identity 가
    // 학번@hanyang.ac.kr 형식이고 username 은 학번만인 경우가 있습니다.
    String raw = String(b); raw.trim();
    String rest = raw.substring(raw.indexOf(' ') + 1); rest.trim();
    String ss;
    if (rest.length() && (rest[0] == '"' || rest[0] == '\'')) {
      char q = rest[0]; int cl = rest.indexOf(q, 1);
      if (cl > 0) { ss = rest.substring(1, cl); rest = rest.substring(cl + 1); rest.trim(); }
    }
    if (ss.length() == 0) {
      int sp = rest.indexOf(' ');
      if (sp > 0) { ss = rest.substring(0, sp); rest = rest.substring(sp + 1); rest.trim(); }
    }
    int s1 = rest.indexOf(' ');
    int s2 = (s1 > 0) ? rest.indexOf(' ', s1 + 1) : -1;
    if (ss.length() == 0 || s1 <= 0 || s2 <= 0) {
      Serial.println("[설정] 형식: EAP <ssid> <identity> <username> <password>");
      Serial.println("       예) EAP HY-WiFi 2023123456 2023123456 포털비번");
      Serial.println("       SSID 에 공백이 있으면 따옴표로 감싸세요");
      return;
    }
    eapSsid = ss;
    eapId   = rest.substring(0, s1);
    eapUser = rest.substring(s1 + 1, s2);
    eapPass = rest.substring(s2 + 1); eapPass.trim();
    cfgSaveEap();
    Serial.printf("[설정] 학교망 저장 — SSID \"%s\"  id %d자  user %d자  비번 %d자  방식 %s\r\n",
                  eapSsid.c_str(), eapId.length(), eapUser.length(), eapPass.length(),
                  eapName());
    Serial.println("⚠️ 학번과 비밀번호가 NVS 에 평문으로 저장됩니다. 끝나면 EAPCLEAR 로 지우세요");
#if !USE_SOFTAP
    WiFi.disconnect();
    wifiKick();
#endif
  }
  else if (c.startsWith("WIFICLR")) {
    cfgClearWifi();
    Serial.println("[설정] 저장된 망을 모두 지웠습니다 — WIFI <ssid> <pass> 로 다시 넣으세요");
  }
  else if (c.startsWith("WIFI ")) {
    // 원문(b)을 씁니다 — c 는 대문자로 바뀌어 있어서 비번이 망가집니다.
    String raw = String(b); raw.trim();
    int s1 = raw.indexOf(' ');
    String rest = (s1 < 0) ? String("") : raw.substring(s1 + 1);
    rest.trim();
    String ss, pw;
    // 따옴표로 감싼 SSID 를 지원합니다 (공백이 있어도 됩니다).
    // 사용자가 WIFI "My Router" pass 처럼 치는 건 자연스럽습니다 — 시리얼이
    // SSID 를 따옴표로 보여주니까요. 전에는 따옴표를 글자 그대로 저장해서
    // ""My Router"" 라는 없는 네트워크를 찾다가 계속 실패했습니다.
    if (rest.length() > 0 && (rest[0] == '"' || rest[0] == '\'')) {
      char q = rest[0];
      int close = rest.indexOf(q, 1);
      if (close > 0) { ss = rest.substring(1, close); pw = rest.substring(close + 1); }
    }
    if (ss.length() == 0) {                       // 따옴표가 없으면 첫 공백으로 자릅니다
      int sp = rest.indexOf(' ');
      if (sp > 0) { ss = rest.substring(0, sp); pw = rest.substring(sp + 1); }
    }
    ss.trim(); pw.trim();
    // 비번도 따옴표로 감쌌으면 벗깁니다
    if (pw.length() >= 2 && (pw[0] == '"' || pw[0] == '\'') && pw[pw.length()-1] == pw[0])
      pw = pw.substring(1, pw.length() - 1);
    if (ss.length() == 0 || pw.length() == 0) {
      Serial.println("[설정] 형식: WIFI <ssid> <pass>");
      Serial.println("       따옴표는 있어도 없어도 됩니다. SSID 에 공백이 있으면 따옴표로 감싸세요");
    } else {
      cfgAddWifi(ss, pw);
      Serial.print("[설정] 저장했습니다 — SSID \"");
      Serial.print(ss);
      Serial.print("\" 비번 ");
      Serial.print(pw.length());
      Serial.printf("자 — 저장된 망 %d개. 바로 다시 붙습니다 (재부팅해도 남습니다)\r\n", cfgCount);
#if !USE_SOFTAP
      WiFi.disconnect();
      wifiKick();
#endif
    }
  }
  else if (c.startsWith("WSURL ")) {
    String u = String(b).substring(6); u.trim();
    if (!u.startsWith("wss://") || u.length() > 150) {
      Serial.println("[설정] 형식: WSURL wss://주소/경로");
    } else {
      cfgWsUrl = u; cfgSaveStr("wsurl", u);
      Serial.printf("[설정] WSURL 을 %s 로 저장했습니다 — 다음 VIA WS 부터 씁니다\r\n", u.c_str());
    }
  }
  else if (c.startsWith("WSKEY ")) {
    String k = String(b).substring(6); k.trim();
    if (k.length() < 32 || k.length() > 100) {
      Serial.println("[설정] WSKEY 는 32~100자입니다");
    } else {
      cfgWsKey = k; cfgSaveStr("wskey", k);
      Serial.printf("[설정] WSKEY %d자를 저장했습니다\r\n", k.length());   // 값은 찍지 않습니다
    }
  }
  else if (c == "VIA WS" || c == "VIA UDP") {
    cfgSaveStr("via", c.substring(4));
    Serial.printf("[설정] 보내는 길을 %s 로 저장했습니다 — 재부팅합니다\r\n", c.c_str() + 4);
    delay(1500);                      // 무선 로그가 이 줄까지 가져갈 시간
    ESP.restart();
  }
  else if (c.startsWith("SERVER ")) {
    String raw = String(b); raw.trim();
    int s1 = raw.indexOf(' ');
    String ip = raw.substring(s1 + 1); ip.trim();
    if (ip.length() >= 2 && (ip[0] == '"' || ip[0] == '\'') && ip[ip.length()-1] == ip[0])
      ip = ip.substring(1, ip.length() - 1);
    if (ip.length() < 7) {
      Serial.println("[설정] 형식: SERVER <ip>   예) SERVER 192.168.0.10");
    } else {
      cfgSaveServer(ip);
      Serial.print("[설정] 보낼 곳을 ");
      Serial.print(cfgServer);
      Serial.print(":");
      Serial.print(SERVER_PORT);
      Serial.println(" 로 저장했습니다 (재부팅해도 남습니다)");
    }
  }
  else if (c.startsWith("CURVE")) {
    Serial.println("[곡선] 1024샘플 잡는 중…");
    curveDump();
    alignOK = alignBuses(false);
  }
  else if (c.startsWith("SPACING")) {
    // 간격은 자로 재거나, 처프를 정면에 두고 tau 로 역산해서 확정합니다.
    const char *sp = strchr(b, ' ');
    int v = sp ? atoi(sp + 1) : -1;
    if (v < 50 || v > 400) {
      Serial.print("[간격] 지금 ");
      Serial.print(arrayMm);
      Serial.println("mm. \"SPACING 150\" 처럼 50~400 으로 주세요");
    } else {
      arrayMm = v;
      Serial.print("[간격] ");
      Serial.print(arrayMm);
      Serial.print("mm 적용 — 이웃 최대지연 ");
      Serial.print(sideLagMax(), 1);
      Serial.print(" / 대각 ");
      Serial.print(diagLagMax(), 1);
      Serial.println("샘플. doa.py 에도 --spacing 으로 같은 값을 주세요");
    }
  }
  else if (c.startsWith("DIAG")) {
    // 기동 진단을 리셋 없이 다시 돌립니다.
    // 박수 측정은 잔향이 창을 지배해 재현이 안 됐습니다(같은 배선에서 tau34 가
    // +9/+0.94 와 +170/+0.36 사이를 오갔습니다). 반면 이 진단은 네 번의 부팅에서
    // 같은 값을 냈습니다. 그래서 INV 효과는 **이것으로** 판정합니다.
    Serial.println("[진단] 다시 재는 중…");
    if (clapMem(true)) { reportChannels(); clapMem(false); }
    alignOK = alignBuses(false);
  }
  else if (c.startsWith("INV")) {
    // "INV 1" = ch1 만 반전, "INV 0" = 다 끔. bit0=ch1 … bit3=ch4
    const char *sp = strchr(b, ' ');
    if (!sp) {
      Serial.printf("[반전] 지금 마스크 %u (ch1%s ch2%s ch3%s ch4%s)\r\n",
                    invMask,
                    (invMask & 1) ? "O" : "-", (invMask & 2) ? "O" : "-",
                    (invMask & 4) ? "O" : "-", (invMask & 8) ? "O" : "-");
    } else {
      invMask = (uint8_t)(atoi(sp + 1) & 0x0F);
      Serial.printf("[반전] 마스크 %u 적용 (ch1%s ch2%s ch3%s ch4%s)\r\n",
                    invMask,
                    (invMask & 1) ? "O" : "-", (invMask & 2) ? "O" : "-",
                    (invMask & 4) ? "O" : "-", (invMask & 8) ? "O" : "-");
      Serial.println("       CLAP 을 다시 걸어 여섯 쌍이 한계 안으로 들어오는지 보세요");
    }
  }
  else if (c.startsWith("GAIN")) {
    // "GAIN 11" 처럼. 숫자가 없으면 현재 값만 알려줍니다.
    // 값이 작을수록 크게 증폭됩니다 (오른쪽으로 덜 밀기 때문).
    int v = -1;
    const char *sp = strchr(b, ' ');
    if (sp) v = atoi(sp + 1);
    if (v < 0) {
      Serial.printf("[증폭] 지금 GAIN_SHIFT = %d (작을수록 큼, %d~%d)\r\n",
                    gainShift, GAIN_MIN, GAIN_MAX);
    } else if (v < GAIN_MIN || v > GAIN_MAX) {
      Serial.printf("[증폭] %d 은 범위를 벗어납니다 (%d~%d). 그대로 %d 입니다\r\n",
                    v, GAIN_MIN, GAIN_MAX, gainShift);
    } else {
      int old = gainShift;
      gainShift = v;
      Serial.printf("[증폭] GAIN_SHIFT %d -> %d (음량이 %s배)\r\n",
                    old, v, (old > v) ? String(1 << (old - v)).c_str()
                                      : ("1/" + String(1 << (v - old))).c_str());
    }
  }
  else if (c.startsWith("CLAP")) {
    if (!preBuf) { Serial.println("[박수] 링버퍼가 없어 쓸 수 없습니다"); }
    else {
      clapArm = true;
      Serial.println("[박수] 대기 중 — 손뼉을 한 번 치세요. 한 번 재고 스스로 꺼집니다.");
      Serial.println("       알고 있는 방향(예: 정면)에서 치면 기하까지 확인됩니다.");
    }
  }
  else if (c.startsWith("MIC")) {
    micLive = !micLive;
    Serial.println(micLive
      ? "[채널] 실시간 켜짐 — 마이크를 하나씩 손가락으로 톡톡 쳐 보세요.\r\n"
        "       치는 마이크의 번호만 값이 크게 뛰면 그 마이크는 정상입니다.\r\n"
        "       ①을 쳤는데 ②도 같이 뛰거나, ②를 쳤는데 아무것도 안 뛰면 ②의 L/R 문제입니다."
      : "[채널] 실시간 꺼짐");
  }
}

int  gateCount = 0;
bool gateOpen  = false;
uint32_t burstUntil = 0;

void loop() {
  checkCommand();
  // 루프가 블록마다(2.67ms) 도니 이것만으로 충분합니다. 평소엔 UDP 소켓을
  // 한 번 들여다보고 끝이라 비용이 없습니다.
  if (otaReady) ArduinoOTA.handle();
  wsLoop();

  size_t gotA = 0, gotB = 0;
  i2s_read(I2S_NUM_0, rawA, BUS_BYTES, &gotA, portMAX_DELAY);
  i2s_read(I2S_NUM_1, rawB, BUS_BYTES, &gotB, 20 / portTICK_PERIOD_MS);

  // 부분 읽기는 정렬을 **영구히** 깨뜨립니다.
  // i2s_read() 는 버퍼를 끝까지 못 채우면 rw_pos 를 버퍼 중간에 남긴 채 돌아오고
  // (v4.4.7 driver/i2s.c 의 i2s_read), 그 뒤의 모든 읽기가 그만큼 밀립니다.
  // 예전 코드는 n = min(nA, nB) 로 짧은 쪽에 맞춰 계속 진행했는데,
  // 그러면 한 번만 일어나도 τ₁₃ 가 계속 틀어진 채로 남습니다.
  // 그래서 짧게 읽힌 프레임은 버리고 두 버스를 다시 정렬합니다.
  if (gotA != BUS_BYTES || gotB != BUS_BYTES) {
    shortReads++;
    if (warnDue())
      Serial.printf("[정렬] 부분읽기 %lu회 (I2S0 %u, I2S1 %u) - 재정렬했습니다\r\n",
                    shortReads, (unsigned)gotA, (unsigned)gotB);
    alignOK = alignBuses(false);
    return;
  }

  /* ── Wi-Fi 감시·재접속 ──────────────────────────────────────────────
   * 이게 없어서 실제로 당했습니다: connectWiFi() 가 setup() 에서 한 번만 돌아서,
   * Wi-Fi 가 한 번 끊기면 **영원히 끊긴 채로** 남았습니다. 전송 실패가
   * 750개 중 750개로 계속 찍혔는데 보드는 멀쩡히 돌고 있었고, 제가 재플래시해서
   * 리부팅할 때까지 복구되지 않았습니다.
   *
   * setAutoReconnect(true) 를 켜 뒀지만 그것만으로는 부족한 경우가 있어
   * 10초마다 직접 다시 begin() 합니다. begin() 은 블로킹이 아니라 루프 예산에
   * 영향이 없습니다.
   */
#if !USE_SOFTAP
  {
    static bool     wifiWas  = true;
    static uint32_t wifiNext = 0;
    bool up = (WiFi.status() == WL_CONNECTED);
    if (up != wifiWas) {
      wifiWas = up;
      if (up) {
        Serial.printf("[WiFi] 다시 붙었습니다 — %s\r\n", WiFi.localIP().toString().c_str());
        otaStart();   // setup 때 Wi-Fi 가 없었다면 여기서 OTA 가 켜집니다
      }
      else    Serial.println("[WiFi] 끊겼습니다 — 10초마다 다시 시도합니다");
    }
    if (!up && (int32_t)(millis() - wifiNext) >= 0) {
      wifiNext = millis() + 10000;
      wifiWhyPrint();
      WiFi.disconnect();
      wifiKick();
    }
  }
#endif

  // 전송 상태 보고.
  //
  // 두 번 손봤습니다. 처음엔 2초마다 찍었는데 다른 메시지(박수 결과 등)를 화면에서
  // 밀어냈습니다. 그래서 '문제 있으면 즉시' 로 바꿨더니 **더 나빴습니다** —
  // Wi-Fi 가 끊겨 모든 전송이 실패하면 블록마다(초당 375줄) 쏟아져서
  // 시리얼이 포화되고 루프까지 밀립니다. 실제로 그 상황이 났습니다.
  //
  // 그래서 **실패가 있어도 최소 2초 간격**, 평시에는 20초 간격으로 묶어 찍습니다.
  // 실패 횟수 자체는 누적되니 정보는 잃지 않습니다.
  // Wi-Fi 가 안 붙었으면 전송 보고를 **아예 안 찍습니다.**
  // 끊긴 동안은 당연히 전부 실패라 2초마다 같은 줄이 쏟아져서, 정작 봐야 할
  // [WiFi] 줄과 명령 응답을 화면에서 밀어냈습니다. 끊긴 사실은 [WiFi] 줄이
  // 이미 알려주므로 중복입니다. 누적값은 비워서, 다시 붙은 뒤 첫 보고가
  // 끊겨 있던 동안의 실패로 더럽혀지지 않게 합니다.
#if !USE_SOFTAP
  bool netUp = (WiFi.status() == WL_CONNECTED);
#else
  bool netUp = true;
#endif
  if (!netUp) {
    txOk = txFail = txMaxUs = 0; txSumUs = 0;
    txNext = millis() + 20000; txFailNext = millis() + 2000;
  } else {
    bool due = (int32_t)(millis() - txNext) >= 0;
    if (due || (txFail > 0 && (int32_t)(millis() - txFailNext) >= 0)) {
      txNext     = millis() + 20000;
      txFailNext = millis() + 2000;
      txReport();
    }
  }

  // 버퍼 유실 감시 —
  // RX 데이터 큐가 꽉 차면 ISR 이 **가장 오래된 버퍼를 버리고** 넘어갑니다.
  // v4.4.7 driver/i2s.c 의 ISR (주석까지 그대로):
  //     // All buffers are full. This means we have an overflow.
  //     if (xQueueIsQueueFullFromISR(p_i2s->rx->queue)) {
  //         xQueueReceiveFromISR(p_i2s->rx->queue, &dummy, &tmp);   ← 버립니다
  //         ... i2s_event.type = I2S_EVENT_RX_Q_OVF; ...
  //     }
  // 한쪽 버스만 버퍼를 잃으면 두 스트림이 128샘플씩 **영구히** 밀립니다.
  // 읽기 길이는 그대로 1024바이트라 위의 부분 읽기 검사로는 안 잡힙니다.
  // 그래서 이벤트 큐를 직접 보고, 넘쳤으면 다시 정렬합니다.
  if (busOverflowed()) {
    overflows++;
    if (warnDue())
      Serial.printf("[정렬] RX 큐 넘침 %lu회 - 재정렬했습니다\r\n", overflows);
    alignOK = alignBuses(false);
    return;
  }

  const int n = FRAME;

  double sumF = 0, sumB = 0;
  for (int i = 0; i < n; i++) {
    int32_t a0 = applyInv(rawA[i*2+0] >> gainShift, 0);
    int32_t a1 = applyInv(rawA[i*2+1] >> gainShift, 1);
    int32_t b0 = applyInv(rawB[i*2+0] >> gainShift, 2);
    int32_t b1 = applyInv(rawB[i*2+1] >> gainShift, 3);
    if (a0 >  32767) a0 =  32767; if (a0 < -32768) a0 = -32768;
    if (a1 >  32767) a1 =  32767; if (a1 < -32768) a1 = -32768;
    if (b0 >  32767) b0 =  32767; if (b0 < -32768) b0 = -32768;
    if (b1 >  32767) b1 =  32767; if (b1 < -32768) b1 = -32768;
    // 채널 순서는 **GPIO 쌍과 I2S 슬롯으로만** 정의합니다. 앞/뒤는 여기서 모릅니다.
    // 이 순서를 바꾸면 doa.py 의 보정(doa_calib.json 의 x_sign/y_sign)과 이중으로
    // 뒤집혀 원위치가 됩니다. 방향이 틀렸으면 doa.py --orient 로 고치세요.
    ch4[i*4+0] = a0;   // ch1 = 32 쌍 슬롯0 (L/R=GND 쪽)
    ch4[i*4+1] = a1;   // ch2 = 32 쌍 슬롯1 (L/R=3V3 쪽)
    ch4[i*4+2] = b0;   // ch3 = 33 쌍 슬롯0 (L/R=GND 쪽)
    ch4[i*4+3] = b1;   // ch4 = 33 쌍 슬롯1 (L/R=3V3 쪽)
    sumF += (double)a0 * a0;
    float bp = band((float)a0);
    sumB += (double)bp * bp;
  }
  uint16_t rmsFull = (uint16_t)sqrt(sumF / n);
  uint16_t rmsBand = (uint16_t)sqrt(sumB / n);

  // "MIC" 명령으로 켜는 실시간 채널 음량.
  // **GPIO 로 이름을 답니다** — 어느 마이크가 앞/뒤인지는 사람의 기억이 아니라
  // 실제로 쳐 보고 정해야 하는 것이라, 여기서 앞/뒤라는 말을 쓰지 않습니다.
  if (micLive && (int32_t)(millis() - micNext) >= 0) {
    micNext = millis() + 400;
    double q[4] = {0, 0, 0, 0};
    for (int i = 0; i < n; i++)
      for (int ch = 0; ch < 4; ch++) {
        double v = (double)ch4[i*4 + ch];
        q[ch] += v * v;
      }
    // 게이트가 실제로 얼마나 자주 열릴지 눈으로 보려고 대역음량·임계값·상태를 같이 찍습니다.
    // (게이트는 울음 감지기가 아니라 '300~1500Hz 가 GATE_ON 을 GATE_HOLD 프레임 연속
    //  넘는가' 일 뿐입니다. 시끄러운 방에서는 거의 항상 열립니다.)
    Serial.printf("[채널] ch1 %5.0f ch2 %5.0f ch3 %5.0f ch4 %5.0f | "
                  "대역 %5u / 임계 %u  %s%s\r\n",
                  sqrt(q[0]/n), sqrt(q[1]/n), sqrt(q[2]/n), sqrt(q[3]/n),
                  (unsigned)rmsBand, (unsigned)GATE_ON,
                  gateOpen ? "[열림]" : "[닫힘]",
                  quiet ? " [QUIET-측정중단]" : "");
  }

  // ── 이 블록이 '잡힌 시각' ──
  const uint32_t tCapture = captureTimeUs();
  blockIdx++;

  // ── 링버퍼에 기록 ──
  // 이미 읽어서 ch4[] 로 만들어 둔 데이터를 복사만 합니다. i2s_read() 경로와
  // 부분 읽기·넘침 재정렬 로직에는 전혀 끼어들지 않습니다 (정렬을 건드리지 않음).
  //
  // 비용: 1024바이트 memcpy + 8바이트 메타 기록, 루프마다 한 번.
  //   내부 DRAM 끼리의 복사라 50MB/s 로 봐도 약 20µs 입니다.
  //   블록 주기가 2667µs 이므로 루프 예산의 **1% 미만**입니다.
  //   DMA 는 버퍼 8개(약 21ms)의 여유가 있어 이 정도로는 넘치지 않습니다.
  //   (계산값입니다 — 실물에서 재지 못했습니다.)
  if (preBuf) {
    static uint32_t gen = 0;
    preMeta[preHead].gen = ++gen;     // **덮어쓰기 전에** 바꿔야 wsTask 가 알아챕니다
    __sync_synchronize();
    memcpy(preBuf + (size_t)preHead * FRAME * 4, ch4, BLOCK_BYTES);
    preMeta[preHead].t_us    = tCapture;
    preMeta[preHead].rmsBand = rmsBand;
    preMeta[preHead].rmsFull = rmsFull;
    preHead = (preHead + 1) % preSlots;
    if (preFill < preSlots) preFill++;
  }

  // ── 박수 감지 ("CLAP" 으로 무장했을 때만) ──
  // 느린 평균보다 갑자기 커지면 충격음으로 봅니다. 감지한 뒤 2블록을 더 기다려
  // 박수 앞뒤가 창에 다 들어오게 하고, 그 다음에 재고 보고합니다.
  if (preBuf) {
    clapBase = clapBase * 0.97 + (double)rmsFull * 0.03;
    if (clapArm && clapWait < 0 && preFill >= CLAP_BLOCKS + 2
        && rmsFull > 2000 && (double)rmsFull > clapBase * 4.0) {
      clapWait = CLAP_BLOCKS / 2;
      Serial.printf("[박수] 잡았습니다 (음량 %u, 평소 %.0f)\r\n",
                    (unsigned)rmsFull, clapBase);
    } else if (clapWait > 0) {
      clapWait--;
    } else if (clapWait == 0) {
      clapWait = -1; clapArm = false;
      if (!clapMem(true)) return;
      // 링에서 최근 CLAP_BLOCKS 블록을 꺼냅니다 (preHead 는 방금 쓴 블록 다음)
      for (int b = 0; b < CLAP_BLOCKS; b++) {
        int slot = (preHead - CLAP_BLOCKS + b + preSlots) % preSlots;
        memcpy(clapBuf + (size_t)b * FRAME * 4,
               preBuf + (size_t)slot * FRAME * 4, BLOCK_BYTES);
      }
      clapReport();
      clapMem(false);
      // 재는 동안·찍는 동안 DMA 가 쌓였으니 깨끗하게 다시 맞춥니다
      alignOK = alignBuses(false);
      return;
    }
  }

  // ── 게이트 ──
  if (quiet) { gateCount = 0; gateOpen = false; }
  else if (!gateOpen) {
    if (rmsBand > GATE_ON) { if (++gateCount >= GATE_HOLD) { gateOpen = true; burstUntil = millis() + BURST_MS; } }
    else gateCount = 0;
  } else {
    if (millis() > burstUntil) { gateOpen = false; gateCount = 0; }
    else if (rmsBand > GATE_ON) burstUntil = millis() + BURST_MS;   // 계속 울면 연장
  }

  /* ── Wi-Fi 가 없으면 전송을 **아예 시도하지 않습니다** ──────────────
   * 전에는 보낼 곳이 없는데도 매 블록 udp.beginPacket() 을 불렀습니다.
   * 전부 실패하면서 한 번에 약 304us 씩, 20초에 750번이면 228ms 를 버렸고,
   * 최대 1963us 까지 튀어서 블록주기 2666us 를 위협했습니다. 화면도 같은
   * 실패 줄로 뒤덮였고요.
   *
   * 보고만 숨기는 게 아니라 조립·전송을 통째로 건너뜁니다. I2S 읽기와
   * 링버퍼 기록은 **계속합니다** — 정렬과 프리롤 역사를 유지해야 다시 붙는
   * 순간 바로 보낼 수 있습니다. 대신 전송 큐는 비워서, 안 보낸 블록이 쌓여
   * 링을 덮어쓰는 일이 없게 합니다.
   */
  if (!netUp) {
    streaming = false;
    prePending = 0;
    return;
  }

  bool sendPcm = (mode == M_STREAM) || (mode == M_AUTO && gateOpen && !quiet);

  // ── 프리롤이 없을 때: 예전과 똑같이 지금 블록만 보냅니다 ──
  if (!preBuf) {
    if (sendPcm) {
      Header h;
      h.magic[0] = 'K'; h.magic[1] = 'A';
      h.node = NODE_ID; h.type = 2; h.seq = seq++;
      h.t_us = tCapture; h.n = n;
      h.rmsBand = rmsBand; h.rmsFull = rmsFull;
      // bit2 는 새로 추가했습니다. doa.py 는 flags & 1 만 보므로 영향이 없습니다.
      h.flags = (gateOpen ? 1 : 0) | (quiet ? 2 : 0) | (alignOK ? 4 : 0);
      h.gainShift = (uint8_t)gainShift;   // GAIN 명령이 10~16 으로 묶어 둡니다
      memcpy(packet, &h, sizeof(h));
      memcpy(packet + sizeof(h), ch4, BLOCK_BYTES);
      txSend(sizeof(h) + BLOCK_BYTES);
    } else {
      sendRms(tCapture, rmsBand, rmsFull, gateOpen);
    }
    return;
  }

  // ── 보낼 큐 관리 ──
  // 게이트가 열리는 순간, 링에 쌓인 과거 블록까지 보낼 대상에 넣습니다.
  // 이때 preHead 는 '방금 쓴 블록 다음'을 가리키므로, 거기서 depth 칸 뒤로
  // 물러나면 '방금 쓴 블록을 포함한 최근 depth개'가 됩니다.
  if (sendPcm && !streaming) {
    int depth = (preFill < preDepth) ? preFill : preDepth;
    preTail    = (preHead - depth + preSlots) % preSlots;
    prePending = depth;
    streaming  = true;
    Serial.printf("[프리롤] 게이트 열림 — 과거 %d블록(%dms)부터 보냅니다\r\n",
                  depth, (int)((uint32_t)depth * FRAME * 1000 / SR));
  } else if (sendPcm && streaming) {
    prePending++;                       // 방금 쓴 블록도 보낼 대상에 추가
  } else if (streaming && prePending == 0) {
    streaming = false;                  // 다 쏟아냈고 게이트도 닫혔습니다
  }
  // 게이트가 닫혔는데 아직 밀린 게 남았으면, 새 블록은 더하지 않고 남은 것만 비웁니다.

  // ── 보내기 ──
  // 반드시 **오래된 것부터 순서대로** 보냅니다.
  // doa.py 는 받은 순서대로 청크를 이어 붙이고(BurstCollector.feed → chunks.append),
  // t_us 는 쓰지 않습니다. 그래서 순서가 틀리면 파형이 뒤섞입니다.
  //
  // 한 루프에 최대 PREROLL_DRAIN(3)개까지만 보냅니다. doa.py 는 패킷이 하나라도
  // 유실되면 **버스트를 통째로 버리므로**(`if b.lost and not args.keep_lost`),
  // 수십 개를 한꺼번에 쏟는 건 위험합니다. 3개면 평소의 3배(약 1.2MB/s)이고,
  // 프리롤 75블록을 다 비우는 데 약 100ms 걸립니다. 버스트(1500ms)에 비해 짧습니다.
  // 실물에서 유실이 보이면 2로 내리고, 넉넉하면 4~5로 올리세요.
  if (streaming) {
    int sent = 0;
    while (prePending > 0 && sent < PREROLL_DRAIN) {
      sendSlot(preTail, gateOpen);
      preTail = (preTail + 1) % preSlots;
      prePending--;
      sent++;
    }
  } else {
    sendRms(tCapture, rmsBand, rmsFull, gateOpen);
  }
}
