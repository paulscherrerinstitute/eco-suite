from contextlib import nullcontext
# from ..eco_epics.motor import Motor as _Motor
from functools import partial
import warnings
from epics.motor import Motor as _Motor
from epics import PV

from eco.acquisition.scan_data import run_status_convenience
from .utilities import Changer
from ..utilities import PropagatingThread
from ..aliases import Alias
from ..elements.adjustable import (
    AdjustableError,
    AdjustableFS,
    AdjustableGetSet,
    AdjustableMemory,
    AdjustableTrigger,
    spec_convenience,
    ValueInRange,
    update_changes,
    value_property,
    tweak_option,
)
from ..devices_general.pv_adjustable import PvRecord
from ..elements.detector import DetectorGet
from ..epics_utils import get_from_archive
from ..utilities.keypress import KeyPress
import sys, colorama
from .. import global_config
from ..elements.assembly import Assembly
import time
from ..epics_utils.adjustable import AdjustablePv, AdjustablePvEnum, AdjustablePvString
from ..epics_utils.detector import DetectorPvData
import numpy as np
from .motor_controller import MforceChannel
from .detectors import DetectorVirtual
from ..epics_utils.detector import DetectorPvData
import json
from .powerbrick import PowerBrickChannelPars, is_powerbrick_motor
from .motor_identify import MotorController
from .schneider_settings import (
    SchneiderMotorSettings,
    SETTINGS_SELECTION as SCHNEIDER_SETTINGS_SELECTION,
)
from time import sleep

if hasattr(global_config, "elog"):
    elog = global_config.elog
else:
    elog = None

if hasattr(global_config, "archiver"):
    archiver = global_config.archiver
else:
    archiver = None


_MotorRocordStandardProperties = {}
_posTypes = ["user", "dial", "raw"]
_guiTypes = ["xdm"]


_status_messages = {
    -13: "invalid value (cannot convert to float).  Move not attempted.",
    -12: "target value outside soft limits.         Move not attempted.",
    -11: "drive PV is not connected:                Move not attempted.",
    -8: "move started, but timed-out.",
    -7: "move started, timed-out, but appears done.",
    -5: "move started, unexpected return value from PV.put()",
    -4: "move-with-wait finished, soft limit violation seen",
    -3: "move-with-wait finished, hard limit violation seen",
    0: "move-with-wait finish OK.",
    1: "move-without-wait executed, not confirmed",
    2: "move-without-wait executed, move confirmed",
    3: "move-without-wait finished, hard limit violation seen",
    4: "move-without-wait finished, soft limit violation seen",
}


def _limit_switch_toward(motor, target, rbv=None):
    """Name of the active limit switch ("high"/"low") lying in the direction
    of `target`, or None. HLS/LLS are in user coordinates (the motor record
    swaps the raw switches according to DIR and the sign of MRES), so a set
    HLS only blocks a move to a larger user value. A switch on the other side
    does not matter: the motor moves off it."""
    if rbv is None:
        rbv = motor.get("RBV")
    if rbv is None:
        return None
    if target > rbv and 1 == motor.get("HLS"):
        return "high"
    if target < rbv and 1 == motor.get("LLS"):
        return "low"
    return None


def _wait_for_motion(motor, target, stall_timeout=10.0, poll_interval=0.1):
    """Wait for an in-progress ``epics.motor.Motor`` move to finish.

    Instead of enforcing a fixed maximum move duration, this only aborts when
    the readback (``.RBV``) stops progressing for ``stall_timeout`` seconds
    while the motor has not arrived. This lets arbitrarily long -- but
    progressing -- moves complete, while still catching a motor that is stuck
    or not responding.

    The move must already have been started (e.g. with ``motor.move(...,
    wait=False)``). Returns a status code compatible with
    ``epics.motor.Motor.move`` / ``_status_messages``:
        0   move finished OK
       -3   stopped by a hard limit switch (at once, not after the stall time)
       -4   finished, soft limit violation seen
       -7   stalled, but the record now reports done (short of the target)
       -8   stalled while the record still reports the move unfinished
    """
    # distinguish real motion from readback noise using the motor resolution;
    # fall back to a strict comparison if unavailable.
    mres = abs(motor.get("MRES") or 0.0)
    move_threshold = 3 * mres
    # the record considers itself "at target" within its retry deadband.
    done_threshold = abs(motor.get("RDBD") or 0.0) or move_threshold

    last_rbv = motor.get("RBV")
    t_last_progress = time.time()
    while True:
        time.sleep(poll_interval)
        rbv = motor.get("RBV")
        dmov = motor.get("DMOV")
        if dmov == 1:
            # the move is finished only when the record reports done AND the
            # readback is at the target. The second condition guards against
            # a stale DMOV == 1 seen before the move has actually started.
            if rbv is not None and abs(rbv - target) <= done_threshold:
                if 1 == motor.get("LVIO"):
                    return -4
                if 1 == motor.get("HLS") or 1 == motor.get("LLS"):
                    return -3
                return 0
            # done short of the target with the switch on the target's side
            # set: the switch stopped it. Report that now instead of waiting
            # out the stall timer and calling it a time-out. (A stale DMOV
            # with a switch set *behind* the motor does not count: it is
            # about to move off it.)
            if _limit_switch_toward(motor, target, rbv):
                return -3
        # readback is progressing -> reset the inactivity timer.
        if (
            rbv is not None
            and last_rbv is not None
            and abs(rbv - last_rbv) > move_threshold
        ):
            last_rbv = rbv
            t_last_progress = time.time()
        # nothing has happened for too long -> give up and stop the motor.
        if (time.time() - t_last_progress) > stall_timeout:
            motor.stop()
            if motor.get("DMOV") == 1:
                return -7
            return -8


def _describe_move_failure(motor, status, target, name, stall_timeout):
    """One readable sentence for a failed move: what happened, where the
    motor is, and which switch/limit is involved."""
    try:
        rbv = motor.get("RBV")
    except Exception:
        rbv = None
    where = "" if rbv is None else f" at {rbv:.6g}"
    to = f"move to {target:.6g}" if isinstance(target, (int, float)) else "move"
    if status in (-3, 3):
        switch = _limit_switch_toward(motor, target, rbv)
        if switch is None:
            switch = (
                "high" if 1 == motor.get("HLS")
                else "low" if 1 == motor.get("LLS") else "a"
            )
        return (
            f"{name}: {to} stopped by the {switch} limit switch{where} "
            f"(hardware limit switch active, inside the soft limits "
            f"{motor.get('LLM')}..{motor.get('HLM')}). Check the stage/switch; "
            f"moving away from it works."
        )
    if status in (-4, 4, -12):
        return (
            f"{name}: {to} refused, outside the soft limits "
            f"{motor.get('LLM')}..{motor.get('HLM')} (motor{where})."
        )
    if status == -7:
        switches = [n for n, f in (("high", "HLS"), ("low", "LLS")) if 1 == motor.get(f)]
        cause = (
            f"the {' and '.join(switches)} limit switch is set"
            if switches
            else "no limit switch set: retries exhausted, encoder/servo "
            "problem or an obstruction"
        )
        return (
            f"{name}: {to} stopped short{where} -- the record reports the move "
            f"done but the readback did not reach the target and did not change "
            f"for {stall_timeout:g} s ({cause})."
        )
    if status == -8:
        return (
            f"{name}: {to} stalled{where} -- readback unchanged for "
            f"{stall_timeout:g} s while the record still reported the move "
            f"running; the motor was stopped."
        )
    return f"{name}: {_status_messages.get(status, f'status {status}')}{where}"


def _move_and_wait(motor, value, check=True, stall_timeout=10.0, name=None):
    """Start an ``epics.motor.Motor`` move and wait for it with the stall
    check of `_wait_for_motion`. Returns the (non-negative) status code;
    raises AdjustableError with a readable message (status code in
    ``.status``) when the move is refused, blocked or does not arrive."""
    if name is None:
        name = getattr(motor, "_prefix", "motor")
    status = motor.move(value, ignore_limits=(not check), wait=False)
    if status == 3 and not _limit_switch_toward(motor, value):
        # pyepics reports 3 whenever a limit switch is set and MOVN is not
        # yet 1 right after the put -- also when the move goes *away* from
        # that switch. The put went out; wait for it like any other move.
        status = 1
    if status < 0 or status in (3, 4):
        # move refused or blocked by a switch before it started.
        if status == 3:
            motor.stop()
        err = AdjustableError(
            _describe_move_failure(motor, status, value, name, stall_timeout)
        )
        err.status = status
        raise err
    status = _wait_for_motion(motor, value, stall_timeout=stall_timeout)
    if status < 0:
        err = AdjustableError(
            _describe_move_failure(motor, status, value, name, stall_timeout)
        )
        err.status = status
        raise err
    return status


def _keywordChecker(kw_key_list_tups):
    for tkw, tkey, tlist in kw_key_list_tups:
        assert tkey in tlist, "Keyword %s should be one of %s" % (tkw, tlist)


def _is_notebook():
    try:
        from IPython import get_ipython

        ip = get_ipython()
        return ip is not None and ip.__class__.__name__ == "ZMQInteractiveShell"
    except Exception:
        return False


def _widget_tweak_ioc(
    self, step_value=None, backend=None, display=False, detectors=None
):
    """Tweak panel (Qt or ipywidgets) driving the motor record's own tweak
    fields (TWV/TWF/TWR), with the same keys as the terminal tweak under
    "keypress control" -- see eco.widgets.tweak_panel. `detectors` are
    recorded and plotted along the tweak (eco.widgets.tweak_recorder)."""
    from eco.widgets.tweak_panel import IocTweakAxis, tweak_panel

    return tweak_panel(
        [IocTweakAxis(self, step_value, go_to_current_value_first=True)],
        backend=backend,
        display=display,
        detectors=detectors,
    )


def _tweak_ioc_entry(self, *args, detectors=None, ui=None, plot=None, **kwargs):
    """Interactive tweak through the motor record's tweak fields.

    detectors: optional Detector or list of Detectors, recorded for every
    tweak step (averaged while the position stays constant) and plotted
    against the position; the data stays in ._tweak_recorder.
    ui: 'terminal', 'qt' or 'ipy' forces that front-end (default: chosen
    automatically). plot: where the terminal tweak's live plot goes --
    'text' (in the terminal), 'window', 'none', or 'auto' (default, also
    ECO_TWEAK_PLOT)."""
    from eco.widgets.tweak_panel import forced_frontend

    with forced_frontend(ui):
        return _tweak_ioc_run(self, args, kwargs, detectors, plot)


def _tweak_ioc_run(self, args, kwargs, detectors, plot=None):
    if detectors is None:
        return self._tweak_ioc(*args, **kwargs)
    from eco.widgets.tweak_panel import IocTweakAxis, frontend
    from eco.widgets.tweak_recorder import terminal_recording

    step_value = args[0] if args else kwargs.get("step_value")
    if frontend() != "terminal":
        self._tweak_panel = _widget_tweak_ioc(
            self, step_value, display=True, detectors=detectors
        )
        self._tweak_recorder = self._tweak_panel.recorder
        return
    with terminal_recording(
        [IocTweakAxis(self, step_value)],
        detectors,
        owner=self,
        label=f"{self.name}._tweak_recorder",
        plot=plot,
    ):
        return self._tweak_ioc(*args, **kwargs)


def _tweak_panel_instead(self, step_value):
    """Where there is no terminal to read keys from (notebook, eco desktop
    console), show the tweak panel instead. True if it did."""
    from eco.widgets.tweak_panel import frontend

    if frontend() == "terminal":
        return False
    self._tweak_panel = _widget_tweak_ioc(self, step_value, display=True)
    return True


