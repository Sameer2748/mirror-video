"""Codex mapping: u-formula, native W×H zoom, gap boxes, B-roll, unsupported flags."""
import json

from dubstudio.cleanup import ZOOM_CAP
from dubstudio.cleanup.geometry import geometry_from_boxes, require_geometry
from dubstudio.cleanup.mapping import (
    MappingError,
    build_runs,
    clips_from_manifest,
    cue_at,
    parse_srt,
    plan_shot_zoom,
    required_zoom,
    source_time_for_output,
    transformed_box,
    upcoming_cue,
    validate_clips,
)


def _geo(n=25, w=160, h=160, box=(20, 90, 140, 140), shots=None):
    boxes = [list(box)] * n
    return geometry_from_boxes(
        boxes, source_id="SRC", cleaned_id="CLN", width=w, height=h,
        fps_num=25, fps_den=1, shots=shots or [0] * n)


def test_source_time_formula():
    clip = {"output_start_s": 2.0, "output_end_s": 4.0, "source_start_s": 10.0, "source_end_s": 14.0}
    assert source_time_for_output(clip, 2.0) == 10.0
    assert source_time_for_output(clip, 4.0) == 14.0
    assert abs(source_time_for_output(clip, 3.0) - 12.0) < 1e-9


def test_zoom_only_for_a_tall_repair():
    """Owner, 2026-12-24: one or two source lines (22-30% of the height) are only covered by the box; three or four are zoomed a little."""
    for y1 in (840, 782, 756):                                     # 22, 28 and 30%
        assert required_zoom([0, y1, 1080, 1080], 76, 1080) == 1.0
    z = required_zoom([0, 724, 1080, 1080], 76, 1080)              # three lines: 33%
    assert 1.05 < z < 1.1 and abs((1080 - 724 * z) / 1080 - .28) < .001
    assert required_zoom([0, 600, 1080, 1080], 76, 1080) > ZOOM_CAP
    assert required_zoom([10, 100, 150, 130], 40, 160) == 1.0      # not taller than the text
    assert required_zoom(None, 76, 1080) == 1.0


def test_zoom_cap_is_118():
    assert ZOOM_CAP == 1.18


def test_manifest_maps_opening_and_speed():
    geo = _geo()
    man = {"segments": [{
        "it_start_ms": 0, "it_end_ms": 1000, "us_start_ms": 0, "us_end_ms": 1250, "clip_id": "g0",
    }]}
    clips = clips_from_manifest(man, source_id="SRC", cleaned_id="CLN", opening_s=0.4)
    assert clips[0]["clip_id"] == "opening"
    assert clips[1]["output_start_s"] == 0.4
    assert abs(clips[1]["speed"] - 1.25) < 1e-9
    flags, blocking = validate_clips(clips, geo)
    assert blocking == []


def test_ending_pad_uses_source_tail():
    man = {"segments": [{
        "it_start_ms": 0, "it_end_ms": 1000, "us_start_ms": 0, "us_end_ms": 1000, "clip_id": "g0",
    }]}
    clips = clips_from_manifest(
        man, source_id="SRC", cleaned_id="CLN", opening_s=0.4, ending_s=0.5, src_dur_s=2.0)
    assert clips[-1]["clip_id"] == "ending"
    assert abs(clips[-1]["source_start_s"] - 1.5) < 1e-9
    assert abs(clips[-1]["output_end_s"] - (0.4 + 1.0 + 0.5)) < 1e-9


def test_identity_mismatch_is_blocking():
    geo = _geo()
    clips = [{
        "clip_id": "x", "kind": "episode", "source_video_id": "OTHER", "cleaned_video_id": "CLN",
        "source_start_s": 0, "source_end_s": 1, "output_start_s": 0, "output_end_s": 1, "speed": 1, "track": "V1",
        "incoming_transition": {"type": "continue"},
    }]
    flags, blocking = validate_clips(clips, geo)
    assert blocking and blocking[0]["kind"] == "identity"
    try:
        build_runs(clips, geo, 25)
        raise SystemExit("mismatch must fail closed")
    except MappingError:
        pass


def test_broll_other_source_is_not_episode_geometry():
    geo = _geo()
    clips = [{
        "clip_id": "b", "kind": "broll", "source_video_id": "BROLL", "cleaned_video_id": "BROLL",
        "source_start_s": 0, "source_end_s": 0.4, "output_start_s": 0, "output_end_s": 0.4, "speed": 1, "track": "V1",
        "incoming_transition": {"type": "continue"},
    }, {
        "clip_id": "e", "kind": "episode", "source_video_id": "SRC", "cleaned_video_id": "CLN",
        "source_start_s": 0, "source_end_s": 0.4, "output_start_s": 0.4, "output_end_s": 0.8, "speed": 1, "track": "V1",
        "incoming_transition": {"type": "cut"},
    }]
    flags, blocking = validate_clips(clips, geo)
    assert blocking == []
    assert any(f["kind"] == "broll" for f in flags)
    mapped = build_runs(clips, geo, 25)
    assert mapped["runs"][0]["unknown"] is True
    assert mapped["runs"][0]["box"] is None


def test_overlay_is_unsupported():
    geo = _geo()
    clips = [{
        "clip_id": "x", "kind": "episode", "source_video_id": "SRC", "cleaned_video_id": "CLN",
        "source_start_s": 0, "source_end_s": 1, "output_start_s": 0, "output_end_s": 1, "speed": 1,
        "track": "V1", "overlay": True, "incoming_transition": {"type": "continue"},
    }]
    _, blocking = validate_clips(clips, geo)
    assert any(f["kind"] == "unsupported" for f in blocking)


def test_shot_stable_zoom_and_gap_cue():
    shots = [0] * 12 + [12] * 13
    geo = _geo(n=25, box=(10, 70, 150, 145), shots=shots)
    man = {"segments": [{
        "it_start_ms": 0, "it_end_ms": 1000, "us_start_ms": 0, "us_end_ms": 1000, "clip_id": "g0",
    }]}
    clips = clips_from_manifest(man, source_id="SRC", cleaned_id="CLN")
    mapped = build_runs(clips, geo, 25)
    srt = "1\n00:00:00,400 --> 00:00:00,800\nHello there everyone\n"
    cues = parse_srt(srt)
    layouts = [{"box_h": 50, "text_w": 80, "lines": ["Hello"], "line_h": 20, "font_size": 22, "font": None}]
    planned = plan_shot_zoom(mapped, cues, layouts)
    assert all(g["zoom"] <= ZOOM_CAP for g in planned["shots"])
    assert planned["shots"][0]["gap_with_cleanup"] > 0
    assert cue_at(cues, 0.1) is None
    assert upcoming_cue(cues, 0.1) == 0
    assert cue_at(cues, 0.5) == 0


def test_transformed_box_top_anchored():
    out = transformed_box([20, 80, 140, 140], 1.18, 160, 160)
    assert out[1] >= 80  # y grows as we crop the bottom
    assert 0 <= out[0] <= 160 and out[2] <= 160


def test_require_geometry_empty_frames():
    try:
        require_geometry({"source_video_id": "A", "cleaned_video_id": "B"})
        raise SystemExit("empty geometry must fail")
    except Exception as ex:
        assert "frame" in str(ex).lower() or "fps" in str(ex).lower()
