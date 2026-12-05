"""eco.ei_gaps: %ei logs answers that were probably weak -- the signals, the
model's assessment of what was missing -- for eco's maintainers; `%ei
--flag` and `%ei --gaps`."""
import json

import pytest

from _light_eco import ensure_eco_importable

ensure_eco_importable()

import eco.ei as ei
import eco.ei_gaps as eg
from test_ei import _assistant

ASSESSMENT = {"quality": "partial", "reason": "eco cannot bin by a second channel live",
              "missing": [{"kind": "function", "what": "live binning by xpos", "why": "asked for, not there"},
                          {"kind": "weird", "what": "something", "why": ""},
                          {"kind": "guide", "what": "  ", "why": "empty names are dropped"}],
              "suggestion": "add bin_by to BsStreamCounter"}


class _Backend:
    """Answers questions with ANSWER, assessments with ASSESSMENT."""

    ANSWER = "There is no function for that in eco; do it after the run in escape."

    def __init__(self):
        self.calls = []

    def chat(self, messages, on_delta=None, stop=None):
        self.calls.append(messages)
        if "You assess an answer" in messages[0]["content"]:
            return "<think>...</think>" + json.dumps(ASSESSMENT)
        if on_delta:
            on_delta(self.ANSWER)
        return self.ANSWER


@pytest.fixture
def log(tmp_path, monkeypatch):
    path = tmp_path / "gaps.jsonl"
    monkeypatch.setenv("ECO_EI_GAP_LOG", str(path))
    return path


def _asst(tmp_path, **config):
    backend = _Backend()
    a = _assistant(tmp_path, backend=backend)
    a.config.update({"gap_background": False, "ask_back": False}, **config)
    return a, backend


def test_a_weak_answer_is_logged_with_what_was_missing(tmp_path, log):
    a, backend = _asst(tmp_path)
    a.ask("how do I bin a rocking curve by xpos live?")
    rows = eg.read()
    assert len(rows) == 1 and len(backend.calls) == 2
    row = rows[0]
    assert any("the answer says" in s and "no function" in s for s in row["signals"])
    ass = row["assessment"]
    assert ass["quality"] == "partial" and ass["suggestion"].startswith("add bin_by")
    assert [m["kind"] for m in ass["missing"]] == ["function", "other"]
    assert log.stat().st_mode & 0o077 == 0  # private
    text = eg.report(rows)
    assert "1x [function] live binning by xpos" in text and "do: add bin_by" in text


def test_a_good_answer_costs_nothing(tmp_path, log):
    a, backend = _asst(tmp_path)
    backend.ANSWER = "Use `scans.ascan(...)`."
    a.ask("how do I scan a motor?")
    assert eg.read() == [] and len(backend.calls) == 1


def test_modes(tmp_path, log):
    a, backend = _asst(tmp_path, gap_log="signals")
    a.ask("how do I bin by xpos live?")
    assert "assessment" not in eg.read()[0] and len(backend.calls) == 1
    (tmp_path / "b").mkdir()
    a, backend = _asst(tmp_path / "b", gap_log=False)
    a.ask("how do I bin by xpos live?")
    assert len(eg.read()) == 1


def test_asking_again_in_other_words_marks_the_previous_answer(tmp_path, log):
    a, backend = _asst(tmp_path)
    backend.ANSWER = "Use `scans.ascan(...)`."
    a.ask("how do I scan the roi of det_diff against eta?")
    a.ask("how do I scan the det_diff roi against eta, really?")
    rows = eg.read()
    assert len(rows) == 1 and rows[0]["question"] == "how do I scan the roi of det_diff against eta?"
    assert rows[0]["signals"][0].startswith("asked again in other words")


def test_flag_and_the_magic(tmp_path, log, monkeypatch, capsys):
    a, backend = _asst(tmp_path)
    backend.ANSWER = "Use `scans.ascan(...)`."
    assert not a.flag("nothing yet")
    a.ask("how do I scan a motor?")
    monkeypatch.setattr(ei, "assistant", lambda ns=None: a)
    monkeypatch.setattr(ei, "_shell_namespace", lambda shell: None)
    ei.ei_magic("--flag forgot the daq")
    assert "logged as not good enough" in capsys.readouterr().out
    row = eg.read()[-1]
    assert row["note"] == "forgot the daq" and row["assessment"]["quality"] == "partial"
    ei.ei_magic("--gaps")
    assert "flagged: forgot the daq" in capsys.readouterr().out


def test_signals_from_lookups_and_reading():
    from eco.ei_reading import Reading

    ans = ei.Answer("q", "fine", hits=[], tool_calls=[("describe", {"name": "xrd.foo"}, "not found: xrd.foo")] * 3,
                    problems=["`xrd.foo` does not exist"], revised=True,
                    reading=Reading(pieces=[{"phrase": "fel xpos", "maps_to": []}],
                                    steps=[{"what": "bin live", "when": "not possible"}]))
    sigs = eg.signals(ans, budget=3)
    text = " | ".join(sigs)
    for part in ("no context", "after the correction", "3 lookup(s) found nothing", "budget used up",
                 "not possible today: bin live", "map to nothing in eco: fel xpos"):
        assert part in text


def test_off_by_default_in_tests(tmp_path, monkeypatch):
    monkeypatch.setenv("ECO_EI_GAP_LOG", "off")
    assert eg.log_path() is None and eg.read() == []
    assert "no weak answers" in eg.report([])
