#!/usr/bin/env python3
"""
IoT Devices — домашній хаб на Raspberry Pi.

Тримає зв'язок з усіма пристроями й віддає їхній стан додатку миттєво:
  * розетки Tuya — постійне локальне з'єднання (tinytuya), зміни приходять одразу;
  * плати ESP — локальний HTTP API (опитування раз на 2 с, команди напряму);
  * інвертор SmartESS — хмара DessMonitor раз на хвилину.
Додаток підключається:
  * вдома — напряму ws://<pi>:8380/ws?token=…
  * поза домом — через ретранслятор Cloudflare Worker (wss://iot-hub.<акаунт>.workers.dev/app?token=…),
    до якого хаб сам тримає з'єднання.

Протокол (JSON-повідомлення):
  хаб → додаток: {"t":"hello","name","version","keys":[…]}, {"t":"snapshot","states":{key: state}},
                 {"t":"state","key","state"}, {"t":"ack","id","ok","error"}
  додаток → хаб: {"t":"sync","devices":[…],"inverter":{…}}, {"t":"cmd","id","key","dps"|"esp"}, {"t":"get"}
"""
import asyncio
import hashlib
import json
import logging
import os
import select
import socket
import threading
import time
import urllib.parse

import sys

import aiohttp
import yarl
from aiohttp import web

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

VERSION = "1.0"
log = logging.getLogger("iothub")

CONFIG_PATH = os.environ.get("IOTHUB_CONFIG", "/etc/iot-hub/config.json")
PORT = int(os.environ.get("IOTHUB_PORT", "8380"))


def lan_ip() -> str:
    """IP Pi в домашній мережі — щоб удома додаток підключався напряму."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return ""


def now_ms() -> int:
    return int(time.time() * 1000)


class Config:
    """Налаштування хаба: токен, адреса ретранслятора і пристрої, які надіслав додаток."""

    def __init__(self, path: str):
        self.path = path
        self.data = {}
        # основний файл, а якщо він пошкоджений (вимкнули живлення під час запису) — резервна копія
        for p in (path, path + ".bak"):
            try:
                with open(p) as f:
                    d = json.load(f)
                if isinstance(d, dict) and d.get("token"):
                    self.data = d
                    if p != path:
                        logging.warning("config: %s пошкоджено, відновлено з резервної копії", path)
                        self._keep_broken()
                        self.save()
                    break
            except FileNotFoundError:
                continue
            except (ValueError, OSError) as e:
                logging.warning("config: %s не читається: %s", p, e)
        if not self.data and os.path.exists(path):
            self._keep_broken()
        if not self.data.get("token"):
            self.data["token"] = hashlib.sha256(os.urandom(32)).hexdigest()[:32]
            self.save()

    @property
    def token(self) -> str:
        return self.data["token"]

    @property
    def relay(self) -> str:
        return self.data.get("relay", "")

    @property
    def name(self) -> str:
        return self.data.get("name") or socket.gethostname()

    def _keep_broken(self):
        try:
            if os.path.getsize(self.path) > 0:
                os.replace(self.path, self.path + ".broken-%d" % int(time.time()))
        except OSError:
            pass

    def save(self):
        """Надійний запис: тимчасовий файл → fsync → попередня версія в .bak → заміна → fsync теки.
        Так раптове вимкнення живлення не лишить порожній файл."""
        d = os.path.dirname(self.path) or "."
        os.makedirs(d, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)  # тут local key розеток і ключі плат
        try:
            if os.path.getsize(self.path) > 0:
                with open(self.path, "rb") as src:
                    old = src.read()
                json.loads(old)              # у резерв — лише цілий файл
                with open(self.path + ".bak", "wb") as b:
                    b.write(old)
                    b.flush()
                    os.fsync(b.fileno())
                os.chmod(self.path + ".bak", 0o600)
        except (OSError, ValueError):
            pass
        os.replace(tmp, self.path)
        try:
            fd = os.open(d, os.O_RDONLY)
            os.fsync(fd)
            os.close(fd)
        except OSError:
            pass


# ---------------------------------------------------------------- Tuya

class SoftClose(IOError):
    """Розетка закрила з'єднання — перепідключаємось одразу, це не збій."""


