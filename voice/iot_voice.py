#!/usr/bin/env python3
"""Голосовий сервіс для хаба IoT на Raspberry Pi (офлайн).

Плати-«вуха» (ESP32-S3 + I2S-мікрофон) підключаються по TCP (порт 8381) і безперервно шлють звук 16 кГц.
Тут Vosk (українська модель) слухає слово «Джарвіс» і розпізнає команду; за потреби — Whisper як запасний.
Команду виконує хаб (WebSocket ws://127.0.0.1:8380/ws, як панель на екрані Pi), а плата отримує
сигнал для світлодіода: listen (синій) → busy → ok (зелений) / err (червоний ×3) / idle.

Протокол плати → Pi: кадри [тип 1 байт][довжина 2 байти LE][дані]; 'A' — PCM16 mono 16 кГц, 'J' — JSON
(перший кадр — {"id","name","fw"}; далі можливо {"ptt":1} — натиснули кнопку «слухай»).
Pi → плата: рядки JSON із \n, напр. {"led":"listen"}.
"""
import asyncio
import collections
import json
import logging
import os
import struct
import sys
import time

import aiohttp
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import intents  # noqa: E402
import adpcm  # noqa: E402

log = logging.getLogger("iot-voice")
CONFIG_PATH = os.environ.get("IOT_VOICE_CONFIG", "/etc/iot-hub/voice.json")
RATE = 16000
VERSION = "1.0"

DEFAULTS = {
    "port": 8381,
    "hub": "ws://127.0.0.1:8380/ws",
    "vosk_model": "/opt/iot-voice/models/vosk-model-small-uk-v3-small",
    "listen_sec": 6,          # скільки чекати команду після самого «Джарвіс»
    "whisper": "",            # "", "base", "small" — Whisper як запасний, коли Vosk почув щось незрозуміле
    "gate": True,             # не ганяти Vosk по тиші (економить процесор Pi)
    "local_mic": "auto",      # мікрофон, вставлений у саму Pi (USB, вебкамера, USB-звукова карта): auto / off / ALSA-пристрій
    "camera": "auto",         # USB-камера Pi для перегляду в панелі: auto / off / /dev/videoN
    # три світлодіоди в Pi (через резистори 220–330 Ом на GND) — індикація мікрофона Pi; "off" — немає
    "pi_led": {"red": 22, "green": 23, "blue": 24},
}


def load_config(path=CONFIG_PATH):
    cfg = dict(DEFAULTS)
    try:
        with open(path, encoding="utf-8") as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("%s: %s", path, e)
    return cfg


# ------------------------------------------------------------------ зв'язок з хабом
class HubLink:
    def __init__(self, url):
        self.url = url
        self.devices, self.states = [], {}
        self.voice = {"enabled": True, "aliases": []}
        self.ws = None
        self.n = 0
        self.wait = {}
        self.on_test = None     # callback(text) — перевірка фрази з панелі
        self.on_ota = None      # callback(msg) — оновити прошивку плати
        self.on_audio = None    # callback(msg) — запис з мікрофона панелі
        self.on_cfg = None      # callback(msg) — налаштування плати з панелі
        self.on_cam = None      # callback(sec) — панель дивиться на камеру Pi
        self.on_connect = None  # callback() — щойно під'єдналися до хаба
        self.watch_until = 0    # до коли слати панелі рівень звуку плат (поки відкрита вкладка «Голос»)
        self.on_record = None   # callback(msg) — записати кілька секунд з плати для перевірки
        self.stt = "vosk"
        self.started = True

    @property
    def connected(self):
        return self.ws is not None and not self.ws.closed

    async def run(self):
        delay = 2
        while True:
            try:
                async with aiohttp.ClientSession() as s:
                    async with s.ws_connect(self.url, heartbeat=20, timeout=10) as ws:
                        self.ws = ws
                        delay = 2
                        log.info("хаб на зв'язку")
                        await self.send({"t": "voice_get"}, wait=False)
                        await self.heartbeat()
                        if self.on_connect:           # хаб перезапускався — заново показати підключені плати
                            await self.on_connect()
                        async for m in ws:
                            if m.type == aiohttp.WSMsgType.TEXT and m.data != "pong":
                                try:
                                    self.on_msg(json.loads(m.data))
                                except Exception as e:
                                    log.warning("повідомлення хаба: %s", e)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.info("хаб недоступний: %s", e)
            self.ws = None
            for f in self.wait.values():
                if not f.done():
                    f.set_exception(IOError("зв'язок з хабом обірвався"))
            self.wait.clear()
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)

    def on_msg(self, m):
        t = m.get("t")
        if t == "hello":
            self.devices = m.get("devices") or []
        elif t == "snapshot":
            self.states = m.get("states") or {}
        elif t == "state":
            self.states[m.get("key")] = m.get("state")
        elif t == "voice":
            self.voice = m.get("voice") or self.voice
        elif t == "voice_test" and self.on_test:
            asyncio.get_event_loop().create_task(self.on_test(m.get("text", "")))
        elif t == "voice_audio" and self.on_audio:
            asyncio.get_event_loop().create_task(self.on_audio(m))
        elif t == "voice_record" and self.on_record:
            asyncio.get_event_loop().create_task(self.on_record(m))
        elif t == "cam_watch" and self.on_cam:
            self.on_cam(float(m.get("sec") or 30), int(m.get("fps") or 5))
        elif t == "voice_watch":
            self.watch_until = time.time() + min(60, float(m.get("sec") or 30))
        elif t == "voice_cfg" and self.on_cfg:
            asyncio.get_event_loop().create_task(self.on_cfg(m))
        elif t == "voice_ota" and self.on_ota:
            asyncio.get_event_loop().create_task(self.on_ota(m))
        elif t == "ack":
            if isinstance(m.get("voice"), dict):
                self.voice = m["voice"]
            f = self.wait.pop(m.get("id"), None)
            if f and not f.done():
                f.set_result(m)

    async def firmware(self, board, part="ota"):
        """Файл прошивки з хаба (хаб сам бере його з релізу на GitHub і кешує)."""
        import base64
        off, size, out = 0, 1, bytearray()
        while off < size:
            a = await self.send({"t": "fw_get", "board": board, "part": part, "off": off}, timeout=150)
            if not a.get("ok"):
                raise IOError(a.get("error") or "хаб не віддав прошивку")
            size = a["size"]
            chunk = base64.b64decode(a["data"])
            if not chunk:
                break
            out += chunk
            off += len(chunk)
        return bytes(out)

    async def send(self, msg, wait=True, timeout=8):
        if not self.connected:
            raise IOError("немає зв'язку з хабом")
        self.n += 1
        msg = dict(msg, id="v%d" % self.n)
        fut = None
        if wait:
            fut = asyncio.get_event_loop().create_future()
            self.wait[msg["id"]] = fut
        await self.ws.send_str(json.dumps(msg, ensure_ascii=False))
        if fut:
            try:
                return await asyncio.wait_for(fut, timeout)
            finally:
                self.wait.pop(msg["id"], None)

    async def heartbeat(self):
        """Хаб показує в панелі, що сервіс на зв'язку."""
        await self.event({"kind": "svc", "stt": self.stt, "version": VERSION, "start": self.started})
        self.started = False

    async def beat_loop(self):
        while True:
            await asyncio.sleep(60)
            if self.connected:
                await self.heartbeat()

    async def event(self, ev):
        try:
            await self.send({"t": "voice_event", "event": ev}, wait=False)
        except Exception:
            pass

    async def execute(self, res):
        """Виконати розібрану команду; → (ok, текст)."""
        errs, done = [], []
        for tgt in res["targets"]:
            if (self.states.get(tgt["key"]) or {}).get("online") is False:
                errs.append("%s: не на зв'язку" % tgt["name"])      # хаб прийняв би команду, але вона нікуди не дійде
                continue
            try:
                cmd = {"t": "switch", "key": tgt["key"], "on": res["on"], "comp": tgt.get("comp", -1)}
                if tgt.get("sig"):
                    cmd["sig"] = tgt["sig"]          # радіосигнал: натиснути «кнопку» (стану в нього немає)
                a = await self.send(cmd)
                if a.get("ok"):
                    done.append(tgt["name"])
                else:
                    errs.append("%s: %s" % (tgt["name"], a.get("error") or "помилка"))
            except Exception as e:
                errs.append("%s: %s" % (tgt["name"], e))
        verb = {True: "увімкнено", False: "вимкнено", None: "перемкнено"}[res["on"]]
        if errs:
            return False, "; ".join(errs)
        return True, verb + ": " + ", ".join(done)