@spec_convenience
@update_changes
@get_from_archive
@value_property
class SmaractStreamdevice(Assembly):
    def __init__(
        self,
        pvname,
        accuracy=1e-3,
        name=None,
        elog=None,
        alias_fields={
            "readback_raw": "MOTRBV",
            "user_set_pos": "SET_POS",
            "user_direction": "DIR",
        },
        offset_file=None,
    ):
        super().__init__(name=name)
        # self.settings.append(self)
        self.status_collection.append(self, selection="settings", recursive=False)

        self.pvname = pvname
        self._elog = elog
        for an, af in alias_fields.items():
            self.alias.append(
                Alias(an, channel=":".join([pvname, af]), channeltype="CA")
            )
        self._currentChange = None
        # self.description = EpicsString(pvname + ".DESC")
        self._append(
            AdjustablePvEnum, self.pvname + ":DIR", name="direction", is_setting=True
        )
        # self._append(
        #    PvRecord, self.pvname + ":SET_POS", name="set_pos", is_setting=True
        # )
        self._append(
            AdjustablePv,
            self.pvname + ":FRM_BACK.PROC",
            name="_pv_home_backward",
            is_setting=False,
            is_status=False,
            is_display=False,
        )
        self._append(
            AdjustableTrigger,
            lambda: self._pv_home_backward.set_target_value(1),
            name="home_backward",
            button_label="Home Backward",
        )
        self._append(
            AdjustablePv,
            self.pvname + ":FRM_FORW.PROC",
            name="_pv_home_forward",
            is_setting=False,
            is_status=False,
            is_display=False,
        )
        self._append(
            AdjustableTrigger,
            lambda: self._pv_home_forward.set_target_value(1),
            name="home_forward",
            button_label="Home Forward",
        )
        self._append(
            AdjustablePv, self.pvname + ":GET_HOMED", name="is_homed", is_setting=False
        )
        self._append(
            AdjustablePv,
            self.pvname + ":CALIBRATE.PROC",
            name="_pv_calibrate_sensor",
            is_setting=False,
            is_status=False,
            is_display=False,
        )
        self._append(
            AdjustableTrigger,
            lambda: self._pv_calibrate_sensor.set_target_value(1),
            name="calibrate_sensor",
            button_label="Calibrate Sensor",
        )
        self._append(
            AdjustablePv,
            self.pvname + ":CL_MAX_FREQ",
            name="speed",
            is_setting=False,
        )
        self._append(
            AdjustablePv,
            self.pvname + ":HOLD",
            name="holding_time_ms",
            is_setting=True,
        )
        self._append(
            AdjustablePv,
            self.pvname + ":AMPLITUDE",
            name="voltage_4KADU_per_100V",
            is_setting=True,
        )
        self._append(
            AdjustablePv,
            self.pvname + ":DRIVE",
            name="_drive",
            is_setting=False,
        )
        self._append(
            AdjustablePv,
            self.pvname + ":MOTRBV",
            name="_readback",
            is_setting=False,
        )
        self._append(
            AdjustablePvEnum,
            self.pvname + ":STAGE_TYPE",
            name="stage_type",
            is_setting=True,
        )
        self._append(
            AdjustablePvEnum,
            self.pvname + ":STATUS",
            name="status_channel",
            is_setting=False,
        )
        self._append(
            AdjustablePvEnum,
            self.pvname + ":GET_SENSOR_TYPE",
            pvname_set=self.pvname + ":SET_SENSOR_TYPE",
            name="sensor_type",
            is_setting=True,
        )
        self._append(
            AdjustablePv,
            self.pvname + ":GET_SENSOR_TYPE",
            name="sensor_type_getter_number",
            is_setting=False,
        )
        self._append(
            AdjustablePv,
            self.pvname + ":SET_SENSOR_TYPE",
            name="sensor_type_setter_number",
            is_setting=False,
        )
        self._append(
            AdjustablePv, self.pvname + ":LLM", name="limit_low", is_setting=False
        )
        self._append(
            AdjustablePv, self.pvname + ":HLM", name="limit_high", is_setting=False
        )
        self._append(
            AdjustablePv, self.pvname + ":NAME", name="caqtdm_name", is_setting=True
        )
        self.accuracy = accuracy
        self._stop_pv = PV(self.pvname + ":STOP.PROC")
        self.stop = lambda: self._stop_pv.put(1)
        if offset_file:
            self._append(
                AdjustableFS,
                offset_file,
                name="offset",
                default_value=0,
                is_setting=True,
                is_display=False,
            )
        else:
            self._append(
                AdjustableMemory,
                value=0,
                name="offset",
                is_setting=True,
                is_display=False,
            )

        self._append(DetectorGet, self.get_current_value, name="readback")

    def update_name_in_panel(self):
        self.caqtdm_name(self.alias.get_full_name())

    def set_target_value(self, value, hold=False, check=True):
        changer = lambda value: self.move(value, check=check)

        return Changer(
            target=value,
            parent=self,
            changer=changer,
            hold=hold,
            stopper=self.stop,
        )

    def get_current_value(self):
        return self._readback.get_current_value() - self.offset.get_current_value()

    def reset_current_value_to(self, reset_value):
        self.offset.set_target_value(
            self._readback.get_current_value() - reset_value
        ).wait()

    def init_stage(self):
        self.calibrate_sensor.trigger()
        time.sleep(3)
        if True:  # not self.is_homed.get_current_value():
            self.home_forward.trigger()
            homed = 0
            while not homed:
                homed = self.is_homed.get_current_value()
                time.sleep(0.1)

    def get_close_to(self, value, accuracy):
        movedone = 1
        if np.abs(value - self.get_current_value()) > accuracy:
            movedone = 0
        return movedone

    def move(self, value, check=True, update_value_time=0.05, stall_timeout=10):
        if check:
            lim_low, lim_high = self.get_limits()

            if not ((lim_low < value) and (value < lim_high)):
                raise AdjustableError("Soft limits violated!")
        # waiter = WaitPvConditions(
        #     self.status_channel._pv,
        #     lambda **kwargs: not kwargs["value"] == 0,
        #     lambda **kwargs: kwargs["value"] == 0,
        # )
        self._drive.set_target_value(value + self.offset.get_current_value())
        # waiter.wait_until_done(check_interval=update_value_time)

        # time out only on inactivity: abort if the readback has not progressed
        # by more than `accuracy` for `stall_timeout` seconds, rather than after
        # a fixed maximum move duration.
        last_value = self.get_current_value()
        t_last_progress = time.time()
        while not self.get_close_to(value, self.accuracy):
            time.sleep(update_value_time)
            current = self.get_current_value()
            if abs(current - last_value) > self.accuracy:
                last_value = current
                t_last_progress = time.time()
            if (time.time() - t_last_progress) > stall_timeout:
                print(
                    f"Present position: {self.get_current_value()}, target position: {value}, accuracy: {self.accuracy}"
                )
                raise AdjustableError(
                    f"motion stalled (no readback progress for {stall_timeout} s) "
                    f"in smaract {self.name}:{self.pvname}"
                )

    def add_value_callback(self, callback, index=None):
        return self._readback._pv.add_callback(callback=callback, index=index)

    def clear_value_callback(self, index=None):
        if index:
            self._readback._pv.remove_callback(index)
        else:
            self._readback._pv.clear_callbacks()

    def get_limits(self):
        return (
            self.limit_low.get_current_value() - self.offset.get_current_value(),
            self.limit_high.get_current_value() - self.offset.get_current_value(),
        )

    def set_limits(self, low_limit, high_limit, relative_to_present=False):
        if relative_to_present:
            tval = self.get_current_value()
            low_limit += tval
            high_limit += tval
        self.limit_low.set_target_value(low_limit + self.offset.get_current_value())
        self.limit_high.set_target_value(high_limit + self.offset.get_current_value())

    # return string with motor value as variable representation
    def __str__(self):
        # """ return short info for the current motor"""
        s = f"{self.name}"
        s += f"\t@ {colorama.Style.BRIGHT}{self.get_current_value():1.6g}{colorama.Style.RESET_ALL}"
        # # s +=  "\tuser limits      (low,high) : {:1.6g},{:1.6g}\n".format(*self.get_limits())
        s += f"\n{colorama.Style.DIM}low limit {colorama.Style.RESET_ALL}"
        s += ValueInRange(*self.get_limits()).get_str(self.get_current_value())
        s += f" {colorama.Style.DIM}high limit{colorama.Style.RESET_ALL}"
        # # s +=  "\tuser limits      (low,high) : {:1.6g},{1.6g}".format(self.get_limits())
        return s

    def __repr__(self):
        return str(self)

    def __call__(self, value):
        self._currentChange = self.set_target_value(value)

    def _tweak_ioc(self, step_value=None):
        if _tweak_panel_instead(self, step_value):
            return

        pv = PV(self.pvname + ":TWV")
        pvf = PV(self.pvname + ":TWF.PROC")
        pvr = PV(self.pvname + ":TWR.PROC")
        if not step_value:
            step_value = pv.get()
        print(f"Tweaking {self.name} at step size {step_value}", end="\r")

        help = "q = exit; up = step*2; down = step/2, left = neg dir, right = pos dir\n"
        help = help + "g = go abs, s = set"
        print(f"tweaking {self.name}")
        print(help)
        print(f"Starting at {self.get_current_value()}")
        step_value = float(step_value)
        oldstep = 0
        k = KeyPress()
        cll = colorama.ansi.clear_line()

        class Printer:
            def print(self, **kwargs):
                print(
                    cll + f"stepsize: {self.stepsize}; current: {kwargs['value']}",
                    end="\r",
                )

        p = Printer()
        print(" ")
        p.stepsize = step_value
        p.print(value=self.get_current_value())
        ind_callback = self.add_value_callback(p.print)
        pv.put(step_value)
        try:
            while k.isq() is False:
                if oldstep != step_value:
                    p.stepsize = step_value
                    p.print(value=self.get_current_value())
                    oldstep = step_value
                k.waitkey()
                if k.isu():
                    step_value = step_value * 2.0
                    pv.put(step_value)
                elif k.isd():
                    step_value = step_value / 2.0
                    pv.put(step_value)
                elif k.isr():
                    pvf.put(1)
                elif k.isl():
                    pvr.put(1)
                elif k.iskey("g"):
                    print("enter absolute position (char to abort go to)")
                    sys.stdout.flush()
                    v = sys.stdin.readline()
                    try:
                        v = float(v.strip())
                        self.set_target_value(v)
                    except:
                        print("value cannot be converted to float, exit go to mode ...")
                        sys.stdout.flush()
                elif k.iskey("s"):
                    print("enter new set value (char to abort setting)")
                    sys.stdout.flush()
                    v = sys.stdin.readline()
                    try:
                        v = float(v[0:-1])
                        self.reset_current_value_to(v)
                    except:
                        print("value cannot be converted to float, exit go to mode ...")
                        sys.stdout.flush()
                elif k.isq():
                    break
                else:
                    print(help)
        except (KeyboardInterrupt, SystemExit):
            print("NB: aborted tweak !")
        self.clear_value_callback(index=ind_callback)
        print(f"final position: {self.get_current_value()}")
        print(f"final tweak step: {pv.get()}")

    tweak = _tweak_ioc_entry
    _widget_tweak = _widget_tweak_ioc

    def gui(self):
        num = ""
        for s in self.pvname[::-1]:
            if s.isdigit():
                num = s + num
            else:
                break
        nam = self.pvname[: -len(num)]
        num = int(num)

        self._run_cmd(
            f'caqtdm -macro "P={nam},M={num}" /ioc/qt/ESB_MX_SmarAct_mot_exp.ui'
        )


