// Голосове «вухо» для хаба IoT: ESP32-S3 або ESP32-C3 SuperMini + мікрофон INMP441 + адресний світлодіод WS2812.
// Піни для кожної плати — у config.h (вибираються самі під час збірки).
// Плата безперервно шле звук на Raspberry Pi (сервіс iot-voice), а Pi розпізнає «Джарвіс, …» і керує пристроями.
// Світлодіод: синій — слухаю, синій пульсує — виконую, зелений — готово, червоний ×3 — не зрозумів,
//             короткий жовтий спалах раз на 3 с — немає зв'язку з Pi, фіолетовий «дихає» — налаштування Wi-Fi.
// Arduino IDE: плата «ESP32S3 Dev Module», USB CDC On Boot: Enabled. Ядро esp32 3.x.
#include <WiFi.h>
#include <WebServer.h>
#include <DNSServer.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include "driver/i2s_std.h"
#include "freertos/stream_buffer.h"
#include <Update.h>
#include "config.h"

extern volatile bool audioPaused;   // нижче, у розділі «звук»
extern bool useAdpcm;               // стиснення звуку (теж у розділі «звук»)
extern int adPred, adIdx;

// версію підставляє збірка на GitHub (fw_version.h); зібрана вручну в Arduino IDE — «dev»
#if __has_include("fw_version.h")
#include "fw_version.h"
#endif
#ifndef FW_VERSION
#define FW_VERSION "dev"
#endif
#define RATE 16000
#define CHUNK 512            // семплів у кадрі (32 мс)

Preferences prefs;
WebServer web(80);
DNSServer dns;
WiFiClient pi;

String devName, devId, wifiSsid, wifiPass, piHost;
int micGain = 2;             // підсилення: зсув 16-2 біт (0..4)
int ledBright = 120;         // 1..255
int ledPin = LED_PIN;        // пін адресного світлодіода — змінюється в налаштуваннях (панель хаба або сторінка плати)
int ledCount = LED_COUNT;    // скільки світлодіодів (кільце, шматок стрічки)
#define MAX_LEDS 64

bool portal = false;

// ------------------------------------------------------------------ світлодіод
enum Led { L_IDLE, L_LISTEN, L_BUSY, L_OK, L_ERR, L_NOHUB, L_PORTAL };
Led led = L_NOHUB;
uint32_t ledSince = 0;
const char *LED_NAMES[] = {"idle", "listen", "busy", "ok", "err", "nohub", "portal"};

// які піни можна віддати під світлодіод (без мікрофона, USB, кнопки BOOT і пінів, від яких залежить старт плати)
bool pinAllowed(int p) {
  if (p == MIC_SCK || p == MIC_WS || p == MIC_SD || p == BTN_PIN) return false;
#if CONFIG_IDF_TARGET_ESP32C3
  return (p >= 0 && p <= 10 && p != 2 && p != 8 && p != 9) || p == 20 || p == 21;
#else
  return (p >= 1 && p <= 18 && p != 3) || p == 21 || (p >= 33 && p <= 44) || p == 47 || p == 48;
#endif
}

static rmt_data_t rmtBuf[24 * MAX_LEDS];
bool rmtOk = false, rmtOk2 = false;

void wsWrite(int pin, uint8_t r, uint8_t g, uint8_t b, int count) {
  int n = 0;
  for (int k = 0; k < count; k++) {
    uint8_t c[3] = {g, r, b};               // WS2812: порядок GRB
    for (int j = 0; j < 3; j++)
      for (int bit = 7; bit >= 0; bit--) {
        bool one = c[j] & (1 << bit);
        rmtBuf[n].level0 = 1; rmtBuf[n].duration0 = one ? 8 : 4;    // 10 МГц: 800/400 нс
        rmtBuf[n].level1 = 0; rmtBuf[n].duration1 = one ? 4 : 8;
        n++;
      }
  }
  rmtWrite(pin, rmtBuf, n, 5);
}

