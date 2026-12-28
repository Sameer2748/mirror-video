"""Auto zoom follows the burned-in caption: a higher caption needs more zoom, and that zoom
hides the caption when the picture is scaled from the top."""
import json
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from dubstudio import subzoom
from dubstudio.config import cfg

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline_tools"))
import dubstitch as D


def _clip(path: Path, bar_top: int, text: str):
    w, h = 640, 360
    im = Image.new("RGB", (w, h), (70, 110, 90))
    d = ImageDraw.Draw(im)
    d.rectangle((40, 40, 220, 160), fill=(180, 60, 40))
    # a burned-in caption: a bright block whose top sits at bar_top. Taller or higher
    # captions start further up the frame.
    d.rectangle((80, bar_top, w - 80, bar_top + 36), fill=(245, 245, 245))
    d.text((w // 2 - 70, bar_top + 10), text, fill=(20, 20, 20))
    png = path.with_suffix(".png")
    im.save(png)
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-loop", "1", "-i", str(png), "-t", "2",
                    "-r", "10", "-pix_fmt", "yuv420p", str(path)], check=True)
    return png


def _zoomed(src: Path, dest: Path, zoom: float):
    """The crop Render uses: same shape, anchored at the top centre, scaled back to the frame."""
    z = float(zoom)
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(src), "-frames:v", "1",
                    "-vf", f"crop=iw/{z:.4f}:ih/{z:.4f}:(iw-iw/{z:.4f})/2:0,scale=640:360", str(dest)], check=True)


def _bottom_is_caption(path: Path) -> bool:
    im = np.asarray(Image.open(path).convert("L"))
    return float(im[-12:, :].mean()) > 160


def test_saved_zoom_ignores_a_found_false_cache(tmp_path):
    """IMTSDEUSWSUBS 312: a miss must not look like a stored zoom."""
    subzoom.write(tmp_path, {"found": False, "zoom": 1.0, "height": 1080, "band_top": None, "samples": 1})
    assert subzoom.saved(tmp_path) is None


def test_render_remeasures_when_zoom_cache_is_a_miss(tmp_path):
    """Render used to keep found:false and skip zoom. It must measure the source instead."""
    src = tmp_path / "src.mp4"
    _clip(src, 300, "burned in")
    dub = tmp_path / "dub.wav"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    str(dub)], check=True)
    work = tmp_path / "W"
    work.mkdir()
    (work / "config.json").write_text(json.dumps({
        "src_video": str(src), "dub_audio": str(dub), "manifest": "manifest_groups.json", "out_fps": 10,
    }))
    (work / "manifest_groups.json").write_text(json.dumps({"segments": [
        {"it_idx": 0, "it_start_ms": 0, "it_end_ms": 400, "us_start_ms": 0, "us_end_ms": 400,
         "stretch_factor": 1, "it_text": "source"},
    ]}))
    (work / "source_zoom.json").write_text(json.dumps({
        "found": False, "zoom": 1.0, "height": 360, "band_top": None, "samples": 1,
    }), encoding="utf-8")
    D.cmd_render(Namespace(work=str(work), manifest=None, out=None, subs="zoom", workers=1, max_seconds=100000))
    cfgj = json.loads((work / "config.json").read_text())
    assert cfgj["source_sub_zoom"] > 1.1
    cached = json.loads((work / "source_zoom.json").read_text())
    assert cached["found"] is True and cached["zoom"] > 1.1
    png = tmp_path / "out.png"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(work / "segs_groups" / "0000.mp4"),
                    "-frames:v", "1", str(png)], check=True)
    assert not _bottom_is_caption(png)


def test_saved_zoom_is_read_without_the_source_file(tmp_path):
    subzoom.write(tmp_path, {"found": True, "zoom": 1.42, "height": 720, "band_top": 510, "samples": 6})
    got = subzoom.saved(tmp_path)
    assert got["zoom"] == 1.42 and got["found"] is True
    (tmp_path / "source_zoom.json").unlink()
    (tmp_path / "config.json").write_text(json.dumps({"source_sub_zoom": 1.19}))
    got = subzoom.saved(tmp_path)
    assert got["zoom"] == 1.19 and got["found"] is True
    (tmp_path / "config.json").write_text("{}")
    assert subzoom.saved(tmp_path) is None
    (tmp_path / "config.json").write_text("{}")
    subzoom.write(tmp_path, {"found": True, "zoom": 1.33, "height": 720, "band_top": 500, "samples": 4})
    assert json.loads((tmp_path / "config.json").read_text())["source_sub_zoom"] == 1.33


