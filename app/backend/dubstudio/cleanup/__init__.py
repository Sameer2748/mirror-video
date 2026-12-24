"""Optional MiniMax cleanup + geometry-aware final subs.

Shows with profile.source_cleaned False keep the existing Mirro path.
When True, matching is unchanged; final `subs` uses cleanup geometry.
"""
SCHEMA_VERSION = "1.0"
ZOOM_CAP = 1.18
# Zoom only when the repaired area is taller than this share of the picture, and then only until this share is left; the box
# covers the rest (owner, 2026-12-24). Measured on 10 episodes of our own cleaning: one line 9%, two 13%, three 16%, four 23%.
# A cleaning-data file can carry its own "zoom_limit": BTR FR 61-115 were cleaned around the subtitle too (22-33%).
ZOOM_LIMIT = 0.20
