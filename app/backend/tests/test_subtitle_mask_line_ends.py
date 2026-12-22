"""The last comma or full stop of a caption line is inside the mask (Odyssey EP13 642, 14961-14970)."""
import importlib.util
from pathlib import Path

_p = Path(__file__).resolve().parents[1] / "dubstudio" / "cleanup" / "worker" / "subtitle_mask.py"
_s = importlib.util.spec_from_file_location("subtitle_mask_ends", _p)
sm = importlib.util.module_from_spec(_s)
_s.loader.exec_module(sm)


def rec(i, rects, style="open_text", shot=0, **k):
    return {"frame": i, "shot": shot, "rects": [list(r) for r in rects], "style": style, **k}


def ends(*records):
    n = sm.cover_line_ends(list(records), width=1080, height=1080)
    return n, [r["rects"] for r in records]


def test_the_full_stop_that_was_cut_in_half_is_inside():
    n, [[r]] = ends(rec(642, [[206, 967, 845, 1055]]))       # its full stop sits at x 838-852
    assert n == 1 and r[2] >= 852 + 11
    assert r[1] == 967 and r[3] == 1055                      # only the ends move
    assert 206 - r[0] == r[2] - 845                          # both ends, so the area stays centred on the text


def test_every_line_of_a_caption_and_the_frame_edges():
    _, [rs] = ends(rec(1, [[107, 856, 933, 936], [5, 917, 1075, 993]]))
    assert rs[0][2] > 945 and rs[1][0] == 0 and rs[1][2] == 1080


def test_a_card_and_an_empty_frame_stay_as_they_are():
    n, out = ends(rec(1, [[153, 908, 939, 1051]], style="card"), rec(2, [], style=None))
    assert n == 0 and out == [[[153, 908, 939, 1051]], []]


def test_a_held_frame_follows_the_caption_it_was_taken_from():
    text, card = [[206, 967, 845, 1055]], [[153, 908, 939, 1051]]
    n, out = ends(rec(1, text), rec(2, text, style=None, status="held"), rec(3, card, style="card", shot=3), rec(4, card, style=None, shot=3, status="held"))
    assert n == 2 and out[1] == out[0] and out[3] == card
