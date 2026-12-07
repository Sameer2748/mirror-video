from dubstudio.pipeline.library_cast import (
    CAST_PROMPT, COMPLETE_PROMPT, apply_people_map, expand_cast_names,
    frame_sample_indexes, stray_people, who_cast_lines)


def test_frame_sample_keeps_the_last_shots():
    idx = frame_sample_indexes(100, target=24, tail=8)
    assert idx[-8:] == list(range(92, 100))
    assert 0 in idx
    assert len(idx) <= 24


def test_cast_prompt_reads_both_scripts_and_late_names():
    assert "WHOLE source narration AND the whole dub" in CAST_PROMPT
    assert "last minute" in CAST_PROMPT
    assert "also_called" in CAST_PROMPT
    assert "Elias / Ellis" in CAST_PROMPT
    assert "Do not map a distinct person onto another lead" in COMPLETE_PROMPT


def test_stray_people_are_the_labels_not_in_cast():
    cast = {"cast": [{"name": "Frankie Allen", "also_called": ["Francis"]}]}
    shots = [
        {"people": ["Frankie Allen"]},
        {"people": ["Ellis Olson"]},
        {"people": ["man in brown tweed (Jake)"]},
        {"people": ["Francis"]},
    ]
    stray = stray_people(shots, cast)
    assert "Ellis Olson" in stray
    assert "man in brown tweed (Jake)" in stray
    assert "Frankie Allen" not in stray
    assert "Francis" not in stray


def test_expand_and_who_lines_include_aliases():
    cast = {"cast": [
        {"name": "Elias Oliver", "also_called": ["Ellis Olson", "Elias"]},
        {"name": "Jake", "also_called": []},
    ]}
    names = expand_cast_names(cast)
    assert names == ["Elias Oliver", "Ellis Olson", "Elias", "Jake"]
    lines = who_cast_lines(cast)
    assert "Elias Oliver (also called Ellis Olson, Elias)" in lines
    assert "Jake" in lines


def test_apply_people_map_rewrites_stray_labels():
    shots = [{"n": 82, "people": ["Ellis Olson", "Eila"]}]
    got = apply_people_map(shots, {"Ellis Olson": "Elias Oliver"})
    assert got[0]["people"] == ["Elias Oliver", "Eila"]
