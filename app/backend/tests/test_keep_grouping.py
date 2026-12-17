from dubstudio.pipeline.keep_grouping import (
    absorb_hairline_pieces, cuts_without_hairline, grouping_takes, fit_overlapping_ms)


def test_keep_grouping_is_one_take_not_one_clip_per_library_shot():
    """EP71: 12 library shots under one grouping span must not become 12 (or 39) timeline clips."""
    segs = [
        dict(it_idx=114, it_start_ms=586930, it_end_ms=610390, us_start_ms=459760, us_end_ms=475500),
        dict(it_idx=114, it_start_ms=610390, it_end_ms=611680, us_start_ms=475500, us_end_ms=476110),
    ]
    got = grouping_takes(segs, shot=123)
    assert len(got) == 1
    assert got[0]["kept_grouping"] is True
    assert got[0]["us0"] == 459.76 and abs(got[0]["us1"] - 476.11) < 1e-6
    assert got[0]["it0"] == 586.93 and abs(got[0]["it1"] - 611.68) < 1e-6


def test_overlapping_tom_rows_become_one_forward_take():
    """EP71 IT#49–51: same Tom close-up must not rewind four times."""
    segs = [
        dict(it_idx=49, it_start_ms=282520, it_end_ms=286555, us_start_ms=237580, us_end_ms=242623),
        dict(it_idx=49, it_start_ms=286555, it_end_ms=287777, us_start_ms=240231, us_end_ms=241759),
        dict(it_idx=50, it_start_ms=287777, it_end_ms=289613, us_start_ms=241034, us_end_ms=243329),
        dict(it_idx=51, it_start_ms=289613, it_end_ms=292260, us_start_ms=242240, us_end_ms=244020),
    ]
    got = grouping_takes(segs)
    assert len(got) == 1
    assert got[0]["us0"] == 237.580
    assert abs(got[0]["us1"] - 244.020) < 1e-6
    assert abs(got[0]["it0"] - 282.520) < 1e-6
    assert abs(got[0]["it1"] - 292.260) < 1e-6
    assert fit_overlapping_ms(segs) is True
    for a, b in zip(segs, segs[1:]):
        assert b["us_start_ms"] + 1 >= a["us_end_ms"]
        assert a["us_start_ms"] <= b["us_start_ms"]


def test_hairline_own_slice_folds_into_next_own():
    """EP165 DE#92: shot 81 was 0.14 s at the head of an 11 s take."""
    pieces = [
        dict(shot=81, us0=379.1, us1=379.2, it0=508.6, it1=508.74, own=True),
        dict(shot=82, us0=379.2, us1=382.17, it0=508.74, it1=512.83, own=True),
        dict(shot=109, us0=529.84, us1=536.64, it0=512.83, it1=519.63, own=False),
    ]
    got = absorb_hairline_pieces(pieces)
    assert len(got) == 2
    assert got[0]["own"] is True
    assert got[0]["shot"] == 82
    assert abs(got[0]["it0"] - 508.6) < 1e-6
    assert abs(got[0]["us0"] - 379.1) < 1e-6
    assert got[1]["shot"] == 109


def test_same_shot_sentence_splits_are_one_clip():
    pieces = [
        dict(shot=58, us0=251.44, us1=254.28, it0=338.70, it1=342.25, own=True),
        dict(shot=58, us0=254.28, us1=254.92, it0=342.25, it1=343.05, own=True),
        dict(shot=58, us0=254.92, us1=258.32, it0=343.05, it1=347.30, own=True),
        dict(shot=19, us0=73.12, us1=78.00, it0=347.30, it1=353.39, own=False),
    ]
    from dubstudio.pipeline.keep_grouping import absorb_hairline_pieces
    got = absorb_hairline_pieces(pieces)
    assert len(got) == 2
    assert got[0]["shot"] == 58 and abs(got[0]["it1"] - 347.30) < 1e-6


def test_sentence_bounds_cannot_emit_a_flash_clip():
    """A 0.14 s slice in a 5–6 s take must not become its own cut."""
    cuts = cuts_without_hairline(508.6, 512.83, [508.74, 510.0])
    durs = [b - a for a, b in zip(cuts, cuts[1:])]
    assert all(d >= 0.40 - 1e-6 for d in durs)
    assert 508.74 not in cuts


def test_keep_grouping_stays_two_takes_when_source_jumps():
    segs = [
        dict(it_idx=49, it_start_ms=0, it_end_ms=1000, us_start_ms=0, us_end_ms=800),
        dict(it_idx=49, it_start_ms=1000, it_end_ms=2000, us_start_ms=5000, us_end_ms=5800),
    ]
    got = grouping_takes(segs)
    assert len(got) == 2
    assert got[0]["us1"] == 0.8 and got[1]["us0"] == 5.0
