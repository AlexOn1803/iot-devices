"""Камера Pi: спершу стиснені кадри MJPEG, якщо камера так не вміє — «сирі» менші; що спрацювало — пам'ятати.
Без камери: підставна функція замість ffmpeg. Запуск: python3 voice/tests/test_camera.py
"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import iot_voice  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("OK   " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


class FakeHub:
    def __init__(self):
        self.events = []

    async def event(self, ev):
        self.events.append(ev)


class FakeSvc:
    def __init__(self):
        self.cfg = {"camera": "/dev/video9"}
        self.hub = FakeHub()


async def main():
    svc = FakeSvc()
    cam = iot_voice.Camera(svc)
    tried = []

    async def stream(cmd):          # камера вміє лише yuyv422 (без MJPEG)
        fmt = cmd[cmd.index("-input_format") + 1]
        size = cmd[cmd.index("-video_size") + 1]
        tried.append((fmt, size))
        return (5, "") if fmt == "yuyv422" else (0, "Cannot find a proper format for codec 'mjpeg'")
    cam.stream = stream
    cam.until = time.time() + 5
    await cam.run()
    check("спершу просить стиснені MJPEG", tried[0] == ("mjpeg", "640x480"))
    check("камера без MJPEG — переходить на YUYV", tried[-1][0] == "yuyv422" and cam.good_mode[0] == "yuyv422")
    tried.clear()
    cam.until = time.time() + 5
    await cam.run()
    check("наступного разу — одразу те, що спрацювало", tried == [("yuyv422", "640x480")])

    async def dead(cmd):            # камера взагалі не дає кадрів
        return 0, "Device or resource busy"
    cam.stream = dead
    cam.good_mode = None
    cam.until = time.time() + 5
    await cam.run()
    err = [e for e in svc.hub.events if e.get("error")]
    check("усі режими не вдались — зрозуміла помилка (%s)" % (err[-1]["error"] if err else ""),
          err and "busy" in err[-1]["error"])


asyncio.run(main())
print("\nALL OK" if ok else "\nFAILED")
sys.exit(0 if ok else 1)
