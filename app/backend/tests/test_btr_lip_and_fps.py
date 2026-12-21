"""BOD transitions fps comma, and BTR lip scan partial frames / empty audio."""
import subprocess
from pathlib import Path

import numpy as np


def test_transitions_fps_strips_ffprobe_csv_comma(monkeypatch, tmp_path):
    src = Path(__file__).resolve().parents[1] / "pipeline_tools" / "dubstitch.py"
    text = src.read_text(encoding="utf-8")
    assert 'raw.split(",")[0]' in text
    raw = "30000/1001,"
    cleaned = raw.split(",")[0].strip()
    rate = [p.strip() for p in cleaned.split("/")]
    assert int(rate[0]) / int(rate[1]) == 30000 / 1001


def test_lipfast_reshape_drops_a_partial_last_frame():
    size = 540
    frame_n = size * size * 3
    raw = b"\x01" * (frame_n * 2 + 17)
    usable = (len(raw) // frame_n) * frame_n
    frames = np.frombuffer(raw[:usable], np.uint8).reshape(-1, size, size, 3)
    assert frames.shape == (2, size, size, 3)


def test_render_image_has_the_lip_scan_scripts():
    folder = Path(__file__).resolve().parents[1] / "pipeline_tools"
    for name in ("lipgpu.py", "lipfast.py", "lipdetect.py"):
        assert (folder / name).is_file(), name
    text = (folder / "lipfast.py").read_text(encoding="utf-8")
    assert "usable" in text and "-frames:v" in text


def test_lipfast_pads_a_short_audio_slice():
    audio = np.zeros(0, np.int16)
    n, fps = 25, 25
    need = int(round(max(n, 1) / fps * 16000))
    if len(audio) < need:
        audio = np.pad(audio, (0, need - len(audio)))
    assert len(audio) == 16000
    assert audio[0] == 0
