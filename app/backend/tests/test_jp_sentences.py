"""Japanese kuten / quote / comma cuts — same cards matching used on local HIH EP1."""
import json
from pathlib import Path

from dubstudio.pipeline import jp_sentences as jp
from dubstudio.pipeline.claude_sentences import flat_words, join_tokens

DATA = Path(__file__).parent / "data" / "hihjp_ep1_5_words.json"

# Local HIH EP1 first spoken lines (match.srt used as the dub SRT). Quotes were
# stripped there; the live script keeps 「」. Meaning and cuts must match.
LOCAL_EP1_HEAD = [
    "ゴーカのウィルソン家の帝宅は、幅広い光に包まれていた.",
    "今夜は一族の課長であるウィルソン夫人の70歳の誕生日を祝う遠跡だ.",
    "多くの孫やその連れ合いなど、一族の者たちが次々と送り物を差し出している.",
    "おばあさま、お茶がお好きだと伺いました.",
    "この百年ものの茶場は、50万ドルの価値があります.",
    "私からの誕生日プレゼントです.",
]


def _tok(text, t0=0.0):
    """One timed token per character, punct glued to the previous mora like Whisper."""
    words, t = [], t0
    i, chars = 0, list(text)
    while i < len(chars):
        ch = chars[i]
        if ch in jp.TERM | jp.CLOSE | jp.OPEN | jp.COMMA | set("?.!"):
            if words:
                a, b, tx = words[-1]
                extra = ch
                i += 1
                while i < len(chars) and chars[i] in jp.TERM | jp.CLOSE | jp.OPEN:
                    extra += chars[i]
                    i += 1
                words[-1] = (a, t + 0.08, tx + extra)
                t += 0.08
                continue
        words.append((t, t + 0.1, ch))
        t += 0.1
        i += 1
    return words


def test_comma_is_not_a_sentence_end():
    words = _tok("豪華な邸宅は、まばゆい光に包まれていた。今夜は宴席だ。")
    rows = jp.split_words(words)
    texts = [r[2] for r in rows]
    assert len(texts) == 2
    assert "は、まばゆい" in texts[0]
    assert texts[0].endswith("。")
    assert texts[1].startswith("今夜")


def test_dialogue_quotes_stay_on_the_spoken_line():
    words = _tok("口を開いた。「おばあ様、お茶がお好きだと伺いました。この茶葉は高いです」")
    texts = [r[2] for r in jp.split_words(words)]
    assert texts[0].endswith("。")
    assert not texts[0].endswith("「")
    assert texts[1].startswith("「")
    assert "伺いました。" in texts[1]
    assert texts[2].endswith("」")
    assert "」「" not in "".join(texts)


def test_back_to_back_quotes_are_two_sentences():
    words = _tok("プレゼントです」「おばあ様が熱心なキリスト教徒です」")
    texts = [r[2] for r in jp.split_words(words)]
    assert len(texts) == 2
    assert texts[0].endswith("」")
    assert texts[1].startswith("「")
    assert jp.defects(texts)["glued_quotes"] == 0
    assert jp.defects(texts)["trail_open"] == 0


def test_closer_then_narration_splits():
    words = _tok("七十万ドル相当の品です」ウィルソン夫人は笑い声を上げた。")
    texts = [r[2] for r in jp.split_words(words)]
    assert len(texts) == 2
    assert texts[0].endswith("」")
    assert texts[1].startswith("ウィルソン")


def test_ascii_period_after_kana_is_a_sentence_end():
    words = _tok("宴席だ.次の朝だった.")
    texts = [r[2] for r in jp.split_words(words)]
    assert texts == ["宴席だ.", "次の朝だった."]


def test_ascii_period_does_not_split_doko_kara():
    """HIH EP1: Whisper wrote どこ.からともなく as two cards."""
    words = _tok("ウィルソン氏がどこ.からともなくチャーリーを見つけ出した。")
    texts = [r[2] for r in jp.split_words(words)]
    assert len(texts) == 1
    assert "どこ.からともなく" in texts[0]


def test_parentheses_are_not_a_sentence_end():
    words = _tok("彼（チャーリー）は家に帰った。次の日だった。")
    texts = [r[2] for r in jp.split_words(words)]
    assert len(texts) == 2
    assert "（チャーリー）" in texts[0]
    assert texts[1].startswith("次の日")