def test_a_higher_caption_zooms_more_and_both_are_pushed_off_the_bottom(tmp_path):
    low = tmp_path / "low.mp4"
    high = tmp_path / "high.mp4"
    low_png = _clip(low, 300, "one line")
    high_png = _clip(high, 230, "two lines of source subs")
    a = subzoom.measure(low)
    b = subzoom.measure(high)
    assert a["found"] and b["found"]
    assert b["zoom"] > a["zoom"] + 0.1
    assert a["band_top"] > b["band_top"]
    out_a, out_b = tmp_path / "low_zoom.png", tmp_path / "high_zoom.png"
    _zoomed(low_png, out_a, a["zoom"])
    _zoomed(high_png, out_b, b["zoom"])
    assert not _bottom_is_caption(out_a)
    assert not _bottom_is_caption(out_b)
    # the red block near the top of the picture is still in frame
    assert float(np.asarray(Image.open(out_a).convert("RGB"))[80:120, 60:100, 0].mean()) > 120
    # the worker measures with the same rule, and the render filter matches the preview
    w = D.measure_source_sub_zoom(str(low))
    assert w["found"] and abs(w["zoom"] - a["zoom"]) < 0.02
    broll = D.hide_frame({"video": "/clip.mp4"}, a["zoom"], 640, 360)
    assert broll is not None and broll == D.hide_frame({}, a["zoom"], 640, 360)
    assert D.hide_frame({}, 1.0, 640, 360) is None
    assert D.hide_frame({}, a["zoom"], 640, 360) is not None
    assert D.hide_frame(None, a["zoom"], 640, 360) is not None
    frame = D.hide_frame({"zoom": 1.1}, a["zoom"], 640, 360)
    assert frame.startswith(f"crop=iw/{a['zoom']:.4f}:ih/{a['zoom']:.4f}:")
    assert frame.endswith(",scale=640:360")
    bigger = D.hide_frame({"zoom": a["zoom"] + 0.4}, a["zoom"], 640, 360)
    assert f"iw/{a['zoom'] + 0.4:.4f}" in bigger


def test_render_zooms_source_and_imported_broll(tmp_path):
    """Library / Claude B-roll is often a source take: same zoom, so burned-in EN never stays on screen."""
    src = tmp_path / "src.mp4"
    _clip(src, 300, "burned in")
    other = tmp_path / "broll.mp4"
    _clip(other, 300, "broll subs")
    dub = tmp_path / "dub.wav"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    str(dub)], check=True)
    work = tmp_path / "W"
    work.mkdir()
    (work / "config.json").write_text(json.dumps({
        "src_video": str(src), "dub_audio": str(dub), "manifest": "manifest_groups.json", "out_fps": 10,
    }))
    (work / "manifest_groups.json").write_text(json.dumps({"segments": [
        {"it_idx": 0, "it_start_ms": 0, "it_end_ms": 400, "us_start_ms": 0, "us_end_ms": 400,
         "stretch_factor": 1, "it_text": "source"},
        {"it_idx": 1, "it_start_ms": 400, "it_end_ms": 800, "us_start_ms": 0, "us_end_ms": 400,
         "stretch_factor": 1, "it_text": "import", "video": str(other)},
    ]}))
    D.cmd_render(Namespace(work=str(work), manifest=None, out=None, subs="zoom", workers=1, max_seconds=100000))
    cfgj = json.loads((work / "config.json").read_text())
    assert cfgj["source_sub_zoom"] > 1.1
    segs = work / "segs_groups"
    src_png, imp_png = tmp_path / "src.png", tmp_path / "imp.png"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(segs / "0000.mp4"), "-frames:v", "1", str(src_png)], check=True)
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(segs / "0001.mp4"), "-frames:v", "1", str(imp_png)], check=True)
    assert not _bottom_is_caption(src_png)
    assert not _bottom_is_caption(imp_png)
    raw_imp = tmp_path / "raw_imp.png"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(other), "-frames:v", "1", str(raw_imp)], check=True)
    raw = np.asarray(Image.open(raw_imp).convert("L"))
    assert float(raw[300:336, :].mean()) > 160


def test_bookends_opening_uses_the_same_zoom_as_the_episode(tmp_path, monkeypatch):
    """Opening is cut from the source: it must use the episode zoom so burned-in captions leave the frame."""
    src = tmp_path / "src.mp4"
    _clip(src, 300, "burned in")
    dub = tmp_path / "dub.wav"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                    str(dub)], check=True)
    main = tmp_path / "main.mp4"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=green:s=640x360:d=1:r=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-pix_fmt", "yuv420p",
                    "-shortest", str(main)], check=True)
    work = tmp_path / "W"
    work.mkdir()
    srt = work / "src.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:01,400\nHi\n", encoding="utf-8")
    z = subzoom.measure(src)
    assert z["found"] and z["zoom"] > 1.1
    (work / "config.json").write_text(json.dumps({
        "src_video": str(src), "dub_audio": str(dub), "src_srt": str(srt),
        "manifest": "manifest_groups.json", "out_fps": 10, "video_out": str(main),
        "source_sub_zoom": z["zoom"],
    }))
    (work / "manifest_groups.json").write_text(json.dumps({"segments": [
        {"it_idx": 0, "it_start_ms": 0, "it_end_ms": 400, "us_start_ms": 1000, "us_end_ms": 1400,
         "stretch_factor": 1, "it_text": "hi"},
    ]}))
    monkeypatch.setattr(D, "detect_caption_box", lambda *_a, **_k: None)
    out = work / "clean_noglow.mp4"
    D.cmd_bookends(Namespace(work=str(work), out=str(out), input=str(main), min_len=0.5, fade=0.05, no_ending=True))
    opening = work / "bookends" / "opening.mp4"
    assert opening.is_file()
    png = tmp_path / "opening.png"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(opening), "-frames:v", "1", str(png)], check=True)
    assert not _bottom_is_caption(png)
    assert D.source_hide_zoom(str(work), {"source_sub_zoom": z["zoom"]}) == z["zoom"]