class TuyaWorker:
    """Одна розетка: постійне з'єднання в окремому потоці, події — в asyncio."""

    def __init__(self, hub: "Hub", cfg: dict):
        self.hub = hub
        self.cfg = cfg
        self.key = cfg["key"]
        self.state = {"kind": "tuya", "online": False, "dps": {}, "at": 0}
        self.cmds = []
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.wake_r, self.wake_w = os.pipe()
        os.set_blocking(self.wake_r, False)
        self.thread = threading.Thread(target=self.run, name="tuya-" + self.key, daemon=True)
        self.thread.start()

    def command(self, dps: dict):
        with self.lock:
            self.cmds.append((dps, time.time()))
            # одразу показуємо новий стан у додатку й панелі; розетка підтвердить своїм повідомленням
            self.state["dps"].update({str(k): v for k, v in dps.items()})
        self.publish()
        try:
            os.write(self.wake_w, b"x")   # будимо потік, щоб команда пішла одразу
        except OSError:
            pass

    def _sent(self, t0):
        log.info("tuya %s: command sent in %d ms", self.key, (time.time() - t0) * 1000)

    def publish(self, **changes):
        self.state.update(changes)
        self.state["at"] = now_ms()
        self.hub.emit_threadsafe(self.key, dict(self.state, dps=dict(self.state["dps"])))

    def _device(self, ip):
        import tinytuya
        ver = self.cfg.get("version") or "3.3"
        try:
            ver_f = float(ver)
        except ValueError:
            ver_f = 3.3
        host, _, port = ip.partition(":")   # "ip:порт" — для тестів
        d = tinytuya.OutletDevice(self.cfg["deviceId"], host, self.cfg["localKey"], version=ver_f,
                                  port=int(port or 6668), connection_retry_limit=1, connection_retry_delay=1)
        d.set_socketPersistent(True)
        d.set_socketTimeout(5)
        d.set_socketRetryLimit(1)
        return d

    def _find_ip(self):
        import tinytuya
        try:
            r = tinytuya.find_device(self.cfg["deviceId"])
            ip = r.get("ip") if isinstance(r, dict) else None
            if ip:
                log.info("tuya %s found at %s", self.key, ip)
                self.cfg["ip"] = ip
                if r.get("version"):
                    self.cfg["version"] = str(r["version"])
                self.hub.remember_ip(self.key, ip, self.cfg.get("version"))
            return ip
        except Exception as e:
            log.debug("find_device failed: %s", e)
            return None

    def run_shared(self):
        """Розеткою керує ще й плата ESP: з'єднуємося ненадовго, щоб не займати її єдине з'єднання."""
        while not self.stop.is_set():
            ip = self.cfg.get("ip") or self._find_ip()
            try:
                if not ip:
                    raise IOError("Розетку не знайдено в мережі")
                d = self._device(ip)
                d.set_socketPersistent(False)
                with self.lock:
                    cmds, self.cmds = self.cmds, []
                for dps, t0 in cmds:
                    d.set_multiple_values({str(k): v for k, v in dps.items()}, nowait=True)
                    self._sent(t0)
                if cmds:
                    self.publish(online=True, error=None)
                st = d.status()
                if not st or "dps" not in st:
                    raise IOError((st or {}).get("Error", "немає відповіді"))
                self.state["dps"].update(st["dps"])
                self.publish(online=True, error=None)
            except Exception as e:
                self.publish(online=False, error=str(e))
            r, _, _ = select.select([self.wake_r], [], [], 10)
            if r:
                try:
                    os.read(self.wake_r, 64)
                except OSError:
                    pass

    def run(self):
        if self.cfg.get("shared"):
            return self.run_shared()
        fails = 0
        while not self.stop.is_set():
            ip = self.cfg.get("ip") or self._find_ip()
            if not ip:
                self.publish(online=False, error="Розетку не знайдено в мережі")
                self.stop.wait(30)
                continue
            try:
                d = self._device(ip)
                st = d.status()
                if not st or "Error" in st or "dps" not in st:
                    raise IOError((st or {}).get("Error", "немає відповіді"))
                fails = 0
                self.publish(online=True, error=None, dps=dict(st["dps"]))
                last_hb = time.time()
                last_refresh = 0.0
                while not self.stop.is_set():
                    with self.lock:
                        cmds, self.cmds = self.cmds, []
                    if cmds and getattr(d, "socket", None) is None:
                        with self.lock:
                            self.cmds[:0] = cmds   # з'єднання вже закрите — надішлемо одразу після перепідключення
                        raise SoftClose("з'єднання закрито")
                    for i, (dps, t0) in enumerate(cmds):
                        # не чекаємо відповіді (до 5 с у частини розеток) — вона прийде через receive() нижче
                        try:
                            d.set_multiple_values({str(k): v for k, v in dps.items()}, nowait=True)
                        except Exception:
                            with self.lock:
                                self.cmds[:0] = cmds[i:]
                            raise
                        self._sent(t0)
                    if time.time() - last_hb > 9:
                        d.heartbeat(nowait=True)
                        last_hb = time.time()
                    if time.time() - last_refresh > 10:
                        # потужність/напругу частина розеток надсилає лише після запиту оновлення
                        try:
                            d.updatedps(self.cfg.get("measured") or [18, 19, 20], nowait=True)
                        except Exception:
                            pass
                        last_refresh = time.time()
                    # чекаємо або даних від розетки, або команди (через pipe) — без затримок
                    sock = getattr(d, "socket", None)
                    if sock is None:
                        raise SoftClose("з'єднання закрито")
                    r, _, _ = select.select([sock, self.wake_r], [], [], 1.0)
                    if self.wake_r in r:
                        try:
                            os.read(self.wake_r, 64)
                        except OSError:
                            pass
                    if sock not in r:
                        continue
                    data = d.receive()
                    if data and "dps" in data:
                        self.state["dps"].update(data["dps"])
                        self.publish(online=True, error=None)
                    elif data and "Error" in data and data.get("Err") not in ("904",):
                        # 904 — «нічого не прийшло», це нормально
                        if data.get("Err") in ("901", "905", "914"):
                            raise IOError(data["Error"])
            except SoftClose as e:
                # розетка просто закрила з'єднання: одразу знову, стан «онлайн» не чіпаємо
                log.debug("tuya %s: %s", self.key, e)
                self.stop.wait(0.2)
            except Exception as e:
                fails += 1
                log.info("tuya %s: %s", self.key, e)
                self.publish(online=False, error=str(e))
                if fails >= 3:
                    self.cfg["ip"] = ""   # можливо, змінилась IP — шукаємо заново
                    fails = 0
                # пауза перед новою спробою, але команда з додатка перериває її — пробуємо одразу
                with self.lock:
                    pending = bool(self.cmds)
                if not pending:
                    r, _, _ = select.select([self.wake_r], [], [], 1 if fails == 1 else min(30, 3 * fails))
                    if r:
                        try:
                            os.read(self.wake_r, 64)
                        except OSError:
                            pass


# ---------------------------------------------------------------- ESP

