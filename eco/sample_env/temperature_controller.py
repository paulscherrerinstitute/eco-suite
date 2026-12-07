"""Temperature controllers used with sample environments.

:class:`Lakeshore336` models the Lake Shore 336 interface of the PSI
``LakeShore`` EPICS module (``LakeShore336.template``), i.e. what the caqtdm
panel shows::

    caqtdm -macro P=SARES20-LS336 LakeShore336.ui

Temperatures ``temp_A`` ... ``temp_D`` are on the top level, the four control
loops are ``loop1`` ... ``loop4``. Each of them can be given a name, stored in
the ``.DESC`` field of its record on the IOC (so caqtdm and every other eco
session see the same names)::

    from eco.sample_env.temperature_controller import Lakeshore336
    ls = Lakeshore336("SARES20-LS336", name="lakeshore")
    ls.config.temp_A_name("sample")     # writes SARES20-LS336:A_RBV.DESC
    ls.config.loop1_name("sample heater")
    ls.sample()                         # = ls.temp_A(), resolved by name
    ls.sample_heater.temperature.mv(80) # setpoint, waits for input A
    ls.loop1.mv(80)                     # setpoint only, no waiting

The fixed keys (``temp_A``, ``loop1``, ...) never change, so saved
memories, scans and scripts keep working whatever the names are.
"""

import re
import time

from eco.elements.adjustable import spec_convenience
from eco.elements.assembly import Assembly
from eco.elements.detector import DetectorGet, call_convenience
from eco.epics_utils.adjustable import AdjustablePv, AdjustablePvEnum, AdjustablePvString
from eco.epics_utils.detector import DetectorPvData, DetectorPvString

INPUTS = "ABCD"
LOOPS = (1, 2, 3, 4)

# The .DESC defaults of LakeShore336.template; a name equal to one of these
# is not offered as an attribute (it would only add "temperature_A" etc.).
_TEMPLATE_DESCS = {f"temperature {c}" for c in INPUTS} | {
    f"loop {n} set point" for n in LOOPS
}