# ------------------------------------------------------------------ розпізнавання
class Engines:
    def __init__(self, cfg):
        from vosk import Model, SetLogLevel
        SetLogLevel(-1)
        t0 = time.time()
        self.model = Model(cfg["vosk_model"])
        log.info("Vosk: модель за %.1f с", time.time() - t0)
        self.whisper = None
        self.whisper_name = cfg.get("whisper") or ""

    def recognizer(self):
        from vosk import KaldiRecognizer
        r = KaldiRecognizer(self.model, RATE)
        r.SetWords(True)
        return r

    def whisper_text(self, pcm: bytes) -> str:
        if not self.whisper_name:
            return ""
        if self.whisper is None:
            from faster_whisper import WhisperModel
            self.whisper = WhisperModel(self.whisper_name, device="cpu", compute_type="int8", cpu_threads=4)
        a = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768
        segs, _ = self.whisper.transcribe(a, language="uk", beam_size=1, vad_filter=False,
                                          condition_on_previous_text=False)
        return " ".join(s.text for s in segs).strip()


class Session:
    """Одна плата-«вухо»."""
    IDLE, HEARD, AWAIT, BUSY = "idle", "heard", "await", "busy"

    def __init__(self, svc, reader, writer):
        self.svc, self.reader, self.writer = svc, reader, writer
        self.info = {}
        self.rec = svc.engines.recognizer()
        self.state = self.IDLE
        self.deadline = 0
        self.fed = 0                                  # скільки семплів віддано Vosk
        self.ring = collections.deque()               # (початок у семплах, bytes) — останні ~20 с поданого звуку
        self.ring_len = 0
        self.pre = collections.deque(maxlen=25)       # ~0.8 с до початку мовлення (коли пропускаємо тишу)
        self.recording = None                         # перевірка звуку з панелі: {"left": семплів, "buf", "loud"}
        self.busy = 0.0                               # скільки часу пішло на Vosk (для журналу «Pi не встигає»)
        self.loss_ms = 0                              # скільки звуку втратила плата від старту (повідомляє сама)
        self.loss_info = {}                           # {"ovf_ms" — мікрофон, "drop_ms" — Wi-Fi, "rssi"}
        self.dropped = 0.0                            # скільки секунд звуку відкинуто через відставання
        self.noise = 300.0
        self.quiet = 0
        self.led_now = None
        self.ota = False
        self.pending_cfg = None
        self.replaced = False                         # плата підключилась заново — це з'єднання застаріле
        self.level = 0

    @property
    def name(self):
        return self.info.get("name") or self.info.get("id") or "плата"

    # Рядки для плати — компактний JSON без пробілів: прошивки до 1.0.87 шукали саме "led":"…"
    # (з пробілом команди світлодіода до плати не доходили)
    async def led(self, mode, **extra):
        if self.ota:          # під час оновлення в з'єднанні йде прошивка — нічого не вклинюємо
            return
        if mode == self.led_now and not extra:
            return
        self.led_now = mode
        try:
            self.writer.write((json.dumps(dict({"led": mode}, **extra), ensure_ascii=False, separators=(",", ":")) + "\n").encode())
            await self.writer.drain()
        except Exception:
            pass

    # ---- звук
    def keep(self, pcm):
        self.ring.append((self.fed, pcm))
        self.ring_len += len(pcm) // 2
        self.fed += len(pcm) // 2
        while self.ring_len > RATE * 20:
            s, b = self.ring.popleft()
            self.ring_len -= len(b) // 2

    def slice(self, t0, t1):
        a, b = int(t0 * RATE), int(t1 * RATE)
        out = bytearray()
        for s, pcm in self.ring:
            e = s + len(pcm) // 2
            if e <= a or s >= b:
                continue
            out += pcm[max(0, a - s) * 2:(min(e, b) - s) * 2]
        return bytes(out)

    def loud(self, pcm):
        """Простий детектор мовлення: гучність вища за рівень шуму."""
        x = np.frombuffer(pcm, np.int16).astype(np.float32)
        rms = float(np.sqrt(np.mean(x * x))) if len(x) else 0.0
        if rms < self.noise * 2:
            self.noise = 0.98 * self.noise + 0.02 * max(rms, 30.0)
        return rms > self.noise * 1.8 + 40     # м'якше: тихе мовлення здалеку теж іде в розпізнавач

    def measure(self, pcm):
        """Найгучніше за останні ~0.25 с, у відсотках (−60 дБ → 0 %, −10 дБ → 100 %)."""
        x = np.frombuffer(pcm, np.int16).astype(np.float32)
        if not len(x):
            return
        rms = float(np.sqrt(np.mean(x * x)))
        db = 20 * np.log10(max(rms, 1.0) / 32768)
        pct = int(max(0, min(100, (db + 60) * 2)))
        self.level = max(self.level, pct)

    async def audio(self, pcm):
        if self.svc.hub.watch_until > time.time():
            self.measure(pcm)
        is_loud = self.loud(pcm)
        if self.recording is not None:
            r = self.recording
            r["buf"] += pcm
            r["chunks"] += 1
            r["loud"] += 1 if is_loud else 0
            r["left"] -= len(pcm) // 2
            if r["left"] <= 0:
                self.recording = None
                asyncio.get_event_loop().create_task(self.svc.record_done(self, r))
        if self.svc.cfg.get("gate", True) and self.state == self.IDLE:
            if is_loud:
                self.quiet = 0
            else:
                self.quiet += len(pcm) // 2
            # ~3 с тиші — Vosk уже закінчив фразу; далі тишу пропускаємо, тримаючи коротку передісторію
            if self.quiet > RATE * 3:
                self.pre.append(pcm)
                return
            while self.pre:
                await self.feed(self.pre.popleft())
        await self.feed(pcm)

    async def feed(self, pcm):
        self.keep(pcm)
        t0 = time.monotonic()
        final = await asyncio.get_event_loop().run_in_executor(self.svc.vosk_pool, self.rec.AcceptWaveform, pcm)
        self.busy += time.monotonic() - t0
        if final:
            await self.on_final(json.loads(self.rec.Result()))
        else:
            p = json.loads(self.rec.PartialResult()).get("partial", "")
            if self.state == self.IDLE and p:
                has, _ = intents.split_wake(p, self.wake())
                if has:
                    self.state = self.HEARD
                    await self.led("listen")
        if self.state == self.AWAIT and time.time() > self.deadline:
            self.state = self.IDLE
            await self.led("idle")
            await self.svc.hub.event({"kind": "cmd", "sat": self.name, "text": "(тиша)", "ok": False, "info": "команду не почув"})

    def wake(self):
        return tuple(self.svc.hub.voice.get("wake") or intents.WAKE)

    async def on_final(self, j):
        text = j.get("text", "")
        ws = j.get("result") or []
        if self.state in (self.IDLE, self.HEARD):
            idx = next((i for i, w in enumerate(ws) if intents.is_wake(intents.norm(w["word"]), self.wake())), None)
            if idx is None:
                if self.state == self.HEARD:      # здалося
                    self.state = self.IDLE
                    await self.led("idle")
                return
            rest = [w for w in ws[idx + 1:] if intents.norm(w["word"]) not in intents.FILLER]
            if not rest:                       # сказали лише «Джарвіс» — чекаємо команду
                self.state = self.AWAIT
                self.deadline = time.time() + float(self.svc.cfg.get("listen_sec", 6))
                await self.led("listen")
                return
            t0, t1 = ws[idx]["end"], ws[-1]["end"] + 0.3
            await self.command(" ".join(w["word"] for w in ws[idx + 1:]), (t0, t1))
        elif self.state == self.AWAIT:
            if not text.strip():
                return
            has, rest = intents.split_wake(text, self.wake())
            t0 = ws[0]["start"] - 0.2 if ws else 0
            t1 = (ws[-1]["end"] + 0.3) if ws else 0
            await self.command(" ".join(rest), (max(0, t0), t1))

    async def command(self, text, span):
        self.state = self.BUSY
        await self.led("busy")
        hub = self.svc.hub
        v = hub.voice or {}
        res = intents.parse(text, hub.devices, hub.states, v.get("aliases") or [], auto=v.get("auto", True) is not False)
        heard = text
        if not res["ok"] and self.svc.engines.whisper_name:
            pcm = self.slice(*span)
            try:
                wt = await asyncio.get_event_loop().run_in_executor(self.svc.pool, self.svc.engines.whisper_text, pcm)
            except Exception as e:
                wt = ""
                log.warning("whisper: %s", e)
            if wt:
                r2 = intents.parse(wt, hub.devices, hub.states, v.get("aliases") or [], auto=v.get("auto", True) is not False)
                heard = "%s  (Whisper: %s)" % (text, wt)
                if r2["ok"]:
                    res = r2
        await self.finish(heard, res)

    async def finish(self, heard, res):
        hub = self.svc.hub
        if res["ok"]:
            if (hub.voice or {}).get("enabled", True) is False:
                ok, info = False, "голосове керування вимкнено в панелі"
            else:
                ok, info = await hub.execute(res)
        else:
            ok, info = False, res["error"]
        log.info("[%s] «%s» → %s %s", self.name, heard, "OK" if ok else "ПОМИЛКА", info)
        await self.led("ok" if ok else "err", text=info[:120])
        self.led_now = None
        await hub.event({"kind": "cmd", "sat": self.name, "text": heard, "ok": ok, "info": info})
        self.state = self.IDLE

    async def send_firmware(self, blob):
        import hashlib
        self.ota = True
        try:
            hdr = json.dumps({"ota": len(blob), "md5": hashlib.md5(blob).hexdigest()}, separators=(",", ":")) + "\n"
            self.writer.write(hdr.encode())
            for i in range(0, len(blob), 8192):
                self.writer.write(blob[i:i + 8192])
                await self.writer.drain()
        except Exception:
            self.ota = False
            raise

    async def ota_event(self, text, pct=None, done=None):
        hub = self.svc.hub
        await hub.event({"kind": "ota", "id": self.info.get("id"), "sat": self.name, "text": text, "pct": pct, "done": done})

    async def send_cfg(self, cfg):
        self.pending_cfg = dict(cfg)
        self.writer.write((json.dumps(dict({"cfg": 1}, **cfg), separators=(",", ":")) + "\n").encode())
        await self.writer.drain()

    async def ptt(self):
        """Кнопка на платі: слухати команду без слова «Джарвіс»."""
        if self.state in (self.IDLE, self.HEARD):
            self.state = self.AWAIT
            self.deadline = time.time() + float(self.svc.cfg.get("listen_sec", 6))
            self.quiet = 0
            await self.led("listen")

    async def process(self):
        """Обробка звуку окремо від читання: поки виконується команда чи думає Whisper, з'єднання з платою
        й далі читається (інакше буфер переповнювався, плата рвала зв'язок і блимала жовтим)."""
        stat_t, stat_audio = time.monotonic(), 0.0
        while True:
            pcm = await self.q.get()
            try:
                await self.audio(pcm)
            except Exception as e:
                log.warning("плата %s: обробка звуку: %s", self.name, e)
            await asyncio.sleep(0)            # дати циклу подій прочитати плату й хаб
            stat_audio += len(pcm) / 2 / RATE
            if time.monotonic() - stat_t > 60 and stat_audio > 0:
                load = self.busy / stat_audio
                if load > 0.8 or self.dropped:
                    log.warning("плата %s: розпізнавання займає %d%% реального часу%s", self.name, load * 100,
                                ", відкинуто %.1f с звуку — Pi не встигає" % self.dropped if self.dropped else "")
                stat_t, stat_audio, self.busy, self.dropped = time.monotonic(), 0.0, 0.0, 0.0

    def sat_event(self):
        """Що хаб показує про цю плату в «Стані» (шлеться при підключенні й після перезапуску хаба)."""
        j = self.info
        st = self.svc.seen.get(j.get("id")) or {"connects": 1, "reboots": 0}
        return {"kind": "sat", "id": j.get("id"), "name": self.name, "ip": j.get("ip"),
                "board": j.get("board") or "esp32s3", "led_pin": j.get("led_pin"), "led_count": j.get("led_count"),
                "bright": j.get("bright"), "gain": j.get("gain"), "reconnects": max(0, st["connects"] - 1),
                "reboots": st["reboots"], "drop": j.get("drop") or "", "fw": j.get("fw"), "online": True}

    def enqueue(self, data):
        # Pi не встигає: у спокої тримаємо не більше ~2 с (потрібне лише свіже), під час команди — ~13 с
        limit = 60 if self.state == self.IDLE and self.recording is None else 400
        while self.q.qsize() > limit:
            self.dropped += len(self.q.get_nowait()) / 2 / RATE
        self.q.put_nowait(data)

    async def run(self):
        peer = self.writer.get_extra_info("peername") or ("?",)
        self.q = asyncio.Queue()
        worker = asyncio.get_event_loop().create_task(self.process())
        try:
            while True:
                hdr = await asyncio.wait_for(self.reader.readexactly(3), 15)
                kind, n = hdr[0:1], struct.unpack("<H", hdr[1:3])[0]
                data = await self.reader.readexactly(n) if n else b""
                if kind == b"D":                   # стиснутий звук (IMA ADPCM, 4 біти) — розпакувати
                    data = adpcm.decode(data)
                    kind = b"A"
                if kind == b"A":
                    self.enqueue(data)
                elif kind == b"J":
                    j = json.loads(data.decode("utf-8", "replace"))
                    if "id" in j:
                        self.info = j
                        self.info["ip"] = peer[0]
                        # плата перепідключилась (перезапуск, обрив Wi-Fi): старе з'єднання вже мертве, але ще
                        # чекало б 15 с і потім оголосило б її «відключеною» — закриваємо його одразу й мовчки
                        for old in list(self.svc.sessions):
                            if old is not self and old.info.get("id") == j["id"]:
                                old.replaced = True
                                old.writer.close()
                        st = self.svc.seen.setdefault(j["id"], {"connects": 0, "reboots": 0, "up": None})
                        st["connects"] += 1
                        if st["up"] is not None and isinstance(j.get("up"), int) and j["up"] < 120 and st["connects"] > 1:
                            if st.pop("expected", False):
                                pass                  # перезапуск після оновлення чи зміни налаштувань — так і треба
                            else:
                                st["reboots"] += 1    # плата сама стартувала заново (живлення, збій)
                        st["up"] = j.get("up")
                        log.info("підключилась плата %s (%s, прошивка %s)", self.name, peer[0], j.get("fw"))
                        await self.svc.hub.event(self.sat_event())
                        self.led_now = None
                        await self.led("idle" if self.svc.hub.connected else "nohub")
                        # плата з 1.0.88 і новіше переходить на стиснений звук лише після цього рядка
                        self.writer.write(b'{"codec":"adpcm"}\n')
                        await self.writer.drain()
                    if j.get("ptt"):
                        await self.ptt()
                    if "loss_ms" in j:                # плата губить звук (мікрофон чи Wi-Fi не встигає)
                        self.loss_ms = int(j["loss_ms"] or 0)
                        self.loss_info = {k: j.get(k) for k in ("ovf_ms", "drop_ms", "rssi") if j.get(k) is not None}
                    if (j.get("cfg_ok") and j.get("restart")) or j.get("ota_ok"):
                        self.svc.seen.setdefault(self.info.get("id"), {"connects": 0, "reboots": 0, "up": None})["expected"] = True
                    if j.get("cfg_ok"):
                        await self.svc.hub.event({"kind": "cfg", "id": self.info.get("id"), "sat": self.name, "ok": True,
                                                  "text": "плата перезапускається з новими налаштуваннями" if j.get("restart")
                                                  else "налаштування збережено"})
                        if not j.get("restart") and self.pending_cfg:
                            self.info.update(self.pending_cfg)
                            await self.svc.hub.event(dict({"kind": "sat", "online": True, "name": self.name,
                                                           "ip": self.info.get("ip"), "board": self.info.get("board")},
                                                          **{k: self.info.get(k) for k in ("id", "fw", "led_pin", "led_count", "bright", "gain")}))
                    if "cfg_err" in j:
                        await self.svc.hub.event({"kind": "cfg", "id": self.info.get("id"), "sat": self.name, "ok": False,
                                                  "text": "плата не прийняла: %s" % j["cfg_err"]})
                    if "ota_pct" in j:
                        await self.ota_event("Оновлення прошивки… %d%%" % j["ota_pct"], j["ota_pct"])
                    if j.get("ota_ok"):
                        await self.ota_event("Прошивку оновлено, плата перезапускається", 100, True)
                    if "ota_err" in j:
                        self.ota = False
                        await self.ota_event("Оновлення не вдалося: %s" % j["ota_err"], None, False)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
            pass
        except Exception as e:
            log.warning("плата %s: %s", self.name, e)
        finally:
            worker.cancel()
            alive = any(o is not self and o.info.get("id") == self.info.get("id") for o in self.svc.sessions)
            if self.replaced or alive:
                pass                      # на місці цього з'єднання вже нове — плата на зв'язку
            elif self.info.get("id"):     # з'єднання, що так і не назвалося (сканер портів тощо), — не плата
                log.info("плата %s відключилась", self.name)
                await self.svc.hub.event({"kind": "sat", "id": self.info.get("id"), "name": self.name, "ip": peer[0], "online": False})
            self.writer.close()