class EspWorker:
    def __init__(self, hub: "Hub", cfg: dict):
        self.hub = hub
        self.cfg = cfg
        self.key = cfg["key"]
        self.state = {"kind": "esp", "online": False, "state": None, "at": 0}
        self.task = asyncio.get_event_loop().create_task(self.run())
        self.last_json = None
        self.kick = asyncio.Event()
        self.mqtt_at = 0.0          # коли востаннє прийшов стан по MQTT
        self.provisioned = False

    def on_mqtt_state(self, j: dict):
        """Плата сама надіслала стан на брокер Pi — миттєво, без опитування."""
        self.mqtt_at = time.time()
        txt = json.dumps(j, sort_keys=True)
        if txt != self.last_json or not self.state["online"]:
            self.last_json = txt
            self.state.update(online=True, state=j, error=None, at=now_ms(), via="mqtt")
            self.hub.emit(self.key, dict(self.state))

    def on_mqtt_offline(self):
        self.mqtt_at = 0
        self.kick.set()   # перевірити через HTTP

    async def provision(self, s):
        """Додати плату брокер Pi як основний (хмарний лишається резервом), якщо ще не налаштовано."""
        mq = self.hub.cfg.data.get("mqtt") or {}
        ip = lan_ip()
        if not mq or not ip or not self.cfg.get("apiKey"):
            return
        try:
            async with s.get(self.base() + "/api/info", headers=self.headers()) as r:
                info = await r.json(content_type=None)
            if "mqttLocal" not in info:
                # стара прошивка знає лише один брокер — не забираємо в неї хмарний резерв;
                # Pi опитує таку плату напряму по Wi-Fi
                self.provisioned = True
                log.info("esp %s: old firmware, keeping its cloud broker (update firmware for instant updates)", self.key)
                return
            if info.get("mqttLocal") == ip and mq.get("pass") and self.hub.cfg.data.get("mqttSent", {}).get(self.key) == hashlib.sha256(mq["pass"].encode()).hexdigest()[:12]:
                self.provisioned = True
                return
            # брокер Pi — основний, хмарний на платі лишається резервом
            body = {"slot": "local", "host": ip, "port": mq.get("port", 1883), "user": mq.get("user", ""), "pass": mq.get("pass", "")}
            async with s.post(self.base() + "/api/mqtt", headers=self.headers(), json=body) as r:
                if r.status < 300:
                    self.provisioned = True
                    # запам'ятати, з яким паролем налаштовано плату (пароль брокера міг змінитися)
                    self.hub.cfg.data.setdefault("mqttSent", {})[self.key] = hashlib.sha256((mq.get("pass") or "").encode()).hexdigest()[:12]
                    self.hub.cfg.save()
                    log.info("esp %s now reports to the Pi broker", self.key)
        except Exception as e:
            log.info("esp %s provisioning: %s", self.key, e)

    def base(self):
        return "http://%s" % self.cfg["ip"]

    def headers(self):
        return {"X-Key": self.cfg.get("apiKey", "")}

    async def run(self):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as s:
            self.session = s
            while True:
                # поки плата сама шле стан по MQTT — HTTP лише зрідка, для перевірки
                if time.time() - self.mqtt_at < 90:
                    self.kick.clear()
                    try:
                        await asyncio.wait_for(self.kick.wait(), 30)
                    except asyncio.TimeoutError:
                        pass
                    if time.time() - self.mqtt_at < 90:
                        continue
                try:
                    async with s.get(self.base() + "/api/state", headers=self.headers()) as r:
                        if r.status == 401:
                            raise IOError("Плата не прийняла ключ доступу")
                        j = await r.json(content_type=None)
                    txt = json.dumps(j, sort_keys=True)
                    if txt != self.last_json or not self.state["online"]:
                        self.last_json = txt
                        self.state.update(online=True, state=j, error=None, at=now_ms(), via="http")
                        self.hub.emit(self.key, dict(self.state))
                    if not self.provisioned:
                        await self.provision(s)
                    delay = 2
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    if self.state["online"] or self.state.get("error") != str(e):
                        self.state.update(online=False, error=str(e) or "немає відповіді", at=now_ms())
                        self.hub.emit(self.key, dict(self.state))
                    delay = 10
                self.kick.clear()
                try:
                    await asyncio.wait_for(self.kick.wait(), delay)
                except asyncio.TimeoutError:
                    pass

    async def command(self, body):
        # плата на зв'язку з брокером Pi — команда через MQTT (миттєво), інакше — HTTP
        if time.time() - self.mqtt_at < 90 and self.cfg.get("deviceId") and self.hub.mqtt and self.hub.mqtt.connected:
            cmds = body if isinstance(body, list) else [body]
            self.hub.mqtt.publish("iotdev/%s/set" % self.cfg["deviceId"], {"key": self.cfg.get("apiKey", ""), "cmds": cmds})
            return
        async with self.session.post(self.base() + "/api/set", headers=self.headers(), json=body) as r:
            txt = await r.text()
            if r.status >= 300:
                raise IOError("Плата відповіла %d: %s" % (r.status, txt[:100]))
        self.kick.set()   # одразу перечитати стан


# ---------------------------------------------------------------- SmartESS

ESS_SERVERS = {
    "DESS": ("https://api.dessmonitor.com/public/", "authSource", "1"),
    "SHINE": ("https://ios.shinemonitor.com/public/", "auth", "0"),
}


def ess_action(action: str, params: list) -> str:
    return "&action=" + action + "".join("&%s=%s" % (k, urllib.parse.quote_plus(str(v))) for k, v in params)


# останні дані інвертора: звичайний запит і запит для «накопичувальних» інверторів (SP) —
# хмара інколи відповідає ERR_SYSTEM_EXCEPTION на перший, а другий працює
ESS_LAST_DATA = ("queryDeviceLastData", "querySPDeviceLastData")


