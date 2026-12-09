import datahub as dh
from scipy.signal import find_peaks
from scipy.optimize import curve_fit
from eco.loptics.position_monitors import CameraPositionMonitor
from scipy.special import erf
import pylab as plt
from eco.motion.coordinate_transformation import CartCooRotated
from ..elements.assembly import Assembly
from functools import partial
from pathlib import Path

from ..devices_general.motors import (
    SmaractStreamdevice,
    MotorRecord,
    SmaractRecord,
    ThorlabsPiezoRecord,
)
from ..elements.adjustable import (
    AdjustableMemory,
    AdjustableVirtual,
    AdjustableGetSet,
    AdjustableFS,
    AdjustableTrigger,
    spec_convenience,
    update_changes,
    value_property,
    tweak_option,
)
from ..devices_general.cameras_swissfel import CameraBasler
from cam_server import PipelineClient
from eco.devices_general.utilities import Changer
from eco.devices_general.pipelines_swissfel import Pipeline
from ..epics_utils.adjustable import AdjustablePv, AdjustablePvEnum
from ..epics_utils.detector import DetectorPvData, DetectorPvString
from eco.detector.detectors_psi import DetectorBsStream
from ..devices_general.detectors import (
    DetectorVirtual,
)  # TODO should not come from swvices_general but from elements.
from ..devices_general.powersockets import MpodChannel

from ..timing.lasertiming_edwin import XltEpics, LaserRateControl
import colorama
import datetime
from pint import UnitRegistry
import numpy as np
import time
from epics import PV
from .opa import White, Prime, TwinsPump, TwinsSeed

# from time import sleep

ureg = UnitRegistry()


class IncouplingCleanBernina(Assembly):
    def __init__(self, name=None):
        super().__init__(name=name)
        self._append(
            SmaractRecord,
            "SARES20-MCS1:MOT_14",
            name="tilt",
            is_setting=True,
            is_display=True,
        )
        self._append(
            SmaractRecord,
            "SARES20-MCS1:MOT_13",
            name="rotation",
            is_setting=True,
            is_display=True,
        )
        self._append(
            SmaractRecord,
            "SARES20-MCS1:MOT_15",
            name="transl_vertical",
            is_setting=True,
            is_display=True,
        )
        self._append(
            MotorRecord,
            "SARES20-MF2:MOT_5",
            name="transl_horizontal",
            is_setting=True,
            is_display=True,
        )


class THzWork(Assembly):
    def __init__(self, name=None):
        super().__init__(name=name)
        self._append(
            SmaractRecord,
            "SLAAR21-LMTS-SMAR1:MOT_5",
            name="delaystage_ftir",
            is_setting=True,
        )
        self._append(
            DelayTime,
            self.delaystage_ftir,
            name="delay_ftir",
            is_setting=True,
        )
        self._append(
            SmaractRecord,
            "SLAAR21-LMTS-SMAR1:MOT_0",
            name="delaystage_lno_eos",
            is_setting=True,
        )

        self._append(
            DelayTime,
            self.delaystage_lno_eos,
            name="delay_lno_eos",
            is_setting=True,
        )
        self._append(
            SmaractRecord,
            "SLAAR21-LMTS-SMAR1:MOT_4",
            name="dfg_rot",
            is_setting=True,
        )
        self._append(
            SmaractRecord,
            "SLAAR21-LMTS-SMAR1:MOT_3",
            name="dfg_pos",
            is_setting=True,
        )
        self._append(
            MotorRecord,
            "SLAAR21-LMOT-M532:MOT",
            name="compressor_35fs",
            is_setting=True,
        )
        self._append(
            MotorRecord,
            "SLAAR21-LMOT-M547:MOT",
            name="compressor_100fs",
            is_setting=True,
        )
        self.motor_configuration_thorlabs = {
            "beam_1": {
                "pvname": "SLAAR21-LMOT-ELL2",
            },
            "beam_2": {
                "pvname": "SLAAR21-LMOT-ELL5",
            },
        }

        ### thorlabs piezo motors ###
        for name, config in self.motor_configuration_thorlabs.items():
            self._append(
                ThorlabsPiezoRecord,
                pvname=config["pvname"],
                name=name,
                is_setting=True,
            )


class MIRVirtualStages(Assembly):
    def __init__(self, name=None, nx=None, nz=None, mx=None, mz=None):
        super().__init__(name=name)
        self._nx = nx
        self._nz = nz
        self._mx = mx
        self._mz = mz
        self._append(
            AdjustableFS,
            "/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/p21954_lens_z0.json",
            name="offset_lens_z",
            default_value=0,
            is_setting=True,
        )
        self._append(
            AdjustableFS,
            "/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/p21954_lens_x0.json",
            name="offset_lens_x",
            default_value=0,
            is_setting=True,
        )
        self._append(
            AdjustableFS,
            "/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/p21954_par_z0.json",
            name="offset_par_z",
            default_value=0,
            is_setting=True,
        )
        self._append(
            AdjustableFS,
            "/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/p21954_mir_z0.json",
            name="offset_mir_z",
            default_value=0,
            is_setting=True,
        )

        def get_focus_lens_z(nx, nz):
            return nz - self.offset_lens_z()

        def set_focus_lens_z(z):
            nx = self.offset_lens_x() - z * np.tan(np.deg2rad(10))
            nz = self.offset_lens_z() + z
            return nx, nz

        self._append(
            AdjustableVirtual,
            [nx, nz],
            get_focus_lens_z,
            set_focus_lens_z,
            reset_current_value_to=True,
            name="focus_lens",
        )

        def get_focus_par_z(mx, mz):
            return mx - self.offset_par_z()

        def set_focus_par_z(z):
            mx = self.offset_par_z() + z
            mz = self.offset_mir_z() + z
            return mx, mz

        self._append(
            AdjustableVirtual,
            [mx, mz],
            get_focus_par_z,
            set_focus_par_z,
            reset_current_value_to=True,
            name="focus_par",
        )

    def set_offsets_to_current_value(self):
        self.offset_lens_x.mv(self._nx())
        self.offset_lens_z.mv(self._nz())
        self.offset_par_z.mv(self._mx())
        self.offset_mir_z.mv(self._mz())


