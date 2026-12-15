"""Learn domain capability estimates from verified benchmark evidence.

The fit is a hierarchical bifactor item-response model. Each model has a
general factor and one deviation per observed domain. Each benchmark learns a
positive discrimination and an intercept. Percentage measurements use a
logistic link with the benchmark's registered random baseline. Other numeric
measurements use a standardised linear link.

The module has no benchmark IDs. Benchmark membership and directness come from
the registry tags carried into the snapshot builder. Missing cells add no
likelihood term. Old evidence loses precision, provider self-reports get a
learned offset, and a learned proxy loading keeps proxy tags weaker than direct
tags. The build stores posterior means, intervals, and explanation drivers.

A refinement (MODEL-190) nests in its parent domain. Its estimate starts from
the domain estimate, read without the refinement's own benchmarks, and adds a
partially pooled adjustment learned from every benchmark tagged to it. With
no refinement evidence the adjustment is zero and only its prior spread
remains, so the model keeps its domain value with a wider interval.
"""

from __future__ import annotations

import math
import random
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from functools import lru_cache
from typing import Any, Literal, cast

Direction = Literal["higher_is_better", "lower_is_better"]
Directness = Literal["direct", "proxy"]

_INTERVAL_Z = 1.2815515655446004  # central 80 percent interval
_STATIC_HALF_LIFE_DAYS = 365.0
_MIN_RECENCY = 0.25
_RIDGE_GENERAL = 1.0
_RIDGE_DOMAIN = 4.0
_RIDGE_ITEM = 0.25
# Two observations are the smallest sample that can establish an ordering and
# a non-zero within-item spread.  Keeping those items lets sparse domains rank
# their directly measured frontier; the prior still makes their intervals
# appropriately wide.
_MIN_ITEM_MODELS = 2
_DOMAIN_PRIOR_PRECISION = 0.25
_PROJECTION_PROXY_LOADING = 0.35
# The noise variance of one fresh, direct, standardised measurement around the
# model's domain capability (MODEL-206). Unit variance made the 80% intervals
# cover 94% of held-out direct cells. Held-out errors are larger for models
# measured directly on few benchmarks, so a model with fewer than
# _WELL_MEASURED direct measurements in a projection gets the sparse variance.
# Both are fitted by leave-one-cell-out predictive likelihood on held-out
# direct cells: scripts/capability_calibration.py writes the method and the
# coverage by evidence level to docs/research/capability-interval-calibration.md.
_OBSERVATION_VARIANCE = 0.45
_SPARSE_OBSERVATION_VARIANCE = 0.75
_WELL_MEASURED = 5
_EXCLUSION_CACHE_SIZE = 16
# The between-model spread of a refinement adjustment. A refinement's own
# estimate is pooled with this default, weighted as this many models, and
# clamped so thin evidence can neither remove nor dominate the widening.
_REFINEMENT_PRIOR_SD = 0.5
_REFINEMENT_POOL_MODELS = 3.0
_REFINEMENT_SD_BOUNDS = (0.25, 1.0)
#: The parent of a cross-domain refinement: it nests in the population prior.
ANY_PARENT = "any"


@dataclass(frozen=True)
class BenchmarkSpec:
    random_baseline: float | None = None
    sample_size: int | None = None
    direction: Direction = "higher_is_better"


@dataclass(frozen=True)
class CapabilityObservation:
    model_id: str
    benchmark_id: str
    value: float
    unit: str | None
    measured_by: str
    date: date
    record_id: str
    version: str | None
    domains: tuple[tuple[str, Directness], ...]
    #: Refinement weight keys (``domain/refinement``) the benchmark is tagged to.
    refinements: tuple[tuple[str, Directness], ...] = ()


@dataclass(frozen=True)
class CapabilityEstimate:
    value: float
    low: float
    high: float
    sd: float


@dataclass(frozen=True)
class RefinementEstimate:
    value: float
    low: float
    high: float
    sd: float
    #: Refinement-tagged measurements behind the adjustment; 0 is the fallback.
    evidence_count: int


def _interval(mean: float, sd: float) -> tuple[float, float, float, float]:
    return mean, mean - _INTERVAL_Z * sd, mean + _INTERVAL_Z * sd, sd


def refinement_parent(key: str) -> str:
    return key.split("/", 1)[0]


def population_prior() -> CapabilityEstimate:
    """What the projection knows of a model with no tagged evidence at all."""
    return CapabilityEstimate(*_interval(0.0, math.sqrt(1 / _DOMAIN_PRIOR_PRECISION)))


def refinement_fallback(base: Any, prior_sd: float) -> RefinementEstimate:
    """The parent estimate with the adjustment's prior spread added, no evidence."""
    sd = math.sqrt(base.sd**2 + prior_sd**2)
    return RefinementEstimate(*_interval(base.value, sd), evidence_count=0)


@dataclass(frozen=True)
class EstimateDriver:
    record_id: str
    benchmark_id: str
    version: str | None
    loading: float
    weight: float
    recency_weight: float


@dataclass(frozen=True)
class DirectnessFit:
    direct_loading: float = 1.0
    proxy_loading: float = 0.35


@dataclass(frozen=True)
class ItemFit:
    id: str
    benchmark_id: str
    version: str | None
    link: Literal["logistic", "linear"]
    direction: Direction
    domains: tuple[tuple[str, Directness], ...]
    discrimination: float
    intercept: float
    residual_sd: float
    random_baseline: float
    center: float
    scale: float
    sample_size: int
    models: int

    def information(self, ability: float) -> float:
        """Fisher information on the raw measurement scale."""
        if self.link == "logistic":
            probability = self.random_baseline + (1 - self.random_baseline) * _sigmoid(
                self.discrimination * ability + self.intercept
            )
            slope = self.discrimination * max(
                1e-9,
                (probability - self.random_baseline)
                * (1 - probability)
                / max(1e-9, 1 - self.random_baseline),
            )
            variance = self.residual_sd**2 + max(
                1e-6, probability * (1 - probability) / self.sample_size
            )
            return slope * slope / variance
        return self.discrimination**2 / max(1e-9, self.residual_sd**2)


@dataclass(frozen=True)
class BacktestResult:
    cells: int
    model_rmse: float
    naive_rmse: float


@dataclass
class _ModelFit:
    model_id: str
    dimensions: tuple[str, ...]
    values: list[float]
    covariance: list[list[float]] = field(default_factory=list)


@dataclass
class _Prepared:
    observation: CapabilityObservation
    item_id: str
    target: float
    base_weight: float
    recency_weight: float


