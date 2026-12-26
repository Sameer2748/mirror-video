"""Shot-stable zoom + gap empty-boxes. Codex render_shot_stable_gap, native size."""
from __future__ import annotations

import json
import math
import os
import subprocess
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from . import ZOOM_CAP
from .geometry import GeometryError, load_geometry, require_geometry
from .mapping import (
    HELD_S,
    build_runs,
    clips_from_manifest,
    cue_at,
    measure_text_height,
    plan_shot_zoom,
    parse_srt,
    transformed_box,
    upcoming_cue,
)


def default_font():
    here = Path(__file__).resolve().parents[3] / "assets" / "fonts" / "Poppins-Bold.ttf"
    for p in (here, Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
              Path("/Library/Fonts/Arial Bold.ttf")):
        if p.is_file():
            return str(p)
    return None


def work_is_cleaned(work):
    """True when this episode has cleanup geometry — Codex subs. Empty sheet cell stays False."""
    work = Path(work)
    if (work / "cleanup_geometry.json").is_file():
        return True
    cfgp = work / "config.json"
    if not cfgp.is_file():
        return False
    try:
        cfg = json.loads(cfgp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(cfg.get("source_cleaned") or cfg.get("cleanup_geometry"))


def attach_cleanup_geometry(work, geo_path, *, width=None, height=None, fps=None):
    """Copy a sheet/upload geometry.json into work and mark the episode for Codex render."""
    from .geometry import compact_geometry, parse_fps, validate_geometry
    work = Path(work)
    geo_path = Path(geo_path)
    geo = load_geometry(geo_path)
    errs = validate_geometry(geo, width=width, height=height, fps=parse_fps(fps) if fps not in (None, "") else None)
    if errs:
        from .geometry import GeometryError
        raise GeometryError("; ".join(errs))
    dest = work / "cleanup_geometry.json"
    work.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(compact_geometry(geo), separators=(",", ":")), encoding="utf-8")
    cfgp = work / "config.json"
    if not cfgp.is_file():                      # the file alone switches it on; an invented config would hide the real one
        return dest
    cfg = json.loads(cfgp.read_text(encoding="utf-8"))
    cfg["source_cleaned"] = True
    cfg["cleanup_geometry"] = dest.name
    cfgp.write_text(json.dumps(cfg, indent=1), encoding="utf-8")
    return dest


def load_plan(work, *, video_w, video_h, fps, srt_text, font_path, opening_s=0, ending_s=0, src_dur_s=None, offset_s=0, opening_src_s=0):
    work = Path(work)
    geo = load_geometry(work / "cleanup_geometry.json")
    require_geometry(geo, width=video_w, height=video_h)
    manp = work / "manifest_groups.json"
    if not manp.is_file():
        raise GeometryError("manifest_groups.json is required to map cleanup geometry")
    manifest = json.loads(manp.read_text(encoding="utf-8"))
    source_id = geo["source_video_id"]
    cleaned_id = geo["cleaned_video_id"]
    clips = clips_from_manifest(
        manifest, source_id=source_id, cleaned_id=cleaned_id,
        opening_s=opening_s, ending_s=ending_s, src_dur_s=src_dur_s, opening_src_s=opening_src_s,
    )
    mapped = build_runs(clips, geo, fps)
    cues = parse_srt(srt_text)
    if offset_s:
        cues = [(a + float(offset_s), b + float(offset_s), t) for a, b, t in cues]
    layouts = [measure_text_height(c[2], frame_w=video_w, font_path=font_path) for c in cues]
    planned = plan_shot_zoom(mapped, cues, layouts)
    planned["cues"] = [{"t0": c[0], "t1": c[1], "text": c[2]} for c in cues]
    planned["layouts"] = [
        {k: v for k, v in L.items() if k != "font"} for L in layouts
    ]
    return planned, cues, layouts


BOX_MAX_H = 0.45          # a box that has to grow over a capped repair never takes more than this share of the frame
BOX_EDGE = 4          # the box goes this far over the edge of the repaired area


