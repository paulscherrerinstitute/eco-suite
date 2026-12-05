import copy
from datetime import datetime
import functools
from itertools import product
from numbers import Number
import os
import sys
import json
import numpy as np
from time import sleep, time
import threading
import traceback
import weakref
from pathlib import Path
import colorama

from eco.elements.protocols import Adjustable, is_adjustable, resolve_lazy
from eco.epics_utils import ca_tuning
from eco.utilities.datafiles import open_group_writable
from eco.utilities import mainthread, task_queue, user_input
from eco.utilities.utilities import (
    NumpyEncoder,
    PropagatingThread,
    foo_get_kwargs,
    get_eco_name,
    linlog_intervals,
)
from ..elements.adjustable import AdjustableMemory, DummyAdjustable
from IPython import get_ipython
from .daq_client import Daq
from .counter_protocol import Counter
from .utilities import as_numeric_array
from .scan_timing import ScanTiming
from eco.elements.assembly import Assembly
from rich.progress import Progress
import inputimeout

# TODO circular import issue
from eco.elements.detector import DetectorGet, DetectorMemory

inval_chars = [" ", "/"]
ScanNameError = Exception(
    f"invalid character in acquisition name, please use a name without {inval_chars}"
)


def _inputimeout_nonblocking(prompt, timeout):
    """The end-of-scan timed question, via eco.utilities.user_input.
    input_timeout: asked on the main thread with Qt kept alive (a dialog in
    the desktop); from a queue's worker thread the default is taken at once.
    Raises ``inputimeout.TimeoutOccurred`` (an InputTimeout) on timeout and
    KeyboardInterrupt (a QuestionCancelled) on Ctrl-C, as before."""
    return user_input.input_timeout(prompt, timeout)


def _input_nonblocking(prompt):
    """A plain question, via eco.utilities.user_input.ask: on the main
    thread, also when the scan runs on a queue's worker thread."""
    return user_input.ask(prompt)


class RunList(Assembly):
    def __init__(self, scan_info_dir, name=None):
        super().__init__(name=name)
        self.scan_info_dir = scan_info_dir

    def get_run_list(self): ...