class MidIR(Assembly):
    def __init__(
        self,
        name=None,
        pipeline_projection="Bernina_mid_IR_CEP_projection",
        pipeline_analysis="Bernina_mid_IR_CEP_analysis",
        pipeline_pv_writing="Bernina_mid_IR_CEP_populate_pvs",
        pvname_onoff="SARES20-MPD1:103-SWITCH_SP",
    ):
        super().__init__(name=name)

        self.motor_configuration_thorlabs = {
            "polarizer1": {
                "pvname": "SLAAR21-LMOT-ELL1",
            },
            "polarizer2": {
                "pvname": "SLAAR21-LMOT-ELL5",
            },
        }

        ### thorlabs piezo motors ###
        for name, config in self.motor_configuration_thorlabs.items():
            self._append(
                ThorlabsPiezoRecord,
                pvname=config["pvname"],
                name=name,
                is_setting=True,
            )
        # self._append(AdjustablePvEnum, pvname_onoff, name="light", is_setting=True)
        self._append(
            MpodChannel,
            pvbase="SARES21-PS7071",
            channel_number=4,
            name="light",
        )

        self._append(
            MotorRecord,
            "SARES20-XPS1:MOT_Y",
            name="x",
            is_setting=True,
            is_display=True,
        )
        self._append(
            MotorRecord,
            "SARES20-XPS1:MOT_Z",
            name="y",
            is_setting=True,
            is_display=True,
        )
        self._append(
            MotorRecord,
            "SARES20-XPS1:MOT_X",
            name="z",
            is_setting=True,
            is_display=True,
        )
        # self._append(
        #     MotorRecord,
        #     "SARES20-MF1:MOT_16",
        #     name="polariser",
        #     is_setting=True,
        #     is_display=True,
        # )
        self._append(
            SmaractRecord,
            "SARES20-MCS1:MOT_1",
            name="mirr_z",
            is_setting=True,
            is_display=True,
        )
        self._append(
            MotorRecord,
            "SLAAR21-LMTS-SMAR1:MOT_2",
            name="wedge_prism",
            is_setting=True,
            is_display=True,
        )
        self._append(
            SmaractRecord,
            "SARES20-MCS1:MOT_7",
            name="power_check",
            is_setting=True,
            is_display=True,
        )

        self._append(
            MotorRecord,
            "SLAAR21-LMOT-M521:MOTOR_1",
            name="delaystage_cep",
            is_setting=True,
        )
        self._append(
            DelayTime,
            self.delaystage_cep,
            name="delay_cep",
            is_setting=True,
        )
        self._append(
            CameraBasler,
            "SLAAR21-LCAM-CS841",
            name="camera_spectrometer",
            camserver_alias="MIR_CEP",
            is_setting=True,
        )
        self._append(
            AdjustablePv,
            pvsetname="SLAAR21-SPATTT:AT",
            name="feedback_setpoint",
            accuracy=10,
            is_setting=True,
        )
        self._append(
            AdjustablePv,
            pvsetname="SFBEB01-LGEN-MIR_CEP:FB_ON_GLOBAL",
            name="feedback_enabled",
            accuracy=10,
            is_setting=True,
        )
        self._append(
            DetectorBsStream,
            "SARES20-CEP01:fit_amplitude",
            cachannel="SLAAR21-MIRCEP:AMPLITUDE",
            name="fit_amplitude",
            is_setting=False,
            is_display=True,
        )
        self._append(
            DetectorBsStream,
            "SARES20-CEP01:fit_phase",
            cachannel="SLAAR21-MIRCEP:PHASE",
            name="fit_phase",
            is_setting=False,
            is_display=True,
        )
        self._append(
            DetectorBsStream,
            "SARES20-CEP01:fit_x0",
            cachannel="SLAAR21-MIRCEP:X0",
            name="fit_arrival_time",
            is_setting=False,
            is_display=True,
        )
        self._append(
            DetectorBsStream,
            "SARES20-CEP01:fit_fwhm",
            cachannel="SLAAR21-MIRCEP:FWHM",
            name="fit_fwhm",
            is_setting=False,
            is_display=True,
        )
        self._append(
            DetectorBsStream,
            "SARES20-CEP01:fit_frequency",
            cachannel="SLAAR21-MIRCEP:FREQUENCY",
            name="fit_frequency",
            is_setting=False,
            is_display=True,
        )
        self._append(
            DetectorBsStream,
            "SARES20-CEP01:spectrometer_background",
            cachannel=None,
            name="spectrometer_background",
            is_setting=False,
            is_display=True,
        )
        self._append(
            DetectorBsStream,
            "SARES20-CEP01:spectrometer_signal",
            cachannel=None,
            name="spectrometer_signal",
            is_setting=False,
            is_display=True,
        )
        self._append(
            DetectorBsStream,
            "SARES20-CEP01:spectrometer_ratio",
            cachannel=None,
            name="spectrometer_ratio",
            is_setting=False,
            is_display=True,
        )
        # Virtual stages ###
        self._append(
            CartCooRotated,
            x_adj=self.x,
            y_adj=self.y,
            z_adj=self.z,
            names_rotated_axes=["xlens", "ylens", "zlens"],
            file_rotation="/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/p21954_lens_stage_rotation.json",
            name="lens_beam_direction",
        )

        self._append(
            MIRVirtualStages,
            name="virtual_stages",
            nx=self.x,
            nz=self.z,
            mx=self.mirr_z,
            mz=self.z,
            is_setting=True,
        )

        self._append(
            DetectorBsStream,
            "SARES20-CEP01:spectrometer_correlation",
            cachannel=None,
            name="spectrometer_correlation",
            is_setting=False,
            is_display=True,
        )
        self._append(
            DetectorBsStream,
            "SARES20-CEP01:spectrometer_time",
            cachannel=None,
            name="spectrometer_time",
            is_setting=False,
            is_display=True,
        )
        self._append(
            DetectorBsStream,
            "SARES20-CEP01:fft_frequency",
            cachannel=None,
            name="fft_frequency",
            is_setting=False,
            is_display=True,
        )
        self._append(
            DetectorBsStream,
            "SARES20-CEP01:fft_amplitude_abs",
            cachannel=None,
            name="fft_amplitude_abs",
            is_setting=False,
            is_display=True,
        )
        self._append(
            DetectorBsStream,
            "SARES20-CEP01:fft_amplitude_real",
            cachannel=None,
            name="fft_amplitude_real",
            is_setting=False,
            is_display=True,
        )
        self._append(
            DetectorBsStream,
            "SARES20-CEP01:fft_amplitude_imag",
            cachannel=None,
            name="fft_amplitude_imag",
            is_setting=False,
            is_display=True,
        )
        self.proc_client = PipelineClient()
        try:
            self.pipeline_projection = pipeline_projection
            self._append(
                Pipeline,
                self.pipeline_projection,
                name="pipeline_projection",
                is_setting=False,
            )
        except Exception as e:
            print(f"Mid-IR projection pipeline initialization failed with: \n{e}")
        try:
            self.pipeline_analysis = pipeline_analysis
            self._append(
                Pipeline,
                self.pipeline_analysis,
                name="pipeline_analysis",
                is_setting=False,
            )
        except Exception as e:
            print(f"Mid-IR analysis pipeline initialization failed with: \n{e}")
        try:
            self.pipeline_pv_writing = pipeline_pv_writing
            self._append(
                Pipeline,
                self.pipeline_pv_writing,
                name="pipeline_pv_writing",
                is_setting=False,
            )
        except Exception as e:
            print(f"Timetool pv writing pipeline initialization failed with: \n{e}")

    #### Functions for calibrating the piepline ####
    def normstep(self, step):
        """normalizing a test signal for np.correlate"""
        step = step - np.mean(step)
        step = step / np.sum(step**2)
        return step

    def get_reference_function(self, sigma_px=30, reflen=150):
        rng = reflen / np.sqrt(2) / sigma_px / 2
        ref = -erf(np.linspace(-rng, rng, reflen)) / 2
        ref = self.normstep(ref)
        return ref

    def gauss(self, x, x0, fwhm, a):
        return a * np.exp(-((x - x0) ** 2) / fwhm**2 * 4 * np.log(2))

    def gauss_cos(self, x, x0, fwhm, a, f, phase):
        return (
            a
            * np.exp(-((x - x0) ** 2) / fwhm**2 * 4 * np.log(2))
            * np.cos(2 * np.pi * f * (x - x0) - phase)
        )

    def find_signal(self, time, y, distance, diag=False):
        dt = time[1] - time[0]
        xp, _ = find_peaks(abs(y), height=abs(y).max() / 5, distance=distance)
        yp = abs(y)[xp]
        p0 = [xp[yp.argmax()], (xp[-1] - xp[0]) / 3, yp.max()]
        popt, pcov = curve_fit(self.gauss, xp, yp, p0)
        x0, fwhm, a = popt
        xp_sign = xp * np.sign(y[xp])
        xp_pos = xp_sign[xp_sign > 0]
        idx_closest = np.argmin(np.abs(xp_pos - x0))
        weights = abs(y)[xp[:-1]] + abs(y)[xp[1:]]
        f = 1 / (dt * np.average(np.diff(xp), weights=weights) * 2)
        phase = f * (np.min(xp_pos[xp_pos > x0] - x0) * dt) * 2 * np.pi
        x0 = x0 * dt
        fwhm = fwhm * dt
        if diag:
            return x0, fwhm, a, f, phase, xp, yp, xp_pos, idx_closest, popt
        else:
            return x0, fwhm, a, f, phase

    def calibrate(self, wavelength):
        """ """
        table = dh.Table()
        with dh.Bsread() as bsread:
            bsread.add_listener(table)
            bsread.req(["SARES20-CEP01:spectrometer_ratio"], None, 500)
        ratio = np.mean(
            table.as_dataframe()["SARES20-CEP01:spectrometer_ratio"].array, axis=0
        )

        ref = self.get_reference_function(
            self.pipeline_analysis.config.sigma_px(),
            self.pipeline_analysis.config.reflen(),
        )
        c = np.correlate(ratio - 1, ref, "same")
        x = np.arange(len(c))
        x0, fwhm, a, f, phase, xp, yp, xp_pos, idx_closest, popt = self.find_signal(
            x, c, distance=50, diag=True
        )
        weights = abs(c)[xp[:-1]] + abs(c)[xp[1:]]
        period_px = np.average(np.diff(xp), weights=weights) * 2
        ps_per_px = 1 / (3e8 / wavelength / 1e12) / (period_px)
        calibration = [0, ps_per_px, -x0 * ps_per_px]
        time = np.polyval(calibration, x)
        dt = time[1] - time[0]
        plt.close("CEP_calibration")
        fig, (ax1, ax2, ax3, ax4) = plt.subplots(
            4, figsize=(12, 9), num="CEP_calibration", sharex=True
        )

        ax1_px = ax1.twiny()
        ax1_px.plot(
            time,
            self.gauss_cos(x, *popt, f, phase),
            "orange",
            label=f"Reconstructed pulse:    FWHM={popt[1]*ps_per_px*1e3:.4}fs, f={f/dt:.3}THz, phi={phase:.3}",
        )
        ax2.plot(x, ratio, "royalblue", label="sig/bg")
        ax2.plot(
            np.arange(len(ref)) + x0,
            ref / np.max(ref) * (np.max(ratio - 1) - np.min(ratio - 1)) / 2
            + (np.max(ratio - 1) - np.min(ratio - 1)) / 2
            + 0.5,
            "red",
            label="Correlation reference",
        )
        ax3.plot(x, c, "royalblue", label="Correlation")
        ax3.plot(xp, yp, "ko", label="half period")
        ax3.plot(x, self.gauss(x, *popt), "r", label="gaussian fit envelope")
        ax3.axvline(x0, color="k", linestyle="--")
        ax4.axvline(x0, color="k", linestyle="--")
        ax4.plot(xp_pos, c[xp_pos.astype(int)], "ok")
        ax4.plot(
            [x0, xp_pos[idx_closest]],
            [c[xp_pos[idx_closest].astype(int)], c[xp_pos[idx_closest].astype(int)]],
            "-|r",
            label="phase",
        )
        ax4.plot(x, c, "royalblue", label="Correlation")

        for a in (ax1_px, ax2, ax3, ax4):
            a.legend()
        ax4.set_xlabel("pixel")
        ax1_px.set_xlabel("time (ps)")

        fpath = Path.home() / "cep_calib.jpg"
        fig.savefig(str(fpath), dpi=200)
        try:
            msg = f"<h1>CEP calibration results:</h1>\n"
            msg += f"Polynomial c0*x(px)^2 + c1*xs(px) + c2:\n {calibration} \n\n"
            elog = self._get_elog()
            elog.post(msg.replace("\n", "<br>"), fpath)
        except Exception as e:
            print(f"Elog posting failed with:\n {e}")
        print(f"c0*x(px)^2 + c1*xs(px) + c2:\n {calibration}")
        print(f"DID NOT SET CALIBRATION. TO DO SO, TYPE:")
        print(
            f"midir.pipeline_analysis.config.calibration([{calibration[0]},{calibration[1]},{calibration[2]}])"
        )
        return