# @get_from_archive
@spec_convenience
@update_changes
@value_property
@tweak_option
class PshellMotor(Assembly):
    def __init__(
        self,
        robot=None,
        name=None,
        name_pshell=None,
        unit=None,
        elog=None,
        limits_name=None,
    ):
        """limits_name: share another motor's soft-limit files (e.g. the
        robot's z_lin_fix uses those of z_lin, the same rail)."""
        super().__init__(name=name)
        if not name_pshell:
            name_pshell = name
        if not limits_name:
            limits_name = name
        self.name_pshell = name_pshell
        self.robot = robot
        self.pc = self.robot.pc
        self.status_collection.append(self, selection="settings", recursive=False)
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/robot_{limits_name}_limit_high.json",
            default_value=0,
            name="limit_high",
            is_setting=True,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/robot_{limits_name}_limit_low.json",
            default_value=0,
            name="limit_low",
            is_setting=True,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/robot_{name}_unit.json",
            default_value=unit,
            name="unit",
            is_setting=True,
        )
        self._append(
            DetectorGet,
            self.get_current_value,
            name="readback",
        )
        self._cb = None

    def move(
        self,
        value,
        check=True,
        wait=False,
        update_value_time=0.05,
        stall_timeout=10,
        progress_threshold=0.5,
    ):
        if self.robot.info.server_status == "Busy":
            raise AdjustableError(
                "The server is busy with a recording motion. To abort it, type: rob.abort_record()"
            )
        if not self._server_has_axis():
            raise AdjustableError(
                f"The robot server does not report '{self.name_pshell}' -- it "
                "probably runs an older version without this axis."
            )
        if not self.robot.config.powered():
            if self.robot.info.mode() == "remote":
                print(
                    "Robot is not powered (rob.config.powered), motion will be queued."
                )
        if check:
            lim_low, lim_high = self.get_limits()
            if not ((lim_low <= value) and (value <= lim_high)):
                raise AdjustableError("Soft limits violated!")
        warn = getattr(self.robot, "_warn_kept_det_rotations", None)
        if warn is not None and self.name_pshell in ("r", "gamma", "delta"):
            warn({self.name_pshell})
        cid = self.pc.start_eval(f"{self.name_pshell}.moveAsync({float(value)})&")
        if wait:
            # time out only on inactivity: abort if the readback has not
            # progressed by more than `progress_threshold` for `stall_timeout`
            # seconds, rather than after a fixed maximum move duration.
            last_value = self.get_current_value()
            t_last_progress = time.time()
            time.sleep(update_value_time)
            while not self.get_moveDone(cid, value):
                current = self.get_current_value()
                if abs(current - last_value) > progress_threshold:
                    last_value = current
                    t_last_progress = time.time()
                if (time.time() - t_last_progress) > stall_timeout:
                    raise AdjustableError(
                        f"motion stalled (no readback progress for {stall_timeout} s) "
                        f"in robot motor {self.name}"
                    )
                time.sleep(update_value_time)

    def get_moveDone(self, cid, value):
        res = self.pc.get_result(cid)
        if res["status"] == "failed":
            raise AdjustableError(res["exception"])
        current_value = self.get_current_value()
        if self._cb:
            self._cb()
        if (res["status"] == "completed") & (abs(value - current_value) < 0.5):
            # elif (res["status"] == "completed")&(abs(value-self.get_current_value()) < 0.5):
            return True
        else:
            return False

    def stop(self):
        """Adjustable convention"""
        self.pc.start_eval(f"{self.name_pshell}.stop()&")
        pass

    def get_limits(self):
        return (self.limit_low(), self.limit_high())

    def set_limits(self, limit_low, limit_high):
        self.limit_low(limit_low)
        self.limit_high(limit_high)

    def set_target_value(self, value, hold=False, check=True):
        # A robot may power itself for the motion (Staeubli remote mode,
        # rob.power_for_motion). Asked here, in the calling thread, not in
        # the Changer's.
        preview = getattr(self.robot, "_preview_axis_move", None)
        if preview is not None:
            preview(self.name_pshell, value)
        decide = getattr(self.robot, "_decide_motion_power", None)
        power = decide() if decide is not None else False

        own = getattr(self.robot, "_own_command", None)

        def changer(value):
            # The robot client shows server messages only for its own
            # running commands; a motor move is one.
            with own() if own is not None else nullcontext():
                if not power:
                    return self.move(value, check=check, wait=True)
                with self.robot._motion_power(True):
                    return self.move(value, check=check, wait=True)

        return Changer(
            target=value,
            parent=self,
            changer=changer,
            hold=hold,
            stopper=self.stop,
        )

    def _server_has_axis(self):
        """False only when the server's position list is known and lacks this
        axis (e.g. z_lin_fix on a robot server older than the Z-Fix)."""
        pos = self.robot._cache.get("pos")
        return pos is None or self.name_pshell in pos

    def get_current_value(self):
        # None, not a KeyError, for an axis the server does not report: one
        # missing axis must not take down the display of the whole robot
        # (also before the first poll has arrived)
        return (self.robot._cache.get("pos") or {}).get(self.name_pshell)

    def add_value_callback(self, cb):
        self._cb = cb
        return 0

    def clear_value_callback(self, id):
        self._cb = None

    # return string with motor value as variable representation
    def __str__(self):
        # """ return short info for the current motor"""
        s = f"{self.name}"
        if self.get_current_value() != None:
            # s += f"\t@ {colorama.Style.BRIGHT}{self.get_current_value():1.6g}{colorama.Style.RESET_ALL} stat: {self.status_flag().name}"
            s += f"\t@ {colorama.Style.BRIGHT}{self.get_current_value():1.6g}{colorama.Style.RESET_ALL}"
            # # s +=  "\tuser limits      (low,high) : {:1.6g},{:1.6g}\n".format(*self.get_limits())
            s += f"\n{colorama.Style.DIM}low limit {colorama.Style.RESET_ALL}"
            s += ValueInRange(*self.get_limits()).get_str(self.get_current_value())
            s += f" {colorama.Style.DIM}high limit{colorama.Style.RESET_ALL}"
        # # s +=  "\tuser limits      (low,high) : {:1.6g},{1.6g}".format(self.get_limits())
        else:
            s += f"\t@ {colorama.Style.BRIGHT}{'NOT CONNECTED'}{colorama.Style.RESET_ALL}"

        return s

    def __repr__(self):
        return str(self)


class AdjustablePiHex(AdjustablePv):
    def __init__(
        self, pvname=None, pvreadbackname=None, accuracy=None, unit=None, name=None
    ):
        super().__init__(
            pvname,
            pvreadbackname=pvreadbackname,
            accuracy=accuracy,
            unit=unit,
            name=name,
        )
        self.limit_high = AdjustableFS(
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/hex_pi_{name}_limit_high.json",
            default_value=0,
        )
        self.limit_low = AdjustableFS(
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/hex_pi_{name}_limit_low.json",
            default_value=0,
        )

    def move(self, value, check=False):
        if check:
            if self.limit_low:
                if value < self.limit_low():
                    raise Exception(
                        f"Target value of {self.name} is smaller than limit value!"
                    )
            if self.limit_high:
                if self.limit_high() < value:
                    raise Exception(
                        f"Target value of {self.name} is higher than limit value!"
                    )
        self._pv.put(value)
        time.sleep(0.1)
        while self.get_change_done() == 0:
            time.sleep(0.1)

    def change(self, value):
        return self.move(value)

    def get_limits(self):
        return (self.limit_low(), self.limit_high())

    def set_limits(self, limit_low, limit_high):
        self.limit_low(limit_low)
        self.limit_high(limit_high)


@spec_convenience
# @get_from_archive
@value_property
@tweak_option
class SmarActOpenLoopRecord(Assembly):
    def __init__(self, pvname=None, channel=None, name=None):
        super().__init__(name=name)
        self.pvname = pvname
        self.channel = channel

        self._append(
            AdjustablePv,
            self.pvname.split(":")[0] + f":MOT_{self.channel}.DESC",
            name="description",
            is_setting=False,
            is_display=False,
        )
        self._append(
            AdjustablePv,
            self.pvname + ".AOUT",
            name="_com_set",
            is_setting=False,
            is_display=False,
        )
        self._append(
            AdjustablePv,
            self.pvname + ".TINP",
            name="_com_get",
            is_setting=False,
            is_display=False,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/smaract_openloop_{name}_limit_high.json",
            default_value=-1e6,
            name="limit_high",
            is_setting=True,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/smaract_openloop_{name}_limit_low.json",
            default_value=1e6,
            name="limit_low",
            is_setting=True,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/smaract_openloop_{name}_voltage.json",
            name="voltage",
            default_value=25,
            is_setting=True,
            is_display=True,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/smaract_openloop_{name}_frequency.json",
            name="frequency",
            default_value=250,
            is_setting=True,
            is_display=True,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/smaract_openloop_{name}_position.json",
            name="_position",
            default_value=0,
            is_setting=True,
            is_display=True,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/smaract_openloop_{name}_direction.json",
            name="direction",
            default_value=1,
            is_setting=True,
            is_display=True,
        )

    def eval_command(self, cmd):
        self._com_set(cmd)
        sleep(0.2)
        return self._com_get()

    def stop(self):
        self._com_set(f":S{self.channel-1}")

    def move(self, value, check=True, wait=False):
        value = int(value) * self.direction()
        pos = int(self._position() * self.direction())
        target_rel = value - pos
        if check:
            if self.limit_low:
                if value < self.limit_low():
                    raise Exception(
                        f"Target value of {self.name} is smaller than limit value!"
                    )
            if self.limit_high:
                if self.limit_high() < value:
                    raise Exception(
                        f"Target value of {self.name} is higher than limit value!"
                    )
        res = self.eval_command(
            f":MST{self.channel-1},{target_rel},{int(self.voltage()*40.95)},{int(self.frequency())}"
        )
        if res[-1] == "0":
            self._position.mv(value)
        else:
            raise Exception(
                f"Motion of SmarAct Motor {self.name} failed with error code {res}"
            )

    def get_limits(self):
        return (self.limit_low(), self.limit_high())

    def set_limits(self, limit_low, limit_high):
        self.limit_low.set_target_value(limit_low)
        self.limit_high.set_target_value(limit_high)

    def get_current_value(self):
        return self._position.get_current_value()

    def set_current_value(self, value):
        self._position(value)

    def set_target_value(self, value, hold=False, check=True, **kwargs):
        return Changer(
            target=value,
            parent=self,
            changer=self.move,
            hold=hold,
            stopper=self.stop,
        )

    # return string with motor value as variable representation
    def __str__(self):
        # """ return short info for the current motor"""
        s = f"{self.name}"
        # s += f"\t@ {colorama.Style.BRIGHT}{self.get_current_value():1.6g}{colorama.Style.RESET_ALL} stat: {self.status_flag().name}"
        s += f"\t@ {colorama.Style.BRIGHT}{self.get_current_value():1.6g}{colorama.Style.RESET_ALL}"
        # # s +=  "\tuser limits      (low,high) : {:1.6g},{:1.6g}\n".format(*self.get_limits())
        s += f"\n{colorama.Style.DIM}low limit {colorama.Style.RESET_ALL}"
        s += ValueInRange(*self.get_limits()).get_str(self.get_current_value())
        s += f" {colorama.Style.DIM}high limit{colorama.Style.RESET_ALL}"
        # # s +=  "\tuser limits      (low,high) : {:1.6g},{1.6g}".format(self.get_limits())
        return s

    def __repr__(self):
        return str(self)


@spec_convenience
# @get_from_archive
@value_property
@tweak_option
class SmarActOpenLoopRecordMCS2(Assembly):
    def __init__(self, pvname=None, channel=None, name=None):
        super().__init__(name=name)
        self.pvname = pvname
        self.channel = channel

        self._append(
            AdjustablePv,
            self.pvname.split(":")[0] + f":MOT_{self.channel}.DESC",
            name="description",
            is_setting=False,
            is_display=False,
        )
        self._append(
            AdjustablePv,
            self.pvname + ".AOUT",
            name="_com_set",
            is_setting=False,
            is_display=False,
        )
        self._append(
            AdjustablePv,
            self.pvname + ".TINP",
            name="_com_get",
            is_setting=False,
            is_display=False,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/smaract_openloop_{name}_limit_high.json",
            default_value=-1e6,
            name="limit_high",
            is_setting=True,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/smaract_openloop_{name}_limit_low.json",
            default_value=1e6,
            name="limit_low",
            is_setting=True,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/smaract_openloop_{name}_voltage.json",
            name="voltage",
            default_value=25,
            is_setting=True,
            is_display=True,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/smaract_openloop_{name}_frequency.json",
            name="frequency",
            default_value=250,
            is_setting=True,
            is_display=True,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/smaract_openloop_{name}_position.json",
            name="_position",
            default_value=0,
            is_setting=True,
            is_display=True,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/smaract_openloop_{name}_direction.json",
            name="direction",
            default_value=1,
            is_setting=True,
            is_display=True,
        )

        def get_motion_mode():
            return int(self.eval_command(f":CHAN{self.channel-1}:MMOD?"))

        def set_motion_mode(value):
            self.eval_command(f":CHAN{self.channel-1}:MMOD {value}")

        self._append(
            AdjustableGetSet,
            get_motion_mode,
            set_motion_mode,
            set_returns_changer=False,
            precision=0,
            check_interval=None,
            cache_get_seconds=None,
            unit=None,
            name="motion_mode",
        )

        if not self.motion_mode() == 4:
            self.motion_mode.mv_elog(
                4,
                f"Setting SmarAct Channel {self.channel} on {self.pvname} to Open Loop (4). To go back to closed loop, set it to (0)",
            )

    def eval_command(self, cmd):
        self._com_set(cmd)
        sleep(0.2)
        return self._com_get()

    def stop(self):
        self._com_set(f":STOP{self.channel-1}")

    def move(self, value, check=True, wait=True):
        value = int(value) * self.direction()
        pos = int(self._position() * self.direction())
        target_rel = value - pos
        if check:
            if self.limit_low:
                if value < self.limit_low():
                    raise Exception(
                        f"Target value of {self.name} is smaller than limit value!"
                    )
            if self.limit_high:
                if self.limit_high() < value:
                    raise Exception(
                        f"Target value of {self.name} is higher than limit value!"
                    )
        self.eval_command(f":MOVE{self.channel-1} {target_rel}")
        if wait:
            while not self.get_move_done():
                sleep(0.1)
        self._position.mv(value)

    def get_limits(self):
        return (self.limit_low(), self.limit_high())

    def get_move_done(self):
        stat = self.get_status()
        if int(stat[-1]) == 9:
            return False
        else:
            return True

    def get_status(self):
        stat = self.eval_command(f":CHAN{self.channel-1}:STAT?")
        if len(stat) == 0:
            for n in range(10):
                stat = self.eval_command(f":CHAN{self.channel-1}:STAT?")
                if len(stat) > 0:
                    break
        return stat

    def set_limits(self, limit_low, limit_high):
        self.limit_low.set_target_value(limit_low)
        self.limit_high.set_target_value(limit_high)

    def get_current_value(self):
        return self._position.get_current_value()

    def set_current_value(self, value):
        self._position(value)

    def set_target_value(self, value, hold=False, check=True, **kwargs):
        return Changer(
            target=value,
            parent=self,
            changer=self.move,
            hold=hold,
            stopper=self.stop,
        )

    # return string with motor value as variable representation
    def __str__(self):
        # """ return short info for the current motor"""
        s = f"{self.name}"
        # s += f"\t@ {colorama.Style.BRIGHT}{self.get_current_value():1.6g}{colorama.Style.RESET_ALL} stat: {self.status_flag().name}"
        s += f"\t@ {colorama.Style.BRIGHT}{self.get_current_value():1.6g}{colorama.Style.RESET_ALL}"
        # # s +=  "\tuser limits      (low,high) : {:1.6g},{:1.6g}\n".format(*self.get_limits())
        s += f"\n{colorama.Style.DIM}low limit {colorama.Style.RESET_ALL}"
        s += ValueInRange(*self.get_limits()).get_str(self.get_current_value())
        s += f" {colorama.Style.DIM}high limit{colorama.Style.RESET_ALL}"
        # # s +=  "\tuser limits      (low,high) : {:1.6g},{1.6g}".format(self.get_limits())
        return s

    def __repr__(self):
        return str(self)


