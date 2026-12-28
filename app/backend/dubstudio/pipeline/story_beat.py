"""After both SRTs/sentences exist: does this dub's story start/middle/end sit in this source video?

Does not change matching, groups, lip play, unused-edge, scene-edit stretch, or step order.
Unmatched dub time is gapped so later steps do not fill it with the wrong picture or B-roll.
"""
import json
import re
from pathlib import Path

FILE = "story_beat.json"
GAP_REASON = "story beat: no source in this video"
# Pause when this much of the dub has no beat in this source file (not 100% line match).
MAX_UNMATCHED = 0.30
SAMPLE = 8
STOP = {
    "the", "and", "that", "this", "with", "from", "have", "was", "were", "his", "her",
    "she", "him", "they", "them", "you", "for", "not", "but", "are", "had", "said",
    "und", "der", "die", "das", "den", "dem", "ein", "eine", "ich", "sie", "er", "es",
    "ist", "war", "nicht", "mit", "auf", "von", "dass", "ein",
}


def path(work):
    return Path(work) / FILE


def load(work):
    p = path(work)
    if not p.is_file():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def save(work, data):
    p = path(work)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    return data


def allows_analyze(work):
    d = load(work)
    return bool(d and (d.get("ok") or d.get("proceed")))


def _rows(work, side):
    p = Path(work) / f"sentences_{side}.json"
    if not p.is_file():
        return []
    doc = json.loads(p.read_text(encoding="utf-8"))
    out = []
    for i, r in enumerate(doc.get("sentences") or []):
        if r.get("start_ms") is None or r.get("end_ms") is None:
            continue
        out.append({
            "i": r.get("idx", i),
            "text": (r.get("text") or "").strip(),
            "start_ms": int(r["start_ms"]),
            "end_ms": int(r["end_ms"]),
        })
    return out