class Spectrometer(Assembly):
    def __init__(self, pvname, name=None):
        super().__init__(name=name)
        self.pvname = pvname
        self._append(
            AdjustablePvEnum,
            pvname + ":TRIGGER",
            name="trigger_mode",
            is_setting=True,
        )
        self._append(AdjustablePvEnum, pvname + ":INIT", name="state", is_setting=True)
        self._append(
            AdjustablePv,
            pvname + ":EXPOSURE",
            name="exposure_time",
            is_setting=True,
        )
        self._append(DetectorPvData, pvname + ":CENTRE", name="center")
        self._append(DetectorPvData, pvname + ":FWHM", name="fwhm")
        self._append(DetectorPvData, pvname + ":AMPLITUDE", name="amplitude")
        self._append(DetectorPvData, pvname + ":INTEGRAL", name="integral")
        self._append(DetectorPvData, pvname + ":BASE_HEIGHT", name="base_value")
        self._append(
            AdjustablePv, pvname + ":XVAL1", name="spectrum_min", is_setting=True
        )
        self._append(
            AdjustablePv, pvname + ":XVAL2", name="spectrum_max", is_setting=True
        )
        # SLAAR02-LSPC-OSC:SERIALNR


flag_names_filter_wheel = [
    "error",
    "proc_tongle",
    "connected",
    "moving",
    "homed",
    "remote_operation",
]


