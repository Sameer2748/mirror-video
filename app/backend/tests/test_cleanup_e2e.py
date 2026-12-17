"""Short local ffmpeg e2e: geometry-aware subs vs the existing keep path."""
import json
import subprocess
from pathlib import Path

import pytest

from dubstudio.cleanup.adaptive import attach_cleanup_geometry, maybe_render_subs, render_adaptive, work_is_cleaned
from dubstudio.cleanup.geometry import geometry_from_boxes
from dubstudio.cleanup.mapping import required_zoom


FONT = Path(__file__).resolve().parents[2] / "assets" / "fonts" / "Poppins-Bold.ttf"


def _mp4(path, seconds=1.2, size="160x160", rate=25):
    subprocess.check_call([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
        "-i", f"testsrc=size={size}:rate={rate}:duration={seconds}",
        "-f", "lavfi", "-i", f"sine=duration={seconds}",
        "-pix_fmt", "yuv420p", str(path),
    ])


def test_adaptive_render_writes_report(tmp_path):
    pytest.importorskip("cv2")
    if not FONT.is_file():
        pytest.skip("Poppins font missing")
    work = tmp_path / "ep"
    work.mkdir()
    video = work / "master.mp4"
    _mp4(video, seconds=1.2)
    n = 30
    geo = geometry_from_boxes(
        [[16, 88, 144, 148]] * n, source_id="SRC", cleaned_id="CLN",
        width=160, height=160, fps_num=25, fps_den=1, shots=[0] * n)
    (work / "cleanup_geometry.json").write_text(json.dumps(geo), encoding="utf-8")
    (work / "manifest_groups.json").write_text(json.dumps({
        "segments": [{"it_start_ms": 0, "it_end_ms": 1200, "us_start_ms": 0, "us_end_ms": 1200, "clip_id": "g0"}],
    }), encoding="utf-8")
    (work / "config.json").write_text(json.dumps({
        "source_cleaned": True, "opening_s": 0.2, "ending_s": 0.2, "ending_src_s": 1.0,
    }), encoding="utf-8")
    srt = work / "dub.srt"
    srt.write_text("1\n00:00:00,400 --> 00:00:01,000\nHello there\n", encoding="utf-8")
    out = work / "out.mp4"
    report = render_adaptive(work, video, srt, out, font_path=str(FONT), preview_seconds=1.0)
    assert out.is_file() and out.stat().st_size > 1000
    assert report["frames"] > 0
    assert report["groups"] >= 1
    assert all(g["zoom"] <= 1.18 for g in report["shots"])
    assert work_is_cleaned(work)
    # No-flag path: without cleanup files maybe_render_subs is a no-op
    plain = tmp_path / "plain"
    plain.mkdir()
    assert maybe_render_subs(plain, video, srt, plain / "x.mp4") is None

    mixed = tmp_path / "mixed"
    mixed.mkdir()
    attach_cleanup_geometry(mixed, work / "cleanup_geometry.json", width=160, height=160, fps=25)
    (mixed / "manifest_groups.json").write_text((work / "manifest_groups.json").read_text(encoding="utf-8"), encoding="utf-8")
    mixed_out = mixed / "codex.mp4"
    mixed_rep = maybe_render_subs(mixed, video, srt, mixed_out, font=str(FONT))
    assert mixed_rep is not None and mixed_out.is_file()
    assert mixed_rep.get("frames", 0) > 0


def test_zoom_does_not_exceed_cap_on_tall_box():
    z = required_zoom([10, 20, 150, 150], 40, 160)
    assert z > 1.18
    from dubstudio.cleanup import ZOOM_CAP
    from dubstudio.cleanup.mapping import plan_shot_zoom, build_runs, clips_from_manifest
    geo = geometry_from_boxes(
        [[10, 20, 150, 150]] * 25, source_id="SRC", cleaned_id="CLN",
        width=160, height=160, fps_num=25, shots=[0] * 25)
    clips = clips_from_manifest(
        {"segments": [{"it_start_ms": 0, "it_end_ms": 1000, "us_start_ms": 0, "us_end_ms": 1000}]},
        source_id="SRC", cleaned_id="CLN")
    mapped = build_runs(clips, geo, 25)
    cues = [(0.0, 1.0, "Hello")]
    layouts = [{"box_h": 40, "text_w": 40, "lines": ["Hello"], "line_h": 20, "font_size": 22, "font": None}]
    planned = plan_shot_zoom(mapped, cues, layouts)
    assert planned["shots"][0]["zoom"] == ZOOM_CAP
    assert planned["shots"][0]["required_zoom"] > ZOOM_CAP