class StepScan(Assembly):
    def __init__(
        self,
        adjustables,
        values,
        counters: "list[Counter]",
        description="",
        Npulses=100,
        basepath="",
        settling_time=0,
        repetitions=1,
        callbacks_start_scan=[],
        callbacks_start_step=[],
        callbacks_step_counting=[],
        callbacks_end_step=[],
        callbacks_end_scan=[],
        return_at_end="timeout",
        timeout_adjustables=60,
        gridspecs=None,
        # elog=None,
        name="current_scan",
        **kwargs_callbacks,
    ):
        # if np.any([char in fina for char in inval_chars]):
        #     raise ScanNameError

        super().__init__(name=name)
        self._append(
            DetectorMemory,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            name="start_time",
        )
        self._description = description
        self._append(DetectorGet, lambda: self._description, name="description")
        self.adjustables = adjustables
        self._append(
            DetectorGet,
            lambda: self._get_names(self.adjustables),
            name="adjustables_names",
        )
        # try:
        #     iter(counters)

        #     self.counters = counters
        # except TypeError:
        #     self.counters = [counters]
        from .counters import as_counters  # detectors become their counters

        # counter_options: per counter given (by position), keywords for its
        # own acquisition; a counter with its own options does not follow
        self.counters, self.counter_options = as_counters(
            counters, kwargs_callbacks.pop("counter_options", None) or []
        )
        self.step_window = {}  # see set_step_window
        # how often a failed step is retried by resuming automatically
        # (None: 1 in a queue, else 0 -- see effective_resume_tries)
        self.resume_tries = kwargs_callbacks.pop("resume_tries", None)
        self._auto_resumes = 0
        # how far an adjustable may end from its target when its move
        # raises (a stage stopping a fraction of a micron outside its
        # deadband): None, a list (one per adjustable, None = none) or
        # callable(index) -> tolerance; see _wait_moves
        self.move_tolerance = kwargs_callbacks.pop("move_tolerance", None)

        self._append(
            DetectorGet, lambda: self._get_names(self.counters), name="counters_names"
        )
        self._append(
            DetectorGet,
            lambda: self._get_counter_description(),
            name="counter_description",
        )

        # Steps a scan expects in total, best current knowledge: steps done +
        # steps queued, plus `extra_expected_steps` that whoever adds steps
        # while the scan runs (an adaptive scan) expects to add. Fixed scans
        # leave it at 0, so this stays len(values).
        self.extra_expected_steps = 0
        self.timing = ScanTiming()
        self._append(DetectorGet, self.expected_number_of_steps, name="number_of_steps")
        task = task_queue.current_task()
        if task is not None:  # run from a queue: the prompt's last input is unrelated
            scan_command = task.source
        else:
            try:
                scan_command = get_ipython().user_ns["In"][-1]
            except:
                scan_command = "unknown"
        self._append(DetectorMemory, scan_command, name="scan_command")

        # TODO: make Npulses and pulses_per_step general counter arguments that are eihter interpreted by the counter or that are replaced by counter depedent kwargs.
        Npulses = copy.deepcopy(Npulses)
        values = copy.deepcopy(values)
        if not isinstance(Npulses, Number):
            if not len(Npulses) == len(values):
                raise ValueError("steps for Number of pulses and values must match!")
            self.pulses_per_step = Npulses
        else:
            self.pulses_per_step = [Npulses] * len(values)

        values = list(values)
        self.pulses_per_step = list(self.pulses_per_step)
        if repetitions > 1:
            values = values * repetitions
            self.pulses_per_step = self.pulses_per_step * repetitions
            if gridspecs is not None:
                # index_plan has one entry per step of a *single* pass over
                # the grid (built once, in meshscan(), before repetitions
                # was applied here) -- without repeating it too,
                # do_next_step()'s gridspecs["index_plan"][self.next_step]
                # indexes past the end (IndexError) the moment the scan
                # enters its second repetition.
                gridspecs = dict(gridspecs, index_plan=gridspecs["index_plan"] * repetitions)
            print(
                f"Repeating scan {repetitions} times. Total steps: {len(values)}, {len(values)/repetitions} per repetition."
            )

        self._values_todo = values
        self._append(
            DetectorGet, lambda: self._values_todo, name="values_todo", is_display=False
        )
        self._values_done = []
        self._append(
            DetectorGet, lambda: self._values_done, name="values_done", is_display=False
        )
        self._append(DetectorMemory, gridspecs, name="grid_specs", is_display=False)

        self.pulses_done = []

        self.readbacks = []

        self._settling_time = settling_time
        self._append(
            DetectorGet,
            lambda: self._settling_time,
            name="settling_time",
            is_display=False,
        )
        self.next_step = 0

        self.scan_info = {
            "scan_parameters": {
                "name": self.adjustables_names.get_current_value(),
                "grid_specs": self.grid_specs.get_current_value(),
                # "Id": [ta.Id if hasattr(ta, "Id") else "noId" for ta in adjustables],
            },
            "scan_description": self._description,
            "scan_values_all": values,
            "scan_values": [],
            "scan_readbacks": [],
            "scan_files": [],
            "scan_step_info": [],
        }

        # where each step measures: every scan's mesh (a grid is a special,
        # structured one), see eco.acquisition.mesh
        from .mesh import mesh_for_scan

        self.mesh = mesh_for_scan(self.adjustables, self.grid_specs.get_current_value())
        self.scan_info["scan_parameters"]["mesh_specs"] = self.mesh.specs

        self._append(DetectorGet, lambda: self.scan_info, name="info", is_display=False)

        initial_values = []
        for adj in self.adjustables:
            tv = adj.get_current_value()
            initial_values.append(adj.get_current_value())
            print("Initial value of %s : %g" % (adj.name, tv))

        self._append(
            DetectorMemory, initial_values, name="initial_values", is_display=False
        )

        self.return_at_end = return_at_end
        self.timeout_adjustables = timeout_adjustables
        # self._elog = elog
        self.remaining_tasks = []
        # scratch space for counters to attach their own scan-scoped state
        # (e.g. Daq's run number/monitors/namespace status) without poking
        # ad hoc attributes directly onto this scan instance -- namespaced by
        # counter name so multiple counters (or concurrently running scans
        # sharing one counter) can't collide. See counter_scratch().
        self.counter_state = {}
        self.callbacks_start_scan = callbacks_start_scan
        self.callbacks_start_step = callbacks_start_step
        self.callbacks_step_counting = callbacks_step_counting
        self.callbacks_end_step = callbacks_end_step
        self.callbacks_end_scan = callbacks_end_scan
        # deliberately NOT threaded through Scans.xxx() as a session-level
        # default like the five lists above -- that's exactly the "three
        # unranked callback sources" pattern that's already hard to reason
        # about (see counter_description's docstring). A counter that wants
        # in (e.g. to keep an elog message in sync, via set_description())
        # just defines `self.callbacks_description_changed = [...]` on
        # itself, the same opt-in `hasattr` mechanism as the others.
        self.callbacks_description_changed = []
        self.callbacks_kwargs = kwargs_callbacks

        self._have_run_callbacks_start_scan = False
        # set once the end-of-scan callbacks ran: a scan_all() after that
        # (resuming one that aborted) runs the counters' resume callbacks
        self._have_run_callbacks_end_scan = False

        # Pause/resume: a checkpoint boundary between steps, reusing the
        # _values_todo/_values_done split that already exists -- resuming
        # is just clearing the event; scan_all()'s loop picks up exactly
        # where it left off with no extra bookkeeping. See pause()/resume().
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._stop_requested = False

    def expected_number_of_steps(self):
        return self.next_step + len(self._values_todo) + self.extra_expected_steps

    def _get_names(self, elements):
        """Get the names of the elements."""
        names = []
        for el in elements:
            if hasattr(el, "alias"):
                names.append(el.alias.get_full_name())
            elif hasattr(el, "name"):
                names.append(el.name)
            else:
                names.append("unknown")
        return names

    def _get_counter_description(self):
        """Optional per-counter description(s), so anyone inspecting a
        running/finished scan can see what each attached counter actually
        does (`scan.counter_description()`), not just its bare name. A
        counter may expose `description` as a plain string or a
        callable/DetectorGet (matching how `description` is exposed on
        `StepScan`/`Scans` themselves); counters without one are silently
        skipped -- purely optional, nothing to opt into for existing
        counters."""
        parts = []
        for ctr in self.counters:
            desc = getattr(ctr, "description", None)
            if desc is None:
                continue
            if callable(desc):
                try:
                    desc = desc()
                except Exception:
                    continue
            if not desc:
                continue
            name = getattr(ctr, "name", None) or repr(ctr)
            parts.append(f"{name}: {desc}")
        return "; ".join(parts)

    def run_callbacks_start_scan(self):
        if self.callbacks_start_scan:
            for caller in self.callbacks_start_scan:
                caller(self, **self.callbacks_kwargs)
        for ctr in self.counters:
            if hasattr(ctr, "callbacks_start_scan") and ctr.callbacks_start_scan:
                for tcb in ctr.callbacks_start_scan:
                    tcb(self, **self.callbacks_kwargs)

    def run_callbacks_start_step(self):
        if self.callbacks_start_step:
            for caller in self.callbacks_start_step:
                caller(self, **self.callbacks_kwargs)
        for ctr in self.counters:
            if hasattr(ctr, "callbacks_start_step") and ctr.callbacks_start_step:
                for tcb in ctr.callbacks_start_step:
                    tcb(self, **self.callbacks_kwargs)

    def run_callbacks_step_counting(self):
        if self.callbacks_step_counting:
            for caller in self.callbacks_step_counting:
                caller(self, **self.callbacks_kwargs)
        for ctr in self.counters:
            if hasattr(ctr, "callbacks_step_counting") and ctr.callbacks_step_counting:
                for tcb in ctr.callbacks_step_counting:
                    tcb(self, **self.callbacks_kwargs)

    def has_callbacks_step_counting(self):
        if self.callbacks_step_counting:
            return True
        for ctr in self.counters:
            if hasattr(ctr, "callbacks_step_counting") and ctr.callbacks_step_counting:
                return True
        return False

    def run_callbacks_end_step(self):
        if self.callbacks_end_step:
            for caller in self.callbacks_end_step:
                caller(self, **self.callbacks_kwargs)
        for ctr in self.counters:
            if hasattr(ctr, "callbacks_end_step") and ctr.callbacks_end_step:
                for tcb in ctr.callbacks_end_step:
                    tcb(self, **self.callbacks_kwargs)

    def run_callbacks_end_scan(self):
        self._have_run_callbacks_end_scan = True
        if self.callbacks_end_scan:
            for caller in self.callbacks_end_scan:
                caller(self, **self.callbacks_kwargs)
        for ctr in self.counters:
            if hasattr(ctr, "callbacks_end_scan") and ctr.callbacks_end_scan:
                for tcb in ctr.callbacks_end_scan:
                    tcb(self, **self.callbacks_kwargs)

    def run_callbacks_resume_scan(self):
        """Undo what the end-of-scan callbacks stopped, before a scan that
        ended unfinished continues (``scan_all()`` again): a counter lists
        what to restart in its ``callbacks_resume_scan`` (CounterValue: its
        monitors and the live plot; BsStreamCounter: its binning and plot).
        The start-of-scan callbacks are not run again -- they would start
        the scan's data afresh. A failing one is reported, not raised."""
        for ctr in self.counters:
            for tcb in getattr(ctr, "callbacks_resume_scan", None) or []:
                try:
                    tcb(self, **self.callbacks_kwargs)
                except Exception as exc:
                    name = getattr(ctr, "name", None) or repr(ctr)
                    print(f"{name}: could not resume ({type(exc).__name__}: {exc})")
        self._have_run_callbacks_end_scan = False

    def effective_resume_tries(self):
        """`resume_tries` as set, else 1 while running in a queue (an
        unattended scan should get over a passing error) and 0 otherwise."""
        if self.resume_tries is not None:
            return int(self.resume_tries)
        return 1 if task_queue.in_queue() else 0

    def _rollback_failed_step(self):
        """Take a step that raised back out, so redoing it (a resume) does
        not leave a second entry: the step's scan info, and what counters
        recorded for it (their ``callbacks_step_failed``)."""
        info = self.scan_info.get("scan_step_info", [])
        if len(info) > self.next_step:
            try:
                self.remove_last_scan_info_entry()
            except Exception:
                pass
        for ctr in self.counters:
            for tcb in getattr(ctr, "callbacks_step_failed", None) or []:
                try:
                    tcb(self, **self.callbacks_kwargs)
                except Exception as exc:
                    name = getattr(ctr, "name", None) or repr(ctr)
                    print(f"{name}: could not drop the failed step ({type(exc).__name__}: {exc})")

    def _scan_name(self):
        command = self.resume_command()
        if command:
            return command[: -len(".scan_all()")]
        try:
            return self.alias.get_full_name()
        except Exception:
            return getattr(self, "name", "scan")

    def _record_scan_error(self, exc, tb, resumed):
        """A failed step, kept where it can be found later: in the scan's
        info (``scan_info["errors"]``, written to its file when it has one)
        and as an error in the session log (eco.logs, %ei) -- the scan
        catches the error, so no failed command would show it there."""
        try:
            total = self.expected_number_of_steps()
        except Exception:
            total = None
        entry = {
            "time": time(),
            "step": self.next_step,
            "type": type(exc).__name__,
            "message": str(exc),
            "traceback": tb,
            "resumed": resumed,
        }
        self.scan_info.setdefault("errors", []).append(entry)
        what = "resumed automatically" if resumed else "scan aborted"
        where = f"step {self.next_step + 1}" + (f" of {total}" if total else "")
        try:
            from eco.widgets.kernel_registry import log_caught_error

            log_caught_error(
                type(exc).__name__,
                f"{exc} [scan {self._scan_name()}, {where}, {what}]",
                traceback=tb,
                scan=self._scan_name(),
                step=self.next_step,
                resumed=resumed,
                resume_command=self.resume_command(),
            )
        except Exception:
            pass
        self._write_scan_info_quietly()

    def _record_outcome(self, done, interrupted=False):
        """How the scan ended, in ``scan_info["outcome"]``: "complete",
        "stopped" (request_stop), "interrupted" (Ctrl-C) or "aborted" (an
        error), with the steps done and the automatic resumes."""
        if done:
            state = "complete"
        elif interrupted:
            state = "interrupted"
        elif self._stop_requested:
            state = "stopped"
        else:
            state = "aborted"
        try:
            total = self.expected_number_of_steps()
        except Exception:
            total = None
        self.scan_info["outcome"] = {
            "state": state,
            "steps_done": self.next_step,
            "steps_expected": total,
            "automatic_resumes": self._auto_resumes,
            "time": time(),
        }
        self._write_scan_info_quietly()

    def _write_scan_info_quietly(self):
        if getattr(self, "scan_info_filename", None):
            try:
                self.writeScanInfo()
            except Exception as exc:
                print(f"could not write the scan info ({type(exc).__name__}: {exc})")

    def resume_command(self):
        """The command that resumes this scan, as typed at the session's
        prompt (e.g. ``scans.acquiring_scan.scan_all()``), or None if the
        scan cannot be reached by its name from there -- e.g. another scan
        has replaced it as ``acquiring_scan`` already. Checked against the
        session's namespace, never guessed."""
        namespace = getattr(get_ipython(), "user_ns", None)
        if namespace is None:
            return None
        for path in self._session_paths():
            first, *rest = path.split(".")
            if first not in namespace:
                continue
            obj = namespace[first]
            try:
                for part in rest:
                    obj = getattr(obj, part)
            except Exception:
                continue
            if resolve_lazy(obj) is self:
                return f"{path}.scan_all()"
        return None

    def _session_paths(self):
        """Names this scan may have in the session: by its alias, and for a
        detector's own scans through that detector (``mon_opt.intensity``
        -> ``mon_opt.intensity.scans.acquiring_scan``)."""
        paths = []
        try:
            paths.append(self.alias.get_full_name())
        except Exception:
            pass
        scans = getattr(self, "_started_by", lambda: None)()
        owner = getattr(scans, "_owner", lambda: None)()
        try:
            if owner is not None:
                paths.append(f"{owner.alias.get_full_name()}.scans.acquiring_scan")
        except Exception:
            pass
        return [p for p in paths if p]

    def _report_unfinished(self):
        """A visible note for a scan that ended before its last step, with
        the command that resumes it from the next step."""
        try:
            total = self.expected_number_of_steps()
        except Exception:
            total = None
        how = "was stopped" if self._stop_requested else "aborted or crashed"
        done = f" after {self.next_step} of {total} steps" if total else ""
        command = self.resume_command()
        if command:
            hint = f"you may be able to resume it with\n  > {command}"
        else:
            hint = ("you may be able to resume it with .scan_all() on the scan "
                    "object (the acquiring_scan of the scans that started it)")
        print(f"{colorama.Style.BRIGHT}{colorama.Fore.RED}Scan {how}{done}; "
              f"{hint}{colorama.Style.RESET_ALL}")

    # def get_filename(self, stepNo, Ndigits=4):
    #     fina = os.path.join(self.basepath, Path(self.fina).stem)
    #     if self._scan_directories:
    #         fina = os.path.join(fina, self.fina)
    #     fina += "_step%04d" % stepNo
    #     return fina

    def do_next_step(self, step_info=None, verbose=True):
        self._current_step_ok = True
        t_step_start = time()
        self.run_callbacks_start_step()

        dt_callbacks_step_start = time() - t_step_start

        if not len(self._values_todo) > 0:
            return False
        self.values_current_step = self._values_todo[0]

        statstr = "Step %d of %d" % (self.next_step + 1, self.expected_number_of_steps())

        # fina = self.get_filename(self.nextStep)
        t_adj_start = time()
        self._wait_moves(self.values_current_step)
        dt_adj = time() - t_adj_start

        # settling
        t_settle_start = time()
        sleep(self._settling_time)
        dt_settle = time() - t_settle_start

        # counters
        t_ctr_start = time()
        self.readbacks_current_step = []
        adjs_name = []
        adjs_offset = []
        adjs_id = []

        statstr += "   "
        for adj in self.adjustables:
            self.readbacks_current_step.append(adj.get_current_value())
            try:
                if hasattr(adj, "name"):
                    adjs_name.append(adj.name)
                    statstr += f"{adj.name} @ {adj.get_current_value():.3f}, "
            except:
                print("acquiring metadata failed")
                pass

        statstr += " ; Ctrs "
        # The acquisition window: from here until every counter has stopped,
        # channel access must not be disturbed. `sensitive_period` keeps the
        # adaptive monitor sweeper from reconfiguring subscriptions
        # mid-acquisition, and gives reads the more patient retry budget - a
        # read that comes back None here costs the run, while a few extra
        # milliseconds cost nothing. See eco.epics_utils.ca_tuning.
        with ca_tuning.sensitive_period("scan step acquisition"):
            if not self.has_callbacks_step_counting():
                # The first counter sets the step's length (N_pulses is its
                # exposure) and records its window in self.step_window.
                # Counters that can follow (`follows = True`) take no
                # exposure: started before it and stopped after it, they
                # collect exactly that window. Any other counter acquires
                # N_pulses in parallel, as before.
                self.step_window = {}
                options = dict(zip(map(id, self.counters), self.counter_options))
                lead = self.counters[:1]
                rest = self.counters[1:]
                followers = [
                    c for c in rest if getattr(c, "follows", False) and not options[id(c)]
                ]
                acquiring = lead + [c for c in rest if not any(c is f for f in followers)]
                for ctr in self.counters:
                    statstr += f"{getattr(ctr, 'name', type(ctr).__name__)}, "
                filenames = []
                for ctr in followers:
                    ctr.start(scan=self, **self.callbacks_kwargs)
                try:
                    acs = [
                        ctr.acquire(
                            scan=self,
                            **{
                                "Npulses": self.pulses_per_step[0],
                                **self.callbacks_kwargs,
                                **options[id(ctr)],
                            },
                        )
                        for ctr in acquiring
                    ]
                    for ta in acs:
                        ta.wait()
                        if hasattr(ta, "file_names"):
                            filenames.extend(ta.file_names)
                finally:
                    for ctr in followers:
                        resp = ctr.stop(scan=self, **self.callbacks_kwargs)
                        filenames.extend((resp or {}).get("files", []))
            else:
                acs = []
                for ctr in self.counters:
                    ctr.start(scan=self, **self.callbacks_kwargs)
                    try:
                        if hasattr(ctr, "name"):
                            statstr += f"{ctr.name}, "
                    except:
                        pass
                self.run_callbacks_step_counting()

                filenames = []
                for ctr in self.counters:
                    resp = ctr.stop(scan=self, **self.callbacks_kwargs)
                    filenames.extend(resp["files"])
        statstr = statstr[:-2] + " done."
        if self.timing.n_steps:  # where the time went in the steps so far
            statstr += "  | " + self.timing.short()
        print(statstr, end="\n")

        dt_ctr = time() - t_ctr_start
        sleep(0.003)  # from display debugging, maybe unnecessary.

        ### >>> Callback end
        t_callbacks_step_end = time()
        # if self.checker:
        #     if not self.checker.stop_and_analyze():
        #         return True
        if callable(step_info):
            tstepinfo = step_info.get_current_value()
        else:
            tstepinfo = {}

        gridspecs = self.grid_specs.get_current_value()
        if gridspecs:
            tstepinfo["grid_index"] = gridspecs["index_plan"][self.next_step]
        try:  # the step's node on the scan's mesh; never costs the step
            from .mesh import step_point

            point = step_point(
                self.mesh, self.values_current_step, gridspecs, tstepinfo.get("grid_index")
            )
            if point is not None:
                tstepinfo["mesh_index"] = self.mesh.add(point)
        except Exception:
            pass

        if getattr(self, "step_window", None):
            tstepinfo["window"] = dict(self.step_window)
        tstepinfo["times"] = {
            "callbacks_step_start": dt_callbacks_step_start,
            "adjustables": dt_adj,
            "counters": dt_ctr,
        }
        # Preliminary appending info for end step callbacks
        self.append_scan_info(
            self.values_current_step,
            self.readbacks_current_step,
            step_files=filenames,
            step_info=tstepinfo,
        )
        self.run_callbacks_end_step()
        dt_callbacks_step_end = time() - t_callbacks_step_end
        ### <<<< Callback end

        # hack to update the times
        self.scan_info["scan_step_info"][-1]["times"][
            "callbacks_step_end"
        ] = dt_callbacks_step_end

        self.timing.add_step(
            acquire=dt_ctr,
            move=dt_adj,
            settle=dt_settle,
            callbacks=dt_callbacks_step_start + dt_callbacks_step_end,
        )
        for message in self.timing.warnings():
            print(message)

        if self._current_step_ok:
            self._values_done.append(self._values_todo.pop(0))
            self.pulses_done.append(self.pulses_per_step.pop(0))
            self.readbacks.append(self.readbacks_current_step)
            self.next_step += 1
        else:
            # removing scan step info again if step was not ok
            self.remove_last_scan_info_entry()

        return True

    def set_step_window(self, counter, **window):
        """The current step's acquisition window, recorded by the leading
        (first) counter: ``pulse_id_start``/``pulse_id_stop`` and/or
        ``time_start``/``time_stop`` (inclusive pulse ids, ``time.time()``).
        Following counters read it from ``self.step_window`` in their
        ``stop()``; it is also kept in the step's info. Calls from any other
        counter are ignored, so a counter can call this unconditionally."""
        if self.counters and counter is self.counters[0]:
            self.step_window.update(by=getattr(counter, "name", None), **window)

    def counter_scratch(self, counter_name):
        """Per-counter scratch dict on this scan instance (see
        ``self.counter_state``): ``scan.counter_scratch(self.name)[...]``
        instead of ``scan.<ad hoc attribute> = ...``."""
        return self.counter_state.setdefault(counter_name, {})

    def set_scan_parameter(self, key, value):
        """Attach one extra entry to ``scan_info["scan_parameters"]``
        (e.g. a pointer to an uploaded aux file) without reaching into the
        dict directly."""
        self.scan_info["scan_parameters"][key] = value

    # -- pause / resume --------------------------------------------------
    #
    # A checkpoint sits between steps, not inside one: pausing mid-move or
    # mid-acquisition would leave hardware/counters in an undefined state,
    # so pause() only takes effect at the top of the next loop iteration in
    # scan_all(). Resuming needs no bookkeeping of its own -- _values_todo/
    # _values_done (populated by do_next_step() on every completed step
    # already) already say exactly what's left, so "resume" is just
    # un-blocking the same loop.

    def pause(self):
        """Pause before the next step. Takes effect at the next checkpoint,
        not immediately -- a step already in flight always finishes."""
        self._pause_event.clear()

    def resume(self):
        """Undo pause(): scan_all()'s loop continues from wherever
        _values_todo currently starts, nothing is redone."""
        self._pause_event.set()

    def is_paused(self):
        return not self._pause_event.is_set()

    def request_stop(self):
        """Stop before the next step (not mid-step) instead of pausing.
        Wakes the scan first if it was paused, so a stopped-while-paused
        scan actually exits rather than hanging forever waiting to resume."""
        self._stop_requested = True
        self._pause_event.set()

    def snapshot_remaining(self):
        """A JSON-serializable description of the *not-yet-done* part of
        this scan -- enough to reconstruct a StepScan that finishes it
        elsewhere.

        Deliberately does not attempt to capture live counter/adjustable
        state (open CA monitors, in-flight acquisitions, ...) -- resuming
        from this re-resolves fresh adjustable/counter objects by name and
        starts a fresh StepScan for the remaining values, it does not
        revive the original StepScan's live state.
        """
        return {
            "adjustable_names": self._get_names(self.adjustables),
            "counter_names": self._get_names(self.counters),
            "values_remaining": copy.deepcopy(self._values_todo),
            "pulses_remaining": copy.deepcopy(self.pulses_per_step),
            "description": self._description,
            "grid_specs": self.grid_specs.get_current_value(),
        }

    # -- live description --------------------------------------------------

    def set_description(self, description):
        """Change the scan's description while it's running (e.g. to add a
        finding mid-scan). Keeps `scan_info` in sync (it's a snapshot taken
        at construction otherwise) and runs
        ``callbacks_description_changed`` on any counter that defines one --
        e.g. to push the new text into an elog message already posted for
        this scan, instead of only ever seeing the text as it was when the
        scan started."""
        old = self._description
        self._description = description
        self.scan_info["scan_description"] = description
        self.run_callbacks_description_changed(old, description)

    def run_callbacks_description_changed(self, old_description, new_description):
        for ctr in self.counters:
            if (
                hasattr(ctr, "callbacks_description_changed")
                and ctr.callbacks_description_changed
            ):
                for tcb in ctr.callbacks_description_changed:
                    tcb(self, old_description, new_description, **self.callbacks_kwargs)

    def append_scan_info(
        self, values_step, readbacks_step, step_files=None, step_info=None
    ):
        self.scan_info["scan_values"].append(values_step)
        self.scan_info["scan_readbacks"].append(readbacks_step)
        self.scan_info["scan_files"].append(step_files)
        self.scan_info["scan_step_info"].append(step_info)

    def remove_last_scan_info_entry(
        self,
    ):
        self.scan_info["scan_values"].pop(-1)
        self.scan_info["scan_readbacks"].pop(-1)
        self.scan_info["scan_files"].pop(-1)
        self.scan_info["scan_step_info"].pop(-1)

    def get_callback_keywords(self):
        kws_all = set([])
        for cb in self.callbacks_start_scan:
            kws = foo_get_kwargs(cb)

            if kws:
                kws_all.update(set(kws))
                print(cb.__name__, "has keywords:", kws)
        for cb in self.callbacks_start_step:
            kws = foo_get_kwargs(cb)
            if kws:
                kws_all.update(set(kws))
                print(cb.__name__, "has keywords:", kws)
        for cb in self.callbacks_step_counting:
            kws = foo_get_kwargs(cb)
            if kws:
                kws_all.update(set(kws))
                print(cb.__name__, "has keywords:", kws)
        for cb in self.callbacks_end_step:
            kws = foo_get_kwargs(cb)
            if kws:
                kws_all.update(set(kws))
                print(cb.__name__, "has keywords:", kws)
        for cb in self.callbacks_end_scan:
            kws = foo_get_kwargs(cb)
            if kws:
                kws_all.update(set(kws))
                print(cb.__name__, "has keywords:", kws)
        for ctr in self.counters:
            if hasattr(ctr, "callbacks_start_scan"):
                for cb in ctr.callbacks_start_scan:
                    kws = foo_get_kwargs(cb)
                    if kws:
                        kws_all.update(set(kws))
                        print(cb.__name__, "has keywords:", kws)
            if hasattr(ctr, "callbacks_start_step"):
                for cb in ctr.callbacks_start_step:
                    kws = foo_get_kwargs(cb)
                    if kws:
                        kws_all.update(set(kws))
                        print(cb.__name__, "has keywords:", kws)
            if hasattr(ctr, "callbacks_step_counting"):
                for cb in ctr.callbacks_step_counting:
                    kws = foo_get_kwargs(cb)
                    if kws:
                        kws_all.update(set(kws))
                        print(cb.__name__, "has keywords:", kws)
            if hasattr(ctr, "callbacks_end_step"):
                for cb in ctr.callbacks_end_step:
                    kws = foo_get_kwargs(cb)
                    if kws:
                        kws_all.update(set(kws))
                        print(cb.__name__, "has keywords:", kws)
            if hasattr(ctr, "callbacks_end_scan"):
                for cb in ctr.callbacks_end_scan:
                    kws = foo_get_kwargs(cb)
                    if kws:
                        kws_all.update(set(kws))
                        print(cb.__name__, "has keywords:", kws)

        return kws_all

        # kws = set([])
        # kws.union(*[set(foo_get_kwargs(cb)) for cb in self.callbacks_start_scan])
        # kws.union(*[set(foo_get_kwargs(cb)) for cb in self.callbacks_start_step])
        # kws.union(*[set(foo_get_kwargs(cb)) for cb in self.callbacks_end_step])
        # kws.union(*[set(foo_get_kwargs(cb)) for cb in self.callbacks_end_scan])

        # for ctr in self.counters:
        #     kws.union(*[set(foo_get_kwargs(cb)) for cb in ctr.callbacks_start_scan if hasattr(ctr, "callbacks_start_scan")])
        #     kws.union(*[set(foo_get_kwargs(cb)) for cb in ctr.callbacks_start_step if hasattr(ctr, "callbacks_start_step")])
        #     kws.union(*[set(foo_get_kwargs(cb)) for cb in ctr.callbacks_end_step if hasattr(ctr, "callbacks_end_step")])
        #     kws.union(*[set(foo_get_kwargs(cb)) for cb in ctr.callbacks_end_scan if hasattr(ctr, "callbacks_end_step")])
        # return kws

    def writeScanInfo(self):
        if not Path(self.scan_info_filename).exists():
            with open_group_writable(self.scan_info_filename, "w") as f:
                json.dump(self.scan_info, f, sort_keys=True, cls=NumpyEncoder)
        else:
            with open_group_writable(self.scan_info_filename, "r+") as f:
                f.seek(0)
                json.dump(self.scan_info, f, sort_keys=True, cls=NumpyEncoder)
                f.truncate()

    def scan_all(self, step_info=None):
        if not self._have_run_callbacks_start_scan:
            self.run_callbacks_start_scan()
            self._have_run_callbacks_start_scan = True
        elif self._have_run_callbacks_end_scan:
            # resuming a scan that ended before its last step
            self._stop_requested = False
            self._auto_resumes = 0
            self.run_callbacks_resume_scan()
        task_queue.register_scan(self)
        done = False
        interrupted = False
        first_step = self.next_step  # > 0 when resuming
        # no live progress bar from a queue's worker thread: it would redraw
        # over the prompt the user is typing at
        with Progress(disable=task_queue.in_queue()) as self._progress:
            pr_task = self._progress.add_task(
                "[green]Scanning...",
                total=self.expected_number_of_steps() - first_step,
            )
            try:
                done, tb = self._run_steps(step_info, pr_task, first_step)
            except BaseException:  # Ctrl-C (an error in a step is handled in _run_steps)
                interrupted = True
                tb = traceback.format_exc()
                self._rollback_failed_step()  # it may have hit in the middle of a step
            finally:
                self._progress.stop()
                print(tb)
                if self.timing.n_steps:
                    print(self.timing.summary())

                # before the end callbacks: the DAQ's copy of the scan info
                # then has it too
                self._record_outcome(done, interrupted=interrupted)
                self.run_callbacks_end_scan()

                return_at_end = self.return_at_end
                if return_at_end == "handled":
                    # a counter decides and says where it ends (optimize)
                    return_at_end = None
                elif return_at_end == "unfinished":
                    # stay where a complete scan ended (optimize: at the
                    # best point); otherwise offer the way back as "timeout"
                    return_at_end = False if done else "timeout"
                if return_at_end == "question":
                    if _input_nonblocking("Change back to initial values? (y/n)").strip()[:1] == "y":
                        chs = self.changeToInitialValues()
                        print("Changing back to value(s) before scan.")
                        for ch in chs:
                            ch.wait()

                elif return_at_end == "timeout":
                    timeout = 10
                    try:
                        o = _inputimeout_nonblocking(
                            prompt=f"Change back to initial values? (y/n) Changing back in {timeout} seconds.",
                            timeout=timeout,
                        )
                    except inputimeout.TimeoutOccurred:
                        chs = self.changeToInitialValues()
                        print("Changing back to value(s) before scan.")
                        for ch in chs:
                            ch.wait()
                    except KeyboardInterrupt:
                        if not done:
                            self._report_unfinished()
                        raise Exception("User-requested cancelling!")
                    else:
                        if o == "y":
                            chs = self.changeToInitialValues()
                            print("Changing back to value(s) before scan.")
                            for ch in chs:
                                ch.wait()
                        if o == "n":
                            print("Staying at final scan value(s)!")
                elif return_at_end:
                    chs = self.changeToInitialValues()
                    print("Changing back to value(s) before scan.")
                    for ch in chs:
                        ch.wait()

                elif self.return_at_end != "handled":
                    print("Staying at final scan value(s)!")

                if not done:
                    self._report_unfinished()

    def _tolerance_of(self, i):
        tol = self.move_tolerance
        if tol is None:
            return None
        if callable(tol):
            return tol(i)
        return tol[i] if i < len(tol) else None

    def _wait_moves(self, targets, retries=1):
        """Move all adjustables to `targets` and wait. A move that raises
        is accepted if the adjustable ended within its move_tolerance of
        the target (a note is printed); otherwise it is sent once more
        (`retries`), and raises if it still does not arrive."""
        ms = [adj.set_target_value(tv) for adj, tv in zip(self.adjustables, targets)]
        for i, tm in enumerate(ms):
            for attempt in range(retries + 1):
                try:
                    tm.wait(timeout=self.timeout_adjustables)
                    break
                except Exception as exc:
                    tol = self._tolerance_of(i)
                    if tol is None:
                        raise
                    adj, target = self.adjustables[i], targets[i]
                    try:
                        off = float(adj.get_current_value()) - float(target)
                    except Exception:
                        raise exc
                    name = getattr(adj, "name", f"adjustable {i}")
                    if abs(off) <= tol:
                        print(f"{name}: ended {off:+.3g} from {target:.8g} (within {tol:.3g}), going on")
                        break
                    if attempt >= retries:
                        raise
                    print(f"{name}: ended {off:+.3g} from {target:.8g} (more than {tol:.3g}), moving again")
                    tm = adj.set_target_value(target)

    def _run_steps(self, step_info, pr_task, first_step):
        """The steps until the last one, a stop request, or an error that
        is not resumed: (done, text to print). A step that raises is taken
        back out and recorded (_record_scan_error); while
        effective_resume_tries() allows, the scan goes on with that step
        again, otherwise it ends there. Ctrl-C is not caught here."""
        while True:
            # sliced while paused, so open Qt windows stay alive (see
            # eco.utilities.mainthread.wait_event)
            mainthread.wait_event(self._pause_event)
            if self._stop_requested:
                return False, "Stopped before the last step."
            try:
                more = self.do_next_step(step_info=step_info)
            except Exception as exc:
                tb = traceback.format_exc()
                self._rollback_failed_step()
                resume = (
                    self._auto_resumes < self.effective_resume_tries()
                    and not self._stop_requested
                )
                self._record_scan_error(exc, tb, resumed=resume)
                if not resume:
                    return False, tb
                self._auto_resumes += 1
                print(tb)
                print(
                    f"{colorama.Style.BRIGHT}{colorama.Fore.YELLOW}Step {self.next_step + 1} failed "
                    f"({type(exc).__name__}: {exc}); resuming automatically "
                    f"({self._auto_resumes} of {self.effective_resume_tries()}){colorama.Style.RESET_ALL}"
                )
                continue
            if not more:
                return True, "Ended all steps without interruption."
            # total is re-read every step: steps can be added while the
            # scan runs (adaptive scans), and a repeated step does not
            # count as progress
            self._progress.update(
                pr_task,
                completed=self.next_step - first_step,
                total=self.expected_number_of_steps() - first_step,
            )

    def changeToInitialValues(self):
        c = []
        for adj, iv in zip(self.adjustables, self.initial_values()):
            c.append(adj.set_target_value(iv))
        return c


