"""Step 2 helpers the Check matching screen uses: spec round-trip and joining neighbours that share footage."""
import json
from pathlib import Path
from dubstudio.pipeline import decisions as dec


def make_work(tmp_path):
    w = tmp_path / "w"; w.mkdir()
    dub = [{"text": t} for t in ["Uno due tre", "Quattro cinque sei", "Sette otto", "Nove dieci", "Undici", "Dodici", "Tredici"]]
    src = [{"text": t} for t in ["One two three", "Four five six", "Seven eight", "Nine ten", "Eleven twelve"]]
    auto = {"0": {"src": 0, "kind": "DP match"}, "2": {"src": 2, "kind": "DP match"}, "3": {"src": 3, "kind": "DP match"},
            "6": {"src": 2, "kind": "DP match"}}
    (w / "prep.json").write_text(json.dumps({"dub": dub, "src": src, "auto": auto}))
    return w


def test_pipeline_mkdec_accepts_spaced_kana(tmp_path):
    import subprocess, sys
    from pathlib import Path as P
    w = tmp_path / "mk"; w.mkdir()
    (w / "prep.json").write_text(json.dumps({
        "dub": [{"text": "ゴーカのウィルソン家の邸宅は、幅広い光に包まれていた。"}],
        "src": [{"text": "The luxurious Wilson estate was brightly lit."}],
    }))
    (w / "spec.py").write_text('A(0,"ゴ ー カ",0,"luxurious","x")\n')
    mk = P(__file__).resolve().parents[3] / "pipeline_tools" / "mkdec.py"
    r = subprocess.run([sys.executable, str(mk), str(w), str(w / "spec.py")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    d = json.loads((w / "decisions.json").read_text())
    assert d["assign"]["0"]["dub_prefix"].startswith("ゴーカ")


def test_cjk_keyword_matches_without_whisper_spaces(tmp_path):
    """Japanese spec keywords are Whisper tokens with spaces; the sentence is unspaced. Latin stays strict."""
    w = tmp_path / "jp"; w.mkdir()
    (w / "prep.json").write_text(json.dumps({
        "dub": [{"text": "ゴーカのウィルソン家の邸宅は、幅広い光に包まれていた。"}],
        "src": [{"text": "The luxurious Wilson estate was brightly lit."}],
        "auto": {},
    }))
    spec = 'A(0,"ゴ ー カ",0,"luxurious","x")\n'
    dec.from_spec(w, spec)
    d = json.loads((w / "decisions.json").read_text())
    assert d["assign"]["0"]["dub_prefix"].startswith("ゴーカ")
    assert d["assign"]["0"]["src_prefix"].startswith("The luxurious")
    try:
        dec.from_spec(w, 'A(0,"Nope",0,"Hello","x")\n')
        raise AssertionError("latin mismatch must still fail")
    except ValueError as ex:
        assert "lacks 'Nope'" in str(ex)
    assert dec._kw("ゴーカのウィルソン家の邸宅は") == "ゴーカ"
    assert dec._kw("The luxurious Wilson estate") == "The luxurious Wilson"


def test_to_spec_round_trip(tmp_path):
    w = make_work(tmp_path)
    spec = ('G([(0,"Uno"),(1,"Quattro")],[0,1],"One","one beat")\nA(4,"Undici",4,"Eleven","x")\n'
            'C(3,"ok")\nGAP(5,"Dodici","none")\n')
    dec.from_spec(w, spec); d1 = json.loads((w / "decisions.json").read_text())
    p = json.loads((w / "prep.json").read_text())
    dec.from_spec(w, dec.to_spec(p, d1)); d2 = json.loads((w / "decisions.json").read_text())
    assert d1 == d2


def test_refresh_spec_replaces_stale_japanese_keywords(tmp_path):
    """Old spec keywords are Whisper tokens from a previous split; current row 1 is a different sentence."""
    w = tmp_path / "jp"; w.mkdir()
    (w / "prep.json").write_text(json.dumps({
        "dub": [
            {"text": "ゴーカのウィルソン家の邸宅は、幅広い光に包まれていた。"},
            {"text": "今夜は一族の家長であるウィルソン夫人の70歳の誕生日を祝う宴席だ。"},
        ],
        "src": [{"text": "The luxurious Wilson estate was brightly lit."},
                {"text": "Tonight is a banquet for Mrs Wilson's 70th birthday."}],
        "auto": {"0": {"src": 0, "kind": "DP match"}, "1": {"src": 1, "kind": "DP match"}},
    }))
    (w / "decisions.json").write_text(json.dumps({
        "groups": [],
        "assign": {"1": {"src": 1, "reason": "stale keyword"}},
        "confirm": {}, "repeat": {}, "gap": {}, "unused_notes": {},
    }))
    (w / "spec.py").write_text('A(1,"孤 児 院",1,"Tonight","stale")\n')
    spec = dec.refresh_spec(w)
    assert "孤 児 院" not in spec
    assert "今夜は" in spec
    dec.from_spec(w, spec)
    assert json.loads((w / "decisions.json").read_text())["assign"]["1"]["src"] == 1


def test_resolve_joins_neighbours_and_marks_far_auto_as_repeat(tmp_path):
    w = tmp_path / "ov"; w.mkdir()
    dub = [{"text": f"D{i} word extra", "start_ms": i * 2000, "end_ms": i * 2000 + 800} for i in range(8)]
    src = [{"text": f"S{i} word extra", "start_ms": i * 2000, "end_ms": i * 2000 + 900} for i in range(8)]
    auto = {str(i): {"src": i, "kind": "DP match"} for i in range(8)}
    auto["2"] = {"src": 1, "kind": "DP match"}   # neighbour of 1, same footage -> group
    auto["6"] = {"src": 1, "kind": "DP match"}   # far, different text -> gap (R only if the dub text repeats)
    (w / "prep.json").write_text(json.dumps({"dub": dub, "src": src, "auto": auto}))
    r = dec.accept_auto(w)
    assert r == {"confirmed": 0, "gaps": 0}
    D = json.loads((w / "decisions.json").read_text())
    assert any(g["members"] == [1, 2] for g in D["groups"])
    assert "6" in D["gap"] and "6" not in D["repeat"]
    assert dec.overlap_pairs(w) == []


def test_from_spec_clips_full_read_span_to_three_lines(tmp_path):
    w = tmp_path / "clip"
    w.mkdir()
    dub = [{"text": "Penniless now"}]
    src = [{"text": f"Line {i} word"} for i in range(20)]
    (w / "prep.json").write_text(json.dumps({"dub": dub, "src": src, "auto": {}}))
    dec.from_spec(w, 'A(0,"Penniless",[0, 9],"Line","AI full read")\n')
    d = json.loads((w / "decisions.json").read_text())
    assert d["assign"]["0"]["src"] == [0, 2]


def test_clip_src_span_keeps_later_source_for_later_rows():
    assert dec.clip_src_span(4) == 4
    assert dec.clip_src_span([10, 12]) == [10, 12]
    assert dec.clip_src_span([0, 9]) == [0, 2]
    assert dec.clip_src_span([134, 160]) == [134, 136]
    assert dec.clip_src_span([3, 3]) == 3


def test_full_read_too_far_skips_penniless_row_jumping_to_the_password_scene():
    assert dec.full_read_too_far((17, 17), [134, 160]) is True
    assert dec.full_read_too_far((17, 17), [16, 18]) is False
    assert dec.full_read_too_far((4, 4), 4) is False


def test_too_many_gaps_blocks_a_mostly_gapped_episode(tmp_path):
    w = tmp_path / "g"; w.mkdir()
    dub = [{"text": f"D{i} word extra"} for i in range(10)]
    src = [{"text": f"S{i} word extra"} for i in range(10)]
    (w / "prep.json").write_text(json.dumps({"dub": dub, "src": src, "auto": {"0": {"src": 0, "kind": "DP match"}}}))
    (w / "decisions.json").write_text(json.dumps({
        "groups": [], "assign": {}, "confirm": {}, "repeat": {},
        "gap": {str(i): "x" for i in range(1, 9)}, "unused_notes": {},
    }))
    assert dec.gap_counts(w) == (8, 10)
    assert dec.too_many_gaps(w)
    from dubstudio import cloud
    try:
        cloud.prepare_cut_decisions(w, log=lambda m: None)
        raise AssertionError("mostly-gapped cut must not send")
    except RuntimeError as ex:
        assert "of 10 rows were gapped" in str(ex)


def test_cover_flagged_keeps_groups_and_fills_leftover_case_a(tmp_path):
    """AI matching can leave a Case A row and an unmatched row; do not wipe the group."""
    w = tmp_path / "jp"; w.mkdir()
    dub = [{"text": f"D{i} word extra"} for i in range(4)]
    src = [{"text": f"S{i} word extra"} for i in range(4)]
    auto = {"0": {"src": 0, "kind": "DP match"}, "1": {"src": 1, "kind": "Case A reuse"}}
    (w / "prep.json").write_text(json.dumps({"dub": dub, "src": src, "auto": auto}))
    (w / "decisions.json").write_text(json.dumps({
        "groups": [{"members": [0, 2], "src": 0, "reason": "AI group"}],
        "assign": {}, "confirm": {}, "repeat": {}, "gap": {}, "unused_notes": {},
    }))
    assert dec.missing(w) == [1, 3]
    assert dec.cover_flagged(w) == [1, 3]
    D = json.loads((w / "decisions.json").read_text())
    assert D["groups"][0]["members"] == [0, 2]
    assert "1" in D["confirm"] and "3" in D["gap"]
    assert dec.missing(w) == []


def test_prepare_cut_covers_leftover_case_a_before_sheet(tmp_path):
    from dubstudio import cloud
    w = tmp_path / "cut"; w.mkdir()
    dub = [{"text": f"D{i} word extra", "start_ms": i * 2000, "end_ms": i * 2000 + 800} for i in range(3)]
    src = [{"text": f"S{i} word extra", "start_ms": i * 2000, "end_ms": i * 2000 + 900} for i in range(3)]
    auto = {"0": {"src": 0, "kind": "DP match"}, "1": {"src": 1, "kind": "Case A reuse"}}
    (w / "prep.json").write_text(json.dumps({"dub": dub, "src": src, "auto": auto}))
    (w / "decisions.json").write_text(json.dumps(
        {"groups": [], "assign": {}, "confirm": {}, "repeat": {}, "gap": {}, "unused_notes": {}}))
    notes = []
    cloud.prepare_cut_decisions(w, log=notes.append)
    D = json.loads((w / "decisions.json").read_text())
    assert "1" in D["confirm"] and "2" in D["gap"]
    assert notes and "covered 2 leftover" in notes[-1]


def test_prepare_cut_rewrites_spec_after_old_r2_fetch(tmp_path):
    """Retry used to fetch the old spec.py from R2 after resolve; mkdec then rebuilt groups 0."""
    from dubstudio import cloud
    w = tmp_path / "cut"; w.mkdir()
    dub = [{"text": f"D{i} word extra", "start_ms": i * 2000, "end_ms": i * 2000 + 800} for i in range(4)]
    src = [{"text": f"S{i} word extra", "start_ms": i * 2000, "end_ms": i * 2000 + 900} for i in range(4)]
    auto = {str(i): {"src": i, "kind": "DP match"} for i in range(4)}
    auto["2"] = {"src": 1, "kind": "DP match"}
    (w / "prep.json").write_text(json.dumps({"dub": dub, "src": src, "auto": auto}))
    (w / "decisions.json").write_text(json.dumps(
        {"groups": [], "assign": {}, "confirm": {}, "repeat": {}, "gap": {}, "unused_notes": {}}))
    (w / "spec.py").write_text("# stale spec from R2\n")
    notes = []
    cloud.prepare_cut_decisions(w, log=notes.append)
    spec = (w / "spec.py").read_text()
    assert "stale spec from R2" not in spec
    assert "G([" in spec
    D = json.loads((w / "decisions.json").read_text())
    assert any(g["members"] == [1, 2] for g in D["groups"])
    assert notes and "joined" in notes[-1]


def test_join_neighbours_and_leave_far_pairs(tmp_path):
    w = make_work(tmp_path)
    # row 1 assigned to S2, which row 2 (automatic) already shows -> one beat in two lines -> group 1-2 on S2;
    # row 6 (automatic S2) is far from rows 1-2 -> left for the editor
    spec = 'A(1,"Quattro",2,"Seven","AI pick")\nA(4,"Undici",4,"Eleven","x")\nGAP(5,"Dodici","none")\n'
    new, joined, left = dec.join_shared(w, spec, [[1, 2, 900], [2, 6, 900], [1, 6, 900]])
    assert joined == [[1, 2]] and sorted(left) == [[1, 6], [2, 6]]
    dec.from_spec(w, new); d = json.loads((w / "decisions.json").read_text())
    assert d["groups"] == [{"members": [1, 2], "dub_prefixes": ["Quattro cinque sei", "Sette otto"], "src": 2,
                            "src_prefix": "Seven eight", "reason": d["groups"][0]["reason"]}]
    assert "1" not in d["assign"] and d["assign"]["4"]["src"] == 4 and "5" in d["gap"]
    assert "AI pick" in d["groups"][0]["reason"]


def test_join_grows_to_whole_groups(tmp_path):
    w = make_work(tmp_path)
    spec = 'G([(2,"Sette"),(3,"Nove")],[2,3],"Seven","beat")\nA(1,"Quattro",2,"Seven","x")\n'
    new, joined, _ = dec.join_shared(w, spec, [[1, 2, 500]])
    assert joined == [[1, 3]]                     # the existing group 2-3 is absorbed whole, never split
    dec.from_spec(w, new); d = json.loads((w / "decisions.json").read_text())
    assert [g["members"] for g in d["groups"]] == [[1, 2, 3]] and d["groups"][0]["src"] == [2, 3]


def test_check_spec_runs_the_pipeline_sheet(env):
    """With the fake pipeline the sheet passes; a spec that does not read is reported, not raised."""
    from dubstudio.config import cfg
    w = env["tmp"] / "chk"; w.mkdir()
    (w / "prep.json").write_text(json.dumps({"dub": [{"text": "Ciao"}, {"text": "Bene"}], "src": [{"text": "Hello"}],
                                             "auto": {"0": {"src": 0, "kind": "DP match"}}}))
    ok = dec.check_spec(w, 'GAP(1,"Bene","none")\n', cfg.pipeline_python, cfg.scripts, "IT,US")
    assert ok["ok"] and ok["problems"] == [] and ok["counts"]["gap"] == 1
    bad = dec.check_spec(w, 'A(1,"Nope",0,"Hello","x")\n', cfg.pipeline_python, cfg.scripts, "IT,US")
    assert not bad["ok"] and "lacks 'Nope'" in bad["problems"][0]
    assert not (w / "decisions.json").exists()    # the real work folder is never written by a check


def test_top5_alternatives_for_flagged_rows():
    from dubstudio.pipeline.decisions import alternatives
    prep = {"dub": [{}, {}, {}], "src": [{}] * 6,
            "sim": [[0.1, 0.9, 0.2, 0.3, 0.4, 0.5], [0.6, 0.1, 0.2, 0.3, 0.4, 0.5], [0.0, 0.1, 0.2, 0.3, 0.4, 0.8]],
            "auto": {"0": {"src": 1, "kind": "DP match"}, "1": {"src": 0, "kind": "Case A reuse"}}}
    a = alternatives(prep)
    assert set(a) == {"1", "2"}                         # row 0 was decided by the matcher; 1 is Case A; 2 unmatched
    assert [k for k, _ in a["2"]] == [5, 4, 3, 2, 1] and a["1"][0] == [0, 0.6]
