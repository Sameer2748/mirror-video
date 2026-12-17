"""Burned-in subtitle look. `auto` samples the video; the other ids are mask recipes."""

AUTO = "auto"
STYLES = (
    ("auto", "Auto-detect from the video"),
    ("yellow_text", "Yellow text (no box)"),
    ("white_text", "White text (no box)"),
    ("white_bg_black_text", "White background, black text"),
    ("black_bg_white_text", "Black background, white text"),
)
STYLE_IDS = {s[0] for s in STYLES if s[0] != AUTO}
ALIASES = {
    "yellow": "yellow_text",
    "white": "white_text",
    "white_card": "white_bg_black_text",
    "black_card": "black_bg_white_text",
    "yellow_subs": "yellow_text",
    "white_subs": "white_text",
    "detect": "auto",
    "automatic": "auto",
}


def normalize_style(value, *, allow_auto=False) -> str:
    raw = value if value not in (None, "") else ("auto" if allow_auto else "yellow_text")
    s = str(raw).strip().lower().replace("-", "_").replace(" ", "_")
    s = ALIASES.get(s, s)
    if s == AUTO:
        if not allow_auto:
            raise ValueError("caption style auto must be resolved against the video first")
        return AUTO
    if s not in STYLE_IDS:
        raise ValueError(f"unknown caption style {value!r}; choose one of {sorted(STYLE_IDS | ({AUTO} if allow_auto else set()))}")
    return s


def style_choices():
    return [{"id": i, "label": lab} for i, lab in STYLES]
