"""TRA FR OLDCANVAS 8 (owner, 26 Dec 2026): the box is as big as the subtitle that was removed, or as the text needs; never bigger
than the cleaned area because of the cleaning's margin or of a few frames with a bigger mask."""
import json, shutil, subprocess
from pathlib import Path

import numpy as np
import pytest

from dubstudio.cleanup import adaptive as A, geometry as G

OURS = "final composited support written by minimax_clean.py; a mask does not prove the clean is correct"
AREA = [180, 920, 900, 1052]                          # 132 px: a subtitle of 110 with 11 px around it


def test_the_margin_is_only_known_for_our_own_cleaning():
    g = dict(width=1080, height=1080, provenance=OURS)
    assert G.margin_of(g) == 11 and G.margin_of(dict(g, width=720, height=720)) == 7 and G.margin_of(dict(g, margin_px=9)) == 9
    assert G.margin_of(dict(g, provenance="recovered repair rectangles; shots detected on the cleaned video")) == 0 and G.margin_of({}) == 0


def test_a_few_frames_with_a_bigger_mask_do_not_count():
    want = [191, 931, 889, 1041]
    assert A.removed_box([(AREA, 40)], 11, 25) == want
    grow = [([180 - 5 * k, 920 - 5 * k, 900 + 5 * k, 1052], 1) for k in range(1, 16)]
    assert A.removed_box([(AREA, 20), *grow], 11, 25) == want
    assert A.removed_box([(AREA, 30), ([180, 860, 900, 1052], 9)], 11, 25) == [191, 871, 889, 1041]      # held for a moment: it was there
    assert A.removed_box([(AREA, 6), ([180, 948, 900, 1052], 3)], 11, 25) == want                       # a short subtitle
    assert A.removed_box([], 11, 25) is None and A.removed_box([([500, 1000, 520, 1020], 9)], 11, 25) is None
    moving = [([180, 900 - 6 * k, 900, 1010 - 6 * k], 1) for k in range(20)]
    x0, y0, x1, y1 = A.removed_box(moving, 11, 25)
    assert 780 < y0 < 860 and y1 > y0


def _box(tmp_path, provenance, text, area=AREA, spike=None):
    """A real render over a flat grey picture; the darker part is the box."""
    boxes = [list(area)] * 100
    if spike:
        for k in range(50, 54):
            boxes[k] = spike
    geo = G.geometry_from_boxes(boxes, source_id="S", cleaned_id="C", width=1080, height=1080, fps_num=25); geo["provenance"] = provenance
    (tmp_path / "cleanup_geometry.json").write_text(json.dumps(geo))
    (tmp_path / "manifest_groups.json").write_text(json.dumps(dict(total_ms=4000, segments=[dict(it_start_ms=0, it_end_ms=4000, us_start_ms=0, us_end_ms=4000)])))
    (tmp_path / "s.srt").write_text(f"1\n00:00:00,000 --> 00:00:04,000\n{text}\n")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=0xB0B0B0:s=1080x1080:r=25:d=4", "-pix_fmt", "yuv420p", str(tmp_path / "c.mp4")], check=True)
    font = Path(A.__file__).resolve().parents[2] / "assets" / "fonts" / "Poppins-Bold.ttf"
    A.render_adaptive(tmp_path, tmp_path / "c.mp4", tmp_path / "s.srt", tmp_path / "o.mp4", font_path=str(font))
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", "2.08", "-i", str(tmp_path / "o.mp4"), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True).stdout
    d = np.frombuffer(raw, np.uint8).reshape(1080, 1080) < 120
    ys, xs = np.where(d.sum(1) > 60)[0], np.where(d.sum(0) > 20)[0]
    return int(xs[0]), int(ys[0]), int(xs[-1]) + 1, int(ys[-1]) + 1


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_the_box_in_the_video(tmp_path):
    near = lambda a, b: all(abs(x - y) <= 2 for x, y in zip(a, b))
    one = _box(tmp_path, OURS, "Allo, la Terre!", spike=[100, 820, 1000, 1079])
    assert near(one, (191, 931, 889, 1041)), one                                                        # one short line: the removed subtitle
    x0, y0, x1, y1 = _box(tmp_path, OURS, "Recherche regnait le chaos habituel du dejeuner, et personne ne disait rien")
    assert 124 <= y1 - y0 <= 130 and x0 <= 191 and x1 >= 889                                             # two lines need more than 110
    old = _box(tmp_path, "recovered repair rectangles", "Allo, la Terre!")
    assert near(old, (176, 916, 904, 1056)), old                                                        # BTR FR 61-115: as before
