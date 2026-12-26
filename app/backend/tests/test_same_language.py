"""TRA DE-DE new canvas (26 Dec 2026): a German dub of a German video. Both sides wrote ..._DE.srt: 33 of 43 episodes failed at the
timing check and the finished ones had the source's subtitles on the dub."""
import copy, json
from pathlib import Path

import pytest

from dubstudio import cloud, main, presets
from dubstudio.db import DB
from dubstudio.pipeline.steps import plan

ASSETS = {"src_video": "/v.mp4", "dub_audio": "/a.wav", "dub_script": "/s.txt"}


def prof(dub, src, labels):
    p = copy.deepcopy(presets.preset("NEW")); p.update(dub_lang=dub, src_lang=src, labels=labels, dub_label=labels.split(",")[0])
    return presets.normalize_profile_langs(p)


def made(tmp_path, p):
    ep = {"number": 16, "work_dir": str(tmp_path / "w"), "output_dir": str(tmp_path / "o")}
    ctx, st = plan({"code": "TRADE", "profile": p}, ep, ASSETS)
    return ctx, {s["step"]: [str(x) for x in s["cmd"] or []] for s in st}


def test_both_sides_have_their_own_files(tmp_path):
    ctx, st = made(tmp_path, prof("de", "de", "DE,DE"))
    out = lambda s: Path(st[s][st[s].index("--out") + 1]).name
    assert (out("mksrt_dub"), out("mksrt_src")) == ("TRADE_EP16_DE.srt", "TRADE_EP16_DE_SRC.srt")
    assert st["mksrt_src"][st["mksrt_src"].index("--lang") + 1] == "de"                         # heard as German
    arg = lambda s, k: Path(st[s][st[s].index(k) + 1]).name
    assert (arg("analyze", "--dub-srt"), arg("analyze", "--src-srt")) == ("TRADE_EP16_DE_sentences.srt", "TRADE_EP16_DE_SRC_sentences.srt")
    assert arg("subs_dub", "--srt") == "TRADE_EP16_DE.srt"                                       # the dub's words are burned
    assert cloud._steps_that_write("TRADE_EP16_DE_SRC_sentences.srt") == {"mksrt_src", "sentences_src"}
    assert cloud._steps_that_write("TRADE_EP16_DE_SRC.srt") == {"mksrt_src", "words_src"}
    assert "mksrt_dub" in cloud._steps_that_write("TRADE_EP16_DE.srt")
    assert st["sheet"][st["sheet"].index("--labels") + 1] == "DE,DE SRC"


def test_no_step_writes_a_file_of_the_other_side(tmp_path):
    """Every step, every file name in its command: nothing that belongs to the source is also used as the dub's."""
    _, st = made(tmp_path, prof("de", "de", "DE,DE")); _, us = made(tmp_path, prof("de", "en", "DE,US"))
    norm = lambda c, a, b: [x.replace(a, "{S}").replace(b, "{s}") for x in c]
    for k in us:
        x, y = norm(us[k], "_EN", "_us_mapping"), norm(st[k], "_DE_SRC", "_de_mapping")
        same = [(p, q) for p, q in zip(x, y) if p != q and (p, q) not in (("en", "de"), ("DE,US", "DE,DE SRC"))]
        assert len(x) == len(y) and not same, (k, same)


def test_the_speech_cache_is_per_file(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("ds_same", Path(main.__file__).resolve().parents[1] / "pipeline_tools" / "dubstitch.py"); D = importlib.util.module_from_spec(spec); spec.loader.exec_module(D)
    a, b = D.asr_dir("/w", "/files/F0/Ep 20 - Die Explosion.mp3"), D.asr_dir("/w", "/files/F1/Ep 20 - Die Explosion.mp4")
    assert a != b and a.startswith("/w/asr/Ep_20") and D.asr_dir("/w", "/x/Ep 20 - Die Explosion.MP3") == a


@pytest.mark.parametrize("dub,src,labels,tag,shown", [("de", "en", "DE,US", "EN", ["DE", "US"]), ("it", "de", "IT,DE", "DE", ["IT", "DE"]), ("fr", "de", "FR,DE", "DE", ["FR", "DE"]),
                                                      ("ja", "en", "JA,US", "EN", ["JA", "US"]), ("de", "de", "DE,DE", "DE_SRC", ["DE", "DE SRC"]), ("en", "en", "US,US", None, ["US", "US SRC"])])
def test_other_shows_keep_their_names(tmp_path, dub, src, labels, tag, shown):
    p = prof(dub, src, labels); ctx, st = made(tmp_path, p)
    assert presets.shown_labels(p) == shown
    names = [Path(st[s][st[s].index("--out") + 1]).name for s in ("mksrt_dub", "mksrt_src")]
    assert names[0] != names[1]
    if tag:
        assert presets.src_tag(p) == tag and names[1] == f"TRADE_EP16_{tag}.srt"


def test_the_website_and_the_machine_look_for_the_same_files(tmp_path, monkeypatch):
    p = prof("de", "de", "DE,DE")
    got = cloud._work_srt_names({"code": "TRADE", "profile": p}, {"number": 16, "work_dir": str(tmp_path)})
    assert set(got) == {f"TRADE_EP16_{t}{x}.srt" for t in ("DE", "DE_SRC") for x in ("", "_sentences")}
    assert main._dub_label_tries(p)[0] == "DE" and main._dub_label_tries(prof("it", "de", "IT,DE"))[0] == "IT" and "DE" not in main._dub_label_tries(prof("it", "de", "IT,DE"))


@pytest.mark.parametrize("here", [True, False])
def test_a_lost_path_is_found_again_on_the_right_side(tmp_path, monkeypatch, here):
    monkeypatch.setattr("dubstudio.db.database_url", lambda: None)
    db = DB(tmp_path / "t.db"); w = tmp_path / "w"; w.mkdir()
    sid = db.insert("shows", name="T", code="TRADE", folder="x", profile=prof("de", "de", "DE,DE")); eid = db.insert("episodes", show_id=sid, number=16, status="processing", work_dir=str(w), output_dir="o")
    files = ["TRADE_EP16_DE.srt", "TRADE_EP16_DE_sentences.srt", "TRADE_EP16_DE_SRC.srt", "TRADE_EP16_DE_SRC_sentences.srt"]
    if here:
        for f in files:
            (w / f).write_text("1")
    monkeypatch.setattr(cloud.storage, "configured", lambda: True); monkeypatch.setattr(cloud, "work_or_out_in_cloud", lambda s, e, rel: rel in files)
    (w / "config.json").write_text(json.dumps(dict(src_srt="/files/F5/src_timed_to_media.srt", dub_srt="/files/F2/gone.srt")))
    cloud.heal_config_inputs(db, dict(db.one("SELECT * FROM episodes WHERE id=?", (eid,))), w)
    c = json.loads((w / "config.json").read_text())
    assert (Path(c["src_srt"]).name, Path(c["dub_srt"]).name) == ("TRADE_EP16_DE_SRC_sentences.srt", "TRADE_EP16_DE_sentences.srt")
