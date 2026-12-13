"""Command execution -- the port of pshell's script context.

pshell let a client POST an arbitrary Jython statement and ran it against a
namespace containing the device pool and every function the startup scripts had
defined. eco's robot client depends on exactly that: it sends strings like
``robot.general_motion(**{'gamma': 20})`` and ``gamma.moveAsync(20.0)``, so the
capability has to survive the port.

What it looks like here:

* One :class:`CommandExecutor` owning a *foreground* slot and a small
  background pool. A statement ending in ``&`` goes to the background pool and
  leaves the server READY; anything else takes the foreground slot and puts the
  server in BUSY, which is precisely the gate eco's client polls before issuing
  a move.
* Commands get integer ids, and results are retrievable by id until they
  expire -- the ``/result/<id>`` contract.
* Aborting is cooperative. Java's ``Thread.interrupt()`` has no Python
  equivalent, so ``:abort`` fires a :class:`CancellationToken` that every
  protocol round trip and every wait loop in the driver checks. Worst-case
  latency is one controller timeout (1 s by default).

.. warning::
   ``/eval`` is remote code execution by design, exactly as pshell's was. The
   namespace below is restricted (no ``__import__``, no ``open``, no file or
   network builtins) which raises the bar but is **not** a security boundary --
   anything reachable from ``robot`` can move a two-tonne arm. Bind the server
   to a trusted network, as the pshell one was.
"""

from __future__ import annotations

import itertools
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from ..robots.protocol import Cancelled, CancellationToken

logger = logging.getLogger(__name__)

#: Builtins reachable from an evaluated statement. Deliberately short: enough
#: for the dict/list/number manipulation clients actually send, nothing that
#: opens a file, imports a module or spawns a process.
SAFE_BUILTINS = {
    name: __builtins__[name] if isinstance(__builtins__, dict)
    else getattr(__builtins__, name)
    for name in (
        "abs", "all", "any", "bool", "callable", "dict", "divmod",
        "enumerate", "filter",
        "float", "format", "frozenset", "hash", "int",
        "hasattr", "isinstance", "issubclass", "iter", "len", "list", "map",
        "max", "min",
        "next", "print", "range", "repr", "reversed", "round", "set", "slice",
        "sorted", "str", "sum", "tuple", "type", "zip",
        "True", "False", "None", "Exception", "ValueError", "TypeError",
    )
    if (name in __builtins__ if isinstance(__builtins__, dict)
        else hasattr(__builtins__, name))
}

class StatementRefused(Exception):
    """An /eval statement that could change the server's state behind its
    methods (and so behind their checks, such as the override password)."""


def check_statement(statement):
    """Refuse what no client needs and what would bypass the robot's own
    methods: access to ``_private``/``__dunder__`` attributes, assigning to
    or deleting an attribute or item, and string-based attribute access
    (``getattr`` is not offered). eco's clients send only calls and
    expressions (``robot.general_motion(...)``, ``gamma.moveAsync(20.0)``).

    Not a sandbox -- /eval stays remote code execution against the robot's
    public methods -- but it keeps state such as the override flag behind
    the methods that check it.
    """
    import ast

    try:
        tree = ast.parse(statement, mode="exec")
    except SyntaxError:
        return  # compile() reports it as before
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise StatementRefused(
                f"access to '{node.attr}' is not allowed over /eval")
        targets = ()
        if isinstance(node, (ast.Assign, ast.Delete)):
            targets = node.targets
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = (node.target,)
        for target in targets:
            for sub in ast.walk(target):
                if isinstance(sub, (ast.Attribute, ast.Subscript)):
                    raise StatementRefused(
                        "assigning to attributes or items is not allowed over "
                        "/eval; use the robot's methods")
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise StatementRefused(f"'{node.id}' is not allowed over /eval")


STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_ABORTED = "aborted"

#: How long abort() waits for the cancelled command to unwind before it lifts
#: the cancellation again. A command notices within one controller round trip
#: (the link timeout, 1 s by default).
ABORT_GRACE = 5.0


