"""A short one-line title for a scan: type, scanned variable(s), range, points.

    >>> scan_title({"variable": "Temperature", "start": 10, "stop": 300,
    ...             "points": 50, "unit": "K"})
    '1D scan: Temperature 10→300 K (50 pts)'

Two layers:

- ``scan_title(scan)`` works on a plain, generic dict (keys below, aliases
  accepted) and knows nothing about eco.
- ``eco_scan_title(scan)`` reads an eco scan -- a ``StepScan``, its
  ``scan_info`` dict or a ``scan_info`` JSON file -- maps it to that dict and
  calls ``scan_title``. It uses ``scan_parameters["grid_specs"]`` for grid
  scans (one axis per grid dimension, co-moving adjustables shown together),
  else ``mesh_specs`` and the per-step targets in ``scan_values_all``.

Generic keys (all optional except the variable): variable / var / name /
parameter, start / min, stop / max, step, points / n / npoints, unit,
type / scan_type, values (explicit list), log (bool), axes (list of such dicts
for multi-dimensional scans), comoving (list of such dicts moved together as
one axis).

Command line: ``python -m eco.acquisition.scan_title FILE...`` prints a title
per file: eco scan_info JSON files, or generic JSON (one scan or a list).
"""

import json
import math
import sys
from numbers import Number
from pathlib import Path

ALIASES = {
    "variable": ("variable", "var", "name", "parameter", "param", "axis"),
    "start": ("start", "min", "from", "begin"),
    "stop": ("stop", "max", "to", "end"),
    "step": ("step", "increment", "delta"),
    "points": ("points", "n", "npoints", "n_points", "num"),
    "unit": ("unit", "units"),
    "type": ("type", "scan_type", "kind", "mode"),
    "values": ("values", "list", "setpoints"),
    "log": ("log", "logarithmic"),
}


def _get(d, key, default=None):
    for k in ALIASES[key]:
        if k in d and d[k] is not None:
            return d[k]
    return default


def _is_num(x):
    return isinstance(x, Number) and not isinstance(x, bool) and math.isfinite(x)


def _fmt(x):
    if _is_num(x):
        return f"{x:.4g}"
    return str(x)


def _range_text(ax):
    """'var start→stop unit' and the number of points of one axis."""
    var = _get(ax, "variable", "?")
    unit = _get(ax, "unit", "")
    unit = f" {unit}" if unit else ""
    values = _get(ax, "values")
    start, stop = _get(ax, "start"), _get(ax, "stop")
    if values is not None and len(values):
        values = list(values)
        n = len(values)
        if all(_is_num(v) for v in values):
            start, stop = min(values), max(values)
        else:  # e.g. a list of named positions: first and last
            start, stop = values[0], values[-1]
    else:
        n = _get(ax, "points")
        step = _get(ax, "step")
        if n is None and None not in (start, stop, step) and step:
            n = int(round(abs(stop - start) / abs(step))) + 1
    text = str(var)
    if start is not None and stop is not None:
        if start == stop:
            text += f" {_fmt(start)}{unit}"
        else:
            text += f" {_fmt(start)}→{_fmt(stop)}{unit}"
    return text, n


def _pts(n, log=False):
    return f" ({n} pts{', log' if log else ''})" if n else ""


def _axis_text(ax):
    comoving = ax.get("comoving")
    if comoving:
        parts = [_range_text(c) for c in comoving]
        n = _get(ax, "points") or next((n for _, n in parts if n), None)
        return ", ".join(t for t, _ in parts) + _pts(n, _get(ax, "log"))
    text, n = _range_text(ax)
    return text + _pts(n, _get(ax, "log"))


def scan_title(scan: dict) -> str:
    """Return a short title line, e.g. '1D scan: Temperature 10→300 K (50 pts)'."""
    axes = scan.get("axes")
    if axes:
        stype = _get(scan, "type") or f"{len(axes)}D"
        body = " × ".join(_axis_text(a) for a in axes)
    else:
        stype = _get(scan, "type") or "1D"
        body = _axis_text(scan)
    stype = str(stype)
    if "scan" not in stype.lower():
        stype += " scan"
    title = f"{stype}: {body}"
    total = scan.get("total_points")
    if total and len(axes or []) > 1:
        title += f", {total} steps"
    return title


# --------------------------------------------------------------------------
# eco adapter


