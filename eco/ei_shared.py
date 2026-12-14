"""eco.ei_shared -- what %ei sessions share through one folder.

A beamline's sessions run under several accounts, on several consoles. Each
keeps its own search index (eco.logs_ask: command history, notes and SciLog
read as that person are not everyone's), but some parts are the same for
all and slow to make:

  index/elog.sqlite   the elog entries (eco.logs_elog), ~40 000 for Bernina:
                      reading them takes a minute or more, copying them
                      from here a few seconds
  howto/*.sqlite      dated howto indexes (searched like the ones in
                      config "howtos")
  wishes/*.json       feature requests from `%ei --wish`, one file each

The folder is config "shared_dir" in ~/.eco/ei.json, else
$ECO_EI_SHARED_DIR, else "ei_shared_dir" in the beamline configuration
(eco.utilities.site_config), else DEFAULT_SHARED_DIR -- the same for every
account. Where none of them exists, nothing is shared and everything works
as before.

The elog file is never changed in place (SQLite over NFS with several
writers is not safe): a session that read new entries from the elog builds
a new copy on its own disk and swaps it in with os.replace, under a lock
directory. Readers open it immutable, so a swap never disturbs them. All
that needs is write access to the folder, not to the file: every account
that may write the folder can update what another one published. Accounts
that may only read it still get the entries; they just do not publish.
"""

import getpass
import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

ELOG_FILE = "index/elog.sqlite"
LOCK_DIR = "index/elog.lock"
HOWTO_DIR = "howto"
WISH_DIR = "wishes"
#: a lock older than this is left over from a session that died
LOCK_STALE_S = 15 * 60
#: entries this much older than the last update are copied again (edited)
OVERLAP_S = 2 * 86400
#: older than this, a logbook is copied whole (logs_elog reads it whole too)
FULL_AFTER_S = 60 * 86400
_COLUMNS = "text, context, kind, status, flags, t, source, path"


#: the beamline's shared folder, used when nothing else names one
DEFAULT_SHARED_DIR = "/sf/bernina/code/gac-bernina/expi"


def shared_dir(config=None):
    """The shared folder (a Path that exists), or None. In this order:
    config "shared_dir", $ECO_EI_SHARED_DIR ("off": none), "ei_shared_dir"
    in the beamline configuration, DEFAULT_SHARED_DIR."""
    path = (config or {}).get("shared_dir")
    if not path:
        path = os.environ.get("ECO_EI_SHARED_DIR")
        if path and path.lower() in ("off", "none", "0"):
            return None
    if not path:
        try:
            from eco.utilities import site_config

            path = site_config.get("ei_shared_dir")
        except Exception:
            path = None
    path = path or DEFAULT_SHARED_DIR
    path = Path(str(path)).expanduser()
    return path if path.is_dir() else None


def writable(folder):
    return folder is not None and os.access(folder, os.W_OK | os.X_OK)


def _group_of(folder):
    """Give a file the folder's group where this account may (it is in
    that group); otherwise it keeps its own, and stays readable by mode."""
    def apply(path):
        try:
            os.chown(path, -1, os.stat(folder).st_gid)
        except OSError:
            pass
    return apply


# -- the elog ------------------------------------------------------------------


def _marks(con):
    return {k.split(":", 1)[1]: float(v) for k, v in con.execute("SELECT key, value FROM meta WHERE key LIKE 'elog_last:%'")}


def _open_shared(path):
    """The shared file, read-only and without locking: it is only ever replaced."""
    return sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)


def _copy_logbook(src, dst, logbook, since):
    """Entries of `logbook` from src to dst: all of them (since None), or
    those of the last update's window again; then src's bookkeeping.
    Returns how many entries were copied."""
    from eco import logs_elog

    where, args = "kind = 'elog' AND source = ?", [f"elog {logbook}"]
    if since is not None:
        where += " AND t >= ?"
        args.append(since - OVERLAP_S)
    rows = src.execute(f"SELECT {_COLUMNS} FROM items WHERE {where}", args).fetchall()
    meta = src.execute(
        "SELECT key, value FROM meta WHERE key IN (?, ?)", (f"elog_last:{logbook}", f"elog_periods:{logbook}")
    ).fetchall()
    with dst:
        if since is None:
            logs_elog._forget(dst, drop={logbook})
        else:
            logs_elog._forget_entries(dst, logbook, {logs_elog.elog_ids(r[7])[1] for r in rows})
        dst.executemany(f"INSERT INTO items ({_COLUMNS}) VALUES (?,?,?,?,?,?,?,?)", rows)
        dst.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", meta)
    return len(rows)


def _merge(src, dst, logbooks):
    """Logbooks src has newer than dst, copied over. {logbook: entries}."""
    theirs, ours = _marks(src), _marks(dst)
    copied = {}
    for logbook in logbooks:
        if logbook not in theirs or theirs[logbook] <= ours.get(logbook, 0.0):
            continue
        since = ours.get(logbook)
        if since is not None and time.time() - since > FULL_AFTER_S:
            since = None
        copied[logbook] = _copy_logbook(src, dst, logbook, since)
    return copied


def import_elog(db_path, logbooks, folder):
    """The shared elog entries newer than the local index's into it, so the
    elog itself is asked only for what came after. {logbook: entries}."""
    from eco import logs_ask

    path = Path(folder) / ELOG_FILE
    if not path.is_file():
        return {}
    src = _open_shared(path)
    dst = logs_ask._connect(db_path)
    try:
        return _merge(src, dst, logbooks)
    finally:
        src.close()
        dst.close()


