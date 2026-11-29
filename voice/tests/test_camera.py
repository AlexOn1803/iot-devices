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
    check("наступного разу — одразу те, що спрацювало", tried == [cam.good_mode[:2]])

    async def dead(cmd):            # камера взагалі не дає кадрів
        return 0, "Device or resource busy"
    cam.stream = dead
    cam.good_mode = None
    cam.until = time.time() + 5
    await cam.run()
    err = [e for e in svc.hub.events if e.get("error")]
    check("усі режими не вдались — зрозуміла помилка (%s)" % (err[-1]["error"] if err else ""),
          err and "busy" in err[-1]["error"])


    # справжній stream() з підставним ffmpeg: кадри є, але ffmpeg скаржиться на неповні буфери (зелена картинка)
    fake = r'''
import sys, time
jpg = bytes([0xFF, 0xD8]) + b'x' * 50 + bytes([0xFF, 0xD9])
for i in range(8):
    sys.stderr.write('[video4linux2,v4l2 @ 0x1] Dequeued v4l2 buffer contains 4096 bytes, but 614400 were expected.' + chr(10))
    sys.stderr.flush()
    sys.stdout.buffer.write(jpg); sys.stdout.buffer.flush(); time.sleep(0.1)
time.sleep(2)
'''
    cam2 = iot_voice.Camera(FakeSvc())
    cam2.until = time.time() + 6
    frames, err = await cam2.stream([sys.executable, "-c", fake])
    check("неповні кадри розпізнано — режим не годиться (%s)" % err[:40], frames == 0 and "неповні" in err)

    # MJPEG прямо з камери (-c:v copy): цілі кадри впереміш з обірваними — на панель ідуть лише цілі
    import io
    import tempfile
    try:
        from PIL import Image
    except ImportError:
        print("SKIP MJPEG без перекодування — немає Pillow")
        return
    im = Image.new("RGB", (320, 240))
    for x in range(0, 320, 8):              # смуги, щоб JPEG мав нормальний розмір
        for y in range(240):
            im.putpixel((x, y), (x % 256, y % 256, 120))
    b = io.BytesIO()
    im.save(b, "JPEG", quality=85)
    good = b.getvalue()
    cut = good[: len(good) // 2]            # обірваний кадр: без кінця й без маркера EOI
    d = tempfile.mkdtemp()
    open(os.path.join(d, "good.jpg"), "wb").write(good)
    open(os.path.join(d, "cut.jpg"), "wb").write(cut)
    fake_cam = r'''
import sys, time, os
d = sys.argv[1]
good = open(os.path.join(d, "good.jpg"), "rb").read()
cut = open(os.path.join(d, "cut.jpg"), "rb").read()
for i in range(40):
    sys.stdout.buffer.write(good if i % 3 == 0 else cut)   # дві третини кадрів обірвані
    sys.stdout.buffer.flush()
    time.sleep(0.03)
time.sleep(1)
'''
    svc3 = FakeSvc()
    cam3 = iot_voice.Camera(svc3)
    cam3.fps = 10
    cam3.until = time.time() + 6
    frames, err = await cam3.stream([sys.executable, "-c", fake_cam, d, "-c:v", "copy"])
    sent = [e["jpg"] for e in svc3.hub.events if e.get("jpg")]
    import base64
    check("MJPEG з камери: на панель лише цілі кадри (%d з %d)" % (len(sent), frames),
          sent and all(base64.b64decode(j) == good for j in sent))
    check("обірвані кадри не показуються як зелені", frames > 0)


asyncio.run(main())
print("\nALL OK" if ok else "\nFAILED")
sys.exit(0 if ok else 1)
