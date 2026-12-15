/*
 * KinderMicNode — 어린이집 보조 temi / 소리 노드
 *
 *   ESP32 DevKitC + INMP441 (I2S)  ──UDP──►  노트북
 *
 *   모드 2가지 (노트북에서 UDP 한 줄로 전환)
 *     LEVEL   (기본) 16ms 마다 음량값만      ≈  1.4 kB/s   ← 평상시·시연
 *     STREAM        16kHz 16bit PCM 원본    ≈ 33   kB/s   ← 개발·튜닝
 *
 *   노트북에서 :  tools/audio_receiver.py
 *
 *   ── 배선 (INMP441 → ESP32) ────────────────────────
 *     VDD  →  3V3        ⚠️ 5V 넣으면 안 됩니다
 *     GND  →  GND
 *     SCK  →  GPIO 14
 *     WS   →  GPIO 15
 *     SD   →  GPIO 32
 *     L/R  →  GND        (마이크 2개 쓸 때는 둘째만 3V3)
 *
 *   마이크 2개를 한 ESP32에 붙이려면 MIC_STEREO 를 1 로.
 *   SCK·WS·SD 를 그대로 공유하고 L/R 만 다르게 하면 됩니다.
 */

#include <WiFi.h>
#include <WiFiUdp.h>
#include <driver/i2s.h>

// ───────── 여기만 고치면 됩니다 ─────────
#define WIFI_SSID    "바꾸세요"
#define WIFI_PASS    "바꾸세요"

#define SERVER_IP    "192.168.0.11"   // 노트북 IP
#define SERVER_PORT  5005             // audio_receiver.py 가 듣는 포트
#define LOCAL_PORT   5006             // 모드 전환 명령을 받을 포트

#define NODE_ID      1                // 노드마다 다르게! 1,2,3,4 … 로봇은 9

#define MIC_STEREO   0                // 마이크 2개면 1
#define GAIN_SHIFT   14               // 소리가 작으면 13, 크면(깨지면) 15~16
// ──────────────────────────────────────

#define PIN_SCK   14
#define PIN_WS    15
#define PIN_SD    32

#define SAMPLE_RATE 16000
#define FRAME       256               // 한 번에 읽는 프레임 수 (16ms)

#define CH (MIC_STEREO ? 2 : 1)

enum Mode { MODE_LEVEL = 0, MODE_STREAM = 1 };
Mode mode = MODE_LEVEL;

WiFiUDP udp;

int32_t  rawBuf[FRAME * 2];
int16_t  pcmBuf[FRAME * 2];

// 패킷 머리 22바이트 (PCM 모드면 뒤에 샘플이 붙습니다)
struct __attribute__((packed)) Header {
  char     magic[2];   // 'K','S'
  uint8_t  node;
  uint8_t  type;       // 0=LEVEL  1=PCM
  uint32_t seq;
  uint32_t t_ms;       // 노드가 켜진 뒤 흐른 시간
  uint16_t n;          // 샘플 수 (프레임 단위, 채널 아님)
  uint16_t rms;        // 전대역
  uint16_t rmsBand;    // 300~1000Hz — 방향 비교는 이걸 쓰세요
  uint16_t peak;
  uint8_t  ch;         // 채널 수
  uint8_t  pad;
};

uint32_t seq = 0;
uint8_t  packet[sizeof(Header) + FRAME * 2 * sizeof(int16_t)];

// 300~1000Hz 대역만 남기는 1차 필터 2개 (16kHz 기준)
// 목소리는 앞뒤로 6~10dB 차이가 나는데, 낮은 대역은 그 차이가 작아서
// "가까운 노드"를 고르기에 전대역 음량보다 낫습니다.
float hpPrevIn = 0, hpPrevOut = 0, lpPrev = 0;
const float HP_A = 0.8946f;   // 300Hz
const float LP_B = 0.2820f;   // 1000Hz

static inline float bandpass(float x) {
  float hp = HP_A * (hpPrevOut + x - hpPrevIn);
  hpPrevIn = x; hpPrevOut = hp;
  lpPrev += LP_B * (hp - lpPrev);
  return lpPrev;
}