@dataclass
class CapabilityFit:
    as_of: date
    items: dict[str, ItemFit]
    models: dict[str, _ModelFit]
    domain_sd: dict[str, float]
    source_offsets: dict[str, float]
    directness: DirectnessFit
    drivers: dict[tuple[str, str], tuple[EstimateDriver, ...]]
    domain_estimates: dict[tuple[str, str], CapabilityEstimate] = field(default_factory=dict)
    refinement_prior_sd: dict[str, float] = field(default_factory=dict)
    refinement_estimates: dict[tuple[str, str], RefinementEstimate] = field(default_factory=dict)
    refinement_drivers: dict[tuple[str, str], tuple[EstimateDriver, ...]] = field(
        default_factory=dict
    )

    def estimate(self, model_id: str, domain: str) -> CapabilityEstimate | None:
        domain_estimate = self.domain_estimates.get((model_id, domain))
        if domain_estimate is not None:
            return domain_estimate
        model = self.models.get(model_id)
        if model is None or not model.covariance or domain not in model.dimensions:
            return None
        weights = [1.0 if dimension == "g" else 1.0 if dimension == domain else 0.0
                   for dimension in model.dimensions]
        mean = sum(weight * value for weight, value in zip(weights, model.values))
        variance = sum(
            weights[i] * model.covariance[i][j] * weights[j]
            for i in range(len(weights))
            for j in range(len(weights))
        )
        sd = math.sqrt(max(variance, 1e-9))
        return CapabilityEstimate(mean, mean - _INTERVAL_Z * sd, mean + _INTERVAL_Z * sd, sd)

    def explain(self, model_id: str, domain: str, *, limit: int = 8) -> tuple[EstimateDriver, ...]:
        return self.drivers.get((model_id, domain), ())[:limit]

    def cited_records(self, model_id: str, dimension: str, cited: set[str] | frozenset[str],
                      refinement_benchmarks: Iterable[str] = ()) -> tuple[str, ...]:
        """Citations used by an estimate, before explanation drivers are truncated."""
        if "/" not in dimension:
            drivers = self.drivers.get((model_id, dimension), ())
        else:
            parent = self.drivers.get((model_id, refinement_parent(dimension)), ())
            if (model_id, dimension) in self.refinement_estimates:
                own = set(refinement_benchmarks)
                drivers = (*self.refinement_drivers.get((model_id, dimension), ()),
                           *(row for row in parent if row.benchmark_id not in own))
            else:
                drivers = parent
        return tuple(sorted({row.record_id for row in drivers if row.record_id in cited}))

    def refinement_estimate(self, model_id: str, key: str) -> RefinementEstimate | None:
        """The nested estimate for ``key``, or the widened parent estimate without evidence."""
        stored = self.refinement_estimates.get((model_id, key))
        if stored is not None:
            return stored
        prior_sd = self.refinement_prior_sd.get(key)
        if prior_sd is None:
            return None
        parent = refinement_parent(key)
        if parent == ANY_PARENT:
            base = population_prior() if model_id in self.models else None
        else:
            base = self.estimate(model_id, parent)
        return None if base is None else refinement_fallback(base, prior_sd)

    def explain_refinement(self, model_id: str, key: str, *,
                           limit: int = 8) -> tuple[EstimateDriver, ...]:
        return self.refinement_drivers.get((model_id, key), ())[:limit]

    def predict(self, model_id: str, benchmark_id: str, version: str | None = None) -> float | None:
        item = _find_item(self.items, benchmark_id, version)
        model = self.models.get(model_id)
        if item is None or model is None:
            return None
        theta = _theta(model, item.domains, self.directness.proxy_loading)
        linear = item.discrimination * theta + item.intercept
        if item.link == "logistic":
            p = item.random_baseline + (1 - item.random_baseline) * _sigmoid(linear)
            value = 100 * p
        else:
            value = item.center + item.scale * linear
        if item.direction == "lower_is_better":
            return 100 - value if item.link == "logistic" else -value
        return value

    def to_payload(self, model_ids: Iterable[str] | None = None) -> dict[str, object]:
        keep = set(self.models) if model_ids is None else set(model_ids)
        domains = sorted(self.domain_sd)
        estimates: dict[str, dict[str, list[float]]] = {}
        driver_rows: dict[str, dict[str, list[list[object]]]] = {}
        for model_id in sorted(keep & set(self.models)):
            by_domain: dict[str, list[float]] = {}
            by_driver: dict[str, list[list[object]]] = {}
            for domain in domains:
                estimate = self.estimate(model_id, domain)
                if estimate is None:
                    continue
                by_domain[domain] = [_round(estimate.value), _round(estimate.low),
                                     _round(estimate.high), _round(estimate.sd)]
                rows = self.explain(model_id, domain)
                if rows:
                    by_driver[domain] = [
                        [row.record_id, row.benchmark_id, row.version,
                         _round(row.loading), _round(row.weight), _round(row.recency_weight)]
                        for row in rows
                    ]
            if by_domain:
                estimates[model_id] = by_domain
            if by_driver:
                driver_rows[model_id] = by_driver
        payload: dict[str, object] = {
            "method": "hierarchical-bifactor-irt",
            "as_of": self.as_of.isoformat(),
            "directness": {
                "direct_loading": _round(self.directness.direct_loading),
                "proxy_loading": _round(self.directness.proxy_loading),
            },
            "source_offsets": {key: _round(value) for key, value in sorted(
                self.source_offsets.items()
            )},
            "domain_sd": {key: _round(value) for key, value in sorted(self.domain_sd.items())},
            "items": {
                key: {
                    "benchmark": item.benchmark_id,
                    "version": item.version,
                    "link": item.link,
                    "direction": item.direction,
                    "domains": [list(tag) for tag in item.domains],
                    "discrimination": _round(item.discrimination),
                    "intercept": _round(item.intercept),
                    "residual_sd": _round(item.residual_sd),
                    "random_baseline": _round(item.random_baseline),
                    "center": _round(item.center),
                    "scale": _round(item.scale),
                    "sample_size": item.sample_size,
                    "models": item.models,
                }
                for key, item in sorted(self.items.items())
            },
            "estimates": estimates,
            "drivers": driver_rows,
        }
        if self.refinement_prior_sd:
            payload.update(self._refinement_payload(keep))
        return payload

    def _refinement_payload(self, keep: set[str]) -> dict[str, object]:
        estimates: dict[str, dict[str, list[float]]] = {}
        drivers: dict[str, dict[str, list[list[object]]]] = {}
        for (model_id, key), estimate in sorted(self.refinement_estimates.items()):
            if model_id not in keep:
                continue
            estimates.setdefault(model_id, {})[key] = [
                _round(estimate.value), _round(estimate.low), _round(estimate.high),
                _round(estimate.sd), estimate.evidence_count,
            ]
            drivers.setdefault(model_id, {})[key] = [
                [row.record_id, row.benchmark_id, row.version,
                 _round(row.loading), _round(row.weight), _round(row.recency_weight)]
                for row in self.explain_refinement(model_id, key)
            ]
        return {
            "refinement_prior_sd": {
                key: _round(value) for key, value in sorted(self.refinement_prior_sd.items())
            },
            "refinement_estimates": estimates,
            "refinement_drivers": drivers,
        }


def _round(value: float) -> float:
    # Interpreter/libm differences can perturb the fitted value in the final
    # few decimal places. Keep more precision than the evidence supports while
    # making the canonical snapshot stable across supported Python versions.
    return round(float(value), 9)


def _sigmoid(value: float) -> float:
    if value >= 0:
        return 1 / (1 + math.exp(-min(value, 700)))
    exp = math.exp(max(value, -700))
    return exp / (1 + exp)


def _logit(value: float) -> float:
    value = min(max(value, 1e-4), 1 - 1e-4)
    return math.log(value / (1 - value))


