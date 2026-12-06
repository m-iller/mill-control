"""Синтетические задачи оптимизатора: синхронизация и недопустимость."""

from __future__ import annotations

import pytest

from millrepair.model import FailureMode, Formula, Model, Symbol, Unit
from millrepair.optimize import optimize

pytestmark = pytest.mark.slow


def _mode(name: str, wear: str) -> FailureMode:
    expressions = {
        "wear_rate": wear,
        "residual": "10",
        "t_det": "R / v",
        "eta": "t_det",
        "reliability": "exp(-(t/eta))",
        "t_fail": "eta",
    }
    return FailureMode(
        name=name,
        formulas={role: Formula(expression) for role, expression in expressions.items()},
    )


def _sync_model() -> Model:
    return Model(
        name="синхронизация",
        criterion="B",
        symbols=[
            Symbol(
                kind="regime", name="u", value=0.3, min_value=0.2, max_value=0.8, adjustable=True
            ),
            Symbol(kind="parameter", name="delta", value=2000),
            Symbol(kind="parameter", name="Q_min", value=0),
            Symbol(kind="parameter", name="P_min", value=0),
            Symbol(kind="parameter", name="repair_hours", value=9000),
            Symbol(kind="parameter", name="target_tonnes", value=9000),
            Symbol(kind="parameter", name="w_T", value=0),
            Symbol(kind="technology", name="Q", formula=Formula("1")),
            Symbol(kind="technology", name="P_prod", formula=Formula("Q")),
        ],
        units=[
            Unit(name="A", multiplicity=1, failure_modes=[_mode("a", "0.002 * u")]),
            Unit(name="B", multiplicity=1, failure_modes=[_mode("b", "0.002 * (1 - u)")]),
            Unit(name="C", multiplicity=1, failure_modes=[_mode("c", "0.001")]),
        ],
    )


def test_mixed_schedule_matches_tonnage_and_preserves_every_mode():
    model = _sync_model()
    model.symbol("P_prod").formula = Formula("u**2")
    model.symbol("target_tonnes").value = 2700
    result = optimize(model, seed=1)
    assert result.feasible, result.message
    assert len(result.stages) > 1
    assert result.stages[-1].end == pytest.approx(9000)
    assert sum((s.end - s.start) * s.rate for s in result.stages) == pytest.approx(2700)
    for s in result.stages:
        assert min(s.remaining.values()) >= 0.01 - 1e-10


def test_unreachable_tonnage_returns_no_schedule():
    model = _sync_model()
    model.symbol("target_tonnes").value = 9001
    result = optimize(model)
    assert not result.feasible and not result.stages


def test_repair_at_zero_resource_is_infeasible():
    model = _sync_model()
    model.symbol("repair_hours").value = 10000
    model.symbol("target_tonnes").value = 10000
    assert not optimize(model).feasible


def test_capillary_clearance_and_bearing_temperature():
    from millrepair.engine import CompiledModel
    from millrepair.io_json import load_default_model

    model = load_default_model()
    c = CompiledModel(model)
    a, _ = c.context(model.regime())
    b, _ = c.context(model.regime() | {"gap_ratio": 1.2})
    assert b["p_pocket"] / a["p_pocket"] == pytest.approx(0.733, abs=0.001)
    assert b["oil_flow"] / a["oil_flow"] == pytest.approx(1.267, abs=0.001)
    model.symbol("T_bearing").value = 90
    result = optimize(model)
    assert not result.feasible and "T_bearing" in result.message


def test_exact_production_floor_without_initial_feed_guess():
    from millrepair.io_json import load_default_model

    model = load_default_model()
    model.symbol("target_tonnes").value = 8400
    result = optimize(model, seed=3)
    assert result.feasible, result.message
    assert result.Q == pytest.approx(8400)
    assert all(s.rate == pytest.approx(60) for s in result.stages)


def test_survival_limit_blocks_plan_before_physical_exhaustion():
    from millrepair.io_json import load_default_model

    model = load_default_model()
    for symbol in model.adjustable_symbols():
        symbol.adjustable = False
    model.symbol("repair_hours").value = 1000
    model.symbol("target_tonnes").value = 72000
    assert not optimize(model).feasible
    model.symbol("survival_min").value = 0.5
    assert optimize(model).feasible