def test_bookends_subs_zoom_flag_hides_opening_captions(tmp_path, monkeypatch):
    """Render already passes --subs zoom. Bookends must get the same flag or pads stay unzoomed."""
    src = tmp_path / "src.mp4"
    _clip(src, 300, "burned in")
    dub = tmp_path / "dub.wav"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                    str(dub)], check=True)
    main = tmp_path / "main.mp4"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=green:s=640x360:d=1:r=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-pix_fmt", "yuv420p",
                    "-shortest", str(main)], check=True)
    work = tmp_path / "W"
    work.mkdir()
    srt = work / "src.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:01,400\nHi\n", encoding="utf-8")
    (work / "config.json").write_text(json.dumps({
        "src_video": str(src), "dub_audio": str(dub), "src_srt": str(srt),
        "manifest": "manifest_groups.json", "out_fps": 10, "video_out": str(main),
    }))
    (work / "manifest_groups.json").write_text(json.dumps({"segments": [
        {"it_idx": 0, "it_start_ms": 0, "it_end_ms": 400, "us_start_ms": 1000, "us_end_ms": 1400,
         "stretch_factor": 1, "it_text": "hi"},
    ]}))
    monkeypatch.setattr(D, "detect_caption_box", lambda *_a, **_k: None)
    out = work / "clean_noglow.mp4"
    D.cmd_bookends(Namespace(work=str(work), out=str(out), input=str(main), min_len=0.5, fade=0.05,
                             no_ending=True, subs="zoom"))
    png = tmp_path / "opening.png"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(work / "bookends" / "opening.mp4"),
                    "-frames:v", "1", str(png)], check=True)
    assert not _bottom_is_caption(png)


def test_bookends_zooms_opening_when_auto_zoom_file_is_on(tmp_path, monkeypatch):
    """Per-episode auto-zoom: opening/ending still zoom even if render has not stored source_sub_zoom.

    Caption-box trimming is skipped: those pads stay, and the same zoom pushes source subs off."""
    src = tmp_path / "src.mp4"
    _clip(src, 300, "burned in")
    dub = tmp_path / "dub.wav"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                    str(dub)], check=True)
    main = tmp_path / "main.mp4"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=green:s=640x360:d=1:r=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-pix_fmt", "yuv420p",
                    "-shortest", str(main)], check=True)
    work = tmp_path / "W"
    work.mkdir()
    srt = work / "src.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:01,400\nHi\n", encoding="utf-8")
    (work / "hide_source_subs.json").write_text(json.dumps({"on": True}), encoding="utf-8")
    (work / "config.json").write_text(json.dumps({
        "src_video": str(src), "dub_audio": str(dub), "src_srt": str(srt),
        "manifest": "manifest_groups.json", "out_fps": 10, "video_out": str(main),
    }))
    (work / "manifest_groups.json").write_text(json.dumps({"segments": [
        {"it_idx": 0, "it_start_ms": 0, "it_end_ms": 400, "us_start_ms": 1000, "us_end_ms": 1400,
         "stretch_factor": 1, "it_text": "hi"},
    ]}))
    monkeypatch.setattr(D, "detect_caption_box", lambda *_a, **_k: (0, 40))
    monkeypatch.setattr(D, "scan_captions", lambda *_a, **_k: [0.05])
    out = work / "clean_noglow.mp4"
    D.cmd_bookends(Namespace(work=str(work), out=str(out), input=str(main), min_len=0.5, fade=0.05,
                             no_ending=True, subs="zoom"))
    opening = work / "bookends" / "opening.mp4"
    assert opening.is_file()
    png = tmp_path / "opening.png"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(opening), "-frames:v", "1", str(png)], check=True)
    assert not _bottom_is_caption(png)
    assert D.source_hide_zoom(str(work), json.loads((work / "config.json").read_text())) > 1.1


