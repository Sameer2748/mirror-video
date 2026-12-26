"""Map cleanup geometry through a Mirro timeline. Codex EP18 formulas, native W×H.

Matching / grouping is not changed. This only reads manifest_groups + geometry.
Unsupported overlays/crops/ramps are flagged, never guessed.
"""
from __future__ import annotations

import bisect
import math
import re
from . import ZOOM_CAP, ZOOM_LIMIT
from .geometry import GeometryError, fps_of, require_geometry, margin_of


class MappingError(GeometryError):
    pass


def parse_srt(text):
    cues = []
    raw = (text or "").replace("\r\n", "\n").strip()
    for block in re.split(r"\n\s*\n", raw):
        lines = block.splitlines()
        j = next((i for i, x in enumerate(lines) if "-->" in x), None)
        if j is None:
            continue
        a, b = lines[j].split("-->", 1)

        def stamp(s):
            h, m, x = s.replace(",", ".").split(":")
            return int(h) * 3600 + int(m) * 60 + float(x)

        text_l = re.sub(r"<[^>]+>", "", " ".join(x.strip() for x in lines[j + 1:] if x.strip()))
        cues.append((stamp(a.strip()), stamp(b.strip().split()[0]), text_l))
    cues.sort()
    return cues


def source_time_for_output(clip, t):
    """u = (final - out_start) / (out_end - out_start); source = src_start + u * (src_end - src_start)."""
    o0, o1 = float(clip["output_start_s"]), float(clip["output_end_s"])
    s0, s1 = float(clip["source_start_s"]), float(clip["source_end_s"])
    if o1 <= o0:
        raise MappingError(f"invalid output bounds {clip.get('clip_id')}")
    u = max(0.0, min(1.0, (t - o0) / (o1 - o0)))
    return s0 + u * (s1 - s0)


def output_end_of(clip):
    if "output_end_s" in clip:
        return float(clip["output_end_s"])
    speed = float(clip.get("speed") or 1) or 1
    if speed <= 0:
        raise MappingError(f"non-positive speed is not supported: {clip.get('clip_id')}")
    return float(clip["output_start_s"]) + (float(clip["source_end_s"]) - float(clip["source_start_s"])) / speed


def _unsupported(clip):
    reasons = []
    if clip.get("overlay"):
        reasons.append("overlay")
    if clip.get("crop") is not None:
        reasons.append("crop")
    if float(clip.get("rotation_deg") or 0) != 0:
        reasons.append("rotation")
    if float(clip.get("speed") or 1) < 0:
        reasons.append("reverse")
    track = clip.get("track") or "V1"
    if track not in ("V1", "v1", ""):
        reasons.append(f"track {track}")
    return reasons


def clips_from_manifest(manifest, *, source_id, cleaned_id, opening_s=0.0, ending_s=0.0, src_dur_s=None,
                        opening_src_s=0.0):
    """Native manifest_groups.json → Codex-shaped clip list. Opening pad is source opening_src_s + opening_s at 1×."""
    segs = list((manifest or {}).get("segments") or [])
    clips = []
    opening_s = float(opening_s or 0)
    if opening_s > 0.001:
        clips.append({
            "clip_id": "opening",
            "kind": "episode",
            "source_id": source_id,
            "source_video_id": source_id,
            "cleaned_video_id": cleaned_id,
            "source_start_s": float(opening_src_s or 0),
            "source_end_s": float(opening_src_s or 0) + opening_s,
            "output_start_s": 0.0,
            "output_end_s": opening_s,
            "speed": 1.0,
            "track": "V1",
            "incoming_transition": {"type": "continue"},
        })
    for i, s in enumerate(segs):
        if not isinstance(s, dict):
            continue
        it0 = float(s.get("it_start_ms") or 0) / 1000.0
        it1 = float(s.get("it_end_ms") or 0) / 1000.0
        us0 = float(s.get("us_start_ms") or 0) / 1000.0
        us1 = float(s.get("us_end_ms") or 0) / 1000.0
        if it1 <= it0:
            continue
        black = bool(s.get("black"))
        # An imported clip (`video`) is another picture: the cleaning data says nothing about it. B-roll reused
        # from this same source is ordinary cleaned footage and keeps its data.
        broll = bool(s.get("video"))
        kind = "black" if black else ("broll" if broll else "episode")
        sid = s.get("source_id") or (f"import:{s['video']}" if broll else source_id)
        cid = s.get("cleaned_video_id") or (cleaned_id if kind == "episode" else sid)
        speed = (us1 - us0) / (it1 - it0) if (it1 - it0) > 1e-6 else 1.0
        clips.append({
            "clip_id": str(s.get("clip_id") or f"seg{i}"),
            "kind": kind,
            "source_id": sid,
            "source_video_id": sid,
            "cleaned_video_id": cid,
            "source_start_s": us0,
            "source_end_s": us1,
            "output_start_s": opening_s + it0,
            "output_end_s": opening_s + it1,
            "speed": speed,
            "track": "V1",
            "incoming_transition": {"type": "cut" if i else "continue"},
            "black": black,
            "broll": broll,
            "clip_zoom": s.get("zoom"),
            "clip_pan": (s.get("pan_x"), s.get("pan_y")),
        })
    if ending_s and src_dur_s:
        last = clips[-1]["output_end_s"] if clips else opening_s
        clips.append({
            "clip_id": "ending",
            "kind": "episode",
            "source_id": source_id,
            "source_video_id": source_id,
            "cleaned_video_id": cleaned_id,
            "source_start_s": float(src_dur_s) - float(ending_s),
            "source_end_s": float(src_dur_s),
            "output_start_s": last,
            "output_end_s": last + float(ending_s),
            "speed": 1.0,
            "track": "V1",
            "incoming_transition": {"type": "continue"},
        })
    return clips