@spec_convenience
@update_changes
# @get_from_archive
@value_property
@tweak_option
class ThorlabsPiezoRecord(Assembly):
    def __init__(self, pvname=None, accuracy=0.2, unit=None, name=None):
        super().__init__(name=name)
        self.pvname = pvname
        self._cb = None

        self._append(
            AdjustablePv,
            self.pvname + ":DRIVE",
            pvreadbackname=self.pvname + ":MOTRBV",
            accuracy=accuracy,
            unit=unit,
            name="position",
            is_setting=True,
            is_display=True,
        )
        self._append(
            AdjustablePv,
            self.pvname + ":HLM",
            name="limit_high",
            is_setting=True,
            is_display=True,
        )
        self._append(
            AdjustablePv,
            self.pvname + ":LLM",
            name="limit_low",
            is_setting=True,
            is_display=True,
        )
        self._append(
            AdjustablePv,
            self.pvname + ":FRM_FORW.PROC",
            name="_pv_home_forward",
            is_setting=False,
            is_status=False,
            is_display=False,
        )
        self._append(
            AdjustableTrigger,
            lambda: self._pv_home_forward.set_target_value(1),
            name="home_forward",
            button_label="Home Forward",
        )
        self._append(
            AdjustablePv,
            self.pvname + ":FRM_BACK.PROC",
            name="_pv_home_backward",
            is_setting=False,
            is_status=False,
            is_display=False,
        )
        self._append(
            AdjustableTrigger,
            lambda: self._pv_home_backward.set_target_value(1),
            name="home_backward",
            button_label="Home Backward",
        )
        self._append(
            AdjustablePv,
            self.pvname + ":STOP.PROC",
            name="_stop_pv",
            is_setting=False,
            is_status=False,
            is_display=False,
        )
        self._append(
            AdjustablePv,
            self.pvname + ":OFFS",
            name="offset",
            is_setting=True,
        )
        self._append(
            AdjustablePv,
            self.pvname + ":DIRN",
            name="direction",
            is_setting=True,
        )

    def reset_current_value_to(self, value):
        new_offset = (
            -(self.get_current_value() - self.offset.get_current_value()) + value
        )
        self.offset.set_target_value(new_offset).wait()

    def stop(self):
        self._stop_pv(1)

    def move(self, value, check=True, wait=False):
        if check:
            if self.limit_low:
                if value < self.limit_low():
                    raise Exception(
                        f"Target value of {self.name} is smaller than limit value!"
                    )
            if self.limit_high:
                if self.limit_high() < value:
                    raise Exception(
                        f"Target value of {self.name} is higher than limit value!"
                    )
        return self.position.set_target_value(value)

    def get_limits(self):
        return (self.limit_low(), self.limit_high())

    def set_limits(self, limit_low, limit_high):
        self.limit_low.set_target_value(limit_low).wait()
        self.limit_high.set_target_value(limit_high).wait()

    def get_current_value(self):
        return self.position.get_current_value(readback=True)

    def set_target_value(self, value, hold=False, check=True, **kwargs):
        return self.move(value, check=check, **kwargs)

    # return string with motor value as variable representation
    def __str__(self):
        # """ return short info for the current motor"""
        s = f"{self.name}"
        # s += f"\t@ {colorama.Style.BRIGHT}{self.get_current_value():1.6g}{colorama.Style.RESET_ALL} stat: {self.status_flag().name}"
        s += f"\t@ {colorama.Style.BRIGHT}{self.get_current_value():1.6g}{colorama.Style.RESET_ALL}"
        # # s +=  "\tuser limits      (low,high) : {:1.6g},{:1.6g}\n".format(*self.get_limits())
        s += f"\n{colorama.Style.DIM}low limit {colorama.Style.RESET_ALL}"
        s += ValueInRange(*self.get_limits()).get_str(self.get_current_value())
        s += f" {colorama.Style.DIM}high limit{colorama.Style.RESET_ALL}"
        # # s +=  "\tuser limits      (low,high) : {:1.6g},{1.6g}".format(self.get_limits())
        return s

    def __repr__(self):
        return str(self)


