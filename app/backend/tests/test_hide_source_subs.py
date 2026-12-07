"""A show ticked for burned-in source subtitles zooms every episode at Render.
An editor can turn the same zoom on for one episode of a show that was not ticked.
"""
import json
from pathlib import Path

from dubstudio.pipeline.steps import plan, render_subs_mode
from dubstudio import presets


ASSETS = {"src_video": "/v.mp4", "dub_audio": "/a.wav", "dub_script": "/s.txt"}


def _subs(show, ep):
    cmd = next(s["cmd"] for s in plan(show, ep, ASSETS)[1] if s["step"] == "render")
    return cmd[cmd.index("--subs") + 1]


def _bookends_subs(show, ep):
    cmd = next(s["cmd"] for s in plan(show, ep, ASSETS)[1] if s["step"] == "bookends")
    return cmd[cmd.index("--subs") + 1] if "--subs" in cmd else "keep"


def _transitions_subs(show, ep):
    cmd = next(s["cmd"] for s in plan(show, ep, ASSETS)[1] if s["step"] == "transitions")
    return cmd[cmd.index("--subs") + 1] if "--subs" in cmd else "keep"


def test_the_show_tick_zooms_every_episode_and_a_plain_show_does_not(tmp_path):
    ep = {"number": 3, "work_dir": str(tmp_path), "output_dir": str(tmp_path)}
    plain = {"code": "ZZ", "profile": presets.preset("NEW")}
    ticked = {"code": "ZZ", "profile": {**presets.preset("NEW"), "hide_source_subs": True}}
    assert _subs(plain, ep) == "keep"
    assert _bookends_subs(plain, ep) == "keep"
    assert _transitions_subs(plain, ep) == "keep"
    assert _subs(ticked, ep) == "zoom"
    assert _bookends_subs(ticked, ep) == "zoom"
    assert _transitions_subs(ticked, ep) == "zoom"
    assert render_subs_mode(plain["profile"], tmp_path) == "keep"
    assert render_subs_mode({"render_subs": "crop"}, tmp_path) == "crop"


def test_one_episode_can_opt_in_without_the_show_tick(tmp_path):
    (tmp_path / "hide_source_subs.json").write_text(json.dumps({"on": True}), encoding="utf-8")
    ep = {"number": 3, "work_dir": str(tmp_path), "output_dir": str(tmp_path)}
    show = {"code": "ZZ", "profile": presets.preset("NEW")}
    assert _subs(show, ep) == "zoom"
    assert _bookends_subs(show, ep) == "zoom"
    assert _transitions_subs(show, ep) == "zoom"
    (tmp_path / "hide_source_subs.json").write_text(json.dumps({"on": False}), encoding="utf-8")
    assert _subs(show, ep) == "keep"
    assert _bookends_subs(show, ep) == "keep"
    assert _transitions_subs(show, ep) == "keep"


def test_creating_a_show_saves_the_tick_and_the_editor_can_set_one_episode(env):
    c = env["client"]
    made = c.post("/api/shows", json={
        "name": "Burned subs", "code": "SHOW", "folder": str(env["show"]), "preset": "NEW",
        "profile": {"hide_source_subs": True, "dub_lang": "it", "src_lang": "en"},
    })
    assert made.status_code == 200, made.text
    show = made.json()
    assert show["profile"]["hide_source_subs"] is True
    show = c.patch(f"/api/shows/{show['id']}", json={"profile": {"hide_source_subs": False}}).json()
    assert show["profile"]["hide_source_subs"] is False
    ep = c.post(f"/api/shows/{show['id']}/episodes", json={"number": 17}).json()
    on = c.post(f"/api/episodes/{ep['id']}/source-sub-zoom", json={"on": True})
    assert on.status_code == 200 and on.json() == {"on": True, "show": False}
    assert json.loads(Path(ep["work_dir"], "hide_source_subs.json").read_text())["on"] is True
    assert _subs(show, ep) == "zoom"
    off = c.post(f"/api/episodes/{ep['id']}/source-sub-zoom", json={"on": False})
    assert off.json()["on"] is False
    assert not Path(ep["work_dir"], "hide_source_subs.json").exists()
    assert _subs(show, ep) == "keep"
    # the show tick wins for every episode, including one the editor tried to turn off
    show = c.patch(f"/api/shows/{show['id']}", json={"profile": {"hide_source_subs": True}}).json()
    locked = c.post(f"/api/episodes/{ep['id']}/source-sub-zoom", json={"on": False})
    assert locked.json()["on"] is True and locked.json()["show"] is True
    assert _subs(show, ep) == "zoom"


def test_preview_uses_the_stored_worker_zoom_when_the_source_is_gone(env):
    """After cleanup the source is not on this box. Review still zooms from source_zoom.json."""
    from dubstudio import subzoom
    c = env["client"]
    show = c.post("/api/shows", json={
        "name": "Burned subs", "code": "SHOW", "folder": str(env["show"]), "preset": "NEW",
        "profile": {"hide_source_subs": True, "dub_lang": "it", "src_lang": "en"},
    }).json()
    ep = c.post(f"/api/shows/{show['id']}/episodes", json={"number": 60}).json()
    work = Path(ep["work_dir"])
    work.mkdir(parents=True, exist_ok=True)
    subzoom.write(work, {"found": True, "zoom": 1.37, "height": 1080, "band_top": 790, "samples": 8})
    got = c.get(f"/api/episodes/{ep['id']}/source-sub-zoom")
    assert got.status_code == 200, got.text
    assert got.json()["found"] is True and got.json()["zoom"] == 1.37
    assert got.json()["band_top"] == 790


def test_refresh_replaces_a_stale_proxy_zoom(env, monkeypatch):
    """KOTU 199: editor kept 1.16× from an old 540p last-line measure until refresh."""
    from dubstudio import subzoom
    from dubstudio import main as api
    c = env["client"]
    show = c.post("/api/shows", json={
        "name": "Burned subs", "code": "SHOW2", "folder": str(env["show"]), "preset": "NEW",
        "profile": {"hide_source_subs": True, "dub_lang": "it", "src_lang": "en"},
    }).json()
    ep = c.post(f"/api/shows/{show['id']}/episodes", json={"number": 199}).json()
    work = Path(ep["work_dir"])
    work.mkdir(parents=True, exist_ok=True)
    subzoom.write(work, {"found": True, "zoom": 1.164, "height": 540, "band_top": 470, "samples": 12})
    monkeypatch.setattr(api, "_source_video_for_measure", lambda eid: "/v.mp4")
    monkeypatch.setattr(api.subzoom, "measure", lambda src, samples=12: {
        "found": True, "zoom": 1.339, "height": 1080, "band_top": 828, "samples": 10,
    })
    assert c.get(f"/api/episodes/{ep['id']}/source-sub-zoom").json()["zoom"] == 1.164
    got = c.get(f"/api/episodes/{ep['id']}/source-sub-zoom?refresh=1")
    assert got.status_code == 200, got.text
    assert got.json()["zoom"] == 1.339
    assert got.json()["height"] == 1080
    assert json.loads((work / "source_zoom.json").read_text())["zoom"] == 1.339
