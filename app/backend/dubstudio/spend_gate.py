"""OpenRouter hourly cap: $150 and 40 finished episodes. Over either, the factory holds.

Sameer: matching/scene-edit storms must not keep spending. Samples of key lifetime spend
give the last-hour dollar delta; done episodes in the last hour give the episode count.
"""
import json, time
from pathlib import Path

from . import envfile
from .config import ROOT

HOUR = 3600
BANNER_SECS = 180  # red bar hides after 3 minutes; factory stay held
DEFAULT_USD = 150.0
DEFAULT_EPS = 70
HOLD_JOB_MSG = "paused: OpenRouter hour cap — Sameer, check spend before Retry"
PAUSE_JOB_MSG = "paused: Sameer turned processing off — episodes stay in the queue until Sameer turns processing on"
PAUSE_BANNER = (
    "Processing is off. Shows and episodes can still go in the queue from a sheet. "
    "OpenRouter is not spent until Sameer turns processing on."
)


def usd_cap():
    return float(envfile.number("DUBSTUDIO_OPENROUTER_USD_PER_HOUR", DEFAULT_USD))


def eps_cap():
    return int(envfile.number("DUBSTUDIO_EPS_PER_HOUR", DEFAULT_EPS))


def state_path():
    p = envfile.get("DUBSTUDIO_HOUR_GATE_PATH")
    return Path(p) if p else ROOT / "openrouter_hour.json"


def _load():
    p = state_path()
    try:
        d = json.loads(p.read_text())
        if isinstance(d, dict):
            d.setdefault("samples", [])
            d.setdefault("hold", False)
            d.setdefault("hold_since", None)
            d.setdefault("reason", None)
            d.setdefault("message", None)
            d.setdefault("hour_usd", 0.0)
            d.setdefault("hour_eps", 0)
            d.setdefault("paused", False)
            d.setdefault("paused_by", None)
            d.setdefault("paused_at", None)
            d.setdefault("pause_message", None)
            return d
    except (OSError, ValueError):
        pass
    return {"samples": [], "hold": False, "hold_since": None, "reason": None, "message": None,
            "hour_usd": 0.0, "hour_eps": 0, "paused": False, "paused_by": None, "paused_at": None,
            "pause_message": None}


def _save(d):
    p = state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d))
    tmp.replace(p)


def paused():
    return bool(_load().get("paused"))


def held():
    """True when the factory must not start work: hour cap or Manas turned processing off."""
    d = _load()
    return bool(d.get("hold") or d.get("paused"))


def block_message():
    d = _load()
    if d.get("paused"):
        return PAUSE_JOB_MSG
    if d.get("hold"):
        return d.get("message") or HOLD_JOB_MSG
    return None


def can_toggle(user):
    """Manas (live ADMIN_USERNAME) or the env owner account. Editors cannot."""
    name = (user.get("username") or "").strip().lower()
    if not name:
        return False
    if name == "manas":
        return True
    admin = (envfile.get("ADMIN_USERNAME") or "").strip().lower()
    return bool(admin) and name == admin


def _banner_message(d, now=None):
    now = time.time() if now is None else now
    if not d.get("hold"):
        return None
    hs = d.get("hold_since")
    if hs is None or now - float(hs) >= BANNER_SECS:
        return None
    return d.get("message") or None


def status(now=None):
    d = _load()
    pause = bool(d.get("paused"))
    hour_hold = bool(d.get("hold"))
    return {
        "hold": hour_hold,
        "paused": pause,
        "processing_off": hour_hold or pause,
        "hour_usd": float(d.get("hour_usd") or 0),
        "hour_eps": int(d.get("hour_eps") or 0),
        "usd_cap": usd_cap(),
        "eps_cap": eps_cap(),
        "reason": d.get("reason"),
        "message": (PAUSE_BANNER if pause else _banner_message(d, now)),
        "paused_by": d.get("paused_by") if pause else None,
    }


PAUSE_DB_KEY = "processing_paused"


def set_paused(on, by=None, db=None):
    """Manas switch: people can still sheet-queue; the factory does not process until this is off."""
    d = _load()
    on = bool(on)
    d["paused"] = on
    d["paused_by"] = (by or "manas") if on else None
    d["paused_at"] = time.time() if on else None
    d["pause_message"] = PAUSE_BANNER if on else None
    _save(d)
    if db is not None:
        _persist(db, d)
    return status()


