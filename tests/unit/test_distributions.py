"""Tests for per-trial parameter distributions (ADR-018)."""

from __future__ import annotations

import math
import random
import statistics
from typing import Any

import pytest
from pydantic import ValidationError

from hapticore.core.distributions import (
    MAX_MAGNITUDE,
    MIN_POSITIVE,
    Choice,
    TruncatedExponential,
    TruncatedNormal,
    Uniform,
    parse_distribution,
)

N_DRAWS = 50_000
L = MAX_MAGNITUDE
S = MIN_POSITIVE


class _StubRng(random.Random):
    """Rng whose ``random()`` returns a fixed value."""

    def __init__(self, value: float) -> None:
        super().__init__(0)
        self._value = value

    def random(self) -> float:
        return self._value


EDGE_DRAWS = [0.0, math.nextafter(1.0, 0.0)]

NORMAL = statistics.NormalDist()


def _tail_windows() -> list[dict[str, Any]]:
    """Windows holding just over 1e-3 of a standard normal, one per tail."""
    lower_high = NORMAL.inv_cdf(NORMAL.cdf(-6.0) + 1.05e-3)
    upper_low = NORMAL.inv_cdf(1.0 - 1.05e-3)
    return [
        {"type": "truncated_normal", "mean": 0.0, "std": 1.0, "low": -6.0,
         "high": lower_high},
        {"type": "truncated_normal", "mean": 0.0, "std": 1.0, "low": upper_low,
         "high": 6.0},
    ]


CONTINUOUS_SPECS: list[dict[str, Any]] = [
    {"type": "uniform", "low": 0.3, "high": 0.7},
    {"type": "truncated_normal", "mean": 1.0, "std": 0.2, "low": 0.6, "high": 1.4},
    {"type": "truncated_exponential", "scale": 0.4, "low": 0.5, "high": 2.0},
    {"type": "truncated_exponential", "scale": 1e-3, "low": 0.0, "high": 50.0},
    *_tail_windows(),
]


def _within(spec: dict[str, Any]) -> tuple[float, float]:
    return spec["low"], spec["high"]


class TestBoundsHold:
    @pytest.mark.parametrize("spec", CONTINUOUS_SPECS)
    def test_seeded_draws_stay_in_range(self, spec: dict[str, Any]) -> None:
        dist = parse_distribution(spec)
        low, high = _within(spec)
        rng = random.Random(1234)
        for _ in range(5000):
            assert low <= dist.sample(rng) <= high

    @pytest.mark.parametrize("spec", CONTINUOUS_SPECS)
    @pytest.mark.parametrize("edge", EDGE_DRAWS)
    def test_edges_of_uniform_draw(self, spec: dict[str, Any], edge: float) -> None:
        dist = parse_distribution(spec)
        low, high = _within(spec)
        x = dist.sample(_StubRng(edge))
        assert math.isfinite(x)
        assert low <= x <= high

    @pytest.mark.parametrize("spec", CONTINUOUS_SPECS)
    def test_one_random_call_per_sample(self, spec: dict[str, Any]) -> None:
        calls = 0

        class Counting(random.Random):
            def random(self) -> float:
                nonlocal calls
                calls += 1
                return super().random()

        rng = Counting(5)
        dist = parse_distribution(spec)
        for _ in range(10):
            dist.sample(rng)
        assert calls == 10

    def test_far_tail_window_does_not_raise_at_edges(self) -> None:
        # cdf(low) is a denormal-scale probability, not exactly zero.
        dist = parse_distribution(
            {"type": "truncated_normal", "mean": 0.0, "std": 1.0,
             "low": -30.0, "high": 0.0}
        )
        for edge in EDGE_DRAWS:
            assert -30.0 <= dist.sample(_StubRng(edge)) <= 0.0


class TestRealizedMeans:
    @staticmethod
    def _check(dist: Any, expected: float, seed: int = 20260101) -> None:
        rng = random.Random(seed)
        xs = [dist.sample(rng) for _ in range(N_DRAWS)]
        stderr = statistics.stdev(xs) / math.sqrt(N_DRAWS)
        assert abs(statistics.fmean(xs) - expected) < 4 * stderr

    def test_uniform(self) -> None:
        self._check(Uniform(low=0.3, high=0.7), 0.5)

    def test_truncated_normal_symmetric(self) -> None:
        self._check(TruncatedNormal(mean=1.0, std=0.2, low=0.6, high=1.4), 1.0)

    def test_truncated_normal_asymmetric(self) -> None:
        mean, std, low, high = 1.0, 0.2, 0.9, 1.6
        a, b = (low - mean) / std, (high - mean) / std
        z = NORMAL.cdf(b) - NORMAL.cdf(a)
        expected = mean + std * (NORMAL.pdf(a) - NORMAL.pdf(b)) / z
        self._check(TruncatedNormal(mean=mean, std=std, low=low, high=high), expected)

    def test_truncated_exponential(self) -> None:
        scale, low, high = 0.4, 0.5, 2.0
        w = high - low
        e = math.exp(-w / scale)
        expected = low + scale - w * e / (1 - e)
        self._check(TruncatedExponential(scale=scale, low=low, high=high), expected)


