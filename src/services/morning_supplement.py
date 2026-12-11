"""Morning supplement for the panel (09:00 run).

The 09:00 run does NOT re-run full analysis and does NOT move grades. It
only appends overnight news / overseas markets / announcements under the
previous close conclusion: one short model call per watchlist stock plus
one for the market. Output: ``reports/morning_supplement_<date>.json``.

The base conclusion comes from the latest close
``panel_analysis_<date>.json``. When no news is found for a stock, the
model call is skipped and the supplement says so (no call, no invention).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("morning_supplement")

SYSTEM_PROMPT = (
    "你是股票早盘助手。只根据给定的收盘结论和隔夜消息写一段早盘补充（不超过100字）。"
    "规则：只讲隔夜出现的新信息（外盘、公告、消息）以及它对昨日结论的可能影响；"
    "不重新打分，不给新等级，不给买卖建议，不编造没有的消息；"
    "没有新消息时只写“隔夜无新消息，沿用昨日收盘结论。”"
)

NO_NEWS_TEXT = "隔夜无新消息，沿用昨日收盘结论。"


def _repo_reports_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "reports"


def _latest_close_analysis(reports_dir: Path, run_date: str) -> tuple[Optional[str], dict]:
    """Return (base_date, {code: stock entry}) from the latest close panel JSON."""
    candidates = sorted(reports_dir.glob("panel_analysis_*.json"))
    for path in reversed(candidates):
        date_part = path.stem[len("panel_analysis_"):]
        if date_part >= run_date:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - a bad file must not block the run.
            logger.warning("unreadable close analysis %s: %s", path, exc)
            continue
        stocks = payload.get("stocks") if isinstance(payload, dict) else None
        if not isinstance(stocks, list):
            continue
        return date_part, {str(s.get("code")): s for s in stocks if isinstance(s, dict)}
    return None, {}


def _search_text(search_service, query: str, max_results: int = 5) -> tuple[str, int]:
    """Run one news search; returns (context text, hit count). Empty on failure."""
    if search_service is None:
        return "", 0
    try:
        response = search_service.search(query, max_results=max_results, days=2)
    except Exception as exc:  # noqa: BLE001 - search must never kill the run.
        logger.warning("morning search failed for %r: %s", query, exc)
        return "", 0
    if not getattr(response, "success", False):
        return "", 0
    results = getattr(response, "results", None) or []
    if not results:
        return "", 0
    try:
        return response.to_context(max_results=max_results), len(results)
    except Exception:  # noqa: BLE001 - fall back to a plain join.
        lines = []
        for item in results[:max_results]:
            title = getattr(item, "title", "") or ""
            snippet = getattr(item, "snippet", "") or ""
            lines.append(f"- {title} {snippet}".strip())
        return "\n".join(lines), len(results)


def run_morning_supplement(
    config,
    stock_codes: list[str],
    *,
    reports_dir: Optional[Path] = None,
    run_date: Optional[str] = None,
) -> Optional[dict]:
    """Build the morning supplement and write ``morning_supplement_<date>.json``.

    Returns the payload dict, or None when nothing could be produced.
    """
    from zoneinfo import ZoneInfo

    from src.analyzer import GeminiAnalyzer
    from src.search_service import SearchService

    reports_dir = reports_dir or _repo_reports_dir()
    run_date = run_date or datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    base_date, base_stocks = _latest_close_analysis(reports_dir, run_date)

    try:
        analyzer = GeminiAnalyzer(config=config)
    except Exception as exc:  # noqa: BLE001 - no analyzer, no supplement.
        logger.warning("morning supplement: analyzer unavailable: %s", exc)
        return None
    try:
        search_service = SearchService(
            bocha_keys=config.bocha_api_keys,
            tavily_keys=config.tavily_api_keys,
            anspire_keys=config.anspire_api_keys,
            brave_keys=config.brave_api_keys,
            serpapi_keys=config.serpapi_keys,
            minimax_keys=config.minimax_api_keys,
            searxng_base_urls=config.searxng_base_urls,
            searxng_public_instances_enabled=config.searxng_public_instances_enabled,
            searxng_timeout_seconds=getattr(config, "searxng_timeout_seconds", None),
            news_max_age_days=config.news_max_age_days,
            news_strategy_profile=getattr(config, "news_strategy_profile", "short"),
        )
    except Exception as exc:  # noqa: BLE001 - search is optional.
        logger.warning("morning supplement: search unavailable: %s", exc)
        search_service = None

    def _short_call(prompt: str) -> Optional[str]:
        try:
            text, _model, _usage = analyzer._call_litellm(
                prompt,
                {"max_tokens": 600, "temperature": 0},
                system_prompt=SYSTEM_PROMPT,
            )
        except Exception as exc:  # noqa: BLE001 - one failed call must not kill the run.
            logger.warning("morning supplement call failed: %s", exc)
            return None
        text = (text or "").strip()
        return text or None

    stocks_out: list[dict] = []
    for code in stock_codes:
        base = base_stocks.get(str(code), {})
        name = base.get("name") or str(code)
        news_text, news_count = _search_text(
            search_service, f"{name} {code} 最新消息 公告"
        )
        if news_count == 0:
            stocks_out.append(
                {
                    "code": code,
                    "name": name,
                    "supplement": NO_NEWS_TEXT,
                    "news_count": 0,
                    "llm_called": False,
                }
            )
            continue
        base_line = base.get("one_sentence") or "（昨日收盘结论暂无）"
        grade = base.get("rule_grade") or "未知"
        score = base.get("rule_score")
        sentiment = base.get("sentiment_score")
        prompt = (
            f"【股票】{name}（{code}）\n"
            f"【昨日收盘结论】{base_line}（规则等级：{grade}，规则分：{score}；模型分：{sentiment}）\n"
            f"【隔夜消息】\n{news_text}\n"
            "请写一段早盘补充（不超过100字）。"
        )
        text = _short_call(prompt)
        stocks_out.append(
            {
                "code": code,
                "name": name,
                "supplement": text or NO_NEWS_TEXT,
                "news_count": news_count,
                "llm_called": text is not None,
            }
        )

    market_text, market_news_count = _search_text(
        search_service, "美股 隔夜 收盘 涨跌", max_results=5
    )
    macro_text, macro_news_count = _search_text(
        search_service, "A股 隔夜 重要消息 公告", max_results=5
    )
    market_news = "\n".join(t for t in (market_text, macro_text) if t)
    market_count = market_news_count + macro_news_count
    if market_count == 0:
        market_supplement: Optional[str] = "隔夜外盘与消息暂无数据，沿用昨日收盘结论。"
        market_called = False
    else:
        prompt = (
            "【隔夜外盘与消息】\n" + market_news + "\n"
            "请写一段早盘市场补充（不超过100字）：美股/外盘隔夜表现和对今日 A 股开盘的可能影响。不预测点位，不给买卖建议。"
        )
        market_supplement = _short_call(prompt)
        market_called = market_supplement is not None
        if market_supplement is None:
            market_supplement = "隔夜市场补充生成失败，沿用昨日收盘结论。"

    payload: dict[str, Any] = {
        "date": run_date,
        "base_date": base_date,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "market": {
            "supplement": market_supplement,
            "news_count": market_count,
            "llm_called": market_called,
        },
        "stocks": stocks_out,
    }
    try:
        reports_dir.mkdir(parents=True, exist_ok=True)
        filepath = reports_dir / f"morning_supplement_{run_date}.json"
        filepath.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        logger.info("Morning supplement saved: %s", filepath)
    except Exception as exc:  # noqa: BLE001 - the payload is still returned.
        logger.warning("morning supplement save failed: %s", exc)
    return payload
