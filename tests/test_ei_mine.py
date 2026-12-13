"""eco.ei_mine (`%ei --mine-howtos`): candidates scored without the model,
a fake model's verdicts stored per item, review by numbers, export into a
dated howto index that %ei searches. Nothing outside tmp_path is touched."""
import json
import time

import pytest

from _light_eco import ensure_eco_importable

ensure_eco_importable()

import eco.ei as ei
import eco.ei_mine as m
import eco.logs_ask as la

PROCEDURE = """Restarting the robot server
If the initialization fails, make sure the controller is reachable, then:
1. Connect to the robot console
2. Close the terminal the server runs in
3. Start it again: robot_server_eco_dev
Don't forget to re-home afterwards."""
RUNLOG = "Run 1684: temperature_dependence_028_305K\n" + "scan done, 12 steps, 305 K, all fine. " * 5
SHORT = "beam back"
STATUS = "Shift summary: we measured samples A, B and C. Data look reasonable, more tomorrow. " * 3


def _db(tmp_path):
    db = tmp_path / "idx.sqlite"
    con = la._connect(db)
    rows = [
        (PROCEDURE, "Kittel [Bernina] [21c_rixs (p19160)]", "elog", "ok", "", 1.62e9, "elog Bernina", "elog:Bernina:7000"),
        (RUNLOG, "Kittel [Bernina]", "elog", "ok", "", 1.6e9, "elog Bernina", "elog:Bernina:2132"),
        (SHORT, "Kittel [Bernina]", "elog", "ok", "", 1.6e9, "elog Bernina", "elog:Bernina:2140"),
        (STATUS + " make sure to restart the DAQ if it hangs, otherwise the run is lost.", "Bragg [sci (p20230)]",
         "scilog", "ok", "", 1.65e9, "scilog p20230", "scilog:abc:42"),
    ]
    con.executemany("INSERT INTO items VALUES (?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return db


class _Model:
    """Says: entry 1 of each batch is a howto, the others are not."""

    def __init__(self, broken=False):
        self.calls, self.broken = [], broken

    def chat(self, messages, on_delta=None, stop=None):
        self.calls.append(messages)
        if self.broken:
            return "I cannot answer in JSON, sorry."
        n = messages[-1]["content"].count("--- entry id")
        out = [{"id": 1, "howto": True, "confidence": 0.9, "title": "How to restart the robot server",
                "topic": "robot", "draft": "1. Close the server terminal\n2. Start robot_server_eco_dev",
                "why": "a procedure"}]
        out += [{"id": i, "howto": False, "why": "a status report"} for i in range(2, n + 1)]
        return "<think>hm</think>" + json.dumps(out)


def test_scores_prefer_procedures():
    assert m.howto_score(PROCEDURE) > 5
    assert m.howto_score(SHORT) == 0
    assert m.howto_score(RUNLOG) < 2
    assert m.howto_score(STATUS) < m.howto_score(PROCEDURE)


def test_candidates_filters(tmp_path):
    db, store = _db(tmp_path), tmp_path / "mine.sqlite"
    cands = m.candidates(db, store=store)
    assert [c["path"] for c in cands][0] == "elog:Bernina:7000"
    assert "elog:Bernina:2132" not in [c["path"] for c in cands]  # a run log
    assert cands[0]["link"] == "https://elog-gfa.psi.ch/Bernina/7000"
    assert [c["path"] for c in m.candidates(db, store=store, pgroup="p19160")] == ["elog:Bernina:7000"]
    assert [c["kind"] for c in m.candidates(db, store=store, kinds=("scilog",))] == ["scilog"]
    assert m.candidates(db, store=store, since=1.7e9) == []


def test_classify_review_export_and_search(tmp_path):
    db, store = _db(tmp_path), tmp_path / "mine.sqlite"
    cands = m.candidates(db, store=store)
    model = _Model()
    judged, found = m.classify(model, cands, store=store, model="fake", batch=5, report=None)
    assert (judged, found) == (len(cands), 1)
    assert m.candidates(db, store=store) == []  # nothing is asked twice
    assert m.status(store) == {"unreviewed": 1, "not_howto": len(cands) - 1}

    todo = m.pending(store)
    assert [c["title"] for c in todo] == ["How to restart the robot server"]
    printed = []
    d = m.review_terminal(todo, store=store, input_fn=lambda prompt: "1", out=printed.append)
    assert d == {"elog:Bernina:7000": ("accepted", None)}
    assert "robot_server_eco_dev" in "\n".join(printed) and m.pending(store) == []

    out_db, out_md = tmp_path / "from_logbooks.sqlite", tmp_path / "from_logbooks.md"
    assert m.export(store, out_db, out_md) == 1
    md = out_md.read_text()
    assert "## robot" in md and "### How to restart the robot server" in md
    assert "https://elog-gfa.psi.ch/Bernina/7000" in md
    hit = la.search_howtos("restart robot server", paths=[out_db])[0]
    assert hit.context == "Logbooks: robot > How to restart the robot server"
    assert hit.location() == "https://elog-gfa.psi.ch/Bernina/7000"
    assert time.strftime("%Y-%m-%d", time.localtime(1.62e9)) in hit.cite()  # dated by the post
    assert "(from [elog" in hit.text


def test_unusable_answers_are_asked_again_and_later_keeps_them(tmp_path):
    db, store = _db(tmp_path), tmp_path / "mine.sqlite"
    cands = m.candidates(db, store=store)
    reports = []
    assert m.classify(_Model(broken=True), cands, store=store, report=reports.append) == (0, 0)
    assert any("no usable answer" in r for r in reports)
    assert len(m.candidates(db, store=store)) == len(cands)
    m.classify(_Model(), cands, store=store, report=None)
    todo = m.pending(store)
    assert m.review_terminal(todo, store=store, input_fn=lambda p: "", out=lambda *a: None) == {}
    m.decide({todo[0]["path"]: ("later", None)}, store)
    assert [c["path"] for c in m.pending(store)] == [todo[0]["path"]]
    assert m.pending(store, include_later=False) == []
    m.review_terminal(m.pending(store), store=store, input_fn=lambda p: "none", out=lambda *a: None)
    assert m.status(store)["rejected"] == 1


def test_magic(tmp_path, monkeypatch, capsys):
    db = _db(tmp_path)
    monkeypatch.setattr(m, "STORE", tmp_path / "mine.sqlite")
    monkeypatch.setattr(m, "EXPORT_DB", tmp_path / "from_logbooks.sqlite")
    monkeypatch.setattr(m, "EXPORT_MD", tmp_path / "from_logbooks.md")
    monkeypatch.setenv("ECO_EI_BACKGROUND", "0")
    cfg = json.loads(json.dumps(ei.DEFAULT_CONFIG))
    cfg.update(reindex_interval=1e9, scilog_default=None, elog_logbooks=None, check_code=False, storage=False,
               howtos={"enabled": True, "indexes": [str(tmp_path / "from_logbooks.sqlite")]})
    a = ei.Assistant(None, config=cfg, backend=_Model(), db_path=db)
    a._indexed_at = 1e18
    monkeypatch.setattr(ei, "assistant", lambda namespace=None: a)
    monkeypatch.setattr(ei, "_mine_review", lambda cands, text=False: m.review_terminal(
        cands, input_fn=lambda p: "1", out=lambda *x: None))
    ei.ei_magic("--mine-howtos elog --since 2020")
    out = capsys.readouterr().out
    assert "the model reads the" in out
    ei.ei_magic("--mine-status")
    assert "accepted 1" in capsys.readouterr().out
    ei.ei_magic("--mine-export")
    assert "1 accepted howtos" in capsys.readouterr().out
    hits = [h for h in a.retrieve("how to restart the robot server") if h.kind == "howto"]
    assert hits and hits[0].context.startswith("Logbooks: robot")
    ei.ei_magic("--mine-howtos bogus")
    assert "unknown: bogus" in capsys.readouterr().out


def _judged(tmp_path):
    db, store = _db(tmp_path), tmp_path / "mine.sqlite"
    m.classify(_Model(), m.candidates(db, store=store), store=store, report=None)
    return store, m.pending(store)


def test_qt_review_saves_ticked_and_edited(tmp_path, monkeypatch):
    QtWidgets = pytest.importorskip("qtpy.QtWidgets")
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    store, todo = _judged(tmp_path)

    def exec_(dlg):
        dlg.findChild(QtWidgets.QPlainTextEdit).setPlainText("edited steps")
        return 1

    monkeypatch.setattr(QtWidgets.QDialog, "exec_", exec_)
    d = m.review_qt(todo, store=store)
    assert d == {"elog:Bernina:7000": ("accepted", "edited steps")}  # confidence 0.9: ticked
    assert m.accepted(store)[0]["edited_draft"] == "edited steps"
    monkeypatch.setattr(QtWidgets.QDialog, "exec_", lambda dlg: 0)
    m.decide({"elog:Bernina:7000": ("", None)}, store)
    assert m.review_qt(m.pending(store), store=store) == {} and m.status(store).get("later") == 1
    del app


def test_widget_review_saves(tmp_path):
    w = pytest.importorskip("ipywidgets")
    store, todo = _judged(tmp_path)
    panel = m.review_widget(todo, store=store)
    buttons = [c for c in panel.children[-2].children if isinstance(c, w.Button)]
    buttons[0].click()  # save
    assert m.status(store).get("accepted") == 1 and "1 accepted" in panel.children[-1].value


def test_a_cut_off_answer_keeps_the_complete_verdicts():
    text = '```json\n[{"id": 1, "howto": true, "title": "How to a"},\n {"id": 2, "howto": false},\n {"id": 3, "howto": tr'
    assert sorted(m._parse(text, 3)) == [1, 2]
    assert m._parse("no json here", 2) is None


def test_mining_gets_a_bigger_output_budget_and_gives_it_back(tmp_path):
    db, store = _db(tmp_path), tmp_path / "mine.sqlite"
    model = _Model()
    model.max_tokens = 1500
    seen = []
    orig = model.chat
    model.chat = lambda msgs, **kw: seen.append(model.max_tokens) or orig(msgs)
    m.classify(model, m.candidates(db, store=store), store=store, report=None)
    assert seen and set(seen) == {m.MAX_TOKENS} and model.max_tokens == 1500


def test_the_retired_default_model_follows_the_new_default(tmp_path):
    path = tmp_path / "ei.json"
    path.write_text(json.dumps({"model": "Qwen3.8-27B", "vision_model": "Qwen3.8-27B"}))
    cfg = ei.load_config(path)
    assert cfg["model"] == ei.DEFAULT_CONFIG["model"] != "Qwen3.8-27B"
    assert cfg["vision_model"] == ei.DEFAULT_CONFIG["vision_model"]