def _identifier(text):
    """The attribute name a description gives: "sample stage" -> sample_stage;
    None for an empty name, a template default or one that is no identifier."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text or text in _TEMPLATE_DESCS:
        return None
    ident = re.sub(r"\W+", "_", text).strip("_")
    if not ident or ident[0].isdigit() or not ident.isidentifier():
        return None
    return ident


def _parse_numbers(text):
    """"+0080.0,+0050.0,+020.0" -> (80.0, 50.0, 20.0); None if unreadable."""
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        return tuple(float(v) for v in text.split(","))
    except ValueError:
        return None


@call_convenience
class Lakeshore336Input(DetectorPvData):
    """One sensor input (A-D): reads its temperature, with the record's
    ``.DESC`` as :attr:`description` (the name of the input)."""

    def __init__(self, pvbase, channel, name=None):
        super().__init__(f"{pvbase}:{channel}_RBV", has_unit=True, name=name)
        self.channel = channel
        # Names are kept in <P>:<ch>_RBV.DESC for now. <P>:<ch>_TYPE
        # (stringin "input type", empty on SARES20-LS336) might have to be
        # used for this instead in future, e.g. if the IOC starts setting
        # DESC itself or if DESC turns out not to survive an IOC restart (the
        # IOC has no autosave as of 2026-12).
        self._append(
            AdjustablePvString,
            f"{pvbase}:{channel}_RBV.DESC",
            name="description",
            is_setting=False,
            is_status=False,
            is_display=False,
        )
        self._append(
            DetectorPvString,
            f"{pvbase}:{channel}_TYPE",
            name="input_type",
            is_status=False,
            is_display=False,
        )


@spec_convenience
class Lakeshore336Loop(Assembly):
    """One control loop. Reads and sets like its setpoint (no waiting);
    :attr:`temperature` sets the same setpoint but reads the regulated input
    and waits until it is within 0.1 K. Loops 1 and 2 drive the heater
    outputs (with a range), 3 and 4 the analog outputs.

    PID and ramp are read-only here: the IOC has readback records for them
    only (``PIDn_RBV``, ``RAMPn_RBV``)."""

    def __init__(self, pvbase, loop, input_channel, name=None):
        super().__init__(name=name)
        p = pvbase
        self.loop = loop
        self.input_channel = input_channel
        self._append(
            AdjustablePvString,
            f"{p}:LOOP{loop}_SP.DESC",
            name="description",
            is_setting=False,
            is_status=False,
            is_display=False,
        )
        self._append(
            AdjustablePv,
            f"{p}:LOOP{loop}_SP",
            accuracy=0.01,
            name="setpoint",
            is_setting=True,
        )
        self._append(
            AdjustablePv,
            pvsetname=f"{p}:LOOP{loop}_SP",
            pvreadbackname=f"{p}:{input_channel}_RBV",
            accuracy=0.1,
            name="temperature",
            is_setting=False,
        )
        heater = f"{p}:HTR{loop}_RBV" if loop <= 2 else f"{p}:AOUT{loop - 2}_RBV"
        self._append(DetectorPvData, heater, has_unit=True, name="heater")
        # mbbo despite the _RBV name: Off / Closed Loop PID / Zone / ...
        self._append(
            AdjustablePvEnum, f"{p}:OUTMODE{loop}_RBV", name="mode", is_setting=True
        )
        if loop <= 2:
            self._append(
                AdjustablePvEnum,
                f"{p}:HTR{loop}_RNG_RBV",
                pvname_set=f"{p}:HTR{loop}_RNG",
                name="range",
                is_setting=True,
            )
        self._pid_pv = DetectorPvString(f"{p}:PID{loop}_RBV", name="pid_raw")
        self._ramp_pv = DetectorPvString(f"{p}:RAMP{loop}_RBV", name="ramp_raw")
        self._append(
            DetectorGet,
            lambda: _parse_numbers(self._pid_pv.get_current_value()),
            name="pid",
        )  # (P, I, D)
        self._append(DetectorGet, self._ramp, name="ramp")  # (on, K/min)

    def _ramp(self):
        values = _parse_numbers(self._ramp_pv.get_current_value())
        if not values or len(values) < 2:
            return None
        return bool(values[0]), values[1]

    def get_current_value(self):
        return self.setpoint.get_current_value()

    def set_target_value(self, value, hold=False):
        return self.setpoint.set_target_value(value, hold=hold)


class Lakeshore336Config(Assembly):
    """The names of the inputs and loops: ``temp_A_name`` ... ``temp_D_name``
    and ``loop1_name`` ... ``loop4_name`` read and write the ``.DESC`` fields
    the inputs and loops show as their description."""

    def __init__(self, pvbase, name=None):
        super().__init__(name=name)
        for c in INPUTS:
            self._append(
                AdjustablePvString,
                f"{pvbase}:{c}_RBV.DESC",
                name=f"temp_{c}_name",
                is_setting=False,
            )
        for n in LOOPS:
            self._append(
                AdjustablePvString,
                f"{pvbase}:LOOP{n}_SP.DESC",
                name=f"loop{n}_name",
                is_setting=False,
            )


class Lakeshore336(Assembly):
    """Lake Shore 336 on a PSI ``LakeShore`` module IOC (``P`` macro =
    ``pvbase``). ``loop_inputs`` says which input each loop regulates (the
    IOC does not publish it); default loop n -> A, B, C, D. Inputs and loops
    named in ``config`` are also reachable as ``<lakeshore>.<name>``."""

    _NAMES_CACHE_S = 2.0

    def __init__(self, pvbase, loop_inputs=None, name=None):
        super().__init__(name=name)
        self.pvbase = pvbase
        p = pvbase
        loop_inputs = {**dict(zip(LOOPS, INPUTS)), **(loop_inputs or {})}
        self.__dict__["_names_cache"] = (0.0, {})

        for c in INPUTS:
            self._append(Lakeshore336Input, p, c, name=f"temp_{c}", is_setting=False)
        for n in LOOPS:
            self._append(
                Lakeshore336Loop,
                p,
                n,
                loop_inputs[n],
                name=f"loop{n}",
                is_setting=False,
            )
        self._append(Lakeshore336Config, p, name="config", is_setting=False, is_display=False)
        self._append(
            AdjustablePvEnum,
            f"{p}:MODE_RBV",
            pvname_set=f"{p}:MODE",
            name="mode",
            is_setting=False,
            is_display=False,
        )  # local / remote / remote with lockout
        self._append(
            DetectorPvString, f"{p}:VERSION", name="version", is_status=False, is_display=False
        )

    def names(self):
        """{name: fixed key} of the inputs and loops that have a name."""
        ts, cached = self.__dict__.get("_names_cache", (0.0, {}))
        if time.time() - ts < self._NAMES_CACHE_S:
            return dict(cached)
        out = {}
        for key in [f"temp_{c}" for c in INPUTS] + [f"loop{n}" for n in LOOPS]:
            obj = self.__dict__.get(key)
            if obj is None:
                continue
            try:
                ident = _identifier(obj.description.get_current_value())
            except Exception:
                ident = None
            if ident and ident not in out and ident not in self.__dict__:
                out[ident] = key
        self.__dict__["_names_cache"] = (time.time(), out)
        return dict(out)

    def __getattr__(self, item):
        # only reached for attributes that do not exist otherwise
        if item.startswith("_") or "_names_cache" not in self.__dict__:
            raise AttributeError(item)
        key = self.names().get(item)
        if key is None:
            raise AttributeError(
                f"'{type(self).__name__}' object has no attribute '{item}'"
            )
        return self.__dict__[key]

    def __dir__(self):
        try:
            extra = list(self.names())
        except Exception:
            extra = []
        return sorted(set(super().__dir__()) | set(extra))
