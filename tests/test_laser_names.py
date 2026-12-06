"""config_bernina.las.delaystage_names: delay stages by key and PV; delay_ and advance_ follow."""
import pytest

bl = pytest.importorskip("eco.loptics.bernina_laser")
from eco.elements.adjustable import AdjustableMemory


class _Motor(AdjustableMemory):  # stands in for the MotorRecord (no EPICS)
    def __init__(self, pvname, name=None):
        super().__init__(0.0, name=name)
        self.pvname = pvname

    def reset_current_value_to(self, value):
        self.set_target_value(value).wait()


class _Laser(bl.LaserBernina):
    def _build(self):  # only the delay-stage part of the real _build
        self._append_delaystages()


@pytest.fixture(autouse=True)
def fake_motor(monkeypatch):
    monkeypatch.setattr(bl, "MotorRecord", _Motor)


def _names(las):
    return {a.alias.get_full_name() for a in las.status_collection.get_list()}


def test_default_is_the_pump_stage():
    las = _Laser("X", name="las")
    assert las.delaystage_pump.pvname == bl.PUMP_STAGE_PV
    assert {"las.delaystage_pump", "las.delay_pump", "las.advance_pump"} <= _names(las)


def test_keys_name_stage_delay_and_advance():
    las = _Laser("X", name="las", delaystage_names={"pulse2": bl.PUMP_STAGE_PV, "probe": "OTHER:MOT"})
    assert las.delaystage_pulse2.pvname == bl.PUMP_STAGE_PV and las.delaystage_probe.pvname == "OTHER:MOT"
    las.delay_pulse2.set_target_value(1e-12).wait()
    assert las.delaystage_pulse2.get_current_value() == pytest.approx(0.149896229, rel=1e-6)  # mm, 2 passes
    assert las.advance_pulse2.get_current_value() == pytest.approx(-1e-12)
    names = _names(las)
    assert {"las.delaystage_pulse2", "las.delay_pulse2", "las.advance_pulse2", "las.delay_probe"} <= names
    assert not any(n.endswith("_pump") for n in names)
    assert las.delay_pump is las.delay_pulse2        # old name still works for scripts and memories


def test_bad_entries_are_ignored(capsys):
    las = _Laser("X", name="las", delaystage_names={"pulse 2": "A:B", "ok": 3, "pulse2": bl.PUMP_STAGE_PV})
    assert las.delay_pulse2 is not None
    out = capsys.readouterr().out
    assert "ignoring the delay stage entry 'pulse 2'" in out and "ignoring the delay stage entry 'ok'" in out
