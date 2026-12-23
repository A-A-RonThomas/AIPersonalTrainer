"""Estimated one-rep max from logged sets."""

import pytest

from app.engine.e1rm import current_e1rm, set_e1rm, session_e1rm


def sets(*done, set_type="normal"):
    """done: (reps, lbs) or (reps, lbs, rpe)."""
    return [{"reps": d[0], "load_lbs": d[1], "rpe": d[2] if len(d) > 2 else None, "set_type": set_type} for d in done]


def test_incline_bench_history():
    """145x10, 155x7, 155x8 with no RPE: read as to failure, median of the three, low confidence."""
    sessions = [session_e1rm(sets(s)) for s in ((8, 155), (7, 155), (10, 145))]  # newest first
    current = current_e1rm(sessions)
    assert [s.value for s in sessions] == [196.3, 191.2, 193.3]
    assert current.value == 193.3 and current.low_confidence and current.sessions_used == 3
    assert set_e1rm(165, 4, 8.5) <= 1.05 * current.value < set_e1rm(185, 4, 8)


def test_rpe_counts_reps_left_in_the_tank():
    assert set_e1rm(200, 5, 8) == pytest.approx(200 * (1 + 7 / 30))
    assert set_e1rm(200, 5, None) == set_e1rm(200, 5, 10)


@pytest.mark.parametrize("done, low", [
    ([(8, 150, 8)], False),
    ([(8, 150)], True),        # no RPE logged
    ([(12, 100, 8)], True),    # over 10 reps
])
def test_confidence(done, low):
    assert session_e1rm(sets(*done)).low_confidence is low


def test_best_working_set_counts_and_warm_ups_do_not():
    warm = sets((5, 225, 10), set_type="warmup")  # would be the best set by far
    work = sets((8, 185, 8), (7, 185, 9))
    drop = sets((12, 135, 10), set_type="dropset")
    assert session_e1rm(warm + work + drop) == session_e1rm(work)
    assert session_e1rm(work).value == round(set_e1rm(185, 8, 8), 1)


def test_bodyweight_and_zero_load_have_no_estimate():
    assert session_e1rm(sets((10, 0, 8))) is None
    assert session_e1rm(sets((10, 25, 8)), equipment="none") is None
    assert current_e1rm([None, None]) is None


def test_current_uses_the_newest_three_and_reports_a_trend():
    def est(lbs):
        return session_e1rm(sets((5, lbs, 8)))
    rising = current_e1rm([est(220), est(215), est(210), est(200), est(200), est(195)])
    assert rising.value == est(215).value and rising.trend == "up" and not rising.low_confidence
    assert current_e1rm([est(200), est(201)]).trend == "unknown"
    assert current_e1rm([est(200), est(201)]).low_confidence  # fewer than three sessions