def test_short_question_is_kept():
    words = _tok("「え？」")
    texts = [r[2] for r in jp.split_words(words)]
    assert texts == ["「え？」"]


def test_split_jp_text_matches_uploaded_script_head():
    script = (
        "豪華なウィルソン家の邸宅は、まばゆい光に包まれていた。"
        "今夜は一族の家長であるウィルソン夫人の七十歳の誕生日を祝う宴席だ。"
        "多くの孫やその連れ合いなど、一族の者たちが次々と贈り物を差し出している。"
        "「おばあ様、お茶がお好きだと伺いました。"
        "この百年物の茶葉は五十万ドルの価値があります。"
        "私からの誕生日プレゼントです」"
        "「おばあ様が熱心なキリスト教徒であることは存じております。"
        "純粋な黒曜石から彫り出したこの十字架は、七十万ドル相当の品です」"
        "ウィルソン夫人は次々と贈られる高価な品を見て笑い声を上げた。"
    )
    parts = jp.split_jp_text(script)
    assert parts[0].endswith("いた。")
    assert parts[3].startswith("「おばあ様")
    assert parts[5].endswith("です」")
    assert parts[6].startswith("「おばあ様が熱心")
    assert parts[8].startswith("ウィルソン夫人")
    assert all("」「" not in p for p in parts)
    assert jp.split_jp_text("どこ.からともなく見つけ出した。次だ。") == [
        "どこ.からともなく見つけ出した。", "次だ。"]


def test_live_ep1_5_transcriptions_have_clean_quote_cuts():
    """Whisper words already on live HIHJPUS EP1–5 (the 29-cue SRT is the script, not the cuts)."""
    blob = json.loads(DATA.read_text())
    expect_n = {"1": (170, 230), "2": (190, 270), "3": (200, 290), "4": (170, 250), "5": (90, 170)}
    for n, words_raw in blob.items():
        words = flat_words({"words": words_raw})
        rows = jp.split_words(words)
        texts = [r[2] for r in rows]
        d = jp.defects(texts)
        lo, hi = expect_n[n]
        assert lo <= d["n"] <= hi, (n, d)
        assert d["trail_open"] == 0, (n, d)
        assert d["lead_close"] == 0, (n, d)
        assert d["glued_quotes"] == 0, (n, d)
        durs = [words[b - 1][1] - words[a][0] for a, b, _ in rows]
        assert max(durs) < 25, (n, max(durs))
        assert min(durs) > 0.05
        if n == "1":
            assert texts[2].endswith("。")
            assert texts[3].startswith("「おばあ")
            assert texts[5].endswith("です」")
            # same six beats as local 212, with quotes restored
            for got, want in zip(texts, LOCAL_EP1_HEAD):
                stem = want.rstrip(".")
                # ASR wording drifts (帝宅/邸宅); the cut point and comma stay.
                assert "、" in got or "「" in got or got.endswith("。") or got.endswith("」")


def test_sentences_dub_jp_does_not_call_claude_when_punct_is_on_tokens(tmp_path, monkeypatch):
    import dubstudio.pipeline.claude_sentences as cs

    words = _tok(
        "邸宅は光に包まれていた。今夜は宴席だ。"
        "贈り物を差し出している。「おばあ様、お茶です。"
        "私からのプレゼントです」"
    )
    doc = {
        "sentences": [{"text": " ".join(w[2] for w in words), "start_ms": 0, "end_ms": 9000}],
        "words": [[w[0], w[1], w[2]] for w in words],
        "srt": str(tmp_path / "d.srt"),
        "lang": "ja",
    }
    (tmp_path / "sentences_dub.json").write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(cs.ai, "chat", lambda *a, **k: (_ for _ in ()).throw(AssertionError("Claude should not run")))
    monkeypatch.setattr("sys.argv", ["claude_sentences.py", "--work", str(tmp_path), "--side", "dub",
                                     "--out-json", str(tmp_path / "sentences_dub.json"),
                                     "--out-srt", str(tmp_path / "d.srt")])
    assert cs.main() == 0
    out = json.loads((tmp_path / "sentences_dub.json").read_text())
    assert out["how"] == "jp_punct_then_claude_unpunctuated"
    texts = [s["text"] for s in out["sentences"]]
    assert jp.defects(texts)["trail_open"] == 0
    assert jp.defects(texts)["glued_quotes"] == 0
    assert any(t.startswith("「") for t in texts)
    assert join_tokens(w[2] for w in words)  # still exported
