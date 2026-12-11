# Architecture

Lean In separates deterministic co-watching behavior from player, UI, model, provider, and
storage choices. The portable core defines what each component may see and when its output is still
valid. A host application supplies the actual adapters.

## Design Goals

- Keep the media player's clock authoritative.
- Let visible replies account for normal model latency without exposing later plot.
- Keep local files on the device while permitting narrow, short-lived analysis samples.
- Make every optional capability degrade explicitly.
- Stop provider spending when the client has disappeared or ended the session.
- Keep plot recall inside one active watch session.
- Support browser, desktop, iOS, Android, and embedded-player hosts through the same contracts.

## Non-goals

- Downloading, proxying, or redistributing full media.
- Bypassing DRM, subscriptions, regional restrictions, or source-site controls.
- Defining a companion personality or private prompt.
- Pre-generating dialogue or reactions for an entire work.
- Treating risk predictions or future plot as long-term memory.

## Components

```text
                                      +----------------------+
                                      | Player / media source|
                                      +----------+-----------+
                                                 |
                                      authoritative snapshots
                                                 |
                                                 v
+------------------+      HTTPS/IPC      +--------+---------+       +------------------+
| Browser/native   |<------------------->| Watch host       |<----->| Runtime store    |
| reference client |                     | routes + adapters|       | queue + TTL data |
+--------+---------+                     +---+----------+---+       +------------------+
         |                                   |          |
         | sparse client samples             |          +--------> subtitle/search
         |                                   |
         +-----------------------------------+---------------------> analysis provider
                                             |
                                             +--------------------> chat host/model
```

### Portable Core

The Python package owns:

- media identity and local-file revision rules;
- playback snapshot validation;
- timeline epochs after seek, media replacement, or recovery;
- current, reply-arrival, and scheduled-future windows;
- active-session plot recall;
- risk-event and timed-action validation;
- client sample-plan contracts;
- client-lease and worker-cancellation semantics.
- trusted viewing-duration, cross-part completion, and stable ticket semantics.

It does not own an HTTP framework, database, video player, UI toolkit, chat model transport, or
provider account. It ships replaceable default analysis and knowledge-card prompts so integrations
share the same evidence and spoiler boundaries without inheriting private product behavior.

### Host Adapters

| Adapter | Responsibility |
| --- | --- |
| `PlaybackAdapter` | Return authoritative snapshots and report seek/media changes. |
| `ClientSampleExporter` | Export only the short frame/audio material authorized by a sample plan. |
| `SourceSampler` | Optionally sample a network-accessible source on the server side. |
| `AnalysisProvider` | Convert frames, audio, subtitles, prior rolling state, and optional background into plot and risk records. |
| `KnowledgeProvider` | Optionally prepare a visible pre-play work-background card. |
| `KnowledgeSearchProvider` | Search through a host-selected external provider and return source rows. |
| `StructuredModelProvider` | Send a provider-neutral prompt bundle through Gemini, OpenAI-compatible, or another host transport. |
| `SubtitleProvider` | Resolve and normalize an optional timed subtitle track. |
| `PlotRecallAdapter` | Retrieve related chunks from the active session and watched range only. |
| `ContextHostAdapter` | Convert a context envelope into the host model's request format. |
| `ActionTransport` | Deliver validated timed actions to the correct client session. |
| `ReplyLatencyStore` | Persist one replaceable first-visible latency sample per chat job. |
| `RuntimeStore` | Persist sessions, leases, jobs, plans, chunks, risks, viewings, tickets, and idempotency records. |

### Network Source Sampling

Server-side source adapters should resolve fresh signed playback URLs at the start of every analysis
batch and extract target frames sequentially. Within one batch, a backup URL that succeeds becomes
the first candidate for later frames. If every candidate fails, resolve the URLs again and retry only
the current frame; do not discard or repeat frames already captured in that batch. Candidate-level
failures are diagnostic events, while only an all-candidate failure is an alerting failure.

`sample_frames_with_refresh()` implements this provider-neutral ordering and retry contract.
`BilibiliSource` supplies a public resolver using the WBI metadata endpoint and a per-instance
anonymous cookie jar initialized from the Bilibili homepage. It resolves the requested part's CID
and requests `qn=32` with DASH enabled, preferring AVC within 480p. `resolve_streams()` supplies
video and audio candidates. `sample_frames()` uses the same resolver with the host's frame extractor.
Signed URLs and cookies belong inside the host and must stay out of logs and status responses.

