#!/usr/bin/env python3
"""Local neighbour-source pack on five God Seed episodes (text only, no GPU, no factory).

Usage:
  python3 local_neighbour_godseed.py [start_ep] [count]
Default: episodes 1–5 from /tmp/godseed_tx.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dubstudio.pipeline import neighbour_map as nm

TX = Path("/tmp/godseed_tx")
OUT = Path("/tmp/godseed_neighbour_local")


def load_tx(ep, side):
    p = TX / f"ep{ep}_sentences_{side}.json"
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def src_sig(doc):
    if not doc:
        return None
    sents = doc.get("sentences") or []
    return "\n".join((r.get("text") or "") for r in sents[:6])


def stage(ep, prev_ok, next_ok):
    w = OUT / f"ep{ep}"
    if w.exists():
        shutil.rmtree(w)
    w.mkdir(parents=True)
    src = load_tx(ep, "src")
    dub = load_tx(ep, "dub")
    if not src or not dub:
        return None
    (w / "sentences_src.json").write_text(json.dumps(src), encoding="utf-8")
    (w / "sentences_dub.json").write_text(json.dumps(dub), encoding="utf-8")
    this_sig = src_sig(src)
    if prev_ok:
        prev = load_tx(ep - 1, "src")
        if prev and src_sig(prev) != this_sig:
            (w / nm.PREV_FILE).write_text(json.dumps(prev), encoding="utf-8")
    if next_ok:
        nxt = load_tx(ep + 1, "src")
        if nxt and src_sig(nxt) != this_sig:
            (w / nm.NEXT_FILE).write_text(json.dumps(nxt), encoding="utf-8")
    return w


def main():
    start = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    count = int(sys.argv[2]) if len(sys.argv) > 2 else 5
    eps = list(range(start, start + count))
    chat = None
    try:
        from dubstudio import ai
        if ai.available():
            chat = lambda prompt: ai.chat(
                prompt, model="claude-sonnet-5-5", max_tokens=2500, reasoning={"effort": "low"}
            )
            print("story-map: Claude (one call per ep, text only)")
        else:
            print("story-map: lexical only (no AI key) — DE/EN overlap is weak")
    except Exception as e:
        print(f"story-map: lexical ({e})")
    print(f"God Seed neighbour pack local: eps {eps[0]}–{eps[-1]}")
    print(f"transcripts: {TX}")
    # Quoted story map (DE1–5): show N−1 / N / N+1 files, skip duplicate same video.
    expected = {
        1: ("this",),
        2: ("this", "next"),
        3: ("this",),
        4: ("prev", "this"),
        5: ("this", "next"),
    }
    rows = []
    failed = []
    for ep in eps:
        has_prev = (ep - 1) in eps or (TX / f"ep{ep-1}_sentences_src.json").is_file()
        has_next = (ep + 1) in eps or (TX / f"ep{ep+1}_sentences_src.json").is_file()
        # batch edges of THIS test window: do not invent files outside 1..N of the show,
        # but neighbouring transcripts on disk are allowed (real N-1/N+1).
        w = stage(ep, has_prev, has_next)
        if not w:
            print(f"  EP{ep}: missing transcripts — skip")
            continue
        # window edges of the 5-ep test still may use show neighbours if files exist;
        # first of the WHOLE show (ep 1) must not invent prev.
        if ep == 1 and (w / nm.PREV_FILE).is_file():
            (w / nm.PREV_FILE).unlink()
        m, errs = nm.build_from_work(w, ep, chat=chat)
        concat = nm.concat_src_rows(w) or []
        pack = (m or {}).get("pack") or []
        files = (m or {}).get("files") or []
        src_eps = [f["src_ep"] for f in files]
        allowed = nm.allowed_src_eps(ep)
        extra = [e for e in src_eps if e not in allowed]
        roles = [f["role"] for f in files]
        n_this = sum(1 for r in concat if r.get("src_role") == "this")
        n_prev = sum(1 for r in concat if r.get("src_role") == "prev")
        n_next = sum(1 for r in concat if r.get("src_role") == "next")
        want = expected.get(ep)
        got = tuple(r for r in ("prev", "this", "next") if r in roles)
        story_ok = (want is None) or (got == want)
        rec = {
            "ep": ep,
            "need": (m or {}).get("need"),
            "via": (m or {}).get("via"),
            "rejected": (m or {}).get("rejected"),
            "src_eps": src_eps,
            "roles": roles,
            "expected": list(want) if want else None,
            "story_ok": story_ok,
            "reason": (m or {}).get("reason"),
            "concat": len(concat),
            "n_prev": n_prev,
            "n_this": n_this,
            "n_next": n_next,
            "pack": pack,
            "scores": (m or {}).get("scores"),
            "errs": errs,
            "extra_illegal": extra,
        }
        rows.append(rec)
        flag = "ILLEGAL" if extra else ("PASS" if story_ok else "FAIL")
        if extra or not story_ok:
            failed.append(ep)
        print(
            f"  EP{ep} [{flag}] want={list(want) if want else '-'} got={list(got)} "
            f"src={src_eps} via={rec['via']} need={rec['need']} rejected={rec['rejected']}"
        )
        print(
            f"         concat={len(concat)} (prev {n_prev} / this {n_this} / next {n_next}) "
            f"cut={ (m or {}).get('join_dub_cut') } dub={ (m or {}).get('dub') } "
            f"pack={[(p['src_ep'], p['start_ms'], p['end_ms']) for p in pack]}"
        )
        if extra:
            print(f"    !! extra source files {extra} — v1 must not attach these")
        if not story_ok:
            print(f"    !! AI start/end map != quoted story {want}")
        if errs:
            print(f"    validate: {errs}")

    # group-break sanity on a fake join
    fake_ok = nm.source_file_breaks_group({"src_ep": eps[0]}, {"src_ep": eps[0] + 1})
    print(f"group-break src_ep change: {fake_ok}")
    outp = OUT / "summary.json"
    outp.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    print(f"wrote {outp}")
    illegal = [r for r in rows if r["extra_illegal"]]
    print(f"story PASS {sum(1 for r in rows if r.get('story_ok'))}/{len(rows)}")
    if illegal:
        sys.exit(2)
    if failed:
        sys.exit(3)
    if not rows:
        sys.exit(1)


if __name__ == "__main__":
    main()
