#!/usr/bin/env python3
"""Run the repo screening funnel (balanced_alpha, factor ranking only) and
dump panel-ready daily picks for the stock panel recommendation page.

Headless entry point for the panel: no LLM, no Tushare token, no extra keys.
Data comes from the keyless snapshot/history sources (sina/akshare/baostock).

Usage:
    python scripts/run_panel_screening.py [--out-dir reports/screening]

Output:
    <out-dir>/panel_recommendations_YYYYMMDD.json with:
      date, strategy, run_id, snapshot_count, after_filter_count,
      hard_filter_note, picks[3] (code, name, score, factor_scores[9],
      strategy, pattern, support, resistance, buy_point, target,
      stop_loss, ref_price, reason).

Level formulas (mechanical, from the 120-day history of each pick):
  buy_point  = previous 20-day high (max high of the 20 bars before today)
  support    = 20-day low (min low of the last 20 bars)
  resistance = 60-day high (max high of the last 60 bars)
  target     = 60-day high; if that equals the buy point, buy_point * 1.08
  stop_loss  = support * 0.97
Pattern is derived from the enriched features:
  breakout_20d_pct > 0 -> 突破前高；volume_ratio_20d >= 1.5 -> 放量启动；
  otherwise 多因子优选.
Only Shanghai/Shenzhen A-shares are kept (Beijing codes 43xxxx/92xxxx
are dropped after ranking). ST/suspended/low-liquidity names are removed
by the strategy's L1 hard filters.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import logging

logger = logging.getLogger("panel_screening")

STRATEGY = "balanced_alpha"
STRATEGY_LABEL = "均衡多因子"
TOP_N = 3
RANK_POOL = 10
ENRICH_CANDIDATES = 20
LOOKBACK_DAYS = 120

FACTOR_MAP = {
    "value": "value",
    "liquidity": "liquidity",
    "momentum": "momentum",
    "reversal": "reversal",
    "activity": "activity",
    "stability": "stability",
    "size": "size",
    "theme_heat": "themeHeat",
    "topic_alignment": "themeMatch",
}

BEIJING_PREFIXES = ("43", "92")


def _is_beijing(code: str) -> bool:
    return code.startswith(BEIJING_PREFIXES)


def _round2(value: float | None) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def _levels_from_history(code: str, close: float) -> dict | None:
    """Compute mechanical levels and MA figures from the last 120 daily bars."""
    from src.services.screening.daily import fetch_daily_history

    hist = fetch_daily_history(code, lookback_days=LOOKBACK_DAYS, source="auto")
    if hist is None or hist.empty or len(hist) < 61:
        logger.warning("insufficient history for %s (%s rows)", code, 0 if hist is None else len(hist))
        return None
    hist = hist.sort_values("date")
    highs = hist["high"].astype(float)
    lows = hist["low"].astype(float)
    closes = hist["close"].astype(float)
    prev_high_20d = float(highs.iloc[-21:-1].max())
    low_20d = float(lows.iloc[-20:].min())
    high_60d = float(highs.iloc[-60:].max())
    # Target must sit above the buy trigger: the 60-day high, or 8% above
    # the buy point when the 60-day high is the buy point itself.
    target = max(high_60d, round(prev_high_20d * 1.08, 2))
    return {
        "buy_point": _round2(prev_high_20d),
        "support": _round2(low_20d),
        "resistance": _round2(high_60d),
        "target": _round2(target),
        "stop_loss": _round2(low_20d * 0.97),
        "ma5": _round2(closes.iloc[-5:].mean()),
        "ma20": _round2(closes.iloc[-20:].mean()),
        "ma60": _round2(closes.iloc[-60:].mean()),
        "prev_high_20d": _round2(prev_high_20d),
    }


def _pattern(pick: dict) -> str:
    breakout = pick.get("breakout_20d_pct")
    if breakout is not None and breakout > 0:
        return "突破前高"
    volume_ratio = pick.get("volume_ratio_20d")
    if volume_ratio is not None and volume_ratio >= 1.5:
        return "放量启动"
    return "多因子优选"


def _reason(pick: dict, levels: dict) -> str:
    def fmt(value, suffix=""):
        return f"{value:.2f}{suffix}" if value is not None else "—"

    parts = [
        f"综合分{pick.get('screen_score', 0):.0f}分",
        f"收盘{fmt(pick.get('price'))}元",
        f"MA5 {fmt(levels.get('ma5'))} / MA20 {fmt(levels.get('ma20'))} / MA60 {fmt(levels.get('ma60'))}",
        f"前20日高点{fmt(levels.get('prev_high_20d'))}元",
    ]
    breakout = pick.get("breakout_20d_pct")
    if breakout is not None:
        parts.append(f"较前高{breakout:+.1f}%")
    volume_ratio = pick.get("volume_ratio_20d")
    if volume_ratio is not None:
        parts.append(f"20日量比{volume_ratio:.2f}")
    change_60d = pick.get("change_60d")
    if change_60d is not None:
        parts.append(f"60日涨幅{change_60d:+.1f}%")
    parts.append(f"买点{fmt(levels['buy_point'])}元，支撑{fmt(levels['support'])}元，目标{fmt(levels['target'])}元")
    reason = "；".join(parts) + "。"
    return reason[:500]


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Run repo screening for the stock panel.")
    parser.add_argument("--out-dir", default="reports/screening")
    args = parser.parse_args()

    today = date.today()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"panel_recommendations_{today.strftime('%Y%m%d')}.json"

    from src.core.trading_calendar import is_market_open

    if not is_market_open("cn", today):
        logger.info("today %s is not a trading day, skip screening", today)
        out_path.write_text(
            json.dumps(
                {"date": today.isoformat(), "skipped": True, "reason": "not a trading day", "picks": []},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return 0

    from src.services.screening.pipeline import screen as run_screening_pipeline

    # Prefer the akshare spot snapshot: unlike sina's hs_a node it carries
    # the industry column the runner uses for the one-pick-per-industry
    # diversity pass. Sina/efinance stay as fallbacks; Beijing codes are
    # dropped after ranking regardless of snapshot source.
    import os

    os.environ.setdefault("SNAPSHOT_SOURCE_PRIORITY", "akshare_em,sina,efinance,em_datacenter")
    logger.info("running screening strategy=%s use_llm=False", STRATEGY)
    result = run_screening_pipeline(
        STRATEGY,
        market="cn",
        max_output=RANK_POOL,
        use_llm=False,
        daily_enrich=True,
        daily_enrich_max_candidates=ENRICH_CANDIDATES,
        explain_filters=True,
    )
    picks = [asdict(p) for p in result.picks]
    logger.info(
        "screening done: snapshot=%s after_filter=%s picks=%d",
        result.snapshot_count,
        result.after_filter_count,
        len(picks),
    )

    # Shanghai/Shenzhen only: drop Beijing Stock Exchange codes.
    picks = [p for p in picks if not _is_beijing(str(p.get("code", "")).zfill(6))]
    # One pick per industry (factor ranking alone clusters in a single
    # sector; the repo's own diversity layer needs LLM sector labels).
    selected: list[dict] = []
    seen_industries: set[str] = set()
    for pick in picks:
        if len(selected) >= TOP_N:
            break
        industry = str(pick.get("industry") or "").strip()
        if industry and industry in seen_industries:
            continue
        if industry:
            seen_industries.add(industry)
        selected.append(pick)
    if len(selected) < TOP_N:
        chosen = {id(p) for p in selected}
        for pick in picks:
            if len(selected) >= TOP_N:
                break
            if id(pick) not in chosen:
                selected.append(pick)
    if len(selected) < TOP_N:
        logger.error("only %d picks after Beijing filter, need %d", len(selected), TOP_N)
        return 1

    hard_filter_note = (
        f"硬筛：全市场{result.snapshot_count}只→{result.after_filter_count}只；"
        "剔除ST/停牌、成交额<1亿、市值<50亿、PE 0–80、PB 0–8、涨跌幅-4%~8.5%、股价3–220元；"
        f"策略：{STRATEGY_LABEL}。"
    )

    out_picks = []
    for pick in selected:
        code = str(pick.get("code", "")).zfill(6)
        price = float(pick.get("price") or 0)
        if price <= 0:
            logger.error("pick %s has no valid price, abort", code)
            return 1
        levels = _levels_from_history(code, price)
        if levels is None:
            logger.error("cannot compute levels for %s, abort", code)
            return 1
        factor_scores = {}
        raw_factors = pick.get("factor_scores") or {}
        for repo_key, panel_key in FACTOR_MAP.items():
            value = raw_factors.get(repo_key)
            factor_scores[panel_key] = round(float(value), 1) if value is not None else 0.0
        out_picks.append(
            {
                "code": code,
                "name": str(pick.get("name") or ""),
                "score": int(round(float(pick.get("screen_score") or 0))),
                "factor_scores": factor_scores,
                "strategy": STRATEGY_LABEL,
                "pattern": _pattern(pick),
                "support": levels["support"],
                "resistance": levels["resistance"],
                "buy_point": levels["buy_point"],
                "target": levels["target"],
                "stop_loss": levels["stop_loss"],
                "ref_price": _round2(price),
                "reason": _reason(pick, levels),
            }
        )

    payload = {
        "date": today.isoformat(),
        "strategy": STRATEGY,
        "strategy_label": STRATEGY_LABEL,
        "run_id": result.run_id,
        "snapshot_count": result.snapshot_count,
        "after_filter_count": result.after_filter_count,
        "hard_filter_note": hard_filter_note,
        "picks": out_picks,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("wrote %s with %d picks", out_path, len(out_picks))
    for pick in out_picks:
        logger.info("pick %s %s score=%d", pick["code"], pick["name"], pick["score"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
