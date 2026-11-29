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
  pi.setNoDelay(true);
  Serial.printf("Підключено до Pi %s:%u\n", ip.toString().c_str(), port);
  sendJson("{\"id\":\"" + devId + "\",\"name\":\"" + devName + "\",\"fw\":\"" FW_VERSION "\",\"board\":\"" BOARD_NAME "\",\"led_pin\":" + String(ledPin) + ",\"led_count\":" + String(ledCount) +
           ",\"bright\":" + String(ledBright) + ",\"gain\":" + String(micGain) + ",\"rssi\":" + String(WiFi.RSSI()) +
           ",\"up\":" + String(millis() / 1000) + ",\"drops\":" + String(drops) + ",\"drop\":\"" + dropWhy + "\"}");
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

int jsonInt(const String &line, const char *key, int def) {
  String k = String("\"") + key + "\":";
  int p = line.indexOf(k);
  return p < 0 ? def : line.substring(p + k.length()).toInt();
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
    if (rxLine.indexOf("\"ota\":") >= 0) { String l = rxLine; rxLine = ""; otaReceive(l); return; }
    if (rxLine.indexOf("\"cfg\":") >= 0) { String l = rxLine; rxLine = ""; applyCfg(l); continue; }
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
  audioTick();                                  // блокує ~32 мс, поки DMA набирає кадр
  ledTick();
}
