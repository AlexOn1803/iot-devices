"""IMA ADPCM (стиснення звуку плати-«вуха»): python3 voice/tests/test_adpcm.py — без залежностей."""
import math
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import adpcm  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("OK   " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


def snr(a, b):
    s = sum(x * x for x in a)
    n = sum((x - y) ** 2 for x, y in zip(a, b)) or 1
    return 10 * math.log10(s / n)


# «мовлення»: суміш тонів з наростанням гучності, 1 с
x = [int(8000 * math.sin(2 * math.pi * 220 * t / 16000) * (t / 16000) + 3000 * math.sin(2 * math.pi * 1700 * t / 16000))
     for t in range(16000)]
pcm = struct.pack("<%dh" % len(x), *x)
enc = adpcm.Encoder()
frames = [enc.encode(pcm[i:i + 4096]) for i in range(0, len(pcm), 4096)]
dec = b"".join(adpcm.decode(f) for f in frames)
y = struct.unpack("<%dh" % (len(dec) // 2), dec)
check("стиснення вчетверо (%d → %d байт)" % (len(pcm), sum(map(len, frames))), sum(map(len, frames)) <= len(pcm) / 3.9)
check("якість після розпакування (SNR %.1f дБ)" % snr(x, y), snr(x, y) > 20)
# втрачений кадр не псує наступні: кожен кадр несе стан кодера
y2 = struct.unpack("<%dh" % (len(adpcm.decode(frames[2])) // 2), adpcm.decode(frames[2]))
check("кадр розпаковується сам по собі (без попередніх)", y2 == y[2048 * 2:2048 * 3])
check("порожній/битий кадр не валить сервіс", adpcm.decode(b"") == b"" and adpcm.decode(b"\x00") == b"")
loud = adpcm.decode(adpcm.Encoder().encode(struct.pack("<4h", 32767, -32768, 32767, -32768)))
check("гучний сигнал розпаковується без переповнення", len(loud) == 8 and max(map(abs, struct.unpack("<4h", loud))) <= 32768)

# інсталятор має копіювати на Pi всі модулі, які імпортує сервіс (інакше iot-voice не запуститься)
import re  # noqa: E402
here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
src = open(os.path.join(here, "iot_voice.py"), encoding="utf-8").read()
local = {m + ".py" for m in re.findall(r"^import (\w+)", src, re.M) if os.path.exists(os.path.join(here, m + ".py"))}
inst = open(os.path.join(here, "install.sh"), encoding="utf-8").read()
copied = set(re.search(r"for f in ([^;]+); do", inst).group(1).split())
check("install.sh копіює всі модулі сервісу (%s)" % ", ".join(sorted(local)), local and local <= copied)

print("\nALL OK" if ok else "\nFAILED")
sys.exit(0 if ok else 1)
