"""Display standard Unicode emoji without altering captured or indexed text."""

from __future__ import annotations

import re

from emoji import emojize


_MARK = re.compile(r"</?mark>")
_SHORTCODE_WITH_MARKS = re.compile(r":(?:[^\s:<>]|</?mark>)+:")


def render_message_text(text: str) -> str:
    return emojize(text, language="alias") if ":" in text else text


def render_message_snippet(snippet: str) -> str:
    """Move FTS marks from individual shortcode words onto the rendered emoji."""
    def render_highlighted_shortcode(match: re.Match[str]) -> str:
        fragment = match.group()
        marks = _MARK.findall(fragment)
        if not marks:
            return fragment
        shortcode = _MARK.sub("", fragment)
        symbol = render_message_text(shortcode)
        if symbol == shortcode:
            return fragment
        # Preserve highlight spans that cross either end of the shortcode.
        start = "" if marks[0] == "</mark>" else "<mark>"
        end = "" if marks[-1] == "<mark>" else "</mark>"
        return f"{start}{symbol}{end}"

    if ":" in snippet and "<mark>" in snippet:
        snippet = _SHORTCODE_WITH_MARKS.sub(render_highlighted_shortcode, snippet)
    return render_message_text(snippet)
