from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from yt_live_chat.jsonl import parse_chat_jsonl, summarize_chat_actions

from tests.fixtures import CHAT_JSONL


class JsonlTests(unittest.TestCase):
    def test_parser_preserves_actions_and_classifies_user_messages(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "chat.jsonl"
            path.write_text(CHAT_JSONL, encoding="utf-8")

            parsed = parse_chat_jsonl(path)

            self.assertEqual(parsed.source_line_count, 3)
            self.assertEqual(len(parsed.actions), 3)
            self.assertEqual(parsed.message_count, 2)
            self.assertEqual(parsed.author_count, 2)
            self.assertEqual(parsed.first_offset_ms, 0)
            self.assertEqual(parsed.last_offset_ms, 1_482_532)
            self.assertEqual(parsed.actions[0].is_message, False)
            self.assertEqual(parsed.actions[1].message_text, "good morning")
            self.assertEqual(parsed.actions[2].message_text, ":heart:")
            self.assertEqual(
                parsed.actions[2].renderer_type,
                "liveChatTextMessageRenderer",
            )

    def test_parser_rejects_a_malformed_line_without_partial_results(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "chat.jsonl"
            path.write_text(CHAT_JSONL + "{broken\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "line 4"):
                parse_chat_jsonl(path)

    def test_action_summary_reports_known_types_and_keeps_unknowns_separate(self) -> None:
        extra_actions = [
            {"markChatItemAsDeletedAction": {"targetItemId": "message-1"}},
            {"markChatItemsByAuthorAsDeletedAction": {"externalChannelId": "UCauthor2"}},
            {"addBannerToLiveChatCommand": {}},
            {"removeBannerForLiveChatCommand": {}},
            {"replaceLiveChatRendererAction": {"replacement": {"liveChatRestrictedParticipationRenderer": {}}}},
            {"addChatItemAction": {"item": {"liveChatModeChangeMessageRenderer": {}}}},
            {"addChatItemAction": {"item": {"liveChatPlaceholderItemRenderer": {}}}},
            {"addChatItemAction": {}},
            {"futureChatAction": {}},
            {"addChatItemAction": {"item": {"liveChatPaidStickerRenderer": {}}}},
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "chat.jsonl"
            row = {"replayChatItemAction": {"videoOffsetTimeMsec": "1000", "actions": extra_actions}}
            path.write_text(CHAT_JSONL + json.dumps(row) + "\n", encoding="utf-8")
            parsed = parse_chat_jsonl(path)

        self.assertEqual(parsed.source_line_count, 4)
        self.assertEqual(
            summarize_chat_actions(parsed),
            "13 chat actions: 3 messages, 2 banner updates, 1 chat display update, "
            "1 chat mode change, 2 moderation events, 2 other actions, 1 placeholder, 1 system notice",
        )

    def test_action_summary_handles_single_message(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "chat.jsonl"
            path.write_text(CHAT_JSONL.splitlines()[1] + "\n", encoding="utf-8")
            parsed = parse_chat_jsonl(path)

        self.assertEqual(summarize_chat_actions(parsed), "1 chat action: 1 message")


if __name__ == "__main__":
    unittest.main()