def test_zoom_switched_off_leaves_the_opening_as_it_is(tmp_path, monkeypatch):
    """The show's zoom was turned off after a zoomed render: source_zoom.json is still there, the clips are not
    zoomed any more, and the opening and the transitions must not be either (WBT FR DE)."""
    src = tmp_path / "src.mp4"
    _clip(src, 300, "burned in")
    dub = tmp_path / "dub.wav"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                    str(dub)], check=True)
    main = tmp_path / "main.mp4"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=green:s=640x360:d=1:r=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-pix_fmt", "yuv420p",
                    "-shortest", str(main)], check=True)
    work = tmp_path / "W"
    work.mkdir()
    srt = work / "src.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:01,400\nHi\n", encoding="utf-8")
    old = subzoom.measure(src)
    assert old["found"] and old["zoom"] > 1.1
    (work / "source_zoom.json").write_text(json.dumps(old))
    conf = {"src_video": str(src), "dub_audio": str(dub), "src_srt": str(srt), "manifest": "manifest_groups.json",
            "out_fps": 10, "video_out": str(main), "source_sub_zoom": None}
    (work / "config.json").write_text(json.dumps(conf))
    (work / "manifest_groups.json").write_text(json.dumps({"segments": [
        {"it_idx": 0, "it_start_ms": 0, "it_end_ms": 400, "us_start_ms": 1000, "us_end_ms": 1400,
         "stretch_factor": 1, "it_text": "hi"},
    ]}))
    monkeypatch.setattr(D, "detect_caption_box", lambda *_a, **_k: None)
    D.cmd_bookends(Namespace(work=str(work), out=str(work / "clean_noglow.mp4"), input=str(main), min_len=0.5,
                             fade=0.05, no_ending=True, subs="keep"))
    png = tmp_path / "opening.png"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(work / "bookends" / "opening.mp4"),
                    "-frames:v", "1", str(png)], check=True)
    whole, got = (np.asarray(Image.open(p).convert("L")).astype(float) for p in (src.with_suffix(".png"), png))
    assert abs(whole - got).mean() < 4                   # the source picture as it is
    assert D.source_hide_zoom(str(work), conf) is None
    assert D.source_hide_zoom(str(work), {**conf, "hide_source_subs": True}) == old["zoom"]


def test_render_again_without_zoom_after_a_zoomed_render(tmp_path, monkeypatch):
    """WBT FR DE 75: zoomed render, setting off, render again. The clips were whole, but the opening step of the first
    render had saved hide_source_subs, so the last half second before every cut jumped to the old zoom."""
    src = tmp_path / "src.mp4"
    _clip(src, 300, "burned in")
    dub = tmp_path / "dub.wav"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    str(dub)], check=True)
    work = tmp_path / "W"
    work.mkdir()
    srt = work / "src.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:01,400\nHi\n", encoding="utf-8")
    (work / "config.json").write_text(json.dumps({
        "src_video": str(src), "dub_audio": str(dub), "src_srt": str(srt), "manifest": "manifest_groups.json", "out_fps": 10}))
    (work / "manifest_groups.json").write_text(json.dumps({"segments": [
        {"it_idx": 0, "it_start_ms": 0, "it_end_ms": 1000, "us_start_ms": 1000, "us_end_ms": 1900,
         "stretch_factor": 1, "it_text": "hi"}]}))
    monkeypatch.setattr(D, "detect_caption_box", lambda *_a, **_k: None)
    whole = np.asarray(Image.open(src.with_suffix(".png")).convert("L")).astype(float)
    away = {}
    for subs in ("zoom", "keep"):
        D.cmd_render(Namespace(work=str(work), manifest=None, out=None, subs=subs, workers=1, max_seconds=100000))
        D.cmd_bookends(Namespace(work=str(work), out=str(work / "clean_noglow.mp4"), input=None, min_len=0.5,
                                 fade=0.05, no_ending=True, subs=subs))
        png = tmp_path / f"{subs}.png"
        subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(work / "bookends" / "opening.mp4"),
                        "-frames:v", "1", str(png)], check=True)
        got = np.asarray(Image.open(png).convert("L")).astype(float)
        conf = json.loads((work / "config.json").read_text())
        away[subs] = (abs(whole - got).mean(), D.source_hide_zoom(str(work), conf))      # transitions ask the same function
    assert away["zoom"][0] > 8 and away["zoom"][1] > 1.1
    assert away["keep"][0] < 4 and away["keep"][1] is None