@spec_convenience
@update_changes
@get_from_archive
@value_property
# @run_status_convenience
class MotorRecord(Assembly):
    def __init__(
        self,
        pvname,
        name=None,
        elog=None,
        # alias_fields={"readback": "RBV"},
        alias_fields={},
        backlash_definition=False,
        resolution_pars=False,
        is_psi_mforce=False,
        schneider_config=None,
        schneider=None,
        expect_bad_limits=True,
        has_park_pv=False,
        pb_conf=None,
        motion_stall_timeout=10.0,
        **kwargs,
    ):
        super().__init__(name=name)
        # self.settings.append(self)

        self.status_collection.append(self, selection="settings", recursive=False)

        self.pvname = pvname
        # plain attribute, not _append: looked up only when used, never in status
        self.controller = MotorController(pvname)
        self._motor = _Motor(pvname)
        # a move is aborted only if the readback stops progressing for this many
        # seconds (see _wait_for_motion), not after a fixed maximum duration
        self._motion_stall_timeout = motion_stall_timeout
        self._elog = elog
        for an, af in alias_fields.items():
            self.alias.append(
                Alias(an, channel=".".join([pvname, af]), channeltype="CA")
            )
        self._currentChange = None
        # self.description = EpicsString(pvname + ".DESC")
        self._append(
            AdjustablePvEnum,
            self.pvname + ".STAT",
            name="status_flag",
            is_setting=False,
            is_display=True,
        )
        self._append(
            AdjustablePvEnum, self.pvname + ".DIR", name="direction", is_setting=True
        )
        self._append(AdjustablePv, self.pvname + ".OFF", name="offset", is_setting=True)
        self._append(
            DetectorPvData,
            self.pvname + ".RBV",
            name="readback",
            is_setting=False,
            is_display=True,
            is_status=True,
        )
        self._append(
            AdjustablePv, self.pvname + ".VELO", name="speed", is_setting=False
        )
        self._append(
            AdjustablePv,
            self.pvname + ".ACCL",
            name="acceleration_time",
            is_setting=False,
            is_display=True,
        )
        self._append(
            AdjustablePv,
            self.pvname + ".JVEL",
            name="jog_speed",
            is_setting=False,
            is_display=False,
        )
        self._append(
            AdjustablePv,
            self.pvname + ".LLM",
            name="limit_low",
            is_setting=True,
        )
        self._append(
            AdjustablePv, self.pvname + ".HLM", name="limit_high", is_setting=True
        )
        self._append(
            AdjustablePvEnum, self.pvname + ".SPMG", name="mode", is_setting=False
        )
        self._append(
            DetectorPvData,
            self.pvname + ".MSTA",
            name="_flags",
            is_setting=False,
            is_display=False,
        )
        self._append(
            MotorRecordFlags,
            self._flags,
            name="flags",
            is_display="recursive",
            is_setting=False,
            is_status=True,
        )
        self._append(
            AdjustablePvEnum,
            self.pvname + ".SPMG",
            name="motor_state",
            is_setting=False,
        )
        self._append(
            AdjustablePvString, self.pvname + ".EGU", name="unit", is_setting=True
        )
        self._append(
            AdjustablePvString,
            self.pvname + ".DESC",
            name="description",
            is_setting=True,
        )

        if resolution_pars:
            self._append(
                AdjustablePv,
                self.pvname + ".MRES",
                name="motor_resolution",
                is_setting=True,
                is_display=False,
            )
            self._append(
                AdjustablePv,
                self.pvname + ".ERES",
                name="encoder_resolution",
                is_setting=True,
                is_display=False,
            )
            self._append(
                AdjustablePv,
                self.pvname + ".RRES",
                name="readback_resolution",
                is_setting=True,
                is_display=False,
            )
            self._append(
                AdjustablePvEnum,
                self.pvname + ".UEIP",
                name="use_encoder",
                is_setting=True,
                is_display=False,
            )
            self._append(
                AdjustablePvEnum,
                self.pvname + ".URIP",
                name="use_readback",
                is_setting=True,
                is_display=False,
            )
            self._append(
                AdjustablePv,
                self.pvname + ".RDBD",
                name="retry_deadband",
                is_setting=True,
                is_display=False,
            )
            self._append(
                AdjustablePv,
                self.pvname + ".RTRY",
                name="retry_max",
                is_setting=True,
                is_display=False,
            )
            self._append(
                DetectorPvData,
                self.pvname + ".RCNT",
                name="retry_count",
                is_setting=False,
                is_display=False,
            )

        if has_park_pv:
            self._append(
                AdjustablePv,
                self.pvname + "_KILL",
                name="parked",
                is_setting=True,
            )
        if backlash_definition:
            self._append(
                AdjustablePv,
                self.pvname + ".BVEL",
                name="backlash_velocity",
                is_setting=True,
            )
            self._append(
                AdjustablePv,
                self.pvname + ".BACC",
                name="backlash_acceleration",
                is_setting=True,
            )
            self._append(
                AdjustablePv,
                self.pvname + ".BDST",
                name="backlash_distance",
                is_setting=True,
            )
            self._append(
                AdjustablePv,
                self.pvname + ".FRAC",
                name="backlash_fraction",
                is_setting=True,
            )

        if is_psi_mforce:
            controller_base, tmp = self.pvname.split(":")
            channel = int(tmp.split("_")[1])
            mforce_base = controller_base + ":" + str(channel)

            self._append(
                AdjustablePv,
                mforce_base + "_RC",
                name="run_current",
                is_setting=True,
            )
            self._append(
                AdjustablePv,
                mforce_base + "_HC",
                name="hold_current",
                is_setting=True,
            )
            self._append(
                AdjustablePv,
                mforce_base + "_set",
                name="m_code_set",
                is_setting=False,
                is_display=False,
            )
            self._append(
                AdjustablePv,
                mforce_base + "_get",
                name="m_code_get",
                is_setting=False,
                is_display=False,
            )

        if schneider_config:
            pv_base, port = schneider_config
            self._append(
                MforceChannel,
                pv_base,
                port,
                name="controller_settings",
                is_setting=True,
                is_display=False,
            )
        if expect_bad_limits:
            self.check_bad_limits()

        self._append(
            DetectorGet, lambda: self._motor._pvs["VAL"].host.split(":")[0], name="host"
        )
        self._append(
            DetectorGet, lambda: self._motor._pvs["VAL"].host.split(":")[1], name="port"
        )

        if pb_conf == "auto":
            # only if this record is driven by a PowerBrick (generic device
            # classes have PowerBrick and other motors alike)
            pb_conf = {"type": "motor"} if is_powerbrick_motor(self) else None
        if pb_conf:
            # host and axis are looked up on first read (axis from .OUT,
            # pb_conf's axis only if OUT says nothing)
            self._append(
                PowerBrickChannelPars,
                self.host.get_current_value,
                **pb_conf,
                pvname=self.pvname,
                name="cnf_pb",
            )

        if schneider:
            # `schneider=True`: auto (channel parsed from pvname, IOC
            # host/console resolved lazily via eco.epics_utils.iocinfo on first
            # use). `schneider={"host": ..., "console_port": ..., "channel":
            # ...}`: explicit fast path, skips both -- see
            # SchneiderMotorSettings' docstring. Distinct from the existing
            # `is_psi_mforce`/`schneider_config` kwargs above (kept as-is).
            sch_kwargs = {} if schneider is True else dict(schneider)
            self._append(
                SchneiderMotorSettings,
                self.pvname,
                **sch_kwargs,
                name="schneider_settings",
                is_setting=False,
                is_display=False,
                # ":recursive" so a `schneider_motor_settings` selection
                # query at this (MotorRecord) level descends into
                # schneider_settings' own same-named-tagged items instead
                # of stopping at this sub-assembly itself -- see
                # SchneiderMotorSettings.SETTINGS_SELECTION and
                # eco.elements.memory.SelectionCatalog.
                setting_groups=f"{SCHNEIDER_SETTINGS_SELECTION}:recursive",
            )
            # Fold in the handful of top-level motor-record fields the
            # original stage-setup cheat-sheet configured alongside the
            # MCode settings (DESC/EGU/DIR/VELO/ACCL) -- reuses these
            # already-existing components as-is (no new PVs, no
            # duplication), just an additional selection tag so a
            # SelectionCatalog("schneider_motor_settings") entry captures
            # them together with schneider_settings' own items.
            for attr_name in (
                "description",
                "unit",
                "direction",
                "speed",
                "acceleration_time",
            ):
                self.status_collection.append(
                    self.__dict__[attr_name], selection=SCHNEIDER_SETTINGS_SELECTION
                )

    def check_bad_limits(self, abs_set_value=2**53):
        ll, hl = self.get_limits()
        if ll == 0 and hl == 0:
            self.set_limits(-abs_set_value, abs_set_value)

    def set_target_value(self, value, hold=False, check=True):
        """Adjustable convention"""

        def changer(value):
            statflag_start = self.status_flag.get_current_value()
            if not statflag_start.value == 0:
                warnings.warn(
                    f"Motor {self.alias.get_full_name()}({self.pvname}) might not or move uncontrolled with status flag {statflag_start.name} .",
                    Warning,
                )
            # kick off the move without blocking, so we can watch the readback
            # ourselves and time out on inactivity rather than on a fixed
            # maximum move duration.
            name = f"{self.alias.get_full_name()} ({self.pvname})"
            try:
                self._status = _move_and_wait(
                    self._motor,
                    value,
                    check=check,
                    stall_timeout=self._motion_stall_timeout,
                    name=name,
                )
            except AdjustableError as e:
                self._status = getattr(e, "status", -5)
                self._status_message = str(e)
                raise
            # (a failed move has raised above: its explicit reason -- limit
            # switch, stalled short, ... -- beats the generic status flag.)
            self._status_message = _status_messages[self._status]
            statflag_end = self.status_flag.get_current_value()
            if not statflag_end.value == 0:
                raise AdjustableError(
                    f"Motor {name} cannot finish move with status flag {statflag_end.name} ."
                )
            elif self._status > 0:
                print("\n")
                print(self._status_message)

        #        changer = lambda value: self._motor.move(\
        #                value, ignore_limits=(not check),
        #                wait=True)
        return Changer(
            target=value,
            parent=self,
            changer=changer,
            hold=hold,
            stopper=self._motor.stop,
        )

    def stop(self):
        """Adjustable convention"""
        try:
            self._currentChange.stop()
        except:
            self._motor.stop()
        pass

    def jog(self, direction, start=True):
        """Start/stop continuous jogging via the motor record's JOGF/JOGR fields.

        direction : 1 (forward) or -1 (reverse)
        start     : True to start jogging in that direction, False to stop it

        Unlike set_target_value, this is not a bounded move: the motor keeps
        moving until jog(..., start=False)/jog_stop() is called, a limit
        switch is hit, or stop() is called. Intended for manual controls
        (e.g. a joystick) where a button is held to move.
        """
        field = "JOGF" if direction > 0 else "JOGR"
        self._motor.put(field, 1 if start else 0)

    def jog_stop(self):
        """Stop jogging in either direction."""
        self._motor.put("JOGF", 0)
        self._motor.put("JOGR", 0)

    def get_current_value(self, posType="user", readback=True):
        """Adjustable convention"""
        _keywordChecker([("posType", posType, _posTypes)])
        if posType == "user":
            return self._motor.get_position(readback=readback)
        if posType == "dial":
            return self._motor.get_position(readback=readback, dial=True)
        if posType == "raw":
            return self._motor.get_position(readback=readback, raw=True)

    def reset_current_value_to(self, value, posType="user"):
        """Adjustable convention"""
        _keywordChecker([("posType", posType, _posTypes)])
        if posType == "user":
            return self._motor.set_position(value)
        if posType == "dial":
            return self._motor.set_position(value, dial=True)
        if posType == "raw":
            return self._motor.set_position(value, raw=True)

    def get_moveDone(self):
        """Adjustable convention"""
        """ 0: moving 1: move done"""
        return PV(str(self.pvname + ".DMOV")).value

    def set_limits(
        self, low_limit, high_limit, posType="user", relative_to_present=False
    ):
        """
        set limits. usage: set_limits(low_limit, high_limit)

        """
        _keywordChecker([("posType", posType, _posTypes)])
        ll_name, hl_name = "LLM", "HLM"
        if posType == "dial":
            ll_name, hl_name = "DLLM", "DHLM"
        if relative_to_present:
            v = self.get_current_value(posType=posType)
            low_limit = v + low_limit
            high_limit = v + high_limit
        self._motor.put(ll_name, low_limit)
        self._motor.put(hl_name, high_limit)

    def add_value_callback(self, callback, index=None):
        return self._motor.get_pv("RBV").add_callback(callback=callback, index=index)

    def clear_value_callback(self, index=None):
        if index:
            self._motor.get_pv("RBV").remove_callback(index)
        else:
            self._motor.get_pv("RBV").clear_callbacks()

    def get_limits(self, posType="user"):
        """Adjustable convention"""
        _keywordChecker([("posType", posType, _posTypes)])
        ll_name, hl_name = "LLM", "HLM"
        if posType == "dial":
            ll_name, hl_name = "DLLM", "DHLM"
        return self._motor.get(ll_name), self._motor.get(hl_name)

    def gui(self):
        pv, m = tuple(self.pvname.split(":"))
        self._run_cmd(f'caqtdm -macro "P={pv}:,M={m}" motorx_all.ui')

    def identify(self, deep=True):
        """Controller, drive model, encoder and homing options of this axis,
        asked from the IOC and the drive (read-only); see
        eco.devices_general.motor_identify. Always asks again, and updates
        what ``self.controller`` shows."""
        return self.controller.identity(deep=deep, refresh=True)

    # return string with motor value as variable representation
    def __str__(self):
        # """ return short info for the current motor"""
        s = f"{self.name}"
        s += f"\t@ {colorama.Style.BRIGHT}{self.get_current_value():1.6g}{colorama.Style.RESET_ALL} (dial @ {self.get_current_value(posType='dial'):1.6g}; stat: {self.status_flag().name})"
        # # s +=  "\tuser limits      (low,high) : {:1.6g},{:1.6g}\n".format(*self.get_limits())
        s += f"\n{colorama.Style.DIM}low limit {colorama.Style.RESET_ALL}"
        s += ValueInRange(*self.get_limits()).get_str(self.get_current_value())
        s += f" {colorama.Style.DIM}high limit{colorama.Style.RESET_ALL}"
        # # s +=  "\tuser limits      (low,high) : {:1.6g},{1.6g}".format(self.get_limits())
        return s

    def __repr__(self):
        return str(self)

    def __call__(self, value):
        self._currentChange = self.set_target_value(value)

    def _tweak_ioc(self, step_value=None, go_to_current_value_first=True):
        if go_to_current_value_first:
            self.set_target_value(self.get_current_value()).wait()
        if _tweak_panel_instead(self, step_value):
            return

        pv = self._motor.get_pv("TWV")
        pvf = self._motor.get_pv("TWF")
        pvr = self._motor.get_pv("TWR")
        if not step_value:
            step_value = pv.get()
        print(f"Tweaking {self.name} at step size {step_value}", end="\r")
        start_value = self.get_current_value()

        # help = "q = exit; up = step*2; down = step/2, left = neg dir, right = pos dir\n"
        # help = help + "g = go abs, s = set"
        help = "q = exit; up = step*2; down = step/2, left = neg dir, right = pos dir\n"
        help = help + "g = go abs, s = start value, r = reset current value to"
        print(f"tweaking {self.name}")
        print(help)
        print(f"Starting at {start_value}")
        step_value = float(step_value)
        oldstep = 0
        k = KeyPress()
        cll = colorama.ansi.clear_line()

        class Printer:
            def print(self, **kwargs):
                print(
                    cll + f"stepsize: {self.stepsize}; current: {kwargs['value']}",
                    end="\r",
                )

        p = Printer()
        print(" ")
        p.stepsize = step_value
        p.print(value=self.get_current_value())
        ind_callback = self.add_value_callback(p.print)
        pv.put(step_value)
        while k.isq() is False:
            if oldstep != step_value:
                p.stepsize = step_value
                p.print(value=self.get_current_value())
                oldstep = step_value
            k.waitkey()
            if k.isu():
                step_value = step_value * 2.0
                pv.put(step_value)
            elif k.isd():
                step_value = step_value / 2.0
                pv.put(step_value)
            elif k.isr():
                pvf.put(1)
            elif k.isl():
                pvr.put(1)
            elif k.iskey("s"):
                self.set_target_value(start_value)
                p.print(value=self.get_current_value())
            elif k.iskey("g"):
                print("enter absolute position (char to abort go to)")
                sys.stdout.flush()
                v = sys.stdin.readline()
                try:
                    v = float(v.strip())
                    self.set_target_value(v)
                except:
                    print("value cannot be converted to float, exit go to mode ...")
                    sys.stdout.flush()
            elif k.iskey("r"):
                print("enter new set value (char to abort setting)")
                sys.stdout.flush()
                v = sys.stdin.readline()
                try:
                    v = float(v[0:-1])
                    self.reset_current_value_to(v)
                except:
                    print("value cannot be converted to float, exit reset mode ...")
                    sys.stdout.flush()
            elif k.isq():
                break
            else:
                print(help)
        self.clear_value_callback(index=ind_callback)
        print("\r", end="")
        print(f"final position: {self.get_current_value()}")
        print(f"final tweak step: {pv.get()}")
        # print('\033[K',"the info",sep='',flush=True)

    tweak = _tweak_ioc_entry
    _widget_tweak = _widget_tweak_ioc


MotorRecord = MotorRecord

flag_names_motor_record = [
    "direction",
    "motion_complete",
    "pos_limit_switch",
    "home_switch",
    "unused",
    "closed_loop_position",
    "slipstall_detected",
    "at_home_position",
    "encoder_is_present",
    "problem",
    "moving",
    "gain_support",
    "communication_error",
    "neg_limit_switch",
    "is_homed",
]


class MotorRecordFlags(Assembly):
    def __init__(self, flags, name="flags"):
        super().__init__(name=name)
        self._flags = flags
        for flag_name in flag_names_motor_record:
            self._append(
                DetectorVirtual,
                [self._flags],
                partial(self._get_flag_name_value, flag_name=flag_name),
                name=flag_name,
                is_status=True,
                is_display=True,
            )

    def _get_flag_name_value(self, value, flag_name=None):
        index = flag_names_motor_record.index(flag_name)
        return int("{0:015b}".format(int(value))[-1 * (index + 1)]) == 1


