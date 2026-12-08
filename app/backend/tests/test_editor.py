"""The editor's timeline: built from manifest_groups.json, flags, checks, versions, render and render again."""
import json
from pathlib import Path
from conftest import wait_for
from test_m1 import make_show
from dubstudio import timeline as tlm


def write_manifest(w, segs, total):
    w.mkdir(parents=True, exist_ok=True)
    (w / "manifest_groups.json").write_text(json.dumps(dict(total_ms=total, segments=[
        dict(kind="clip", it_idx=k, it_start_ms=a, it_end_ms=b, us_start_ms=c, us_end_ms=d, it_text=f"riga {k}",
             us_text=f"line {k}", stretch_factor=1.0, note="") for k, (a, b, c, d) in enumerate(segs)], groups=[])))


def test_editor_opens_from_cut_manifest_when_groups_file_was_cleaned(tmp_path):
    """WBT 75–82: cleanup dropped manifest_groups.json; R2 still has the cut visit's manifest.json."""
    w = tmp_path / "w"
    segs = [(0, 1000, 0, 1000), (1000, 2000, 5000, 6000)]
    w.mkdir()
    (w / "manifest.json").write_text(json.dumps(dict(total_ms=2000, segments=[
        dict(kind="clip", it_idx=k, it_start_ms=a, it_end_ms=b, us_start_ms=c, us_end_ms=d, it_text=f"r{k}",
             us_text=f"l{k}", stretch_factor=1.0, note="") for k, (a, b, c, d) in enumerate(segs)])))
    tl = tlm.build_v1(w)
    assert tl is not None and tl["total_ms"] == 2000 and len(tl["clips"]) == 2


def test_editor_merges_one_grouping_take_and_keeps_scene_edit_cuts(tmp_path):
    """Lip-group slices of the same source span are one timeline clip; B-roll is still a cut."""
    w = tmp_path / "w"; w.mkdir()
    segs = [
        dict(kind="clip", it_idx=18, it_start_ms=109240, it_end_ms=110675, us_start_ms=93630, us_end_ms=94714,
             it_text="Na gut.", us_text="alright", stretch_factor=1.324,
             note="lip group: first source start to last source end, unused middle kept"),
        dict(kind="clip", it_idx=19, it_start_ms=110675, it_end_ms=116040, us_start_ms=94714, us_end_ms=98767,
             it_text="Horton looked surprised", us_text="Horton looked surprised", stretch_factor=1.324,
             note="lip group: first source start to last source end, unused middle kept"),
        dict(kind="clip", it_idx=25, it_start_ms=116040, it_end_ms=120000, us_start_ms=119400, us_end_ms=122000,
             it_text="boss", us_text="boss", stretch_factor=1.0, note="slowfix case 1: B-roll shot 8", broll=True),
    ]
    (w / "manifest_groups.json").write_text(json.dumps(dict(total_ms=120000, segments=segs, groups=[])))
    tl = tlm.build_v1(w)
    assert len(tl["clips"]) == 2
    a, b = tl["clips"]
    assert a["t0"] == 109240 and a["t1"] == 116040 and a["s0"] == 93630 and a["s1"] == 98767
    assert a["rows"] == [18, 19] and "Na gut" in a["dub_text"] and "Horton" in a["dub_text"]
    assert b.get("broll") is True and b["row"] == 25