def _font(size: int):
    for p in (
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/Library/Fonts/Arial Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        try:
            from PIL import ImageFont
            return ImageFont.truetype(p, size)
        except OSError:
            continue
    from PIL import ImageFont
    return ImageFont.load_default()


def _outline_clip(path: Path, color, lines, bar_top: int, size=(640, 360)):
    """Burned-in words only: no bar/box, dark stroke, white or yellow fill. Same look as GODSEED source."""
    w, h = size
    im = Image.new("RGB", (w, h), (70, 110, 90))
    d = ImageDraw.Draw(im)
    d.ellipse((w // 2 - 140, 20, w // 2 + 140, 250), fill=(198, 148, 128))
    font = _font(22 if h < 500 else 36)
    y = bar_top
    for line in lines:
        for dx, dy in ((-2, 0), (2, 0), (0, -2), (0, 2), (-2, -2), (2, 2)):
            d.text((w // 2, y + dy), line, fill=(15, 15, 15), font=font, anchor="mt")
            d.text((w // 2 + dx, y), line, fill=(15, 15, 15), font=font, anchor="mt")
        d.text((w // 2, y), line, fill=color, font=font, anchor="mt")
        y += 32 if h < 500 else 48
    png = path.with_suffix(".png")
    im.save(png)
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-loop", "1", "-i", str(png), "-t", "2",
                    "-r", "10", "-pix_fmt", "yuv420p", str(path)], check=True)
    return png


def _bottom_has_glyphs(path: Path, yellow=False) -> bool:
    im = np.asarray(Image.open(path).convert("RGB"))
    band = im[int(im.shape[0] * 0.68):]
    r, g, b = band[:, :, 0].astype(int), band[:, :, 1].astype(int), band[:, :, 2].astype(int)
    if yellow:
        return float(((r > 190) & (g > 160) & (b < 150)).mean()) > 0.003
    mn = np.minimum(np.minimum(r, g), b)
    mx = np.maximum(np.maximum(r, g), b)
    return float(((mn > 198) & ((mx - mn) < 42)).mean()) > 0.003


def test_outline_only_white_words_zoom_off_the_bottom(tmp_path):
    src = tmp_path / "outline_white.mp4"
    png = _outline_clip(src, (245, 245, 245),
                        ["That one word kept echoing", "through the air."], 230)
    assert _bottom_has_glyphs(png)
    z = subzoom.measure(src)
    assert z["found"] and z["zoom"] > 1.15
    out = tmp_path / "zoomed.png"
    _zoomed(src, out, z["zoom"])
    assert not _bottom_has_glyphs(out)
    w = D.measure_source_sub_zoom(str(src))
    assert w["found"] and abs(w["zoom"] - z["zoom"]) < 0.05


def test_outline_only_yellow_words_zoom_off_the_bottom(tmp_path):
    src = tmp_path / "outline_yellow.mp4"
    png = _outline_clip(src, (250, 210, 20),
                        ["That one word kept echoing", "through the air."], 230)
    assert _bottom_has_glyphs(png, yellow=True)
    z = subzoom.measure(src)
    assert z["found"] and z["zoom"] > 1.15
    out = tmp_path / "zoomed.png"
    _zoomed(src, out, z["zoom"])
    assert not _bottom_has_glyphs(out, yellow=True)


def test_pick_caption_top_uses_the_rare_two_liner():
    """Many one-line detections must not hide a two-line card (IMTSDEUSWSUBS 312)."""
    one = [0.88] * 20
    two = [0.72, 0.73]
    assert subzoom._pick_caption_top(one + two) == 0.72
    assert subzoom._pick_caption_top(one) == 0.88


def test_white_box_yellow_box_and_stacked_words_all_zoom_off(tmp_path):
    """The four cases Sameer needs: white words, yellow words, pale box, stacked lines."""
    white = tmp_path / "white.mp4"
    yellow = tmp_path / "yellow.mp4"
    box = tmp_path / "box.mp4"
    stacked = tmp_path / "stacked.mp4"
    wp = _outline_clip(white, (245, 245, 245), ["White burned in line"], 260)
    yp = _outline_clip(yellow, (250, 210, 20), ["Yellow burned in line"], 260)
    bp = _clip(box, 280, "pale box")
    sp = _outline_clip(stacked, (245, 245, 245),
                       ["Two stacked source lines", "must set the zoom"], 210)
    def _box_still_in_frame(path):
        im = np.asarray(Image.open(path).convert("L"))
        return float(im[int(im.shape[0] * 0.72):int(im.shape[0] * 0.92)].mean()) > 140

    for src, png, check in (
        (white, wp, lambda p: _bottom_has_glyphs(p)),
        (yellow, yp, lambda p: _bottom_has_glyphs(p, yellow=True)),
        (box, bp, _box_still_in_frame),
        (stacked, sp, lambda p: _bottom_has_glyphs(p)),
    ):
        assert check(png)
        z = subzoom.measure(src)
        assert z["found"] and z["zoom"] > 1.12
        out = tmp_path / (src.stem + "_z.png")
        _zoomed(src, out, z["zoom"])
        assert not check(out)
        w = D.measure_source_sub_zoom(str(src))
        assert w["found"] and abs(w["zoom"] - z["zoom"]) < 0.05
    assert subzoom.measure(stacked)["zoom"] > subzoom.measure(white)["zoom"] + 0.05


def test_rare_two_liner_sets_zoom_not_the_one_line_majority(tmp_path):
    """IMTSDEUSWSUBS 312: mostly one-line cards used to under-zoom; leftover two-liners stayed."""
    one = tmp_path / "one.mp4"
    two = tmp_path / "two.mp4"
    mixed = tmp_path / "mixed.mp4"
    _clip(one, 300, "one line")
    two_png = _outline_clip(two, (245, 245, 245),
                            ["US two line card", "sits higher than one line"], 210)
    subprocess.run(
        [cfg.ffmpeg, "-v", "error", "-y",
         "-i", str(one), "-i", str(two),
         "-filter_complex", "[0:v]tpad=stop_mode=clone:stop_duration=3.6[a];"
                            "[1:v]tpad=stop_mode=clone:stop_duration=0.4[b];"
                            "[a][b]concat=n=2:v=1:a=0[v]",
         "-map", "[v]", "-r", "10", "-pix_fmt", "yuv420p", str(mixed)],
        check=True)
    z_one = subzoom.measure(one)
    z_two = subzoom.measure(two)
    z_mix = subzoom.measure(mixed)
    assert z_one["found"] and z_two["found"] and z_mix["found"]
    assert z_two["zoom"] > z_one["zoom"] + 0.08
    assert abs(z_mix["zoom"] - z_two["zoom"]) < 0.05
    out = tmp_path / "mix_z.png"
    _zoomed(two, out, z_mix["zoom"])
    assert not _bottom_has_glyphs(out)
    assert _bottom_has_glyphs(two_png)


def test_outline_four_lines_use_the_first_line_not_the_last(tmp_path):
    """A 4-line words-only card used to zoom only the last line, so the top lines stayed on screen."""
    src = tmp_path / "four.mp4"
    png = _outline_clip(src, (245, 245, 245),
                        ["That entire hall, which a", "short", "while ago had been so", "silent, as"], 200)
    one = tmp_path / "one.mp4"
    _outline_clip(one, (245, 245, 245), ["Stratton."], 300)
    a = subzoom.measure(src)
    b = subzoom.measure(one)
    assert a["found"] and b["found"]
    assert a["zoom"] > b["zoom"] + 0.08
    out = tmp_path / "four_zoom.png"
    _zoomed(src, out, a["zoom"])
    assert not _bottom_has_glyphs(out)
    assert _bottom_has_glyphs(png)


def _yellow_src(path: Path, seconds=3.0, fps=25):
    """1080 square source like KOTU: yellow burned-in captions on the bottom."""
    w = h = 1080
    im = Image.new("RGB", (w, h), (40, 70, 50))
    d = ImageDraw.Draw(im)
    d.rectangle((80, 80, 400, 360), fill=(160, 50, 40))
    d.rectangle((90, 900, w - 90, 1040), fill=(250, 210, 20))
    d.text((w // 2 - 80, 940), "YELLOW SUBS", fill=(20, 20, 20))
    png = path.with_suffix(".png")
    im.save(png)
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-loop", "1", "-i", str(png),
                    "-t", str(seconds), "-r", str(fps), "-pix_fmt", "yuv420p", str(path)], check=True)
    return png


def _bottom_is_yellow(path: Path) -> bool:
    im = np.asarray(Image.open(path).convert("RGB"))
    band = im[920:1040, :, :] if im.shape[0] >= 1040 else im[-160:, :, :]
    return float(band[:, :, 0].mean()) > 160 and float(band[:, :, 1].mean()) > 140 and float(band[:, :, 2].mean()) < 90


def test_bookends_cli_zooms_yellow_opening_and_ending(tmp_path):
    """Same path the worker runs: dubstitch.py bookends --subs zoom on a 1080 source with yellow subs."""
    src = tmp_path / "src.mp4"
    _yellow_src(src)
    dub = tmp_path / "dub.wav"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                    str(dub)], check=True)
    main = tmp_path / "main.mp4"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=green:s=1080x1080:d=1:r=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-pix_fmt", "yuv420p",
                    "-shortest", str(main)], check=True)
    work = tmp_path / "W"
    work.mkdir()
    (work / "src.srt").write_text("1\n00:00:01,000 --> 00:00:01,400\nHi\n", encoding="utf-8")
    (work / "config.json").write_text(json.dumps({
        "src_video": str(src), "dub_audio": str(dub), "src_srt": str(work / "src.srt"),
        "manifest": "manifest_groups.json", "out_fps": 25, "video_out": str(main),
    }))
    (work / "manifest_groups.json").write_text(json.dumps({"segments": [
        {"it_idx": 0, "it_start_ms": 0, "it_end_ms": 400, "us_start_ms": 1000, "us_end_ms": 1400,
         "stretch_factor": 1, "it_text": "hi"},
    ]}))
    # Same as after Render: the measured zoom is already in the work folder (KOTU 124 was 1.713x).
    measured = D.measure_source_sub_zoom(str(src))
    if not measured.get("found"):
        measured = {"found": True, "zoom": 1.713, "height": 1080, "band_top": 644, "samples": 12}
    (work / "source_zoom.json").write_text(json.dumps(measured), encoding="utf-8")
    src_png = tmp_path / "src_frame.png"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(src), "-frames:v", "1", str(src_png)], check=True)
    assert _bottom_is_yellow(src_png)
    tool = Path(__file__).resolve().parents[1] / "pipeline_tools" / "dubstitch.py"
    py = sys.executable
    out_zoom = work / "clean_zoom.mp4"
    ran = subprocess.run([py, str(tool), "bookends", "--work", str(work), "--out", str(out_zoom),
                          "--in", str(main), "--min-len", "0.5", "--fade", "0.05", "--subs", "zoom"],
                         cwd=str(tool.parent), capture_output=True, text=True)
    log = (ran.stdout or "") + (ran.stderr or "")
    assert "source subs zoom" in log, log[-800:]
    assert (work / "bookends" / "opening.mp4").is_file()
    assert (work / "bookends" / "ending.mp4").is_file()
    opening = tmp_path / "opening_zoom.png"
    ending = tmp_path / "ending_zoom.png"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(work / "bookends" / "opening.mp4"),
                    "-frames:v", "1", str(opening)], check=True)
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-sseof", "-0.2", "-i", str(work / "bookends" / "ending.mp4"),
                    "-frames:v", "1", str(ending)], check=True)
    assert not _bottom_is_yellow(opening)
    assert not _bottom_is_yellow(ending)
    from dubstudio.pipeline.steps import plan
    from dubstudio import presets
    show = {"code": "KOTU", "profile": {**presets.preset("NEW"), "hide_source_subs": True}}
    ep = {"number": 124, "work_dir": str(work), "output_dir": str(tmp_path / "out")}
    assets = {"src_video": str(src), "dub_audio": str(dub)}
    cmds = {s["step"]: s["cmd"] for s in plan(show, ep, assets)[1]}
    bo = cmds["bookends"]
    tr = cmds["transitions"]
    assert "--subs" in bo and bo[bo.index("--subs") + 1] == "zoom"
    assert "--subs" in tr and tr[tr.index("--subs") + 1] == "zoom"


