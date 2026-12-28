"""Whisper can drop a whole 30 s block that opens with music (WBTITALYUS: the first 30 s of 9 episodes)."""
import json
import sys
import types
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline_tools"))
import dubstitch as D


def _w(t, text, p=0.9, d=0.3):
    return types.SimpleNamespace(start=t, end=t + d, word=text, probability=p)


def _fake(monkeypatch, first, again):
    calls = []

    class Model:
        def __init__(self, *a, **k): pass

        def transcribe(self, x, **k):
            calls.append(bool(k.get("vad_filter")))
            ws = again if k.get("vad_filter") else first
            return [types.SimpleNamespace(words=ws)], None

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=Model))
    monkeypatch.setattr(D, "_pcm16k", lambda m, a, d: np.full(int(d * 16000), 900, np.float32))
    monkeypatch.setattr(D, "trim_words_to_voice", lambda ws, x, t0: ws)
    return calls


def test_a_dropped_block_is_heard_again(tmp_path, monkeypatch):
    late = [_w(30 + i, f"late{i}") for i in range(30)]
    early = [_w(1 + i, f"early{i}") for i in range(28)]
    calls = _fake(monkeypatch, late, early)
    words, todo = D.transcribe_words("m.mp4", str(tmp_path / "asr"), "en", "x", 0.0, 60.0)
    assert todo == 0 and [w[2] for w in words][:2] == ["early0", "early1"] and len(words) == 58
    n = len(calls)
    again, _ = D.transcribe_words("m.mp4", str(tmp_path / "asr"), "en", "x", 0.0, 60.0)
    assert again == words and len(calls) == n              # kept on disk: the next step does not listen again


def test_music_only_stays_empty(tmp_path, monkeypatch):
    late = [_w(30 + i, f"late{i}") for i in range(30)]
    _fake(monkeypatch, late, [_w(3, "you", 0.2)])
    words, _ = D.transcribe_words("m.mp4", str(tmp_path / "asr"), "en", "x", 0.0, 60.0)
    assert [w[2] for w in words] == [f"late{i}" for i in range(30)]


def test_no_long_silence_means_no_second_listen(tmp_path, monkeypatch):
    calls = _fake(monkeypatch, [_w(i, f"w{i}") for i in range(60)], [])
    D.transcribe_words("m.mp4", str(tmp_path / "asr"), "en", "x", 0.0, 60.0)
    assert calls == [False]


def test_a_guess_squeezed_at_the_edge_is_replaced(tmp_path, monkeypatch):
    first = [_w(6.4, "What", 0.2, 0.05), _w(6.5, "mushrooms?", 0.2, 0.05)] + [_w(30 + i, f"late{i}") for i in range(30)]
    _fake(monkeypatch, first, [_w(0.5 + i, f"real{i}") for i in range(20)])
    words, _ = D.transcribe_words("m.mp4", str(tmp_path / "asr"), "en", "x", 0.0, 60.0)
    text = [w[2] for w in words]
    assert "What" not in text and "mushrooms?" not in text and text[0] == "real0"