def ess_points(dat) -> list:
    """Показники з відповіді хмари: [{title,val,unit}] (queryDeviceLastData) або
    {"pars": {"gd_": [{par,val,unit}], "bt_": […], …}} (querySPDeviceLastData)."""
    out, seen = [], set()

    def walk(x):
        if isinstance(x, list):
            for i in x:
                walk(i)
        elif isinstance(x, dict):
            title = x.get("title") or x.get("par") or x.get("name")
            if title and "val" in x and not isinstance(x.get("val"), (dict, list)):
                if title not in seen:
                    seen.add(title)
                    out.append({"title": str(title), "val": "" if x.get("val") is None else x.get("val"),
                                "unit": x.get("unit") or ""})
                return
            for v in x.values():
                if isinstance(v, (dict, list)):
                    walk(v)
    walk(dat)
    return out


class EssNetError(IOError):
    """Хмара SmartESS не відповіла (мережа/таймаут) — перелогінюватись марно."""


def sha1(s: str) -> str:
    return hashlib.sha1(s.encode()).hexdigest()


class InverterWorker:
    def __init__(self, hub: "Hub", acc: dict):
        self.hub = hub
        self.acc = acc
        self.token = None
        self.last = {}          # sn -> (points, at): останні отримані дані — лишаються на картці, якщо хмара не відповідає
        self.logged = {}        # sn -> текст останньої помилки в журналі (щоб не писати те саме щохвилини)
        self.action = {}        # sn -> запит, яким востаннє вдалося взяти дані
        self.task = asyncio.get_event_loop().create_task(self.run())

    async def request(self, s, action, params, auth=False):
        """Запит до хмари SmartESS; якщо сервер не відповів (він часто «зависає»), ще дві спроби."""
        for attempt in range(3):
            try:
                return await self._request(s, action, params, auth)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                if attempt == 2:
                    raise EssNetError("хмара SmartESS не відповідає (%s)" % (type(e).__name__,)) from e
                await asyncio.sleep(3 + attempt * 3)

    async def _request(self, s, action, params, auth=False):
        base, _, _ = ESS_SERVERS.get(self.acc.get("server", "DESS"), ESS_SERVERS["DESS"])
        salt = str(now_ms())
        act = ess_action(action, params)
        if auth or not self.token:
            sign = sha1(salt + self.acc["pwdSha1"] + act)
            url = "%s?sign=%s&salt=%s%s" % (base, sign, salt, act)
        else:
            sign = sha1(salt + self.token[1] + self.token[0] + act)
            url = "%s?sign=%s&salt=%s&token=%s%s" % (base, sign, salt, self.token[0], act)
        # encoded=True: не розкодовувати %40 тощо — сервер перевіряє підпис саме по цих байтах
        async with s.get(yarl.URL(url, encoded=True)) as r:
            if r.status >= 500:
                raise aiohttp.ClientResponseError(r.request_info, r.history, status=r.status)
            j = await r.json(content_type=None)
        if not isinstance(j, dict):
            raise IOError("SmartESS: незрозуміла відповідь")
        if j.get("err", 0) != 0:
            raise IOError("SmartESS: %s" % (j.get("desc") or j.get("err")))
        return j

    async def last_data(self, s, sn, params):
        """Показники інвертора: спершу запит, що спрацював минулого разу, далі інші."""
        order = sorted(ESS_LAST_DATA, key=lambda a: a != self.action.get(sn, ESS_LAST_DATA[0]))
        errs = []
        for action in order:
            try:
                j = await self.request(s, action, params)
            except EssNetError:
                raise
            except IOError as e:
                errs.append(str(e))
                continue
            pts = ess_points(j.get("dat"))
            if pts:
                if self.action.get(sn) != action:
                    log.info("інвертор %s: дані через %s (%d показників)", sn, action, len(pts))
                    self.action[sn] = action
                return pts
            errs.append("SmartESS не повернула показників")
        raise IOError("; ".join(dict.fromkeys(errs)))

    async def login(self, s):
        _, action, source = ESS_SERVERS.get(self.acc.get("server", "DESS"), ESS_SERVERS["DESS"])
        j = await self.request(s, action, [
            ("usr", self.acc["user"]), ("company-key", self.acc.get("companyKey") or "bnrl_frRFjEz8Mkn"),
            ("source", source), ("_app_client_", "web"), ("_app_id_", "ua.madeisy.iot.hub"), ("_app_version_", VERSION),
        ], auth=True)
        self.token = (j["dat"]["token"], j["dat"]["secret"])

    async def run(self):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
            while True:
                await self.poll(s)
                await asyncio.sleep(60)

    async def poll(self, s):
        """Один прохід: свіжі дані з усіх інверторів акаунта."""
        for d in self.acc.get("devices", []):
            key = "inv:" + d["sn"]
            try:
                if not self.token:
                    await self.login(s)
                params = [("pn", d["pn"]), ("devcode", d["devcode"]), ("devaddr", d["devaddr"]),
                          ("sn", d["sn"]), ("i18n", "en")]
                try:
                    pts = await self.last_data(s, d["sn"], params)
                except EssNetError:
                    raise
                except IOError:
                    await self.login(s)          # можливо, протух вхід — ще раз після перелогіну
                    pts = await self.last_data(s, d["sn"], params)
                at = now_ms()
                self.last[d["sn"]] = (pts, at)
                if self.logged.pop(d["sn"], None):
                    log.info("інвертор %s: дані знову йдуть", d["sn"])
                self.hub.emit(key, {"kind": "inv", "online": True, "points": pts, "at": at})
            except asyncio.CancelledError:
                raise
            except Exception as e:
                err = str(e) or type(e).__name__
                if self.logged.get(d["sn"]) != err:
                    log.warning("інвертор %s: %s", d["sn"], err)
                    self.logged[d["sn"]] = err
                # останні дані лишаються видимими (правила їх не беруть: online=False)
                pts, at = self.last.get(d["sn"], ([], 0))
                self.hub.emit(key, {"kind": "inv", "online": False, "error": err, "at": now_ms(),
                                    "points": pts, "dataAt": at})


# ---------------------------------------------------------------- хаб

