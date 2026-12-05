"""eco.ei_reading: %ei reads a multi-part question first and asks back --
which questions are read, the reading's JSON, the user's answers reaching
the answer, defaults without a terminal, stopping, the guideline log, and
the magic's options."""
import json

import pytest

from _light_eco import ensure_eco_importable

ensure_eco_importable()

import eco.ei as ei
import eco.ei_reading as er
from test_ei import _assistant

HARD = ("how do I scan the I0 normalized roi intensity of det_diff against diffraction angle "
        "and bin the result to the fel xpos of mon_opt?")
EASY = "how do I set the attenuator transmission to 10%?"

READING = {
    "pieces": [{"phrase": "diffraction angle", "maps_to": ["xrd.eta", "xrd.gamma"], "sure": False},
               {"phrase": "bin to xpos", "maps_to": ["unravel_scans"], "sure": True}],
    "steps": [{"what": "scan the angle", "when": "live", "needs": ["daq records XPOS"]},
              {"what": "bin by xpos within each step", "when": "after", "needs": []}],
    "questions": [
        {"kind": "ask", "question": "Which axis is the diffraction angle?", "default": "xrd.eta", "why": "two candidates"},
        {"kind": "ask", "question": "Which ROI?", "default": None, "why": "several"},
        {"kind": "assume", "question": "How many shots per step?", "default": "300", "why": "not given"},
        {"kind": "guideline", "question": "Ratio of sums or mean of ratios?", "default": "ratio of sums", "why": "unsettled"},
        {"kind": "nonsense", "question": "Unknown kind becomes assume", "default": "x"},
        {"kind": "ask", "question": "  ", "default": "empty questions are dropped"},
    ],
}


class _ReadingBackend:
    """Answers the reading call with READING (or `reading`), every other call with ANSWER."""

    ANSWER = "Assumed: ROI 0.\n\n```python\nscans.ascan(xrd.eta, 14.97, 15.03, 20, 300)\n```\n"

    def __init__(self, reading=None):
        self.reading = json.dumps(READING) if reading is None else reading
        self.calls = []

    def chat(self, messages, on_delta=None, stop=None):
        self.calls.append(messages)
        if "Before answering, read the question" in messages[0]["content"]:
            return "<think>hm</think>\n```json\n" + self.reading + "\n```"
        if on_delta:
            on_delta(self.ANSWER)
        return self.ANSWER


@pytest.fixture(autouse=True)
def _private_log(tmp_path, monkeypatch):
    monkeypatch.setattr(er, "GUIDELINE_LOG", tmp_path / "guidelines.jsonl")


def test_which_questions_are_read():
    assert er.needs_reading(HARD)
    assert not er.needs_reading(EASY)
    assert not er.needs_reading("scan and bin")  # too short to be several tasks
    assert er.needs_reading(EASY, mode=True) and not er.needs_reading(HARD, mode=False)
    # a short follow-up may be the answer to a question asked back
    assert not er.needs_reading("eta, and ROI 1, binned per step against xpos", follow_up=True)


def test_parse_keeps_what_is_usable():
    r = er.parse("text before " + json.dumps(READING) + " after")
    assert [q.kind for q in r.questions] == ["ask", "ask", "assume", "guideline", "assume"]
    assert r.questions[1].default == ""  # null
    assert r.has_after() and "bin by xpos within each step" in r.search_terms()
    assert er.parse("no json here") is None and er.parse("{not json}") is None