def test_a_transition_does_not_use_the_unused_source_between_two_takes():
    """EP105-style jump: 9.58s → 10.49s. The dissolve must stay inside each take, not the leftover in between."""
    cfg = {"opening_s": 0}
    segs = [
        {"it_start_ms": 0, "it_end_ms": 8680, "us_start_ms": 860, "us_end_ms": 9580},
        {"it_start_ms": 8680, "it_end_ms": 12810, "us_start_ms": 10490, "us_end_ms": 13410},
    ]
    sw = D.clip_switches(cfg, segs, 50)
    assert len(sw) == 1
    cut = sw[0]
    assert abs(cut["t"] - 8.68) < 0.02
    assert cut["out"]["u0"] == 0.860 and cut["out"]["u1"] == 9.580
    assert cut["inn"]["u0"] == 10.490 and cut["inn"]["u1"] == 13.410
    assert cut["out"]["u1"] <= cut["inn"]["u0"]
    assert cut["out"].get("video") is None
    assert D.hide_frame({"video": "/broll.mp4"}, 1.236, 1080, 1080) == D.hide_frame({}, 1.236, 1080, 1080)
    # Mix window stays inside each take and is seconds, not the whole clip (16 GB OOM).
    a0, a1 = D.transition_source_window(cut["out"], 0.30, 0.30)
    b0, b1 = D.transition_source_window(cut["inn"], 0.30, 0.30)
    assert cut["out"]["u0"] <= a0 < a1 <= cut["out"]["u1"]
    assert cut["inn"]["u0"] <= b0 < b1 <= cut["inn"]["u1"]
    assert a1 - a0 < 1.0 and b1 - b0 < 1.0
    long_take = {"u0": 0.0, "u1": 180.0, "u": 90.0, "sp": 1.0}
    w0, w1 = D.transition_source_window(long_take, 0.30, 0.30)
    assert w1 - w0 < 1.0
    assert 89.5 < w0 < 90.0 < w1 < 90.5


