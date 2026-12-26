"""DaVinci Resolve exports: the decode clock starts too early and a jump landed on another frame."""
import shutil, struct, subprocess, sys
from pathlib import Path

import pytest

W = Path(__file__).resolve().parents[1] / "dubstudio/cleanup/worker"
sys.path.insert(0, str(W))
import source_clock as SC            # noqa: E402

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg")


def video(p, *extra):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x320:r=24:d=25", "-f", "lavfi",
                    "-i", "sine=d=25", "-c:v", "libx264", "-bf", "2", "-x264-params", "b-pyramid=normal", "-g", "48", "-c:a", "aac", *extra, str(p)], check=True)
    return p


def add_lead(p, ticks):
    """What Resolve does: every offset and the edit list start are `ticks` larger."""
    with open(p, "r+b") as f:
        end = f.seek(0, 2)
        moov = next((a, b) for k, a, b in SC._boxes(f, 0, end) if k == b"moov")
        trak = next((a, b) for k, a, b in SC._boxes(f, *moov) if k == b"trak")
        t = SC._find(f, *trak, {})
        f.seek(t[b"ctts"][0]); ver, n = struct.unpack(">B3xI", f.read(8))
        v = list(struct.unpack(f">{'II' * n}", f.read(8 * n))); v[1::2] = [o + ticks for o in v[1::2]]
        f.seek(t[b"ctts"][0] + 8); f.write(struct.pack(f">{'II' * n}", *v))
        at = t[b"elst"][0] + 12
        f.seek(at); s = struct.unpack(">i", f.read(4))[0]
        f.seek(at); f.write(struct.pack(">i", s + ticks))
    return p


def facts(p):
    q = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "packet=stream_index,pts_time,size", "-of", "csv=p=0", str(p)],
                       capture_output=True, text=True, check=True).stdout
    return sorted(q.split())


@pytest.mark.parametrize("extra", [(), ("-movflags", "+faststart")])
def test_the_extra_lead_goes_and_nothing_else_changes(tmp_path, extra):
    p = video(tmp_path / "a.mp4", *extra)
    good = p.read_bytes()
    before = facts(p)
    add_lead(p, 1536)
    assert p.read_bytes() != good and facts(p) == before
    assert SC.fix_clock(p) >= 1536                              # x264's own spare frame goes with it
    assert facts(p) == before and len(p.read_bytes()) == len(good)   # same picture times, same data
    assert SC.fix_clock(p) == 0


def test_a_normal_file_is_not_touched(tmp_path):
    for i, extra in enumerate([(), ("-bf", "0")]):
        p = video(tmp_path / f"{i}.mp4", *extra); b = p.read_bytes()
        assert SC.fix_clock(p) == 0 and p.read_bytes() == b
    q = tmp_path / "x.mp4"; q.write_bytes(b"not a video at all")
    assert SC.fix_clock(q) == 0


def test_a_wrong_jump_stops_the_job_with_a_reason(tmp_path, monkeypatch):
    import subtitle_mask as M
    p = video(tmp_path / "a.mp4")
    assert M.jumps_exact(str(p))
    add_lead(p, 1536)
    if not M.jumps_exact(str(p)):                               # depends on the OpenCV version
        with pytest.raises(SystemExit, match="frame clock"):
            M.build(str(p), str(tmp_path / "o"), workers=1)
    SC.fix_clock(p)
    assert M.jumps_exact(str(p))


def test_the_pod_gets_the_file():
    from dubstudio.cleanup import podjob
    assert "source_clock.py" in podjob.FILES and all((podjob.WORKER / f).is_file() for f in podjob.FILES)
