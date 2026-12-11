"""Per-trial parameter distributions (ADR-018).

A mapping value under ``task.params`` in an experiment config specifies a
distribution, discriminated by its ``type`` key. This module defines the four
distribution types as frozen, validated Pydantic models that can sample
themselves and report their closed support.

Sampling uses only the standard library. Continuous types use the inverse CDF
with exactly one ``rng.random()`` call per sample and clamp to ``[low, high]``
to absorb floating-point rounding; there are no rejection loops.
"""

from __future__ import annotations

import math
import random
import sys
from collections.abc import Mapping
from statistics import NormalDist
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    TypeAdapter,
    ValidationError,
    model_validator,
)

# A truncated normal's window must hold at least this fraction of the parent
# normal's probability mass, so the CDF difference stays well-conditioned.
MIN_TRUNCATED_NORMAL_MASS = 1e-3

# Smallest and largest probabilities passed to NormalDist.inv_cdf, which raises
# at exactly 0 and 1.
_P_MIN = sys.float_info.min
_P_MAX = math.nextafter(1.0, 0.0)


def _reject_bool(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("booleans are not valid numbers here")
    return value


# Numerical limits, not physical ones. Capping every number at MAX_MAGNITUDE
# keeps every intermediate in the samplers finite (the largest is about
# 40 * MAX_MAGNITUDE, from the normal's std * z). Requiring positive-only
# parameters (std, scale, weights) to be at least MIN_POSITIVE keeps weight
# sums out of the subnormal range.
MAX_MAGNITUDE = 1e300
MIN_POSITIVE = 1e-300

_Finite = Annotated[
    float,
    BeforeValidator(_reject_bool),
    Field(ge=-MAX_MAGNITUDE, le=MAX_MAGNITUDE, allow_inf_nan=False),
]
_PositiveFinite = Annotated[
    float,
    BeforeValidator(_reject_bool),
    Field(ge=MIN_POSITIVE, le=MAX_MAGNITUDE, allow_inf_nan=False),
]
# StrictInt | StrictFloat keeps ints as ints and rejects bools and strings.
_ChoiceValue = StrictInt | StrictFloat


def _clamp(x: float, low: float, high: float) -> float:
    return min(max(x, low), high)


class _DistributionBase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _Window(_DistributionBase):
    """Shared ``low < high`` check for continuous distributions."""

    low: _Finite
    high: _Finite

    @model_validator(mode="after")
    def _check_low_below_high(self) -> Self:
        if not self.low < self.high:
            raise ValueError(
                f"low must be less than high (got low={self.low}, high={self.high})"
            )
        return self

    def bounds(self) -> tuple[float, float]:
        """Closed support of the distribution."""
        return (self.low, self.high)


class Uniform(_Window):
    """Uniform on [low, high]."""

    type: Literal["uniform"] = "uniform"

    def sample(self, rng: random.Random) -> float:
        x = self.low + rng.random() * (self.high - self.low)
        return _clamp(x, self.low, self.high)


class TruncatedNormal(_Window):
    """Normal(mean, std) restricted to [low, high]."""

    type: Literal["truncated_normal"] = "truncated_normal"
    mean: _Finite
    std: _PositiveFinite

    @model_validator(mode="after")
    def _check_window_mass(self) -> Self:
        dist = NormalDist(self.mean, self.std)
        mass = dist.cdf(self.high) - dist.cdf(self.low)
        if mass < MIN_TRUNCATED_NORMAL_MASS:
            raise ValueError(
                f"[low, high] = [{self.low}, {self.high}] holds only "
                f"{mass:.3g} of the parent normal's probability mass "
                f"(mean={self.mean}, std={self.std}); at least "
                f"{MIN_TRUNCATED_NORMAL_MASS:g} is required"
            )
        return self

    def sample(self, rng: random.Random) -> float:
        dist = NormalDist(self.mean, self.std)
        p_low = dist.cdf(self.low)
        p_high = dist.cdf(self.high)
        p = p_low + rng.random() * (p_high - p_low)
        p = _clamp(p, _P_MIN, _P_MAX)
        return _clamp(dist.inv_cdf(p), self.low, self.high)


class TruncatedExponential(_Window):
    """Density proportional to exp(-x/scale) on [low, high]."""

    type: Literal["truncated_exponential"] = "truncated_exponential"
    scale: _PositiveFinite

    def sample(self, rng: random.Random) -> float:
        # CDF: F(x) = (1 - exp(-(x - low)/scale)) / (1 - exp(-w/scale)).
        mass = -math.expm1(-(self.high - self.low) / self.scale)
        x = self.low - self.scale * math.log1p(-rng.random() * mass)
        return _clamp(x, self.low, self.high)


class Choice(_DistributionBase):
    """One of ``values``, drawn independently with probability ~ ``weights``."""

    type: Literal["choice"] = "choice"
    values: list[_ChoiceValue] = Field(min_length=2)
    weights: list[_PositiveFinite] | None = None

    @model_validator(mode="after")
    def _check_values_and_weights(self) -> Self:
        for v in self.values:
            # Plain comparison, not math.isfinite, which overflows on huge ints.
            if not abs(v) <= MAX_MAGNITUDE:
                raise ValueError(
                    f"values must be finite with magnitude at most "
                    f"{MAX_MAGNITUDE:g} (got {v})"
                )
        if self.weights is not None and len(self.weights) != len(self.values):
            raise ValueError(
                f"weights must have one entry per value (got {len(self.weights)} "
                f"weights for {len(self.values)} values)"
            )
        return self

    def sample(self, rng: random.Random) -> int | float:
        return rng.choices(self.values, weights=self.weights, k=1)[0]

    def bounds(self) -> tuple[float, float]:
        """Closed support: the smallest and largest value."""
        return (float(min(self.values)), float(max(self.values)))


Distribution = Annotated[
    Uniform | TruncatedNormal | TruncatedExponential | Choice,
    Field(discriminator="type"),
]

_DISTRIBUTION_ADAPTER: TypeAdapter[Distribution] = TypeAdapter(Distribution)


def parse_distribution(raw: Mapping[str, Any]) -> Distribution:
    """Validate a raw mapping and return the matching distribution model.

    Raises ``pydantic.ValidationError`` (a ``ValueError``) when the mapping has
    an unknown or missing ``type``, an unexpected key, or violates any
    constraint of its type.
    """
    return _DISTRIBUTION_ADAPTER.validate_python(raw)


def format_distribution_error(exc: ValidationError) -> str:
    """One-line summary of a distribution validation failure.

    Each error becomes ``<location>: <message>`` (``spec`` when it has no
    location), joined by ``"; "``. Carries no input echo and no docs URL.
    """
    return "; ".join(
        f"{'.'.join(str(p) for p in err['loc']) or 'spec'}: {err['msg']}"
        for err in exc.errors(include_url=False)
    )
