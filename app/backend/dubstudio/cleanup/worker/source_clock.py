"""Frame clock of a source video: OpenCV must land on the frame it is asked for. Standard library only.

DaVinci Resolve writes its mp4 with the decode clock 5 frames ahead of the pictures although the video needs 2.
OpenCV works out "which frame is this" from that clock, and a jump then landed on about twice the frame asked for
(TRA DE new canvas ep 48-60, 66: masks of other frames, and "frame did not decode" from the middle on).
The extra lead is one number in the mp4's timing table; taking it off changes no picture and no picture time.
"""
import struct

BOXES = (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts")


def _boxes(f, a, b):
    while a + 8 <= b:
        f.seek(a)
        size, kind = struct.unpack(">I4s", f.read(8))
        head = 8
        if size == 1:
            size, head = struct.unpack(">Q", f.read(8))[0], 16
        elif size == 0:
            size = b - a
        if size < head:
            return
        yield kind, a + head, a + size
        a += size


def _find(f, a, b, out):
    for kind, x, y in _boxes(f, a, b):
        if kind in BOXES:
            _find(f, x, y, out)
        elif kind in (b"hdlr", b"ctts", b"elst", b"stts"):
            out[kind] = (x, y)
    return out


def fix_clock(path):
    """Take the unneeded lead off the video track, in place. -> ticks taken off (0: nothing to do)"""
    with open(path, "r+b") as f:
        f.seek(0, 2)
        end = f.tell()
        for kind, a, b in _boxes(f, 0, end):
            if kind != b"moov":
                continue
            for k, x, y in _boxes(f, a, b):
                t = _find(f, x, y, {}) if k == b"trak" else {}
                if not {b"hdlr", b"ctts", b"elst", b"stts"} <= set(t):
                    continue
                f.seek(t[b"hdlr"][0] + 8)
                if f.read(4) == b"vide":
                    return _shift(f, t[b"ctts"][0], t[b"elst"][0], t[b"stts"][0])
    return 0


def _shift(f, ctts, elst, stts):
    f.seek(stts + 12)
    frame = struct.unpack(">I", f.read(4))[0]              # ticks of one picture; x264 itself often leads by one
    f.seek(ctts)
    ver, n = struct.unpack(">B3xI", f.read(8))
    v = list(struct.unpack(f">{'Ii' * n if ver else 'II' * n}", f.read(8 * n)))
    lead = min(v[1::2], default=0)
    f.seek(elst)
    ever, en = struct.unpack(">B3xI", f.read(8))
    fmt, size = (">Qq", 20) if ever else (">Ii", 12)
    edits = []
    for i in range(en):
        at = elst + 8 + i * size
        f.seek(at)
        start = struct.unpack(fmt, f.read(struct.calcsize(fmt)))[1]
        if start != -1:                                     # -1: an empty edit, no picture time in it
            edits.append((at, start))
    if lead <= frame or not edits or any(s < lead for _, s in edits):
        return 0
    v[1::2] = [o - lead for o in v[1::2]]
    f.seek(ctts + 8)
    f.write(struct.pack(f">{'Ii' * n if ver else 'II' * n}", *v))
    for at, start in edits:
        f.seek(at + (8 if ever else 4))
        f.write(struct.pack(fmt[0] + fmt[2], start - lead))
    return lead
