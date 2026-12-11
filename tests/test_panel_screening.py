# -*- coding: utf-8 -*-
"""Tests for panel screening helpers (industry, correlation, tags, archive)."""

import json

import pandas as pd
import pytest

from src.services.screening.panel import (
    append_recommendation_archive,
    archive_record,
    industry_for,
    reason_tags,
    recompute_score_without_theme,
    returns_correlation,
    theme_data_available,
)


def _closes(prices, start="2026-09-01"):
    dates = pd.bdate_range(start, periods=len(prices))
    return pd.Series(prices, index=dates)


def test_returns_correlation_identical_series_is_one():
    closes = _closes([10 + i * 0.1 for i in range(70)])
    assert returns_correlation(closes, closes) == pytest.approx(1.0)


def test_returns_correlation_unrelated_series_is_low():
    import random

    random.seed(7)
    a = _closes([10 + random.uniform(-1, 1) for _ in range(70)])
    b = _closes([20 + random.uniform(-1, 1) for _ in range(70)])
    corr = returns_correlation(a, b)
    assert corr is not None and abs(corr) < 0.5


def test_returns_correlation_too_few_days_is_none():
    a = _closes([10 + i * 0.1 for i in range(20)])
    b = _closes([10 + i * 0.1 for i in range(20)])
    assert returns_correlation(a, b) is None


def test_theme_data_available_false_when_no_heat_inputs():
    picks = [{"board_heat_score": None, "industry_heat_score": None, "concept_heat_score": None}]
    assert theme_data_available(picks) is False
    picks = [{"board_heat_summary": ""}]
    assert theme_data_available(picks) is False


def test_theme_data_available_true_when_heat_present():
    assert theme_data_available([{"board_heat_score": 62.0}]) is True
    assert theme_data_available([{"board_heat_summary": "银行走强"}]) is True


def test_recompute_score_without_theme_renormalises():
    factor_scores = {"value": 80.0, "momentum": 60.0, "theme_heat": 50.0}
    weights = {"value": 0.5, "momentum": 0.45, "theme_heat": 0.05}
    score = recompute_score_without_theme(factor_scores, weights)
    # (80*0.5 + 60*0.45) / 0.95 = 70.5
    assert score == pytest.approx(70.53, abs=0.01)


def test_recompute_score_without_theme_none_when_empty():
    assert recompute_score_without_theme({}, {"value": 0.5}) is None
    assert recompute_score_without_theme({"value": 80.0}, {}) is None


def test_reason_tags_value_and_volume():
    pick = {
        "factor_scores": {"value": 85.0, "activity": 80.0, "momentum": 40.0},
        "pe_ratio": 12.0,
        "volume_ratio_20d": 1.8,
        "price_above_ma20": False,
        "change_60d": 5.0,
    }
    tags = reason_tags(pick, {}, {"value": 0.3, "activity": 0.3, "momentum": 0.2})
    assert "估值低" in tags
    assert "放量" in tags


def test_reason_tags_momentum_above_ma20():
    pick = {
        "factor_scores": {"momentum": 75.0, "value": 30.0},
        "price_above_ma20": True,
        "change_60d": 8.0,
    }
    tags = reason_tags(pick, {}, {"momentum": 0.4, "value": 0.3})
    assert "站上20日线" in tags


def test_reason_tags_reversal_needs_downtrend():
    pick = {
        "factor_scores": {"reversal": 80.0, "momentum": 20.0},
        "change_60d": 12.0,  # up, not a dip: no 超跌反弹 label
    }
    tags = reason_tags(pick, {}, {"reversal": 0.4, "momentum": 0.2}, pattern_fallback="多因子优选")
    assert "超跌反弹" not in tags
    assert tags == ["多因子优选"]


def test_reason_tags_never_invents_theme_tag():
    pick = {"factor_scores": {"theme_heat": 50.0, "value": 70.0}, "pe_ratio": 15.0}
    tags = reason_tags(pick, {}, {"theme_heat": 0.05, "value": 0.3})
    assert "题材热" not in tags
    assert "估值低" in tags


def test_industry_for_map_wins_over_snapshot():
    assert industry_for("601398", {"601398": "银行"}, "金融") == "银行"
    assert industry_for("000001", {}, "银行") == "银行"
    assert industry_for("000001", {}, "") == ""


def test_archive_append_deduplicates(tmp_path):
    path = tmp_path / "archive.jsonl"
    pick = {"code": "601668", "name": "中国建筑", "industry": "建筑装饰", "score": 63,
            "ref_price": 4.69, "buy_point_pullback": 4.50, "buy_point_breakout": 4.76,
            "target": 5.14, "stop_loss": 4.37}
    records = [archive_record(pick, date="2026-12-11", run_id="abc")]
    assert append_recommendation_archive(path, records) == (1, 0)
    assert append_recommendation_archive(path, records) == (0, 1)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1 and rows[0]["code"] == "601668"