class MotorRecordMForceUser(MotorRecord):
    def __init__(self, channel_no, pv_controller="SARES20-MF1", **kwargs):
        pv_motor = f"{pv_controller}:MOT_{port_number}"
        super().__init__(pv_motor, **kwargs)
        self._append(MForceSettings, pv_controller, channel_no, name="mforce_settings")


class MForceSettings(Assembly):
    def __init__(self, pv_controller, port_number, name="motor_parameters"):
        super().__init__(name=name)
        self.pv_motor = f"{pv_controller}:MOT_{port_number}"
        self.pv_channel = f"{pv_controller}:{port_number}"
        self._append(AdjustablePv, self.pv_motor + ".EGU", name="unit", is_setting=True)
        self._append(
            AdjustablePv,
            self.pv_motor + ".MRES",
            name="motor_resolution",
            is_setting=True,
            is_display=False,
        )
        self._append(
            AdjustablePv,
            self.pv_motor + ".ERES",
            name="encoder_resolution",
            is_setting=True,
            is_display=False,
        )
        self._append(
            AdjustablePv,
            self.pv_channel + "_set",
            name="set_controller_command",
            is_setting=False,
            is_display=False,
        )
        self._append(
            AdjustablePv,
            self.pv_channel + "_get",
            name="get_controller_command",
            is_setting=False,
            is_display=False,
        )
        self._append(
            AdjustablePv, self.pv_channel + "_RC", name="run_current", is_setting=True
        )

    def set_limit_switch_config(self, invert_switches=False, invert_polarities=False):
        if not invert_switches:
            switch1 = 2
            switch2 = 3
        else:
            switch1 = 3
            switch2 = 2
        if not invert_polarities:
            polarity = 0
        else:
            polarity = 1
        self.set_controller_command(f"IS=1,{switch1},{polarity}")
        self.set_controller_command(f"IS=2,{switch2},{polarity}")


class SmaractSettings(Assembly):
    def __init__(
        self,
        pvname,
        name=None,
    ):
        super().__init__(name=name)
        self.pvname = pvname

        self._append(
            AdjustablePv,
            pvsetname=self.pvname + "_PTYP",
            pvreadbackname=self.pvname + "_PTYP_RB",
            name="sensor_type_num",
            is_setting=True,
        )
        self._append(
            AdjustablePvEnum,
            self.pvname + "_PTYP_SP",
            name="sensor_type_name",
            is_setting=True,
        )
        self._append(
            AdjustablePv,
            self.pvname + "_AUTOZERO",
            name="autozero_on_homing",
            is_setting=True,
        )
        self._append(
            AdjustablePv,
            self.pvname + "_MCLF",
            name="max_frequency",
            is_setting=True,
        )
        self._append(
            AdjustablePv,
            self.pvname + "_HOLD",
            name="holding_time",
            is_setting=True,
        )

        try:
            self._append(
                AdjustableFS,
                file_path="/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/smaract_settings_collection.json",
                name="_setting_table",
                is_setting=False,
                is_display=False,
            )
        except:
            print(
                "Failed to load smaract settings collection. Please check the file path and content of smaract_settings_collection.json."
            )
            self._setting_table = None

    def recall(self, stage_alias_or_model=None):
        setting_table = self._setting_table()
        stages = np.array(
            [(alias, settings["models"]) for alias, settings in setting_table.items()],
            dtype=object,
        )
        if stage_alias_or_model is not None:
            if stage_alias_or_model in stages.T[0]:
                alias = stage_alias_or_model
            else:
                idx = [stage_alias_or_model in a for a in stages.T[1]]
                if np.sum(idx) == 1:
                    alias = stages.T[0][idx][0]
                if np.sum(idx) > 1:
                    print(
                        "Multiple entries found for model {stage_alias_or_model}. Please check _settings_table"
                    )
                    return
                if np.sum(idx == 0):
                    print(
                        "No entries found for model {stage_alias_or_model}. Please check _settings_table or model number / alias."
                    )
                    return
        else:
            stages = [
                (alias, settings["models"]) for alias, settings in setting_table.items()
            ]
            input_message = "\nSelect the stage to load setting:\n  q) quit\n"
            input_message += f'{"Idx":>3}    {"Alias":<30}   {"Models"}\n'
            for index, (alias, model) in enumerate(stages):
                input_message += f"{index:>3})   {alias:<30}   {model}\n"
            input_message += "Input: "
            idx = ""
            while idx not in range(len(stages)):
                idx = input(input_message)
                if idx == "q":
                    return
                else:
                    try:
                        idx = int(idx)
                    except:
                        continue
            print(f"Selected stage: {stages[idx]}")
            alias = stages[idx][0]
        stage_settings = setting_table[alias]
        if np.any([mcs in self.pvname for mcs in ["SARES20-MCS1", "SARES20-MCS2"]]):
            controller = "MCS"
        else:
            controller = "MCS2"
        mcs_code = stage_settings.get(controller)
        if mcs_code is None:
            print(
                f"No {controller} sensor code known for {alias}; add it to "
                "smaract_settings_collection.json. Sensor type left unchanged."
            )
        else:
            stage_settings["settings"]["sensor_type_num"] = mcs_code
        self.memory.recall(input_obj=stage_settings)


