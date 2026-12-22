// Перевірка розпізнавання/відтворення сигналів 433 МГц без плати.
// g++ -std=c++17 -O2 -I firmware/esp/src firmware/esp/test/rf_codec_test.cpp -o rf_test && ./rf_test
#include <cstdio>
#include <cstring>
#include <random>
#include "rf_codec.h"

static bool ok = true;
static void check(const char* name, bool cond) {
  printf("%s %s\n", cond ? "OK  " : "FAIL", name);
  ok = ok && cond;
}

static std::mt19937 rng(1527);
static int jit(int v, int j) { return v + (int)(rng() % (2 * j + 1)) - j; }

/** Подати на декодер передачу (як її бачить приймач): шум, кілька повторень із тремтінням, шум. */
static int feedTx(rfc::Decoder& d, const std::vector<uint16_t>& tx, int reps, int j, rfc::Code& got, bool noise = true) {
  int n = 0;
  rfc::Code c;
  auto feed = [&](bool h, int v) { if (v < 1) v = 1; if (d.feed(h, (uint16_t)v, c)) { got = c; n++; } };
  if (noise) for (int i = 0; i < 40; i++) { feed(true, 5 + rng() % 400); feed(false, 5 + rng() % 600); }
  feed(true, 40); feed(false, 4000);
  for (int r = 0; r < reps; r++)
    for (size_t i = 0; i < tx.size(); i++) feed(i % 2 == 0, jit(tx[i], j));
  if (noise) for (int i = 0; i < 40; i++) { feed(true, 5 + rng() % 400); feed(false, 5 + rng() % 600); }
  feed(true, 30000);
  return n;
}

