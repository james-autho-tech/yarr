# yArr — Documentation

## What it does

All driven by `apps/yarr/apps.yaml` (behaviour) and the add-on's
Configuration tab (credentials):

1. **Genre discovery — movies** (`tick_discovery`, every
   `discovery_interval_hours`) — pulls TMDB picks, filters by `genres`
   + `min_rating`, excludes anything already watched (per Jellyfin's
   own watch history) / already in Radarr / already suggested before,
   and adds up to `max_suggestions_per_run` matches to Radarr.
   `genre_auto_add_enabled` (default `true`, a Settings-tab toggle) turns
   this specific behaviour off without touching surprises,
   watch-and-delete, or cleanup — those keep running independently. The
   master "yArr Engine" switch still stops everything, this one is just
   for genre auto-add on its own.
2. **Genre discovery — TV** (`tick_tv_discovery`) — same idea, using
   `tv_genres`/`tv_min_rating`/`tv_max_suggestions_per_run` against
   Sonarr, with its own `tv_genre_auto_add_enabled` toggle. Entirely
   opt-in: only runs once `sonarr_url`/`sonarr_api_key` are set in the
   Configuration tab.
3. **Surprise rotation** (`tick_surprise_check`/`tick_tv_surprise_check`,
   hourly polls against persisted random timestamps between
   `surprise_min_days`/`surprise_max_days` — separately for movies and
   TV) — same filtering, but tags the pick (`surprise_tag`/
   `tv_surprise_tag`) and tracks it separately. The web UI's **"Surprise
   Me Now"** / **"Surprise Me Now (TV)"** buttons trigger one
   immediately — these fire a plain HA event (`yarr_surprise_me_now`/
   `yarr_surprise_tv_now`) rather than pressing a real `input_button`
   entity, so there's nothing to set up in HA for them to work.
4. **Accept/Deny approval** (`surprise_requires_approval`, default
   `true`) — a surprise pick is proposed in the web UI (title, year,
   rating, genres) and never touches Radarr/Sonarr until you hit
   **Accept**. Only one proposal is outstanding at a time — a new one
   isn't picked until the current one is resolved. **Deny blocks that
   exact title outright** — see "Blocked titles" below. yArr never
   infers anything broader from a single denial (or a couple) — if you
   want a whole genre excluded, add it to `excluded_genres` yourself in
   the Settings tab. Set `surprise_requires_approval: false` to go back
   to auto-adding surprises outright with no gate; with approval off
   there's no Deny button, so titles are never auto-blocked — only a
   denied proposal blocks anything.
5. **Watch-and-delete** — once Jellyfin reports a *tagged surprise
   film* played past `completion_threshold_pct`, or a *tagged surprise
   show's last episode* crosses it (mid-series episodes don't count —
   yArr checks Jellyfin's own "fully watched" status for the series
   before scheduling anything), yArr schedules deletion
   `delete_grace_period_hours` later and sends an HA notification and
   shows a **Keep It** button in the web UI. `input_boolean.yarr_keep_surprise`
   / `yarr_keep_surprise_tv` are AppDaemon-owned virtual states (not
   real helpers — see `ha_support.yaml` if you want them as real
   dashboard-toggleable ones instead), flipped on by that button before
   the grace period elapses to keep the title instead of deleting it.
   Every tracked surprise also has its own **Delete** button in the web
   UI for an immediate, unconditional removal regardless of watch
   status — for "this was rubbish, get rid of it now." This never
   touches your regular library or the genre auto-adds — only titles
   yArr itself added and tagged.

## Settings tab (live edits, no restart)

The web UI's **Settings** tab holds every day-to-day behaviour knob you'd
plausibly want to change while using the app, all live-editable with no
`apps.yaml` edit or restart:

- **On/off switches**: `dry_run`, `genre_auto_add_enabled`,
  `tv_genre_auto_add_enabled`, `surprise_enabled`, `tv_surprise_enabled`,
  `surprise_requires_approval`, and `learn_genres_from_library`.
- **Genre lists**: `genres`, `tv_genres`, `excluded_genres` (shared by
  movies and TV), and the optional surprise-only overrides
  `surprise_genres`/`tv_surprise_genres` — add a genre by typing it and
  pressing Add, remove one with its chip's ×. The surprise-only lists
  default to "inherit the main genre list" (shown as such, with a
  **Customize** button); press **Inherit main list** to go back to that.
