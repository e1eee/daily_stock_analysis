# -*- coding: utf-8 -*-
"""Tests for the panel rule score (fixed formula, grade, hysteresis)."""

import pandas as pd
import pytest

from src.services.panel_rule_score import (
    GRADE_STRONG,
    GRADE_WATCH,
    GRADE_WEAK,
    GradeStateStore,
    compute_rule_score,
    confidence,
    grade_for_score,
    plain_grade,
)


def _bars(n=61, start=10.0, drift=0.02, vol=1000.0):
    """Synthetic daily bars: steady drift, flat volume."""
    dates = pd.bdate_range("2026-09-01", periods=n)
    closes = [start * (1 + drift) ** i for i in range(n)]
    return pd.DataFrame(
        {
            "date": dates,
            "open": [c * 0.99 for c in closes],
            "high": [c * 1.01 for c in closes],
            "low": [c * 0.98 for c in closes],
            "close": closes,
            "volume": [vol] * n,
        }
    )


def test_strong_uptrend_scores_high_and_strong():
    result = compute_rule_score(_bars(drift=0.02))
    assert result is not None
    assert result["score"] >= 60
    assert result["grade"] == GRADE_STRONG
    assert sum(result["components"].values()) == pytest.approx(result["score"], abs=1.0)


def test_steady_downtrend_scores_low_and_weak():
    result = compute_rule_score(_bars(drift=-0.02))
    assert result is not None
    assert result["score"] < 40
    assert result["grade"] == GRADE_WEAK


def test_too_few_bars_returns_none():
    assert compute_rule_score(_bars(n=30)) is None
    assert compute_rule_score(pd.DataFrame()) is None


def test_plain_grade_bands():
    assert plain_grade(90) == GRADE_STRONG
    assert plain_grade(60) == GRADE_STRONG
    assert plain_grade(59) == GRADE_WATCH
    assert plain_grade(40) == GRADE_WATCH
    assert plain_grade(39) == GRADE_WEAK


def test_hysteresis_watch_to_strong_needs_plus_three():
    grade, changed = grade_for_score(61, prev_grade=GRADE_WATCH, prev_score=59)
    assert (grade, changed) == (GRADE_WATCH, False)
    grade, changed = grade_for_score(63, prev_grade=GRADE_WATCH, prev_score=59)
    assert (grade, changed) == (GRADE_STRONG, True)


def test_hysteresis_strong_to_watch_needs_minus_three():
    grade, changed = grade_for_score(58, prev_grade=GRADE_STRONG, prev_score=65)
    assert (grade, changed) == (GRADE_STRONG, False)
    grade, changed = grade_for_score(56, prev_grade=GRADE_STRONG, prev_score=65)
    assert (grade, changed) == (GRADE_WATCH, True)


def test_hysteresis_two_band_jump_needs_far_boundary():
    grade, changed = grade_for_score(61, prev_grade=GRADE_WEAK, prev_score=35)
    assert (grade, changed) == (GRADE_WEAK, False)
    grade, changed = grade_for_score(64, prev_grade=GRADE_WEAK, prev_score=35)
    assert (grade, changed) == (GRADE_STRONG, True)
    grade, changed = grade_for_score(38, prev_grade=GRADE_STRONG, prev_score=65)
    assert (grade, changed) == (GRADE_STRONG, False)
    grade, changed = grade_for_score(36, prev_grade=GRADE_STRONG, prev_score=65)
    assert (grade, changed) == (GRADE_WEAK, True)


def test_hysteresis_no_previous_grade_uses_plain_band():
    assert grade_for_score(61) == (GRADE_STRONG, False)
    assert grade_for_score(30) == (GRADE_WEAK, False)


def test_confidence_levels():
    assert confidence(GRADE_STRONG, GRADE_STRONG) == ("●●●", "")
    assert confidence(GRADE_STRONG, GRADE_WATCH) == ("●●○", "模型和规则差一档")
    assert confidence(GRADE_STRONG, GRADE_WEAK) == ("●○○", "模型和规则有分歧")
    dots, _ = confidence(GRADE_WATCH, None)
    assert dots == "●●○"


def test_grade_state_store_roundtrip(tmp_path):
    path = tmp_path / "grade_state.json"
    store = GradeStateStore(path)
    assert store.previous("002265") == (None, None)
    store.set("002265", 58, GRADE_WATCH, "2026-12-11")
    assert store.save() is True
    reloaded = GradeStateStore(path)
    assert reloaded.previous("002265") == (58.0, GRADE_WATCH)


def test_grade_state_store_missing_file_is_empty(tmp_path):
    store = GradeStateStore(tmp_path / "nope.json")
    assert store.previous("002265") == (None, None)