void ledColor(uint8_t r, uint8_t g, uint8_t b) {
  static uint32_t last = 0xFFFFFFFF;
  r = r * ledBright / 255; g = g * ledBright / 255; b = b * ledBright / 255;
  uint32_t v = (r << 16) | (g << 8) | b;
  if (v == last) return;
  last = v;
  if (rmtOk) wsWrite(ledPin, r, g, b, ledCount);
#if LED_PLAIN >= 0
  if (ledPin != LED_PLAIN) digitalWrite(LED_PLAIN, v ? LOW : HIGH);   // звичайний вбудований світлодіод: горить, коли щось показуємо
#endif
#if LED_ONBOARD >= 0
  if (rmtOk2) wsWrite(LED_ONBOARD, r, g, b, 1);
#endif
}

void setLed(Led l) {
  if (l == led && l != L_OK && l != L_ERR) return;
  led = l;
  ledSince = millis();
}

void ledTick() {
  uint32_t t = millis() - ledSince;
  float s;
  switch (led) {
    case L_IDLE: ledColor(0, 0, 0); break;
    case L_LISTEN: ledColor(0, 40, 255); break;
    case L_BUSY:
      s = 0.35f + 0.65f * (0.5f + 0.5f * sinf(t * 0.012f));
      ledColor(0, 40 * s, 255 * s);
      break;
    case L_OK:
      if (t < 700) ledColor(0, 255, 30); else setLed(L_IDLE);
      break;
    case L_ERR:                                  // три блимання червоним
      if (t < 1200) { if ((t / 200) % 2 == 0) ledColor(255, 0, 0); else ledColor(0, 0, 0); }
      else setLed(L_IDLE);
      break;
    case L_NOHUB:
      if (t % 3000 < 80) ledColor(255, 120, 0); else ledColor(0, 0, 0);
      break;
    case L_PORTAL:
      s = 0.5f + 0.5f * sinf(t * 0.003f);
      ledColor(120 * s, 0, 255 * s);
      break;
  }
}

// ------------------------------------------------------------------ налаштування (NVS) і веб-сторінка
void loadPrefs() {
  prefs.begin("voice", true);
  wifiSsid = prefs.getString("ssid", "");
  wifiPass = prefs.getString("pass", "");
  devName = prefs.getString("name", "Голосова " + devId.substring(devId.length() - 4));
  piHost = prefs.getString("pi", "");
  micGain = prefs.getInt("gain", 2);
  ledBright = prefs.getInt("bright", 120);
  ledPin = prefs.getInt("ledpin", LED_PIN);
  if (!pinAllowed(ledPin)) ledPin = LED_PIN;
  ledCount = constrain(prefs.getInt("ledn", LED_COUNT), 1, MAX_LEDS);
  prefs.end();
}

String htmlEsc(const String &s) {
  String o;
  for (char c : s) { if (c == '<') o += "&lt;"; else if (c == '"') o += "&quot;"; else if (c == '&') o += "&amp;"; else o += c; }
  return o;
}

void handleRoot() {
  String nets;
  if (portal) {
    int n = WiFi.scanComplete();
    if (n == WIFI_SCAN_FAILED) WiFi.scanNetworks(true);
    for (int i = 0; i < n && i < 20; i++) nets += "<option value=\"" + htmlEsc(WiFi.SSID(i)) + "\">";
  }
  String h = F("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
               "<title>Голосове вухо</title><style>body{font:16px system-ui;max-width:420px;margin:20px auto;padding:0 12px;background:#111;color:#eee}"
               "input,button{font:inherit;width:100%;box-sizing:border-box;margin:4px 0 12px;padding:9px;border-radius:9px;border:1px solid #444;background:#222;color:#eee}"
               "button{background:#7aa2ff;color:#000;font-weight:600}small{color:#999}</style><h2>Голосове вухо</h2>");
  h += "<p><small>" + devId + " · прошивка " FW_VERSION;
  if (!portal) h += " · Wi-Fi " + WiFi.SSID() + " (" + String(WiFi.RSSI()) + " дБм) · Pi: " + (pi.connected() ? "на зв'язку" : "немає");
  h += "</small></p><form method=post action=/save>";
  h += "Wi-Fi мережа<input name=ssid list=n value=\"" + htmlEsc(wifiSsid) + "\"><datalist id=n>" + nets + "</datalist>";
  h += "Пароль Wi-Fi<input name=pass type=password placeholder=\"" + String(wifiPass.length() ? "не змінювати" : "") + "\">";
  h += "Назва<input name=name value=\"" + htmlEsc(devName) + "\">";
  h += "IP Raspberry Pi <small>(порожньо — знайде сама)</small><input name=pi value=\"" + htmlEsc(piHost) + "\">";
  h += "Чутливість мікрофона 0..4<input name=gain type=number min=0 max=4 value=" + String(micGain) + ">";
  h += "Яскравість світлодіода 1..255<input name=bright type=number min=1 max=255 value=" + String(ledBright) + ">";
  h += "Пін адресного світлодіода (GPIO)<input name=ledpin type=number min=0 max=48 value=" + String(ledPin) + ">";
  h += "Кількість світлодіодів 1..64<input name=ledn type=number min=1 max=64 value=" + String(ledCount) + ">";
  h += "<button>Зберегти й перезапустити</button></form>";
  web.send(200, "text/html; charset=utf-8", h);
}