def test_flags_and_checks(tmp_path):
    w = tmp_path / "w"
    # 0: real speed; 1: x0.2 (very slow); 2: x1.8 (fast); 3: a flash; 4: shows clip 0's footage again
    write_manifest(w, [(0, 2000, 10000, 12000), (2000, 5000, 20000, 20600), (5000, 6000, 30000, 31800),
                       (6000, 6300, 40000, 40300), (6300, 8000, 10200, 11900)], 8000)
    tl = tlm.build_v1(w)
    assert [c["id"] for c in tl["clips"]] == ["c0", "c1", "c2", "c3", "c4"] and tlm.validate(tl) == []
    fl = tlm.flags(tl, tlm.context(w), {})
    kinds = {cid: sorted((f["kind"], f["sev"]) for f in v) for cid, v in fl.items()}
    assert ("slow", "red") in kinds["c1"] and ("fast", "yellow") in kinds["c2"] and ("short", "yellow") in kinds["c3"]
    assert ("repeat", "red") in kinds["c0"] and ("repeat", "red") in kinds["c4"]
    assert tlm.open_counts(fl) == {"red": 3, "yellow": 2}
    tl["approved"] = ["c1"]
    assert tlm.open_counts(tlm.flags(tl, tlm.context(w), {})) == {"red": 2, "yellow": 2}
    # holes, overlaps and footage outside the video are refused
    bad = json.loads(json.dumps(tl)); bad["clips"][1]["t1"] = 1900
    assert any("overlap" in p or "gap" in p for p in tlm.validate(bad))
    bad = json.loads(json.dumps(tl)); bad["clips"][2]["s1"] = 99_000
    assert any("outside" in p for p in tlm.validate(bad, src_duration_ms=50_000))
    hair = json.loads(json.dumps(tl)); hair["clips"][2]["s1"] = 50_020   # 20 ms past the end: one frame, not a miss
    assert not any("outside" in p for p in tlm.validate(hair, src_duration_ms=50_000))


def test_one_frame_hole_is_absorbed_not_a_render_block():
    """EP71 first-draft: 34.3 ms between takes is one 25 fps frame of float leftover, not a black gap."""
    tl = dict(total_ms=8000, clips=[
        dict(id="c0", row=0, t0=0, t1=4000, s0=0, s1=4000, dub_text="", src_text=""),
        dict(id="c1", row=1, t0=4034.3, t1=8000, s0=5000, s1=8965.7, dub_text="", src_text="")], v2=[])
    assert tlm.validate(tl) == []
    assert tlm.gaps(tl) == []


def test_fit_episode_trims_a_clip_past_the_dub():
    tl = dict(total_ms=8000, clips=[
        dict(id="c0", row=0, t0=0, t1=6000, s0=0, s1=6000, dub_text="", src_text=""),
        dict(id="c1", row=-1, t0=6000, t1=8003, s0=1000, s1=3003, dub_text="", src_text="")], v2=[])
    tlm.fit_episode(tl)
    c = tl["clips"][1]
    assert c["t1"] == 8000 and abs(c["s1"] - 3000) < 1e-6
    assert tlm.validate(tl) == []


def test_write_manifest_keeps_the_pipeline_copy(tmp_path):
    w = tmp_path / "w"; write_manifest(w, [(0, 1000, 0, 1000), (1000, 2000, 5000, 6000)], 2000)
    tl = tlm.build_v1(w); base = tl["base"]
    tl["clips"][1]["s0"], tl["clips"][1]["s1"] = 7000, 7500
    m = tlm.write_manifest(w, tl, 3)
    assert m["dub_studio"]["version"] == 3 and m["segments"][1]["us_start_ms"] == 7000
    assert m["segments"][1]["stretch_factor"] == 2.0                    # slot 1000 / footage 500
    assert (w / tlm.PIPELINE_COPY).exists()
    assert tlm.build_v1(w)["base"] == base                              # v1 still comes from the pipeline's list
    tlm.write_manifest(w, tl, 4)                                        # a second write keeps the first copy
    assert json.loads((w / tlm.PIPELINE_COPY).read_text()).get("dub_studio") is None


def test_autosave_draft_is_kept_when_the_disk_file_is_gone(env):
    """KOTU EP10: autosave used to live only as timeline_draft.json on the website box."""
    from dubstudio import main as M
    c = env["client"]; s = make_show(c, env["show"])
    e = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 10}).json(); eid = e["id"]
    w = Path(e["work_dir"])
    write_manifest(w, [(0, 1000, 0, 1000), (1000, 2000, 5000, 6000)], 2000)
    tl = tlm.build_v1(w)
    tl["clips"][1]["s0"], tl["clips"][1]["s1"] = 7000, 7500
    M._put_timeline_draft(eid, tl, w)
    (w / "timeline_draft.json").unlink(missing_ok=True)
    again = M._get_timeline_draft(eid, w)
    assert not (w / "timeline_draft.json").exists()
    assert again["clips"][1]["s0"] == 7000 and again["clips"][1]["s1"] == 7500


