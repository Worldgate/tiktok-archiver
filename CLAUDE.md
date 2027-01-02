# TikTok Archiver

Mirrors TikTok accounts: lists what each account has posted, downloads it,
checks the files and repairs missing audio. Built as a **MOGUL module in
waiting**: same CLI, same core, same rules, so merging into
[MOGUL](https://github.com/Worldgate/mogul) is mostly copying a folder.

## Working with Mavrick

- He doesn't write code. Deliver **complete, drop-in files**, never patches
  or "change line 40" instructions.
- Explain in plain terms what a file does and how to run it.
- He thinks out loud and decides as he goes. When something is undecided,
  pick a sensible default, say what you picked, and keep it easy to change
  (usually a setting in `mogul.toml`).
- Don't build ahead of the current goal. Note future ideas below instead.

## Current goal

The core loop (accounts → update → download → validate, plus scan for
videos already on disk) on the new JSON catalog, plus `import-old` to pull
in the old scripts' accounts.db and years of old flatdumps (decided
2026-11-07, replacing the earlier "start fresh" plan). Next step:
Mavrick runs it against his real old data and real TikTok.

Planned, not built: a SQLite index rebuilt from the JSON (JSON stays the
truth; the DB is a disposable failsafe/speed-up, same rule as MOGUL).

## Keeping it mergeable (the main rule)

- **CLI shape:** `mogul.py tiktok <action> [options]`. `mogul.py` here is
  MOGUL's own `mogul.py` with only `tiktok` in `MEDIA_TYPES` (plus help
  examples). Mavrick wants the final commands to be `./mogul.py tiktok ...`
  from day one (decided 2026-11-07).
- **`mogul_core/` is a copy of MOGUL's core. Don't change it here.** If the
  TikTok module needs something general, put it in the module (or change
  it in MOGUL first and copy it back).
- **All TikTok code lives in `modules/tiktok/`** and uses the same module
  interface as `modules/radio`: `ACTIONS`, `add_arguments(action, parser)`,
  `run(action, args, config)`.
- **Settings live in `[tiktok]` in `mogul.toml`.** Same file name and
  layering as MOGUL (`mogul.local.toml` overrides, gitignored).
- **Folders use MOGUL's names** with a `tiktok` subfolder:
  `mogul_json/tiktok/`, and under each drive base `mogul_library/tiktok/`,
  `mogul_incoming/tiktok/`, `mogul_blocked/tiktok/`, `mogul_quarantine/tiktok/`,
  plus `mogul_review/tiktok/` (likes review pile, default base only).
- **`mogul_userdata/` holds anything private or user-specific** (decided
  2026-11-07; meant to become a MOGUL-wide convention): `[core] userdata`,
  one subfolder per module. TikTok: `mogul_userdata/tiktok/` holds
  `cookies.txt`, `blocked.json`, `reports/`, `state/`, `exports/`, `review/`, `likes-done.jsonl`. The `state`, `exports`,
  `reports`, `cookies` settings default to "" = that folder.
  (`mogul.local.toml` has to stay next to `mogul.toml`: the core looks for
  it there.)
- **Catalog:** `mogul_json/tiktok/<uploader_id>.json`, flat. Not shared
  (Mavrick: nobody wants to mirror all of it), so gitignored. Settings: `mogul.toml` public with safe defaults,
  `mogul.local.toml` private (gitignored), `.example` is the template.

