from __future__ import annotations

import unittest

from yt_live_chat.message_display import render_message_snippet, render_message_text


class MessageDisplayTests(unittest.TestCase):
    def test_known_shortcodes_and_aliases_render_but_unknowns_are_preserved(self):
        self.assertEqual(
            render_message_text(":hugging_face::folded_hands: :thumbsup: 👋🏼 :_yt_custom:"),
            "🤗🙏 👍 👋🏼 :_yt_custom:",
        )
        self.assertEqual(render_message_text("at 12:34:56 <em>hi</em>"), "at 12:34:56 <em>hi</em>")

    def test_search_highlights_can_split_a_shortcode(self):
        self.assertEqual(
            render_message_snippet("<mark>hi</mark> :<mark>face</mark>_with_tears_of_joy::heart:"),
            "<mark>hi</mark> <mark>😂</mark>❤️",
        )
        self.assertEqual(
            render_message_snippet("<mark>hi :face</mark>_with_tears_of_joy: there"),
            "<mark>hi 😂</mark> there",
        )
        self.assertEqual(
            render_message_snippet(":hugging_<mark>face: there</mark> :_yt_<mark>custom</mark>:"),
            "<mark>🤗 there</mark> :_yt_<mark>custom</mark>:",
        )
