# Cat Rave Radio — Next / Previous plan

Status: plan only (2026-12-20). Station works in the Sonos app on v1.2.1
(233 sets, shared live stream). Token rotation explicitly deferred by Donovan;
nothing in this plan touches the token or config.

## Short answer

The Sonos app's native ⏭/⏮ transport buttons **cannot** be enabled for the
current station item. It is `itemType=stream` (live radio), and Sonos disables
skip forward/back for radio by design — on the app, the speaker touch
controls, and voice. There is no SMAPI flag that turns them on for a stream.

Two real routes exist:

1. **Phase 1 (quick win, in-app buttons):** repurpose Sonos **Content Actions**
   (the rating icons on Now Playing) as Next/Previous. Tapping an icon sends
   our server a `rateItem` SOAP call; we interpret the value and skip the
   shared stream server-side. Icons will be thumbs/heart glyphs, not ⏭/⏮,
   but the buttons live on the Now Playing screen.
2. **Phase 2 (proper native skip):** convert the service to **programmed
   radio / cloud queue**. Each DJ set becomes a queue item (track); Sonos then
   enables real Next/Previous (policies `canSkip` / `canSkipBack`), hardware
   buttons and voice included. This is a bigger architecture change: playback
   becomes per-room on-demand instead of one shared live stream.

Recommendation: do Phase 1 first (small, reversible, keeps the live-station
feel), live with it, and only do Phase 2 if native transport buttons are worth
losing the shared "everyone hears the same moment" stream.

---

## Current architecture (what we're building on)

All in `catrave_sonos.py` (single file, ~1,933 lines):

- `Selector` (line ~717): weighted shuffle of the 233-set pool into a queue
  deque; `next_set()` pops left, `peek_next()` shows up-next, `recent` deque
  avoids repeats. No concept of "previous" or an index — it's a one-way queue.
- `Station` (line ~864): producer thread. `_run()` loops: pop next set →
  `_play_set()` spawns `yt-dlp` (YouTube bestaudio) piped into `ffmpeg`
  (`-re`, loudnorm, MP3 192k) → `_pump()` broadcasts chunks to all listeners
  via `Broadcaster` (ring buffer + per-listener queues). One encoder, one
  shared timeline for every room/listener.
  - `Station.skip()` already exists: sets `skip_event`, kills yt-dlp/ffmpeg;
    `_run()` sees the event and immediately pops the next set. Listeners stay
    connected to `/stream.mp3`; they hear a short gap while the next set's
    yt-dlp/ffmpeg spins up (typically a few seconds), then the new set.
    **Next already works server-side** — it's exposed as `POST /skip` and the
    status-page "Skip to next set ⏭" button (LAN only).
  - `Station.history`: deque(maxlen=50) of finished sets with `played_at` /
    `played_seconds`, appended **after** a set ends. The currently playing set
    is in `Station.now`, not yet in history. `status()` exposes last 10.
  - Failure handling: a set that ends <20s without a skip is `mark_failed()`
    and removed from rotation. Skip-initiated endings bypass that.
