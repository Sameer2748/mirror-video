"""Short leftover = one B-roll or none. Long leftover = several ranked shots."""
from pathlib import Path

from dubstudio.pipeline.broll_policy import (
    LONG_BROLL_S, broll_people_ok, editor_broll_catalog, hole_broll_s, is_long_broll_hole,
    is_usable_broll, max_broll_shots, park_scene_edit_cache, whole_sentence_broll_ok)


def test_two_second_hole_is_one_shot_or_none():
    dub, src = 4.0, 1.6  # 4 - 1.6/0.8 = 2.0 s of B-roll to reach 0.80×
    assert abs(hole_broll_s(dub, src) - 2.0) < 1e-6
    assert not is_long_broll_hole(dub, src)
    assert max_broll_shots(dub, src) == 1


def test_twenty_two_second_freeze_may_use_several_shots():
    dub, src = 22.2, 0.64  # IMTS FR-DE EP30 IT#107 class
    assert hole_broll_s(dub, src) >= LONG_BROLL_S
    assert is_long_broll_hole(dub, src)
    assert max_broll_shots(dub, src) == 3


def test_eight_second_gap_is_the_long_cutoff():
    assert not is_long_broll_hole(10.0, 2.0)  # 10 - 2.5 = 7.5
    assert is_long_broll_hole(10.0, 1.6)  # 10 - 2.0 = 8.0


def test_long_broll_may_leave_own_clip_under_080():
    from dubstudio.pipeline.broll_policy import allow_slow_own_after_broll
    assert not allow_slow_own_after_broll(2.0)
    assert not allow_slow_own_after_broll(7.9)
    assert allow_slow_own_after_broll(8.0)
    assert allow_slow_own_after_broll(18.0)


def test_editor_catalog_keeps_other_place_shots():
    shots = [
        dict(n=1, broll="yes", type="reaction", location="riding arena", start=10, end=15, people=["Kira"]),
        dict(n=2, broll="yes", type="reaction", location="riding field", start=20, end=25, people=["Kira"]),
        dict(n=3, broll="no", type="talking", location="riding arena", start=30, end=40, people=["Kira"]),
        dict(n=4, broll="yes", type="reaction", location="mixed", start=50, end=55, people=["Kira"]),
    ]
    people = {1: ["Kira"], 2: ["Kira"], 3: ["Kira"], 4: ["Kira"]}
    cat = editor_broll_catalog(
        shots, need=["Kira"], loc="riding arena", own_ns=(), avoid=(), mid=12,
        people_of=lambda n: people[n])
    ns = [row["n"] for row in cat]
    assert 1 in ns and 2 in ns
    assert 3 not in ns and 4 not in ns
    assert ns[0] == 1
    assert cat[1]["n"] == 2 and cat[1]["same_place"] is False
    assert is_usable_broll(shots[0]) and not is_usable_broll(shots[2])


def test_tom_sameer_line_cannot_cut_to_manish():
    """No B-roll is better than a third person on a two-hander."""
    shots = [
        dict(n=1, broll="yes", type="reaction", location="cafe", start=10, end=14, people=["Tom"]),
        dict(n=2, broll="yes", type="reaction", location="cafe", start=20, end=24, people=["Sameer"]),
        dict(n=3, broll="yes", type="reaction", location="cafe", start=30, end=34, people=["Tom", "Sameer"]),
        dict(n=4, broll="yes", type="reaction", location="cafe", start=40, end=44, people=["Manish"]),
        dict(n=5, broll="yes", type="reaction", location="cafe", start=50, end=54, people=["Tom", "Manish"]),
        dict(n=6, broll="yes", type="establishing", location="cafe", start=60, end=64, people=[]),
    ]
    people = {r["n"]: r["people"] for r in shots}
    cast = ["Tom", "Sameer", "Manish"]
    cat = editor_broll_catalog(
        shots, need=["Tom", "Sameer"], loc="cafe", own_ns=(), avoid=(), mid=12,
        people_of=lambda n: people[n], cast=cast)
    ns = [row["n"] for row in cat]
    assert set(ns) == {1, 2, 3, 6}
    assert 4 not in ns and 5 not in ns
    assert not broll_people_ok(["Manish"], ["Tom", "Sameer"], cast)
    assert broll_people_ok(["Tom"], ["Tom", "Sameer"], cast)
    assert broll_people_ok([], ["Tom", "Sameer"], cast)
    open_list = editor_broll_catalog(
        shots, need=["Tom", "Sameer"], loc="cafe", own_ns=(), avoid=(), mid=12,
        people_of=lambda n: people[n], cast=cast, strict_people=False)
    extra_ns = {row["n"] for row in open_list if row.get("extra")}
    assert extra_ns == {4, 5}


def test_editor_catalog_drops_own_take_overlap():
    shots = [dict(n=9, broll="yes", type="establishing", location="garden path", start=1.0, end=4.0, people=[])]
    cat = editor_broll_catalog(
        shots, need=[], loc="tree-lined area", own_ns=(), avoid=[(1.2, 3.8)], mid=2.0,
        people_of=lambda n: [])
    assert cat == []


def test_empty_parts_is_not_a_whole_sentence_broll():
    """Odyssey 78: leftover with no library shots. Empty set is a subset of reaction/neutral."""
    assert set() <= {"reaction", "neutral"}
    quiet = lambda a, b: 0.0
    u = dict(dialogue=False, parts=[])
    assert whole_sentence_broll_ok(u, quiet) is False
    u["parts"] = [dict(type="reaction", us0=10.0, us1=12.0)]
    assert whole_sentence_broll_ok(u, quiet) is True
    u["dialogue"] = True
    assert whole_sentence_broll_ok(u, quiet) is False
    talking = dict(dialogue=False, parts=[dict(type="talking", us0=1.0, us1=2.0)])
    assert whole_sentence_broll_ok(talking, quiet) is False


def test_scene_redo_parks_slowfix_plan_not_only_par_cache(tmp_path):
    w = Path(tmp_path)
    (w / "scene").mkdir()
    (w / "scene_slowfix").mkdir()
    (w / "scene" / "scene_manifest.par_cache.json").write_text("{}", encoding="utf-8")
    (w / "scene_slowfix" / "broll_plan_editor.json").write_text('{"19": {}}', encoding="utf-8")
    (w / "scene_slowfix" / "decisions.json").write_text("[]", encoding="utf-8")
    parked = park_scene_edit_cache(w)
    assert not (w / "scene_slowfix" / "broll_plan_editor.json").exists()
    assert not (w / "scene_slowfix" / "decisions.json").exists()
    assert not (w / "scene" / "scene_manifest.par_cache.json").exists()
    assert len(parked) == 3