def test_editor_subs_use_it_files_when_show_label_is_de(env):
    """KOTU EP16: show is DE,US; Whisper files were named IT. The S1/S2 tracks must still load."""
    c = env["client"]; s = make_show(c, env["show"])
    s = c.patch(f"/api/shows/{s['id']}", json={"profile": {"dub_lang": "de", "src_lang": "en", "labels": "DE,US"}}).json()
    assert s["profile"]["dub_label"] == "DE"
    e = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 17}).json(); eid = e["id"]
    w = Path(e["work_dir"]); out = Path(e["output_dir"]); out.mkdir(parents=True, exist_ok=True)
    write_manifest(w, [(0, 1000, 0, 1000), (1000, 2000, 5000, 6000)], 2000)
    cue = "1\n00:00:00,000 --> 00:00:01,000\nHallo Welt\n"
    (w / "SHOW_EP17_IT.srt").write_text(cue, encoding="utf-8")
    (out / "SHOW_EP17_IT_english_google.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nHello world\n", encoding="utf-8")
    d = c.get(f"/api/episodes/{eid}/timeline").json()
    assert [x["text"] for x in d["subs"]["dub"]] == ["Hallo Welt"]
    assert [x["text"] for x in d["subs"]["en"]] == ["Hello world"]
    names = {f["kind"]: f["name"] for f in c.get(f"/api/episodes/{eid}/bin").json()["files"]}
    assert names.get("dub_srt") == "SHOW_EP17_IT.srt"
    assert names.get("en_srt") == "SHOW_EP17_IT_english_google.srt"


def test_review_gate_render_and_render_again(env):
    c = env["client"]; s = make_show(c, env["show"])
    e = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 17}).json(); eid = e["id"]
    c.post(f"/api/episodes/{eid}/process")
    wait_for(lambda: any(j["step"] == "decisions" and j["status"] in ("needs_input", "done")
                        for j in c.get(f"/api/episodes/{eid}").json()["jobs"]))
    if any(j["step"] == "decisions" and j["status"] == "needs_input"
           for j in c.get(f"/api/episodes/{eid}").json()["jobs"]):
        c.post(f"/api/episodes/{eid}/decisions/auto")
    ep = wait_for(lambda: (lambda x: x if x["status"] == "review" else None)(c.get(f"/api/episodes/{eid}").json()))
    assert next(j for j in ep["jobs"] if j["step"] == "render")["status"] == "waiting"
    d = c.get(f"/api/episodes/{eid}/timeline").json()
    tl = d["timeline"]
    assert len(tl["clips"]) == 3 and d["subs"]["en"][0]["text"] == "Hi" and d["state"]["review"] == "needs_input"
    # an edit: clip 1 shows other footage; autosave draft, then a version
    tl["clips"][1]["s0"], tl["clips"][1]["s1"] = 950, 1750
    assert c.put(f"/api/episodes/{eid}/timeline", json={**tl, "draft": True}).json()["draft"] is True
    assert c.get(f"/api/episodes/{eid}/timeline").json()["timeline"]["draft"] is True
    # Postgres (or SQLite) holds the draft: dropping the website-disk file must not lose the edit
    (Path(ep["work_dir"]) / "timeline_draft.json").unlink(missing_ok=True)
    again = c.get(f"/api/episodes/{eid}/timeline").json()["timeline"]
    assert again.get("draft") is True and again["clips"][1]["s0"] == 950
    assert c.put(f"/api/episodes/{eid}/timeline", json=tl).json()["version"] == 1
    # a hole is refused
    bad = json.loads(json.dumps(tl)); bad["clips"][2]["t0"] = 2100
    assert c.post(f"/api/episodes/{eid}/timeline/render", json=bad).status_code == 400
    # render: the gate opens, the editor's list is what render reads
    r = c.post(f"/api/episodes/{eid}/timeline/render", json=tl).json()
    assert r["version"] == 2 and r["steps"] == ["review"] and r["render"]
    ep = wait_for(lambda: (lambda x: x if x["status"] == "done" else None)(c.get(f"/api/episodes/{eid}").json()))
    w = Path(ep["work_dir"])
    m = json.loads((w / "manifest_groups.json").read_text())
    assert m["dub_studio"]["version"] == 2 and m["segments"][1]["us_start_ms"] == 950
    render = next(j for j in ep["jobs"] if j["step"] == "render")
    assert any('"version": 2' in ln for ln in c.get(f"/api/jobs/{render['id']}/log").json()["lines"])
    # edit again after the render: only render and what follows run again
    tl2 = c.get(f"/api/episodes/{eid}/timeline").json()["timeline"]
    assert tl2["version"] == 2
    tl2["clips"][0]["s1"] = 800
    r = c.post(f"/api/episodes/{eid}/timeline/render", json=tl2).json()
    assert r["version"] == 3 and r["steps"][:2] == ["review", "render"] and "check" in r["steps"] and "analyze" not in r["steps"]
    ep = wait_for(lambda: (lambda x: x if x["status"] == "done" else None)(c.get(f"/api/episodes/{eid}").json()))
    assert json.loads((w / "manifest_groups.json").read_text())["dub_studio"]["version"] == 3
    assert [v["version"] for v in c.get(f"/api/episodes/{eid}/timeline").json()["versions"]] == [3, 2, 1]
    assert c.get(f"/api/episodes/{eid}/timeline?pipeline=1").json()["timeline"]["clips"][1]["s0"] == 900


