"""Dated howto indexes in %ei (eco.logs_ask.search_howtos, Assistant.search,
`%ei --howtos`): newer sections first, dates in the citation, paragraph
dates inside a section, the on/off switch. A tiny index file is built here
in the documented layout; nothing outside tmp_path is read or written."""
import json
import sqlite3
import time

import pytest

from _light_eco import ensure_eco_importable

ensure_eco_importable()

import eco.ei as ei
import eco.logs_ask as la


def _index(path, sections):
    """sections: (title, heading, text, written, last_changed, blocks)."""
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE sections(id INTEGER PRIMARY KEY, file_id TEXT, ord INT, title TEXT, heading_path TEXT,
          link TEXT, text TEXT, written TEXT, last_changed TEXT, changed_dates TEXT, authors TEXT);
        CREATE TABLE blocks(section_id INT, ord INT, text TEXT, written TEXT, written_by TEXT, origin TEXT,
          last_changed TEXT, last_changed_by TEXT);
        CREATE VIRTUAL TABLE sections_fts USING fts5(title, heading_path, text);
    """)
    for sid, (title, heading, text, written, changed, blocks) in enumerate(sections, 1):
        con.execute("INSERT INTO sections VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (sid, "f", 0, title, heading, f"https://docs.example/{sid}#heading=h.{sid}", text,
                     written, changed, "[]", "A. Author"))
        con.execute("INSERT INTO sections_fts(rowid, title, heading_path, text) VALUES (?,?,?,?)",
                    (sid, title, heading, text))
        for j, (btext, bw, bc) in enumerate(blocks):
            con.execute("INSERT INTO blocks VALUES (?,?,?,?,?,?,?,?)", (sid, j, btext, bw, "", "", bc, ""))
    con.commit()
    con.close()
    return path


@pytest.fixture
def howto_db(tmp_path):
    return _index(tmp_path / "howto.sqlite", [
        ("Old cryo howto", "Fill the dewar", "Fill the dewar with the blower, valve V3 first.",
         "2017-03-01T10:00:00Z", "2017-03-01T10:00:00Z", []),
        ("Cryo howtos", "Fill the dewar", "Fill the dewar from the autofill, valve V7 first.",
         "2025-05-01T10:00:00Z", "2026-11-02T10:00:00Z",
         [("Fill the dewar from the autofill.", "2025-05-01T10:00:00Z", "2025-05-01T10:00:00Z"),
          ("Valve V7 first.", "2025-05-01T10:00:00Z", "2026-11-02T10:00:00Z")]),
        ("Laser howtos", "Pockels cell window", "Check the pockels cell window on the scope.",
         "2026-08-14T10:00:00Z", "2026-08-14T10:00:00Z", []),
    ])


def test_newer_section_ranks_first_and_cites_its_dates(howto_db):
    hits = la.search_howtos("fill the dewar", k=5, paths=[howto_db])
    assert [h.context for h in hits] == ["Cryo howtos > Fill the dewar", "Old cryo howto > Fill the dewar"]
    new, old = hits
    assert new.kind == "howto" and new.location() == "https://docs.example/2#heading=h.2"
    assert "written 2025-05-01, last changed 2026-11-02" in new.cite()
    assert "written 2017-03-01]" in old.cite()
    # paragraphs of different age carry their own dates
    assert "[2025-05-01, changed 2026-11-02] Valve V7 first." in new.text
    assert "[2025-05-01] Fill the dewar from the autofill." in new.text


def test_missing_or_foreign_files_are_skipped(tmp_path, howto_db):
    other = tmp_path / "other.sqlite"
    sqlite3.connect(other).execute("CREATE TABLE x(a)").connection.close()
    hits = la.search_howtos("dewar", paths=[tmp_path / "nope.sqlite", other, howto_db])
    assert hits and all(h.source == str(howto_db) for h in hits)
    assert "not there" in la.howto_index_summary(tmp_path / "nope.sqlite")
    assert "3 sections from 3 documents, newest change 2026-11-02" in la.howto_index_summary(howto_db)


def test_mixed_search_interleaves_howtos_with_the_main_index(tmp_path, howto_db):
    db = tmp_path / "main.sqlite"
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "cryo.md").write_text("# Cryo\n\n## Dewar\n\nThe dewar level is `cryo.level`.\n")
    la.build_index(db, log_dir=tmp_path / "nologs", doc_dirs=(docs,), src_dirs=())
    hits = la.search("dewar", k=4, db_path=db, kinds=("doc", "howto"), howto_indexes=[howto_db])
    assert {h.kind for h in hits} == {"doc", "howto"}
    assert la.search("dewar", k=4, db_path=db, kinds=("doc", "howto"))[0].kind == "doc"  # no indexes: docs only


def _asst(tmp_path, howto_db, enabled=True):
    cfg = json.loads(json.dumps(ei.DEFAULT_CONFIG))
    cfg.update(reindex_interval=1e9, scilog_default=None, elog_logbooks=None, check_code=False, storage=False,
               howtos={"enabled": enabled, "indexes": [str(howto_db), str(tmp_path / "missing.sqlite")]})
    a = ei.Assistant(None, config=cfg, backend=None, db_path=tmp_path / "main.sqlite")
    a._indexed_at = 1e18
    return a


def test_assistant_retrieves_howtos_and_marks_old_ones(tmp_path, howto_db):
    a = _asst(tmp_path, howto_db)
    assert a.howto_indexes() == [str(howto_db)]
    hits = [h for h in a.retrieve("how do I fill the dewar") if h.kind == "howto"]
    assert hits and hits[0].context == "Cryo howtos > Fill the dewar"
    items = {h.context: a.context_item(h) for h in hits}
    assert "may be outdated" in items["Old cryo howto > Fill the dewar"]
    assert "may be outdated" not in items["Cryo howtos > Fill the dewar"]
    assert "by A. Author" in items["Cryo howtos > Fill the dewar"]
    assert "[howto ...] items" in ei.system_prompt(a.host)


def test_switch_off_and_on_is_saved(tmp_path, howto_db, monkeypatch, capsys):
    cfg_path = tmp_path / "ei.json"
    cfg_path.write_text(json.dumps({"model": "x", "howtos": {"indexes": [str(howto_db)]}}))
    monkeypatch.setattr(ei, "CONFIG_PATH", cfg_path)
    a = _asst(tmp_path, howto_db)
    a.set_howtos(False)
    assert a.howto_indexes() == []
    assert not [h for h in a.retrieve("fill the dewar") if h.kind == "howto"]
    saved = json.loads(cfg_path.read_text())
    assert saved == {"model": "x", "howtos": {"indexes": [str(howto_db)], "enabled": False}}
    assert ei.load_config(cfg_path)["howtos"]["enabled"] is False
    a.set_howtos(True)
    assert json.loads(cfg_path.read_text())["howtos"]["enabled"] is True
    print(a.howtos_report())
    out = capsys.readouterr().out
    assert "howto indexes are on" in out and "3 sections" in out and "missing.sqlite: not there" in out


def test_magic_option(tmp_path, howto_db, monkeypatch, capsys):
    monkeypatch.setattr(ei, "CONFIG_PATH", tmp_path / "ei.json")
    a = _asst(tmp_path, howto_db)
    monkeypatch.setattr(ei, "assistant", lambda namespace=None: a)
    ei.ei_magic("--howtos off")
    assert a.config["howtos"]["enabled"] is False
    assert "howto indexes are off" in capsys.readouterr().out
    ei.ei_magic("--howtos on")
    assert a.howto_indexes() == [str(howto_db)]