void handleSave() {
  prefs.begin("voice", false);
  if (web.hasArg("ssid") && web.arg("ssid").length()) prefs.putString("ssid", web.arg("ssid"));
  if (web.hasArg("pass") && web.arg("pass").length()) prefs.putString("pass", web.arg("pass"));
  if (web.hasArg("name") && web.arg("name").length()) prefs.putString("name", web.arg("name"));
  if (web.hasArg("pi")) prefs.putString("pi", web.arg("pi"));
  if (web.hasArg("gain")) prefs.putInt("gain", constrain(web.arg("gain").toInt(), 0, 4));
  if (web.hasArg("bright")) prefs.putInt("bright", constrain(web.arg("bright").toInt(), 1, 255));
  if (web.hasArg("ledpin") && pinAllowed(web.arg("ledpin").toInt())) prefs.putInt("ledpin", web.arg("ledpin").toInt());
  if (web.hasArg("ledn")) prefs.putInt("ledn", constrain(web.arg("ledn").toInt(), 1, MAX_LEDS));
  prefs.end();
  web.send(200, "text/html; charset=utf-8", "<meta charset=utf-8><body style='font:18px system-ui;background:#111;color:#eee'>Збережено, перезапуск…");
  delay(500);
  ESP.restart();
}

void startPortal() {
  portal = true;
  WiFi.mode(WIFI_AP_STA);
  String ap = "IoT-Voice-" + devId.substring(devId.length() - 4);
  WiFi.softAP(ap.c_str(), AP_PASS);
  dns.start(53, "*", WiFi.softAPIP());
  WiFi.scanNetworks(true);
  Serial.printf("Налаштування: підключись до Wi-Fi «%s» (пароль %s) і відкрий http://%s\n",
                ap.c_str(), AP_PASS, WiFi.softAPIP().toString().c_str());
  setLed(L_PORTAL);
}

// ------------------------------------------------------------------ зв'язок з Pi
uint32_t nextTry = 0;
String rxLine;
IPAddress piIp;               // остання адреса Pi — перепідключення без повільного пошуку mDNS
uint16_t piPort = VOICE_PORT;
bool wasConnected = false;
uint32_t drops = 0, lostAt = 0;   // скільки разів рвався зв'язок з Pi після старту, коли востаннє
const char *dropWhy = "";         // "wifi" — пропав Wi-Fi, "pi" — Wi-Fi є, а з'єднання з Pi обірвалось

// Один кадр — одним записом (заголовок разом з даними): удвічі менше пакетів у слабкому Wi-Fi
static uint8_t txBuf[3 + 4 * 1024 * 2];
uint32_t netShort = 0;                       // скільки разів мережа не прийняла кадр повністю
void sendFrame(char kind, const uint8_t *data, uint16_t len) {
  if (len > sizeof(txBuf) - 3) return;
  txBuf[0] = (uint8_t)kind;
  txBuf[1] = (uint8_t)(len & 0xFF);
  txBuf[2] = (uint8_t)(len >> 8);
  if (len) memcpy(txBuf + 3, data, len);
  if (pi.write(txBuf, len + 3) != (size_t)len + 3) netShort++;
}

void sendJson(const String &j) { sendFrame('J', (const uint8_t *)j.c_str(), j.length()); }

