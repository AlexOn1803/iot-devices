"""Три світлодіоди в Pi — та сама індикація, що на платі-«вусі». Без GPIO: підставне керування пінами.
Запуск: python3 voice/tests/test_piled.py
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import iot_voice  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("OK   " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


async def main():
    log = []           # (пін, увімкнено)
    pins = {22: False, 23: False, 24: False}

    async def setter(pin, on):
        pins[pin] = on
        log.append((pin, on))

    led = iot_voice.PiLed({"red": 22, "green": 23, "blue": 24}, setter)
    led("listen")
    await asyncio.sleep(0.15)
    check("«Джарвіс» — синій (GPIO24) горить", pins == {22: False, 23: False, 24: True})
    led("busy")
    await asyncio.sleep(0.7)
    blue = [on for p, on in log if p == 24]
    check("виконую — синій блимає", blue.count(True) >= 2 and blue.count(False) >= 1)
    led("ok")
    await asyncio.sleep(0.2)
    check("готово — зелений (GPIO23)", pins[23] and not pins[22] and not pins[24])
    await asyncio.sleep(0.8)
    check("зелений гасне сам", not any(pins.values()))
    log.clear()
    led("err")
    await asyncio.sleep(1.5)
    red_on = [on for p, on in log if p == 22].count(True)
    check("не зрозумів — червоний ×3 (%d)" % red_on, red_on == 3 and not any(pins.values()))
    led("idle")
    await asyncio.sleep(0.1)
    check("спокій — усе вимкнено, цикл зупинився", not any(pins.values()) and led.task.done())


asyncio.run(main())
print("\nALL OK" if ok else "\nFAILED")
sys.exit(0 if ok else 1)