- `SmapiService` (line ~1180): SOAP handler.
  - `station_metadata_xml()`: single item, `id=STATION_ID`,
    `itemType=stream`, `streamMetadata` with currentHost/currentShow/logo.
    No `dynamic` property tag (needed for Content Actions).
  - `getMetadata(root)` → that one stream item. `search` → same item.
  - `getMediaURI` → LAN `/stream.mp3` URL (audio bypasses the tunnel).
  - `getMediaMetadata` / `getExtendedMetadata` → station metadata
    (the v1.2.1 unwrapping fix lives here — don't regress it).
  - `getLastUpdate` → catalog hash from current video_id, `favorites=1`
    constant, pollInterval 30. **Note:** Content Actions icon refresh relies
    on the `favorites` value changing after a tap; today it's constant.
  - `rateItem` and friends → valid empty success (stub). This is the hook
    Phase 1 uses.
- HTTP handler: `/` status page (has Skip button), `/skip`, `/refresh`,
  `/stream.mp3` (ICY metadata), `/now.json`, `/healthz`, UPnP direct play
  (`/sonos/play`, `/sonos/stop`). Public tunnel exposes only token-guarded
  `/smapi/*` + logo/strings/pmap; everything else LAN-only.

Key constraint: **one shared stream**. Any skip changes what every listener
and every grouped/ungrouped room hears. There is no per-room position today.

---

## Option analysis

### 1. Native transport Next/Previous on the current stream item — not possible

Sonos treats `stream` items as live radio: skip forward/back are disabled by
content type, not by a policy we control. Sonos's own guides state "You can't
skip forward or go back when listening to a radio station" for speaker
controls, and the playback-status docs note available actions depend on
content type — "users cannot skip content on live radio stations."
Changing `itemType` to `program` alone doesn't fix it; `program` is for
programmed-radio containers backed by a cloud queue (option 3), and a bare
program item pointing at a live MP3 would at best behave like a track with no
queue around it (nothing to skip *to*).

### 2. Content Actions (rating icons) as Next/Previous — Phase 1, recommended

How it works (Sonos "ratings" mechanism):

- Portal: add a Content Action, Placement `NOW_PLAYING`, Resource `Stream`
  (docs confirm ratings work "on both tracks and streams").
- Two-button setup gives two icons on Now Playing. Icon **names** the app
  accepts are a fixed enum (from app code, via bonob's setup notes):
  `feedback-positive-unselected/selected`,
  `feedback-negative-unselected/selected`, `heart`,
  `NOW_PLAYING_ACTION_LEFT/RIGHT`, `SKIP_BACK_ACTION`, `SKIP_FORWARD_ACTION`.
  ⚠️ The `SKIP_*_ACTION` names are documented by Sonos only for **podcast
  quick-skips** (±seconds within an episode, value 0–60, state `DEFAULT`,
  icons `SKIP_FORWARD`/`SKIP_BACK`). Whether they render/behave on a stream
  item, and whether a tap reaches us as `rateItem` or is handled locally as a
  seek, is **unverified** — worth a 15-minute experiment (see Phase 1 step 0),
  but don't count on it.
- Safe mapping with documented behavior:
  - 👎 thumbs-down (`feedback-negative-*`) → **Next set** (semantically
    "not this one" — matches how programmed radio uses thumbs-down to skip).
  - 👍 thumbs-up (`feedback-positive-*`) → **Previous set** (less intuitive;
    alternative: heart = previous, thumbs-down = next, one-button + … no,
    max two icons total, so it's thumbs-up/thumbs-down or heart only).
- Tap flow: app → `rateItem(id=STATION_ID, rating=<On Action Set Value>)` →
  we call `station.next()` / `station.previous()` → respond
  `rateItemResult{shouldSkip:false}` (we already changed the stream
  server-side; `shouldSkip:true` would ask the player to skip, which it
  can't do on a stream — must stay false).
- Icon state: `getExtendedMetadata`/`getMediaMetadata` must include
  `<dynamic><property><name>…</name><value>…</value></property></dynamic>`
  matching the portal Action name/values, and `getLastUpdate`'s `favorites`
  value must change after a tap so the app re-fetches and redraws icons.
  Design: always report the neutral/unselected state (these are momentary
  buttons, not toggles), bump a counter into `favorites` on each action.
- Effort: small. Server: `previous()` + override queue (below), `rateItem`
  dispatch, `dynamic` tag, `favorites` counter. Portal: one Content Action
  (Donovan, ~5 min, exact values below). Risk: low; worst case icons don't
  render (portal/app enum mismatch) and we remove the action — playback
  unaffected. Caveat: icons are thumbs, labels/accessibility text come from
  localization strings we control, so we can name them "Next set" /
  "Previous set" even if the glyph is a thumb.
- Shared-stream caveat applies: anyone tapping Next changes it for everyone.

### 3. Programmed radio / cloud queue — Phase 2, proper native skip

How it works:

- Portal: add a **Radio Endpoint** URL on the Sonos Music API page
  (e.g. `https://<tunnel>/radio/v2.1/radio` — must be reachable by the
  player; note the player, not Sonos cloud, calls it, so it could even be a
  LAN URL if the portal accepts it — verify; SMAPI endpoint needed public
  HTTPS, radio endpoint likely same validation).
- Server implements 4 JSON endpoints under
  `/v2.1/radio/<containerId>/`: `context`, `version`, `itemWindow`,
  `timePlayed` (+ optional `item/<itemId>/rating`).
  - `context`: container `type: trackList.program` (or `station`),
    playbackPolicies: `canSkip:true, canSkipBack:true` (default false!),
    `canSkipToItem:false, canSeek:false, limitedSkips:false`
    (unlimited skips; skip the whole limitedSkipsState machinery),
    `notifyUserIntent:true` if we want a callback on each skip.
  - `itemWindow`: ~10 items centered on playhead; each item = one DJ set
    with unique id, track metadata (name, artist=channel, durationMillis,
    art), policies. Player resolves audio via SMAPI `getMediaURI(objectId)`
    per item.
  - `version`: contextVersion/queueVersion strings; bump queueVersion when
    the window changes.
  - `timePlayed`: accept and log/ignore.
- SMAPI changes: root browse returns a `program` container item instead of
  (or in addition to) the stream; `getMediaURI(set:<video_id>)` returns a
  **per-set on-demand stream URL**; `getMediaMetadata` per set.
- Audio architecture change (the big one): each set needs its own playable
  URL. New endpoint e.g. `GET /set/<video_id>.mp3` that spawns yt-dlp+ffmpeg
  for that set on demand and streams it (with `Content-Length` unknown →
  chunked; Sonos handles that for tracks, duration comes from metadata).
  Consequences:
  - Per-room independence: each room/group gets its own position, pause,
    previous/next, even seek if we add Range support (ffmpeg `-ss` restart —
    probably skip seek; `canSeek:false`).
  - Loses the shared live moment; two rooms hear different sets/positions.
  - More NAS load: one yt-dlp+ffmpeg pipeline **per playing room** vs one
    total today. Fine for 1–3 rooms; watch CPU.
  - Startup latency per set/skip: yt-dlp resolve + ffmpeg buffer, a few
    seconds — same gap as today's skip, but now also at every natural
    set transition (no gapless; `canCrossfade` could mask it).
  - Queue generation: itemWindow must be stable/coherent — maintain a
    server-side ordered playlist (history + current + upcoming from
    Selector) with stable item ids (`set:<video_id>:<cycle>:<n>` or a
    monotonic sequence number) so Previous walks back through actual history
    and Next redoes forward. This is the "playlist with an index" model
    (below), per container/session. Anonymous auth = one global queue state;
    two rooms starting the station would share queue state (playhead
    conflicts) unless we key state by something — SMAPI anonymous gives no
    user/room id in itemWindow calls (headers may include player info;
    unverified). Acceptable for a one-household station; note it.
  - Favorites: `station` container type keeps "favorite the station";
    requires Extended Metadata for radios capability in portal.
- Effort: large (new endpoint family, per-set streaming, queue state,
  portal radio endpoint, extensive on-device testing). Risk: medium-high —
  cloud queue is the least-trodden path for sandbox services; expect
  iteration against real player behavior. Reward: real ⏭/⏮ everywhere
  (app, speaker buttons, voice), per-room control, pause/resume.

### 4. Fallbacks (cheap, no portal)

- **Browse items "⏭ Next set" / "⏮ Previous set"** in service root:
  `getMetadata(root)` returns 3 stream items; tapping Next plays item
  `id=next`, whose `getMediaURI` first calls `station.next()` then returns
  the same `/stream.mp3`. Works from the browse list, not Now Playing.
  Risks: player/app may prefetch `getMediaURI` (autoplay-next, favorites
  validation) causing phantom skips; item titles are static (can't show
  "Next: <title>" reliably — actually we can, metadata is generated live,
  but the app caches browse lists). Mitigate with a debounce + only skip if
  the request isn't a repeat within N seconds. Cheap to add alongside
  Phase 1 as a belt-and-suspenders; decide after Phase 1 testing.
- **Web remote**: status page already has Skip; add Previous button +
  `/previous` endpoint, plus now/up-next/history display (already in
  `status()`). Zero Sonos risk, works from any phone browser on LAN.
  Do this in Phase 1 regardless — it's also the test harness.
- **UPnP direct control**: already have play/stop per room. UPnP AVTransport
  `Next`/`Previous` on a radio URI does nothing (same content-type rule).
  Not useful for skip; useful only to (re)start the stream in a room.

---

## Server state needed (both phases)

Replace the one-way flow with an explicit playlist model in `Station`:

- `playlist`: ordered list of set dicts = [...history..., current, ...upcoming]
  with `index` pointing at current. Selector still generates upcoming order
  (weighted shuffle cycles); Station owns index movement.
  - Simpler incremental version (Phase 1): keep Selector queue as-is, add
    `Station._override: deque` — sets to play next before pulling from
    Selector. `previous()` pushes target onto override; `next()` after a
    previous pushes the set you left onto override front (redo), else plain
    skip. History deque already holds the last 50 finished sets.
- `previous()` semantics (decide — open question 1):
  - If current set elapsed > threshold (e.g. 10s): restart current set
    (standard transport behavior).
  - Else: go to last history entry; repeated presses walk further back.
  - Restart = override with current set + skip_event (yt-dlp restarts from
    0; no seek support in the live encoder).
- Debounce/coalesce: ignore next/previous within ~2s of the last action
  (double-taps, rateItem retries); a skip while the next set is still
  buffering should still work (kill procs again) but not stack overrides.
- Failure interplay: a set reached via previous that fails <20s must not be
  `mark_failed()` banned if it played fine before — track `via_override`
  and skip the failure marking, or only mark failed on natural play.
  Also `Selector.recent` gets appended in `next_set()`; override plays
  bypass Selector, so recent/avoid-repeat bookkeeping needs a manual append
  to stay accurate.
- Encoder/listener behavior on skip: unchanged from today — procs killed,
  Broadcaster keeps listeners subscribed, brief silence/gap, ICY title and
  SMAPI currentShow update on next poll (≤30s; getLastUpdate catalog hash
  already changes with video_id). No listener reconnect needed.
- Persistence: none required. History/override are in-memory; container
  restart resets to a fresh shuffle (same as today).

## Exact changes by phase

### Phase 0/1 — Content Actions + previous (est. one session + portal 5 min)

`catrave_sonos.py`:
1. `Station`: add `_override` deque, `next()` (= existing `skip()` + redo
   bookkeeping), `previous()` (restart-or-back logic + threshold const),
   action debounce timestamp; `_run()` pops override before
   `selector.next_set()`; append override plays to `selector.recent`;
   don't `mark_failed` override plays.
2. `SmapiService.station_metadata_xml()`: add `<ns:dynamic>` property
   (name matches portal Action, neutral value). Keep streamMetadata as-is.
3. `SmapiService.handle()`: implement `rateItem` — map rating value →
   next/previous (constants shared with portal values), return
   `rateItemResult{shouldSkip:false}`; unknown values → no-op success.
   Remove `rateItem` from the stub list.
4. `getLastUpdate`: `favorites` = action counter (changes after each tap).
5. HTTP: `POST /previous` (+ keep `/skip`), status page Previous button,
   show history last-3. LAN-only like `/skip`.
6. Optional browse items `next`/`previous` in `getMetadata(root)` with
   debounce — only if Phase 1 icons disappoint.

Portal (Donovan): Content Actions → Add Content Action:
- Action: `catrave-skip` · Placement: `NOW_PLAYING` · Resources: `Stream`
- State 100 (neutral): inputs
  - Name `feedback-negative-unselected`, Icon `THUMBS_DOWN_UNSELECTED`
    (verify exact icon enum in portal dropdown), On Action Set Value `1`
    (= Next), Skip checkbox **off**, Title/success text "Next set"
  - Name `feedback-positive-unselected`, Icon `THUMBS_UP_UNSELECTED`,
    On Action Set Value `2` (= Previous), Skip off, text "Previous set"
- (Exact state/input structure to confirm against the portal form at
  implementation time; two-button rating docs are the template.)
- Step 0 experiment (optional, 15 min): first try `SKIP_FORWARD_ACTION` /
  `SKIP_BACK_ACTION` names with `SKIP_FORWARD`/`SKIP_BACK` icons, state
  `DEFAULT`. If they render on the stream and taps reach `rateItem`, we get
  real skip glyphs. If they render as ±seconds seek or don't appear, fall
  back to thumbs. Watch `[smapi]` logs during the test.

Tests (`tests/test_catrave_sonos.py`, currently 16 tests):
- previous(): restart when elapsed>threshold; back when elapsed<threshold;
  walk-back multiple; no-history no-op; next-after-previous = redo.
- override order vs Selector queue; recent bookkeeping; failed override set
  not banned; debounce.
- rateItem mapping (1→next, 2→previous, other→noop), shouldSkip=false XML.
- dynamic tag present in getMediaMetadata/getExtendedMetadata; favorites
  counter increments; getMetadata root unchanged (or 3 items if browse
  option taken); v1.2.1 getMediaMetadata unwrapping regression test stays.

### Phase 2 — Programmed radio (est. several sessions, only if wanted)

`catrave_sonos.py`:
1. Playlist-with-index model (above) as the single source of truth;
   item ids stable per queue entry.
2. Cloud queue endpoints `/v2.1/radio/<containerId>/{context,version,
   itemWindow,timePlayed}` (+ rating POST), JSON shapes per Sonos docs;
   policies canSkip/canSkipBack true, canSeek false, limitedSkips false.
   Must decide tunnel exposure: player calls these — LAN URL if portal
   allows, else token-guarded path through Funnel like `/smapi/<token>`
   (token in radio endpoint URL; rotation still deferred — reuse existing
   token, don't create new secret sprawl).
3. Per-set on-demand streaming `GET /set/<video_id>.mp3` (yt-dlp+ffmpeg
   per request, kill on disconnect, concurrency cap). LAN-only; getMediaURI
   returns LAN URL as today.
4. SMAPI: root returns program container (+ keep live stream item as a
   second entry "Cat Rave Radio — Live" so the current behavior survives);
   per-set getMediaMetadata/getMediaURI.
5. Keep Broadcaster/live stream running for the Live item and web remote.

Portal (Donovan): Radio Endpoint URL on Sonos Music API page; Extended
Metadata for radios capability if using `station` container type;
re-Refresh → Send; re-add service in app if prompted.

Tests: context/itemWindow/version JSON schema snapshots; window centering
on playhead; previous/next index movement incl. boundaries
(includesBeginningOfQueue); per-set stream endpoint (tone mode) headers +
disconnect cleanup; SMAPI container metadata. Plus on-device checklist
(app buttons, speaker touch, voice, grouping, pause/resume, favorite).

## Risks / unknowns

- Content Action icon enum + Stream resource availability in the sandbox
  portal form — verify live; docs are written for production partners.
- `SKIP_*_ACTION` on a stream: unverified (podcast quick-skip mechanism).
- App may cache Now Playing actions; docs say restart app after portal
  Content Action changes.
- rateItem arrives via Sonos cloud → tunnel → NAS: latency ~1s, fine.
  It carries no room identity — shared-stream skip affects all rooms.
- Phase 2 anonymous-auth queue state shared across rooms; radio endpoint
  URL validation (public HTTPS?) unknown until tried in portal.
- YouTube/yt-dlp: per-set on-demand (Phase 2) multiplies resolve calls;
  rate-limit/403 risk rises with rooms × skips. Live mode (Phase 1) keeps
  today's footprint.

## Open questions for Donovan

1. Previous semantics: restart current set if >10s in (standard), or always
   jump straight to the previous set?
2. Phase 1 icons: thumbs-down=Next / thumbs-up=Previous acceptable, or try
   the SKIP glyph experiment first (step 0)?
3. Shared stream: OK that Next/Previous affects every room/listener
   (Phase 1), or is per-room control the actual goal (→ Phase 2)?
4. Keep the live shared station as the main item if Phase 2 happens, with
   programmed radio as a second item — or replace it?

## Sources

- Programmed radio / cloud queue: https://docs.sonos.com/docs/add-programmed-radio
- Playback policies (canSkip/canSkipBack defaults): https://docs.sonos.com/docs/playback-policy-list
- Set playback policies: https://docs.sonos.com/docs/set-playback-policies
- Ratings / Content Actions (rateItem, dynamic tag, shouldSkip): https://docs.sonos.com/docs/develop-ratings
- Configure ratings (portal form fields): https://docs.sonos.com/docs/configure-ratings
- Podcast quick skips (SKIP_FORWARD_ACTION etc.): https://docs.sonos.com/docs/add-podcasts
- Radio skip disabled (content type): https://docs.sonos.com/reference/playback-playbackstatus
- Accepted Content Action names in app (community): https://raw.githubusercontent.com/simojenki/bonob/HEAD/docs/sonos-s2-setup.md
