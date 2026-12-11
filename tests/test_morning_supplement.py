"""Tests for the morning supplement service (no network, no model calls)."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from src.services.morning_supplement import (
    NO_NEWS_TEXT,
    _latest_close_analysis,
    run_morning_supplement,
)


def _write_close_json(reports_dir: Path, date: str, stocks: list) -> None:
    payload = {"date": date, "stocks": stocks}
    (reports_dir / f"panel_analysis_{date}.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def test_latest_close_analysis_picks_previous_day(tmp_path: Path) -> None:
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    _write_close_json(
        reports_dir,
        "2026-12-10",
        [{"code": "002265", "name": "建设工业", "one_sentence": "观望。", "rule_grade": "偏弱"}],
    )
    _write_close_json(reports_dir, "2026-12-11", [{"code": "002265"}])
    # Same-day file is not a base for the same-day supplement run.
    base_date, stocks = _latest_close_analysis(reports_dir, "2026-12-11")
    assert base_date == "2026-12-10"
    assert stocks["002265"]["rule_grade"] == "偏弱"
    # No earlier file at all.
    assert _latest_close_analysis(tmp_path / "empty", "2026-12-11") == (None, {})


def test_supplement_skips_call_when_no_news(tmp_path: Path) -> None:
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    _write_close_json(
        reports_dir,
        "2026-12-10",
        [
            {
                "code": "002265",
                "name": "建设工业",
                "one_sentence": "观望，等回踩。",
                "rule_grade": "偏弱",
                "rule_score": 15,
                "sentiment_score": 48,
            }
        ],
    )
    fake_analyzer = mock.Mock()
    fake_analyzer._call_litellm.return_value = ("补充文本", "model", {})
    empty_search = mock.Mock()
    empty_search.search.return_value = SimpleNamespace(success=True, results=[])
    config = SimpleNamespace(
        bocha_api_keys=[],
        tavily_api_keys=[],
        anspire_api_keys=[],
        brave_api_keys=[],
        serpapi_keys=[],
        minimax_api_keys=[],
        searxng_base_urls=[],
        searxng_public_instances_enabled=False,
        searxng_timeout_seconds=None,
        news_max_age_days=7,
        news_strategy_profile="short",
    )
    with (
        mock.patch(
            "src.analyzer.GeminiAnalyzer", return_value=fake_analyzer
        ),
        mock.patch(
            "src.search_service.SearchService", return_value=empty_search
        ),
    ):
        payload = run_morning_supplement(
            config, ["002265"], reports_dir=reports_dir, run_date="2026-12-11"
        )
    assert payload is not None
    assert payload["date"] == "2026-12-11"
    assert payload["base_date"] == "2026-12-10"
    # No news anywhere: no model call at all, stock keeps the no-news line.
    fake_analyzer._call_litellm.assert_not_called()
    stock = payload["stocks"][0]
    assert stock["supplement"] == NO_NEWS_TEXT
    assert stock["news_count"] == 0
    assert stock["llm_called"] is False
    assert payload["market"]["llm_called"] is False
    written = json.loads(
        (reports_dir / "morning_supplement_2026-12-11.json").read_text(
            encoding="utf-8"
        )
    )
    assert written["base_date"] == "2026-12-10"


def test_supplement_calls_model_once_per_stock_with_news(tmp_path: Path) -> None:
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    _write_close_json(
        reports_dir,
        "2026-12-10",
        [
            {
                "code": "002265",
                "name": "建设工业",
                "one_sentence": "观望，等回踩。",
                "rule_grade": "偏弱",
                "rule_score": 15,
                "sentiment_score": 48,
            }
        ],
    )
    fake_analyzer = mock.Mock()
    fake_analyzer._call_litellm.return_value = ("隔夜有利好公告。", "model", {})
    hit = SimpleNamespace(title="公告", snippet="有利好", source="test")
    hit_search = mock.Mock()
    hit_search.search.return_value = SimpleNamespace(
        success=True,
        results=[hit],
        to_context=lambda max_results=5: "【公告】有利好",
    )
    config = SimpleNamespace(
        bocha_api_keys=[],
        tavily_api_keys=[],
        anspire_api_keys=[],
        brave_api_keys=[],
        serpapi_keys=[],
        minimax_api_keys=[],
        searxng_base_urls=[],
        searxng_public_instances_enabled=False,
        searxng_timeout_seconds=None,
        news_max_age_days=7,
        news_strategy_profile="short",
    )
    with (
        mock.patch("src.analyzer.GeminiAnalyzer", return_value=fake_analyzer),
        mock.patch("src.search_service.SearchService", return_value=hit_search),
    ):
        payload = run_morning_supplement(
            config, ["002265"], reports_dir=reports_dir, run_date="2026-12-11"
        )
    # One call for the stock + one for the market.
    assert fake_analyzer._call_litellm.call_count == 2
    stock_prompt = fake_analyzer._call_litellm.call_args_list[0].args[0]
    assert "002265" in stock_prompt
    assert "观望，等回踩" in stock_prompt
    assert "隔夜消息" in stock_prompt
    # Every call is temperature 0 with a short cap.
    for call in fake_analyzer._call_litellm.call_args_list:
        assert call.args[1]["temperature"] == 0
        assert call.args[1]["max_tokens"] <= 600
    assert payload["stocks"][0]["supplement"] == "隔夜有利好公告。"
    assert payload["stocks"][0]["llm_called"] is True
