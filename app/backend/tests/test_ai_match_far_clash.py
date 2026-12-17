"""Claude leftover: far shared source → ask the jumper, show nearby best scores."""
from dubstudio.pipeline import ai_match as am


def _prep():
    # D5 Case A stole S153; D174 DP owns it. Neighbour of D5 is S4 (gift).
    n_src = 160
    sim5 = [0.1] * n_src
    sim5[4] = 0.534
    sim5[5] = 0.21
    sim5[153] = 0.627
    src = [{"text": f"S{i}"} for i in range(n_src)]
    src[4]["text"] = "This century-old tea is worth $500,000, and is my birthday gift to you."
    src[153]["text"] = "The password is your birthday."
    return {
        "dub": [{"text": "x"} for _ in range(175)],
        "src": src,
        "auto": {
            "4": {"src": 4, "kind": "DP match"},
            "5": {"src": 153, "kind": "Case A reuse"},
            "6": {"src": 5, "kind": "DP match"},
            "173": {"src": 152, "kind": "DP match"},
            "174": {"src": 153, "kind": "DP match"},
        },
        "sim": [[0.1] * n_src for _ in range(175)],
    }


def test_clash_jumper_is_the_early_case_a_not_the_later_dp():
    p = _prep()
    p["sim"][5] = p["sim"][5]  # placeholder
    assert am.clash_jumper(5, 174, p) == 5


def test_near_src_hint_lists_the_gift_line_for_the_jumper():
    p = _prep()
    sim5 = [0.1] * 160
    sim5[4] = 0.534
    sim5[153] = 0.627
    p["sim"][5] = sim5
    hint = am.near_src_hint(p, 5, 174)
    assert "D174" in hint
    assert "birthday gift" in hint
    assert "Do NOT keep that far source" in hint
    # gift S4 is in the local list even if password scored higher globally
    assert "S4" in hint


def test_thoughts_and_orders_group_with_neighbour_not_gap():
    """Old Step-2 read: added thoughts/orders use neighbour footage; only a real extra event is a gap."""
    assert "belong to the beat around them" in am.RULES
    assert "Never write \"gap\" for a thought" in am.RULES
    assert "Declare a genuine gap only after all of this finds nothing (that is rare)" in am.RULES
    assert "Never give it a neighbour's footage and never group it" not in am.RULES
    assert "short reaction, thought or order inside that moment" in am.SECOND
    assert "Never gap a thought" in am.SECOND
    assert "never a neighbour's footage" not in am.SECOND


def test_attach_thought_gaps_uses_matched_neighbour():
    """Same as Italy n-1/n+1: a gap between matched rows takes the neighbour, including an added event."""
    p = {
        "dub": [{"text": f"d{i}"} for i in range(5)],
        "src": [{"text": f"s{i}"} for i in range(5)],
        "auto": {"0": {"src": 0}, "2": {"src": 2}},
    }
    D = {
        "groups": [],
        "assign": {"2": {"src": 2, "reason": "x"}},
        "confirm": {},
        "repeat": {},
        "gap": {
            "1": "AI: 'Era assurdo' is an added interjection.",
            "3": "The dog running off is an added event. No source line carries it.",
        },
        "unused_notes": {},
    }
    moved = am.attach_thought_gaps(p, D, log=lambda *_: None)
    assert moved == [1, 3]
    assert "1" not in D["gap"] and "3" not in D["gap"]
    assert D["assign"]["1"]["src"] == 0
    assert D["assign"]["3"]["src"] == 2


def test_gap_without_neighbour_stays_not_found():
    p = {
        "dub": [{"text": "only gap"}],
        "src": [{"text": "s0"}],
        "auto": {},
    }
    D = {"groups": [], "assign": {}, "confirm": {}, "repeat": {}, "gap": {"0": "nothing nearby"}, "unused_notes": {}}
    assert am.attach_thought_gaps(p, D, log=lambda *_: None) == []
    assert "0" in D["gap"]
