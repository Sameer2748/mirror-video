"""A tall caption may grow upward past the frame's midpoint (it used to be cut there and its top line survived)."""
import importlib.util
from pathlib import Path

import numpy as np

WORKER = Path(__file__).resolve().parents[1] / "dubstudio" / "cleanup" / "worker"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, WORKER / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


sm = _load("subtitle_mask")

H = W = 1080


def _line(y0, y1, x0=260, x1=820, text="some caption words", conf=0.97):
    poly = [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]
    return (np.array(poly, np.float32), text, conf)


def _frame():
    return np.full((H, W, 3), 90, np.uint8)


def _stack(top, n, line_h=60, gap=8):
    return [_line(top + i * (line_h + gap), top + i * (line_h + gap) + line_h) for i in range(n)]


def test_top_row_is_a_quarter_of_the_frame():
    assert sm.top_row(1080) == 270
    assert sm.TOP_LIMIT < 0.5


def test_caption_reaching_above_midpoint_is_masked_in_full():
    lines = _stack(top=470, n=6)                       # rows 470 .. 470+6*68, midpoint is 540
    polys = [p for p, _, _ in lines]
    rects, meta = sm.frame_mask(_frame(), lines, polys)
    assert rects, meta
    assert min(r[1] for r in rects) < 470, "top line must be inside the mask"
    assert max(r[3] for r in rects) >= 470 + 5 * 68 + 60
    assert meta["touches_mid"] is False


def test_caption_below_midpoint_is_unchanged():
    lines = _stack(top=800, n=3)
    polys = [p for p, _, _ in lines]
    rects, _ = sm.frame_mask(_frame(), lines, polys)
    assert len(rects) == 3
    assert min(r[1] for r in rects) >= 800 - 15


def test_scene_text_far_above_the_caption_is_not_joined():
    caption = _stack(top=860, n=2)
    sign = [_line(330, 390, text="HOTEL BELLAVISTA")]    # in the new read area, nowhere near the caption
    lines = sign + caption
    polys = [p for p, _, _ in lines]
    rects, meta = sm.frame_mask(_frame(), lines, polys)
    assert min(r[1] for r in rects) >= 860 - 15
    assert meta["scene_text"] == 1


def test_nothing_is_masked_above_the_top_limit():
    lines = _stack(top=100, n=3)                       # a caption in the top 20 % of the frame
    polys = [p for p, _, _ in lines]
    rects, _ = sm.frame_mask(_frame(), lines, polys)
    assert all(r[1] >= sm.top_row(H) for r in rects)
