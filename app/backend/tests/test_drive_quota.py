"""Google's "Quota exceeded" page (WOBMESP 616-655): the link is right, so wait and let the other rows go on."""
import io
import types
from email.message import Message

import pytest

from dubstudio import linksheet, runner as runner_mod
from dubstudio.runner import Runner

QUOTA = b"<html><head><title>Google Drive - Quota exceeded</title></head><body>Sorry, you can't view or download this file at this time. " \
        b"Too many users have viewed or downloaded this file recently.</body></html>"


class _Page(io.BytesIO):
    def __init__(self, body, url):
        super().__init__(body)
        self.headers = Message(); self.headers["Content-Type"] = "text/html"
        self.url = url

    def geturl(self):
        return self.url


def _opener(monkeypatch, body, url="https://drive.usercontent.google.com/download?id=x"):
    asked = []
    monkeypatch.setattr(linksheet, "build_opener", lambda *a: types.SimpleNamespace(
        open=lambda req, timeout=0: (asked.append(req.full_url), _Page(body, url))[1]))
    monkeypatch.setattr(linksheet.time, "sleep", lambda s: pytest.fail("it must not wait on the only download slot"))
    return asked


def test_the_quota_page_is_named_at_once(monkeypatch, tmp_path):
    asked = _opener(monkeypatch, QUOTA)
    with pytest.raises(linksheet.DriveQuota):
        linksheet.fetch("https://drive.google.com/file/d/1ZS8LlDFX9LTjpLVwxGU3C/view?usp=drive_link", tmp_path, "src_video")
    assert len(asked) == 1


def test_a_private_file_says_so(monkeypatch, tmp_path):
    _opener(monkeypatch, b"<html><title>Sign in</title></html>", "https://accounts.google.com/v3/signin")
    with pytest.raises(linksheet.NotShared, match="Anyone with the link"):
        linksheet.fetch("https://drive.google.com/file/d/1ZS8LlDFX9LTjpLVwxGU3C/view", tmp_path, "src_video")


def _rows(env, n=2):
    import dubstudio.main as main
    c = env["client"]
    show = c.post("/api/shows", json={"name": "W", "code": "SHOW", "folder": str(env["show"]), "preset": "NEW",
                                      "profile": {"dub_lang": "es", "src_lang": "en"}}).json()
    db, ids = main.db(), []
    main.runner().stop.set(); main.runner().wake.set()             # this test drives the slot itself
    for k in range(n):
        ep = c.post(f"/api/shows/{show['id']}/episodes", json={"number": 616 + k}).json()
        ids.append(db.insert("link_imports", show_id=show["id"], episode_id=ep["id"], number=616 + k, src_url=f"https://x/{k}",
                             audio_url="https://x/a", script_url="https://x/s", status="waiting", message="", created=runner_mod.now()))
    r = Runner.__new__(Runner)
    r.db, r._link_import_threads = db, {}
    r.LINK_SLOTS = 1                                               # these tests look at the order, one at a time
    r.wake = types.SimpleNamespace(set=lambda: None)
    return db, r, ids


def test_a_blocked_file_waits_and_the_next_row_goes_on(env, monkeypatch):
    db, r, (a, b) = _rows(env)
    get = lambda i: db.one("SELECT * FROM link_imports WHERE id=?", (i,))

    def quota(*x):
        raise linksheet.DriveQuota()
    monkeypatch.setattr(linksheet, "fetch", quota)
    r._run_link_import(a)
    assert get(a)["status"] == "waiting" and "trying again every hour" in get(a)["message"]
    started = []
    monkeypatch.setattr(r, "_run_link_import", started.append)
    r._tick_link_imports()
    r._link_import_threads[b].join(5)
    assert started == [b] and get(b)["status"] == "running"
    db.update("link_imports", b, status="done")
    r._tick_link_imports()
    assert started == [b]                                          # not before its hour
    db.update("link_imports", a, started=runner_mod.now() - 1)
    r._tick_link_imports()
    r._link_import_threads[a].join(5)
    assert started == [b, a]


def test_it_gives_up_after_two_days_with_the_way_out(env, monkeypatch):
    db, r, (a,) = _rows(env, 1)

    def quota(*x):
        raise linksheet.DriveQuota()
    monkeypatch.setattr(linksheet, "fetch", quota)
    db.update("link_imports", a, created=runner_mod.now() - 49 * 3600)
    r._run_link_import(a)
    row = db.one("SELECT * FROM link_imports WHERE id=?", (a,))
    assert row["status"] == "failed" and "make a copy" in row["message"]


def test_many_blocked_files_do_not_use_up_the_slot(env, monkeypatch):
    """BTR DE motion had 80 blocked files; retrying them all every hour left the other shows one download an hour."""
    db, r, ids = _rows(env, 7)
    blocked, fresh = ids[:4], ids[4:]                              # the blocked ones are older: they used to go first
    t = [runner_mod.now()]
    monkeypatch.setattr(runner_mod, "now", lambda: t[0])
    for k, i in enumerate(blocked):
        db.update("link_imports", i, started=t[0] - 100 + k)
    order = []
    monkeypatch.setattr(r, "_run_link_import", order.append)

    def step(seconds):
        t[0] += seconds
        r._tick_link_imports()
        i = order[-1]
        r._link_import_threads[i].join(5)
        db.update("link_imports", i, status="done")
    for s in (0, 60, 60, 60):
        step(s)
    assert order == [blocked[0], *fresh]                           # one blocked file, then every new row
    step(60)
    assert order[-1] == blocked[1]                                 # nothing new waits: the blocked ones go on at once
    step(60)
    assert order[-1] == blocked[2]


def test_a_blocked_file_still_gets_a_turn_while_new_rows_wait(env, monkeypatch):
    db, r, (a, b, c) = _rows(env, 3)
    t = [runner_mod.now()]
    monkeypatch.setattr(runner_mod, "now", lambda: t[0])
    db.update("link_imports", a, started=t[0] - 5)
    r._quota_turn = t[0] - 60
    order = []
    monkeypatch.setattr(r, "_run_link_import", order.append)
    for s in (0, r.DRIVE_QUOTA_TURN_S):
        t[0] += s
        r._tick_link_imports()
        r._link_import_threads[order[-1]].join(5)
        db.update("link_imports", order[-1], status="done")
    assert order == [b, a]


def test_the_show_page_gets_every_waiting_row(env):
    """Only the newest 100 rows were sent: the other waiting episodes of a 378-row sheet said "Files"."""
    import dubstudio.main as main
    db, _r, (a, b) = _rows(env, 2)
    row = db.one("SELECT * FROM link_imports WHERE id=?", (a,))
    for k in range(120):
        db.insert("link_imports", show_id=row["show_id"], episode_id=row["episode_id"], number=616, src_url="x", audio_url="x", script_url="x",
                  status="done", message="", created=runner_mod.now())
    got = env["client"].get(f"/api/shows/{row['show_id']}/link-imports").json()
    assert {a, b} <= {x["id"] for x in got} and len(got) == 102
