from digit_robot.v3 import acceptance


def test_p95_is_the_190th_observation_and_failed_plays_stay_in_denominator():
    rows = [
        {"utterance_id": str(index), "last_input_sample": 50, "first_output_sample": 24_050}
        for index in range(190)
    ] + [
        {"utterance_id": str(index), "last_input_sample": 50, "first_output_sample": None}
        for index in range(190, 200)
    ]
    results = acceptance.score_capture(24_000, rows)
    assert results["passed"] and results["p95_ms"] == 1000
    assert results["failed"] == 10 and results["p99_ms"] is None
    rows[189]["first_output_sample"] = None
    results = acceptance.score_capture(24_000, rows)
    assert not results["passed"] and results["p95_ms"] is None
    assert not acceptance.score_capture(24_000, rows[:100])["passed"]
