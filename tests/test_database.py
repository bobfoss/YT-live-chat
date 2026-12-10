from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from yt_live_chat.database import (
    INTEGRATION_CONTRACT_VERSION,
    SCHEMA_VERSION,
    _CHANNEL_CHAT_PARTICIPATION_CTE,
    connect,
    database_status,
    discard_empty_replays,
    initialize_database,
    list_channel_chat_videos,
    list_video_messages,
    record_replay_observation,
    replay_states,
    search_video_messages,
    store_replay_capture,
    sync_capture_uploader_channels,
    video_replay_status,
)
from yt_live_chat.jsonl import parse_chat_jsonl

from tests.fixtures import CHAT_JSONL


class DatabaseTests(unittest.TestCase):
    def test_initialize_database_creates_compatible_zero_state_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database = Path(temp_dir) / "live-chat.sqlite3"

            self.assertEqual(initialize_database(database), database.resolve())
            status = database_status(database)

            self.assertTrue(status["available"])
            self.assertTrue(status["compatible"])
            self.assertEqual(status["schemaVersion"], SCHEMA_VERSION)
            self.assertEqual(
                status["integrationContractVersion"],
                INTEGRATION_CONTRACT_VERSION,
            )
            self.assertEqual(status["capturedVideoCount"], 0)
            self.assertEqual(status["liveCaptureCount"], 0)
            self.assertEqual(status["replayCaptureCount"], 0)
            self.assertEqual(status["actionCount"], 0)
            self.assertEqual(status["messageCount"], 0)
            self.assertEqual(status["capturedChannelCount"], 0)
            self.assertGreater(status["databaseBytes"], 0)

    def test_database_status_reads_cached_catalog_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database = initialize_database(Path(temp_dir) / "live-chat.sqlite3")
            conn = connect(database)
            try:
                with conn:
                    conn.execute(
                        """
                        UPDATE catalog_stats
                        SET captured_video_count = 2,
                            live_capture_count = 1,
                            replay_capture_count = 2,
                            action_count = 64,
                            message_count = 63,
                            unique_channel_count = 12,
                            source_byte_count = 112151
                        WHERE singleton = 1
                        """
                    )
            finally:
                conn.close()

            status = database_status(database)

            self.assertEqual(status["capturedVideoCount"], 2)
            self.assertEqual(status["liveCaptureCount"], 1)
            self.assertEqual(status["replayCaptureCount"], 2)
            self.assertEqual(status["actionCount"], 64)
            self.assertEqual(status["messageCount"], 63)
            self.assertEqual(status["capturedChannelCount"], 12)
            self.assertEqual(status["sourceBytes"], 112151)

    def test_schema_one_database_upgrades_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database = Path(temp_dir) / "live-chat.sqlite3"
            conn = sqlite3.connect(database)
            try:
                with conn:
                    conn.executescript(
                        """
                        CREATE TABLE sidecar_metadata (
                          key TEXT PRIMARY KEY,
                          value TEXT NOT NULL
                        );
                        INSERT INTO sidecar_metadata(key, value)
                        VALUES ('schema_version', '1');
                        CREATE TABLE catalog_stats (
                          singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                          captured_video_count INTEGER NOT NULL DEFAULT 0,
                          live_capture_count INTEGER NOT NULL DEFAULT 0,
                          replay_capture_count INTEGER NOT NULL DEFAULT 0,
                          action_count INTEGER NOT NULL DEFAULT 0,
                          message_count INTEGER NOT NULL DEFAULT 0,
                          source_byte_count INTEGER NOT NULL DEFAULT 0,
                          updated_at TEXT NOT NULL
                        );
                        INSERT INTO catalog_stats(singleton, updated_at)
                        VALUES (1, '2026-08-11T00:00:00Z');
                        """
                    )
            finally:
                conn.close()

            initialize_database(database)
            status = database_status(database)

            self.assertTrue(status["compatible"])
            self.assertEqual(status["schemaVersion"], SCHEMA_VERSION)
            self.assertEqual(status["capturedChannelCount"], 0)
            conn = connect(database, read_only=True)
            try:
                tables = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
            finally:
                conn.close()
            self.assertTrue(
                {
                    "chat_targets",
                    "chat_captures",
                    "chat_actions",
                    "chat_message_search_fts",
                }
                <= tables
            )

    def test_schema_two_database_adds_captured_uploader_metric(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = initialize_database(root / "live-chat.sqlite3")
            jsonl = root / "chat.jsonl"
            jsonl.write_text(CHAT_JSONL, encoding="utf-8")
            store_replay_capture(
                database,
                "abcdefghijk",
                source_path="ab/abcdefghijk/replay.jsonl",
                source_sha256="a" * 64,
                source_bytes=len(CHAT_JSONL.encode("utf-8")),
                yt_dlp_version="2026.07.04",
                parsed=parse_chat_jsonl(jsonl),
                started_at="2026-08-11T16:30:00Z",
                broadcast_started_at="2026-08-11T16:01:53Z",
                broadcast_ended_at="2026-08-11T16:27:12Z",
                broadcast_status_checked_at="2026-08-11T16:28:00Z",
            )
            conn = connect(database)
            try:
                with conn:
                    conn.execute("DROP INDEX idx_chat_actions_author_channel")
                    conn.execute(
                        "ALTER TABLE chat_targets DROP COLUMN uploader_channel_id"
                    )
                    conn.execute("ALTER TABLE catalog_stats RENAME TO catalog_stats_v3")
                    conn.execute(
                        """
                        CREATE TABLE catalog_stats (
                          singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                          captured_video_count INTEGER NOT NULL DEFAULT 0,
                          live_capture_count INTEGER NOT NULL DEFAULT 0,
                          replay_capture_count INTEGER NOT NULL DEFAULT 0,
                          action_count INTEGER NOT NULL DEFAULT 0,
                          message_count INTEGER NOT NULL DEFAULT 0,
                          source_byte_count INTEGER NOT NULL DEFAULT 0,
                          updated_at TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        INSERT INTO catalog_stats(
                          singleton, captured_video_count, live_capture_count,
                          replay_capture_count, action_count, message_count,
                          source_byte_count, updated_at
                        )
                        SELECT singleton, captured_video_count, live_capture_count,
                               replay_capture_count, action_count, message_count,
                               source_byte_count, updated_at
                        FROM catalog_stats_v3
                        """
                    )
                    conn.execute("DROP TABLE catalog_stats_v3")
                    conn.execute(
                        """
                        UPDATE sidecar_metadata
                        SET value = '2'
                        WHERE key = 'schema_version'
                        """
                    )
            finally:
                conn.close()

            initialize_database(database)
            status = database_status(database)

            self.assertTrue(status["compatible"])
            self.assertEqual(status["schemaVersion"], SCHEMA_VERSION)
            self.assertEqual(status["capturedChannelCount"], 0)
            self.assertEqual(status["messageCount"], 2)
            self.assertEqual(
                sync_capture_uploader_channels(
                    database,
                    [
                        {
                            "video_id": "abcdefghijk",
                            "channel_id": "UCstreamowner",
                        }
                    ],
                ),
                1,
            )
            self.assertEqual(
                database_status(database)["capturedChannelCount"],
                1,
            )

    def test_schema_three_database_reinterprets_unique_channel_metric(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database = initialize_database(Path(temp_dir) / "live-chat.sqlite3")
            conn = connect(database)
            try:
                with conn:
                    conn.execute(
                        "UPDATE catalog_stats SET unique_channel_count = 99"
                    )
                    conn.execute(
                        "ALTER TABLE chat_targets DROP COLUMN uploader_channel_id"
                    )
                    conn.execute(
                        """
                        UPDATE sidecar_metadata
                        SET value = '3'
                        WHERE key = 'schema_version'
                        """
                    )
            finally:
                conn.close()

            initialize_database(database)
            status = database_status(database)

            self.assertTrue(status["compatible"])
            self.assertEqual(status["schemaVersion"], SCHEMA_VERSION)
            self.assertEqual(status["capturedChannelCount"], 0)

    def test_schema_four_database_backfills_message_search_index(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = initialize_database(root / "live-chat.sqlite3")
            jsonl = root / "chat.jsonl"
            jsonl.write_text(CHAT_JSONL, encoding="utf-8")
            store_replay_capture(
                database,
                "abcdefghijk",
                source_path="ab/abcdefghijk/replay.jsonl",
                source_sha256="a" * 64,
                source_bytes=len(CHAT_JSONL.encode("utf-8")),
                yt_dlp_version="2026.07.04",
                parsed=parse_chat_jsonl(jsonl),
                started_at="2026-08-11T16:30:00Z",
                broadcast_started_at="2026-08-11T16:01:53Z",
                broadcast_ended_at="2026-08-11T16:27:12Z",
                broadcast_status_checked_at="2026-08-11T16:28:00Z",
            )
            conn = connect(database)
            try:
                with conn:
                    conn.execute("DROP TRIGGER chat_actions_search_ai")
                    conn.execute("DROP TRIGGER chat_actions_search_ad")
                    conn.execute("DROP TRIGGER chat_actions_search_au")
                    conn.execute("DROP TABLE chat_message_search_fts")
                    conn.execute(
                        """
                        UPDATE sidecar_metadata
                        SET value = '4'
                        WHERE key = 'schema_version'
                        """
                    )
            finally:
                conn.close()

            initialize_database(database)
            results = search_video_messages(database, "abcdefghijk", "morn")

            self.assertEqual(database_status(database)["schemaVersion"], SCHEMA_VERSION)
            self.assertEqual(results["total"], 1)
            self.assertIn("<mark>morning</mark>", results["matches"][0]["snippet"])

    def test_schema_five_rebuilds_legacy_unscoped_message_index(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = initialize_database(root / "live-chat.sqlite3")
            jsonl = root / "chat.jsonl"
            jsonl.write_text(CHAT_JSONL, encoding="utf-8")
            store_replay_capture(
                database,
                "abcdefghijk",
                source_path="ab/abcdefghijk/replay.jsonl",
                source_sha256="a" * 64,
                source_bytes=len(CHAT_JSONL.encode("utf-8")),
                yt_dlp_version="2026.07.04",
                parsed=parse_chat_jsonl(jsonl),
                started_at="2026-08-11T16:30:00Z",
                broadcast_started_at="2026-08-11T16:01:53Z",
                broadcast_ended_at="2026-08-11T16:27:12Z",
                broadcast_status_checked_at="2026-08-11T16:28:00Z",
            )
            conn = connect(database)
            try:
                with conn:
                    conn.execute("DROP TRIGGER chat_actions_search_ai")
                    conn.execute("DROP TRIGGER chat_actions_search_ad")
                    conn.execute("DROP TRIGGER chat_actions_search_au")
                    conn.execute("DROP TABLE chat_message_search_fts")
                    conn.execute(
                        """
                        CREATE VIRTUAL TABLE chat_message_search_fts USING fts5(
                          message_text,
                          content='chat_actions',
                          content_rowid='rowid'
                        )
                        """
                    )
                    conn.execute(
                        """
                        INSERT INTO chat_message_search_fts(chat_message_search_fts)
                        VALUES ('rebuild')
                        """
                    )
            finally:
                conn.close()

            initialize_database(database)
            conn = connect(database, read_only=True)
            try:
                search_columns = {
                    str(row["name"])
                    for row in conn.execute(
                        "PRAGMA table_info(chat_message_search_fts)"
                    )
                }
            finally:
                conn.close()
            results = search_video_messages(database, "abcdefghijk", "morn")

            self.assertIn("capture_id", search_columns)
            self.assertEqual(results["total"], 1)

    def test_capture_storage_is_idempotent_and_refreshes_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = initialize_database(root / "live-chat.sqlite3")
            jsonl = root / "chat.jsonl"
            jsonl.write_text(CHAT_JSONL, encoding="utf-8")
            parsed = parse_chat_jsonl(jsonl)
            arguments = {
                "source_path": "ab/abcdefghijk/replay-example.jsonl",
                "source_sha256": "a" * 64,
                "source_bytes": len(CHAT_JSONL.encode("utf-8")),
                "yt_dlp_version": "2026.07.04",
                "parsed": parsed,
                "started_at": "2026-08-11T16:30:00Z",
                "broadcast_started_at": "2026-08-11T16:01:53Z",
                "broadcast_ended_at": "2026-08-11T16:27:12Z",
                "broadcast_status_checked_at": "2026-08-11T16:28:00Z",
                "uploader_channel_id": "UCstreamowner",
            }

            first = store_replay_capture(
                database,
                "abcdefghijk",
                **arguments,
            )
            duplicate = store_replay_capture(
                database,
                "abcdefghijk",
                **arguments,
            )

            self.assertTrue(first["created"])
            self.assertFalse(duplicate["created"])
            self.assertEqual(first["captureId"], duplicate["captureId"])
            status = database_status(database)
            self.assertEqual(status["capturedVideoCount"], 1)
            self.assertEqual(status["replayCaptureCount"], 1)
            self.assertEqual(status["actionCount"], 3)
            self.assertEqual(status["messageCount"], 2)
            self.assertEqual(status["capturedChannelCount"], 1)
            replay = video_replay_status(database, ["abcdefghijk", "missing"])
            self.assertEqual(replay["abcdefghijk"]["replay_status"], "captured")
            self.assertEqual(replay["abcdefghijk"]["message_count"], 2)
            self.assertEqual(replay["missing"]["replay_status"], "unobserved")

            first_page = list_video_messages(
                database,
                "abcdefghijk",
                limit=1,
            )
            second_page = list_video_messages(
                database,
                "abcdefghijk",
                limit=1,
                offset=1,
            )
            self.assertEqual(first_page["captureId"], first["captureId"])
            self.assertEqual(first_page["total"], 2)
            self.assertEqual(len(first_page["messages"]), 1)
            self.assertEqual(first_page["messages"][0]["authorName"], "First author")
            self.assertEqual(first_page["messages"][0]["offsetMs"], 20485)
            self.assertEqual(second_page["messages"][0]["messageText"], "❤️")
            search_page = search_video_messages(
                database,
                "abcdefghijk",
                "good morn",
                limit=1,
            )
            self.assertEqual(search_page["captureId"], first["captureId"])
            self.assertEqual(search_page["query"], "good morn")
            self.assertEqual(search_page["total"], 1)
            self.assertEqual(search_page["matches"][0]["authorName"], "First author")
            self.assertIn(
                "<mark>morning</mark>",
                search_page["matches"][0]["snippet"],
            )
            no_search_matches = search_video_messages(
                database,
                "abcdefghijk",
                "missing",
            )
            self.assertEqual(no_search_matches["total"], 0)
            self.assertEqual(no_search_matches["matches"], [])
            missing_messages = list_video_messages(database, "missing")
            self.assertIsNone(missing_messages["captureId"])
            self.assertEqual(missing_messages["messages"], [])
            with self.assertRaisesRegex(ValueError, "between 1 and 500"):
                list_video_messages(database, "abcdefghijk", limit=501)
            with self.assertRaisesRegex(ValueError, "nonnegative"):
                list_video_messages(database, "abcdefghijk", offset=-1)
            with self.assertRaisesRegex(ValueError, "at least one word"):
                search_video_messages(database, "abcdefghijk", "---")

    def test_non_capture_replay_observations_remain_plugin_owned(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database = initialize_database(Path(temp_dir) / "live-chat.sqlite3")

            record_replay_observation(
                database,
                "abcdefghijk",
                "not_available",
                message="No recorded chat track",
            )

            state = replay_states(database)["abcdefghijk"]
            self.assertEqual(state["replay_status"], "not_available")
            self.assertEqual(state["last_error"], "No recorded chat track")

    def test_empty_replay_cleanup_keeps_the_check_and_any_previous_messages(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = initialize_database(root / "chat.sqlite3")
            source = root / "chat.jsonl"
            source.write_text(CHAT_JSONL, encoding="utf-8")
            parsed = parse_chat_jsonl(source)
            args = dict(source_path="replay.jsonl", source_bytes=100, yt_dlp_version="test", parsed=parsed,
                        started_at="2026-01-01T00:00:00Z", broadcast_started_at=None,
                        broadcast_ended_at=None, broadcast_status_checked_at=None)
            first = "abcdefghijk"
            second = "lmnopqrstuv"
            old = store_replay_capture(database, first, source_sha256="a" * 64, **args)["captureId"]
            empty = store_replay_capture(database, first, source_sha256="b" * 64, **args)["captureId"]
            banner_only = store_replay_capture(database, second, source_sha256="c" * 64, **args)["captureId"]
            with closing(connect(database)) as conn, conn:
                conn.execute("UPDATE chat_captures SET message_count=0, author_count=0 WHERE capture_id IN (?, ?)",
                             (empty, banner_only))
                conn.execute("DELETE FROM chat_actions WHERE is_message=1 AND capture_id IN (?, ?)",
                             (empty, banner_only))
            before = replay_states(database)[second]["replay_checked_at"]
            with self.assertRaisesRegex(ValueError, "without viewer messages"):
                discard_empty_replays(database, (empty, old))
            self.assertEqual(video_replay_status(database, [first])[first]["capture_id"], empty)
            with closing(connect(database)) as conn, conn:
                conn.execute("UPDATE chat_captures SET message_count=0 WHERE capture_id=?", (old,))
            with self.assertRaisesRegex(ValueError, "without viewer messages"):
                discard_empty_replays(database, (old,))
            with closing(connect(database)) as conn, conn:
                conn.execute("UPDATE chat_captures SET message_count=2 WHERE capture_id=?", (old,))
            self.assertEqual(discard_empty_replays(database, (empty, banner_only)), 2)
            state = video_replay_status(database, [first, second])
            self.assertEqual(state[first]["capture_id"], old)
            self.assertEqual(state[first]["message_count"], 2)
            self.assertEqual(state[second]["replay_checked_at"], before)
            self.assertEqual(state[second]["replay_status"], "not_available")
            self.assertIn("no viewer messages", state[second]["last_error"])
            self.assertIsNone(state[second]["capture_id"])
            status = database_status(database)
            self.assertEqual(status["replayCaptureCount"], 1)
            self.assertEqual(status["actionCount"], 3)
            self.assertEqual(status["messageCount"], 2)

    def test_channel_chat_videos_list_latest_captures_in_broadcast_order(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = initialize_database(root / "live-chat.sqlite3")
            jsonl = root / "chat.jsonl"
            jsonl.write_text(CHAT_JSONL, encoding="utf-8")
            parsed = parse_chat_jsonl(jsonl)
            base_arguments = {
                "source_bytes": len(CHAT_JSONL.encode("utf-8")),
                "yt_dlp_version": "2026.07.04",
                "parsed": parsed,
                "broadcast_started_at": "2026-08-11T16:01:53Z",
                "broadcast_status_checked_at": "2026-08-11T16:28:00Z",
            }
            store_replay_capture(
                database,
                "abcdefghijk",
                source_path="ab/abcdefghijk/replay.jsonl",
                source_sha256="a" * 64,
                started_at="2026-08-11T16:30:00Z",
                broadcast_ended_at="2026-08-11T16:27:12Z",
                **base_arguments,
            )
            store_replay_capture(
                database,
                "lmnopqrstuv",
                source_path="lm/lmnopqrstuv/replay.jsonl",
                source_sha256="b" * 64,
                started_at="2026-07-08T03:20:00Z",
                broadcast_ended_at="2026-07-08T03:19:22Z",
                **base_arguments,
            )

            first_page = list_channel_chat_videos(database, "UCauthor1", limit=1)
            second_page = list_channel_chat_videos(
                database,
                "UCauthor1",
                limit=1,
                offset=1,
            )

            self.assertEqual(first_page["total"], 2)
            self.assertEqual(first_page["videos"][0]["videoId"], "abcdefghijk")
            self.assertEqual(first_page["videos"][0]["messageCount"], 1)
            self.assertEqual(second_page["videos"][0]["videoId"], "lmnopqrstuv")
            self.assertEqual(
                list_channel_chat_videos(database, "missing")["videos"],
                [],
            )
            with self.assertRaisesRegex(ValueError, "between 1 and 500"):
                list_channel_chat_videos(database, "UCauthor1", limit=501)
            with self.assertRaisesRegex(ValueError, "nonnegative"):
                list_channel_chat_videos(database, "UCauthor1", offset=-1)

            conn = connect(database, read_only=True)
            try:
                plan = conn.execute(
                    "EXPLAIN QUERY PLAN "
                    + _CHANNEL_CHAT_PARTICIPATION_CTE
                    + " SELECT capture_id FROM participation",
                    ("UCauthor1",),
                ).fetchall()
            finally:
                conn.close()
            self.assertTrue(
                any(
                    "idx_chat_actions_author_channel" in str(row[3])
                    for row in plan
                ),
                [str(row[3]) for row in plan],
            )


if __name__ == "__main__":
    unittest.main()
