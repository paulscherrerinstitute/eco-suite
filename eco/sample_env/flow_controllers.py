"""Gas/liquid flow meters and controllers used with sample environments
(cryostat and cryo-jet gas lines, sample-cell flushing, ...).

:class:`BronkhorstFlowController` models the Bronkhorst EL-FLOW/LIQUI-FLOW
interface of the PSI ``bronkhorst`` EPICS module (``bronkhorst.template``),
i.e. what the caqtdm panel shows::

    caqtdm -macro IOC=SARES20-BRKHF,NAME=FLMTR BronkhorstMain.ui

together with its sub-panels ``BronkhorstStatus.ui`` (alarms) and
``BronkhorstCounter.ui`` (totalizer). PV names are ``<IOC>:<NAME>-<FIELD>``.
Flow and setpoint are in percent of the instrument's full scale; the IOC does
not publish the full-scale capacity (only the valve/Cori templates do).

Minimal use::

    from eco.sample_env.flow_controllers import BronkhorstFlowController
    flow = BronkhorstFlowController("SARES20-BRKHF", "FLMTR", name="flowmeter")
    flow()              # measured flow in % of full scale
    flow.setpoint(20)   # set the flow setpoint to 20 %
    flow.alarm()        # True if any of the instrument's alarms is set
    flow.pid.p(8)       # asks before unlocking a locked instrument
    flow.reset()        # asks what to reset (default: the counter)
"""

from eco.devices_general.utilities import Changer
from eco.elements.adjustable import AdjustableGetSet
from eco.elements.assembly import Assembly
from eco.elements.detector import DetectorGet, call_convenience
from eco.epics_utils.ca_tuning import make_pv
from eco.epics_utils.adjustable import AdjustablePv, AdjustablePvEnum
from eco.epics_utils.detector import DetectorPvData, DetectorPvEnum, DetectorPvString


class ChangeDeclined(RuntimeError):
    """The user answered "no" to a confirmation question; nothing was changed."""


def _confirm(prompt):
    from eco.utilities.user_input import ask

    return ask(prompt).strip().lower().startswith("y")


def _full_name(obj):
    try:
        return obj.alias.get_full_name()
    except Exception:
        return getattr(obj, "name", None) or "?"


class BronkhorstPid(Assembly):
    """PID parameters of the control loop. The instrument accepts them only
    while its front-end settings are unlocked (``lock`` = Unlock): writing one
    while locked asks for confirmation, unlocks, writes and locks again. When
    it is already unlocked it is written directly and left unlocked."""

    def __init__(self, pvbase, lock, name=None):
        super().__init__(name=name)
        self._lock = lock
        self.confirm_unlock = True  # False: unlock without asking (scripts)
        for par in "PID":
            raw = f"_{par.lower()}_raw"
            self._append(
                AdjustablePv,
                f"{pvbase}-SET-{par}",
                f"{pvbase}-GET-{par}",
                name=raw,
                is_setting=False,
                is_status=False,
                is_display=False,
            )
            self._append(
                AdjustableGetSet,
                getattr(self, raw).get_current_value,
                self._setter(par.lower(), getattr(self, raw)),
                set_returns_changer=True,
                name=par.lower(),
                is_setting=True,
            )

    def _is_unlocked(self):
        return getattr(self._lock.get_current_value(), "name", None) == "Unlock"

    def _setter(self, par, raw):
        def set_target_value(value):
            # asked here, in the caller's thread, before the Changer starts
            need_unlock = not self._is_unlocked()
            if (
                need_unlock
                and self.confirm_unlock
                and not _confirm(
                    f"{_full_name(self)}: the instrument is locked; unlock it, "
                    f"set {par} to {value} and lock it again? (y/n) "
                )
            ):
                raise ChangeDeclined(f"{_full_name(self)}.{par} not changed")

            def change(value):
                if need_unlock:
                    self._lock.set_target_value("Unlock").wait()
                try:
                    raw.set_target_value(value).wait()
                finally:
                    if need_unlock:
                        self._lock.set_target_value("Lock").wait()

            return Changer(
                target=value, parent=self, changer=change, hold=False, stopper=None
            )

        return set_target_value


