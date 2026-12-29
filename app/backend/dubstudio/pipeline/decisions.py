"""Step 2 inputs without the editor UI (milestone 1): import a decisions.json or a spec.py (the skill's mkdec
format), or accept the automatic matches (Case A rows confirmed, unmatched rows marked as gaps)."""
import json, re
from pathlib import Path

# One dub row may cover a short merged beat (two source lines, maybe one unused of the same beat).
# HIH-JP-US EP1: AI full-read assigned S0–S9 to D0; overlap-gap then dropped the rest of the episode.
MAX_SRC_SPAN = 3
# Not-found rows stay gaps for the editor (review), they do not park Check matching.
MAX_GAP_SHARE = 0.35


def src_lo_hi(s):
    """Inclusive first/last source index, or (None, None)."""
    if isinstance(s, int):
        return s, s
    if isinstance(s, (list, tuple)) and len(s) >= 2:
        try:
            a, b = int(s[0]), int(s[-1])
        except (TypeError, ValueError):
            return None, None
        return (a, b) if a <= b else (b, a)
    return None, None


def clip_src_span(s, max_span=MAX_SRC_SPAN):
    """Keep a source span to at most max_span lines (HIH D18 S134–S160)."""
    a, b = src_lo_hi(s)
    if a is None:
        return s
    if b - a + 1 > max_span:
        b = a + max_span - 1
    return a if a == b else [a, b]


def full_read_too_far(cur, new_src, max_jump=3):
    """True when a full-read assign jumps more than max_jump source lines from the current match."""
    if not cur:
        return False
    n0, n1 = src_lo_hi(clip_src_span(new_src))
    if n0 is None:
        return False
    c0, c1 = cur[0], cur[1]
    return n0 > c1 + max_jump or n1 < c0 - max_jump


def gap_counts(work):
    w = Path(work)
    if not (w / "prep.json").is_file() or not (w / "decisions.json").is_file():
        return 0, 0
    p = json.loads((w / "prep.json").read_text())
    D = json.loads((w / "decisions.json").read_text())
    n = len(p.get("dub") or [])
    g = len(D.get("gap") or {})
    return g, n


def not_found_rows(work):
    """Dub rows decided as no matching footage. A first draft is not rendered while any are left."""
    try:
        D = json.loads((Path(work) / "decisions.json").read_text())
    except (OSError, ValueError):
        return []
    return sorted(int(i) for i in (D.get("gap") or {}))


def too_many_gaps(work, max_frac=MAX_GAP_SHARE):
    """Do not stop the run here.

    Missing-source half (Make the matching part): keep going and render that slice; the rest stays black.
    Rows not found in the middle: keep going, leave gaps, editor fills them, then Render.
    """
    return False


def flagged_rows(work):
    """Rows `sheet` refuses without a decision: unmatched + Case A."""
    p = json.loads((Path(work) / "prep.json").read_text())
    auto = {int(k): v for k, v in p["auto"].items()}
    unmatched = [i for i in range(len(p["dub"])) if i not in auto]
    case_a = [i for i, v in auto.items() if "Case A" in str(v.get("kind") or "")]
    return p, unmatched, sorted(case_a)


def accept_auto(work):
    p, unmatched, case_a = flagged_rows(work)
    d = {"groups": [], "assign": {}, "confirm": {str(i): "accepted automatically in Dub Studio (not read by meaning)"
                                                 for i in case_a},
         "repeat": {}, "gap": {str(i): "no automatic match (accepted automatically in Dub Studio)" for i in unmatched},
         "unused_notes": {}}
    from .story_beat import stamp_story_gaps
    stamp_story_gaps(work, d)
    (Path(work) / "decisions.json").write_text(json.dumps(d, indent=1, ensure_ascii=False))
    resolve_overlaps(work)
    return {"confirmed": len(case_a), "gaps": len(unmatched)}