def test_inspector_zoom_and_pan_reach_the_render_list(tmp_path):
    """A selected clip's Motion (zoom + X/Y) is what render reads, including pan 0."""
    w = tmp_path / "w"
    write_manifest(w, [(0, 1000, 0, 1000), (1000, 2000, 5000, 6000)], 2000)
    tl = tlm.build_v1(w)
    tl["clips"][1]["zoom"] = 1.5
    tl["clips"][1]["pan_x"] = -0.8
    tl["clips"][1]["pan_y"] = 0.0
    m = tlm.to_manifest(tl, w, 1)
    s = m["segments"][1]
    assert s["zoom"] == 1.5 and s["pan_x"] == -0.8 and s["pan_y"] == 0.0
    assert "zoom" not in m["segments"][0] and "pan_x" not in m["segments"][0]
    (w / "manifest_groups.json").write_text(json.dumps(dict(total_ms=2000, segments=m["segments"], groups=[])))
    back = tlm.build_v1(w)["clips"][1]
    assert back["zoom"] == 1.5 and back["pan_x"] == -0.8 and back["pan_y"] == 0.0


def test_unedited_v1_writes_the_pipeline_times_exactly(tmp_path):
    w = tmp_path / "w"; w.mkdir()
    segs = [dict(kind="clip", it_idx=0, it_start_ms=0.0, it_end_ms=1234.567, us_start_ms=5000.123, us_end_ms=6260.617,
                 it_text="a", us_text="b", stretch_factor=1.0, note=""),
            dict(kind="clip", it_idx=1, it_start_ms=1234.567, it_end_ms=2000.0, us_start_ms=7000.0, us_end_ms=7765.433,
                 it_text="c", us_text="d", stretch_factor=1.0, note="")]
    (w / "manifest_groups.json").write_text(json.dumps(dict(total_ms=2000.0, segments=segs, groups=[])))
    out = tlm.to_manifest(tlm.build_v1(w), w, 1)
    key = lambda s: (s["it_start_ms"], s["it_end_ms"], f"{s['us_start_ms']:.3f}|{s['us_end_ms']:.3f}")
    assert [key(s) for s in out["segments"]] == [key(s) for s in segs]


