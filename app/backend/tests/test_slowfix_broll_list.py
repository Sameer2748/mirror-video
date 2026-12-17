"""Opus sees the full B-roll library; slow lip groups may take pause B-roll (Sameer EP165)."""
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "dubstudio/pipeline/slowfix_edit.py"


def test_editor_prompt_uses_complete_library_and_allows_lip_pause_broll():
    text = SRC.read_text(encoding="utf-8")
    assert "COMPLETE usable B-roll library" in text or "COMPLETE B-roll library" in text
    assert "none passed the people+place filter" not in text
    assert "riding field vs riding arena" in text
    assert "You MAY add B-roll in the pause" in text
    assert "Lip-sync / conversation groups: unused=none always" in text
    assert "SLOWFIX_REPLAN" in text
    assert "editor_broll_catalog" in text
    assert "cut to Manish" in text
    assert "EXTRA PERSON" in text
    assert "absorb_hairline_pieces" in text
    assert "strict_people=False" in text
