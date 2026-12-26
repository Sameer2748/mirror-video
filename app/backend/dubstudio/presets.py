"""Show presets = the show profile of the skill (v18), one per known show plus New."""
import copy

# The same values for EVERY show (owner, 2026-10-20); only TDMB's subtitle style differs (white strip over its
# burned-in US captions). Measured on TOLR ep24 vs the hand-made episode: whole sentences 97.9% vs 94.5% with the
# 20-word clause rule; max drift 0.5 s (WBM QC); subtitle rows of at most 7 words / 4 s.
CLAUSE_WORDS = 0          # whole sentences: no clause splitting
CLAUSE_LONG = 0
GROUP_SIZE = 7            # the lip scan runs for every show -> groups mode 1, size 7
MAX_DRIFT_MS = 500        # a picture may run at most 0.5 s from its voice inside a group
SUB_WORDS = 7             # burned-in subtitle rows: at most 7 words ...
SUB_SECONDS = 4           # ... and 4 s
FAST_THRESHOLD = 1.25     # no clip plays faster than this (owner, 2026-10-22) ...
FAST_TARGET = 1.2         # ... a faster clip is trimmed to about this speed
# Step 4C as the EP69-71 local run: Opus slow-only scene edit, then fast_trim (no groups --trim-fast).
SCENE_EDIT = True

BASE = {
    "dub_lang": "it", "src_lang": "en", "labels": "IT,US", "dub_label": "IT",
    "episode_offset": 0,             # source episode = dub episode + offset (MVS: German N = US N+2)
    "lip": True, "clauses": CLAUSE_WORDS, "group_size": GROUP_SIZE, "max_drift_ms": MAX_DRIFT_MS,
    "transitions": False, "sub_style": "box", "render_subs": "keep", "hide_source_subs": False, "smooth_slow": True, "ending": "auto",
    "translate_to": "en", "output_dir": "output/ep{N}",
    "file_prefix": "{SHOW}_EP{N}_{D}", "mapping_name": "{show}_ep{N}_{d}_{s}_mapping.xlsx",
    "flags": {"slow": 0.67, "slow_red": 0.5, "fast": 1.5, "fast_red": 2.0, "drift_ms": 500, "short_ms": 500, "blur": 0.25},
}

PRESETS = {
    "TDMB": dict(BASE, name="TDMB (Italian dub vs US)", labels="IT,US", src_lang="en",
                 sub_style="strip", mapping_name="ep{N}_it_us_mapping.xlsx"),
    "TOLR": dict(BASE, name="TOLR (Italian dub vs German)", labels="IT,DE", src_lang="de", transitions=True),
    "WBM": dict(BASE, name="WBM (Italian dub vs US)", labels="IT,US", src_lang="en", output_dir="outputs/ep{N}"),
    # HIH: the US video has burned-in captions (2 lines, sometimes 1 or 3): "dynamic" = a white strip 2 caption lines tall,
    # 3 where a 3-line US caption is on screen, with Italian cards that fill it (owner, 2026-10-22). Other shows get it
    # only when the owner says so.
    "HIH": dict(BASE, name="HIH (Italian dub vs US)", labels="IT,US", src_lang="en", sub_style="dynamic"),
    # TGS: German dub of the US show. Burned-in US captions are hidden by hide_source_subs;
    # overlay style is chosen per show (box / strip / dynamic), not locked.
    "TGS": dict(BASE, name="TGS (German dub vs US)", labels="DE,US", dub_label="DE", dub_lang="de", src_lang="en",
                hide_source_subs=True),
    "IMTS": dict(BASE, name="IMTS (German dub vs US)", labels="DE,US", dub_label="DE", dub_lang="de", src_lang="en"),
    "NEW": dict(BASE, name="New show"),
}


# Whisper / Google want ISO codes in lowercase. A new show often stores the on-screen label (IT, FR, US).
_ASR_ALIAS = {
    "us": "en", "uk": "en", "en-us": "en", "en-gb": "en",
    "deu": "de", "ger": "de", "fra": "fr", "fre": "fr", "ita": "it",
    "spa": "es", "por": "pt", "jpn": "ja", "jp": "ja", "kor": "ko",
    "chi": "zh", "cmn": "zh", "zho": "zh",
}


def asr_lang(code, default="en"):
    """`IT` / `FR` / `US` -> `it` / `fr` / `en`. Empty -> default."""
    raw = str(code or "").strip()
    if not raw:
        return default
    s = raw.lower().replace("_", "-")
    return _ASR_ALIAS.get(s, s.split("-")[0]) or default


