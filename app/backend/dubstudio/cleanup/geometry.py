"""Cleanup geometry contract (Codex EP18). Validate; do not guess."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

SCHEMA_VERSION = "1.0"
STATUSES = ("known mask", "verified empty mask", "unknown", "final_mask_index", "verified_blank_mask")


class GeometryError(ValueError):
    """Missing or mismatched cleanup data — never apply incorrect geometry."""


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def load_geometry(path):
    p = Path(path)
    if not p.is_file():
        raise GeometryError(f"cleanup data is missing: {p}")
    try:
        geo = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise GeometryError(f"cleanup data is not JSON: {e}") from e
    if not isinstance(geo, dict):
        raise GeometryError("cleanup data must be an object")
    return expand_geometry(geo)


def margin_of(geo):
    """How far our cleaning goes over the edge of the subtitle it removed, in px. 0 for data that is not ours (BTR FR
    61-115): there the whole repainted area has to stay under the box."""
    try:
        if geo.get("margin_px") is not None:
            return max(0, int(geo["margin_px"]))
        if str(geo.get("provenance") or "").startswith("final composited support"):       # written before margin_px was
            return max(6, round(min(int(geo["width"]), int(geo["height"])) * .01))
    except (TypeError, ValueError, KeyError):
        pass
    return 0


def compact_geometry(geo):
    """The same data as runs of equal frames: [count, shot_start_frame, box or null, status].

    One row per frame is about 3 MB for an episode; only work files of 1 MB or under travel to the rented machine."""
    runs = []
    for f in geo["frames"]:
        row = [f.get("shot_start_frame"), f.get("box_xyxy_px"), f.get("status") or ""]
        if runs and runs[-1][1:] == row:
            runs[-1][0] += 1
        else:
            runs.append([1, *row])
    return {**{k: v for k, v in geo.items() if k != "frames"}, "runs": runs}


def expand_geometry(geo):
    if geo.get("frames") is not None or not isinstance(geo.get("runs"), list):
        return geo
    fps = fps_of(geo)
    frames = []
    for n, shot, box, status in geo["runs"]:
        for _ in range(int(n)):
            i = len(frames)
            frames.append({"frame": i, "source_time_s": i / fps, "shot_start_frame": shot,
                           "box_xyxy_px": box, "status": status})
    return {**{k: v for k, v in geo.items() if k != "runs"}, "frames": frames}


def parse_fps(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if "/" in s:
        a, b = s.split("/", 1)
        return float(a) / float(b or 1)
    return float(s)


def fps_of(geo):
    num = geo.get("fps_num")
    den = geo.get("fps_den") or 1
    if not num:
        raise GeometryError("cleanup data is missing fps")
    return float(num) / float(den)


def validate_geometry(geo, *, source_id=None, cleaned_id=None, width=None, height=None,
                      fps=None, frame_count=None, source_sha256=None, cleaned_sha256=None):
    """Return a list of human errors. Empty = ok to use."""
    err = []
    if not isinstance(geo, dict):
        return ["cleanup data is not an object"]
    if not geo.get("source_video_id"):
        err.append("cleanup data is missing source_video_id")
    if not geo.get("cleaned_video_id"):
        err.append("cleanup data is missing cleaned_video_id")
    if source_id is not None and geo.get("source_video_id") != source_id:
        err.append("cleanup data belongs to a different source video")
    if cleaned_id is not None and geo.get("cleaned_video_id") != cleaned_id:
        err.append("cleanup data belongs to a different cleaned video")
    gw, gh = geo.get("width"), geo.get("height")
    if not gw or not gh:
        err.append("cleanup data is missing width/height")
    if width is not None and int(gw or 0) != int(width):
        err.append(f"cleanup width {gw} does not match video {width}")
    if height is not None and int(gh or 0) != int(height):
        err.append(f"cleanup height {gh} does not match video {height}")
    try:
        gfps = fps_of(geo)
        if fps is not None and abs(gfps - float(fps)) > 0.02:
            err.append(f"cleanup fps {gfps} does not match video {fps}")
    except GeometryError as e:
        err.append(str(e))
    frames = geo.get("frames")
    if not isinstance(frames, list) or not frames:
        err.append("cleanup data has no per-frame rows")
        return err
    n = len(frames)
    if frame_count is not None and int(frame_count) != n:
        err.append(f"cleanup frame count {n} does not match video {frame_count}")
    if source_sha256 and geo.get("source_sha256") and geo["source_sha256"] != source_sha256:
        err.append("source file hash does not match cleanup data")
    if cleaned_sha256 and geo.get("cleaned_sha256") and geo["cleaned_sha256"] != cleaned_sha256:
        err.append("cleaned file hash does not match cleanup data")
    prev_shot = 0
    for i, row in enumerate(frames):
        if not isinstance(row, dict):
            err.append(f"frame {i} is not an object")
            continue
        if int(row.get("frame", -1)) != i:
            err.append(f"frame index mismatch at {i}")
            break
        shot = row.get("shot_start_frame")
        if not isinstance(shot, int) or shot < 0 or shot > i:
            err.append(f"invalid shot_start_frame at frame {i}")
            break
        st = row.get("status") or ""
        box = row.get("box_xyxy_px")
        if box is not None:
            if not (isinstance(box, (list, tuple)) and len(box) == 4):
                err.append(f"bad box at frame {i}")
                break
            x1, y1, x2, y2 = (int(x) for x in box)
            if x2 <= x1 or y2 <= y1:
                err.append(f"empty/inverted box at frame {i}")
                break
        elif st not in ("verified empty mask", "verified_blank_mask", "unknown"):
            # blank box without an explicit empty/unknown status is unknown, not clean
            row.setdefault("status", "unknown")
    return err


def require_geometry(geo, **kw):
    err = validate_geometry(geo, **kw)
    if err:
        raise GeometryError("; ".join(err))
    return geo


def geometry_from_boxes(boxes, *, source_id, cleaned_id, width, height, fps_num, fps_den=1,
                        shots=None, source_sha256="", cleaned_sha256="", mask_sha256=""):
    """Build a geometry.json from per-frame xyxy boxes (None = empty mask)."""
    n = len(boxes)
    shots = shots if shots is not None else [0] * n
    if len(shots) != n:
        raise GeometryError("shot index length must match frame count")
    frames = []
    for i, box in enumerate(boxes):
        if box is None:
            status = "verified empty mask"
            b = None
        else:
            status = "known mask"
            b = [int(x) for x in box]
        frames.append({
            "frame": i,
            "source_time_s": i / (fps_num / fps_den),
            "shot_start_frame": int(shots[i]),
            "box_xyxy_px": b,
            "status": status,
        })
    return {
        "schema_version": SCHEMA_VERSION,
        "source_video_id": source_id,
        "cleaned_video_id": cleaned_id,
        "width": int(width),
        "height": int(height),
        "fps_num": int(fps_num),
        "fps_den": int(fps_den),
        "frame_count": n,
        "box_format": "xyxy, top-left origin, exclusive x2/y2",
        "provenance": "indexed final composite support; a blank mask is not proof of no subtitle",
        "source_sha256": source_sha256,
        "cleaned_sha256": cleaned_sha256,
        "mask_sha256": mask_sha256,
        "frames": frames,
    }
