from dubstudio.visits import display_status, human_job_message, job_on_cpu, label_for_step, live_for_jobs


def test_preview_and_translate_sit_inside_matching():
    from dubstudio.visits import BY_STEP, visit_of
    assert visit_of("proxy")[0] == "match"
    assert visit_of("sharpness")[0] == "match"
    assert visit_of("translate")[0] == "match"
    assert visit_of("mksrt_dub")[0] == "match"


def test_matching_visit_label_uses_the_packed_name():
    jobs = [
        {"step": "mksrt_dub", "status": "running", "params": {"label": "Make IT SRT (Whisper + script)"},
         "message": "script through matching on one rented machine"},
        {"step": "analyze", "status": "waiting", "params": {"label": "Matching"}},
    ]
    live = live_for_jobs(jobs)
    assert live["visit"] == "match"
    assert live["label"].startswith("Whisper → matching")
    assert "Make IT SRT" in live["label"]
    assert "rented machine" in live["message"]


def test_cut_does_not_look_like_captions():
    assert "Sheet → library" in label_for_step("captions", "Read the source captions")


def test_outer_chip_is_waiting_when_the_box_is_not_ours_yet():
    jobs = [{"step": "render", "status": "running", "message": "render tail: waiting for a free machine"}]
    assert job_on_cpu(jobs[0]) is False
    assert display_status("processing", jobs) == "waiting"


def test_outer_chip_is_failed_when_render_died_and_transitions_are_only_waiting():
    jobs = [
        {"step": "render", "status": "failed", "message": "HTTP 404"},
        {"step": "transitions", "status": "waiting"},
    ]
    assert display_status("processing", jobs) == "failed"


def test_outer_chip_is_processing_when_a_cpu_is_packing():
    jobs = [{"step": "render", "status": "running", "message": "sending the files to a rented machine"}]
    assert display_status("processing", jobs) == "processing"


def test_empty_en_srt_crash_reads_as_no_audio():
    msg = human_job_message(
        "RuntimeError: match failed...\n  File \"/work/_pipe/dubstitch.py\", line 430, in cmd_words\n"
        "    t_to = a.until or (sents[-1].end_ms / 1000 + 5.0)\nIndexError: list index out of range")
    assert "no audio" in msg.lower()
    assert "IndexError" not in msg
    live = live_for_jobs([{"step": "mksrt_dub", "status": "failed", "message": "sents[-1]"}])
    assert "no audio" in (live["message"] or "").lower()


def test_step_line_does_not_show_a_false_dead_worker():
    """The visit head says STEP lip_gpu. The painted row's 'worker thread died' is not the step."""
    live = live_for_jobs([
        {"step": "mksrt_dub", "status": "running", "message": "STEP lip_gpu"},
        {"step": "lip_gpu", "status": "waiting",
         "message": "the worker thread died; trying again"},
    ])
    assert live["step"] == "lip_gpu"
    assert "worker thread died" not in (live["message"] or "")
    assert "on this episode's CPU" in (live["message"] or "")
