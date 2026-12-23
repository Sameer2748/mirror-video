"""Smoothed clips are made once, kept with the episode, and a show without the switch behaves exactly as before."""
import io
import json

import pytest

from dubstudio import cloud, runner, smooth, storage

SHOW, OFF = dict(code="AAA", profile={}), dict(code="AAA", profile=dict(smooth_slow=False))      # on for every show


class DB:
    def one(self, *a):
        return dict(r2_key="src.mp4", path="/x/src.mp4")


@pytest.fixture
def r2(monkeypatch):
    s = {"src.mp4": b"v" * 900, "p/shared/" + smooth.RIFE: b"model"}; sent = []; st = {}
    monkeypatch.setattr(storage, "configured", lambda: True)
    monkeypatch.setattr(storage, "settings", lambda: dict(prefix="p"))
    monkeypatch.setattr(storage, "head", lambda k: dict(size=len(s[k])) if k in s else None)
    monkeypatch.setattr(storage, "get_bytes", lambda k: s[k])
    monkeypatch.setattr(storage, "put_bytes", lambda k, b, *a: s.__setitem__(k, b))
    monkeypatch.setattr(storage, "presign", lambda k, *a, **kw: "https://r2/" + k)
    monkeypatch.setattr(storage, "listing", lambda pre, limit=200: dict(objects=[
        dict(key=k, size=len(v)) for k, v in s.items() if k.startswith("p/" + pre)]))
    monkeypatch.setattr(cloud, "available", lambda kind="cpu": True)
    monkeypatch.setattr(cloud, "submit", lambda job, kind="cpu": sent.append(job) or st.__setitem__(f"j{len(sent)}", "IN_PROGRESS") or f"j{len(sent)}")
    monkeypatch.setattr(cloud, "status", lambda i, kind="cpu": dict(status=st[i]))
    for d in (smooth._asked, smooth._listed, smooth._sizes):
        d.clear()
    return s, sent, st


def seg(us, it, start=0, s0=1000, **k):
    return dict(kind="clip", us_start_ms=s0, us_end_ms=s0 + us, it_start_ms=start, it_end_ms=start + it, **k)


def episode(tmp_path, *segs):
    (tmp_path / "manifest_groups.json").write_text(json.dumps(dict(segments=list(segs))))
    (tmp_path / "config.json").write_text("{}"); (tmp_path / "rows.json").write_text("[]")
    return dict(id=5, number=1, work_dir=str(tmp_path))


def todo(s, job):
    return [c["key"] for c in json.loads(s[job["files"]["{F2}"].split("https://r2/")[1]])["clips"]]


def finish(s, st, job, keys):
    for k in keys:
        s[f"p/shows/AAA/ep1/input/smooth/{k}.mp4"] = b"x" * 2000
    st[job] = "COMPLETED"; smooth._asked.clear(); smooth._listed.clear()


def test_off_does_nothing(tmp_path, r2):
    s, sent, _ = r2; before = dict(s); ep = episode(tmp_path, seg(3000, 5000))
    assert smooth.start(DB(), OFF, ep) is None and smooth.render_args(DB(), OFF, ep) == [] and smooth.spans(DB(), OFF, ep, {}) == []
    assert not smooth.on(None) and not sent and s == before


