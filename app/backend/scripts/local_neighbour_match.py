#!/usr/bin/env python3
"""Phase C local: locked DP + Claude matching on the neighbour concat list (God Seed 1–5).

Does not change grouping membership or stretch. Source rows are tagged src_ep.
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "pipeline_tools"))

from dubstudio.pipeline import neighbour_map as nm  # noqa: E402
from dubstudio.pipeline import ai_match  # noqa: E402
from dubstudio.pipeline import decisions as dec  # noqa: E402
import dubstitch as ds  # noqa: E402

OUT = Path("/tmp/godseed_neighbour_local")
MODELS = Path.home() / ".cache/dubstitch_models"
SCRIPTS = ROOT / "pipeline_tools"
PYTHON = sys.executable


def work_dir(ep):
    return OUT / f"ep{ep}"


def cue_src(packed):
    return [
        ds.Cue(i, r["start_ms"], r["end_ms"], r["text"], src_ep=r.get("src_ep"))
        for i, r in enumerate(packed)
    ]


def cue_dub(work):
    doc = json.loads((work / "sentences_dub.json").read_text(encoding="utf-8"))
    out = []
    for i, r in enumerate(doc.get("sentences") or []):
        if r.get("end_ms") is None or r.get("start_ms") is None:
            continue
        if r["end_ms"] <= r["start_ms"]:
            continue
        out.append(ds.Cue(len(out), int(r["start_ms"]), int(r["end_ms"]), r.get("text") or ""))
    return out


def write_prep(work, dub, src, sim, auto):
    prep = dict(
        dub=[ds.asdict(c) for c in dub],
        src=[ds.asdict(c) for c in src],
        sim=[[round(x, 5) for x in row] for row in sim],
        auto={str(k): v for k, v in auto.items()},
    )
    (work / "prep.json").write_text(json.dumps(prep, ensure_ascii=False), encoding="utf-8")
    return prep


def by_file(auto, src):
    c = Counter()
    for i, v in auto.items():
        j = v.get("src")
        if j is None or j >= len(src):
            continue
        c[getattr(src[j], "src_ep", None)] += 1
    return dict(c)


def run_dp(ep):
    work = work_dir(ep)
    packed = nm.concat_src_rows(work)
    if not packed:
        raise SystemExit(f"ep{ep}: no concat — run story-map first")
    dub = cue_dub(work)
    src = cue_src(packed)
    print(f"EP{ep} embed dub={len(dub)} src={len(src)} files={sorted({c.src_ep for c in src})}", flush=True)
    sim = ds.similarity([c.text for c in dub], [c.text for c in src], str(MODELS))
    nmap = nm.load(work)
    if nmap:
        sim = nm.mask_similarity(sim, src, nmap)
        print(f"  masked sim to Claude dub→src_ep windows", flush=True)
    auto = ds.auto_match(sim)
    write_prep(work, dub, src, sim, auto)
    unmatched = [i for i in range(len(dub)) if i not in auto]
    files = by_file(auto, src)
    rec = {
        "ep": ep,
        "dub": len(dub),
        "src": len(src),
        "matched": len(auto),
        "unmatched": len(unmatched),
        "by_src_ep": files,
        "roles": [f["role"] for f in (nm.load(work) or {}).get("files") or []],
    }
    print(
        f"  DP {rec['matched']}/{rec['dub']} matched, {rec['unmatched']} gaps, by src_ep {files}",
        flush=True,
    )
    return rec


def run_claude(ep, rec):
    work = work_dir(ep)

    def check(spec):
        return dec.check_spec(work, spec, PYTHON, SCRIPTS, "DE,US")

    def log(m):
        print(f"  AI {m}", flush=True)

    r = ai_match.auto_match(work, check, log=log)
    D = json.loads((work / "decisions.json").read_text(encoding="utf-8")) if (work / "decisions.json").is_file() else {}
    p = json.loads((work / "prep.json").read_text(encoding="utf-8"))
    moved = ai_match.attach_thought_gaps(p, D, log=log)
    nmap = nm.load(work)
    if nmap:
        D = nm.restrict_decisions_to_map(p, D, nmap)
    if moved or nmap:
        (work / "decisions.json").write_text(json.dumps(D, indent=1, ensure_ascii=False), encoding="utf-8")
    src = p.get("src") or []
    file_hits = Counter()
    placed = 0
    for i, _ in enumerate(p.get("dub") or []):
        s = ai_match._src_from_decisions(D, p, i)
        if s is None:
            continue
        placed += 1
        j = s[0] if isinstance(s, list) else s
        if isinstance(j, int) and j < len(src):
            file_hits[src[j].get("src_ep")] += 1
    rec["claude_rows"] = r.get("rows")
    rec["not_found"] = len(r.get("not_found") or [])
    rec["low"] = len(r.get("low") or [])
    rec["after_attach"] = placed
    rec["claude_by_src_ep"] = dict(file_hits)
    rec["usage"] = (r.get("usage") or {})
    print(
        f"  Claude rows={rec['claude_rows']} not_found={rec['not_found']} "
        f"placed={placed} by src_ep {dict(file_hits)} attach={moved}",
        flush=True,
    )
    return rec


def main():
    start = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    count = int(sys.argv[2]) if len(sys.argv) > 2 else 5
    eps = list(range(start, start + count))
    print("Phase C: matching on neighbour concat (locked DP + Claude n-1/n+1)")
    rows = []
    for ep in eps:
        rec = run_dp(ep)
        rec = run_claude(ep, rec)
        rows.append(rec)
    outp = OUT / "match_summary.json"
    outp.write_text(json.dumps(rows, indent=2, default=str), encoding="utf-8")
    print(f"wrote {outp}")
    for rec in rows:
        print(
            f"EP{rec['ep']}: DP {rec['matched']}/{rec['dub']} → Claude not_found={rec['not_found']} "
            f"placed={rec.get('after_attach')} files={rec.get('claude_by_src_ep')}"
        )


if __name__ == "__main__":
    main()
