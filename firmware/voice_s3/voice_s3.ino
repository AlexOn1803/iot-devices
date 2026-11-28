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
#include <ESP_I2S.h>
#include <Update.h>
#include "config.h"

// версію підставляє збірка на GitHub (fw_version.h); зібрана вручну в Arduino IDE — «dev»
#if __has_include("fw_version.h")
#include "fw_version.h"
#endif
#ifndef FW_VERSION
#define FW_VERSION "dev"
#endif
#define RATE 16000
#define CHUNK 512            // семплів у кадрі (32 мс)

I2SClass i2s;
Preferences prefs;
WebServer web(80);
DNSServer dns;
WiFiClient pi;

String devName, devId, wifiSsid, wifiPass, piHost;
int micGain = 2;             // підсилення: зсув 16-2 біт (0..4)
int ledBright = 120;         // 1..255
bool portal = false;

// ------------------------------------------------------------------ світлодіод
enum Led { L_IDLE, L_LISTEN, L_BUSY, L_OK, L_ERR, L_NOHUB, L_PORTAL };
Led led = L_NOHUB;
uint32_t ledSince = 0;
const char *LED_NAMES[] = {"idle", "listen", "busy", "ok", "err", "nohub", "portal"};

static rmt_data_t rmtBuf[24 * LED_COUNT];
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
  if (rmtOk) wsWrite(LED_PIN, r, g, b, LED_COUNT);
#if LED_PLAIN >= 0
  digitalWrite(LED_PLAIN, v ? LOW : HIGH);      // звичайний вбудований світлодіод: горить, коли щось показуємо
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

void sendFrame(char kind, const uint8_t *data, uint16_t len) {
  uint8_t h[3] = {(uint8_t)kind, (uint8_t)(len & 0xFF), (uint8_t)(len >> 8)};
  pi.write(h, 3);
  if (len) pi.write(data, len);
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
  nextTry = millis() + 5000;
  IPAddress ip;
  uint16_t port;
  if (!findPi(ip, port)) { Serial.println("Pi не знайдено в мережі (mDNS _iotvoice._tcp)"); setLed(L_NOHUB); return; }
  if (!pi.connect(ip, port, 3000)) { Serial.printf("Pi %s:%u не відповідає\n", ip.toString().c_str(), port); setLed(L_NOHUB); return; }
  pi.setNoDelay(true);
  Serial.printf("Підключено до Pi %s:%u\n", ip.toString().c_str(), port);
  sendJson("{\"id\":\"" + devId + "\",\"name\":\"" + devName + "\",\"fw\":\"" FW_VERSION "\",\"board\":\"" BOARD_NAME "\",\"rssi\":" + String(WiFi.RSSI()) + "}");
  rxLine = "";
}

// Оновлення по Wi-Fi: Pi надсилає рядок {"ota":<розмір>,"md5":"…"} і одразу за ним саму прошивку тим самим з'єднанням
void otaReceive(const String &line) {
  int p = line.indexOf("\"ota\":");
  size_t size = line.substring(p + 6).toInt();
  int m = line.indexOf("\"md5\":\"");
  String md5 = m >= 0 ? line.substring(m + 7, m + 39) : "";
  Serial.printf("Оновлення прошивки: %u байт\n", (unsigned)size);
  if (!size || !Update.begin(size, U_FLASH)) {
    sendJson(String("{\"ota_err\":\"") + (size ? Update.errorString() : "розмір 0") + "\"}");
    return;
  }
  if (md5.length() == 32) Update.setMD5(md5.c_str());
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
  Serial.println("Оновлення не вдалося: " + err);
  sendJson("{\"ota_err\":\"" + err + "\"}");
  setLed(L_ERR);
}

void readPi() {
  while (pi.available()) {
    char c = pi.read();
    if (c != '\n') { if (rxLine.length() < 300) rxLine += c; continue; }
    if (rxLine.indexOf("\"ota\":") >= 0) { String l = rxLine; rxLine = ""; otaReceive(l); return; }
    int p = rxLine.indexOf("\"led\":\"");
    if (p >= 0) {
      String m = rxLine.substring(p + 7, rxLine.indexOf('"', p + 7));
      for (int i = 0; i <= L_PORTAL; i++)
        if (m == LED_NAMES[i]) setLed((Led)i);
    }
    int t = rxLine.indexOf("\"text\":\"");
    if (t >= 0) Serial.println("Pi: " + rxLine.substring(t + 8, rxLine.lastIndexOf('"')));
    rxLine = "";
  }
}

// ------------------------------------------------------------------ звук
int32_t raw[CHUNK];
int16_t pcm[CHUNK];
float dc = 0;

void audioTick() {
  size_t got = i2s.readBytes((char *)raw, sizeof(raw));
  int n = got / 4;
  if (n <= 0) return;
  int shift = 16 - micGain;
  for (int i = 0; i < n; i++) {
    float x = (float)(raw[i] >> shift);
    dc += (x - dc) * 0.002f;                 // прибрати постійну складову INMP441
    float y = x - dc;
    pcm[i] = y > 32767 ? 32767 : (y < -32768 ? -32768 : (int16_t)y);
  }
  if (pi.connected()) sendFrame('A', (uint8_t *)pcm, n * 2);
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
  delay(300);
  pinMode(BTN_PIN, INPUT_PULLUP);
  uint64_t mac = ESP.getEfuseMac();             // MAC з eFuse (Wi-Fi ще не запущено)
  char id[20];
  snprintf(id, sizeof(id), "s3-%02x%02x%02x", (uint8_t)(mac >> 24), (uint8_t)(mac >> 32), (uint8_t)(mac >> 40));
  devId = id;
  loadPrefs();
  Serial.printf("\nГолосове вухо %s (%s), прошивка %s\n", devId.c_str(), BOARD_NAME, FW_VERSION);
#if LED_PLAIN >= 0
  pinMode(LED_PLAIN, OUTPUT);
  digitalWrite(LED_PLAIN, HIGH);
#endif

  rmtOk = rmtInit(LED_PIN, RMT_TX_MODE, RMT_MEM_NUM_BLOCKS_1, 10000000);
#if LED_ONBOARD >= 0
  rmtOk2 = rmtInit(LED_ONBOARD, RMT_TX_MODE, RMT_MEM_NUM_BLOCKS_1, 10000000);
#endif
  ledColor(0, 0, 0);

  i2s.setPins(MIC_SCK, MIC_WS, -1, MIC_SD);
  if (!i2s.begin(I2S_MODE_STD, RATE, I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_MONO, I2S_STD_SLOT_LEFT))
    Serial.println("Помилка I2S: перевір піни мікрофона в config.h");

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
    else if (led != L_PORTAL && led != L_NOHUB && millis() - ledSince > 1500) setLed(L_NOHUB);
  }
  audioTick();                                  // блокує ~32 мс, поки DMA набирає кадр
  ledTick();
}
