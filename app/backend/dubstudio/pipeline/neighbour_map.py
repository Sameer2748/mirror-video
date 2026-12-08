"""Neighbour source pack: one dub episode, source catalog this / prev / next only.

Does not search the library, does not attach 4+ files, does not merge clocks
into one virtual timeline. Matching still uses n-1/n+1 grouping; the only extra
rule is source-file change = group break.

Files on disk (under work/):
  neighbour_map.json          exclusive ranges
  neighbour_src_prev.json     copy of ep N-1 sentences_src (optional)
  neighbour_src_next.json     copy of ep N+1 sentences_src (optional)
"""
from __future__ import annotations

import json
import re
from pathlib import Path

FILE = "neighbour_map.json"
PREV_FILE = "neighbour_src_prev.json"
NEXT_FILE = "neighbour_src_next.json"
THIS_FILE = "sentences_src.json"
DUB_FILE = "sentences_dub.json"

ROLES = ("prev", "this", "next")
WEAK = 0.10
_EMBED_MODEL = None
SAMPLE = 8
# Neighbour files are edge slices only (not a second full master).
NEIGHBOUR_MAX_SENTS = 80
STOP = {
    "the", "and", "that", "this", "with", "from", "have", "was", "were", "his", "her",
    "she", "him", "they", "them", "you", "for", "not", "but", "are", "had", "said",
    "und", "der", "die", "das", "den", "dem", "ein", "eine", "ich", "sie", "er", "es",
    "ist", "war", "nicht", "mit", "auf", "von", "dass",
}

