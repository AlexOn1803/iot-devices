"""Мікрофон і камера, вставлені в саму Pi — з підставними arecord і ffmpeg.

Запуск: python voice/tests/test_local.py <тека_моделі_vosk> <wav «Джарвіс, увімкни світло» 16 кГц>
"""
import asyncio
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import iot_voice  # noqa: E402
from test_e2e import fake_hub, free_port  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("OK   " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


# «arecord»: 1 с тиші, фраза, 3 с тиші — у реальному часі, як справжній мікрофон
MIC = r'''
import sys, time, wave
w = wave.open(sys.argv[1]); pcm = w.readframes(w.getnframes())
data = b"\0" * 32000 + pcm + b"\0" * 96000
out = sys.stdout.buffer
for i in range(0, len(data), 1024):
    out.write(data[i:i + 1024]); out.flush(); time.sleep(1024 / 32000 / 2)
time.sleep(30)
'''
# «ffmpeg»: кілька крихітних JPEG поспіль, як image2pipe
CAM = r'''
import sys, time
jpg = b"\xff\xd8\xff\xe0" + b"JFIF-test" * 20 + b"\xff\xd9"
for _ in range(6):
    sys.stdout.buffer.write(jpg); sys.stdout.buffer.flush(); time.sleep(0.5)
'''


async def main(model, wav):
    hub_port, voice_port = free_port(), free_port()
    log = []
    runner = await fake_hub(hub_port, log)
    cfg = dict(iot_voice.DEFAULTS, port=voice_port, hub="ws://127.0.0.1:%d/ws" % hub_port, vosk_model=model,
               local_mic_cmd=[sys.executable, "-c", MIC, wav], camera_cmd=[sys.executable, "-c", CAM])
    svc = iot_voice.Service(cfg)
    leds = []
    svc.pi_led = leds.append                       # «світлодіод Pi» — записуємо, що йому показали
    task = asyncio.get_event_loop().create_task(svc.main())
    for _ in range(100):
        if any(x[0] == "switch" for x in log):
            break
        await asyncio.sleep(0.2)
    sats = [x[1] for x in log if x[0] == "event" and x[1].get("kind") == "sat"]
    check("мікрофон Pi з'явився як «вухо» (pi-mic)", any(e.get("id") == "pi-mic" and e.get("online") for e in sats))
    check("«Джарвіс, увімкни світло» з мікрофона Pi виконано", ("switch", "e1", 0, True) in [x[:4] for x in log])
    check("світлодіод Pi: синій → виконую → зелений (%s)" % "→".join(leds), "listen" in leds and "ok" in leds)
    svc.camera.watch(10)
    for _ in range(30):
        if any(x[0] == "event" and x[1].get("kind") == "cam" and x[1].get("jpg") for x in log):
            break
        await asyncio.sleep(0.2)
    cams = [x[1] for x in log if x[0] == "event" and x[1].get("kind") == "cam"]
    import base64
    check("кадри з камери Pi йдуть хабу (JPEG)", cams and base64.b64decode(cams[0]["jpg"])[:2] == b"\xff\xd8")
    svc.cfg["camera_cmd"] = [sys.executable, "-c", "import sys; sys.exit(1)"]
    svc.camera.until = 0
    for _ in range(100):                           # перша трансляція має закінчитись
        if svc.camera.task is None or svc.camera.task.done():
            break
        await asyncio.sleep(0.1)
    svc.camera.watch(5)
    for _ in range(60):
        if any(x[0] == "event" and x[1].get("kind") == "cam" and x[1].get("error") for x in log):
            break
        await asyncio.sleep(0.2)
    check("камера без картинки — зрозуміла помилка", any(x[0] == "event" and x[1].get("kind") == "cam" and x[1].get("error")
                                                          for x in log))
    task.cancel()
    await runner.cleanup()


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.WARNING)
    asyncio.run(main(sys.argv[1], sys.argv[2]))
    print("\nALL OK" if ok else "\nFAILED")
    sys.exit(0 if ok else 1)
