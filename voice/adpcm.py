"""IMA ADPCM (4 біти на семпл) — стиснення звуку з плати-«вуха» вчетверо для слабкого Wi-Fi.

Кадр 'D' від плати: [предиктор int16 LE][індекс кроку uint8][0][n/2 байтів: по два коди, молодший — перший].
Стан кодера записаний у кожному кадрі, тож втрачений кадр не псує наступні.
Кодер — для тестів (у прошивці той самий алгоритм на C).
"""
import struct

STEP = (7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97,
        107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
        876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428,
        4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350,
        22385, 24623, 27086, 29794, 32767)
INDEX = (-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8)


def decode(frame: bytes) -> bytes:
    """Кадр ADPCM → PCM16 LE."""
    if len(frame) < 4:
        return b""
    pred, idx = struct.unpack_from("<hB", frame, 0)
    idx = min(88, max(0, idx))
    out = []
    append = out.append
    for b in frame[4:]:
        for code in (b & 0x0F, b >> 4):
            step = STEP[idx]
            vpd = step >> 3
            if code & 4:
                vpd += step
            if code & 2:
                vpd += step >> 1
            if code & 1:
                vpd += step >> 2
            pred = pred - vpd if code & 8 else pred + vpd
            pred = 32767 if pred > 32767 else (-32768 if pred < -32768 else pred)
            idx += INDEX[code]
            idx = 0 if idx < 0 else (88 if idx > 88 else idx)
            append(pred)
    return struct.pack("<%dh" % len(out), *out)


class Encoder:
    """Як у прошивці: стан тягнеться між кадрами, а заголовок кадру — стан на його початку."""

    def __init__(self):
        self.pred, self.idx = 0, 0

    def encode(self, pcm: bytes) -> bytes:
        samples = struct.unpack("<%dh" % (len(pcm) // 2), pcm)
        head = struct.pack("<hBB", self.pred, self.idx, 0)
        codes = []
        pred, idx = self.pred, self.idx
        for s in samples:
            step = STEP[idx]
            diff = s - pred
            code = 0
            if diff < 0:
                code, diff = 8, -diff
            vpd = step >> 3
            if diff >= step:
                code |= 4
                diff -= step
                vpd += step
            step >>= 1
            if diff >= step:
                code |= 2
                diff -= step
                vpd += step
            step >>= 1
            if diff >= step:
                code |= 1
                vpd += step
            pred = pred - vpd if code & 8 else pred + vpd
            pred = 32767 if pred > 32767 else (-32768 if pred < -32768 else pred)
            idx += INDEX[code]
            idx = 0 if idx < 0 else (88 if idx > 88 else idx)
            codes.append(code)
        if len(codes) % 2:
            codes.append(0)
        body = bytes(codes[i] | (codes[i + 1] << 4) for i in range(0, len(codes), 2))
        self.pred, self.idx = pred, idx
        return head + body
