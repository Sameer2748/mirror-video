"""Rebuild sentences from word-level times with Claude Sonnet (EP69-71 local flow).

Usage: claude_sentences.py --work W [--side src|dub] [--out-json PATH] [--out-srt PATH]
Default --side src: reads W/sentences_src.json (from `dubstitch words --side src`).
--side dub: reads W/sentences_dub.json. Latin dubs that words_dub already split are left as-is
(Japanese / CJK / danda need this; Italian/German/English dubs must not change).

Claude makes every sentence. No time cap. Punctuation first (. ? ! … 。！？ ।), then
unpunctuated paragraphs are split where the sentences actually end.
"""
import argparse, json, re, time
from pathlib import Path
import sys

def _app_dir(script):
    script = Path(script).resolve()
    for folder in (script.parents[2], Path("/opt/app")):
        pkg = folder / "dubstudio"
        if (pkg / "ai.py").is_file() or (pkg / "__init__.py").is_file():
            return folder
    return script.parents[2]

sys.path.insert(0, str(_app_dir(__file__)))
from dubstudio import ai  # noqa: E402

MODEL = "claude-sonnet-5-5"

# Titles that end with a dot are not sentence ends.
_ABBREV = re.compile(r"\b(?:Mr|Mrs|Ms|Miss|Dr|Prof|Sr|Jr|vs|etc|Inc|Ltd|St)\s*\.\s*$", re.I)
# Latin + Japanese + Hindi sentence ends (fullwidth and danda).
_SENT_PUNCT = r'[.!?…。．｡！？।॥]'
_END_PUNCT = re.compile(_SENT_PUNCT + r'["»«“”’›‹\'」』】）)\]]*\s*$')


def srt_t(ms):
    ms = int(ms)
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def flat_words(doc):
    raw = doc.get("words") or []
    out = []
    for w in raw:
        if isinstance(w, (list, tuple)) and len(w) >= 3:
            out.append([float(w[0]), float(w[1]), str(w[2])])
        elif isinstance(w, dict):
            t0 = w.get("start") if w.get("start") is not None else w.get("t0")
            t1 = w.get("end") if w.get("end") is not None else w.get("t1")
            tx = w.get("word") or w.get("text") or ""
            if t0 is None or t1 is None:
                continue
            out.append([float(t0), float(t1), str(tx).strip()])
    out.sort(key=lambda x: (x[0], x[1]))
    return out


def join_tokens(tokens):
    """Join ASR tokens: space between Latin words, no extra space between CJK/kana."""
    out = ""
    for w in tokens:
        w = (w or "").strip()
        if not w:
            continue
        if not out:
            out = w
            continue
        a, b = out[-1], w[0]
        if a.isspace() or b.isspace():
            out += w
        elif a.isascii() and a.isalnum() and b.isascii() and b.isalnum():
            out += " " + w
        else:
            out += w
    return out


def needs_paragraph_split(tx, n_words):
    """True when this card may still be several sentences (Claude decides how to cut)."""
    t = (tx or "").strip()
    if n_words < 16:
        return False
    marks = [m.start() for m in re.finditer(_SENT_PUNCT, t)]
    real = []
    for i in marks:
        if _ABBREV.search(t[:i + 1]):
            continue
        real.append(i)
    if len(real) >= 2:
        return True
    if not real:
        return True
    return False


# Kana, CJK, Hangul, and non-Latin sentence stops. Latin .!? is handled by words_dub already.
_NONLATIN_SCRIPT = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af。．｡！？।॥]")


def script_needs_claude(doc):
    """True when this side still has CJK/kana/Hangul or danda — Latin Word-split is enough otherwise."""
    parts = [(s.get("text") or "") for s in doc.get("sentences") or []]
    for w in (doc.get("words") or [])[:400]:
        if isinstance(w, (list, tuple)) and len(w) >= 3:
            parts.append(str(w[2]))
        elif isinstance(w, dict):
            parts.append(str(w.get("word") or w.get("text") or ""))
    return bool(_NONLATIN_SCRIPT.search("".join(parts)))


