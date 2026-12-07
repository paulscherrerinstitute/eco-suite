"""Laser pulse-energy meters.

:class:`LabMaxEnergyMonitor` models a Coherent LabMax on the laser group's
IOC, i.e. what the caqtdm panels show::

    caqtdm -macro IOC=SLAAR21-LENG-LM1 SLAAR-L-LABMAX1.ui         # main
    caqtdm -macro IOC=SLAAR21-LENG-LM1 SLAAR-L-LABMAX1_EXPERT.ui  # expert

The LabMax itself is slow (a serial device, read every 0.5 s). Its analog
output is digitized shot by shot by a Beckhoff ADC, the "fast channel"
(``SLAAR21-L-BECKBS:PR1_CH0``). That one shows

    value = (mean of the waveform in the signal window - CALIB_OFFS) * CALIB

(checked against ``WFM0`` on 2026-12-07). The IOC keeps one offset and scale
per LabMax energy range (``R<n>_OFFSET``/``R<n>_SCALE``, expert panel) and
copies them to ``CALIB_OFFS``/``CALIB`` (record ``R<n>_UPDATE``) when the
range changes. :meth:`LabMaxEnergyMonitor.calibrate_fast_channel` measures
them against the LabMax for the current range.
"""

import time

import numpy as np

from eco import Assembly
from eco.epics_utils.adjustable import AdjustablePv, AdjustablePvEnum, AdjustablePvString
from eco.elements.detector import call_convenience
from eco.epics_utils.detector import DetectorPvData, DetectorPvDataStream, DetectorPvString

N_RANGES = 5


def _ask(prompt):
    from eco.utilities.user_input import ask

    return ask(prompt)


def _sample(pvnames, seconds):
    """Monitor updates of each PV for ``seconds``: one array per PV.

    Opens its own monitored channels: eco's shared ones may have their
    monitor dropped for fast channels (eco.epics_utils.ca_tuning demotes
    anything above 10 Hz, e.g. the 100 Hz Beckhoff value), and then no
    callback would ever arrive."""
    from epics import PV

    data = [[] for _ in pvnames]
    pvs = []
    for pvname, store in zip(pvnames, data):
        pv = PV(pvname, auto_monitor=True)
        pv.add_callback(lambda value=None, _s=store, **kw: _s.append(value))
        pvs.append(pv)
    try:
        for pv in pvs:
            pv.wait_for_connection(2)
        time.sleep(seconds)
    finally:
        for pv in pvs:
            pv.clear_callbacks()
            pv.disconnect()
    return [np.asarray([v for v in d if v is not None], float) for d in data]


@call_convenience
class LabMaxFastChannel(Assembly):
    """The Beckhoff ADC channel digitizing the LabMax's analog output, shot
    by shot, with its active calibration and the stored one per range."""

    def __init__(self, pvbase, labmax_pvbase, name=None):
        super().__init__(name=name)
        self.pvbase = pvbase
        b = pvbase
        # shot resolved: bs shots in scans, the PV for status/display
        from eco.detector.detectors_psi import DetectorBsStreamScan

        self._append(DetectorBsStreamScan, f"{b}_VAL_GET", name="value")
        self.value._append(
            AdjustablePvString, f"{b}_VAL_GET.EGU", name="unit", is_setting=False, is_display=False
        )
        self._append(
            AdjustablePvEnum, f"{b}_WHICH_CHAN", name="shown_value", is_setting=False
        )  # which boxcar output 'value' shows: Signal (AVE), Sig-Back (AVE), ...
        # active calibration (written by the IOC on range changes)
        self._append(AdjustablePv, f"{b}_CALIB", name="scale", is_setting=False)
        self._append(AdjustablePv, f"{b}_CALIB_OFFS", name="offset", is_setting=False)
        # stored calibration per LabMax range; not settings on purpose, a
        # recalled old memory would overwrite a fresh calibration
        for n in range(1, N_RANGES + 1):
            self._append(
                AdjustablePv,
                f"{labmax_pvbase}:R{n}_OFFSET",
                name=f"range{n}_offset",
                is_setting=False,
                is_display=False,
            )
            self._append(
                AdjustablePv,
                f"{labmax_pvbase}:R{n}_SCALE",
                name=f"range{n}_scale",
                is_setting=False,
                is_display=False,
            )

    def get_current_value(self):
        return self.value.get_current_value()