ALIASES = {
    "caelan": "kaelyn", "kalyn": "kaelyn", "kaelin": "kaelyn", "kaelyn": "kaelyn",
    "beine": "legs", "bein": "legs",
    "durchsichtig": "transparent",
    "wiedergeburt": "rebirth",
    "geistwurzel": "spiritroot", "geistwurzeln": "spiritroot",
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


def source_file_breaks_group(a, b):
    """Hard break: two matched rows on different source files cannot share a lip group."""
    if not a or not b:
        return False
    ea, eb = a.get("src_ep"), b.get("src_ep")
    if ea is None or eb is None:
        return False
    return str(ea) != str(eb)


def allowed_src_eps(dub_ep):
    n = int(dub_ep)
    return {n - 1, n, n + 1}


def _tok(text):
    words = re.findall(r"[a-zA-Z\u00c0-\u017f']+", (text or "").lower())
    out = []
    for w in words:
        w = ALIASES.get(w, w)
        if len(w) < 3 or w in STOP:
            continue
        out.append(w)
    return out


def _bag(rows):
    bag = set()
    for r in rows:
        bag.update(_tok(r.get("text") or ""))
    return bag


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


def _sents(doc):
    if not doc:
        return []
    if isinstance(doc, list):
        rows = doc
    else:
        rows = doc.get("sentences") or []
    out = []
    for i, r in enumerate(rows):
        start = r.get("start_ms", r.get("start"))
        end = r.get("end_ms", r.get("end"))
        if start is None or end is None:
            continue
        out.append({
            "i": r.get("idx", i),
            "text": (r.get("text") or "").strip(),
            "start_ms": int(start),
            "end_ms": int(end),
        })
    return out


def load_json(p):
    p = Path(p)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def load_side_file(p):
    return _sents(load_json(p))


def load_work_sides(work):
    w = Path(work)
    this = load_side_file(w / THIS_FILE)
    dub = load_side_file(w / DUB_FILE)
    prev = load_side_file(w / PREV_FILE)
    nxt = load_side_file(w / NEXT_FILE)
    return dub, prev, this, nxt


def _slice_sample(rows, part):
    if not rows:
        return []
    k = min(SAMPLE, max(1, len(rows) // 8 or 1), len(rows))
    if part == "start":
        return rows[:k]
    if part == "end":
        return rows[-k:]
    i0 = min(len(rows) - k, max(0, len(rows) // 2))
    return rows[i0:i0 + k]


def _overlap_range(dub_part, src_rows, min_score=WEAK):
    """Exclusive first/last source index whose bag overlaps the dub part."""
    if not dub_part or not src_rows:
        return None
    target = _bag(dub_part)
    hits = []
    for r in src_rows:
        bag = set(_tok(r["text"]))
        sc = _jaccard(target, bag)
        if sc >= min_score:
            hits.append(r["i"])
    if not hits:
        # sentence-level too strict — window of 4
        best_i, best = None, 0.0
        for i in range(len(src_rows)):
            win = src_rows[i:i + 4]
            sc = _jaccard(target, _bag(win))
            if sc > best:
                best, best_i = sc, src_rows[i]["i"]
        if best < min_score or best_i is None:
            return None
        j = best_i
        return j, min(j + 3, src_rows[-1]["i"]), best
    return min(hits), max(hits), 1.0


def lexical_need(dub, prev, this, nxt):
    """prev | next | both | null from start/end overlap. Off-by-two is rejected later."""
    ds, de = _bag(_slice_sample(dub, "start")), _bag(_slice_sample(dub, "end"))
    ts, te = _bag(_slice_sample(this, "start")), _bag(_slice_sample(this, "end"))
    ns = _bag(_slice_sample(nxt, "start")) if nxt else set()
    pe = _bag(_slice_sample(prev, "end")) if prev else set()
    this_start = _jaccard(ds, ts)
    this_end = _jaccard(de, te)
    next_start = _jaccard(de, ns) if nxt else 0.0
    prev_end = _jaccard(ds, pe) if prev else 0.0
    need = None
    if prev and prev_end >= WEAK and prev_end > this_start + 0.02:
        need = "previous"
    if nxt and next_start >= WEAK and next_start > this_end + 0.02:
        need = "both" if need == "previous" else "next"
    return {
        "need": need,
        "this_start": round(this_start, 3),
        "this_end": round(this_end, 3),
        "next_start": round(next_start, 3),
        "prev_end": round(prev_end, 3),
    }


def _clamp_neighbour_range(role, src_rows, i0, i1):
    """Prev = tail of that file; next = head. This file is not clamped here."""
    if not src_rows or role == "this":
        return i0, i1
    first, last = src_rows[0]["i"], src_rows[-1]["i"]
    i0 = max(first, min(int(i0), last))
    i1 = max(i0, min(int(i1), last))
    cap = min(NEIGHBOUR_MAX_SENTS, len(src_rows))
    if role == "prev":
        i1 = last
        floor = src_rows[max(0, len(src_rows) - cap)]["i"]
        i0 = max(i0, floor)
    elif role == "next":
        i0 = first
        ceiling = src_rows[min(len(src_rows) - 1, cap - 1)]["i"]
        i1 = min(i1, ceiling)
    return i0, i1


def _file_entry(role, src_ep, src_rows, i0, i1):
    by_i = {r["i"]: r for r in src_rows}
    a, b = by_i[i0], by_i[i1]
    return {
        "role": role,
        "src_ep": int(src_ep),
        "src_i0": int(i0),
        "src_i1": int(i1),
        "start_ms": int(a["start_ms"]),
        "end_ms": int(b["end_ms"]),
        "n_sents": int(i1) - int(i0) + 1,
        "first_text": (a.get("text") or "")[:160],
        "last_text": (b.get("text") or "")[:160],
    }


def _dub_span_for_role(dub, src_rows, i0, i1):
    """Which dub indices prefer this source slice (one file per dub line)."""
    if not dub or not src_rows:
        return None
    src = [r for r in src_rows if i0 <= r["i"] <= i1]
    if not src:
        return None
    hits = []
    for d in dub:
        db = set(_tok(d["text"]))
        if not db:
            continue
        best = max((_jaccard(db, set(_tok(s["text"]))) for s in src), default=0.0)
        if best >= WEAK:
            hits.append(d["i"])
    if not hits:
        return None
    return min(hits), max(hits)


def validate_map(m, dub_ep, has_prev, has_next):
    """Reject off-by-two, 4+ files, missing edges invented, blended lines."""
    errs = []
    if not m or not isinstance(m, dict):
        return ["empty map"]
    allowed = allowed_src_eps(dub_ep)
    files = m.get("files") or []
    if len(files) > 3:
        errs.append("more than 3 source files")
    roles = []
    for f in files:
        role = f.get("role")
        ep = f.get("src_ep")
        roles.append(role)
        if role not in ROLES:
            errs.append(f"bad role {role}")
            continue
        if ep not in allowed:
            errs.append(f"src_ep {ep} not in N-1/N/N+1 for dub {dub_ep}")
        if role == "prev" and int(ep) != int(dub_ep) - 1:
            errs.append(f"prev must be {int(dub_ep)-1}, got {ep}")
        if role == "this" and int(ep) != int(dub_ep):
            errs.append(f"this must be {int(dub_ep)}, got {ep}")
        if role == "next" and int(ep) != int(dub_ep) + 1:
            errs.append(f"next must be {int(dub_ep)+1}, got {ep}")
        if role == "prev" and not has_prev:
            errs.append("prev requested but no previous episode file")
        if role == "next" and not has_next:
            errs.append("next requested but no next episode file")
        if f.get("src_i0") is None or f.get("src_i1") is None or f["src_i0"] > f["src_i1"]:
            errs.append(f"{role} bad sentence range")
    if roles.count("this") != 1:
        errs.append("map must include exactly one 'this' file")
    if roles.count("prev") > 1 or roles.count("next") > 1:
        errs.append("duplicate neighbour role")
    # exclusive: this ep's unused tail is not next's opening
    by_role = {f["role"]: f for f in files}
    if "this" in by_role and "next" in by_role:
        if by_role["this"]["src_i1"] < 0:
            errs.append("this range empty")
    dub_spans = m.get("dub") or []
    seen = []
    for d in dub_spans:
        role = d.get("role")
        if role not in by_role:
            errs.append(f"dub span role {role} has no file")
        i0, i1 = d.get("i0"), d.get("i1")
        if i0 is None and i1 is None:
            continue
        if i0 is None or i1 is None or i0 > i1:
            errs.append("bad dub span")
            continue
        for i in range(int(i0), int(i1) + 1):
            if i in seen:
                errs.append(f"dub line {i} mapped to two source files")
            seen.append(i)
    return errs


def this_only_map(dub_ep, this, via="this_only"):
    if not this:
        return None
    i0, i1 = this[0]["i"], this[-1]["i"]
    return {
        "version": 1,
        "dub_ep": int(dub_ep),
        "via": via,
        "need": None,
        "rejected": None,
        "files": [_file_entry("this", dub_ep, this, i0, i1)],
        "dub": [],
        "scores": {},
    }


def build_lexical(dub_ep, dub, prev, this, nxt, has_prev_file, has_next_file):
    """Story map from bags only. Neighbour attached only if overlap ≥ WEAK."""
    if not this:
        return None, ["no this source sentences"]
    scores = lexical_need(dub, prev, this, nxt)
    need = scores["need"]
    files = []
    dub_spans = []
    rejected = None

    if need in ("previous", "both") and (not has_prev_file or not prev):
        rejected = "no_prev_file"
        need = None if need == "previous" else "next"
    if need in ("next", "both") and (not has_next_file or not nxt):
        rejected = "no_next_file" if not rejected else rejected
        need = None if need == "next" else "previous"

    if need in ("previous", "both") and scores["prev_end"] < WEAK:
        rejected = "weak_previous"
        need = None if need == "previous" else "next"
    if need in ("next", "both") and scores["next_start"] < WEAK:
        rejected = "weak_next"
        need = None if need == "next" else "previous"

    if need in ("previous", "both") and prev:
        rng = _overlap_range(_slice_sample(dub, "start"), prev)
        if rng:
            i0, i1, _ = rng
            # exclusive: neighbour opening/tail only — from first hit to end of prev file
            i1 = prev[-1]["i"]
            i0, i1 = _clamp_neighbour_range("prev", prev, i0, i1)
            files.append(_file_entry("prev", int(dub_ep) - 1, prev, i0, i1))
            sp = _dub_span_for_role(dub, prev, i0, i1)
            if sp:
                dub_spans.append({"role": "prev", "i0": sp[0], "i1": sp[1]})
        else:
            rejected = "weak_previous"
            if need == "previous":
                need = None
            else:
                need = "next"

    i0, i1 = this[0]["i"], this[-1]["i"]
    if need in ("previous", "both"):
        # this file starts at 0; unused after a cut belongs to this ep — keep full this
        pass
    if need in ("next", "both"):
        # this file used through its end (exclusive vs next's 0:00)
        pass
    files.append(_file_entry("this", int(dub_ep), this, i0, i1))
    if dub:
        dub_spans.append({"role": "this", "i0": dub[0]["i"], "i1": dub[-1]["i"]})

    if need in ("next", "both") and nxt:
        rng = _overlap_range(_slice_sample(dub, "end"), nxt)
        if rng:
            i0n, i1n, _ = rng
            i0n = nxt[0]["i"]
            i0n, i1n = _clamp_neighbour_range("next", nxt, i0n, i1n)
            files.append(_file_entry("next", int(dub_ep) + 1, nxt, i0n, i1n))
            sp = _dub_span_for_role(dub, nxt, i0n, i1n)
            if sp:
                dub_spans.append({"role": "next", "i0": sp[0], "i1": sp[1]})
        else:
            rejected = "weak_next"
            files = [f for f in files if f["role"] != "next"]
            need = None if need == "next" else "previous"

    # One dub line → one file: clip overlapping dub spans so prev/this/next don't share lines
    dub_spans = _exclusive_dub_spans(dub_spans, dub)

    m = {
        "version": 1,
        "dub_ep": int(dub_ep),
        "via": "lexical",
        "need": need,
        "rejected": rejected,
        "files": files,
        "dub": dub_spans,
        "scores": scores,
    }
    errs = validate_map(m, dub_ep, has_prev_file, has_next_file)
    if errs:
        fallback = this_only_map(dub_ep, this, via="lexical_rejected")
        fallback["rejected"] = ";".join(errs)
        fallback["scores"] = scores
        return fallback, errs
    return m, []


def _exclusive_dub_spans(spans, dub):
    """Later neighbour spans keep their lines; this loses overlap. Prev takes the opening."""
    if not dub:
        return spans
    taken = set()
    out = []
    order = {"prev": 0, "next": 1, "this": 2}
    for sp in sorted(spans, key=lambda s: order.get(s["role"], 9)):
        i0, i1 = sp["i0"], sp["i1"]
        if i0 is None or i1 is None:
            out.append(sp)
            continue
        keep = [i for i in range(i0, i1 + 1) if i not in taken]
        if not keep:
            continue
        for i in keep:
            taken.add(i)
        out.append({"role": sp["role"], "i0": min(keep), "i1": max(keep)})
    return out


def _block(label, rows, n=8):
    if not rows:
        return f"{label}: (none)"
    seen = set()
    lines = [f"{label}:"]

    def add(chunk, mark=None):
        if mark:
            lines.append(mark)
        for r in chunk:
            key = r["i"]
            if key in seen:
                continue
            seen.add(key)
            lines.append(f"  #{r['i']} [{r['start_ms']}] {r['text'][:180]}")

    add(rows[:n])
    if len(rows) > 2 * n:
        mid0 = max(n, len(rows) // 2 - n // 2)
        add(rows[mid0:mid0 + n], "  ...")
        add(rows[-n:], "  ...")
    elif len(rows) > n:
        add(rows[-n:], "  ...")
    return "\n".join(lines)


def parse_claude_map(raw, dub_ep, dub, prev, this, nxt, has_prev_file, has_next_file):
    files = []
    by_src = {"prev": prev, "this": this, "next": nxt}
    for f in raw.get("files") or []:
        role = f.get("role")
        if role not in ROLES:
            continue
        src_rows = by_src.get(role) or []
        if not src_rows:
            continue
        i0 = int(f.get("src_i0", src_rows[0]["i"]))
        i1 = int(f.get("src_i1", src_rows[-1]["i"]))
        i0 = max(src_rows[0]["i"], min(i0, src_rows[-1]["i"]))
        i1 = max(i0, min(i1, src_rows[-1]["i"]))
        i0, i1 = _clamp_neighbour_range(role, src_rows, i0, i1)
        ep = int(f.get("src_ep", int(dub_ep) + {"prev": -1, "this": 0, "next": 1}[role]))
        files.append(_file_entry(role, ep, src_rows, i0, i1))
    if not any(f["role"] == "this" for f in files) and this:
        files.insert(0, _file_entry("this", dub_ep, this, this[0]["i"], this[-1]["i"]))
    dub_spans = []
    for d in raw.get("dub") or []:
        if d.get("role") in ROLES and d.get("i0") is not None:
            dub_spans.append({"role": d["role"], "i0": int(d["i0"]), "i1": int(d["i1"])})
    dub_spans = _exclusive_dub_spans(dub_spans, dub)
    need = raw.get("need")
    if need not in ("previous", "next", "both", None):
        need = None
    m = {
        "version": 1,
        "dub_ep": int(dub_ep),
        "via": "claude",
        "need": need,
        "rejected": None,
        "files": files,
        "dub": dub_spans,
        "scores": {},
        "reason": raw.get("reason"),
    }
    m = _force_full_this(m, dub_ep, this)
    m = _fill_need_neighbours(m, dub_ep, dub, prev, nxt)
    m = snap_join_cut(m, dub, prev, this, nxt)
    errs = validate_map(m, dub_ep, has_prev_file, has_next_file)
    return m, errs


def _force_full_this(m, dub_ep, this):
    """Unused edge on this file stays on this ep — never shrink the this range."""
    if not this or not m:
        return m
    others = [f for f in (m.get("files") or []) if f.get("role") != "this"]
    files = others + [_file_entry("this", dub_ep, this, this[0]["i"], this[-1]["i"])]
    order = {"prev": 0, "this": 1, "next": 2}
    files.sort(key=lambda f: order.get(f["role"], 9))
    m["files"] = files
    return m


def _fill_need_neighbours(m, dub_ep, dub, prev, nxt):
    """If Claude said previous/next but omitted the file, attach only with a lexical guard."""
    if not m:
        return m
    roles = {f["role"] for f in m.get("files") or []}
    need = m.get("need")
    files = list(m.get("files") or [])
    if need in ("previous", "both") and prev and "prev" not in roles:
        rng = _overlap_range(_slice_sample(dub, "start"), prev)
        if rng and rng[2] >= WEAK:
            i0, i1 = _clamp_neighbour_range("prev", prev, rng[0], prev[-1]["i"])
            files.append(_file_entry("prev", int(dub_ep) - 1, prev, i0, i1))
        else:
            m["rejected"] = "weak_previous"
    if need in ("next", "both") and nxt and "next" not in roles:
        rng = _overlap_range(_slice_sample(dub, "end"), nxt)
        if rng and rng[2] >= WEAK:
            i0, i1 = _clamp_neighbour_range("next", nxt, nxt[0]["i"], rng[1])
            files.append(_file_entry("next", int(dub_ep) + 1, nxt, i0, i1))
        else:
            m["rejected"] = ((m.get("rejected") or "") + ";weak_next").strip(";")
    order = {"prev": 0, "this": 1, "next": 2}
    files.sort(key=lambda f: order.get(f["role"], 9))
    m["files"] = files
    return m


def _best_line_score(text, rows):
    bag = set(_tok(text))
    if not bag or not rows:
        return 0.0
    return max((_jaccard(bag, set(_tok(r["text"]))) for r in rows), default=0.0)


def _snap_lex_score(text, rows):
    """Jaccard, with a bump when a long content word is shared (rebirth / transparent / legs)."""
    bag = set(_tok(text))
    if not bag or not rows:
        return 0.0
    best = 0.0
    for r in rows:
        other = set(_tok(r["text"]))
        sc = _jaccard(bag, other)
        shared = bag & other
        if any(len(w) >= 6 for w in shared):
            sc = max(sc, 0.16)
        if sc > best:
            best = sc
    return best


def _embed_max_scores(queries, pools):
    """queries: list[str]; pools: list[list[str]] → list[list[float]] max cosine per query per pool.

    Skipped under pytest so unit tests stay lexical. Needs MiniLM cache used by matching.
    """
    import os
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    cache = Path.home() / ".cache/dubstitch_models"
    if not cache.is_dir():
        return None
    try:
        from sentence_transformers import SentenceTransformer, util
    except ImportError:
        return None
    global _EMBED_MODEL
    if _EMBED_MODEL is None:
        _EMBED_MODEL = SentenceTransformer(
            "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
            cache_folder=str(cache),
        )
    model = _EMBED_MODEL
    qv = model.encode(queries, convert_to_tensor=True, show_progress_bar=False)
    out = []
    for pool in pools:
        if not pool:
            out.append([0.0] * len(queries))
            continue
        pv = model.encode(pool, convert_to_tensor=True, show_progress_bar=False)
        sim = util.cos_sim(qv, pv)
        out.append([float(sim[i].max()) for i in range(len(queries))])
    return out


def snap_join_cut(m, dub, prev, this, nxt):
    """Put the dub cut on the real file join (this tail vs next head), not Claude's early guess."""
    if not m or not dub:
        return m
    by = {f["role"]: dict(f) for f in m.get("files") or []}
    if "next" not in by or not nxt or not this:
        return m
    head = nxt[:60]
    tail = this[-30:]
    end_beats = dub[-1:]
    embed = _embed_max_scores(
        [d["text"] for d in dub],
        [[r["text"] for r in head], [r["text"] for r in tail]],
    )
    weak, margin = (0.55, 0.08) if embed is not None else (0.12, 0.02)
    last_this = None
    frozen = False
    start = max(0, len(dub) // 2)  # next-file join is at the dub end, not the opening
    for i, d in enumerate(dub):
        if i < start:
            continue
        nh = embed[0][i] if embed is not None else _snap_lex_score(d["text"], head)
        th = embed[1][i] if embed is not None else _snap_lex_score(d["text"], tail)
        prefers_this = th >= weak and th > nh + margin
        prefers_next = nh >= weak and nh > th + margin
        if frozen:
            continue
        if prefers_this:
            last_this = d["i"]
        elif last_this is not None and prefers_next:
            frozen = True
    if last_this is None:
        return m
    cut = last_this + 1
    if cut > dub[-1]["i"]:
        return m
    src_last = nxt[0]["i"]
    best = 0.0
    next_end_embed = _embed_max_scores(
        [s["text"] for s in nxt],
        [[d["text"] for d in end_beats]],
    ) if embed is not None else None
    for j, s in enumerate(nxt):
        sc = next_end_embed[0][j] if next_end_embed is not None else _best_line_score(s["text"], end_beats)
        if sc > best:
            best, src_last = sc, s["i"]
    if best < weak:
        src_last = min(nxt[-1]["i"], nxt[0]["i"] + NEIGHBOUR_MAX_SENTS - 1)
    i0n, i1n = _clamp_neighbour_range("next", nxt, nxt[0]["i"], src_last)
    by["next"] = _file_entry("next", by["next"]["src_ep"], nxt, i0n, i1n)
    spans = [{"role": "this", "i0": dub[0]["i"], "i1": max(dub[0]["i"], cut - 1)},
             {"role": "next", "i0": cut, "i1": dub[-1]["i"]}]
    if "prev" in by:
        prev_sp = next((s for s in (m.get("dub") or []) if s.get("role") == "prev"), None)
        if prev_sp:
            spans.insert(0, prev_sp)
    m["dub"] = _exclusive_dub_spans(spans, dub)
    m["files"] = list(by.values())
    m["files"].sort(key=lambda f: {"prev": 0, "this": 1, "next": 2}.get(f["role"], 9))
    m["join_snapped"] = True
    m["join_dub_cut"] = cut
    return m


def claude_story_map(dub_ep, dub, prev, this, nxt, chat):
    """One text-only call: three source scripts (N-1, N, N+1), exclusive ranges, no vibe."""
    has_prev, has_next = bool(prev), bool(nxt)
    prompt = (
        f"Dub episode {dub_ep}. Map START and END of this dub onto source videos.\n"
        f"Allowed source files ONLY: previous=show ep {int(dub_ep)-1}, this=show ep {dub_ep}, "
        f"next=show ep {int(dub_ep)+1}. Never N-2 or N+2. Never invent a missing file.\n"
        "Compare DUB START to: previous file TAIL, and this file START/MIDDLE.\n"
        "Compare DUB END to: this file END, and next file HEAD.\n"
        "If the dub START is the previous file's last minutes, set need=previous (or both) and include role=prev.\n"
        "If the dub END is the next file's opening minutes, set need=next (or both) and include role=next.\n"
        "German vs English: match by names and distinctive beats (not word-for-word). "
        "A dub end that is the next file's opening scene MUST include next, even if that beat is not line 0 of next.\n"
        "The cut is the FIRST dub line that matches NEXT HEAD (or LAST dub line that still matches THIS/PREV TAIL). "
        "Do not start 'next' while the dub is still the previous file's last lines (sunlight / seed / rebirth stay on this).\n"
        "next src_i1 must include the last next beat the dub uses (e.g. transparent spirit root), not only the first 10 lines.\n"
        "If previous/next is the SAME video as this (duplicate), ignore that neighbour.\n"
        "If the neighbour is only an adapted beat with no real line overlap, omit it.\n"
        "Always include role=this covering the FULL this source file. One dub line → one source file.\n"
        "You MUST return exact sentence indexes so matching only runs inside those windows:\n"
        "files[].src_i0/src_i1 = first and last SOURCE sentence on that file (copy the # from the lists).\n"
        "dub[].i0/i1 = first and last DUB sentence that uses that file. No overlap. No mixing two files on one dub line.\n"
        "Compact JSON only:\n"
        '{"need":null,"files":[{"role":"this","src_ep":N,"src_i0":0,"src_i1":10}],'
        '"dub":[{"role":"this","i0":0,"i1":10}]}\n'
        "need is previous | next | both | null. files[].role is prev | this | next.\n\n"
        + _block("DUB START", dub[:10] if dub else [], n=10)
        + "\n" + _block("DUB END", dub[-10:] if dub else [], n=10)
        + "\n\n" + _block(
            f"SOURCE prev ep {int(dub_ep)-1} TAIL only",
            (prev[-40:] if prev else []),
            n=40,
        )
        + "\n\n" + _block(f"SOURCE this ep {dub_ep} start/mid/end", this)
        + "\n\n" + _block(
            f"SOURCE next ep {int(dub_ep)+1} HEAD only",
            (nxt[:50] if nxt else []),
            n=50,
        )
    )
    text, usage = chat(prompt)
    from dubstudio import ai
    raw = ai.extract_json(text)
    if not isinstance(raw, dict):
        raise ValueError("neighbour map reply was not an object")
    m, errs = parse_claude_map(raw, dub_ep, dub, prev, this, nxt, has_prev, has_next)
    m["usage"] = usage
    if errs:
        m["rejected"] = ";".join(errs)
        m["via"] = "claude_rejected"
        # never keep illegal files
        m["files"] = [f for f in m["files"] if f["role"] == "this" or (
            f["src_ep"] in allowed_src_eps(dub_ep)
            and not (f["role"] == "prev" and not has_prev)
            and not (f["role"] == "next" and not has_next)
        )]
        if not any(f["role"] == "this" for f in m["files"]) and this:
            m["files"] = [_file_entry("this", dub_ep, this, this[0]["i"], this[-1]["i"])]
        m["files"] = [f for f in m["files"] if f["src_ep"] in allowed_src_eps(dub_ep)]
        errs2 = validate_map(m, dub_ep, has_prev, has_next)
        if errs2:
            fb, _ = build_lexical(dub_ep, dub, prev, this, nxt, has_prev, has_next)
            if fb:
                fb["rejected"] = m["rejected"]
                fb["usage"] = usage
                return fb, errs
    return m, errs


def build_from_work(work, dub_ep, has_prev_file=None, has_next_file=None, chat=None):
    dub, prev, this, nxt = load_work_sides(work)
    if has_prev_file is None:
        has_prev_file = bool(prev)
    if has_next_file is None:
        has_next_file = bool(nxt)
    m, errs = None, ["no this source sentences"]
    if chat and this:
        try:
            m, errs = claude_story_map(dub_ep, dub, prev, this, nxt, chat)
        except Exception as e:
            m, errs = None, [str(e)]
    if m is None:
        m, errs = build_lexical(dub_ep, dub, prev, this, nxt, has_prev_file, has_next_file)
    if m:
        m = _force_full_this(m, dub_ep, this)
        m = snap_join_cut(m, dub, prev, this, nxt)
        m["pack"] = pack_slice_specs(m)
        save(work, m)
    return m, errs


def concat_src_rows(work):
    """Tagged source list for prep.json: local clocks, src_ep on every row. No virtual timeline."""
    m = load(work)
    if not m or not m.get("files"):
        return None
    _, prev, this, nxt = load_work_sides(work)
    by_role = {"prev": prev, "this": this, "next": nxt}
    out = []
    idx = 0
    for f in m["files"]:
        rows = by_role.get(f["role"]) or []
        i0, i1 = int(f["src_i0"]), int(f["src_i1"])
        for r in rows:
            if r["i"] < i0 or r["i"] > i1:
                continue
            out.append({
                "idx": idx,
                "local_i": r["i"],
                "start_ms": r["start_ms"],
                "end_ms": r["end_ms"],
                "text": r["text"],
                "src_ep": int(f["src_ep"]),
                "src_role": f["role"],
            })
            idx += 1
    return out or None


def pack_slice_specs(m, pad_ms=8000):
    """Range clips for RunPod — not full masters. Full files stay on R2."""
    if not m:
        return []
    out = []
    for f in m.get("files") or []:
        start = max(0, int(f["start_ms"]) - pad_ms)
        end = int(f["end_ms"]) + pad_ms
        out.append({
            "role": f["role"],
            "src_ep": int(f["src_ep"]),
            "start_ms": start,
            "end_ms": end,
            "src_i0": f["src_i0"],
            "src_i1": f["src_i1"],
        })
    return out


def _cue_src_ep(cue):
    if cue is None:
        return None
    if isinstance(cue, dict):
        return cue.get("src_ep")
    return getattr(cue, "src_ep", None)


def fill_dub_roles(m, n_dub):
    """Every dub line → one role. Trailing holes after 'this' stay on next when need=next."""
    roles = [None] * int(n_dub)
    for sp in m.get("dub") or []:
        i0, i1 = sp.get("i0"), sp.get("i1")
        if i0 is None or i1 is None:
            continue
        for i in range(int(i0), int(i1) + 1):
            if 0 <= i < len(roles):
                roles[i] = sp.get("role")
    need = m.get("need")
    file_roles = {f.get("role") for f in (m.get("files") or [])}
    if need in ("next", "both") and "next" in file_roles:
        for i in range(len(roles) - 1, -1, -1):
            if roles[i] == "this":
                break
            if roles[i] is None:
                roles[i] = "next"
    if need in ("previous", "both") and "prev" in file_roles:
        for i in range(len(roles)):
            if roles[i] == "this":
                break
            if roles[i] is None:
                roles[i] = "prev"
    for i, r in enumerate(roles):
        if r is None:
            roles[i] = "this"
    return roles


def dub_allowed_src_ep(m, dub_i, n_dub=None):
    """Which source episode Claude assigned this dub line to. One file per line."""
    if not m:
        return None
    role_ep = {f["role"]: int(f["src_ep"]) for f in (m.get("files") or []) if f.get("src_ep") is not None}
    n = n_dub
    if n is None:
        n = 0
        for sp in m.get("dub") or []:
            if sp.get("i1") is not None:
                n = max(n, int(sp["i1"]) + 1)
        n = max(n, int(dub_i) + 1)
    roles = fill_dub_roles(m, n)
    if 0 <= int(dub_i) < len(roles):
        return role_ep.get(roles[int(dub_i)])
    return role_ep.get("this")


def mask_similarity(sim, src, m):
    """Auto-match may only look at the source file Claude mapped this dub line to.

    Stops a DE4 middle line matching the previous episode's leftover rows on the concat.
    """
    if not sim or not m or not src:
        return sim
    by_ep = {}
    for j, cue in enumerate(src):
        by_ep.setdefault(_cue_src_ep(cue), []).append(j)
    out = [list(row) for row in sim]
    for i, row in enumerate(out):
        ep = dub_allowed_src_ep(m, i, n_dub=len(out))
        allowed = set(by_ep.get(ep, []))
        if not allowed:
            continue
        for j in range(len(row)):
            if j not in allowed:
                out[i][j] = -1.0
    return out


def restrict_decisions_to_map(p, D, m):
    """After Claude n-1/n+1: drop a hit that sits on the wrong source file for that dub span."""
    if not p or not D or not m:
        return D
    src = p.get("src") or []
    n_dub = len(p.get("dub") or [])
    gap = D.setdefault("gap", {})
    assign = D.setdefault("assign", {})
    for k in list(assign):
        i = int(k)
        want = dub_allowed_src_ep(m, i, n_dub=n_dub)
        s = assign[k].get("src")
        j = s[0] if isinstance(s, list) else s
        if want is None or j is None or j >= len(src):
            continue
        if _cue_src_ep(src[j]) is not None and str(_cue_src_ep(src[j])) != str(want):
            gap[str(i)] = f"story map: this dub line uses source ep {want} only"
            assign.pop(k)
    groups = []
    for g in D.get("groups") or []:
        s = g.get("src")
        a0 = s[0] if isinstance(s, list) else s
        mem = list(g.get("members") or [])
        keep = []
        for i in mem:
            want = dub_allowed_src_ep(m, i, n_dub=n_dub)
            if want is None or a0 is None or a0 >= len(src):
                keep.append(i)
                continue
            if str(_cue_src_ep(src[a0])) == str(want):
                keep.append(i)
            else:
                gap[str(i)] = f"story map: this dub line uses source ep {want} only"
        if keep:
            groups.append({**g, "members": keep})
    D["groups"] = groups
    return D


def apply_src_ep_to_rows(rows, src_cues):
    """Copy src_ep from the tagged source cue onto each matched mapping row."""
    if not rows:
        return rows
    for r in rows:
        j = r.get("src")
        if j is None:
            r.setdefault("src_ep", None)
            continue
        cue = src_cues[j] if j < len(src_cues) else None
        ep = getattr(cue, "src_ep", None) if cue is not None else None
        if ep is None and isinstance(cue, dict):
            ep = cue.get("src_ep")
        r["src_ep"] = ep
    return rows