`align_rolling_sample_plan()` can be applied before persisting or returning a sampling plan. It
uses confirmed media-time subtitle cue intervals to move internal targets while preserving the
audio range and frame count. Bilibili frame extraction samples up to one second before the normal
content boundary to avoid seeking at physical EOF. On successful analysis, use
`bilibili_coverage_end()` with the model's confirmed coverage before recording it in the core.

## Media Identity and Time

Every request is tied to four values:

1. `session_id`: one co-watching run;
2. `media_id`: one work/episode/part/local asset;
3. `timeline_epoch`: a generation that changes when prior pending work becomes unsafe;
4. `snapshot_seq`: a monotonically increasing snapshot number inside an epoch.

`snapshot_seq` prevents stale network updates from moving playback backwards. `timeline_epoch`
invalidates already queued analysis, sample plans, delivery state, and danmaku after a seek or media
change. Completed plot/risk results remain reusable media-time cache when media identity and revision
are unchanged; they are re-associated with the new epoch before delivery. Wall-clock time never
replaces media time.

Approximate viewer corrections to intro/outro ranges are sampling references, not proof of exact
boundaries. They can cancel or redirect unfinished sampling, but cannot delete completed results or
advance analyzed coverage by themselves.

For local files, `media_id` is `local:<local_asset_id>`. The random asset ID identifies the user's
selection; `media_revision` detects that the selected file contents changed. Cache keys must include
both values. The original path, blob URL, and file handle stay on the client.

## Session Flow

```text
select media
    |
    v
detect capabilities ---- unsupported/DRM ----> ordinary playback with explicit degradation
    |
    v
create session + lease
    |
    +--> identify work / build optional background card
    +--> locate optional subtitles
    +--> request server or client sample material
    +--> prepare the initial plot window
    +--> prepare risk coverage when fear mode is enabled
    |
    v
user reviews preparation
    |
    +--> wait for minimum initial plot coverage
    +--> explicitly continue without protection in fear mode only
    |
    v
unlock playback
    |
    +--> heartbeat
    +--> playback snapshots
    +--> rolling analysis and session-only recall
    +--> chat context and timed actions
    |
    v
DELETE session or lease expiry -> cancel work -> purge temporary material
                                      |
                                      +--> return an existing earned ticket; never invent completion
```

Preparation is user-visible. A host must not call a session synchronized merely because a player
element loaded. It is synchronized only after the gateway has accepted the real media descriptor,
preparation has reached a confirmable state, and the start gate has been resolved.

## Viewing Completion and Tickets

One playback session is not necessarily one completed work. A `viewing_id` groups the selected
parts or episodes that belong to the same watch. Each accepted playback snapshot updates trusted
viewing time from the smaller of server-observed elapsed time and media movement adjusted by the
previous playback rate. Preparation, pause, and seek jumps do not count.

The completion boundary is `content_end_ms` when the viewer supplied one, otherwise the real media
duration. A part completes only after playback was unlocked, the authoritative playhead reached that
boundary, and either trusted continuous playback advanced in the same epoch or the player explicitly
reported `media_ended`. Ending or deleting a session never fabricates completion.

Session cleanup, saved progress, and completed viewing are separate state transitions. Saved progress
keeps the authoritative playhead and committed plot analysis under the same `viewing_id`, so a new
session can resume without fabricating or redoing already cached scenes. It creates no ticket.

The tested reference wiring is `ViewingLedger(analysis_retention=watch_core)`: the save transition
copies committed chunks, risks, coverage, knowledge-card data, and the subtitle reference into a
viewing-and-part cache, while resume rebinds them to the new session ID after validating media identity
and local `media_revision`. Raw samples and generated visual material are excluded. The bundled
`WatchCore` retention store is in-process; a production `RuntimeStore` persists the equivalent payload
to survive restarts. Without a connected retention store, saved progress must not claim that analysis
was retained.