@spec_convenience
@update_changes
@get_from_archive
@value_property
class SmaractRecord(Assembly):
    def __init__(
        self,
        pvname,
        name=None,
        elog=None,
        # alias_fields={"readback": "RBV"},
        alias_fields={},
        backlash_definition=False,
        expect_bad_limits=True,
        preferred_home_direction="forward",
        **kwargs,
    ):
        super().__init__(name=name)
        # self.settings.append(self)
        self.status_collection.append(self, selection="settings", recursive=False)

        self.pvname = pvname
        # plain attribute, not _append: looked up only when used, never in status
        self.controller = MotorController(pvname)
        self._motor = _Motor(pvname)
        # a move is aborted only if the readback stops progressing for this many
        # seconds (see _wait_for_motion), not after a fixed maximum duration.
        self._motion_stall_timeout = 10.0
        self._append(
            AdjustableMemory,
            preferred_home_direction,
            name="preferred_home_direction",
            is_setting=True,
        )
        self._elog = elog
        for an, af in alias_fields.items():
            self.alias.append(
                Alias(an, channel=".".join([pvname, af]), channeltype="CA")
            )
        self._currentChange = None

        self._append(
            SmaractSettings, self.pvname, name="motor_parameters", is_setting=True
        )
        self._append(
            AdjustablePv, self.pvname + ".LLM", name="limit_low", is_setting=True
        )
        self._append(
            AdjustablePv, self.pvname + ".HLM", name="limit_high", is_setting=True
        )
        self._append(
            AdjustablePvEnum,
            self.pvname + ".STAT",
            name="status_flag",
            is_setting=False,
            is_display=True,
        )
        self._append(
            AdjustablePv,
            self.pvname + ".ACCL",
            name="acceleration_time",
            is_setting=True,
        )
        self._append(
            AdjustablePvEnum, self.pvname + ".DIR", name="direction", is_setting=True
        )
        self._append(AdjustablePv, self.pvname + ".OFF", name="offset", is_setting=True)
        self._append(
            AdjustablePv, self.pvname + ".FOFF", name="force_offset", is_setting=True
        )
        self._append(AdjustablePv, self.pvname + ".VELO", name="speed", is_setting=True)

        self._append(
            AdjustablePv,
            self.pvname + ".HOMF",
            name="home_forward",
            is_setting=False,
            is_status=False,
            is_display=False,
        )
        self._append(
            AdjustablePv,
            self.pvname + ".HOMR",
            name="home_reverse",
            is_setting=False,
            is_status=False,
            is_display=False,
        )
        # home_forward/home_reverse stay public (unlike the equivalent raw
        # PVs in SmaractStreamdevice/ThorlabsPiezoRecord above): some
        # callers (e.g. Att_usd.home_smaract_stages) drive them directly
        # with their own bespoke retry logic instead of going through
        # home() below. home()/calibrate_sensor() themselves already
        # orchestrate the right raw PV plus waiting for completion, so
        # those -- the composite, correct actions -- are what's wired in
        # as the public triggers (see AdjustableTrigger)
        self._append(AdjustableTrigger, self.home, name="home", button_label="Home")
        self._append(
            AdjustableTrigger,
            self.calibrate_sensor,
            name="calibrate_sensor",
            button_label="Calibrate Sensor",
        )

        self._append(
            DetectorPvData,
            self.pvname + ".RBV",
            name="readback",
            is_setting=False,
            is_display=True,
        )

        self._append(
            AdjustablePvEnum, self.pvname + ".SPMG", name="mode", is_setting=False
        )
        self._append(
            DetectorPvData, self.pvname + ".MSTA", name="_flags", is_setting=False
        )
        self._append(
            SmaractRecordFlags,
            self.pvname,
            self._flags,
            name="flags",
            is_display="recursive",
            is_status=True,
        )

        self._append(
            AdjustablePvString, self.pvname + ".EGU", name="unit", is_setting=True
        )
        self._append(
            AdjustablePvString,
            self.pvname + ".DESC",
            name="description",
            is_setting=True,
        )
        self._append(
            AdjustablePv,
            self.pvname + "_CAL",
            name="_pv_calibrate_sensor",
            is_setting=True,
            is_status=False,
            is_display=False,
        )
        if backlash_definition:
            self._append(
                AdjustablePv,
                self.pvname + ".BVEL",
                name="backlash_velocity",
                is_setting=True,
            )
            self._append(
                AdjustablePv,
                self.pvname + ".BACC",
                name="backlash_acceleration",
                is_setting=True,
            )
            self._append(
                AdjustablePv,
                self.pvname + ".BDST",
                name="backlash_distance",
                is_setting=True,
            )
            self._append(
                AdjustablePv,
                self.pvname + ".FRAC",
                name="backlash_fraction",
                is_setting=True,
            )
        if expect_bad_limits:
            self.check_bad_limits()

    def check_bad_limits(self, abs_set_value=2**53):
        ll, hl = self.get_limits()
        if ll == 0 and hl == 0:
            self.set_limits(-abs_set_value, abs_set_value)

    # MSTA bits, see flag_names_smaract_record
    _MSTA_DONE = 1 << 1
    _MSTA_PROBLEM = 1 << 9
    _MSTA_COMM_ERROR = 1 << 12
    _MSTA_HOMED = 1 << 14

    def _msta(self):
        value = self._flags.get_current_value()
        if value is None:
            raise AdjustableError(f"{self.pvname}.MSTA cannot be read")
        return int(value)

    def _wait_for_driver_action(self, what, start_timeout, timeout):
        """Wait until an action the controller runs on its own (calibration,
        homing) has started and finished, judged by the MSTA done bit.

        The bit is updated by the IOC's poller (every 100 ms while moving,
        every 1 s when idle), so the start is waited for up to
        `start_timeout`; an action shorter than one poll may never be seen,
        which only costs that wait. Raises TimeoutError if it does not
        finish within `timeout`, and AdjustableError if the controller
        reports a problem or communication error afterwards."""
        t0 = time.time()
        started = False
        while time.time() - t0 < start_timeout:
            if not self._msta() & self._MSTA_DONE:
                started = True
                break
            time.sleep(0.05)
        while not self._msta() & self._MSTA_DONE:
            if time.time() - t0 > timeout:
                raise TimeoutError(
                    f"{self.alias.get_full_name()}: {what} did not finish within "
                    f"{timeout} s (MSTA={self._msta()})"
                )
            time.sleep(0.1)
        msta = self._msta()
        if msta & (self._MSTA_PROBLEM | self._MSTA_COMM_ERROR):
            raise AdjustableError(
                f"{self.alias.get_full_name()}: controller reports a "
                f"{'communication error' if msta & self._MSTA_COMM_ERROR else 'problem'}"
                f" after {what} (MSTA={msta})"
            )
        return started

    # home/calibrate_sensor are shadowed on every instance by the
    # AdjustableTrigger of the same name, whose call drops all arguments --
    # code that passes timeouts uses _home/_calibrate_sensor.
    def home(self, timeout=120, start_timeout=3):
        """Reference the stage in the preferred direction and wait until it
        is homed."""
        self._home(timeout=timeout, start_timeout=start_timeout)

    def _home(self, timeout=120, start_timeout=3):
        direction = self.preferred_home_direction.get_current_value()
        if direction == "reverse" or direction is False:
            self.home_reverse(1)
        else:
            self.home_forward(1)
        self._wait_for_driver_action("homing", start_timeout, timeout)
        if not self._msta() & self._MSTA_HOMED:
            raise AdjustableError(
                f"{self.alias.get_full_name()}: homing finished but the stage "
                f"is not referenced (MSTA={self._msta()})"
            )

    def calibrate_sensor(self, timeout=60, start_timeout=3):
        """Run the controller's sensor calibration and wait until it is
        done."""
        self._calibrate_sensor(timeout=timeout, start_timeout=start_timeout)

    def _calibrate_sensor(self, timeout=60, start_timeout=3):
        self._pv_calibrate_sensor(1)
        self._wait_for_driver_action("calibration", start_timeout, timeout)

    def diagnose(self, query_controller=False, verbose=True):
        """Why does this channel not work? Read-only EPICS checks (is the
        IOC polling the axis at all, MSTA flags, alarms); with
        query_controller=True also asks the controller itself through the
        IOC's asyn record (read-only get commands). Prints a report and
        returns it as a list with one dict. See eco.motion.smaract_diagnose."""
        from ..motion.smaract_diagnose import diagnose_channels

        return diagnose_channels(
            [self.pvname], query_controller=query_controller, verbose=verbose
        )

    def startup_stage(
        self,
        sensor_type=None,
        max_frequency=None,
        calibrate=True,
        home=True,
        calibration_timeout=60,
        homing_timeout=120,
        wait=True,
        verbose=True,
    ):
        """Bring a stage into a defined state after the controller or the
        stage has been (re)connected:

        1. set the sensor type (default: the type the controller reports now),
        2. set the maximum closed-loop frequency (default: the present
           setting -- MCS1 channels have no readback for it),
        3. calibrate the sensor and wait for the calibration to finish,
        4. home the stage and wait until it is referenced.

        With wait=False it runs in a background thread, which is returned;
        its join() returns the result or raises what the startup raised, so
        several stages can be started at once (see
        SmaractController.startup)."""
        if not wait:
            thread = PropagatingThread(
                target=self.startup_stage,
                kwargs=dict(
                    sensor_type=sensor_type,
                    max_frequency=max_frequency,
                    calibrate=calibrate,
                    home=home,
                    calibration_timeout=calibration_timeout,
                    homing_timeout=homing_timeout,
                    wait=True,
                    verbose=verbose,
                ),
                name=f"smaract_startup_{self.pvname}",
                daemon=True,
            )
            thread.start()
            return thread

        name = self.alias.get_full_name()

        def report(message):
            if verbose:
                print(f"{name}: {message}")

        pars = self.motor_parameters
        if sensor_type is None:
            sensor_type = pars.sensor_type_num.get_current_value()
            if sensor_type is None:
                raise AdjustableError(f"{name}: sensor type readback cannot be read")
        pars.sensor_type_num.set_target_value(int(sensor_type)).wait(timeout=10)
        report(f"sensor type set to {int(sensor_type)}")

        if max_frequency is None:
            max_frequency = pars.max_frequency.get_current_value()
            if max_frequency is None:
                raise AdjustableError(f"{name}: max frequency cannot be read")
        pars.max_frequency.set_target_value(int(max_frequency)).wait(timeout=10)
        report(f"max frequency set to {int(max_frequency)} Hz")

        if calibrate:
            report("calibrating sensor ...")
            self._calibrate_sensor(timeout=calibration_timeout)
            report("calibration done")
        if home:
            report("homing ...")
            self._home(timeout=homing_timeout)
            report(f"homed, at {self.get_current_value()}")
        return {
            "sensor_type": int(sensor_type),
            "max_frequency": int(max_frequency),
            "calibrated": bool(calibrate),
            "homed": bool(home),
        }

    def set_target_value(self, value, hold=False, check=True):
        """Adjustable convention"""

        def changer(value):
            # kick off the move without blocking, then watch the readback and
            # time out on inactivity rather than on a fixed maximum duration.
            name = f"{self.alias.get_full_name()} ({self.pvname})"
            try:
                self._status = _move_and_wait(
                    self._motor,
                    value,
                    check=check,
                    stall_timeout=self._motion_stall_timeout,
                    name=name,
                )
            except AdjustableError as e:
                self._status = getattr(e, "status", -5)
                self._status_message = str(e)
                raise
            self._status_message = _status_messages[self._status]
            if self._status > 0:
                print("\n")
                print(self._status_message)

        #        changer = lambda value: self._motor.move(\
        #                value, ignore_limits=(not check),
        #                wait=True)
        return Changer(
            target=value,
            parent=self,
            changer=changer,
            hold=hold,
            stopper=self._motor.stop,
        )

    def stop(self):
        """Adjustable convention"""
        try:
            self._currentChange.stop()
        except:
            self.mode.set_target_value(0)
        pass

    def get_current_value(self, posType="user", readback=True):
        """Adjustable convention"""
        _keywordChecker([("posType", posType, _posTypes)])
        if posType == "user":
            return self._motor.get_position(readback=readback)
        if posType == "dial":
            return self._motor.get_position(readback=readback, dial=True)
        if posType == "raw":
            return self._motor.get_position(readback=readback, raw=True)

    def reset_current_value_to(self, value, posType="user"):
        """Adjustable convention"""
        _keywordChecker([("posType", posType, _posTypes)])
        if posType == "user":
            return self._motor.set_position(value)
        if posType == "dial":
            return self._motor.set_position(value, dial=True)
        if posType == "raw":
            return self._motor.set_position(value, raw=True)

    def get_moveDone(self):
        """Adjustable convention"""
        """ 0: moving 1: move done"""
        return PV(str(self.pvname + ".DMOV")).value

    def set_limits(
        self, low_limit, high_limit, posType="user", relative_to_present=False
    ):
        """
        set limits. usage: set_limits(low_limit, high_limit)

        """
        _keywordChecker([("posType", posType, _posTypes)])
        ll_name, hl_name = "LLM", "HLM"
        if posType == "dial":
            ll_name, hl_name = "DLLM", "DHLM"
        if relative_to_present:
            v = self.get_current_value(posType=posType)
            low_limit = v + low_limit
            high_limit = v + high_limit
        self._motor.put(ll_name, low_limit)
        self._motor.put(hl_name, high_limit)

    def add_value_callback(self, callback, index=None):
        return self._motor.get_pv("RBV").add_callback(callback=callback, index=index)

    def clear_value_callback(self, index=None):
        if index:
            self._motor.get_pv("RBV").remove_callback(index)
        else:
            self._motor.get_pv("RBV").clear_callbacks()

    def get_limits(self, posType="user"):
        """Adjustable convention"""
        _keywordChecker([("posType", posType, _posTypes)])
        ll_name, hl_name = "LLM", "HLM"
        if posType == "dial":
            ll_name, hl_name = "DLLM", "DHLM"
        return self._motor.get(ll_name), self._motor.get(hl_name)

    def gui(self):
        pv, m = tuple(self.pvname.split(":"))
        self._run_cmd(
            f'caqtdm -macro "P={pv},M=:{m}, T=MCS" /sf/controls/config/qt/motorx_all.ui'
        )

    def gui_extra(self):
        pv, m = tuple(self.pvname.split(":"))
        self._run_cmd(f'caqtdm -macro "P={pv},M={m}" /ioc/modules/qt/MCS_extra.ui')

    # return string with motor value as variable representation
    def __str__(self):
        # """ return short info for the current motor"""
        s = f"{self.name}"
        s += f"\t@ {colorama.Style.BRIGHT}{self.get_current_value():1.6g}{colorama.Style.RESET_ALL} (dial @ {self.get_current_value(posType='dial'):1.6g}; stat: {self.status_flag().name})"
        # # s +=  "\tuser limits      (low,high) : {:1.6g},{:1.6g}\n".format(*self.get_limits())
        s += f"\n{colorama.Style.DIM}low limit {colorama.Style.RESET_ALL}"
        s += ValueInRange(*self.get_limits()).get_str(self.get_current_value())
        s += f" {colorama.Style.DIM}high limit{colorama.Style.RESET_ALL}"
        # # s +=  "\tuser limits      (low,high) : {:1.6g},{1.6g}".format(self.get_limits())
        return s

    def __repr__(self):
        return str(self)

    def __call__(self, value):
        self._currentChange = self.set_target_value(value)

    def _tweak_ioc(self, step_value=None, go_to_current_value_first=True):
        if go_to_current_value_first:
            self.set_target_value(self.get_current_value()).wait()
        if _tweak_panel_instead(self, step_value):
            return

        pv = self._motor.get_pv("TWV")
        pvf = self._motor.get_pv("TWF")
        pvr = self._motor.get_pv("TWR")
        if not step_value:
            step_value = pv.get()
        print(f"Tweaking {self.name} at step size {step_value}", end="\r")

        help = "q = exit; up = step*2; down = step/2, left = neg dir, right = pos dir\n"
        help = help + "g = go abs, s = set"
        print(f"tweaking {self.name}")
        print(help)
        print(f"Starting at {self.get_current_value()}")
        step_value = float(step_value)
        oldstep = 0
        k = KeyPress()
        cll = colorama.ansi.clear_line()

        class Printer:
            def print(self, **kwargs):
                print(
                    cll + f"stepsize: {self.stepsize}; current: {kwargs['value']}",
                    end="\r",
                )

        p = Printer()
        print(" ")
        p.stepsize = step_value
        p.print(value=self.get_current_value())
        ind_callback = self.add_value_callback(p.print)
        pv.put(step_value)
        while k.isq() is False:
            if oldstep != step_value:
                p.stepsize = step_value
                p.print(value=self.get_current_value())
                oldstep = step_value
            k.waitkey()
            if k.isu():
                step_value = step_value * 2.0
                pv.put(step_value)
            elif k.isd():
                step_value = step_value / 2.0
                pv.put(step_value)
            elif k.isr():
                pvf.put(1)
            elif k.isl():
                pvr.put(1)
            elif k.iskey("g"):
                print("enter absolute position (char to abort go to)")
                sys.stdout.flush()
                v = sys.stdin.readline()
                try:
                    v = float(v.strip())
                    self.set_target_value(v)
                except:
                    print("value cannot be converted to float, exit go to mode ...")
                    sys.stdout.flush()
            elif k.iskey("s"):
                print("enter new set value (char to abort setting)")
                sys.stdout.flush()
                v = sys.stdin.readline()
                try:
                    v = float(v[0:-1])
                    self.reset_current_value_to(v)
                except:
                    print("value cannot be converted to float, exit go to mode ...")
                    sys.stdout.flush()
            elif k.isq():
                break
            else:
                print(help)
        self.clear_value_callback(index=ind_callback)
        print(f"final position: {self.get_current_value()}")
        print(f"final tweak step: {pv.get()}")

    tweak = _tweak_ioc_entry
    _widget_tweak = _widget_tweak_ioc