@call_convenience
class BronkhorstAlarm(Assembly):
    """Alarm state of the instrument (``BronkhorstStatus.ui``). Reads as one
    bool: True if any of the alarms below is set (None if one of them could
    not be read and none is set). Holds the alarm settings as well."""

    _flags = [
        ("ERROR-MSG-NUM", "error"),
        ("WARNING-MSG-NUM", "warning"),
        ("MIN-ALARM", "min"),
        ("MAX-ALARM", "max"),
        ("BATCH-CNT-ALARM", "counter"),
        ("RESPONSE-ALARM", "response"),
        ("HARDWARE-ALARM", "hardware"),
    ]

    def __init__(self, pvbase, name=None):
        super().__init__(name=name)
        b = pvbase
        self._append(DetectorPvData, f"{b}-ALARM", name="code")
        self._append(DetectorPvData, f"{b}-COMM-STATUS", name="communication")
        for field, nam in self._flags:
            self._append(DetectorPvEnum, f"{b}-{field}", name=nam)
        self._append(
            AdjustablePvEnum,
            f"{b}-GET-ALARM-MODE",
            pvname_set=f"{b}-SET-ALARM-MODE",
            name="mode",
            is_setting=True,
            is_status=False,
        )  # Off / Absolute Limits / Setpoint Limits / Power up
        for field, nam in [("MIN-LIM", "min_limit"), ("MAX-LIM", "max_limit")]:
            self._append(
                AdjustablePv,
                f"{b}-SET-ALM-{field}",
                f"{b}-GET-ALM-{field}",
                unit="%",
                name=nam,
                is_setting=True,
                is_status=False,
            )
        self._append(
            AdjustablePv,
            f"{b}-SET-ALM-DELAY",
            f"{b}-GET-ALM-DELAY",
            unit="s",
            name="delay",
            is_setting=True,
            is_status=False,
        )

    def active(self):
        """Names of the alarms that are set (value != 0)."""
        names = ["code", "communication"] + [nam for _, nam in self._flags]
        out = []
        for nam in names:
            value = getattr(self, nam).get_current_value()
            if value is not None and int(value) != 0:
                out.append(nam)
        return out

    def get_current_value(self):
        names = ["code", "communication"] + [nam for _, nam in self._flags]
        unknown = False
        for nam in names:
            try:
                value = getattr(self, nam).get_current_value()
            except Exception:
                value = None
            if value is None:
                unknown = True
            elif int(value) != 0:
                return True
        return None if unknown else False