def _solve(matrix: list[list[float]], vector: list[float]) -> list[float]:
    """Solve a small positive-definite system with deterministic elimination."""
    size = len(vector)
    augmented = [list(row) + [vector[index]] for index, row in enumerate(matrix)]
    for pivot in range(size):
        row = max(range(pivot, size), key=lambda index: abs(augmented[index][pivot]))
        augmented[pivot], augmented[row] = augmented[row], augmented[pivot]
        divisor = augmented[pivot][pivot]
        if abs(divisor) < 1e-12:
            divisor = 1e-12
        for column in range(pivot, size + 1):
            augmented[pivot][column] /= divisor
        for index in range(size):
            if index == pivot:
                continue
            factor = augmented[index][pivot]
            for column in range(pivot, size + 1):
                augmented[index][column] -= factor * augmented[pivot][column]
    return [augmented[index][-1] for index in range(size)]


def _inverse(matrix: list[list[float]]) -> list[list[float]]:
    size = len(matrix)
    columns = [
        _solve(matrix, [1.0 if row == column else 0.0 for row in range(size)])
        for column in range(size)
    ]
    return [[columns[column][row] for column in range(size)] for row in range(size)]


def _recency(observed: date, as_of: date) -> float:
    age = max(0, (as_of - observed).days)
    return float(max(_MIN_RECENCY, 0.5 ** (age / _STATIC_HALF_LIFE_DAYS)))


def _item_ids(observations: Sequence[CapabilityObservation]) -> dict[int, str]:
    versions: dict[str, set[str | None]] = defaultdict(set)
    for row in observations:
        versions[row.benchmark_id].add(row.version)
    return {
        index: row.benchmark_id
        if len(versions[row.benchmark_id]) == 1
        else f"{row.benchmark_id}@{row.version or 'unversioned'}"
        for index, row in enumerate(observations)
    }


def _loading(tags: Sequence[tuple[str, Directness]], proxy: float) -> dict[str, float]:
    values = {
        domain: 1.0 if directness == "direct" else proxy
        for domain, directness in tags
    }
    total = sum(values.values()) or 1.0
    return {"g": 1.0, **{domain: value / total for domain, value in values.items()}}


def _theta(model: _ModelFit, tags: Sequence[tuple[str, Directness]], proxy: float) -> float:
    coefficients = _loading(tags, proxy)
    by_dimension = dict(zip(model.dimensions, model.values))
    return sum(coefficient * by_dimension.get(dimension, 0.0)
               for dimension, coefficient in coefficients.items())


def _find_item(items: Mapping[str, ItemFit], benchmark: str,
               version: str | None) -> ItemFit | None:
    found = [item for item in items.values()
             if item.benchmark_id == benchmark and (version is None or item.version == version)]
    return found[0] if len(found) == 1 else None


def _prepare(
    observations: Sequence[CapabilityObservation],
    specs: Mapping[str, BenchmarkSpec],
    as_of: date,
) -> tuple[dict[str, ItemFit], list[_Prepared]]:
    ordered = sorted(observations, key=lambda row: (
        row.benchmark_id, row.version or "", row.model_id, row.measured_by, row.record_id
    ))
    ids = _item_ids(ordered)
    grouped: dict[str, list[CapabilityObservation]] = defaultdict(list)
    for index, row in enumerate(ordered):
        if row.domains and math.isfinite(row.value):
            grouped[ids[index]].append(row)
    items: dict[str, ItemFit] = {}
    prepared: list[_Prepared] = []
    for item_id, rows in sorted(grouped.items()):
        models = len({row.model_id for row in rows})
        if models < _MIN_ITEM_MODELS:
            continue
        first = rows[0]
        spec = specs.get(first.benchmark_id, BenchmarkSpec())
        percent = (first.unit or "").casefold() in {"percent", "%", "percentage"}
        baseline = 0.0
        if (percent and spec.direction == "higher_is_better"
                and spec.random_baseline is not None):
            registered = spec.random_baseline
            baseline = min(0.5, max(0.0, registered if registered <= 1 else registered / 100))
        sample_size = min(3000, max(100, spec.sample_size or 300))
        raw = [
            (100 - row.value if percent else -row.value)
            if spec.direction == "lower_is_better" else row.value
            for row in rows
        ]
        if percent:
            center, scale = 0.0, 1.0
            targets = [_logit((value / 100 - baseline) / max(1e-9, 1 - baseline))
                       for value in raw]
            link: Literal["logistic", "linear"] = "logistic"
        else:
            center = sum(raw) / len(raw)
            variance = sum((value - center) ** 2 for value in raw) / max(1, len(raw) - 1)
            scale = math.sqrt(variance) or 1.0
            targets = [(value - center) / scale for value in raw]
            link = "linear"
        intercept = sum(targets) / len(targets)
        item = ItemFit(
            id=item_id,
            benchmark_id=first.benchmark_id,
            version=first.version,
            link=link,
            direction=spec.direction,
            domains=tuple(sorted(first.domains)),
            discrimination=1.0,
            intercept=intercept,
            residual_sd=0.35,
            random_baseline=baseline,
            center=center,
            scale=scale,
            sample_size=sample_size,
            models=models,
        )
        items[item_id] = item
        for row, target in zip(rows, targets):
            recency = _recency(row.date, as_of)
            if link == "logistic":
                oriented = 100 - row.value if spec.direction == "lower_is_better" else row.value
                probability = min(max(oriented / 100, 1e-4), 1 - 1e-4)
                slope = max(1e-4, (probability - baseline) * (1 - probability)
                            / max(1e-9, 1 - baseline))
                raw_variance = 0.04**2 + probability * (1 - probability) / sample_size
                base_weight = recency * slope * slope / raw_variance
            else:
                base_weight = recency
            prepared.append(_Prepared(row, item_id, target, base_weight, recency))
    return items, prepared


def _domain_estimates(
    items: Mapping[str, ItemFit],
    rows: Sequence[_Prepared],
) -> tuple[
    dict[tuple[str, str], CapabilityEstimate],
    dict[tuple[str, str], tuple[EstimateDriver, ...]],
]:
    """Project every domain from its own tagged measurements.

    The bifactor fit may use one item for a direct domain and, at a lower
    loading, for a proxy domain. Its other factors must not then order another
    domain. This projection uses only rows tagged to the requested domain.
    Positive within-item scores make it monotone in each observed value, while
    proxy loadings add less precision and therefore leave broader intervals.
    """
    domains = {domain for item in items.values() for domain, _ in item.domains}
    estimates: dict[tuple[str, str], CapabilityEstimate] = {}
    drivers: dict[tuple[str, str], tuple[EstimateDriver, ...]] = {}

    for domain in sorted(domains):
        domain_rows = [
            row
            for row in rows
            if domain in dict(items[row.item_id].domains)
        ]
        direct = Counter(
            row.observation.model_id for row in domain_rows
            if dict(items[row.item_id].domains)[domain] == "direct"
        )
        scores: dict[str, list[tuple[_Prepared, float, float]]] = defaultdict(list)
        for row, z_score in _item_zscores(domain_rows):
            directness_loading = _projection_loading(items[row.item_id].domains, domain)
            precision = _projection_precision(
                directness_loading, row.recency_weight,
                observation_variance(direct[row.observation.model_id]))
            scores[row.observation.model_id].append((row, z_score, precision))

        for model_id, model_rows in sorted(scores.items()):
            precision = _DOMAIN_PRIOR_PRECISION + sum(
                weight for _, _, weight in model_rows
            )
            mean = sum(weight * value for _, value, weight in model_rows) / precision
            sd = math.sqrt(1 / precision)
            estimates[(model_id, domain)] = CapabilityEstimate(
                mean,
                mean - _INTERVAL_Z * sd,
                mean + _INTERVAL_Z * sd,
                sd,
            )
            drivers[(model_id, domain)] = _projection_drivers(
                model_rows,
                lambda row, domain=domain: _projection_loading(items[row.item_id].domains, domain),
            )

    return estimates, drivers