class TestChoice:
    def test_weights_honored(self) -> None:
        dist = Choice(values=[1.0, 2.0, 3.0], weights=[1.0, 1.0, 8.0])
        rng = random.Random(7)
        draws = [dist.sample(rng) for _ in range(20_000)]
        frac = draws.count(3.0) / len(draws)
        assert abs(frac - 0.8) < 0.02
        assert abs(draws.count(1.0) / len(draws) - 0.1) < 0.02

    def test_equal_weights_by_default(self) -> None:
        dist = Choice(values=[1, 2])
        rng = random.Random(8)
        draws = [dist.sample(rng) for _ in range(20_000)]
        assert abs(draws.count(1) / len(draws) - 0.5) < 0.02

    def test_ints_stay_ints(self) -> None:
        dist = parse_distribution({"type": "choice", "values": [1, 2, 3]})
        assert isinstance(dist, Choice)
        assert all(type(v) is int for v in dist.values)
        rng = random.Random(9)
        assert all(type(dist.sample(rng)) is int for _ in range(200))

    def test_floats_stay_floats(self) -> None:
        dist = parse_distribution({"type": "choice", "values": [1.0, 2.5]})
        rng = random.Random(9)
        assert all(type(dist.sample(rng)) is float for _ in range(50))


class TestRejections:
    @pytest.mark.parametrize(
        "spec",
        [
            {"type": "uniform", "low": math.nan, "high": 1.0},
            {"type": "uniform", "low": 0.0, "high": math.inf},
            {"type": "uniform", "low": -math.inf, "high": 1.0},
            {"type": "truncated_normal", "mean": math.nan, "std": 1.0,
             "low": -1.0, "high": 1.0},
            {"type": "truncated_normal", "mean": 0.0, "std": math.inf,
             "low": -1.0, "high": 1.0},
            {"type": "truncated_exponential", "scale": math.inf, "low": 0.0,
             "high": 1.0},
            {"type": "choice", "values": [1.0, math.nan]},
            {"type": "choice", "values": [1.0, math.inf]},
            {"type": "choice", "values": [1.0, 2.0], "weights": [1.0, math.inf]},
        ],
        ids=lambda s: f"{s['type']}-{sorted(s)}",
    )
    def test_non_finite(self, spec: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            parse_distribution(spec)

    @pytest.mark.parametrize(
        "spec",
        [
            {"type": "uniform", "low": 1.0, "high": 1.0},
            {"type": "uniform", "low": 2.0, "high": 1.0},
            {"type": "truncated_normal", "mean": 0.0, "std": 1.0,
             "low": 1.0, "high": 1.0},
            {"type": "truncated_exponential", "scale": 1.0, "low": 2.0,
             "high": 1.0},
        ],
    )
    def test_low_not_below_high(self, spec: dict[str, Any]) -> None:
        with pytest.raises(ValidationError, match="low must be less than high"):
            parse_distribution(spec)

    @pytest.mark.parametrize("std", [0.0, -1.0])
    def test_std_not_positive(self, std: float) -> None:
        with pytest.raises(ValidationError):
            parse_distribution(
                {"type": "truncated_normal", "mean": 0.0, "std": std,
                 "low": -1.0, "high": 1.0}
            )

    @pytest.mark.parametrize("scale", [0.0, -1.0])
    def test_scale_not_positive(self, scale: float) -> None:
        with pytest.raises(ValidationError):
            parse_distribution(
                {"type": "truncated_exponential", "scale": scale, "low": 0.0,
                 "high": 1.0}
            )

    def test_truncated_normal_mass_too_small(self) -> None:
        # [3.2, 6] holds ~6.9e-4 of the parent mass, below the 1e-3 floor.
        with pytest.raises(ValidationError, match="probability mass"):
            parse_distribution(
                {"type": "truncated_normal", "mean": 0.0, "std": 1.0,
                 "low": 3.2, "high": 6.0}
            )
        with pytest.raises(ValidationError, match="probability mass"):
            parse_distribution(
                {"type": "truncated_normal", "mean": 0.0, "std": 1.0,
                 "low": 50.0, "high": 60.0}
            )

    def test_truncated_normal_mass_just_enough(self) -> None:
        for spec in _tail_windows():
            parse_distribution(spec)

    @pytest.mark.parametrize(
        "values",
        [[], [1.0], [1]],
    )
    def test_choice_needs_two_values(self, values: list[Any]) -> None:
        with pytest.raises(ValidationError):
            parse_distribution({"type": "choice", "values": values})

    @pytest.mark.parametrize(
        "values", [[True, False], [1, True], [1.0, False], ["a", "b"], [1, "2"]]
    )
    def test_choice_rejects_bools_and_non_numbers(self, values: list[Any]) -> None:
        with pytest.raises(ValidationError):
            parse_distribution({"type": "choice", "values": values})

    @pytest.mark.parametrize(
        "weights",
        [[1.0], [1.0, 1.0, 1.0], [], [1.0, 0.0], [1.0, -1.0]],
    )
    def test_choice_bad_weights(self, weights: list[float]) -> None:
        with pytest.raises(ValidationError):
            parse_distribution(
                {"type": "choice", "values": [1.0, 2.0], "weights": weights}
            )

    @pytest.mark.parametrize(
        "spec",
        [
            {"type": "gaussian", "low": 0.0, "high": 1.0},
            {"low": 0.0, "high": 1.0},
        ],
    )
    def test_unknown_or_missing_type(self, spec: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            parse_distribution(spec)

    @pytest.mark.parametrize(
        "spec",
        [
            {"type": "uniform", "low": 0.0, "high": 1.0, "mean": 0.5},
            {"type": "truncated_normal", "mean": 0.0, "std": 1.0, "low": -1.0,
             "high": 1.0, "scale": 1.0},
            {"type": "truncated_exponential", "scale": 1.0, "low": 0.0,
             "high": 1.0, "mean": 1.0},
            {"type": "choice", "values": [1, 2], "low": 0},
        ],
    )
    def test_unexpected_key(self, spec: dict[str, Any]) -> None:
        with pytest.raises(ValidationError, match="Extra inputs"):
            parse_distribution(spec)

    def test_missing_key(self) -> None:
        with pytest.raises(ValidationError):
            parse_distribution({"type": "uniform", "low": 0.0})


class TestMagnitudeLimits:
    @pytest.mark.parametrize(
        "spec",
        [
            {"type": "uniform", "low": 0.0, "high": 2 * L},
            {"type": "uniform", "low": -2 * L, "high": 0.0},
            {"type": "truncated_normal", "mean": 0.0, "std": 1.0, "low": -1.0, "high": 2 * L},
            {"type": "truncated_normal", "mean": 2 * L, "std": 1.0, "low": 0.0, "high": 1.0},
            {"type": "truncated_exponential", "scale": 1.0, "low": 0.0, "high": 2 * L},
            {"type": "truncated_normal", "mean": 0.0, "std": 0.5 * S, "low": -1.0, "high": 1.0},
            {"type": "truncated_exponential", "scale": 0.5 * S, "low": 0.0, "high": 1.0},
            {"type": "truncated_normal", "mean": 0.0, "std": 2 * L, "low": -1.0, "high": 1.0},
            {"type": "truncated_exponential", "scale": 2 * L, "low": 0.0, "high": 1.0},
            {"type": "choice", "values": [1, 10**400]},
            {"type": "choice", "values": [-(10**400), 1]},
            {"type": "choice", "values": [1, 2], "weights": [2 * L, 1.0]},
            {"type": "choice", "values": [1, 2], "weights": [0.5 * S, 1.0]},
        ],
    )
    def test_out_of_range_rejected(self, spec: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            parse_distribution(spec)

    @pytest.mark.parametrize(
        "spec",
        [
            {"type": "uniform", "low": -L, "high": L},
            {"type": "truncated_normal", "mean": -L, "std": L, "low": -L, "high": L},
            {"type": "truncated_exponential", "scale": L, "low": -L, "high": L},
        ],
    )
    def test_sampling_at_the_limits(self, spec: dict[str, Any]) -> None:
        dist = parse_distribution(spec)
        low, high = dist.bounds()
        rng = random.Random(0)
        draws = [dist.sample(rng) for _ in range(N_DRAWS)]
        assert all(math.isfinite(x) for x in draws)
        at_bound = sum(1 for x in draws if x == low or x == high)
        assert at_bound < 0.01 * N_DRAWS

    @pytest.mark.parametrize("weight", [L, S])
    def test_equal_weights_at_the_limits(self, weight: float) -> None:
        dist = Choice(values=[1, 2], weights=[weight, weight])
        rng = random.Random(0)
        ones = sum(1 for _ in range(N_DRAWS) if dist.sample(rng) == 1)
        assert ones / N_DRAWS == pytest.approx(0.5, abs=0.02)


class TestBounds:
    def test_continuous(self) -> None:
        assert Uniform(low=0.3, high=0.7).bounds() == (0.3, 0.7)
        assert TruncatedNormal(
            mean=1.0, std=0.2, low=0.6, high=1.4
        ).bounds() == (0.6, 1.4)
        assert TruncatedExponential(scale=0.4, low=0.5, high=2.0).bounds() == (0.5, 2.0)

    def test_choice_is_min_and_max_value(self) -> None:
        assert Choice(values=[3, 1, 2]).bounds() == (1.0, 3.0)
        assert Choice(values=[2.5, -1.0, 0.0], weights=[1, 1, 1]).bounds() == (-1.0, 2.5)


class TestModels:
    def test_frozen(self) -> None:
        dist = Uniform(low=0.0, high=1.0)
        with pytest.raises(ValidationError):
            dist.low = 0.5  # type: ignore[misc]

    def test_parse_returns_matching_model(self) -> None:
        assert isinstance(
            parse_distribution({"type": "uniform", "low": 0.0, "high": 1.0}), Uniform
        )
        assert isinstance(
            parse_distribution({"type": "choice", "values": [1, 2]}), Choice
        )
