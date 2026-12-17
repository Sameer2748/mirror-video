"""Episode ids: 179 stays 179. 179a / 179b / 179c are extra slots for the same story
on a second or third source video (God Seed split US files).

Stored as integers so UNIQUE(show_id, number) stays. 179a -> 179001, 179b -> 179002,
179c -> 179003. Real episode numbers 1001/2002/3003 would clash; shows in this app
do not use those.
"""
import re

PARTS = {"a": 1, "b": 2, "c": 3}
REV = {1: "a", 2: "b", 3: "c"}
MOD = 1000
_LABEL = re.compile(r"^(\d+)(?:\.0+)?([abc])?$", re.I)


def parse(raw):
    """'179' / 179 / 181.0 / '179a' / '179A' -> stored int. Raises ValueError.

    Excel number cells come through as 181.0; that is episode 181, not junk."""
    if isinstance(raw, float):
        if not raw.is_integer() or raw < 1:
            raise ValueError(f"episode must be a whole number or a number plus a/b/c, not {raw!r}")
        raw = int(raw)
    s = str(raw if raw is not None else "").strip().lower().replace(" ", "")
    m = _LABEL.fullmatch(s)
    if not m:
        raise ValueError(f"episode must be a whole number or a number plus a/b/c, not {raw!r}")
    n = int(m.group(1))
    if n < 1:
        raise ValueError("episode number must be 1 or more")
    p = (m.group(2) or "").lower()
    if not p:
        return n
    return n * MOD + PARTS[p]


def stored(n):
    """Public '179a', file token '179A', or stored 179001 -> unique int."""
    if isinstance(n, str) and not str(n).strip().isdigit():
        return parse(n)
    return int(n)


def is_part(n):
    try:
        n = stored(n)
    except (TypeError, ValueError):
        return False
    return n >= MOD and (n % MOD) in REV


def base(n):
    n = stored(n)
    return n // MOD if is_part(n) else n


def part(n):
    n = stored(n)
    return REV.get(n % MOD, "") if is_part(n) else ""


def label(n):
    """Folder / UI token: '179' or '179a'. Accepts stored int or public '179a'."""
    n = stored(n)
    p = part(n)
    return f"{base(n)}{p}" if p else str(n)


def public(n):
    """API `number`: int 179, or string '179a'."""
    return label(n) if is_part(n) else stored(n)


def file_n(n):
    """In output names: 179 or 179A."""
    n = stored(n)
    p = part(n)
    return f"{base(n)}{p.upper()}" if p else str(n)


def sort_key(n):
    n = stored(n)
    return (base(n), part(n) or "")


def expose(row):
    """Copy a dict and set number to the public label. Keeps stored_number."""
    if not row:
        return row
    out = dict(row)
    stored = out.get("number")
    if stored is not None:
        out["stored_number"] = int(stored)
        out["number"] = public(stored)
    return out