class FilterWheelFlags(Assembly):
    def __init__(self, flags, name="flags"):
        super().__init__(name=name)
        self._flags = flags
        for flag_name in flag_names_filter_wheel:
            self._append(
                DetectorVirtual,
                [self._flags],
                partial(self._get_flag_name_value, flag_name=flag_name),
                name=flag_name,
                is_status=True,
                is_display=True,
            )

    def _get_flag_name_value(self, value, flag_name=None):
        index = flag_names_filter_wheel.index(flag_name)
        return int("{0:015b}".format(int(value))[-1 * (index + 1)]) == 1


@spec_convenience
@value_property
class FilterWheel(Assembly):
    def __init__(self, pvname, name=None):
        super().__init__(name=name)
        self.pvname = pvname
        # Position get/set: .RBV (readback) and .VAL (setpoint) are separate
        # PVs whose enum tables aren't guaranteed to line up 1:1 (unverified
        # here -- PV unreachable from this host at investigation time).
        # pvname_set reconciles them the same way IonPumpController/dcm_new/
        # offsetMirrors_new/swissfel/motors do (see AdjustablePvEnum._resolve()),
        # instead of treating .RBV and .VAL as two independent, unrelated enums.
        self._append(
            AdjustablePvEnum,
            f"{pvname}.RBV",
            pvname_set=f"{pvname}.VAL",
            name="_val",
            is_setting=True,
        )
        # Separate, untranslated handle onto raw .VAL indices for the
        # home/remote/manual controller commands below (native codes 6/7/8):
        # kept independent of _val's merged/get2set index space, since these
        # are .VAL-only commands not guaranteed to appear in .RBV's own enum
        # table at the same index -- translating them through _val could
        # silently issue the wrong command.
        self._append(
            AdjustablePvEnum, f"{pvname}.VAL", name="_val_cmd", is_setting=False
        )
        self._append(AdjustablePv, f"{pvname}.CMD", name="_cmd", is_setting=False)
        self.set_remote_operation()
        self._append(
            DetectorPvData,
            self.pvname + ".STA",
            name="_flags",
            is_setting=False,
            is_display=False,
        )
        self._append(
            FilterWheelFlags,
            self._flags,
            name="flags",
            is_display="recursive",
            is_setting=False,
            is_status=True,
        )
        self._append(AdjustableTrigger, self.home, name="home", button_label="Home")

    def set_target_value(self, value):
        self._val(value)

    def get_current_value(self):
        return self._val()

    def set_remote_operation(self):
        self._val_cmd(7)

    def set_manual_operation(self):
        self._val_cmd(8)

    def home(self):
        self.set_remote_operation()
        self._val_cmd(6)

    def is_moving(self):
        pass


class FilterWheelAttenuator(Assembly):
    def __init__(self, pvname, name=None):
        super().__init__(name=name)
        self._append(FilterWheel, pvname=pvname + "IFW_A", name="wheel_1")
        self._append(FilterWheel, pvname=pvname + "IFW_B", name="wheel_2")
        self._append(AdjustableTrigger, self.home, name="home", button_label="Home")

        self.targets_1 = {
            "t": 10 ** -np.array([0.2, 0.3, 0.5, 0.6, 1.0]),
            "pos": np.array([1, 2, 3, 4, 5]),
        }
        self.targets_2 = {
            "t": 10 ** -np.array([0.2, 0.3, 0.4, 0.5, 0.6]),
            "pos": np.array([1, 2, 3, 4, 5]),
        }

        self._calc_transmission()

    def _calc_transmission(self):
        t1 = self.targets_1["t"]
        t2 = self.targets_2["t"]
        t_comb = (
            (np.expand_dims(t1, axis=0)).T * (np.expand_dims(t2, axis=0))
        ).flatten()
        pos_comb = np.array(
            [[p1, p2] for p1 in self.targets_1["pos"] for p2 in self.targets_2["pos"]]
        )
        self.transmissions = {"t": t_comb, "pos": pos_comb}

    def home(self):
        self.wheel_1.home()
        self.wheel_2.home()


class StageLxtDelay(Assembly):
    def __init__(self, fine_delay_adj, xlt, direction=1, name=None):
        super().__init__(name=name)
        self._append(fine_delay_adj, name="_fine_delay_adj", is_setting=True)
        self._append(xlt, name="_coarse_delay_adj", is_setting=True)
        self._append(AdjustableMemory, direction, name="_direction", is_setting=True)
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/{name}_combined_delay_phase_shifter_threshold.json",
            name="switch_threshold",
            default_value=50e-12,
            is_setting=True,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/{name}_conbined_fine_adj_offset.json",
            name="offset_fine_adj",
            default_value=0.0,
            is_setting=True,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/{name}_combined_coarse_adj_offset.json",
            name="offset_coarse_adj",
            default_value=0.0,
            is_setting=True,
        )

        self._append(
            AdjustableVirtual,
            [self._fine_delay_adj, self._coarse_delay_adj],
            self._get_comb_delay,
            self._set_comb_delay,
            name="delay",
            unit="s",
        )

    def _get_comb_delay(self, pd, ps):
        ps_rel = ps - self.offset_coarse_adj()
        pd_rel = pd - self.offset_fine_adj()
        return (ps_rel + pd_rel) * self._direction.get_current_value()

    def _set_comb_delay(self, delay):
        if abs(delay) < abs(self.switch_threshold.get_current_value()):
            ### check to prevent slow phaseshifter corrections <50fs
            if (
                np.abs(
                    self._coarse_delay_adj.get_current_value()
                    - self.offset_coarse_adj.get_current_value()
                )
                > 50e-15
            ):
                outcoarse = self.offset_coarse_adj.get_current_value()
            else:
                outcoarse = None
            outfine = (
                self.offset_fine_adj.get_current_value()
                + self._direction.get_current_value() * delay
            )
        else:
            outcoarse = (
                self.offset_coarse_adj.get_current_value()
                + self._direction.get_current_value() * delay
            )
            outfine = self.offset_fine_adj.get_current_value()
        return (outfine, outcoarse)