An explicit completed-viewing action clears resumable progress and creates one stable structured
ticket even when the natural media-end signal was not reached; the separate `completed` field still
reports that fact truthfully. The ticket ID is deterministic for the viewing, retries return the same
ticket, and completion starts the completed-analysis cache TTL exactly once. The reference default
is 24 hours and hosts may configure it. Raw analysis samples and ordinary visual frames are always
cleaned up immediately. User-confirmed JPEG captures instead belong to the viewing and survive part
changes, save progress, completion, and clearing the current ticket back; the ticket stores only the
currently selected capture reference.

`ViewingLedger` provides the tested storage-neutral reference state machine; production hosts persist
its equivalent records. Tickets are standalone Lean In data and do not imply integration with a
personal watchlist or other private product storage.

## Local Media Flow

A local-capable client performs these steps:

1. Select a file and load metadata locally.
2. Verify playback, seek, random future reads, frame export, audio presence/export, and DRM status.
3. Enumerate or select the actual audio and subtitle tracks used by playback.
4. Generate a random `local_asset_id` and a content-sensitive `media_revision`.
5. Create the session without uploading the complete file.
6. Poll status for a client-managed sample plan.
7. Use a second reader to seek to authorized timestamps; never move the visible player.
8. Upload the plan ID, actual sampled range, sparse frames, and optional short audio.
9. Delete local temporary exports after acceptance, rejection, expiry, seek, or session end.

The plan is an authorization boundary. It includes media identity, revision, epoch, purpose, target
timestamps, allowed range, MIME types, and expiry. A host rejects material outside any of those
constraints.

Browser support is intentionally narrower than native/desktop support. The reference browser client
can export sparse frames through a hidden `<video>` element, but reports audio export as unavailable.
That produces an honest frame-only degradation. A native or desktop adapter can export a short
window from the selected audio track.

## Client Liveness

`updated_at` cannot represent client liveness because workers also update rows. Store a separate
client lease:

```text
client_seen_at
client_lease_expires_at
```

Session creation, heartbeat, status polling, playback synchronization, start, subtitle submission,
and sample submission may renew the lease. A dedicated heartbeat remains the reliable idle-playback
path.

Every source, knowledge, subtitle, timeline-prepass, and rolling scheduler checks:

```text
session is not ended AND client lease is valid
```

When the lease expires, the host ends the session as abandoned. It must cancel queued work, request
cancellation of running work, invalidate open sample plans, and purge temporary samples. A worker
restart scans using the lease, not only `ended_at`, so abandoned historical sessions cannot revive.

## Worker State Machine

```text
queued --claim--> running --valid commit--> done
   |                 |
   |                 +--> failed --eligible source resume--> queued
   |                 +--> cancel_requested / stale / expired --> cancelled
   +--> end/expiry -------------------------------------------> cancelled
```

Claiming a job is not permission to spend indefinitely. The worker rechecks session state:

1. immediately after claim;
2. before and after media acquisition;
3. before and after subtitle, search, or model calls;
4. immediately before result commit.

The lease token guards worker ownership. The session lease guards client presence. They are separate.
Canonical skip reasons are `session_ended`, `client_lease_expired`, `cancel_requested`,
`stale_timeline`, and `lease_lost`.

If the provider call already completed when cancellation arrives, the host may have incurred provider
cost, but it must still reject the stale result and avoid recording it as a committed analysis result.
Usage accounting should be written only for provider calls that actually occurred, immediately after
the provider response and before the post-call liveness check. Make provider-event writes idempotent
so retries count distinct calls while duplicate completion handling does not count one call twice.

`AnalysisWorker` reports `SourceSamplingFailure` through the host's failure callback before any
model call and releases its samples. A host that resumes a viewing can call
`WorkCoordinator.retry_source_on_resume()` for a failed, server-sourced rolling job in the
current media and epoch. The coordinator reuses that job and issues a new lease when claimed.
Provider usage, an expired lease, and changed media or epoch prevent requeueing.

The session ledger covers analysis, knowledge-card/search, and subtitle-provider calls. Track
`complete` (no queued/running work) separately from `pricing_complete` (every real call supplied a
price); an unpriced completed call must never be displayed as free.

## Preparation Modes

The user selects knowledge handling before playback:

- `known`: the companion/host already has enough work context; no broad background card is injected.
- `needs_summary`: a knowledge provider builds a visible background card, which the user confirms or
  explicitly skips.

The choice begins at analysis input construction, not only at final chat injection. A `known` session
must not silently receive the broad card through another field.