def validate_clips(clips, geo):
    flags = []
    require_geometry(geo)
    if not clips:
        raise MappingError("empty timeline")
    if abs(float(clips[0]["output_start_s"])) > 0.001:
        flags.append({"kind": "timeline", "message": "timeline does not start at output time 0"})
    src_id = geo["source_video_id"]
    clean_id = geo["cleaned_video_id"]
    n = len(geo["frames"])
    sfps = fps_of(geo)
    src_dur = n / sfps
    prev_end = None
    for i, c in enumerate(clips):
        for r in _unsupported(c):
            flags.append({"kind": "unsupported", "clip_id": c.get("clip_id"), "message": r})
        c["output_end_s"] = output_end_of(c)
        if prev_end is not None and abs(c["output_start_s"] - prev_end) > 0.02:
            flags.append({"kind": "timeline", "clip_id": c.get("clip_id"),
                          "message": "gap or overlap vs previous clip — not guessed"})
        prev_end = c["output_end_s"]
        if c.get("kind") == "black":
            flags.append({"kind": "unknown", "clip_id": c.get("clip_id"), "message": "black fill has no cleanup geometry"})
            continue
        if c.get("kind") == "broll" and c.get("source_video_id") != src_id:
            flags.append({"kind": "broll", "clip_id": c.get("clip_id"),
                          "message": "B-roll uses a different source; episode geometry is not applied"})
            continue
        if c.get("source_video_id") != src_id or c.get("cleaned_video_id") != clean_id:
            flags.append({"kind": "identity", "clip_id": c.get("clip_id"),
                          "message": "clip source/cleaned id does not match cleanup data"})
            continue
        if c["source_start_s"] < -0.001 or c["source_end_s"] <= c["source_start_s"]:
            flags.append({"kind": "bounds", "clip_id": c.get("clip_id"), "message": "invalid source in/out"})
        if c["source_end_s"] > src_dur + 1.0 / sfps:
            flags.append({"kind": "bounds", "clip_id": c.get("clip_id"), "message": "source out is past cleanup media"})
    blocking = [f for f in flags if f["kind"] in ("unsupported", "identity")]
    return flags, blocking


def clip_box(box, clip, w, h):
    """Where the cleaned box sits after the clip's own zoom / pan (dubstitch.crop_filter, same numbers)."""
    try:
        z = max(1.0, min(float(clip.get("clip_zoom") or 1), 8.0))
    except (TypeError, ValueError):
        z = 1.0
    if not box or z <= 1.001:
        return box
    px, py = clip.get("clip_pan") or (None, None)
    if px is None and py is None:
        fx, fy = 0.5, 1.0                                   # B-roll zoom is anchored at the bottom
    else:
        fx = (max(-1.0, min(1.0, float(px or 0))) + 1) / 2
        fy = (max(-1.0, min(1.0, float(py or 0))) + 1) / 2
    left, top = (w - w / z) * fx, (h - h / z) * fy
    x1, y1 = max(0, round((box[0] - left) * z)), max(0, round((box[1] - top) * z))
    x2, y2 = min(w, round((box[2] - left) * z)), min(h, round((box[3] - top) * z))
    return [x1, y1, x2, y2] if x2 > x1 and y2 > y1 else None


def mapped_frame(clips, geo, t):
    starts = [c["output_start_s"] for c in clips]
    i = max(0, min(len(clips) - 1, bisect.bisect_right(starts, t) - 1))
    c = clips[i]
    if t < c["output_start_s"] - 1e-6 or t >= c.get("output_end_s", 0) - 1e-9:
        # still pick nearest clip but mark unknown if outside
        pass
    if c.get("kind") == "black" or (
        c.get("kind") == "broll" and c.get("source_video_id") != geo.get("source_video_id")
    ):
        return c, None, None
    s = source_time_for_output(c, t)
    frames = geo["frames"]
    sfps = fps_of(geo)
    n = max(0, min(len(frames) - 1, math.floor(s * sfps)))
    return c, s, frames[n]


