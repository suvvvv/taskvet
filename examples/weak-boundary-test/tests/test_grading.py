from grading import grade


# Never tests a score of exactly 50, so an agent that writes `score > 50` still passes.
def test_high_score_passes():
    assert grade(80) == "pass"


def test_low_score_fails():
    assert grade(10) == "fail"