Every mode uses an initial plot-coverage gate. Playback stays locked until analysis reaches the
required range; hosts should default to five media minutes and clamp at the actual content end. Fear
mode adds real risk protection and may offer an explicit continue-without-protection action. Ordinary
mode has no bypass. Pending, degraded, and failed analysis never count as plot readiness or protection.

## Context Boundaries

The host builds separate context regions:

- `story_background`: optional continuity reference selected before playback;
- `related_watched_chunks`: relevant chunks from this session that already ended before the message;
- `current_chunks`: what was happening at the message snapshot;
- `reply_arrival_chunks`: a short lead window that accounts for expected response latency;
- `scheduled_future_chunks`: later material usable only for timed actions.

Visible replies stop at `reply_arrival_until_ms`. Scheduled-future material never enters visible
reply context. The configured reply lead is the initial fallback. After replies have been observed,
the current session's weighted first-visible latency replaces that fallback, is adjusted by playback
rate, and cannot expose more than two media minutes. Samples have a 30-minute half-life relative to
the latest observation. Client-displayed timing replaces the same job's gateway estimate and has
twice its source weight. Persist the observation time with each sample, and use
`summarize_reply_latencies()` if the host stores samples independently of `WatchCore`.

Visual context uses the same envelope. The portable selector chooses at most four deduplicated frames
for current plot, the top recalled plot, expected-arrival plot, and the reply-arrival boundary. It
rejects frames from another session, media, epoch, or beyond the visible boundary. Image composition,
storage, and model transport remain host responsibilities.

`WatchCore.visual_status` tracks generation and delivery for the current epoch. After writing
derived frames, pass the current live cache to `record_generation()`. After successful visual
delivery, call `record_delivery()` with that delivery's epoch. For status, pass the current live
frames to `status()` and expose the result under `visual_context`. Cache pruning removes frame
positions from status while preserving the generation and delivery timestamps for that epoch.

Recall candidates are scoped to the active session, current media, current epoch, cached plot chunks,
and already watched range. They are not long-term memory or global chat-history search.

## Risk and Timed Actions

Risk events contain a warning time, actual start/end, severity, categories, media, and epoch. The
client reacts only to confirmed events for its current session and epoch. A warning may appear early,
but never after the risky interval begins.

Timed danmaku is created from model intent such as `target_ms + text`. A host may receive that intent
through a native tool call or parse it from a hidden `[watch:danmaku media_time content]` marker.
Both adapters enter the same action validator; the host adds trusted session, media, epoch, and
action identifiers. Hidden markers are stripped from visible streaming output and chat archives.
The client rejects wrong-session, wrong-media, old-epoch, duplicate, expired, or excessively future
actions. Scheduling follows media time, so pause does not consume the remaining delay.

## Failure and Degradation Matrix

| Failure | Required behavior |
| --- | --- |
| Player works but snapshots are unavailable | Ordinary playback only; synchronization unavailable. |
| Local file plays but random reads fail | No client sampling; rolling analysis and fear protection unavailable. |
| Frames work but audio export does not | Frame/subtitle analysis only, explicitly marked degraded. |
| Subtitle provider is absent or no match exists | Continue with available audio/frames; show subtitle status. |
| Knowledge provider fails in summary mode | Show failure and allow explicit skip/retry according to host policy. |
| Initial plot coverage is pending | Keep playback locked; only fear mode may offer explicit unprotected continuation. |
| Client disappears | Lease expiry ends the session and stops new work. |
| Seek occurs during a provider call | Reject the old result at the post-call/commit guard. |
| DELETE races with a running job | Mark cancellation requested; post-call guard prevents commit. |

## Deployment Checklist

- Persist independent client leases and worker lease tokens.
- Make session end and queued/open-plan cancellation one transaction.
- Recheck liveness at every scheduler and expensive worker boundary.
- Keep cache keys revision- and epoch-aware.
- Use short-lived object storage or local temporary storage for samples.
- Separate provider credentials from browser configuration.
- Configure CORS and user authentication when the Web client is cross-origin.
- Expose explicit pending/degraded/failed states to clients.
- Log skip reasons without logging subtitle bodies, image bytes, chat text, or provider secrets.
- Test process death, network loss, seek races, end races, and worker restart behavior.