@call_convenience
class BronkhorstFlowController(Assembly):
    """One Bronkhorst flow meter/controller on a ``bronkhorst`` module IOC.

    ``ioc`` and ``device`` are the caqtdm macros ``IOC`` and ``NAME``.
    Reads like a detector (:meth:`get_current_value` is the measured flow);
    :attr:`setpoint` is the flow setpoint (a pure meter ignores it).
    """

    def __init__(self, ioc, device, name=None):
        super().__init__(name=name)
        self.pvbase = f"{ioc}:{device}"
        b = self.pvbase

        # --- main panel ----------------------------------------------------
        self._append(DetectorPvData, f"{b}-GET-MEASURE", has_unit=True, name="flow")
        # readback GET-SETPOINT is what the controller accepted; accuracy
        # matches the records' PREC 1
        self._append(
            AdjustablePv,
            f"{b}-SET-SETPOINT",
            f"{b}-GET-SETPOINT",
            accuracy=0.1,
            unit="%",
            name="setpoint",
            is_setting=True,
        )
        self._append(
            DetectorPvString,
            f"{b}-NAME",
            name="device_name",
            is_status=False,
            is_display=False,
        )
        self._append(
            AdjustablePvEnum,
            f"{b}-GET-INITRESET",
            pvname_set=f"{b}-SET-INITRESET",
            name="lock",
            is_setting=True,
        )  # Lock / Unlock of the instrument's front-end settings

        # --- counter (totalizer) -------------------------------------------
        self._append(DetectorPvData, f"{b}-GET-CNT", name="counter")
        self._append(
            AdjustablePvEnum,
            f"{b}-GET-CNT-MODE",
            pvname_set=f"{b}-SET-CNT-MODE",
            name="counter_mode",
            is_setting=True,
            is_display=False,
        )  # Off / Continuous / To limit
        self._append(
            AdjustablePvEnum,
            f"{b}-GET-CNT-UNIT",
            pvname_set=f"{b}-SET-CNT-UNIT",
            name="counter_unit",
            is_setting=True,
            is_display=False,
        )
        self._append(
            AdjustablePv,
            f"{b}-SET-CNT-LIM",
            f"{b}-GET-CNT-LIM",
            name="counter_limit",
            is_setting=True,
            is_status=False,
        )

        # --- PID of the control loop (needs the instrument unlocked) -------
        self._append(
            BronkhorstPid,
            b,
            self.lock,
            name="pid",
            is_setting=True,
            is_status=False,
            is_display="recursive",
        )

        # --- alarms (status panel) -----------------------------------------
        self._append(BronkhorstAlarm, b, name="alarm", is_setting=True)

        # --- instrument info -----------------------------------------------
        self._append(
            DetectorPvEnum,
            f"{b}-GET-SENSOR-TYPE",
            name="sensor_type",
            is_status=False,
            is_display=False,
        )
        # GET-CAP-UNIT-IDX is an mbbi with gaps ('') in its state strings,
        # which DetectorPvEnum's IntEnum refuses -- read it as a string
        self._cap_unit_pv = make_pv(f"{b}-GET-CAP-UNIT-IDX")
        self._append(
            DetectorGet,
            lambda: self._cap_unit_pv.get(as_string=True),
            name="capacity_unit",
            is_status=False,
            is_display=False,
        )
        # GET-FLUID-NUM is an mbbi without any states: a plain number
        self._append(
            DetectorPvData,
            f"{b}-GET-FLUID-NUM",
            name="fluid_number",
            is_status=False,
            is_display=False,
        )
        # write-only command record (mbbo), used by reset()
        self._append(
            AdjustablePvEnum,
            f"{b}-RESET",
            name="_reset_command",
            is_status=False,
            is_display=False,
        )

    def get_current_value(self, *args, **kwargs):
        """Measured flow in % of full scale."""
        return self.flow.get_current_value(*args, **kwargs)

    def reset_choices(self):
        """What :meth:`reset` can reset (the states of the RESET record)."""
        self._reset_command.validate(0)  # resolves the enum
        return [s for s in self._reset_command._pv_enum.__members__ if s != "NO RESET"]

    def reset(self, what=None, confirm=True):
        """Reset part of the instrument: ``what`` is one of
        :meth:`reset_choices` ("Counter", "Alarm", "Module", ...). Without
        ``what`` it asks, with "Counter" as the default. Asks for confirmation
        unless ``confirm=False``."""
        choices = self.reset_choices()
        if what is None:
            lines = "\n".join(f"  {n}: {c}" for n, c in enumerate(choices, 1))
            from eco.utilities.user_input import ask

            answer = ask(
                f"Reset what on {_full_name(self)}?\n{lines}\n"
                f"number or name [Counter]: "
            ).strip()
            if not answer:
                what = "Counter"
            elif answer.isdigit() and 1 <= int(answer) <= len(choices):
                what = choices[int(answer) - 1]
            else:
                what = answer
        matches = [c for c in choices if c.lower() == str(what).lower()]
        if not matches:
            raise ValueError(f"cannot reset {what!r}; choices: {choices}")
        what = matches[0]
        if confirm and not _confirm(f"Reset {what} on {_full_name(self)}? (y/n) "):
            raise ChangeDeclined(f"{_full_name(self)}: {what} not reset")
        self._reset_command.set_target_value(what).wait()
        print(f"{_full_name(self)}: {what} reset")

    def reset_counter(self, confirm=True):
        """Reset the totalizer to zero."""
        self.reset("Counter", confirm=confirm)

    def reset_alarm(self, confirm=True):
        """Reset (acknowledge) the instrument's alarm."""
        self.reset("Alarm", confirm=confirm)
