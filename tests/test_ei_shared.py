"""eco.ei_shared: the elog part of the %ei index, howto indexes and wishes
shared between sessions through one folder."""

import json
import os
import sqlite3
import time

import pytest

import eco.ei as ei
import eco.ei_shared as es
import eco.logs_elog as le


class _Reader:
    """A fake elog: `entries` per logbook; records which windows were asked for."""

    identity = "tester"

    def __init__(self, entries):
        self.entries_by_lb = entries
        self.asked = []

    def entries(self, logbook, days=None):
        self.asked.append((logbook, days))
        now = time.time()
        return [e for e in self.entries_by_lb.get(logbook, []) if days is None or e["t"] >= now - days * 86400]


def _entry(mid, t, title="beam", text="aligned the KB"):
    return {"mid": mid, "t": t, "author": "someone", "attrs": [], "title": title, "text": text}


def _count(db, logbook="Bernina"):
    con = sqlite3.connect(db)
    try:
        return con.execute("SELECT count(*) FROM items WHERE kind = 'elog' AND source = ?", (f"elog {logbook}",)).fetchone()[0]
    finally:
        con.close()


@pytest.fixture
def shared(tmp_path):
    folder = tmp_path / "shared"
    (folder / "index").mkdir(parents=True)
    (folder / "howto").mkdir()
    (folder / "wishes").mkdir()
    return folder


def test_one_session_publishes_another_imports_and_asks_only_for_what_is_newer(tmp_path, shared):
    now = time.time()
    old = [_entry(i, now - 400 * 86400 + i) for i in range(1, 201)]
    first = tmp_path / "a" / "index.sqlite"
    le.update(["Bernina"], reader=_Reader({"Bernina": old}), db_path=first, report=None)
    assert es.publish_elog(first, ["Bernina"], shared) == {"Bernina": 200}
    assert (shared / es.ELOG_FILE).is_file() and not (shared / es.LOCK_DIR).exists()
    assert oct((shared / es.ELOG_FILE).stat().st_mode & 0o777) == "0o664"
    assert not list((tmp_path / "a").glob(".elog_shared*"))  # the working copy is gone

    second = tmp_path / "b" / "index.sqlite"
    assert es.import_elog(second, ["Bernina"], shared) == {"Bernina": 200}
    assert _count(second) == 200
    # the elog is asked only for the days since the shared copy was made
    reader = _Reader({"Bernina": old + [_entry(201, now)]})
    r = le.update(["Bernina"], reader=reader, db_path=second, report=None)
    assert reader.asked == [("Bernina", 2)] and r["new_entries"] == 1 and _count(second) == 201
    # ... and what it found goes back, as an update of the window, not a copy of everything
    assert es.publish_elog(second, ["Bernina"], shared) == {"Bernina": 1}
    assert es.import_elog(first, ["Bernina"], shared) == {"Bernina": 1} and _count(first) == 201


def test_nothing_is_published_when_the_shared_copy_is_as_new(tmp_path, shared):
    db = tmp_path / "index.sqlite"
    le.update(["Bernina"], reader=_Reader({"Bernina": [_entry(1, time.time())]}), db_path=db, report=None)
    assert es.publish_elog(db, ["Bernina"], shared) == {"Bernina": 1}
    before = (shared / es.ELOG_FILE).stat().st_mtime_ns
    assert es.publish_elog(db, ["Bernina"], shared) == {}
    assert (shared / es.ELOG_FILE).stat().st_mtime_ns == before
    assert es.import_elog(db, ["Bernina"], shared) == {}  # nothing newer there either


def test_a_folder_this_account_cannot_write_is_only_read(tmp_path, shared):
    db = tmp_path / "index.sqlite"
    le.update(["Bernina"], reader=_Reader({"Bernina": [_entry(1, time.time())]}), db_path=db, report=None)
    os.chmod(shared / "index", 0o555)
    try:
        if os.access(shared / "index", os.W_OK):
            pytest.skip("running as root")
        assert es.publish_elog(db, ["Bernina"], shared) == {}
    finally:
        os.chmod(shared / "index", 0o775)


def test_a_stale_lock_is_taken_over_a_held_one_waited_for(shared):
    lock = shared / es.LOCK_DIR
    lock.mkdir()
    old = time.time() - es.LOCK_STALE_S - 10
    os.utime(lock, (old, old))
    with es._Lock(lock, wait_s=1):
        assert (lock / "owner").is_file()
    assert not lock.exists()
    lock.mkdir()
    (lock / "owner").write_text("someone cons-05 1\n")
    with pytest.raises(TimeoutError, match="someone cons-05"):
        with es._Lock(lock, wait_s=0.6):
            pass


