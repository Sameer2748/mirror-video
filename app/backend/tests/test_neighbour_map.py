"""Neighbour source pack: N-1 / N / N+1 only, exclusive ranges, group-break on file change."""
import json
from pathlib import Path

from dubstudio.pipeline import neighbour_map as nm


def _sents(texts, start=0, dur=1000):
    out = []
    t = start
    for i, text in enumerate(texts):
        out.append({"i": i, "text": text, "start_ms": t, "end_ms": t + dur})
        t += dur
    return out


def test_allowed_eps_only():
    assert nm.allowed_src_eps(3) == {2, 3, 4}


def test_reject_off_by_two():
    this = _sents(["alpha beta gamma"] * 4)
    m = {
        "files": [
            nm._file_entry("this", 3, this, 0, 3),
            {"role": "next", "src_ep": 5, "src_i0": 0, "src_i1": 1, "start_ms": 0, "end_ms": 1000, "n_sents": 2},
        ],
        "dub": [],
    }
    errs = nm.validate_map(m, 3, has_prev=False, has_next=True)
    assert any("not in N-1/N/N+1" in e or "next must be" in e for e in errs)


def test_reject_four_files():
    this = _sents(["x"] * 2)
    m = {
        "files": [
            {"role": "prev", "src_ep": 2, "src_i0": 0, "src_i1": 0, "start_ms": 0, "end_ms": 1},
            {"role": "this", "src_ep": 3, "src_i0": 0, "src_i1": 0, "start_ms": 0, "end_ms": 1},
            {"role": "next", "src_ep": 4, "src_i0": 0, "src_i1": 0, "start_ms": 0, "end_ms": 1},
            {"role": "next", "src_ep": 4, "src_i0": 1, "src_i1": 1, "start_ms": 1, "end_ms": 2},
        ],
        "dub": [],
    }
    errs = nm.validate_map(m, 3, True, True)
    assert errs


def test_edge_batch_no_invented_file():
    this = _sents(["hello there friend"] * 6)
    dub = _sents(["hello there friend"] * 6)
    m, errs = nm.build_lexical(1, dub, None, this, None, has_prev_file=False, has_next_file=False)
    assert [f["role"] for f in m["files"]] == ["this"]
    assert m["files"][0]["src_ep"] == 1


def test_weak_neighbour_does_not_attach():
    this = _sents(["the sword of kaelyn burns bright in the hall"] * 8)
    nxt = _sents(["potatoes and market prices for grain today"] * 8)
    dub = _sents(["the sword of kaelyn burns bright in the hall"] * 6 + ["kaelyn draws the sword again"] * 2)
    m, errs = nm.build_lexical(10, dub, None, this, nxt, False, True)
    assert all(f["role"] != "next" for f in m["files"])


def test_next_attaches_when_end_overlaps():
    this = _sents(["opening in the castle with kaelyn"] * 6)
    nxt = _sents(["the dragon of the north mountain wakes"] * 6)
    dub = (
        _sents(["opening in the castle with kaelyn"] * 4)
        + _sents(["the dragon of the north mountain wakes"] * 4, start=4000)
    )
    m, errs = nm.build_lexical(10, dub, None, this, nxt, False, True)
    roles = [f["role"] for f in m["files"]]
    assert "this" in roles and "next" in roles
    assert {f["src_ep"] for f in m["files"]} <= {9, 10, 11}


def test_exclusive_dub_lines():
    spans = [
        {"role": "this", "i0": 0, "i1": 9},
        {"role": "next", "i0": 7, "i1": 9},
        {"role": "prev", "i0": 0, "i1": 2},
    ]
    dub = [{"i": i, "text": "x", "start_ms": i, "end_ms": i + 1} for i in range(10)]
    out = nm._exclusive_dub_spans(spans, dub)
    by = {s["role"]: s for s in out}
    prev_set = set(range(by["prev"]["i0"], by["prev"]["i1"] + 1))
    next_set = set(range(by["next"]["i0"], by["next"]["i1"] + 1))
    this_set = set(range(by["this"]["i0"], by["this"]["i1"] + 1))
    assert not (prev_set & this_set)
    assert not (next_set & this_set)
    assert not (prev_set & next_set)


def test_prev_is_tail_next_is_head():
    prev = _sents(["p"] * 80)
    nxt = _sents(["n"] * 80)
    i0, i1 = nm._clamp_neighbour_range("prev", prev, 0, 10)
    assert i1 == 79 and i0 >= 79 - nm.NEIGHBOUR_MAX_SENTS
    j0, j1 = nm._clamp_neighbour_range("next", nxt, 20, 70)
    assert j0 == 0 and j1 <= nm.NEIGHBOUR_MAX_SENTS - 1


def test_this_range_not_shrunk():
    this = _sents(["alpha beta"] * 10)
    raw = {
        "need": None,
        "files": [{"role": "this", "src_ep": 3, "src_i0": 0, "src_i1": 4}],
        "dub": [],
    }
    m, errs = nm.parse_claude_map(raw, 3, this, None, this, None, False, False)
    this_f = next(f for f in m["files"] if f["role"] == "this")
    assert this_f["src_i0"] == 0 and this_f["src_i1"] == 9