bool findPi(IPAddress &ip, uint16_t &port) {
  port = VOICE_PORT;
  if (piHost.length()) {
    if (ip.fromString(piHost)) return true;
    ip = MDNS.queryHost(piHost.c_str(), 1500);
    return ip != IPAddress();
  }
  int n = MDNS.queryService("iotvoice", "tcp");
  if (n <= 0) return false;
  ip = MDNS.address(0);
  port = MDNS.port(0);
  return true;
}

void connectPi() {
  if (pi.connected() || millis() < nextTry || WiFi.status() != WL_CONNECTED) return;
  nextTry = millis() + 3000;
  IPAddress ip;
  uint16_t port;
  // спершу відома адреса (швидко), і лише якщо не вийшло — пошук Pi в мережі
  bool ok = piIp != IPAddress() && !piHost.length() && pi.connect(piIp, piPort, 1500);
  if (!ok) {
    if (!findPi(ip, port)) { Serial.println("Pi не знайдено в мережі (mDNS _iotvoice._tcp)"); return; }
    if (!pi.connect(ip, port, 3000)) { Serial.printf("Pi %s:%u не відповідає\n", ip.toString().c_str(), port); return; }
    piIp = ip;
    piPort = port;
  }
  ip = piIp;
  port = piPort;
  wasConnected = true;
  lostAt = 0;
  useAdpcm = false;                          // стиснення — лише після підтвердження від Pi
  adPred = 0;
  adIdx = 0;
  pi.setNoDelay(true);
  Serial.printf("Підключено до Pi %s:%u\n", ip.toString().c_str(), port);
  sendJson("{\"id\":\"" + devId + "\",\"name\":\"" + devName + "\",\"fw\":\"" FW_VERSION "\",\"board\":\"" BOARD_NAME "\",\"led_pin\":" + String(ledPin) + ",\"led_count\":" + String(ledCount) +
           ",\"bright\":" + String(ledBright) + ",\"gain\":" + String(micGain) + ",\"rssi\":" + String(WiFi.RSSI()) +
           ",\"up\":" + String(millis() / 1000) + ",\"drops\":" + String(drops) + ",\"drop\":\"" + dropWhy + "\"}");
  rxLine = "";
}

// Оновлення по Wi-Fi: Pi надсилає рядок {"ota":<розмір>,"md5":"…"} і одразу за ним саму прошивку тим самим з'єднанням
void otaReceive(const String &line) {
  size_t size = jsonInt(line, "ota", 0);
  String md5 = jsonStr(line, "md5");
  Serial.printf("Оновлення прошивки: %u байт\n", (unsigned)size);
  if (!size || !Update.begin(size, U_FLASH)) {
    sendJson(String("{\"ota_err\":\"") + (size ? Update.errorString() : "розмір 0") + "\"}");
    return;
  }
  if (md5.length() == 32) Update.setMD5(md5.c_str());
  audioPaused = true;                         // звук під час оновлення не потрібен
  static uint8_t buf[4096];
  size_t got = 0;
  int lastPct = -1;
  uint32_t lastData = millis();
  while (got < size && pi.connected() && millis() - lastData < 15000) {
    int n = pi.read(buf, min(sizeof(buf), size - got));
    if (n <= 0) { delay(2); continue; }
    lastData = millis();
    if (Update.write(buf, n) != (size_t)n) break;
    got += n;
    int pct = got * 100 / size;
    ledColor(0, (pct & 1) ? 160 : 90, 255);    // блакитне мерехтіння — йде оновлення
    if (pct / 10 != lastPct / 10) { lastPct = pct; sendJson("{\"ota_pct\":" + String(pct) + "}"); }
  }
  if (got == size && Update.end(true)) {
    sendJson("{\"ota_ok\":1}");
    pi.flush();
    Serial.println("Прошивку оновлено, перезапуск");
    delay(500);
    ESP.restart();
  }
  String err = got < size ? "обірвалось на " + String(got * 100 / size) + "%" : String(Update.errorString());
  Update.abort();
  audioPaused = false;
  Serial.println("Оновлення не вдалося: " + err);
  sendJson("{\"ota_err\":\"" + err + "\"}");
  setLed(L_ERR);
}

