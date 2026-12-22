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

  printf(ok ? "\nALL OK\n" : "\nFAILED\n");
  return ok ? 0 : 1;
}
