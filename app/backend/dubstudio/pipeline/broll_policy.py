"""When scene-edit may cut more than one B-roll into a leftover.

A ~2 s hole must stay one shot or none (two–three flashes look jumpy).
A long leftover that needs ≥8 s of picture to reach 0.80× may use several
ranked same-people / same-place shots (each ≥2 s), in a pause — not on a
talking mouth.

Opus sees the usable library (Sameer, EP165): place is a hint. Fill will not
chain a third person onto a line. Opus may still pick one extra person when
the line is *about* them (thinking / looking at / referring). If that B-roll
is worse than grouping, keep grouping. Caps (2 s min, 1 vs 3, pause not mouth)
still apply. Slow leftovers only.
"""
import time
from pathlib import Path

LONG_BROLL_S = 8.0
MAX_BROLL_PIECES = 3
LO = 0.8
SHARED_TYPES = ("reaction", "neutral", "establishing")


def is_usable_broll(shot):
    """Shot library row Opus / fill may cut as B-roll."""
    return (
        str((shot or {}).get("broll") or "").lower() in ("yes", "true", "1")
        and (shot or {}).get("type") in SHARED_TYPES
        and (shot or {}).get("location") != "mixed"
    )


def broll_people_ok(people, allowed, cast=None):
    """True when the shot has no CAST name outside this clip's speakers/listeners.

    Empty establishing (no CAST faces) is allowed. A third person is not.
    If `allowed` is empty, only shots with no CAST faces pass.
    """
    names = {p for p in (people or []) if p}
    if cast:
        names = {p for p in names if p in set(cast)}
    extra = names - set(allowed or ())
    return not extra


def _overlap(a0, a1, b0, b1):
    return max(0.0, min(a1, b1) - max(a0, b0))


def editor_broll_catalog(shots, *, need=(), allowed=None, loc=None, own_ns=(), avoid=(),
                         mid=0.0, people_of=None, cast=None, strict_people=True):
    """Usable B-roll. Place is a hint.

    `strict_people=True` (fill): drop CAST names outside speakers+listeners.
    `strict_people=False` (Opus list): extra people stay, ranked last, tagged extra.
    """
    need = set(need or ())
    allowed = set(allowed if allowed is not None else need)
    own = set(own_ns or ())
    people_of = people_of or (lambda n: [])
    rows = []
    for r in shots or []:
        if not is_usable_broll(r) or r.get("n") in own:
            continue
        if any(_overlap(r["start"], r["end"], a, b) > 0.05 for a, b in (avoid or ())):
            continue
        people = list(people_of(r["n"]) or r.get("people") or [])
        extra = not broll_people_ok(people, allowed, cast)
        if extra and strict_people:
            continue
        c = set(people)
        if cast:
            c = {p for p in c if p in set(cast)}
        if extra:
            people_rank = 9
        elif need:
            if c == need:
                people_rank = 0
            elif c & need:
                people_rank = 1
            elif not c:
                people_rank = 3
            else:
                people_rank = 2
        else:
            people_rank = 0 if r.get("type") == "establishing" else 1
        same_place = bool(loc and r.get("location") == loc)
        rows.append({
            "n": r["n"], "type": r.get("type"), "location": r.get("location"),
            "start": r["start"], "end": r["end"], "dur": float(r["end"]) - float(r["start"]),
            "people": people, "same_place": same_place, "people_rank": people_rank,
            "extra": extra,
            "dist": abs((float(r["start"]) + float(r["end"])) / 2 - float(mid or 0)),
            "shot": r,
        })
    rows.sort(key=lambda x: (0 if x["same_place"] else 1, x["people_rank"], x["dist"]))
    return rows


def hole_broll_s(dub_s, src_s, lo=LO):
    """Seconds of B-roll needed so the own clip would play at `lo`×."""
    if dub_s <= 0:
        return 0.0
    return max(0.0, float(dub_s) - float(src_s) / lo)


def is_long_broll_hole(dub_s, src_s, lo=LO, long_s=LONG_BROLL_S):
    return hole_broll_s(dub_s, src_s, lo) >= long_s


def max_broll_shots(dub_s, src_s, lo=LO, long_s=LONG_BROLL_S, max_pieces=MAX_BROLL_PIECES):
    """1 = one-or-none (short hole). >1 = several ranked shots (long hole)."""
    if is_long_broll_hole(dub_s, src_s, lo, long_s):
        return max_pieces
    return 1


def whole_sentence_broll_ok(unit, mouth_in):
    """One B-roll for the whole leftover only when own library shots exist and are quiet.

    Empty `parts` means no library shot covers the grouping span (Odyssey 78). In Python
    `set() <= {"reaction", "neutral"}` is True, so a min() over those parts used to crash.
    No own shots → do not take this shortcut; keep grouping / other fill paths.
    """
    parts = unit.get("parts") or []
    if not parts or unit.get("dialogue"):
        return False
    if {p.get("type") for p in parts} - {"reaction", "neutral"}:
        return False
    return mouth_in(min(p["us0"] for p in parts), max(p["us1"] for p in parts)) < 0.05


def allow_slow_own_after_broll(broll_s, long_s=LONG_BROLL_S):
    """A 2 s B-roll on a frozen line is a jump for almost no gain. An 8 s+ same-place
    cutaway on a 20 s hole is the extra-story cover — own clip may stay under 0.80×."""
    return float(broll_s) >= long_s


SCENE_EDIT_CACHE_RELS = (
    "scene/scene_manifest.par_cache.json",
    "scene_slowfix/broll_plan_editor.json",
    "scene_slowfix/decisions.json",
)


def park_scene_edit_cache(work_dir):
    """Move local scene-edit caches aside so Redo cannot reuse the last Opus plan."""
    w = Path(work_dir)
    old = w / "scene" / "_old" / time.strftime("%Y%m%d_%H%M%S")
    parked = []
    for rel in SCENE_EDIT_CACHE_RELS:
        cache = w / rel
        if not cache.is_file():
            continue
        old.mkdir(parents=True, exist_ok=True)
        dest = old / f"{cache.parent.name}_{cache.name}"
        cache.rename(dest)
        parked.append(str(dest))
    return parked