class PiLed:
    """Три окремі світлодіоди в Pi (червоний, зелений, синій) — та сама індикація, що й на платі-«вусі»:
    синій — слухаю, синій блимає — виконую, зелений — готово, червоний ×3 — не зрозумів,
    короткий червоний раз на 3 с — немає хаба. Керування — утилітою pinctrl (є в Raspberry Pi OS)."""

    def __init__(self, pins, setter=None):
        self.pins = {"r": int(pins["red"]), "g": int(pins["green"]), "b": int(pins["blue"])}
        self.setter = setter or self.pinctrl
        self.mode, self.since = "idle", time.monotonic()
        self.state = {}
        self.task = None

    def __call__(self, mode):
        if mode == self.mode and mode not in ("ok", "err"):
            return
        self.mode, self.since = mode, time.monotonic()
        if self.task is None or self.task.done():
            self.task = asyncio.get_event_loop().create_task(self.loop())

    @staticmethod
    async def pinctrl(pin, on):
        p = await asyncio.create_subprocess_exec("pinctrl", "set", str(pin), "op", "dh" if on else "dl",
                                                 stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await p.wait()

    async def put(self, r, g, b):
        for k, v in (("r", r), ("g", g), ("b", b)):
            v = bool(v)
            if self.state.get(k) != v:
                self.state[k] = v
                try:
                    await self.setter(self.pins[k], v)
                except Exception as e:
                    log.warning("світлодіод Pi (GPIO%d): %s", self.pins[k], e)

    async def loop(self):
        while True:
            t, m = time.monotonic() - self.since, self.mode
            if m == "listen":
                await self.put(0, 0, 1)
            elif m == "busy":
                await self.put(0, 0, int(t * 4) % 2 == 0)
            elif m == "ok":
                if t >= 0.7:
                    self.mode = "idle"
                    continue
                await self.put(0, 1, 0)
            elif m == "err":
                if t >= 1.2:
                    self.mode = "idle"
                    continue
                await self.put(int(t / 0.2) % 2 == 0, 0, 0)
            elif m == "nohub":
                await self.put(t % 3 < 0.12, 0, 0)
            else:
                await self.put(0, 0, 0)
                if m == "idle":
                    return                    # нічого не світиться — цикл не потрібен до наступної зміни
            await asyncio.sleep(0.05)


class LocalWriter:
    """«З'єднання» мікрофона самої Pi: рядки для світлодіода йдуть на світлодіод Pi (якщо підключено)."""

    def __init__(self, led=None):
        self.led = led
        self.closed = False

    def write(self, data):
        if not self.led:
            return
        for line in data.decode("utf-8", "replace").splitlines():
            try:
                j = json.loads(line)
            except ValueError:
                continue
            if "led" in j:
                self.led(j["led"])

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    def get_extra_info(self, key, default=None):
        return ("127.0.0.1", 0)


def find_capture():
    """(ALSA-пристрій, назва) мікрофона, вставленого в Pi: USB-мікрофон, вебкамера, USB-звукова карта."""
    import re
    import subprocess
    try:
        out = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return None
    for num, cid, cname, dev in re.findall(r"card (\d+): (\S+) \[([^\]]*)\], device (\d+):", out):
        return "plughw:CARD=%s,DEV=%s" % (cid, dev), cname.strip()
    return None


class LocalSession(Session):
    """Мікрофон самої Pi як ще одне «вухо»: те саме «Джарвіс», команди, перевірка звуку, рівень."""

    def __init__(self, svc, cmd, card):
        super().__init__(svc, None, LocalWriter(svc.pi_led))
        self.cmd = cmd
        self.info = {"id": "pi-mic", "name": "Мікрофон Pi" + (" (%s)" % card if card else ""), "fw": VERSION,
                     "board": "pi", "ip": "127.0.0.1"}

    async def run(self):
        loop = asyncio.get_event_loop()
        self.q = asyncio.Queue()
        worker = loop.create_task(self.process())
        proc = await asyncio.create_subprocess_exec(*self.cmd, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL)
        log.info("мікрофон Pi: %s", self.name)
        await self.svc.hub.event(self.sat_event())
        await self.led("idle" if self.svc.hub.connected else "nohub")
        rest = b""
        try:
            while True:
                data = await proc.stdout.read(4096)
                if not data:
                    break
                data = rest + data
                n = len(data) // 1024 * 1024
                rest = data[n:]
                for i in range(0, n, 1024):
                    self.enqueue(data[i:i + 1024])
        finally:
            worker.cancel()
            if proc.returncode is None:
                proc.kill()
            log.info("мікрофон Pi відключено")
            await self.svc.hub.event({"kind": "sat", "id": "pi-mic", "name": self.name, "ip": "127.0.0.1",
                                      "board": "pi", "online": False})


class Camera:
    """USB-камера Pi: поки панель дивиться (cam_watch), ffmpeg дає 2 кадри JPEG на секунду."""

    def __init__(self, svc):
        self.svc = svc
        self.until = 0
        self.task = None

    def device(self):
        import glob
        import subprocess
        want = self.svc.cfg.get("camera", "auto")
        if want not in ("auto", "", None):
            return want
        try:     # вебкамера дає кілька /dev/video*; потрібен перший пристрій кожної камери
            out = subprocess.run(["v4l2-ctl", "--list-devices"], capture_output=True, text=True, timeout=5).stdout
            for block in out.split("\n\n"):
                lines = [l.strip() for l in block.splitlines()]
                if lines and "bcm2835" not in lines[0] and "rpi" not in lines[0].lower():
                    vids = [l for l in lines[1:] if l.startswith("/dev/video")]
                    if vids:
                        return vids[0]
        except Exception:
            pass
        vids = sorted(glob.glob("/dev/video*"))
        return vids[0] if vids else None

    fps = 5
    proc = None

    def watch(self, sec, fps=5):
        if self.svc.cfg.get("camera") == "off":
            return
        self.until = time.time() + min(60, sec)
        fps = max(1, min(10, int(fps)))
        if fps != self.fps:                 # інша частота — перезапустити ffmpeg з новим фільтром
            self.fps = fps
            if self.proc is not None and self.proc.returncode is None:
                self.restart = True
                self.proc.kill()
        if self.task is None or self.task.done():
            self.task = asyncio.get_event_loop().create_task(self.run())

    # як просити кадри в камери: спершу стиснені самою камерою (MJPEG) — у десятки разів менше даних по USB;
    # «сирі» YUYV на 640×480 часто не встигають, і ffmpeg доповнює неповний кадр нулями (зелена картинка)
    # (а коли кадри приходять неповними — це видно з попереджень ffmpeg — береться наступний режим)
    # MJPEG — без перекодування: кадри камери як є (лише Huffman-таблиці додаються, щоб браузер їх показав),
    # а обірвані кадри (USB не встиг, камера одночасно шле й звук) відкидаються — див. stream()
    MODES = (("mjpeg", "640x480", "30"), ("mjpeg", "320x240", "30"), ("yuyv422", "320x240", "10"),
             ("yuyv422", "640x480", "5"))
    restart = False

    async def run(self):
        test_cmd = self.svc.cfg.get("camera_cmd")       # для тестів — підставна «камера»
        if test_cmd:
            frames, err = await self.stream(test_cmd)
            if not frames:
                await self.svc.hub.event({"kind": "cam", "error": "камера не віддає картинку: %s" % (err or "немає кадрів")})
            return
        dev = self.device()
        if not dev:
            await self.svc.hub.event({"kind": "cam", "error": "камеру не знайдено — встав USB-камеру в Pi"})
            return
        modes = list(self.MODES)
        if getattr(self, "good_mode", None) in modes:      # що спрацювало минулого разу — першим
            modes.remove(self.good_mode)
            modes.insert(0, self.good_mode)
        err = ""
        i = 0
        while i < len(modes):
            fmt, size, rate = modes[i]
            cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-f", "v4l2", "-input_format", fmt,
                   "-framerate", rate, "-video_size", size, "-i", dev]
            if fmt == "mjpeg":
                cmd += ["-c:v", "copy", "-bsf:v", "mjpeg2jpeg", "-f", "mjpeg", "-"]
            else:
                cmd += ["-vf", "fps=%d" % self.fps, "-q:v", "6", "-f", "image2pipe", "-vcodec", "mjpeg", "-"]
            self.restart = False
            self.mode_text = "%s %s · %d к/с" % ("MJPEG" if fmt == "mjpeg" else "YUYV", size.replace("x", "×"), self.fps)
            await self.svc.hub.event({"kind": "cam", "info": self.mode_text})
            frames, err = await self.stream(cmd)
            if self.restart and time.time() < self.until:
                continue                            # змінили частоту — той самий режим ще раз
            if frames:
                if self.good_mode != (fmt, size, rate):
                    log.info("камера %s: %s %s", dev, fmt, size)
                self.good_mode = (fmt, size, rate)
                return
            log.info("камера %s: %s %s не підходить (%s)", dev, fmt, size, err)
            if time.time() >= self.until:
                return
            i += 1
        await self.svc.hub.event({"kind": "cam", "error": "камера не віддає картинку: %s" % (err or "немає кадрів")})

    good_mode = None

    @staticmethod
    def jpeg_ok(jpg):
        """Цілий кадр: закінчується маркером EOI і (якщо є Pillow) повністю розпаковується."""
        jpg = jpg.rstrip(b"\x00")
        if len(jpg) < 1500 or not jpg.endswith(b"\xff\xd9"):
            return False
        try:
            from PIL import Image
        except ImportError:
            return True
        import io
        try:
            Image.open(io.BytesIO(jpg)).load()
            return True
        except Exception:
            return False

    async def stream(self, cmd):
        if "-c:v" in cmd and cmd[cmd.index("-c:v") + 1] == "copy":
            return await self.stream_copy(cmd)
        return await self.stream_encoded(cmd)

    async def stream_copy(self, cmd):
        """MJPEG прямо з камери: ділимо потік за початками кадрів, шлемо лише цілі кадри (не частіше fps).
        → (скільки цілих кадрів, причина). Якщо майже всі кадри обірвані — режим не годиться."""
        try:
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.DEVNULL)
        except FileNotFoundError:
            return 0, "немає ffmpeg — онови хаб, він доставить"
        import base64
        self.proc = proc
        buf, last, good, bad, checked = b"", 0.0, 0, 0, 0
        stat_t, stat_good, stat_bad = time.monotonic(), 0, 0
        SOI = b"\xff\xd8\xff"
        try:
            while time.time() < self.until:
                try:
                    data = await asyncio.wait_for(proc.stdout.read(131072), 8)
                except asyncio.TimeoutError:
                    data = None
                if not data:
                    return good, ("камера перестала віддавати кадри" if good else "немає кадрів")
                buf += data
                while True:
                    a = buf.find(SOI)
                    b = buf.find(SOI, a + 3) if a >= 0 else -1
                    if a < 0 or b < 0:
                        buf = buf[a:] if a >= 0 else b""
                        break
                    jpg, buf = buf[a:b], buf[b:]
                    if time.monotonic() - last < 0.9 / self.fps:
                        continue                    # цей кадр не потрібен (частота) — навіть не перевіряємо
                    checked += 1
                    if not self.jpeg_ok(jpg):
                        bad += 1
                        stat_bad += 1
                        # перші ~40 перевірених — майже всі обірвані: цей розмір USB не тягне, пробуємо менший
                        if checked >= 40 and good * 5 < checked:
                            return 0, "%d%% кадрів обірвані" % (100 * bad // checked)
                        continue
                    good += 1
                    stat_good += 1
                    last = time.monotonic()
                    await self.svc.hub.event({"kind": "cam", "jpg": base64.b64encode(jpg.rstrip(b"\x00")).decode()})
                if time.monotonic() - stat_t > 5:
                    total = stat_good + stat_bad
                    if stat_bad and total:
                        pct = 100 * stat_bad // total
                        await self.svc.hub.event({"kind": "cam", "info": "%s · відкинуто %d%% обірваних кадрів%s" % (
                            self.mode_text, pct, " — спробуй інший USB-порт (синій, USB 3)" if pct >= 30 else "")})
                    stat_t, stat_good, stat_bad = time.monotonic(), 0, 0
            return good, ""
        finally:
            if proc.returncode is None:
                proc.kill()
            self.proc = None

    mode_text = ""

    async def stream_encoded(self, cmd):
        """Читати JPEG-кадри з ffmpeg і слати панелі (не частіше 2 на с), поки панель дивиться.
        → (скільки кадрів було, текст помилки ffmpeg)."""
        try:
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE)
        except FileNotFoundError:
            return 0, "немає ffmpeg — онови хаб, він доставить"
        import base64
        self.proc = proc
        buf, last, frames, err = b"", 0.0, 0, ""
        broken = []                       # попередження ffmpeg про неповні/пошкоджені кадри

        async def read_err():
            while True:
                line = await proc.stderr.readline()
                if not line:
                    return
                t = line.decode("utf-8", "replace").strip()
                low = t.lower()
                if "dequeued v4l2 buffer contains" in low or "corrupt" in low or "overread" in low or "error while decoding" in low:
                    broken.append(t)
                elif t:
                    self.last_err = t
        errt = asyncio.get_event_loop().create_task(read_err())
        self.last_err = ""
        try:
            while time.time() < self.until:
                try:
                    data = await asyncio.wait_for(proc.stdout.read(65536), 8)
                except asyncio.TimeoutError:
                    data = None
                if not data:
                    await asyncio.sleep(0.3)
                    err = self.last_err
                    break
                # неповні кадри (камера/USB не встигає) — такий режим не годиться, пробуємо наступний
                if len(broken) >= 3 and frames <= 30:
                    err = "неповні кадри: " + broken[-1][:120]
                    frames = 0
                    break
                buf += data
                while True:
                    a = buf.find(b"\xff\xd8")
                    b = buf.find(b"\xff\xd9", a + 2) if a >= 0 else -1
                    if a < 0 or b < 0:
                        buf = buf[a:] if a >= 0 else b""
                        break
                    jpg, buf = buf[a:b + 2], buf[b + 2:]
                    frames += 1
                    if time.monotonic() - last >= 0.9 / self.fps:
                        last = time.monotonic()
                        await self.svc.hub.event({"kind": "cam", "jpg": base64.b64encode(jpg).decode()})
        finally:
            if proc.returncode is None:
                proc.kill()
            errt.cancel()
            self.proc = None
        return frames, err


