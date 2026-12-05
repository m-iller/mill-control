"""План на фиксированную наработку: выбор режимов и длительности каждого."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from itertools import product

import numpy as np
from scipy.optimize import linprog
from scipy.stats import qmc

from millrepair.engine import CompiledModel, _evaluate_mode, available_hours, calculate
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
    feasible: bool = False
    message: str = ""
    Q: float | None = None
    P_prod: float | None = None
    stages: list[Stage] = field(default_factory=list)


def _points(model, count, seed):
    symbols = model.adjustable_symbols()
    current = model.regime()
    yield current
    if not symbols:
        return
    bounds = [(s.min_value, s.max_value) for s in symbols]
    corners = product(*bounds) if len(symbols) <= 8 else []
    sampler = qmc.LatinHypercube(len(symbols), seed=seed)
    sampled = qmc.scale(sampler.random(count), *zip(*bounds, strict=True))
    for values in (*corners, *sampled):
        yield current | {s.name: float(v) for s, v in zip(symbols, values, strict=True)}


def _bearing(ctx):
    """Допуски редуцированной модели опоры при заданном зазоре."""
    diagnostics = {}
    for key, lower, upper in (
        ("p_pocket", "p_pocket_min", None),
        ("oil_flow", "oil_flow_min", "oil_flow_max"),
        ("lam", "lam_min", None),
    ):
        if lower not in ctx:
            continue
        value = float(ctx[key])
        if not (ctx[lower] <= value <= (ctx[upper] if upper else math.inf)) or not math.isfinite(
            value
        ):
            raise ValueError(f"{key} вне допуска")
        diagnostics[key] = value
    return diagnostics


def _regime_context(model, compiled, point):
    for s in model.symbols:
        if s.kind == "regime" and (
            s.name not in point
            or not math.isfinite(point[s.name])
            or (s.min_value is not None and point[s.name] < s.min_value)
            or (s.max_value is not None and point[s.name] > s.max_value)
        ):
            raise ValueError(f"{s.name} вне заданных границ")
    ctx, errors = compiled.context(point)
    if errors:
        raise ValueError(errors[0])
    return ctx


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
            _bearing(_regime_context(model, compiled, current | {"p_oil": value}))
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
        _bearing(_regime_context(model, compiled, current))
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
    result = OptimizeResult(horizon, target, reserve)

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
        _points(model, max(1, maxiter * popsize * max(1, len(model.adjustable_symbols()))), seed)
    )
    candidates = []
    damage = []
    rates = []
    diagnostics = []
    reasons = set()
    for i, point in enumerate(points):
        if should_stop and should_stop():
            return fail("Поиск остановлен.")
        if progress and i % 16 == 0:
            progress(OptimizeProgress(i, len(points), 0, 1))
        try:
            ctx = _regime_context(model, compiled, point)
            rate = float(ctx["P_prod"])
            if not math.isfinite(rate) or rate < max(0, model.setting("P_min")):
                raise ValueError("производительность ниже допуска")
            legacy = model.symbol("Q_min")
            if legacy and legacy.units == "т/ч" and ctx.get("Q", rate) < legacy.value:
                raise ValueError("часовой выход ниже прежнего допуска Q_min")
            bearing = _bearing(ctx)
            column = []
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
                column.append(horizon / available_hours(mode))
            candidates.append(point)
            damage.append(column)
            rates.append(rate)
            diagnostics.append(bearing)
        except (ValueError, KeyError, ArithmeticError) as exc:
            reasons.add(str(exc))
    if not candidates:
        return fail("Нет допустимых режимов: " + "; ".join(sorted(reasons)))
    # Доли наработки. Строка матрицы — расход начального запаса одного вида отказа.
    matrix = np.asarray(damage).T
    tonnes = np.array(rates) * horizon
    capacity = 1 - reserve / 100
    scale = max(1, target)
    solved = linprog(
        -(weights @ matrix),
        A_ub=matrix,
        b_ub=[capacity] * len(history),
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
    elapsed = 0.0
    for i in np.flatnonzero(solved.x > 0):
        fraction = solved.x[i]
        end = elapsed + fraction * horizon
        used += fraction * matrix[:, i]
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
                float(min((1 - used) * horizon / matrix[:, i])),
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
