from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from yt_live_chat.database import database_status, record_replay_observation
from yt_live_chat.plugin import create_plugin

from tests.fixtures import CHAT_JSONL


class FakeContext:
    def __init__(self, root: Path, config_path: Path) -> None:
        self.root = root
        self.plugin_config = {"config": str(config_path)}

    def resolve_path(self, value: str) -> Path:
        path = Path(value)
        return path if path.is_absolute() else self.root / path

    def library_videos(self, video_ids):
        return ()

    def youtube_account_identity(self):
        return {"channel_id": "UCauthor1"}


class FakePlanningContext:
    broadcast_retry_window = timedelta(hours=72)

    def __init__(self, videos) -> None:
        self.videos = videos

    def library_videos(self):
        return list(self.videos)


class FakeRuntime:
    def __init__(self, *, available: bool = True, source: str = CHAT_JSONL) -> None:
        self.available = available
        self.source = source
        self.logs = []

    def stop_requested(self):
        return False

    def log(self, level, message, *, subject_id=""):
        self.logs.append((level, message, subject_id))

    def run_youtube_ytdlp(self, video_id, options, *, download):
        if self.available:
            output = Path(
                options["outtmpl"]
                .replace("%(id)s", video_id)
                .replace("%(ext)s", "live_chat.json")
            )
            output.write_text(self.source, encoding="utf-8")
            return {"id": video_id, "subtitles": {"live_chat": [{"ext": "json"}]}}
        return {"id": video_id, "subtitles": {}}


