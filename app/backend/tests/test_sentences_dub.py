"""Dub Claude sentences run for Japanese; Latin dubs keep words_dub splits."""
import json
from pathlib import Path

from dubstudio.pipeline.claude_sentences import script_needs_claude
from dubstudio.pipeline.steps import plan
from dubstudio import presets


def test_script_needs_claude_jp_not_latin():
    jp = {"sentences": [{"text": "ゴーカのウィルソン家の邸宅は、幅広い光に包まれていた。今夜は宴席だ。"}],
          "words": [[0, 1, "ゴー"], [1, 2, "カ"]]}
    en = {"sentences": [{"text": "The luxurious Wilson estate was brightly lit."}],
          "words": [[0, 0.2, "The"], [0.2, 0.5, "luxurious"]]}
    it = {"sentences": [{"text": "La villa Wilson era illuminata."}], "words": []}
    assert script_needs_claude(jp) is True
    assert script_needs_claude(en) is False
    assert script_needs_claude(it) is False


def test_sentences_dub_skips_latin_without_calling_claude(tmp_path, monkeypatch):
    import dubstudio.pipeline.claude_sentences as cs
    W = tmp_path / "w"; W.mkdir()
    doc = {"sentences": [{"text": "Hello there. How are you?", "start_ms": 0, "end_ms": 2000}],
           "words": [[0, 0.4, "Hello"], [0.4, 0.7, "there"], [1.0, 1.2, "How"], [1.2, 1.4, "are"], [1.4, 1.6, "you"]],
           "srt": str(W / "d.srt")}
    (W / "sentences_dub.json").write_text(json.dumps(doc))
    called = []
    monkeypatch.setattr(cs.ai, "chat", lambda *a, **k: called.append(1) or ("{}", {}))
    monkeypatch.setattr("sys.argv", ["claude_sentences.py", "--work", str(W), "--side", "dub",
                                     "--out-json", str(W / "sentences_dub.json")])
    assert cs.main() == 0
    assert called == []
    assert len(json.loads((W / "sentences_dub.json").read_text())["sentences"]) == 1


def test_wbm_plan_has_sentences_dub_before_analyze():
    ctx, st = plan({"code": "WBM", "profile": presets.preset("WBM")},
                   {"number": 1, "work_dir": "/w", "output_dir": "/o"},
                   {"src_video": "/v.mp4", "dub_audio": "/a.wav"})
    names = [s["step"] for s in st]
    assert names.index("sentences_dub") < names.index("story_beat") < names.index("analyze")
    by = {s["step"]: s for s in st}
    assert by["analyze"]["needs"] == ["story_beat"]
    assert "sentences_dub" in by["story_beat"]["needs"]
    cmd = " ".join(by["sentences_dub"]["cmd"])
    assert "--side dub" in cmd and "sentences_dub.json" in cmd