// Розбір простого JSON від Pi: ключ може бути з пробілами навколо «:» чи без ("led":"x" і "led": "x")
int jsonPos(const String &line, const char *key) {
  int p = line.indexOf(String("\"") + key + "\"");
  if (p < 0) return -1;
  p += strlen(key) + 2;
  while (p < (int)line.length() && (line[p] == ' ' || line[p] == ':')) p++;
  return p;
}
int jsonInt(const String &line, const char *key, int def) {
  int p = jsonPos(line, key);
  return p < 0 ? def : line.substring(p).toInt();
}
String jsonStr(const String &line, const char *key) {
  int p = jsonPos(line, key);
  if (p < 0 || p >= (int)line.length() || line[p] != '"') return "";
  int e = line.indexOf('"', p + 1);
  return e < 0 ? "" : line.substring(p + 1, e);
}

// Налаштування з панелі хаба: {"cfg":1,"led_pin":7,"led_count":1,"bright":120,"gain":2}
void applyCfg(const String &line) {
  int pin = jsonInt(line, "led_pin", ledPin), n = jsonInt(line, "led_count", ledCount);
  int br = jsonInt(line, "bright", ledBright), gain = jsonInt(line, "gain", micGain);
  if (!pinAllowed(pin)) { sendJson("{\"cfg_err\":\"пін GPIO" + String(pin) + " не можна використати\"}"); return; }
  n = constrain(n, 1, MAX_LEDS);
  bool restart = pin != ledPin || n != ledCount;
  prefs.begin("voice", false);
  prefs.putInt("ledpin", pin);
  prefs.putInt("ledn", n);
  prefs.putInt("bright", constrain(br, 1, 255));
  prefs.putInt("gain", constrain(gain, 0, 4));
  prefs.end();
  ledBright = constrain(br, 1, 255);
  micGain = constrain(gain, 0, 4);
  sendJson(String("{\"cfg_ok\":1,\"restart\":") + (restart ? "1" : "0") + "}");
  if (restart) {                      // інший пін чи кількість — перезапуск, щоб заново налаштувати вивід
    Serial.printf("Світлодіод: GPIO%d, %d шт. — перезапуск\n", pin, n);
    pi.flush();
    delay(300);
    ESP.restart();
  }
  setLed(L_OK);                       // зелений — яскравість уже нова
}

void readPi() {
  while (pi.available()) {
    char c = pi.read();
    if (c != '\n') { if (rxLine.length() < 300) rxLine += c; continue; }
    if (jsonPos(rxLine, "ota") >= 0) { String l = rxLine; rxLine = ""; otaReceive(l); return; }
    if (jsonPos(rxLine, "cfg") >= 0) { String l = rxLine; rxLine = ""; applyCfg(l); continue; }
    String ledMode = jsonStr(rxLine, "led");
    if (ledMode.length())
      for (int i = 0; i <= L_PORTAL; i++)
        if (ledMode == LED_NAMES[i]) setLed((Led)i);
    if (jsonStr(rxLine, "codec") == "adpcm" && !useAdpcm) {
      useAdpcm = true;
      Serial.println("Pi розпаковує ADPCM — шлю звук стиснутим (8 КБ/с)");
    }
    String text = jsonStr(rxLine, "text");
    if (text.length()) Serial.println("Pi: " + text);
    rxLine = "";
  }
}

// ------------------------------------------------------------------ звук
// Мікрофон читає окреме завдання з вищим пріоритетом, ніж loop(), у буфер на 1 с. Так звук не губиться,
// поки плата відправляє дані по Wi-Fi чи віддає сторінку (особливо на одноядерній ESP32-C3).
// DMA — 8×512 семплів (~256 мс), а не 90 мс, як у бібліотеці ESP_I2S.
i2s_chan_handle_t rxChan = nullptr;
StreamBufferHandle_t audioBuf = nullptr;
volatile uint32_t i2sOverflows = 0;      // DMA переповнився — шматок звуку втрачено ще до буфера
volatile uint32_t samplesDropped = 0;    // буфер на 1 с повний — loop() не встигав відправляти
volatile bool audioPaused = false;       // під час оновлення прошивки
uint32_t lossSentMs = 0, lossSentAt = 0;

static bool IRAM_ATTR onRecvOverflow(i2s_chan_handle_t, i2s_event_data_t *, void *) {
  i2sOverflows++;
  return false;
}

