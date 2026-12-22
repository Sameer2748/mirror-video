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
    assert (w, h) == (400 - 0, 86) or w == min(int(W * 920 / 960), 400 + 50)
    assert h == 86


def test_region_not_taller_than_text_keeps_text_height():
    _, _, _, h = card([[300, 900, 780, 960]])          # 60 px tall repair, card is 86
    assert h == 86


def test_wider_region_widens_the_card():
    _, _, w, _ = card([[100, 900, 900, 960]])
    assert w >= 800 + 16 - 1


def test_taller_region_grows_the_card_over_the_repair():
    # zoom could not bring a 200 px repair under the 86 px card (capped shot): the card covers it
    x, y, w, h = card([[300, 800, 780, 1000]])
    assert h >= 200 + 16
    assert y <= 800 and y + h >= 1000 - 1


def test_growth_is_limited():
    _, _, _, h = card([[300, 100, 780, 1075]])
    assert h <= int(H * A.BOX_MAX_H)