- **Tuning numbers**: `min_rating`/`max_suggestions_per_run` and their
  `tv_` equivalents.

They're implemented the same way as the existing "yArr Engine" master
switch and the "Keep It" buttons: AppDaemon-owned virtual states, not
real Home Assistant helpers (see the note on `ha_support.yaml` in item 5
above for why), set via HA's raw state-set endpoint from the web UI —
booleans as an `input_boolean`-style on/off state, genre lists as an
`input_text`-style entity holding the list in its attributes (its bare
state has no meaningful value), numbers as an `input_number`-style
entity holding the number as its state.

`apps.yaml` still has entries for all of these — they only ever seed the
value the *first* time the add-on creates the underlying entity (so
upgrading to this version doesn't silently change anyone's existing
behaviour). Once created, apps.yaml's value is never read again; change
it in the Settings tab instead. Explicitly **not** covered here — these
stay apps.yaml-only, either because they're structural (real side
effects on where/how a new add lands) or because changing them live
would need a different mechanism (rescheduling a timer, not just reading
a live value): root folders, quality profile names, minimum
availability, `discovery_interval_hours`/`tv_discovery_interval_hours`,
and every credential in the Configuration tab.

## TMDB setup

1. Create a free account at themoviedb.org, then generate an API key
   (v3 auth) at https://www.themoviedb.org/settings/api.
2. Put it into this add-on's Configuration tab as `tmdb_api_key`.

No OAuth, no device-code flow — that's it. TMDB has no concept of a
personal watch history, which is why "already watched" exclusion comes
from Jellyfin instead (see below) rather than from TMDB itself.

## TV/Sonarr setup (optional)

Set `sonarr_url`/`sonarr_api_key` in the Configuration tab — that's the
only switch. Once both are set, `tv_enabled` flips on and the TV
discovery/surprise ticks and the "Surprise Me Now (TV)" button start
working; leave either blank to stay movies-only.

Sonarr identifies shows by TheTVDB's id, not TMDB's, so yArr resolves
each TMDB candidate's `tvdb_id` via TMDB's own external-ids lookup
before it can be added — a result TMDB can't resolve a TVDB id for is
silently skipped, since Sonarr couldn't add it anyway.

`sonarr_language_profile_id` in `apps.yaml` is optional — only set it
if you're on Sonarr v3 and it rejects adds without one; Sonarr v4
dropped Language Profiles entirely.

## Learning your taste instead of a genre list (optional)

Turn on **Learn genres from library** in the web UI's Settings tab
(see above — no restart needed) to have yArr derive `genres`/
`tv_genres` instead of using the hand-typed lists, blending two
signals:

- **What Jellyfin says you've actually watched** — every watched/
  favourited item's genres, scored (base weight 1, +0.1 per replay, +3
  if favourited).