bool micBegin() {
  i2s_chan_config_t cc = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_AUTO, I2S_ROLE_MASTER);
  cc.dma_desc_num = 8;
  cc.dma_frame_num = 512;
  if (i2s_new_channel(&cc, NULL, &rxChan) != ESP_OK) return false;
  i2s_std_config_t sc = {
    .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(RATE),
    .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_MONO),
    .gpio_cfg = {
      .mclk = I2S_GPIO_UNUSED,
      .bclk = (gpio_num_t)MIC_SCK,
      .ws = (gpio_num_t)MIC_WS,
      .dout = I2S_GPIO_UNUSED,
      .din = (gpio_num_t)MIC_SD,
      .invert_flags = {false, false, false},
    },
  };
  sc.slot_cfg.slot_mask = I2S_STD_SLOT_LEFT;  // L/R мікрофона на GND — лівий канал
  if (i2s_channel_init_std_mode(rxChan, &sc) != ESP_OK) return false;
  i2s_event_callbacks_t cb = {};
  cb.on_recv_q_ovf = onRecvOverflow;
  i2s_channel_register_event_callback(rxChan, &cb, NULL);
  return i2s_channel_enable(rxChan) == ESP_OK;
}

void audioTask(void *) {
  static int32_t raw[256];
  static int16_t out[256];
  float dc = 0;
  for (;;) {
    size_t got = 0;
    if (i2s_channel_read(rxChan, raw, sizeof(raw), &got, portMAX_DELAY) != ESP_OK) continue;
    int n = got / 4;
    int shift = 16 - micGain;
    for (int i = 0; i < n; i++) {
      float x = (float)(raw[i] >> shift);
      dc += (x - dc) * 0.002f;               // прибрати постійну складову INMP441
      float y = x - dc;
      out[i] = y > 32767 ? 32767 : (y < -32768 ? -32768 : (int16_t)y);
    }
    if (audioPaused) continue;
    size_t put = xStreamBufferSend(audioBuf, out, n * 2, 0);
    if (put < (size_t)n * 2) samplesDropped += (n * 2 - put) / 2;
  }
}

// скільки мілісекунд звуку втрачено від старту (DMA-переповнення ≈ 32 мс кожне)
// IMA ADPCM: 4 біти на семпл — звук у 4 рази менший (8 КБ/с замість 32), для слабкого Wi-Fi.
// Вмикається, лише коли Pi повідомив, що вміє розпаковувати ({"codec":"adpcm"}).
// Кадр 'D': [предиктор int16][індекс кроку][0][коди по 4 біти, молодший — перший]
static const int16_t adStep[89] = {7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60,
  66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658,
  724, 796, 876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428,
  4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623,
  27086, 29794, 32767};
static const int8_t adIndex[16] = {-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8};
bool useAdpcm = false;
int adPred = 0, adIdx = 0;

size_t adpcmEncode(const int16_t *in, size_t n, uint8_t *out) {
  out[0] = adPred & 0xFF;
  out[1] = (adPred >> 8) & 0xFF;
  out[2] = adIdx;
  out[3] = 0;
  uint8_t *o = out + 4;
  for (size_t i = 0; i < n; i++) {
    int step = adStep[adIdx], diff = in[i] - adPred, code = 0;
    if (diff < 0) { code = 8; diff = -diff; }
    int vpd = step >> 3;
    if (diff >= step) { code |= 4; diff -= step; vpd += step; }
    step >>= 1;
    if (diff >= step) { code |= 2; diff -= step; vpd += step; }
    step >>= 1;
    if (diff >= step) { code |= 1; vpd += step; }
    adPred += (code & 8) ? -vpd : vpd;
    if (adPred > 32767) adPred = 32767; else if (adPred < -32768) adPred = -32768;
    adIdx += adIndex[code];
    if (adIdx < 0) adIdx = 0; else if (adIdx > 88) adIdx = 88;
    if (i & 1) o[i >> 1] |= code << 4; else o[i >> 1] = code;
  }
  return 4 + (n + 1) / 2;
}

uint32_t ovfMs() { return i2sOverflows * 32; }         // загубив мікрофонний DMA (завдання не встигло прочитати)
uint32_t dropMs() { return samplesDropped / 16; }      // загубив буфер перед відправкою (Wi-Fi не встигав)
uint32_t lostMs() { return ovfMs() + dropMs(); }
int lastRssi = 0;
uint32_t diagAt = 0;