def cover_flagged(work):
    """Put leftover Case A rows in confirm and leftover unmatched rows in gap. Keep existing groups/assigns.

    AI matching only rewrites flagged rows and can miss a few (HIH-JP-US EP1 DUB#170/178/193).
    `accept_auto` would wipe those groups; this only fills what `sheet` still refuses."""
    w = Path(work)
    if not (w / "prep.json").is_file():
        return []
    empty = {"groups": [], "assign": {}, "confirm": {}, "repeat": {}, "gap": {}, "unused_notes": {}}
    if not (w / "decisions.json").is_file():
        (w / "decisions.json").write_text(json.dumps(empty, indent=1, ensure_ascii=False))
    miss = missing(w)
    if not miss:
        return []
    p, unmatched, case_a = flagged_rows(w)
    D = json.loads((w / "decisions.json").read_text())
    unmatched_set = set(unmatched)
    case_a_set = set(case_a)
    for i in miss:
        if i in case_a_set:
            D.setdefault("confirm", {})[str(i)] = (
                "accepted automatically in Dub Studio (not read by meaning)")
        elif i in unmatched_set:
            D.setdefault("gap", {})[str(i)] = (
                "no automatic match (accepted automatically in Dub Studio)")
    from .story_beat import stamp_story_gaps
    stamp_story_gaps(w, D)
    spec = to_spec(p, D, "# Step 2 decisions (flagged leftovers covered)")
    from_spec(w, spec)
    return miss


def from_spec(work, spec_text):
    """The skill's mkdec.py: spec lines G/A/C/GAP/U/R checked against the row texts."""
    p = json.loads((Path(work) / "prep.json").read_text()); dub, src = p["dub"], p["src"]
    D = {"groups": [], "assign": {}, "confirm": {}, "repeat": {}, "gap": {}, "unused_notes": {}}

    def chk(lst, i, kw, lab):
        t = lst[i]["text"]
        if not keyword_in_row(kw, t):
            raise ValueError(f"{lab}{i} '{t}' lacks '{kw}'")
        return t[:30].strip()

    s0 = lambda s: s[0] if isinstance(s, list) else s
    def G(members, s, skw, why):
        s = clip_src_span(s)
        D["groups"].append({"members": [m for m, _ in members], "dub_prefixes": [chk(dub, m, k, "DUB#") for m, k in members],
                            "src": s, "src_prefix": chk(src, s0(s), skw, "SRC#"), "reason": why})
    def A(i, kw, s, skw, why):
        s = clip_src_span(s)
        D["assign"][str(i)] = {"dub_prefix": chk(dub, i, kw, "DUB#"), "src": s, "src_prefix": chk(src, s0(s), skw, "SRC#"),
                               "reason": why}
    def C(i, why): D["confirm"][str(i)] = why
    def GAP(i, kw, why): chk(dub, i, kw, "DUB#"); D["gap"][str(i)] = why
    def U(s, kw, why): chk(src, s, kw, "SRC#"); D["unused_notes"][str(s)] = why
    def R(later, earlier): D["repeat"][str(later)] = earlier
    exec(compile(spec_text, "spec.py", "exec"), {"G": G, "A": A, "C": C, "GAP": GAP, "U": U, "R": R, "__builtins__": {}})
    (Path(work) / "spec.py").write_text(spec_text)
    (Path(work) / "decisions.json").write_text(json.dumps(D, indent=1, ensure_ascii=False))
    return {k: len(v) for k, v in D.items()}


def missing(work):
    """Flagged rows still without a decision (empty = the gate opens)."""
    w = Path(work)
    if not (w / "decisions.json").exists() or not (w / "prep.json").exists():
        return None
    d = json.loads((w / "decisions.json").read_text())
    done = set(map(int, d.get("assign", {}))) | set(map(int, d.get("confirm", {}))) | set(map(int, d.get("gap", {}))) \
        | set(map(int, d.get("repeat", {}))) | {m for g in d.get("groups", []) for m in g["members"]}
    _, unmatched, case_a = flagged_rows(w)
    return sorted(i for i in unmatched + case_a if i not in done)


