"""White text on a dark see-through box: the whole box is masked, also in dark scenes. Other styles keep their masks."""
import copy

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("cv2")

from dubstudio.cleanup.worker import subtitle_mask as sm

W = H = 1080
TEXT = [300, 950, 780, 1030]
BOX = [280, 938, 800, 1042]                   # 20 px beside and 12 px above / below the text


def picture(light=120.0, box=None, factor=.74, seed=1):
    """A scene with structure in both directions, darkened inside `box`."""
    rng = np.random.default_rng(seed)
    g = light + light * .35 * np.sin(np.arange(W) / 37.0)[None, :] + light * .15 * np.sin(np.arange(H) / 61.0)[:, None]
    g = g + rng.normal(0, 1.2, (H, W))
    if box:
        x0, y0, x1, y1 = box
        g[y0:y1, x0:x1] *= factor
    return np.clip(g, 0, 255).astype(np.uint8)


def rec(i, text="a", dim="none", reason="text_lines", box=TEXT):
    r = {"frame": i, "text": text, "text_box": list(box), "rects": [[box[0] - 11, box[1] - 11, box[2] + 11, box[3] + 11]], "reason": reason,
         "style": "open_text" if reason == "text_lines" else "card"}
    if dim != "none":
        r["dim"] = dim
    return r


def test_the_box_is_measured():
    d = sm.dim_box(picture(box=BOX), TEXT, 270)
    assert abs(d["ratio"] - .74) < .03
    assert all(abs(a - b) <= 2 for a, b in zip(d["sides"], BOX))


@pytest.mark.parametrize("g", [picture(), picture(light=4, box=BOX), picture(seed=3, light=200)])
def test_nothing_is_seen_where_there_is_no_box_or_no_light(g):
    assert sm.dim_box(g, TEXT, 270) is None


def test_dark_captions_take_the_size_from_the_others():
    d = {"ratio": .74, "sides": list(BOX)}
    R = [rec(i, "a", d) for i in range(3)] + [rec(i, "b", d) for i in range(3, 6)] + [rec(i, "c", None) for i in range(6, 9)]
    assert sm.dim_fill(R, width=W, height=H) == 9
    for r in R:
        x0, y0, x1, y1 = r["rects"][0]
        assert len(r["rects"]) == 1 and x0 <= BOX[0] and y0 <= BOX[1] and x1 >= BOX[2] and y1 >= BOX[3] and r["style"] == "card"
        assert x0 > BOX[0] - 20 and y0 > BOX[1] - 20                    # not more than the box and its small border


@pytest.mark.parametrize("dims", [
    [None, None, None, None],                                                                            # another style
    [{"ratio": .74, "sides": BOX}, None, None, None],                                                    # one chance hit
    [{"ratio": .45, "sides": BOX}, {"ratio": .86, "sides": BOX}, {"ratio": .6, "sides": BOX}, None],     # not one box
])
def test_other_styles_keep_their_masks(dims):
    R = [rec(i, str(i), d) for i, d in enumerate(dims)]
    before = copy.deepcopy(R)
    assert sm.dim_fill(R, width=W, height=H) == 0 and R == before
