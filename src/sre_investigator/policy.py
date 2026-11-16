import contextvars
import threading
import time
from collections.abc import Callable
from typing import Any

from sre_investigator.config import BudgetLimits


class BudgetExceeded(Exception):
    def __init__(self, kind: str) -> None:
        super().__init__(f"budget exceeded: {kind}")
        self.kind = kind


class ToolDenied(Exception):
    pass


class Budget:
    def __init__(self, limits: BudgetLimits, clock: Callable[[], float] = time.monotonic) -> None:
        self.limits = limits
        self._clock = clock
        self._started = clock()
        self.tool_calls = 0
        self.model_calls = 0
        self.cost_spent = 0.0
        self.cost_reserved = 0.0
        self.cost_exact = True
        self.priced_calls = 0

    def elapsed_s(self) -> float:
        return self._clock() - self._started

    def remaining_s(self) -> float:
        return max(0.0, self.limits.wall_clock_s - self.elapsed_s())

    def deadline_passed(self) -> bool:
        return self.remaining_s() <= 0

    def _check_clock(self) -> None:
        if self.deadline_passed():
            raise BudgetExceeded("wall_clock")

    def reserve_tool(self) -> None:
        self._check_clock()
        if self.remaining_s() <= self.synthesis_reserve_s():
            raise BudgetExceeded("wall_clock")
        if self.tool_calls >= self.limits.max_tool_calls:
            raise BudgetExceeded("tool_calls")
        self.tool_calls += 1

    def reserve_model(self, *, for_synthesis: bool) -> None:
        self._check_clock()
        limit = self.limits.max_model_calls - (0 if for_synthesis else 1)
        if self.model_calls >= limit:
            raise BudgetExceeded("model_calls")
        self.model_calls += 1

    def cost_left(self) -> float:
        return self.limits.max_cost_usd - self.cost_spent - self.cost_reserved

    def reserve_cost(self, amount: float) -> None:
        if amount > self.cost_left():
            raise BudgetExceeded("cost")
        self.cost_reserved += amount
        self.priced_calls += 1

    def settle_cost(self, reserved: float, actual: float | None) -> None:
        self.cost_reserved -= reserved
        if actual is None:
            self.cost_exact = False
        self.cost_spent += reserved if actual is None else actual

    def synthesis_reserve_s(self) -> float:
        return min(self.limits.model_timeout_s, self.limits.wall_clock_s / 2)

    def can_plan(self) -> bool:
        return (
            self.remaining_s() > self.synthesis_reserve_s()
            and self.model_calls < self.limits.max_model_calls - 1
        )

    def timeout_for(self, per_call_s: float) -> float:
        return min(per_call_s, self.remaining_s())

    def planning_timeout_for(self, per_call_s: float) -> float:
        """Timeout for planning calls and tools: never eats into the time kept for synthesis."""
        return max(0.0, min(per_call_s, self.remaining_s() - self.synthesis_reserve_s()))

    def snapshot(self) -> dict[str, Any]:
        return {
            "tool_calls_used": self.tool_calls,
            "tool_calls_max": self.limits.max_tool_calls,
            "model_calls_used": self.model_calls,
            "model_calls_max": self.limits.max_model_calls,
            "seconds_left": round(self.remaining_s(), 1),
            "cost_left_usd": round(self.cost_left(), 4),
        }


def run_with_timeout[T](fn: Callable[[], T], timeout_s: float) -> T:
    """Stop waiting after timeout_s. The worker is a daemon thread, so a hung call cannot block exit.

    The caller's context is copied so settings like the disabled LangSmith tracing apply in the worker.
    """
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:
            box["error"] = exc

    context = contextvars.copy_context()
    worker = threading.Thread(target=context.run, args=(target,), daemon=True)
    worker.start()
    worker.join(max(timeout_s, 0.0))
    if worker.is_alive():
        raise TimeoutError(f"no answer within {timeout_s:.1f}s")
    if "error" in box:
        raise box["error"]
    value: T = box["value"]
    return value
