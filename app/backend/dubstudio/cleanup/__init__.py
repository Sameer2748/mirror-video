"""Optional MiniMax cleanup + geometry-aware final subs.

Shows with profile.source_cleaned False keep the existing Mirro path.
When True, matching is unchanged; final `subs` uses cleanup geometry.
"""
SCHEMA_VERSION = "1.0"
ZOOM_CAP = 1.18
# Zoom only when the repaired area is too tall for a box (owner, 2026-12-24). BTR FR 61: one source line 22% of the picture's
# height, two lines 28-30%, three lines 33% and more. Above ZOOM_ABOVE the shot is zoomed just until ZOOM_TO is left.
ZOOM_ABOVE = 0.31
ZOOM_TO = 0.28