class LxtCompStageDelay(Assembly):
    def __init__(self, comp_adj, delay_adj, name=None, feedback_enabled_adj=None):
        super().__init__(name=name)
        self._comp_delay_adj = comp_adj
        self._delay_adj = delay_adj
        self._feedback_enabled = feedback_enabled_adj
        # self._append(AdjustableMemory, direction, name="_direction", is_setting=True)
        self._append(
            AdjustableGetSet,
            self._get_comp_delay,
            self._set_comp_delay,
            name="delay",
            unit="s",
            set_returns_changer=False,
        )

    def _get_comp_delay(self):
        return -self._delay_adj()

    def _set_comp_delay(self, delay):
        if self._feedback_enabled is not None:
            fb_on_at_all = self._feedback_enabled.get_current_value()
            self._feedback_enabled(0)
        if self._comp_delay_adj.check_target_value_within_limits(delay):
            ## tt delay stage is within limits and can compensate
            outcomp = delay
            feedback_after_move = 1
        elif abs(self._comp_delay_adj.get_current_value()) > 30e-15:
            ## tt delay stage is not at 0 but outside limits
            outcomp = 0.0
            feedback_after_move = 0
        else:
            ## tt delay stage is close to 0 and should not be moved
            outcomp = self._comp_delay_adj.get_current_value()
            feedback_after_move = 0
        ## move
        changers = [
            self._comp_delay_adj.set_target_value(outcomp, hold=False),
            self._delay_adj.set_target_value(-delay, hold=False),
        ]
        for ch in changers:
            ch.wait()
        ##turn feedback on if tt delay stage is within limits
        if fb_on_at_all and (self._feedback_enabled is not None):
            self._feedback_enabled(feedback_after_move)


#        self._append(
#            AdjustableVirtual,
#            [self._delay_adj, self._comp_delay_adj],
#            self._get_comp_delay,
#            self._set_comp_delay,
#            name="delay",
#            unit="s",
#        )

#    def _get_comp_delay(self, delay, delaycomp):
#        return -delay

#    def _set_comp_delay(self, delay):
#        if self._comp_delay_adj.check_target_value_within_limits(delay):
#            outcomp = delay
#            if self._feedback_enabled is not None:
#                self._feedback_enabled(1)
#        elif abs(self._comp_delay_adj.get_current_value()) > 30e-15:
#            outcomp = 0.0
#            if self._feedback_enabled is not None:
#                self._feedback_enabled(0)
#        else:
#            outcomp = 0.0
#            if self._feedback_enabled is not None:
#                self._feedback_enabled(0)
#        return (-delay, outcomp)


class Stage_LXT_Delay(AdjustableVirtual):
    def __init__(self, fine_delay_adj, coarse_delay_adj, direction=1, name=None):
        self._fine_delay_adj = fine_delay_adj
        self._coarse_delay_adj = coarse_delay_adj
        self._direction = direction
        self.switch_threshold = AdjustableFS(
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/{name}_combined_delay_phase_shifter_threshold.json",
            name="switch_threshold",
            default_value=50e-12,
        )
        self.offset_fine_adj = AdjustableFS(
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/{name}_conbined_fine_adj_offset.json",
            name="offset_fine_adj",
            default_value=0.0,
        )
        self.offset_coarse_adj = AdjustableFS(
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/{name}_combined_coarse_adj_offset.json",
            name="offset_coarse_adj",
            default_value=0.0,
        )

        AdjustableVirtual.__init__(
            self,
            [self._fine_delay_adj, self._coarse_delay_adj],
            self._get_comb_delay,
            self._set_comb_delay,
            name=name,
            unit="s",
        )

    def _get_comb_delay(self, pd, ps):
        ps_rel = ps - self.offset_coarse_adj()
        pd_rel = pd - self.offset_fine_adj()
        return (ps_rel + pd_rel) * self._direction

    def _set_comb_delay(self, delay):
        if abs(delay) < abs(self.switch_threshold()):
            print("setting delay stage")
            ### check to prevent slow phaseshifter corrections <50fs
            if np.abs(self._coarse_delay_adj() - self.offset_coarse_adj()) > 50e-15:
                ps_pos = self.offset_coarse_adj()
            else:
                ps_pos = None
            pd_pos = self.offset_fine_adj() + delay
        else:
            ps_pos = self.offset_coarse_adj() + delay
            pd_pos = self.offset_fine_adj()
        return self._direction * pd_pos, self._direction * ps_pos


@spec_convenience
@value_property
@tweak_option
class PhaseshifterOrig(Assembly):
    def __init__(self, pvname, name=None):
        super().__init__(name=name)
        self.pvname = pvname
        # self._cb = None
        self._append(
            AdjustablePv,
            pvname + ":NEW_DELTA_T",
            name="_set_val",
            unit="ps",
            is_setting=False,
            is_status=False,
            is_display=False,
        )
        self._append(
            DetectorPvData,
            pvname + ":CURR_DELTA_T",
            name="_readback",
            unit="ps",
            is_setting=False,
            is_display=False,
        )

        self._append(
            DetectorVirtual,
            [self._readback],
            lambda val: val / 1e12,
            name="readback",
            unit="s",
        )

        self._append(
            DetectorPvString,
            pvname + ":INFO_LINE2",
            name="status_string",
            is_setting=False,
            is_display=True,
        )

        self._set_new_delay = PV(pvname + ":SET_NEW_PHASE.PROC")
        self._append(AdjustableMemory, "s", name="unit", is_display=False)

    # def _monitor_to_new_delay_set(*args,**kwargs,timeout=30):

    def get_current_value(self):
        return self._readback.get_current_value() * 1e-12

    def _change_value_and_wait(self, value, check_interval=0.03, accuracy=100e-15):
        if np.abs(value) > 0.1:
            raise Exception("Very large value! This value is counted in seconds!")

        is_no_change = np.abs(self.get_current_value() - value) < accuracy
        if is_no_change:
            return

        def set_is_moving_state(**kwargs):
            self.is_moving = not kwargs["value"] == "->New delay was set...OK"

        if not is_no_change:
            self._set_val.set_target_value(value * 1e12).wait()
            cbno = self.status_string._pv.add_callback(callback=set_is_moving_state)
            self.is_moving = True
            self._set_new_delay.put(1)
            while self.is_moving:
                time.sleep(check_interval)
            else:
                self.status_string._pv.clear_callbacks()

    def set_target_value(self, value, hold=False):
        return Changer(
            target=value,
            parent=self,
            changer=self._change_value_and_wait,
            hold=hold,
        )