def test_software_trims_are_marked_for_the_editor(tmp_path):
    """Owner, 2026-10-26: a clip the software trimmed (fast-clip rule, over x1.25) is marked "trimmed" (yellow) so the
    editor checks it; approving it = checked; a clip the editor changed is no longer marked."""
    w = tmp_path / "w"
    write_manifest(w, [(0, 2000, 10000, 12000), (2000, 4000, 20000, 22400), (4000, 6000, 30000, 32000)], 6000)
    (w / "fastfix.json").write_text(json.dumps(dict(threshold=1.25, target=1.2, clips=[
        dict(row=1, kind="lip group piece", speed_before=1.6, speed_after=1.2, cut_s=0.8, by="Claude")],
        group_trims=[dict(rows=[2], it0=4000, it1=6000, us0=30000, us1=33100, speed_before=1.55, speed_after=1.0, cut_s=1.1,
                          trims=[dict(row=2, ms=1100, cls="narration", fast=True, text="line 2")])])))
    tl = tlm.build_v1(w)
    fl = tlm.flags(tl, tlm.context(w), {})
    tr = {cid: [f for f in v if f["kind"] == "trimmed"] for cid, v in fl.items()}
    assert not tr["c0"] and tr["c1"][0]["sev"] == "yellow" and tr["c2"][0]["sev"] == "yellow"
    assert "Claude chose the cut" in tr["c1"][0]["msg"] and "1.10 s cut from this line" in tr["c2"][0]["msg"]
    tl["approved"] = ["c1"]
    assert [f for f in tlm.flags(tl, tlm.context(w), {})["c1"] if f["kind"] == "trimmed"][0]["approved"]
    tl["clips"][2]["s0"] += 200                                  # the editor changed it: his cut now
    assert not [f for f in tlm.flags(tl, tlm.context(w), {})["c2"] if f["kind"] == "trimmed"]


def test_a_broll_repeat_is_a_note_not_a_blocker(tmp_path):
    """The scene edit shows a B-roll shot again on purpose (zoomed, at most 3 times). That must not be a red flag:
    red flags stop the render, and the editor would have to approve 50 of them on every episode."""
    from dubstudio import timeline as tlm
    W = tmp_path / "w"; W.mkdir()
    (W / "manifest_groups.json").write_text(json.dumps({"total_ms": 20000, "segments": []}))
    clip = lambda i, t0, s0, **kw: dict(id=f"c{i}", row=i, t0=t0, t1=t0 + 4000, s0=s0, s1=s0 + 4000, **kw)
    ctx = tlm.context(str(W))
    plain = {"clips": [clip(0, 0, 1000), clip(1, 4000, 1000)], "v2": [], "tracks": {}, "approved": [],
             "total_ms": 20000, "holes": []}
    red = tlm.open_counts(tlm.flags(plain, ctx, None, []))
    assert red["red"] >= 1                                   # two normal clips on the same footage: fix it

    scene = {**plain, "clips": [clip(0, 0, 1000), clip(1, 4000, 1000, broll=True, zoom=1.08)]}
    after = tlm.flags(scene, ctx, None, [])
    assert tlm.open_counts(after)["red"] == 0                 # the same thing, planned by the scene edit: a note
    msgs = [f["msg"] for fs in after.values() for f in fs if f["kind"] == "repeat"]
    assert msgs and all(f["sev"] == "yellow" for fs in after.values() for f in fs if f["kind"] == "repeat")
    assert "B-roll" in msgs[0]
    fill = {**plain, "clips": [clip(0, 0, 1000), clip(1, 4000, 1000, note="matching clip (scene edit left a hole)")]}
    fill_fl = tlm.flags(fill, ctx, None, [])
    assert tlm.open_counts(fill_fl)["red"] == 0
    assert all(f["sev"] == "yellow" for fs in fill_fl.values() for f in fs if f["kind"] == "repeat")


def test_restore_previous_run_drops_a_from_scratch_process_again(env):
    """After a failed render, Process again must not be the only way back — restore retries the old render."""
    import dubstudio.main as main
    c = env["client"]; s = make_show(c, env["show"])
    e = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 17}).json(); eid = e["id"]
    db = main.state["db"]
    db.update("episodes", eid, status="processing")
    db.insert("jobs", episode_id=eid, run=1, step="review", ord=1, status="done", needs=[], resource="none")
    db.insert("jobs", episode_id=eid, run=1, step="render", ord=2, status="failed",
              needs=["review"], resource="cpu")
    db.insert("jobs", episode_id=eid, run=2, step="fetch", ord=0, status="done", needs=[], resource="cpu")
    db.insert("jobs", episode_id=eid, run=2, step="lip_gpu", ord=1, status="waiting",
              needs=["fetch"], resource="gpu")
    r = c.post(f"/api/episodes/{eid}/restore-previous-run")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["retried"] == "render" and body["run"] == 1
    assert body["status"] == "processing"
    assert {j["step"]: j["status"] for j in body["jobs"]}["render"] == "waiting"