class Scans(Assembly):
    """Convenience class to initialte typical scans with some default parameters the base StepScan and others."""

    def __init__(
        self,
        # data_base_dir="",
        # scan_info_dir="",
        default_counters=[],
        # checker=None,
        # scan_directories=False,
        callbacks_start_scan=[],
        callbacks_start_step=[],
        callbacks_step_counting=[],
        callbacks_end_step=[],
        callbacks_end_scan=[],
        # run_table=None,
        # elog=None,
        name="scans",
    ):
        super().__init__(name=name)
        # self._run_table = run_table
        self.callbacks_start_scan = callbacks_start_scan
        self.callbacks_start_step = callbacks_start_step
        self.callbacks_step_counting = callbacks_step_counting

        self.callbacks_end_step = callbacks_end_step
        self.callbacks_end_scan = callbacks_end_scan
        # self.data_base_dir = data_base_dir
        # scan_info_dir = Path(scan_info_dir)
        # if not scan_info_dir.exists():
        #     print(
        #         f"Path {scan_info_dir.absolute().as_posix()} does not exist, will try to create it..."
        #     )
        #     scan_info_dir.mkdir(parents=True)
        #     print(f"Tried to create {scan_info_dir.absolute().as_posix()}")
        #     scan_info_dir.chmod(0o775)
        #     print(f"Tried to change permissions to 775")

        # for counter in default_counters:
        #     if not (counter._default_file_path is None):
        #         data_dir = Path(counter._default_file_path + self.data_base_dir)
        #         if not data_dir.exists():
        #             print(
        #                 f"Path {data_dir.absolute().as_posix()} does not exist, will try to create it..."
        #             )
        #             data_dir.mkdir(parents=True)
        #             print(f"Tried to create {data_dir.absolute().as_posix()}")
        #             data_dir.chmod(0o775)
        #             print(f"Tried to change permissions to 775")

        # self.scan_info_dir = scan_info_dir
        # self.filename_generator = RunFilenameGenerator(self.scan_info_dir)
        # own copy: the default argument is one list shared by every Scans
        self._default_counters = list(default_counters)
        self._auxiliary_counters = []  # see append_counter
        self._append(
            DetectorGet, self._get_counter_names, name="default_counters_names"
        )
        self._append(DetectorMemory, "none since session start", name="acquiring_scan")
        # self.checker = checker
        # self._scan_directories = scan_directories
        # self._elog = elog
        self._augment_docstrings()

    _DOCUMENTED_SCAN_METHODS = (
        "acquire",
        "ascan",
        "ascan_position_list",
        "dscan",
        "snakescan",
        "a2scan",
        "meshscan",
        "scan",
        "adaptive_scan",
        "optimize",
    )

    def _collect_callback_keywords_quiet(self):
        """Same introspection as get_callback_keywords(), without the
        print-per-keyword side effect -- get_callback_keywords() is kept
        as-is (chatty) for its existing interactive use; this is the quiet
        variant _augment_docstrings() needs so constructing a Scans
        instance doesn't spam stdout."""
        kws = set()
        for cb_list in (
            self.callbacks_start_scan,
            self.callbacks_start_step,
            self.callbacks_step_counting,
            self.callbacks_end_step,
            self.callbacks_end_scan,
        ):
            for cb in cb_list:
                k = foo_get_kwargs(cb)
                if k:
                    kws.update(k)
        for ctr in self._default_counters:
            for attr in (
                "callbacks_start_scan",
                "callbacks_start_step",
                "callbacks_step_counting",
                "callbacks_end_step",
                "callbacks_end_scan",
            ):
                for cb in getattr(ctr, attr, None) or []:
                    k = foo_get_kwargs(cb)
                    if k:
                        kws.update(k)
        return kws

    def _augment_docstrings(self):
        """Best-effort: append the extra keyword arguments this instance's
        *default* counters' callbacks actually accept to each scan method's
        docstring -- e.g. ``help(scans.ascan)`` shows them without a
        separate call to get_callback_keywords(). These are the free-form
        ``**kwargs_callbacks`` every scan method already accepts and passes
        through untyped; this doesn't change that, it just makes what a
        *particular* Scans instance's counters happen to read out of that
        bag discoverable instead of implicit.

        Re-run this (safe to call again) whenever default_counters changes
        after construction -- e.g. eco.acquisition.decorators.scannable's
        ``.scans`` property does, since a fresh CounterValue may accept
        different keywords than the one before it.

        A no-op when no default counters are set at all -- nothing to
        discover, and leaving the class's plain method/docstring alone in
        that case means a Scans instance with no default counters costs
        nothing extra (no functools.partial shadowing every method).
        """
        if not self._default_counters:
            return
        try:
            kws = sorted(self._collect_callback_keywords_quiet())
        except Exception:
            return
        counter_names = ", ".join(self._get_counter_names()) or "none"
        try:
            from .counters import exposure_doc

            lead = self._default_counters[0]
            extra = (
                "\n\nexposure_def (also as N_pulses=): the exposure of the first "
                f"counter, {getattr(lead, 'name', lead)}: {exposure_doc(lead)}. "
                "The other counters follow it.\n"
            )
        except Exception:
            extra = ""
        extra += "\nCounter keywords (from default counters: " + counter_names + "):\n"
        if kws:
            extra += "\n".join(f"    {k}" for k in kws)
        else:
            extra += "    (none discovered)"
        for method_name in self._DOCUMENTED_SCAN_METHODS:
            unbound = getattr(type(self), method_name, None)
            if unbound is None:
                continue
            base_doc = getattr(unbound, "__doc__", None) or ""
            wrapper = functools.partial(unbound, self)
            wrapper.__doc__ = base_doc + extra
            wrapper.__name__ = method_name
            setattr(self, method_name, wrapper)

    def exposure_field(self):
        """(label, description, integer) of ``exposure_def`` for forms: the
        first default counter's own keyword (e.g. ``Npulses`` for the DAQ,
        ``collection_time`` for a monitor counter), what it means, and
        whether it counts shots (an integer) or not (seconds)."""
        try:
            from .counters import exposure_doc, exposure_keyword

            lead = self._default_counters[0]
            keyword = exposure_keyword(lead)
            return keyword, exposure_doc(lead), keyword == "Npulses"
        except Exception:
            return "exposure_def", "the exposure of the first counter", False

    def append_counter(self, counter):
        """Add `counter` -- a counter or a detector, e.g. ``mon_opt.intensity``
        -- to the counters every scan uses by default, after the main ones
        (the DAQ): it follows the first counter, e.g. for a live plot of the
        DAQ's own shots. Kept until ``clear_auxiliary_counters()``; a scan
        given ``counters=`` uses those instead, as always."""
        if any(c is counter for c in self._default_counters):
            return
        self._auxiliary_counters.append(counter)
        self._default_counters.append(counter)
        self._augment_docstrings()

    def clear_auxiliary_counters(self):
        """Remove every counter added with ``append_counter``; the main
        default counters (the DAQ) stay."""
        self._default_counters[:] = [
            c for c in self._default_counters
            if not any(c is a for a in self._auxiliary_counters)
        ]
        self._auxiliary_counters = []
        self._augment_docstrings()

    @property
    def auxiliary_counters(self):
        """The counters added with ``append_counter``."""
        return list(self._auxiliary_counters)

    @property
    def queues(self):
        """The session's named task queues (``scans.queues["default"]``, ...)
        -- the same ones ``%queue`` uses, see eco.utilities.task_queue.
        Every scan method also accepts ``queue=`` to append itself to one
        instead of running right away -- see ``_route_to_queue``."""
        from eco.utilities.task_queue import queues

        return queues

    def launcher(self, root=None, queue="default", methods=None, dock_in=None):
        """A form for building scans with device pickers instead of typing
        them. In Qt (eco.widgets.scan_launcher_qt) Run appends the scan to
        the task queue `queue`, the same queues ``%queue`` uses, and the
        queue panel next to the form pauses/resumes/stops it. In a notebook
        it is the ipywidgets form (eco.widgets.scan_widget), which runs the
        scan directly.

        `root` is what the pickers browse: by default the namespace these
        scans belong to. `dock_in` docks the Qt window into eco desktop,
        as for ``.widget()``. Returns the window handle (``.stop()``)."""
        if root is None:
            root = self._launcher_root()
        from eco.utilities.utilities import is_notebook

        if is_notebook():
            from eco.widgets.scan_widget import make_scan_widget

            return make_scan_widget(self, methods=methods, root=root)
        from eco.widgets.scan_launcher_qt import make_scan_launcher_qt_window

        handle = make_scan_launcher_qt_window(
            self, root=root, methods=methods, queue_name=queue
        )
        return self._maybe_dock(handle, dock_in)

    def _launcher_root(self):
        """The Namespace this instance was appended to (it has a
        `root_module`), else the session's `namespace`, else self."""
        from eco.elements.assembly import iter_ancestor_assemblies

        for ancestor in iter_ancestor_assemblies(self):
            if getattr(ancestor, "root_module", None):
                return ancestor
        ip = get_ipython()
        namespace = ip.user_ns.get("namespace") if ip is not None else None
        if getattr(namespace, "root_module", None):
            return namespace
        return self

    def _route_to_queue(self, queue, method_name, args, kwargs):
        """Called at the top of every queueable Scans method. Returns the
        queued Task (the caller should return it immediately) if `queue`
        requests queuing, or None if the caller should just run normally.

        `queue`: None -> run normally. True or 1 -> the "default" queue. Any
        other value -> the queue of that name. The scan is test-built
        (start_immediately=False) and its positions checked against the
        limits before it is queued -- see TaskQueue.append."""
        if queue is None:
            return None
        if queue is True or queue == 1:
            queue = "default"
        method = getattr(self, method_name)
        return self.queues[queue].append(method, *args, **kwargs)

    def _set_acquiring_scan(self, scan, **kwargs):
        """Make `scan` this instance's ``acquiring_scan``. Skipped while a
        queue's test run builds a scan (start_immediately=False) to check it
        -- that must not replace the scan that is actually running."""
        from eco.utilities.task_queue import test_building

        if test_building():
            return
        self._append(scan, name="acquiring_scan", overwrite=True, delete_old=True, **kwargs)
        scan._started_by = weakref.ref(self)  # for scan.resume_command()

    def _set_owner(self, obj):
        """`obj` has this Scans as its ``.scans`` (a detector's own scans):
        its scans are then reached as ``<obj's name>.scans.acquiring_scan``,
        which their resume command needs (this Scans has no name of its own
        in the session)."""
        self._owner = weakref.ref(obj)

    def _get_counter_names(self):
        """Get the names of the default counters."""
        return [tc.name for tc in self._default_counters]

    def get_callback_keywords(self):
        kws_all = set([])
        for cb in self.callbacks_start_scan:
            kws = foo_get_kwargs(cb)

            if kws:
                kws_all.update(set(kws))
                print(cb.__name__, "has keywords:", kws)
        for cb in self.callbacks_start_step:
            kws = foo_get_kwargs(cb)
            if kws:
                kws_all.update(set(kws))
                print(cb.__name__, "has keywords:", kws)
        for cb in self.callbacks_step_counting:
            kws = foo_get_kwargs(cb)
            if kws:
                kws_all.update(set(kws))
                print(cb.__name__, "has keywords:", kws)
        for cb in self.callbacks_end_step:
            kws = foo_get_kwargs(cb)
            if kws:
                kws_all.update(set(kws))
                print(cb.__name__, "has keywords:", kws)
        for cb in self.callbacks_end_scan:
            kws = foo_get_kwargs(cb)
            if kws:
                kws_all.update(set(kws))
                print(cb.__name__, "has keywords:", kws)
        for ctr in self._default_counters:
            if hasattr(ctr, "callbacks_start_scan"):
                for cb in ctr.callbacks_start_scan:
                    kws = foo_get_kwargs(cb)
                    if kws:
                        kws_all.update(set(kws))
                        print(cb.__name__, "has keywords:", kws)
            if hasattr(ctr, "callbacks_start_step"):
                for cb in ctr.callbacks_start_step:
                    kws = foo_get_kwargs(cb)
                    if kws:
                        kws_all.update(set(kws))
                        print(cb.__name__, "has keywords:", kws)
            if hasattr(ctr, "callbacks_step_counting"):
                for cb in ctr.callbacks_step_counting:
                    kws = foo_get_kwargs(cb)
                    if kws:
                        kws_all.update(set(kws))
                        print(cb.__name__, "has keywords:", kws)
            if hasattr(ctr, "callbacks_end_step"):
                for cb in ctr.callbacks_end_step:
                    kws = foo_get_kwargs(cb)
                    if kws:
                        kws_all.update(set(kws))
                        print(cb.__name__, "has keywords:", kws)
            if hasattr(ctr, "callbacks_end_scan"):
                for cb in ctr.callbacks_end_scan:
                    kws = foo_get_kwargs(cb)
                    if kws:
                        kws_all.update(set(kws))
                        print(cb.__name__, "has keywords:", kws)

        return kws_all

    @staticmethod
    def _exposure_def(exposure_def, kwargs_callbacks, method, required):
        """The scan's exposure: `exposure_def`, or the DAQ's own keyword
        ``N_pulses=`` (popped from `kwargs_callbacks`, so it does not also
        reach the counters as a callback keyword)."""
        n_pulses = kwargs_callbacks.pop("N_pulses", None)
        if exposure_def is None:
            exposure_def = n_pulses
        elif n_pulses is not None and n_pulses != exposure_def:
            raise TypeError(f"{method}: exposure_def={exposure_def} and N_pulses={n_pulses}")
        if exposure_def is None and required:
            raise TypeError(f"{method}: give exposure_def (the first counter's exposure)")
        return exposure_def

    def acquire(
        self,
        exposure_def=None,
        N_repetitions=1,
        description="",
        counters=[],
        start_immediately=True,
        settling_time=0,
        return_at_end=True,
        step_info=None,
        queue=None,
        **kwargs_callbacks,
    ):
        exposure_def = self._exposure_def(exposure_def, kwargs_callbacks, "acquire", True)
        queued = self._route_to_queue(
            queue,
            "acquire",
            (exposure_def,),
            dict(
                N_repetitions=N_repetitions,
                description=description,
                counters=counters,
                start_immediately=start_immediately,
                settling_time=settling_time,
                return_at_end=return_at_end,
                step_info=step_info,
                **kwargs_callbacks,
            ),
        )
        if queued is not None:
            return queued

        adjustable = DummyAdjustable()
        positions = list(range(N_repetitions))
        values = [[tp] for tp in positions]
        # file_name = self.filename_generator.get_nextrun_filename(file_name)
        # run_number = self.filename_generator.get_nextrun_number()
        # if checker == "default":
        # checker = self.checker
        if not counters:
            counters = self._default_counters
        s = StepScan(
            [adjustable],
            values,
            counters=counters,
            description=description,
            Npulses=exposure_def,
            settling_time=settling_time,
            callbacks_start_scan=self.callbacks_start_scan,
            callbacks_start_step=self.callbacks_start_step,
            callbacks_end_step=self.callbacks_end_step,
            callbacks_end_scan=self.callbacks_end_scan,
            # elog=self._elog,
            return_at_end=return_at_end,
            name="acquiring_scan",
            **kwargs_callbacks,
        )
        self._set_acquiring_scan(s)
        if start_immediately:
            s.scan_all(step_info=step_info)
        return s

    def ascan(
        self,
        adjustable,
        start_pos,
        end_pos,
        N_intervals,
        exposure_def=None,
        description="",
        counters=[],
        start_immediately=True,
        return_at_end="timeout",
        settling_time=0,
        step_info=None,
        repetitions=1,
        queue=None,
        **kwargs_callbacks,
    ):
        exposure_def = self._exposure_def(exposure_def, kwargs_callbacks, "ascan", True)
        queued = self._route_to_queue(
            queue,
            "ascan",
            (adjustable, start_pos, end_pos, N_intervals, exposure_def),
            dict(
                description=description,
                counters=counters,
                start_immediately=start_immediately,
                return_at_end=return_at_end,
                settling_time=settling_time,
                step_info=step_info,
                repetitions=repetitions,
                **kwargs_callbacks,
            ),
        )
        if queued is not None:
            return queued

        positions = interpret_step_specification((start_pos, end_pos, N_intervals))

        values = [[tp] for tp in positions]
        if not counters:
            counters = self._default_counters
        s = StepScan(
            [adjustable],
            values,
            counters=counters,
            description=description,
            Npulses=exposure_def,
            settling_time=settling_time,
            return_at_end=return_at_end,
            callbacks_start_scan=self.callbacks_start_scan,
            callbacks_start_step=self.callbacks_start_step,
            callbacks_end_step=self.callbacks_end_step,
            callbacks_end_scan=self.callbacks_end_scan,
            # elog=self._elog,
            name="acquiring_scan",
            repetitions=repetitions,
            **kwargs_callbacks,
        )
        self._set_acquiring_scan(s)
        if start_immediately:
            s.scan_all(step_info=step_info)
        return s

    def ascan_position_list(
        self,
        adjustable,
        position_list,
        exposure_def=None,
        description="",
        counters=[],
        # checker="default",
        start_immediately=True,
        settling_time=0,
        step_info=None,
        return_at_end="timeout",
        name="acquiring_scan",
        repetitions=1,
        queue=None,
        **kwargs_callbacks,
    ):
        exposure_def = self._exposure_def(exposure_def, kwargs_callbacks, "ascan_position_list", True)
        queued = self._route_to_queue(
            queue,
            "ascan_position_list",
            (adjustable, position_list, exposure_def),
            dict(
                description=description,
                counters=counters,
                start_immediately=start_immediately,
                settling_time=settling_time,
                step_info=step_info,
                return_at_end=return_at_end,
                name=name,
                repetitions=repetitions,
                **kwargs_callbacks,
            ),
        )
        if queued is not None:
            return queued

        positions = position_list
        values = [[tp] for tp in positions]

        if not counters:
            counters = self._default_counters

        s = StepScan(
            [adjustable],
            values,
            counters=counters,
            description=description,
            Npulses=exposure_def,
            settling_time=settling_time,
            return_at_end=return_at_end,
            callbacks_start_scan=self.callbacks_start_scan,
            callbacks_start_step=self.callbacks_start_step,
            callbacks_end_step=self.callbacks_end_step,
            callbacks_end_scan=self.callbacks_end_scan,
            repetitions=repetitions,
            # elog=self._elog,
            name="acquiring_scan",
            **kwargs_callbacks,
        )
        self._set_acquiring_scan(s)
        if start_immediately:
            s.scan_all(step_info=step_info)
        return s

    def dscan(
        self,
        adjustable,
        start_pos,
        end_pos,
        N_intervals,
        exposure_def=None,
        description="",
        counters=[],
        start_immediately=True,
        settling_time=0,
        step_info=None,
        return_at_end="timeout",
        repetitions=1,
        queue=None,
        **kwargs_callbacks,
    ):
        """Differential scan, i.e. the adjustable is moved to the start position and then moved in steps of the interval size."""
        exposure_def = self._exposure_def(exposure_def, kwargs_callbacks, "dscan", True)
        queued = self._route_to_queue(
            queue,
            "dscan",
            (adjustable, start_pos, end_pos, N_intervals, exposure_def),
            dict(
                description=description,
                counters=counters,
                start_immediately=start_immediately,
                settling_time=settling_time,
                step_info=step_info,
                return_at_end=return_at_end,
                repetitions=repetitions,
                **kwargs_callbacks,
            ),
        )
        if queued is not None:
            return queued

        positions = interpret_step_specification((start_pos, end_pos, N_intervals))
        current = adjustable.get_current_value()
        values = [[tp + current] for tp in positions]

        if not counters:
            counters = self._default_counters

        s = StepScan(
            [adjustable],
            values,
            counters,
            Npulses=exposure_def,
            description=description,
            return_at_end=return_at_end,
            settling_time=settling_time,
            callbacks_start_scan=self.callbacks_start_scan,
            callbacks_start_step=self.callbacks_start_step,
            callbacks_end_step=self.callbacks_end_step,
            callbacks_end_scan=self.callbacks_end_scan,
            repetitions=repetitions,
            # elog=self._elog,
            name="acquiring_scan",
            **kwargs_callbacks,
        )
        self._set_acquiring_scan(s, status=True)
        if start_immediately:
            s.scan_all(step_info=step_info)
        return s

    def snakescan(
        self,
        adjustable_slow,
        step_interval,
        Nrows,
        adjustable_fast,
        interval,
        description="",
        counters=[],
        start_immediately=True,
        settling_time=0,
        step_info=None,
        return_at_end="timeout",
        repetitions=1,
        queue=None,
        **kwargs_callbacks,
    ):
        queued = self._route_to_queue(
            queue,
            "snakescan",
            (adjustable_slow, step_interval, Nrows, adjustable_fast, interval),
            dict(
                description=description,
                counters=counters,
                start_immediately=start_immediately,
                settling_time=settling_time,
                step_info=step_info,
                return_at_end=return_at_end,
                repetitions=repetitions,
                **kwargs_callbacks,
            ),
        )
        if queued is not None:
            return queued

        adj_slow_start = adjustable_slow.get_current_value()
        adj_fast_start = adjustable_fast.get_current_value()
        print(
            "Snakescan is relative, starting from here: %s, %s"
            % (adj_slow_start, adj_fast_start)
        )

        start_positions = [
            [adj_slow_start + step_interval * i, adj_fast_start + (i % 2) * interval]
            for i in range(Nrows)
        ]

        def counting_function(scan, **kwargs):
            cv = adjustable_fast.get_current_value()
            print(cv)
            if abs(cv - adj_fast_start) < abs(cv - adj_fast_start - interval):
                print("moving to interval")
                adjustable_fast.set_target_value(adj_fast_start + interval).wait()
            else:
                print("moving back")
                adjustable_fast.set_target_value(adj_fast_start).wait()

        if not counters:
            counters = self._default_counters

        s = StepScan(
            [adjustable_slow, adjustable_fast],
            start_positions,
            counters,
            Npulses=1,
            description=description,
            return_at_end=return_at_end,
            settling_time=settling_time,
            callbacks_start_scan=self.callbacks_start_scan,
            callbacks_start_step=self.callbacks_start_step,
            callbacks_step_counting=[counting_function],
            callbacks_end_step=self.callbacks_end_step,
            callbacks_end_scan=self.callbacks_end_scan,
            repetitions=repetitions,
            # elog=self._elog,
            name="acquiring_scan",
            **kwargs_callbacks,
        )
        self._set_acquiring_scan(s)
        if start_immediately:
            s.scan_all(step_info=step_info)
        return s

    def a2scan(
        self,
        adjustable0,
        start0_pos,
        end0_pos,
        adjustable1,
        start1_pos,
        end1_pos,
        N_intervals,
        exposure_def=None,
        start_immediately=True,
        **kwargs_callbacks,
    ):
        """Two adjustables moved simultaneously over the same number of steps.

        Thin wrapper around the general ``scan`` using a single simultaneous
        (a2scan-like) axis.
        """
        exposure_def = self._exposure_def(exposure_def, kwargs_callbacks, "a2scan", True)
        return self.scan(
            [
                (adjustable0, start0_pos, end0_pos, N_intervals),
                (adjustable1, start1_pos, end1_pos, N_intervals),
            ],
            exposure_def=exposure_def,
            start_immediately=start_immediately,
            **kwargs_callbacks,
        )

    def meshscan(
        self,
        *adj_specs,
        scanning_order="last_fastest",
        exposure_def=None,
        description="",
        counters=[],
        start_immediately=True,
        return_at_end="timeout",
        settling_time=0,
        step_info=None,
        repetitions=1,
        queue=None,
        **kwargs_callbacks,
    ):
        """
        Mesh scan, i.e. a scan in multiple dimensions, where the last adjustable is moved first.
        The scanning order can be changed by setting the `scanning_order` parameter.
        """
        exposure_def = self._exposure_def(exposure_def, kwargs_callbacks, "meshscan", False)
        queued = self._route_to_queue(
            queue,
            "meshscan",
            adj_specs,
            dict(
                scanning_order=scanning_order,
                exposure_def=exposure_def,
                description=description,
                counters=counters,
                start_immediately=start_immediately,
                return_at_end=return_at_end,
                settling_time=settling_time,
                step_info=step_info,
                repetitions=repetitions,
                **kwargs_callbacks,
            ),
        )
        if queued is not None:
            return queued

        adjustables = []
        positions = []
        for adj_spec in adj_specs:
            # resolve_lazy: a still-lazy namespace proxy fails a bare
            # `isinstance(..., Adjustable)` (see
            # eco.elements.protocols.resolve_lazy), which silently *dropped*
            # the axis from the scan instead of moving it.
            adj = resolve_lazy(adj_spec[0])
            spec = adj_spec[1:]
            if isinstance(adj, Adjustable):
                adjustables.append(adj)
                positions.append(interpret_step_specification(spec))

        shape = [len(tp) for tp in positions]

        if scanning_order == "last_fastest":
            index_plan = list(product(*[range(n) for n in shape]))
        elif scanning_order == "first_fastest":
            index_plan = [tc[::-1] for tc in product(*[range(n) for n in shape][::-1])]

        values = []
        for ixs in index_plan:
            values.append([tp[ti] for ti, tp in zip(ixs, positions)])

        gridspecs = {
            "shape": shape,
            "positions": positions,
            "index_plan": index_plan,
            "grid_dimension_names": [get_eco_name(adj) for adj in adjustables],
        }

        if not counters:
            counters = self._default_counters

        s = StepScan(
            adjustables,
            values,
            counters=counters,
            Npulses=exposure_def,
            description=description,
            return_at_end=return_at_end,
            settling_time=settling_time,
            callbacks_start_scan=self.callbacks_start_scan,
            callbacks_start_step=self.callbacks_start_step,
            callbacks_end_step=self.callbacks_end_step,
            callbacks_end_scan=self.callbacks_end_scan,
            # elog=self._elog,
            gridspecs=gridspecs,
            repetitions=repetitions,
            name="acquiring_scan",
            **kwargs_callbacks,
        )

        self._set_acquiring_scan(s)
        if start_immediately:
            s.scan_all(step_info=step_info)

        return s

    def scan(
        self,
        *adj_specs,
        scanning_order="last_fastest",
        exposure_def=None,
        description="",
        counters=[],
        start_immediately=True,
        return_at_end="timeout",
        settling_time=0,
        step_info=None,
        repetitions=1,
        queue=None,
        **kwargs_callbacks,
    ):
        """
        Most general scan, i.e. a scan of multiple adjustable in multiple dimensions, where the last adjustable is moved first.
        The scanning order can be changed by setting the `scanning_order` parameter.

        Each positional ``adj_spec`` is one grid dimension; the cartesian product runs
        across dimensions (mesh). A dimension is either

        - single (mesh) axis: ``(adjustable, *step_spec)`` where ``adj_spec[0]`` is an
          Adjustable, or
        - simultaneous (a2scan-like) axis: a nested list of specs
          ``[(adjA, *step_specA), (adjB, *step_specB), ...]`` whose adjustables move
          together and must share the same number of steps.

        ``*step_spec`` is anything understood by ``interpret_step_specification``.

        ``queue``: None (default) runs synchronously as above and returns the
        StepScan. Any other value (True/1 for the "default" queue, or a name)
        appends this call to that queue instead (after test-building it) and
        returns the Task -- see ``eco.utilities.task_queue``.
        """
        exposure_def = self._exposure_def(exposure_def, kwargs_callbacks, "scan", False)
        queued = self._route_to_queue(
            queue,
            "scan",
            adj_specs,
            dict(
                scanning_order=scanning_order,
                exposure_def=exposure_def,
                description=description,
                counters=counters,
                start_immediately=start_immediately,
                return_at_end=return_at_end,
                settling_time=settling_time,
                step_info=step_info,
                repetitions=repetitions,
                **kwargs_callbacks,
            ),
        )
        if queued is not None:
            return queued

        adjustables = []
        positions = []
        for adj_spec in adj_specs:
            # simultaneous (a2scan-like) axis: nested list of specs, one per co-moving adjustable
            # is_adjustable, not isinstance: an unresolved lazy proxy would
            # otherwise be misread as a nested simultaneous-axis spec below.
            if not is_adjustable(adj_spec[0]):
                s_adjustables = [resolve_lazy(ts[0]) for ts in adj_spec]
                s_positions = [interpret_step_specification(ts[1:]) for ts in adj_spec]
                if len(set(map(len, s_positions))) != 1:
                    raise Exception(
                        "Simultaneous scan adjustables must have the same number of step positions!"
                    )
                adjustables.append(s_adjustables)
                positions.append(np.asarray(s_positions).T)  # shape (Nsteps, Nadj)

            # single mesh axis
            else:
                adjustables.append(resolve_lazy(adj_spec[0]))
                positions.append(interpret_step_specification(adj_spec[1:]))

        shape = [len(tp) for tp in positions]

        if scanning_order == "last_fastest":
            index_plan = list(product(*[range(n) for n in shape]))
        elif scanning_order == "first_fastest":
            index_plan = [tc[::-1] for tc in product(*[range(n) for n in shape][::-1])]

        # StepScan is flat: one inner list per step, holding one target per flat
        # adjustable. A simultaneous axis contributes several values to each step.
        values = []
        for ixs in index_plan:
            step_values = []
            for ti, tp in zip(ixs, positions):
                tpos = tp[ti]
                if np.iterable(tpos):  # simultaneous vector
                    step_values.extend(np.asarray(tpos).tolist())
                else:
                    step_values.append(tpos)
            values.append(step_values)

        # per-dimension names, nested where a dimension holds co-moving adjustables
        grid_dimension_names = [
            [get_eco_name(a) for a in ta] if isinstance(ta, list) else get_eco_name(ta)
            for ta in adjustables
        ]

        gridspecs = {
            "shape": shape,
            "positions": positions,
            "index_plan": index_plan,
            "grid_dimension_names": grid_dimension_names,
        }

        # flat adjustable list matching the per-step value order
        adjustables_flat = []
        for ta in adjustables:
            if isinstance(ta, list):
                adjustables_flat.extend(ta)
            else:
                adjustables_flat.append(ta)

        if not counters:
            counters = self._default_counters

        s = StepScan(
            adjustables_flat,
            values,
            counters=counters,
            Npulses=exposure_def,
            description=description,
            return_at_end=return_at_end,
            settling_time=settling_time,
            callbacks_start_scan=self.callbacks_start_scan,
            callbacks_start_step=self.callbacks_start_step,
            callbacks_end_step=self.callbacks_end_step,
            callbacks_end_scan=self.callbacks_end_scan,
            # elog=self._elog,
            gridspecs=gridspecs,
            repetitions=repetitions,
            name="acquiring_scan",
            **kwargs_callbacks,
        )

        self._set_acquiring_scan(s)
        if start_immediately:
            s.scan_all(step_info=step_info)

        return s

    def adaptive_scan(
        self,
        *adj_specs,
        exposure_def=None,
        feedback=None,
        strategy=None,
        budget=None,
        max_points=None,
        batch=5,
        exposure="fixed",
        motion="auto",
        plot=True,
        strategy_options=None,
        mesh="grid",
        late_feedback="pipeline",
        description="",
        counters=[],
        start_immediately=True,
        return_at_end="timeout",
        settling_time=0,
        step_info=None,
        queue=None,
        **kwargs_callbacks,
    ):
        """Step scan whose points are chosen from the live data while it
        runs, by a strategy from ``escape.adaptive_scan``. See
        docs/adaptive_scans.md.

        adj_specs: one per axis (1 or 2), as for ``scan``/``meshscan``:
            ``[adjustable, start, end, step]`` (float step = step size, int =
            number of intervals) or ``[adjustable, positions]`` -- the grid
            the strategy picks from, its finest resolution; may be unevenly
            spaced.
        exposure_def: exposure per point, in the unit of the first counter
            (shots for the DAQ, seconds for a monitor counter); the other
            counters follow it.
        feedback: what the strategy steers by -- a detector (its bs
            counter for a bs detector, else monitored through a
            ``CounterValue``), a counter with ``step_feedback``
            (``CounterValue``, ``BsStreamCounter``), ``(counter, channel)``,
            or ``f(scan) -> (y, yerr)``. Never the DAQ data.
        strategy: "modelfree" (default for 1 axis), "gradient", "edge",
            "oscillation" (1 axis), "peak2d" (default for 2 axes), "uniform"
            (1 or 2), or an escape strategy object. A strategy for another
            number of axes is refused.
        budget: time limit, seconds or e.g. "10min"; max_points: point
            limit. At least one of the two.
        batch: points planned at a time.
        exposure: "fixed" (always exposure_def), "auto" (0.5..8 x exposure_def,
            chosen per point) or a list of allowed exposure_def.
        motion: "auto" (learned from the scan's own moves and printed), an
            escape ``Axis``/list of ``Axis`` in seconds, or None (moves cost
            nothing).
        plot: live plot of the strategy (data and model), next to the
            counters' own plots.
        strategy_options: passed to the strategy class (e.g. n_initial,
            explore).
        mesh: "grid" (default): points only on the axis grid. "free": points
            anywhere between the first and last position, the axis step
            being the resolution (targets closer than it count as one
            point); no grid_specs are written.
        late_feedback: for feedback that arrives late (a Jungfrau ROI, ~10 s,
            through a ``BsStreamCounter``): "pipeline" (default) moves on
            once a step's pulses have passed and adds each point when its
            data are in; "wait" waits for them at every step.
        """
        exposure_def = self._exposure_def(exposure_def, kwargs_callbacks, "adaptive_scan", True)
        queued = self._route_to_queue(
            queue,
            "adaptive_scan",
            adj_specs,
            dict(
                exposure_def=exposure_def,
                feedback=feedback,
                strategy=strategy,
                budget=budget,
                max_points=max_points,
                batch=batch,
                exposure=exposure,
                motion=motion,
                plot=plot,
                strategy_options=strategy_options,
                mesh=mesh,
                late_feedback=late_feedback,
                description=description,
                counters=counters,
                start_immediately=start_immediately,
                return_at_end=return_at_end,
                settling_time=settling_time,
                step_info=step_info,
                **kwargs_callbacks,
            ),
        )
        if queued is not None:
            return queued

        from eco.acquisition import adaptive

        budget = adaptive.parse_duration(budget)
        if not budget and not max_points:
            raise ValueError("adaptive_scan: give budget= (e.g. '10min') or max_points=")
        if exposure_def is None:
            raise ValueError("adaptive_scan: give exposure_def= (exposure per point)")
        if not 1 <= len(adj_specs) <= 2:
            raise ValueError("adaptive_scan: one or two axes ([adjustable, start, end, step] each)")
        if mesh not in ("grid", "free"):
            raise ValueError(f'adaptive_scan: mesh={mesh!r}, expected "grid" or "free"')
        free = mesh == "free"
        adjustables = [resolve_lazy(spec[0]) for spec in adj_specs]
        axis_positions = [np.asarray(interpret_step_specification(spec[1:]), float) for spec in adj_specs]

        counters, feedback_fn = self._feedback_counters(feedback, counters, kwargs_callbacks)

        strategy = adaptive.build_strategy(
            strategy,
            adaptive.free_candidates(axis_positions) if free else axis_positions,
            exposure_def, exposure=exposure, strategy_options=strategy_options,
        )
        # a bs counter exists only if its module was imported; importing it
        # just to ask would pull in bsread (eco.detector), absent offline
        bs_module = sys.modules.get("eco.detector.bs_counter")
        has_bs_counter = bs_module is not None and any(
            isinstance(c, bs_module.BsStreamCounter) for c in counters
        )

        driver = adaptive.AdaptiveDriver(
            strategy, adjustables, axis_positions, feedback_fn, exposure_def,
            budget=budget, max_points=max_points, batch=batch, motion=motion,
            plot=plot,
            # a bs counter keys its 2-D grid bins on new grid cells: no
            # revisits (without a grid it bins per step)
            avoid_revisits=not free and len(adjustables) > 1
            and has_bs_counter,
            resolution=adaptive.axis_steps(axis_positions) if free else None,
            late_feedback=late_feedback,
        )
        steps = driver.initial_values()
        values = [v for v, _ in steps]
        pulses = [n for _, n in steps]

        gridspecs = None
        if len(adjustables) > 1 and not free:
            gridspecs = {
                "shape": [len(p) for p in axis_positions],
                "positions": axis_positions,
                "index_plan": [tuple(driver.grid_index(v)) for v in values],
                "grid_dimension_names": [get_eco_name(a) for a in adjustables],
            }

        s = StepScan(
            adjustables,
            values,
            counters=counters + [driver],  # last: reads the others' results
            Npulses=pulses,
            description=description,
            return_at_end=return_at_end,
            settling_time=settling_time,
            callbacks_start_scan=self.callbacks_start_scan,
            callbacks_start_step=self.callbacks_start_step,
            callbacks_end_step=self.callbacks_end_step,
            callbacks_end_scan=self.callbacks_end_scan,
            gridspecs=gridspecs,
            name="acquiring_scan",
            **kwargs_callbacks,
        )
        s.adaptive = driver

        self._set_acquiring_scan(s)
        if start_immediately:
            s.scan_all(step_info=step_info)

        return s

    def _feedback_counters(self, feedback, counters, kwargs_callbacks):
        """(counters, feedback function) of a scan steered by live data:
        the counters (default ones if none) converted, a feedback detector
        among them -- a monitored one joins the scan's one CounterValue --,
        and the feedback counter appended if it is a new one."""
        from eco.acquisition import adaptive
        from .counters import as_counters

        counters = list(counters or self._default_counters)
        source = feedback[0] if isinstance(feedback, tuple) else feedback
        if adaptive.is_detector_like(source) and not any(c is source for c in counters):
            counters.append(source)
        counters, counter_options = as_counters(
            counters, kwargs_callbacks.pop("counter_options", None) or []
        )
        kwargs_callbacks["counter_options"] = counter_options
        feedback_counter, feedback_fn = adaptive.resolve_feedback(feedback, counters)
        if feedback_counter is not None:
            counters.append(feedback_counter)
        return counters, feedback_fn

    def optimize(
        self,
        *axes,
        exposure_def=None,
        feedback=None,
        follow=None,
        limits=10,
        budget=None,
        max_points=None,
        repeats=3,
        pairs=True,
        max_step=4.0,
        cycles=4,
        check=5,
        restarts=1,
        plot=True,
        description="",
        counters=[],
        start_immediately=True,
        settling_time=0,
        step_info=None,
        queue=None,
        explore=False,
        explore_level=0.3,
        explore_tol=0.1,
        prior=None,
        state_file="auto",
        return_at_end="ask",
        find_steps=False,
        find_latency=False,
        latency_exposure=10,
        move_tolerance=0.1,
        **kwargs_callbacks,
    ):
        """Maximise a live signal over several adjustables, recorded as an
        ordinary step scan whose points are chosen while it runs. See
        docs/optimize.md and ``eco.acquisition.optimize``.

        axes: ``[adjustable, step]``, ``[adjustable, step, (low, high)]`` or
            ``[adjustable, step, low, high]``. `step` is a move that changes
            the signal clearly near the optimum (some 10 %); probes, line
            searches and limits are counted in it.
        exposure_def: exposure per point, in the unit of the first counter.
        feedback: the signal to maximise (as for ``adaptive_scan``).
        follow: ``{follower: {axis: coefficient, ...}}`` moves `follower`
            (not one of the axes) along: by coefficient x the axis' change,
            in follower units per axis unit. ``{axis: "calibrate"}``: an
            axis (e.g. a delay) whose best value depends on the others is
            calibrated from the measured model and from then on follows them
            with the coefficients found.
        limits: steps around the start allowed per axis (a number, or one
            per axis), intersected with the adjustables' own limits; an
            explicit range in an axis spec replaces it.
        budget, max_points: optional limits (time as for adaptive_scan); the
            optimisation also ends by itself. At the end the scan measures
            the best point again and stays there.
        repeats: measurements of each probe centre (noise estimate) and of
            the final best point.
        pairs: also probe axis pairs (couplings, calibration); False probes
            each axis alone.
        max_step: largest single move of a line search, in steps.
        cycles: line-search cycles per local optimisation.
        check: points measured after the optimisation where the model
            allows a clearly better maximum; one of them better restarts the
            local optimisation there (at most `restarts` times).
        explore: map the signal around the optimum after finding it, instead
            of the check: in a region shaped by the measured curvature (flat
            directions reach far), points where the model is most
            uncertain, the region widening once mapped, until the limits are
            covered or the budget is used up. True, or a time ("30min") as
            the budget.
        explore_level, explore_tol: the region holds the points where the
            model allows more than `explore_level` of the peak; it counts as
            mapped when the model's uncertainty there is below `explore_tol`
            of the signal.
        prior: a stored optimisation or map (its file, ``scan.optimizer``,
            ``scans.load_optimization(...)``): no probe of all pairs; the
            calibrated axes are searched alone, then follow with the stored
            coefficients, and line searches run along the stored
            directions. Axes may be given without step (``[adj]``): the
            stored one is used. "last": the newest stored one over the same
            axes (find_last), if any; with find_steps=True its steps replace
            the given ones and find_steps runs only if there is none.
        state_file: where data and model are written while it runs ("auto":
            next to the counters' data, the name is printed; None: nowhere).
            ``scans.load_optimization(file)`` reads it back.
        return_at_end: "ask" (default): the signal at the start and at the
            optimum is printed and plotted, then: a complete run is at the
            optimum and stays there unless answered "n" within 10 s; one
            that did not finish (Ctrl-C, an error, a stop) offers the
            optimum, the start or staying, and goes back to the start after
            10 s. True: always back to the start; False: never asks, stays.
            ``s.optimizer.move_to_start()`` (also on a loaded result) later.
        find_steps: each axis' step is only its order of magnitude: before
            optimising, axis by axis, the step is searched upwards (1-2-5
            per decade, up to 10^4 times the given one, or find_steps=<factor>)
            for a clear (~10 %) change, and the limits where the signal falls
            off; the run then uses those. An explicit range in an axis spec
            stays the outer bound.
        find_latency: time the signal's response to a move (True: along the
            first axis, or give the adjustable): a point 2 steps away
            measured `latency_exposure` times as long, its shots give dead
            time and time constant; the settling time is raised by dead time
            + 3 time constants. Needs a bs (shot-resolved) feedback.
        move_tolerance: a move that raises (a stage stopping just outside
            its deadband) is accepted when the axis ended within this
            fraction of its current step (default 0.1), else sent once more;
            {adjustable: amount} gives absolute amounts (followers too),
            (fraction, {...}) both. None: every failed move fails the step.
        """
        exposure_def = self._exposure_def(exposure_def, kwargs_callbacks, "optimize", True)
        queued = self._route_to_queue(
            queue,
            "optimize",
            axes,
            dict(
                exposure_def=exposure_def, feedback=feedback, follow=follow,
                limits=limits, budget=budget, max_points=max_points,
                repeats=repeats, pairs=pairs, max_step=max_step, cycles=cycles,
                check=check, restarts=restarts, plot=plot,
                description=description, counters=counters,
                start_immediately=start_immediately,
                settling_time=settling_time, step_info=step_info,
                explore=explore, explore_level=explore_level,
                explore_tol=explore_tol, prior=prior, state_file=state_file,
                return_at_end=return_at_end, find_steps=find_steps,
                find_latency=find_latency, latency_exposure=latency_exposure,
                **kwargs_callbacks,
            ),
        )
        if queued is not None:
            return queued

        from eco.acquisition import adaptive, optimize

        if explore is not True and explore is not False and explore is not None:
            # a time: the budget of the whole run
            if budget is None:
                budget = explore
            explore = True
        budget = adaptive.parse_duration(budget)
        if explore and budget is None and max_points is None:
            print("optimize: explore without budget= or max_points= runs until the region is mapped")
        if isinstance(prior, str) and prior == "last":
            from eco.elements.protocols import resolve_lazy

            names = [optimize._name(resolve_lazy(a[0] if isinstance(a, (list, tuple)) else a)) for a in axes]
            prior = optimize.find_last(names)
            if prior is None:
                print("optimize: prior='last': no stored optimisation of these axes"
                      + ("; finding the steps" if find_steps else "; starting without"))
            else:
                print(f"optimize: prior='last': {prior}")
                if find_steps:
                    # what find_steps would find is in the prior: its steps
                    find_steps = False
                    axes = [[a[0], None, *a[2:]] if isinstance(a, (list, tuple)) else [a] for a in axes]
        prior_state = optimize.read_state(prior) if prior is not None else None
        if find_steps and prior_state is not None:
            raise ValueError("optimize: find_steps and prior= exclude each other (the prior has its steps)")
        if find_steps:
            # the search range, in given steps (an explicit range stays the bound)
            limits = 1e4 if find_steps is True else float(find_steps)
        setup = optimize.parse_setup(axes, follow=follow, limits=limits, prior=prior_state)
        latency_axis = None
        if find_latency is True:
            latency_axis = 0
        elif find_latency not in (False, None):
            latency_axis = next(
                (i for i, a in enumerate(setup.adjustables[: len(setup.names)]) if a is resolve_lazy(find_latency)),
                None,
            )
            if latency_axis is None:
                raise ValueError("optimize: find_latency: give True or one of the axes")
        counters, feedback_fn = self._feedback_counters(feedback, counters, kwargs_callbacks)
        strategy = optimize.Optimizer(
            setup.start, setup.steps, setup.bounds, names=setup.names,
            follower_names=setup.follower_names,
            followers=setup.followers, calibrate=setup.calibrate,
            exposure=exposure_def, repeats=repeats, pairs=pairs,
            max_step=max_step, cycles=cycles, check=check, restarts=restarts,
            explore=bool(explore), explore_level=explore_level,
            explore_tol=explore_tol, prior=prior_state,
            find_steps=bool(find_steps), find_latency=latency_axis,
            latency_exposure=latency_exposure,
        )
        driver = optimize.OptimizeDriver(
            strategy, setup.adjustables, feedback_fn, exposure_def,
            budget=budget, max_points=max_points, plot=plot,
            state_file=state_file, description=description,
            return_at_end=return_at_end,
        )
        steps = driver.initial_values()

        s = StepScan(
            setup.adjustables,
            [v for v, _ in steps],
            counters=counters + [driver],  # last: reads the others' results
            Npulses=[n for _, n in steps],
            description=description,
            return_at_end="handled",  # the driver asks (OptimizeDriver._end_question)
            settling_time=settling_time,
            callbacks_start_scan=self.callbacks_start_scan,
            callbacks_start_step=self.callbacks_start_step,
            callbacks_end_step=self.callbacks_end_step,
            callbacks_end_scan=self.callbacks_end_scan,
            name="acquiring_scan",
            move_tolerance=driver.move_tolerance(move_tolerance),
            **kwargs_callbacks,
        )
        s.adaptive = s.optimizer = driver

        self._set_acquiring_scan(s)
        if start_immediately:
            s.scan_all(step_info=step_info)

        return s

    def load_optimization(self, source, adjustables=None):
        """A stored optimisation or map (``scans.optimize``, also with
        explore=): its state file -- printed at the end of the scan -- or a
        DAQ run's scan_info json. The result has summary(), landscape(),
        predict({...}), points(...), best(), move_to(...); pass it as
        ``prior=`` to re-optimise quickly. See docs/optimize.md."""
        from eco.acquisition import optimize

        return optimize.load(source, adjustables=adjustables)

    def flyscan_test(
        self,
        adjustable,
        start_pos,
        end_pos,
        counters=[],
        description="",
        settling_time=0.1,
        plot=True,
    ):
        """EXPERIMENTAL continuous ("fly") scan -- a proof of concept, not
        integrated into StepScan (see the field-survey artifact's §4.2/§5
        and ESRF BLISS's AcquisitionChain, whose continuous-scan support
        being just a different trigger node in the *same* engine rather
        than a separate scan-type class is the direction this points
        towards). Moves `adjustable` to `start_pos`, starts continuous
        monitoring on one counter, moves once, continuously, to `end_pos`
        (no step/settle/count loop), stops monitoring, and plots what
        streamed in during the move.

        Only supports a single ``CounterValue``-shaped counter (one that
        has ``start_monitoring()``/``stop_monitoring()``, exactly the
        machinery ``eco.acquisition.counters.CounterValue`` already uses
        for its own step scans -- confirmed live this session via a
        `scans.dscan()`'s `scan.monitor_scan_arrays`). Multiple counters
        would need `start_monitoring`'s scan.monitors bookkeeping to merge
        instead of overwrite, which it doesn't do today -- left for when
        this graduates past "test implementation."
        """
        if not counters:
            counters = self._default_counters
        if not counters:
            raise ValueError("flyscan_test needs at least one counter")
        counter = counters[0]
        if len(counters) > 1:
            print(
                f"flyscan_test only supports one counter for now, using {getattr(counter, 'name', counter)!r}"
            )
        if not (hasattr(counter, "start_monitoring") and hasattr(counter, "stop_monitoring")):
            raise TypeError(
                f"{getattr(counter, 'name', counter)!r} has no start_monitoring()/"
                "stop_monitoring() -- flyscan_test only supports CounterValue-shaped "
                "counters today"
            )

        class _FlyScanContext:
            pass

        ctx = _FlyScanContext()
        ctx.adjustables = [adjustable]
        ctx.timestamp_intervals = []
        ctx._description = description
        adj_name = getattr(adjustable, "name", repr(adjustable))
        ctx.scan_info = {"scan_parameters": {"name": [adj_name]}}

        print(f"flyscan_test: moving {adj_name} to start position {start_pos}")
        adjustable.set_target_value(start_pos).wait()
        sleep(settling_time)

        counter.start_monitoring(scan=ctx)
        t0 = time()
        print(f"flyscan_test: continuous move {adj_name}: {start_pos} -> {end_pos}")
        adjustable.set_target_value(end_pos).wait()
        t1 = time()
        ctx.timestamp_intervals.append((t0, t1))
        counter.stop_monitoring(scan=ctx)

        from escape import ArrayTimestamps

        # escape's ArrayTimestamps wants exactly one parameter value per
        # timestamp_interval -- there's one interval here (the whole
        # continuous move), so one value, not [start_pos, end_pos]. The
        # position is continuously varying *within* that interval; using
        # start_pos as its single nominal value is a placeholder -- per-
        # pulse interpolated position (from the move's own timing) would
        # be the real fix, left for when this is more than a test.
        parameter = {adj_name: {"values": [start_pos]}}
        # numpy arrays, not the monitors' growing lists: escape >= 0.2.13's
        # ArrayTimestamps keeps `data` as passed and its h5 storage only
        # writes numpy/dask data (see CounterValue.create_arrays)
        ctx.monitor_scan_arrays = {
            monname: ArrayTimestamps(
                data=as_numeric_array(list(mon.data["values"])),
                timestamps=np.asarray(list(mon.data["timestamps"])),
                timestamp_intervals=ctx.timestamp_intervals,
                parameter=parameter,
                name=monname,
            )
            for monname, mon in ctx.monitors.items()
        }

        if plot:
            import matplotlib.pyplot as plt

            plt.close("flyscan_test")
            names = list(ctx.monitor_scan_arrays.keys())
            fig, axs = plt.subplots(len(names), 1, sharex=True, num="flyscan_test")
            if len(names) == 1:
                axs = [axs]
            for ax, monname in zip(axs, names):
                arr = ctx.monitor_scan_arrays[monname]
                ax.plot(arr.timestamps, arr.data, ".-")
                ax.set_ylabel(monname)
            axs[-1].set_xlabel("time (s)")
            plt.show(block=False)
            ctx.fig = fig

        return ctx