@spec_convenience
@value_property
class Phaseshifter_MK2(Assembly):
    def __init__(self, pvname, name=None):
        super().__init__(name=name)
        self.pvname = pvname
        self._cb = None
        self._append(
            AdjustablePv,
            pvname + ":PULSE_TIME_END",
            pvreadbackname=pvname + ":PULSE_TIME_NOW",
            name="target",
            unit="ps",
            is_setting=True,
        )
        self._append(
            AdjustablePv, pvname + ":PULSE_TIME_UPDATE", name="enabled", is_setting=True
        )
        self._append(
            AdjustablePv,
            pvname + ":PULSE_TIME_RATE",
            name="speed",
            unit="ps/s",
            is_setting=True,
        )
        self._append(
            AdjustablePv,
            pvname + ":ACTIVE_PROCESS",
            name="_abort",
            is_setting=False,
            is_display=False,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/{name}_limit_high.json",
            default_value=1,
            name="limit_high",
            is_setting=True,
        )
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/{name}_limit_low.json",
            default_value=0,
            name="limit_low",
            is_setting=True,
        )

    ######### Motion commands ########
    def get_limits(self):
        return (self.limit_low(), self.limit_high())

    def set_limits(self, limit_low, limit_high):
        self.limit_low(limit_low)
        self.limit_high(limit_high)

    def stop(self):
        """Adjustable convention"""
        self._abort(1)
        pass

    def get_moveDone(self, value):
        if self._cb:
            self._cb()
        if abs(value - self.target.get_current_value()) < 0.05:
            return True
        else:
            return False

    def move(self, value, check=True, wait=True, update_value_time=0.1, timeout=120):
        if check:
            lim_low, lim_high = self.get_limits()
            if not ((lim_low <= value) and (value <= lim_high)):
                raise AdjustableError("Soft limits violated!")
        self.enabled(1)
        self.target.set_target_value(value * 1e12)
        if wait:
            t_start = time.time()
            time.sleep(update_value_time)
            while not self.get_moveDone(value * 1e12):
                if (time.time() - t_start) > timeout:
                    raise AdjustableError(
                        f"motion timeout reached in phaseshifter motion"
                    )
                time.sleep(update_value_time)

    def set_target_value(self, value, hold=False, check=True):
        changer = lambda value: self.move(value, check=check, wait=True)
        return Changer(
            target=value,
            parent=self,
            changer=changer,
            hold=hold,
            stopper=self.stop,
        )

    def get_current_value(self):
        return self.target() * 1e-12


#: the pump delay stage; `las.delaystage_pump`, `delay_pump`, `advance_pump`
#: unless config_bernina.las.delaystage_names says otherwise
PUMP_STAGE_PV = "SLAAR21-LMOT-M522:MOTOR_1"
DEFAULT_DELAYSTAGE_NAMES = {"pump": PUMP_STAGE_PV}


def _delaystage_names(names):
    """``{"key": "PV name of the motor record"}`` from `names` (a dict, a
    lazy config entry or None -> DEFAULT_DELAYSTAGE_NAMES). Entries whose key
    is not a Python name or whose PV is not a string are left out with a
    message, so a typo in config_bernina never stops the laser from
    initialising."""
    from ..elements.protocols import resolve_lazy

    try:
        names = resolve_lazy(names)
        if hasattr(names, "get_current_value"):
            names = names.get_current_value()
    except Exception as e:
        print(f"las: could not read config_bernina.las.delaystage_names ({e}); using {DEFAULT_DELAYSTAGE_NAMES}")
        names = None
    if not names:
        return dict(DEFAULT_DELAYSTAGE_NAMES)
    table = {}
    for key, pv in dict(names).items():
        if isinstance(key, str) and key.isidentifier() and isinstance(pv, str) and pv.strip():
            table[key] = pv.strip()
        else:
            print(f"las: ignoring the delay stage entry {key!r}: {pv!r} (a Python name and a PV name needed)")
    return table


