"""Two ways to make one score of the same four parts, compared during shadow mode.

product   urgency × importance × confidence × feedback. One low part makes the whole low.
weighted  a weighted mean. A high part can make up for a low one.

Their scales differ, so each has its own threshold: both are set where a suggestion with every part
at about 0.7 (0.7⁴ ≈ 0.24) just passes. ``metrics.report`` also compares them without a threshold.
"""

from __future__ import annotations

from app.core.proactive.rules import Parts

FORMULAS = ("product", "weighted")
WEIGHTS = {"urgency": 0.35, "importance": 0.30, "confidence": 0.15, "feedback": 0.20}
THRESHOLDS = {"product": 0.24, "weighted": 0.70}


def scores(parts: Parts, feedback: float) -> dict[str, float]:
    values = {"urgency": parts.urgency, "importance": parts.importance, "confidence": parts.confidence, "feedback": feedback}
    product = 1.0
    for value in values.values():
        product *= value
    return {"product": product, "weighted": sum(WEIGHTS[k] * v for k, v in values.items())}


def feedback(answers: list[str]) -> float:
    """From your earlier answers about this rule. It starts at 1 and can only make Sutra quieter than that."""
    down = sum(a == "not_useful" for a in answers)
    up = sum(a in ("useful_now", "useful_later") for a in answers)
    return min(1.0, max(0.1, 1 - 0.3 * down + 0.15 * up))
