"""eco.ei_render: %ei's answers rendered by rich, block by block, as they stream."""

import io
import re

import pytest

pytest.importorskip("rich")

import eco.ei as ei
import eco.ei_render as er
from test_ei_wait import _screen

ANSWER = """# Moving the attenuator

Use `att.set_transmission`:

```python
att.set_transmission(0.1)

att.wait()
```

1. first
2. second

   indented, still the second item

| a | b |
|---|---|
| 1 | 2 |

> a quote
"""


def _plain(text):
    """Colours and links dropped; cursor movement kept for _screen."""
    return re.sub(r"\x1b\[[\d;]*m|\x1b\]8;[^\x1b]*\x1b\\", "", text)


def test_blocks_end_at_the_margin_after_a_blank_line_outside_code():
    blocks, rest = er.split_blocks(ANSWER)
    assert blocks[0] == "# Moving the attenuator"
    assert blocks[1] == "Use `att.set_transmission`:"
    assert blocks[2].startswith("```python") and blocks[2].endswith("```")  # the blank line inside stays
    assert blocks[3].startswith("1. first") and "indented, still the second item" in blocks[3]
    assert blocks[4].startswith("| a | b |")
    assert rest.strip() == "> a quote"  # the last block may still grow

    blocks, rest = er.split_blocks(ANSWER, final=True)
    assert blocks[-1] == "> a quote" and rest == ""


def test_an_unclosed_code_block_and_a_growing_line_are_not_split():
    blocks, rest = er.split_blocks("text\n\n```\ncode\n\nmore code")
    assert blocks == ["text"] and rest.startswith("```") and rest.endswith("more code")
    blocks, rest = er.split_blocks("one\n\ntw")  # "tw" may still become a line of its own
    assert blocks == [] and rest == "one\n\ntw"


def _printer(columns=80, lines=24):
    out = io.StringIO()
    return out, er.RichStreamPrinter(out, columns=lambda: columns, lines=lambda: lines)


def test_streamed_piece_by_piece_ends_as_rendered_whole(monkeypatch):
    monkeypatch.setattr(er, "REDRAW_S", 0)
    out, p = _printer()
    for i in range(0, len(ANSWER), 7):
        p.write(ANSWER[i:i + 7])
    p.finish()
    screen = [line.rstrip() for line in _screen(_plain(out.getvalue()))]
    text = "\n".join(screen)
    assert screen[0].startswith("Moving the attenuator")  # at the left margin, not centred
    assert "#" not in text and "```" not in text and "|---" not in text
    assert text.count("att.set_transmission(0.1)") == 1  # the live area left nothing behind
    assert text.count("indented, still the second item") == 1
    assert "a quote" in text and text.count("first") == 1
    assert p.erase() is False and p.started


def test_code_is_highlighted_and_nothing_is_wider_than_allowed(monkeypatch):
    out, p = _printer(columns=200)
    p.write("x " * 150 + "\n\n```python\nimport os\n```\n")
    p.finish()
    raw = out.getvalue()
    assert "\x1b[" in raw  # colours
    assert max(len(line) for line in _screen(_plain(raw))) <= er.MAX_WIDTH


def test_a_block_taller_than_the_screen_shows_its_last_lines_while_written(monkeypatch):
    monkeypatch.setattr(er, "REDRAW_S", 0)
    out, p = _printer(lines=10)
    p.write("\n".join(f"- item {i}" for i in range(40)))  # one list, still being written
    live = [line for line in _screen(_plain(out.getvalue())) if line.strip()]
    assert len(live) <= 7 and "item 39" in live[-1] and "item 30" not in "".join(live)
    p.finish()
    final = "\n".join(_screen(_plain(out.getvalue())))
    assert all(f"item {i}" in final for i in range(40))


def test_the_answer_is_rendered_by_rich_in_a_terminal(tmp_path, monkeypatch):
    import sys

    import eco.ei_wait as ew
    from test_ei_wait import _assistant, _MarkdownBackend, _Tty

    monkeypatch.setattr(ew, "in_terminal", lambda out=None: isinstance(out, _Tty))
    a = _assistant(tmp_path, 0)
    a.config["render"] = "rich"
    a._backend = _MarkdownBackend(3)
    tty = _Tty()
    monkeypatch.setattr(sys, "stdout", tty)
    ei._print_answer(a, "q")
    screen = _screen(_plain(tty.getvalue()))
    assert [line.strip() for line in screen[:1]] == ["line 0 line 1 line 2"]  # one paragraph
    assert not any("**" in line for line in screen) and "\x1b[1m" in tty.getvalue()
