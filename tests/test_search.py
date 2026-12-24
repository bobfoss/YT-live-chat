from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from yt_live_chat.database import connect, fts_expression, initialize_database, record_replay_observation, store_replay_capture
from yt_live_chat.jsonl import parse_chat_jsonl
from yt_live_chat.plugin import create_plugin
from tests.fixtures import CHAT_JSONL


class SearchTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = initialize_database(self.root / "chat.sqlite3")
        self.plugin = create_plugin()
        self.plugin._database_path = self.database
        self.lookups = []

        def videos(ids):
            self.lookups.append(list(ids))
            return [{"video_id": key, "title": f"Video {key}"} for key in ids]

        self.plugin._library_videos = videos
        self.capture("abcdefghijk", "good morning", "2026-01-01")
        self.capture("lmnopqrstuv", "morning sunshine", "2026-02-01")

    def capture(self, video_id, message, day, *, dates=True, chat_jsonl=CHAT_JSONL):
        text = chat_jsonl.replace("good morning", message)
        path = self.root / "chat.jsonl"
        path.write_text(text, encoding="utf-8")
        return store_replay_capture(
            self.database, video_id, source_path="chat.jsonl",
            source_sha256=hashlib.sha256(text.encode()).hexdigest(), source_bytes=len(text.encode()),
            yt_dlp_version="test", parsed=parse_chat_jsonl(path), started_at=f"{day}T03:00:00Z",
            broadcast_started_at=f"{day}T01:00:00Z" if dates else None,
            broadcast_ended_at=f"{day}T02:00:00Z" if dates else None,
            broadcast_status_checked_at=None,
        )

    def collection(self, **params):
        code, payload = self.plugin.handle_api("GET", "collection", {key: [str(value)] for key, value in params.items()})
        self.assertEqual(code, 200)
        return payload

    def test_blank_global_omits_cards_but_collection_browses_and_facets_keep_presence(self):
        self.assertEqual(self.plugin.search_result_descriptors("  "), [])
        self.assertEqual(self.lookups, [])
        self.assertEqual(self.plugin.filter_videos(""), {
            "video_ids": frozenset({"abcdefghijk", "lmnopqrstuv"}), "search_match_ids": frozenset(),
        })
        page = self.collection()
        self.assertEqual(page["total"], 2)
        self.assertTrue(page["totalIsExact"])
        self.assertEqual([item["video_id"] for item in page["results"]], ["lmnopqrstuv", "abcdefghijk"])
        self.assertEqual(len(page["results"][0]["messages"]), 2)

    def test_prefix_matches_only_message_text_and_all_authors_are_eligible(self):
        self.assertEqual(self.plugin.filter_videos("morn")["search_match_ids"], {"abcdefghijk", "lmnopqrstuv"})
        self.assertEqual(self.plugin.filter_videos("good morn")["search_match_ids"], {"abcdefghijk"})
        self.assertEqual(self.plugin.filter_videos("heart")["search_match_ids"], {"abcdefghijk", "lmnopqrstuv"})
        for query in ("replay", "First author", "Video", "!!!", "123456", '" OR *'):
            with self.subTest(query=query):
                self.assertEqual(self.plugin.search_result_descriptors(query), [])
                self.assertEqual(self.collection(q=query)["total"], 0)

    @unittest.skipIf(fts_expression is None, "Requires YTL search_phrases_v1")
    def test_phrase_order_and_highlights_across_collection_and_playable_search(self):
        self.capture("12345678901", "live stream from the festival", "2026-03-01")
        self.capture("12345678902", "festival live new stream", "2026-03-02")
        query = 'fest "live stream"'
        self.assertEqual(self.plugin.filter_videos(query)["search_match_ids"], {"12345678901"})
        self.assertEqual(self.collection(q=query)["total"], 1)
        self.assertEqual(self.collection(q='"stream live"')["total"], 0)
        self.assertEqual(self.collection(q='"live str"')["total"], 0)
        page = self.collection(q="fest", excluded_terms='"live stream"')
        self.assertEqual([r["video_id"] for r in page["results"]], ["12345678902"])
        lines = self.plugin.channel_search_lines(["12345678901"], query)["12345678901"]
        self.assertIn("\ufdd0live stream\ufdd1", lines[0]["markedText"])

    def test_exclusions_apply_to_the_entire_chat_before_paging_and_counts(self):
        self.plugin._account_identity = Mock(return_value={"channel_id": "UCauthor1"})
        for query in ("", "morn"):
            page = self.collection(q=query, excluded_terms="sunshine", limit=1, offset=1)
            self.assertEqual((page["total"], page["offset"]), (1, 0))
            self.assertEqual(page["results"][0]["video_id"], "abcdefghijk")
        counts = self.plugin.handle_api("GET", "filter-counts", {"q": ["morn"], "excluded_terms": ["sunshine"]})
        self.assertEqual(counts, (200, {"filterCounts": {"own": 1, "others": 0}}))
        self.assertEqual(self.collection(q="morn", excluded_terms="heart")["total"], 0)

    def test_detail_messages_ignore_collection_author_filters_and_identity(self):
        self.plugin._account_identity = Mock(side_effect=RuntimeError("offline"))
        for own, others in (("1", "0"), ("0", "1"), ("0", "0")):
            params = {"own": [own], "others": [others]}
            code, page = self.plugin.handle_api("GET", "videos/abcdefghijk/messages", params)
            self.assertEqual(code, 200)
            self.assertEqual(page["total"], 2)
            code, page = self.plugin.handle_api(
                "GET", "videos/abcdefghijk/messages/search", dict(params, q=["heart"]),
            )
            self.assertEqual(code, 200)
            self.assertEqual(page["total"], 1)
        self.plugin._account_identity.assert_not_called()

    def test_emoji_render_in_detail_collection_global_and_own_messages(self):
        self.capture("abcdefghijk", ":face_with_tears_of_joy: :_yt_custom:", "2026-06-01")
        self.plugin._account_identity = Mock(return_value={"channel_id": "UCauthor1"})
        meta = self.collection(own=1, others=0)["results"][0]
        self.assertEqual(meta["messages"][0]["messageText"], "😂 :_yt_custom:")
        _, own = self.own_page(meta["capture_id"])
        self.assertEqual(own["messages"][0]["messageText"], "😂 :_yt_custom:")
        _, messages = self.plugin.handle_api("GET", "videos/abcdefghijk/messages", {})
        _, detail = self.plugin.handle_api("GET", "videos/abcdefghijk/messages/search", {"q": ["tears"]})
        self.assertEqual(detail["matches"][0]["snippet"], "<mark>😂</mark> :_yt_custom:")
        global_cards = self.plugin.hydrate_search_results(["chat:abcdefghijk"], "tears")
        global_card = global_cards["chat:abcdefghijk"]
        self.assertEqual(global_card["messages"][0]["snippet"], "<mark>😂</mark> :_yt_custom:")
        for rows in (meta["messages"], own["messages"], messages["messages"], detail["matches"], global_card["messages"]):
            self.assertEqual(rows[0]["emojiNames"], {"😂": "Face with tears of joy"})
        conn = connect(self.database, read_only=True)
        try:
            text = conn.execute("SELECT message_text FROM chat_actions WHERE capture_id=? AND sequence=1",
                                (meta["capture_id"],)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(text, ":face_with_tears_of_joy: :_yt_custom:")

    def test_descriptors_group_current_chat_with_broadcast_dates_and_no_likes(self):
        rows = self.plugin.search_result_descriptors("morn")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], {
            "id": "chat:abcdefghijk", "video_id": "abcdefghijk", "title": "Video abcdefghijk",
            "oldest_at": "2026-01-01T01:00:00Z", "newest_at": "2026-01-01T02:00:00Z", "like_count": None,
        })
        self.assertEqual(len({row["id"] for row in rows}), 2)
        self.capture("ZYXWVUTSRQP", "morning", "2026-03-01", dates=False)
        fallback = self.plugin.search_result_descriptors("morn")
        item = next(row for row in fallback if row["video_id"] == "ZYXWVUTSRQP")
        self.assertEqual(item["oldest_at"], item["newest_at"])
        self.assertTrue(item["newest_at"].endswith("Z"))

    def test_only_requested_cards_are_hydrated_with_matching_excerpt_and_offset(self):
        items = self.plugin.hydrate_search_results(["chat:abcdefghijk", "chat:missing", "invalid"], "good morn")
        self.assertEqual(list(items), ["chat:abcdefghijk"])
        message = items["chat:abcdefghijk"]["messages"][0]
        self.assertEqual(message["offsetMs"], 20485)
        self.assertIn("<mark>morning</mark>", message["snippet"])
        self.assertEqual(self.plugin.hydrate_search_results(["chat:abcdefghijk"], "unmatched"), {})
        self.assertEqual(self.plugin.hydrate_search_results([], "morning"), {})

    def test_channel_candidates_scope_existing_chat_results(self):
        global_rows = self.plugin.search_result_descriptors("morn")
        ids = frozenset({"abcdefghijk"})
        self.assertEqual(
            self.plugin.scoped_search_result_descriptors("morn", video_ids=ids),
            [row for row in global_rows if row["video_id"] in ids],
        )
        self.assertEqual(self.plugin.scoped_search_result_descriptors("morn", video_ids=frozenset()), [])
        lines = self.plugin.channel_search_lines(list(ids), "morn")["abcdefghijk"]
        self.assertIn("<mark>", lines[0]["snippet"])
        status, page = self.plugin.handle_api("GET", "videos/abcdefghijk/messages", {"around": [lines[0]["target"]]})
        self.assertEqual(status, 200)
        self.assertTrue(any(row["messageId"] == lines[0]["target"] or
                            f'{page["captureId"]}:{row["sequence"]}' == lines[0]["target"] for row in page["messages"]))

    def test_superseded_captures_and_status_changes_invalidate_cached_matches(self):
        self.assertEqual(self.plugin.filter_videos("good")["search_match_ids"], {"abcdefghijk"})
        self.capture("abcdefghijk", "a replacement conversation", "2026-04-01")
        self.assertEqual(self.plugin.filter_videos("good")["search_match_ids"], set())
        self.assertEqual(self.plugin.search_result_descriptors("good"), [])
        self.assertEqual(self.plugin.hydrate_search_results(["chat:abcdefghijk"], "good"), {})
        self.assertEqual(self.collection(q="replacement")["total"], 1)
        record_replay_observation(self.database, "abcdefghijk", "unavailable")
        self.assertEqual(self.collection(q="replacement")["total"], 0)
        self.assertEqual(self.plugin.filter_videos("")["video_ids"], {"lmnopqrstuv"})
        self.assertEqual(self.plugin.status()["searchCatalogCount"], 1)

    def test_collection_orders_and_pages_before_hydration(self):
        first = self.collection(q="morn", sort="oldest", limit=1)
        second = self.collection(q="morn", sort="oldest", limit=1, offset=1)
        self.assertEqual(first["results"][0]["id"], "chat:abcdefghijk")
        self.assertEqual(second["results"][0]["id"], "chat:lmnopqrstuv")
        self.assertEqual(first["total"], second["total"])
        self.assertEqual(self.collection(q="morn", limit=1, offset=99)["offset"], 1)
        self.assertEqual(self.collection(q="missing", limit=1, offset=99)["offset"], 0)
        for params in ({"limit": ["0"]}, {"limit": ["501"]}, {"offset": ["-1"]}, {"sort": ["most_liked"]}):
            self.assertEqual(self.plugin.handle_api("GET", "collection", params)[0], 400)

    def test_author_options_filter_messages_not_capture_presence(self):
        identity = self.plugin._account_identity = Mock(return_value={"channel_id": "UCauthor1"})
        own = {"own": True, "others": False}
        others = {"own": False, "others": True}
        self.assertEqual(self.plugin.search_result_descriptors("heart", filters=own), [])
        self.assertEqual(len(self.plugin.search_result_descriptors("morn", filters=own)), 2)
        self.assertEqual(self.plugin.search_result_descriptors("morn", filters=others), [])
        self.assertEqual(len(self.plugin.search_result_descriptors("heart", filters=others)), 2)
        for filters in (own, others, {"own": False, "others": False}):
            self.assertEqual(self.plugin.filter_videos("morn", filters=filters)["video_ids"],
                             {"abcdefghijk", "lmnopqrstuv"})
        for options, author in (({"own": 1, "others": 0}, "UCauthor1"), ({"own": 0, "others": 1}, "UCauthor2")):
            page = self.collection(**options)
            self.assertEqual(page["total"], 2)
            self.assertEqual({message["authorChannelId"] for card in page["results"] for message in card["messages"]}, {author})
        self.assertEqual(self.collection(own=0, others=0)["total"], 0)
        self.assertEqual(self.plugin.hydrate_search_results(["chat:abcdefghijk"], "morn", filters=others), {})
        self.assertEqual(self.plugin.hydrate_search_results(["chat:abcdefghijk"], "morn", filters=own)["chat:abcdefghijk"]["messages"][0]["authorChannelId"], "UCauthor1")
        identity.reset_mock()
        self.plugin.search_result_descriptors("morn")
        self.plugin.search_result_descriptors("", filters=own)
        self.plugin.filter_videos("", filters=own)
        self.collection()
        self.collection(own=0, others=0)
        identity.assert_not_called()

    def test_explicit_video_filter_requires_messages_in_the_selected_author_bucket(self):
        other = "zyxwvutsrqp"
        self.capture(other, "only others", "2026-03-01", chat_jsonl=CHAT_JSONL.replace("UCauthor1", "UCauthor2"))
        videos = frozenset({"abcdefghijk", "lmnopqrstuv", other})
        identity = self.plugin._account_identity = Mock(return_value={"channel_id": "UCauthor1"})
        for enabled, expected in ((True, videos), (False, frozenset())):
            self.assertEqual(self.plugin.restrict_video_filter(videos, filters={"own": enabled, "others": enabled}), expected)
        identity.assert_not_called()
        self.assertEqual(self.plugin.restrict_video_filter(videos, filters={"own": True, "others": False}), videos - {other})
        self.assertEqual(self.plugin.restrict_video_filter(videos, filters={"own": False, "others": True}), videos)
        self.assertEqual(self.plugin.filter_videos("")["video_ids"], videos)
        identity.side_effect = RuntimeError("offline")
        with self.assertRaisesRegex(RuntimeError, "Own-only"):
            self.plugin.restrict_video_filter(videos, filters={"own": True, "others": False})
        identity.side_effect = None
        self.assertEqual(self.plugin.restrict_video_filter(videos, filters={"own": True, "others": False}), videos - {other})

    def test_author_cache_tracks_identity_and_current_capture_and_fails_closed(self):
        self.plugin._account_identity = Mock(return_value={"channel_id": "UCauthor1"})
        own = {"others": False}
        self.assertEqual(len(self.plugin.search_result_descriptors("morn", filters=own)), 2)
        self.plugin._account_identity.return_value = {"channel_id": "UCauthor2"}
        self.assertEqual(self.plugin.search_result_descriptors("morn", filters=own), [])
        self.assertEqual(len(self.plugin.search_result_descriptors("heart", filters=own)), 2)
        self.capture("abcdefghijk", "replacement", "2026-05-01")
        self.plugin._account_identity.return_value = {"channel_id": "UCauthor1"}
        self.assertEqual(len(self.plugin.search_result_descriptors("morn", filters=own)), 1)
        self.plugin._account_identity.side_effect = RuntimeError("Identity unavailable")
        self.assertEqual(self.plugin.handle_api("GET", "collection", {"others": ["0"]})[0], 503)
        self.assertEqual(self.collection()["total"], 2)
        with self.assertRaises(RuntimeError):
            self.plugin.search_result_descriptors("morn", filters=own)
        self.assertEqual(self.plugin.handle_api("GET", "collection", {"others": ["false"]})[0], 400)

    def test_author_filter_counts_overlap_and_use_only_current_matching_captures(self):
        identity = self.plugin._account_identity = Mock(return_value={"channel_id": "UCauthor1"})

        def counts(query):
            status, payload = self.plugin.handle_api("GET", "filter-counts", {"q": [query]})
            self.assertEqual(status, 200)
            return payload["filterCounts"]

        self.assertEqual(counts(""), {"own": 2, "others": 2})
        self.assertEqual(counts("morn"), {"own": 2, "others": 0})
        self.capture("abcdefghijk", "replacement", "2026-05-01")
        self.assertEqual(counts("morn"), {"own": 1, "others": 0})
        identity.return_value = {"channel_id": "UCauthor2"}
        self.assertEqual(counts("morn"), {"own": 0, "others": 1})
        identity.side_effect = RuntimeError("offline")
        self.assertEqual(self.plugin.handle_api("GET", "filter-counts", {})[0], 503)
        self.assertEqual(self.collection()["total"], 2)
        identity.side_effect = None
        self.assertEqual(counts(""), {"own": 2, "others": 2})

    def test_identity_failure_preserves_presence_but_never_broadens_author_matching(self):
        identity = self.plugin._account_identity = Mock(side_effect=RuntimeError("private transport detail"))
        for filters, label in (({"own": True, "others": False}, "Own-only"),
                               ({"own": False, "others": True}, "Others-only")):
            with self.subTest(filters=filters):
                data = self.plugin.filter_videos("morn", filters=filters)
                self.assertEqual(data["video_ids"], {"abcdefghijk", "lmnopqrstuv"})
                self.assertEqual(data["search_match_ids"], set())
                self.assertIn(label, data["search_error"])
                self.assertNotIn("private transport detail", data["search_error"])
                for action in (
                    lambda: self.plugin.search_result_descriptors("morn", filters=filters),
                    lambda: self.plugin.hydrate_search_results(["chat:abcdefghijk"], "morn", filters=filters),
                ):
                    with self.assertRaisesRegex(RuntimeError, label):
                        action()
                code, payload = self.plugin.handle_api("GET", "collection", {
                    "q": ["morn"], **{key: [str(int(value))] for key, value in filters.items()},
                })
                self.assertEqual(code, 503)
                self.assertIn(label, payload["error"])
        identity.reset_mock()
        for enabled, expected in ((True, 2), (False, 0)):
            filters = {"own": enabled, "others": enabled}
            self.assertEqual(len(self.plugin.filter_videos("morn", filters=filters)["search_match_ids"]), expected)
            self.assertEqual(len(self.plugin.search_result_descriptors("morn", filters=filters)), expected)
            self.assertEqual(self.collection(own=int(enabled), others=int(enabled))["total"], expected)
        identity.assert_not_called()
        identity.side_effect = None
        identity.return_value = {"channel_id": "UCauthor1"}
        recovered = self.plugin.filter_videos("morn", filters={"others": False})
        self.assertNotIn("search_error", recovered)
        self.assertEqual(len(recovered["search_match_ids"]), 2)
        self.assertEqual(len(self.plugin.search_result_descriptors("morn", filters={"others": False})), 2)
        self.assertEqual(self.collection(q="morn", others=0)["total"], 2)

    def test_empty_identity_is_unavailable_instead_of_becoming_an_author_filter(self):
        for identity in ({}, {"channel_id": ""}, {"channel_id": None}):
            self.plugin._account_identity = Mock(return_value=identity)
            self.assertIn("search_error", self.plugin.filter_videos("morn", filters={"others": False}))
        self.plugin._account_identity = Mock(side_effect=RuntimeError("offline"))
        blank = self.plugin.filter_videos("", filters={"others": False})
        self.assertNotIn("search_error", blank)
        self.assertEqual(len(blank["video_ids"]), 2)
        self.plugin._account_identity.assert_not_called()

    def own_counts(self, **params):
        return self.plugin.handle_api("GET", "own-message-counts", {"id": ["abcdefghijk"], **params})

    def own_page(self, current_capture, **params):
        return self.plugin.handle_api("GET", "videos/abcdefghijk/messages/own", {
            "capture_id": [str(current_capture)], "channel_id": ["UCauthor1"], **params,
        })

    def test_own_counts_and_full_messages_are_independent_of_query_and_filters(self):
        self.plugin._account_identity = Mock(return_value={"channel_id": "UCauthor1"})
        long_message = "a long message " * 50
        self.capture("abcdefghijk", long_message, "2026-06-01")
        for own, others in (("1", "1"), ("1", "0"), ("0", "1"), ("0", "0")):
            code, counts = self.own_counts(own=[own], others=[others], q=["unmatched"])
            self.assertEqual(code, 200)
            self.assertEqual(list(counts["videos"]), ["abcdefghijk"])
            own_info = counts["videos"]["abcdefghijk"]
            self.assertEqual(own_info["ownMessageCount"], 1)
            code, page = self.own_page(own_info["captureId"], q=["unmatched"])
            self.assertEqual(code, 200)
            self.assertEqual(page["total"], 1)
            self.assertEqual(page["messages"][0]["messageText"], long_message)
            self.assertEqual(page["messages"][0]["offsetMs"], 20485)
        self.plugin._account_identity.return_value = {"channel_id": "UCabsent"}
        self.assertEqual(self.own_counts()[1]["videos"]["abcdefghijk"]["ownMessageCount"], 0)

    def test_own_pages_cover_all_messages_once_and_reject_stale_capture_or_account(self):
        self.plugin._account_identity = Mock(return_value={"channel_id": "UCauthor1"})
        capture_id = self.own_counts()[1]["videos"]["abcdefghijk"]["captureId"]
        # Add more than one page, plus an unknown author and an own system action.
        conn = connect(self.database)
        try:
            conn.executemany("""
                INSERT INTO chat_actions(capture_id, sequence, action_type, renderer_type,
                    author_channel_id, message_text, is_message, payload_json)
                VALUES (?, ?, 'add', 'text', ?, 'extra', ?, '{}')
            """, [(capture_id, i, "UCauthor1", 1) for i in range(10, 215)]
                             + [(capture_id, 215, "", 1), (capture_id, 216, "UCauthor1", 0)])
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self.own_counts()[1]["videos"]["abcdefghijk"]["ownMessageCount"], 206)
        sequences = []
        for offset, expected in ((0, 100), (100, 100), (200, 6), (300, 0)):
            code, page = self.own_page(capture_id, offset=[str(offset)])
            self.assertEqual(code, 200)
            self.assertEqual(page["total"], 206)
            self.assertEqual(len(page["messages"]), expected)
            sequences += [message["sequence"] for message in page["messages"]]
        self.assertEqual(len(set(sequences)), 206)
        self.assertEqual(sequences, sorted(sequences))
        self.plugin._account_identity.return_value = {"channel_id": "UCauthor2"}
        self.assertEqual(self.own_page(capture_id)[0], 409)
        self.plugin._account_identity.return_value = {"channel_id": "UCauthor1"}
        self.capture("abcdefghijk", "replacement", "2026-06-01")
        self.assertEqual(self.own_page(capture_id)[0], 409)
        self.assertEqual(self.own_counts()[1]["videos"]["abcdefghijk"]["ownMessageCount"], 1)
        record_replay_observation(self.database, "abcdefghijk", "unavailable")
        self.assertEqual(self.own_counts()[1]["videos"], {})

    def test_optional_own_enrichment_failure_recovers_without_breaking_local_search(self):
        identity = self.plugin._account_identity = Mock(side_effect=RuntimeError("private transport detail"))
        code, failure = self.own_counts()
        self.assertEqual(code, 503)
        self.assertNotIn("private transport detail", failure["error"])
        self.assertNotIn("videos", failure)
        self.assertEqual(self.own_page(1)[0], 503)
        identity.reset_mock()
        self.assertEqual(self.collection(q="morn")["total"], 2)
        self.assertEqual(len(self.plugin.search_result_descriptors("morn")), 2)
        identity.assert_not_called()
        identity.side_effect = None
        identity.return_value = {"channel_id": "UCauthor1"}
        self.assertEqual(self.own_counts()[0], 200)
        for params in ({"id": []}, {"id": ["invalid"]}, {"id": [f"{i:011}" for i in range(501)]}):
            self.assertEqual(self.own_counts(**params)[0], 400)
        for params in ({"limit": ["501"]}, {"offset": ["-1"]}, {"capture_id": ["bad"]}, {"channel_id": [""]}):
            self.assertEqual(self.own_page(1, **params)[0], 400)


if __name__ == "__main__":
    unittest.main()