def _sample(rows, part):
    if not rows:
        return []
    k = min(SAMPLE, max(1, len(rows) // 8 or 1), len(rows))
    if part == "start":
        return rows[:k]
    if part == "end":
        return rows[-k:]
    i0 = min(len(rows) - k, max(0, len(rows) // 2))
    return rows[i0:i0 + k]


def _fmt_ms(ms):
    s = max(0, int(ms) // 1000)
    return f"{s // 60:02d}:{s % 60:02d}"


def _block(label, rows):
    lines = [f"{label}:"]
    for r in rows:
        lines.append(f"  [{_fmt_ms(r['start_ms'])}] {r['text'][:160]}")
    return "\n".join(lines)


def _tokens(text):
    return {w for w in re.findall(r"[A-Za-zÀ-ÿ]{3,}", (text or "").lower()) if w not in STOP}


def _overlap(a_rows, b_rows):
    a = _tokens(" ".join(r["text"] for r in a_rows))
    b = _tokens(" ".join(r["text"] for r in b_rows))
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def lexical_guess(dub, src):
    """Cheap start/mid/end overlap when Claude is missing. Same-language tests; DE/EN needs Claude."""
    ds, dm, de = _sample(dub, "start"), _sample(dub, "mid"), _sample(dub, "end")
    ss, sm, se = _sample(src, "start"), _sample(src, "mid"), _sample(src, "end")
    start_start, mid_src0, end_end = _overlap(ds, ss), _overlap(dm, ss), _overlap(de, se)
    start = "same" if start_start >= 0.12 and start_start >= mid_src0 else "none"
    end = "same" if end_end >= 0.12 else "none"
    middle = "same"
    ov0, ov1 = (dub[0]["start_ms"] if dub else 0), (dub[-1]["end_ms"] if dub else 0)
    sv0, sv1 = (src[0]["start_ms"] if src else 0), (src[-1]["end_ms"] if src else 0)
    need = None
    if mid_src0 > start_start + 0.04 and mid_src0 >= 0.08:
        start, middle = "none", "src_start_is_dub_middle"
        ov0 = dm[0]["start_ms"] if dm else ov0
        sv0 = src[0]["start_ms"] if src else sv0
        need = "previous"
        end = "none" if _overlap(de, se) < 0.12 else "src_has_more_after_dub_end"
    return {
        "start": start, "middle": middle, "end": end,
        "overlap_dub_start_ms": ov0, "overlap_dub_end_ms": ov1,
        "overlap_src_start_ms": sv0, "overlap_src_end_ms": sv1,
        "need_other_source": need,
        "reason": "lexical start/middle/end overlap (no Claude)",
        "via": "lexical",
    }


def _claude_check(dub, src, chat):
    prompt = (
        "Two scripts for what should be the SAME episode: DUB (localized) vs SOURCE (original video).\n"
        "Scenes can be longer or shorter. Names can differ. Beats must still line up.\n"
        "Compare START, MIDDLE, END. Do not require 100% line match.\n"
        "start/middle/end each: same | none | src_start_is_dub_middle | dub_start_is_src_middle | src_has_more_after_dub_end\n"
        "overlap_*_ms: the time range that IS the same story in this source file (dub clock and source clock).\n"
        "need_other_source: previous | next | null\n"
        "JSON only:\n"
        '{"start":"...","middle":"...","end":"...","overlap_dub_start_ms":0,"overlap_dub_end_ms":0,'
        '"overlap_src_start_ms":0,"overlap_src_end_ms":0,"need_other_source":null,"reason":"one short sentence"}\n\n'
        + _block("DUB START", _sample(dub, "start")) + "\n"
        + _block("DUB MIDDLE", _sample(dub, "mid")) + "\n"
        + _block("DUB END", _sample(dub, "end")) + "\n\n"
        + _block("SOURCE START", _sample(src, "start")) + "\n"
        + _block("SOURCE MIDDLE", _sample(src, "mid")) + "\n"
        + _block("SOURCE END", _sample(src, "end")) + "\n"
    )
    from dubstudio import ai
    text, usage = chat(prompt)
    data = ai.extract_json(text)
    if not isinstance(data, dict):
        raise ValueError("story beat reply was not an object")
    data["via"] = "claude"
    data["usage"] = usage
    return data


def _ms(d, key, default=0):
    try:
        return int(d.get(key) if d.get(key) is not None else default)
    except (TypeError, ValueError):
        return int(default)


def finalize(work, dub, src, raw):
    total = max(1, (dub[-1]["end_ms"] if dub else 1) - (dub[0]["start_ms"] if dub else 0))
    ov0 = max(_ms(raw, "overlap_dub_start_ms", dub[0]["start_ms"] if dub else 0), dub[0]["start_ms"] if dub else 0)
    ov1 = min(_ms(raw, "overlap_dub_end_ms", dub[-1]["end_ms"] if dub else 0), dub[-1]["end_ms"] if dub else 0)
    if ov1 < ov0:
        ov0, ov1 = (dub[0]["start_ms"] if dub else 0), (dub[-1]["end_ms"] if dub else 0)
    overlap = max(0, ov1 - ov0)
    unmatched_share = max(0.0, 1.0 - overlap / total)
    start, end = str(raw.get("start") or "none"), str(raw.get("end") or "none")
    beats_ok = start == "same" or end == "same"
    # DE vs EN lexical overlap is ~0, so start/end stay "none" even when the overlap
    # window is the whole dub. Claude empty-JSON then blocked every such episode
    # (Sameer, live: matching 100% / start none / end none). Do not stop later steps
    # unless the clock itself says a big piece is missing, or lexical found src-in-our-middle.
    via = str(raw.get("via") or "")
    cross_lang_guess = (
        via == "lexical"
        and start == "none"
        and end == "none"
        and str(raw.get("middle") or "") == "same"
        and unmatched_share < MAX_UNMATCHED
    )
    ok = unmatched_share < MAX_UNMATCHED and (beats_ok or cross_lang_guess)
    match_pct = int(round((1.0 - unmatched_share) * 100))
    data = {
        "ok": ok,
        "proceed": False,
        "start": start,
        "middle": str(raw.get("middle") or "none"),
        "end": end,
        "overlap_dub_start_ms": ov0,
        "overlap_dub_end_ms": ov1,
        "overlap_src_start_ms": _ms(raw, "overlap_src_start_ms"),
        "overlap_src_end_ms": _ms(raw, "overlap_src_end_ms"),
        "need_other_source": raw.get("need_other_source"),
        "reason": str(raw.get("reason") or "")[:400],
        "matching_pct": match_pct,
        "unmatching_pct": 100 - match_pct,
        "unmatched_share": round(unmatched_share, 4),
        "via": raw.get("via"),
        "usage": raw.get("usage"),
        "n_dub": len(dub),
        "n_src": len(src),
    }
    return save(work, data)


def check(work, chat=None):
    """Write story_beat.json. Uses Claude when `chat` is set; else lexical overlap."""
    dub, src = _rows(work, "dub"), _rows(work, "src")
    if not dub or not src:
        return save(work, {
            "ok": False, "proceed": False, "start": "none", "middle": "none", "end": "none",
            "matching_pct": 0, "unmatching_pct": 100, "unmatched_share": 1,
            "reason": "no sentences yet", "via": "missing",
        })
    raw = None
    if chat is not None:
        last_ex = None
        for _try in range(2):
            try:
                raw = _claude_check(dub, src, chat)
                last_ex = None
                break
            except Exception as ex:
                last_ex = ex
        if raw is None:
            raw = lexical_guess(dub, src)
            raw["reason"] = f"Claude failed ({str(last_ex)[:120]}); used lexical guess"
    if raw is None:
        raw = lexical_guess(dub, src)
    return finalize(work, dub, src, raw)


def proceed(work):
    d = load(work) or {}
    d["proceed"] = True
    return save(work, d)


def is_edge_miss(d):
    """True when this source file covers the start or the end, but not both.

    Missing last half (EP199b) or missing first half: black + render, no B-roll.
    Start and end both found, hole in the middle: editor fills that gap.
    """
    if not d or d.get("ok"):
        return False
    start_ok = str(d.get("start") or "none") != "none"
    end_ok = str(d.get("end") or "none") != "none"
    return start_ok != end_ok


def uses_overlap_window(d):
    return bool(d and (d.get("proceed") or is_edge_miss(d)))


def _cue_ms(row):
    if isinstance(row, dict):
        return int(row.get("start_ms") or 0), int(row.get("end_ms") or 0)
    return int(getattr(row, "start_ms", 0) or 0), int(getattr(row, "end_ms", 0) or 0)


def overlap_row_set(work, dub=None):
    """Dub rows whose time sits in story-beat overlap (this source's story). None = no file / no window."""
    d = load(work)
    if not d:
        return None
    ov0, ov1 = _ms(d, "overlap_dub_start_ms"), _ms(d, "overlap_dub_end_ms")
    if ov1 <= ov0:
        return None
    if dub is None:
        dub = _rows(work, "dub")
    if not dub:
        p = Path(work) / "prep.json"
        if p.is_file():
            try:
                dub = (json.loads(p.read_text(encoding="utf-8")).get("dub") or [])
            except (OSError, ValueError):
                dub = []
    out = set()
    for i, row in enumerate(dub):
        a, b = _cue_ms(row)
        mid = (a + b) / 2
        if ov0 <= mid <= ov1:
            out.add(i)
    return out


def unmatched_indices(work, dub=None):
    d = load(work)
    if not uses_overlap_window(d):
        return set()
    ov0, ov1 = _ms(d, "overlap_dub_start_ms"), _ms(d, "overlap_dub_end_ms")
    if dub is None:
        dub = _rows(work, "dub")
    if not dub:
        p = Path(work) / "prep.json"
        if p.is_file():
            try:
                dub = (json.loads(p.read_text(encoding="utf-8")).get("dub") or [])
            except (OSError, ValueError):
                dub = []
    out = set()
    for i, row in enumerate(dub):
        a, b = _cue_ms(row)
        mid = (a + b) / 2
        if mid < ov0 or mid > ov1:
            out.add(i)
    return out


# Live episodes, share of lines outside the window that match the source in story order with a good score:
# the source really lacks that part: 0-0.45; the check was wrong (WBTITALYUS 26, WOBMESP 511, TGSEEDESP 69): 0.54-0.93.
WRONG_WINDOW_SHARE = 0.5
WRONG_WINDOW_ROWS = 5


def widen_to_matches(work, auto, dub):
    """The story check reads only a few lines. Where the lines it left out do match this source, in order, it was
    wrong: the window grows over them, so good matches are kept and nothing there is called "not in the source"."""
    d = load(work)
    if not d or not auto or not dub:
        return d
    ov0, ov1 = _ms(d, "overlap_dub_start_ms"), _ms(d, "overlap_dub_end_ms")
    if ov1 <= ov0:
        return d
    good = {int(k) for k, v in auto.items() if v.get("kind") == "DP match" and float(v.get("score") or 0) >= 0.5}
    mids = [sum(_cue_ms(r)) / 2 for r in dub]
    first, last = _cue_ms(dub[0])[0], _cue_ms(dub[-1])[1]
    new0, new1 = ov0, ov1
    before, after = [i for i, m in enumerate(mids) if m < ov0], [i for i, m in enumerate(mids) if m > ov1]
    wrong = lambda rows: len(rows) >= WRONG_WINDOW_ROWS and sum(i in good for i in rows) / len(rows) >= WRONG_WINDOW_SHARE
    if wrong(before):
        new0 = first
    if wrong(after):
        new1 = last
    if (new0, new1) == (ov0, ov1):
        return d
    share = max(0.0, 1.0 - (new1 - new0) / max(1, last - first))
    pct = int(round((1.0 - share) * 100))
    d.update(checked_window=[ov0, ov1], checked_pct=d.get("matching_pct"), overlap_dub_start_ms=new0,
             overlap_dub_end_ms=new1, matching_pct=pct, unmatching_pct=100 - pct, unmatched_share=round(share, 4))
    if new0 == first:
        d["start"] = "same"
    if new1 == last:
        d["end"] = "same"
    if share < MAX_UNMATCHED:
        d.update(ok=True, proceed=False, need_other_source=None)
    print(f"story check said {d['checked_pct']}% of the dub is in this source, but the lines it left out match: "
          f"now {pct}%", flush=True)
    return save(work, d)


def drop_unmatched_auto(work, auto, dub):
    """Leave auto_match as-is for the overlapping story; drop matches in the missing span."""
    widen_to_matches(work, auto, dub)
    idxs = unmatched_indices(work, dub)
    if not idxs or not auto:
        return auto
    return {k: v for k, v in auto.items() if int(k) not in idxs}


def stamp_story_gaps(work, decisions):
    idxs = unmatched_indices(work)
    if not idxs:
        return decisions
    gap = decisions.setdefault("gap", {})
    for i in idxs:
        gap[str(i)] = GAP_REASON
        for key in ("confirm", "assign", "repeat"):
            (decisions.get(key) or {}).pop(str(i), None)
    groups = []
    for g in decisions.get("groups") or []:
        members = [m for m in (g.get("members") or []) if m not in idxs]
        if members:
            groups.append({**g, "members": members})
    decisions["groups"] = groups
    return decisions


def story_gap_n(work, decisions=None):
    if decisions is None:
        p = Path(work) / "decisions.json"
        if not p.is_file():
            return 0
        decisions = json.loads(p.read_text(encoding="utf-8"))
    idxs = unmatched_indices(work)
    n = 0
    for k, reason in (decisions.get("gap") or {}).items():
        try:
            i = int(k)
        except (TypeError, ValueError):
            continue
        if i in idxs or GAP_REASON in str(reason):
            n += 1
    return n


def unmatched_row_set(work):
    """Rows that must not get B-roll: missing start/end half, and any not-found gap (middle waits for the editor)."""
    out = unmatched_indices(work)
    p = Path(work) / "decisions.json"
    if not p.is_file():
        return out
    try:
        D = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out
    for k in (D.get("gap") or {}):
        try:
            out.add(int(k))
        except (TypeError, ValueError):
            pass
    return out


def unmatched_covers(work, t0, t1):
    """True when this leftover (seconds on the dub) sits in the missing story span."""
    d = load(work)
    if not uses_overlap_window(d):
        return False
    a, b = t0 * 1000, t1 * 1000
    ov0, ov1 = _ms(d, "overlap_dub_start_ms"), _ms(d, "overlap_dub_end_ms")
    mid = (a + b) / 2
    return mid < ov0 or mid > ov1


def warning_message(d):
    if not d:
        return "Story beat check has no result"
    if d.get("ok"):
        return (f"Story beats match this source ({d.get('matching_pct')}% overlapping). "
                f"Start {d.get('start')}, middle {d.get('middle')}, end {d.get('end')}.")
    extra = ""
    need = d.get("need_other_source")
    if need == "previous":
        extra = " The missing start is likely the previous source episode."
    elif need == "next":
        extra = " The missing end is likely the next source episode."
    return (
        f"Story is not matching this source video: {d.get('matching_pct')}% matches, "
        f"{d.get('unmatching_pct')}% does not. "
        f"Start {d.get('start')}, middle {d.get('middle')}, end {d.get('end')}. "
        f"{d.get('reason') or ''}{extra} "
        "You can still make only the matching part: that slice is rendered (missing half stays black). "
        "Rows with no match in the middle stay gaps for the editor, then you Render."
    ).strip()
