"""Cleaning is open to every account: each sees its own cleaning shows, an admin sees all, the queue is Manas only."""
import json

from test_auth import second_client


def make(c, name):
    data = b"Episode number,Source video\n7,https://example.com/a.mp4\n"
    tok = c.post("/api/cleanup/imports", files={"file": ("s.csv", data, "text/csv")}).json()["import_id"]
    r = c.post(f"/api/cleanup/imports/{tok}/apply", files={"file": ("s.csv", data, "text/csv")},
               data={"defaults": json.dumps({"show_name": name})})
    assert r.status_code == 200, r.text
    return r.json()["batch_id"]


def test_each_account_has_its_own_cleaning_shows(env):
    owner = env["client"]
    luca, _ = second_client(env)
    a, b = make(owner, "OWNER SHOW"), make(luca, "LUCA SHOW")
    assert [x["id"] for x in luca.get("/api/cleanup/batches").json()] == [b]
    assert {a, b} <= {x["id"] for x in owner.get("/api/cleanup/batches").json()}
    assert luca.get(f"/api/cleanup/batches/{b}").status_code == 200
    theirs = owner.get(f"/api/cleanup/batches/{a}").json()["episodes"][0]["id"]
    for r in (luca.get(f"/api/cleanup/batches/{a}"), luca.delete(f"/api/cleanup/batches/{a}"),
              luca.post(f"/api/cleanup/batches/{a}/start"), luca.get(f"/api/cleanup/episodes/{theirs}"),
              luca.post(f"/api/cleanup/episodes/{theirs}/cancel"), luca.get(f"/api/cleanup-targets/{theirs}")):
        assert r.status_code == 403, r.text
    assert owner.get(f"/api/cleanup/batches/{a}").status_code == 200           # still there


def test_only_manas_opens_the_cleaning_queue(env):
    owner = env["client"]                                                      # the env owner account counts as Manas
    editor, _ = second_client(env)
    admin, _ = second_client(env, username="nina", password="nina-password", role="admin")
    manas, _ = second_client(env, username="manas", password="manas-password", role="admin")
    assert owner.get("/api/cleanup/queue").status_code == 200
    assert manas.get("/api/cleanup/queue").status_code == 200
    assert editor.get("/api/cleanup/queue").status_code == 403
    assert admin.get("/api/cleanup/queue").status_code == 403
    assert admin.get("/api/cleanup/batches").status_code == 200


def test_an_editor_cannot_change_machines_or_settings(env):
    editor, _ = second_client(env)
    assert editor.put("/api/cleanup/settings", json={"max_gpu_slots": 1}).status_code == 403
    assert editor.post("/api/cleanup/gpu/ensure", json={}).status_code == 403