def restore(db):
    """After a deploy the disk file is empty; keep Manas's switch from Postgres."""
    if db is None:
        return status()
    row = db.one("SELECT value FROM settings WHERE key=?", (PAUSE_DB_KEY,))
    raw = (row or {}).get("value")
    if not raw:
        return status()
    try:
        saved = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        saved = {"paused": str(raw).lower() in ("1", "true", "yes")}
    if not isinstance(saved, dict):
        saved = {"paused": bool(saved)}
    if saved.get("paused"):
        set_paused(True, by=saved.get("by"), db=None)
    else:
        d = _load()
        if d.get("paused"):
            set_paused(False, db=None)
    return status()


def _persist(db, d):
    payload = json.dumps({
        "paused": bool(d.get("paused")),
        "by": d.get("paused_by"),
        "at": d.get("paused_at"),
    })
    row = db.one("SELECT key FROM settings WHERE key=?", (PAUSE_DB_KEY,))
    if row:
        db.ex("UPDATE settings SET value=? WHERE key=?", (payload, PAUSE_DB_KEY))
    else:
        db.ex("INSERT INTO settings (key, value) VALUES (?, ?)", (PAUSE_DB_KEY, payload))


def _hour_usd(samples, now, spend):
    old = [s for s in samples if now - float(s.get("t") or 0) <= HOUR * 2]
    old.sort(key=lambda s: float(s.get("t") or 0))
    floor = now - HOUR
    base = None
    for s in old:
        if float(s.get("t") or 0) <= floor:
            base = s
        elif base is None:
            base = s
            break
        else:
            break
    if base is None:
        return 0.0
    try:
        return max(0.0, float(spend) - float(base.get("spend") or 0))
    except (TypeError, ValueError):
        return 0.0


def _hour_eps(db, now):
    if db is None:
        return 0
    since = now - HOUR
    row = db.one("SELECT COUNT(*) AS n FROM episodes WHERE status='done' AND updated >= ?", (since,))
    return int((row or {}).get("n") or 0)


def _message(hour_usd, hour_eps, why):
    return (
        f"Sameer — something is using OpenRouter too much. Check matching / scene-edit cost. "
        f"Last hour: ${hour_usd:.0f} (cap ${usd_cap():.0f}) · {hour_eps} episodes finished "
        f"(cap {eps_cap()}). Factory is on hold."
        + (f" Trigger: {why}." if why else "")
    )


def refresh(db=None, now=None, spend=None):
    """Sample lifetime spend, count finished episodes, trip or clear the hold."""
    now = time.time() if now is None else now
    if spend is None:
        try:
            from . import ai
            if ai.available():
                spend = ai.key_info(ttl=20).get("spend")
        except Exception:
            spend = None
    d = _load()
    samples = [s for s in (d.get("samples") or []) if now - float(s.get("t") or 0) <= HOUR * 2]
    if spend is not None:
        try:
            samples.append({"t": now, "spend": float(spend)})
        except (TypeError, ValueError):
            pass
    hour_usd = _hour_usd(samples, now, spend) if spend is not None else float(d.get("hour_usd") or 0)
    hour_eps = _hour_eps(db, now)
    why = None
    if hour_usd > usd_cap():
        why = f"${hour_usd:.0f} in an hour"
    elif hour_eps > eps_cap():
        why = f"{hour_eps} episodes in an hour"
    hold = bool(why)
    was = bool(d.get("hold"))
    if hold and not was:
        hold_since = now
    elif hold:
        # already on hold with no start time (live state before this field): don't keep the bar up
        hold_since = d.get("hold_since") if d.get("hold_since") is not None else now - BANNER_SECS
    else:
        hold_since = None
    d.update(samples=samples[-200:], hold=hold, hold_since=hold_since, reason=why,
             hour_usd=round(hour_usd, 2), hour_eps=hour_eps,
             message=_message(hour_usd, hour_eps, why) if hold else None,
             at=now,
             paused=bool(d.get("paused")),
             paused_by=d.get("paused_by"),
             paused_at=d.get("paused_at"),
             pause_message=d.get("pause_message") if d.get("paused") else None)
    _save(d)
    return status(now=now)
