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
    assert "Declare a genuine gap only after all of this finds nothing (that is rare)" in am.RULES
    assert "Never give it a neighbour's footage and never group it" not in am.RULES
    assert "short reaction, thought or order inside that moment" in am.SECOND
    assert "never a neighbour's footage" not in am.SECOND