def _parse_sheet_log(out, returncode, counts):
    """The lines `dubstitch.py sheet` prints. The same reading on this machine and on a rented one."""
    import ast, re
    overlaps, problems = [], []
    for ln in out:
        m = re.search(r"row pairs sharing footage.*?:\s*(\[.*\])", ln)
        if m:
            try:
                overlaps = [list(x) for x in ast.literal_eval(m.group(1))]
            except Exception:
                pass
        if re.match(r"\s+DUB#\d+", ln) or "integrity check failed" in ln or "0ms rows: [" in ln and ln.strip() != "0ms rows: []":
            problems.append(ln.strip())
    if returncode != 0 and not problems and not overlaps:
        problems.append((out[-1] if out else f"sheet exit code {returncode}").strip())
    for a, b, ms in overlaps:
        problems.append(f"rows {a} and {b} show the same source footage ({ms} ms overlap)")
    return {"ok": returncode == 0 and not problems, "problems": problems, "overlaps": overlaps,
            "counts": counts, "log": out[-30:]}


def _scratch_for_check(work, spec_text):
    """A copy of the matching files with this spec applied. The real episode folder is not written.
    -> (scratch, counts) or (None, error result)."""
    import shutil, tempfile
    w = Path(work)
    tmp = Path(tempfile.mkdtemp(prefix="dubstudio_check_"))
    try:
        prep = w / "prep.json"
        if prep.is_file():
            shutil.copy2(prep, tmp / "prep.json")
        try:
            counts = from_spec(tmp, spec_text)
        except Exception as ex:
            shutil.rmtree(tmp, ignore_errors=True)
            return None, {"ok": False, "problems": [f"the decisions file does not read: {ex}"],
                          "overlaps": [], "counts": {}, "log": []}
        (tmp / "config.json").write_text(json.dumps({"labels": ""}), encoding="utf-8")
        (tmp / "out").mkdir()
        return tmp, counts
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def _check_on_worker(work, spec_text, labels, counts_and_scratch=None, database=None, show=None, episode=None):
    """`dubstitch.py sheet` on a rented machine. The website has no pipeline scripts, so Claude's decisions
    were refused here and the 42 rows waited for a person."""
    import shutil
    from .. import cloud
    from ..config import cfg
    scratch, counts = counts_and_scratch if counts_and_scratch else _scratch_for_check(work, spec_text)
    if scratch is None:
        return counts
    try:
        if episode is None:
            from ..main import db as get_db
            database = get_db()
            ep = database.one("SELECT * FROM episodes WHERE work_dir=?", (str(Path(work)),))
            if not ep:
                return {"ok": False, "problems": ["this episode is not in the library, so the check cannot be sent"],
                        "overlaps": [], "counts": counts, "log": []}
            show = database.one("SELECT * FROM shows WHERE id=?", (ep["show_id"],))
        ep = dict(episode or ep)
        ep["work_dir"] = str(scratch)
        ep["output_dir"] = str(scratch / "out")
        holder = scratch / "_sheet_check.py"
        holder.write_text(
            "import subprocess, sys\n"
            "p = subprocess.run(sys.argv[1:], capture_output=True, text=True)\n"
            "sys.stdout.write((p.stdout or '') + (p.stderr or ''))\n"
            "print('SHEET_RC', p.returncode)\n",
            encoding="utf-8")
        res = cloud.run_command(
            database, show, ep, "decision_check",
            [str(cfg.pipeline_python), str(holder), str(cfg.pipeline_python), str(cfg.scripts / "dubstitch.py"),
             "sheet", "--work", str(scratch), "--out", str(scratch / "check.xlsx"), "--labels", labels],
            cfg, log=lambda m: None, timeout=600)
        log = (res.get("log") or "").splitlines()
    except Exception as ex:
        return {"ok": False, "problems": [f"the check could not run: {ex}"], "overlaps": [], "counts": counts, "log": []}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    rc = 1
    kept = []
    for ln in log:
        if ln.startswith("SHEET_RC "):
            try:
                rc = int(ln.split()[1])
            except Exception:
                rc = 1
        else:
            kept.append(ln)
    return _parse_sheet_log(kept, rc, counts)