class _Lock:
    """A directory as lock: mkdir is atomic on NFS too."""

    def __init__(self, path, wait_s=30.0):
        self.path, self.wait_s = Path(path), wait_s

    def __enter__(self):
        t0 = time.time()
        while True:
            try:
                os.mkdir(self.path)
                (self.path / "owner").write_text(f"{getpass.getuser()} {os.uname().nodename} {os.getpid()}\n")
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > LOCK_STALE_S:
                        shutil.rmtree(self.path, ignore_errors=True)
                        continue
                except FileNotFoundError:
                    continue
                if time.time() - t0 > self.wait_s:
                    raise TimeoutError(f"{self.path} is held: {self._owner()}") from None
                time.sleep(0.5)

    def _owner(self):
        try:
            return (self.path / "owner").read_text().strip()
        except OSError:
            return "?"

    def __exit__(self, *exc):
        shutil.rmtree(self.path, ignore_errors=True)


def publish_elog(db_path, logbooks, folder, work_dir=None):
    """What the local index has newer than the shared file, published: a
    copy of the shared file is updated on this machine's disk and swapped
    in. {logbook: entries}; {} when nothing was newer or the folder is not
    writable for this account."""
    from eco import logs_ask

    folder = Path(folder)
    if not writable(folder / "index"):
        return {}
    shared = folder / ELOG_FILE
    local = logs_ask._connect(db_path)
    try:
        theirs = {}
        if shared.is_file():
            con = _open_shared(shared)
            theirs = _marks(con)
            con.close()
        ours = _marks(local)
        if not any(ours.get(lb, 0.0) > theirs.get(lb, 0.0) for lb in logbooks):
            return {}
        work = Path(work_dir or Path(db_path).parent) / f".elog_shared.{os.getpid()}.sqlite"
        with _Lock(folder / LOCK_DIR):
            try:
                if shared.is_file():
                    shutil.copyfile(shared, work)  # what is shared now, under the lock
                out = logs_ask._connect(work)
                try:
                    copied = _merge(local, out, logbooks)
                finally:
                    out.close()
                if not copied:
                    return {}
                staged = shared.with_name(f".{shared.name}.{getpass.getuser()}.{os.getpid()}")
                shutil.copyfile(work, staged)
                os.chmod(staged, 0o664)
                _group_of(folder / "index")(staged)
                os.replace(staged, shared)
                return copied
            finally:
                for p in (work, Path(str(work) + "-journal")):
                    try:
                        p.unlink()
                    except FileNotFoundError:
                        pass
    finally:
        local.close()


# -- howtos and wishes ---------------------------------------------------------------


def howto_indexes(folder):
    """The dated howto indexes in the shared folder."""
    if folder is None:
        return []
    return sorted(str(p) for p in (Path(folder) / HOWTO_DIR).glob("*.sqlite") if p.is_file())


def wish_dir(folder):
    """Where `%ei --wish` writes: the shared folder's, else ~/.eco/ei_wishes."""
    if folder is not None and writable(Path(folder) / WISH_DIR):
        return Path(folder) / WISH_DIR
    return Path.home() / ".eco" / "ei_wishes"


def record_wish(folder, note, question="", answer="", model=""):
    """One wish, as its own file (nobody appends to another's file). Its path."""
    target = wish_dir(folder)
    target.mkdir(parents=True, exist_ok=True)
    user = getpass.getuser()
    path = target / f"{time.strftime('%Y-%m-%dT%H-%M-%S')}_{user}.json"
    record = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"), "user": user, "host": os.uname().nodename,
        "wish": note, "question": question, "answer": answer, "model": model,
    }
    path.write_text(json.dumps(record, indent=2) + "\n")
    try:
        os.chmod(path, 0o664)
    except OSError:
        pass
    _group_of(target)(path)
    return path


def read_wishes(folder):
    """All wishes, newest first."""
    out = []
    for d in {wish_dir(folder), Path(folder) / WISH_DIR if folder else None} - {None}:
        for p in Path(d).glob("*.json"):
            try:
                out.append(dict(json.loads(p.read_text()), file=str(p)))
            except (OSError, ValueError):
                pass
    return sorted(out, key=lambda w: w.get("time", ""), reverse=True)


def status(folder):
    """What the shared folder holds, as lines for `%ei --shared`."""
    if folder is None:
        return [f"no shared folder ({DEFAULT_SHARED_DIR} is not there): set \"shared_dir\" in "
                "~/.eco/ei.json (`%ei --shared PATH`) or \"ei_shared_dir\" in the beamline configuration"]
    folder = Path(folder)
    lines = [f"shared folder {folder} ({'writable' if writable(folder / 'index') else 'read-only'} for this account)"]
    elog = folder / ELOG_FILE
    if elog.is_file():
        con = _open_shared(elog)
        try:
            counts = dict(con.execute("SELECT source, count(*) FROM items WHERE kind = 'elog' GROUP BY source"))
            marks = _marks(con)
        finally:
            con.close()
        for logbook, t in sorted(marks.items()):
            n = counts.get(f"elog {logbook}", 0)
            lines.append(f"  elog {logbook}: {n} entries, read up to {time.strftime('%Y-%m-%d %H:%M', time.localtime(t))}")
    else:
        lines.append("  elog: not shared yet (the next session that reads it publishes it)")
    lock = folder / LOCK_DIR
    if lock.exists():
        lines.append(f"  being updated: {_Lock(lock)._owner()}")
    howtos = howto_indexes(folder)
    lines.append(f"  howto indexes: {', '.join(Path(p).name for p in howtos) or 'none'}")
    lines.append(f"  wishes: {len(list((folder / WISH_DIR).glob('*.json')))}")
    return lines
