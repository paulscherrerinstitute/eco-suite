"""A recall move that failed must not widen the learned deadband (Memory._log_convergence)."""
from types import SimpleNamespace

from eco.elements.memory import Memory


class _Adj:
    def __init__(self, value):
        self.value = value

    def get_current_value(self):
        return self.value


def _logged(change_meta):
    got = []
    fake = SimpleNamespace(DEADBAND_CONVERGED_FRACTION=Memory.DEADBAND_CONVERGED_FRACTION,
                           _log_deadband_sample=lambda key, diff: got.append((key, round(diff, 6))))
    Memory._log_convergence(fake, change_meta)
    return got


def test_converged_move_is_a_sample():
    assert _logged([("rx", 0.9655, _Adj(0.96558), 0.4611)]) == [("rx", 0.00008)]


def test_failed_move_is_not_a_sample():
    # rx asked to go 0.4611 -> 0.9655 but stayed: a 0.5 miss is a failed move, not precision
    assert _logged([("rx", 0.9655, _Adj(0.4611), 0.4611)]) == []
    assert _logged([("rx", 0.9655, _Adj(0.80), 0.4611)]) == []


def test_without_start_value_still_logged():
    # old-style (key, target, adjustable) entries keep working
    assert _logged([("x", 1.0, _Adj(1.001))]) == [("x", 0.001)]


def test_unreadable_is_skipped():
    class Bad:
        def get_current_value(self):
            raise RuntimeError
    assert _logged([("x", 1.0, Bad(), 0.0)]) == []