RULES = """You cut word-level ASR into SENTENCES for a dubbing pipeline (source or dub language).

Every sentence you emit is used as one source card. Do not leave two real sentences in one card,
and do not cut a sentence in the middle.

How to split (in this order):

1) Punctuation first. End a sentence at . ? ! … and the same marks in other scripts:
   Japanese/Chinese 。 ． ｡ ！ ？ ; Hindi/Devanagari । ॥ .
   Quotes / 」』 after the mark stay on that sentence.
   Do NOT split titles/names: "Mrs." "Mr." "Ms." "Dr." plus the name that follows.

2) Then unpunctuated paragraphs. If a stretch has no sentence punctuation but is clearly
   several sentences (new speaker, a question then an answer, a new action), split where
   those sentences end. Use the words, the language, and the pauses between them.
   No clock. No "aim N seconds". Japanese and Hindi are first-class: do not wait for a Latin period.

3) One spoken turn = one sentence. Nothing extra from the next turn, nothing missing from this one.

Keep word order. Every word index used exactly once, in order, no gaps.
Do not rewrite wording. We rebuild each sentence from the tokens; your job is the cut points.

Japanese (when you still have to cut an unpunctuated stretch):
- 、 is a comma inside the sentence. Do not end there.
- End at 。 ． ｡ ！ ？ (and ASCII ? !).
- 「…。」 is one spoken sentence; the closer 」 stays on it.
- …です」「次は… is TWO sentences (split at 」「). Never leave 「 at the end of a card
  or 」 at the start. Never emit a card that is only 今日は / ます。 / 「 .
"""


def claude_spans(words, start, end, extra, cost):
    lines = [f"{i}\t{words[i][0]:.2f}-{words[i][1]:.2f}\t{words[i][2]}" for i in range(start, end)]
    prompt = (
        RULES
        + extra
        + f"\nWord indexes {start} through {end - 1} inclusive. Cover EVERY index in that range.\n\n"
        + "\n".join(lines)
        + '\n\nAnswer ONLY JSON:\n{"sentences":[{"w0":%d,"w1":%d}]}\n'
        "w0 inclusive, w1 exclusive. text is rebuilt from those indexes." % (start, end)
    )
    t0 = time.time()
    text, usage = ai.chat(prompt, model=MODEL, max_tokens=8000, reasoning={"effort": "medium"})
    c = float((usage or {}).get("cost") or 0)
    pin, pout = int((usage or {}).get("prompt_tokens") or 0), int((usage or {}).get("completion_tokens") or 0)
    cost[0] += c
    cost[1] += pin
    cost[2] += pout
    cost[3] += 1
    print(f"claude {start}-{end} {time.time()-t0:.1f}s in {pin} out {pout} cost ${c:.4f}", flush=True)
    try:
        part = ai.extract_json(text, "sentences")["sentences"]
    except Exception:
        part = []
    out = []
    for s in part or []:
        a, b = int(s["w0"]), int(s["w1"])
        if b <= a or a < start or b > end:
            continue
        out.append((a, b, join_tokens(w[2] for w in words[a:b])))
    out.sort()
    return out


