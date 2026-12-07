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
"""

from eco.elements.assembly import Assembly
from eco.elements.detector import DetectorGet
from eco.epics_utils.ca_tuning import make_pv
from eco.epics_utils.adjustable import AdjustablePv, AdjustablePvEnum
from eco.epics_utils.detector import DetectorPvData, DetectorPvEnum, DetectorPvString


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
        self._append(DetectorPvString, f"{b}-NAME", name="device_name", is_status=False)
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
        )  # Off / Continuous / To limit
        self._append(
            AdjustablePvEnum,
            f"{b}-GET-CNT-UNIT",
            pvname_set=f"{b}-SET-CNT-UNIT",
            name="counter_unit",
            is_setting=True,
        )
        self._append(
            AdjustablePv,
            f"{b}-SET-CNT-LIM",
            f"{b}-GET-CNT-LIM",
            name="counter_limit",
            is_setting=True,
            is_status=False,
        )

        # --- PID of the control loop ---------------------------------------
        for par in "PID":
            self._append(
                AdjustablePv,
                f"{b}-SET-{par}",
                f"{b}-GET-{par}",
                name=f"pid_{par.lower()}",
                is_setting=True,
                is_status=False,
            )

        # --- alarms (status panel) -----------------------------------------
        self._append(DetectorPvData, f"{b}-ALARM", name="alarm")
        self._append(DetectorPvData, f"{b}-COMM-STATUS", name="comm_status")
        for field, nam in [
            ("ERROR-MSG-NUM", "error"),
            ("WARNING-MSG-NUM", "warning"),
            ("MIN-ALARM", "alarm_min"),
            ("MAX-ALARM", "alarm_max"),
            ("BATCH-CNT-ALARM", "alarm_counter"),
            ("RESPONSE-ALARM", "alarm_response"),
            ("HARDWARE-ALARM", "alarm_hardware"),
        ]:
            self._append(DetectorPvEnum, f"{b}-{field}", name=nam)
        self._append(
            AdjustablePvEnum,
            f"{b}-GET-ALARM-MODE",
            pvname_set=f"{b}-SET-ALARM-MODE",
            name="alarm_mode",
            is_setting=True,
            is_status=False,
        )  # Off / Absolute Limits / Setpoint Limits / Power up
        for field, nam in [("MIN-LIM", "alarm_min_limit"), ("MAX-LIM", "alarm_max_limit")]:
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
            name="alarm_delay",
            is_setting=True,
            is_status=False,
        )

        # --- instrument info -----------------------------------------------
        self._append(DetectorPvEnum, f"{b}-GET-SENSOR-TYPE", name="sensor_type", is_status=False)
        # GET-CAP-UNIT-IDX is an mbbi with gaps ('') in its state strings,
        # which DetectorPvEnum's IntEnum refuses -- read it as a string
        self._cap_unit_pv = make_pv(f"{b}-GET-CAP-UNIT-IDX")
        self._append(
            DetectorGet,
            lambda: self._cap_unit_pv.get(as_string=True),
            name="capacity_unit",
            is_status=False,
        )
        # GET-FLUID-NUM is an mbbi without any states: a plain number
        self._append(DetectorPvData, f"{b}-GET-FLUID-NUM", name="fluid_number", is_status=False)
        # write-only command record (mbbo), used by the reset_* methods
        self._append(
            AdjustablePvEnum, f"{b}-RESET", name="_reset_command", is_status=False, is_display=False
        )

    def get_current_value(self, *args, **kwargs):
        """Measured flow in % of full scale."""
        return self.flow.get_current_value(*args, **kwargs)

    def _reset(self, what):
        self._reset_command.set_target_value(what).wait()

    def reset_counter(self):
        """Reset the totalizer to zero."""
        self._reset("Counter")

    def reset_alarm(self):
        """Reset (acknowledge) the instrument's alarm."""
        self._reset("Alarm")
