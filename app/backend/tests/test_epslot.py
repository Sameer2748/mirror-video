from dubstudio import epslot, presets


def test_plain_and_parts():
    assert epslot.parse(179) == 179
    assert epslot.parse("179") == 179
    assert epslot.parse(181.0) == 181
    assert epslot.parse("181.0") == 181
    assert epslot.parse("181.00") == 181
    assert epslot.parse("179a") == 179001
    assert epslot.parse("179B") == 179002
    assert epslot.parse(" 180c ") == 180003
    assert epslot.parse("11a") == 11001


def test_roundtrip_labels():
    for raw in ("1", "11", "179", "179a", "179b", "179c"):
        assert epslot.label(epslot.parse(raw)) == raw.lower()


def test_public_keeps_int_for_plain():
    assert epslot.public(179) == 179
    assert epslot.public(179001) == "179a"


def test_file_n_uppercases_part():
    assert epslot.file_n(179) == "179"
    assert epslot.file_n(179001) == "179A"
    assert epslot.file_n("179a") == "179A"
    assert epslot.file_n("179A") == "179A"
    assert epslot.stored("179A") == 179001


def test_179_and_179a_are_different_slots():
    assert epslot.parse("179") != epslot.parse("179a")
    assert epslot.parse("179a") != epslot.parse("179b")


def test_reject_d_and_junk():
    for bad in ("179d", "a179", "ep179", "179ab", "", "0", "0a", "181.5"):
        try:
            epslot.parse(bad)
        except ValueError:
            continue
        raise SystemExit(f"should reject {bad!r}")


def test_output_names_accept_179A_token():
    prof = presets.preset("NEW")
    got = presets.names("GODSEEDDEUS", "179A", prof)
    assert "EP179A" in got["clean"]
    assert "179001" not in got["clean"]
    again = presets.names("GODSEEDDEUS", 179001, prof)
    assert got["clean"] == again["clean"]


def test_sort_order():
    nums = [epslot.parse(x) for x in ("180", "179b", "179", "179a", "179c")]
    assert [epslot.label(n) for n in sorted(nums, key=epslot.sort_key)] == [
        "179", "179a", "179b", "179c", "180"]
