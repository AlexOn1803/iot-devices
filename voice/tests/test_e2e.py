"""Наскрізна перевірка голосового сервісу без справжньої плати й хаба.

Підробний хаб (WebSocket) + підробна плата, що шле WAV-файли (16 кГц mono) як потік по TCP.
Запуск:  python voice/tests/test_e2e.py <тека_моделі_vosk> <тека_з_wav>
Для кожного файлу друкує, що загорілося на світлодіоді і яку команду виконав хаб.
"""
import asyncio
import json
import os
import socket
import struct
import sys
import wave

from aiohttp import web

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import iot_voice  # noqa: E402
import adpcm  # noqa: E402

ADPCM = os.environ.get("VOICE_TEST_ADPCM") == "1"   # плата шле стиснений звук (IMA ADPCM)

DEVICES = [{"key": "t1", "name": "Бойлер", "kind": "tuya"}, {"key": "t2", "name": "Обігрівач", "kind": "tuya"},
           {"key": "e1", "name": "Кухня", "kind": "esp"}, {"key": "hub", "name": "Raspberry Pi", "kind": "hub"}]
STATES = {"e1": {"online": True, "state": {"comps": [{"i": 0, "t": "relay", "name": "Реле"},
                                                      {"i": 1, "t": "ws2812", "name": "Стрічка"}]}}}
VOICE = {"enabled": True, "aliases": [{"say": "світло", "key": "e1", "comp": 0}]}


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


async def fake_hub(port, log):
    async def ws_handler(req):
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        await ws.send_json({"t": "hello", "devices": DEVICES})
        await ws.send_json({"t": "snapshot", "states": STATES})
        async for m in ws:
            j = json.loads(m.data)
            if j["t"] == "voice_get":
                await ws.send_json({"t": "ack", "id": j["id"], "ok": True, "voice": VOICE})
            elif j["t"] == "switch":
                log.append(("switch", j["key"], j.get("comp"), j.get("on")))
                await ws.send_json({"t": "ack", "id": j["id"], "ok": True})
            elif j["t"] == "voice_event":
                log.append(("event", j["event"]))
        return ws
    app = web.Application()
    app.router.add_get("/ws", ws_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner


async def board(port, wav_path, speed=4.0):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    leds, codec = [], []

    async def reader():
        while True:
            line = await r.readline()
            if not line:
                return
            j = json.loads(line)
            if "led" in j:                 # ще бувають {"codec":"adpcm"} тощо
                leds.append(j["led"])
            if j.get("codec") == "adpcm":
                codec.append(1)
    rt = asyncio.get_event_loop().create_task(reader())
    hello = json.dumps({"id": "test", "name": "тест", "fw": "0"}).encode()
    w.write(b"J" + struct.pack("<H", len(hello)) + hello)
    wf = wave.open(wav_path)
    assert wf.getframerate() == 16000 and wf.getnchannels() == 1
    enc = adpcm.Encoder() if ADPCM else None
    while True:
        d = wf.readframes(512)
        if not d:
            break
        if enc and codec:              # як прошивка 1.0.88+: стиснений звук, коли Pi підтвердив
            p = enc.encode(d)
            w.write(b"D" + struct.pack("<H", len(p)) + p)
        else:
            w.write(b"A" + struct.pack("<H", len(d)) + d)
        await w.drain()
        await asyncio.sleep(512 / 16000 / speed)
    silence = b"\0" * 1024
    for _ in range(60):     # ще ~2 с тиші, щоб Vosk завершив фразу
        w.write(b"A" + struct.pack("<H", len(silence)) + silence)
        await w.drain()
        await asyncio.sleep(512 / 16000 / speed)
    await asyncio.sleep(1.0)
    w.close()
    rt.cancel()
    return leds


async def main(model, wav_dir, whisper=""):
    hub_port, voice_port = free_port(), free_port()
    log = []
    runner = await fake_hub(hub_port, log)
    cfg = dict(iot_voice.DEFAULTS, port=voice_port, hub="ws://127.0.0.1:%d/ws" % hub_port, vosk_model=model,
               whisper=whisper)
    svc = iot_voice.Service(cfg)
    task = asyncio.get_event_loop().create_task(svc.main())
    for _ in range(50):
        if svc.hub.connected and svc.hub.voice is VOICE or svc.hub.voice.get("aliases"):
            break
        await asyncio.sleep(0.1)
    for f in sorted(os.listdir(wav_dir)):
        if not f.endswith(".wav"):
            continue
        log.clear()
        leds = await board(voice_port, os.path.join(wav_dir, f))
        sw = [x[1:] for x in log if x[0] == "switch"]
        ev = [x[1] for x in log if x[0] == "event" and x[1].get("kind") == "cmd"]
        print("%-26s LED %-28s хаб %s %s" % (f, "→".join(leds), sw, ev[0]["text"] + " | " + ev[0]["info"] if ev else ""))
    task.cancel()
    await runner.cleanup()


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.WARNING)
    asyncio.run(main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else ""))
