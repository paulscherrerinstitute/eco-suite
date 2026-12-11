"""eco.ei_listen and `%ei listen`: the transcript path with fake recorders and a fake
Whisper model (no microphone, no model download), and the magic's argument reading."""
import types

import pytest

from _light_eco import ensure_eco_importable

ensure_eco_importable()

import eco.ei as ei
import eco.ei_listen as el


class _Model:
    def __init__(self, texts):
        self.texts, self.calls = texts, []

    def transcribe(self, audio, **kw):
        self.calls.append((audio, kw))
        return iter(types.SimpleNamespace(text=t) for t in self.texts), None


def test_spelling_hint_lists_names_within_the_limit():
    hint = el.spelling_hint(["att", "_x", "a", "kb", "mono"] + [f"dev{i}" for i in range(200)], limit=60)
    assert hint.startswith("eco devices: att, kb, mono") and len(hint) <= 60 and "_x" not in hint
    assert el.spelling_hint([]) == ""


def test_transcript_is_one_line_and_never_an_option():
    assert el.clean_text("  --paste \n how do I  scan ") == "paste how do I scan"
    model = _Model([" how do I", " set the attenuator?"])
    text = el.listen({"listen": {"language": "de"}}, ["att", "kb"], model=model, recorder=lambda cfg: "AUDIO")
    assert text == "how do I set the attenuator?"
    audio, kw = model.calls[0]
    assert audio == "AUDIO" and kw["language"] == "de" and "att, kb" in kw["initial_prompt"]


def test_a_file_is_transcribed_instead_of_recording(tmp_path):
    wav = tmp_path / "q.wav"
    wav.write_bytes(b"x")
    model = _Model(["mesh scan"])
    text = el.listen(None, [], path=wav, model=model, recorder=lambda cfg: pytest.fail("no microphone for a file"))
    assert text == "mesh scan" and model.calls[0][0] == str(wav)


def test_silence_is_an_error_with_advice():
    with pytest.raises(el.ListenError, match="no speech"):
        el.listen(None, [], model=_Model(["  "]), recorder=lambda cfg: "AUDIO")


def test_missing_libraries_say_how_to_install(monkeypatch):
    import builtins

    real = builtins.__import__

    def no_audio(name, *a, **k):
        if name in ("sounddevice", "faster_whisper"):
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_audio)
    monkeypatch.setitem(el._models, "base.en", None)
    el._models.clear()
    with pytest.raises(el.ListenError, match="eco-suite\\[voice\\]"):
        el.record()
    with pytest.raises(el.ListenError, match="eco-suite\\[voice\\]"):
        el.transcribe("x.wav")


def test_listen_command_reading(tmp_path):
    wav = tmp_path / "q.wav"
    wav.write_bytes(b"x")
    f = ei._listen_request
    assert f("listen") == (None, False) and f("--listen") == (None, False)
    assert f("listen -e") == (None, True) and f(f"listen {wav}") == (str(wav), False)
    assert f(f"listen -e {wav}") == (str(wav), True)
    assert f("listen to the beam") is None  # a question
    assert f("how do I listen") is None and f("") is None


class _Stream:
    """A fake microphone: quiet, then speech, then quiet."""

    def __init__(self, levels):
        self.levels = iter(levels)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n):
        import numpy as np

        return np.full((n, 1), next(self.levels), dtype="float32"), False


def test_recording_stops_after_the_pause_and_keeps_the_speech():
    np = pytest.importorskip("numpy")
    levels = [0.001] * 3 + [0.0] * 2 + [0.2] * 5 + [0.0] * 20
    sd = types.SimpleNamespace(InputStream=lambda **kw: _Stream(levels))
    audio = el.record({"silence_s": 0.5}, sd=sd, np=np)
    assert audio.dtype == np.float32 and 1.0 < len(audio) / el.RATE < 1.6  # 0.5 s speech + lead-in + 0.5 s pause


def test_recording_without_speech_says_so():
    np = pytest.importorskip("numpy")
    sd = types.SimpleNamespace(InputStream=lambda **kw: _Stream([0.001] * 100))
    with pytest.raises(el.ListenError, match="heard nothing"):
        el.record({"wait_s": 0.0}, sd=sd, np=np)


def test_a_missing_microphone_points_to_the_file_mode():
    np = pytest.importorskip("numpy")

    def broken(**kw):
        raise OSError("Error querying device -1")

    with pytest.raises(el.ListenError, match="listen FILE.wav"):
        el.record({}, sd=types.SimpleNamespace(InputStream=broken), np=np)


def test_magic_listen_asks_the_transcript_like_a_typed_question(tmp_path, monkeypatch, capsys):
    pytest.importorskip("IPython")
    import IPython

    wav = tmp_path / "q.wav"
    wav.write_bytes(b"x")
    shell = types.SimpleNamespace(user_ns={"namespace": None}, next_input=None)
    shell.set_next_input = lambda text: setattr(shell, "next_input", text)
    monkeypatch.setattr(IPython, "get_ipython", lambda: shell)
    asked = []
    asst = ei.Assistant(None, config=ei.json.loads(ei.json.dumps(ei.DEFAULT_CONFIG)), backend=None, db_path=tmp_path / "x.sqlite")
    monkeypatch.setitem(ei._assistants, id(None), asst)
    monkeypatch.setattr(el, "listen", lambda config, names, path=None, **kw: f"how do I scan ({path})")
    monkeypatch.setattr(asst, "ask", lambda q, **kw: asked.append(q))
    ei.ei_magic(f"listen {wav}")
    assert "heard: how do I scan" in capsys.readouterr().out
    assert asked == [f"how do I scan ({wav})"]  # the transcript reached the typed-question path
    ei.ei_magic(f"listen -e {wav}")
    assert shell.next_input == f"%ei how do I scan ({wav})"
    monkeypatch.setattr(el, "listen", lambda *a, **k: (_ for _ in ()).throw(el.ListenError("eco.ei: no speech recognised")))
    ei.ei_magic("listen")
    assert "no speech recognised" in capsys.readouterr().out