def check_spec(work, spec_text, python, scripts, labels, timeout=180):
    """Dry run: the spec's decisions go through the pipeline's own `sheet` integrity check in a scratch copy of the
    work folder (top-level prep only; nothing in the real work folder changes).
    On the website the pipeline scripts are not installed, so the same command runs on a rented machine.
    -> {"ok": bool, "problems": [str], "overlaps": [[row, row, ms]], "counts": {...}, "log": [str]}"""
    import subprocess
    script = Path(scripts) / "dubstitch.py"
    scratch, counts = _scratch_for_check(work, spec_text)
    if scratch is None:
        return counts
    if not script.is_file():
        return _check_on_worker(work, spec_text, labels, (scratch, counts))
    try:
        p = subprocess.run([str(python), str(script), "sheet", "--work", str(scratch), "--out",
                            str(scratch / "check.xlsx"), "--labels", labels], capture_output=True, text=True,
                           timeout=timeout, cwd=str(scripts))
        out = (p.stdout + "\n" + p.stderr).splitlines()
        return _parse_sheet_log(out, p.returncode, counts)
    finally:
        import shutil
        shutil.rmtree(scratch, ignore_errors=True)


def _is_cjk(text):
    return any("\u3040" <= c <= "\u30ff" or "\u3400" <= c <= "\u9fff"
               or "\uac00" <= c <= "\ud7af" or "\u0900" <= c <= "\u097f" for c in (text or ""))


def keyword_in_row(kw, text):
    """True when the spec keyword appears in the row. Latin is a substring; CJK also matches with spaces stripped.

    HIH-JP-US EP1: spec had 'ゴ ー カ' (Whisper tokens) against 'ゴーカのウィルソン…'."""
    kw, text = kw or "", text or ""
    if kw.lower() in text.lower():
        return True
    if _is_cjk(kw) or _is_cjk(text):
        return "".join(kw.split()).lower() in "".join(text.split()).lower()
    return False


def _kw(text, n=3):
    t = text or ""
    if _is_cjk(t):
        compact = "".join(t.split())
        return compact[:n] if compact else t
    w = t.split()
    return " ".join(w[:n]) if w else t


def to_spec(p, D, header="# Step 2 decisions (Dub Studio)"):
    """decisions dict -> spec.py text in the skill's G/A/C/GAP/R/U language (keywords = the first words)."""
    dub, src = p["dub"], p["src"]; q = lambda x: json.dumps(x, ensure_ascii=False)
    s0 = lambda s: s[0] if isinstance(s, list) else s
    items = []
    for g in D.get("groups", []):
        m = ",".join(f"({i},{q(_kw(dub[i]['text']))})" for i in g["members"])
        items.append((g["members"][0], f"G([{m}],{q(g['src'])},{q(_kw(src[s0(g['src'])]['text']))},{q(g.get('reason', ''))})"))
    for i, a in D.get("assign", {}).items():
        i = int(i)
        items.append((i, f"A({i},{q(_kw(dub[i]['text']))},{q(a['src'])},{q(_kw(src[s0(a['src'])]['text']))},{q(a.get('reason', ''))})"))
    for i, why in D.get("confirm", {}).items():
        items.append((int(i), f"C({int(i)},{q(why)})"))
    for i, why in D.get("gap", {}).items():
        items.append((int(i), f"GAP({int(i)},{q(_kw(dub[int(i)]['text']))},{q(why)})"))
    for i, e in D.get("repeat", {}).items():
        items.append((int(i), f"R({int(i)},{int(e)})"))
    for s, why in D.get("unused_notes", {}).items():
        items.append((10 ** 6 + int(s), f"U({int(s)},{q(_kw(src[int(s)]['text']))},{q(why)})"))
    return header + "\n" + "\n".join(t for _, t in sorted(items)) + "\n"


