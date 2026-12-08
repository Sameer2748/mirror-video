"""Case A stays in story order: from the last match, only the next few source lines."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline_tools"))
import dubstitch as D


def test_near_window_is_wider_than_n_minus_1_n_n_plus_1():
    assert D.case_a_near_window(4, 171) == (2, 9)
    assert D.case_a_near_window(0, 10) == (0, 5)
    assert D.case_a_near_window(4, 171, back=0, fwd=D.CASE_A_FWD) == (4, 13)


def _sim(n=16, m=16, gap_i=5, far=15, near=4, far_score=0.63, near_score=0.53, extra_far=None):
    sim = [[0.15] * m for _ in range(n)]
    for i in range(n):
        if i == gap_i:
            continue
        sim[i][min(i, m - 1)] = 0.92
    sim[gap_i][near] = near_score
    sim[gap_i][far] = far_score
    if extra_far is not None:
        sim[gap_i][extra_far] = 0.58
    return sim


def test_case_a_takes_nearest_forward_not_a_far_higher_score():
    """GODSEEDDEUS 118: 'Was ist los?' must not jump to a later 'What?'."""
    sim = _sim(n=8, m=20, gap_i=5, far=18, near=4, far_score=0.70, near_score=0.53)
    auto = D.auto_match(sim)
    assert auto[4]["kind"] == "DP match"
    assert auto[5]["kind"] == "Case A reuse" and auto[5]["src"] == 4
    assert auto[5]["src"] != 18


def test_case_a_may_skip_a_few_unused_source_lines_ahead():
    sim = _sim(n=8, m=20, gap_i=5, far=9, near=4, far_score=0.70, near_score=0.53)
    auto = D.auto_match(sim)
    assert auto[5]["kind"] == "Case A reuse" and auto[5]["src"] == 9


def test_case_a_never_picks_an_earlier_source_than_the_last_match():
    sim = _sim(n=10, m=20, gap_i=5, far=1, near=6, far_score=0.85, near_score=0.55)
    auto = D.auto_match(sim)
    assert auto[4]["src"] == 4
    assert auto[5]["src"] >= 4


def test_far_shared_source_keeps_the_home_dp_and_nearest_score_for_the_jumper():
    """D5 Case A stole S15; D15 DP owns S15. Keep D15, D5 goes to nearest local (S4)."""
    sim = _sim()
    auto = D.auto_match(sim)
    assert auto[15]["kind"] == "DP match" and auto[15]["src"] == 15
    assert 5 not in auto or auto[5]["src"] != 15


def test_dp_1_1_path_unchanged_when_every_row_matches():
    n = 6
    sim = [[0.12] * n for _ in range(n)]
    for i in range(n):
        sim[i][i] = 0.9
    auto = D.auto_match(sim)
    assert all(auto[i]["kind"] == "DP match" and auto[i]["src"] == i for i in range(n))
