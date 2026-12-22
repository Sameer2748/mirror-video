"""The cleaning data of an episode whose source video is a cleaned one.

Kept with the episode's input files (`input/clean_data/`), so Process again does not lose it; copied into the work
folder when a render visit is packed. `for_video` names the source it belongs to: with another source it is not used.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from .. import storage
from . import adaptive
from .geometry import expand_geometry, fps_of, sha256_file, validate_geometry

KIND = "clean_data"
DATA = "cleanup_geometry.json"
NOTE = "cleaned_source.json"


def _local(ep, name):
    return Path(ep["work_dir"]) / "input" / KIND / name


def read(path):
    """A cleaning-data file as a full geometry dict. ValueError when it is something else."""
    try:
        geo = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as ex:
        raise ValueError(f"it is not a cleaning-data file ({ex})"[:160])
    if not isinstance(geo, dict) or not (geo.get("frames") or geo.get("runs")):
        raise ValueError("it is not a cleaning-data file (geometry.json from Cleaning)")
    return expand_geometry(geo)


def problems(geo, probe, video=None):
    """Why this data does not belong to this source video. Empty = it does."""
    probe = probe if isinstance(probe, dict) else {}
    v = probe.get("video") or {}
    try:
        errs = validate_geometry(geo, width=v.get("width"), height=v.get("height"), fps=v.get("fps"))
        have = len(geo.get("frames") or []) / fps_of(geo)
    except (ValueError, TypeError) as ex:
        return [str(ex)]
    want = v.get("duration") or probe.get("duration")
    if not errs and want and abs(have - float(want)) > 0.5:
        errs = [f"the cleaned video is {have:.1f} s and this source is {float(want):.1f} s"]
    if not errs and video and geo.get("source_sha256") and sha256_file(video) == geo["source_sha256"]:
        errs = ["the video link is the original with subtitles; it has to be the cleaned video"]
    return errs


def _put(show, ep, name, text):
    p = _local(ep, name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    if storage.configured():
        storage.put_bytes(storage.input_key(show, ep, KIND, name), text.encode("utf-8"), "application/json")


def _get(show, ep, name):
    p = _local(ep, name)
    if p.is_file():
        return p.read_text(encoding="utf-8")
    if storage.configured():
        key = storage.input_key(show, ep, KIND, name)
        if storage.head(key):
            return storage.get_bytes(key).decode("utf-8")
    return None


def save(show, ep, geo, video_name):
    """Keep the data with the episode and put it in the work folder: the next render is the cleaned-source one."""
    work = Path(ep["work_dir"])
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as t:
        g = Path(t) / DATA
        g.write_text(json.dumps({**geo, "for_video": Path(video_name).name}), encoding="utf-8")
        dest = adaptive.attach_cleanup_geometry(work, g)
    _put(show, ep, DATA, dest.read_text(encoding="utf-8"))


def restore(show, ep):
    """The work folder's copy, brought back after a new run or on another box. -> True when the episode has one."""
    p = Path(ep["work_dir"]) / DATA
    if p.is_file():
        return True
    text = _get(show, ep, DATA)
    if text is None:
        return False
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return True


def drop(show, ep):
    for name in (DATA, NOTE):
        _local(ep, name).unlink(missing_ok=True)
        (Path(ep["work_dir"]) / name).unlink(missing_ok=True)
        if storage.configured():
            for key in (storage.input_key(show, ep, KIND, name), storage.work_key(show, ep, name)):
                if storage.head(key):
                    storage.delete(key)


def note(show, ep):
    try:
        return json.loads(_get(show, ep, NOTE) or "{}")
    except ValueError:
        return {}


def save_note(show, ep, value):
    _put(show, ep, NOTE, json.dumps(value))