def _item_zscores(rows: Sequence[_Prepared]) -> list[tuple[_Prepared, float]]:
    """Each row's standardised score within its item, items in ID order."""
    by_item: dict[str, list[_Prepared]] = defaultdict(list)
    for row in rows:
        by_item[row.item_id].append(row)
    out = []
    for _item_id, item_rows in sorted(by_item.items()):
        targets = [row.target for row in item_rows]
        center = sum(targets) / len(targets)
        spread = math.sqrt(
            sum((value - center) ** 2 for value in targets)
            / max(1, len(targets) - 1)
        ) or 1.0
        out.extend((row, (value - center) / spread) for row, value in zip(item_rows, targets))
    return out


def _projection_loading(tags: Sequence[tuple[str, Directness]], tag: str) -> float:
    return 1.0 if dict(tags)[tag] == "direct" else _PROJECTION_PROXY_LOADING


def observation_variance(direct: int) -> float:
    """The noise variance of one measurement for a model with ``direct`` direct measurements."""
    return _OBSERVATION_VARIANCE if direct >= _WELL_MEASURED else _SPARSE_OBSERVATION_VARIANCE


def _projection_precision(loading: float, recency: float, variance: float) -> float:
    """What one standardised measurement adds to a projected estimate's precision."""
    return loading**2 * recency / variance


def _projection_drivers(
    model_rows: Sequence[tuple[_Prepared, float, float]], loading: Any,
) -> tuple[EstimateDriver, ...]:
    total = sum(weight for _, _, weight in model_rows) or 1.0
    driver_rows = [
        EstimateDriver(
            row.observation.record_id,
            row.observation.benchmark_id,
            row.observation.version,
            loading(row),
            weight / total,
            row.recency_weight,
        )
        for row, _, weight in model_rows
    ]
    driver_rows.sort(key=lambda driver: (-driver.weight, driver.record_id))
    return tuple(driver_rows)


def _refinement_estimates(
    items: Mapping[str, ItemFit],
    rows: Sequence[_Prepared],
    observations: Sequence[CapabilityObservation],
    benchmark_specs: Mapping[str, BenchmarkSpec],
    as_of: date,
) -> tuple[
    dict[str, float],
    dict[tuple[str, str], RefinementEstimate],
    dict[tuple[str, str], tuple[EstimateDriver, ...]],
]:
    """Nest each refinement in its parent: a domain prior plus pooled evidence.

    The prior is the parent's projection over its benchmarks *not* tagged to
    the refinement, so no measurement counts twice, widened by the
    refinement's between-model spread. That spread is estimated by method of
    moments across models with refinement evidence and pooled toward
    ``_REFINEMENT_PRIOR_SD``; with no evidence a model keeps the prior.
    """
    keys = sorted({key for row in observations for key, _ in row.refinements})
    if not keys:
        return {}, {}, {}
    tagged = [replace(row, domains=row.refinements) for row in observations if row.refinements]
    refinement_items, refinement_rows = _prepare(tagged, benchmark_specs, as_of)
    zscores = _item_zscores(refinement_rows)
    domain_zscores = _item_zscores(rows)

    prior_sd: dict[str, float] = {}
    estimates: dict[tuple[str, str], RefinementEstimate] = {}
    drivers: dict[tuple[str, str], tuple[EstimateDriver, ...]] = {}
    for key in keys:
        parent = refinement_parent(key)
        own = {row.benchmark_id for row in observations if key in dict(row.refinements)}
        base_rows = [
            (row, z_score) for row, z_score in domain_zscores
            if parent != ANY_PARENT and parent in dict(items[row.item_id].domains)
            and row.observation.benchmark_id not in own
        ]
        own_rows = [
            (row, z_score) for row, z_score in zscores
            if key in dict(refinement_items[row.item_id].domains)
        ]
        base_direct = Counter(
            row.observation.model_id for row, _ in base_rows
            if dict(items[row.item_id].domains)[parent] == "direct"
        )
        own_direct = Counter(
            row.observation.model_id for row, _ in own_rows
            if dict(refinement_items[row.item_id].domains)[key] == "direct"
        )
        base_scores: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for row, z_score in base_rows:
            weight = _projection_precision(
                _projection_loading(items[row.item_id].domains, parent), row.recency_weight,
                observation_variance(base_direct[row.observation.model_id]))
            base_scores[row.observation.model_id].append((z_score, weight))
        scores: dict[str, list[tuple[_Prepared, float, float]]] = defaultdict(list)
        for row, z_score in own_rows:
            weight = _projection_precision(
                _projection_loading(refinement_items[row.item_id].domains, key),
                row.recency_weight, observation_variance(own_direct[row.observation.model_id]))
            scores[row.observation.model_id].append((row, z_score, weight))

        def base(model_id: str) -> tuple[float, float]:
            parts = base_scores.get(model_id, ())
            precision = _DOMAIN_PRIOR_PRECISION + sum(weight for _, weight in parts)
            return sum(weight * z for z, weight in parts) / precision, 1 / precision

        deviations = []
        for model_id, model_rows in sorted(scores.items()):
            precision = sum(weight for _, _, weight in model_rows)
            mean = sum(weight * z for _, z, weight in model_rows) / precision
            base_mean, base_variance = base(model_id)
            deviations.append((mean - base_mean) ** 2 - 1 / precision - base_variance)
        observed = max(0.0, sum(deviations) / len(deviations)) if deviations else 0.0
        pooled = (len(deviations) * observed + _REFINEMENT_POOL_MODELS * _REFINEMENT_PRIOR_SD**2) \
            / (len(deviations) + _REFINEMENT_POOL_MODELS)
        low, high = _REFINEMENT_SD_BOUNDS
        prior_sd[key] = min(high, max(low, math.sqrt(pooled)))

        for model_id, model_rows in sorted(scores.items()):
            base_mean, base_variance = base(model_id)
            prior_variance = base_variance + prior_sd[key] ** 2
            precision = 1 / prior_variance + sum(weight for _, _, weight in model_rows)
            mean = (base_mean / prior_variance
                    + sum(weight * z for _, z, weight in model_rows)) / precision
            estimates[(model_id, key)] = RefinementEstimate(
                *_interval(mean, math.sqrt(1 / precision)), evidence_count=len(model_rows)
            )
            drivers[(model_id, key)] = _projection_drivers(
                model_rows,
                lambda row, key=key: _projection_loading(
                    refinement_items[row.item_id].domains, key
                ),
            )
    return prior_sd, estimates, drivers