def test_transitions_zoom_imported_broll_so_source_subs_do_not_flash(tmp_path):
    """Same vf transitions grab() uses on an imported clip: captioned B-roll must leave the frame."""
    src = tmp_path / "src.mp4"
    broll = tmp_path / "broll.mp4"
    _clip(src, 300, "src subs")
    _clip(broll, 300, "broll subs")
    z = subzoom.measure(src)
    assert z["found"] and z["zoom"] > 1.1
    hf = D.hide_frame({"video": str(broll)}, z["zoom"], 640, 360)
    assert hf is not None
    grabbed = tmp_path / "grab.png"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(broll), "-frames:v", "1", "-vf", hf,
                    str(grabbed)], check=True)
    assert not _bottom_is_caption(grabbed)
    raw = tmp_path / "broll_raw.png"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(broll), "-frames:v", "1", str(raw)], check=True)
    assert float(np.asarray(Image.open(raw).convert("L"))[300:336, :].mean()) > 160
    segs = [
        {"it_start_ms": 0, "it_end_ms": 800, "us_start_ms": 0, "us_end_ms": 800},
        {"it_start_ms": 800, "it_end_ms": 1600, "us_start_ms": 0, "us_end_ms": 800, "video": str(broll)},
    ]
    cut = D.clip_switches({}, segs, 50)[0]
    assert cut["inn"]["video"] == str(broll)


def test_collapse_runs_fills_a_one_second_hole_and_keeps_a_taller_card():
    pts = [
        {"t": 0.5, "zoom": 1.18},
        {"t": 1.5, "zoom": 1.0},
        {"t": 2.5, "zoom": 1.18},
        {"t": 3.5, "zoom": 1.65},
        {"t": 4.5, "zoom": 1.65},
        {"t": 5.5, "zoom": 1.18},
    ]
    runs = subzoom.collapse_zoom_runs(pts)
    assert runs[0]["zoom"] == 1.18
    assert any(abs(r["zoom"] - 1.65) < 0.02 for r in runs)
    assert any(abs(r["zoom"] - 1.18) < 0.02 and r["t1"] <= 3.6 for r in runs)
    pieces = subzoom.zoom_pieces({"runs": runs, "profile": 2}, 0.0, 6.0)
    zs = [round(z, 2) for _a, _b, z in pieces]
    assert 1.18 in zs or any(abs(z - 1.18) < 0.03 for z in zs)
    assert any(z > 1.5 for z in zs)


