"""eco.ei_listen -- `%ei listen`: ask a question by voice.

Records from the microphone until you stop talking (or transcribes an audio
file: `%ei listen question.wav`, for a machine without a microphone, e.g.
over ssh) and turns it into text with a local Whisper model. Nothing leaves
the machine for this step. The text then goes through the ordinary %ei path.

Needs the optional extra:  pip install "eco-suite[voice]"
(faster-whisper for the recognition, sounddevice for the microphone; the
latter needs the system's PortAudio library).

Device names ("att", "kb.ver") are hard for a recogniser; the session's
names are given to it as a spelling hint. Check what it heard: `%ei listen -e`
puts the text at the next prompt to edit before it is asked.

Config "listen" (~/.eco/ei.json): model ("base.en"; "small.en" is slower and
better), language ("en"), silence_s (how long a pause ends the question),
max_s (the longest recording), wait_s (how long to wait for you to start).
"""

import time

DEFAULTS = {"model": "base.en", "language": "en", "silence_s": 1.2, "max_s": 30.0, "wait_s": 8.0}
RATE = 16000
HINT_CHARS = 400

INSTALL_HELP = 'eco.ei: speech input needs the optional extra: pip install "eco-suite[voice]"'
NO_MIC_HELP = (
    "eco.ei: no microphone found here (a remote session?). `%ei listen FILE.wav` transcribes a recording; "
    "{why}"
)


class ListenError(RuntimeError):
    """Nothing to transcribe or no way to; the message says what to do."""


def settings(config):
    cfg = dict(DEFAULTS)
    cfg.update((config or {}).get("listen") or {})
    return cfg


def spelling_hint(names, limit=HINT_CHARS):
    """A recogniser prompt that spells the session's device names: 'eco devices: att, kb, ...'."""
    out, size = [], len("eco devices: ")
    for name in names:
        if len(name) < 2 or name.startswith("_"):
            continue
        if size + len(name) + 2 > limit:
            break
        out.append(name)
        size += len(name) + 2
    return "eco devices: " + ", ".join(out) if out else ""


def clean_text(text):
    """The transcript as one line of a question (no leading dashes: those would be an %ei option)."""
    text = " ".join((text or "").split())
    return text.lstrip("-– ").strip()


def record(cfg=None, sd=None, np=None):
    """Mono float32 audio at 16 kHz from the default microphone: starts when speech
    does, ends after `silence_s` of quiet (or `max_s`). ListenError when nothing was said."""
    cfg = {**DEFAULTS, **(cfg or {})}
    try:
        if np is None:
            import numpy as np
        if sd is None:
            import sounddevice as sd
    except ImportError as exc:
        raise ListenError(INSTALL_HELP) from exc
    except OSError as exc:  # PortAudio itself is missing
        raise ListenError(NO_MIC_HELP.format(why=f"PortAudio is not available ({exc}).")) from exc
    block = int(RATE * 0.1)
    chunks, quiet, started, noise = [], 0.0, False, []
    t0 = time.time()
    try:
        with sd.InputStream(samplerate=RATE, channels=1, dtype="float32", blocksize=block) as stream:
            while time.time() - t0 < cfg["max_s"]:
                data, _overflow = stream.read(block)
                data = np.asarray(data, dtype="float32").reshape(-1)
                level = float(np.sqrt(np.mean(data**2))) if data.size else 0.0
                if len(noise) < 3:  # the first 0.3 s set the room's noise level
                    noise.append(level)
                    chunks.append(data)
                    continue
                loud = level > max(0.01, 3 * (sum(noise) / len(noise)))
                if loud:
                    started, quiet = True, 0.0
                elif started:
                    quiet += 0.1
                elif time.time() - t0 > cfg["wait_s"]:
                    raise ListenError("eco.ei: heard nothing: is the microphone on?")
                chunks.append(data)
                if started and quiet >= cfg["silence_s"]:
                    break
    except ListenError:
        raise
    except Exception as exc:  # no device, busy, permission
        raise ListenError(NO_MIC_HELP.format(why=f"{type(exc).__name__}: {exc}")) from exc
    if not started:
        raise ListenError("eco.ei: heard nothing: is the microphone on?")
    return np.concatenate(chunks)


_models = {}


def _whisper(name):
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise ListenError(INSTALL_HELP) from exc
    if name not in _models:
        _models[name] = WhisperModel(name, device="cpu", compute_type="int8")
    return _models[name]


def transcribe(audio, cfg=None, hint="", model=None):
    """Text of `audio` (a file path or a float32 array at 16 kHz) with a local
    Whisper model; `model` is any object with faster-whisper's transcribe()."""
    cfg = {**DEFAULTS, **(cfg or {})}
    if model is None:
        model = _whisper(cfg["model"])
    segments, _info = model.transcribe(
        audio, language=cfg["language"], initial_prompt=hint or None, vad_filter=True, beam_size=5
    )
    text = clean_text(" ".join(s.text for s in segments))
    if not text:
        raise ListenError("eco.ei: no speech recognised")
    return text


def listen(config=None, names=(), path=None, model=None, recorder=None):
    """The transcript of a file (path) or of the microphone (recorder replaces
    record() in tests); names: the session's device names, as a spelling hint."""
    cfg = settings(config)
    hint = spelling_hint(names)
    audio = str(path) if path else (recorder or record)(cfg)
    return transcribe(audio, cfg, hint=hint, model=model)