class Hub:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.loop = asyncio.get_event_loop()
        self.states = {}
        self.clients = set()       # локальні WebSocket-клієнти
        self.relay_ws = None
        self.relay_clients = 0
        self.tuya = {}
        self.esp = {}
        self.inverter = None
        self.pair_until = time.time() + 15 * 60
        if not self.cfg.data.get("pin"):
            import random
            self.cfg.data["pin"] = "%06d" % random.SystemRandom().randint(0, 999999)
            self.cfg.save()
        from rules import RuleEngine, ThermoEngine, ScheduleEngine
        from admin import Admin
        self.rules = RuleEngine(self)
        self.thermo = ThermoEngine(self)
        self.sched = ScheduleEngine(self)
        self.admin = Admin(self)
        self.InverterWorker = InverterWorker
        self.version = VERSION
        self.started = time.time()
        self.mqtt = None
        if self.dedupe_devices():
            log.info("прибрано дублікати пристроїв")
            self.cfg.save()
        self.apply_devices()

    @staticmethod
    def lan():
        return lan_ip()

    # ---- пристрої
    def apply_devices(self):
        devices = self.cfg.data.get("devices", [])
        want_tuya = {d["key"]: d for d in devices if d.get("kind", "TUYA") != "ESP" and d.get("localKey") and d.get("deviceId")}
        want_esp = {d["key"]: d for d in devices if d.get("kind") == "ESP" and d.get("ip")}
        for k in list(self.tuya):
            if k not in want_tuya or self.tuya[k].cfg != want_tuya[k]:
                self.tuya.pop(k).stop.set()
        for k, d in want_tuya.items():
            if k not in self.tuya:
                self.tuya[k] = TuyaWorker(self, dict(d))
        for k in list(self.esp):
            if k not in want_esp or self.esp[k].cfg != want_esp[k]:
                self.esp.pop(k).task.cancel()
        for k, d in want_esp.items():
            if k not in self.esp:
                self.esp[k] = EspWorker(self, dict(d))
        inv = self.cfg.data.get("inverter")
        if self.inverter and (not inv or self.inverter.acc != inv):
            self.inverter.task.cancel()
            self.inverter = None
        if inv and inv.get("user") and not self.inverter:
            self.inverter = InverterWorker(self, inv)
        keep = set(want_tuya) | set(want_esp) | {"inv:" + d["sn"] for d in (inv or {}).get("devices", [])}
        for k in list(self.states):
            if k not in keep:
                del self.states[k]

    # ---- злиття пристроїв з телефона (без дублікатів)
    @staticmethod
    def same_device(a, b):
        """Той самий фізичний пристрій під різними ключами (додано і з телефона, і з панелі)."""
        ka = "ESP" if a.get("kind") == "ESP" else "TUYA"
        if ka != ("ESP" if b.get("kind") == "ESP" else "TUYA"):
            return False
        ia, ib = str(a.get("deviceId") or ""), str(b.get("deviceId") or "")
        if ia and ib:
            return ia == ib
        return ka == "ESP" and bool(a.get("ip")) and a.get("ip") == b.get("ip")

    def rekey(self, old, new):
        """Замінити ключ пристрою всюди в налаштуваннях (правила, розклади, плитки, термостати)."""
        def walk(x):
            if isinstance(x, dict):
                return {(new if k == old else k): walk(v) for k, v in x.items()}
            if isinstance(x, list):
                return [walk(v) for v in x]
            return new if x == old else x
        devs = self.cfg.data.get("devices", [])
        rest = walk({k: v for k, v in self.cfg.data.items() if k not in ("devices", "removedKeys")})
        self.cfg.data.update(rest)
        dash = self.cfg.data.get("dash") or {}
        if isinstance(dash.get("order"), list):
            dash["order"] = list(dict.fromkeys(dash["order"]))
        for d in devs:
            if d.get("key") == old:
                d["key"] = new
        if old in self.states:
            self.states[new] = self.states.pop(old)

    def dedupe_devices(self, both_ok=()):
        """Прибрати дублікати одного пристрою (лишається перший, посилання переводяться на нього).
        both_ok — ключі, які телефон щойно надіслав окремими пристроями: їх між собою не зливаємо."""
        out, dropped = [], []
        for d in self.cfg.data.get("devices", []):
            first = next((x for x in out if self.same_device(x, d)
                          and not (x.get("key") in both_ok and d.get("key") in both_ok)), None)
            if first is None:
                out.append(d)
                continue
            keep, drop = first, d
            if d.get("key") in both_ok and first.get("key") not in both_ok:
                keep, drop = d, first          # лишаємо ключ, яким користується телефон
                out[out.index(first)] = d
            for k, v in drop.items():
                if k != "key" and v not in ("", None) and keep.get(k) in ("", None):
                    keep[k] = v
            dropped.append((drop.get("key"), keep.get("key")))
        if not dropped:
            return False
        self.cfg.data["devices"] = out
        for old, new in dropped:
            if old and old != new:
                self.rekey(old, new)
        return True

    def merge_devices(self, incoming):
        """Пристрої з телефона: додати/оновити, але не створювати дублікат і не повертати видалені на хабі.
        Повертає ключі, які телефон має прибрати в себе."""
        devs = self.cfg.data.setdefault("devices", [])
        gone = set(self.cfg.data.get("removedKeys") or [])
        sent = {d.get("key") for d in incoming if isinstance(d, dict)}
        removed = []
        for d in incoming:
            if not isinstance(d, dict) or not d.get("key"):
                continue
            if d["key"] in gone:
                removed.append(d["key"])
                continue
            i = next((i for i, x in enumerate(devs) if x.get("key") == d["key"]), None)
            if i is not None:
                devs[i] = dict(devs[i], **d)
                continue
            twin = next((x for x in devs if x.get("key") not in sent and self.same_device(x, d)), None)
            if twin is None:
                devs.append(d)
                continue
            # той самий пристрій уже є на хабі під іншим ключем — беремо ключ телефона,
            # а робочі налаштування хаба (IP, ключі доступу, назву) лишаємо
            old = twin["key"]
            for k, v in d.items():
                if k != "key" and twin.get(k) in ("", None):
                    twin[k] = v
            self.rekey(old, d["key"])
        self.dedupe_devices(both_ok=sent)
        return removed

    # ---- дані пристроїв (для правил і панелі)
    def device(self, key):
        return next((d for d in self.cfg.data.get("devices", []) if d.get("key") == key), None)

    def name_of(self, key):
        if key.startswith("inv:"):
            for d in (self.cfg.data.get("inverter") or {}).get("devices", []):
                if "inv:" + d["sn"] == key:
                    return d.get("alias") or "Інвертор"
        d = self.device(key)
        return (d or {}).get("name") or key

    def tuya_values(self, key):
        d, st = self.device(key) or {}, self.states.get(key) or {}
        dps, m = st.get("dps") or {}, d.get("dps") or {}

        def num(dp, scale):
            v = dps.get(str(m.get(dp[0], dp[1])))
            return v / 10 ** m.get(scale[0], scale[1]) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
        on = dps.get(str(m.get("switch", 1)))
        on = on if isinstance(on, bool) else None
        power, cur = num(("power", 19), ("powerScale", 1)), num(("current", 18), ("currentScale", 3))
        return {"online": bool(st.get("online")), "on": on, "power": 0.0 if on is False else power,
                "current": 0.0 if on is False else cur, "voltage": num(("voltage", 20), ("voltageScale", 1))}

    def value(self, key, metric):
        if key == "hub":   # сама Raspberry Pi
            if metric == "temp":
                from admin import cpu_temp
                return cpu_temp()
            return True if metric == "online" else None
        st = self.states.get(key)
        if not st:
            return None
        fresh = time.time() * 1000 - st.get("at", 0) < 15 * 60_000
        if key.startswith("inv:"):
            if not st.get("online") or not fresh:
                return None
            pts = st.get("points") or []
            if metric.startswith("pt:"):
                p = next((p for p in pts if p.get("title") == metric[3:]), None)
                if not p:
                    return None
                try:
                    return float(str(p.get("val")).replace(",", "."))
                except ValueError:
                    return p.get("val")
            from rules import inverter_summary
            return inverter_summary(pts).get(metric)
        if metric == "online":
            return bool(st.get("online"))
        if not st.get("online"):
            return None
        if st.get("kind") == "tuya":
            return self.tuya_values(key).get(metric)
        # плата ESP: c<i>:<поле>
        try:
            i, field = metric[1:].split(":", 1)
            i = int(i)
        except ValueError:
            return None
        comp = next((c for c in ((st.get("state") or {}).get("comps") or []) if c.get("i") == i), None)
        if not comp:
            return None
        v = comp.get(field)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v

    def is_on(self, key, comp=-1):
        """Чи увімкнено пристрій (для плати — компонент comp, -1 — перший вихід); None — невідомо."""
        st = self.states.get(key) or {}
        if not st.get("online"):
            return None
        if key in self.tuya:
            return self.tuya_values(key).get("on")
        comps = (st.get("state") or {}).get("comps") or []
        if comp is None or comp < 0:
            c = next((c for c in comps if c.get("t") in ("relay", "pwm", "ws2812", "tuya")), None)
        else:
            c = next((c for c in comps if c.get("i") == comp), None)
        if (c or {}).get("pulse"):
            return None      # реле-«кнопка» (імпульс) — стан не тримаємо, інакше правило натискало б її знову й знову
        v = (c or {}).get("on")
        return v if isinstance(v, bool) else None

    async def rf_send(self, key, comp, sig):
        """Надіслати радіосигнал 433 МГц, збережений на платі (компонент rf433, comp -1 — перший такий)."""
        if key not in self.esp:
            raise KeyError("хаб не керує пристроєм " + self.name_of(key))
        comps = ((self.states.get(key) or {}).get("state") or {}).get("comps") or []
        rc = next((c for c in comps if c.get("t") == "rf433" and (comp is None or comp < 0 or c.get("i") == comp)), None)
        if rc is None:
            raise IOError("на платі немає радіомодуля")
        if rc.get("ok") is False:
            raise IOError("радіомодуль не відповідає: " + str(rc.get("err") or "перевір підключення"))
        if not any(s.get("n") == sig for s in rc.get("sigs") or []):
            raise IOError("на платі немає сигналу «%s»" % sig)
        await self.esp[key].command({"i": rc["i"], "send": sig})

    async def switch(self, key, on, comp=-1, sig=None):
        """on=True/False, None — перемкнути. Для плати — компонент comp (-1 — перший вихід).
        sig — радіосигнал на платі: його просто надсилаємо (вимикач 433 МГц сам перемикає реле)."""
        if sig:
            await self.rf_send(key, comp, sig)
            return
        if key in self.tuya:
            d = self.device(key) or {}
            dp = str((d.get("dps") or {}).get("switch", 1))
            if on is None:
                on = not bool(((self.states.get(key) or {}).get("dps") or {}).get(dp))
            self.tuya[key].command({dp: bool(on)})
            return
        if key in self.esp:
            if comp is None or comp < 0:
                comps = ((self.states.get(key) or {}).get("state") or {}).get("comps") or []
                out = next((c for c in comps if c.get("t") in ("relay", "pwm", "ws2812", "tuya")), None)
                if out is None:
                    raise IOError("у плати немає виходу")
                comp = out["i"]
            cmd = {"i": comp, "toggle": True} if on is None else {"i": comp, "on": bool(on)}
            await self.esp[key].command(cmd)
            return
        raise KeyError("хаб не керує пристроєм " + self.name_of(key))

    def devices_meta(self):
        out = [{"key": d["key"], "name": d.get("name") or d["key"], "kind": "esp" if d.get("kind") == "ESP" else "tuya"}
               for d in self.cfg.data.get("devices", [])]
        for d in (self.cfg.data.get("inverter") or {}).get("devices", []):
            out.insert(0, {"key": "inv:" + d["sn"], "name": d.get("alias") or "Інвертор", "kind": "inv"})
        out.append({"key": "hub", "name": "Raspberry Pi", "kind": "hub"})
        return out

    def remember_ip(self, key, ip, version):
        def upd():
            for d in self.cfg.data.get("devices", []):
                if d.get("key") == key:
                    d["ip"] = ip
                    if version:
                        d["version"] = str(version)
            self.cfg.save()
        self.loop.call_soon_threadsafe(upd)

    # ---- розсилка
    def emit_threadsafe(self, key, state):
        self.loop.call_soon_threadsafe(self.emit, key, state)

    def emit(self, key, state):
        self.states[key] = state
        if state.get("kind") == "tuya":
            state["vals"] = self.tuya_values(key)
        self.broadcast({"t": "state", "key": key, "state": state})

    def broadcast(self, msg):
        s = json.dumps(msg, ensure_ascii=False)
        for ws in list(self.clients):
            self.loop.create_task(self._send(ws, s))
        if self.relay_ws is not None and self.relay_clients > 0:
            self.loop.create_task(self._send(self.relay_ws, s))

    async def _send(self, ws, s):
        try:
            await ws.send_str(s)
        except Exception:
            pass

    def hello(self):
        return {"t": "hello", "name": self.cfg.name, "title": self.cfg.data.get("title") or "",
                "version": VERSION, "keys": sorted(self.states),
                "lan": lan_ip(), "port": PORT, "relay": self.cfg.relay,
                "devices": self.devices_meta(), "dash": self.cfg.data.get("dash") or {}}

    def rules_msg(self):
        return {"t": "rules", "rules": self.rules.rules, "armed": sorted(self.rules.armed), "status": self.rules.status}

    def snapshot(self):
        return {"t": "snapshot", "states": self.states}

    # ---- повідомлення від додатку
    async def handle(self, msg: dict, reply):
        t = msg.get("t")
        if await self.admin.handle(t, msg, reply):
            return
        if t == "get":
            await reply(self.hello())
            await reply(self.snapshot())
            await reply(self.rules_msg())
        elif t == "rules_get":
            await reply(self.rules_msg())
        elif t == "rules_set":
            if isinstance(msg.get("rules"), list):
                self.rules.set_rules(msg["rules"])
            await reply({"t": "ack", "id": msg.get("id"), "ok": True})
            self.broadcast(self.rules_msg())
        elif t == "arm":
            self.rules.set_armed(msg.get("rule", ""), bool(msg.get("on")))
            self.broadcast(self.rules_msg())
        elif t == "dash_set":
            self.cfg.data["dash"] = msg.get("dash") or {}
            self.cfg.save()
            await reply({"t": "ack", "id": msg.get("id"), "ok": True})
            self.broadcast(self.hello())
        elif t == "switch":
            try:
                await self.switch(msg.get("key", ""), msg.get("on"), msg.get("comp", -1), msg.get("sig"))
                await reply({"t": "ack", "id": msg.get("id"), "ok": True})
            except Exception as e:
                await reply({"t": "ack", "id": msg.get("id"), "ok": False, "error": str(e)})
        elif t == "sync":
            # хаб — головний: пристрої з додатка додаються/оновлюються, але не видаляються
            # (видалення — окремою командою device_remove); так новий телефон без пристроїв нічого не зітре
            removed = []
            if isinstance(msg.get("devices"), list):
                removed = self.merge_devices(msg["devices"])
            if msg.get("inverter"):
                self.cfg.data["inverter"] = msg["inverter"]
            # термостати й розклади з телефона лише переносяться на Pi, якщо там їх ще немає;
            # далі головні — ті, що в панелі хаба (інакше телефон затирав би зміни з панелі)
            # (лише один раз: якщо в панелі все видалили — порожній список лишається порожнім,
            #  а не відновлюється зі старої копії в телефоні)
            for k in ("thermostats", "schedules"):
                if isinstance(msg.get(k), list) and msg[k] and k not in self.cfg.data:
                    self.cfg.data[k] = msg[k]
            if isinstance(msg.get("rules"), list):
                self.rules.set_rules(msg["rules"])
            self.cfg.save()
            self.apply_devices()
            # removed — пристрої, які видалили на хабі: телефон прибирає їх у себе, а не додає знову
            await reply({"t": "ack", "id": msg.get("id"), "ok": True, "removed": removed})
            self.broadcast(self.hello())
            await reply(self.snapshot())
            self.broadcast(self.rules_msg())
        elif t == "cmd":
            key = msg.get("key", "")
            try:
                if "dps" in msg and key in self.tuya:
                    self.tuya[key].command(msg["dps"])
                elif "esp" in msg and key in self.esp:
                    await self.esp[key].command(msg["esp"])
                else:
                    raise KeyError("Хаб не керує пристроєм " + key)
                await reply({"t": "ack", "id": msg.get("id"), "ok": True})
            except Exception as e:
                await reply({"t": "ack", "id": msg.get("id"), "ok": False, "error": str(e)})

    async def send_panel_auth(self):
        """Для веб-панелі поза домом: ретранслятор перевіряє PIN за хешем."""
        ws = self.relay_ws
        if ws is None or ws.closed:
            return
        await ws.send_str(json.dumps({"t": "panel_auth",
                                      "pin": hashlib.sha256(("pin:" + str(self.cfg.data.get("pin", ""))).encode()).hexdigest(),
                                      "session": self.web_session()}))

    # ---- локальний сервер
    def web_session(self):
        return hashlib.sha256(("web:" + self.cfg.token).encode()).hexdigest()

    def authorized(self, req):
        if req.query.get("token") == self.cfg.token or req.headers.get("X-Hub-Token") == self.cfg.token:
            return True
        if req.cookies.get("hub") == self.web_session():
            return True
        # екран самого Pi (кіоск) — без входу
        return req.remote in ("127.0.0.1", "::1") and not req.headers.get("CF-Connecting-IP")

    async def ws_handler(self, req):
        if not self.authorized(req):
            return web.Response(status=401, text="bad token")
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        self.clients.add(ws)
        try:
            await ws.send_str(json.dumps(self.hello(), ensure_ascii=False))
            await ws.send_str(json.dumps(self.snapshot(), ensure_ascii=False))
            await ws.send_str(json.dumps(self.rules_msg(), ensure_ascii=False))

            async def reply(m):
                await ws.send_str(json.dumps(m, ensure_ascii=False))
            async for m in ws:
                if m.type == aiohttp.WSMsgType.TEXT:
                    if m.data == "ping":
                        await ws.send_str("pong")
                        continue
                    try:
                        await self.handle(json.loads(m.data), reply)
                    except json.JSONDecodeError:
                        pass
        finally:
            self.clients.discard(ws)
        return ws

    async def pair_handler(self, req):
        """Підключення додатку: віддаємо токен, лише поки відкрите вікно пари (15 хв після запуску
        або після `sudo systemctl kill -s USR1 iot-hub`) і лише в домашній мережі."""
        peer = req.remote or ""
        local = peer.startswith(("192.168.", "10.", "127.")) or any(peer.startswith("172.%d." % i) for i in range(16, 32))
        if not local:
            return web.json_response({"error": "лише з домашньої мережі"}, status=403)
        if time.time() > self.pair_until:
            return web.json_response({"error": "Вікно підключення закрите. На Pi виконай: sudo systemctl kill -s USR1 iot-hub"}, status=403)
        return web.json_response({"app": "iot-hub", "name": self.cfg.name, "token": self.cfg.token,
                                  "relay": self.cfg.relay, "lan": lan_ip(), "port": PORT})

    def open_pairing(self, minutes=15):
        self.pair_until = time.time() + minutes * 60
        log.info("pairing open for %d min", minutes)

    async def login_handler(self, req):
        """Вхід у веб-панель PIN-кодом (його показує install.sh і `sudo iot-hub-pin`)."""
        try:
            pin = str((await req.json()).get("pin", "")).strip()
        except Exception:
            pin = ""
        now = time.time()
        self._fails = [t for t in getattr(self, "_fails", []) if now - t < 300]
        if len(self._fails) >= 10:
            return web.json_response({"error": "Забагато спроб, зачекай 5 хв"}, status=429)
        if pin != self.cfg.data.get("pin"):
            self._fails.append(now)
            return web.json_response({"error": "Невірний PIN"}, status=403)
        resp = web.json_response({"ok": True})
        resp.set_cookie("hub", self.web_session(), max_age=365 * 86400, httponly=True, samesite="Strict")
        return resp

    async def index_handler(self, req):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html")
        return web.FileResponse(path, headers={"Cache-Control": "no-cache"})

    async def info_handler(self, req):
        # без токена — лише щоб додаток знайшов хаб у мережі
        return web.json_response({"app": "iot-hub", "name": self.cfg.name, "version": VERSION})

    # ---- ретранслятор (поза домом)
    async def relay_loop(self):
        delay = 2
        while True:
            relay = self.cfg.relay
            if not relay:
                await asyncio.sleep(30)
                continue
            url = relay.rstrip("/") + "/hub?token=" + self.cfg.token
            try:
                async with aiohttp.ClientSession() as s:
                    async with s.ws_connect(url, heartbeat=25, timeout=15) as ws:
                        log.info("relay connected")
                        self.relay_ws = ws
                        delay = 2
                        await self.send_panel_auth()
                        try:
                            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html"), encoding="utf-8") as f:
                                await ws.send_str(json.dumps({"t": "panel_html", "html": f.read()}))
                        except OSError:
                            pass

                        async def reply(m):
                            await ws.send_str(json.dumps(m, ensure_ascii=False))
                        async for m in ws:
                            if m.type != aiohttp.WSMsgType.TEXT or m.data == "pong":
                                continue
                            try:
                                msg = json.loads(m.data)
                            except json.JSONDecodeError:
                                continue
                            if msg.get("t") == "clients":
                                self.relay_clients = int(msg.get("n", 0))
                            elif msg.get("t") == "hub":
                                continue
                            else:
                                await self.handle(msg, reply)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.info("relay: %s", e)
            self.relay_ws = None
            self.relay_clients = 0
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config(CONFIG_PATH)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    hub = Hub(cfg)
    app = web.Application()
    app.router.add_get("/ws", hub.ws_handler)
    app.router.add_get("/api/info", hub.info_handler)
    app.router.add_get("/api/pair", hub.pair_handler)
    app.router.add_post("/api/login", hub.login_handler)
    app.router.add_get("/", hub.index_handler)
    try:
        import signal
        loop.add_signal_handler(signal.SIGUSR1, hub.open_pairing)
    except (NotImplementedError, AttributeError):
        pass
    loop.create_task(hub.relay_loop())
    loop.create_task(hub.rules.run())
    loop.create_task(hub.thermo.run())
    loop.create_task(hub.sched.run())
    if cfg.data.get("mqtt"):
        from mqttbridge import MqttBridge
        hub.mqtt = MqttBridge(hub, cfg.data["mqtt"])
        hub.mqtt.start()
    log.info("IoT hub %s on :%d, relay %s", VERSION, PORT, cfg.relay or "—")
    web.run_app(app, port=PORT, loop=loop, print=None)


if __name__ == "__main__":
    main()