void audioTick() {
  static uint8_t pcm[4 * CHUNK * 2];
  static uint8_t packed[4 + 4 * CHUNK / 2];
  bool sent = false;
  // відправляємо порціями до 4 кадрів (128 мс) одним записом, але не довше ~60 мс за прохід loop(),
  // щоб лишався час на команди Pi й сторінку плати
  uint32_t t0 = millis();
  while (millis() - t0 < 60) {
    size_t avail = xStreamBufferBytesAvailable(audioBuf) / (CHUNK * 2);
    if (!avail) break;
    size_t n = (avail > 4 ? 4 : avail) * CHUNK * 2;
    xStreamBufferReceive(audioBuf, pcm, n, 0);
    if (pi.connected()) {
      if (useAdpcm) sendFrame('D', packed, adpcmEncode((const int16_t *)pcm, n / 2, packed));
      else sendFrame('A', pcm, n);
    }
    sent = true;
  }
  // раз на 2 с, якщо щось губилося або змінився сигнал Wi-Fi, — повідомити Pi (видно в «Перевірити звук»)
  if (pi.connected() && millis() - lossSentAt > 2000) {
    lossSentAt = millis();
    uint32_t l = lostMs();
    int rssi = WiFi.RSSI();
    if (l != lossSentMs || abs(rssi - lastRssi) >= 3) {
      lossSentMs = l;
      lastRssi = rssi;
      sendJson("{\"loss_ms\":" + String(l) + ",\"ovf_ms\":" + String(ovfMs()) + ",\"drop_ms\":" + String(dropMs()) +
               ",\"net_short\":" + String(netShort) + ",\"rssi\":" + String(rssi) + "}");
    }
  }
  // діагностика в USB раз на 5 с (Serial не блокує, навіть якщо порт ніхто не читає)
  if (millis() - diagAt > 5000) {
    diagAt = millis();
    Serial.printf("звук: втрачено мікрофоном %u мс, через Wi-Fi %u мс, у буфері %u мс; Wi-Fi %d дБм; Pi %s\n",
                  (unsigned)ovfMs(), (unsigned)dropMs(), (unsigned)(xStreamBufferBytesAvailable(audioBuf) / 32),
                  WiFi.RSSI(), pi.connected() ? "на зв'язку" : "немає");
  }
  if (!sent) delay(4);                       // нема звуку — дати час Wi-Fi (не крутити loop() вхолосту)
}

// ------------------------------------------------------------------ кнопка BOOT
uint32_t btnDown = 0;
void buttonTick() {
  bool down = digitalRead(BTN_PIN) == LOW;
  if (down && !btnDown) btnDown = millis();
  if (!down && btnDown) {
    uint32_t held = millis() - btnDown;
    btnDown = 0;
    if (held > 40 && held < 2000 && pi.connected()) {       // коротко — слухати команду без «Джарвіс»
      sendJson("{\"ptt\":1}");
      setLed(L_LISTEN);
    }
  }
  if (down && btnDown && millis() - btnDown > 6000) {      // 6 с — забути Wi-Fi
    Serial.println("Скидаю Wi-Fi…");
    prefs.begin("voice", false);
    prefs.remove("ssid");
    prefs.remove("pass");
    prefs.end();
    for (int i = 0; i < 6; i++) { ledColor(i % 2 ? 0 : 255, 0, i % 2 ? 0 : 255); delay(150); }
    ESP.restart();
  }
}