int main() {
  std::vector<uint16_t> tx;
  rfc::Code got;

  // 1) QX-30x за rtl_433: 25 імпульсів 33/100 мкс, тремтіння ±10 мкс
  rfc::Code qx;
  check("шаблон qx", rfc::preset("qx", qx));
  rfc::newId(qx, 0xABCDE);
  rfc::durations(qx, tx);
  check("qx: 25 імпульсів", tx.size() == 50);
  rfc::Decoder d;
  int n = feedTx(d, tx, 6, 10, got);
  check("qx: розпізнано серед шуму", n >= 1 && rfc::same(got, qx) && got.b == 25 && got.code == qx.code);
  printf("     код %llx, s=%u l=%u p=%u g=%u\n", (unsigned long long)got.code, got.s, got.l, got.p, got.g);

  // 2) EV1527, T≈320 мкс, тремтіння ±60 мкс
  rfc::Code ev;
  rfc::preset("ev1527", ev);
  ev.s = 320; ev.l = 960; ev.p = 1280; ev.g = 9920;
  rfc::newId(ev, 0x12345);
  rfc::durations(ev, tx);
  d.reset();
  n = feedTx(d, tx, 5, 60, got);
  check("ev1527: розпізнано", n >= 1 && got.b == 25 && got.code == ev.code);
  // відтворене з розпізнаного — розпізнається як той самий сигнал
  std::vector<uint16_t> tx2;
  rfc::durations(got, tx2);
  rfc::Code again;
  d.reset();
  check("ev1527: відтворене впізнається", feedTx(d, tx2, 4, 30, again) >= 1 && rfc::same(again, ev));

  // 3) сталий імпульс, біт — у паузі (не ШІМ): зберігається сирим записом
  std::vector<uint16_t> ppm;
  uint32_t bits = 0xA5C3E1;
  for (int i = 0; i < 24; i++) { ppm.push_back(300); ppm.push_back((bits >> (23 - i)) & 1 ? 900 : 300); }
  ppm.push_back(300); ppm.push_back(9000);
  d.reset();
  n = feedTx(d, ppm, 5, 25, got);
  rfc::Code ppmc; ppmc.raw = ppm;
  check("сирий запис: розпізнано", n >= 1 && got.b == 0 && got.raw.size() == ppm.size() && rfc::same(got, ppmc));

  // 4) лише шум — жодного «сигналу»
  d.reset();
  int fake = 0;
  for (int i = 0; i < 200000; i++) {
    rfc::Code c;
    if (d.feed(true, 5 + rng() % 600, c)) fake++;
    if (d.feed(false, 5 + rng() % 2500, c)) fake++;
  }
  check("шум не дає хибних сигналів", fake == 0);

  // 5) одна посилка без повторення — не рахується (захист від шуму)
  d.reset();
  rfc::durations(qx, tx);
  check("одна посилка — замало", feedTx(d, tx, 1, 5, got, false) == 0);

  // 6) новий ID: змінюються лише перші 20 біт
  rfc::Code a = ev, b = ev;
  rfc::newId(b, 0x0F0F0);
  check("новий ID: кнопка й синхроімпульс ті самі", (a.code & 0x1F) == (b.code & 0x1F) && a.code != b.code && (b.code >> 5) == 0x0F0F0);
  check("новий ID: короткий сигнал — не можна", !rfc::newId(ppmc, 1));

  // 7) hex
  char buf[20];
  rfc::toHex(qx.code, qx.b, buf);
  check("hex туди-назад", rfc::fromHex(buf) == qx.code && strlen(buf) == 7);

  // 8) різні коди — різні сигнали
  rfc::Code o = qx; o.code ^= 1 << 3;
  check("інший код — не той самий", !rfc::same(o, qx));

  // 9) кілька посилок → медіана: одна спотворена посилка не зсуває таймінги
  {
    std::vector<rfc::Code> v;
    uint16_t ss[] = {40, 30, 34, 70, 32}, gg[] = {1500, 1480, 9000, 1510, 1490};
    for (int i = 0; i < 5; i++) { rfc::Code c = qx; c.s = ss[i]; c.g = gg[i]; v.push_back(c); }
    rfc::Code m = rfc::merge(v);
    check("медіана: викид у короткому імпульсі й паузі не впливає", m.s == 34 && m.g == 1500 && m.code == qx.code);
    rfc::Code r1 = ppmc, r2 = ppmc, r3 = ppmc;
    r1.raw[0] = 280; r2.raw[0] = 330; r3.raw[0] = 900;
    check("медіана для сирого запису — по кожній тривалості", rfc::merge({r1, r2, r3}).raw[0] == 330);
    check("одна посилка — без змін", rfc::merge({qx}).s == qx.s);
  }

  // 10) як на платі під час навчання: усі розпізнані посилки одного натискання → медіана ближча до правди
  {
    rfc::Code truth;
    rfc::preset("ev1527", truth);
    truth.s = 300; truth.l = 900; truth.p = 1200; truth.g = 9300;
    rfc::newId(truth, 0x3C3C3);
    rfc::durations(truth, tx);
    rfc::Decoder dd;
    std::vector<rfc::Code> got5;
    rfc::Code c;
    for (int r = 0; r < 7; r++)
      for (size_t i = 0; i < tx.size(); i++) {
        int v = jit(tx[i], 80);
        if (r == 3 && i == tx.size() - 1) v = 20000;          // одна дуже довга пауза
        if (dd.feed(i % 2 == 0, (uint16_t)v, c)) got5.push_back(c);
      }
    rfc::Code m = rfc::merge(got5);
    int worstG = 0;
    for (auto& k : got5) worstG = std::max(worstG, abs((int)k.g - (int)truth.g));
    printf("     посилок %zu, s=%u l=%u p=%u g=%u (найгірша пауза ±%d)\n", got5.size(), m.s, m.l, m.p, m.g, worstG);
    check("навчання: зібрано кілька посилок", got5.size() >= 4);
    check("навчання: медіана близька до справжніх таймінгів",
          abs((int)m.s - 300) <= 30 && abs((int)m.l - 900) <= 40 && abs((int)m.p - 1200) <= 40 && abs((int)m.g - 9300) <= 120 && m.code == truth.code);
  }

  printf(ok ? "\nALL OK\n" : "\nFAILED\n");
  return ok ? 0 : 1;
}
