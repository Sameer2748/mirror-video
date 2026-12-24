"""Cleaned-source subtitle card: width and height follow max(text, cleaning region)."""
from PIL import ImageFont
from pathlib import Path

from dubstudio.cleanup import adaptive as A

FONT = ImageFont.truetype(str(Path(A.__file__).resolve().parents[2] / "assets" / "fonts" / "Poppins-Bold.ttf"), 30)
W = H = 1080


def layout(text_w=400, box_h=86):
    return {"text_w": text_w, "box_h": box_h, "font": FONT, "lines": ["hello there"], "line_h": 38}


def card(boxes, z=1.0, **kw):
    x, y, a, rgb = A.overlay_card(layout(**kw), boxes, z, W, H, True)
    return x, y, a.shape[1] - 1, a.shape[0] - 1


def test_no_region_keeps_text_size():
    _, _, w, h = card([])
    assert (w + 1, h + 1) == (450, 86)


def test_region_not_taller_than_text_keeps_text_height():
    _, _, _, h = card([[300, 900, 780, 960]])          # 60 px tall repair, card is 86
    assert h + 1 == 86


def test_wider_region_widens_the_card():
    _, _, w, _ = card([[100, 900, 900, 960]])
    assert w == 800 + 2 * A.BOX_EDGE - 1


def test_taller_region_grows_the_card_over_the_repair():
    # zoom could not bring a 200 px repair under the 86 px card (capped shot): the card covers it
    x, y, w, h = card([[300, 800, 780, 1000]])
    assert h == 200 + 2 * A.BOX_EDGE - 1
    assert y <= 800 and y + h >= 1000 - 1


def test_growth_is_limited():
    _, _, _, h = card([[300, 100, 780, 1075]])
    assert h <= int(H * A.BOX_MAX_H) + 2 * A.BOX_EDGE


def test_width_and_height_are_each_the_greater_of_repair_and_text():
    for box, tw, th in (([400, 900, 700, 1000], 600, 60), ([200, 900, 900, 940], 300, 120), ([500, 930, 560, 960], 500, 90)):
        x, y, w, h = card([box], text_w=tw, box_h=th)
        rw, rh = box[2] - box[0] + 2 * A.BOX_EDGE, box[3] - box[1] + 2 * A.BOX_EDGE
        assert (w + 1, h + 1) == (max(rw, tw + 50), rh if box[3] - box[1] > th else th)
        assert x <= box[0] and y <= box[1] and x + w + 1 >= box[2] and y + h + 1 >= box[3]


def test_it_is_calculated_after_the_zoom():
    # 840 px wide and 240 px high, down to the edge: at 1.18 it is 991 px wide and starts at row 991
    x, y, w, h = card([[120, 840, 960, 1080]], z=1.18)
    assert abs(w + 1 - (840 * 1.18 + 2 * A.BOX_EDGE)) <= 3 and w + 1 < W and x > 0          # not the full width
    assert abs(y - (840 * 1.18 - A.BOX_EDGE)) <= 2 and y + h + 1 == H