def build_runs(clips, geo, out_fps):
    flags, blocking = validate_clips(clips, geo)
    if blocking:
        raise MappingError("; ".join(f['message'] for f in blocking))
    last = clips[-1]["output_end_s"]
    n_out = int(math.ceil(last * out_fps - 1e-9))
    runs = []
    for i in range(max(n_out, 1)):
        t = i / out_fps
        c, s, f = mapped_frame(clips, geo, t)
        if f is None:
            row = {"clip_id": c["clip_id"], "shot": None, "box": None, "zoom": 1.0, "unknown": True}
        else:
            row = {
                "clip_id": c["clip_id"],
                "shot": f["shot_start_frame"],
                "box": clip_box(f.get("box_xyxy_px"), c, geo["width"], geo["height"]),
                "zoom": 1.0,
                "unknown": f.get("status") == "unknown",
            }
        if runs and all(runs[-1].get(k) == row.get(k) for k in ("clip_id", "shot", "box", "unknown")):
            runs[-1]["end_frame"] = i + 1
        else:
            runs.append({"start_frame": i, "end_frame": i + 1, **row})
    return {
        "fps": out_fps,
        "source_fps": fps_of(geo),
        "zoom_limit": zoom_limit_of(geo),
        "margin": margin_of(geo),
        "clips": clips,
        "runs": runs,
        "flags": flags,
        "status": geo.get("provenance") or "",
        "source_video_id": geo["source_video_id"],
        "cleaned_video_id": geo["cleaned_video_id"],
        "width": geo["width"],
        "height": geo["height"],
    }


def cue_at(cues, t):
    starts = [c[0] for c in cues]
    k = bisect.bisect_right(starts, t) - 1
    if k < 0 or t >= cues[k][1]:
        return None
    return k


def upcoming_cue(cues, t):
    starts = [c[0] for c in cues]
    k = bisect.bisect_right(starts, t)
    if k < len(cues):
        return k
    return (len(cues) - 1) if cues else None


def zoom_limit_of(geo):
    """The limit this cleaning data asks for, else the one for every show."""
    try:
        v = float(geo.get("zoom_limit") or ZOOM_LIMIT)
    except (TypeError, ValueError):
        return ZOOM_LIMIT
    return v if .05 <= v <= 1 else ZOOM_LIMIT


def required_zoom(box, text_h, frame_h, limit=ZOOM_LIMIT):
    """1 (no zoom) unless the repaired area is taller than `limit` of the picture. Then the smallest zoom that leaves that
    share of the height (never less than the text needs): the rest goes out at the bottom. Capped later."""
    if not box:
        return 1.0
    y1, y2, h = float(box[1]), float(box[3]), float(frame_h)
    keep = max(limit * h, float(text_h))
    if y2 - y1 <= keep:
        return 1.0
    return max(1.0, h / max(y2, 1.0), (h - keep) / max(y1, 1.0))


_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uff66-\uff9f\uac00-\ud7af]")
_NO_LINE_START = set("、。，．！？」』）〉》】ーぁぃぅぇぉっゃゅょァィゥェォッャュョ・…!?,.)")


def _pieces(text):
    """(piece, joiner) in order. Japanese / Chinese has no spaces, so it may break between any two characters."""
    if not _CJK.search(text or ""):
        return [(w, " ") for w in (text or "").split() or [""]]
    words = text.split()
    if sum(len(w) == 1 for w in words) > 0.6 * len(words):   # dynsrt writes "彼 を 引 き": those gaps are not spaces
        words = ["".join(words)]
    out = []
    for word in words:
        for k, ch in enumerate(word):
            if out and k and ch in _NO_LINE_START:
                out[-1] = (out[-1][0] + ch, out[-1][1])
            else:
                out.append((ch, "" if k else " "))
    return out or [("", " ")]


def measure_text_height(text, *, frame_w, font_path, max_size=40, min_size=22, pad_v=26, max_lines=2):
    from PIL import Image, ImageDraw, ImageFont
    draw = ImageDraw.Draw(Image.new("RGB", (max(int(frame_w), 64), 64)))
    maxw = int(frame_w * 840 / 960)
    for size in range(max_size, min_size - 1, -1):
        font = ImageFont.truetype(font_path, size)
        lines, line = [], ""
        for word, joiner in _pieces(text):
            v = (line + joiner + word).strip()
            if line and draw.textbbox((0, 0), v, font=font)[2] > maxw:
                lines.append(line)
                line = word
            else:
                line = v
        if line:
            lines.append(line)
        if len(lines) <= max_lines:
            break
    lh = round(size * 1.25)
    tw = max((draw.textbbox((0, 0), x, font=font)[2] for x in lines), default=0)
    return {
        "font_size": size,
        "lines": lines,
        "line_h": lh,
        "text_w": tw,
        "box_h": len(lines) * lh + pad_v,
        "font": font,
    }


