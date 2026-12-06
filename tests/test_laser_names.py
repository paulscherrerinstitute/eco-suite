"""config_bernina.las_names renames las components; the default names keep working."""
import pytest

bl = pytest.importorskip("eco.loptics.bernina_laser")
from eco.elements.adjustable import AdjustableMemory
from eco.elements.adjustable import AdjustableVirtual


class _Laser(bl.LaserBernina):
    def _build(self):  # two components like the real M522 stage and its delay
        self._append(AdjustableMemory, 0.0, name="delaystage_pump", is_setting=True)
        self._append(AdjustableVirtual, [self.delaystage_pump], lambda x: x * 2, lambda t: t / 2,
                     name="delay_pump", is_setting=True)


def test_default_names():
    las = _Laser("X", name="las")
    assert las.delay_pump.alias.get_full_name() == "las.delay_pump"


def test_renamed_components_and_old_names(capsys):
    las = _Laser("X", name="las", names={"delaystage_pump": "delaystage_beam1", "delay_pump": "delay_beam1"})
    assert las.delaystage_beam1.alias.get_full_name() == "las.delaystage_beam1"
    assert las.delay_beam1.alias.get_full_name() == "las.delay_beam1"
    assert las.delay_pump is las.delay_beam1 and las.delaystage_pump is las.delaystage_beam1
    las.delay_beam1.set_target_value(4).wait()
    assert las.delaystage_pump.get_current_value() == 2   # the dependent still uses the stage
    names = [a.alias.get_full_name() for a in las.status_collection.get_list()]
    assert "las.delay_beam1" in names and "las.delay_pump" not in names


def test_bad_entries_are_ignored(capsys):
    las = _Laser("X", name="las", names={"delay_pump": "not a name", "nonexistent": "x2"})
    assert las.delay_pump.alias.get_full_name() == "las.delay_pump"
    out = capsys.readouterr().out
    assert "ignoring the name entry 'delay_pump'" in out and "unknown component(s) ['nonexistent']" in out
