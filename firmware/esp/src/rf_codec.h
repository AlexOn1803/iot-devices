#pragma once
// Сигнали пультів і бездротових вимикачів 433 МГц (OOK): розпізнавання з потоку імпульсів
// і відтворення. Без залежностей від Arduino — перевіряється тестом на ПК (firmware/esp/test).
//
// Посилка — це N імпульсів (несуча є) з паузами між ними; остання пауза — довга, між повтореннями.
// Більшість дешевих пультів (EV1527, PT2262, QX-30x…) кодують біт ШИРИНОЮ імпульсу при сталому
// періоді (ШІМ): короткий імпульс — 0, довгий — 1. Такий сигнал зберігаємо компактно: біти + таймінги.
// Усе інше — як сирий запис тривалостей (так само відтворюється й упізнається).

#include <stdint.h>
#include <stdlib.h>
#include <vector>
#include <algorithm>

namespace rfc {

static const int MIN_PULSES = 8;    // коротші посилки — шум
static const int MAX_PULSES = 80;
static const int MAX_RAW = 2 * MAX_PULSES;

struct Code {
  uint8_t b = 0;          // скільки біт (імпульсів) у посилці; 0 — сирий запис у raw
  uint64_t code = 0;      // біти, перший імпульс — старший біт; 1 — довгий імпульс
  uint16_t s = 0, l = 0;  // короткий і довгий імпульс, мкс
  uint16_t p = 0;         // період біта (імпульс + пауза), мкс
  uint16_t g = 0;         // пауза після посилки (між повтореннями), мкс
  std::vector<uint16_t> raw;   // імпульс, пауза, імпульс, …, пауза між повтореннями
};

/** Чи близькі тривалості: ±40 %, але не суворіше за ±40 мкс (короткі імпульси «плавають» сильніше). */
inline bool approx(uint32_t a, uint32_t b) {
  uint32_t d = a > b ? a - b : b - a, m = a > b ? a : b;
  uint32_t tol = m * 40 / 100;
  if (tol < 40) tol = 40;
  return d <= tol;
}

/** Розібрати одну посилку (h, l, h, l, …, остання l — пауза після неї). */
inline bool decodeFrame(const std::vector<uint16_t>& f, Code& c) {
  int n = (int)f.size() / 2;
  if (n < MIN_PULSES || n > MAX_PULSES) return false;
  c = Code();
  uint16_t mn = 0xFFFF, mx = 0;
  for (int i = 0; i < n; i++) { uint16_t h = f[2 * i]; if (h < mn) mn = h; if (h > mx) mx = h; }
  bool pwm = n <= 64 && (uint32_t)mx * 10 >= (uint32_t)mn * 16;   // є і короткі, і довгі імпульси
  if (pwm) {
    uint32_t thr = ((uint32_t)mn + mx) / 2, sS = 0, nS = 0, sL = 0, nL = 0, sP = 0;
    for (int i = 0; i < n; i++) { uint16_t h = f[2 * i]; if (h < thr) { sS += h; nS++; } else { sL += h; nL++; } }
    uint32_t S = sS / nS, L = sL / nL;
    for (int i = 0; i < n && pwm; i++) { uint16_t h = f[2 * i]; if (!approx(h, h < thr ? S : L)) pwm = false; }
    for (int i = 0; i < n - 1; i++) sP += f[2 * i] + f[2 * i + 1];
    uint32_t P = sP / (n - 1);
    for (int i = 0; i < n - 1 && pwm; i++) if (!approx(f[2 * i] + f[2 * i + 1], P)) pwm = false;
    if (pwm && P > L) {
      c.b = n; c.s = S; c.l = L; c.p = P; c.g = f[2 * n - 1];
      for (int i = 0; i < n; i++) c.code = (c.code << 1) | (f[2 * i] >= thr ? 1 : 0);
      return true;
    }
  }
  c.raw.assign(f.begin(), f.begin() + 2 * n);
  return true;
}

/** Той самий сигнал (з допуском на таймінги). */
inline bool same(const Code& a, const Code& b) {
  if (a.b != b.b) return false;
  if (a.b) return a.code == b.code && approx(a.s, b.s) && approx(a.l, b.l) && approx(a.p, b.p);
  if (a.raw.size() != b.raw.size() || a.raw.empty()) return false;
  for (size_t i = 0; i + 1 < a.raw.size(); i++) if (!approx(a.raw[i], b.raw[i])) return false;
  return true;   // останню паузу (між повтореннями) не порівнюємо
}

inline uint16_t median(std::vector<uint16_t> v) {
  if (v.empty()) return 0;
  std::sort(v.begin(), v.end());
  size_t n = v.size();
  return n % 2 ? v[n / 2] : (uint16_t)(((uint32_t)v[n / 2 - 1] + v[n / 2]) / 2);
}

inline uint16_t medianOf(const std::vector<Code>& v, uint16_t Code::*f) {
  std::vector<uint16_t> x;
  for (const Code& k : v) x.push_back(k.*f);
  return median(x);
}

/**
 * Точніший сигнал із кількох однакових посилок: медіана кожної тривалості.
 * Одна «криво» прийнята посилка (перешкода, автопідсилення ще не встановилось) не зсуває результат.
 * Усі посилки мають бути same() з першою.
 */
inline Code merge(const std::vector<Code>& v) {
  if (v.empty()) return Code();
  Code c = v[0];
  if (v.size() < 2) return c;
  if (c.b) {
    c.s = medianOf(v, &Code::s); c.l = medianOf(v, &Code::l);
    c.p = medianOf(v, &Code::p); c.g = medianOf(v, &Code::g);
  } else {
    for (size_t i = 0; i < c.raw.size(); i++) {
      std::vector<uint16_t> x;
      for (const Code& k : v) if (i < k.raw.size()) x.push_back(k.raw[i]);
      c.raw[i] = median(x);
    }
  }
  return c;
}

/** Тривалості для передавача: h, l, h, l, …, остання — пауза між повтореннями. */
inline void durations(const Code& c, std::vector<uint16_t>& out) {
  out.clear();
  if (!c.b) { out = c.raw; if (out.size() % 2) out.pop_back(); return; }
  for (int i = 0; i < c.b; i++) {
    bool one = (c.code >> (c.b - 1 - i)) & 1;
    uint16_t h = one ? c.l : c.s;
    out.push_back(h);
    out.push_back(i == c.b - 1 ? c.g : (c.p > h + 8 ? c.p - h : 8));
  }
}

/**
 * Новий «вимикач» за зразком: перші 20 біт (ID пульта в EV1527 і QX-30x) — випадкові,
 * решта (номер кнопки, синхроімпульс) — як у зразку. Приймач навчається йому як ще одному пульту.
 */
inline bool newId(Code& c, uint32_t rnd) {
  if (c.b < 24 || c.b > 64) return false;
  int shift = c.b - 20;
  uint64_t id = rnd & 0xFFFFF;
  if (id == 0 || id == 0xFFFFF) id = 0x5A5A5;
  uint64_t low = c.code & ((1ULL << shift) - 1);
  c.code = (id << shift) | low;
  return true;
}

/** Шаблони для нового коду, коли зразка ще немає. */
inline bool preset(const char* name, Code& c) {
  c = Code();
  if (!name) return false;
  if (name[0] == 'e') {          // "ev1527": звичайні пульти 433 МГц, T≈350 мкс
    c.b = 25; c.s = 350; c.l = 1050; c.p = 1400; c.g = 10850;
    c.code = (0x5A5A5ULL << 5) | (0x8 << 1);   // ID, кнопка, синхроімпульс (короткий)
    return true;
  }
  if (name[0] == 'q') {          // "qx": QX-302/304/305 за декодером rtl_433 (на справжніх ще не перевірено)
    c.b = 25; c.s = 33; c.l = 100; c.p = 133; c.g = 1500;
    c.code = (0x5A5A5ULL << 5) | (0x1 << 1);
    return true;
  }
  return false;
}

inline void toHex(uint64_t v, int bits, char* out) {
  int digits = (bits + 3) / 4;
  if (digits < 1) digits = 1;
  if (digits > 16) digits = 16;
  for (int i = 0; i < digits; i++) out[i] = "0123456789abcdef"[(v >> (4 * (digits - 1 - i))) & 15];
  out[digits] = 0;
}

inline uint64_t fromHex(const char* s) {
  uint64_t v = 0;
  for (; s && *s; s++) {
    char ch = *s;
    int d = ch >= '0' && ch <= '9' ? ch - '0' : ch >= 'a' && ch <= 'f' ? ch - 'a' + 10 : ch >= 'A' && ch <= 'F' ? ch - 'A' + 10 : -1;
    if (d < 0) break;
    v = (v << 4) | d;
  }
  return v;
}

/**
 * Збирає посилки з потоку «рівень + тривалість» і повідомляє про сигнал, коли дві посилки
 * поспіль однакові (пульти повторюють посилку кілька разів; шум так не вміє).
 */
class Decoder {
 public:
  void reset() { cur.clear(); haveH = false; maxPer = 0; havePrev = false; }

