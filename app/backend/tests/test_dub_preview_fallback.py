"""The dub is in R2 but the editor's AAC copy is not: Play uses the original and the copy is made once."""
import shutil
import time
from pathlib import Path

from dubstudio import main, storage, timeline as tlm
from test_m1 import make_show


def test_missing_preview_plays_the_original_and_is_remade(env, monkeypatch):
    c = env["client"]
    s = make_show(c, env["show"])
    e = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 17}).json()
    src = Path(next(a["path"] for a in e["assets"] if a["kind"] == "dub_audio"))
    kept = src.with_name("in_r2" + src.suffix)
    shutil.move(src, kept)                                     # the master lives only in R2 now
    stored, downloads = {}, []
    monkeypatch.setattr(storage, "configured", lambda: True)
    monkeypatch.setattr(storage, "head", lambda k: stored.get(k))
    monkeypatch.setattr(storage, "presign", lambda k, *a, **kw: "https://r2.example/" + k)
    monkeypatch.setattr(main, "_input_in_cloud", lambda *a: "shows/x/ep17/input/dub_audio/a" + src.suffix)
    monkeypatch.setattr(storage, "download", lambda k, p, **kw: (downloads.append(k), shutil.copy(kept, p)))
    monkeypatch.setattr(storage, "mirror", lambda show, ep, rel, background=True: stored.update(
        {storage.work_key(show, ep, rel): {"size": 1}}) if (Path(ep["work_dir"]) / rel).exists() else None)
    url = f"/api/episodes/{e['id']}/media/dub_preview"
    r = c.get(url, follow_redirects=False)
    assert r.status_code == 307 and "/input/dub_audio/" in r.headers["location"]
    assert r.headers["cache-control"] == "no-store"            # the next open must see the real copy
    for _ in range(100):
        if e["id"] not in main._preview_healing:
            break
        time.sleep(0.1)
    r = c.get(url, follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"].endswith(tlm.DUB_PREVIEW)
    assert len(downloads) == 1
    assert not list(Path(e["work_dir"]).glob("dub_heal*"))


def test_no_dub_anywhere_is_still_a_404(env, monkeypatch):
    c = env["client"]
    s = make_show(c, env["show"])
    e = c.post(f"/api/shows/{s['id']}/episodes", json={"number": 17}).json()
    Path(next(a["path"] for a in e["assets"] if a["kind"] == "dub_audio")).unlink()
    monkeypatch.setattr(main, "_input_in_cloud", lambda *a: None)
    assert c.get(f"/api/episodes/{e['id']}/media/dub_preview").status_code == 404