def _scan_info_of(scan):
    """The scan_info dict of a StepScan, a scan_info dict, or a JSON file."""
    if isinstance(scan, dict):
        return scan
    if isinstance(scan, (str, Path)):
        with open(scan) as f:
            return json.load(f)
    info = getattr(scan, "scan_info", None)
    if isinstance(info, dict):
        return info
    raise TypeError(f"not an eco scan or scan_info: {scan!r}")


def _command_type(scan):
    """'ascan', 'dscan', ... from a StepScan's scan command, else None."""
    try:
        command = scan.scan_command.get_current_value()
    except Exception:
        return None
    if not isinstance(command, str):
        return None
    head = command.split("(", 1)[0].strip()
    name = head.rsplit(".", 1)[-1]
    return name if name.isidentifier() and "(" in command else None


def _names(x):
    if isinstance(x, (list, tuple)):
        return [str(t) for t in x]
    return [str(x)]


def _column(rows, i):
    return [r[i] if isinstance(r, (list, tuple)) and i < len(r) else r for r in rows]


def _unique_in_order(values):
    seen, out = set(), []
    for v in values:
        key = json.dumps(v, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            out.append(v)
    return out


def eco_scan_dict(scan) -> dict:
    """Map an eco scan (StepScan, scan_info dict or file) to the generic dict
    ``scan_title`` reads."""
    info = _scan_info_of(scan)
    params = info.get("scan_parameters") or {}
    grid = params.get("grid_specs")
    mesh = params.get("mesh_specs") or {}
    units = list(mesh.get("units") or [])
    values = info.get("scan_values_all") or info.get("scan_values") or []

    if grid:  # one axis per grid dimension
        names = list(grid.get("grid_dimension_names") or [])
        axes = []
        for d, positions in enumerate(grid.get("positions") or []):
            dim_names = _names(names[d]) if d < len(names) else [f"dim_{d}"]
            unit = units[d] if d < len(units) else ""
            if len(dim_names) > 1:  # co-moving: positions are (Nsteps, Nadj)
                axes.append(
                    {
                        "points": len(positions),
                        "comoving": [
                            {"variable": nm, "values": _column(positions, i)}
                            for i, nm in enumerate(dim_names)
                        ],
                    }
                )
            else:
                axes.append({"variable": dim_names[0], "values": positions, "unit": unit})
        out = {"axes": axes}
        if len(axes) == 1:
            out = dict(axes[0])
        else:
            out["type"] = f"{len(axes)}D grid"
            out["total_points"] = len(values) or None
    else:  # a line or a path: every adjustable moves on each step
        names = _names(params.get("name") or mesh.get("dimension_names") or ["?"])
        cols = [
            {
                "variable": nm,
                "values": _column(values, i),
                "unit": units[i] if i < len(units) else "",
            }
            for i, nm in enumerate(names)
        ]
        if len(cols) == 1:
            out = cols[0]
        else:
            out = {"comoving": cols, "points": len(values)}

    if mesh.get("kind") == "adapted":
        n_axes = len(out.get("axes") or []) or 1
        out["type"] = f"{n_axes}D adaptive" if n_axes > 1 else "adaptive"

    stype = None if isinstance(scan, (dict, str, Path)) else _command_type(scan)
    if stype:
        out["type"] = stype
    return out


#: the name of the stand-in adjustable of a plain acquisition (Scans.acquire)
NO_ADJUSTABLE = "no_adjustable"


def eco_scan_title(scan) -> str:
    """Short one-line title of an eco scan: a StepScan, its ``scan_info``
    dict, or the path of a ``scan_info`` JSON file."""
    d = eco_scan_dict(scan)
    if d.get("variable") == NO_ADJUSTABLE:  # nothing scanned: Scans.acquire
        n = len(d.get("values") or [])
        return "acquisition" + (f" ({n} steps)" if n > 1 else "")
    return scan_title(d)


def _is_eco_scan_info(data):
    return isinstance(data, dict) and "scan_parameters" in data


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print(__doc__)
        return 1
    for path in argv:
        with open(path) as f:
            data = json.load(f)
        if _is_eco_scan_info(data):
            print(eco_scan_title(data))
        else:
            for s in data if isinstance(data, list) else [data]:
                print(scan_title(s))
    return 0


if __name__ == "__main__":
    sys.exit(main())