def fit_capabilities(
    observations: Iterable[CapabilityObservation],
    benchmark_specs: Mapping[str, BenchmarkSpec],
    *,
    as_of: date,
    sweeps: int = 60,
) -> CapabilityFit:
    """Fit all admitted evidence. Input order does not change the result."""
    rows_in = tuple(observations)
    items, rows = _prepare(rows_in, benchmark_specs, as_of)
    by_model: dict[str, list[_Prepared]] = defaultdict(list)
    by_item: dict[str, list[_Prepared]] = defaultdict(list)
    domains = sorted({domain for row in rows for domain, _ in row.observation.domains})
    for row in rows:
        by_model[row.observation.model_id].append(row)
        by_item[row.item_id].append(row)
    models = {
        model_id: _ModelFit(
            model_id,
            ("g", *sorted({domain for row in model_rows
                            for domain, _ in row.observation.domains})),
            [0.0] * (1 + len({domain for row in model_rows
                              for domain, _ in row.observation.domains})),
        )
        for model_id, model_rows in sorted(by_model.items())
    }
    source_offsets = {kind: 0.0 for kind in sorted({row.observation.measured_by for row in rows})}
    proxy = 0.35

    for _ in range(sweeps):
        before = {model_id: tuple(model.values) for model_id, model in models.items()}
        for model_id, model in models.items():
            index = {dimension: position for position, dimension in enumerate(model.dimensions)}
            size = len(index)
            matrix = [[0.0] * size for _ in range(size)]
            vector = [0.0] * size
            for position, dimension in enumerate(model.dimensions):
                matrix[position][position] = (_RIDGE_GENERAL if dimension == "g"
                                               else _RIDGE_DOMAIN)
            for row in by_model[model_id]:
                item = items[row.item_id]
                coefficients = _loading(item.domains, proxy)
                design = [item.discrimination * coefficients.get(dimension, 0.0)
                          for dimension in model.dimensions]
                target = (row.target - item.intercept
                          - source_offsets.get(row.observation.measured_by, 0.0))
                weight = row.base_weight / max(0.02, item.residual_sd**2)
                for i in range(size):
                    vector[i] += weight * design[i] * target
                    for j in range(size):
                        matrix[i][j] += weight * design[i] * design[j]
            model.values = _solve(matrix, vector)

        next_items = {}
        for item_id, item in items.items():
            item_rows = by_item[item_id]
            xs = [_theta(models[row.observation.model_id], item.domains, proxy)
                  for row in item_rows]
            ys = [row.target - source_offsets.get(row.observation.measured_by, 0.0)
                  for row in item_rows]
            weights = [row.base_weight for row in item_rows]
            sw = sum(weights) + _RIDGE_ITEM
            sx = sum(weight * x for weight, x in zip(weights, xs))
            sy = sum(weight * y for weight, y in zip(weights, ys))
            sxx = sum(weight * x * x for weight, x in zip(weights, xs)) + _RIDGE_ITEM
            sxy = sum(weight * x * y for weight, x, y in zip(weights, xs, ys)) + _RIDGE_ITEM
            determinant = sw * sxx - sx * sx
            if determinant > 1e-9:
                discrimination = max(0.05, min(6.0, (sw * sxy - sx * sy) / determinant))
                intercept = (sy - discrimination * sx) / sw
            else:
                discrimination, intercept = item.discrimination, item.intercept
            residuals = [y - (intercept + discrimination * x) for x, y in zip(xs, ys)]
            residual_sd = math.sqrt(
                (sum(weight * residual * residual for weight, residual in zip(weights, residuals))
                 + 10 * 0.35**2)
                / (sum(weights) + 10)
            )
            next_items[item_id] = ItemFit(
                **{**item.__dict__, "discrimination": discrimination,
                   "intercept": intercept, "residual_sd": max(0.05, residual_sd)}
            )
        items = next_items

        for kind in source_offsets:
            if kind in {"independent", "independent_evaluator", "benchmark_author", "modelspec",
                        "outcome_protocol"}:
                source_offsets[kind] = 0.0
                continue
            kind_rows = [row for row in rows if row.observation.measured_by == kind]
            residuals = []
            weights = []
            for row in kind_rows:
                item = items[row.item_id]
                predicted = item.intercept + item.discrimination * _theta(
                    models[row.observation.model_id], item.domains, proxy
                )
                residuals.append(row.target - predicted)
                weights.append(row.base_weight)
            source_offsets[kind] = (
                sum(weight * residual for weight, residual in zip(weights, residuals))
                / (sum(weights) + 4.0)
            ) if residuals else 0.0

        proxy_rows = [row for row in rows
                      if any(directness == "proxy" for _, directness in row.observation.domains)]
        if proxy_rows:
            candidates = [0.1 + 0.05 * index for index in range(17)]
            proxy = min(candidates, key=lambda candidate: sum(
                row.base_weight * (
                    row.target
                    - items[row.item_id].intercept
                    - source_offsets.get(row.observation.measured_by, 0.0)
                    - items[row.item_id].discrimination * _theta(
                        models[row.observation.model_id], items[row.item_id].domains, candidate
                    )
                ) ** 2
                for row in proxy_rows
            ) + 0.2 * (candidate - 0.35) ** 2)
        moved = max((abs(value - prior[position])
                     for model_id, model in models.items()
                     for position, value in enumerate(model.values)
                     for prior in [before[model_id]]), default=0.0)
        if moved < 1e-7:
            break

    general = [model.values[0] for model in models.values() if len(by_model[model.model_id]) >= 2]
    mean = sum(general) / len(general) if general else 0.0
    sd = math.sqrt(sum((value - mean) ** 2 for value in general) / len(general)) if general else 1.0
    sd = sd or 1.0
    for model in models.values():
        model.values = [(value - mean if index == 0 else value) / sd
                        for index, value in enumerate(model.values)]
    items = {
        key: ItemFit(**{**item.__dict__,
                        "discrimination": item.discrimination * sd,
                        "intercept": item.intercept + item.discrimination * mean})
        for key, item in items.items()
    }

    domain_sd = {}
    for domain in domains:
        values = [model.values[model.dimensions.index(domain)]
                  for model in models.values() if domain in model.dimensions]
        spread = math.sqrt(sum(value * value for value in values) / len(values)) if values else 0.5
        domain_sd[domain] = min(1.2, max(0.2, spread))

    for model_id, model in models.items():
        index = {dimension: position for position, dimension in enumerate(model.dimensions)}
        size = len(index)
        matrix = [[0.0] * size for _ in range(size)]
        for position, dimension in enumerate(model.dimensions):
            matrix[position][position] = (_RIDGE_GENERAL if dimension == "g"
                                           else 1 / domain_sd.get(dimension, 0.5) ** 2)
        for row in by_model[model_id]:
            item = items[row.item_id]
            coefficients = _loading(item.domains, proxy)
            design = [item.discrimination * coefficients.get(dimension, 0.0)
                      for dimension in model.dimensions]
            weight = row.base_weight / max(0.02, item.residual_sd**2)
            for i in range(size):
                for j in range(size):
                    matrix[i][j] += weight * design[i] * design[j]
        model.covariance = _inverse(matrix)

    drivers: dict[tuple[str, str], tuple[EstimateDriver, ...]] = {}
    for model_id, model_rows in by_model.items():
        for domain in domains:
            driver_candidates: list[EstimateDriver] = []
            for row in model_rows:
                item = items[row.item_id]
                coefficients = _loading(item.domains, proxy)
                domain_loading = coefficients.get(domain, 0.0)
                loading = item.discrimination * domain_loading
                if loading <= 0:
                    continue
                weight = row.base_weight * loading * loading / max(0.02, item.residual_sd**2)
                driver_candidates.append(EstimateDriver(
                    row.observation.record_id,
                    row.observation.benchmark_id,
                    row.observation.version,
                    loading,
                    weight,
                    row.recency_weight,
                ))
            total = sum(driver.weight for driver in driver_candidates) or 1.0
            normalised = [EstimateDriver(
                driver.record_id, driver.benchmark_id, driver.version, driver.loading,
                driver.weight / total, driver.recency_weight,
            ) for driver in driver_candidates]
            normalised.sort(key=lambda driver: (-driver.weight, driver.record_id))
            drivers[(model_id, domain)] = tuple(normalised)

    domain_estimates, domain_drivers = _domain_estimates(items, rows)
    drivers.update(domain_drivers)
    refinement_prior_sd, refinement_estimates, refinement_drivers = _refinement_estimates(
        items, rows, rows_in, benchmark_specs, as_of
    )

    return CapabilityFit(
        as_of=as_of,
        items=items,
        models=models,
        domain_sd=domain_sd,
        source_offsets=source_offsets,
        directness=DirectnessFit(proxy_loading=proxy),
        drivers=drivers,
        domain_estimates=domain_estimates,
        refinement_prior_sd=refinement_prior_sd,
        refinement_estimates=refinement_estimates,
        refinement_drivers=refinement_drivers,
    )


