"""The opening (source footage before the dub) is shown and set in the editor; without that the render decides as before."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from dubstudio import timeline as tl
from dubstudio.cleanup import mapping

DUB = Path(__file__).resolve().parents[1] / "pipeline_tools" / "dubstitch.py"


def clip(s0, s1, t0=0, t1=2000, **k):
    return dict(id="c0", row=0, t0=t0, t1=t1, s0=s0, s1=s1, **k)


def test_what_the_editor_shows(tmp_path):
    t = dict(clips=[clip(900, 2900)])
    (tmp_path / "sentences_src.json").write_text(json.dumps(dict(sentences=[dict(start_ms=860, end_ms=2000, text="x")])))
    assert tl.opening_info(tmp_path, t) == dict(on=True, s0=0, s1=860, by="estimate")
    (tmp_path / "lipsync.json").write_text(json.dumps(dict(intervals=[[0.1, 0.6]])))                 # somebody speaks in it
    assert tl.opening_info(tmp_path, t)["on"] is False
    (tmp_path / "config.json").write_text(json.dumps(dict(opening_s=.84, clean_final="x.mp4")))
    assert tl.opening_info(tmp_path, t) == dict(on=True, s0=0, s1=840, by="render")
    (tmp_path / "config.json").write_text(json.dumps(dict(opening_s=0, clean_final="x.mp4")))
    assert tl.opening_info(tmp_path, t) == dict(on=False, s0=0, s1=0, by="render")
    assert tl.opening_info(tmp_path, dict(t, opening=dict(on=True, s0=200, s1=700))) == dict(on=True, s0=200, s1=700, by="editor")


@pytest.mark.parametrize("o,want", [(None, None), ({}, None), (dict(on=False), dict(on=False, s0=0, s1=0)), (dict(on=True, s0=500, s1=520), dict(on=False, s0=0, s1=0)),
                                    (dict(on=True, s0=-50, s1=9999), dict(on=True, s0=0, s1=3000)), (dict(on=True, s0="x", s1=1), None)])
def test_only_a_real_opening_is_kept(o, want):
    assert tl.clean_opening(o, 3000) == want


def test_it_travels_in_the_edit_list(tmp_path):
    t = dict(clips=[clip(900, 2900)], v2=[], total_ms=2000)
    assert "opening" not in tl.to_manifest(t, tmp_path, 1)["dub_studio"]                             # nobody chose: as before
    assert tl.to_manifest(dict(t, opening=dict(on=True, s0=100, s1=600)), tmp_path, 1)["dub_studio"]["opening"] == dict(on=True, s0=100, s1=600)


def test_the_cleaning_data_follows_a_moved_opening():
    m = dict(segments=[dict(it_start_ms=0, it_end_ms=1000, us_start_ms=5000, us_end_ms=6000)])
    f = lambda **k: mapping.clips_from_manifest(m, source_id="a", cleaned_id="b", opening_s=.5, **k)[0]
    assert (f()["source_start_s"], f()["source_end_s"]) == (0, .5)
    assert (f(opening_src_s=2)["source_start_s"], f(opening_src_s=2)["source_end_s"], f(opening_src_s=2)["output_end_s"]) == (2, 2.5, .5)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
@pytest.mark.parametrize("chosen,length,first", [(None, 1.0, 0), (dict(on=True, s0=400, s1=1000), .6, 10), (dict(on=False, s0=0, s1=0), 0, 25), (dict(on=True, s0=3000, s1=3400), .4, 75)])
def test_the_render_puts_in_what_the_editor_shows(tmp_path, chosen, length, first):
    """Source frame n is n+20 bright, so the picture tells which frame it is."""
    run = lambda *a: subprocess.run(["ffmpeg", "-y", "-v", "error", *a], check=True)
    src, main = tmp_path / "src.mp4", tmp_path / "main.mp4"
    enc = ["-c:v", "libx264", "-crf", "4", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000", "-ac", "1"]
    run("-f", "lavfi", "-i", "color=c=black:s=128x128:r=25:d=5,format=yuv420p,geq=lum='N+20':cb=128:cr=128", "-f", "lavfi", "-i", "anoisesrc=d=5:a=0.1:r=48000", *enc, str(src))
    run("-ss", "1", "-i", str(src), "-t", "2", *enc, str(main))
    seg = dict(kind="clip", it_idx=0, it_start_ms=0, it_end_ms=2000, us_start_ms=1000, us_end_ms=3000)
    (tmp_path / "manifest_groups.json").write_text(json.dumps(dict(total_ms=2000, segments=[seg], dub_studio=dict(version=1, **({"opening": chosen} if chosen else {})))))
    (tmp_path / "s.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nx\n")
    (tmp_path / "caption_box.json").write_text('{"box": null}')
    (tmp_path / "source_fade.json").write_text(json.dumps(dict(video=str(src), size=src.stat().st_size, fade_ms=None)))
    (tmp_path / "config.json").write_text(json.dumps(dict(src_video=str(src), src_srt=str(tmp_path / "s.srt"), dub_audio=str(main), video_out=str(main), manifest="manifest_groups.json",
                                                          video_manifest="manifest_groups.json", src_offset_ms=0)))
    r = subprocess.run([sys.executable, str(DUB), "bookends", "--work", str(tmp_path), "--out", str(tmp_path / "out.mp4"), "--no-ending"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    c = json.loads((tmp_path / "config.json").read_text()); assert abs(c["opening_s"] - length) < .001
    lum = subprocess.run(["ffmpeg", "-v", "error", "-i", str(tmp_path / "out.mp4"), "-vf", "scale=1:1", "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True).stdout
    n = round(length * 25); assert abs(len(lum) - (50 + n)) <= 1
    first_lum = subprocess.run(["ffmpeg", "-v", "error", "-i", str(src), "-vf", "scale=1:1", "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True).stdout
    assert abs(lum[0] - first_lum[first]) <= 1 and abs(lum[n] - first_lum[25]) <= 1                 # starts there; then the dub's first picture
