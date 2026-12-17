"""Source SRT vs video: apply a clear constant offset (KOTU DE 154) instead of failing."""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline_tools"))
import dubstitch


def test_kotu154_same_edit_late_srt_is_auto_offset():
    # live fail: SUBS.mp4, lag +2.46s, last cue 500.6s, media 500.9s
    assert dubstitch.should_auto_src_offset(2.46, 0.82, 0.31, 500.6, 500.9) is True


def test_no_auto_when_peak_is_weak():
    assert dubstitch.should_auto_src_offset(2.46, 0.40, 0.35, 500.6, 500.9) is False


def test_no_auto_when_srt_is_a_longer_cut():
    assert dubstitch.should_auto_src_offset(2.46, 0.82, 0.31, 520.0, 500.9) is False


def test_no_auto_when_lag_is_tiny_or_huge():
    assert dubstitch.should_auto_src_offset(0.4, 0.82, 0.31, 500.6, 500.9) is False
    assert dubstitch.should_auto_src_offset(12.0, 0.82, 0.31, 500.6, 500.9) is False


def test_check_timing_applies_src_lag(tmp_path, monkeypatch):
    src_srt = tmp_path / "src.srt"
    dub_srt = tmp_path / "dub.srt"
    src_srt.write_text("1\n00:00:02,460 --> 00:00:04,000\nHello.\n", encoding="utf-8")
    dub_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nCiao.\n", encoding="utf-8")
    video, audio = tmp_path / "SUBS.mp4", tmp_path / "dub.mp3"
    video.write_bytes(b"v"); audio.write_bytes(b"a")
    env = [0.0] * 500  # 5.00s at 100 Hz
    lags = iter([
        (0.04, 0.80, 0.20),   # dub
        (2.46, 0.82, 0.31),   # src, before shift (KOTU 154)
        (0.05, 0.80, 0.20),   # src, after auto offset
    ])

    monkeypatch.setattr(dubstitch, "audio_envelope", lambda media: (env, None))
    monkeypatch.setattr(dubstitch, "subtitle_lag_s", lambda cues, e: next(lags))

    cfg = {"dub_srt": str(dub_srt), "dub_audio": str(audio), "src_srt": str(src_srt), "src_video": str(video)}
    notes = []
    off = dubstitch.check_timing(cfg, SimpleNamespace(src_srt_audio=None, src_offset=None), notes.append)
    assert abs(off / 1000 - 2.46) < 0.02
    assert abs(cfg["src_offset_ms"] / 1000 - 2.46) < 0.02
    assert "auto from speech" in cfg["src_offset_how"]


def test_aligned_srt_with_extra_tail_is_clipped_not_failed(tmp_path, monkeypatch):
    """BTR FR 121: lag -0.02s, last cue 868s, mp4 330s. Same edit, SRT for a longer file."""
    src_srt = tmp_path / "src.srt"
    dub_srt = tmp_path / "dub.srt"
    src_srt.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nHi.\n\n"
        "2\n00:14:28,000 --> 00:14:28,300\nTail.\n",
        encoding="utf-8")
    dub_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nSalut.\n", encoding="utf-8")
    video, audio = tmp_path / "121.mp4", tmp_path / "dub.mp3"
    video.write_bytes(b"v"); audio.write_bytes(b"a")
    env = [0.0] * 33010  # 330.1s at 100 Hz
    lags = iter([
        (0.01, 0.80, 0.20),   # dub, within media
        (-0.02, 0.40, 0.30),  # src, aligned, SRT longer than video
    ])
    monkeypatch.setattr(dubstitch, "audio_envelope", lambda media: (env, None))
    monkeypatch.setattr(dubstitch, "subtitle_lag_s", lambda cues, e: next(lags))
    cfg = {"dub_srt": str(dub_srt), "dub_audio": str(audio), "src_srt": str(src_srt), "src_video": str(video)}
    notes = []
    dubstitch.check_timing(cfg, SimpleNamespace(src_srt_audio=None, src_offset=None, work=str(tmp_path)), notes.append)
    assert cfg["src_srt"].endswith("src_timed_to_media.srt")
    clipped = dubstitch.parse_srt(cfg["src_srt"])
    assert len(clipped) == 1
    assert clipped[0].text == "Hi."
    assert any("continued past" in n for n in notes)


def test_srt_tail_helper():
    assert dubstitch.srt_tail_is_past_this_cut(-0.02, 868.3, 330.1) is True
    assert dubstitch.srt_tail_is_past_this_cut(2.46, 520.0, 500.9) is False
    assert dubstitch.clip_cues_to_media(
        [dubstitch.Cue(0, 0, 1000, "a"), dubstitch.Cue(1, 400000, 401000, "b")], 330.1
    )[0].text == "a"
