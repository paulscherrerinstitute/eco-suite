"""eco.ei_wait -- something to look at while %ei waits for the model.

A spinner with what %ei is doing ("updating the index", "searching",
"asking <model>") and the seconds waited, from the moment the question is
asked, with one of the small animations below on top (config
"wait_animations": the share of questions that get one, default all),
picked at random and never the same twice in a row. Drawn in place under the question and
erased as soon as the answer starts, only in a real terminal; messages
printed meanwhile go through paused().
"""

import contextlib
import re

import math
import random
import sys
import threading
import time

# -- the animations: (name, seconds per frame, frames) ---------------------------------


def _chicken_and_egg():
    head, body = "     __", "    ( ._> /"
    frames = [
        ("<(o )___", "", " `---'", "_/  \\_      "),
        ("<(O )___", "hmm...", " `---'", "_/  \\_      "),
        ("<(>< )___", "nnngh!", " `---'", "_/  \\_      "),
        ("<(>< )___", "NNNGH!!", " `-o-'", "_/  \\_      "),
        ("<(^ )___", "POP!", " `---'", "_/()\\_      "),
        ("<(^ )___", "bawk bawk!", " `---'", "_/  \\_   () "),
        ("<(o )___", "", " `---'", "_/  \\_   (/)"),
        ("<(O )___", "", " `---'", "_/  \\_   <')"),
        ("<(O )___", "so who came first?", " `---'", "_/  \\_   <')"),
    ]
    out = []
    for face, says, belly, feet in frames:
        out.append("\n".join([head, f"   {face:<10} {says}", body, f"    {belly}", f"    {feet}"]))
    return out


