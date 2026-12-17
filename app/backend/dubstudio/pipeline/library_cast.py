"""Build a complete episode CAST with Claude (names from both scripts, looks from frames).

The old library pass sampled ~14 frames and English narration only, so late named roles
(Elias / Ellis, Jake, Ida) never got a canonical name. Who-call then had to map them onto
whoever was already in CAST (Frankie). Sameer, EP165.
"""


def frame_sample_indexes(n_shots, target=24, tail=8):
    """Spread samples across the episode and always keep the last `tail` shots.

    Named walk-ons often arrive in the last minutes. Even spacing of 14 frames missed them.
    """
    n = int(n_shots or 0)
    if n <= 0:
        return []
    tail = min(int(tail), n)
    target = max(int(target), tail)
    mid_n = max(0, min(n - tail, target - tail))
    step = max(1, n // max(mid_n, 1)) if mid_n else n
    head = list(range(0, n - tail, step))[:mid_n] if mid_n else []
    last = list(range(n - tail, n))
    out, seen = [], set()
    for i in head + last:
        if 0 <= i < n and i not in seen:
            seen.add(i)
            out.append(i)
    return out


def script_blob(src_sentences, dub_sentences, limit=24000):
    src = " ".join((s.get("text") or "") for s in (src_sentences or [])).strip()
    dub = " ".join((s.get("text") or "") for s in (dub_sentences or [])).strip()
    blob = "SOURCE (English) narration:\n" + (src or "(none)") + "\n\nDUB narration:\n" + (dub or "(none)")
    if len(blob) > limit:
        blob = blob[:limit] + "\n…"
    return blob


CAST_PROMPT = """You are building the CAST LIST for one dubbed drama episode. Every person who appears
ON SCREEN or is NAMED in either script must have one canonical name.

Rules:
- Read the WHOLE source narration AND the whole dub. Named roles in the last minute still count
  (Elias / Ellis, Jake, Ida / Eila, a named horse, …). Do not stop after the opening scene.
- Canonical name: the name we will use everywhere. If source and dub disagree (Ellis Olson vs
  Elias Oliver, Eila vs Ida, Francis vs Frankie), pick one name and put the rest in also_called.
- Include silent on-screen characters who are clearly a role (not a blurry extra). A never-named
  crowd can be one group entry.
- A named animal that is a character goes in cast.
- look: hair, clothes, age, anything that tells them apart on a freeze-frame.
- places: story places in episode order (short names).

Answer only JSON:
{"cast": [{"name": "...", "also_called": ["..."], "look": "..."}], "places": ["..."]}
"""


def build_cast_content(src_sentences, dub_sentences, frame_items=None):
    """Claude content list: text prompt + optional {label, data_url} frames."""
    content = [{"type": "text", "text": CAST_PROMPT + "\n\n" + script_blob(src_sentences, dub_sentences)}]
    for item in frame_items or []:
        content.append({"type": "text", "text": item["label"]})
        content.append({"type": "image_url", "image_url": {"url": item["data_url"]}})
    return content


def stray_people(shots, cast_doc):
    """Shot people labels that are not an exact cast name or alias."""
    known = {n.lower() for n in expand_cast_names(cast_doc)}
    out, seen = [], set()
    for s in shots or []:
        for p in s.get("people") or []:
            t = (p or "").strip()
            if not t or t.lower() in known or t.lower() in seen:
                continue
            seen.add(t.lower())
            out.append(t)
    return out


COMPLETE_PROMPT = """Here is a CAST list and the people-strings Claude wrote on individual shots.
Some shot labels are descriptions instead of a cast name (e.g. 'Man in a black riding helmet',
'Ellis Olson', 'man in brown tweed (Jake)'). Map each stray string to a canonical cast name, or
ADD a new cast entry when it is a real named role that was missing.

Keep also_called for dub/source aliases. Do not map a distinct person onto another lead
(Elias/Ellis is not Frankie; Jake is not Frankie).

Answer only JSON:
{"cast": [{"name": "...", "also_called": ["..."], "look": "..."}],
 "map": {"<stray string exactly>": "<canonical name>"}}
"""


def complete_cast_content(cast_doc, stray, src_sentences=None, dub_sentences=None):
    names = []
    for c in (cast_doc or {}).get("cast") or []:
        alias = ", ".join(c.get("also_called") or []) or "-"
        names.append(f"- {c.get('name')}: also {alias}. look: {c.get('look') or ''}")
    body = "Current cast:\n" + ("\n".join(names) or "(empty)")
    body += "\n\nStray shot labels:\n" + ("\n".join(f"- {s}" for s in stray) or "(none)")
    if src_sentences or dub_sentences:
        body += "\n\n" + script_blob(src_sentences, dub_sentences, limit=12000)
    return [{"type": "text", "text": COMPLETE_PROMPT + "\n\n" + body}]


def expand_cast_names(cast_doc):
    """Canonical names plus aliases, for matching face-map / who-call labels."""
    out = []
    for c in (cast_doc or {}).get("cast") or []:
        for n in [c.get("name"), *(c.get("also_called") or [])]:
            n = (n or "").strip()
            if n and n not in out:
                out.append(n)
    return out


def who_cast_lines(cast_doc):
    """Lines for the who-call prompt: canonical name, aliases in parentheses."""
    lines = []
    for c in (cast_doc or {}).get("cast") or []:
        name = (c.get("name") or "").strip()
        if not name:
            continue
        alias = [a for a in (c.get("also_called") or []) if a and a != name]
        extra = f" (also called {', '.join(alias)})" if alias else ""
        lines.append(f"{name}{extra}")
    return lines


def apply_people_map(shots, mapping):
    """Rewrite shot people through {stray -> canonical}."""
    mapping = {str(k): v for k, v in (mapping or {}).items() if v}
    out = []
    for s in shots or []:
        row = dict(s)
        people = []
        for p in row.get("people") or []:
            n = mapping.get(p, p)
            if n and n not in people:
                people.append(n)
        row["people"] = people
        out.append(row)
    return out