- **What's in your full Radarr/Sonarr library at all** — every title
  currently in your library (the Library tab's own data), scored at
  the same base weight 1 regardless of watched status. Owning
  something is a weaker signal than having watched it, but it still
  counts — and a title that's both owned and watched naturally ends up
  weighted higher than one merely sitting there unwatched, since it
  contributes to both passes.

The top `taste_top_n_genres` (default 5) by combined score become the
effective genre filter, refreshed on the same `watched_resync_hours`
cadence as the watched-id caches. If neither signal has yielded
anything yet (e.g. a brand new Jellyfin instance and an empty
library), yArr falls back to the configured `genres`/`tv_genres` lists
rather than running with no genre filter at all.

## Jellyfin setup

Jellyfin does several jobs here:

**Watch-history exclusion** — `jellyfin_url`/`jellyfin_api_key` (both
required) let yArr read your account's own played-movie/show list,
cached and resynced every `watched_resync_hours`. On a single-user
Jellyfin instance, yArr just uses whichever account its API key's own
user lookup returns first; if you run multiple Jellyfin users, set
`jellyfin_username` in `apps.yaml` to pick the right one.

**Playback-stop webhook** — yArr never opens its own port for this;
Jellyfin posts to a plain Home Assistant webhook URL instead, which an
automation (created automatically via HA's Config API — see
[ha_support.yaml](rootfs/opt/appdaemon/apps/yarr/ha_support.yaml) for
the equivalent YAML, kept only as documentation/manual fallback)
relays into an event yArr listens for. One webhook handles both movies
and TV episodes.

1. In Jellyfin, install the **Webhook** plugin (Dashboard → Plugins →
   Catalog).
2. Add a new webhook, pointed at:
   `<your HA base URL>/api/webhook/yarr_playback_stop`
3. Under **Notification Type**, enable **Playback Stop**.
4. Under **Item Type**, select **Movies and Episodes** (or leave
   unrestricted) — both flow through the same webhook, dispatched by
   `ItemType` on yArr's side.
5. Make sure the webhook's JSON template includes at least:
   `NotificationType`, `ItemType`, `Name`, `PlaybackPercentage`,
   `Provider_tmdb`, `Provider_imdb` (for movies), and `SeriesId`,
   `SeriesName` (for episodes) — Jellyfin's default template usually
   already includes all of these. If a movie payload ever omits the
   provider IDs, yArr falls back to looking them up via the Jellyfin
   API directly by item id.

This assumes Jellyfin is on the same network as Home Assistant (the
automation sets `local_only: true`). If Jellyfin is external, edit the
`yarr_playback_stop_relay` automation in Settings → Automations to set
`local_only: false` and use your HA external URL instead — at your own
risk, since that opens the webhook to anything that can reach that
URL. (Note: yArr recreates this automation on every add-on start, so a
manual edit like this gets overwritten on update — if you need this
permanently, do it in `ha_support.yaml` and switch to the manual
package-file install instead.)

### Testing the webhook manually

`curl` the webhook URL directly from a device on your network:

```bash
# Movie
curl -X POST '<your HA base URL>/api/webhook/yarr_playback_stop' \
  -H 'Content-Type: application/json' \
  -d '{"NotificationType":"PlaybackStop","ItemType":"Movie","Name":"Test Film",
       "PlaybackPercentage":"95","Provider_tmdb":"<a tmdb id currently tracked as a surprise>"}'

# Episode (series-level "fully watched" is still checked live via the
# Jellyfin API, so this alone won't trigger a delete unless every
# other episode in the series is also marked played in Jellyfin)
curl -X POST '<your HA base URL>/api/webhook/yarr_playback_stop' \
  -H 'Content-Type: application/json' \
  -d '{"NotificationType":"PlaybackStop","ItemType":"Episode","SeriesName":"Test Show",
       "PlaybackPercentage":"97","SeriesId":"<the Jellyfin item id of a tracked surprise series>"}'
```

## Library: search, request, and manage your existing collection

The **Library** tab is always on (no config needed to enable it) and
has two parts, both shown as a poster-card grid rather than plain
rows. Search results show TMDB's own poster; existing library items
show the poster Radarr/Sonarr already cached for them (no extra API
calls to fetch it) — either falls back to a plain title card when no
poster art is available.

**Search & Request**: type a movie or show title and press Search
(there's no live-as-you-type search — see "Why isn't search instant"
below). Each result shows either a **Add** button or an **In library**
badge if you already have it. Add uses the exact same path as genre
auto-add and surprise picks: the default profile and root folder picked
on the Profiles tab (falling back to `radarr_root_folder`/
`radarr_quality_profile_name`, or the Sonarr equivalents), immediately
searched for on add — no separate "request queue" or approval step,
since this is a single-user tool, not a multi-user request system.

**Your Library**: every movie/show already in Radarr (and Sonarr, if
enabled) — not just what yArr itself suggested or surprised you with
— with title, year, size on disk, and a text box that filters the
table client-side as you type (no server round-trip). Refreshes
automatically every `library_refresh_interval_hours` (default 1h —
cheap, a single Radarr/Sonarr GET each, no NAS filesystem walk) or on
demand via **Refresh Library**.

**Deleting from your library is off by default.** Every other delete
in yArr only ever touches something yArr itself added (a surprise, a
duplicate file, a junk folder). A full-library delete can remove a
movie or show you've owned and organized for years, that yArr has
never touched at all — a real step up in blast radius. Set
`allow_library_delete: true` in `apps.yaml` to enable the Delete
buttons here; until then they're shown disabled with a note explaining
why. Even once enabled, every delete still needs its own confirm in
the web UI, same as everywhere else.

Every delete (Library tab and surprise deletes) also adds the title to
Radarr's / Sonarr's import exclusion list, so a monitored collection or
import list can't add it straight back. Remove it from that list in
Radarr/Sonarr if you want it again.

**Why isn't search instant?** yArr's web UI and its AppDaemon engine
deliberately never talk to each other directly — every button press
fires a Home Assistant event and polls for the result, which is far
too slow to do on every keystroke. Type your query, press Search, and
results appear a couple of seconds later, the same way every other
action in yArr works.

**Suspicious Series** (TV only, same section): every library refresh,
yArr flags Sonarr entries whose title looks like a raw release filename
rather than an actual show name — e.g. `Body of Proof S02E10 1080p WEB
h264-FaiLED` — and lists them here for review. yArr itself only ever
adds a series via a TMDB-resolved title, so a match here always means
something else fed Sonarr an unparsed release string as a series title
(a bad manual add, or a script hitting Sonarr's API directly are the
usual culprits — check Settings → Import Lists too, a misbehaving list
feed is a common source). Detection looks for an embedded season/episode
code (`S02E10`) or two-or-more scene-release tokens (resolution/source/
codec, e.g. `1080p` + `WEB` + `x264`) — either alone is unambiguous, so
this shouldn't flag a real show. Nothing is ever deleted automatically:
this only surfaces candidates, and deleting one uses the exact same
Delete action/`allow_library_delete` gate as the rest of the Library
tab.

## Profiles: quality profiles and defaults for new adds

The **Profiles** tab shows every quality profile in Radarr (and Sonarr,
with TV enabled), read live from them:

- **Edit**: rename, tick which qualities are allowed, choose the
  "Upgrade until" cutoff and whether upgrades are allowed, then
  **Save**. Edits are applied to the full profile as Radarr/Sonarr
  returned it, so custom format scores and anything else not shown on
  the tab are kept exactly as they were.
- **Copy** makes a new profile from an existing one (same qualities,
  cutoff and custom format scores); **Delete** removes one — Radarr/
  Sonarr refuse if anything still uses it, and yArr refuses to delete
  whichever profile is its own default for new adds.
- **Defaults**: the two dropdowns above each app's profiles set the
  quality profile and root folder everything yArr adds uses — genre
  auto-add, surprises and Library requests. Persisted across restarts;
  until you pick one, apps.yaml's `*_quality_profile_name`/
  `*_root_folder` apply. Renaming the default profile here keeps it the
  default.
- **Search all missing** asks Radarr/Sonarr to search for every
  monitored item without a file — can queue a lot at once.

**Purple picture fix (Dolby Vision)**: Dolby Vision files with no
HDR10 fallback layer (profile 5, common on streaming WEB-DLs) play with
a purple/green cast on any client that can't decode Dolby Vision itself
when Jellyfin can't tone-map them during a transcode. **Block Dolby
Vision** creates a custom format in Radarr/Sonarr — release title says
DV/DoVi/Dolby Vision *and* doesn't also say HDR10/HDR10+/HLG — and
scores it -10000 in every quality profile, so those releases are never
grabbed (hybrid DV + HDR10 releases, which fall back fine, are still
allowed). Below it, every library file whose media info reports plain
"DV" is listed; **Replace** deletes that file and searches for another
copy (only enabled once blocked, so the search can't grab another
purple one), then rescans Jellyfin. Re-checked on every library refresh.

Per title, click any poster on the Library tab: the detail view now
has a **Quality profile** dropdown, a **Monitored** toggle and **Search
now**; shows also list each season with its own monitored toggle,
downloaded/total episode count and a per-season **Search**.

Every change honours **Dry run** (logged, never sent) and shows up in
the Log tab either way.

## Blocked titles

Denying a proposed surprise (movie or TV) blocks that exact title
outright, everywhere — a hard filter from genre auto-add and from
future surprise picks, on any medium, until you unblock it. This is
deliberately narrow: denying one title never infers anything about a
whole genre on its own (see item 4 above) — if you want a genre gone
entirely, add it to `excluded_genres` yourself in the Settings tab.

The web UI's **Blocked** tab lists every currently-blocked movie and
show, with an **Unblock** button per row — pressing it makes that
title eligible for auto-add/surprise again immediately, no restart
needed. There's no size cap or expiry; a blocked title stays blocked
until you explicitly unblock it.

## Audiobooks (optional)

Set `lazylibrarian_url`/`lazylibrarian_api_key` in the Configuration tab
(the key is LazyLibrarian's Config, Interface, API key; the API must be
enabled). Optionally set `audiobookshelf_url` for a header link to your
player. The web UI then gets an **Audiobooks** tab:

- **Find** looks a title up through LazyLibrarian's book sources (this
  can take up to a minute) and lists matches.