class CommandResult:
    __slots__ = ("id", "statement", "background", "status", "value",
                 "exception", "started", "finished")

    def __init__(self, command_id, statement, background):
        self.id = command_id
        self.statement = statement
        self.background = background
        self.status = STATUS_RUNNING
        self.value = None
        self.exception = None
        self.started = time.time()
        self.finished = None

    def to_dict(self):
        return {
            "id": self.id,
            "status": self.status,
            # Field names are the pshell ones; eco reads exactly these.
            "return": self.value,
            "exception": self.exception,
            "statement": self.statement,
            "background": self.background,
            "started": self.started,
            "finished": self.finished,
        }


class CommandExecutor:
    """Runs statements against a namespace, one foreground at a time."""

    def __init__(self, namespace, cancellation: CancellationToken,
                 max_background=8, time_to_live=600.0,
                 on_state_change=None):
        self.namespace = namespace
        self.cancellation = cancellation
        self.time_to_live = time_to_live
        self._on_state_change = on_state_change
        self._ids = itertools.count(1)
        self._results = {}
        self._lock = threading.Lock()
        self._foreground = None          # CommandResult currently in front
        self._foreground_lock = threading.Lock()
        self._pool = ThreadPoolExecutor(
            max_workers=max_background + 1, thread_name_prefix="robot-cmd"
        )

    # ------------------------------------------------------------- state

    @property
    def busy(self) -> bool:
        return self._foreground is not None

    def _set_foreground(self, result):
        self._foreground = result
        if self._on_state_change:
            self._on_state_change("Busy" if result is not None else "Ready")

    # --------------------------------------------------------- submission

    @staticmethod
    def parse(statement):
        """Split off pshell's trailing ``&`` background marker."""
        statement = statement.strip()
        background = statement.endswith("&")
        if background:
            statement = statement[:-1].strip()
        return statement, background

    def submit(self, statement) -> CommandResult:
        """Start a statement; returns immediately with a RUNNING result."""
        code, background = self.parse(statement)
        result = CommandResult(next(self._ids), code, background)
        with self._lock:
            self._results[result.id] = result
            self._expire_locked()

        if not background:
            # Refuse to queue behind a running foreground command: pshell's
            # context was single-threaded in front, and eco's client relies on
            # BUSY meaning "your command would not run now".
            with self._foreground_lock:
                if self._foreground is not None:
                    result.status = STATUS_FAILED
                    result.exception = (
                        f"server is busy with command {self._foreground.id}: "
                        f"{self._foreground.statement!r}"
                    )
                    result.finished = time.time()
                    return result
                # Clear a stale cancellation before the command becomes
                # abortable, never after: an abort that arrives before the
                # pool thread starts must still cancel it.
                self.cancellation.reset()
                self._set_foreground(result)

        self._pool.submit(self._run, result)
        return result

    def _run(self, result):
        try:
            result.value = self.evaluate(result.statement)
            result.status = STATUS_COMPLETED
        except Cancelled as exc:
            result.status = STATUS_ABORTED
            result.exception = str(exc) or "aborted"
            logger.info("command %d aborted: %s", result.id, result.statement)
        except BaseException as exc:
            result.status = STATUS_FAILED
            result.exception = f"{type(exc).__name__}: {exc}"
            logger.exception("command %d failed: %s", result.id, result.statement)
        finally:
            result.finished = time.time()
            if not result.background:
                with self._foreground_lock:
                    if self._foreground is result:
                        self._set_foreground(None)

    def evaluate(self, statement):
        """Evaluate as an expression, falling back to exec for statements."""
        check_statement(statement)
        globals_ = {"__builtins__": SAFE_BUILTINS}
        try:
            compiled = compile(statement, "<eval>", "eval")
        except SyntaxError:
            exec(compile(statement, "<exec>", "exec"), globals_, self.namespace)
            return None
        return eval(compiled, globals_, self.namespace)

    def run_sync(self, statement, timeout=None):
        """Submit and wait. Used by the blocking ``/eval`` endpoint."""
        result = self.submit(statement)
        start = time.time()
        while result.status == STATUS_RUNNING:
            if timeout is not None and (time.time() - start) > timeout:
                raise TimeoutError(
                    f"command {result.id} still running after {timeout} s"
                )
            time.sleep(0.01)
        return result

    # ------------------------------------------------------------ control

    def abort(self, command_id=None):
        """Cancel the foreground command (or a specific one, if running)."""
        target = self._foreground
        if command_id is not None:
            target = self._results.get(int(command_id))
        if target is None or target.status != STATUS_RUNNING:
            return False
        self._cancel([target])
        return True

    def abort_all(self):
        """Cancel every running command, foreground and background.

        Returns the ids of the commands that were running.
        """
        with self._lock:
            targets = [r for r in self._results.values()
                       if r.status == STATUS_RUNNING]
        if targets:
            self._cancel(targets)
        return [t.id for t in targets]

    def _cancel(self, targets):
        for target in targets:
            logger.warning("aborting command %d: %s", target.id,
                           target.statement)
        # There is one cancellation token, shared with the driver's link, so an
        # abort stops whichever command is currently touching the controller.
        self.cancellation.cancel()
        # Lift it again once the commands have unwound. Left set, it would fail
        # every later link call -- the poller, background reads, and the very
        # stopMove() a caller sends next to halt the arm.
        deadline = time.time() + ABORT_GRACE
        while (any(t.status == STATUS_RUNNING for t in targets)
               and time.time() < deadline):
            time.sleep(0.01)
        for target in targets:
            if target.status == STATUS_RUNNING:
                logger.error("command %d still running %.0f s after abort",
                             target.id, ABORT_GRACE)
        self.cancellation.reset()

    def clear_cancellation(self):
        self.cancellation.reset()

    # ------------------------------------------------------------ results

    def get(self, command_id):
        with self._lock:
            return self._results.get(int(command_id))

    def _expire_locked(self):
        cutoff = time.time() - self.time_to_live
        stale = [
            cid for cid, r in self._results.items()
            if r.finished is not None and r.finished < cutoff
        ]
        for cid in stale:
            del self._results[cid]

    def snapshot(self):
        with self._lock:
            return [r.to_dict() for r in self._results.values()]

    def shutdown(self):
        self._pool.shutdown(wait=False, cancel_futures=True)