def test_the_table_shows_processing_while_a_retried_render_is_running(env):
    """A leftover failed transitions row must not paint the episode Failed in the show table."""
    import dubstudio.main as main
    c = env["client"]; s = make_show(c, env["show"])
    e = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 20}).json(); eid = e["id"]
    db = main.state["db"]
    db.update("episodes", eid, status="failed")
    db.insert("jobs", episode_id=eid, run=1, step="render", ord=1, status="running",
              needs=[], resource="cpu")
    db.insert("jobs", episode_id=eid, run=1, step="transitions", ord=2, status="failed",
              needs=["render"], resource="cpu")
    row = next(x for x in c.get(f"/api/shows/{s['id']}/episodes").json() if x["id"] == eid)
    assert row["status"] == "processing"
    assert c.get(f"/api/episodes/{eid}").json()["status"] == "processing"


def test_render_from_the_list_refuses_anything_not_in_review(env):
    """The table's Render button only works on an episode waiting in review, never a new or processing one."""
    c = env["client"]; s = make_show(c, env["show"])
    e = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 17}).json(); eid = e["id"]
    r = c.post(f"/api/episodes/{eid}/timeline/render", json={})
    assert r.status_code == 409 and "review" in r.json()["detail"]
    c.post(f"/api/episodes/{eid}/process")
    wait_for(lambda: c.get(f"/api/episodes/{eid}").json()["status"] == "processing")
    r = c.post(f"/api/episodes/{eid}/timeline/render", json={})
    assert r.status_code == 409 and "review" in r.json()["detail"]


def test_render_from_the_list_starts_a_complete_timeline(env):
    """No clips in the POST: the current timeline is used, same as the editor's Render."""
    from pathlib import Path
    import dubstudio.main as main
    c = env["client"]; s = make_show(c, env["show"])
    e = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 17}).json(); eid = e["id"]
    work = Path(e["work_dir"]); work.mkdir(parents=True, exist_ok=True)
    write_manifest(work, [(0, 1000, 0, 1000), (1000, 2000, 1000, 2000), (2000, 3000, 2000, 3000)], 3000)
    db = main.state["db"]
    db.update("episodes", eid, status="review")
    db.insert("jobs", episode_id=eid, run=1, step="groups", ord=1, status="done", needs=[], resource="cpu")
    db.insert("jobs", episode_id=eid, run=1, step="review", ord=2, status="needs_input",
              needs=["groups"], resource="none")
    db.insert("jobs", episode_id=eid, run=1, step="render", ord=3, status="waiting", needs=["review"], resource="cpu")
    r = c.post(f"/api/episodes/{eid}/timeline/render", json={})
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 1 and r.json()["steps"] == ["review"]


def test_list_render_goes_ahead_when_flags_are_open_but_there_is_no_gap(env):
    """Urgent first upload: slow/repeat flags stay for an editor later. Only a black gap blocks the list Render."""
    from pathlib import Path
    import dubstudio.main as main
    c = env["client"]; s = make_show(c, env["show"])
    e = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 17}).json(); eid = e["id"]
    work = Path(e["work_dir"]); work.mkdir(parents=True, exist_ok=True)
    # middle clip plays ×0.1 (red slow) but covers its slot — no black gap
    write_manifest(work, [(0, 1000, 0, 1000), (1000, 2000, 1000, 1100), (2000, 3000, 2000, 3000)], 3000)
    db = main.state["db"]
    db.update("episodes", eid, status="review")
    db.insert("jobs", episode_id=eid, run=1, step="groups", ord=1, status="done", needs=[], resource="cpu")
    db.insert("jobs", episode_id=eid, run=1, step="review", ord=2, status="needs_input",
              needs=["groups"], resource="none")
    db.insert("jobs", episode_id=eid, run=1, step="render", ord=3, status="waiting", needs=["review"], resource="cpu")
    d = c.get(f"/api/episodes/{eid}/timeline").json()
    assert d["counts"]["red"] >= 1 and d["problems"] == []
    r = c.post(f"/api/episodes/{eid}/timeline/render", json={})
    assert r.status_code == 200, r.text