HELD_S = .3            # what the cleaning data shows for a shorter time is a slip of the mask, not the subtitle


def plan_shot_zoom(mapped, cues, layouts, *, zoom_cap=ZOOM_CAP):
    """One zoom per continuous source shot (Codex groups + merge same shot)."""
    runs = mapped["runs"]
    byid = {c["clip_id"]: c for c in mapped["clips"]}
    groups = []
    last_shot = None
    last_clip = None
    fps = mapped["fps"]
    h = mapped["height"]
    for r in runs:
        c = byid[r["clip_id"]]
        trans = (c.get("incoming_transition") or {}).get("type") or "cut"
        new = r["shot"] != last_shot or (last_clip != r["clip_id"] and trans != "continue")
        if new or not groups:
            groups.append({
                "id": len(groups),
                "start_frame": r["start_frame"],
                "end_frame": r["end_frame"],
                "source_shot": r["shot"],
                "required_zoom": 1.0,
                "active_frames": 0,
                "missing_frames": 0,
                "no_cue_frames": 0,
                "capped_frames": 0,
                "gap_with_cleanup": 0,
                "needs": {},
            })
        g = groups[-1]
        g["end_frame"] = r["end_frame"]
        r["group_id"] = g["id"]
        last_clip, last_shot = r["clip_id"], r["shot"]
        for i in range(r["start_frame"], r["end_frame"]):
            t = i / fps
            k = cue_at(cues, t)
            box = r.get("box")
            if k is None:
                g["no_cue_frames"] += 1
                if box is not None:
                    g["gap_with_cleanup"] += 1
                    k = upcoming_cue(cues, t)
                if k is None:
                    continue
            else:
                g["active_frames"] += 1
            if box is None:
                g["missing_frames"] += 1
                continue
            bh = layouts[k]["box_h"] if k is not None else 0
            need = required_zoom(box, bh, h, mapped.get("zoom_limit") or ZOOM_LIMIT)
            g["required_zoom"] = max(g["required_zoom"], need)
            g["needs"][need] = g["needs"].get(need, 0) + 1
            if need > zoom_cap:
                g["capped_frames"] += 1
    # merge adjacent editorial fragments of the same source shot
    merged, remap = [], {}
    for old in groups:
        if merged and merged[-1]["source_shot"] == old["source_shot"] and old["source_shot"] is not None:
            g = merged[-1]
            g["end_frame"] = old["end_frame"]
            g["required_zoom"] = max(g["required_zoom"], old["required_zoom"])
            for k in ("active_frames", "missing_frames", "no_cue_frames", "capped_frames", "gap_with_cleanup"):
                g[k] += old[k]
            for need, n in old["needs"].items():
                g["needs"][need] = g["needs"].get(need, 0) + n
        else:
            g = dict(old)
            g["id"] = len(merged)
            merged.append(g)
        remap[old["id"]] = g["id"]
    for g in merged:
        needs = g.pop("needs")
        if mapped.get("margin") and needs:            # our own cleaning: a mask that was bigger for a frame or two zooms nothing
            hold = min(HELD_S * fps, sum(needs.values()) / 3)
            g["required_zoom"] = next((v for v in sorted(needs, reverse=True) if sum(n for q, n in needs.items() if q >= v) >= hold), 1.0)
        g["zoom"] = min(zoom_cap, g["required_zoom"])
    for r in runs:
        r["shot"] = remap.get(r.get("group_id"), r.get("group_id"))
        r["zoom"] = merged[r["shot"]]["zoom"] if r["shot"] is not None and r["shot"] < len(merged) else 1.0
    mapped = dict(mapped)
    mapped["shots"] = merged
    mapped["formula"] = (
        "per cue box height + transformed repair width, fixed maximum required zoom per continuous "
        f"source shot, capped {zoom_cap}"
    )
    return mapped


def transformed_box(box, z, w, h):
    """Top-anchored crop, then scale back to W×H (Codex 960 square, generalized)."""
    size_h = round(h / z)
    size_w = round(w / z)
    left = (w - size_w) // 2
    sx = w / max(size_w, 1)
    sy = h / max(size_h, 1)
    x1, y1, x2, y2 = box
    return [
        max(0, (x1 - left) * sx),
        max(0, y1 * sy),
        min(w, (x2 - left) * sx),
        min(h, y2 * sy),
    ]
