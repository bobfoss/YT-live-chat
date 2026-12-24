# YT Live Chat design

## Scope

YT Live Chat (YTLC) is an optional YT Library sidecar for preserving YouTube
live-chat actions during an active broadcast and retrieving chat replay after a
broadcast ends. The source emitted by yt-dlp is newline-delimited JSON actions
(JSONL/NDJSON), despite its `.json` filename suffix.

The recorded-chat implementation provides a bounded worker for ended
livestreams plus a native-card availability indicator and bounded video-detail
message viewer with incremental loading and capture-scoped search.
Active-broadcast capture and synchronized playback remain later milestones.

## Ownership boundary

YT Library owns:

- canonical video identity and current broadcast observations;
- the shared persistent worker queue, run history, logs, stop/resume behavior,
  service capacity, and hook dispatch;
- YouTube cookie selection, validation, and safe temporary copies;
- general proxy configuration, request pacing, retry policy, and authenticated
  YouTube client/service behavior.

YTLC owns:

- chat capture and replay state;
- source JSONL artifacts and normalized chat data;
- its SQLite database, capture directory, parser, retention policy, metrics,
  API, and future browser surfaces.

The plugin config therefore contains only plugin-owned storage settings. The
plugin enable switch belongs to YT Library's Advanced Plugins configuration.

## Host video contract

The future host planning context will expose these fields:

- `video_type='livestream'` identifies livestream content. It does **not** mean
  the video is currently live.
- `broadcast_status` is `upcoming`, `live`, `ended`, an empty string, or null.
- `broadcast_started_at`, `broadcast_ended_at`, and
  `broadcast_status_checked_at` carry the corresponding observations.

Semantics are exact:

- `broadcast_status='live'` permits planning active capture.
- `broadcast_status='ended'` permits planning replay retrieval.
- null means the broadcast state has not been observed.
- an empty string means the video was confirmed not to be a broadcast.
- no broadcast state implies that chat exists or is available.

YTLC must keep its own attempted, available, unavailable, partial, failed, and
completed capture/replay state. It must not overload YT Library broadcast
fields with chat availability.

## Worker shape

Metadata scanning and chat acquisition are coupled only through enqueueing.
After a successful scan, the host hook may ask YTLC to plan a separate task for
that video. The metadata worker never downloads chat inline.

Active capture and recorded-chat retrieval are distinct plugin worker
processes. The implemented `replay` process requires the feature-negotiated
`youtube_ytdlp_v1` service. YTL supplies disposable cookies, proxy and request
policy, logging, retry limits, and cancellation. YTLC supplies the video ID,
the live-chat artifact options, and its plugin-owned staging destination.

The recorded-chat planner accepts only `video_type='livestream'` with
`broadcast_status='ended'`. It subscribes to `video_scan`, and its Advanced
bulk action plans eligible existing rows. Its internal states are `captured`,
`not_available`, `unavailable`, and `failed`, each with an observation time.
For `not_available` only, the host's `context.broadcast_retry_window` from
`broadcast_retry_window_v1` defines how recently the stream must have ended
to shorten the usual `replay_retry_days` backoff (default seven days) to at most
six hours. Each new observation restarts that interval. After the window,
the normal backoff applies. Missing, naive, invalid, or future end dates do
not qualify. `failed` and `unavailable` retain the normal backoff.

The host emits `recent_broadcast_retry` during manual and scheduled Update.
The hook plans only due `not_available` observations within that recent
window. Update dispatches them with its other work. A direct manual replay
request bypasses negative-observation backoff. All metadata-scan hooks
(including manual scans) obey it. Both paths skip captured targets. Only
the worker performs acquisition and records observations.
Stable video task IDs let the host deduplicate queued/running work. The worker
records the next observation so repeated automatic planning cannot hot-loop.
No chat availability is inferred from broadcast state.

yt-dlp output is validated as JSONL before it is atomically moved to a
content-addressed `.jsonl` artifact. Replays without viewer messages are discarded
from staging and recorded as `not_available`, with the existing replay retry
policy and a reason distinguishing them from an absent track. An empty response
cannot hide an existing capture with messages. YTLC stores immutable capture revisions
and normalized action rows containing offsets, action and renderer types,
message/author fields, and the preserved raw action payload. Repeating an
identical download reuses the source hash and does not duplicate actions or
statistics.
For explicit cleanup of previously stored empty replays, `discard_empty_replays`
takes capture IDs and checks both the stored message count and the action rows.
It keeps the original check time and falls back to the latest nonempty replay
if one exists. The caller handles the corresponding unshared source artifacts.