class RunFilenameGenerator:
    def __init__(self, path, prefix="run", Ndigits=4, separator="_", suffix="json"):
        self.separator = separator
        self.prefix = prefix
        self.Ndigits = Ndigits
        self.path = Path(path)
        self.suffix = suffix

    def get_existing_runnumbers(self):
        fl = self.path.glob(
            self.prefix + self.Ndigits * "[0-9]" + self.separator + "*." + self.suffix
        )
        fl = [tf for tf in fl if tf.is_file()]
        runnos = [
            int(tf.name.split(self.prefix)[1].split(self.separator)[0]) for tf in fl
        ]
        return runnos

    def get_run_info_file(self, runno):
        fl = self.path.glob(
            self.prefix
            + f"{runno:0{self.Ndigits}d}"
            + self.separator
            + "*."
            + self.suffix
        )
        fl = [tf for tf in fl if tf.is_file()]
        if len(fl) > 1:
            raise Exception(
                f"Found multiple files in {self.path} with run number {runno}"
            )
        return fl[0]

    def get_nextrun_number(self):
        runnos = self.get_existing_runnumbers()
        if runnos:
            return max(runnos) + 1
        else:
            return 0

    def get_nextrun_filename(self, name):
        runnos = self.get_existing_runnumbers()
        if runnos:
            runno = max(runnos) + 1
        else:
            runno = 0
        return (
            self.prefix
            + "{{:0{:d}d}}".format(self.Ndigits).format(runno)
            + self.separator
            + name
            + "."
            + self.suffix
        )


