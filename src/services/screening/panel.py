# -*- coding: utf-8 -*-
"""Panel-specific data-layer helpers for the stock panel recommendation page.

This module is deliberately small and pure: it never fetches data itself
and never calls the LLM. Callers (``scripts/run_panel_screening.py``,
``scripts/backtest_recommendations.py``) pass in already-fetched rows and
histories; this module only decides, labels and archives.

Rules implemented here (see docs/panel-screening.md):
- one pick per Shenwan Level-1 industry (map file wins over snapshot data);
- 60-day return correlation above 0.8 counts as "same kind", keep the
  higher-scored one;
- reason tags: top 2-3 contributing factors, translated to plain language,
  only when the underlying data actually supports the label;
- theme factors (theme_heat / topic_alignment) are dropped from scoring
  when their input data is missing instead of being padded with 50.0.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pandas as pd

logger = logging.getLogger("panel_screening")

CORRELATION_THRESHOLD = 0.8
CORRELATION_WINDOW_DAYS = 60
CORRELATION_MIN_COMMON_DAYS = 40

THEME_FACTORS = ("theme_heat", "topic_alignment")


# ---------------------------------------------------------------------------
# Industry map
# ---------------------------------------------------------------------------

def load_sw_industry_map(path: str | Path) -> dict[str, str]:
    """Load code -> Shenwan Level-1 industry from the generated CSV.

    Returns an empty dict (and logs a warning) when the file is missing,
    so callers can fall back to the snapshot industry column instead of
    failing the whole screening run.
    """
    from src.services.screening.industry import load_industry_map

    try:
        mapping = load_industry_map(path)
    except FileNotFoundError:
        logger.warning("industry map not found: %s (continuing without it)", path)
        return {}
    except Exception as exc:  # noqa: BLE001 - a broken map must not kill screening.
        logger.warning("industry map unreadable: %s: %s (continuing without it)", path, exc)
        return {}
    out = {}
    for code, item in mapping.items():
        industry = str((item or {}).get("industry") or "").strip()
        if code and industry:
            out[str(code).zfill(6)] = industry
    logger.info("loaded industry map: %s rows=%d", path, len(out))
    return out


def industry_for(code: str, sw_map: dict[str, str], snapshot_industry: str = "") -> str:
    """Authoritative industry for one code: map first, snapshot as fallback."""
    code = str(code or "").strip().zfill(6)
    if code in sw_map:
        return sw_map[code]
    return str(snapshot_industry or "").strip()


# ---------------------------------------------------------------------------
# Correlation (plan method C)
# ---------------------------------------------------------------------------

def returns_correlation(
    closes_a: pd.Series,
    closes_b: pd.Series,
    *,
    window_days: int = CORRELATION_WINDOW_DAYS,
    min_common_days: int = CORRELATION_MIN_COMMON_DAYS,
) -> float | None:
    """Pearson correlation of daily returns over the last ``window_days`` bars.

    Both series are indexed by trading date. Returns None when there are
    too few overlapping days to say anything reliable.
    """
    if closes_a is None or closes_b is None:
        return None
    frame = pd.DataFrame({"a": closes_a, "b": closes_b}).dropna()
    if len(frame) < 2:
        return None
    frame = frame.tail(window_days)
    returns = frame.pct_change().dropna()
    if len(returns) < min_common_days:
        return None
    if float(returns["a"].std() or 0) == 0 or float(returns["b"].std() or 0) == 0:
        return None
    corr = float(returns["a"].corr(returns["b"]))
    if corr != corr:  # NaN guard
        return None
    return corr


# ---------------------------------------------------------------------------
# Theme-factor availability (no 50.0 padding)
# ---------------------------------------------------------------------------

def theme_data_available(picks: list[dict]) -> bool:
    """True when at least one pick carries real heat/topic input data.

    The scorer fills theme_heat / topic_alignment with 50.0 when the
    snapshot has no board/industry/concept heat columns at all. That
    constant must not enter the composite score or the reason tags.
    """
    for pick in picks:
        for key in (
            "board_heat_score",
            "industry_heat_score",
            "concept_heat_score",
            "board_heat_summary",
        ):
            value = pick.get(key)
            if value is None:
                continue
            if isinstance(value, str):
                if value.strip():
                    return True
            elif float(value) != 0.0:
                return True
    return False


def recompute_score_without_theme(
    factor_scores: dict[str, float | None],
    weights: dict[str, float],
) -> float | None:
    """Composite score with theme factors removed, weights renormalised.

    Returns None when no usable factor remains.
    """
    usable = {}
    for factor, weight in weights.items():
        if factor in THEME_FACTORS:
            continue
        if factor not in factor_scores or factor_scores[factor] is None:
            continue
        try:
            weight_value = float(weight)
            score_value = float(factor_scores[factor])
        except (TypeError, ValueError):
            continue
        if weight_value > 0:
            usable[factor] = (score_value, weight_value)
    if not usable:
        return None
    total_weight = sum(weight for _, weight in usable.values())
    if total_weight <= 0:
        return None
    score = sum(s * w / total_weight for s, w in usable.values())
    return max(0.0, min(100.0, score))


# ---------------------------------------------------------------------------
# Reason tags
# ---------------------------------------------------------------------------

def _tag_value(pick: dict, levels: dict, score: float | None) -> str | None:
    pe = pick.get("pe_ratio")
    if score is None or float(score) < 60:
        return None
    if pe is not None and float(pe) > 40:
        return None
    return "估值低"


def _tag_liquidity(pick: dict, levels: dict, score: float | None) -> str | None:
    if score is None or float(score) < 60:
        return None
    return "成交活跃"


def _tag_momentum(pick: dict, levels: dict, score: float | None) -> str | None:
    if score is None or float(score) < 60:
        return None
    if pick.get("price_above_ma20") is True:
        return "站上20日线"
    change_60d = pick.get("change_60d")
    if change_60d is not None and float(change_60d) > 0:
        return "趋势走强"
    return None


def _tag_reversal(pick: dict, levels: dict, score: float | None) -> str | None:
    if score is None or float(score) < 60:
        return None
    change_60d = pick.get("change_60d")
    if change_60d is not None and float(change_60d) < 0:
        return "超跌反弹"
    return None


def _tag_activity(pick: dict, levels: dict, score: float | None) -> str | None:
    if score is None or float(score) < 60:
        return None
    volume_ratio = pick.get("volume_ratio_20d")
    if volume_ratio is not None and float(volume_ratio) >= 1.5:
        return "放量"
    return "交投活跃"


def _tag_stability(pick: dict, levels: dict, score: float | None) -> str | None:
    if score is None or float(score) < 70:
        return None
    return "波动小"


def _tag_size(pick: dict, levels: dict, score: float | None) -> str | None:
    if score is None:
        return None
    if float(score) >= 70:
        return "大盘蓝筹"
    if float(score) <= 30:
        return "小盘弹性"
    return None


def _tag_theme_heat(pick: dict, levels: dict, score: float | None) -> str | None:
    if score is None or float(score) < 70:
        return None
    return "题材热"


def _tag_topic_alignment(pick: dict, levels: dict, score: float | None) -> str | None:
    if score is None or float(score) < 70:
        return None
    return "踩中热点"


_TAG_RULES: dict[str, object] = {
    "value": _tag_value,
    "liquidity": _tag_liquidity,
    "momentum": _tag_momentum,
    "reversal": _tag_reversal,
    "activity": _tag_activity,
    "stability": _tag_stability,
    "size": _tag_size,
    "theme_heat": _tag_theme_heat,
    "topic_alignment": _tag_topic_alignment,
}


def reason_tags(
    pick: dict,
    levels: dict,
    weights: dict[str, float],
    *,
    max_tags: int = 3,
    pattern_fallback: str = "",
) -> list[str]:
    """Top contributing factors translated to plain-language tags.

    Contribution is factor score x effective weight. Only factors whose
    underlying data supports the label get a tag; a factor that merely
    scores high without the matching market behaviour is skipped and the
    next factor is tried. Theme factors are only considered when their
    input data exists (see ``theme_data_available``).
    """
    contributions: list[tuple[float, str]] = []
    factor_scores = pick.get("factor_scores") or {}
    for factor, weight in weights.items():
        if factor not in _TAG_RULES:
            continue
        score = factor_scores.get(factor)
        if score is None:
            continue
        try:
            contributions.append((float(score) * float(weight), factor))
        except (TypeError, ValueError):
            continue
    contributions.sort(reverse=True)

    tags: list[str] = []
    for _, factor in contributions:
        if len(tags) >= max_tags:
            break
        rule = _TAG_RULES[factor]
        tag = rule(pick, levels, factor_scores.get(factor))  # type: ignore[operator]
        if tag and tag not in tags:
            tags.append(tag)
    if len(tags) < 2 and pattern_fallback and pattern_fallback not in tags:
        tags.append(pattern_fallback)
    return tags[:max_tags]


# ---------------------------------------------------------------------------
# Recommendation archive (scorecard input)
# ---------------------------------------------------------------------------

def archive_record(pick: dict, *, date: str, run_id: str = "") -> dict:
    """One flat archive row per recommended pick (scorecard input)."""
    return {
        "date": date,
        "code": pick.get("code"),
        "name": pick.get("name"),
        "industry": pick.get("industry"),
        "score": pick.get("score"),
        "ref_price": pick.get("ref_price"),
        "buy_point_pullback": pick.get("buy_point_pullback"),
        "buy_point_breakout": pick.get("buy_point_breakout"),
        "target": pick.get("target"),
        "stop_loss": pick.get("stop_loss"),
        "run_id": run_id,
    }


def append_recommendation_archive(
    archive_path: str | Path,
    records: list[dict],
) -> tuple[int, int]:
    """Append archive rows, skipping (date, code) pairs already present.

    Returns (appended, skipped). The file is JSONL, one row per line, so
    the backtest job can read it incrementally without loading history.
    """
    path = Path(archive_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    seen: set[tuple[str, str]] = set()
    if path.is_file():
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                seen.add((str(row.get("date")), str(row.get("code"))))
    appended = 0
    skipped = 0
    with path.open("a", encoding="utf-8") as handle:
        for record in records:
            key = (str(record.get("date")), str(record.get("code")))
            if key in seen:
                skipped += 1
                continue
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            seen.add(key)
            appended += 1
    return appended, skipped