The browser integration is plugin-owned. It uses YT Library's generic
`entityCards` and `videoDetail` contracts, queries at most 500 video identities
per availability request, and retrieves at most 500 user messages per API page.
The viewer requests 100-message pages near the end of its resizable scroll
viewport. A plugin-owned FTS5 index supplies capture-scoped prefix search with
bounded pages and safe host-rendered match highlighting. YTLC also registers
global search through `unified_search_cards_v1` and Meta → Live chats through
`browser_collections_v1`. Core owns the shared Meta placement and requires the
global-search registration for collection visibility. No dependency on YTC is
introduced. Blank collections browse current captures; global cards require a
nonblank message-text match. All authors are eligible. Each stable `chat:<video-id>`
card represents the current capture and hydrates only the selected page's three
message excerpts. Newest/oldest use broadcast end/start, respectively, then the
other broadcast endpoint, then capture completion time. Like counts are null.
YTL supplies canonical titles through its bounded video lookup. Chat queries,
presence, prefix matching, and bounded revision-keyed match caching stay in YTLC.

Cards asynchronously enrich the selected page with `own-message-counts` (at
most 500 video IDs), using the existing author/capture index. Counts cover all
own message actions in the current capture, independently of query/author
filters, and appear between total messages and authors. This separate request
does not gate local search, cards, facets or result totals on account verification.
Failed verification displays an unavailable count and a retry control, never zero.
Show all replaces excerpts with full own messages, fetched in 100-message pages
from `videos/<id>/messages/own` (API maximum 500). Hide all restores excerpts.
The page API re-verifies the host account and requires the expected account and
current capture IDs, rejecting changes rather than mixing accounts or revisions.
Each expansion refreshes counts/identity and loads anew; generation checks discard
late responses after hiding, retrying or navigation. Errors clear partially loaded
messages and offer retry; there is no persisted ownership flag or schema change.

The additive `plugin_search_filters_v1` contract forwards `own`/`others`
booleans consistently to matching, collection browsing, and selected-page
hydration. Both default on, preserving all-author search. Selective author
queries use the host's `youtube_account_identity_v1` service; the plugin
receives only the cookie account's channel ID and observation timestamp, never
cookies. Ownership is evaluated dynamically against stored author channel IDs;
there is no capture-time ownership flag or migration. Match-cache keys include
the selected author groups and verified account ID. In Search, choosing only
the positive live chats presence branch also requires an eligible message from
at least one selected author group, even if the video matches native fields or
the query is blank. Chat-text matching still uses the selected author groups.
The main captured-chat count and absence facet remain independent of authors.

The sidebar count read finds distinct videos in the captured-chat matches for
the current text (all current captures for blank text), before author selections
or pagination. A video counts in both buckets if it has a matching message from
each. The collection counts those sets directly; Search counts author presence
in the native video facet population without requiring the message itself to
match the query text. Both load separately from results, so failed account
verification leaves these counts unavailable without changing results.

YTLC advertises the `channel_live_chat_history` capability and contributes a
browser `channelVideoTabs` entry. Its count and page requests query only the
latest capture associated with each video, group matching message actions by
canonical author channel ID, and return bounded video IDs to the host. YTL
hydrates and renders those IDs as native cards; YTLC never reads the YTL
database.
Timestamp links open the source video at the recorded offset; they are not an
embedded-player synchronization contract.

For uploader-level capture statistics, YTLC uses the negotiated
`library_video_lookup_v1` host service to copy canonical uploader channel IDs
onto its captured video targets. The plugin never opens the YTL database. The
cached unique-channel metric counts distinct uploader IDs among targets with a
stored capture, not chat participants.

## First-slice admin surface

YT Library's existing generic Advanced Plugins panel provides the YTLC
enable/disable switch. YTLC's status payload provides these zero-state metrics:

- captured videos;
- live captures;
- recorded chats;
- JSONL chat actions;
- chat messages;
- unique uploader channels among videos with captured live chat;
- database size.

The counters live in the plugin database so routine Admin polling remains a
constant-time read as the catalog grows.