# File-name initials (IT, US, JA) vs Whisper codes. English defaults to US (TDMB/HIH).
# Dropdown on New show: `{asr} ({region})`. Labels = dub,source from these ids.
LANGS = (
    ("IT", "it", "Italy"),
    ("US", "en", "United States"),
    ("UK", "en", "United Kingdom"),
    ("DE", "de", "Germany"),
    ("FR", "fr", "France"),
    ("JA", "ja", "Japan"),
    ("ES", "es", "Spain"),
    ("PT", "pt", "Portugal"),
    ("BR", "pt", "Brazil"),
    ("HI", "hi", "India"),
    ("KO", "ko", "Korea"),
    ("ZH", "zh", "China"),
    ("AR", "ar", "Arabic"),
    ("NL", "nl", "Netherlands"),
    ("PL", "pl", "Poland"),
    ("TR", "tr", "Turkey"),
    ("RU", "ru", "Russia"),
)
_FILE_LABEL = {asr: lab for lab, asr, _ in LANGS if asr not in ("en", "pt")}
_FILE_LABEL["en"] = "US"
_FILE_LABEL["pt"] = "PT"
_LANG_BY_ID = {lab: (asr, region) for lab, asr, region in LANGS}


def file_label(code, default="US"):
    """Whisper `ja` / `it` / `en` -> file-name `JA` / `IT` / `US`."""
    asr = asr_lang(code, "")
    if not asr:
        return default
    if asr.upper() in _LANG_BY_ID:
        return asr.upper()
    return _FILE_LABEL.get(asr, asr.upper()[:2] or default)


def labels_from_langs(dub_lang, src_lang, labels=None):
    """`ja` + `en` -> `JA,US`. Keep `IT,UK` when source is still English."""
    d, s = asr_lang(dub_lang, "it"), asr_lang(src_lang, "en")
    parts = [p.strip().upper() for p in str(labels or "").split(",") if p.strip()]
    if len(parts) >= 2 and parts[0] in _LANG_BY_ID and parts[1] in _LANG_BY_ID:
        if _LANG_BY_ID[parts[0]][0] == d and _LANG_BY_ID[parts[1]][0] == s:
            return f"{parts[0]},{parts[1]}"
    return f"{file_label(d, 'IT')},{file_label(s, 'US')}"


def normalize_profile_langs(prof):
    """Keep file-name labels as typed; store Whisper languages in lowercase."""
    if not prof:
        return prof
    if "dub_lang" in prof:
        prof["dub_lang"] = asr_lang(prof.get("dub_lang"), "it")
    if "src_lang" in prof:
        prof["src_lang"] = asr_lang(prof.get("src_lang"), "en")
    if "translate_to" in prof:
        prof["translate_to"] = asr_lang(prof.get("translate_to"), "en")
    if "dub_lang" in prof or "src_lang" in prof or "labels" in prof:
        dub = prof.get("dub_lang") or "it"
        src = prof.get("src_lang") or "en"
        prof["labels"] = labels_from_langs(dub, src, prof.get("labels"))
        prof["dub_label"] = prof["labels"].split(",")[0]
        # labels IT,UK -> src is still en
        dlab, slab = prof["labels"].split(",")
        if dlab in _LANG_BY_ID:
            prof["dub_lang"] = _LANG_BY_ID[dlab][0]
        if slab in _LANG_BY_ID:
            prof["src_lang"] = _LANG_BY_ID[slab][0]
    return prof


def src_tag(prof):
    """The language part of the source's file names. A dub in the source's own language (TRA DE-DE, a rework) needs another
    one than the dub: with DE on both sides the source's subtitles were written over the dub's (26 Dec 2026)."""
    src = asr_lang((prof or {}).get("src_lang"), "en").upper()
    dub = str((prof or {}).get("dub_label") or str((prof or {}).get("labels") or "IT,US").split(",")[0]).strip().upper()
    return f"{src}_SRC" if src == dub else src


def shown_labels(prof, default="IT,US"):
    """[dub, source] as the pages show them; "DE", "DE SRC" when both are the same."""
    two = [x.strip() for x in str((prof or {}).get("labels") or default).split(",")] + [""]
    return [two[0], f"{two[1]} SRC" if two[0].upper() == two[1].upper() else two[1]]


def clause_mode(prof):
    """Every show: whole sentences (owner, 2026-10-20; was clauses only for sentences of 20+ words).
    -> (clause words, long-sentence words); (0, 0) = no splitting."""
    return CLAUSE_WORDS, CLAUSE_LONG


def preset(name):
    p = PRESETS.get(name.upper(), PRESETS["NEW"])
    return copy.deepcopy(p)


def names(show_code, number, profile):
    """Output file names of an episode, the skill's naming pattern."""
    from . import epslot
    d_label = profile.get("dub_label") or profile["labels"].split(",")[0]
    dl, sl = (x.lower() for x in profile["labels"].split(","))
    pre = profile["file_prefix"].format(SHOW=show_code.upper(), N=epslot.file_n(number), D=d_label)
    return {
        "clean": f"{pre}_final_clean.mp4",
        "dub_subs": f"{pre}_final_{dl}_subs.mp4",
        "en_subs": f"{pre}_final_en_subs.mp4",
        "en_srt": f"{pre}_english_google.srt",
        "mapping": profile["mapping_name"].format(show=show_code.lower(), N=epslot.file_n(number), d=dl, s=sl),
    }
