"""eco.ei_render -- %ei's answers in a terminal, rendered by rich as they stream.

The answer is Markdown. It is split into blocks (paragraphs, lists, headings,
code blocks) as it arrives. A block is complete when the next one starts: a
line at the left margin after a blank line, outside a code block (indented
lines after a blank line still belong to the list item above). Each complete
block is printed for good, rendered by rich: headings, lists, quotes,
tables, links, and code blocks with Python highlighting on a background of
their own. The block being written is shown rendered below them, redrawn as
words arrive, in a small area of its own (its last lines when it is taller
than the screen). Nothing that was printed is ever erased, so an answer of
any length ends up rendered whole in the scrollback.

Only for a real terminal; notebooks and captured output get the plain text.
"""

import io
import shutil
import time

#: paragraphs are not wrapped wider than this, however wide the terminal
MAX_WIDTH = 110
#: the area of the block being written is redrawn at most this often (s)
REDRAW_S = 0.08
#: pygments styles for the code blocks, by terminal background
CODE_THEMES = {"dark": "monokai", "light": "friendly"}

_STYLES = {
    "markdown.h1": "bold bright_magenta underline",
    "markdown.h2": "bold bright_magenta",
    "markdown.h3": "bold magenta",
    "markdown.h4": "bold",
    "markdown.h5": "bold",
    "markdown.h6": "italic",
    "markdown.block_quote": "italic bright_black",
    "markdown.hr": "bright_black",
    "markdown.link": "underline bright_blue",
    "markdown.link_url": "bright_blue",
    "markdown.item.bullet": "bold bright_magenta",
    "markdown.item.number": "bold bright_magenta",
}


def _markdown_class():
    """rich's Markdown with every heading at the left margin (h1 is centred
    in rich, which looks lost in a console)."""
    from rich.markdown import Heading, Markdown

    class LeftHeading(Heading):
        LEVEL_ALIGN = {tag: "left" for tag in Heading.LEVEL_ALIGN}

    class EiMarkdown(Markdown):
        elements = {**Markdown.elements, "heading_open": LeftHeading}

    return EiMarkdown


def split_blocks(text, final=False):
    """(complete blocks, the rest) of streamed Markdown `text`. A block ends
    where a line at the left margin follows a blank line, outside a code
    block; with final, the rest is a block too."""
    lines = text.split("\n")
    complete, tail = lines[:-1], lines[-1]  # the last line may still grow
    blocks, start, fence, blank_before, content = [], 0, None, False, False
    for i, line in enumerate(complete):
        stripped = line.strip()
        if fence is None and content and blank_before and stripped and not line[0].isspace():
            blocks.append("\n".join(complete[start:i]).strip("\n"))
            start, content = i, False
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            if fence is None:
                fence = marker
            elif marker == fence:
                fence = None
        blank_before = not stripped
        content = content or bool(stripped)
    rest = "\n".join(complete[start:] + [tail])
    if final:
        if rest.strip():
            blocks.append(rest.strip("\n"))
        rest = ""
    return blocks, rest


class RichStreamPrinter:
    """Same interface as eco.ei_wait.StreamPrinter: write(piece) as the answer
    streams, finish() at its end; erase() is never possible (False), so a
    corrected answer follows the first one."""

    def __init__(self, out, style="dark", columns=None, lines=None):
        from rich.console import Console
        from rich.theme import Theme

        self.out = out
        self.columns = columns or (lambda: shutil.get_terminal_size().columns)
        self.lines = lines or (lambda: shutil.get_terminal_size().lines)
        self.code_theme = CODE_THEMES.get(style, CODE_THEMES["dark"])
        self.theme = Theme(_STYLES)
        # colours as the terminal can show them ($COLORTERM, $TERM)
        self.color_system = Console(file=io.StringIO(), force_terminal=True).color_system
        self.markdown = _markdown_class()
        self.pending = ""
        self.started = False
        self.clean = True  # kept for StreamPrinter's interface
        self.rows = 0
        self._printed_blocks = 0
        self._live_height = 0
        self._drawn_at = 0.0

    # -- rendering -------------------------------------------------------------------

    def render(self, text):
        """`text` (Markdown) rendered for this terminal: a string with escapes."""
        from rich.console import Console

        width = max(20, min(self.columns(), MAX_WIDTH))
        buf = io.StringIO()
        console = Console(file=buf, force_terminal=True, color_system=self.color_system, width=width,
                          theme=self.theme, highlight=False, emoji=False, soft_wrap=False)
        console.print(self.markdown(text, code_theme=self.code_theme, hyperlinks=True,
                                    inline_code_lexer="python", inline_code_theme=self.code_theme))
        return buf.getvalue()

    # -- the stream ------------------------------------------------------------------

    def write(self, text):
        if not text:
            return
        self.started = True
        self.pending += text
        blocks, self.pending = split_blocks(self.pending)
        if blocks:
            self._clear_live()
            for block in blocks:
                self._print_block(block)
        self._draw_live(force=bool(blocks))

    def finish(self):
        """The rest as the last block; the area of the block being written goes."""
        self._clear_live()
        blocks, self.pending = split_blocks(self.pending, final=True)
        for block in blocks:
            self._print_block(block)
        self.out.flush()

    def erase(self):
        return False

    # -- drawing ---------------------------------------------------------------------

    def _print_block(self, block):
        rendered = self.render(block).rstrip("\n")
        if not rendered.strip():
            return
        text = ("\n" if self._printed_blocks else "") + rendered + "\n"
        self.out.write(text)
        self._printed_blocks += 1
        self.rows += text.count("\n")

    def _draw_live(self, force=False):
        if not self.pending.strip():
            self.out.flush()
            return
        now = time.monotonic()
        if not force and now - self._drawn_at < REDRAW_S:
            return
        self._drawn_at = now
        lines = self.render(self.pending).rstrip("\n").split("\n")
        room = max(3, self.lines() - 3)
        if len(lines) > room:  # taller than the screen: its last lines
            lines = lines[-room:]
        lead = "\n" if self._printed_blocks else ""
        self._erase_live()
        self.out.write(lead + "\n".join(lines))
        self.out.flush()
        self._live_height = len(lines) + (1 if lead else 0)

    def _erase_live(self):
        if self._live_height:
            up = self._live_height - 1
            self.out.write((f"\x1b[{up}A" if up else "") + "\r\x1b[J")
            self._live_height = 0

    def _clear_live(self):
        self._erase_live()
        self.out.flush()
