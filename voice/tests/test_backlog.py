"""Повільна Pi: розпізнавання не встигає за звуком — з'єднання з платою все одно читається вчасно.

Без Vosk: підставний розпізнавач, що працює втричі повільніше за реальний час.
Запуск: python3 voice/tests/test_backlog.py
"""
import asyncio
import json
import os
import socket
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import iot_voice  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("OK   " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


class SlowRec:
    def AcceptWaveform(self, pcm):
        time.sleep(len(pcm) / 2 / 16000 * 3)       # блокує, як справжній Vosk на слабкій Pi (утричі повільніше за звук)
        return False

    def PartialResult(self):
        return json.dumps({"partial": ""})

    def Result(self):
        return json.dumps({"text": ""})

    def SetWords(self, _):
        pass


class FakeEngines:
    whisper_name = ""

    def recognizer(self):
        return SlowRec()


async def main():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    orig = iot_voice.Engines
    iot_voice.Engines = lambda cfg: FakeEngines()
    try:
        svc = iot_voice.Service(dict(iot_voice.DEFAULTS, port=port, hub="ws://127.0.0.1:9/ws", gate=False))
    finally:
        iot_voice.Engines = orig
    task = asyncio.get_event_loop().create_task(svc.main())
    await asyncio.sleep(0.5)
    r, w = await asyncio.open_connection("127.0.0.1", port)
    h = json.dumps({"id": "slow", "name": "Повільна", "fw": "t"}).encode()
    w.write(b"J" + struct.pack("<H", len(h)) + h)
    chunk = (b"\x10\x00" * 512)
    worst = 0.0
    t_end = time.monotonic() + 8
    while time.monotonic() < t_end:            # 8 с звуку в реальному часі, як плата
        t0 = time.monotonic()
        w.write(b"A" + struct.pack("<H", len(chunk)) + chunk)
        await w.drain()
        worst = max(worst, time.monotonic() - t0)
        await asyncio.sleep(512 / 16000)
    sess = next(iter(svc.sessions), None)
    check("з'єднання з платою живе, хоча розпізнавання повільніше за звук", sess is not None and not w.is_closing())
    check("плата не чекала на відправку (найдовше %.3f с)" % worst, worst < 0.5)
    check("черга не росте без меж (зараз %d кадрів ≈ %.1f с)" % (sess.q.qsize(), sess.q.qsize() * 0.032) if sess else "черга",
          sess is not None and sess.q.qsize() <= 61)
    check("відкинутий звук рахується (%.1f с)" % (sess.dropped if sess else 0), sess is not None and sess.dropped > 0.3)
    w.close()
    task.cancel()


asyncio.run(main())
print("\nALL OK" if ok else "\nFAILED")
sys.exit(0 if ok else 1)