def test_made_once_and_only_the_edited_clip_again(tmp_path, r2):
    s, sent, st = r2; a, b = seg(3000, 5000), seg(3000, 5000, start=5000, s0=20000)
    ep = episode(tmp_path, a, b, seg(30000, 50000, start=10000, s0=30000), seg(2000, 2000, start=60000, s0=90000))
    assert smooth.start(DB(), SHOW, ep)["wanted"] == 2 and len(sent) == 1
    smooth.start(DB(), SHOW, ep); assert len(sent) == 1                       # still being made: not paid twice
    first = todo(s, sent[0]); finish(s, st, "j1", first)
    man = json.loads((tmp_path / "manifest_groups.json").read_text())
    assert [x["state"] for x in smooth.spans(DB(), SHOW, ep, man)] == ["ready", "ready", "skipped"]
    b2 = dict(b, us_end_ms=22800); ep = episode(tmp_path, a, b2)              # the editor trims one clip
    assert [x["state"] for x in smooth.spans(DB(), SHOW, ep, dict(segments=[a, b2]))] == ["ready", "at render"]
    args = smooth.render_args(DB(), SHOW, ep)
    assert args[0] == "--smooth-index" and len(sent) == 2 and len(todo(s, sent[1])) == 1
    ix = json.loads(s["p/shows/AAA/ep1/input/smooth/index.json"])
    assert len(ix["clips"]) == 2 and first[0] in ix["clips"]
    finish(s, st, "j2", todo(s, sent[1])); ep = episode(tmp_path, a, b)       # undo: the old one fits again
    smooth.render_args(DB(), SHOW, ep); assert len(sent) == 2


def test_two_jobs_keep_their_own_lists(tmp_path, r2):
    s, sent, _ = r2; a, b = seg(3000, 5000), seg(3000, 5000, start=5000, s0=20000)
    smooth.start(DB(), SHOW, episode(tmp_path, a)); smooth.start(DB(), SHOW, episode(tmp_path, a, b))
    assert len(sent) == 2 and len(todo(s, sent[0])) == 1 and set(todo(s, sent[0])).isdisjoint(todo(s, sent[1]))
    smooth.start(DB(), SHOW, episode(tmp_path, a, b)); assert len(sent) == 2


def test_an_old_edit_list_is_not_sent(tmp_path, r2):
    _, sent, _ = r2
    assert smooth.render_args(DB(), SHOW, episode(tmp_path, seg(3000, 5000)), final=False)[0] == "--smooth-index" and not sent


def test_a_clip_that_fails_twice_is_left_alone(tmp_path, r2):
    _, sent, st = r2; ep = episode(tmp_path, seg(3000, 5000))
    for n in range(4):
        smooth.start(DB(), SHOW, ep)
        for k in st:
            st[k] = "FAILED"
        smooth._asked.clear()
    assert len(sent) == 2


def test_trouble_never_reaches_the_render(tmp_path, r2, monkeypatch):
    ep = episode(tmp_path, seg(3000, 5000))

    def down(*a, **k):
        raise RuntimeError("RunPod HTTP 401")
    monkeypatch.setattr(cloud, "submit", down)
    assert smooth.start(DB(), SHOW, ep) is None and smooth.render_args(DB(), SHOW, ep)[0] == "--smooth-index"
    monkeypatch.setattr(storage, "listing", down); smooth._listed.clear()
    assert smooth.spans(DB(), SHOW, ep, dict(segments=[seg(3000, 5000)])) == []


@pytest.mark.parametrize("show,extra", [(OFF, False), (SHOW, True)])
def test_the_render_command(tmp_path, r2, monkeypatch, show, extra):
    ep = episode(tmp_path, seg(3000, 5000)); R = runner.Runner.__new__(runner.Runner); R.db = DB()
    monkeypatch.setattr(R, "episode_context", lambda i: (show, ep, {}), raising=False)
    monkeypatch.setattr(R, "_tail_from", lambda *a: "render", raising=False)
    cmd = ["{py}", "dubstitch.py", "render", "--work", str(tmp_path), "--subs", "keep"]
    by = dict(review=dict(id=1, step="review", status="done", params={}), render=dict(id=2, step="render", status="waiting", params=dict(cmd=cmd)))
    got = dict(R._tail_commands(dict(by["render"], episode_id=5), by, str(tmp_path))[0])["render"]
    plain = R._expand(cmd)
    assert got[:len(plain)] == plain and (len(got) > len(plain)) == extra