def fill_cover(spans, start, end, words):
    filled, cursor = [], start
    for a, b, tx in spans:
        if a > cursor:
            filled.append((cursor, a, join_tokens(w[2] for w in words[cursor:a])))
        if a < cursor:
            a = cursor
            if b <= a:
                continue
            tx = join_tokens(w[2] for w in words[a:b])
        filled.append((a, b, tx))
        cursor = b
    if cursor < end:
        filled.append((cursor, end, join_tokens(w[2] for w in words[cursor:end])))
    return filled


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", required=True)
    ap.add_argument("--side", choices=["src", "dub"], default="src")
    ap.add_argument("--out-json")
    ap.add_argument("--out-srt")
    args = ap.parse_args()
    W = Path(args.work)
    OUT_JSON = Path(args.out_json) if args.out_json else W / f"sentences_{args.side}.json"
    orig = ai._req
    ai._req = lambda url, body=None, timeout=120: orig(url, body=body, timeout=max(timeout, 600))
    old = json.loads(OUT_JSON.read_text()) if OUT_JSON.is_file() else {"sentences": []}
    if args.side == "dub" and not script_needs_claude(old):
        print(f"sentences_dub: no CJK/Indic script, keep words_dub splits ({len(old.get('sentences') or [])} sentences)")
        return 0
    words = flat_words(old)
    if len(words) < 8:
        print(f"sentences_{args.side}: {len(words)} words, skip Claude rebuild")
        return 0
    default_srt = W / ("src_sentences.srt" if args.side == "src" else "dub_sentences.srt")
    OUT_SRT = Path(args.out_srt) if args.out_srt else Path(old.get("srt") or default_srt)
    CHUNK, cost = 380, [0.0, 0, 0, 0]  # dollars, prompt tokens, completion tokens, calls
    from dubstudio.pipeline import jp_sentences as jp

    jp_cut = jp.words_are_jp(words) and jp.punct_enough(words)
    if jp_cut:
        filled = jp.split_words(words)
        print(f"japanese punct split {len(filled)} sentences from {len(words)} words "
              f"(Claude only for leftover unpunctuated cards)", flush=True)
    else:
        got = []
        for start in range(0, len(words), CHUNK):
            end = min(len(words), start + CHUNK)
            got.extend(claude_spans(words, start, end, "\nThis is one chunk of the episode.\n", cost))
        filled = fill_cover(got, 0, len(words), words)

    out_spans = []
    for a, b, tx in filled:
        if not needs_paragraph_split(tx, b - a):
            out_spans.append((a, b, tx))
            continue
        print(f"unpunctuated paragraph words {a}-{b} ({b - a} tokens) → Claude", flush=True)
        extra = (
            "\nThis card has no usable sentence punctuation (. ? ! … 。！？ ।), "
            "or several sentences stuck together. "
            "Split it into the real sentences inside it. Do not add or drop words.\n"
        )
        if jp_cut:
            extra += (
                "Japanese: do not split on 、. Split on 。！？. "
                "「…。」 keeps 」. …です」「次 is two sentences. No leftover 「 or 」 cards.\n"
            )
        parts = claude_spans(words, a, b, extra, cost)
        if not parts:
            out_spans.append((a, b, tx))
            continue
        out_spans.extend(fill_cover(parts, a, b, words))
    if jp_cut:
        out_spans = jp.attach_quotes(words, [(a, b) for a, b, _ in out_spans])
        out_spans = jp.merge_crumbs(words, out_spans)
        out_spans = jp.merge_continuations(words, out_spans)

    rows = []
    for i, (a, b, tx) in enumerate(out_spans):
        chunk = words[a:b]
        if not chunk:
            continue
        rows.append(dict(
            idx=i, text=tx.strip(),
            start_ms=round(chunk[0][0] * 1000), end_ms=round(chunk[-1][1] * 1000),
            srt_start_ms=round(chunk[0][0] * 1000), srt_end_ms=round(chunk[-1][1] * 1000),
            words=len(chunk), same=len(chunk), differently=0, not_heard=0,
            quote_share=0.0,
            text_type="speech" if any(x in tx for x in ('"', "“", "?", "!", "？", "！", "「")) else "narration",
        ))
    for x, y in zip(rows, rows[1:]):
        if y["start_ms"] < x["end_ms"]:
            mid = (x["end_ms"] + y["start_ms"]) // 2
            x["end_ms"] = y["start_ms"] = mid
    bak = OUT_JSON.with_name(OUT_JSON.name.replace(".json", ".before_claude.json"))
    if OUT_JSON.is_file() and not bak.is_file():
        bak.write_bytes(OUT_JSON.read_bytes())
    OUT_SRT.parent.mkdir(parents=True, exist_ok=True)
    how = "jp_punct_then_claude_unpunctuated" if jp_cut else "claude_sonnet_punct_then_paragraph"
    doc = dict(old, srt=str(OUT_SRT.resolve()), sentences=rows, how=how)
    json.dump(doc, open(OUT_JSON, "w"), indent=1, ensure_ascii=False)
    with open(OUT_SRT, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(f"{r['idx']+1}\n{srt_t(r['start_ms'])} --> {srt_t(r['end_ms'])}\n{r['text']}\n\n")
    durs = [(r["end_ms"] - r["start_ms"]) / 1000 for r in rows] or [0]
    print(f"wrote {len(rows)} sentences (was {len(old.get('sentences') or [])}) "
          f"median {sorted(durs)[len(durs)//2]:.1f}s max {max(durs):.1f}s "
          f"claude_cost ${cost[0]:.4f} in {cost[1]} out {cost[2]} calls {cost[3]}")
    usage_doc = dict(calls=cost[3], prompt_tokens=cost[1], completion_tokens=cost[2], cost=cost[0])
    json.dump(usage_doc, open(W / f"sentences_{args.side}_usage.json", "w"), indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
