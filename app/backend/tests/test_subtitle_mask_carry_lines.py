"""A caption line OCR lost on a few frames is masked there too; a changed caption is not."""
import importlib.util
from pathlib import Path

import cv2
import numpy as np

spec = importlib.util.spec_from_file_location(
    "subtitle_mask_carry", Path(__file__).parents[1] / "dubstudio/cleanup/worker/subtitle_mask.py")
sm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sm)

W = H = 480
TOP, LOW = [60, 300, 420, 345], [60, 350, 420, 395]


def _video(path, tops):
    out = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 25, (W, H))
    noise = np.random.default_rng(1).integers(60, 110, (H, W, 3), np.uint8)
    for t in tops:
        f = cv2.GaussianBlur(noise, (0, 0), 3)
        for text, y in ((t, 333), ("of the old order", 383)):
            if text:
                cv2.putText(f, text, (75, y), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (255, 255, 255), 3)
        out.write(f)
    out.release()


def _recs(n, missing, shot=lambda i: 0):
    return [{"frame": i, "shot": shot(i), "status": "auto_caption", "reason": "text_lines",
             "rects": [list(LOW)] if i in missing else [list(TOP), list(LOW)]} for i in range(n)]


def test_missing_line_is_carried(tmp_path):
    v = tmp_path / "v.avi"
    _video(v, ["Although she said"] * 10)
    r = _recs(10, {0, 1, 2, 6, 9})
    assert sm.carry_lines(str(v), r, width=W, height=H) == 5
    assert all(TOP in x["rects"] for x in r)


def test_changed_or_absent_line_is_not_carried(tmp_path):
    v = tmp_path / "v.avi"
    _video(v, ["Although she said"] * 5 + ["Then it began to"] * 3 + [None] * 2)
    r = _recs(10, {5, 6, 7, 8, 9})
    assert sm.carry_lines(str(v), r, width=W, height=H) == 0


def test_a_shot_cut_is_not_crossed(tmp_path):
    v = tmp_path / "v.avi"
    _video(v, ["Although she said"] * 10)
    r = _recs(10, {5, 6, 7, 8, 9}, shot=lambda i: 0 if i < 5 else 5)
    assert sm.carry_lines(str(v), r, width=W, height=H) == 0


def test_a_box_that_stops_before_the_last_word_is_completed(tmp_path):
    v = tmp_path / "v.avi"
    _video(v, ["Although she said I"] * 6)
    r = _recs(6, set())
    full = [60, 300, 440, 345]
    for i, x in enumerate(r):
        x["rects"][0] = [60, 300, 352, 345] if i in (2, 3) else list(full)
    assert sm.carry_lines(str(v), r, width=W, height=H) == 2
    assert full in r[2]["rects"] and full in r[3]["rects"]


def test_a_box_that_is_only_a_little_wider_adds_nothing(tmp_path):
    v = tmp_path / "v.avi"
    _video(v, ["Although she said"] * 6)
    r = _recs(6, set())
    r[2]["rects"][0] = [60, 300, 430, 345]
    r[3]["rects"][0] = [60, 300, 470, 345]
    before = [[list(q) for q in x["rects"]] for x in r]
    assert sm.carry_lines(str(v), r, width=W, height=H) == 0
    assert [x["rects"] for x in r] == before
