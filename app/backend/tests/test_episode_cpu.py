from dubstudio.episode_cpu import finished_names


def test_finished_names_are_the_steps_before_the_status_line():
    order = ["mksrt_dub", "mksrt_src", "wait_story_beat", "analyze", "wait_facemap", "scene_edit"]
    covered = ["mksrt_dub", "mksrt_src", "analyze", "scene_edit"]
    assert finished_names(order, covered, "STEP wait_story_beat") == ["mksrt_dub", "mksrt_src"]
    assert finished_names(order, covered, "STEP analyze") == ["mksrt_dub", "mksrt_src"]
    assert finished_names(order, covered, "STEP wait_facemap") == ["mksrt_dub", "mksrt_src", "analyze"]
    assert finished_names(order, covered, "") == []


def test_stall_override_uses_the_watch_clock():
    from dubstudio import cloud
    watch = {"in_progress_since": 1, "stall_s": 10}
    assert cloud.stall_watch_if_silent(watch, {"on_machine": 1}, started=1) == "on a machine with no finish after 10 s"
    fresh = {"stall_s": 10}
    assert cloud.stall_watch_if_silent(fresh, {"on_machine": 1}, started=10**12) is None
