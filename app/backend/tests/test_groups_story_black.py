"""Grouping used to crash when a story-black hole sat between two pictures (GODSEED 193a/197)."""
import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve()
SRC = HERE.parents[1] / "pipeline_tools" / "dubstitch.py"


def load_stitch():
    spec = importlib.util.spec_from_file_location("dubstitch_groups_black", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pic(idx, t0, t1, u0, u1):
    return dict(kind="clip", it_idx=idx, it_start_ms=t0, it_end_ms=t1,
                us_start_ms=u0, us_end_ms=u1, it_text="", us_text="", stretch_factor=1.0)


def test_lip_slot_does_not_eat_story_black_hole():
    st = load_stitch()
    blacks = [st.story_black_seg(1000, 5000)]
    assert st._clamp_end_off_blacks(1000, 5000, blacks) == 1000
    assert st._clamp_start_off_blacks(5000, 1000, blacks) == 5000


def test_stitch_puts_black_back_when_picture_stole_unmatched_time(tmp_path):
    st = load_stitch()
    work = tmp_path / "w"
    work.mkdir()
    (work / "story_beat.json").write_text(
        '{"ok": false, "proceed": true, "start": "same", "end": "none",'
        ' "overlap_dub_start_ms": 0, "overlap_dub_end_ms": 1000}',
        encoding="utf-8",
    )
    a = _pic(0, 0, 5000, 0, 800)   # grouping expanded this across the missing half
    b = _pic(1, 5000, 8000, 800, 2000)
    blacks = [st.story_black_seg(1000, 5000)]
    out = st.stitch_groups_timeline(str(work), [a, b], blacks, 8000)
    for x, y in zip(out, out[1:]):
        assert abs(x["it_end_ms"] - y["it_start_ms"]) < 1
    assert abs(out[0]["it_start_ms"]) < 1 and abs(out[-1]["it_end_ms"] - 8000) < 1
    blacks_out = [s for s in out if s.get("black")]
    assert blacks_out
    assert any(s.get("black") and s["it_start_ms"] <= 1000 and s["it_end_ms"] >= 5000 - 1 for s in out)
    pics = [s for s in out if not s.get("black")]
    assert all(not (s["it_start_ms"] < 5000 and s["it_end_ms"] > 1000 and s["it_start_ms"] < 1000 < s["it_end_ms"] and s["it_end_ms"] > 4000)
               for s in pics)
    assert a["it_end_ms"] <= 1000 + 1


def test_stitch_all_black_when_no_pictures():
    st = load_stitch()
    out = st.stitch_groups_timeline("/tmp", [], [st.story_black_seg(0, 3000)], 3000)
    assert len(out) == 1 and out[0].get("black")
    assert out[0]["it_start_ms"] == 0 and out[0]["it_end_ms"] == 3000