  /** Чергова ділянка: high — несуча була, d — скільки мкс. true — у out розпізнаний сигнал. */
  bool feed(bool high, uint16_t d, Code& out) {
    if (high) {
      if (d >= 30000) { cur.clear(); maxPer = 0; haveH = false; return false; }
      pendH = d; haveH = true;
      return false;
    }
    if (!haveH) return false;
    haveH = false;
    uint32_t per = (uint32_t)pendH + d;
    // одиночний імпульс із довгою паузою до початку посилки (шум, синхроімпульс) — не частина посилки
    if (cur.empty() && (d >= 30000 || (d >= 250 && d > 5u * pendH))) return false;
    bool brk = d >= 30000 || (!cur.empty() && d >= 250 && d > 3 * maxPer);
    cur.push_back(pendH);
    cur.push_back(d);
    if (!brk) {
      if (per > maxPer) maxPer = per;
      if ((int)cur.size() > MAX_RAW) { cur.clear(); maxPer = 0; }
      return false;
    }
    bool got = false;
    Code c;
    if (decodeFrame(cur, c)) {
      if (havePrev && same(c, prev)) { out = c; got = true; }
      prev = c; havePrev = true;
    } else {
      havePrev = false;
    }
    cur.clear(); maxPer = 0;
    return got;
  }

 private:
  std::vector<uint16_t> cur;
  uint16_t pendH = 0;
  bool haveH = false;
  uint32_t maxPer = 0;
  Code prev;
  bool havePrev = false;
};

}  // namespace rfc
