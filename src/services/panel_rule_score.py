# -*- coding: utf-8 -*-
"""Rule-based score and grade for panel watchlist stocks (no LLM).

The panel grade answers "is this stock strong or weak right now", computed
by a fixed formula from daily bars so the same data always gives the same
score. The model never sets this score; it only writes a one-sentence
interpretation and its own grade judgement (derived from its
sentiment_score), and the panel shows whether the two agree.

Formula (0-100, from the last 60 trading days of bars):
- trend (35): price above MA20 +12, above MA60 +10, MA5 above MA20 +7,
  MA20 above MA60 +6.
- position (20): where the close sits between 20-day support (low) and
  60-day resistance (high): 20 * (close - support) / (resistance - support),
  clipped to [0, 1]. Near the highs counts as strong, near support as weak.
- volume (15): today's volume vs the 20-day average: <0.8x -> 5,
  0.8-1.2x -> 10, 1.2-2.0x -> 15, 2.0-3.0x -> 10, >3.0x -> 5. Heavy
  selling (down more than 2% on >1.5x volume) caps at 5.
- momentum (20): 5-day change (10) and 20-day change (10), each mapped
  linearly from -5%/-15% (0 points) through 0 (5 points) to +5%/+15%
  (10 points).
- stability (10): 20-day return volatility: <2% -> 10, 2-4% -> 7,
  4-6% -> 4, >6% -> 0.

Grades: >=60 偏强, 40-59 观望, <40 偏弱. A grade only changes when the
score clears the boundary by at least 3 points (hysteresis), so a
59/61 wobble does not flip the displayed grade every day.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path

import pandas as pd

logger = logging.getLogger("panel_rule_score")

GRADE_STRONG = "偏强"
GRADE_WATCH = "观望"
GRADE_WEAK = "偏弱"

STRONG_BOUNDARY = 60
WEAK_BOUNDARY = 40
GRADE_HYSTERESIS = 3
MIN_BARS = 61


def plain_grade(score: float) -> str:
    """Grade band for a score, without hysteresis."""
    if score >= STRONG_BOUNDARY:
        return GRADE_STRONG
    if score >= WEAK_BOUNDARY:
        return GRADE_WATCH
    return GRADE_WEAK


def grade_for_score(
    score: float,
    prev_grade: str | None = None,
    prev_score: float | None = None,
) -> tuple[str, bool]:
    """Grade with hysteresis.

    Returns (grade, changed). When a previous grade exists, the grade only
    moves to a new band once the score is at least GRADE_HYSTERESIS points
    past the boundary between the old and the new band; otherwise the old
    grade is kept (even when the plain band already differs).
    """
    plain = plain_grade(score)
    if prev_grade is None or plain == prev_grade:
        return plain, False
    if prev_grade == GRADE_WEAK and plain == GRADE_STRONG:
        boundary = STRONG_BOUNDARY
        if score >= boundary + GRADE_HYSTERESIS:
            return plain, True
        return prev_grade, False
    if prev_grade == GRADE_STRONG and plain == GRADE_WEAK:
        boundary = WEAK_BOUNDARY
        if score <= boundary - GRADE_HYSTERESIS:
            return plain, True
        return prev_grade, False
    if prev_grade == GRADE_WEAK:
        # WEAK -> WATCH, boundary 40.
        if score >= WEAK_BOUNDARY + GRADE_HYSTERESIS:
            return plain, True
        return prev_grade, False
    if prev_grade == GRADE_STRONG:
        # STRONG -> WATCH, boundary 60.
        if score <= STRONG_BOUNDARY - GRADE_HYSTERESIS:
            return plain, True
        return prev_grade, False
    # prev is WATCH.
    if plain == GRADE_STRONG:
        if score >= STRONG_BOUNDARY + GRADE_HYSTERESIS:
            return plain, True
        return prev_grade, False
    if score <= WEAK_BOUNDARY - GRADE_HYSTERESIS:
        return plain, True
    return prev_grade, False


def confidence(rule_grade: str, model_grade: str | None) -> tuple[str, str]:
    """Agreement dots between the rule grade and the model grade.

    Returns (dots, note): ●●● agree, ●●○ one band apart, ●○○ opposite.
    """
    order = {GRADE_WEAK: 0, GRADE_WATCH: 1, GRADE_STRONG: 2}
    if model_grade is None or model_grade not in order:
        return "●●○", "模型未给等级判断"
    if rule_grade == model_grade:
        return "●●●", ""
    if abs(order[rule_grade] - order[model_grade]) == 1:
        return "●●○", "模型和规则差一档"
    return "●○○", "模型和规则有分歧"


def _linear_map(value: float, low: float, mid: float, high: float) -> float:
    """Map value linearly: low -> 0, mid -> 5, high -> 10, clipped [0, 10]."""
    if value <= low:
        return 0.0
    if value >= high:
        return 10.0
    if value <= mid:
        return 5.0 * (value - low) / (mid - low)
    return 5.0 + 5.0 * (value - mid) / (high - mid)


def compute_rule_score(bars: pd.DataFrame) -> dict | None:
    """Compute the rule score from daily bars (needs >= 61 rows).

    ``bars`` has date/open/high/low/close/volume columns, oldest first.
    Returns None when there is not enough usable history.
    """
    if bars is None or bars.empty or len(bars) < MIN_BARS:
        return None
    frame = bars.sort_values("date").tail(MIN_BARS).copy()
    if len(frame) < MIN_BARS:
        return None
    closes = frame["close"].astype(float)
    highs = frame["high"].astype(float)
    lows = frame["low"].astype(float)
    volumes = frame["volume"].astype(float)

    close = float(closes.iloc[-1])
    ma5 = float(closes.iloc[-5:].mean())
    ma20 = float(closes.iloc[-20:].mean())
    ma60 = float(closes.iloc[-60:].mean())
    support = float(lows.iloc[-20:].min())
    resistance = float(highs.iloc[-60:].max())

    trend = 0
    if close > ma20:
        trend += 12
    if close > ma60:
        trend += 10
    if ma5 > ma20:
        trend += 7
    if ma20 > ma60:
        trend += 6

    span = resistance - support
    position_ratio = 0.0 if span <= 0 else max(0.0, min(1.0, (close - support) / span))
    position = round(20 * position_ratio, 1)

    avg_volume_20d = float(volumes.iloc[-20:].mean())
    volume_ratio = float(volumes.iloc[-1] / avg_volume_20d) if avg_volume_20d > 0 else 1.0
    if volume_ratio < 0.8:
        volume = 5
    elif volume_ratio < 1.2:
        volume = 10
    elif volume_ratio < 2.0:
        volume = 15
    elif volume_ratio < 3.0:
        volume = 10
    else:
        volume = 5
    change_pct = (close - float(closes.iloc[-2])) / float(closes.iloc[-2]) * 100 if len(closes) >= 2 else 0.0
    if change_pct < -2 and volume_ratio > 1.5:
        volume = min(volume, 5)

    change_5d = (close - float(closes.iloc[-6])) / float(closes.iloc[-6]) * 100 if len(closes) >= 6 else 0.0
    change_20d = (close - float(closes.iloc[-21])) / float(closes.iloc[-21]) * 100 if len(closes) >= 21 else 0.0
    momentum = round(_linear_map(change_5d, -5.0, 0.0, 5.0) + _linear_map(change_20d, -15.0, 0.0, 15.0), 1)

    returns = closes.pct_change().dropna()
    volatility = float(returns.tail(20).std() * 100) if len(returns) >= 20 else 0.0
    if volatility < 2:
        stability = 10
    elif volatility < 4:
        stability = 7
    elif volatility < 6:
        stability = 4
    else:
        stability = 0

    score = int(round(max(0.0, min(100.0, trend + position + volume + momentum + stability))))
    return {
        "score": score,
        "grade": plain_grade(score),
        "components": {
            "trend": trend,
            "position": position,
            "volume": volume,
            "momentum": momentum,
            "stability": stability,
        },
        "inputs": {
            "close": round(close, 2),
            "ma5": round(ma5, 2),
            "ma20": round(ma20, 2),
            "ma60": round(ma60, 2),
            "support": round(support, 2),
            "resistance": round(resistance, 2),
            "volume_ratio": round(volume_ratio, 2),
            "change_5d_pct": round(change_5d, 2),
            "change_20d_pct": round(change_20d, 2),
            "volatility_20d_pct": round(volatility, 2),
        },
    }


class GradeStateStore:
    """Yesterday's rule grade per code, persisted in the repo.

    The file lives at data/panel/grade_state.json and is committed back
    by the close-run workflow, so the next run can apply hysteresis even
    though GitHub Actions runners start from a clean checkout. A missing
    or unreadable file simply means "no previous grade" (plain band).
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.state: dict[str, dict] = {}
        try:
            if self.path.is_file():
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.state = {str(k): v for k, v in loaded.items() if isinstance(v, dict)}
        except Exception as exc:  # noqa: BLE001 - stale state must never break analysis.
            logger.warning("grade state unreadable (%s): %s, starting fresh", path, exc)
            self.state = {}

    def previous(self, code: str) -> tuple[float | None, str | None]:
        """Return (prev_score, prev_grade) for a code, or (None, None)."""
        entry = self.state.get(str(code))
        if not entry:
            return None, None
        try:
            score = float(entry.get("score"))
        except (TypeError, ValueError):
            score = None
        grade = entry.get("grade")
        return score, grade if grade in (GRADE_STRONG, GRADE_WATCH, GRADE_WEAK) else None

    def set(self, code: str, score: float, grade: str, date: str) -> None:
        self.state[str(code)] = {"score": score, "grade": grade, "date": date}

    def save(self) -> bool:
        """Atomic write; returns False instead of raising on failure."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_fd, tmp_name = tempfile.mkstemp(
                dir=str(self.path.parent), prefix=self.path.name + ".", suffix=".tmp"
            )
            try:
                with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
                    handle.write(json.dumps(self.state, ensure_ascii=False, indent=2, sort_keys=True))
                os.replace(tmp_name, self.path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            return True
        except Exception as exc:  # noqa: BLE001 - state is best-effort.
            logger.warning("grade state save failed (%s): %s", self.path, exc)
            return False
