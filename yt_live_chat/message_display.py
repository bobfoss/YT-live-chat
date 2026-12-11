"""Display standard Unicode emoji without altering captured or indexed text."""

from __future__ import annotations

import re
from typing import Any

from emoji import EmojiMatch, analyze, emojize

FTS_MARK_START = "\ufdd0"
FTS_MARK_END = "\ufdd1"


def render_message_text(text: str) -> str:
    return emojize(text, language="alias") if ":" in text else text


def render_message_snippet(snippet: str, start_mark: str = "<mark>", end_mark: str = "</mark>") -> str:
    """Move FTS marks from individual shortcode words onto the rendered emoji."""
    marks_pattern = f"{re.escape(start_mark)}|{re.escape(end_mark)}"
    mark = re.compile(marks_pattern)
    shortcode_pattern = re.compile(rf":(?:{marks_pattern}|[^\s:<>])+:")

    def render_highlighted_shortcode(match: re.Match[str]) -> str:
        fragment = match.group()
        marks = mark.findall(fragment)
        if not marks:
            return fragment
        shortcode = mark.sub("", fragment)
        symbol = render_message_text(shortcode)
        if symbol == shortcode:
            return fragment
        # Preserve highlight spans that cross either end of the shortcode.
        start = "" if marks[0] == end_mark else start_mark
        end = "" if marks[-1] == start_mark else end_mark
        return f"{start}{symbol}{end}"

    if ":" in snippet and start_mark in snippet:
        snippet = shortcode_pattern.sub(render_highlighted_shortcode, snippet)
    return render_message_text(snippet)


def message_display_fields(text: str, snippet: str | None = None, *, structured: bool = False) -> dict[str, Any]:
    """Return rendered text and the package's names for its visible emoji."""
    fields = {"messageText": render_message_text(text)}
    if snippet is not None:
        if structured:
            fields.update(message_hit_fields(snippet))
        else:
            fields["snippet"] = render_message_snippet(snippet)
    names: dict[str, str] = {}
    for rendered in dict.fromkeys([fields["messageText"], fields.get("snippet", "")]):
        if rendered.isascii():
            continue
        for _, match in analyze(rendered):
            if isinstance(match, EmojiMatch) and match.data and (code := match.data.get("en")):
                name = code.strip(":").replace("_", " ")
                names[match.emoji] = name[:1].upper() + name[1:]
    return {**fields, "emojiNames": names} if names else fields


def message_hit_fields(snippet: str) -> dict[str, str]:
    marked = render_message_snippet(snippet, FTS_MARK_START, FTS_MARK_END)
    return {"field": "message", "markedText": marked,
            "snippet": marked.replace(FTS_MARK_START, "<mark>").replace(FTS_MARK_END, "</mark>")}