class LaserBernina(Assembly):
    """The Bernina laser: delay stages, attenuators, phase shifters, ...

    `delaystage_names`, in Bernina ``config_bernina.las.delaystage_names``,
    lists the delay stages that change with the experiment's beam layout:
    ``{"key": "PV of the motor record"}``, e.g. ``{"pulse2":
    "SLAAR21-LMOT-M522:MOTOR_1"}`` gives ``las.delaystage_pulse2`` (mm),
    ``las.delay_pulse2`` (s) and ``las.advance_pulse2`` (= -delay). Without it:
    ``{"pump": PUMP_STAGE_PV}``, i.e. ``delaystage_pump``/``delay_pump``/
    ``advance_pump`` as always. When the pump stage (PUMP_STAGE_PV) has
    another key, its old names stay attributes pointing to the new objects, so
    scripts and older memories using ``las.delay_pump`` keep working."""

    def __init__(self, pvname, name=None, delaystage_names=None):
        super().__init__(name=name)
        self.pvname = pvname
        self._delaystage_names = _delaystage_names(delaystage_names)
        self._build()

    def _append_delaystage(self, key, pv):
        self._append(MotorRecord, pv, name=f"delaystage_{key}", is_setting=True)
        stage = self.__dict__[f"delaystage_{key}"]
        self._append(DelayTime, stage, name=f"delay_{key}", is_setting=True)
        delay = self.__dict__[f"delay_{key}"]
        self._append(
            AdjustableVirtual,
            [delay],
            lambda t: -t,
            lambda t: [-t],
            name=f"advance_{key}",
            is_setting=False,
            is_display=False,
        )
        return stage

    def _append_delaystages(self):
        """The delay stages of `delaystage_names` (see the class doc)."""
        self._pump_stage = None
        for key, pv in self._delaystage_names.items():
            try:
                stage = self._append_delaystage(key, pv)
            except Exception as e:
                print(f"las: delay stage {key} ({pv}) not added: {e}")
                continue
            if pv == PUMP_STAGE_PV and self._pump_stage is None:
                self._pump_stage = stage
                if key != "pump":  # old names keep working
                    for kind in ("delaystage", "delay", "advance"):
                        if f"{kind}_{key}" in self.__dict__:
                            self.__dict__[f"{kind}_pump"] = self.__dict__[f"{kind}_{key}"]

    def _build(self):

        self._append(
            PhaseshifterOrig,
            pvname="SLAAR02-TSPL-EPL",
            name="phaseshifter_orig",
            is_setting=True,
        )

        self._append(
            Phaseshifter_MK2,
            pvname="SLAAR-CSOC-DLL3-PYIOC",
            name="phaseshifter_mk2",
            is_setting=True,
        )

        ############# Keysight arrival times ##########
        self._append(
            DetectorBsStream,
            "SARES22-GES1:PR1_CALC1",
            cachannel="SARES22-GES1:PR1_CALC1",
            name="arrival_time_keysight_ns",
            is_setting=False,
            is_display=True,
        )
        self._append(
            AdjustablePv,
            "SARES22-GES1:PR1_CALC1.INPD",
            name="arrival_time_keysight_offset",
            is_setting=True,
        )

        ############# Laser filter wheels #############
        self._append(FilterWheel, name="filter_wheel_B", pvname="SARES20-FLTW:IFW_B")
        self._append(FilterWheel, name="filter_wheel_A", pvname="SARES20-FLTW:IFW_A")

        # Table 1, Benrina hutch
        self._append(
            MotorRecord,
            "SLAAR21-LMOT-M523:MOTOR_1",
            name="delaystage_glob",
            is_setting=True,
        )

        self._append(
            CorrectionSumCalculation,
            name="delaystage_glob_splitter",
            valnames={
                "A": "glob",
                "B": "feedback_adjust",
                "C": "monochromator_extension",
            },
            is_setting=False,
            is_display="False",
        )

        self._append(
            DelayTime,
            self.delaystage_glob,
            name="delay_glob_raw",
            reset_current_value_to=True,
            is_setting=False,
            is_display=False,
        )
        self._append(
            DelayTime,
            self.delaystage_glob_splitter.glob,
            name="delay_glob",
            reset_current_value_to=False,
            is_setting=False,
        )
        self._append(
            DelayTime,
            self.delaystage_glob_splitter.feedback_adjust,
            name="delay_feedback_adjust",
            reset_current_value_to=False,
            is_setting=False,
        )
        self._append(
            DelayTime,
            self.delaystage_glob_splitter.monochromator_extension,
            name="delay_monochromator_extension",
            reset_current_value_to=False,
            is_setting=False,
        )

        # Table 2, Bernina hutch
        self._append(
            MotorRecord,
            self.pvname + "-M532:MOT",
            name="compressor_35fs",
            is_setting=True,
        )
        self._append(
            MotorRecord,
            self.pvname + "-M547:MOT",
            name="compressor_100fs",
            is_setting=True,
        )

        self._append(
            MotorRecord, self.pvname + "-M534:MOT", name="wp_att", is_setting=True
        )
        self._append(
            MotorRecord,
            self.pvname + "-M548:MOT",
            name="switch_35to100fs",
            is_setting=True,
        )

        ####### Implementation segmented ND filter wheel in rotation stage #########
        self._append(
            MotorRecord, "SARES20-MF1:MOT_16", name="nd_filt_stg", is_setting=True
        )

        filters = np.array(
            [
                [1, 0],
                [0.872863247863248, 45],
                [0.692521367521367, 90],
                [0.549038461538462, 135],
                [0.432051282051282, 180],
                [0.333653846153846, 225],
                [0.251188643, 270],
                [0.111538461538462, 315],
            ]
        )

        def set_transmission(t):
            idx = np.argmin(abs(filters.T[0] - t))
            stg = filters[idx][1]
            t = filters[idx][0]
            print(f"Setting ND filter transmission to {t:.3} at position {stg}")
            return stg

        def get_transmission(stg):
            idx = np.argmin(abs(filters.T[1] - stg))
            t = filters[idx][0]
            return t

        self._append(
            AdjustableVirtual,
            [self.nd_filt_stg],
            get_transmission,
            set_transmission,
            name="nd_filt",
        )

        ######## END Implementation segmented ND filter wheel in rotation stage #########

        self._append(
            AdjustableFS,
            "/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/wp_att_calibration.json",
            name="wp_att_calibration",
            is_display=False,
            is_setting=True,
        )
        tmptime = time.time()
        while (time.time() - tmptime) < 10:
            try:
                self._append(
                    Spectrometer,
                    "SLAAR02-LSPC-OSC",
                    name="oscillator_spectrum",
                    is_setting=False,
                    is_display=True,
                    optional=False,
                )

                break
            except Exception:
                print("oscillator spectrometer not configured!")
                time.sleep(0.5)

        def uJ2wp(uJ):
            direction = 1
            if np.mean(np.diff(np.asarray(self.wp_att_calibration()).T[1])) < 0:
                direction = -1
            return np.interp(
                uJ, *np.asarray(self.wp_att_calibration())[::direction].T[::-1]
            )

        def wp2uJ(wp):
            try:
                return np.interp(wp, *np.asarray(self.wp_att_calibration()).T)
            except:
                return np.nan

        self._append(
            LaserRateControl,
            name="rate",
            is_setting=True,
            is_display=True,
        )
        self._append(
            XltEpics,
            pvname="SLAAR02-LTIM-PDLY2",  # for new phase shifter
            # pvname="SLAAR02-LTIM-PDLY",  # old phase shifter
            name="xlt",
            is_setting=True,
            is_display=True,
        )

        self._append_delaystages()  # config_bernina.las.delaystage_names

        self._append(
            SmaractRecord,
            "SLAAR21-LMTS-SMAR1:MOT_3",
            name="delaystage_thz_lno",
            is_setting=True,
        )

        self._append(
            DelayTime,
            self.delaystage_thz_lno,
            name="delay_thz_lno",
            is_setting=True,
        )
        self._append(
            SmaractRecord,
            "SLAAR21-LMTS-SMAR1:MOT_0",
            name="delaystage_nopa",
            is_setting=True,
        )

        self._append(
            DelayTime,
            self.delaystage_nopa,
            name="delay_nopa",
            is_setting=True,
        )
        self._append(
            SmaractRecord,
            "SLAAR21-LMTS-SMAR1:MOT_1",
            name="delaystage_twin",
            is_setting=True,
        )

        self._append(
            DelayTime,
            self.delaystage_twin,
            name="delay_twin",
            is_setting=True,
        )
        if self._pump_stage is not None:  # built on the pump stage, wherever it is listed
            self._append(
                DelayTime,
                self._pump_stage,
                name="delay_compensation",
                is_setting=True,
            )
        self._append(
            MotorRecord,
            "SLAAR21-LMOT-M555:MOT",
            name="delaystage_m2",
            is_setting=True,
        )
        self._append(
            MotorRecord,
            "SLAAR21-LMOT-M533:MOT",
            name="hwp_compressor",
            is_setting=True,
        )
        if self._pump_stage is not None:  # built on the pump stage, wherever it is listed
            self._append(
                DelayTime,
                self._pump_stage,
                name="delay_m2",
                is_setting=True,
            )
        self._append(
            MotorRecord,
            "SLAAR21-LMOT-M521:MOTOR_1",
            name="delaystage_eos",
            is_setting=True,
        )
        self._append(
            DelayTime,
            self.delaystage_eos,
            name="delay_eos",
            is_setting=True,
        )
        self._append(Prime, "SLAAR21-LTOP-TOPHE", name="prime")
        self._append(White, "SLAAR21-LTOP-TOPNOPA", name="white")
        self._append(TwinsSeed, "SLAAR21-LTOP-TOPTWS", name="twins_seed")
        self._append(TwinsPump, "SLAAR21-LTOP-TOPTWP", name="twins_pump")
        from eco.loptics.energy_monitors import LabMaxEnergyMonitor

        self._append(
            LabMaxEnergyMonitor,
            "SLAAR21-LENG-LM1",
            fast_channel="SLAAR21-L-BECKBS:PR1_CH0",
            name="energy_meter",
            is_setting=False,
            is_display=True,
        )  # "ESB Energy Meter 1" (caqtdm SLAAR-L-LABMAX1.ui)
        tmptime = time.time()
        while (time.time() - tmptime) < 10:
            try:
                self._append(
                    Spectrometer,
                    "SLAAR21-LSPC-PSENOUT",
                    name="spectrum_out",
                    is_setting=False,
                    is_display=True,
                    optional=False,
                )

                break
            except Exception:
                print("spectrum_out spectrometer not configured!")
                time.sleep(0.5)
        tmptime = time.time()
        while (time.time() - tmptime) < 10:
            try:
                self._append(
                    Spectrometer,
                    "SLAAR21-LSPC-PSENINP",
                    name="spectrum_in",
                    is_setting=False,
                    is_display=True,
                    optional=False,
                )

                break
            except Exception:
                print("spectrum_in spectrometer not configured!")
                time.sleep(0.5)

    def fluence(self, a, b, energy, alpha=5):
        """This function calculates the fluence on the sample, taking spot size elongation into account.

        Args:
            a (float)      : Spot diameter in the horizontal direction in units of m
            b (dloat)      : Spot diameter in the vertical direction in units of m
            energy (float) : Pulse energy in units of J
            alpha (float)  : Incidence angle of the laser with respect to the sample surface plane.

        Returns:
            fluence in mJ/cm2
        """
        return energy / (a / 2 * b / 2 * np.pi) * 1e3 / 1e4 * np.sin(np.deg2rad(alpha))