@call_convenience
class LabMaxEnergyMonitor(Assembly):
    """Coherent LabMax energy meter (``pvname`` = the panels' ``IOC`` macro)
    with its fast (shot-by-shot) channel ``fast_channel``.

    Reads like a detector: :meth:`get_current_value` is the last LabMax
    reading (``pulse_energy``). The trigger level/delay setpoints of the IOC
    are kept apart from what the meter reports (the two differ on
    SLAAR21-LENG-LM1, the meter does not seem to take them).
    """

    def __init__(self, pvname, fast_channel="SLAAR21-L-BECKBS:PR1_CH0", name=None):
        super().__init__(name=name)
        self.pvname = pvname
        p = pvname

        # --- readings ------------------------------------------------------
        self._append(DetectorPvDataStream, f"{p}:READ_SC", has_fields=True, name="pulse_energy")
        self._append(DetectorPvDataStream, f"{p}:ENERGY_AVE100", name="pulse_energy_avg100")
        self._append(
            AdjustablePvEnum, f"{p}:READ.SCAN", name="read_mode", is_setting=False
        )  # Passive = stopped, ".5 second" = reading (panel GO/STOP)
        self._append(DetectorPvData, f"{p}:GET_RANGE_SC", has_unit=True, name="energy_range")
        if fast_channel:
            self._append(
                LabMaxFastChannel,
                fast_channel,
                p,
                name="fast_channel",
                is_setting=False,
                is_display="recursive",
            )

        # --- configuration (expert panel) ----------------------------------
        self._append(
            AdjustablePv,
            f"{p}:CHOOSE_RANGE",
            name="range_index",
            is_setting=False,
            is_display=False,
        )  # 0..4 = the expert panel's range SET buttons
        self._append(
            AdjustablePvEnum, f"{p}:SET_AUTORANGE", name="autorange", is_setting=True
        )
        self._append(DetectorPvData, f"{p}:GET_WL", name="wavelength", is_status=True)
        self._append(
            AdjustablePvEnum,
            f"{p}:WL_CORR_MODE",
            name="wavelength_correction",
            is_setting=True,
            is_display=False,
        )
        self._append(
            AdjustablePvEnum, f"{p}:TRIG_SOURCE", name="trigger_source", is_setting=True
        )
        self._append(DetectorPvData, f"{p}:GET_TRIG_LEVEL", name="trigger_level")  # %
        self._append(
            AdjustablePv,
            f"{p}:SET_TRIG_LEVEL",
            name="trigger_level_set",
            is_setting=False,
            is_display=False,
        )
        self._append(DetectorPvData, f"{p}:GET_TRIG_DELAY", name="trigger_delay")  # us
        self._append(
            AdjustablePv,
            f"{p}:SET_TRIG_DELAY",
            name="trigger_delay_set",
            is_setting=False,
            is_display=False,
        )
        self._append(
            AdjustablePv,
            f"{p}:SET_FSD",
            f"{p}:GET_VRANGE",
            accuracy=0.5,
            unit="V",
            name="output_voltage_range",
            is_setting=True,
            is_display=False,
        )  # analog output full scale 1 / 2 / 4 V

        # --- instrument info -----------------------------------------------
        for field, nam in [
            ("GET_SN", "serial_number"),
            ("PROBE_TYPE", "probe_type"),
            ("GET_ID", "instrument_id"),
            ("READ_SC.DESC", "description"),
        ]:
            self._append(
                DetectorPvString, f"{p}:{field}", name=nam, is_status=False, is_display=False
            )

    def get_current_value(self):
        return self.pulse_energy.get_current_value()

    # --- ranges --------------------------------------------------------------
    def range_values(self):
        """{range number: full scale in mJ} (RANGE<n>_SC)."""
        from epics import caget

        return {n: caget(f"{self.pvname}:RANGE{n}_SC") for n in range(1, N_RANGES + 1)}

    def current_range(self):
        """Number (1..5) of the range the LabMax is in, from GET_RANGE (J)
        compared with RANGE<n>_SC (mJ); None if none matches.

        (The IOC's own R<n>_IN_POS records compare GET_RANGE_SC, which is in
        uJ, with the mJ values, so on 2026-12-07 none of them matched and the
        IOC no longer copied a range's calibration to the fast channel.)"""
        from epics import caget

        full_scale_mj = caget(f"{self.pvname}:GET_RANGE") * 1e3
        for n, value in self.range_values().items():
            if value and abs(full_scale_mj - value) <= 0.01 * value:
                return n
        return None

    def apply_fast_channel_calibration(self, range_number=None):
        """Copy range ``range_number``'s stored offset/scale (default: the
        current range) to the fast channel (processes R<n>_UPDATE)."""
        from epics import caput

        n = range_number or self.current_range()
        if n is None:
            raise ValueError("current LabMax range not found, give range_number")
        caput(f"{self.pvname}:R{n}_UPDATE.PROC", 1, wait=True)
        return n

    # --- calibration ---------------------------------------------------------
    def calibrate_fast_channel(self, seconds=20, dark=True, range_number=None, confirm=True):
        """Calibrate the fast channel against the LabMax, for the current
        range (or ``range_number``), and store the result in that range's
        R<n>_OFFSET/R<n>_SCALE.

        1. ``dark=True``: asks to block the beam and averages the fast
           channel for ``seconds``: the new offset (fast value 0 without beam).
           ``dark=False`` keeps the stored offset.
        2. Asks to let the beam in and averages the fast channel and the
           LabMax readings for ``seconds``: new scale = LabMax energy /
           (raw signal - offset), so both read the same energy.
        3. Shows old and new values and asks before writing them (unless
           ``confirm=False``); then copies them to the fast channel.

        Both meters have to see the same beam, steady over ``seconds``.
        Assumes the fast channel shows a signal average ("Signal (AVE)").
        Returns a dict with the numbers."""
        fc = self.fast_channel
        n = range_number or self.current_range()
        if n is None:
            raise ValueError("current LabMax range not found, give range_number")
        old_offset = getattr(fc, f"range{n}_offset").get_current_value()
        old_scale = getattr(fc, f"range{n}_scale").get_current_value()
        shown = fc.shown_value.get_current_value()
        if "Signal (AVE)" not in str(getattr(shown, "name", shown)):
            print(f"Note: the fast channel shows {getattr(shown, 'name', shown)}, not Signal (AVE).")

        def raw_signal(seconds):
            # value = (raw - CALIB_OFFS) * CALIB with the calibration active now
            scale = fc.scale.get_current_value()
            offset = fc.offset.get_current_value()
            fast, labmax = _sample([fc.value.pvname, self.pulse_energy.pvname], seconds)
            if len(fast) == 0:
                raise RuntimeError(f"no fast channel updates in {seconds} s")
            return fast / scale + offset, labmax

        print(f"Calibrating {fc.pvbase} for LabMax range {n} ({self.range_values()[n]} mJ).")
        if dark:
            _ask("Block the beam, then press Enter ")
            raw_dark, _ = raw_signal(seconds)
            new_offset = float(raw_dark.mean())
            print(f"  dark: {len(raw_dark)} shots, offset {new_offset:.2f} (sd {raw_dark.std():.2f})")
        else:
            new_offset = old_offset
        _ask("Let the beam in, then press Enter ")
        raw_beam, labmax = raw_signal(seconds)
        if len(labmax) == 0:
            labmax = np.asarray([self.pulse_energy.get_current_value()], float)
        energy = float(labmax.mean())
        signal = float(raw_beam.mean()) - new_offset
        noise = float(raw_beam.std())
        if signal <= 3 * noise:
            raise RuntimeError(
                f"no clear signal on the fast channel: {signal:.3g} above the offset, "
                f"shot-to-shot sd {noise:.3g}; is the beam in?"
            )
        if energy <= 0:
            raise RuntimeError(f"the LabMax reads {energy:.4g}; is the beam on it?")
        new_scale = energy / signal
        unit = self.pulse_energy.unit.get_current_value()
        print(
            f"  beam: {len(raw_beam)} shots, LabMax {energy:.4g} {unit} "
            f"(sd {labmax.std():.3g}, {len(labmax)} readings), raw signal {signal:.4g}"
        )
        print(f"  range {n}: offset {old_offset:.6g} -> {new_offset:.6g}, scale {old_scale:.6g} -> {new_scale:.6g}")
        result = dict(
            range=n, offset=new_offset, scale=new_scale, old_offset=old_offset,
            old_scale=old_scale, energy=energy, raw_signal=signal,
        )
        if confirm and not _ask(
            f"Write to R{n}_OFFSET/R{n}_SCALE and the fast channel? (y/n) "
        ).strip().lower().startswith("y"):
            print("  not written")
            result["written"] = False
            return result
        getattr(fc, f"range{n}_offset").set_target_value(new_offset).wait()
        getattr(fc, f"range{n}_scale").set_target_value(new_scale).wait()
        self.apply_fast_channel_calibration(n)
        print(f"  written; fast channel now offset {fc.offset.get_current_value():.6g}, scale {fc.scale.get_current_value():.6g}")
        result["written"] = True
        return result