def test_claude_off_by_two_stripped():
    this = _sents(["alpha beta gamma"] * 6)
    nxt = _sents(["delta"] * 4)
    dub = _sents(["alpha"] * 6)
    raw = {
        "need": "next",
        "files": [
            {"role": "this", "src_ep": 3, "src_i0": 0, "src_i1": 5},
            {"role": "next", "src_ep": 5, "src_i0": 0, "src_i1": 3},
        ],
        "dub": [],
    }
    m, errs = nm.parse_claude_map(raw, 3, dub, None, this, nxt, False, True)
    assert errs
    assert any("next must be" in e or "not in N-1/N/N+1" in e for e in errs)


def test_trailing_dub_stays_on_next_when_need_next():
    this = _sents(["a"] * 4)
    nxt = _sents(["b"] * 4)
    m = {
        "need": "next",
        "files": [
            nm._file_entry("this", 2, this, 0, 3),
            nm._file_entry("next", 3, nxt, 0, 3),
        ],
        "dub": [{"role": "this", "i0": 0, "i1": 1}, {"role": "next", "i0": 2, "i1": 2}],
    }
    assert nm.dub_allowed_src_ep(m, 0, n_dub=4) == 2
    assert nm.dub_allowed_src_ep(m, 2, n_dub=4) == 3
    assert nm.dub_allowed_src_ep(m, 3, n_dub=4) == 3


def test_mask_sim_blocks_other_episode_rows():
    this = _sents(["a"] * 2)
    nxt = _sents(["b"] * 2)
    m = {
        "files": [
            nm._file_entry("this", 2, this, 0, 1),
            nm._file_entry("next", 3, nxt, 0, 1),
        ],
        "dub": [{"role": "this", "i0": 0, "i1": 0}, {"role": "next", "i0": 1, "i1": 1}],
    }
    src = [
        {"src_ep": 2, "text": "a"},
        {"src_ep": 2, "text": "a2"},
        {"src_ep": 3, "text": "b"},
        {"src_ep": 3, "text": "b2"},
    ]
    sim = [[0.9, 0.8, 0.99, 0.7], [0.95, 0.2, 0.4, 0.3]]
    out = nm.mask_similarity(sim, src, m)
    assert out[0][2] == -1.0 and out[0][3] == -1.0
    assert out[0][0] == 0.9
    assert out[1][0] == -1.0 and out[1][1] == -1.0
    assert out[1][2] == 0.4


def test_snap_join_cut_fixes_early_next():
    this = _sents(["opening in the castle with kaelyn"] * 6 + ["after waiting his rebirth had arrived"])
    nxt = _sents(
        ["he crossed his legs and held his breath"]
        + ["a storm was brewing inside"] * 4
        + ["it's transparent"]
    )
    dub = _sents(
        ["opening in the castle with kaelyn"] * 6
        + ["after waiting his rebirth had arrived"]
        + ["er schlug die beine übereinander"]
        + ["a storm was brewing inside"] * 2
        + ["sie ist durchsichtig"]
    )
    m = {
        "need": "next",
        "files": [
            nm._file_entry("this", 2, this, 0, len(this) - 1),
            nm._file_entry("next", 3, nxt, 0, 2),
        ],
        "dub": [{"role": "this", "i0": 0, "i1": 3}, {"role": "next", "i0": 4, "i1": len(dub) - 1}],
    }
    m = nm.snap_join_cut(m, dub, None, this, nxt)
    by = {s["role"]: s for s in m["dub"]}
    cut = next(r["i"] for r in dub if "beine" in r["text"])
    assert m.get("join_dub_cut") == cut
    assert by["this"]["i1"] == cut - 1
    assert by["next"]["i0"] == cut
    nxt_f = next(f for f in m["files"] if f["role"] == "next")
    assert nxt_f["src_i0"] == 0
    assert nxt_f["src_i1"] >= 5


def test_group_break_on_src_ep():
    assert nm.source_file_breaks_group({"src_ep": 3}, {"src_ep": 4})
    assert not nm.source_file_breaks_group({"src_ep": 3}, {"src_ep": 3})
    assert not nm.source_file_breaks_group({"src_ep": None}, {"src_ep": 3})


def test_concat_tags_local_clocks(tmp_path: Path):
    this = {"sentences": [
        {"idx": 0, "text": "a castle opening", "start_ms": 0, "end_ms": 1000},
        {"idx": 1, "text": "kaelyn speaks", "start_ms": 1000, "end_ms": 2000},
    ]}
    nxt = {"sentences": [
        {"idx": 0, "text": "dragon mountain wakes", "start_ms": 0, "end_ms": 800},
    ]}
    dub = {"sentences": [
        {"idx": 0, "text": "a castle opening kaelyn", "start_ms": 0, "end_ms": 1000},
        {"idx": 1, "text": "dragon mountain wakes", "start_ms": 1000, "end_ms": 2000},
    ]}
    (tmp_path / "sentences_src.json").write_text(json.dumps(this), encoding="utf-8")
    (tmp_path / "sentences_dub.json").write_text(json.dumps(dub), encoding="utf-8")
    (tmp_path / "neighbour_src_next.json").write_text(json.dumps(nxt), encoding="utf-8")
    m, _ = nm.build_from_work(tmp_path, 10)
    rows = nm.concat_src_rows(tmp_path)
    assert rows
    eps = {r["src_ep"] for r in rows}
    assert eps <= {9, 10, 11}
    # local clocks: next file may restart at 0
    if 11 in eps:
        assert any(r["src_ep"] == 11 and r["start_ms"] == 0 for r in rows)
    pack = nm.pack_slice_specs(m)
    assert pack
    assert all(p["end_ms"] >= p["start_ms"] for p in pack)
