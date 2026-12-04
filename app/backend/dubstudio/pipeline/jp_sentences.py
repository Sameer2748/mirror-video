"""Japanese sentence cuts from Whisper tokens (quotes, kuten, touten).

Spoken Japanese this pipeline uses (HIH EP1/EP2):

- A sentence ends at kuten / terminal: 。 ． ｡ ！ ？ and ASCII ?!
  Also ASCII . when it sits on a kana/kanji mora (script-clean writes だ.
  not だ。). Not after a digit (70.5) or a Latin letter (Mr.).
- 、 ， are touten: a pause *inside* the same sentence. Never a cut.
- ・ … 〜 ー are not sentence ends.
- 「」 is dialogue; 『』 is nested/title. Closer stays on that line:
  「…です。」  Two turns: …です」「次… is two sentences.
- Leftover opener after narration goes to the next line
  (口を開いた。「おばあさま).
- Closer then kana is narration: …です」ウィルソン夫人は…
- （） and ASCII () are parenthetical, not a sentence end
  (彼（チャーリー）は…).
- A false kuten before a continuation particle is not a cut: どこ.から
  → one sentence (から / ので / のに / けど / けれど).

Whisper glues marks onto the last mora (`る。「`, `す」「`, `ま、`, `だ.`).
Claude is only for a leftover stretch with no terminals.
"""
from __future__ import annotations

import re

TERM = set("。．｡！？!?")
COMMA = set("、，")
# Dialogue only. （） is a mid-sentence aside, not a turn.
OPEN = set("「『\"“")
CLOSE = set("」』\"”")
_TRAIL_OPEN = re.compile(r'([「『"“]+)$')
_LEAD_CLOSE = re.compile(r'^([」』"”]+)')
_GLUE_QUOTES = re.compile(r'[」』"”][「『"“]')
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
_ASCII_DOT_END = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]\.+$")
# Whisper sometimes drops a period in the middle of どこから / したので.
_CONT = re.compile(r"^(から|ので|のに|けど|けれど|けれども)")


def words_are_jp(words) -> bool:
    blob = "".join(str(w[2]) for w in (words or [])[:800])
    return len(_CJK.findall(blob)) >= 20


def _has_terminal(text: str) -> bool:
    t = (text or "").strip()
    if any(c in t for c in TERM):
        return True
    return bool(_ASCII_DOT_END.search(t))


def is_boundary_token(text: str, next_text: str = "") -> bool:
    """True when this ASR token ends a spoken sentence."""
    t = (text or "").strip()
    if not t:
        return False
    n = (next_text or "").strip()
    if n and (_CONT.match(n) or n[0] in COMMA):
        return False
    if _has_terminal(t):
        return True
    if not any(c in t for c in CLOSE):
        return False
    if _GLUE_QUOTES.search(t):
        return True
    if not n:
        return t[-1] in CLOSE
    if n[0] in OPEN:
        return True
    if n[0] not in CLOSE | TERM | COMMA | OPEN and t[-1] in CLOSE | TERM:
        return True
    return False


def punct_enough(words, min_cuts: int | None = None) -> bool:
    need = min_cuts if min_cuts is not None else (8 if len(words or []) >= 400 else 3)
    n = 0
    for i, w in enumerate(words or []):
        nxt = words[i + 1][2] if i + 1 < len(words) else ""
        if is_boundary_token(w[2], nxt):
            n += 1
            if n >= need:
                return True
    return False


def split_word_spans(words):
    """Inclusive-exclusive (a, b) spans covering every word in order."""
    n = len(words or [])
    if n == 0:
        return []
    cuts = []
    for i in range(n):
        nxt = words[i + 1][2] if i + 1 < n else ""
        if is_boundary_token(words[i][2], nxt):
            cuts.append(i + 1)
    if not cuts or cuts[-1] != n:
        cuts.append(n)
    spans, a = [], 0
    for b in cuts:
        if b > a:
            spans.append((a, b))
            a = b
    return spans


def join_cjk(tokens) -> str:
    """Space between Latin words only; kana/kanji stay glued."""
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


