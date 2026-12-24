# YT Live Chat

Licensed under the GNU General Public License, version 3 or (at your option)
any later version (`GPL-3.0-or-later`). See [LICENSE](LICENSE). Distributed
without any warranty; see the license for details. Third-party dependencies
retain their own licenses.

YT Live Chat is an optional sidecar plugin for YT Library. The informal project
name is **YTLC**.

YTLC downloads recorded live chat for ended livestreams through YT Library's
host-owned YouTube service. It preserves the source as JSONL, normalizes actions
into its own SQLite database, and reports capture statistics in YT Library's
Advanced Plugins panel. Replay download logs break down the action total into
messages and recognized non-message types, such as system notices. Unknown types
count as other actions. YT Library retains ownership of cookies, proxy policy,
request pacing, retries, logging, cancellation, and the persistent worker queue.

Captured videos receive a **Recorded chat** indicator throughout YT Library's
native video views. Their video detail page includes a collapsible, bounded
message viewport that loads 100-message pages as the viewer approaches the end
of the current window. Its search covers the complete captured chat with
indexed prefix matching, so `burn` also matches `burning`. **Search in → Live chats**
starts unchecked in global Search, Videos, and video searches within a channel
or playlist. Check it to include message text. The separate **live chats / no
live chats** filter still selects videos by captured-chat presence. **Meta →
Live chats** always searches chat messages directly. Timestamp links
open the YouTube video at each message's recorded offset. Chat author names
link to their local YTL channel entry using the captured `@handle` in the URL
when the captured author channel ID is present in the library. The viewer
does not yet synchronize with an embedded player.

Standard emoji shortcodes display as Unicode emoji in chat messages and search
excerpts, including in existing captures. Hover over a recognized emoji to see
its name. The Python `emoji` package supplies the shortcode and name data; YTLC
does not fetch emoji images. Unrecognized codes, such
as YouTube-only custom emoji, remain readable as text. Captures and search
matching are unchanged, so no rescan or reindex is needed.

Message authors use locally cached channel profile thumbnails, with round
initial-letter placeholders for unknown channels or missing/broken images.
Chat cards also show the uploader's cached profile thumbnail beside the title.
The same author presentation is used in the detail viewer, Meta collection,
and global search. No new profile images are fetched from YouTube.

Channel detail pages also receive a **Chat history** tab. It lists canonical
YTL videos whose latest captured chat contains messages from that channel,
ordered by the recorded broadcast end time. Channel history queries begin with
the indexed author rows, so unrelated actions in large captured chats are not
scanned to calculate the tab count or video page.

**Meta → Live chats** at `/live_chat` browses current captured chats, including
with a blank query, and searches only chat message text. It shares YTL's Meta
navigation with other enabled plugins and works independently of YT Comments.
Global chat cards require a nonblank matching query and share native sorting,
filters, and pagination. Each card represents one video's current capture and
shows up to three message excerpts with timestamp and known-author links.
The summary shows total messages, **own messages**, then authors. Own-message
counts cover the entire current capture, not just search matches. **Show all**
expands all your captured messages for that video in order, with full text,
profile thumbnails and timestamp links; **Hide all** returns to the excerpts.
Messages load in 100-message pages inside a scrollable card. Zero own messages
has no expansion button. Partial captures still only contain what was captured.
Counts load separately so optional account verification cannot delay local
results. If verification fails, the count is labelled unavailable (not zero),
with **Retry own messages**; no guessed or stale account identity is used.
Newest uses broadcast end (then start); Oldest uses broadcast start (then end).
Missing broadcast timestamps fall back to the capture time, labelled Captured.
Like counts are unknown. Superseded captures and system actions do not match.
Indexed matches use a bounded memory cache invalidated by current capture IDs;
no schema rebuild or library rescan is required.

The **own** and **others** checkboxes under Live chats in the left sidebar filter
message matches and excerpts, both on the collection and in global search.
With a host supporting `search_exclusions_v1`, `morning -rain` excludes chats
where a selected author matches `rain` in any message. Author counts apply
the same rule within each group.
With `search_phrases_v1`, `festival "live stream"` requires both parts in
one message. `festival -"live stream"` excludes any chat with that phrase in
a message from a selected author.
Both start checked (all authors); neither checked returns no chat cards. A chat
can qualify for both groups. “Own” means the active channel authenticated by
YTL's configured YouTube cookie, resolved by the host from YouTube account
settings—not a manually entered handle or a YT Comments identity. The host
caches that lookup for 15 minutes, invalidates it when the cookie file changes,
and reports failed authentication without guessing. Messages without an author
ID are shown with both boxes checked but omitted by a single-group filter.
Choices persist in YTL preferences and shareable URLs. Capture-presence facets,
video-detail chat search, and channel Chat history retain their existing scope.

If account verification is unavailable, Own-only and Others-only message
matching fail closed: global search omits that chat contribution and clearly
marks results/counts incomplete while native search and local capture-presence
filters continue. The dedicated Live chats collection reports the failure
instead of showing unfiltered chats. Query and controls remain available;
restore the cookie/proxy and use Refresh after the host's one-minute failure
backoff. Explicitly selecting both checkboxes searches all authors offline,
and selecting neither needs no account lookup. No stale identity is reused
after expiry, cookie/account changes, or a failed refresh. This requires the
host's additive `partial_video_search_v1` feature; no schema migration is needed.

## Install for local development

From this repository:

```powershell
& "..\YT Library\.venv\Scripts\python.exe" -m pip install -e .
```

Then register it in YT Library's local `yt_library.config.json`:

```json
{
  "plugins": {
    "live_chat": {
      "name": "YT Live Chat",
      "enabled": true,
      "config": "../YT Live Chat/yt_live_chat.config.json"
    }
  }
}
```

On first start, YTLC creates or upgrades its config and database. YT Library
owns the enable/disable control. When enabled, the Advanced Plugins panel shows
the plugin status, a **Download recorded live chats** action, queue/run state,
and capture statistics. Successful metadata scans enqueue a separate YTLC task
only when `video_type='livestream'` and `broadcast_status='ended'`.

YouTube can publish recorded chat after the broadcast ends. An observed
`not_available` result becomes eligible again after six hours during the first
72 hours after a known end. YT Library supplies this window to both Live Chat
and Subtitles. Upgrade YTL to a version with `broadcast_retry_window_v1`
before upgrading this plugin. Each manual or scheduled YT Library **Update**
queues due retries without a metadata rescan. A metadata scan can also
plan the retry once it is due.
Older broadcasts and other failures use `replay_retry_days` (default seven
days) on ordinary planning passes; a shorter configured interval remains
respected. **Download recorded live chats** explicitly
retries negative results regardless of age; it still skips captured videos.
To limit an explicit retry to one video, POST to
`/api/admin/plugins/live_chat/processes/replay/enqueue?video_id=VIDEO_ID`.
This Admin endpoint reads query parameters, not a JSON body, and starts the
common queue. Manual metadata scans retain automatic replay pacing.

See [docs/design.md](docs/design.md) for the agreed host boundary and future
worker shape.
