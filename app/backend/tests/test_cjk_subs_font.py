"""Japanese box subs pick a CJK font; Latin SRTs stay on Poppins."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline_tools"))
import dubstitch
import pngsubs


def test_latin_srt_does_not_need_cjk_font(tmp_path):
    p = tmp_path / "en.srt"
    p.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello there.\n", encoding="utf-8")
    assert dubstitch.srt_needs_cjk_font(str(p)) is False


def test_find_cjk_font_prefers_shipped_noto():
    p = dubstitch.find_cjk_font(32)
    assert p and Path(p).is_file()
    assert "NotoSansJP" in Path(p).name


def test_japanese_srt_needs_cjk_font(tmp_path):
    p = tmp_path / "ja.srt"
    p.write_text("1\n00:00:00,000 --> 00:00:01,000\nおばあさま、お茶がお好きだと伺いました.\n", encoding="utf-8")
    assert dubstitch.srt_needs_cjk_font(str(p)) is True


def test_cjk_wrap_splits_characters_not_whole_sentence():
    from PIL import Image, ImageDraw, ImageFont
    font_path = dubstitch.find_cjk_font(32) or next(
        (p for p in pngsubs.FONTS if Path(p).is_file()), None)
    if not font_path:
        return
    f = ImageFont.truetype(font_path, 32)
    d = ImageDraw.Draw(Image.new("RGBA", (1080, 1080)))
    lines = pngsubs.wrap("今夜は一族の課長であるウィルソン夫人の70歳の誕生日を祝う遠跡だ.", f, 400, d)
    assert len(lines) >= 2
    assert "70" in "".join(lines)


def test_latin_wrap_still_splits_on_spaces():
    from PIL import Image, ImageDraw, ImageFont
    font_path = next((p for p in (
        str(Path(__file__).resolve().parents[1] / "frontend_dist" / "fonts" / "Poppins-Bold.ttf"),
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    ) if Path(p).is_file()), None)
    if not font_path:
        return
    f = ImageFont.truetype(font_path, 32)
    d = ImageDraw.Draw(Image.new("RGBA", (1080, 1080)))
    lines = pngsubs.wrap("Hello there my friends in this room", f, 180, d)
    assert len(lines) >= 2
    assert all(" " in ln or len(ln.split()) == 1 for ln in lines)