class Service:
    def __init__(self, cfg):
        self.cfg = cfg
        self.hub = HubLink(cfg["hub"])
        self.hub.on_test = self.test_phrase
        self.hub.on_ota = self.update_board
        self.hub.on_audio = self.panel_audio
        self.hub.on_cfg = self.board_cfg
        self.hub.on_record = self.record_start
        self.hub.on_cam = lambda sec, fps=5: self.camera.watch(sec, fps)
        self.hub.on_connect = self.announce
        self.engines = Engines(cfg)
        self.hub.stt = "Vosk" + (" + Whisper " + self.engines.whisper_name if self.engines.whisper_name else "")
        from concurrent.futures import ThreadPoolExecutor
        self.pool = ThreadPoolExecutor(1)
        self.vosk_pool = ThreadPoolExecutor(4)   # розпізнавання потоку плат — не в циклі подій
        self.sessions = set()
        pins = cfg.get("pi_led")
        import shutil
        # світлодіоди самої Pi — якщо задані піни і є pinctrl (Raspberry Pi OS); у тестах — підставні
        self.pi_led = PiLed(pins) if isinstance(pins, dict) and shutil.which("pinctrl") else None
        self.camera = Camera(self)
        self.seen = {}          # id плати -> {"connects", "reboots", "up"}: скільки разів підключалась і перезапускалась

    async def test_phrase(self, text):
        """Фраза з панелі («Перевірити»): виконати, як ніби її сказали після «Джарвіс»."""
        _, rest = intents.split_wake(text, tuple(self.hub.voice.get("wake") or intents.WAKE))
        res = intents.parse(" ".join(rest), self.hub.devices, self.hub.states, self.hub.voice.get("aliases") or [],
                            auto=self.hub.voice.get("auto", True) is not False)
        if res["ok"]:
            ok, info = await self.hub.execute(res)
        else:
            ok, info = False, res["error"]
        for s in list(self.sessions):
            await s.led("ok" if ok else "err", text=info[:120])
            s.led_now = None
        await self.hub.event({"kind": "cmd", "sat": "панель", "text": text, "ok": ok, "info": info})

    def recognize(self, pcm: bytes) -> str:
        """Розпізнати цілий запис (Vosk)."""
        r = self.engines.recognizer()
        for i in range(0, len(pcm), 8000):
            r.AcceptWaveform(pcm[i:i + 8000])
        return json.loads(r.FinalResult()).get("text", "")

    async def panel_audio(self, m):
        """Кнопка мікрофона в панелі: команда без слова «Джарвіс» (можна й з ним)."""
        import base64
        req = m.get("req") or ""
        hub, v = self.hub, self.hub.voice or {}
        loop = asyncio.get_event_loop()
        try:
            pcm = base64.b64decode(m.get("pcm") or "")
            text = await loop.run_in_executor(self.pool, self.recognize, pcm)
        except Exception as e:
            log.warning("мікрофон панелі: %s", e)
            text = ""
        heard = text
        aliases, auto = v.get("aliases") or [], v.get("auto", True) is not False
        _, rest = intents.split_wake(text, tuple(v.get("wake") or intents.WAKE))
        res = intents.parse(" ".join(rest), hub.devices, hub.states, aliases, auto=auto) if text else             {"ok": False, "error": "нічого не почув"}
        if not res["ok"] and self.engines.whisper_name and pcm:
            try:
                wt = await loop.run_in_executor(self.pool, self.engines.whisper_text, pcm)
            except Exception as e:
                wt = ""
                log.warning("whisper: %s", e)
            if wt:
                _, rest2 = intents.split_wake(wt, tuple(v.get("wake") or intents.WAKE))
                r2 = intents.parse(" ".join(rest2), hub.devices, hub.states, aliases, auto=auto)
                heard = "%s  (Whisper: %s)" % (text, wt) if text else wt
                if r2["ok"]:
                    res = r2
        if res["ok"]:
            if v.get("enabled", True) is False:
                ok, info = False, "голосове керування вимкнено в панелі"
            else:
                ok, info = await hub.execute(res)
        else:
            ok, info = False, res["error"]
        log.info("[мікрофон панелі] «%s» → %s %s", heard, "OK" if ok else "ПОМИЛКА", info)
        await hub.event({"kind": "cmd", "sat": "панель · мікрофон", "text": heard or "(тиша)", "ok": ok, "info": info, "req": req})

    async def record_start(self, m):
        s = next((x for x in self.sessions if x.info.get("id") == m.get("sat")), None)
        if s is None:
            return
        sec = max(2.0, min(8.0, float(m.get("sec") or 5)))
        s.recording = {"left": int(sec * RATE), "buf": bytearray(), "loud": 0, "chunks": 0, "loss0": s.loss_ms,
                       "drop0": s.loss_info.get("drop_ms", 0)}
        await self.hub.event({"kind": "rec", "id": s.info.get("id"), "sat": s.name, "state": "recording", "sec": sec})

    def analyze(self, pcm: bytes, loud_pct: int):
        """Що почув Vosk у записі + цифри звуку."""
        x = np.frombuffer(pcm, np.int16).astype(np.float32)
        db = lambda v: round(20 * float(np.log10(max(float(v), 1.0) / 32768)), 1)
        peak = float(np.max(np.abs(x))) if len(x) else 0.0
        frames = x[: len(x) // 320 * 320].reshape(-1, 320) if len(x) >= 320 else x.reshape(1, -1)
        frms = np.sqrt(np.mean(frames * frames, axis=1)) if frames.size else np.array([0.0])
        text = self.recognize(pcm)
        has_wake, rest = intents.split_wake(text, tuple(self.hub.voice.get("wake") or intents.WAKE))
        # ознаки неправильного формату звуку з плати:
        #  zero_pct — частка нульових семплів (через один нуль → плата віддає два канали замість одного);
        #  alt_db — різниця гучності парних і непарних семплів;
        #  hf_pct — частка енергії вище 4 кГц (у мовленні зазвичай < 15 %; багато — шум/зсув бітів чи інша частота)
        even, odd = x[0::2], x[1::2]
        rms = lambda a: float(np.sqrt(np.mean(a * a))) if len(a) else 0.0
        spec = np.abs(np.fft.rfft(x - np.mean(x))) ** 2 if len(x) else np.array([0.0])
        freqs = np.fft.rfftfreq(len(x), 1 / RATE) if len(x) else np.array([0.0])
        hf = float(np.sum(spec[freqs > 4000]) / max(float(np.sum(spec)), 1e-9))
        return {"text": text, "wake": has_wake, "peak_db": db(peak), "speech_db": db(np.percentile(frms, 95)),
                "noise_db": db(np.percentile(frms, 10)), "clip_pct": round(100 * float(np.mean(np.abs(x) >= 32000)), 2),
                "dc": round(float(np.mean(x)), 1), "loud_pct": loud_pct,
                "zero_pct": round(100 * float(np.mean(x == 0)), 1),
                "alt_db": round(20 * np.log10(max(rms(even), 1.0) / max(rms(odd), 1.0)), 1),
                "hf_pct": round(100 * hf, 1)}

    async def record_done(self, s, r):
        import base64, io, wave
        pcm = bytes(r["buf"])
        try:
            info = await asyncio.get_event_loop().run_in_executor(self.pool, self.analyze, pcm,
                                                                   int(100 * r["loud"] / max(1, r["chunks"])))
        except Exception as e:
            info = {"error": str(e)}
        await asyncio.sleep(2.5)                      # плата шле лічильник втрат раз на 2 с
        info["lost_ms"] = max(0, s.loss_ms - r["loss0"])
        info["wifi_lost_ms"] = max(0, (s.loss_info.get("drop_ms") or 0) - r["drop0"])   # з них — через слабкий Wi-Fi
        info["rssi"] = s.loss_info.get("rssi") or s.info.get("rssi")
        bio = io.BytesIO()
        with wave.open(bio, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(pcm)
        log.info("[%s] перевірка звуку: %s", s.name, {k: v for k, v in info.items()})
        await self.hub.event(dict({"kind": "rec", "id": s.info.get("id"), "sat": s.name, "state": "done",
                                   "wav": base64.b64encode(bio.getvalue()).decode()}, **info))

    async def board_cfg(self, m):
        s = next((x for x in self.sessions if x.info.get("id") == m.get("sat")), None)
        if s is None or s.ota:
            return
        try:
            await s.send_cfg(m.get("cfg") or {})
        except Exception as e:
            await self.hub.event({"kind": "cfg", "id": s.info.get("id"), "sat": s.name, "ok": False, "text": str(e)})

    async def update_board(self, m):
        s = next((x for x in self.sessions if x.info.get("id") == m.get("sat")), None)
        if s is None:
            return
        try:
            await s.ota_event("Завантажую прошивку з хаба…", 0)
            blob = await self.hub.firmware(m.get("board") or "voice-esp32s3", "ota")
            if len(blob) < 100000 or blob[0] != 0xE9:
                raise IOError("отримано не прошивку")
            await s.ota_event("Надсилаю на плату (%d КБ)…" % (len(blob) // 1024), 5)
            await s.send_firmware(blob)
            log.info("прошивку (%d Б) надіслано на %s", len(blob), s.name)
        except Exception as e:
            log.warning("оновлення %s: %s", s.name, e)
            await s.ota_event("Оновлення не вдалося: %s" % e, None, False)

    async def client(self, reader, writer):
        s = Session(self, reader, writer)
        self.sessions.add(s)
        try:
            await s.run()
        finally:
            self.sessions.discard(s)

    async def announce(self):
        """Після (пере)під'єднання до хаба: хаб тримає список плат у пам'яті, тож після його перезапуску
        плати, які весь час були підключені до сервісу, інакше зникли б з «Стану»."""
        for s in list(self.sessions):
            if s.info.get("id") and not s.replaced:
                await self.hub.event(s.sat_event())

    async def local_mic_loop(self):
        """Мікрофон, вставлений у саму Pi: підхоплюється сам (і після перепідключення USB)."""
        said = False
        while True:
            want = self.cfg.get("local_mic", "auto")
            cmd = self.cfg.get("local_mic_cmd")          # для тестів — підставний «мікрофон»
            card = ""
            if not cmd and want != "off":
                found = find_capture() if want == "auto" else (want, want)
                if found:
                    dev, card = found
                    cmd = ["arecord", "-q", "-D", dev, "-f", "S16_LE", "-r", str(RATE), "-c", "1", "-t", "raw"]
                elif not said:
                    log.info("мікрофона в Pi немає (USB-мікрофон, вебкамера чи USB-звукова карта підхопляться самі)")
                    said = True
            if cmd and want != "off":
                said = False
                s = LocalSession(self, cmd, card)
                self.sessions.add(s)
                try:
                    await s.run()
                except Exception as e:
                    log.warning("мікрофон Pi: %s", e)
                finally:
                    self.sessions.discard(s)
            await asyncio.sleep(10)

    async def level_loop(self):
        """Рівень звуку плат для панелі — 4 рази на секунду, лише поки її вкладка «Голос» відкрита."""
        while True:
            await asyncio.sleep(0.25)
            if self.hub.watch_until < time.time() or not self.hub.connected:
                continue
            levels = {}
            for s in list(self.sessions):
                if s.info.get("id"):
                    levels[s.info["id"]] = s.level
                    s.level = 0
            if levels:
                await self.hub.event({"kind": "level", "levels": levels})

    async def watch_hub(self):
        """Плата показує, коли хаб недоступний (команди тоді не виконаються)."""
        was, down_since = None, None
        while True:
            now = self.hub.connected
            if not now:
                down_since = down_since or time.time()
                now = time.time() - down_since < 5      # коротке перепідключення до хаба не показуємо
            else:
                down_since = None
            if now != was:
                for s in list(self.sessions):
                    if s.state == Session.IDLE:
                        await s.led("idle" if now else "nohub")
                was = now
            await asyncio.sleep(1)

    async def main(self):
        loop = asyncio.get_event_loop()
        loop.create_task(self.hub.run())
        loop.create_task(self.watch_hub())
        loop.create_task(self.hub.beat_loop())
        loop.create_task(self.level_loop())
        loop.create_task(self.local_mic_loop())
        server = await asyncio.start_server(self.client, "0.0.0.0", int(self.cfg["port"]))
        log.info("голосовий сервіс слухає :%d", self.cfg["port"])
        async with server:
            await server.serve_forever()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config()
    asyncio.run(Service(cfg).main())


if __name__ == "__main__":
    main()