class PluginTests(unittest.TestCase):
    def test_plugin_bootstraps_storage_and_reports_admin_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_path = root / "plugin" / "yt_live_chat.config.json"
            database_path = config_path.parent / "chat.sqlite3"
            config_path.parent.mkdir()
            config_path.write_text(
                json.dumps(
                    {
                        "database": "chat.sqlite3",
                        "capture_directory": "captures",
                    }
                ),
                encoding="utf-8",
            )
            plugin = create_plugin()

            plugin.start(FakeContext(root, config_path))
            status = plugin.status()

            self.assertEqual(plugin.plugin_id, "live_chat")
            self.assertEqual(plugin.plugin_name, "YT Live Chat")
            self.assertEqual(plugin.plugin_api_version, 2)
            self.assertEqual(
                plugin.required_host_features,
                {"library_video_lookup_v1", "youtube_ytdlp_v1", "browser_collections_v1", "unified_search_cards_v1",
                 "plugin_search_filters_v1", "youtube_account_identity_v1", "partial_video_search_v1",
                 "playable_search_matches_v1", "broadcast_retry_window_v1"},
            )
            self.assertEqual(
                plugin.capabilities,
                {
                    "video_live_chat_availability",
                    "video_live_chat_messages",
                    "video_live_chat_search",
                    "channel_live_chat_history",
                    "worker_processes",
                },
            )
            self.assertEqual(
                plugin.browser_assets,
                (
                    {"path": "browser.css", "type": "style"},
                    {"path": "browser.js", "type": "script"},
                ),
            )
            self.assertTrue(database_path.is_file())
            self.assertEqual(status["state"], "ready")
            self.assertEqual(
                [metric["id"] for metric in status["adminMetrics"]],
                [
                    "captured-videos",
                    "live-captures",
                    "replay-captures",
                    "chat-actions",
                    "chat-messages",
                    "unique-channels",
                    "database-size",
                ],
            )
            self.assertTrue(
                all(
                    metric["value"] == 0
                    for metric in status["adminMetrics"][:-1]
                )
            )
            self.assertEqual(status["adminMetrics"][-1]["format"], "bytes")
            code, payload = plugin.handle_api("GET", "status", {})
            self.assertEqual(code, 200)
            self.assertEqual(payload["state"], "ready")
            self.assertIsNone(plugin.handle_api("POST", "status", {}))
            process = plugin.worker_processes()[0]
            self.assertEqual(process["id"], "replay")
            self.assertEqual(process["service"], "youtube")
            self.assertEqual(process["hooks"], ("video_scan", "recent_broadcast_retry"))
            self.assertEqual(process["buttonLabel"], "Download recorded live chats")
            content_type, browser_script = plugin.handle_browser_asset("browser.js")
            self.assertEqual(content_type, "text/javascript; charset=utf-8")
            self.assertIn(b"id: 'live_chat'", browser_script)
            self.assertIn(b"entityCards: {", browser_script)
            self.assertIn(b"videoDetail: {", browser_script)
            self.assertIn(b"video_live_chat_messages", browser_script)
            self.assertIn(b"dataset.ytlcScroll", browser_script)
            self.assertIn(b"dataset.ytlcSearchInput", browser_script)
            self.assertIn(b"channelVideoTabs", browser_script)
            code, payload = plugin.handle_api(
                "GET",
                "channels/UCauthor1/videos",
                {"limit": ["1"], "offset": ["0"]},
            )
            self.assertEqual(code, 200)
            self.assertEqual(payload["total"], 0)
            content_type, browser_style = plugin.handle_browser_asset("browser.css")
            self.assertEqual(content_type, "text/css; charset=utf-8")
            self.assertIn(b".ytlc-panel", browser_style)
            self.assertIn(b".ytlc-message-scroll", browser_style)
            self.assertIn(b"overflow: auto", browser_style)
            self.assertIn(b".ytlc-message-search", browser_style)
            self.assertNotIn(b".ytlc-load-more", browser_style)
            with self.assertRaises(KeyError):
                plugin.handle_browser_asset("missing.js")

            plugin.shutdown()
            self.assertEqual(plugin.status()["state"], "stopped")

    def test_plugin_creates_default_config_on_first_start(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_path = root / "yt_live_chat.config.json"
            plugin = create_plugin()

            plugin.start(FakeContext(root, config_path))

            self.assertTrue(config_path.is_file())
            self.assertTrue((root / "yt_live_chat.sqlite3").is_file())
            self.assertEqual(
                json.loads(config_path.read_text(encoding="utf-8")),
                {
                    "database": "yt_live_chat.sqlite3",
                    "capture_directory": "captures",
                    "worker_max_in_flight": 2,
                    "replay_retry_days": 7,
                },
            )

    def test_replay_worker_plans_only_ended_livestreams_and_ingests_chat(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_path = root / "yt_live_chat.config.json"
            plugin = create_plugin()
            plugin.start(FakeContext(root, config_path))
            context = FakePlanningContext(
                [
                    {
                        "video_id": "abcdefghijk",
                        "title": "Ended stream",
                        "channel_id": "UCstreamowner",
                        "video_type": "livestream",
                        "broadcast_status": "ended",
                        "broadcast_started_at": "2026-08-11T16:01:53Z",
                        "broadcast_ended_at": "2026-08-11T16:27:12Z",
                        "broadcast_status_checked_at": "2026-08-11T16:28:00Z",
                    },
                    {
                        "video_id": "lmnopqrstuv",
                        "title": "Active stream",
                        "video_type": "livestream",
                        "broadcast_status": "live",
                    },
                    {
                        "video_id": "zzzzzzzzzzz",
                        "title": "Unobserved stream",
                        "video_type": "livestream",
                        "broadcast_status": None,
                    },
                    {
                        "video_id": "yyyyyyyyyyy",
                        "title": "Ordinary video",
                        "video_type": "video",
                        "broadcast_status": "ended",
                    },
                ]
            )

            tasks = plugin.plan_worker("replay", context, {})

            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0]["video_id"], "abcdefghijk")
            self.assertEqual(
                tasks[0]["payload"]["uploader_channel_id"],
                "UCstreamowner",
            )
            self.assertEqual(tasks[0]["payload"]["broadcast_ended_at"], "2026-08-11T16:27:12Z")
            targeted = plugin.plan_worker(
                "replay",
                context,
                {"hook": "video_scan", "video_id": ["abcdefghijk"]},
            )
            self.assertEqual(targeted, tasks)

            runtime = FakeRuntime()
            result = plugin.run_worker("replay", tasks[0], runtime)

            self.assertEqual(result["outcome"], "found")
            self.assertEqual(result["found"], 1)
            self.assertEqual(
                result["message"],
                "Downloaded 3 chat actions: 2 messages, 1 system notice (video abcdefghijk)",
            )
            self.assertIn(("info", result["message"], ""), runtime.logs)
            status = database_status(root / "yt_live_chat.sqlite3")
            self.assertEqual(status["capturedVideoCount"], 1)
            self.assertEqual(status["replayCaptureCount"], 1)
            self.assertEqual(status["actionCount"], 3)
            self.assertEqual(status["messageCount"], 2)
            self.assertEqual(status["capturedChannelCount"], 1)
            self.assertEqual(plugin.plan_worker("replay", context, {}), [])
            code, payload = plugin.handle_api(
                "GET",
                "videos",
                {"id": ["abcdefghijk", "missing"]},
            )
            self.assertEqual(code, 200)
            self.assertEqual(
                payload["videos"]["abcdefghijk"]["replay_status"],
                "captured",
            )
            self.assertEqual(
                payload["videos"]["missing"]["replay_status"],
                "unobserved",
            )
            code, messages = plugin.handle_api(
                "GET",
                "videos/abcdefghijk/messages",
                {"limit": ["1"], "offset": ["1"]},
            )
            self.assertEqual(code, 200)
            self.assertEqual(messages["total"], 2)
            self.assertEqual(messages["messages"][0]["messageText"], "❤️")
            code, matches = plugin.handle_api(
                "GET",
                "videos/abcdefghijk/messages/search",
                {"q": ["morn"], "limit": ["1"], "offset": ["0"]},
            )
            self.assertEqual(code, 200)
            self.assertEqual(matches["total"], 1)
            self.assertIn("<mark>morning</mark>", matches["matches"][0]["snippet"])
            code, invalid = plugin.handle_api(
                "GET",
                "videos/invalid/messages",
                {},
            )
            self.assertEqual(code, 400)
            self.assertIn("11-character", invalid["error"])
            code, invalid = plugin.handle_api(
                "GET",
                "videos/abcdefghijk/messages",
                {"limit": ["501"]},
            )
            self.assertEqual(code, 400)
            self.assertIn("between 1 and 500", invalid["error"])

    def test_replay_worker_records_observed_absence_without_inference(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            plugin = create_plugin()
            plugin.start(FakeContext(root, root / "yt_live_chat.config.json"))
            task = {
                "video_id": "abcdefghijk",
                "subject_id": "abcdefghijk",
                "payload": {},
            }

            result = plugin.run_worker(
                "replay",
                task,
                FakeRuntime(available=False),
            )

            self.assertEqual(result["outcome"], "not_available")
            code, payload = plugin.handle_api(
                "GET",
                "videos",
                {"id": ["abcdefghijk"]},
            )
            self.assertEqual(code, 200)
            self.assertEqual(
                payload["videos"]["abcdefghijk"]["replay_status"],
                "not_available",
            )

    def test_banner_only_replay_is_a_retryable_miss_and_does_not_replace_messages(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            plugin = create_plugin()
            plugin.start(FakeContext(root, root / "yt_live_chat.config.json"))
            video_id = "abcdefghijk"
            task = {"video_id": video_id}
            runtime = FakeRuntime(source=CHAT_JSONL.splitlines()[0])
            result = plugin.run_worker("replay", task, runtime)
            self.assertEqual(result["outcome"], "not_available")
            self.assertIn("no viewer messages", result["message"])
            self.assertEqual(plugin.filter_videos("")["video_ids"], set())
            self.assertEqual(plugin.handle_api("GET", "collection", {})[1]["total"], 0)
            state = plugin.handle_api("GET", "videos", {"id": [video_id]})[1]["videos"][video_id]
            self.assertEqual(state["replay_status"], "not_available")
            self.assertIn("discarded", state["last_error"])
            self.assertIsNone(state["capture_id"])
            self.assertEqual(list((root / "captures").rglob("*.jsonl")), [])
            plugin.run_worker("replay", task, FakeRuntime())
            plugin.run_worker("replay", task, runtime)
            state = plugin.handle_api("GET", "videos", {"id": [video_id]})[1]["videos"][video_id]
            self.assertEqual(state["replay_status"], "captured")
            self.assertEqual(state["message_count"], 2)
            self.assertEqual(len(list((root / "captures").rglob("*.jsonl"))), 1)


class ReplayRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.plugin = create_plugin()
        self.plugin.start(FakeContext(self.root, self.root / "config.json"))
        self.now = datetime(2026, 11, 19, 18, tzinfo=timezone.utc)
        clock = patch("yt_live_chat.plugin.datetime", wraps=datetime).start()
        self.addCleanup(patch.stopall)
        clock.now.return_value = self.now
        self.video = {
            "video_id": "ydi7ZBawzLs", "video_type": "livestream",
            "broadcast_status": "ended", "broadcast_ended_at": "2026-11-18T17:39:21Z",
        }
        self.context = FakePlanningContext([self.video])

    def observe(self, status="not_available", *, hours_ago=24) -> None:
        checked = (self.now - timedelta(hours=hours_ago)).isoformat()
        with patch("yt_live_chat.database.utc_now", return_value=checked):
            record_replay_observation(self.root / "yt_live_chat.sqlite3", "ydi7ZBawzLs", status)

    def plan(self, **params):
        return self.plugin.plan_worker("replay", self.context, params)

    def test_early_absence_retries_then_new_observation_restores_cooldown(self) -> None:
        self.observe()
        tasks = self.plan(hook="video_scan")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(self.plan(hook="video_scan"), tasks)
        self.assertEqual(tasks[0]["task_id"], "ydi7ZBawzLs")
        with patch("yt_live_chat.database.utc_now", return_value=self.now.isoformat()):
            self.plugin.run_worker("replay", tasks[0], FakeRuntime(available=False))
        self.assertEqual(self.plan(hook="video_scan"), [])
        self.assertEqual(self.plan(hook="video_scan"), [])
        self.observe(hours_ago=5.99)
        self.assertEqual(self.plan(), [])
        self.observe(hours_ago=6.01)
        self.assertEqual(len(self.plan()), 1)

    def test_scheduled_retry_only_requeues_due_recent_missing_replays(self) -> None:
        context = FakePlanningContext([])
        context.recently_ended_videos = lambda **_: [self.video]

        def retry():
            return self.plugin.plan_worker("replay", context, {"hook": "recent_broadcast_retry"})

        self.assertEqual(retry(), [])
        for outcome, hours in (("not_available", 5.99), ("unavailable", 200), ("failed", 200)):
            self.observe(outcome, hours_ago=hours)
            self.assertEqual(retry(), [])
        self.observe(hours_ago=6)
        self.assertEqual([task["video_id"] for task in retry()], [self.video["video_id"]])
        self.plugin.run_worker("replay", retry()[0], FakeRuntime())
        self.assertEqual(retry(), [])
        self.observe(hours_ago=24)
        self.video["broadcast_ended_at"] = (self.now - timedelta(hours=73)).isoformat()
        self.assertEqual(retry(), [])

    def test_old_unknown_or_invalid_end_keeps_long_backoff(self) -> None:
        self.observe()
        for ended in (None, "", "bad", "2026-11-18", "2026-11-18T17:00:00",
                      "2026-11-20T18:00:00Z", "2026-11-16T17:59:59Z"):
            with self.subTest(ended=ended):
                self.video["broadcast_ended_at"] = ended
                self.assertEqual(self.plan(), [])
        self.observe(hours_ago=169)
        self.assertEqual(len(self.plan()), 1)

    def test_update_and_scan_obey_the_host_window(self) -> None:
        self.observe(hours_ago=7)
        self.context.broadcast_retry_window = timedelta(hours=12)
        cutoff = self.now - self.context.broadcast_retry_window

        def candidates(*, since, through):
            self.assertEqual((since, through), (cutoff, self.now))
            return [self.video]

        self.context.recently_ended_videos = candidates
        for hook in ("recent_broadcast_retry", "video_scan"):
            with self.subTest(hook=hook):
                self.video["broadcast_ended_at"] = cutoff.isoformat()
                self.assertEqual(len(self.plan(hook=hook)), 1)
                self.video["broadcast_ended_at"] = (cutoff - timedelta(seconds=1)).isoformat()
                self.assertEqual(self.plan(hook=hook), [])

    def test_early_window_expires_and_other_failures_keep_normal_backoff(self) -> None:
        self.observe()
        self.video["broadcast_ended_at"] = (self.now - timedelta(hours=72)).isoformat()
        self.assertEqual(len(self.plan()), 1)
        self.video["broadcast_ended_at"] = (self.now - timedelta(hours=73)).isoformat()
        self.assertEqual(self.plan(), [])
        self.video["broadcast_ended_at"] = (self.now - timedelta(hours=25)).isoformat()
        for status in ("failed", "unavailable"):
            with self.subTest(status=status):
                self.observe(status)
                self.assertEqual(self.plan(), [])

    def test_explicit_retry_bypasses_negative_but_scan_hooks_do_not(self) -> None:
        for status in ("not_available", "failed", "unavailable"):
            with self.subTest(status=status):
                self.observe(status, hours_ago=0)
                self.assertEqual(self.plan(manual=False), [])
                self.assertEqual(self.plan(manual=True, hook="video_scan"), [])
                self.assertEqual(len(self.plan(manual=True, video_id="ydi7ZBawzLs")), 1)
                self.assertEqual(self.plan(manual=True, video_id="abcdefghijk"), [])

    def test_retry_can_capture_and_never_replans_captured_chat(self) -> None:
        self.observe()
        task = self.plan()[0]
        self.plugin.run_worker("replay", task, FakeRuntime())
        self.assertEqual(self.plan(), [])
        self.assertEqual(self.plan(manual=True), [])
        self.plugin.run_worker("replay", task, FakeRuntime())
        status = database_status(self.root / "yt_live_chat.sqlite3")
        self.assertEqual(status["replayCaptureCount"], 1)
        self.assertEqual(status["messageCount"], 2)


if __name__ == "__main__":
    unittest.main()