class BenchmarkExclusionView:
    """A per-spec snapshot view with selected benchmark evidence removed."""

    def __init__(self, base: Any, excluded: frozenset[str], fit: CapabilityFit) -> None:
        self._base = base
        self.excluded_benchmarks = tuple(sorted(excluded))
        self._excluded = excluded
        self._fit = fit
        self._cited_evidence_ids = {row.record_id for _, row in base.corpus_evidence()
                                    if row.cited}
        payload = fit.to_payload()
        self.capability_method = payload["method"]
        self.capability_items = payload["items"]
        self.capability_source_offsets = payload["source_offsets"]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    def evidence(self, cid: str, benchmark_id: str, **qualifiers: Any) -> Sequence[Any]:
        if benchmark_id in self._excluded:
            return ()
        return self._base.evidence(cid, benchmark_id, **qualifiers)

    def evidence_where(self, benchmark_id: str, op: str, arg: Any, **qualifiers: Any) -> Any:
        if benchmark_id not in self._excluded:
            return self._base.evidence_where(benchmark_id, op, arg, **qualifiers)
        from decision.snapshot_loader import Bitset3

        everyone = (1 << len(self.candidates())) - 1
        return Bitset3(0, 0, everyone)

    def evidence_for_domain(self, cid: str, domain_id: str) -> Sequence[Any]:
        return tuple(
            row
            for row in self._base.evidence_for_domain(cid, domain_id)
            if row.benchmark_id not in self._excluded
        )

    def capability_estimate(self, cid: str, domain_id: str) -> Any:
        from decision.snapshot_loader import CapabilityEstimateValue

        estimate = self._fit.estimate(self.model_of(cid), domain_id)
        if estimate is None:
            return None
        return CapabilityEstimateValue(estimate.value, estimate.low, estimate.high, estimate.sd)

    def capability_drivers(self, cid: str, domain_id: str) -> Sequence[Any]:
        from decision.snapshot_loader import CapabilityDriverValue

        return tuple(
            CapabilityDriverValue(
                row.record_id,
                row.benchmark_id,
                row.version,
                row.loading,
                row.weight,
                row.recency_weight,
            )
            for row in self._fit.explain(self.model_of(cid), domain_id)
        )

    def estimate_cited_records(self, cid: str, dimension: str) -> tuple[str, ...]:
        benchmarks = (benchmark for benchmark, _ in self.refinement_benchmarks(dimension)) \
            if "/" in dimension else ()
        return self._fit.cited_records(self.model_of(cid), dimension,
                                       self._cited_evidence_ids, benchmarks)

    def refinement_estimate(self, cid: str, key: str) -> Any:
        from decision.snapshot_loader import CapabilityEstimateValue, RefinementEstimateValue

        if key not in self._base.refinement_keys() or not self._base.refinement_eligible(cid, key):
            return None
        estimate = self._fit.refinement_estimate(self.model_of(cid), key)
        if estimate is None:
            return None
        return RefinementEstimateValue(
            CapabilityEstimateValue(estimate.value, estimate.low, estimate.high, estimate.sd),
            estimate.evidence_count,
        )

    def refinement_drivers(self, cid: str, key: str) -> Sequence[Any]:
        from decision.snapshot_loader import CapabilityDriverValue

        return tuple(
            CapabilityDriverValue(
                row.record_id, row.benchmark_id, row.version,
                row.loading, row.weight, row.recency_weight,
            )
            for row in self._fit.explain_refinement(self.model_of(cid), key)
        )

    def evidence_record(self, cid: str, record_id: str) -> Any:
        row = self._base.evidence_record(cid, record_id)
        if row is not None and row.benchmark_id in self._excluded:
            return None
        return row

    def baseline_capability_estimate(self, cid: str, domain_id: str) -> Any:
        return self._base.capability_estimate(cid, domain_id)

    def baseline_capability_drivers(self, cid: str, domain_id: str) -> Sequence[Any]:
        return self._base.capability_drivers(cid, domain_id)

    def removed_evidence_for_domain(self, cid: str, domain_id: str) -> Sequence[Any]:
        return tuple(
            row
            for row in self._base.evidence_for_domain(cid, domain_id)
            if row.benchmark_id in self._excluded
        )


def excluding_benchmarks(snapshot: Any, benchmark_ids: Iterable[str]) -> BenchmarkExclusionView:
    """Refit one snapshot without ``benchmark_ids``, cached by excluded set."""
    excluded = frozenset(benchmark_ids)
    if not excluded:
        return snapshot
    if snapshot.as_of is None:
        raise ValueError("benchmark exclusion requires a dated snapshot")

    cache = getattr(snapshot, "_benchmark_exclusion_cache", None)
    if cache is None:
        cache = {}
        setattr(snapshot, "_benchmark_exclusion_cache", cache)
    fit = cache.get(excluded)
    if fit is None:
        tags = snapshot.benchmark_domain_tags()
        refinement_tags: dict[str, list[tuple[str, Directness]]] = defaultdict(list)
        for key in snapshot.refinement_keys():
            for benchmark_id, directness in snapshot.refinement_benchmarks(key):
                refinement_tags[benchmark_id].append((key, cast(Directness, directness)))
        observations = []
        for model_id, row in snapshot.corpus_evidence():
            if row.benchmark_id in excluded or row.date is None:
                continue
            domains = tuple(
                (domain_id, cast(Directness, directness))
                for domain_id, directness in tags.get(row.benchmark_id, ())
            )
            if not domains and row.benchmark_id not in refinement_tags:
                continue
            observations.append(CapabilityObservation(
                model_id=model_id,
                benchmark_id=row.benchmark_id,
                value=float(row.value),
                unit=row.unit,
                measured_by=str(row.measured_by or ""),
                date=row.date,
                record_id=str(row.record_id or ""),
                version=row.version,
                domains=domains,
                refinements=tuple(refinement_tags.get(row.benchmark_id, ())),
            ))
        specs = {}
        for item in snapshot.capability_items.values():
            benchmark_id = str(item["benchmark"])
            specs.setdefault(
                benchmark_id,
                BenchmarkSpec(
                    random_baseline=item.get("random_baseline"),
                    sample_size=item.get("sample_size"),
                    direction=item.get("direction", "higher_is_better"),
                ),
            )
        fit = fit_capabilities(observations, specs, as_of=snapshot.as_of)
        if len(cache) >= _EXCLUSION_CACHE_SIZE:
            cache.pop(next(iter(cache)))
        cache[excluded] = fit
    else:
        cache.pop(excluded)
        cache[excluded] = fit
    return BenchmarkExclusionView(snapshot, excluded, fit)