def _undulator(width=30):
    top = "   " + "N S " * (width // 4)
    bottom = "   " + "S N " * (width // 4)
    frames = []
    for x in range(0, width - 2, 2):
        upper = (x // 2) % 2 == 0
        path = "." * x + "o"
        rows = [top, "   " + (path if upper else " " * len(path)), "   " + (" " * len(path) if upper else path), bottom]
        frames.append("\n".join(rows))
    for n in range(1, 6):
        frames.append("\n".join([top, "   " + "." * (width - 2) + " " + "~" * n + ">", "", bottom]))
    frames.append("\n".join([top, "   " + "." * (width - 2) + " ~~~~~> X-rays!", "", bottom]))
    frames.append("\n".join([top, "   " + "." * (width - 2) + " ~~~~~> lasing :)", "", bottom]))
    return frames


def _coffee():
    cup = ["  .--------.", "  |{}|]", "  |{}|]", "  |{}|]", "  `--------'"]
    steam = ["", "    (  )", "     )(", "    (  )"]
    frames = []
    for level in range(0, 4):
        rows = ["        " if 3 - i > level else "~~~~~~~~" for i in range(3)]
        frames.append("\n".join(["", "", cup[0], cup[1].format(rows[0]), cup[2].format(rows[1]), cup[3].format(rows[2]), cup[4]]))
    for i in range(4):
        full = cup[1].format("~~~~~~~~")
        frames.append("\n".join([steam[i % 4], steam[(i + 1) % 4], cup[0], full, cup[2].format("~~~~~~~~"),
                                 cup[3].format("~~~~~~~~"), cup[4] + ("  coffee while it thinks" if i >= 2 else "")]))
    return frames


def _laser_cat(width=36):
    cat = [" /\\_/\\ ", "( o.o )", " > ^ < "]
    pounce = [" /\\_/\\ ", "( ^.^ )", " />*<\\ "]
    dots = [28, 6, 31, 15, 2, 24]
    frames, x = [], 0
    for dot in dots:
        while abs(x - dot) > 2:
            x += 3 if dot > x else -3
            floor = [" "] * (width + 8)
            floor[dot + 3] = "*"
            frames.append("\n".join([" " * x + c for c in cat] + ["".join(floor).rstrip()]))
        frames.append("\n".join([" " * x + c for c in pounce] + ["  " + " " * x + "got it!"]))
    return frames


def _peak_scan(points=24, height=6):
    noise = [0.0, 0.1, -0.05, 0.05, 0.12, -0.1, 0.0, 0.08]
    ys = [round(max(0.0, math.exp(-((i - 15) / 3.0) ** 2) + noise[i % len(noise)] * 0.6) * (height - 1)) for i in range(points)]
    frames = []
    for n in range(1, points + 1):
        rows = []
        for level in range(height - 1, -1, -1):
            rows.append(" |" + "".join("*" if y == level else " " for y in ys[:n]))
        rows.append(" +" + "-" * points)
        label = " scans.ascan(answer, ...)" if n < points else " peak found! ->"
        frames.append("\n".join(rows + [label + f"  step {n}/{points}"]))
    frames += [frames[-1]] * 3
    return frames



def _pump_probe(width=30):
    """A pump and a delayed probe pulse meet in the sample; the delay is scanned."""
    frames = []
    for delay in (6, 4, 2, 0):
        for x in range(0, width + 1, 3):
            pump = " " * min(x, width) + "~~>" if x <= width else ""
            px = x - delay
            probe = " " * max(px, 0) + "->" if px >= 0 else ""
            frames.append("\n".join([
                f"pump  {pump:<{width + 3}}|#|",
                f"probe {probe:<{width + 3}}|#|",
                f"      delay {delay * 25:>3} fs",
            ]))
        frames.append("\n".join([
            f"pump  {'':<{width + 3}}|*|" + ("  pump only..." if delay else ""),
            f"probe {'':<{width + 3}}|*|" + ("" if delay else "  time zero!"),
            f"      delay {delay * 25:>3} fs",
        ]))
    return frames + frames[-1:] * 3


def _robot_arm():
    """The detector robot swings its arm around the sample."""
    poses = [
        ["            [D]", "             |", "             o", "            /", "   *       o", "         [===]"],
        ["        [D]-o", "             \\", "              o", "             /", "   *        o", "          [===]"],
        ["", "   [D]--o", "         \\", "          o--o", "   *         |", "           [===]"],
        ["", "", "  [D]--o--o", "           \\", "   *        o", "          [===]"],
        ["", "   [D]--o", "         \\", "          o--o", "   *         |", "           [===]"],
        ["        [D]-o", "             \\", "              o", "             /", "   *        o", "          [===]"],
    ]
    frames = ["\n".join(p + [""]) for p in poses]
    return frames + ["\n".join(poses[0] + ["   gamma, delta, check -- no singularity"])] * 3


def _debye_scherrer(rows=9, cols=35):
    """Powder rings grow on the detector, one after the other."""
    cy, cx = rows // 2, cols // 2
    frames = []
    radii = []
    for r in (1.6, 2.9, 4.2):
        for grow in (0.3, 0.6, 1.0):
            shown = radii + [r * grow]
            lines = []
            for y in range(rows):
                line = ""
                for x in range(cols):
                    d = (((x - cx) / 2.0) ** 2 + (y - cy) ** 2) ** 0.5
                    line += "o" if x == cx and y == cy else ("." if any(abs(d - q) < 0.3 for q in shown) else " ")
                lines.append(line.rstrip())
            frames.append("\n".join(lines + [""]))
        radii.append(r)
    frames.append(frames[-1].rsplit("\n", 1)[0] + "\n   LaB6, 3 rings: calibrated")
    return frames + frames[-1:] * 2


def _queue_belt(width=28):
    """Tasks ride a conveyor into the DAQ, one after another."""
    frames = []
    tasks = ["[#1]", "[#2]", "[#3]"]
    for t in range(0, width + 3 * 7, 2):
        belt = [" "] * (width + 4)
        for i, task in enumerate(tasks):
            x = t - i * 7
            for j, ch in enumerate(task):
                if 0 <= x + j < width:
                    belt[x + j] = ch
        done = sum(1 for i in range(len(tasks)) if t - i * 7 >= width)
        frames.append("\n".join([
            "".join(belt[:width]) + " |DAQ|",
            "=" * width + " |___|",
            f" %queue: {done}/{len(tasks)} done",
        ]))
    return frames


def _bragg(depth=5):
    """X-rays come in, reflect off the lattice planes and leave at the same angle."""
    lattice = ["   . . . . . . . . . . . . .", "    . . . . . . . . . . . ."]
    hit = 6 + depth - 1  # column where the beam meets the top plane
    frames = []
    for step in range(1, 2 * depth + 1):
        rows = []
        for i in range(depth):
            row = [" "] * (hit + depth + 2)
            if step > i:  # incoming, top to bottom
                row[6 + i] = "\\"
            if step > depth and depth - 1 - i < step - depth:  # outgoing, bottom to top
                row[hit + 1 + (depth - 1 - i)] = "/"
            rows.append("".join(row).rstrip())
        frames.append("\n".join(rows + lattice + [""]))
    frames.append("\n".join(frames[-1].split("\n")[:-1] + ["   2 d sin(theta) = n lambda"]))
    return frames + frames[-1:] * 3


ANIMATIONS = {
    "chicken and egg": (0.7, _chicken_and_egg()),
    "undulator": (0.15, _undulator()),
    "coffee": (0.6, _coffee()),
    "laser cat": (0.18, _laser_cat()),
    "peak scan": (0.2, _peak_scan()),
    "pump probe": (0.12, _pump_probe()),
    "robot arm": (0.45, _robot_arm()),
    "debye-scherrer": (0.35, _debye_scherrer()),
    "queue belt": (0.15, _queue_belt()),
    "bragg": (0.4, _bragg()),
}

def width(name):
    """Columns the widest frame of an animation needs."""
    return max(len(line) for frame in ANIMATIONS[name][1] for line in frame.split("\n"))


SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

_last_animation = None


def pick(share, rng=random):
    """Name of the animation for this question, or None (the spinner):
    with probability `share`, at random, not the previous one again."""
    global _last_animation
    if not share or rng.random() >= share:
        return None
    names = [n for n in ANIMATIONS if n != _last_animation] or list(ANIMATIONS)
    _last_animation = rng.choice(names)
    return _last_animation


# -- drawing ------------------------------------------------------------------------


class Waiting:
    """Draws the spinner or an animation on `out` from a thread until
    stop(); stop() erases it. Thread-safe: stop() waits for a frame being
    drawn, so the answer never lands in the middle of one."""

    def __init__(self, out, label="", animation=None):
        self.out = out
        self.label = label  # may be changed while it runs
        self.animation = animation
        self.preview = []  # lines shown under the status, e.g. the answer being written
        self.hint = ""  # a dim line under the status, e.g. what Ctrl-C does
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._height = 0  # lines of the frame on screen
        self._thread = None

    def start(self):
        import shutil

        self._t0 = time.time()
        if self.animation and shutil.get_terminal_size().columns <= width(self.animation):
            self.animation = None  # wrapped lines could not be erased
        self._thread = threading.Thread(target=self._run, name="ei-wait", daemon=True)
        self._thread.start()
        return self

    def _frames(self):
        import shutil

        delay, frames = ANIMATIONS[self.animation] if self.animation else (0.1, [""])
        tick, i, shown = 0.1, 0, 0.0
        while True:
            elapsed = time.time() - self._t0
            art = frames[int(elapsed / delay) % len(frames)] if self.animation else ""
            lines = (art.split("\n") if art else []) + [f"{SPINNER[i % len(SPINNER)]} {self.label} {elapsed:.0f} s"]
            preview = list(self.preview)
            lines += [f"  | {line}" for line in preview]
            # a wrapped line could not be erased: cut every line to the width
            columns = shutil.get_terminal_size().columns - 1
            lines = [line[:columns] for line in lines]
            if self.hint:
                lines.append(f"\x1b[2m  {self.hint[:columns - 2]}\x1b[0m")  # dim; escapes don't take columns
            yield "\n".join(lines), tick
            i += 1

    @contextlib.contextmanager
    def paused(self):
        """Erase it while the block prints something (or asks), then draw
        it again below."""
        with self._lock:
            if self._height:
                self.out.write((f"\x1b[{self._height - 1}A" if self._height > 1 else "") + "\r\x1b[J\x1b[?25h")
                self.out.flush()
                self._height = 0
            yield

    def _run(self):
        for frame, delay in self._frames():
            with self._lock:
                if self._stop.is_set():
                    return
                self._draw(frame)
            if self._stop.wait(delay):
                return

    def _draw(self, frame):
        lines = frame.split("\n")
        # back to the frame's first line, clear to the end of the screen
        erase = (f"\x1b[{self._height - 1}A" if self._height > 1 else "") + "\r\x1b[J"
        self.out.write(("\x1b[?25l" if not self._height else erase) + "\n".join(lines))
        self.out.flush()
        self._height = len(lines)

    def stop(self):
        with self._lock:
            if self._stop.is_set():
                return
            self._stop.set()
            if self._height:
                self.out.write((f"\x1b[{self._height - 1}A" if self._height > 1 else "") + "\r\x1b[J\x1b[?25h")
                self.out.flush()
                self._height = 0


def in_terminal(out=None):
    """True when drawing in place works: an interactive terminal, not a
    notebook, qtconsole or a captured stream."""
    import os

    out = out or sys.stdout
    if os.environ.get("TERM", "dumb") == "dumb" or "ipykernel" in type(out).__module__:
        return False
    try:
        return out.isatty() and sys.__stdout__.isatty()
    except (AttributeError, ValueError):
        return False


# -- the answer, as it is written ------------------------------------------------------


class StreamPrinter:
    """Writes the answer to the terminal as it streams in, in full (no
    preview box), and styles each line once it is complete: headings,
    **bold**, `code`, bullets and code blocks. The raw text of the line
    being written is shown at once; at its end the line is redrawn styled.
    `rows` counts the terminal rows written, so the whole answer can be
    erased and shown again rendered (glow) when it still fits on screen.
    `clean` turns False when something else was printed in between."""

    def __init__(self, out, columns=None, style=True):
        import shutil

        self.out = out
        self.columns = columns or (lambda: shutil.get_terminal_size().columns)
        self.style = style
        self.line = ""
        self.code = False
        self.rows = 0
        self.clean = True
        self.started = False

    def write(self, text):
        if not text:
            return
        self.started = True
        parts = text.split("\n")
        for i, part in enumerate(parts):
            if part:
                self.out.write(part)
                self.line += part
            if i < len(parts) - 1:
                self._end_line()
        self.out.flush()

    def finish(self):
        """End the last line (if any)."""
        if self.line:
            self._end_line()
            self.out.flush()

    def _end_line(self):
        raw, self.line = self.line, ""
        n = rows_of(raw, self.columns())
        styled = style_line(raw, self) if self.style else raw
        if styled != raw:
            self.out.write((f"\x1b[{n - 1}A" if n > 1 else "") + "\r\x1b[J" + styled)
        self.out.write("\n")
        self.rows += n

    def erase(self):
        """Take everything written so far off the screen (True), if it is
        all still there: nothing else printed and fewer rows than the screen."""
        import shutil

        self.finish()
        if not self.clean or not self.rows or self.rows >= shutil.get_terminal_size().lines - 1:
            return False
        self.out.write(f"\x1b[{self.rows}A\r\x1b[J")
        self.out.flush()
        self.rows, self.code = 0, False
        return True


def rows_of(text, columns):
    """Terminal rows `text` (one line, no escapes) takes when wrapped."""
    try:
        from wcwidth import wcswidth

        width = max(wcswidth(text), 0)
    except Exception:
        width = len(text)
    return max(1, -(-width // max(columns, 1)))


_BOLD = re.compile(r"\*\*(.+?)\*\*")
_CODE = re.compile(r"`([^`]+)`")


def style_line(raw, state):
    """One complete Markdown line with terminal styles; never wider than raw.
    `state.code` tracks whether a ``` block is open."""
    stripped = raw.strip()
    if stripped.startswith("```"):
        state.code = not state.code
        return f"\x1b[2m{raw}\x1b[0m"
    if state.code:
        return f"\x1b[36m{raw}\x1b[0m"
    m = re.match(r"^(#{1,6})\s+(.*)$", raw)
    if m:
        return f"\x1b[1;35m{_inline(m.group(2))}\x1b[0m"
    line = re.sub(r"^(\s*)[-*]\s+", lambda m: m.group(1) + "• ", raw)
    return _inline(line)


def _inline(text):
    text = _BOLD.sub(lambda m: f"\x1b[1m{m.group(1)}\x1b[22m", text)
    return _CODE.sub(lambda m: f"\x1b[36m{m.group(1)}\x1b[39m", text)
