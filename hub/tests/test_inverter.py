"""Інвертор через хмару SmartESS: сервер то «зависає», то відповідає.
Підставний сервер замість api.dessmonitor.com. Запуск: python3 hub/tests/test_inverter.py
"""
import asyncio
import os
import sys
import time

from aiohttp import web

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import iothub  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("OK   " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


MODE = {"hang": 0, "logins": 0, "data": 0, "broken": False}
SP = {"gts": "2026-12-05 12:00:00", "pars": {
    "bt_": [{"id": "bt_battery_capacity", "par": "Battery Capacity", "val": "64", "unit": "%"}],
    "pv_": [{"id": "pv_output_power", "par": "PV Power", "val": "850", "unit": "W"}],
    "gd_": [{"id": "gd_grid_voltage", "par": "Grid Voltage", "val": "228.4", "unit": "V"}]}}
POINTS = [{"title": "Battery Capacity", "val": "87", "unit": "%"}, {"title": "PV Power", "val": "1200", "unit": "W"}]


async def api(req):
    act = req.query.get("action")
    if MODE["hang"] > 0:            # сервер «завис»: не відповідає довше за таймаут
        MODE["hang"] -= 1
        await asyncio.sleep(3)
    if act == "authSource":
        MODE["logins"] += 1
        return web.json_response({"err": 0, "dat": {"token": "tok", "secret": "sec"}})
    if act == "queryDeviceLastData":
        MODE["data"] += 1
        if MODE["broken"]:        # так зараз відповідає хмара для інвертора користувача
            return web.json_response({"err": 1, "desc": "ERR_SYSTEM_EXCEPTION"})
        return web.json_response({"err": 0, "dat": POINTS})
    if act == "querySPDeviceLastData":
        return web.json_response({"err": 0, "dat": SP})
    return web.json_response({"err": 1, "desc": "unknown"})


class FakeHub:
    def __init__(self):
        self.states = {}

    def emit(self, key, st):
        self.states[key] = st


async def main():
    app = web.Application()
    app.router.add_get("/public/", api)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    iothub.ESS_SERVERS["DESS"] = ("http://127.0.0.1:%d/public/" % port, "authSource", "1")

    acc = {"server": "DESS", "user": "u", "pwdSha1": "x",
           "devices": [{"sn": "SN1", "pn": "PN1", "devcode": 1, "devaddr": 1, "alias": "Інвертор"}]}
    hub = FakeHub()
    w = iothub.InverterWorker.__new__(iothub.InverterWorker)
    w.hub, w.acc, w.token, w.last, w.logged, w.action = hub, acc, None, {}, {}, {}

    import aiohttp
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1)) as s:
        # 1) звичайний цикл — дані є
        await one_cycle(w, s)
        st = hub.states.get("inv:SN1") or {}
        check("дані інвертора прийшли", st.get("online") and len(st.get("points", [])) == 2)

        # 2) сервер двічі не відповів — третя спроба вдається, дані не губляться
        MODE["hang"] = 2
        t0 = time.time()
        await one_cycle(w, s)
        st = hub.states.get("inv:SN1") or {}
        check("сервер «завис» двічі — повторні спроби, дані є (%.1f с)" % (time.time() - t0), st.get("online"))

        # 3) сервер не відповідає взагалі — помилка зрозуміла, останні дані лишаються на картці,
        #    і без зайвого перелогіну
        logins = MODE["logins"]
        MODE["hang"] = 99
        await one_cycle(w, s)
        st = hub.states.get("inv:SN1") or {}
        check("хмара мовчить — online=False з поясненням (%s)" % st.get("error"),
              st.get("online") is False and "не відповідає" in (st.get("error") or ""))
        check("останні дані лишились на картці", len(st.get("points", [])) == 2 and st.get("dataAt"))
        check("через мережу не перелогінюється", MODE["logins"] == logins)
        MODE["hang"] = 0

        # 4) хмара: queryDeviceLastData → ERR_SYSTEM_EXCEPTION — дані беруться через querySPDeviceLastData
        MODE["broken"] = True
        await one_cycle(w, s)
        st = hub.states.get("inv:SN1") or {}
        titles = [p["title"] for p in st.get("points", [])]
        check("ERR_SYSTEM_EXCEPTION — дані через запит для SP-інверторів (%s)" % ", ".join(titles),
              st.get("online") and "Battery Capacity" in titles and "Grid Voltage" in titles)
        n = MODE["data"]
        await one_cycle(w, s)
        check("наступного разу одразу робочий запит", MODE["data"] == n and hub.states["inv:SN1"].get("online"))
    await runner.cleanup()


async def one_cycle(w, s):
    await w.poll(s)


asyncio.run(main())
print("\nALL OK" if ok else "\nFAILED")
sys.exit(0 if ok else 1)