void setupI2S() {
  i2s_config_t cfg = {
    .mode                 = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_RX),
    .sample_rate          = SAMPLE_RATE,
    .bits_per_sample      = I2S_BITS_PER_SAMPLE_32BIT,
    .channel_format       = MIC_STEREO ? I2S_CHANNEL_FMT_RIGHT_LEFT
                                       : I2S_CHANNEL_FMT_ONLY_LEFT,
    .communication_format = I2S_COMM_FORMAT_STAND_I2S,
    .intr_alloc_flags     = ESP_INTR_FLAG_LEVEL1,
    .dma_buf_count        = 8,
    .dma_buf_len          = FRAME,
    .use_apll             = false,
    .tx_desc_auto_clear   = false,
    .fixed_mclk           = 0
  };
  i2s_pin_config_t pins = {
    .bck_io_num   = PIN_SCK,
    .ws_io_num    = PIN_WS,
    .data_out_num = I2S_PIN_NO_CHANGE,
    .data_in_num  = PIN_SD
  };
  i2s_driver_install(I2S_NUM_0, &cfg, 0, NULL);
  i2s_set_pin(I2S_NUM_0, &pins);
  i2s_zero_dma_buffer(I2S_NUM_0);
}

void connectWiFi() {
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);              // 끄지 않으면 패킷이 뚝뚝 끊깁니다
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.print("WiFi 접속 중");
  while (WiFi.status() != WL_CONNECTED) { delay(300); Serial.print("."); }
  Serial.printf("\n연결됨  %s\n", WiFi.localIP().toString().c_str());
}

void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.printf("\n[KinderMicNode] 노드 %d, 마이크 %d개\n", NODE_ID, CH);
  connectWiFi();
  udp.begin(LOCAL_PORT);
  setupI2S();
  Serial.println("준비 완료 — 기본 LEVEL 모드");
}

void checkCommand() {
  int sz = udp.parsePacket();
  if (sz <= 0) return;
  char buf[32] = {0};
  int n = udp.read(buf, sizeof(buf) - 1);
  if (n <= 0) return;
  String cmd = String(buf);
  cmd.trim(); cmd.toUpperCase();
  if (cmd.startsWith("STREAM"))      { mode = MODE_STREAM; Serial.println("→ STREAM"); }
  else if (cmd.startsWith("LEVEL"))  { mode = MODE_LEVEL;  Serial.println("→ LEVEL");  }
  else if (cmd.startsWith("PING"))   { Serial.println("ping"); }
}

void loop() {
  checkCommand();

  size_t got = 0;
  esp_err_t err = i2s_read(I2S_NUM_0, rawBuf,
                           FRAME * CH * sizeof(int32_t), &got, portMAX_DELAY);
  if (err != ESP_OK || got == 0) return;

  int total = got / sizeof(int32_t);          // 샘플 개수 (채널 포함)
  int frames = total / CH;

  double sumSq = 0, sumSqBand = 0;
  int16_t peak = 0;

  for (int i = 0; i < total; i++) {
    int32_t v = rawBuf[i] >> GAIN_SHIFT;
    if (v >  32767) v =  32767;
    if (v < -32768) v = -32768;
    pcmBuf[i] = (int16_t)v;

    if (abs((int)v) > peak) peak = abs((int)v);
    sumSq += (double)v * v;

    // 대역 음량은 첫 채널만 (노드 간 비교용이라 하나면 충분)
    if (CH == 1 || (i % CH) == 0) {
      float b = bandpass((float)v);
      sumSqBand += (double)b * b;
    }
  }

  Header h;
  h.magic[0] = 'K'; h.magic[1] = 'S';
  h.node    = NODE_ID;
  h.type    = (mode == MODE_STREAM) ? 1 : 0;
  h.seq     = seq++;
  h.t_ms    = millis();
  h.n       = (mode == MODE_STREAM) ? frames : 0;
  h.rms     = (uint16_t)sqrt(sumSq / total);
  h.rmsBand = (uint16_t)sqrt(sumSqBand / frames);
  h.peak    = (uint16_t)peak;
  h.ch      = CH;
  h.pad     = 0;

  memcpy(packet, &h, sizeof(h));
  size_t len = sizeof(h);
  if (mode == MODE_STREAM) {
    memcpy(packet + len, pcmBuf, total * sizeof(int16_t));
    len += total * sizeof(int16_t);
  }

  udp.beginPacket(SERVER_IP, SERVER_PORT);
  udp.write(packet, len);
  udp.endPacket();
}