def join_shared(work, spec_text, overlaps, max_span=3):
    """Neighbouring rows that claim the same source footage become one group (the hand-read rule: one source
    sentence told by several dub rows = a group, its window split by dub duration). Pairs further apart than
    max_span rows are left alone. -> (new spec text, [[first, last], ...] joined, [pairs left])"""
    p = json.loads((Path(work) / "prep.json").read_text())
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "prep.json").write_text(json.dumps(p))
        from_spec(tmp, spec_text)
        D = json.loads((Path(tmp) / "decisions.json").read_text())
    auto = p["auto"]
    span = lambda s: (s[0], s[1]) if isinstance(s, list) else (s, s)
    group_of = {m: k for k, g in enumerate(D["groups"]) for m in g["members"]}

    def row_span(i):
        if i in group_of:
            return span(D["groups"][group_of[i]]["src"])
        if str(i) in D["assign"]:
            return span(D["assign"][str(i)]["src"])
        if str(i) in D["gap"] or str(i) in D["repeat"]:
            return None
        return span(auto[str(i)]["src"]) if str(i) in auto else None

    runs, left = [], []
    for a, b, _ in sorted(overlaps):
        a, b = min(a, b), max(a, b)
        if b - a > max_span:
            left.append([a, b]); continue
        runs.append([a, b])
    # merge touching runs, then grow each run to cover whole existing groups, until nothing changes
    while True:
        runs.sort(); out = []
        for r in runs:
            if out and r[0] <= out[-1][1]:
                out[-1][1] = max(out[-1][1], r[1])
            else:
                out.append(list(r))
        grew = False
        for r in out:
            for i in range(r[0], r[1] + 1):
                if i in group_of:
                    mem = D["groups"][group_of[i]]["members"]
                    if mem[0] < r[0] or mem[-1] > r[1]:
                        r[0], r[1] = min(r[0], mem[0]), max(r[1], mem[-1]); grew = True
        runs = out
        if not grew:
            break
    keep_groups = [g for g in D["groups"] if not any(r[0] <= g["members"][0] <= r[1] for r in runs)]
    new_groups = []
    for lo, hi in runs:
        spans = [s for s in (row_span(i) for i in range(lo, hi + 1)) if s]
        if not spans:
            continue
        a0, b0 = min(s[0] for s in spans), max(s[1] for s in spans)
        reasons = []
        for i in range(lo, hi + 1):
            for d in (D["assign"].pop(str(i), None), D["confirm"].pop(str(i), None), D["gap"].pop(str(i), None)):
                if isinstance(d, dict) and d.get("reason"):
                    reasons.append(d["reason"])
                elif isinstance(d, str):
                    reasons.append(d)
        for g in D["groups"]:
            if lo <= g["members"][0] <= hi and g.get("reason"):
                reasons.append(g["reason"])
        new_groups.append({"members": list(range(lo, hi + 1)), "src": a0 if a0 == b0 else [a0, b0],
                           "reason": f"joined in Dub Studio: rows {lo}-{hi} share source footage. " + " | ".join(reasons)[:400]})
    D["groups"] = sorted(keep_groups + new_groups, key=lambda g: g["members"][0])
    return to_spec(p, D), [[g["members"][0], g["members"][-1]] for g in new_groups], left


def _nrm(t):
    return re.sub(r"\s+", " ", re.sub(r"[^\w ]", "", (t or "").lower())).strip()


