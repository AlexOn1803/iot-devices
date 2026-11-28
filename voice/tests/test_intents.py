"""Розбір українських голосових команд (без залежностей): python3 voice/tests/test_intents.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from intents import is_wake, parse  # noqa: E402

DEV = [{"key": "t1", "name": "Бойлер", "kind": "tuya"}, {"key": "t2", "name": "Обігрівач", "kind": "tuya"},
       {"key": "e1", "name": "Кухня", "kind": "esp"}, {"key": "hub", "name": "Raspberry Pi", "kind": "hub"}]
ST = {"e1": {"state": {"comps": [{"i": 0, "t": "relay", "name": "Реле"}, {"i": 1, "t": "ws2812", "name": "Стрічка"},
                                 {"i": 2, "t": "ds18b20", "name": "Датчик"}]}}}
AL = [{"say": "світло", "key": "e1", "comp": 0}]

ok = True


def check(name, cond):
    global ok
    print(("OK   " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


def tg(text):
    r = parse(text, DEV, ST, AL, need_wake=True)
    return (r.get("on"), [(t["key"], t["comp"]) for t in r.get("targets", [])]) if r["ok"] else r["error"]


check("слово-активатор і схожі варіанти розпізнавання",
      all(is_wake(w) for w in ("джарвіс", "джарвис", "джервіс", "жарвіс", "джарвісе")) and
      not any(is_wake(w) for w in ("дарвін", "джаз", "гарвард", "чарівний")))
check("увімкни світло (своя назва)", tg("джарвіс увімкни світло") == (True, [("e1", 0)]))
check("Vosk почув «увімкнув» — теж увімкнути", tg("джарвіс увімкнув світло") == (True, [("e1", 0)]))
check("вимкни бойлер з помилкою розпізнавання «бойла»", tg("джарвіс вимкни бойла") == (False, [("t1", -1)]))
check("«гей джарвіс» і відмінок «обігрівача»", tg("гей джарвіс включи обігрівача") == (True, [("t2", -1)]))
check("вихід плати за назвою (стрічку)", tg("джарвіс вимкни стрічку") == (False, [("e1", 1)]))
check("перемкни", tg("джарвіс перемкни світло на кухні") == (None, [("e1", 0)]))
check("кілька пристроїв: світло і бойлер", sorted(tg("джарвіс увімкни світло і бойлер")[1]) == [("e1", 0), ("t1", -1)])
check("датчик не вмикається", isinstance(tg("джарвіс увімкни датчик"), str))
check("без дії — помилка (червоний)", tg("джарвіс зроби мені каву").startswith("не почув дії"))
check("невідомий пристрій — помилка", tg("джарвіс увімкни телевізор").startswith("не знайшов"))
check("звичайна розмова без активатора не виконується", tg("сьогодні увімкни бойлер") == "немає слова-активатора")
check("«вимкни» не плутається з «увімкни»", tg("джарвіс виключи світло") == (False, [("e1", 0)]))

print("\nALL OK" if ok else "\nFAILED")
sys.exit(0 if ok else 1)
