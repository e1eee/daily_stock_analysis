#!/usr/bin/env python3
"""Run the repo screening funnel (balanced_alpha, factor ranking only) and
dump panel-ready daily picks for the stock panel recommendation page.

Headless entry point for the panel: no LLM, no Tushare token, no extra keys.
Data comes from the keyless snapshot/history sources (sina/akshare/baostock).

Usage:
    python scripts/run_panel_screening.py [--out-dir reports/screening]

Output:
    <out-dir>/panel_recommendations_YYYYMMDD.json with:
      date, generated_at, strategy, run_id, snapshot_count,
      after_filter_count, hard_filter_note, theme_factors_available,
      industry_map (source file info), picks[3] (code, name, industry,
      score, factor_scores[9] (null when the input data is missing),
      strategy, pattern, reason_tags, support, resistance,
      buy_point (= breakout buy point, kept for compatibility),
      buy_point_pullback, buy_point_breakout,
      pullback_distance_pct, breakout_distance_pct,
      target, stop_loss, ref_price, reason).
    <out-dir>/archive/recommendations.jsonl gets one row per pick
    (scorecard input; re-runs for the same day are deduplicated).

Diversification (plan methods A + C, see docs/panel-screening.md):
  A. Industry comes from the Shenwan Level-1 map in
     data/screening/industry_map_sw.csv (regenerated monthly by
     scripts/update_industry_map.py). One pick per industry.
  C. Pairs whose 60-day daily-return correlation exceeds 0.8 count as
     the same kind; only the higher-scored one is kept. Unfilled slots
     are filled from further down the ranked list.
Level formulas (mechanical, from the 120-day history of each pick):
  buy_point_breakout = previous 20-day high (max high of the 20 bars
    before today); buy_point_pullback = 20-day low (min low of the
    last 20 bars, i.e. support); support = 20-day low;
  resistance = 60-day high (max high of the last 60 bars)
  target     = 60-day high; if that equals the buy point, buy_point * 1.08
  stop_loss  = support * 0.97
Pattern is derived from the enriched features:
  breakout_20d_pct > 0 -> 突破前高；volume_ratio_20d >= 1.5 -> 放量启动；
  otherwise 多因子优选.
Reason tags are the top 2-3 contributing factors (score x weight),
translated to plain language only when the underlying data supports
the label. Theme factors (theme_heat / topic_alignment) are dropped
from scoring when their input data is missing instead of being padded
with the scorer's 50.0 default.
Only Shanghai/Shenzhen A-shares are kept (Beijing codes 43xxxx/92xxxx
are dropped after ranking). ST/suspended/low-liquidity names are removed
by the strategy's L1 hard filters.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import logging

import pandas as pd

logger = logging.getLogger("panel_screening")

STRATEGY = "balanced_alpha"
STRATEGY_LABEL = "均衡多因子"
TOP_N = 3
RANK_POOL = 15
ENRICH_CANDIDATES = 20
LOOKBACK_DAYS = 120
INDUSTRY_MAP_PATH = PROJECT_ROOT / "data" / "screening" / "industry_map_sw.csv"
ARCHIVE_NAME = "recommendations.jsonl"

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


def _fetch_history(code: str) -> pd.DataFrame | None:
    """Fetch the last 120 daily bars for one code, sorted by date."""
    from src.services.screening.daily import fetch_daily_history

    hist = fetch_daily_history(code, lookback_days=LOOKBACK_DAYS, source="auto")
    if hist is None or hist.empty or len(hist) < 61:
        logger.warning("insufficient history for %s (%s rows)", code, 0 if hist is None else len(hist))
        return None
    return hist.sort_values("date")


def _levels_from_history(hist: pd.DataFrame) -> dict:
    """Compute mechanical levels and MA figures from a 120-bar history frame."""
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


def _reason(pick: dict, levels: dict, score: int) -> str:
    def fmt(value, suffix=""):
        return f"{value:.2f}{suffix}" if value is not None else "—"

    parts = [
        f"综合分{score:.0f}分",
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


def _distance_pct(price: float | None, ref_price: float) -> float | None:
    if price is None or not ref_price:
        return None
    return round((float(price) - ref_price) / ref_price * 100, 1)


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

    from src.services.screening.panel import (
        CORRELATION_THRESHOLD,
        append_recommendation_archive,
        archive_record,
        industry_for,
        load_sw_industry_map,
        reason_tags,
        recompute_score_without_theme,
        returns_correlation,
        theme_data_available,
    )
    from src.services.screening.pipeline import screen as run_screening_pipeline

    # Industry map (method A): Shenwan Level-1, generated monthly. The
    # pipeline also gets the file so blank snapshot industries are filled
    # from the map; the runner below still overrides per pick so the
    # taxonomy is the map's even when the snapshot carried another one.
    sw_map = load_sw_industry_map(INDUSTRY_MAP_PATH)
    industry_map_info: dict = {"file": str(INDUSTRY_MAP_PATH), "rows": len(sw_map)}
    if sw_map:
        try:
            map_frame = pd.read_csv(INDUSTRY_MAP_PATH, dtype=str, usecols=["updated_at"])
            updated = sorted(set(map_frame["updated_at"].dropna()))
            industry_map_info["updated_at"] = updated[-1] if updated else None
        except Exception as exc:  # noqa: BLE001 - metadata only, never fatal.
            logger.warning("could not read industry map updated_at: %s", exc)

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
        industry_map_files=[INDUSTRY_MAP_PATH] if sw_map else None,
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

    # Theme factors: when the snapshot carried no heat/topic input data the
    # scorer pads theme_heat / topic_alignment with 50.0. Drop them from
    # the composite (renormalised) instead of letting the constant in.
    theme_ok = theme_data_available(picks)
    weights = dict(result.effective_factor_weights or {})
    tag_weights = dict(weights)
    if not theme_ok:
        logger.info("theme factor input data missing, excluding theme_heat/topic_alignment from scoring")
        tag_weights = {k: v for k, v in weights.items() if k not in ("theme_heat", "topic_alignment")}

    # Fetch 120-day history once per candidate: levels and the return
    # series for the correlation pass come from the same fetch. A candidate
    # without usable history is skipped instead of aborting the run.
    enriched: list[dict] = []
    for pick in picks:
        code = str(pick.get("code", "")).zfill(6)
        price = float(pick.get("price") or 0)
        if price <= 0:
            logger.warning("pick %s has no valid price, skipping", code)
            continue
        hist = _fetch_history(code)
        if hist is None:
            logger.warning("pick %s has no usable history, skipping", code)
            continue
        levels = _levels_from_history(hist)
        pick = dict(pick)
        pick["industry"] = industry_for(code, sw_map, str(pick.get("industry") or ""))
        enriched.append(
            {
                "pick": pick,
                "code": code,
                "price": price,
                "levels": levels,
                "closes": hist["close"].astype(float),
            }
        )

    # Diversified selection in rank order: one pick per industry, and no
    # two picks whose 60-day returns correlate above the threshold.
    # Unfilled slots are filled from further down the ranked list.
    selected: list[dict] = []
    used_industries: set[str] = set()
    for candidate in enriched:
        if len(selected) >= TOP_N:
            break
        industry = str(candidate["pick"].get("industry") or "").strip()
        if industry and industry in used_industries:
            logger.info(
                "skip %s %s: industry %s already picked",
                candidate["code"],
                candidate["pick"].get("name"),
                industry,
            )
            continue
        correlated_with: str | None = None
        for other in selected:
            corr = returns_correlation(candidate["closes"], other["closes"])
            if corr is not None and corr > CORRELATION_THRESHOLD:
                correlated_with = f"{other['code']} (corr={corr:.2f})"
                break
        if correlated_with:
            logger.info(
                "skip %s %s: 60d return correlation too high with %s",
                candidate["code"],
                candidate["pick"].get("name"),
                correlated_with,
            )
            continue
        selected.append(candidate)
        if industry:
            used_industries.add(industry)
    if len(selected) < TOP_N:
        logger.error("only %d picks after diversification, need %d", len(selected), TOP_N)
        return 1

    hard_filter_note = (
        f"硬筛：全市场{result.snapshot_count}只→{result.after_filter_count}只；"
        "剔除ST/停牌、成交额<1亿、市值<50亿、PE 0–80、PB 0–8、涨跌幅-4%~8.5%、股价3–220元；"
        f"策略：{STRATEGY_LABEL}。"
    )

    out_picks = []
    for item in selected:
        pick = item["pick"]
        code = item["code"]
        price = item["price"]
        levels = item["levels"]
        raw_factors = pick.get("factor_scores") or {}
        if theme_ok:
            score = int(round(float(pick.get("screen_score") or 0)))
        else:
            fixed = recompute_score_without_theme(raw_factors, weights)
            score = int(round(fixed)) if fixed is not None else int(round(float(pick.get("screen_score") or 0)))
        factor_scores = {}
        for repo_key, panel_key in FACTOR_MAP.items():
            value = raw_factors.get(repo_key)
            if not theme_ok and repo_key in ("theme_heat", "topic_alignment"):
                factor_scores[panel_key] = None
            else:
                factor_scores[panel_key] = round(float(value), 1) if value is not None else None
        pullback = levels["support"]
        breakout = levels["buy_point"]
        out_picks.append(
            {
                "code": code,
                "name": str(pick.get("name") or ""),
                "industry": str(pick.get("industry") or ""),
                "score": score,
                "factor_scores": factor_scores,
                "strategy": STRATEGY_LABEL,
                "pattern": _pattern(pick),
                "reason_tags": reason_tags(pick, levels, tag_weights, pattern_fallback=_pattern(pick)),
                "support": levels["support"],
                "resistance": levels["resistance"],
                "buy_point": breakout,
                "buy_point_pullback": pullback,
                "buy_point_breakout": breakout,
                "pullback_distance_pct": _distance_pct(pullback, price),
                "breakout_distance_pct": _distance_pct(breakout, price),
                "target": levels["target"],
                "stop_loss": levels["stop_loss"],
                "ref_price": _round2(price),
                "reason": _reason(pick, levels, score),
            }
        )

    payload = {
        "date": today.isoformat(),
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "strategy": STRATEGY,
        "strategy_label": STRATEGY_LABEL,
        "run_id": result.run_id,
        "snapshot_count": result.snapshot_count,
        "after_filter_count": result.after_filter_count,
        "hard_filter_note": hard_filter_note,
        "theme_factors_available": theme_ok,
        "industry_map": industry_map_info,
        "correlation_threshold": CORRELATION_THRESHOLD,
        "picks": out_picks,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("wrote %s with %d picks", out_path, len(out_picks))
    for pick in out_picks:
        logger.info(
            "pick %s %s industry=%s score=%d tags=%s",
            pick["code"],
            pick["name"],
            pick["industry"],
            pick["score"],
            ",".join(pick["reason_tags"]),
        )

    # Scorecard archive: one row per pick; same-day re-runs deduplicate.
    archive_path = out_dir / "archive" / ARCHIVE_NAME
    appended, skipped = append_recommendation_archive(
        archive_path,
        [archive_record(pick, date=today.isoformat(), run_id=result.run_id) for pick in out_picks],
    )
    logger.info("archive %s: appended=%d skipped=%d", archive_path, appended, skipped)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