def test_answers_reach_the_answer_and_guidelines_are_logged(tmp_path):
    backend = _ReadingBackend()
    asst = _assistant(tmp_path, backend=backend)
    seen = []

    def clarify(reading):
        seen.append(reading)
        reading.of_kind("ask")[0].answer = "xrd.mu"
        return True

    ans = asst.ask(HARD, clarify=clarify)
    assert len(backend.calls) == 2 and seen and ans.reading is seen[0]
    final = backend.calls[1][-1]["content"]
    assert "the user answered: xrd.mu" in final
    assert "assumed: 300" in final and "assumed: ratio of sums" in final
    assert "Which ROI? -> choose the most likely reading" in final
    assert "separate code blocks" in final
    # the reading's instructions only in the reading call
    assert "Before answering, read the question" not in backend.calls[1][0]["content"]
    logged = er.read_guidelines()
    assert [r["guideline"] for r in logged] == ["Ratio of sums or mean of ratios?"]
    assert logged[0]["question"] == HARD
    # a follow-up knows what was settled
    assert "(clarified:" in asst.history[-1][0] and "xrd.mu" in asst.history[-1][0]
    assert "1 answered by you" in ei.reading_line(ans.reading)


def test_without_a_terminal_the_defaults_are_used(tmp_path):
    backend = _ReadingBackend()
    ans = _assistant(tmp_path, backend=backend).ask(HARD)
    final = backend.calls[1][-1]["content"]
    assert "asked, no answer: Which axis is the diffraction angle? -> assumed: xrd.eta" in final
    assert ans.text == _ReadingBackend.ANSWER


def test_simple_questions_and_ask_back_off_go_straight_to_the_answer(tmp_path):
    backend = _ReadingBackend()
    asst = _assistant(tmp_path, backend=backend)
    asst.ask(EASY)
    asst.ask(HARD, ask_back=False, new=True)
    assert len(backend.calls) == 2
    assert all("clarified" not in c[-1]["content"] for c in backend.calls)


def test_an_unusable_reading_falls_back_to_answering(tmp_path):
    backend = _ReadingBackend(reading="I'd rather just answer.")
    ans = _assistant(tmp_path, backend=backend).ask(HARD)
    assert ans.reading is None and ans.text == _ReadingBackend.ANSWER
    assert len(backend.calls) == 2


def test_stopping_at_the_questions_asks_nothing_more(tmp_path):
    backend = _ReadingBackend()
    ans = _assistant(tmp_path, backend=backend).ask(HARD, clarify=lambda reading: False)
    assert len(backend.calls) == 1 and ans.text == "(stopped before answering)"


def test_terminal_questions():
    r = er.parse(json.dumps(READING))
    replies, shown = iter(["", "roi 2"]), []
    assert er.ask_in_terminal(r, input_fn=lambda prompt: next(replies), write=shown.append)
    asks = r.of_kind("ask")
    assert asks[0].answer == "" and asks[0].settled == "xrd.eta" and asks[1].answer == "roi 2"
    assert "  1. Which axis is the diffraction angle?  [xrd.eta]" in shown
    assert any(line.startswith("eco.ei: assumed:") and "300" in line for line in shown)
    r = er.parse(json.dumps(READING))
    assert not er.ask_in_terminal(r, input_fn=lambda prompt: "q", write=shown.append)

    def eof(prompt):
        raise EOFError

    assert not er.ask_in_terminal(er.parse(json.dumps(READING)), input_fn=eof, write=shown.append)


def test_guidelines_report(tmp_path):
    assert "no guideline questions" in er.guidelines_report([])
    r = er.parse(json.dumps(READING))
    assert er.log_guidelines(r, HARD, path=tmp_path / "g.jsonl") == 1
    text = er.guidelines_report(er.read_guidelines(tmp_path / "g.jsonl"))
    assert "Ratio of sums or mean of ratios?" in text and "default used: ratio of sums" in text
    assert (tmp_path / "g.jsonl").stat().st_mode & 0o077 == 0  # private


def test_magic_options(tmp_path, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(ei, "_print_answer", lambda asst, q, **kw: calls.append((q, kw)))
    asst = _assistant(tmp_path)
    monkeypatch.setattr(ei, "assistant", lambda ns=None: asst)
    monkeypatch.setattr(ei, "_shell_namespace", lambda shell: None)
    ei.ei_magic(f"-a {EASY}")
    ei.ei_magic(f"-d {HARD}")
    assert calls == [(EASY, {"ask_back": True}), (HARD, {"ask_back": False})]
    ei.ei_magic("--guidelines")
    assert "no guideline questions" in capsys.readouterr().out