@spec_convenience
@update_changes
@get_from_archive
@value_property
class SmaractRecord_old(Assembly):
    # Note: this is the one that works with the old SmarAct IOCs before Thierry made changes in 09/2023
    def __init__(
        self,
        pvname,
        name=None,
        elog=None,
        # alias_fields={"readback": "RBV"},
        alias_fields={},
        backlash_definition=False,
        expect_bad_limits=True,
    ):
        super().__init__(name=name)
        # self.settings.append(self)
        self.settings_collection.append(self, force=True)

        self.pvname = pvname
        self._motor = _Motor(pvname)
        # a move is aborted only if the readback stops progressing for this many
        # seconds (see _wait_for_motion), not after a fixed maximum duration.
        self._motion_stall_timeout = 10.0
        self._elog = elog
        for an, af in alias_fields.items():
            self.alias.append(
                Alias(an, channel=".".join([pvname, af]), channeltype="CA")
            )
        self._currentChange = None

        self._append(
            AdjustablePvEnum,
            self.pvname + "_POS_TYPE_RB",
            pvname_set=self.pvname + "_POS_TYPE_SP",
            name="sensor_type",
            is_setting=True,
        )
        self._append(
            AdjustablePv,
            self.pvname + "_MAX_FREQ",
            name="max_frequency",
            is_setting=True,
        )
        self._append(AdjustablePv, self.pvname + ".VELO", name="speed", is_setting=True)
        self._append(
            AdjustablePv,
            self.pvname + ".ACCL",
            name="acceleration_time",
            is_setting=True,
        )
        self._append(
            AdjustablePv, self.pvname + ".LLM", name="limit_low", is_setting=True
        )
        self._append(
            AdjustablePv, self.pvname + ".HLM", name="limit_high", is_setting=True
        )
        self._append(
            AdjustablePvEnum,
            self.pvname + ".STAT",
            name="status_flag",
            is_setting=False,
            is_display=True,
        )
        self._append(
            AdjustablePvEnum, self.pvname + ".DIR", name="direction", is_setting=True
        )
        self._append(AdjustablePv, self.pvname + ".OFF", name="offset", is_setting=True)
        self._append(
            AdjustablePv, self.pvname + ".FOFF", name="force_offset", is_setting=True
        )
        self._append(
            AdjustablePv,
            self.pvname + "_AUTO_SET_EGU",
            name="autoset_unit",
            is_setting=True,
        )

        self._append(
            AdjustablePv,
            self.pvname + ".HOMR",
            name="home_forward",
            is_setting=False,
            is_status=False,
            is_display=False,
        )
        self._append(
            AdjustablePv,
            self.pvname + ".HOMR",
            name="home_reverse",
            is_setting=False,
            is_status=False,
            is_display=False,
        )
        # home()/calibrate_sensor() (defined below) already orchestrate the
        # right raw PV plus waiting for completion -- wired in as the
        # public triggers instead of the raw PVs individually, so a button
        # always does the full, correct action (see AdjustableTrigger)
        self._append(AdjustableTrigger, self.home, name="home", button_label="Home")
        self._append(
            AdjustableTrigger,
            self.calibrate_sensor,
            name="calibrate_sensor",
            button_label="Calibrate Sensor",
        )

        self._append(
            DetectorPvData,
            self.pvname + ".RBV",
            name="readback",
            is_setting=False,
            is_display=True,
        )

        self._append(
            AdjustablePvEnum, self.pvname + ".SPMG", name="mode", is_setting=False
        )
        self._append(
            DetectorPvData, self.pvname + ".MSTA", name="_flags", is_setting=False
        )
        self._append(
            SmaractRecordFlags,
            self.pvname,
            self._flags,
            name="flags",
            is_display="recursive",
            is_status=True,
        )

        self._append(
            AdjustablePvString, self.pvname + ".EGU", name="unit", is_setting=True
        )
        self._append(
            AdjustablePvString,
            self.pvname + ".DESC",
            name="description",
            is_setting=True,
        )
        self._append(
            AdjustablePv,
            self.pvname + "_CAL_CMD",
            name="_pv_calibrate_sensor",
            is_setting=True,
            is_status=False,
            is_display=False,
        )
        if backlash_definition:
            self._append(
                AdjustablePv,
                self.pvname + ".BVEL",
                name="backlash_velocity",
                is_setting=True,
            )
            self._append(
                AdjustablePv,
                self.pvname + ".BACC",
                name="backlash_acceleration",
                is_setting=True,
            )
            self._append(
                AdjustablePv,
                self.pvname + ".BDST",
                name="backlash_distance",
                is_setting=True,
            )
            self._append(
                AdjustablePv,
                self.pvname + ".FRAC",
                name="backlash_fraction",
                is_setting=True,
            )
        if expect_bad_limits:
            self.check_bad_limits()

    def check_bad_limits(self, abs_set_value=2**53):
        ll, hl = self.get_limits()
        if ll == 0 and hl == 0:
            self.set_limits(-abs_set_value, abs_set_value)

    def home(self):
        self.home_forward(1)
        time.sleep(0.1)
        while not self.flags.is_homed.get_current_value():
            time.sleep(0.1)

    def calibrate_sensor(self):
        self._pv_calibrate_sensor(1)
        time.sleep(0.1)
        while not self.flags.motion_complete.get_current_value():
            time.sleep(0.1)

    def set_target_value(self, value, hold=False, check=True):
        """Adjustable convention"""

        def changer(value):
            # kick off the move without blocking, then watch the readback and
            # time out on inactivity rather than on a fixed maximum duration.
            name = f"{self.alias.get_full_name()} ({self.pvname})"
            try:
                self._status = _move_and_wait(
                    self._motor,
                    value,
                    check=check,
                    stall_timeout=self._motion_stall_timeout,
                    name=name,
                )
            except AdjustableError as e:
                self._status = getattr(e, "status", -5)
                self._status_message = str(e)
                raise
            self._status_message = _status_messages[self._status]
            if self._status > 0:
                print("\n")
                print(self._status_message)

        #        changer = lambda value: self._motor.move(\
        #                value, ignore_limits=(not check),
        #                wait=True)
        return Changer(
            target=value,
            parent=self,
            changer=changer,
            hold=hold,
            stopper=self._motor.stop,
        )

    def stop(self):
        """Adjustable convention"""
        try:
            self._currentChange.stop()
        except:
            self.mode.set_target_value(0)
        pass

    def get_current_value(self, posType="user", readback=True):
        """Adjustable convention"""
        _keywordChecker([("posType", posType, _posTypes)])
        if posType == "user":
            return self._motor.get_position(readback=readback)
        if posType == "dial":
            return self._motor.get_position(readback=readback, dial=True)
        if posType == "raw":
            return self._motor.get_position(readback=readback, raw=True)

    def reset_current_value_to(self, value, posType="user"):
        """Adjustable convention"""
        _keywordChecker([("posType", posType, _posTypes)])
        if posType == "user":
            return self._motor.set_position(value)
        if posType == "dial":
            return self._motor.set_position(value, dial=True)
        if posType == "raw":
            return self._motor.set_position(value, raw=True)

    def get_moveDone(self):
        """Adjustable convention"""
        """ 0: moving 1: move done"""
        return PV(str(self.pvname + ".DMOV")).value

    def set_limits(
        self, low_limit, high_limit, posType="user", relative_to_present=False
    ):
        """
        set limits. usage: set_limits(low_limit, high_limit)

        """
        _keywordChecker([("posType", posType, _posTypes)])
        ll_name, hl_name = "LLM", "HLM"
        if posType == "dial":
            ll_name, hl_name = "DLLM", "DHLM"
        if relative_to_present:
            v = self.get_current_value(posType=posType)
            low_limit = v + low_limit
            high_limit = v + high_limit
        self._motor.put(ll_name, low_limit)
        self._motor.put(hl_name, high_limit)

    def add_value_callback(self, callback, index=None):
        return self._motor.get_pv("RBV").add_callback(callback=callback, index=index)

    def clear_value_callback(self, index=None):
        if index:
            self._motor.get_pv("RBV").remove_callback(index)
        else:
            self._motor.get_pv("RBV").clear_callbacks()

    def get_limits(self, posType="user"):
        """Adjustable convention"""
        _keywordChecker([("posType", posType, _posTypes)])
        ll_name, hl_name = "LLM", "HLM"
        if posType == "dial":
            ll_name, hl_name = "DLLM", "DHLM"
        return self._motor.get(ll_name), self._motor.get(hl_name)

    def gui(self):
        pv, m = tuple(self.pvname.split(":"))
        self._run_cmd(f'caqtdm -macro "S={pv},M={m}" MCS_expert.ui')

    # return string with motor value as variable representation
    def __str__(self):
        # """ return short info for the current motor"""
        s = f"{self.name}"
        s += f"\t@ {colorama.Style.BRIGHT}{self.get_current_value():1.6g}{colorama.Style.RESET_ALL} (dial @ {self.get_current_value(posType='dial'):1.6g}; stat: {self.status_flag().name})"
        # # s +=  "\tuser limits      (low,high) : {:1.6g},{:1.6g}\n".format(*self.get_limits())
        s += f"\n{colorama.Style.DIM}low limit {colorama.Style.RESET_ALL}"
        s += ValueInRange(*self.get_limits()).get_str(self.get_current_value())
        s += f" {colorama.Style.DIM}high limit{colorama.Style.RESET_ALL}"
        # # s +=  "\tuser limits      (low,high) : {:1.6g},{1.6g}".format(self.get_limits())
        return s

    def __repr__(self):
        return str(self)

    def __call__(self, value):
        self._currentChange = self.set_target_value(value)

    def _tweak_ioc(self, step_value=None):
        if _tweak_panel_instead(self, step_value):
            return
        pv = self._motor.get_pv("TWV")
        pvf = self._motor.get_pv("TWF")
        pvr = self._motor.get_pv("TWR")
        if not step_value:
            step_value = pv.get()
        print(f"Tweaking {self.name} at step size {step_value}", end="\r")

        help = "q = exit; up = step*2; down = step/2, left = neg dir, right = pos dir\n"
        help = help + "g = go abs, s = set"
        print(f"tweaking {self.name}")
        print(help)
        print(f"Starting at {self.get_current_value()}")
        step_value = float(step_value)
        oldstep = 0
        k = KeyPress()
        cll = colorama.ansi.clear_line()

        class Printer:
            def print(self, **kwargs):
                print(
                    cll + f"stepsize: {self.stepsize}; current: {kwargs['value']}",
                    end="\r",
                )

        p = Printer()
        print(" ")
        p.stepsize = step_value
        p.print(value=self.get_current_value())
        ind_callback = self.add_value_callback(p.print)
        pv.put(step_value)
        while k.isq() is False:
            if oldstep != step_value:
                p.stepsize = step_value
                p.print(value=self.get_current_value())
                oldstep = step_value
            k.waitkey()
            if k.isu():
                step_value = step_value * 2.0
                pv.put(step_value)
            elif k.isd():
                step_value = step_value / 2.0
                pv.put(step_value)
            elif k.isr():
                pvf.put(1)
            elif k.isl():
                pvr.put(1)
            elif k.iskey("g"):
                print("enter absolute position (char to abort go to)")
                sys.stdout.flush()
                v = sys.stdin.readline()
                try:
                    v = float(v.strip())
                    self.set_target_value(v)
                except:
                    print("value cannot be converted to float, exit go to mode ...")
                    sys.stdout.flush()
            elif k.iskey("s"):
                print("enter new set value (char to abort setting)")
                sys.stdout.flush()
                v = sys.stdin.readline()
                try:
                    v = float(v[0:-1])
                    self.reset_current_value_to(v)
                except:
                    print("value cannot be converted to float, exit go to mode ...")
                    sys.stdout.flush()
            elif k.isq():
                break
            else:
                print(help)
        self.clear_value_callback(index=ind_callback)
        print(f"final position: {self.get_current_value()}")
        print(f"final tweak step: {pv.get()}")

    tweak = _tweak_ioc_entry
    _widget_tweak = _widget_tweak_ioc


flag_names_smaract_record = {
    0: "direction",
    1: "motion_complete",
    # 2:"pos_limit_switch",
    # 3:"home_switch",
    # 4:"unused",
    # 5:"closed_loop_position",
    # 6:"slipstall_detected",
    # 7:"at_home_position",
    # 8:"encoder_is_present",
    # 9:"problem",
    # 10:"moving",
    # 11:"gain_support",
    # 12:"communication_error",
    # 13:"neg_limit_switch",
    14: "is_homed",
}


class SmaractRecordFlags(Assembly):
    def __init__(self, pvname, flags, name="flags"):
        super().__init__(name=name)
        self.pvname = pvname
        self._append(DetectorPvData, self.pvname + ".MISS", name="has_reached")
        self._flags = flags
        for i, flag_name in flag_names_smaract_record.items():
            self._append(
                DetectorVirtual,
                [self._flags],
                partial(self._get_flag_index_value, index=i),
                name=flag_name,
                is_display=True,
            )

    def _get_flag_index_value(self, value, index):
        return int("{0:015b}".format(int(value))[-1 * (index + 1)]) == 1


@spec_convenience
@value_property
@tweak_option
class DcmConfigAdj(Assembly):
    def __init__(
        self,
        name=None,
        dcm_config_dict=None,
        energy=None,
        crystal=None,
    ):
        super().__init__(name=name)
        self.dcm_config_dict = dcm_config_dict
        self.crystal = crystal
        self.energy = energy

    def get_adjustable(self):
        crystal_number = self.crystal().value
        config_crystal = self.dcm_config_dict[crystal_number]
        adj = config_crystal.__dict__[self.name]
        return adj

    def move(self, value):
        adj = self.get_adjustable()
        adj(value)
        sleep(0.2)
        energy = self.energy.get_current_value()
        self.energy.set_target_value(energy)

    def stop(self):
        """Adjustable convention"""
        pass

    def set_target_value(self, value):
        return self.set_target_value(value)

    def get_current_value(self):
        adj = self.get_adjustable()
        return adj.get_current_value()
