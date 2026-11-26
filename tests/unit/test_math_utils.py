"""Paired-comparison statistics used by the architecture benchmark (no scipy at runtime)."""
from __future__ import annotations

import pytest

from src.common.math_utils import bootstrap_mean_ci, paired_delta_summary, wilcoxon_signed_rank_p


class TestWilcoxonSignedRank:
    def test_six_positive_distinct_deltas(self):
        # Only the all-positive and all-negative sign patterns are as extreme: p = 2/64.
        assert wilcoxon_signed_rank_p([1, 2, 3, 4, 5, 6]) == pytest.approx(0.03125)

    def test_exact_p_value_without_ties(self):
        # Hand count: W- = rank(0.5) + rank(1.0) = 2 + 3 = 5, and 10 of the 512 subsets of
        # ranks 1..9 sum to <= 5, so p = 2 * 10 / 512. scipy.stats.wilcoxon(method="exact")
        # gives the same 0.0390625.
        deltas = [1.5, -0.5, 2.0, 3.0, -1.0, 2.5, 4.0, 0.25, 3.5]
        assert wilcoxon_signed_rank_p(deltas) == pytest.approx(0.0390625)

    def test_tied_magnitudes_share_their_average_rank(self):
        # Ranks are (2, 2, 2): W+ = 4 against E[W+] = 3, and every sign pattern is at least
        # 1 away from 3, so p = 1. Ranking the ties 1, 2, 3 instead would give p = 0.75.
        assert wilcoxon_signed_rank_p([1.0, -1.0, 1.0]) == pytest.approx(1.0)

    def test_float_noise_does_not_split_a_tie(self):
        # Per-ticket means over repetitions can differ in the last bit (0.1 + 0.2 != 0.3).
        assert wilcoxon_signed_rank_p([0.1 + 0.2, -0.3, 0.3]) == pytest.approx(1.0)

    def test_zero_deltas_are_dropped(self):
        assert wilcoxon_signed_rank_p([0.0, 0.0, 1, 2, 3, 4, 5, 6]) == pytest.approx(0.03125)

    def test_no_nonzero_delta_gives_p_one(self):
        assert wilcoxon_signed_rank_p([0.0, 0.0]) == 1.0


class TestBootstrapMeanCi:
    def test_constant_sample_has_degenerate_interval(self):
        assert bootstrap_mean_ci([2.0, 2.0, 2.0]) == (2.0, 2.0)

    def test_interval_brackets_the_sample_mean(self):
        # Mean 4.5, bootstrap SE ~ 2.87 / sqrt(10) ~ 0.91, so a 95 % interval is ~ 4.5 +/- 1.8.
        lo, hi = bootstrap_mean_ci([0, 1, 2, 3, 4, 5, 6, 7, 8, 9])
        assert 2.0 < lo < 4.5 < hi < 7.0

    def test_same_seed_gives_same_interval(self):
        sample = [0.5, -1.0, 2.0, 1.5, 0.0]
        assert bootstrap_mean_ci(sample, seed=7) == bootstrap_mean_ci(sample, seed=7)

    def test_needs_at_least_two_values(self):
        assert bootstrap_mean_ci([1.0]) is None


class TestPairedDeltaSummary:
    def test_descriptive_counts(self):
        summary = paired_delta_summary([2.0, 0.0, -1.0, 3.0])
        assert summary["n"] == 4
        assert summary["mean_delta"] == pytest.approx(1.0)
        assert summary["median_delta"] == pytest.approx(1.0)
        assert (summary["positive"], summary["negative"], summary["zero"]) == (2, 1, 1)

    def test_sign_test_ignores_ties(self):
        # 7 positive vs 2 negative, the tie is dropped: 2 * (1 + 9 + 36) / 512.
        summary = paired_delta_summary([1] * 7 + [-1] * 2 + [0])
        assert summary["sign_test_p_value"] == pytest.approx(0.1796875)

    def test_empty_input_has_no_statistics(self):
        summary = paired_delta_summary([])
        assert summary["n"] == 0
        assert summary["mean_delta"] is None
        assert summary["wilcoxon_p_value"] is None
        assert summary["ci95_mean_delta"] is None
