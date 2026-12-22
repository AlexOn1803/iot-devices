"""Радіосигнали 433 МГц (компонент rf433 на платі ESP): надсилання з хаба, правил і голосу.
Запуск: python3 hub/tests/test_rf.py
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import iothub  # noqa: E402
import rules  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("OK   " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


class FakeEsp:
    def __init__(self):
        self.sent = []

    async def command(self, body):
        self.sent.append(body)


class FakeHub:
    rf_send = iothub.Hub.rf_send
    switch = iothub.Hub.switch

    def __init__(self):
        self.esp = {"e1": FakeEsp()}
        self.tuya = {}
        self.msgs = []
        self.states = {"e1": {"online": True, "state": {"comps": [
            {"i": 0, "t": "relay", "name": "Реле", "on": False},
            {"i": 2, "t": "rf433", "name": "CC1101", "ok": True, "sigs": [{"n": "Світло кухня", "c": "abcde2", "b": 25}]}]}}}

    def name_of(self, key):
        return key

    def broadcast(self, msg):
        self.msgs.append(msg)


async def main():
    h = FakeHub()
    await h.switch("e1", True, -1, "Світло кухня")
    check("switch із sig — надсилає сигнал на компонент радіо", h.esp["e1"].sent[-1] == {"i": 2, "send": "Світло кухня"})

    await h.switch("e1", True)
    check("звичайний switch — як і раніше, перше реле", h.esp["e1"].sent[-1] == {"i": 0, "on": True})

    try:
        await h.rf_send("e1", -1, "Немає такого")
        check("невідомий сигнал — помилка", False)
    except IOError as e:
        check("невідомий сигнал — зрозуміла помилка (%s)" % e, "немає сигналу" in str(e))

    h.states["e1"]["state"]["comps"][1]["ok"] = False
    h.states["e1"]["state"]["comps"][1]["err"] = "модуль не відповідає"
    try:
        await h.rf_send("e1", 2, "Світло кухня")
        check("модуль не відповідає — помилка", False)
    except IOError as e:
        check("модуль не відповідає — помилка з причиною", "не відповідає" in str(e))
    h.states["e1"]["state"]["comps"][1]["ok"] = True

    eng = rules.RuleEngine.__new__(rules.RuleEngine)
    eng.hub = h
    eng.status = {}
    seen = []
    eng._status = lambda rid, text, fired=False: seen.append(text)
    n = len(h.esp["e1"].sent)
    await eng.fire({"id": "r1", "name": "Ніч", "actions": [{"t": "RF", "d": "e1", "c": 2, "s": "Світло кухня"}]})
    check("правило: дія «надіслати радіосигнал»", h.esp["e1"].sent[n:] == [{"i": 2, "send": "Світло кухня"}]
          and seen and "помилк" not in seen[-1])


asyncio.run(main())
print("\nALL OK" if ok else "\nFAILED")
sys.exit(0 if ok else 1)
