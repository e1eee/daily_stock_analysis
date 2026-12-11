#!/usr/bin/env python3
"""Backtest archived panel recommendations (scorecard input).

Reads ``reports/screening/archive/recommendations.jsonl`` (one row per
recommended pick per day, written by ``scripts/run_panel_screening.py``)
and evaluates each pick against later daily bars:

- did the pullback buy point trigger (intraday low within 1% above the
  pullback level) or the breakout buy point trigger (close at or above
  the breakout level) within 20 trading days after the recommendation?
- after the trigger, 5/10/20-trading-day returns, and whether the
  target or the stop was hit first (within 20 trading days after the
  trigger);
- the same 5/10/20-trading-day returns for HS300 over the same windows,
  so the panel can show outperformance instead of raw returns.

Usage:
    python scripts/backtest_recommendations.py [--out-dir reports/screening]

Output:
    <out-dir>/scorecard_detail.jsonl  one row per archived pick
    <out-dir>/scorecard.json          summary for the panel scorecard card

The job is incremental: picks whose outcome is already resolved
(triggered and the 20-trading-day window has fully elapsed, or never
triggered within 20 trading days) are kept as-is and not re-fetched.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from datetime import date, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import logging

import pandas as pd

logger = logging.getLogger("panel_scorecard")

TRIGGER_WINDOW_TRADING_DAYS = 20
RETURN_WINDOWS = (5, 10, 20)
OUTCOME_WINDOW_TRADING_DAYS = 20
HS300_CODE = "sh000300"  # 沪深300指数（上交所指数代码；000300 会被当成深市股票）
MIN_SAMPLE_FOR_VERDICT = 20

HS300_SINA_URL = (
    "https://quotes.sina.cn/cn/api/json_v2.php/"
    "CN_MarketData.getKLineData?symbol=sh000300&scale=240&ma=no&datalen=260"
)


def _fetch_hs300_history(cache_dir: Path) -> pd.DataFrame | None:
    """Fetch HS300 daily bars from Sina's index kline endpoint.

    The stock history fetcher cannot fetch indices (it derives the market
    from the first digit and treats 000300 as a Shenzhen stock), so the
    benchmark gets its own small fetcher. A 6h file cache keeps reruns
    cheap; any failure returns None and the benchmark columns stay empty.
    """
    cache_file = cache_dir / "hs300_daily.json"
    try:
        rows = None
        if cache_file.exists() and os.path.getmtime(cache_file) > time.time() - 6 * 3600:
            rows = json.loads(cache_file.read_text(encoding="utf-8"))
        if rows is None:
            request = urllib.request.Request(
                HS300_SINA_URL, headers={"User-Agent": "Mozilla/5.0"}
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                rows = json.loads(response.read().decode("utf-8"))
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(rows), encoding="utf-8")
        frame = pd.DataFrame(rows)
        if frame.empty or "day" not in frame.columns or "close" not in frame.columns:
            return None
        frame = frame.rename(columns={"day": "date"})
        for column in ("open", "high", "low", "close", "volume"):
            if column in frame.columns:
                frame[column] = pd.to_numeric(frame[column], errors="coerce")
        frame = frame.dropna(subset=["close"]).sort_values("date")
        frame["date"] = pd.to_datetime(frame["date"])
        return frame
    except Exception as exc:  # noqa: BLE001 - benchmark is best-effort.
        logger.warning("HS300 fetch failed: %s", exc)
        return None


def _read_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    if not path.is_file():
        return rows
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def _trading_days_after(start: date, count: int, end: date) -> list[date]:
    """First ``count`` trading days after ``start`` (exclusive), up to ``end``."""
    from src.core.trading_calendar import get_trading_dates

    days = get_trading_dates("cn", start + timedelta(days=1), end)
    if days is None:
        return []
    return [d.date() for d in days[:count]]


def _close_on(bars: pd.DataFrame, day: date) -> float | None:
    row = bars[bars["date"] == pd.Timestamp(day)]
    if row.empty:
        return None
    value = row.iloc[0]["close"]
    return float(value) if pd.notna(value) else None


def _evaluate_pick(
    record: dict,
    bars: pd.DataFrame,
    hs300_bars: pd.DataFrame | None,
    today: date,
) -> dict:
    """Evaluate one archived pick against its later bars."""
    rec_date = date.fromisoformat(str(record["date"]))
    pullback = record.get("buy_point_pullback")
    breakout = record.get("buy_point_breakout")
    target = record.get("target")
    stop_loss = record.get("stop_loss")

    result: dict = {
        "date": record["date"],
        "code": record.get("code"),
        "name": record.get("name"),
        "industry": record.get("industry"),
        "score": record.get("score"),
        "ref_price": record.get("ref_price"),
        "buy_point_pullback": pullback,
        "buy_point_breakout": breakout,
        "target": target,
        "stop_loss": stop_loss,
        "status": "open",
        "trigger": None,
        "trigger_type": None,
        "trigger_date": None,
        "trigger_price": None,
        "ret_5d": None,
        "ret_10d": None,
        "ret_20d": None,
        "hs300_ret_5d": None,
        "hs300_ret_10d": None,
        "hs300_ret_20d": None,
        "first_hit": None,
        "first_hit_date": None,
        "evaluated_as_of": today.isoformat(),
    }

    # Bars must cover the day after the recommendation; otherwise this
    # pick is too old for the fetched window and cannot be evaluated.
    window_days = _trading_days_after(rec_date, TRIGGER_WINDOW_TRADING_DAYS, today)
    if not window_days:
        result["status"] = "data_gap"
        return result
    bars = bars[bars["date"] >= pd.Timestamp(window_days[0])]
    if bars.empty:
        result["status"] = "data_gap"
        return result

    # Trigger scan: earliest day in the window where either level fires.
    trigger_date: date | None = None
    trigger_type: str | None = None
    trigger_price: float | None = None
    for _, bar in bars.iterrows():
        bar_date = pd.Timestamp(bar["date"]).date()
        if bar_date not in window_days:
            continue
        low = float(bar["low"])
        close = float(bar["close"])
        pullback_hit = pullback is not None and low <= float(pullback) * 1.01
        breakout_hit = breakout is not None and close >= float(breakout)
        if pullback_hit and breakout_hit:
            # Both fired the same day: keep the one closer to the close.
            if abs(close - float(pullback)) <= abs(close - float(breakout)):
                trigger_type, trigger_price = "pullback", float(pullback)
            else:
                trigger_type, trigger_price = "breakout", float(breakout)
            trigger_date = bar_date
            break
        if pullback_hit:
            trigger_type, trigger_price = "pullback", float(pullback)
            trigger_date = bar_date
            break
        if breakout_hit:
            trigger_type, trigger_price = "breakout", float(breakout)
            trigger_date = bar_date
            break

    if trigger_date is None:
        # No trigger yet: resolved only once the whole window has elapsed.
        result["trigger"] = False
        if len(window_days) >= TRIGGER_WINDOW_TRADING_DAYS:
            result["status"] = "resolved"
        return result

    result["trigger"] = True
    result["trigger_type"] = trigger_type
    result["trigger_date"] = trigger_date.isoformat()
    result["trigger_price"] = trigger_price

    trigger_close = _close_on(bars, trigger_date)
    after_trigger = _trading_days_after(trigger_date, OUTCOME_WINDOW_TRADING_DAYS, today)
    post = bars[bars["date"] > pd.Timestamp(trigger_date)]

    # Target vs stop first, within 20 trading days after the trigger.
    first_hit: str | None = None
    first_hit_date: str | None = None
    for _, bar in post.iterrows():
        bar_date = pd.Timestamp(bar["date"]).date()
        if bar_date not in after_trigger:
            continue
        hit_target = target is not None and float(bar["high"]) >= float(target)
        hit_stop = stop_loss is not None and float(bar["low"]) <= float(stop_loss)
        if hit_target and hit_stop:
            first_hit, first_hit_date = "both_same_day", bar_date.isoformat()
            break
        if hit_target:
            first_hit, first_hit_date = "target", bar_date.isoformat()
            break
        if hit_stop:
            first_hit, first_hit_date = "stop", bar_date.isoformat()
            break
    result["first_hit"] = first_hit
    result["first_hit_date"] = first_hit_date

    # 5/10/20-trading-day returns from the trigger close, plus HS300.
    if trigger_close:
        for window in RETURN_WINDOWS:
            if len(after_trigger) >= window:
                close_later = _close_on(bars, after_trigger[window - 1])
                if close_later is not None:
                    result[f"ret_{window}d"] = round(
                        (close_later - trigger_close) / trigger_close * 100, 2
                    )
                if hs300_bars is not None:
                    hs_close = _close_on(hs300_bars, trigger_date)
                    hs_later = _close_on(hs300_bars, after_trigger[window - 1])
                    if hs_close and hs_later:
                        result[f"hs300_ret_{window}d"] = round(
                            (hs_later - hs_close) / hs_close * 100, 2
                        )

    # Resolved once the 20-trading-day window has fully elapsed.
    if len(after_trigger) >= OUTCOME_WINDOW_TRADING_DAYS:
        result["status"] = "resolved"
    return result


def _mean(values: list[float | None]) -> float | None:
    usable = [v for v in values if v is not None]
    if not usable:
        return None
    return round(sum(usable) / len(usable), 2)


def build_summary(details: list[dict], today: date) -> dict:
    """Aggregate the panel scorecard summary from detail rows."""
    resolved = [d for d in details if d.get("status") == "resolved"]
    triggered = [d for d in resolved if d.get("trigger") is True]
    summary: dict = {
        "as_of": today.isoformat(),
        "total_picks": len(details),
        "resolved_picks": len(resolved),
        "open_picks": len(details) - len(resolved),
        "triggered": len(triggered),
        "not_triggered": len([d for d in resolved if d.get("trigger") is False]),
        "target_first": len([d for d in triggered if d.get("first_hit") == "target"]),
        "stop_first": len([d for d in triggered if d.get("first_hit") == "stop"]),
        "neither_in_20d": len([d for d in triggered if d.get("first_hit") is None]),
        "avg_ret_5d": _mean([d.get("ret_5d") for d in triggered]),
        "avg_ret_10d": _mean([d.get("ret_10d") for d in triggered]),
        "avg_ret_20d": _mean([d.get("ret_20d") for d in triggered]),
        "hs300_avg_ret_5d": _mean([d.get("hs300_ret_5d") for d in triggered]),
        "hs300_avg_ret_10d": _mean([d.get("hs300_ret_10d") for d in triggered]),
        "hs300_avg_ret_20d": _mean([d.get("hs300_ret_20d") for d in triggered]),
        "by_score_band": {},
    }
    for label, low, high in (("60-69", 60, 69), ("70-79", 70, 79), ("80+", 80, 100)):
        band = [d for d in triggered if isinstance(d.get("score"), (int, float)) and low <= d["score"] <= high]
        wins = [d for d in band if d.get("ret_20d") is not None and d["ret_20d"] > 0]
        measured = [d for d in band if d.get("ret_20d") is not None]
        summary["by_score_band"][label] = {
            "triggered": len(band),
            "measured_20d": len(measured),
            "win_rate_20d": round(len(wins) / len(measured) * 100, 1) if measured else None,
        }
    if summary["avg_ret_20d"] is not None and summary["hs300_avg_ret_20d"] is not None:
        summary["excess_ret_20d"] = round(
            summary["avg_ret_20d"] - summary["hs300_avg_ret_20d"], 2
        )
    else:
        summary["excess_ret_20d"] = None
    resolved_20d = [d for d in resolved if d.get("trigger") is True and d.get("ret_20d") is not None]
    summary["sample_sufficient"] = len(resolved_20d) >= MIN_SAMPLE_FOR_VERDICT
    summary["sample_note"] = (
        None
        if summary["sample_sufficient"]
        else "样本还少，先别下结论"
    )
    return summary


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Backtest archived panel recommendations.")
    parser.add_argument("--out-dir", default="reports/screening")
    args = parser.parse_args()

    from src.core.trading_calendar import is_market_open
    from src.services.screening.daily import fetch_daily_history

    today = date.today()
    out_dir = Path(args.out_dir)
    archive_path = out_dir / "archive" / "recommendations.jsonl"
    detail_path = out_dir / "scorecard_detail.jsonl"
    summary_path = out_dir / "scorecard.json"

    if not is_market_open("cn", today):
        logger.info("today %s is not a trading day, skip backtest", today)
        return 0

    records = _read_jsonl(archive_path)
    if not records:
        logger.info("no archived recommendations at %s, nothing to backtest", archive_path)
        return 0
    existing = {(str(d.get("date")), str(d.get("code"))): d for d in _read_jsonl(detail_path)}

    cache_dir = PROJECT_ROOT / "data" / "cache" / "daily_history"
    history_cache: dict[str, pd.DataFrame | None] = {}

    def history_for(code: str) -> pd.DataFrame | None:
        if code not in history_cache:
            if code == HS300_CODE:
                # The stock history fetcher treats 000300 as a Shenzhen stock,
                # so the index needs its own Sina kline endpoint.
                history_cache[code] = _fetch_hs300_history(cache_dir)
            else:
                try:
                    frame = fetch_daily_history(
                        code,
                        lookback_days=250,
                        source="auto",
                        cache_dir=cache_dir,
                        cache_ttl_seconds=6 * 3600,
                    )
                except Exception as exc:  # noqa: BLE001 - one bad fetch must not kill the job.
                    logger.warning("history fetch failed for %s: %s", code, exc)
                    frame = None
                if frame is None or frame.empty:
                    history_cache[code] = None
                else:
                    frame = frame.sort_values("date")
                    frame["date"] = pd.to_datetime(frame["date"])
                    history_cache[code] = frame
        return history_cache[code]

    hs300_bars = history_for(HS300_CODE)
    if hs300_bars is None:
        logger.warning("HS300 history unavailable, benchmark columns will be empty")

    details: list[dict] = []
    for record in sorted(records, key=lambda r: (str(r.get("date")), str(r.get("code")))):
        key = (str(record.get("date")), str(record.get("code")))
        previous = existing.get(key)
        if previous and previous.get("status") == "resolved":
            details.append(previous)
            continue
        bars = history_for(str(record.get("code")))
        if bars is None:
            logger.warning("no history for %s, keeping previous row", key)
            if previous:
                details.append(previous)
            continue
        details.append(_evaluate_pick(record, bars, hs300_bars, today))

    details.sort(key=lambda d: (str(d.get("date")), str(d.get("code"))))
    with detail_path.open("w", encoding="utf-8") as handle:
        for row in details:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    summary = build_summary(details, today)
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info(
        "scorecard written: %s total=%d resolved=%d triggered=%d",
        summary_path,
        summary["total_picks"],
        summary["resolved_picks"],
        summary["triggered"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