def removed_box(areas, margin, fps):
    """[(cleaned area, output frames)] while one subtitle is on screen -> the source subtitle that was removed there.

    The margin of the cleaning is not part of it, and each side is the outermost one that was held for a moment: a mask
    that grew for one or two frames made a box of 213 px over a subtitle of 110 (TRA FR 8, owner, 2026-12-26)."""
    areas = [(b, n) for b, n in areas if n > 0]
    if not areas:
        return None
    hold = min(HELD_S * fps, sum(n for _b, n in areas) / 3)
    out = []
    for i, sign in enumerate((1, 1, -1, -1)):                              # left and top: smallest first
        at = sorted((sign * b[i], n) for b, n in areas)
        edge = next((v for v, _n in at if sum(n for u, n in at if v <= u <= v + 4) >= hold), None)
        if edge is None:                                                   # it moved all the time: the middle of it
            half = sum(n for _v, n in at) / 2
            edge = next(v for k, (v, _n) in enumerate(at) if sum(n for _u, n in at[:k + 1]) >= half)
        out.append(sign * edge + sign * margin)
    return out if out[2] - out[0] > 8 and out[3] - out[1] > 8 else None


def _place(size, lo, hi, limit, margin):
    """Start of a box of `size` that holds lo..hi, centred on it, `margin` away from the picture's edge where that is possible."""
    at = min(max((lo + hi - size) / 2, margin), limit - margin - size)
    return round(max(0, min(limit - size, max(hi - size, min(lo, at)))))


def overlay_card(layout, boxes, z, w, h, show_text, *, zoom_w=None, edge=BOX_EDGE):
    """50% black rounded box around the subtitle, calculated for this subtitle (owner, 2026-12-24):

    1. the zoom comes first;  2. `boxes` (the repaired area while this subtitle is on screen) are put through it and cut to
    the picture: what is left of the repair;  3. the text needs text width + 50 by text height + padding;
    4. width and height are each the greater of the two;  5. the text stands in the middle of that box."""
    font, lines, lh = layout["font"], layout["lines"], layout["line_h"]
    need_w, need_h = min(int(w * 920 / 960), layout["text_w"] + 50), layout["box_h"]
    left = [b for b in (transformed_box(b, z, w, h) for b in boxes) if b[2] > b[0] and b[3] > b[1]]
    if left:
        rx0, ry0 = max(0, math.floor(min(b[0] for b in left)) - edge), max(0, math.floor(min(b[1] for b in left)) - edge)
        rx1, ry1 = min(w, math.ceil(max(b[2] for b in left)) + edge), min(h, math.ceil(max(b[3] for b in left)) + edge)
        ry0 = max(ry0, ry1 - int(h * BOX_MAX_H))
        full_w, full_h = max(rx1 - rx0, need_w), max(ry1 - ry0, need_h)
        x0, y0 = _place(full_w, rx0, rx1, w, 20), _place(full_h, ry0, ry1, h, 24)
        top, low = min(b[1] for b in left), max(b[3] for b in left)
        if low - top <= need_h:                      # the text is the taller one: the normal card, off the bottom edge
            full_h = need_h
            y0 = round(max(20, min(h - 24 - full_h, (top + low) / 2 - full_h / 2)))
    else:
        full_w, full_h = need_w, need_h
        x0, y0 = round((w - full_w) / 2), h - full_h - 24
    bw, bh = full_w - 1, full_h - 1
    im = Image.new("RGBA", (bw + 1, bh + 1))
    d = ImageDraw.Draw(im)
    l, t, r, b = x0 > 0, y0 > 0, x0 + full_w < w, y0 + full_h < h                  # square where it meets the picture's edge
    d.rounded_rectangle((0, 0, bw, bh), radius=14, fill=(0, 0, 0, 128), corners=(l and t, r and t, r and b, l and b))
    if show_text:
        yy = (bh - len(lines) * lh) // 2 - 3
        for line in lines:
            width = d.textbbox((0, 0), line, font=font)[2]
            d.text((max(5, (bw - width) / 2), yy), line, font=font, fill=(255, 255, 255, 255))
            yy += lh
    arr = np.asarray(im)
    a = arr[:, :, 3:4].astype(np.float32) / 255
    rgb = arr[:, :, :3][:, :, ::-1].astype(np.float32)
    return x0, y0, a, rgb


