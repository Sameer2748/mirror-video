#!/usr/bin/env python3
"""God Seed EP2 local end-to-end after neighbour matching.

Locked steps: sheet → manifest → groups (size 7, max-drift 500, no trim-fast)
→ render → verify. Dummy source videos (this + next) so two files keep local clocks.
Does not change grouping membership or stretch rules.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "pipeline_tools"))

from dubstudio.pipeline import neighbour_map as nm  # noqa: E402
import dubstitch as ds  # noqa: E402

WORK = Path("/tmp/godseed_neighbour_local/ep2")
OUT = WORK / "out"
MEDIA = WORK / "media"
PY = sys.executable
STITCH = ROOT / "pipeline_tools" / "dubstitch.py"


def run_cmd(*args):
    cmd = [PY, str(STITCH), *args]
    print("+", " ".join(cmd[-8:]), flush=True)
    subprocess.run(cmd, check=True, cwd=str(ROOT / "pipeline_tools"))


def ff(*args):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)


def srt_from_sentences(doc, dest):
    lines = []
    for i, r in enumerate(doc.get("sentences") or [], start=1):
        a, b = int(r["start_ms"]), int(r["end_ms"])
        def ts(ms):
            h, ms = divmod(ms, 3600000)
            m, ms = divmod(ms, 60000)
            s, ms = divmod(ms, 1000)
            return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
        lines.append(f"{i}\n{ts(a)} --> {ts(b)}\n{(r.get('text') or '').strip()}\n")
    dest.write_text("\n".join(lines), encoding="utf-8")


def dummy_media():
    MEDIA.mkdir(parents=True, exist_ok=True)
    m = nm.load(WORK)
    dub = json.loads((WORK / "sentences_dub.json").read_text())["sentences"]
    this = json.loads((WORK / "sentences_src.json").read_text())["sentences"]
    nxt = json.loads((WORK / "neighbour_src_next.json").read_text())["sentences"]
    dub_s = (int(dub[-1]["end_ms"]) + 500) / 1000
    this_s = (int(this[-1]["end_ms"]) + 500) / 1000
    nxt_f = next(f for f in m["files"] if f["role"] == "next")
    nxt_s = (int(nxt_f["end_ms"]) + 500) / 1000
    dub_wav = MEDIA / "dub.wav"
    this_mp4 = MEDIA / "src_ep2.mp4"
    next_mp4 = MEDIA / "src_ep3.mp4"
    if not dub_wav.is_file():
        ff("-f", "lavfi", "-i", f"anullsrc=r=44100:cl=mono", "-t", f"{dub_s:.3f}", str(dub_wav))
    if not this_mp4.is_file():
        ff("-f", "lavfi", "-i", f"color=c=0x2244aa:s=640x360:r=25", "-t", f"{this_s:.3f}",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(this_mp4))
    if not next_mp4.is_file():
        ff("-f", "lavfi", "-i", f"color=c=0xaa4422:s=640x360:r=25", "-t", f"{nxt_s:.3f}",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(next_mp4))
    srt_from_sentences({"sentences": dub}, WORK / "dub.srt")
    srt_from_sentences({"sentences": this}, WORK / "src.srt")
    return dub_wav, this_mp4, next_mp4


def write_config(dub_wav, this_mp4, next_mp4):
    OUT.mkdir(parents=True, exist_ok=True)
    cfg = {
        "dub_srt": str(WORK / "dub.srt"),
        "dub_audio": str(dub_wav),
        "src_srt": str(WORK / "src.srt"),
        "src_video": str(this_mp4),
        "src_videos": {"2": str(this_mp4), "3": str(next_mp4)},
        "models": str(Path.home() / ".cache/dubstitch_models"),
        "labels": "DE,US",
        "sheet_out": str(OUT / "godseed_ep2_de_us_mapping.xlsx"),
        "groups_review": str(OUT / "godseed_ep2_dynamic_groups_review.xlsx"),
        "manifest": "manifest.json",
    }
    (WORK / "config.json").write_text(json.dumps(cfg, indent=1), encoding="utf-8")
    return cfg


def audit_groups():
    m = nm.load(WORK)
    rows = {r["idx"]: r for r in json.loads((WORK / "rows.json").read_text())["rows"]}
    G = json.loads((WORK / "manifest_groups.json").read_text())
    segs = G["segments"]
    mixed = []
    join_break = False
    for s in segs:
        if s.get("black"):
            continue
        r = rows.get(s.get("it_idx"))
        if r and r.get("src_ep") is not None:
            if s.get("src_ep") is not None and str(s["src_ep"]) != str(r["src_ep"]):
                mixed.append(("stamp", s["it_idx"], s.get("src_ep"), r["src_ep"]))
        vid = s.get("video") or ""
        if s.get("src_ep") == 3 and "src_ep3" not in vid:
            mixed.append(("video3", s.get("it_idx"), vid))
        if s.get("src_ep") == 2 and "src_ep2" not in vid:
            mixed.append(("video2", s.get("it_idx"), vid))
    for g in G.get("groups") or []:
        eps = {rows[s["it_idx"]]["src_ep"] for s in g.get("segments") or [] if s.get("it_idx") in rows}
        if len(eps) > 1:
            mixed.append(("group", g.get("it0"), eps))
        mem = [s["it_idx"] for s in g.get("segments") or []]
        if 130 in mem and 131 in mem:
            mixed.append(("join_in_one_group", mem))
        if mem and max(mem) == 130:
            join_break = True
        if mem and min(mem) == 131:
            join_break = True
    # consecutive segs at the cut
    idxs = [s["it_idx"] for s in segs if not s.get("black")]
    for a, b in zip(idxs, idxs[1:]):
        if a == 130 and b == 131:
            join_break = True
    print(f"groups: {len(G.get('groups') or [])}  segs={len(segs)}  join_split={join_break}  issues={mixed[:8]}")
    if mixed:
        raise SystemExit(f"EP2 groups mixed source files: {mixed[:8]}")
    if not join_break:
        raise SystemExit("EP2 groups did not split at D130/D131")
    return G


def main():
    if not (WORK / "decisions.json").is_file() or not (WORK / "prep.json").is_file():
        raise SystemExit("run local_neighbour_match.py 2 1 first")
    print("EP2 e2e: dummy media + locked sheet/manifest/groups/render/verify")
    dub_wav, this_mp4, next_mp4 = dummy_media()
    write_config(dub_wav, this_mp4, next_mp4)
    run_cmd("sheet", "--work", str(WORK), "--labels", "DE,US",
            "--out", str(OUT / "godseed_ep2_de_us_mapping.xlsx"))
    run_cmd("manifest", "--work", str(WORK))
    run_cmd("groups", "--work", str(WORK), "--size", "7", "--max-drift", "500", "--no-lipsync")
    G = audit_groups()
    outv = str(WORK / "video_groups_nosubs.mp4")
    run_cmd("render", "--work", str(WORK), "--subs", "keep", "--workers", "4", "--out", outv)
    run_cmd("verify", "--work", str(WORK), "--workers", "4")
    print(f"EP2 e2e OK  groups={len(G.get('groups') or [])}  render={outv}")


if __name__ == "__main__":
    main()