def _text_of(words, a, b) -> str:
    return join_cjk(w[2] for w in words[a:b]).strip()


def attach_quotes(words, spans):
    """Move a trailing 「 onto the next card and a leading 」 onto the previous."""
    if not spans:
        return []
    texts = [_text_of(words, a, b) for a, b in spans]
    for i in range(len(texts) - 1):
        m = _TRAIL_OPEN.search(texts[i])
        if m:
            texts[i] = texts[i][: m.start()].strip()
            texts[i + 1] = m.group(1) + texts[i + 1]
    for i in range(1, len(texts)):
        m = _LEAD_CLOSE.match(texts[i])
        if m:
            texts[i - 1] = texts[i - 1] + m.group(1)
            texts[i] = texts[i][m.end() :].strip()
    out = []
    for (a, b), tx in zip(spans, texts):
        tx = (tx or "").strip()
        if tx:
            out.append((a, b, tx))
    return out


def merge_crumbs(words, rows, min_s=0.55, min_chars=4):
    """Stick a fragment with no terminal onto the previous card (今日は / ます。 leftovers)."""
    out = []
    for a, b, tx in rows:
        dur = float(words[b - 1][1]) - float(words[a][0])
        chars = len(re.sub(r"\s+", "", tx))
        has_term = _has_terminal(tx) or any(c in tx for c in TERM)
        if out and (not has_term) and dur < min_s and chars < min_chars:
            pa, _, _ = out[-1]
            out[-1] = (pa, b, _text_of(words, pa, b))
            continue
        out.append((a, b, tx))
    return attach_quotes(words, [(a, b) for a, b, _ in out])


def merge_continuations(words, rows):
    """Join a false kuten onto から / ので / のに (どこ.からともなく)."""
    out = []
    for a, b, tx in rows:
        if out and (_CONT.match(tx) or (tx[:1] in COMMA)):
            pa, _, _ = out[-1]
            out[-1] = (pa, b, _text_of(words, pa, b))
            continue
        out.append((a, b, tx))
    return attach_quotes(words, [(a, b) for a, b, _ in out])


def split_words(words):
    """Word list [[t0,t1,text], ...] → [(a, b, text), ...]."""
    rows = attach_quotes(words, split_word_spans(words))
    rows = merge_crumbs(words, rows)
    return merge_continuations(words, rows)


def split_jp_text(text: str) -> list[str]:
    """The same grammar on a script string (no times). Used in tests."""
    t = re.sub(r"\s+", "", text or "")
    if not t:
        return []
    parts, buf, i = [], "", 0
    while i < len(t):
        buf += t[i]
        ch, nxt = t[i], t[i + 1] if i + 1 < len(t) else ""
        rest = t[i + 1 :]
        ascii_dot = ch == "." and bool(buf) and bool(_CJK.search(buf[-1]))
        if rest and _CONT.match(rest):
            pass
        elif ch in TERM or ascii_dot:
            j = i + 1
            while j < len(t) and t[j] in CLOSE:
                buf += t[j]
                j += 1
            parts.append(buf)
            buf = ""
            i = j - 1
        elif ch in CLOSE and nxt in OPEN:
            parts.append(buf)
            buf = ""
        elif ch in CLOSE and nxt and nxt not in CLOSE | TERM | COMMA | OPEN:
            parts.append(buf)
            buf = ""
        i += 1
    if buf:
        parts.append(buf)
    return [p for p in parts if p]


def defects(texts):
    """Counts used by tests / the EP1–5 check."""
    out = {
        "n": len(texts),
        "trail_open": 0,
        "lead_close": 0,
        "glued_quotes": 0,
        "multi_kuten": 0,
        "giant": 0,
    }
    for t in texts:
        t = (t or "").strip()
        if t.endswith("「") or t.endswith("『"):
            out["trail_open"] += 1
        if t.startswith("」") or t.startswith("』"):
            out["lead_close"] += 1
        if "」「" in t or "』『" in t:
            out["glued_quotes"] += 1
        if sum(t.count(c) for c in "。！？!?") >= 2:
            out["multi_kuten"] += 1
    return out
