"""The visit record: one live CPU visit per episode, closed exactly once, by the right RunPod job."""
from dubstudio import visit_log as vl
from dubstudio.db import DB


def _db(tmp_path):
    d = DB(tmp_path / "v.db")
    show = d.insert("shows", name="S", code="S", folder=str(tmp_path), profile={})
    ep = d.insert("episodes", show_id=show, number=1, status="processing", work_dir=str(tmp_path), output_dir=str(tmp_path))
    return d, ep


def test_status_lines_map_to_states():
    assert vl.state_from_status("STEP lip_gpu") == ("running", "lip_gpu")
    assert vl.state_from_status("STEP wait_facemap") == ("waiting_gpu", "wait_facemap")
    assert vl.state_from_status("STEP wait_review\n") == ("waiting_person", "wait_review")
    assert vl.state_from_status("FAIL check") == ("failed", "check")
    assert vl.state_from_status("") is None


def test_one_live_visit_per_episode_and_its_lifecycle(tmp_path):
    d, ep = _db(tmp_path)
    vl.open_visit(d, ep, 1, 10, ["sheet", "check"])
    assert vl.live(d, ep)["state"] == "packing" and vl.chip(vl.live(d, ep)) == "waiting"
    vl.posted(d, ep, "rp-1")
    vl.note_status(d, ep, "STEP sheet")
    assert vl.live(d, ep)["step"] == "sheet" and vl.chip(vl.live(d, ep)) == "processing"
    vl.note_status(d, ep, "STEP wait_review")
    assert vl.chip(vl.live(d, ep)) == "review"
    vl.open_visit(d, ep, 1, 11, ["render"])
    rows = d.q("SELECT state FROM cpu_visits WHERE episode_id=? ORDER BY id", (ep,))
    assert [r["state"] for r in rows] == ["cancelled", "packing"]
    assert vl.holding_cpu(d) == {ep}


def test_an_old_runpod_job_cannot_close_the_newer_visit(tmp_path):
    d, ep = _db(tmp_path)
    vl.open_visit(d, ep, 1, 10, [])
    vl.posted(d, ep, "new-job")
    assert vl.close(d, ep, "cancelled", runpod_ids=["old-job"]) is None
    assert vl.live(d, ep)["runpod_id"] == "new-job"
    assert vl.close(d, ep, "failed", error="FAIL check", step="check", runpod_ids=["new-job"])
    assert vl.live(d, ep) is None
    row = d.one("SELECT * FROM cpu_visits WHERE episode_id=?", (ep,))
    assert row["state"] == "failed" and row["step"] == "check" and row["error"] == "FAIL check"
    assert vl.holding_cpu(d) == set()
