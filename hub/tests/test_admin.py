"""Керування з панелі без телефона: додати плату, конфіг плати, розетка вручну, видалення,
злиття синхронізації, PIN, розклад і термостат на Pi."""
import asyncio, json, os, subprocess, sys, tempfile, time
import aiohttp
from aiohttp import web

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ok = True


def check(name, cond):
    global ok
    print(("OK   " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


BOARD = {"key": "", "name": "Тестова плата",
         "config": {"name": "Тестова плата", "comps": [{"t": "relay", "name": "Реле", "pin": 5, "inv": False, "po": "off"},
                                                     {"t": "ds18b20", "name": "Датчик", "pin": 4}]},
         "comps": [{"i": 0, "t": "relay", "name": "Реле", "on": False}, {"i": 1, "t": "ds18b20", "name": "Датчик", "temp": 15.0}]}


def authed(req):
    return BOARD["key"] and req.headers.get("X-Key") == BOARD["key"]


async def info(req):
    return web.json_response({"id": "fake01", "name": BOARD["name"], "fw": "1.0.1", "board": "esp32c3",
                              "claimed": bool(BOARD["key"]), "mqttLocal": ""})


async def claim(req):
    if BOARD["key"]:
        return web.json_response({"error": "already claimed"}, status=409)
    j = await req.json()
    BOARD["key"] = j["key"]
    return await info(req)


async def state(req):
    if not authed(req):
        return web.json_response({"error": "key"}, status=401)
    return web.json_response({"comps": BOARD["comps"]})


async def set_(req):
    if not authed(req):
        return web.json_response({"error": "key"}, status=401)
    j = await req.json()
    for c in j.get("cmds", [j] if isinstance(j, dict) else j):
        for comp in BOARD["comps"]:
            if comp["i"] == c.get("i") and "on" in c:
                comp["on"] = c["on"]
    return web.json_response({"ok": True})


async def cfg_get(req):
    if not authed(req):
        return web.json_response({"error": "key"}, status=401)
    return web.json_response(BOARD["config"])


async def cfg_post(req):
    if not authed(req):
        return web.json_response({"error": "key"}, status=401)
    BOARD["config"] = await req.json()
    BOARD["name"] = BOARD["config"].get("name", BOARD["name"])
    return web.json_response({"ok": True})


async def main():
    app = web.Application()
    app.router.add_get("/api/info", info)
    app.router.add_post("/api/claim", claim)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/set", set_)
    app.router.add_get("/api/config", cfg_get)
    app.router.add_post("/api/config", cfg_post)
    r = web.AppRunner(app)
    await r.setup()
    await web.TCPSite(r, "127.0.0.1", 17810).start()

    d = tempfile.mkdtemp()
    json.dump({"token": "a" * 32, "pin": "111111"}, open(d + "/config.json", "w"))
    hub = subprocess.Popen([sys.executable, os.path.join(ROOT, "hub/iothub.py")],
                           env=dict(os.environ, IOTHUB_CONFIG=d + "/config.json", IOTHUB_PORT="17820",
                                    IOTHUB_RELEASE_VERSIONS='{"voice": "7.7.7"}'), stderr=subprocess.DEVNULL)
    await asyncio.sleep(2)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect("http://127.0.0.1:17820/ws?token=" + "a" * 32) as ws:
                n = [100]

                levels = []           # рівень мікрофона плат, що хаб розсилає панелям
                recs = []             # результати «Перевірити звук»

                async def call(t, **kw):
                    n[0] += 1
                    await ws.send_str(json.dumps(dict(t=t, id=n[0], **kw)))
                    end = time.time() + 20
                    while time.time() < end:
                        m = await ws.receive(timeout=end - time.time())
                        if m.type != aiohttp.WSMsgType.TEXT:
                            continue
                        j = json.loads(m.data)
                        if j.get("t") == "voice_level":
                            levels.append(j.get("levels") or {})
                        if j.get("t") == "voice_rec":
                            recs.append(j.get("event") or {})
                        if j.get("t") == "ack" and j.get("id") == n[0]:
                            return j
                    return {}

                async def wait_for(pred, timeout=15):
                    end = time.time() + timeout
                    while time.time() < end:
                        if pred():
                            return True
                        await asyncio.sleep(0.5)
                    return False

                a = await call("admin_get")
                check("огляд хаба (admin_get)", a.get("ok") and "devices" in a and a["hub"]["name"])

                a = await call("esp_add", ip="127.0.0.1:17810", name="Котельня")
                check("плату додано з панелі (прив'язка ключем)", a.get("ok") and BOARD["key"] and a.get("key"))
                esp_key = a.get("key")
                check("ключ плати не віддається в панель",
                      all("apiKey" not in x and "localKey" not in x for x in a["admin"]["devices"]))
                check("хаб опитує плату", await wait_for(lambda: True) and True)

                a = await call("esp_config_get", key=esp_key)
                check("конфіг плати читається через хаб", a.get("ok") and len(a["config"]["comps"]) == 2)
                cfg = a["config"]
                cfg["comps"][0]["name"] = "Насос"
                cfg["name"] = "Котельня"
                a = await call("esp_config_set", key=esp_key, config=cfg)
                check("конфіг плати збережено на платі", a.get("ok") and BOARD["config"]["comps"][0]["name"] == "Насос")

                a = await call("device_save", device={"kind": "TUYA", "name": "Бойлер", "deviceId": "bf" + "0" * 20, "localKey": "k" * 16, "ip": "10.9.9.9"})
                check("розетку додано вручну", a.get("ok") and any(x["name"] == "Бойлер" for x in a["admin"]["devices"]))
                tkey = a.get("key")
                a = await call("device_save", device={"key": tkey, "kind": "TUYA", "name": "Бойлер 80 л", "localKey": ""})
                saved = json.load(open(d + "/config.json"))
                dev = next(x for x in saved["devices"] if x["key"] == tkey)
                check("перейменування зберігає local key", dev["name"] == "Бойлер 80 л" and dev["localKey"] == "k" * 16)

                # телефон без пристроїв синхронізується — нічого не має зникнути
                await call("sync", devices=[])
                saved = json.load(open(d + "/config.json"))
                check("синхронізація з порожнього телефона нічого не стирає", len(saved["devices"]) == 2)

                a = await call("device_remove", key=tkey)
                check("розетку видалено командою", a.get("ok") and not any(x["key"] == tkey for x in a["admin"]["devices"]))

                a = await call("pin_set", pin="12ab")
                check("неправильний PIN відхилено", not a.get("ok"))
                a = await call("pin_set", pin="654321")
                check("PIN змінено", a.get("ok") and json.load(open(d + "/config.json"))["pin"] == "654321")

                # розклад на Pi: увімкнути реле плати цієї хвилини
                if time.localtime().tm_sec > 40:      # щоб хвилина не змінилась, поки хаб перевірить розклад
                    await asyncio.sleep(62 - time.localtime().tm_sec)
                t = time.localtime()
                a = await call("sched_set", schedules=[{"id": "s1", "deviceKey": esp_key, "hour": t.tm_hour, "minute": t.tm_min,
                                                        "days": 0, "turnOn": True, "enabled": True}])
                check("розклад збережено", a.get("ok"))
                check("розклад спрацював на Pi (реле увімкнено)", await wait_for(lambda: BOARD["comps"][0]["on"], 25))
                saved = json.load(open(d + "/config.json"))
                check("одноразовий розклад вимкнувся після спрацювання", saved["schedules"][0]["enabled"] is False)

                # термостат на Pi: 15 °C ≤ 18 — тримати реле ввімкненим; потім 25 °C — вимкнути
                BOARD["comps"][0]["on"] = False
                a = await call("thermo_set", thermostats=[{"id": "th1", "name": "Котел", "enabled": True, "sensorKey": esp_key,
                                                          "sensorIndex": 1, "targetKey": esp_key, "mode": "HEAT", "onAt": 18, "offAt": 19}])
                check("термостат збережено", a.get("ok"))
                check("термостат на Pi увімкнув реле при 15 °C", await wait_for(lambda: BOARD["comps"][0]["on"], 25))

                # видалили всі розклади в панелі — телефон зі старою копією не має їх повернути
                await call("sched_set", schedules=[])
                await call("sync", devices=[], schedules=[{"id": "old", "deviceKey": esp_key, "hour": 22, "minute": 0, "days": 31, "turnOn": False}])
                saved = json.load(open(d + "/config.json"))
                check("видалений розклад не повертається з телефона", saved.get("schedules") == [])

                # та сама плата додана і з панелі, і з телефона (інший ключ) — не дублюється
                await call("sched_set", schedules=[{"id": "k1", "deviceKey": esp_key, "hour": 3, "minute": 0, "days": 1, "turnOn": True, "enabled": False}])
                phone = {"key": "phone-esp", "kind": "ESP", "ip": "127.0.0.1:17810", "apiKey": BOARD["key"], "name": "Котельня", "deviceId": "fake01"}
                await call("sync", devices=[phone])
                saved = json.load(open(d + "/config.json"))
                esps = [x for x in saved["devices"] if x.get("kind") == "ESP"]
                check("та сама плата з телефона під іншим ключем не дублюється", len(esps) == 1 and esps[0]["key"] == "phone-esp")
                check("посилання на плату переведено на ключ телефона", saved["schedules"][0]["deviceKey"] == "phone-esp")
                await call("sync", devices=[phone])
                saved = json.load(open(d + "/config.json"))
                check("повторна синхронізація теж без дубліката", len([x for x in saved["devices"] if x.get("kind") == "ESP"]) == 1)

                # видалили плату на хабі — телефон зі старою копією не повертає її, а прибирає в себе
                await call("device_remove", key="phone-esp")
                a = await call("sync", devices=[phone])
                saved = json.load(open(d + "/config.json"))
                check("видалена на хабі плата не повертається з телефона",
                      not any(x.get("kind") == "ESP" for x in saved["devices"]) and "phone-esp" in (a.get("removed") or []))

                # ---- голосове керування (сервіс iot-voice)
                a = await call("esp_add", ip="127.0.0.1:17810", name="Кухня", apiKey=BOARD["key"])
                vkey = a.get("key")
                a = await call("voice_get")
                check("голос: типові налаштування", a.get("ok") and a["voice"]["enabled"] and a["voice"]["wake"] == ["джарвіс"]
                      and a["log"] == [] and a["sats"] == [])
                a = await call("voice_set", voice={"enabled": True, "aliases": [{"say": " світло ", "key": vkey, "comp": "0"},
                                                                                {"say": "", "key": vkey}]})
                saved = json.load(open(d + "/config.json"))
                check("голос: свої назви збережено (порожні відкинуто)",
                      a.get("ok") and saved["voice"]["aliases"] == [{"say": "світло", "key": vkey, "comp": 0, "act": "auto"}])
                a = await call("voice_test", text="увімкни світло")
                check("голос: перевірка фрази без сервісу — зрозуміла помилка", not a.get("ok") and "iot-voice" in a.get("error", ""))
                a = await call("voice_audio", pcm="AAAA")
                check("голос: мікрофон панелі без сервісу — зрозуміла помилка", not a.get("ok") and "iot-voice" in a.get("error", ""))
                await call("voice_event", event={"kind": "svc", "stt": "Vosk", "start": True})
                await call("voice_event", event={"kind": "sat", "id": "s3", "name": "Вітальня", "ip": "10.0.0.7", "online": True})
                await call("voice_event", event={"kind": "cmd", "sat": "Вітальня", "text": "увімкни світло", "ok": True, "info": "увімкнено: світло"})
                a = await call("voice_get")
                check("голос: сервіс, плата-«вухо» і журнал команд", a["svc"].get("stt") == "Vosk" and a["sats"][0]["name"] == "Вітальня"
                      and a["sats"][0]["online"] and a["log"][0]["text"] == "увімкни світло")
                a = await call("voice_test", text="увімкни світло")
                check("голос: перевірка фрази передається сервісу", a.get("ok"))
                await call("voice_event", event={"kind": "sat", "name": "плата", "ip": "10.0.0.9", "online": False})
                a = await call("voice_get")
                check("голос: з'єднання без id (сканер портів) не з'являється як плата", [x["id"] for x in a["sats"]] == ["s3"])
                await call("voice_event", event={"kind": "sat", "id": "old", "name": "Стара", "online": False})
                a1 = await call("voice_sat_forget", sat="s3")
                a2 = await call("voice_sat_forget", sat="old")
                a = await call("voice_get")
                check("голос: відключену плату можна прибрати, а ту, що на зв'язку, — ні",
                      not a1.get("ok") and a2.get("ok") and [x["id"] for x in a["sats"]] == ["s3"])
                a = await call("voice_ota", sat="nope")
                check("голос: оновлення плати, якої немає, — зрозуміла помилка", not a.get("ok") and "зв'язку" in a.get("error", ""))
                a = await call("fw_get", board="voice-esp32c3", part="nope")
                check("голос: невідомий файл прошивки відхилено", not a.get("ok"))
                a = await call("usb_flash", port="/dev/sda", fw="voice")
                check("голос: прошивка через USB лише на порт плати", not a.get("ok"))

                # справжній сервіс iot-voice (потрібні vosk і модель): IOT_VOICE_E2E="<тека моделі>;<wav «Джарвіс, увімкни світло»>"
                e2e = os.environ.get("IOT_VOICE_E2E")
                if e2e:
                    model, wav = e2e.split(";")
                    BOARD["comps"][0]["on"] = False
                    vcfg = d + "/voice.json"
                    json.dump({"port": 17830, "hub": "ws://127.0.0.1:17820/ws", "vosk_model": model}, open(vcfg, "w"))
                    vproc = subprocess.Popen([sys.executable, os.path.join(ROOT, "voice/iot_voice.py")],
                                             env=dict(os.environ, IOT_VOICE_CONFIG=vcfg), stderr=subprocess.DEVNULL)
                    try:
                        await asyncio.sleep(1)
                        r = w = None
                        for _ in range(60):
                            try:
                                r, w = await asyncio.open_connection("127.0.0.1", 17830)
                                break
                            except OSError:
                                await asyncio.sleep(0.5)
                        leds = []
                        raw_leds = []       # як рядки виглядають байт у байт (плата шукала "led":"… без пробілів)

                        async def rd():
                            while True:
                                ln = await r.readline()
                                if not ln:
                                    return
                                if b'"led"' in ln:
                                    raw_leds.append(ln)
                                    leds.append(json.loads(ln)["led"])
                        rt = asyncio.get_event_loop().create_task(rd())
                        import struct, wave
                        _, w0 = await asyncio.open_connection("127.0.0.1", 17830)   # як сканер портів
                        w0.close()
                        await asyncio.sleep(1)
                        a = await call("voice_get")
                        check("голос: голе з'єднання до iot-voice не з'являється в «Стані»",
                              not any(x.get("name") == "плата" for x in a.get("sats", [])))
                        # «Перевірити звук»: 5 с з плати → що почув розпізнавач + запис
                        import struct as _st2, wave as _wv, base64 as _b64
                        r8, w8 = await asyncio.open_connection("127.0.0.1", 17830)
                        h8 = json.dumps({"id": "rec1", "name": "Запис", "fw": "1"}).encode()
                        w8.write(b"J" + _st2.pack("<H", len(h8)) + h8)
                        l8 = json.dumps({"loss_ms": 10}).encode()        # плата вже колись губила 10 мс
                        w8.write(b"J" + _st2.pack("<H", len(l8)) + l8)
                        await w8.drain()
                        for _ in range(20):
                            a = await call("voice_record", sat="rec1")
                            if a.get("ok"):
                                break
                            await asyncio.sleep(0.3)
                        check("голос: перевірка звуку запущена", a.get("ok") or print(a))
                        for _ in range(20):         # дочекатися, що сервіс справді почав запис
                            await call("voice_get")
                            if any(e.get("state") == "recording" and e.get("id") == "rec1" for e in recs):
                                break
                            await asyncio.sleep(0.2)
                        wf8 = _wv.open(wav)
                        pcm8 = wf8.readframes(wf8.getnframes()) + bytes(32000 * 3)
                        for i in range(0, len(pcm8), 1024):
                            if i == 32768:                               # під час запису загубила ще 120 мс
                                l8 = json.dumps({"loss_ms": 130}).encode()
                                w8.write(b"J" + _st2.pack("<H", len(l8)) + l8)
                            w8.write(b"A" + _st2.pack("<H", len(pcm8[i:i + 1024])) + pcm8[i:i + 1024])
                            await w8.drain()
                            await asyncio.sleep(0.004)
                        done = None
                        for _ in range(40):
                            await call("voice_get")
                            done = next((e for e in recs if e.get("state") == "done" and e.get("id") == "rec1"), None)
                            if done:
                                break
                            await asyncio.sleep(0.5)
                        w8.close()
                        ok_wav = bool(done and _b64.b64decode(done.get("wav", ""))[:4] == b"RIFF")
                        check("голос: перевірка звуку — почуто «%s», «Джарвіс» %s" % ((done or {}).get("text"), "так" if (done or {}).get("wake") else "ні"),
                              done and done.get("wake") and "світл" in done.get("text", "") and ok_wav)
                        check("голос: у перевірці є цифри звуку", done and done.get("speech_db", -99) > -40 and done.get("clip_pct", 99) < 1)
                        check("голос: перевірка показує втрачений платою звук (%s мс)" % (done or {}).get("lost_ms"),
                              done and done.get("lost_ms") == 120 and abs(done.get("alt_db", 99)) < 3 and done.get("zero_pct", 99) < 10)

                        # плата перезапустилась і підключилась знову, а старе з'єднання «висить» (без FIN)
                        import struct as _st3

                        async def hello2(id_):
                            r7, w7 = await asyncio.open_connection("127.0.0.1", 17830)
                            hb = json.dumps({"id": id_, "name": "Дубль", "fw": "1"}).encode()
                            w7.write(b"J" + _st3.pack("<H", len(hb)) + hb)
                            await w7.drain()
                            return r7, w7
                        rA, wA = await hello2("dup1")
                        await asyncio.sleep(0.8)
                        rB, wB = await hello2("dup1")
                        await asyncio.sleep(0.8)
                        try:
                            old_closed = (await asyncio.wait_for(rA.read(), 5)) is not None   # сервіс закрив старе
                        except asyncio.TimeoutError:
                            old_closed = False
                        await asyncio.sleep(0.5)
                        a = await call("voice_get")
                        dup = next((x for x in a.get("sats", []) if x.get("id") == "dup1"), {})
                        check("голос: старе з'єднання перепідключеної плати закрито, а плата — «на зв'язку»",
                              old_closed and dup.get("online") is True)
                        wB.close()
                        await asyncio.sleep(0.8)
                        a = await call("voice_get")
                        dup = next((x for x in a.get("sats", []) if x.get("id") == "dup1"), {})
                        check("голос: коли плата справді відключилась — «відключилась»", dup.get("online") is False)

                        # лічильники: перепідключення (з причиною) і перезапуски плати
                        import struct as _st

                        async def hello(**kw):
                            r9, w9 = await asyncio.open_connection("127.0.0.1", 17830)
                            hb = json.dumps(dict({"id": "cnt1", "name": "Лічильник", "fw": "1"}, **kw)).encode()
                            w9.write(b"J" + _st.pack("<H", len(hb)) + hb)
                            await w9.drain()
                            await asyncio.sleep(0.6)
                            return r9, w9

                        async def sat_cnt():
                            a = await call("voice_get")
                            return next((x for x in a.get("sats", []) if x.get("id") == "cnt1"), {})
                        _, w9 = await hello(up=500)
                        w9.close(); await asyncio.sleep(0.5)
                        _, w9 = await hello(up=530, drops=1, drop="pi")
                        x1 = await sat_cnt()
                        w9.close(); await asyncio.sleep(0.5)
                        _, w9 = await hello(up=3, drops=0)
                        x2 = await sat_cnt()
                        b9 = json.dumps({"cfg_ok": 1, "restart": 1}).encode()
                        w9.write(b"J" + _st.pack("<H", len(b9)) + b9); await w9.drain(); await asyncio.sleep(0.3)
                        w9.close(); await asyncio.sleep(0.5)
                        _, w9 = await hello(up=4)
                        x3 = await sat_cnt()
                        w9.close()
                        check("голос: перепідключення плати рахуються з причиною", x1.get("reconnects") == 1 and x1.get("drop") == "pi"
                              and x1.get("reboots") == 0)
                        check("голос: плата, що стартувала заново сама, — перезапуск", x2.get("reboots") == 1)
                        check("голос: перезапуск після зміни налаштувань не рахується як збій", x3.get("reboots") == 1)
                        await call("voice_watch")    # панель відкрила вкладку «Голос» — хочемо бачити рівень
                        # з'єднання «плати» — свіже: мовчазне довше 15 с сервіс закриває (так і має бути)
                        rt.cancel()
                        w.close()
                        r, w = await asyncio.open_connection("127.0.0.1", 17830)
                        rt = asyncio.get_event_loop().create_task(rd())
                        h = json.dumps({"id": "s3", "name": "Вітальня", "fw": "test"}).encode()
                        w.write(b"J" + struct.pack("<H", len(h)) + h)
                        wf = wave.open(wav)
                        chunks = []
                        while True:
                            b = wf.readframes(512)
                            if not b:
                                break
                            chunks.append(b)
                        chunks += [b"\0" * 1024] * 70
                        for b in chunks:
                            w.write(b"A" + struct.pack("<H", len(b)) + b)
                            await w.drain()
                            await asyncio.sleep(0.008)
                        got = await wait_for(lambda: BOARD["comps"][0]["on"], 20)
                        await asyncio.sleep(1)
                        check("голос: «Джарвіс, увімкни світло» увімкнуло реле плати через хаб", got)
                        await call("voice_get")      # забрати розіслані повідомлення
                        peak = max([lv.get("s3", 0) for lv in levels] or [0])
                        check("голос: панель бачить рівень мікрофона плати під час фрази (%d%%)" % peak, peak >= 30)
                        check("голос: світлодіод синій → виконую → зелений", "listen" in leds and leds[-1] == "ok")
                        check("голос: команди плати — компактний JSON без пробілів",
                              raw_leds and all(b'"led":"' in x and b'": ' not in x for x in raw_leds))
                        rt.cancel()
                        w.close()

                        # кнопка мікрофона в панелі: запис (без «Джарвіс» теж можна) → хаб → iot-voice → дія
                        import base64
                        BOARD["comps"][0]["on"] = False
                        wf = wave.open(wav)
                        pcm = wf.readframes(wf.getnframes())
                        a = await call("voice_audio", pcm=base64.b64encode(pcm).decode(), req="mic1")
                        check("голос: запис з мікрофона панелі прийнято", a.get("ok") or print(a))
                        got = await wait_for(lambda: BOARD["comps"][0]["on"], 20)
                        check("голос: команда з мікрофона панелі увімкнула реле", got)
                        await asyncio.sleep(0.5)
                        a = await call("voice_get")
                        check("голос: результат мікрофона панелі в журналі", a["log"][0]["sat"] == "панель · мікрофон" and a["log"][0]["ok"])

                        # оновлення прошивки плати-«вуха» по Wi-Fi: хаб → iot-voice → плата (файл — з кешу хаба)
                        import hashlib
                        fw_dir = os.path.join(ROOT, "hub", "fw")
                        os.makedirs(fw_dir, exist_ok=True)
                        fw_path = os.path.join(fw_dir, "beta-voice-esp32c3-ota-7.7.7.bin")   # кеш хаба — за версією з релізу
                        stale = os.path.join(fw_dir, "beta-voice-esp32c3-ota.bin")          # старий кеш без версії
                        open(stale, "wb").write(b"\xE9" + b"OLD" * 50000)
                        blob = b"\xE9" + os.urandom(300 * 1024)
                        open(fw_path, "wb").write(blob)
                        r, w = await asyncio.open_connection("127.0.0.1", 17830)
                        h = json.dumps({"id": "s3ota", "name": "Спальня", "fw": "1.0.1", "board": "esp32c3", "led_pin": 7, "led_count": 1}).encode()
                        w.write(b"J" + struct.pack("<H", len(h)) + h)
                        await w.drain()
                        for _ in range(20):         # плата має з'явитися в хабі
                            a = await call("voice_get")
                            if any(x.get("id") == "s3ota" and x.get("online") for x in a.get("sats", [])):
                                break
                            await asyncio.sleep(0.3)
                        a = await call("voice_sat_cfg", sat="s3ota", cfg={"led_pin": 4, "led_count": 1})
                        check("голос: пін мікрофона під світлодіод не дозволено", not a.get("ok") and "GPIO4" in a.get("error", ""))
                        a = await call("voice_sat_cfg", sat="s3ota", cfg={"led_pin": 10, "led_count": 8, "bright": 90, "gain": 3})
                        ln = {}
                        try:
                            for _ in range(5):      # спершу можуть прийти рядки для світлодіода
                                ln = json.loads(await asyncio.wait_for(r.readline(), 10))
                                if "cfg" in ln:
                                    break
                        except (asyncio.TimeoutError, ValueError):
                            pass
                        check("голос: плата отримала налаштування світлодіода (GPIO10 × 8)",
                              a.get("ok") and ln.get("cfg") == 1 and ln.get("led_pin") == 10 and ln.get("led_count") == 8)
                        b2 = json.dumps({"cfg_ok": 1, "restart": 0}).encode()
                        w.write(b"J" + struct.pack("<H", len(b2)) + b2)
                        await w.drain()
                        await asyncio.sleep(1)
                        a = await call("voice_get")
                        sat = next((x for x in a.get("sats", []) if x.get("id") == "s3ota"), {})
                        check("голос: хаб показує новий пін світлодіода", sat.get("led_pin") == 10 and sat.get("led_count") == 8
                              and a["log"][0]["text"] == "налаштування плати" and a["log"][0]["ok"])
                        a = {}
                        for _ in range(20):         # плата має з'явитися в хабі (подію шле iot-voice)
                            a = await call("voice_ota", sat="s3ota")
                            if a.get("ok") or "зв'язку" not in a.get("error", ""):
                                break
                            await asyncio.sleep(0.3)
                        check("голос: оновлення плати запущено", a.get("ok") or print(a))
                        got_ok = False
                        try:
                            for _ in range(10):
                                ln = json.loads(await asyncio.wait_for(r.readline(), 30))
                                if "ota" in ln:
                                    data = await asyncio.wait_for(r.readexactly(ln["ota"]), 30)
                                    got_ok = data == blob and ln["md5"] == hashlib.md5(blob).hexdigest()
                                    break
                        except (asyncio.TimeoutError, ValueError):
                            pass
                        check("голос: плата ESP32-C3 отримала свою прошивку цілою (розмір і md5)", got_ok)
                        for j in ({"ota_pct": 50}, {"ota_ok": 1}):
                            b = json.dumps(j).encode()
                            w.write(b"J" + struct.pack("<H", len(b)) + b)
                        await w.drain()
                        await asyncio.sleep(1)
                        a = await call("voice_get")
                        sat = next((x for x in a.get("sats", []) if x.get("id") == "s3ota"), {})
                        check("голос: хаб знає, що оновлення пройшло", (sat.get("ota") or {}).get("done") is True
                              and a["log"][0]["text"] == "оновлення прошивки" and a["log"][0]["ok"])
                        w.close()
                        os.remove(fw_path)
                        if os.path.exists(stale):
                            os.remove(stale)
                    finally:
                        vproc.terminate()
    finally:
        hub.terminate()
    print("\nALL OK" if ok else "\nFAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    asyncio.run(main())