def test_the_shared_folder_comes_from_the_config_or_the_beamline_configuration(tmp_path, shared, monkeypatch):
    assert es.shared_dir({"shared_dir": str(shared)}) == shared
    assert es.shared_dir({"shared_dir": str(tmp_path / "missing")}) is None
    assert es.shared_dir({}) is None  # tests/conftest.py: ECO_EI_SHARED_DIR=off
    monkeypatch.setenv("ECO_EI_SHARED_DIR", str(shared))
    assert es.shared_dir({}) == shared
    monkeypatch.delenv("ECO_EI_SHARED_DIR")
    site = tmp_path / "bernina_config.json"
    site.write_text(json.dumps({"ei_shared_dir": str(shared)}))
    monkeypatch.setenv("ECO_SITE_CONFIG", str(site))
    assert es.shared_dir({}) == shared and es.shared_dir({"shared_dir": None}) == shared
    site.write_text("{}")
    monkeypatch.setattr(es, "DEFAULT_SHARED_DIR", str(shared))  # what every account gets otherwise
    assert es.shared_dir({}) == shared


def test_howto_indexes_of_the_shared_folder_are_searched_unless_a_local_copy_exists(tmp_path, shared):
    (shared / "howto" / "howto_index.sqlite").write_bytes(b"")
    (shared / "howto" / "from_logbooks.sqlite").write_bytes(b"")
    local = tmp_path / "howto_index.sqlite"
    local.write_bytes(b"")
    cfg = json.loads(json.dumps(ei.DEFAULT_CONFIG))
    cfg.update(shared_dir=str(shared), howtos={"enabled": True, "indexes": [str(local)]})
    a = ei.Assistant(None, config=cfg, backend=None, db_path=tmp_path / "i.sqlite")
    assert a.howto_indexes() == [str(local), str(shared / "howto" / "from_logbooks.sqlite")]


def test_wishes_are_files_of_their_own_and_listed_newest_first(shared):
    first = es.record_wish(shared, "a %queue repeat count", "how to queue a scan 5 times?", "there is no such flag")
    time.sleep(1.1)  # file names carry the second
    second = es.record_wish(shared, "%q as a short form")
    assert first.parent == shared / "wishes" and first != second
    wishes = es.read_wishes(shared)
    assert [w["wish"] for w in wishes] == ["%q as a short form", "a %queue repeat count"]
    assert wishes[1]["question"] == "how to queue a scan 5 times?" and wishes[1]["user"]


def test_the_elog_refresh_copies_from_the_shared_folder_first(tmp_path, shared, monkeypatch):
    now = time.time()
    source = tmp_path / "source.sqlite"
    le.update(["Bernina"], reader=_Reader({"Bernina": [_entry(i, now - 100 * 86400 + i) for i in range(50)]}),
              db_path=source, report=None)
    es.publish_elog(source, ["Bernina"], shared)
    cfg = json.loads(json.dumps(ei.DEFAULT_CONFIG))
    cfg.update(shared_dir=str(shared), elog_logbooks=["Bernina"], elog_experiments={})
    a = ei.Assistant(None, config=cfg, backend=None, db_path=tmp_path / "mine.sqlite")
    reader = _Reader({"Bernina": [_entry(99, now)]})
    monkeypatch.setattr(le, "Reader", lambda: reader)
    r = a._refresh_elog(None)
    assert _count(a.db_path) == 51 and reader.asked == [("Bernina", 2)]
    assert r["published"] == {"Bernina": 1}  # what it read goes back for the others


def test_a_first_read_of_the_elog_runs_in_the_background_for_a_question(tmp_path, monkeypatch):
    cfg = json.loads(json.dumps(ei.DEFAULT_CONFIG))
    cfg.update(shared_dir="/nonexistent/ei-shared", elog_logbooks=["Bernina"], elog_experiments={})
    a = ei.Assistant(None, config=cfg, backend=None, db_path=tmp_path / "mine.sqlite")
    reader = _Reader({"Bernina": [_entry(1, time.time())]})
    monkeypatch.setattr(le, "Reader", lambda: reader)
    said = []
    assert a._refresh_elog(said.append) is None  # the question goes on at once
    assert "in the background" in said[0]
    a._elog_thread.join(5)
    assert _count(a.db_path) == 1 and reader.asked == [("Bernina", None)]


def test_shared_shows_the_folder_and_sets_it(tmp_path, shared, monkeypatch, capsys):
    db = tmp_path / "index.sqlite"
    le.update(["Bernina"], reader=_Reader({"Bernina": [_entry(1, time.time())]}), db_path=db, report=None)
    es.publish_elog(db, ["Bernina"], shared)
    cfg = json.loads(json.dumps(ei.DEFAULT_CONFIG))
    cfg["shared_dir"] = "/nonexistent/ei-shared"
    a = ei.Assistant(None, config=cfg, backend=None, db_path=tmp_path / "i.sqlite")
    monkeypatch.setattr(ei, "assistant", lambda namespace=None: a)
    saved = {}
    monkeypatch.setattr(ei, "_save_config_value", lambda k, v, path=None: saved.update({k: v}))
    ei.ei_magic("--shared")
    assert "no shared folder" in capsys.readouterr().out
    ei.ei_magic(f"--shared {shared}")
    out = capsys.readouterr().out
    assert saved == {"shared_dir": str(shared)} and "elog Bernina: 1 entries" in out and "writable" in out
