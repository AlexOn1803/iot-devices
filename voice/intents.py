"""Розбір голосової команди українською: «джарвіс увімкни світло і бойлер» → дії над пристроями хаба.

Без зовнішніх залежностей (лише stdlib), щоб тестувалось будь-де.
"""
import re
from difflib import SequenceMatcher

WAKE = ("джарвіс",)

# основи слів-дій (перевіряються як початок слова; Vosk іноді чує «увімкнув» замість «увімкни»)
ON_STEMS = ("увімк", "ввімк", "вімкн", "вмик", "включ", "запал", "засвіт")
OFF_STEMS = ("вимк", "вимик", "виключ", "відключ", "погас", "загас")
TOGGLE_STEMS = ("перемк", "перемик")

# слова, які не мають значення для пошуку пристрою
FILLER = {"будь", "ласка", "гей", "хей", "геть", "ей", "і", "й", "та", "а", "в", "у", "на", "мені", "нам", "будьласка",
          "зараз", "швидко", "там", "оце", "це", "ну", "так"}

OUT_TYPES = ("relay", "pwm", "ws2812", "tuya")


def alias_target(a):
    """Ціль зі «своєї назви» панелі; sig — радіосигнал 433 МГц на платі (кнопка, не стан)."""
    t = {"key": a["key"], "comp": int(a.get("comp", -1)), "name": a.get("say")}
    if a.get("sig"):
        t["sig"] = a["sig"]
    return t


def norm(text: str) -> str:
    t = (text or "").lower().replace("ё", "е").replace("’", "").replace("'", "").replace("ʼ", "").replace("`", "")
    return re.sub(r"[^\w]+", " ", t).strip()


def words(text: str):
    return [w for w in norm(text).split() if w]


SPEAKABLE = re.compile(r"[а-щьюяєіїґ]+")


def name_words(text: str):
    """Слова назви, які можна сказати голосом: лише українські (латиницю й цифри — «WS2812», «ESP32-C3» — розпізнавач не пише)."""
    return [w for w in words(text) if w not in FILLER and SPEAKABLE.fullmatch(w)]


def wmatch(a: str, b: str) -> bool:
    """Чи те саме слово з точністю до відмінка/дрібної помилки розпізнавання (a — з назви, b — почуте)."""
    if a == b:
        return True
    if min(len(a), len(b)) >= 4:
        p = 0
        while p < min(len(a), len(b)) and a[p] == b[p]:
            p += 1
        if p >= max(3, len(a) - 2) and p >= len(b) - 3:
            return True
    return len(a) >= 4 and SequenceMatcher(None, a, b).ratio() >= 0.8


def is_wake(w: str, wake=WAKE) -> bool:
    return any(w == x or (len(w) >= 5 and SequenceMatcher(None, w, x).ratio() >= 0.8) or
               (w.startswith(x[:-1]) and len(w) <= len(x) + 2) for x in wake)


def split_wake(text: str, wake=WAKE):
    """(чи є слово-активатор, слова після нього)."""
    ws = words(text)
    for i, w in enumerate(ws):
        if is_wake(w, wake):
            return True, ws[i + 1:]
    return False, ws


def action_of(w: str):
    if w.startswith(TOGGLE_STEMS):
        return None   # перемкнути
    if w.startswith(OFF_STEMS):
        return False
    if w.startswith(ON_STEMS):
        return True
    return "?"


ACTS = {"on": True, "off": False, "toggle": None}


def same_word(a, b):
    """Як wmatch, але слова-дії збігаються лише з тією самою дією («включи» ≠ «виключи»)."""
    da, db = action_of(a), action_of(b)
    if da != "?" or db != "?":
        return da == db
    return wmatch(a, b)


def fixed_alias(ws, aliases):
    """Своя назва з заданою дією («Включи бойлер» → увімкнути бойлер): усі її слова є у фразі.
    → (дія, ціль) або None. Якщо в фразі сказано іншу дію, ніж у назві, — виконується сказана."""
    best = None
    for a in aliases or []:
        act = a.get("act") or "auto"
        if act not in ACTS or not a.get("key"):
            continue
        phrase = [w for w in words(a.get("say", "")) if w not in FILLER]
        if not phrase:
            continue
        used = []
        for x in phrase:
            j = next((j for j, b in enumerate(ws) if j not in used and same_word(x, b)), None)
            if j is None:
                break
            used.append(j)
        else:
            spoken = [action_of(w) for j, w in enumerate(ws) if j not in used and action_of(w) != "?"]
            # «вимкни тепло» при назві «тепло → увімкнути» — слухаємось сказаного
            val = spoken[0] if spoken else ACTS[act]
            score = (len(phrase), sum(len(w) for w in phrase))
            if best is None or score > best[0]:
                best = (score, val, alias_target(a))
    return best[1:] if best else None


