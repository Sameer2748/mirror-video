"""Cleanup tables. Prefixed cleanup_ so existing Dub Studio tables stay as they are."""

TABLES = (
    """CREATE TABLE IF NOT EXISTS cleanup_settings (
      key TEXT PRIMARY KEY, value TEXT)""",
    """CREATE TABLE IF NOT EXISTS cleanup_batches (
      id INTEGER PRIMARY KEY, owner_id INTEGER, show_code TEXT, import_hash TEXT,
      destination TEXT, policy TEXT, state TEXT NOT NULL DEFAULT 'imported',
      budget_usd REAL, created REAL, started REAL, ended REAL)""",
    """CREATE TABLE IF NOT EXISTS cleanup_episodes (
      id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL,
      show_code TEXT NOT NULL, number INTEGER NOT NULL, workflow TEXT NOT NULL DEFAULT 'motion',
      language TEXT, video_url TEXT, srt_url TEXT, fingerprint TEXT,
      profile_id TEXT, state TEXT NOT NULL DEFAULT 'IMPORTED',
      reason TEXT, progress REAL DEFAULT 0, message TEXT,
      cleaned_key TEXT, geometry_key TEXT, qc_key TEXT, mask_key TEXT,
      hits INTEGER, cue_count INTEGER, frames_checked INTEGER, flags INTEGER,
      priority INTEGER DEFAULT 100, created REAL, updated REAL)""",
    """CREATE TABLE IF NOT EXISTS cleanup_reviews (
      id INTEGER PRIMARY KEY, episode_id INTEGER NOT NULL, cue_or_frame TEXT,
      reason TEXT, preview_uri TEXT, mask_version INTEGER, decision TEXT,
      operator TEXT, decided REAL, created REAL)""",
    """CREATE TABLE IF NOT EXISTS cleanup_events (
      id INTEGER PRIMARY KEY, ts REAL, batch_id INTEGER, episode_id INTEGER,
      type TEXT, payload TEXT)""",
)

INDEXES = (
    "CREATE INDEX IF NOT EXISTS ix_cleanup_ep_batch ON cleanup_episodes(batch_id, state)",
    "CREATE INDEX IF NOT EXISTS ix_cleanup_ep_fp ON cleanup_episodes(fingerprint)",
    "CREATE INDEX IF NOT EXISTS ix_cleanup_events_batch ON cleanup_events(batch_id, id)",
)


def _pg(sql):
    sql = sql.replace("INTEGER PRIMARY KEY", "BIGSERIAL PRIMARY KEY")
    sql = sql.replace("INTEGER NOT NULL", "BIGINT NOT NULL")
    sql = sql.replace("INTEGER DEFAULT", "BIGINT DEFAULT")
    sql = sql.replace("INTEGER,", "BIGINT,")
    sql = sql.replace("REAL", "DOUBLE PRECISION")
    return sql


# Older cleanup-platform libraries created this table without progress/message/R2 keys.
_EP_COLUMNS = (
    ("language", "TEXT"),
    ("video_url", "TEXT"),
    ("srt_url", "TEXT"),
    ("fingerprint", "TEXT"),
    ("profile_id", "TEXT"),
    ("progress", "REAL DEFAULT 0"),
    ("message", "TEXT"),
    ("cleaned_key", "TEXT"),
    ("geometry_key", "TEXT"),
    ("qc_key", "TEXT"),
    ("mask_key", "TEXT"),
    ("hits", "INTEGER"),
    ("cue_count", "INTEGER"),
    ("frames_checked", "INTEGER"),
    ("flags", "INTEGER"),
    ("priority", "INTEGER DEFAULT 100"),
    ("created", "REAL"),
    ("updated", "REAL"),
    ("caption_style", "TEXT"),
    ("job", "TEXT"),
)


def ensure(db):
    pg = getattr(db, "kind", "sqlite") != "sqlite"
    for sql in TABLES:
        db.ex(_pg(sql) if pg else sql)
    for col, decl in _EP_COLUMNS:
        try:
            db.ex(f"ALTER TABLE cleanup_episodes ADD COLUMN {col} {_pg(decl) if pg else decl}")
        except Exception:
            pass
    for sql in INDEXES:
        try:
            db.ex(_pg(sql) if pg else sql)
        except Exception:
            pass
