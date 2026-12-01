"""eco.devices_general.motors._move_and_wait / _wait_for_motion against a
fake epics.motor.Motor: long progressing moves finish, a hard limit switch
in the direction of travel is reported at once and by name (it used to wait
out the stall timer and say "timed-out, but appears done"), and a switch
behind the motor does not block moving off it."""

import pytest

from eco.devices_general import motors as m
from eco.elements.adjustable import AdjustableError


class FakeMotor:
    """Moves `speed` user units per poll toward VAL; a hardware switch at
    `switch_at` (user coordinates) stops it and sets HLS/LLS."""

    def __init__(self, rbv, speed=1.0, switch_low=None, switch_high=None):
        self.f = dict(RBV=rbv, VAL=rbv, DMOV=1, MOVN=0, HLS=0, LLS=0, LVIO=0,
                      MRES=0.001, RDBD=0.01, LLM=-1000.0, HLM=1000.0)
        self.speed = speed
        self.switch_low, self.switch_high = switch_low, switch_high
        self.stopped = False
        self._update_switches()
        self._prefix = "FAKE:MOT"

    def _update_switches(self):
        r = self.f["RBV"]
        self.f["LLS"] = int(self.switch_low is not None and r <= self.switch_low)
        self.f["HLS"] = int(self.switch_high is not None and r >= self.switch_high)

    def get(self, field):
        return self.f[field]

    def move(self, val, ignore_limits=False, wait=False):
        self.f["VAL"] = val
        self.f["DMOV"], self.f["MOVN"] = 0, 1
        blocked = (val > self.f["RBV"] and self.f["HLS"]) or (
            val < self.f["RBV"] and self.f["LLS"]
        )
        if blocked:
            self.f["DMOV"], self.f["MOVN"] = 1, 0
            return 3
        # pyepics: a switch set and MOVN not yet 1 -> 3, whatever the direction
        if self.f["HLS"] or self.f["LLS"]:
            self.f["MOVN"] = 0
            return 3
        return 1

    def stop(self):
        self.stopped = True
        self.f["DMOV"], self.f["MOVN"] = 1, 0

    def tick(self):
        if self.f["DMOV"]:
            return
        r, v = self.f["RBV"], self.f["VAL"]
        step = max(-self.speed, min(self.speed, v - r))
        r += step
        if self.switch_low is not None and r <= self.switch_low:
            r = self.switch_low
        if self.switch_high is not None and r >= self.switch_high:
            r = self.switch_high
        self.f["RBV"] = r
        self._update_switches()
        if abs(r - v) < 1e-9 or (step < 0 and self.f["LLS"]) or (step > 0 and self.f["HLS"]):
            self.f["DMOV"], self.f["MOVN"] = 1, 0


@pytest.fixture
def clock(monkeypatch):
    """Fake time: every sleep advances it and lets the fake motor move."""
    state = {"t": 0.0, "motor": None}

    def sleep(s):
        state["t"] += s
        if state["motor"] is not None:
            state["motor"].tick()

    monkeypatch.setattr(m.time, "sleep", sleep)
    monkeypatch.setattr(m.time, "time", lambda: state["t"])
    return state


def test_long_progressing_move_finishes(clock):
    mot = clock["motor"] = FakeMotor(231.25, speed=0.05)  # ~400 s of motion
    assert m._move_and_wait(mot, 51.249, stall_timeout=10) == 0
    assert mot.f["RBV"] == pytest.approx(51.249)
    assert clock["t"] > 300


def test_switch_in_travel_direction_reported_at_once(clock):
    mot = clock["motor"] = FakeMotor(231.25, speed=1.0, switch_low=55.7585)
    with pytest.raises(AdjustableError) as e:
        m._move_and_wait(mot, 51.249, stall_timeout=10, name="gps.eta")
    assert e.value.status == -3
    assert "low limit switch" in str(e.value) and "55.7585" in str(e.value)
    assert not mot.stopped  # no stall time-out was needed
    # ~176 polls of motion, not +10 s of waiting for a stall
    assert clock["t"] < 18.5


def test_second_move_into_switch_refused_with_reason(clock):
    mot = clock["motor"] = FakeMotor(55.7585, switch_low=55.7585)
    with pytest.raises(AdjustableError) as e:
        m._move_and_wait(mot, 51.249, name="gps.eta")
    assert e.value.status == 3
    assert "low limit switch" in str(e.value)


def test_moving_off_a_switch_is_not_refused(clock):
    mot = clock["motor"] = FakeMotor(55.7585, switch_low=55.7585)
    assert m._move_and_wait(mot, 60.0) == 0
    assert mot.f["RBV"] == pytest.approx(60.0)


def test_stall_short_of_target_without_switch(clock):
    mot = clock["motor"] = FakeMotor(10.0)
    mot.move = lambda val, ignore_limits=False, wait=False: (
        mot.f.update(VAL=val, DMOV=1) or 1
    )  # the record gives up at once, nothing moves
    with pytest.raises(AdjustableError) as e:
        m._move_and_wait(mot, 20.0, stall_timeout=10, name="x")
    assert e.value.status == -7
    assert "stopped short" in str(e.value) and "no limit switch" in str(e.value)