def interpret_step_specification(spec):
    """Create a list of step positions from a specification.

    Args:
        spec (tuple/list): interable of different format:
            - 3 numbers: start, end, N_intervals or interval size (int or float)
            - 1 iterable of positions
            - anchor positions with linear or logarithmic filled spaces.
              i.e. odd number of elements, where every second element is an iterable ('lin',<float size or int intervals>), interpreted as lin-log intervals

    Returns:
        array: array of positions
    """
    # normal linear scan
    if len(spec) == 3 and all(isinstance(ta, Number) for ta in spec):
        start_pos, end_pos, N_intervals = spec
        if type(N_intervals) is float:
            print("Interval size defined as float, interpreting as interval size.")
            positions = np.arange(start_pos, end_pos + N_intervals, N_intervals)
        elif type(N_intervals) is int:
            print("Interval size defined as int, interpreting as number of intervals.")
            positions = np.linspace(start_pos, end_pos, N_intervals + 1)
        return positions
    elif len(spec) == 1 and np.iterable(spec[0]):
        if type(spec[0]) is str:
            raise Exception(
                "Step position specification is a string, interpreting as position list!"
            )
        positions = spec[0]
        return positions
    elif len(spec) % 2 and all([np.iterable(ts) for ts in spec[1::2]]):
        return linlog_intervals(*spec)
    else:
        raise Exception(
            "Step position specification is not understood, should be 3 numbers or a list of positions."
        )