def _heldout_cells(
    observations: Sequence[CapabilityObservation], holdout: float, seed: int,
) -> tuple[list[CapabilityObservation], list[CapabilityObservation]]:
    cells: dict[tuple[str, str, str | None], list[CapabilityObservation]] = defaultdict(list)
    for row in observations:
        cells[(row.model_id, row.benchmark_id, row.version)].append(row)
    keys = sorted(cells)
    random.Random(seed).shuffle(keys)
    per_model: dict[str, int] = defaultdict(int)
    per_item: dict[tuple[str, str | None], int] = defaultdict(int)
    for model_id, benchmark, version in keys:
        per_model[model_id] += 1
        per_item[(benchmark, version)] += 1
    selected: set[tuple[str, str, str | None]] = set()
    for key in keys:
        if len(selected) >= int(len(keys) * holdout):
            break
        model_id, benchmark, version = key
        if per_model[model_id] <= 2 or per_item[(benchmark, version)] <= 4:
            continue
        selected.add(key)
        per_model[model_id] -= 1
        per_item[(benchmark, version)] -= 1
    train = [row for key, values in cells.items() if key not in selected for row in values]
    held = [row for key, values in cells.items() if key in selected for row in values]
    return train, held


def backtest_capabilities(
    observations: Sequence[CapabilityObservation],
    benchmark_specs: Mapping[str, BenchmarkSpec],
    *,
    as_of: date,
    seeds: Sequence[int] = (7, 19, 37, 53, 71),
    holdout: float = 0.15,
) -> BacktestResult:
    """Hold out model-benchmark cells and compare with the benchmark mean."""
    model_errors: list[float] = []
    naive_errors: list[float] = []
    for seed in seeds:
        train, held = _heldout_cells(observations, holdout, seed)
        fitted, naive = _prediction_errors(train, held, benchmark_specs, as_of)
        model_errors.extend(fitted)
        naive_errors.extend(naive)
    if not model_errors:
        return BacktestResult(0, math.inf, math.inf)
    return BacktestResult(
        len(model_errors),
        math.sqrt(sum(model_errors) / len(model_errors)),
        math.sqrt(sum(naive_errors) / len(naive_errors)),
    )


def _prediction_errors(
    train: Sequence[CapabilityObservation],
    held: Sequence[CapabilityObservation],
    benchmark_specs: Mapping[str, BenchmarkSpec],
    as_of: date,
) -> tuple[list[float], list[float]]:
    fit = fit_capabilities(train, benchmark_specs, as_of=as_of)
    means: dict[tuple[str, str | None], float] = {}
    for benchmark, version in sorted({(row.benchmark_id, row.version) for row in train}):
        values = [
            row.value
            for row in train
            if row.benchmark_id == benchmark and row.version == version
        ]
        means[(benchmark, version)] = sum(values) / len(values)
    model_errors: list[float] = []
    naive_errors: list[float] = []
    for row in held:
        predicted = fit.predict(row.model_id, row.benchmark_id, row.version)
        key = (row.benchmark_id, row.version)
        if predicted is None or key not in means:
            continue
        peers = [
            other.value
            for other in train
            if other.benchmark_id == row.benchmark_id and other.version == row.version
        ]
        scale = max(
            5.0,
            math.sqrt(
                sum((value - means[key]) ** 2 for value in peers) / max(1, len(peers) - 1)
            ),
        )
        model_errors.append(((predicted - row.value) / scale) ** 2)
        naive_errors.append(((means[key] - row.value) / scale) ** 2)
    return model_errors, naive_errors


def backtest_newest_capabilities(
    observations: Sequence[CapabilityObservation],
    benchmark_specs: Mapping[str, BenchmarkSpec],
    *,
    as_of: date,
) -> BacktestResult:
    """Hold out each model's newest eligible score and compare with an item mean."""
    cells: dict[tuple[str, str, str | None], list[CapabilityObservation]] = defaultdict(list)
    for row in observations:
        cells[(row.model_id, row.benchmark_id, row.version)].append(row)
    item_counts: dict[tuple[str, str | None], int] = defaultdict(int)
    model_cells: dict[str, list[tuple[str, str, str | None]]] = defaultdict(list)
    for key in sorted(cells):
        model_cells[key[0]].append(key)
        item_counts[(key[1], key[2])] += 1
    selected: set[tuple[str, str, str | None]] = set()
    for model_id, keys in sorted(model_cells.items()):
        if len(keys) <= 2:
            continue
        newest = sorted(
            keys,
            key=lambda key: (
                max(row.date for row in cells[key]),
                key[1],
                key[2] or "",
            ),
            reverse=True,
        )
        for key in newest:
            item = (key[1], key[2])
            if item_counts[item] > 4:
                selected.add(key)
                item_counts[item] -= 1
                break
    train = [row for key, values in cells.items() if key not in selected for row in values]
    held = [row for key, values in cells.items() if key in selected for row in values]
    model_errors, naive_errors = _prediction_errors(train, held, benchmark_specs, as_of)
    if not model_errors:
        return BacktestResult(0, math.inf, math.inf)
    return BacktestResult(
        len(model_errors),
        math.sqrt(sum(model_errors) / len(model_errors)),
        math.sqrt(sum(naive_errors) / len(naive_errors)),
    )


def deterministic_probabilities(
    estimates: Mapping[str, CapabilityEstimate],
) -> dict[str, tuple[float, float]]:
    """Return P(best) and top-three stability for independent normal scores.

    Each model's chance is an integral over its own score: at score x, the
    other models are each below x with their normal CDF, and the count above x
    has a closed form. The integral is taken at fixed quantile nodes, so the
    answer depends on the estimates alone. A seeded sample reordered near-tied
    models whenever the snapshot id changed (MODEL-440).
    """
    return {
        model_id: (round(best, _PROBABILITY_PRECISION), round(top3, _PROBABILITY_PRECISION))
        for model_id, (best, top3) in unrounded_probabilities(estimates).items()
    }


