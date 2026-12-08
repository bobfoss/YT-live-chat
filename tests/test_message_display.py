from __future__ import annotations

import unittest

from yt_live_chat.message_display import message_display_fields, render_message_snippet, render_message_text


class MessageDisplayTests(unittest.TestCase):
    def test_display_fields_include_unicode_names_for_text_and_snippet(self):
        fields = message_display_fields(":thumbsup: 👍 👋🏼👩‍💻 :_yt_custom:", ":folded_<mark>hands</mark>:")
        self.assertEqual(fields, {
            "messageText": "👍 👍 👋🏼👩‍💻 :_yt_custom:",
            "snippet": "<mark>🙏</mark>",
            "emojiNames": {
                "👍": "Thumbs up", "👋🏼": "Waving hand medium-light skin tone",
                "👩‍💻": "Woman technologist", "🙏": "Folded hands",
            },
        })
        self.assertEqual(message_display_fields("Plain :_yt_custom:"), {"messageText": "Plain :_yt_custom:"})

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