Merging later = copy `modules/tiktok/` into MOGUL (don't copy this
`mogul.py` over MOGUL's), add `"tiktok": "modules.tiktok"` to
`MEDIA_TYPES` in MOGUL's `mogul.py`, paste the
`[tiktok]` section into MOGUL's `mogul.toml`, and copy over `mogul_json/tiktok/`.
Things to check at merge time: MOGUL's `.gitignore` pushes `mogul_json/`,
so add `mogul_json/tiktok/` and `mogul_userdata/` to its `.gitignore`, and `media.py`'s ffprobe helper could move
into MOGUL's core for future video modules.

## Environment

- Python 3.11+ (built-in `tomllib`).
- `ffmpeg`/`ffprobe`, and yt-dlp installed with `yt-dlp[default,curl-cffi]`
  (impersonation is required; plain yt-dlp gets blocked by TikTok).
- Old scripts (pre-rewrite) used `tiktok_cache/` (videos),
  `tiktok_metadata/` (SQLite DBs, flatdumps, cookies), `tiktok_validate/`.
  The default folder and file naming matches the old video layout, so
  old ID folders dropped into `mogul_incoming/tiktok/` work with `move`.

## Code layout

```
mogul.py               CLI entry point (MOGUL's mogul.py, tiktok only)
mogul.toml             settings ([core] shared, [tiktok] module)
mogul_core/            copy of MOGUL's core: config, store, progress, hashing, ...
modules/tiktok/
  __init__.py          ACTIONS + dispatch
  settings.py          [tiktok] settings with defaults, folder paths
  catalog.py           per-account JSON files, lookup by ID/handle, block list
  naming.py            folder/filename templates, video ID from filename
  media.py             ffprobe details + whole-file hashes
  ytdlp.py             every yt-dlp call, error sorting
  common.py            reports, pauses, shared options
  accounts.py          add, list, info, tag, untag, check, remove, block,
                       unblock, flagged, unflag, timeout
  listing.py           merging yt-dlp listings: dates, kept metadata fields
  update.py            video lists into the catalog
  legacy.py            import-old: old accounts.db, flatdumps, skips
  move.py              move account folders to where the settings say
  sort.py              sort: library folders → <sorted_folder>/<category>/<id>/
                       (out of the library, for vetting; move --from brings back)
  showsettings.py      settings: which files were read, where each category goes
  download.py          download + skipped
  scan.py              catalog files already on disk
  validate.py          validate + silent
  likes.py             likes (export → review pile), review, keep
  dramas.py            dramas: own catalog, creators, episode lists, --get
  dramaapi.py          TikTok's drama list API (curl_cffi + cookies)
tools/
  list_to_ids.py       standalone helper (not a mogul.py action): old
                       "accounts.py list" output → <category>.txt ID files
                       for `add --file`, blocked.txt, accounts.csv
```

## Data storage

- **JSON is the source of truth**, one file per account:
  `mogul_json/tiktok/<uploader_id>.json`. Saved after every
  account (update) or every video (download, scan, validate), written
  safely (temp file + rename) by `mogul_core/store.py`.
- **No paths in the JSON.** A file's location = the account's base
  (`[tiktok.drives]` entry for its primary category, else `base`) +
  `library_folder` (or `blocked_folder` if the account is blocked, or
  `quarantine_folder` if `file.location` is quarantine) + `folder_template`
  + `file.filename`. So changing drives/templates needs no catalog edits,
  just `move`.
- **Drive bases** (decided 2026-11-07, Mavrick's model): each
  `[tiktok.drives]` entry (and `base`, default "" = repo folder) is a base
  folder holding the MOGUL folders: `mogul_library/tiktok`,
  `mogul_incoming/tiktok`, `mogul_blocked/tiktok`,
  `mogul_quarantine/tiktok` (settings `library_folder`, `incoming_folder`,
  `blocked_folder`, `quarantine_folder`; relative = inside each base,
  absolute = one shared folder). Several categories can share a base. His
  setup: `aigen` and `horror` → `/mnt/STORAGE2/tiktok-archiver`. Replaced
  the earlier `library` / `quarantine` / sibling `tiktok-blocked`
  settings (`settings` warns if old keys are still set). Quarantine is
  per drive now.
- IDs (account and video) are **strings**: 19 digits is too big for
  JavaScript numbers.
- Videos are never removed from the catalog. Missing from a listing →
  `listing.not_listed_since`; seen again → cleared.
- Raw yt-dlp listings (`--dump-single-json` output, gzipped) are working
  state in `mogul_userdata/tiktok/state/dumps/<uid>.json.gz` (latest only). The old flatdump snapshot archive was dropped:
  the catalog keeps every video ever seen anyway.

### Account file layout

```json
{
  "header": {"schema": "mogul.tiktok.account", "schema_version": 1,
             "media_type": "tiktok", "created": "...", "updated": "...",
             "video_count": 6, "file_count": 4, "mogul_version": "0.1.0"},
  "account": {"uploader_id": "7000000000000000001", "handle": "alpha_new",
              "handles": [{"handle": "alpha", "first_seen": "..."}, ...],
              "display_name": "...", "channel_url": "...",
              "category": "comedy", "tags": ["comedy", "yeti"],
              "status": "active", "notes": null, "added": "...",
              "blocked": {"date": "...", "reason": "..."}},
  "state": {"last_checked": "...", "last_updated": "...", "last_downloaded": "...",
            "last_duration": 12.3, "listed_count": 5, "stale_count": 0,
            "error_count": 0, "error_last": "...", "flagged": true,
            "timeout_override": 600},
  "videos": {
    "7400000000000000002": {
      "listing": {"title": "...", "description": "...", "timestamp": 1730172800,
                  "duration": 31, "view_count": 1, "like_count": 1, "comment_count": 1,
                  "repost_count": 1, "save_count": 1, "track": "...", "artists": [],
                  "hashtags": ["yeti"], "url": "...",
                  "first_seen": "...", "last_seen": "...", "not_listed_since": "..."},
      "status": {"downloaded": "...",
                 "check": {"result": "ok|repaired|audio_only|silent|unreadable|no_audio",
                           "date": "...", "error": "..."},
                 "repaired": {"date": "...", "original": {"size": 1, "xxh64": "..."}, "note": "..."},
                 "skip": {"reason": "video removed", "permanent": true, "date": "..."}},
      "file": {"filename": "2024.10.29-7400000000000000002.mp4", "size": 34488,
               "mtime": "...Z", "hashes": {"xxh64": "...", "blake3": "...", "sha256": "..."},
               "container": "...", "duration": 2.0, "has_video": true, "has_audio": true,
               "video_codec": "h264", "width": 1080, "height": 1920, "audio_codec": "aac",
               "kind": "video|audio_only", "location": "library|quarantine", "added": "..."}
    }
  }
}
```

- `status`: `active`, `empty` (no videos posted yet), `removed`.
- Account statuses, tags and handle history replace the old `accounts`,
  `account_categories` tables; `status.skip` replaces `skipped_videos`;
  `status.check`/`repaired` replace the validate DBs and `audio_fixed.jsonl`.

## How the actions work

- **add**: peeks the newest video to get the numeric ID, handle, display
  name. Empty accounts can only be added by numeric ID. Asks before adding
  accounts over `warn_over` videos (`--yes`/`--force` skip the question).
  Checks the block list. First `--category` tag = primary category.
- **check**: one-video peek by ID (falls back to handle). Records handle
  changes, counts errors toward flagging.
- **update**: if the account already has listings, peeks the newest
  `dormant_peek` videos; all known → "nothing new", skip the full listing,
  `stale_count` +1. Otherwise full listing. Accounts with
  `large_channel`+ videos are listed twice (by channel URL/ID and by
  handle) and merged, because TikTok returns different slices of big
  accounts per URL. Timeout per account (`effective_timeout`): manual
  override, else `timeout_learned` (set to 2x on a timeout, capped at
  `timeout_max`, cleared on success), else 3x last duration, else for a
  first listing `listed_count * timeout_per_video`, else default. Accounts
  that time out get one retry at the end of the run (`--no-retry` to
  skip); `--errors` reruns only accounts whose last attempt failed. (Old
  scripts only learned from successes, so big accounts timed out forever;
  fixed 2026-11-08 after @teddywang86, ~2,500 videos, timed out at 120s.) Writes `mogul_userdata/tiktok/state/update-queue.txt`; `--resume`
  continues an interrupted run. `--last DAYS` skips accounts with any
  successful contact (full listing or dormant check) newer than that;
  `--new` only never-updated accounts.
- **download**: listed videos with no file and no skip, newest first.
  yt-dlp writes `<id>.<ext>` into the account folder, then it's renamed to
  `filename_template`. Video-level errors → `status.skip` (with
  `permanent` for deleted/private/photo posts); account-level errors
  (rate limit, login, timeout) count toward flagging and stop the account
  once flagged. Audio-only downloads (photo slideshows) become `.m4a`.
  Files with no audio are left unchecked for validate. Per-video limit is
  `download_timeout` (default 300s; `timeout` 120s stays for listings and
  lookups), added 2026-12-11 after 12 MB videos timed out at 120s. A good
  download clears the account's error count, so flagging really is
  `error_threshold` errors in a row (it used to count all errors in the run). Before fetching,
  checks the account folder: a file already there for that video ID
  (moved in, not scanned yet) is cataloged instead ("ALREADY HERE"), and
  a fresh download never gets a "-2" name: if the proper name exists, the
  existing file is kept and the new copy dropped. (Fixed 2026-11-07 after
  Mavrick's first real download made "-2" duplicates of moved-in files.)
- **download --flat** (asked 2026-12-11, during a 1,006-account run): one
  queue of every pending video across the accounts (same order), one
  `[n/total ~time left]` counter (ETA = average seconds per video so far,
  pauses included), no per-account headers; an account that gets flagged
  mid-run has the rest of its videos skipped. Ends with a per-account
  summary (no errors / some errors / flagged + videos left) and
  `accounts` in the report. Per-video work is `fetch_one()`, shared with
  the normal per-account mode.
- **skipped**: groups skips by reason; `--retry` clears non-permanent ones
  (`--all-reasons` for all, `--reason` to filter). `--fake-404` (also
  `likes --retry-dead fake-404`): only videos marked "404 — video deleted"
  whose ID contains 404. Until 2027-01-02 the error sorting looked for "404"
  anywhere in yt-dlp's text, video ID included, so any error on those read
  as deleted; now `ytdlp.has_code()` needs the number on its own.
- **scan**: read-only. Matches files to accounts by numeric folder name
  (also old `<uid>_<handle>` incoming folders) or by video ID already in a
  listing. ADDED / ALREADY / RELINKED / CHANGED / DUPLICATE / MISPLACED /
  UNKNOWN / NO ID, then MISSING (`--forget-missing` clears so download
  refetches).
- **validate**: skips files already checked and unchanged (size + mtime).
  No audio → fetch the `download` format (`download/b[vcodec=h264]/b`),
  `ffmpeg -c copy` its audio into the HQ video, verify, replace in place,
  record the original's hash. Repair failed or unreadable → quarantine
  (moved, never deleted). `--list` shows quarantined files.
- **Listing merges** (listing.py, used by update and import-old): dates
  are compared as real times (old data is UTC `Z`, new is local offset).
  first_seen = earliest listing, last_seen = latest; metadata only from a
  listing at least as new as last_seen, so old dumps never overwrite newer
  info. not_listed_since = first listing after last_seen without it;
  cleared by a newer listing. Kept fields: title, description (dropped if
  same as title), timestamp, duration, view/like/comment/repost/save
  counts, track/artist(s)/album, tags/categories, url, plus hashtags
  parsed from title+description. Thumbnails/CDN links skipped (expire).
- **likes / review / keep** (built 2026-12-11, Mavrick's likes workflow:
  he hearts AI videos at night as bookmarks). `likes` with no `--file`
  reads every zip/txt/json in `mogul_userdata/tiktok/exports/` (setting
  `exports`), oldest first, all of them every run (he clears his likes after
  each weekly export, so old zips hold videos new ones don't; the done list
  makes rereads free). `likes --file` (repeatable)
  reads the TXT export (`Date: ... UTC` / `Link: .../share/video/<id>/`
  blocks), the JSON export (lists of {Date, Link} under a "Like List" /
  "Favorite Videos" heading; sounds/hashtags ignored), or the whole zip
  (picks the like/favorite video files out of it). Source = liked or
  favorited from the file/heading name (`--source` forces one). A video on
  both lists is one entry with both dates. The export has no account, so
  each video gets `yt-dlp --dump-single-json --skip-download` first, unless
  the video ID is already in some account's catalog: those are logged
  ARCHIVED/BLOCKED offline before the run (`"offline": true`, no lookup, no
  pause; added 2026-12-11 after his 3,828-video run spent ~5s per known
  video); then
  in catalog → ARCHIVED (skipped, update gets it), blocked (catalog or
  block list) → BLOCKED, else download into the **review pile**
  `<default base>/mogul_review/tiktok/<folder_template>/` (setting
  `review_folder`; absolute path = anywhere; no category yet, so not
  [tiktok.drives]). Filenames = filename_template, so they drop straight
  into the library. Every handled video is appended to
  `mogul_userdata/tiktok/likes-done.jsonl` (not state/: deleting it would
  re-download rejects): downloaded/archived/blocked/dead. Account/connection
  errors aren't written (retried next run); `error_threshold` in a row
  stops the run. `--retry-dead [TEXT]` retries dead ones (only reasons containing TEXT).
  Error sorting (ytdlp.classify_video_error) knows yt-dlp's TikTok messages
  (private post, `Video not available, status code N`, status 10204);
  anything else keeps yt-dlp's last ERROR line as `unknown error: ...`
  (first real run, 2026-12-11, showed only `unknown error (exit 1)` and
  private posts were mis-sorted as account-level auth errors). `--oldest` = earliest like date first
  (default is export order, newest first; his first export went back to 2021). The export file is never
  edited (decided 2026-12-11, replacing the earlier "mark lines # / !"
  plan, since exports come as a zip). Per account in the pile:
  `mogul_userdata/tiktok/review/<uid>.json` (handle, display name, each
  video's listing fields, `fetched`, `likes: {liked, favorited}`, file
  details). Leftover `<id>.mp4` from a cut-off run gets renamed next run.
  Delay `likes_delay_min/max` (two requests per video).
  **review**: accounts in the pile, most recently liked first, flags IN
  CATALOG / BLOCKED; `--clean` forgets accounts whose folder he deleted
  (rejecting = deleting the folder). **keep ID --category x**: creates the
  account (no peek needed, details come from the review file;
  `account.source = "likes review"`), merges each video's listing
  (`complete=False`), copies `likes` onto the catalog video (new optional
  field `videos.<id>.likes`), moves files into the library (right drive
  for the category) and catalogs them like download's ALREADY HERE, then
  deletes the review file. Then update + download for the full scrape.
  `move` also looks in the review pile, so plain `add` + `move` works too
  (without the like dates).
  **keep --sorted** (2026-12-11, Mavrick's batch idea): any non-numeric
  folder in the pile is a category folder (`mogul_review/tiktok/aigen/`);
  he drags account folders into them, `keep --sorted` keeps each with
  that category (`--category x` = only that folder), removes emptied
  category folders. Account folders without a review file are left alone.
  `pile_folder()` finds an account at top level or one category down, so
  review shows `→ aigen` and new likes for a sorted account go into its
  sorted folder.
  **keep --archived** (2026-12-19; Mavrick had ~8,000 pile folders, some
  for accounts already archived): every account folder in the pile (top
  level or in a category folder) whose account is in the catalog (blocked
  ones too: they go to the blocked folder) gets `bring_in()`: review notes
  merged, files moved to the account's home folder. A video already there
  (matched by **video ID**, any filename, or same name) is never touched
  in the library: the review copy goes to `account_duplicates_folder()` =
  `<account's drive base>/mogul_duplicates/tiktok/<folder_template>/`
  (move.py), named with `-2`, `-3`... (`numbered()`) if taken, because a
  newer copy is sometimes better and he compares by hand. Identical vs
  different is reported (xxh64), both go to duplicates. Accounts not in
  the catalog are left alone. `--dry-run` counts. Report
  `tiktok-keep-archived_*.json`. `keep ID` / `keep --sorted` use the same
  `bring_in()` now (duplicates used to stay in the pile). Note: `move`'s
  own DUPLICATE handling still puts originals on the drive they came
  from (incoming cleanup), unchanged.
- **dramas** (built 2026-12-11, own section + API 2026-12-12). Mavrick
  wants the free AI mini dramas as reference. Dramas aren't normal posts
  (@aidramalabs.anime shows 3 videos but has 100+ series), so they have
  their own catalog and folders: `mogul_json/tiktok/dramas/<series id>.json`
  (schema `mogul.tiktok.drama`: `series` {drama_id, title, creator_uid,
  creator_handle, episode_count, themes, first/last_watched, listed...},
  `episodes` {video id: {number, duration, watched[], listed, file{...},
  failed{}}}), `mogul_json/tiktok/dramas/creators.json` (uid → handle,
  sec_uid, series[]), files in `<dramas drive or default base>/mogul_dramas/tiktok/<creator
  uid>/<series id>/E001-<episode id>.mp4` (setting `dramas_folder`; no
  number known → `<id>.mp4`, renamed once the number shows up). The old
  `mogul_userdata/tiktok/dramas.json` index migrates on first run
  (renamed `.migrated`); old `<root>/<series id>/` files are found and moved
  by --get. Sources: watch history from every export (`Your
  Activity/Drama Watch History.txt`, `aweme://paidcontent/innerfeed?...
  collection_id=<series>&...&id=<episode>`), read every run; and
  **dramaapi.py**: TikTok's web API, which Mavrick found in Chrome's
  network tab. `/api/drama/user/drama_list/?aid=1233&secUid=..&count=20&cursor=N`
  (a creator's series) and `/api/drama/episode/item_list/?aid=1988&dramaID=..&count=24&cursor=N`
  (episodes: `dramaInfo.DramaVideoData.EpisodeNumber`, normal video `id`,
  author id/uniqueId/secUid). The site signs them (X-Gnarly, X-Dynosaur,
  msToken, X-Bogus=1) but TikTok answered unsigned in his logged-in
  browser, so dramaapi sends cookies.txt via curl_cffi
  (`drama_impersonate`, default "chrome"; `drama_page_delay_min/max`).
  Confirmed 2026-12-12: unsigned drama_list from the script returned all
  232 @aidramalabs.anime series (12,668 episodes). item_list from the
  script confirmed too (his first --get, 60 episodes ~10 MB each). A
  second drama_list run minutes later got `TikTok status 100004`, then
  worked again: a short rate limit. `[tiktok.drives] dramas = ...` puts
  the dramas folder on a drive. Replies also
  carry play/download addresses, even for coin episodes: never used.
  Episodes download through yt-dlp by video ID like any public video, so
  only what plays for him comes down; failures are marked `failed`, not
  retried without `--retry`. Lock flags (`IsPreview`, `PreviewType`,
  series `isLimitedFree`) don't match what he sees (episodes 21+ showed
  PreviewType 1 yet played), so nothing is decided from them. Episode IDs
  aren't in episode order (E3's ID < E2's): sort by number. Actions:
  `dramas` (list), `--list` (2026-12-30: saved channels with series/episode/
  have/failed counts, offline; he downloads one channel at a time because
  all of them in one run ends in 429), `--name X [--refresh]`, `--creator WHO` (@handle,
  numeric ID or MS4w secUid; handle or ID → secUid via creators.json, the profile page, or yt-dlp's
  `channel_id` of the newest video) lists their series, `--get X`
  refreshes the episode list then downloads (`--no-list` skips the API),
  `--creator WHO --get [TEXT]` all/matching series. Rate limits (2026-12-30:
  he hit 429, then a status he remembers as 10009, because a refused
  episode list went straight on to the next series): with `--get`, HTTP 429
  or a `drama_limit_codes` status waits `drama_wait_minutes` (10, 30, 60,
  120) and repeats the same page/episode; after the last wait the run stops
  with a report, nothing marked failed. Without `--get` it never waits.
  Episodes marked failed by an old 429 are retried automatically. `--update` (2026-12-12) re-lists every
  creator in creators.json and reports series not in their saved list;
  `--update --get` downloads just those. `--creator all [--get]` = every creator in
  creators.json (saved lists reused while fresh). Saved lists are reused for
  `drama_list_max_age` hours (default 24; creators.json `listed`, series
  `episodes_listed`); series with every episode downloaded aren't listed
  again; `--refresh` always fetches (added 2026-12-12 so resumed 22-hour
  runs don't re-ask TikTok for 232 series lists and trip the 100004 limit). likes sets drama
  episode IDs aside (result `drama` in likes-done.jsonl): watch history
  plus every episode ID in the drama catalog (the Like List itself is plain
  share/video links, no drama marker). The
  `shortdrama/episode/<series>/<n>` page itself has `"vidList":[]`; yt-dlp
  says Unsupported URL.
- **import-old** `--from <old tiktok_metadata>` `[--dumps PATH ...]`:
  read-only on the old data. accounts.db → accounts (create, or fill in
  missing fields; current handle never replaced, old one added to
  history; tags merged; earliest `added` wins), block list, timeout
  overrides. Dumps: `flatdump_archive/<uid>/YYYY-MM-DD_HH-MM-SS.json.gz`
  (date from name, UTC), `flatdumps/<uid>.json` (date = mtime), and any
  `--dumps` folders (uid from content, date from a stamp in the name or
  mtime), merged oldest first. `validate/<uid>.db`: skipped_videos →
  status.skip, valid_silent → check silent, audio_fixed → status.repaired;
  plus `audio_fixed.jsonl`. Error flags are not carried over. Old status
  `blocked` → removed + blocked mark (see block).
  `--category` (tags from the old DB, comma = all) / `--name` import
  in chunks; the block list only comes over on an unfiltered run. Safe to
  rerun (tested: second run changes nothing). Dumps for accounts not in
  the DB are reported, not created. Then run scan for the files.
- **move**: for each account, looks for its folder under every drive's
  library, blocked and incoming folders (+ `--from` paths, e.g. a drive
  removed from the settings) with the current folder_template (plus `--old-template`), and
  moves every file into the folder the settings point at now. Same
  filesystem → rename; otherwise copy to `.part`, check size + xxh64,
  rename, delete original. Never overwrites: DUPLICATE (same bytes)
  originals go to `mogul_duplicates/tiktok/` on the drive they came from
  (setting `duplicates_folder`, added 2026-12-13 so incoming ends up empty;
  `--keep-duplicates` leaves them); CONFLICT (differs) stays put. Removes emptied
  folders. scan reports files in the wrong place as MISPLACED (not
  MISSING). `tag --primary` prints a move hint when the folder changes.
  Since 2026-12-22 it also indexes every ID folder on disk, directly in a
  root or one category folder down (`naming.id_folders`), so turning
  `folder_template = "{category}/{uid19}"` on/off or `tag --primary` needs
  no `--old-template`. Review pile and quarantine use
  `naming.flat_template` (never a category folder: `keep --sorted` reads
  pile subfolders as categories). Default template is still `{uid19}`;
  Mavrick turns category folders on in mogul.local.toml when he brings
  vetted accounts back.
  Tested across two filesystems (/dev/shm vs disk). Finds folders named
  with the plain ID or the zero-padded one, whichever the template uses.
- **block** (decided 2026-11-07, Mavrick's whittling workflow): block
  list + `account.blocked = {date, reason}` + status removed + moves the
  account folder to `<base>/mogul_blocked/tiktok/` (same drive, rename).
  Blocked accounts' home folder IS the
  blocked folder (naming.account_folder), so scan/move/file_path just
  work. Files he deletes there → scan marks DISCARDED (file record
  dropped, `status.skip` reason `discarded — you deleted it`, permanent;
  `skipped --retry` only brings those back with `--reason discarded`).
  validate skips blocked accounts unless `--name`. **unblock**: off the
  list, status active, moves files back. import-old marks old
  `blocked` accounts blocked, so `move` puts them straight into the
  blocked folder during migration. `--keep-files` blocks without moving.
- **settings**: prints the mogul.toml / mogul.local.toml paths (or NOT
  FOUND), every folder, the drives table, where each category goes, and
  `--name` one account's folder. Warns when drive-looking keys sit under
  `[tiktok]` instead of `[tiktok.drives]`. Added after Mavrick's first
  real `add` put the folder in the default library instead of his drive.
- **silent**: marks videos `check.result = silent` and moves them back
  from quarantine. Replaces `mark_valid.py` and `validate.sh`.

## Mavrick's import plan (2026-11-07)

One category at a time: `import-old --category X` → `move --category X`
(pulls that category's ID folders from every drive's incoming folder to
its drive) → `scan --category X` → later update/download/validate. He likes
seeing which videos people delete (drama vs. dropped ads), which is why
all old dumps go in. Idea, not built: a view listing deleted videos
(`not_listed_since`) per account or across all.

Migration layout (2026-11-07): each drive gets
`<base>/mogul_incoming/tiktok/<account id>/` with that account's files
(8 TB wasn't enough, so accounts are split across drives). Step 3 is just
`move --category X`: it checks every drive's incoming folder. One-time
migration, not routine.
He "whittles": when an account turns into product ads he blocks it and
keeps only the relevant videos (so removed accounts keep partial files).

Mavrick's old list (2026-11-07): 860 accounts, ~790 of them aigen, plus
small categories (animation, archive, comedy, commentary, construction,
cooking, cosplay, general, horror, maga, seasonal, trucking, voiceactor,
vrchat). Some old-style short account IDs (`29204145`, `8321177`,
`1303797`, `5550571`, 18-digit ones): folders zero-pad to 19, tested.

## Testing without TikTok

There's no network to TikTok in Claude's sandbox. Test with a fake
`yt-dlp` script on PATH that prints canned listings and copies sample
files made with ffmpeg (video+audio, video only, audio only). All actions
were run end to end this way on 2026-11-07; nothing has run against real
TikTok yet.

## Not built yet (from the old scripts)

- **SQLite index** rebuilt from the JSON (failsafe / faster queries).
- **Repost detection** (idea, 2026-11-08): scan only does ffprobe + exact
  whole-file hashes (xxh64 + `[core] hashes`), no fingerprinting. Mavrick's
  thought: audio fingerprints (MOGUL core has an audio fingerprint helper
  for radio) would catch reposts, since reposters edit the picture but
  rarely the audio. Watch out for trending sounds shared by unrelated
  videos (false matches: combine with duration / original-sound only) and
  pitch-shifted or sped-up reposts.
- **Drama origin tracing** (idea, 2026-12-25): find which channel posted a
  drama first, for a possible video series ("send me your drama channels
  and I'll find who made them... maybe"). Cheap first pass: same episode
  count + total length (within ~5s) across channels, from the saved series
  JSONs. Then audio-fingerprint one or two episodes per series, not all of
  them. Upload time is in the ID (`int(id) >> 32` = unix time), so
  "earliest" doesn't depend on when we first saw it. Earliest known is not
  proof of the maker; dubs change the audio. Test case: @dramaway_ca1
  (7694875205324588053), 508 series / 32,341 episodes in 74 days, 9 series
  posted twice.
- **Weekly full listing** (offered 2026-11-07, not decided): dormant
  "nothing new" checks skip the full listing, so deletions on quiet
  accounts are never noticed. A `full_every` days setting would force a
  full listing periodically.
- **Prettier terminal output** (asked 2026-11-08, low priority): organized,
  aligned columns and a splash of color for list/update/download etc.
  Keep plain output when not a terminal (piped to a file).
- **lostmedia**: identify unknown video files via TikTok's oEmbed API
  (batched, cached), then hand matched files to import.
- **import**: move `<uid>_<handle>/` folders from an incoming folder into
  the library, adding the accounts. (scan already reads those folder names.)
- (The old `sort_by_category.py` is covered: change folder_template or
  [tiktok.drives], then `move`.)
- **export**: accounts to CSV (JSON is already the backup).
