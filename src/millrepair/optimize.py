"""План на фиксированную наработку: выбор режимов и длительности каждого."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from itertools import product

import numpy as np
from scipy.optimize import brentq, linprog
from scipy.stats import qmc

from millrepair.engine import (
    CompiledModel,
    _evaluate_mode,
    available_hours,
    calculate,
    operating_diagnostics,
)
from millrepair.model import Model


@dataclass
class OptimizeProgress:
    index: int
    total: int
    iteration: int
    maxiter: int


@dataclass
class Stage:
    start: float
    end: float
    regime: dict[str, float]
    rate: float
    tonnes: float
    resource_hours: float
    bearing: dict[str, float]
    remaining: dict[str, float]


@dataclass
class OptimizeResult:
    T: float
    target: float
    reserve_pct: float
    survival_min: float | None = None
    class_size_um: float | None = None
    feasible: bool = False
    message: str = ""
    Q: float | None = None
    P_prod: float | None = None
    stages: list[Stage] = field(default_factory=list)


def _points(model, count, seed, compiled, target_rate):
    symbols = model.adjustable_symbols()
    current = model.regime()
    yield current
    if not symbols:
        return
    bounds = [(s.min_value, s.max_value) for s in symbols]
    corners = product(*bounds) if len(symbols) <= 8 else []
    sampler = qmc.LatinHypercube(len(symbols), seed=seed)
    sampled = qmc.scale(sampler.random(count), *zip(*bounds, strict=True))
    # Найти точку точного выпуска на срезе по подаче при каждом наборе остальных входов.
    feed = next((s for s in symbols if s.name == "G"), None)
    for values in (tuple(current[s.name] for s in symbols), *corners, *sampled):
        point = current | {s.name: float(v) for s, v in zip(symbols, values, strict=True)}
        yield point
        if feed is None:
            continue

        def mismatch(value, point=point):
            ctx, errors = compiled.context(point | {"G": value})
            if errors:
                raise ValueError(errors[0])
            return float(ctx["P_prod"]) - target_rate

        try:
            root = brentq(mismatch, feed.min_value, feed.max_value)
        except (ValueError, KeyError, ArithmeticError):
            continue
        yield point | {"G": root}


def _diagnostics(model, compiled, point):
    ctx, errors = compiled.context(point)
    if errors:
        raise ValueError(errors[0])
    return operating_diagnostics(model, point, ctx)


def pressure_window(model: Model) -> str:
    """Сечение области допустимости по давлению при остальных текущих входах."""
    pressure = model.symbol("p_oil")
    if pressure is None or not model.symbol("p_pocket_min"):
        return ""
    low, high = pressure.min_value, pressure.max_value
    if (
        low is None
        or high is None
        or not (math.isfinite(low) and math.isfinite(high) and low <= high)
    ):
        return "Проверьте границы давления подачи."
    compiled = CompiledModel(model)
    current = model.regime()
    ranges = []
    left = None
    last = None
    issue = ""
    for value in np.linspace(low, high, 101):
        try:
            _diagnostics(model, compiled, current | {"p_oil": value})
            if left is None:
                left = value
            last = value
        except (ValueError, KeyError, ArithmeticError) as exc:
            issue = str(exc)
            if left is not None:
                ranges.append((left, last))
                left = None
    if left is not None:
        ranges.append((left, last))
    if not ranges:
        return f"При текущих входах допустимое давление подачи не найдено ({issue})."
    intervals = ", ".join(f"{a:.4g}–{b:.4g}" for a, b in ranges)
    try:
        _diagnostics(model, compiled, current)
        status = "Текущий режим опоры в допуске."
    except (ValueError, KeyError, ArithmeticError) as exc:
        status = f"Текущий режим опоры вне допуска ({exc})."
    return f"{status} Давление подачи при остальных текущих входах (по сетке): {intervals} МПа."


def optimize(
    model: Model,
    *,
    measurements=None,
    periods=None,
    cycle_start=None,
    as_of=None,
    maxiter=10,
    popsize=5,
    seed=None,
    progress=None,
    should_stop=None,
):
    horizon = model.setting("repair_hours")
    target = model.setting("target_tonnes")
    reserve = model.setting("reserve_pct")
    survival = model.symbol("survival_min")
    sieve = model.symbol("class_size_um")
    result = OptimizeResult(
        horizon,
        target,
        reserve,
        survival.value if survival else None,
        sieve.value if sieve else None,
    )

    def fail(reason):
        result.message = reason
        return result

    if not all(map(math.isfinite, (horizon, target, reserve, model.setting("P_min")))) or (
        horizon <= 0 or target < 0 or not 0 < reserve < 100
    ):
        return fail("Проверьте наработку, план выпуска и положительный запас менее 100 %.")
    for symbol in model.adjustable_symbols():
        if None in (symbol.min_value, symbol.max_value, symbol.value) or not (
            math.isfinite(symbol.min_value)
            and math.isfinite(symbol.max_value)
            and symbol.min_value < symbol.max_value
        ):
            return fail(f"Проверьте границы {symbol.name}.")
    baseline = calculate(
        model, measurements=measurements, periods=periods, cycle_start=cycle_start, as_of=as_of
    )
    if baseline.errors:
        return fail("; ".join(baseline.errors))
    compiled = CompiledModel(model)
    if not model.units or any(not u.failure_modes for u in model.units):
        return fail("У каждого узла должен быть задан вид отказа.")
    history = [mode for unit in baseline.units for mode in unit.modes]
    if any(m.error or m.exhausted for m in history):
        return fail(
            "Проверьте исходный ресурс: "
            + ", ".join(
                f"{m.unit}/{m.mode}: {m.error or 'ресурс исчерпан'}"
                for m in history
                if m.error or m.exhausted
            )
        )
    weights = np.array(
        [u.weight / len(u.failure_modes) for u in model.units for _ in u.failure_modes]
    )
    if not np.all(np.isfinite(weights)) or min(weights) < 0 or sum(weights) <= 0:
        return fail("Укажите неотрицательные веса узлов и хотя бы один положительный вес.")
    points = list(
        _points(
            model,
            max(1, maxiter * popsize * max(1, len(model.adjustable_symbols()))),
            seed,
            compiled,
            target / horizon,
        )
    )
    candidates = []
    damage = []
    life_usage = []
    rates = []
    diagnostics = []
    reasons = set()
    for i, point in enumerate(points):
        if should_stop and should_stop():
            return fail("Поиск остановлен.")
        if progress and i % 16 == 0:
            progress(OptimizeProgress(i, len(points), 0, 1))
        try:
            ctx, errors = compiled.context(point)
            if errors:
                raise ValueError(errors[0])
            rate = float(ctx["P_prod"])
            if not math.isfinite(rate) or rate < max(0, model.setting("P_min")) - 1e-10:
                raise ValueError("производительность ниже допуска")
            legacy = model.symbol("Q_min")
            if legacy and legacy.units == "т/ч" and ctx.get("Q", rate) < legacy.value - 1e-10:
                raise ValueError("часовой выход ниже прежнего допуска Q_min")
            bearing = operating_diagnostics(model, point, ctx)
            column = []
            life_column = []
            for prepared, initial in zip(compiled.modes, history, strict=True):
                local = initial.curve_context
                mode = _evaluate_mode(
                    prepared,
                    ctx,
                    initial.consumed,
                    local["measured"],
                    bool(local["has_measurement"]),
                )
                if mode.error or mode.exhausted or available_hours(mode) <= 0:
                    raise ValueError(f"{mode.unit}: {mode.error or 'ресурс исчерпан'}")
                column.append(horizon * mode.v / mode.R)
                life_column.append(horizon / available_hours(mode))
            candidates.append(point)
            damage.append(column)
            life_usage.append(life_column)
            rates.append(rate)
            diagnostics.append(bearing)
        except (ValueError, KeyError, ArithmeticError) as exc:
            reasons.add(str(exc))
    if not candidates:
        return fail("Нет допустимых режимов: " + "; ".join(sorted(reasons)))
    # Доли наработки. Строка матрицы — расход начального запаса одного вида отказа.
    matrix = np.asarray(damage).T
    life = np.asarray(life_usage).T
    tonnes = np.array(rates) * horizon
    capacity = 1 - reserve / 100
    scale = max(1, target)
    solved = linprog(
        -(weights @ matrix),
        A_ub=np.vstack([matrix, life]),
        b_ub=[capacity] * (2 * len(history)),
        A_eq=[np.ones(len(rates)), tonnes / scale],
        b_eq=[1, target / scale],
        bounds=(0, 1),
        method="highs",
    )
    if not solved.success:
        return fail(
            "Среди проверенных режимов нет решения для заданных выпуска, срока и запаса ресурса."
        )
    used = np.zeros(len(history))
    life_used = np.zeros(len(history))
    elapsed = 0.0
    for i in np.flatnonzero(solved.x > 0):
        fraction = solved.x[i]
        end = elapsed + fraction * horizon
        used += fraction * matrix[:, i]
        life_used += fraction * life[:, i]
        remaining = {
            u.name: min(
                1 - value for m, value in zip(history, used, strict=True) if m.unit == u.name
            )
            for u in model.units
        }
        result.stages.append(
            Stage(
                elapsed,
                end,
                candidates[i],
                rates[i],
                fraction * tonnes[i],
                float(max(0, min((1 - life_used) * horizon / life[:, i]))),
                diagnostics[i],
                remaining,
            )
        )
        elapsed = end
    total = sum(stage.tonnes for stage in result.stages)
    if (
        not math.isclose(elapsed, horizon)
        or not math.isclose(total, target, rel_tol=1e-10, abs_tol=1e-8)
        or max(used) > capacity + 1e-10
        or max(life_used) > capacity + 1e-10
        or max(used) >= 1
    ):
        result.stages.clear()
        return fail("План не прошёл контроль выпуска, длительности или остатка.")
    result.Q = total
    result.P_prod = total / horizon
    result.feasible = True
    result.message = "Найдено допустимое решение."
    return result


def format_optimize(result: OptimizeResult) -> str:
    lines = [result.message, f"T = {result.T:g} ч, план {result.target:g} т"]
    if result.survival_min is not None:
        lines.append(f"Требуемая модельная вероятность дожития: {result.survival_min:.2%}")
    if result.class_size_um is not None:
        lines.append(f"Контрольный класс: мельче {result.class_size_um:g} мкм")
    for s in result.stages:
        settings = ", ".join(f"{key}={value:.6g}" for key, value in s.regime.items())
        lines.append(
            f"{s.start:.8g}–{s.end:.8g} ч | {settings} | {s.rate:.8g} т/ч | {s.tonnes:.8g} т"
        )
    if result.feasible:
        lines.append(f"Q = {result.Q:.10g} т")
        lines.extend(
            f"{name}: остаток {value:.5%}" for name, value in result.stages[-1].remaining.items()
        )
    return "\n".join(lines)