from eco.epics_utils.adjustable import AdjustablePvString


class CorrectionSumCalculation(Assembly):
    def __init__(
        self,
        valnames={"A": "val_A", "B": "val_B", "C": "val_C"},
        pvbase="SLAAR21-TIM1:CALC1",
        name=None,
    ):
        super().__init__(name=name)
        self.pvbase = pvbase
        self._append(
            AdjustablePvString, pvbase + ".OUT", name="pvname_out", is_display=False
        )
        self._append(DetectorPvData, pvbase + ".OVAL", name="value_out")
        self._append(
            DetectorPvString, pvbase + ".OCAL", name="calculation", is_display=False
        )
        self._append(AdjustablePv, self.pvbase + "_INPA", name=valnames["A"])
        self._append(AdjustablePv, self.pvbase + "_INPB", name=valnames["B"])
        self._append(AdjustablePv, self.pvbase + "_INPC", name=valnames["C"])


class DelayTime(AdjustableVirtual):
    def __init__(
        self,
        stage,
        direction=1,
        passes=2,
        group_velo=299792458,
        offset_detector=None,
        reset_current_value_to=True,
        name=None,
    ):
        self._direction = direction
        self._group_velo = group_velo  # m/s
        self._passes = passes

        # self.Id = stage.Id + "_delay"
        self._stage = stage

        if offset_detector is not None:
            self._offset_detector = offset_detector
            AdjustableVirtual.__init__(
                self,
                [stage],
                lambda posmm: self._mm_to_s(posmm)
                + self._offset_detector.get_current_value(),
                lambda vals: self._s_to_mm(
                    vals - self._offset_detector.get_current_value()
                ),
                reset_current_value_to=reset_current_value_to,
                name=name,
                unit="s",
            )
        else:
            AdjustableVirtual.__init__(
                self,
                [stage],
                self._mm_to_s,
                self._s_to_mm,
                reset_current_value_to=reset_current_value_to,
                name=name,
                unit="s",
            )

    def _mm_to_s(self, mm):
        return mm * 1e-3 * self._passes / self._group_velo * self._direction

    def _s_to_mm(self, s):
        return s * self._group_velo * 1e3 / self._passes * self._direction

    def __repr__(self):
        s = ""
        s += f"{colorama.Style.DIM}"
        s += datetime.datetime.now().strftime("%Y/%m/%d %H:%M:%S") + ": "
        s += f"{colorama.Style.RESET_ALL}"
        s += f"{colorama.Style.BRIGHT}{self._get_name()}{colorama.Style.RESET_ALL} at "
        s += f"{self.get_current_value():g} s"
        s += f" ({(self.get_current_value()*ureg.second).to_compact():P~6.3f})"
        s += f"{colorama.Style.RESET_ALL}"
        return s

    def get_limits(self):
        return [self._mm_to_s(tl) for tl in self._stage.get_limits()]

    def set_limits(self, low_limit, high_limit):
        lims_stage = [self._s_to_mm(tl) for tl in [low_limit, high_limit]]
        lims_stage.sort()
        self._stage.set_limits(*lims_stage)

        return [self._mm_to_s(tl) for tl in self._stage.get_limits()]


class DelayCompensation(AdjustableVirtual):
    """Simple virtual adjustable for compensating delay adjustables. It assumes the first adjustable is the master for
    getting the current value."""

    def __init__(self, adjustables, directions, set_current_value=True, name=None):
        self._directions = directions
        self.Id = name
        AdjustableVirtual.__init__(
            self,
            adjustables,
            self._from_values,
            self._calc_values,
            set_current_value=set_current_value,
            name=name,
        )

    def _calc_values(self, value):
        return tuple(tdir * value for tdir in self._directions)

    def _from_values(self, *args):
        positions = [ta * tdir for ta, tdir in zip(args, self._directions)]
        return positions[0]

        tuple(tdir * value for tdir in self._directions)

    def __repr__(self):
        s = ""
        s += f"{colorama.Style.DIM}"
        s += datetime.datetime.now().strftime("%Y/%m/%d %H:%M:%S") + ": "
        s += f"{colorama.Style.RESET_ALL}"
        s += f"{colorama.Style.BRIGHT}{self._get_name()}{colorama.Style.RESET_ALL} at "
        s += f"{(self.get_current_value()*ureg.second).to_compact():P~6.3f}"
        s += f"{colorama.Style.RESET_ALL}"
        return s


class PositionMonitors(Assembly):
    def __init__(self, name=None):
        super().__init__(name=name)
        self._append(
            CameraPositionMonitor,
            "SLAAR02-LPMO02-C322",
            name="lhx_angle",
            is_display="recursive",
            is_status=True,
        )
        self._append(
            CameraPositionMonitor,
            "SLAAR02-LPMO01-C321",
            name="lhx_position",
            is_display="recursive",
            is_status=True,
        )
        self._append(
            CameraPositionMonitor,
            "SLAAR21-LCAM-CS844",
            name="table1_angle",
            is_display="recursive",
            is_status=True,
        )
        # self._append(
        #     CameraPositionMonitor,
        #     "SLAAR21-LCAM-CS843",
        #     name="table1_position",
        #     is_display="recursive",
        #     is_status=True,
        # )
        self._append(
            CameraPositionMonitor,
            "SLAAR21-LCAM-CT1C1",
            # name="table2_position",
            name="table2_angle_fb",
            is_display="recursive",
            is_status=True,
        )
        self._append(
            CameraPositionMonitor,
            "SLAAR21-LCAM-CT1C2",
            # name="table2_position",
            name="table2_position_fb",
            is_display="recursive",
            is_status=True,
        )
        self._append(
            CameraPositionMonitor,
            "SLAAR21-LCAM-CS842",
            name="table2_angle",
            is_display="recursive",
            is_status=True,
        )
        # self._append(
        #     CameraPositionMonitor,
        #     "SLAAR21-LCAM-CS841",
        #     # name="table2_position",
        #     name="timing_drift",
        #     is_display="recursive",
        #     is_status=True,
        # )
        self._append(
            CameraPositionMonitor,
            "SLAAR21-LCAM-C561",
            name="nopa_pointing",
            is_display="recursive",
            is_status=True,
        )
        # self._append(CameraPositionMonitor, 'SLAAR21-LCAM-C541', name='cam541')
        # self._append(CameraPositionMonitor, 'SLAAR21-LCAM-C542', name='cam542')
