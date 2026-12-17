"""Picture-only source video must not look like a successful mksrt (KOTU Black / BTR DE 18)."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline_tools"))
import mksrt
import dubstitch
from dubstudio import scan


def test_src_video_without_audio_is_a_problem(monkeypatch, tmp_path):
    p = tmp_path / "Ep_18_TK02.mp4"
    p.write_bytes(b"not-a-real-mp4")
    monkeypatch.setattr(scan, "fingerprint", lambda path, **k: ("abc", 1, 0.0))
    monkeypatch.setattr(scan, "probe", lambda path: {
        "duration": 605.44, "video": {"width": 1080, "height": 1080, "fps": 25}, "audio": None,
    })
    _info, probs = scan.check_asset("src_video", str(p))
    assert any("no audio" in x.lower() for x in probs)
    assert "Re-upload" in probs[0]


def test_src_video_with_audio_is_ok(monkeypatch, tmp_path):
    p = tmp_path / "EP_17_TK02.mp4"
    p.write_bytes(b"not-a-real-mp4")
    monkeypatch.setattr(scan, "fingerprint", lambda path, **k: ("abc", 1, 0.0))
    monkeypatch.setattr(scan, "probe", lambda path: {
        "duration": 369.88, "video": {"width": 1080, "height": 1080, "fps": 25},
        "audio": {"sample_rate": "48000", "channels": 2},
    })
    _info, probs = scan.check_asset("src_video", str(p))
    assert not any("no audio" in x for x in probs)


def test_mksrt_refuses_zero_words_when_there_is_no_audio(monkeypatch):
    monkeypatch.setattr(mksrt, "media_has_audio", lambda p: False)
    with pytest.raises(SystemExit) as ex:
        mksrt.refuse_empty_transcript([], "Ep_18_TK02.mp4")
    assert "no audio stream" in str(ex.value)
    mksrt.refuse_empty_transcript([(0.0, 0.4, "hello")], "Ep_18_TK02.mp4")


def test_words_refuses_empty_source_srt(tmp_path):
    srt = tmp_path / "EN_sentences.srt"
    srt.write_text("", encoding="utf-8")
    media = tmp_path / "Ep_18_TK02.mp4"
    media.write_bytes(b"x")
    args = SimpleNamespace(work=str(tmp_path), srt=str(srt), media=str(media), side="src",
                           lang="en", models=str(tmp_path), first=None, until=None,
                           max_seconds=1e9, model="small")
    with pytest.raises(SystemExit) as ex:
        dubstitch.cmd_words(args)
    assert "0 sentences" in str(ex.value)
