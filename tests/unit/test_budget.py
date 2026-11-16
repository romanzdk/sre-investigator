import pytest

from sre_investigator.config import BudgetLimits
from sre_investigator.policy import Budget, BudgetExceeded


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_tool_calls_are_capped():
    b = Budget(BudgetLimits(max_tool_calls=2))
    b.reserve_tool()
    b.reserve_tool()
    with pytest.raises(BudgetExceeded) as e:
        b.reserve_tool()
    assert e.value.kind == "tool_calls"


def test_last_model_call_is_reserved_for_synthesis():
    b = Budget(BudgetLimits(max_model_calls=2))
    b.reserve_model(for_synthesis=False)
    with pytest.raises(BudgetExceeded):
        b.reserve_model(for_synthesis=False)
    b.reserve_model(for_synthesis=True)
    with pytest.raises(BudgetExceeded):
        b.reserve_model(for_synthesis=True)


def test_wall_clock_blocks_everything():
    clock = Clock()
    b = Budget(BudgetLimits(wall_clock_s=10), clock=clock)
    clock.t = 11
    assert b.deadline_passed()
    for reserve in (b.reserve_tool, lambda: b.reserve_model(for_synthesis=True)):
        with pytest.raises(BudgetExceeded) as e:
            reserve()
        assert e.value.kind == "wall_clock"


def test_timeout_never_exceeds_remaining_wall_clock():
    clock = Clock()
    b = Budget(BudgetLimits(wall_clock_s=10, source_timeout_s=8), clock=clock)
    clock.t = 7
    assert b.timeout_for(8) == pytest.approx(3)


def test_planning_calls_cannot_eat_the_synthesis_reserve():
    clock = Clock()
    b = Budget(BudgetLimits(wall_clock_s=300, model_timeout_s=60, source_timeout_s=10), clock=clock)
    clock.t = 235
    assert b.planning_timeout_for(60) == pytest.approx(5)
    clock.t = 245
    with pytest.raises(BudgetExceeded) as e:
        b.reserve_tool()
    assert e.value.kind == "wall_clock"


def test_cost_is_reserved_then_settled():
    b = Budget(BudgetLimits(max_cost_usd=0.10))
    b.reserve_cost(0.06)
    b.settle_cost(0.06, 0.02)
    assert b.cost_spent == pytest.approx(0.02)
    with pytest.raises(BudgetExceeded) as e:
        b.reserve_cost(0.09)
    assert e.value.kind == "cost"


def test_unknown_actual_cost_counts_the_reservation():
    b = Budget(BudgetLimits(max_cost_usd=1.0))
    b.reserve_cost(0.3)
    b.settle_cost(0.3, None)
    assert b.cost_spent == pytest.approx(0.3) and not b.cost_exact