def render_adaptive(work, video, srt_path, out, *, offset_s=0, font_path=None, preview_seconds=0, transitions=None):
    """Burn onto an already-transitioned master. Returns a report dict."""
    import cv2
    work = Path(work)
    cfg = {}
    cfgp = work / "config.json"
    if cfgp.is_file():
        cfg = json.loads(cfgp.read_text(encoding="utf-8"))
    font_path = font_path or default_font()
    if not font_path:
        raise GeometryError("no subtitle font on this machine")
    probe = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,r_frame_rate,nb_frames",
         "-show_entries", "format=duration", "-of", "json", str(video)],
        text=True,
    ))
    st = (probe.get("streams") or [{}])[0]
    w, h = int(st["width"]), int(st["height"])
    num, den = (st.get("r_frame_rate") or "25/1").split("/")
    fps = float(num) / float(den or 1)
    try:
        n_vid = int(st.get("nb_frames") or 0)
    except (TypeError, ValueError):
        n_vid = 0
    if n_vid < 1:
        n_vid = int(round(float((probe.get("format") or {}).get("duration") or 0) * fps))
    srt_text = Path(srt_path).read_text(encoding="utf-8-sig")
    opening_s = float(cfg.get("opening_s") or 0)
    ending_s = float(cfg.get("ending_s") or 0)
    src_dur_s = None
    if ending_s and cfg.get("ending_src_s") is not None:
        src_dur_s = float(cfg["ending_src_s"]) + ending_s
    planned, cues, layouts = load_plan(
        work, video_w=w, video_h=h, fps=fps, srt_text=srt_text, font_path=font_path,
        opening_s=opening_s, ending_s=ending_s, opening_src_s=float(cfg.get("opening_src_s") or 0),
        src_dur_s=src_dur_s, offset_s=offset_s or 0,
    )
    runs = planned["runs"]
    groups = planned["shots"]
    starts = [r["start_frame"] for r in runs]
    full = n_vid or runs[-1]["end_frame"]       # every frame of the clean video: a shorter copy fails the final check
    count = min(full, round(preview_seconds * fps)) if preview_seconds else full
    margin = planned.get("margin") or 0
    shotboxes = {}
    for r in runs:
        if r.get("box") is not None and r.get("shot") is not None:
            shotboxes.setdefault(r["shot"], []).append((r["start_frame"], r["end_frame"], r["box"]))

    def pause_at(t):
        """(from, to) of the pause between two subtitles around t."""
        return (max((c[1] for c in cues if c[1] <= t + 1e-6), default=0.0),
                min((c[0] for c in cues if c[0] > t), default=float("inf")))

    def repair_during(shot, span):
        """The repaired areas of this shot in that time: the box is as big as this subtitle needs, not the whole shot."""
        got = shotboxes.get(shot, [])
        if margin:
            part = [(b, min(e, span[1] * fps) - max(a, span[0] * fps)) for a, e, b in got if e / fps > span[0] + 1e-6 and a / fps < span[1] - 1e-6]
            one = removed_box(part or [(b, e - a) for a, e, b in got], margin, fps)
            return [one] if one else []
        return [b for a, e, b in got if e / fps > span[0] + 1e-6 and a / fps < span[1] - 1e-6] or [b for _a, _e, b in got]

    def state(i):
        import bisect
        return runs[max(0, bisect.bisect_right(starts, i) - 1)]

    trans = []
    tplan = work / "transitions_plan.json"
    if transitions is not None:                 # what `dubstitch transitions` really put in the clean video
        trans = sorted(transitions, key=lambda x: x["switch_time_s"])
        times = [x["switch_time_s"] for x in trans]
    elif tplan.is_file():
        raw = json.loads(tplan.read_text(encoding="utf-8"))
        trans = raw.get("transitions") or raw.get("switches") or []
        times = []
        for x in trans:
            t = x.get("switch_time_s") or x.get("t")
            if t is not None:
                times.append(float(t))
        trans = [{"switch_time_s": float(x.get("switch_time_s") or x.get("t") or 0),
                  "half_before_s": float(x.get("half_before_s") or 0.3),
                  "half_after_s": float(x.get("half_after_s") or 0.3)} for x in trans if (x.get("switch_time_s") or x.get("t")) is not None]
    else:
        times = []

    def zoom_at(i):
        import bisect
        t = i / fps
        z = groups[state(i)["shot"]]["zoom"] if state(i).get("shot") is not None else 1.0
        k = bisect.bisect_left(times, t)
        for j in (k - 1, k):
            if not 0 <= j < len(trans):
                continue
            tr = trans[j]
            a = tr["switch_time_s"] - tr["half_before_s"]
            b = tr["switch_time_s"] + tr["half_after_s"]
            if a <= t < b and b > a:
                f0 = max(0, math.floor((a - 0.04) * fps))
                f1 = min(full - 1, math.ceil((b + 0.04) * fps))
                s0, s1 = state(f0).get("shot"), state(f1).get("shot")
                z0 = groups[s0]["zoom"] if s0 is not None else z
                z1 = groups[s1]["zoom"] if s1 is not None else z
                u = (t - a) / (b - a)
                u = u * u * (3 - 2 * u)
                return z0 + (z1 - z0) * u
        return z

    dest = Path(out)
    dest.parent.mkdir(parents=True, exist_ok=True)
    decoder = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(video), "-map", "0:v:0",
         "-frames:v", str(count), "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
        stdout=subprocess.PIPE,
    )
    encoder = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "rawvideo", "-pixel_format", "bgr24",
         "-video_size", f"{w}x{h}", "-framerate", str(fps), "-i", "-", "-i", str(video),
         "-map", "0:v:0", "-map", "1:a:0?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-shortest",
         "-movflags", "+faststart", str(dest)],
        stdin=subprocess.PIPE,
    )
    cache = {}
    gap_frames = unknown = grown_frames = 0
    grown = {}
    try:
        for i in range(count):
            raw = decoder.stdout.read(w * h * 3)
            if len(raw) != w * h * 3:
                raise RuntimeError(f"decode ended at frame {i}")
            frame = np.frombuffer(raw, np.uint8).reshape(h, w, 3).copy()
            r = state(i)
            z = zoom_at(i)
            size_h = round(h / z)
            size_w = round(w / z)
            left = (w - size_w) // 2
            if size_h < h or size_w < w:
                crop = frame[:size_h, left:left + size_w]
                frame = cv2.resize(crop, (w, h), interpolation=cv2.INTER_LANCZOS4)
            t = i / fps
            k = cue_at(cues, t)
            active = k is not None
            if not active and r.get("box") is not None:
                k = upcoming_cue(cues, t)
                gap_frames += 1
            if r.get("box") is None or r.get("unknown"):
                unknown += 1
            if k is not None:
                span = (cues[k][0], cues[k][1]) if active else pause_at(t)
                key = (k, r.get("shot"), round(w / z), active, span[0])
                if key not in cache:
                    cache[key] = overlay_card(
                        layouts[k], repair_during(r.get("shot"), span), z, w, h, active, edge=0 if margin else BOX_EDGE)
                x, y, alpha, rgb = cache[key]
                hh, ww = alpha.shape[:2]
                if active and hh > layouts[k]["box_h"] + 8:
                    grown[r.get("shot")] = max(grown.get(r.get("shot"), 0), hh - 1 - layouts[k]["box_h"])
                    grown_frames += 1
                roi = frame[y:y + hh, x:x + ww]
                if roi.shape[0] == hh and roi.shape[1] == ww:
                    roi[:] = np.clip(rgb * alpha + roi * (1 - alpha), 0, 255).astype(np.uint8)
            encoder.stdin.write(frame.tobytes())
    finally:
        encoder.stdin.close()
        decoder.stdout.close()
        if decoder.poll() is None:
            decoder.terminate()
    if encoder.wait() != 0:
        raise RuntimeError("adaptive encoder failed")
    report = {
        "frames": count,
        "gap_frames": gap_frames,
        "unknown_geometry_frames": unknown,
        "groups": len(groups),
        "capped_shots": sum(1 for g in groups if g.get("required_zoom", 1) > ZOOM_CAP),
        "box_grown_shots": {str(k): int(v) for k, v in sorted(grown.items(), key=lambda t: str(t[0]))},
        "box_grown_frames": grown_frames,
        "shots": groups,
        "flags": planned.get("flags") or [],
        "out": str(dest),
    }
    (work / "cleanup_render_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def maybe_render_subs(work, video, srt, out, *, offset_s=0, font=None, transitions=None):
    """If this episode is source-cleaned, run adaptive subs. Return report or None."""
    if not work_is_cleaned(work):
        return None
    return render_adaptive(work, video, srt, out, offset_s=offset_s, font_path=font, transitions=transitions)
