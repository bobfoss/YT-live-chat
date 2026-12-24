"""YT Library plugin entry point for YT Live Chat."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from typing import Any
import urllib.parse

from . import __version__, search
from .acquisition import download_recorded_chat
from .config import config_path, ensure_config_file, load_config
from .database import (
    EMPTY_REPLAY_MESSAGE,
    INTEGRATION_CONTRACT_VERSION,
    SCHEMA_VERSION,
    captured_video_ids,
    database_status,
    initialize_database,
    list_channel_chat_videos,
    list_video_messages,
    record_replay_observation,
    replay_states,
    search_video_messages,
    store_replay_capture,
    sync_capture_uploader_channels,
    utc_now,
    video_replay_status,
)
from .jsonl import summarize_chat_actions


def _targeted_video_ids(params: dict[str, Any]) -> tuple[str, ...] | None:
    targeted = False
    requested: list[str] = []
    for name in ("video_id", "video_ids"):
        if name not in params:
            continue
        targeted = True
        raw_values = params.get(name)
        values = (
            (raw_values,)
            if isinstance(raw_values, str) or not isinstance(raw_values, Iterable)
            else raw_values
        )
        for raw_value in values:
            requested.extend(
                video_id
                for part in str(raw_value or "").split(",")
                if (video_id := part.strip())
            )
    if not targeted:
        return None
    return tuple(dict.fromkeys(requested))


RECENT_REPLAY_RETRY = timedelta(hours=6)


def _broadcast_timestamp(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def _recent_broadcast_end(value: Any, now: datetime, window: timedelta) -> bool:
    ended_at = _broadcast_timestamp(value)
    return ended_at is not None and timedelta(0) <= now - ended_at <= window


def _unavailable_error(message: str) -> bool:
    lowered = message.casefold()
    return any(
        marker in lowered
        for marker in (
            "members-only",
            "members only",
            "private video",
            "this video is unavailable",
            "video unavailable",
            "has been removed",
        )
    )


class YTLiveChatPlugin:
    plugin_id = "live_chat"
    plugin_name = "YT Live Chat"
    plugin_version = __version__
    plugin_api_version = 2
    required_host_features = frozenset(
        {
            "library_video_lookup_v1", "youtube_ytdlp_v1",
            "browser_collections_v1", "unified_search_cards_v1",
            "partial_video_search_v1", "playable_search_matches_v1",
            "plugin_search_filters_v1", "youtube_account_identity_v1",
            "broadcast_retry_window_v1",
        }
    )
    browser_collection = {"label": "Live chats"}
    search_exclusion_paths = {"collection", "filter-counts"}
    search_filter_keys = frozenset({"own", "others"})
    capabilities = frozenset(
        {
            "video_live_chat_availability",
            "video_live_chat_messages",
            "video_live_chat_search",
            "channel_live_chat_history",
            "worker_processes",
        }
    )
    browser_assets = (
        {"path": "browser.css", "type": "style"},
        {"path": "browser.js", "type": "script"},
    )

    def __init__(self) -> None:
        self._database_path: Path | None = None
        self._config: dict[str, Any] = {}
        self._library_videos: Callable[[Iterable[str]], Iterable[dict[str, Any]]] = lambda ids: ()
        self._account_identity: Callable[[], dict[str, str]] | None = None

    def start(self, context: Any) -> None:
        configured_path = str(context.plugin_config.get("config") or "").strip()
        own_config_path = context.resolve_path(configured_path) if configured_path else None
        own_config = load_config(own_config_path)
        ensure_config_file(own_config)
        database_path = config_path(own_config, "database")
        initialize_database(database_path)
        capture_ids = captured_video_ids(database_path)
        if capture_ids:
            sync_capture_uploader_channels(
                database_path,
                context.library_videos(capture_ids),
            )
        self._config = own_config
        self._database_path = database_path
        self._library_videos = context.library_videos
        self._account_identity = context.youtube_account_identity

    def worker_processes(self) -> tuple[dict[str, Any], ...]:
        try:
            max_in_flight = max(
                1,
                min(20, int(self._config.get("worker_max_in_flight", 2))),
            )
        except (TypeError, ValueError):
            max_in_flight = 2
        return (
            {
                "id": "replay",
                "name": "Download recorded live chat",
                "description": (
                    "Queue recorded live-chat downloads for ended livestreams "
                    "without a capture, retrying prior negative observations."
                ),
                "service": "youtube",
                "maxInFlight": max_in_flight,
                "adminSurface": "advanced",
                "buttonLabel": "Download recorded live chats",
                "confirm": (
                    "Queue recorded live-chat downloads for eligible ended "
                    "livestreams? The common worker queue can be stopped and resumed."
                ),
                "hooks": ("video_scan", "recent_broadcast_retry"),
            },
        )

    def plan_worker(
        self,
        worker_id: str,
        context: Any,
        params: dict[str, Any],
    ) -> list[dict[str, Any]]:
        if worker_id != "replay":
            raise KeyError(worker_id)
        if self._database_path is None:
            raise RuntimeError("YT Live Chat is not ready")
        requested_video_ids = _targeted_video_ids(params)
        requested = (
            frozenset(requested_video_ids)
            if requested_video_ids is not None
            else None
        )
        try:
            retry_days = max(
                0,
                min(3650, int(self._config.get("replay_retry_days", 7))),
            )
        except (TypeError, ValueError):
            retry_days = 7
        now = datetime.now(timezone.utc)
        normal_retry = timedelta(days=retry_days)
        retry_window = context.broadcast_retry_window
        recent_retry = params.get("hook") == "recent_broadcast_retry"
        explicit_retry = params.get("manual") is True and not params.get("hook")
        if recent_retry:
            videos = tuple(context.recently_ended_videos(since=now - retry_window, through=now))
            if not videos:
                return []
            states = replay_states(self._database_path, (video["video_id"] for video in videos))
        else:
            videos = context.library_videos()
            states = replay_states(self._database_path)
        tasks: list[dict[str, Any]] = []
        for video in videos:
            video_id = str(video.get("video_id") or "").strip()
            if not video_id or (requested is not None and video_id not in requested):
                continue
            if str(video.get("video_type") or "") != "livestream":
                continue
            if str(video.get("broadcast_status") or "") != "ended":
                continue
            state = states.get(video_id) or {}
            replay_status = str(state.get("replay_status") or "")
            if replay_status == "captured":
                continue
            checked_at = _broadcast_timestamp(state.get("replay_checked_at"))
            recent_miss = replay_status == "not_available" and _recent_broadcast_end(
                video.get("broadcast_ended_at"), now, retry_window,
            )
            if recent_retry and (not recent_miss or checked_at is None):
                continue
            retry_after = min(normal_retry, RECENT_REPLAY_RETRY) if recent_miss else normal_retry
            if not explicit_retry and replay_status and checked_at is not None and checked_at > now - retry_after:
                continue
            tasks.append(
                {
                    "task_id": video_id,
                    "subject_id": video_id,
                    "video_id": video_id,
                    "title": str(video.get("title") or ""),
                    "priority": 0,
                    "payload": {
                        "uploader_channel_id": video.get("channel_id"),
                        "broadcast_started_at": video.get("broadcast_started_at"),
                        "broadcast_ended_at": video.get("broadcast_ended_at"),
                        "broadcast_status_checked_at": video.get(
                            "broadcast_status_checked_at"
                        ),
                    },
                }
            )
        return tasks

    def run_worker(
        self,
        worker_id: str,
        task: dict[str, Any],
        runtime: Any,
    ) -> dict[str, Any]:
        if worker_id != "replay":
            raise KeyError(worker_id)
        if self._database_path is None:
            raise RuntimeError("YT Live Chat is not ready")
        video_id = str(task.get("video_id") or task.get("subject_id") or "").strip()
        if not video_id:
            raise ValueError("Recorded live-chat task requires a video ID")
        if runtime.stop_requested():
            return {
                "outcome": "cancelled",
                "processed": 0,
                "skipped": 1,
                "message": "Cancelled before recorded live-chat download started",
            }
        payload = task.get("payload") if isinstance(task.get("payload"), dict) else {}
        started_at = utc_now()
        try:
            download = download_recorded_chat(
                video_id,
                config_path(self._config, "capture_directory"),
                runtime,
            )
        except Exception as exc:
            if runtime.stop_requested():
                raise
            message = f"{type(exc).__name__}: {exc}"
            replay_status = "unavailable" if _unavailable_error(message) else "failed"
            record_replay_observation(
                self._database_path,
                video_id,
                replay_status,
                message=message,
            )
            runtime.log("warn" if replay_status == "unavailable" else "error", message)
            return {
                "outcome": replay_status,
                "processed": 1,
                "failed": 0 if replay_status == "unavailable" else 1,
                "skipped": 1 if replay_status == "unavailable" else 0,
                "message": message,
            }
        if download.status in {"not_available", "empty"}:
            empty = download.status == "empty"
            message = (
                f"{EMPTY_REPLAY_MESSAGE} for {video_id}; discarded the replay"
                if empty else f"No recorded live chat is currently available for {video_id}"
            )
            record_replay_observation(
                self._database_path,
                video_id,
                "not_available",
                message=message,
                keep_captured=empty,
            )
            runtime.log("info" if empty else "warn", message)
            return {
                "outcome": "not_available",
                "processed": 1,
                "skipped": 1,
                "message": message,
            }
        if download.parsed is None:
            raise RuntimeError("Recorded live-chat download has no parsed actions")
        stored = store_replay_capture(
            self._database_path,
            video_id,
            source_path=download.source_path,
            source_sha256=download.source_sha256,
            source_bytes=download.source_bytes,
            yt_dlp_version=download.yt_dlp_version,
            parsed=download.parsed,
            started_at=started_at,
            broadcast_started_at=payload.get("broadcast_started_at"),
            broadcast_ended_at=payload.get("broadcast_ended_at"),
            broadcast_status_checked_at=payload.get(
                "broadcast_status_checked_at"
            ),
            uploader_channel_id=str(payload.get("uploader_channel_id") or ""),
        )
        message = f"Downloaded {summarize_chat_actions(download.parsed)} (video {video_id})"
        if not stored["created"]:
            message += "; capture content was already stored"
        runtime.log("info", message)
        return {
            "outcome": "found",
            "processed": 1,
            "found": 1,
            "message": message,
        }

    def status(self) -> dict[str, Any]:
        if self._database_path is None:
            return {
                "state": "stopped",
                "message": "Plugin has not been started",
            }
        status = database_status(self._database_path)
        state = "ready" if status.get("available") and status.get("compatible") else "unavailable"
        if status.get("available") and (
            status.get("schemaVersion") != SCHEMA_VERSION
            or status.get("integrationContractVersion")
            != INTEGRATION_CONTRACT_VERSION
        ):
            state = "incompatible"
        plugin_status: dict[str, Any] = {
            "state": state,
            "capabilities": sorted(self.capabilities),
            "database": status,
        }
        if state == "ready":
            plugin_status["searchCatalogCount"] = search.catalog_count(self._database_path)
            plugin_status["adminMetrics"] = [
                {
                    "id": "captured-videos",
                    "label": "Captured videos",
                    "value": int(status["capturedVideoCount"]),
                    "format": "integer",
                    "description": "Videos with at least one stored live-chat capture.",
                },
                {
                    "id": "live-captures",
                    "label": "Live captures",
                    "value": int(status["liveCaptureCount"]),
                    "format": "integer",
                    "description": "Completed captures made while broadcasts were live.",
                },
                {
                    "id": "replay-captures",
                    "label": "Recorded chats",
                    "value": int(status["replayCaptureCount"]),
                    "format": "integer",
                    "description": "Recorded live chats downloaded after broadcasts ended.",
                },
                {
                    "id": "chat-actions",
                    "label": "Chat actions",
                    "value": int(status["actionCount"]),
                    "format": "integer",
                    "description": "Newline-delimited JSON actions preserved from YouTube.",
                },
                {
                    "id": "chat-messages",
                    "label": "Chat messages",
                    "value": int(status["messageCount"]),
                    "format": "integer",
                    "description": "User-authored messages represented by stored actions.",
                },
                {
                    "id": "unique-channels",
                    "label": "Unique channels",
                    "value": int(status["capturedChannelCount"]),
                    "format": "integer",
                    "description": (
                        "Distinct uploader channels among videos with captured live chat."
                    ),
                },
                {
                    "id": "database-size",
                    "label": "Database size",
                    "value": int(status["databaseBytes"]),
                    "format": "bytes",
                    "description": "Current on-disk size of the YT Live Chat database file.",
                },
            ]
        return plugin_status

    def _authors(self, filters: dict[str, bool] | None) -> tuple[bool, bool, str]:
        filters = filters or {}
        if any(key not in self.search_filter_keys or type(value) is not bool for key, value in filters.items()):
            raise ValueError("Chat author filters must be own/others booleans")
        own, others = filters.get("own", True), filters.get("others", True)
        if own == others:
            return own, others, ""
        try:
            identity = self._account_identity() if self._account_identity else {}
            channel_id = identity.get("channel_id")
            if not isinstance(channel_id, str) or not channel_id.strip():
                raise RuntimeError("Account channel is unknown")
        except Exception:
            selection = "Own-only" if own else "Others-only"
            raise RuntimeError(
                f"{selection} live chat matches are unavailable because the YouTube account "
                "could not be verified. Check the configured cookie and proxy, then retry "
                "after one minute. Both Own and Others can be enabled to search all captured "
                "messages without account verification."
            ) from None
        return own, others, channel_id

    def filter_videos(self, query: str, *, filters: dict[str, bool] | None = None) -> dict[str, Any]:
        if self._database_path is None:
            return {"video_ids": frozenset(), "search_match_ids": frozenset()}
        try:
            authors = self._authors(filters) if query.strip() else search.ALL_AUTHORS
        except RuntimeError as exc:
            # Presence is local and independent of account-specific message matching.
            return {**search.filter_videos(self._database_path, ""), "search_error": str(exc)}
        return search.filter_videos(self._database_path, query, authors)

    def restrict_video_filter(
        self, video_ids: frozenset[str], *, filters: dict[str, bool],
    ) -> frozenset[str]:
        if self._database_path is None or not video_ids:
            return frozenset()
        return search.restrict_video_filter(self._database_path, video_ids, self._authors(filters))

    def search_result_descriptors(self, query: str, *, filters: dict[str, bool] | None = None) -> list[dict[str, Any]]:
        if self._database_path is None:
            return []
        if not query.strip():
            return []
        return search.descriptors(self._database_path, query, self._library_videos, authors=self._authors(filters))

    def scoped_search_result_descriptors(
        self, query: str, *, video_ids: frozenset[str], filters: dict[str, bool] | None = None,
    ) -> list[dict[str, Any]]:
        if self._database_path is None:
            return []
        return search.descriptors(
            self._database_path, query, self._library_videos, authors=self._authors(filters), video_ids=video_ids,
        )

    def hydrate_search_results(
        self, ids: list[str], query: str, *, filters: dict[str, bool] | None = None,
    ) -> dict[str, dict[str, Any]]:
        if self._database_path is None:
            return {}
        return search.hydrate(self._database_path, ids, query, self._authors(filters))

    def channel_search_lines(self, video_ids: list[str], query: str, *, filters: dict[str, bool] | None = None) -> dict[str, list[dict]]:
        return search.channel_search_lines(self._database_path, video_ids, query, self._authors(filters))

    def channel_search_video_ids(self, query: str, *, video_ids: frozenset[str], filters: dict[str, bool] | None = None) -> set[str]:
        return search.channel_video_ids(self._database_path, query, self._authors(filters), video_ids)

    def video_search_option_memberships(
        self, query: str, *, excluded_terms: tuple[str, ...] = (),
    ) -> dict[str, frozenset[str]]:
        if self._database_path is None:
            raise RuntimeError("YT Live Chat is not ready")
        try:
            channel_id = self._authors({"own": True, "others": False})[2]
        except RuntimeError:
            raise RuntimeError("Video counts need a verified YouTube account. Check the cookie and proxy, then retry.") from None
        return search.author_video_memberships(self._database_path, query, channel_id, excluded_terms=excluded_terms)

    def handle_api(
        self,
        method: str,
        path: str,
        query: dict[str, list[str]],
    ) -> tuple[int, Any] | None:
        if method == "GET" and path == "status":
            return 200, self.status()
        if method == "GET" and path == "filter-counts":
            try:
                memberships = self.video_search_option_memberships(
                    (query.get("q") or [""])[0], excluded_terms=tuple(query.get("excluded_terms", ())),
                )
            except RuntimeError as exc:
                return 503, {"error": str(exc)}
            return 200, {"filterCounts": {key: len(ids) for key, ids in memberships.items()}}
        own_messages_match = re.fullmatch(r"videos/([A-Za-z0-9_-]{11})/messages/own", path)
        if method == "GET" and (path == "own-message-counts" or own_messages_match):
            if self._database_path is None:
                return 503, {"error": "YT Live Chat is not ready"}
            try:
                if path == "own-message-counts":
                    video_ids = list(dict.fromkeys(query.get("id") or []))
                    if not 1 <= len(video_ids) <= 500 or any(
                        not re.fullmatch(r"[A-Za-z0-9_-]{11}", value) for value in video_ids
                    ):
                        raise ValueError("Expected between 1 and 500 YouTube video IDs")
                else:
                    limit = int((query.get("limit") or ["100"])[0])
                    offset = int((query.get("offset") or ["0"])[0])
                    capture_id = int((query.get("capture_id") or ["0"])[0])
                    expected_channel = (query.get("channel_id") or [""])[0]
                    if not 1 <= limit <= 500 or offset < 0 or capture_id < 1 or not expected_channel:
                        raise ValueError("Expected limit 1..500, nonnegative offset, capture_id and channel_id")
                try:
                    channel_id = self._authors({"own": True, "others": False})[2]
                except RuntimeError:
                    return 503, {"error": (
                        "Own messages are unavailable because the YouTube account could not be verified. "
                        "Check the configured cookie and proxy, then retry after one minute. "
                        "Other local chat results are unaffected."
                    )}
                if path == "own-message-counts":
                    return 200, {"videos": search.own_message_counts(self._database_path, video_ids, channel_id)}
                if channel_id != expected_channel:
                    return 409, {"error": "The YouTube account changed. Retry to load this account's own messages."}
                return 200, search.own_messages(
                    self._database_path, own_messages_match.group(1), channel_id, capture_id, limit, offset,
                )
            except ValueError as exc:
                return 400, {"error": str(exc)}
            except RuntimeError as exc:
                return 409, {"error": str(exc)}
        if method == "GET" and path == "collection":
            if self._database_path is None:
                return 503, {"error": "YT Live Chat is not ready"}
            try:
                filters = {}
                for key in self.search_filter_keys:
                    value = (query.get(key) or ["1"])[0]
                    if value not in {"0", "1"}:
                        raise ValueError("Chat author filters must be 0 or 1")
                    filters[key] = value == "1"
                return 200, search.collection(
                    self._database_path, (query.get("q") or [""])[0],
                    int((query.get("limit") or ["100"])[0]),
                    int((query.get("offset") or ["0"])[0]),
                    (query.get("sort") or ["newest"])[0], self._library_videos,
                    self._authors(filters), excluded_terms=tuple(query.get("excluded_terms", ())),
                )
            except ValueError as exc:
                return 400, {"error": str(exc)}
            except RuntimeError as exc:
                return 503, {"error": str(exc)}
        if method == "GET" and path == "videos":
            if self._database_path is None:
                return 503, {"error": "YT Live Chat is not ready"}
            try:
                return 200, {
                    "videos": video_replay_status(
                        self._database_path,
                        query.get("id") or [],
                    )
                }
            except ValueError as exc:
                return 400, {"error": str(exc)}
        messages_match = re.fullmatch(r"videos/([^/]+)/messages", path)
        if method == "GET" and messages_match:
            if self._database_path is None:
                return 503, {"error": "YT Live Chat is not ready"}
            video_id = urllib.parse.unquote(messages_match.group(1))
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                return 400, {"error": "Expected an 11-character YouTube video ID"}
            try:
                limit = int((query.get("limit") or ["250"])[0] or 250)
                offset = int((query.get("offset") or ["0"])[0] or 0)
                return 200, list_video_messages(
                    self._database_path,
                    video_id,
                    limit=limit,
                    offset=offset,
                    around=(query.get("around") or [""])[0],
                )
            except ValueError as exc:
                return 400, {"error": str(exc)}
        message_search_match = re.fullmatch(r"videos/([^/]+)/messages/search", path)
        if method == "GET" and message_search_match:
            if self._database_path is None:
                return 503, {"error": "YT Live Chat is not ready"}
            video_id = urllib.parse.unquote(message_search_match.group(1))
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                return 400, {"error": "Expected an 11-character YouTube video ID"}
            try:
                limit = int((query.get("limit") or ["100"])[0] or 100)
                offset = int((query.get("offset") or ["0"])[0] or 0)
                return 200, search_video_messages(
                    self._database_path,
                    video_id,
                    (query.get("q") or [""])[0],
                    limit=limit,
                    offset=offset,
                )
            except ValueError as exc:
                return 400, {"error": str(exc)}
        channel_videos_match = re.fullmatch(r"channels/([^/]+)/videos", path)
        if method == "GET" and channel_videos_match:
            if self._database_path is None:
                return 503, {"error": "YT Live Chat is not ready"}
            author_channel_id = urllib.parse.unquote(channel_videos_match.group(1))
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", author_channel_id):
                return 400, {"error": "Expected a YouTube author channel ID"}
            try:
                limit = int((query.get("limit") or ["100"])[0] or 100)
                offset = int((query.get("offset") or ["0"])[0] or 0)
                return 200, list_channel_chat_videos(
                    self._database_path,
                    author_channel_id,
                    limit=limit,
                    offset=offset,
                )
            except ValueError as exc:
                return 400, {"error": str(exc)}
        return None

    def handle_browser_asset(self, path: str) -> tuple[str, bytes]:
        content_types = {
            "browser.css": "text/css; charset=utf-8",
            "browser.js": "text/javascript; charset=utf-8",
        }
        if path not in content_types:
            raise KeyError(path)
        return content_types[path], Path(__file__).with_name(path).read_bytes()

    def shutdown(self) -> None:
        self._database_path = None
        self._config = {}
        self._library_videos = lambda ids: ()
        self._account_identity = None


def create_plugin() -> YTLiveChatPlugin:
    return YTLiveChatPlugin()
