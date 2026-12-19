"""Score already-admitted candidate features with a local linear model."""

from json import loads
from math import isfinite, sumprod
from pathlib import Path


WEIGHT_SCHEMA = "endpoint-ranking-linear-v1"


def load_weights(path: Path, family: str, feature_names: tuple[str, ...]) -> tuple[float, ...]:
    """Load weights for the exact candidate family and ordered feature schema."""
    model = loads(path.read_bytes())
    if (
        model.get("schema_version") != WEIGHT_SCHEMA
        or model.get("family") != family
        or model.get("feature_names") != list(feature_names)
    ):
        raise ValueError("incompatible candidate weight schema")
    weights = model.get("weights")
    if (
        not isinstance(weights, list)
        or len(weights) != len(feature_names)
        or not all(type(weight) in (int, float) and isfinite(weight) for weight in weights)
    ):
        raise ValueError("invalid candidate weights")
    return tuple(weights)


def rank_candidates(
    weights: tuple[float, ...], candidates: tuple[tuple[float, ...], ...]
) -> list[int]:
    """Return score-descending row indices, preserving input order on ties."""
    scores = [sumprod(weights, features) for features in candidates]
    return sorted(range(len(scores)), key=scores.__getitem__, reverse=True)