- **Request** adds the book to LazyLibrarian, marks its audiobook
  Wanted and starts a search; LazyLibrarian sends it to SABnzbd and
  files it under Author/Title for Audiobookshelf to pick up.
- The list shows every requested audiobook (downloading, wanted,
  failed, ready to listen), refreshed every 10 minutes into
  `sensor.yarr_audiobooks`. **Search all wanted** re-searches the lot.

Indexers come from LazyLibrarian itself (Prowlarr can sync them to it).

## Prowlarr (optional)

Set `prowlarr_url`/`prowlarr_api_key` (Prowlarr's Settings, General, API
key) to add a Prowlarr header link and an **Indexers** section at the
bottom of the Profiles tab: each indexer, whether it's enabled and
healthy (or failing, and until when), and its search, grab and failure
counts with average response time. Refreshed every 15 minutes into
`sensor.yarr_prowlarr`. Read-only: indexers are managed in Prowlarr.

## SABnzbd monitoring (optional)

Set `sabnzbd_url`/`sabnzbd_api_key` in the Configuration tab. Once both
are set, `sensor.yarr_sabnzbd_status` publishes queue status (speed,
size left, ETA, up to 10 in-progress items) every 60 seconds, and the
web UI gets a SABnzbd card with **Pause All** / **Resume All** — the
same as SABnzbd's own global pause button. If SABnzbd has a scheduled
pause/resume set (Config → Scheduling), that still fires at its next
scheduled time, so a manual Resume during a scheduled-pause window only
lasts until the schedule's next entry. yArr never cancels, deletes or
reorders individual jobs.

