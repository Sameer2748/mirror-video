"""A video with one fixed subtitle strip gets the whole strip masked; a card that follows its text is left alone."""
import copy

from dubstudio.cleanup.worker import subtitle_mask as M

W = H = 720


def _rec(i, text, rects, reason):
    return {"frame": i, "text_box": text, "rects": rects, "reason": reason, "style": "card" if reason == "card" else "open_text"}


def _strip_video():
    out = []
    for i in range(400):
        d = i % 40
        out.append(_rec(i, [80 + d, 626, 640 - d, 686], [[36, 611, 684, 699]], "card"))
    out.append(_rec(400, [160, 627, 560, 684], [[140, 620, 580, 660], [160, 647, 540, 692]], "text_lines"))   # two lines
    out.append(_rec(401, [200, 655, 520, 681], [[180, 648, 540, 688]], "text_lines"))                         # one line
    out.append(_rec(402, [200, 400, 520, 440], [[190, 390, 530, 450]], "text_lines"))                         # a sign
    out.append({"frame": 403, "text_box": None, "rects": [], "reason": "no_reliable_text", "style": None})
    return out


def test_short_lines_get_the_whole_strip():
    r = _strip_video()
    before = copy.deepcopy(r)
    assert M.strip_fill(r, width=W, height=H) == 2
    two, one = r[400]["rects"][0], r[401]["rects"][0]
    assert (two[0], two[2], two[3]) == (36, 684, 699) and two[1] <= 612
    assert (one[0], one[2], one[3]) == (36, 684, 699) and 636 <= one[1] <= 644
    assert len(r[400]["rects"]) == 1 and r[400]["style"] == "card"
    assert r[402:] == before[402:] and r[:400] == before[:400]


def test_a_card_that_follows_its_text_is_left_alone():
    r = []
    for i in range(400):
        d = i % 40 * 4
        r.append(_rec(i, [100 + d, 626, 620 - d, 686], [[85 + d, 611, 635 - d, 699]], "card"))
    r.append(_rec(400, [200, 627, 520, 684], [[180, 620, 540, 692]], "text_lines"))
    before = copy.deepcopy(r)
    assert M.strip_fill(r, width=W, height=H) == 0 and r == before


def test_few_cards_prove_no_strip():
    r = _strip_video()[300:]
    before = copy.deepcopy(r)
    assert M.strip_fill(r, width=W, height=H) == 0 and r == before


def test_a_label_under_the_strip_does_not_hide_the_caption():
    r = _strip_video()[:400]
    for i in range(200, 272):
        r[i] = _rec(i, [502, 697, 577, 717], [[485, 611, 589, 720]], "card")
    assert M.strip_fill(r, width=W, height=H) == 72
    assert all(x["rects"][0] == [36, 611, 684, 699] for x in r)
    r = _strip_video()[:400]
    r.append(_rec(700, [502, 697, 577, 717], [[485, 690, 589, 720]], "text_lines"))   # no caption after it
    before = copy.deepcopy(r)
    assert M.strip_fill(r, width=W, height=H) == 0 and r == before
