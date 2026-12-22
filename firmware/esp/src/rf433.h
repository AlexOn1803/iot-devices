#pragma once
// Радіомодуль CC1101 на 433,92 МГц (OOK, асинхронний режим): передає збережені сигнали
// (бездротові вимикачі, пульти) і вчиться новим — з натискання справжньої кнопки.
// SPI програмний: будь-які піни, однаково на ESP8266 / ESP32 / C3 / S2 / S3.
// Один модуль на плату; список сигналів зберігається на платі (ключ "rf").

#include "platform.h"
#include "rf_codec.h"

namespace rf {

struct Pins { int sck, miso, mosi, cs, gdo0; };

struct Sig {
  String n;
  rfc::Code c;
};

static const size_t MAX_SIGS = 32;
static std::vector<Sig> sigs;

static Pins P = {-1, -1, -1, -1, -1};
static bool present = false;
static uint8_t chipVer = 0;
static String err;
static bool wantListen = false, rxOnNow = false;

// стан для панелі
enum { L_IDLE, L_WAIT, L_GOT, L_SAME, L_FAIL };
static int learnSt = L_IDLE;
static uint32_t learnUntil = 0, learnAt = 0;
static String learnName, msg, heard;
static uint32_t heardCount = 0, seq = 0;   // seq — змінюється з кожною подією (для миттєвої публікації стану)

// ---------------- прийом: переривання пише тривалості в кільцевий буфер
static const uint16_t RING = 512;
static volatile uint16_t ring[RING];
static volatile uint16_t rHead = 0, rTail = 0;
static volatile bool rOverflow = false;
static volatile uint32_t lastEdge = 0;
static volatile int isrPin = -1;
static rfc::Decoder decoder;
static rfc::Code lastCode;
static uint32_t lastCodeAt = 0;

static void IRAM_ATTR onEdge() {
  uint32_t t = micros();
  uint32_t d = t - lastEdge;
  lastEdge = t;
  if (d > 0x7FFF) d = 0x7FFF;
  // щойно закінчилась ділянка з протилежним рівнем: зараз LOW — була несуча (біт 15)
  uint16_t v = (uint16_t)d | (digitalRead(isrPin) ? 0 : 0x8000);
  uint16_t nx = (rHead + 1) % RING;
  if (nx == rTail) { rOverflow = true; return; }
  ring[rHead] = v;
  rHead = nx;
}

// ---------------- CC1101 по SPI (режим 0, старший біт першим)
static uint8_t xfer(uint8_t b) {
  uint8_t r = 0;
  for (int i = 7; i >= 0; i--) {
    digitalWrite(P.mosi, (b >> i) & 1);
    delayMicroseconds(1);
    digitalWrite(P.sck, HIGH);
    delayMicroseconds(1);
    r = (r << 1) | (digitalRead(P.miso) ? 1 : 0);
    digitalWrite(P.sck, LOW);
  }
  return r;
}

static bool csSelect() {
  digitalWrite(P.cs, LOW);
  uint32_t t = micros();
  while (digitalRead(P.miso)) {          // CHIP_RDYn: модуль готовий, коли SO опускається
    if (micros() - t > 3000) { digitalWrite(P.cs, HIGH); return false; }
  }
  return true;
}
static void deselect() { digitalWrite(P.cs, HIGH); }

static void writeReg(uint8_t a, uint8_t v) { if (csSelect()) { xfer(a); xfer(v); deselect(); } }
static uint8_t readReg(uint8_t a) { uint8_t v = 0xFF; if (csSelect()) { xfer(a | 0x80); v = xfer(0); deselect(); } return v; }
static uint8_t readStatus(uint8_t a) { uint8_t v = 0xFF; if (csSelect()) { xfer(a | 0xC0); v = xfer(0); deselect(); } return v; }
static void strobe(uint8_t s) { if (csSelect()) { xfer(s); deselect(); } }

enum : uint8_t { SRES = 0x30, SCAL = 0x33, SRX = 0x34, STX = 0x35, SIDLE = 0x36 };

// 433,92 МГц, OOK, асинхронний послідовний режим, дані на GDO0 (як «AM650» у Flipper Zero, але зі
// швидкістю ~60 кбод: у TX модуль вибирає вхід 8× на біт, і короткі імпульси кінетичних вимикачів
// (≈33 мкс) не мають «розмиватися»).
static const uint8_t REGS[][2] = {
    {0x02, 0x0D},              // IOCFG0: GDO0 — дані (асинхронно)
    {0x03, 0x47},              // FIFOTHR
    {0x08, 0x32},              // PKTCTRL0: асинхронний послідовний, нескінченна довжина
    {0x0B, 0x06},              // FSCTRL1
    {0x0D, 0x10}, {0x0E, 0xB0}, {0x0F, 0x71},   // FREQ = 433,92 МГц (кварц 26 МГц)
    {0x10, 0x1B},              // MDMCFG4: смуга 650 кГц, DRATE_E=11
    {0x11, 0x32},              // MDMCFG3: ≈60 кбод
    {0x12, 0x30},              // MDMCFG2: ASK/OOK, без преамбули й синхрослова
    {0x14, 0x00},              // MDMCFG0
    {0x18, 0x18},              // MCSM0: калібрування при переході з IDLE
    {0x19, 0x18},              // FOCCFG
    {0x1B, 0x07}, {0x1C, 0x00}, {0x1D, 0x91},   // AGCCTRL2/1/0 для OOK
    {0x21, 0xB6}, {0x22, 0x11},                 // FREND1, FREND0 (OOK: PATABLE[0]/[1])
    {0x23, 0xE9}, {0x24, 0x2A}, {0x25, 0x00}, {0x26, 0x1F},   // FSCAL3..0
    {0x2C, 0x81}, {0x2D, 0x35}, {0x2E, 0x09},   // TEST2..0
};

static void rxOff() {
  if (!rxOnNow) return;
  detachInterrupt(digitalPinToInterrupt(P.gdo0));
  strobe(SIDLE);
  rxOnNow = false;
}

static void rxOn() {
  if (!present || rxOnNow) return;
  strobe(SIDLE);
  strobe(SRX);
  pinMode(P.gdo0, INPUT);
  isrPin = P.gdo0;
  rHead = rTail = 0;
  rOverflow = false;
  decoder.reset();
  lastEdge = micros();
  attachInterrupt(digitalPinToInterrupt(P.gdo0), onEdge, CHANGE);
  rxOnNow = true;
}

static void updateRx() {
  if (present && (wantListen || learnSt == L_WAIT)) rxOn();
  else rxOff();
}

static void end() {
  rxOff();
  if (present) strobe(SIDLE);
  present = false;
  P = {-1, -1, -1, -1, -1};
}

/** Підготувати модуль; false — модуль не відповідає (err пояснює). */
static bool begin(const Pins& p) {
  end();
  err = "";
  int list[5] = {p.sck, p.miso, p.mosi, p.cs, p.gdo0};
  for (int i = 0; i < 5; i++) {
    if (!validPin(list[i])) { err = "не задано всі піни"; return false; }
    for (int j = 0; j < i; j++) if (list[i] == list[j]) { err = "той самий пін двічі"; return false; }
  }
  if (digitalPinToInterrupt(p.gdo0) < 0) { err = "GDO0: цей пін не вміє переривання"; return false; }
  P = p;
  pinMode(P.cs, OUTPUT); digitalWrite(P.cs, HIGH);
  pinMode(P.sck, OUTPUT); digitalWrite(P.sck, LOW);
  pinMode(P.mosi, OUTPUT); digitalWrite(P.mosi, LOW);
  pinMode(P.miso, INPUT);
  pinMode(P.gdo0, INPUT);
  // ручне скидання за даташитом
  delayMicroseconds(10);
  digitalWrite(P.cs, LOW); delayMicroseconds(10);
  digitalWrite(P.cs, HIGH); delayMicroseconds(50);
  if (!csSelect()) { err = "модуль не відповідає (SO не опускається): перевір живлення 3,3 В, CSN і MISO"; P = {-1, -1, -1, -1, -1}; return false; }
  xfer(SRES);
  uint32_t t = millis();
  while (digitalRead(P.miso) && millis() - t < 20) {}
  deselect();
  delay(1);
  uint8_t part = readStatus(0x30);
  chipVer = readStatus(0x31);
  if (part != 0x00 || chipVer == 0x00 || chipVer == 0xFF) {
    char b[96];
    snprintf(b, sizeof(b), "не схоже на CC1101 (PARTNUM %02X, VERSION %02X): перевір SCK, MOSI, MISO", part, chipVer);
    err = b; P = {-1, -1, -1, -1, -1};
    return false;
  }
  for (auto& r : REGS) writeReg(r[0], r[1]);
  if (csSelect()) { xfer(0x7E); xfer(0x00); xfer(0xC0); deselect(); }   // PATABLE: 0 — вимк., 0xC0 ≈ +10 дБм
  if (readReg(0x0D) != 0x10 || readReg(0x12) != 0x30) {
    err = "модуль не зберігає налаштування: перевір MOSI і дроти SPI (коротші за 10 см)";
    P = {-1, -1, -1, -1, -1};
    return false;
  }
  strobe(SCAL);
  delay(1);
  strobe(SIDLE);
  present = true;
  updateRx();
  return true;
}

// ---------------- передача

static void bump(const String& m) { msg = m; seq++; }

/** Передати сигнал rep разів. Займає від кількох мс (QX) до ~0,5 с (звичайні пульти). */
static bool transmit(const rfc::Code& c, int rep) {
  if (!present) return false;
  std::vector<uint16_t> d;
  rfc::durations(c, d);
  if (d.size() < 2) return false;
  bool wasRx = rxOnNow;
  rxOff();
  strobe(SIDLE);
  strobe(STX);
  delay(1);
  pinMode(P.gdo0, OUTPUT);
  digitalWrite(P.gdo0, LOW);
  uint32_t frame = 0;
  for (size_t i = 0; i + 1 < d.size(); i++) frame += d[i];
  bool crit = frame < 15000;   // коротку посилку — без переривань (Wi-Fi), щоб імпульси не «попливли»
#if !defined(ESP8266)
  static portMUX_TYPE mux = portMUX_INITIALIZER_UNLOCKED;
#endif
  for (int r = 0; r < rep; r++) {
    if (crit) {
#if defined(ESP8266)
      noInterrupts();
#else
      portENTER_CRITICAL(&mux);
#endif
    }
    uint32_t t = micros();
    for (size_t i = 0; i + 1 < d.size(); i++) {
      digitalWrite(P.gdo0, (i & 1) ? LOW : HIGH);
      t += d[i];
      while ((int32_t)(micros() - t) < 0) {}
    }
    digitalWrite(P.gdo0, LOW);
    if (crit) {
#if defined(ESP8266)
      interrupts();
#else
      portEXIT_CRITICAL(&mux);
#endif
    }
    uint32_t g = d.back();
    if (g > 5000) { delay(g / 1000); delayMicroseconds(g % 1000); } else delayMicroseconds(g);
    yield();
  }
  strobe(SIDLE);
  pinMode(P.gdo0, INPUT);
  if (wasRx) rxOn();
  return true;
}

// ---------------- список сигналів

static String codeText(const rfc::Code& c) {
  if (!c.b) return "сирий запис, " + String(c.raw.size() / 2) + " імп.";
  char b[20];
  rfc::toHex(c.code, c.b, b);
  return String(b);
}

static int match(const rfc::Code& c) {
  for (size_t i = 0; i < sigs.size(); i++) if (rfc::same(sigs[i].c, c)) return i;
  return -1;
}

static String sigsJson() {
  JsonDocument doc;
  JsonArray a = doc.to<JsonArray>();
  for (auto& s : sigs) {
    JsonObject o = a.add<JsonObject>();
    o["n"] = s.n;
    if (s.c.b) {
      char b[20]; rfc::toHex(s.c.code, s.c.b, b);
      o["b"] = s.c.b; o["c"] = b; o["s"] = s.c.s; o["l"] = s.c.l; o["p"] = s.c.p; o["g"] = s.c.g;
    } else {
      JsonArray r = o["r"].to<JsonArray>();
      for (uint16_t v : s.c.raw) r.add(v);
    }
  }
  String out;
  serializeJson(doc, out);
  return out;
}

static void loadSigs(const String& json) {
  sigs.clear();
  JsonDocument doc;
  if (deserializeJson(doc, json)) return;
  for (JsonObjectConst o : doc.as<JsonArrayConst>()) {
    if (sigs.size() >= MAX_SIGS) break;
    Sig s;
    s.n = (const char*)(o["n"] | "");
    if (o["r"].is<JsonArrayConst>()) {
      for (JsonVariantConst v : o["r"].as<JsonArrayConst>()) if (s.c.raw.size() < (size_t)rfc::MAX_RAW) s.c.raw.push_back(v.as<uint16_t>());
      if (s.c.raw.size() < 4) continue;
    } else {
      s.c.b = o["b"] | 0;
      if (s.c.b < 1 || s.c.b > 64) continue;
      s.c.code = rfc::fromHex(o["c"] | "0");
      s.c.s = o["s"] | 0; s.c.l = o["l"] | 0; s.c.p = o["p"] | 0; s.c.g = o["g"] | 0;
      if (!s.c.s || !s.c.l || !s.c.p) continue;
    }
    sigs.push_back(s);
  }
}

static String freeName(const char* base) {
  for (int k = sigs.size() + 1;; k++) {
    String n = String(base) + " " + k;
    bool used = false;
    for (auto& s : sigs) if (s.n == n) used = true;
    if (!used) return n;
  }
}

/** Знайти сигнал за номером або назвою. */
static int find(JsonVariantConst v) {
  if (v.is<int>()) { int k = v.as<int>(); return k >= 0 && k < (int)sigs.size() ? k : -1; }
  if (v.is<const char*>()) {
    String n = v.as<const char*>();
    for (size_t i = 0; i < sigs.size(); i++) if (sigs[i].n == n) return i;
  }
  return -1;
}

static bool sendSig(int k, int rep) {
  if (k < 0 || k >= (int)sigs.size()) { bump("Такого сигналу немає"); return false; }
  if (!present) { bump("Модуль CC1101 не відповідає"); return false; }
  transmit(sigs[k].c, rep);
  bump("Надіслано: " + sigs[k].n);
  return true;
}

static uint32_t randomId() {
#if defined(ESP8266)
  return ESP.random();
#else
  return esp_random();
#endif
}

/** Новий код (як ще один вимикач) за зразком k або шаблоном. true — список змінився. */
static bool gen(JsonVariantConst like, const String& name) {
  if (sigs.size() >= MAX_SIGS) { bump("Уже " + String(MAX_SIGS) + " сигнали — видали непотрібні"); return false; }
  rfc::Code c;
  if (like.is<const char*>() && rfc::preset(like.as<const char*>(), c)) {
  } else {
    int k = find(like);
    if (k < 0) { bump("Нема зразка для нового коду"); return false; }
    c = sigs[k].c;
  }
  if (!rfc::newId(c, randomId())) { bump("З цього сигналу не зробити новий код (не схожий на пульт EV1527)"); return false; }
  Sig s;
  s.n = name.length() ? name : freeName("Вимикач");
  s.c = c;
  sigs.push_back(s);
  bump("Створено: " + s.n + " (" + codeText(c) + "). Тепер переведи реле в режим навчання і надішли його");
  return true;
}

static bool del(int k) {
  if (k < 0 || k >= (int)sigs.size()) return false;
  bump("Видалено: " + sigs[k].n);
  sigs.erase(sigs.begin() + k);
  return true;
}

static bool rename(int k, const String& n) {
  if (k < 0 || k >= (int)sigs.size() || !n.length()) return false;
  sigs[k].n = n;
  seq++;
  return true;
}

// ---------------- навчання й прослуховування

// Навчання: не перша-ліпша посилка, а кілька однакових (до LEARN_MAX), поки пульт їх повторює
// чи поки натискають ще раз; таймінги — медіана, тож одна спотворена посилка не псує запис.
static const size_t LEARN_MAX = 8;
static const uint32_t LEARN_QUIET = 1500;   // стільки мс без нових посилок — запис завершено
static std::vector<rfc::Code> samples;
static uint32_t sampleAt = 0;

static void learnStart(const String& name, uint32_t now) {
  if (!present) { bump("Модуль CC1101 не відповідає"); return; }
  learnSt = L_WAIT;
  learnName = name;
  learnUntil = now + 25000;
  learnAt = now;
  lastCodeAt = 0;
  samples.clear();
  bump("Натисни кнопку на вимикачі чи пульті поруч з антеною");
  rxOff();
  updateRx();
}

static void learnStop() {
  if (learnSt == L_WAIT) { learnSt = L_IDLE; samples.clear(); bump("Скасовано"); }
  updateRx();
}

static void setListen(bool on) { wantListen = on; updateRx(); }

static void collect(const rfc::Code& c, uint32_t now) {
  if (samples.empty()) {
    int m = match(c);
    if (m >= 0) { learnSt = L_SAME; learnAt = now; bump("Цей сигнал уже збережено: " + sigs[m].n); updateRx(); return; }
  } else if (!rfc::same(c, samples[0])) {
    return;                 // інший пульт поруч — не змішуємо
  }
  samples.push_back(c);
  sampleAt = now;
  bump("Чую сигнал, посилок: " + String((unsigned)samples.size()) + " — можна натиснути ще раз");
}

/** Зберегти зібране. true — список сигналів змінився. */
static bool learnFinish(uint32_t now) {
  rfc::Code c = rfc::merge(samples);
  size_t n = samples.size();
  samples.clear();
  learnAt = now;
  lastCode = c; lastCodeAt = now;   // хвіст того самого натискання не рахувати як «почуте»
  if (sigs.size() >= MAX_SIGS) { learnSt = L_FAIL; bump("Уже " + String(MAX_SIGS) + " сигнали — видали непотрібні"); updateRx(); return false; }
  Sig s;
  s.n = learnName.length() ? learnName : freeName("Кнопка");
  s.c = c;
  sigs.push_back(s);
  learnSt = L_GOT;
  String m = "Збережено: " + s.n + " (" + codeText(c) + ", з " + String((unsigned)n) + " посилок)";
  if (n < 3) m += ". Посилок мало — для точнішого запису видали сигнал і прочитай ще раз, натиснувши кнопку 2–3 рази";
  bump(m);
  updateRx();
  return true;
}

/** Прийнятий сигнал. */
static void onCode(const rfc::Code& c, uint32_t now) {
  if (learnSt == L_WAIT) { collect(c, now); return; }
  // пульт повторює посилку багато разів — одне натискання = одна подія
  if (lastCodeAt && now - lastCodeAt < 1500 && rfc::same(c, lastCode)) { lastCodeAt = now; return; }
  lastCode = c;
  lastCodeAt = now;
  int m = match(c);
  heard = m >= 0 ? sigs[m].n : codeText(c);
  heardCount++;
  seq++;
}

/** Викликати з loop(). true — список сигналів змінився. */
static bool service(uint32_t now) {
  bool changed = false;
  if (rOverflow) { rOverflow = false; decoder.reset(); }
  int budget = 400;
  while (rTail != rHead && budget-- > 0) {
    uint16_t v = ring[rTail];
    rTail = (rTail + 1) % RING;
    rfc::Code c;
    if (decoder.feed(v & 0x8000, v & 0x7FFF, c)) onCode(c, now);
  }
  if (learnSt == L_WAIT && !samples.empty() && (samples.size() >= LEARN_MAX || now - sampleAt >= LEARN_QUIET))
    changed |= learnFinish(now);
  if (learnSt == L_WAIT && samples.empty() && (int32_t)(now - learnUntil) >= 0) {
    learnSt = L_FAIL;
    learnAt = now;
    bump("Сигнал не впізнано за 25 с. Піднеси вимикач ближче до антени й натисни кілька разів");
    updateRx();
  }
  if ((learnSt == L_GOT || learnSt == L_SAME || learnSt == L_FAIL) && now - learnAt > 120000) { learnSt = L_IDLE; seq++; }
  return changed;
}

static const char* learnText() {
  switch (learnSt) {
    case L_WAIT: return "wait";
    case L_GOT: return "got";
    case L_SAME: return "same";
    case L_FAIL: return "fail";
    default: return "";
  }
}

/** Стан для панелі хаба. */
static void state(JsonObject o) {
  o["ok"] = present;
  if (present) { char b[6]; snprintf(b, sizeof(b), "%02X", chipVer); o["ver"] = b; }
  if (err.length()) o["err"] = err;
  o["listen"] = wantListen;
  o["learn"] = learnText();
  if (msg.length()) o["msg"] = msg;
  if (heardCount) { o["heard"] = heard; o["hc"] = heardCount; }
  JsonArray a = o["sigs"].to<JsonArray>();
  for (auto& s : sigs) {
    JsonObject x = a.add<JsonObject>();
    x["n"] = s.n;
    x["c"] = codeText(s.c);
    x["b"] = s.c.b;
  }
}

}  // namespace rf