// ------------------------------------------------------------------
void setup() {
  Serial.begin(115200);
#if ARDUINO_USB_CDC_ON_BOOT && ARDUINO_USB_MODE
  Serial.setTxTimeoutMs(0);                   // USB у ПК, але порт ніхто не читає — не чекати на кожному print
#endif
  delay(300);
  pinMode(BTN_PIN, INPUT_PULLUP);
  uint64_t mac = ESP.getEfuseMac();             // MAC з eFuse (Wi-Fi ще не запущено)
  char id[20];
  snprintf(id, sizeof(id), "%s-%02x%02x%02x", BOARD_NAME + 5, (uint8_t)(mac >> 24), (uint8_t)(mac >> 32), (uint8_t)(mac >> 40));
  devId = id;
  loadPrefs();
  Serial.printf("\nГолосове вухо %s (%s), прошивка %s\n", devId.c_str(), BOARD_NAME, FW_VERSION);
#if LED_PLAIN >= 0
  if (ledPin != LED_PLAIN) { pinMode(LED_PLAIN, OUTPUT); digitalWrite(LED_PLAIN, HIGH); }
#endif

  rmtOk = rmtInit(ledPin, RMT_TX_MODE, RMT_MEM_NUM_BLOCKS_1, 10000000);
  Serial.printf("Світлодіод: GPIO%d, %d шт.%s\n", ledPin, ledCount, rmtOk ? "" : " — помилка RMT");
#if LED_ONBOARD >= 0
  if (ledPin != LED_ONBOARD) rmtOk2 = rmtInit(LED_ONBOARD, RMT_TX_MODE, RMT_MEM_NUM_BLOCKS_1, 10000000);
#endif
  ledColor(0, 0, 0);

  audioBuf = xStreamBufferCreate(RATE * 2 * 2, sizeof(int16_t) * CHUNK);   // 2 с звуку — пережити просідання Wi-Fi
  if (!micBegin()) Serial.println("Помилка I2S: перевір піни мікрофона в config.h");
  else xTaskCreatePinnedToCore(audioTask, "audio", 4096, NULL, 5, NULL, ARDUINO_RUNNING_CORE);

  if (!wifiSsid.length()) {
    startPortal();
  } else {
    WiFi.mode(WIFI_STA);
    WiFi.setHostname(("iot-voice-" + devId.substring(3)).c_str());
    WiFi.begin(wifiSsid.c_str(), wifiPass.c_str());
#ifdef WIFI_TX_LOW
    WiFi.setTxPower(WIFI_POWER_8_5dBm);
#endif
    WiFi.setSleep(false);                      // без енергозбереження — звук іде рівно
    WiFi.setAutoReconnect(true);
    Serial.printf("Wi-Fi «%s»…\n", wifiSsid.c_str());
    uint32_t t0 = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - t0 < 20000) { setLed(L_NOHUB); ledTick(); delay(100); }
    if (WiFi.status() != WL_CONNECTED) {
      Serial.println("Не вдалося підключитися до Wi-Fi — вмикаю точку доступу для налаштування");
      startPortal();                            // і далі пробує підключитися до збереженої мережі
    } else {
      Serial.printf("Wi-Fi: %s, налаштування — http://%s\n", WiFi.localIP().toString().c_str(), WiFi.localIP().toString().c_str());
    }
    MDNS.begin(("iot-voice-" + devId.substring(3)).c_str());
  }
  web.on("/", handleRoot);
  web.on("/save", HTTP_POST, handleSave);
  web.onNotFound(handleRoot);                   // сторінка-портал відкривається сама
  web.begin();
}

uint32_t portalSince = 0;
void loop() {
  web.handleClient();
  if (portal) {
    dns.processNextRequest();
    // збережена мережа з'явилась — вимикаємо точку доступу
    if (wifiSsid.length() && WiFi.status() == WL_CONNECTED && !web.client()) {
      if (!portalSince) portalSince = millis();
      if (millis() - portalSince > 30000) { portal = false; dns.stop(); WiFi.softAPdisconnect(true); WiFi.mode(WIFI_STA); setLed(L_NOHUB); }
    }
  }
  buttonTick();
  if (!portal || WiFi.status() == WL_CONNECTED) {
    connectPi();
    if (pi.connected()) readPi();
    else {
      if (wasConnected) {                       // щойно обірвалось — одразу пробуємо знову
        wasConnected = false;
        drops++;
        dropWhy = WiFi.status() == WL_CONNECTED ? "pi" : "wifi";
        lostAt = millis();
        nextTry = millis() + 300;
        Serial.printf("Зв'язок з Pi обірвався (%s), №%u\n", dropWhy, (unsigned)drops);
      }
      if (!lostAt) lostAt = millis();
      // жовтий — лише якщо зв'язку немає довше 4 с (коротке перепідключення не показуємо)
      if (led != L_PORTAL && led != L_NOHUB && millis() - lostAt > 4000) setLed(L_NOHUB);
    }
  }
  audioTick();                                  // звук з буфера завдання мікрофона — на Pi
  ledTick();
}
