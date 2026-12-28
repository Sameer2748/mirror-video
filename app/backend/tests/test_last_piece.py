"""A video one frame past the last full piece: the last piece had no picture and transitions failed on every retry."""
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline_tools"))
import dubstitch as D  # noqa: E402
from dubstudio.config import cfg  # noqa: E402


def _frames(f):
    return int(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames", "-show_entries",
                               "stream=nb_read_frames", "-of", "csv=p=0", str(f)], capture_output=True, text=True).stdout.strip(" ,\n"))


def test_piece_ranges_cover_every_frame_once_and_never_end_in_a_tiny_piece():
    assert D.piece_ranges(12001, 1500, 25)[-1] == (10500, 12001)          # WBT FR DE 83
    assert D.piece_ranges(12000, 1500, 25)[-1] == (10500, 12000)
    assert D.piece_ranges(12025, 1500, 25)[-1] == (12000, 12025)
    assert D.piece_ranges(10, 1500, 25) == [(0, 10)]
    for n in range(1, 200):
        r = D.piece_ranges(n, 30, 10)
        assert [f for a, b in r for f in range(a, b)] == list(range(n))
        assert len(r) == 1 or r[-1][1] - r[-1][0] >= 10


def test_transitions_finish_when_the_video_ends_one_frame_after_a_full_piece(tmp_path, monkeypatch):
    src, main, work = tmp_path / "src.mp4", tmp_path / "main.mp4", tmp_path / "W"
    work.mkdir()
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=160x160:r=10:d=8", "-pix_fmt", "yuv420p",
                    str(src)], check=True)
    # 41 frames whose times end two frames early, as after joining the opening to the cut
    subprocess.run([cfg.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=160x160:r=10:d=4.1", "-f", "lavfi", "-i",
                    "sine=d=4.1", "-vf", "setpts='if(lt(N,15),N,if(lt(N,19),15+(N-15)/2,N-2))/10/TB'", "-fps_mode", "passthrough",
                    "-pix_fmt", "yuv420p", str(main)], check=True)
    assert _frames(main) == 41
    real = D.probe_video
    monkeypatch.setattr(D, "probe_video", lambda f: real(f)[:2] + (10.0,))
    (work / "config.json").write_text(json.dumps({"src_video": str(src), "manifest": "manifest_groups.json", "out_fps": 10,
                                                  "video_out": str(main), "clean_nofx": str(main), "source_sub_zoom": None}))
    seg = {"stretch_factor": 1, "it_text": "x"}
    (work / "manifest_groups.json").write_text(json.dumps({"segments": [
        {**seg, "it_idx": 0, "it_start_ms": 0, "it_end_ms": 2000, "us_start_ms": 0, "us_end_ms": 2000},
        {**seg, "it_idx": 1, "it_start_ms": 2000, "it_end_ms": 4100, "us_start_ms": 5000, "us_end_ms": 7100}]}))
    out = tmp_path / "clean.mp4"
    argv = ["dubstitch.py", "transitions", "--work", str(work), "--out", str(out), "--chunk", "2"]
    monkeypatch.setattr(sys, "argv", argv)
    D.main()
    assert _frames(out) == 41