def _span_ms(p, D, i, seen=None):
    """Source start/end ms this dub row would play, after decisions (and automatic matches).

    Groups split the source window by dub duration, same as `dubstitch.py sheet`."""
    seen = seen or set()
    if i in seen:
        return None
    seen.add(i)
    src = p.get("src") or []
    dub = p.get("dub") or []
    auto = p.get("auto") or {}

    def window(a, b):
        if a is None or b is None or a < 0 or b >= len(src):
            return None
        return int(src[a]["start_ms"]), int(src[b]["end_ms"])

    span = lambda s: (s, s) if isinstance(s, int) else (int(s[0]), int(s[1]))
    if str(i) in (D.get("gap") or {}):
        return None
    if str(i) in (D.get("repeat") or {}):
        return _span_ms(p, D, int(D["repeat"][str(i)]), seen)
    for g in D.get("groups") or []:
        if i not in g["members"]:
            continue
        mem = g["members"]
        a0, b0 = span(g["src"])
        win = window(a0, b0)
        if not win:
            return None
        durs = [max(1, int(dub[m]["end_ms"]) - int(dub[m]["start_ms"])) for m in mem]
        tot = max(sum(durs), 1)
        cur = float(win[0])
        width = win[1] - win[0]
        for m, du in zip(mem, durs):
            s = cur
            cur += width * du / tot
            if m == i:
                end = win[1] if m == mem[-1] else cur
                return int(s), int(end)
        return win
    if str(i) in (D.get("assign") or {}):
        a, b = span(D["assign"][str(i)]["src"])
        return window(a, b)
    if str(i) in auto and auto[str(i)].get("src") is not None:
        a, b = span(auto[str(i)]["src"])
        return window(a, b)
    return None


def overlap_pairs(work):
    """Same test as `dubstitch.py sheet`: two dub rows playing overlapping source, outside documented repeats."""
    w = Path(work)
    p = json.loads((w / "prep.json").read_text())
    D = json.loads((w / "decisions.json").read_text()) if (w / "decisions.json").is_file() else {
        "groups": [], "assign": {}, "confirm": {}, "repeat": {}, "gap": {}, "unused_notes": {}}
    wins = []
    for i in range(len(p.get("dub") or [])):
        wdw = _span_ms(p, D, i)
        if wdw and wdw[1] > wdw[0]:
            wins.append((i, wdw[0], wdw[1]))
    allowed = {frozenset((int(a), int(b))) for a, b in (D.get("repeat") or {}).items()}
    ov = []
    for x in range(len(wins)):
        for y in range(x + 1, len(wins)):
            i, a0, a1 = wins[x]
            j, b0, b1 = wins[y]
            o = min(a1, b1) - max(a0, b0)
            if o > 1 and frozenset((i, j)) not in allowed:
                ov.append([i, j, o])
    return ov


def refresh_spec(work):
    """Rebuild spec.py keywords from the current sentence texts.

    After Japanese sentences_dub, prep.json has new rows but spec.py still has Whisper tokens
    from the old split (HIH-JP-US EP1: DUB#1 is a birthday line, spec still said 孤 児 院)."""
    w = Path(work)
    p = json.loads((w / "prep.json").read_text())
    if not (w / "decisions.json").is_file():
        return ""
    D = json.loads((w / "decisions.json").read_text())
    nd, ns = len(p.get("dub") or []), len(p.get("src") or [])

    def src_ok(s):
        if isinstance(s, int):
            return 0 <= s < ns
        return isinstance(s, list) and len(s) == 2 and all(isinstance(x, int) and 0 <= x < ns for x in s)

    D["assign"] = {k: v for k, v in (D.get("assign") or {}).items()
                   if k.isdigit() and 0 <= int(k) < nd and src_ok(v.get("src"))}
    D["confirm"] = {k: v for k, v in (D.get("confirm") or {}).items() if k.isdigit() and 0 <= int(k) < nd}
    D["gap"] = {k: v for k, v in (D.get("gap") or {}).items() if k.isdigit() and 0 <= int(k) < nd}
    D["repeat"] = {k: v for k, v in (D.get("repeat") or {}).items()
                   if k.isdigit() and 0 <= int(k) < nd and isinstance(v, int) and 0 <= v < nd}
    groups = []
    for g in D.get("groups") or []:
        mem = [m for m in (g.get("members") or []) if isinstance(m, int) and 0 <= m < nd]
        if len(mem) >= 2 and src_ok(g.get("src")):
            groups.append(dict(g, members=mem))
    D["groups"] = groups
    spec = to_spec(p, D, "# Step 2 decisions (keywords from current sentences)")
    (w / "spec.py").write_text(spec)
    return spec