def candidates(devices, states, aliases, auto=True):
    """Список (слова назви, ціль) — ціль: {"key", "comp", "name"}."""
    out = []
    for a in aliases or []:
        if (a.get("act") or "auto") != "auto":
            continue              # назви з дією розбирає fixed_alias
        ws = [w for w in name_words(a.get("say", "")) if action_of(w) == "?"]
        if ws and a.get("key"):
            out.append((ws, alias_target(a)))
    for d in (devices or []) if auto else []:     # auto=False — лише свої назви з панелі
        if d.get("kind") not in ("esp", "tuya"):
            continue
        dn = name_words(d.get("name", ""))
        if dn:
            out.append((dn, {"key": d["key"], "comp": -1, "name": d.get("name")}))
        comps = (((states or {}).get(d["key"]) or {}).get("state") or {}).get("comps") or []
        for c in comps:
            if c.get("t") == "rf433":       # радіосигнали: кожен — як окремий вимикач
                for sg in c.get("sigs") or []:
                    sn = name_words(sg.get("n", ""))
                    if sn:
                        out.append((sn, {"key": d["key"], "comp": int(c.get("i", -1)), "sig": sg["n"], "name": sg["n"]}))
                continue
            if c.get("t") not in OUT_TYPES:
                continue
            cn = name_words(c.get("name", ""))
            if cn:
                tgt = {"key": d["key"], "comp": int(c.get("i", -1)), "name": "%s · %s" % (d.get("name"), c.get("name"))}
                out.append((cn, tgt))
                if dn:
                    out.append((dn + cn, tgt))
    return out


def _take(phrase, toks):
    """Індекси слів toks, що збігаються зі всіма словами phrase (в будь-якому порядку), або None."""
    used = []
    for a in phrase:
        j = next((j for j, b in enumerate(toks) if j not in used and wmatch(a, b)), None)
        if j is None:
            return None
        used.append(j)
    return used


def parse(text, devices=(), states=None, aliases=(), wake=WAKE, need_wake=False, auto=True):
    """→ {"ok": True, "on": True/False/None, "targets": [ціль...]} або {"ok": False, "error": "…"}."""
    has_wake, ws = split_wake(text, wake)
    if need_wake and not has_wake:
        return {"ok": False, "error": "немає слова-активатора"}
    ws = [w for w in ws if w not in FILLER]
    fx = fixed_alias(ws, aliases)
    if fx:
        return {"ok": True, "on": fx[0], "targets": [fx[1]]}
    act, rest = "?", []
    for i, w in enumerate(ws):
        a = action_of(w)
        if a != "?":
            act, rest = a, ws[:i] + ws[i + 1:]
            break
    if act == "?":
        return {"ok": False, "error": "не почув дії (увімкни / вимкни / перемкни)"}
    cands = candidates(devices, states, aliases, auto)
    toks, targets = list(rest), []
    while toks:
        best, ties = None, []
        for phrase, tgt in cands:
            used = _take(phrase, toks)
            if used is not None:
                score = (len(phrase), sum(len(w) for w in phrase))
                if best is None or score > best[0]:
                    best, ties = (score, used, tgt), [tgt]
                elif score == best[0] and sorted(used) == sorted(best[1]):   # та сама назва, інший пристрій
                    ties.append(tgt)
        if best is None:
            break
        _, used, tgt = best
        # однакова назва в різних пристроїв («Стрічка» на двох платах) — не вгадувати, а перепитати
        if len({t["key"] for t in ties}) > 1:
            names = sorted({t["name"] for t in ties})
            return {"ok": False, "error": "«%s» — таких кілька: %s. Скажи з назвою плати або додай свою назву"
                    % (" ".join(toks[j] for j in used), ", ".join(names))}
        if len(ties) > 1:              # плата і її вихід з однаковою назвою — вихід
            tgt = next((t for t in ties if t["comp"] >= 0), tgt)
        if not any(t["key"] == tgt["key"] and t["comp"] == tgt["comp"] and t.get("sig") == tgt.get("sig") for t in targets):
            targets.append(tgt)
        toks = [w for j, w in enumerate(toks) if j not in used]
    # «світло на кухні»: назва плати тут лише уточнює місце, а не означає «перший вихід плати»
    targets = [t for t in targets if t["comp"] >= 0 or not any(u["key"] == t["key"] and u["comp"] >= 0 for u in targets)]
    if not targets:
        return {"ok": False, "error": "не знайшов пристрій: «%s»" % " ".join(rest)}
    return {"ok": True, "on": act, "targets": targets}