## Media cleanup: duplicates + failed unpacks (optional)

Finds candidate duplicate files directly on your NAS by exact file
size — a strong signal on its own for video files above a size floor
(default 50MB, well past trailers/samples), and far cheaper than
hashing whole files across a large library. Deleting is manual and
per-file: yArr never auto-deletes anything it finds — it lists
candidate groups in the web UI's Duplicates tab, and each file gets
its own **Delete** button for you to act on individually.

A folder Radarr or Sonarr actually uses is never listed as junk or a
stranded unpack, whatever its name (a series imported into an
`_UNPACK_` folder, or a folder holding a file they track). This is
checked when the scan runs and again right before each delete; if
Radarr/Sonarr can't be reached, nothing is deleted.

Different encodes of the same film (say a 20GB encode and a 51GB remux)
never share a size, so each scan also asks Jellyfin for films it has
matched to more than one file (same IMDb/TMDB id, or several versions of
one item) and lists those as groups too. Bulk delete keeps the copy
Radarr tracks, so check these groups first if you prefer the other one.

This needs two things, in order:

1. **HA's own `/media` share has to actually point at your NAS** —
   Settings → System → Storage → Add Network Storage, using the same
   CIFS/NFS share your Radarr/Sonarr/Jellyfin containers already point
   at, with Usage set to **Media**. Supervisor add-ons (yArr included)
   can only mount HA's own predefined shares, not arbitrary Docker bind
   mounts — this step is what makes that share exist in the first
   place. yArr's `config.yaml` declares a writable `media` map entry
   (write access is needed for the per-file Delete button); it just has
   nothing to see until this step is done.
2. Set `media_scan_paths` in `apps.yaml` to the actual subpaths under
   `/media` your library lives at once that share exists (e.g.
   `/media/movies`, `/media/tv`) — check what's actually there via
   Developer Tools or HA's own Media browser if unsure. Empty (the
   default) means the whole feature stays off.

Runs on `media_scan_interval_hours` (default 24h), or trigger one
immediately with the **Scan Now** button in the web UI's Duplicates
tab. `media_scan_min_size_mb` (default 50) filters out small files
that would otherwise produce noisy false-feeling matches.

**Deleting a file**: the web UI's per-file Delete button (with a
confirm prompt) removes exactly that file off the NAS mount — yArr
only ever acts on a path that was actually part of the last scan's
results, never an arbitrary path, so it can't be tricked into deleting
something it hasn't itself just reported. After a successful delete:

- Any now-empty parent folder left behind gets removed too, walking
  upward until it hits a folder with content or one of your configured
  `media_scan_paths` roots — it never deletes the root itself, and
  never walks outside it.
- yArr tells Radarr and (if enabled) Sonarr to rescan their libraries,
  so neither one's database goes stale after a delete that bypassed
  their own delete flow entirely.