def test_story_beat_black_does_not_block_render(tmp_path):
    """Missing source-half is a black clip; first draft / validate still allow render of the matching part."""
    w = tmp_path / "w"; w.mkdir()
    (w / "manifest_groups.json").write_text(json.dumps(dict(total_ms=4000, segments=[
        dict(kind="clip", it_idx=0, it_start_ms=0, it_end_ms=2000, us_start_ms=0, us_end_ms=2000,
             it_text="ok", us_text="ok", stretch_factor=1.0, note=""),
        dict(kind="clip", black=True, it_idx=-1, it_start_ms=2000, it_end_ms=4000, us_start_ms=0, us_end_ms=0,
             it_text="", us_text="", stretch_factor=0, note="story beat: no source in this video"),
    ], groups=[])))
    tl = tlm.build_v1(w)
    assert tl["clips"][1].get("black")
    assert tlm.needs_editor_fill(tl) is False
    assert tlm.validate(tl) == []
    m = tlm.to_manifest(tl, w, 1)
    assert any(s.get("black") for s in m["segments"])


def test_middle_not_found_stays_a_gap_for_the_editor(tmp_path):
    """A not-found row in the overlapping half is a hole; do not auto-render until the editor fills it."""
    w = tmp_path / "w"; w.mkdir()
    write_manifest(w, [(0, 1000, 0, 1000), (1000, 2000, 1000, 2000), (2000, 3000, 2000, 3000)], 3000)
    (w / "prep.json").write_text(json.dumps({"dub": [
        {"text": "a", "start_ms": 0, "end_ms": 1000},
        {"text": "b", "start_ms": 1000, "end_ms": 2000},
        {"text": "c", "start_ms": 2000, "end_ms": 3000},
    ], "src": [], "auto": {"0": {"src": 0}, "2": {"src": 2}}}))
    (w / "decisions.json").write_text(json.dumps({
        "groups": [], "assign": {}, "confirm": {}, "repeat": {},
        "gap": {"1": "no automatic match"}, "unused_notes": {},
    }))
    tl = tlm.build_v1(w)
    assert tl["holes"] and tl["holes"][0]["row"] == 1
    assert tlm.needs_editor_fill(tl) is True
    assert any("gap" in p for p in tlm.validate(tl))


def test_missing_end_not_found_is_not_an_editor_hole(tmp_path):
    """Start found, last half not in this source: do not wait for the editor (EP199b)."""
    w = tmp_path / "w"; w.mkdir()
    write_manifest(w, [(0, 1000, 0, 1000), (1000, 2000, 1000, 2000)], 3000)
    (w / "story_beat.json").write_text(json.dumps({
        "ok": False, "proceed": False, "start": "same", "end": "none",
        "overlap_dub_start_ms": 0, "overlap_dub_end_ms": 2000, "matching_pct": 55,
    }))
    (w / "prep.json").write_text(json.dumps({"dub": [
        {"text": "a", "start_ms": 0, "end_ms": 1000},
        {"text": "b", "start_ms": 1000, "end_ms": 2000},
        {"text": "c", "start_ms": 2000, "end_ms": 3000},
    ], "src": [], "auto": {"0": {"src": 0}, "1": {"src": 1}}}))
    (w / "decisions.json").write_text(json.dumps({
        "groups": [], "assign": {}, "confirm": {}, "repeat": {},
        "gap": {"2": "not found last half"}, "unused_notes": {},
    }))
    tl = tlm.build_v1(w)
    assert tl["holes"] == []
    assert tlm.needs_editor_fill(tl) is False