def unrounded_probabilities(
    estimates: Mapping[str, CapabilityEstimate],
) -> dict[str, tuple[float, float]]:
    """``deterministic_probabilities`` before rounding, for ordering only.

    Order on these and round only on output, or two models whose values differ
    below the fourth decimal fall to the next tiebreak (MODEL-624).
    """
    distributions = tuple((model_id, estimates[model_id].value, estimates[model_id].sd)
                          for model_id in sorted(estimates))
    return dict(_probabilities(distributions))


#: Equal-probability cells per model. The integrand rises with the model's
#: score, so the midpoint rule is within 1/PROBABILITY_CELLS of the integral
#: even when another model's score is a step.
PROBABILITY_CELLS = 64
#: Another model further than this many of its sds from every node is fixed
#: below or above them; its CDF there differs from 0 or 1 by under 1e-17.
_PROBABILITY_REACH = 8.5
_PROBABILITY_PRECISION = 4
#: A node whose integrand is below this adds nothing at that precision.
_PROBABILITY_NEGLIGIBLE = 1e-12


# Quantile nodes of the standard normal, highest first, with the cell weight.
# The same pairs ``statistics.NormalDist.inv_cdf`` produced for these cells.
# Stored as data so the first probability call does not import ``statistics``
# (MODEL-409).
_PROBABILITY_NODES: tuple[tuple[float, float], ...] = (
    (4.008772594168584, 6.103515625e-05), (3.7412524637652647, 6.103515625e-05),
    (3.5633077394981627, 0.0001220703125), (3.377145906280853, 0.000244140625),
    (3.1815596087353684, 0.00048828125), (2.9750207290819706, 0.0009765625),
    (2.755548873453421, 0.001953125), (2.5205022171903586, 0.00390625),
    (2.2662268092096522, 0.0078125), (1.9874278859298957, 0.015625),
    (1.7616704103630663, 0.015625), (1.6010086648860755, 0.015625),
    (1.4734675779471014, 0.015625), (1.3662038163720984, 0.015625),
    (1.2726986411905359, 0.015625), (1.1891643501993368, 0.015625),
    (1.1131942771609287, 0.015625), (1.043158263318454, 0.015625),
    (0.9778975439405417, 0.015625), (0.9165566675331126, 0.015625),
    (0.8584844741418323, 0.015625), (0.8031725655979177, 0.015625),
    (0.7502153754679406, 0.015625), (0.6992833023832198, 0.015625),
    (0.6501040706479952, 0.015625), (0.6024494531644237, 0.015625),
    (0.5561255936186914, 0.015625), (0.5109658067382474, 0.015625),
    (0.4668251228525894, 0.015625), (0.42357608420119963, 0.015625),
    (0.38110545476355645, 0.015625), (0.3393116065388173, 0.015625),
    (0.29810241293048695, 0.015625), (0.25739352610093824, 0.015625),
    (0.21710694721012974, 0.015625), (0.1771698209917398, 0.015625),
    (0.1375134021443359, 0.015625), (0.09807215248866102, 0.015625),
    (0.05878293606894307, 0.015625), (0.019584285230126917, 0.015625),
    (-0.019584285230126917, 0.015625), (-0.05878293606894307, 0.015625),
    (-0.09807215248866102, 0.015625), (-0.1375134021443359, 0.015625),
    (-0.1771698209917398, 0.015625), (-0.21710694721012974, 0.015625),
    (-0.25739352610093824, 0.015625), (-0.29810241293048695, 0.015625),
    (-0.3393116065388173, 0.015625), (-0.38110545476355645, 0.015625),
    (-0.42357608420119963, 0.015625), (-0.4668251228525894, 0.015625),
    (-0.5109658067382474, 0.015625), (-0.5561255936186914, 0.015625),
    (-0.6024494531644237, 0.015625), (-0.6501040706479952, 0.015625),
    (-0.6992833023832198, 0.015625), (-0.7502153754679406, 0.015625),
    (-0.8031725655979177, 0.015625), (-0.8584844741418323, 0.015625),
    (-0.9165566675331126, 0.015625), (-0.9778975439405417, 0.015625),
    (-1.043158263318454, 0.015625), (-1.1131942771609287, 0.015625),
    (-1.1891643501993368, 0.015625), (-1.2726986411905359, 0.015625),
    (-1.3662038163720984, 0.015625), (-1.4734675779471014, 0.015625),
    (-1.6010086648860755, 0.015625), (-1.7616704103630663, 0.015625),
    (-1.9874278859298957, 0.015625), (-2.2662268092096522, 0.0078125),
    (-2.5205022171903586, 0.00390625), (-2.755548873453421, 0.001953125),
    (-2.9750207290819706, 0.0009765625), (-3.1815596087353684, 0.00048828125),
    (-3.377145906280853, 0.000244140625), (-3.5633077394981627, 0.0001220703125),
    (-3.7412524637652647, 6.103515625e-05), (-4.008772594168584, 6.103515625e-05),
)


def _probability_nodes() -> tuple[tuple[float, float], ...]:
    """(standard normal quantile, probability weight) per cell, highest first."""
    return _PROBABILITY_NODES


@lru_cache(maxsize=128)
def _probabilities(
    distributions: tuple[tuple[str, float, float], ...],
) -> tuple[tuple[str, tuple[float, float]], ...]:
    # Estate gain trials use more than 16 distinct distributions in one call.
    # Keep that working set so the next call does not repeat every integral.
    # Cache only the sufficient inputs and immutable output, never a snapshot
    # or caller's spec. An empty lineup has no integral, so it returns before
    # the node table is used.
    if not distributions:
        return ()
    nodes = _probability_nodes()
    found = []
    for model_id, value, sd in distributions:
        points = [(value + sd * z, weight) for z, weight in nodes] if sd else [(value, 1.0)]
        high, low = points[0][0], points[-1][0]
        others, above = [], 0
        for other_id, other_value, other_sd in distributions:
            reach = _PROBABILITY_REACH * other_sd
            if other_id == model_id or other_value + reach < low:
                continue
            if other_value - reach > high:
                above += 1
                continue
            # A tie at a point mass goes to the lower model id, as a sort would.
            others.append((other_value + reach, other_value, other_sd * math.sqrt(2),
                           model_id < other_id))
        if above >= 3:
            found.append((model_id, (0.0, 0.0)))
            continue
        # Highest reach first: once x clears one, it clears the rest.
        others.sort(reverse=True)
        best = top3 = 0.0
        # Highest score first: the integrand only falls from there, so the
        # first node where it vanishes ends the integral.
        for x, weight in points:
            # P(exactly 0, 1, 2 of the others score above x).
            none, one, two = float(above == 0), float(above == 1), float(above == 2)
            for edge, other_value, scale, wins_tie in others:
                if x > edge:
                    break
                if scale:
                    below = 0.5 * math.erfc((other_value - x) / scale)
                else:
                    below = float(other_value < x or (other_value == x and wins_tie))
                over = 1.0 - below
                none, one, two = none * below, one * below + none * over, two * below + one * over
                if none + one + two < _PROBABILITY_NEGLIGIBLE:
                    break
            if none + one + two < _PROBABILITY_NEGLIGIBLE:
                break
            best += weight * none
            top3 += weight * (none + one + two)
        found.append((model_id, (best, top3)))
    return tuple(found)