- The surviving copy (whichever duplicate wasn't deleted) gets a
  Radarr `RenameMovie` / Sonarr `RenameSeries` command fired for it, in
  case it doesn't match your configured naming format — it's arbitrary
  which of the duplicates Radarr/Sonarr originally considered "the"
  file. Best-effort: a failure here is logged but never undoes the
  delete itself.

**Bulk delete**: the Duplicates tab also has a **Delete All Inferior
Duplicates** button. Each scan cross-checks every group against
Radarr's/Sonarr's actually-tracked files and computes how many are
safe to remove — shown as "Safe to bulk-delete" next to the group
count. A group only counts as safe when *exactly one* file in it
matches a tracked file; if zero or more than one match, that group is
left alone for manual review rather than guessed at. One click, one
confirm (showing the count), then every safe file across every group
is deleted in one pass, followed by a single Radarr/Sonarr rescan —
same empty-folder cleanup as the per-file delete, but no per-file
rename pass (the survivor in a bulk-safe group is by definition already
the file Radarr/Sonarr has tracked, so it should already match your
naming format).

The tracked-file match is by **filename, not full path** — Radarr/
Sonarr almost always see your library through a different mount than
yArr does (their own Docker container's own volume mount vs. Home
Assistant's `/media` share pointed at the same NAS share), so the two
sides' absolute paths for the identical physical file routinely don't
match at all, only the filename does. Comparing full paths here would
silently leave every group "unmatched" with no error — exactly what
happened before this was fixed, with the bulk-delete count stuck at 0
on every scan despite the scan itself succeeding.

**Failed unpacks / junk** (same tab, same scan pass): SABnzbd renames
a download's working folder to `_UNPACK_<name>` while extracting it,
or `_FAILED_<name>` if extraction errors out, and normally cleans up
after a successful unpack. A failed or interrupted unpack can leave
that folder sitting there indefinitely — and if it's inside a path
Jellyfin scans, Jellyfin shows it as a bogus library entry (this is
the usual cause of a stray "UNPACK" item showing up in Jellyfin). The
same scan pass also looks for stray raw archive pieces (`.rar`,
`.r00`-`.r99`, `.par2`) that never got extracted into anything at all.
Both are reported under **Failed Unpacks / Junk** in the same tab.
Deleting a folder here removes it and everything inside it
(`shutil.rmtree`, not a single file). After any delete, yArr also asks
Jellyfin to refresh its library (`POST /Library/Refresh`) so the bogus
entry disappears right away instead of waiting for Jellyfin's own next
scheduled scan. yArr does the same after duplicate deletes and Library
deletes, and the Library tab's **Rescan Jellyfin** button triggers one
on demand — use it when Jellyfin shows episodes or movies whose files
are gone ("dead" entries that won't play). That library scan is the
only write this add-on ever makes to Jellyfin; everything else is
read-only.

**Four gates, every one biased toward "leave it alone"**: something
only ever gets called junk once it passes all four, and any doubt on
any of them means it's excluded this scan (try again next time) rather
than guessed at — the failure mode here is real, wanted data getting
deleted, so every check defaults to caution:

1. **Old enough** — hasn't been modified for `junk_min_age_hours`
   (default 1h). Without this, a folder SABnzbd is actively extracting
   into *right now* would look identical to one it abandoned. If a
   file's age genuinely can't be determined (a read error mid-check),
   it's treated as "just modified" — never as "definitely old enough."
2. **Actually measurable** — if any file inside can't be sized (a
   network hiccup mid-scan), the whole folder is skipped rather than
   silently undercounting it as smaller (or emptier) than it really
   is. This is what let a genuinely non-empty folder get treated as
   safe to auto-delete in an earlier version — an inability to measure
   something must never be mistaken for "there's nothing there."
3. **Not something SABnzbd's own queue still considers active** — file
   age alone can't tell a stalled job apart from one stuck on slow
   par2 repair, or one you paused on purpose intending to resume. If
   SABnzbd monitoring is configured, its live queue is checked
   (loosely, by normalized name) before anything is ever called junk;
   a name match there excludes it regardless of age.
4. **No complete-looking video file inside** — a folder can finish
   extracting and still sit under an `_UNPACK_` name if only the final
   rename/import step got interrupted. If it contains a video file
   (`.mkv`/`.mp4`/etc.) at or above 100MB, it's excluded entirely —
   that's not leftover junk, it's unimported content that needs a
   human to look at it, not a delete.

**Auto-delete vs. manual delete**: an empty (0-byte) junk item that
passes all four gates — SABnzbd created the folder or file but never
wrote any real data into it before giving up — is deleted
automatically on every scan, no button required, because there is no
content it could possibly destroy. Anything with real bytes in it
always needs an explicit delete: either its own per-item Delete
button, or **Delete All Junk** (one click, one confirm that lists the
actual item names, not just a count, so you can eyeball them first) to
clear every remaining item from the last scan in a single pass — no
"only one tracked copy" ambiguity check like bulk duplicate delete,
since a junk entry is unambiguously junk by definition once it's
passed all four gates above.

**Free Up Space** (same tab, same `media_scan_paths` opt-in — checking
real disk usage needs that NAS mount to exist under `/media`
regardless): every `space_check_interval_hours` (default 6h), yArr
checks free space on the first configured `media_scan_paths` entry.
Once usage crosses `low_space_threshold_pct` (default 90%), it ranks
your library's least-recently-active titles and lists them here —
titles never watched (ranked by how long they've sat, using
Radarr/Sonarr's own "added" date) and titles watched long ago (ranked
by Jellyfin's last-played date) sort together on one timeline, oldest
activity first.

**This is purely a recommendation list — yArr never deletes anything
here on its own.** Each candidate's Delete button is the exact same
action as the Library tab's own full-library delete
(`allow_library_delete` must be enabled, and every delete still needs
its own confirm) — this feature only adds the ranking and the
disk-usage trigger, no new deletion path or blast radius. Press **Check
Space Now** to check immediately instead of waiting for the next
scheduled check; if usage drops back under the threshold, the candidate
list clears itself automatically.

## Stuck/dead download cleanup

Some NZBs have dead links — missing articles, or a fake release from the
indexer — and never resolve. Radarr's/Sonarr's own queue just shows them
as "downloading" forever, even with their own stalled-download settings
enabled, since nothing ever explicitly tells them the download failed.

Every 30 minutes, yArr checks each configured medium's own Activity/
Queue (`GET /queue` on Radarr and, if `tv_enabled`, Sonarr) and clears
anything that's either:

- **Carrying a non-empty error message** — confirmed against a real
  instance that this is the signal that actually works: Radarr/Sonarr
  can leave `status`/`trackedDownloadStatus` reporting perfectly healthy
  (`"downloading"`/`"ok"`) on an item that's already dead, with the real
  reason only ever surfacing in its `errorMessage` (e.g. `"Corrupt RAR
  file"`, or SABnzbd's own `"Aborted, cannot be completed"` for an NZB
  with missing articles). `trackedDownloadStatus`/`status` are still
  checked too, as a fallback for versions that behave differently, but
  don't rely on those alone. Cleared immediately regardless of age.
- **(TV only) never resolved to an episode at all** — Sonarr's queue
  entry has no `episodeId`, meaning it never worked out which episode a
  release even is. Shows up in Sonarr's own Queue page as a blank
  Episode/Episode Title column. This will never resolve no matter how
  long it sits, so it's cleared immediately regardless of age too.
- **Simply been queued longer than `stuck_download_max_hours`** (default
  12, Settings-tab editable) with neither of the above — a genuinely
  dead-but-silent download.

**A word of caution before you turn this on live**: if your queue has
several items sitting at `sizeleft: 0` for days with no error and no
episode-match problem, that's not "many dead NZBs" — it almost always
means Radarr/Sonarr finished downloading but isn't importing anything at
all (a stuck import queue, a permissions problem, or a path mismatch
between SABnzbd's completed-download folder and what Radarr/Sonarr
expects). In that case the age-based check will correctly flag every one
of them as stuck, but clearing them just makes Radarr/Sonarr re-download
releases it may already have sitting on disk, complete — check Radarr's/
Sonarr's own Activity log for import errors first if you see this.

"Clearing" means Radarr's/Sonarr's own Queue API: remove the item,
cancel it in the download client, and blocklist the release so it's
never grabbed again — the exact same single call as manually pressing
**Remove** with **Blocklist** checked in the Activity/Queue UI. Radarr/
Sonarr then searches for a replacement release automatically. **This
never talks to SABnzbd directly** — this is entirely a Radarr/
Sonarr-side action.

Turn it off with the **Auto-clean stuck downloads** toggle in the
Settings tab, and every cleared item is logged (Log tab) plus kept in a
short "Recently auto-cleared stuck downloads" history on the Movies/TV
tabs (last 10, newest first) so you can see what happened after the
fact. Respects `dry_run` fully — logs what it would clear without
touching anything.

**Recommended on a new install**: turn on `dry_run` for the first check
and watch the Log tab before trusting this live — it logs exactly what
it would clear and why, with no changes made, so you can confirm it
matches what you'd expect (and rule out the stuck-import scenario above)
before letting it actually remove anything.

## Calendar

A month-grid calendar showing upcoming movie releases and TV episode
air dates across your **whole library** — every monitored movie/show in
Radarr/Sonarr, not just what yArr itself suggested or surprised you
with. Read-only mirror of Radarr's/Sonarr's own Calendar data; no new
write capability.

A movie can show up to three separate entries — **In Cinemas**,
**Digital Release**, **Physical Release** — one per date type Radarr
tracks for it, since these routinely land on different days. TV entries
show `SxxExx` and the episode title. Anything already downloaded
(`hasFile` on Radarr's/Sonarr's side) is shown in green; everything else
is still pending.

Refreshed every `calendar_refresh_interval_hours` (default 6h), or on
demand with **Refresh Calendar**. The fetch window is
`calendar_window_days_past`/`calendar_window_days_future` (defaults 30
days back, 90 days forward) — **Prev/Next/Today** month navigation is
instant and entirely client-side within that cached window, no
Radarr/Sonarr round-trip per click; navigating outside the cached window
just shows an empty month until the next refresh.

## Troubleshooting

- **"Surprise Me Now" (or the webhook, or the keep-it toggle) does
  nothing** — these no longer depend on real `input_boolean`/
  `input_button` helpers existing in HA at all (an earlier version did,
  and a real install showed HA's Config REST API 404s on both — modern
  HA moved simple helpers to a config-entry flow that endpoint doesn't
  serve). Buttons fire a plain HA event directly and the keep-it
  toggles are AppDaemon-owned virtual states created on first start —
  both work with zero HA-side setup. If it's still not working, check
  the AppDaemon log for `Could not sync automation.yarr_playback_stop_relay`
  (only the webhook-relay automation still goes through the Config
  API) — that usually means HA core wasn't fully up yet when the
  add-on started; restart the add-on once HA itself is confirmed
  running.
- **A tracked surprise stays listed after you deleted it directly in
  Radarr/Sonarr** (not via yArr's own Delete button) — yArr only finds
  out through its own delete flow or through `tick_reconcile_surprises`,
  which cross-checks the current library every 30 minutes and untracks
  anything no longer actually present. It'll clear itself within that
  window; there's nothing to configure. This is also why a delete can
  now fail with something like `Expected query to return 1 rows but
  returned 0` (Sonarr) or a 404 (Radarr) and still get untracked on
  yArr's side — the id is already gone, so the delete call itself
  fails, but there's no reason to keep tracking something that isn't
  there.
- **"No surprise candidate matched your filters this time" happens a
  lot** — TMDB returns 20 results per page, and page 1 alone gets
  exhausted fast once genre/rating/exclusion/already-suggested filters
  are all applied. Raise `tmdb_pages` in `apps.yaml` (default 3) for a
  bigger pool to filter from.
- **Web UI shows "Not configured"** — one of `radarr_url`,
  `radarr_api_key`, `tmdb_api_key`, `jellyfin_url`, `jellyfin_api_key`
  is missing from the Configuration tab. `sensor.yarr_status`'s
  `missing_secrets` attribute lists exactly which ones. (`sonarr_*`
  and `sabnzbd_*` are never "missing" — they're optional features that
  silently stay off until both halves of a pair are set.)
- **apps.yaml edits don't seem to apply** — check the AppDaemon log for
  a parse error; a broken file (e.g. a `!secret` tag — not supported
  here, see below) gets backed up to `apps.yaml.broken` and replaced
  with the template automatically.
- **Never put API keys in apps.yaml** — AppDaemon's own app-config
  loader has no `secrets.yaml` support, unlike HA core. Use the
  Configuration tab for every credential field.
- **`dry_run: true`** in `apps.yaml` computes and logs picks without
  ever calling Radarr/Sonarr — useful for checking your genre/rating
  settings are producing sensible picks before trusting it for real.
