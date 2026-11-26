"""Shared numeric helpers."""
from __future__ import annotations

import math as _math
import random as _random
import statistics as _statistics
from collections.abc import Sequence

# Deltas closer than this are treated as equal (per-ticket means over repetitions
# can differ in the last bit: 0.1 + 0.2 != 0.3).
_TIE_DECIMALS = 9


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    """Clamp *value* to [low, high]."""
    return max(low, min(high, float(value)))


def binom_pmf(n: int, k: int, p: float) -> float:
    """Binomial probability mass function P(X=k) under Binomial(n, p)."""
    return _math.comb(n, k) * (p ** k) * ((1 - p) ** (n - k))


def binom_test_two_sided(k: int, n: int, p0: float = 0.5) -> float:
    """Exact two-sided binomial test p-value (no scipy dependency)."""
    if n <= 0:
        return 1.0
    # Compute each pmf once (was evaluated twice per term — 2x the factorial work).
    pmfs = [binom_pmf(n, i, p0) for i in range(n + 1)]
    p_obs = pmfs[k]
    return min(1.0, sum(pmf for pmf in pmfs if pmf <= p_obs + 1e-15))


def wilcoxon_signed_rank_p(deltas: Sequence[float]) -> float:
    """Exact two-sided Wilcoxon signed-rank p-value for paired differences.

    Zero differences are dropped and tied magnitudes get their average rank. The
    null distribution is enumerated exactly (each rank's sign is a fair coin), so
    the test stays valid with ties and small samples. Ranks are doubled to keep
    the enumeration on integers.
    """
    nonzero = [round(float(d), _TIE_DECIMALS) for d in deltas]
    nonzero = [d for d in nonzero if d != 0.0]
    n = len(nonzero)
    if n == 0:
        return 1.0

    magnitudes = sorted(abs(d) for d in nonzero)
    doubled_rank: dict[float, int] = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and magnitudes[j + 1] == magnitudes[i]:
            j += 1
        doubled_rank[magnitudes[i]] = (i + 1) + (j + 1)  # 2 * average of ranks i+1 .. j+1
        i = j + 1

    ranks = [doubled_rank[abs(d)] for d in nonzero]
    observed = sum(rank for rank, d in zip(ranks, nonzero, strict=True) if d > 0)
    total = sum(ranks)

    # counts[s] = number of sign patterns whose positive ranks sum to s.
    counts = [0] * (total + 1)
    counts[0] = 1
    for rank in ranks:
        for s in range(total, rank - 1, -1):
            counts[s] += counts[s - rank]

    centre = total / 2
    distance = abs(observed - centre)
    extreme = sum(count for s, count in enumerate(counts) if abs(s - centre) >= distance)
    return min(1.0, extreme / 2 ** n)


def bootstrap_mean_ci(
    values: Sequence[float],
    *,
    confidence: float = 0.95,
    n_resamples: int = 10_000,
    seed: int = 0,
) -> tuple[float, float] | None:
    """Percentile-bootstrap confidence interval of the mean (seeded, so reproducible)."""
    sample = [float(v) for v in values]
    n = len(sample)
    if n < 2:
        return None
    rng = _random.Random(seed)
    means = sorted(sum(rng.choices(sample, k=n)) / n for _ in range(n_resamples))
    tail = (1.0 - confidence) / 2.0
    low = means[int(tail * n_resamples)]
    high = means[int((1.0 - tail) * n_resamples) - 1]
    return (round(low, 4), round(high, 4))


def paired_delta_summary(deltas: Sequence[float]) -> dict:
    """Descriptive statistics and two paired tests for per-unit differences."""
    values = [float(d) for d in deltas]
    rounded = [round(d, _TIE_DECIMALS) for d in values]
    positive = sum(1 for d in rounded if d > 0)
    negative = sum(1 for d in rounded if d < 0)
    if not values:
        return {
            "n": 0, "mean_delta": None, "median_delta": None, "ci95_mean_delta": None,
            "positive": 0, "negative": 0, "zero": 0,
            "sign_test_p_value": None, "wilcoxon_p_value": None,
        }
    ci = bootstrap_mean_ci(values)
    return {
        "n": len(values),
        "mean_delta": round(_statistics.mean(values), 4),
        "median_delta": round(_statistics.median(values), 4),
        "ci95_mean_delta": list(ci) if ci else None,
        "positive": positive,
        "negative": negative,
        "zero": len(values) - positive - negative,
        "sign_test_p_value": binom_test_two_sided(positive, positive + negative, 0.5),
        "wilcoxon_p_value": wilcoxon_signed_rank_p(values),
    }