def test_the_review_stop_starts_again_only_for_a_new_list(tmp_path, r2, monkeypatch):
    import threading
    import time
    ep = episode(tmp_path, seg(3000, 5000)); R = runner.Runner.__new__(runner.Runner); R.db = DB(); lists = []
    monkeypatch.setattr(R, "episode_context", lambda i: (SHOW, ep, {}), raising=False)
    monkeypatch.setattr(smooth, "start", lambda db, show, e, **k: lists.append((tmp_path / "manifest_groups.json").read_text()))
    j = dict(episode_id=5, params=dict(ctx=dict(W=str(tmp_path))))

    def poll():
        R._smooth_soon(j)
        for _ in range(100):
            if threading.active_count() == 1:
                break
            time.sleep(.01)
    poll(); poll(); assert len(lists) == 1
    episode(tmp_path, seg(3000, 5000), seg(3000, 5000, start=5000, s0=20000))              # the rented machine's final list arrived
    poll(); poll(); assert len(lists) == 2 and lists[0] != lists[1]


def test_a_clip_in_pieces_is_one_clip(tmp_path, r2):
    """The pipeline's list holds a clip in pieces, the editor shows it joined: same rule, and the pieces' files count."""
    s, sent, st = r2
    a, b = seg(2250, 3000), seg(4500, 6000, start=3000, s0=3250)                                  # one 9 s clip at 0.75x
    c, d = seg(18000, 24000, start=9000, s0=20000), seg(18000, 24000, start=33000, s0=38000)      # one 48 s clip at 0.75x
    ep = episode(tmp_path, a, b, c, d)
    assert smooth.start(DB(), SHOW, ep)["wanted"] == 2
    joined = [seg(6750, 9000), seg(36000, 48000, start=9000, s0=20000)]
    states = lambda *q: [x["state"] for x in smooth.spans(DB(), SHOW, ep, dict(segments=list(q), dub_studio={}))]
    assert states(*joined) == ["making", "skipped"] or states(*joined) == ["at render", "skipped"]
    finish(s, st, "j1", todo(s, sent[0]))
    assert states(*joined) == ["ready", "ready", "skipped"]
    assert states(dict(joined[0], us_end_ms=7400), joined[1]) == ["at render", "skipped"]          # edited: the pieces do not fit
    assert states(dict(joined[0], us_start_ms=1500, us_end_ms=8250), joined[1]) == ["at render", "skipped"]


def _by(**t):
    j = {k: dict(step=k, status="done", finished=v, message="") for k, v in t.items()}
    j["sheet"].update(status="failed", message="sheet: decisions incomplete or inconsistent:; group [1, 2]: SRC#3 is 'x'")
    return j


def test_second_start_label():
    f = runner.Runner._second_start_fail; h = 3600
    ok = _by(decisions=100 * h, manifest=100 * h + 500, sheet=100 * h + 1100, render=101 * h, check=102 * h)
    assert f(ok["sheet"], ok)
    old = _by(decisions=10 * h, manifest=10 * h + 500, sheet=100 * h, render=101 * h, check=102 * h)
    assert not f(old["sheet"], old)                                                                # an old match that does not fit
    for miss in ("manifest", "check"):
        q = _by(decisions=100 * h, manifest=100 * h + 500, sheet=100 * h + 1100, render=101 * h, check=102 * h); q.pop(miss)
        assert not f(q["sheet"], q)
    assert not f(dict(ok["sheet"], message="No space left on device"), ok)


def test_the_editor_keeps_showing_the_first_version_until_the_next_render(tmp_path, r2):
    s, sent, st = r2; q = seg(3000, 5000); ep = episode(tmp_path, q); t = smooth.tool()
    s[f"p/shows/AAA/ep1/input/smooth/{t.key(q, 125, 25, 900, 'v1')}.mp4"] = b"x" * 2000
    assert [x["state"] for x in smooth.spans(DB(), SHOW, ep, dict(segments=[q]))] == ["ready"]
    assert smooth.start(DB(), SHOW, ep)["sent"] == 1                                             # a render makes the better one