def resolve_overlaps(work, spec=None, max_span=3):
    """Join neighbouring shared-footage rows; far pairs become documented dub repeats so sheet can run.

    AI matching only rewrites flagged rows. Automatic DP matches can still overlap (GODSEEDDEUS 114/118)."""
    w = Path(work)
    p = json.loads((w / "prep.json").read_text())
    if spec is None:
        spec = refresh_spec(w) if (w / "decisions.json").is_file() else ""
        if not spec:
            return "", [], []
    from_spec(w, spec)
    joined, repeats = [], []
    for _ in range(20):
        ov = overlap_pairs(w)
        if not ov:
            break
        near = [x for x in ov if abs(x[1] - x[0]) <= max_span]
        far = [x for x in ov if abs(x[1] - x[0]) > max_span]
        if near:
            spec, jn, _ = join_shared(w, spec, near, max_span=max_span)
            joined.extend(jn)
            from_spec(w, spec)
            continue
        D = json.loads((w / "decisions.json").read_text())
        added = False
        for a, b, _ms in far:
            later, earlier = max(a, b), min(a, b)
            if str(later) in (D.get("gap") or {}):
                continue
            same = _nrm(p["dub"][later]["text"]) in _nrm(p["dub"][earlier]["text"])
            if same and str(later) not in (D.get("repeat") or {}):
                D["repeat"][str(later)] = earlier
                repeats.append([later, earlier])
                added = True
            elif not same:
                D["assign"].pop(str(later), None)
                D["confirm"].pop(str(later), None)
                for g in D.get("groups") or []:
                    if later in g["members"]:
                        g["members"] = [m for m in g["members"] if m != later]
                D["groups"] = [g for g in D["groups"] if len(g.get("members") or []) >= 2]
                D["gap"][str(later)] = (
                    f"not found: its footage is also used by row {earlier} "
                    "(too far to group; not a dub repeat)")
                repeats.append([later, earlier])
                added = True
        if not added:
            break
        spec = to_spec(p, D, "# Step 2 decisions (shared footage joined, repeated, or gapped)")
        from_spec(w, spec)
    (w / "spec.py").write_text(spec)
    return spec, joined, repeats


def repair_shared(work):
    """Run `resolve_overlaps` only when `sheet` would refuse these decisions. -> how many pairs were clashing.

    Decisions without a clash are not touched. HIH 3/57 (29 Dec 2026): the background cover step saved rough matches
    without this repair, the machine took that copy, and every retry sent it again."""
    w = Path(work)
    if not (w / "prep.json").is_file() or not (w / "decisions.json").is_file():
        return 0
    n = len(overlap_pairs(w))
    if n:
        resolve_overlaps(w)
    return n


def alternatives(prep, n=5, rows=None):
    """{row: [[src, score], ...]}: the n source sentences closest in meaning to each flagged dub row (or `rows`),
    from the similarity table the automatic matching already computed (prep["sim"], dub x src)."""
    sim = prep.get("sim") or []
    if rows is None:
        auto = prep.get("auto", {})
        rows = [i for i in range(len(prep.get("dub", []))) if str(i) not in auto or "Case A" in auto[str(i)].get("kind", "")]
    out = {}
    for i in rows:
        if i < len(sim):
            best = sorted(range(len(sim[i])), key=lambda k: -sim[i][k])[:n]
            out[str(i)] = [[k, round(float(sim[i][k]), 3)] for k in best]
    return out