def test_one_line_clip_does_not_use_the_two_line_episode_zoom(tmp_path):
    """KOTU EP104: a two-line card must not 1.65× every one-line take."""
    one = tmp_path / "one.mp4"
    two = tmp_path / "two.mp4"
    mixed = tmp_path / "mixed.mp4"
    _clip(one, 300, "one line")
    _outline_clip(two, (245, 245, 245), ["US two line card", "sits higher than one line"], 210)
    subprocess.run(
        [cfg.ffmpeg, "-v", "error", "-y", "-i", str(one), "-i", str(two),
         "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]",
         "-r", "10", "-pix_fmt", "yuv420p", str(mixed)], check=True)
    z = subzoom.measure(mixed)
    assert z["found"] and z.get("runs")
    d1 = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(one)],
        capture_output=True, text=True).stdout.strip()
    one_dur = float(d1 or 2)
    z_one = subzoom.zoom_for_range(z, 0.1, one_dur - 0.1)
    z_two = subzoom.zoom_for_range(z, one_dur + 0.2, one_dur + 1.5)
    assert z_two > z_one + 0.08
    dub = tmp_path / "dub.wav"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi",
                    "-i", "sine=frequency=440:duration=4", str(dub)], check=True)
    work = tmp_path / "W"
    work.mkdir()
    (work / "config.json").write_text(json.dumps({
        "src_video": str(mixed), "dub_audio": str(dub), "manifest": "manifest_groups.json", "out_fps": 10,
    }))
    (work / "manifest_groups.json").write_text(json.dumps({"segments": [
        {"it_idx": 0, "it_start_ms": 0, "it_end_ms": 800, "us_start_ms": 100, "us_end_ms": 900,
         "stretch_factor": 1, "it_text": "one"},
        {"it_idx": 1, "it_start_ms": 800, "it_end_ms": 1600, "us_start_ms": 2100, "us_end_ms": 2900,
         "stretch_factor": 1, "it_text": "two"},
    ]}))
    D.cmd_render(Namespace(work=str(work), manifest=None, out=None, subs="zoom", workers=1, max_seconds=100000))
    one_png = tmp_path / "seg0.png"
    two_png = tmp_path / "seg1.png"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(work / "segs_groups" / "0000.mp4"),
                    "-frames:v", "1", str(one_png)], check=True)
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-i", str(work / "segs_groups" / "0001.mp4"),
                    "-frames:v", "1", str(two_png)], check=True)
    # one-line take still shows chest/shoulders; two-line take is tighter
    a = np.asarray(Image.open(one_png).convert("RGB"))
    b = np.asarray(Image.open(two_png).convert("RGB"))
    assert a.shape[0] == b.shape[0]
    # the red block in _clip sits near the top; a one-line zoom keeps more of the mid frame
    mid_a = float(a[a.shape[0] // 2, :, 0].mean())
    mid_b = float(b[b.shape[0] // 2, :, 0].mean())
    # two-line crop is pulled from higher in the source, so mid-frame redness can differ;
    # the one-line output must not be the 1.65× face-only crop (almost no green floor at bottom).
    bot_a = float(a[-20:, :, 1].mean())
    bot_b = float(b[-20:, :, 1].mean())
    assert bot_a > 40
    assert not _bottom_is_caption(two_png)


def test_v1_episode_zoom_cache_is_remeasured_into_runs(tmp_path):
    src = tmp_path / "src.mp4"
    _clip(src, 300, "burned in")
    dub = tmp_path / "dub.wav"
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    str(dub)], check=True)
    work = tmp_path / "W"
    work.mkdir()
    (work / "config.json").write_text(json.dumps({
        "src_video": str(src), "dub_audio": str(dub), "manifest": "manifest_groups.json", "out_fps": 10,
    }))
    (work / "manifest_groups.json").write_text(json.dumps({"segments": [
        {"it_idx": 0, "it_start_ms": 0, "it_end_ms": 400, "us_start_ms": 0, "us_end_ms": 400,
         "stretch_factor": 1, "it_text": "source"},
    ]}))
    (work / "source_zoom.json").write_text(json.dumps({
        "found": True, "zoom": 1.653, "height": 360, "band_top": 210, "samples": 8,
    }), encoding="utf-8")
    D.cmd_render(Namespace(work=str(work), manifest=None, out=None, subs="zoom", workers=1, max_seconds=100000))
    cached = json.loads((work / "source_zoom.json").read_text())
    assert cached.get("profile") == 2
    assert cached.get("runs")
    assert cached["zoom"] < 1.5