def _numpy_scalar_types():
    """``np.float64`` & co. -- only the scalar types, not numpy itself.

    eco clients write arguments with repr(), and numpy 2 writes a numpy
    scalar as ``np.float64(20.0)``. Those constructors are all such a
    statement needs; the whole module would also bring file I/O
    (``np.load``, ``np.loadtxt``) into reach of every evaluated statement.
    """
    import types

    import numpy

    names = ("float16", "float32", "float64", "longdouble", "int8", "int16",
             "int32", "int64", "uint8", "uint16", "uint32", "uint64", "bool_",
             "bool", "str_")
    return types.SimpleNamespace(**{n: getattr(numpy, n) for n in names
                                    if hasattr(numpy, n)})


_NUMPY_SCALARS = _numpy_scalar_types()


def build_namespace(robot):
    """The names an evaluated statement can see.

    Mirrors what the pshell startup scripts put in scope: the robot device,
    every pseudo-motor under its bare axis name (``gamma``, ``j3``, ``z_lin``,
    ...), and the high-level motion functions from ``script/motion/*.py``.
    """
    namespace = {"robot": robot, "np": _NUMPY_SCALARS, "numpy": _NUMPY_SCALARS}
    namespace.update(robot.motors)
    namespace.update(_motion_functions(robot))
    return namespace


def _motion_functions(robot):
    """Ports of ``script/motion/tools.py``."""

    def is_manual_mode():
        return robot.working_mode == "manual"

    def release_safety():
        """Deployment hook; the pshell version was an intentional no-op."""

    def system_check(robot_move=True):
        """Deployment hook; the pshell version was an intentional no-op."""

    def enable_motion():
        """Check safety and power the arm, unless the operator holds it."""
        release_safety()
        system_check(robot_move=True)
        if not is_manual_mode():
            if robot.state.value not in ("Ready", "Busy", "Paused"):
                raise RuntimeError(
                    f"cannot enable power: robot state is {robot.state}"
                )
            robot.enable()

    def wait_end_of_move():
        robot.update()
        while (not robot.settled) or (not robot.empty) or (not robot.is_ready()):
            robot.cancellation.raise_if_cancelled()
            time.sleep(0.01)

    return {
        "is_manual_mode": is_manual_mode,
        "release_safety": release_safety,
        "system_check": system_check,
        "enable_motion": enable_motion,
        "wait_end_of_move": wait_end_of_move,
    }
