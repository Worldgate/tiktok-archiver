"""dramas: TikTok mini dramas, kept as their own section of the archive.

Mini dramas aren't normal posts (a creator's profile can show 3 videos
while they have 100+ series), so they get their own catalog and folders:

  mogul_json/tiktok/dramas/<series id>.json        one file per series
  mogul_json/tiktok/dramas/creators.json           creators you've listed
  <base>/mogul_dramas/tiktok/<creator id>/<series id>/E001-<episode id>.mp4

Where the series and episodes come from:
  - your data exports (Your Activity/Drama Watch History.txt): every
    episode you watched, read on every run
  - TikTok's drama lists (see dramaapi.py), with your cookies.txt:
    a creator's series, and a series' episodes with real episode numbers

  dramas                       list the series (exports read first)
  dramas --list                your saved drama channels (offline)
  dramas --name TEXT           one series' episodes (ID or part of the title)
         [--refresh]           fetch its full episode list from TikTok first
  dramas --creator WHO         fetch a creator's series list and show it.
                               WHO = @handle, numeric ID, or the MS4w... secUid
  dramas --get TEXT            download one series' episodes
  dramas --creator all [--get]  every saved creator's series (and download them)
  dramas --update               check every saved creator for new series
  dramas --update --get         ... and download just the new ones
  dramas --creator WHO --get   download every series of that creator
                               (--get TEXT with --creator: only matching titles)

--get only gets what plays for you: each episode is fetched by yt-dlp
through its normal video ID, like any public video. When TikTok says slow
down (429), it waits (drama_wait_minutes) and tries the same thing again;
still refused after the last wait = the run stops cleanly. Whatever TikTok won't
serve is marked "failed" with the reason, not retried unless --retry.

The old index (mogul_userdata/tiktok/dramas.json) is moved into the new
catalog on the first run and renamed dramas.json.migrated. Files in the
old <dramas folder>/<series id>/ layout are moved into place by --get.
"""

import glob
import os
import re
import sys
import time
import zipfile

from mogul_core import store

from .common import days_ago, elapsed, pause, setup, write_report, ytdlp_escape, ltr
from .dramaapi import ApiError, DramaApi, RateLimited, episode_fields, series_fields, with_waits
from .download import find_downloaded
from .listing import metadata
from .media import ProbeError, describe
from .ytdlp import RATE_LIMITED, Ytdlp, tiktok_url, video_url

HEADER_RE = re.compile(r"^>>>\s*Watch History for (.*?):?\s*$")
LINE_RE = re.compile(r"^\[(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d)(?: UTC)?\]\s*(\S+)")
PARAM_RE = re.compile(r"[?&](collection_id|id)=(\d+)")
SCHEMA = "mogul.tiktok.drama"
UNKNOWN_CREATOR = "unknown-creator"


# ─── reading the exports ────────────────────────────────────────────────

def parse_history(text):
    """[(series_id, title, episode_id, watched)] from Drama Watch History.txt."""
    out = []
    title = None
    for line in text.splitlines():
        line = line.strip()
        m = HEADER_RE.match(line)
        if m:
            title = m.group(1).strip()
            continue
        m = LINE_RE.match(line)
        if not m:
            continue
        params = dict(PARAM_RE.findall(m.group(3)))
        if params.get("collection_id") and params.get("id"):
            out.append((params["collection_id"], title, params["id"],
                        f"{m.group(1)}T{m.group(2)}Z"))
    return out


def history_from(path):
    """Every drama watch line in one export (.zip or the .txt itself)."""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            rows = []
            for name in z.namelist():
                if os.path.basename(name).lower() == "drama watch history.txt":
                    rows += parse_history(z.read(name).decode("utf-8", "replace"))
            return rows
    if os.path.basename(path).lower() == "drama watch history.txt":
        with open(path, encoding="utf-8", errors="replace") as f:
            return parse_history(f.read())
    return []


def drama_episode_ids(s):
    """Every episode ID known as a drama episode: your exports' watch history
    plus every episode list fetched into the drama catalog (likes uses this
    to set them aside)."""
    from .likes import export_files
    ids = set()
    for path in export_files(s):
        ids.update(ep for _, _, ep, _ in history_from(path))
    folder = os.path.join(s.catalog_dir, "dramas")
    if os.path.isdir(folder):
        for name in os.listdir(folder):
            if name.endswith(".json") and name[:-5].isdigit():
                try:
                    ids.update(store.load(os.path.join(folder, name)).get("episodes", {}))
                except (OSError, ValueError):
                    pass
    return ids


# ─── the drama catalog ──────────────────────────────────────────────────

class DramaCatalog:
    def __init__(self, s):
        self.s = s
        self.dir = os.path.join(s.catalog_dir, "dramas")
        self.creators_path = os.path.join(self.dir, "creators.json")
        self._series = None
        self._creators = None
        self._migrate_old()

    # --- series ---
    def all(self):
        if self._series is None:
            self._series = {}
            if os.path.isdir(self.dir):
                for name in sorted(os.listdir(self.dir)):
                    if name.endswith(".json") and name[:-5].isdigit():
                        path = os.path.join(self.dir, name)
                        try:
                            self._series[name[:-5]] = store.load(path)
                        except (OSError, ValueError) as e:
                            print(f"WARNING: can't read {path}: {e}")
        return self._series

    def get(self, sid, create=True):
        sid = str(sid)
        data = self.all().get(sid)
        if data is None and create:
            now = store.now()
            data = {"header": {"schema": SCHEMA, "schema_version": 1, "media_type": "tiktok",
                               "created": now, "updated": now},
                    "series": {"drama_id": sid},
                    "episodes": {}}
            self._series[sid] = data
        return data

    def save(self, data):
        data["header"]["updated"] = store.now()
        eps = data["episodes"]
        data["header"]["episode_count"] = len(eps)
        data["header"]["file_count"] = sum(1 for e in eps.values() if e.get("file"))
        os.makedirs(self.dir, exist_ok=True)
        store.save(os.path.join(self.dir, data["series"]["drama_id"] + ".json"), data)

    def find(self, text):
        text = text.strip().lower()
        if text in self.all():
            return [text]
        return [sid for sid, d in self.all().items()
                if text in (d["series"].get("title") or "").lower()]

    # --- creators ---
    def creators(self):
        if self._creators is None:
            self._creators = store.load(self.creators_path) if os.path.isfile(self.creators_path) else {}
        return self._creators

    def save_creators(self):
        os.makedirs(self.dir, exist_ok=True)
        store.save(self.creators_path, self.creators())

    def note_creator(self, info):
        """Remember a creator ({uid, handle, sec_uid, nickname}); returns its record."""
        uid = str(info.get("uid") or "")
        if not uid:
            return None
        c = self.creators().setdefault(uid, {})
        for k in ("handle", "sec_uid", "nickname"):
            if info.get(k):
                c[k] = info[k]
        return c

    def find_creator(self, who):
        key = who.strip().lstrip("@").lower()
        for uid, c in self.creators().items():
            if key in (uid, (c.get("handle") or "").lower(), (c.get("sec_uid") or "").lower()):
                return uid, c
        return None, None

    # --- the old single-file index ---
    def _migrate_old(self):
        old = os.path.join(self.s.userdata_dir, "dramas.json")
        if not os.path.isfile(old):
            return
        index = store.load(old)
        for sid, d in index.items():
            data = self.get(sid)
            ser = data["series"]
            for k in ("title", "first_watched", "last_watched"):
                if d.get(k) and not ser.get(k):
                    ser[k] = d[k]
            for ep, e in (d.get("episodes") or {}).items():
                new = data["episodes"].setdefault(ep, {})
                seen = new.setdefault("watched", [])
                for w in e.get("watched", []):
                    if w not in seen:
                        seen.append(w)
                seen.sort()
                if e.get("listing") and not new.get("listing"):
                    new["listing"] = e["listing"]
                if e.get("failed") and not new.get("failed"):
                    new["failed"] = e["failed"]
                if e.get("file") and not new.get("file"):
                    new["old_file"] = e["file"]  # found and moved by --get
            self.save(data)
        os.replace(old, old + ".migrated")
        print(f"Moved the old drama index into {self.dir} "
              f"(old file kept as {os.path.basename(old)}.migrated)")


def merge_history(s, dcat):
    """Add every export's drama watch history to the catalog."""
    from .likes import export_files
    touched = set()
    for path in export_files(s):
        for sid, title, ep, watched in history_from(path):
            data = dcat.get(sid)
            ser = data["series"]
            if title and not ser.get("title"):
                ser["title"] = title
            e = data["episodes"].setdefault(ep, {})
            seen = e.setdefault("watched", [])
            if watched not in seen:
                seen.append(watched)
                seen.sort()
                touched.add(sid)
            if not ser.get("first_watched") or watched < ser["first_watched"]:
                ser["first_watched"] = watched
            if not ser.get("last_watched") or watched > ser["last_watched"]:
                ser["last_watched"] = watched
    for sid in touched:
        dcat.save(dcat.get(sid))


def merge_episodes(dcat, data, items):
    """Merge an item_list reply into a series. Returns how many were new."""
    new = 0
    when = store.now()
    for item in items:
        vid, fields, creator, series = episode_fields(item)
        if not vid:
            continue
        if vid not in data["episodes"]:
            new += 1
        e = data["episodes"].setdefault(vid, {})
        e.update(fields)
        e["listed"] = when
        if creator.get("uid"):
            dcat.note_creator(creator)
            data["series"]["creator_uid"] = creator["uid"]
            if creator.get("handle"):
                data["series"]["creator_handle"] = creator["handle"]
        for k, v in series.items():
            data["series"][k] = v
    data["series"]["episodes_listed"] = when
    return new


# ─── folders and names ──────────────────────────────────────────────────

def dramas_root(s):
    """dramas_folder inside the "dramas" drive from [tiktok.drives] (like a
    category), else the default base; an absolute dramas_folder wins."""
    return s._under("dramas", "dramas_folder")


def series_folder(s, data):
    uid = data["series"].get("creator_uid") or UNKNOWN_CREATOR
    return os.path.join(dramas_root(s), uid, data["series"]["drama_id"])


def episode_name(vid, e, ext):
    num = e.get("number")
    return (f"E{num:03d}-{vid}" if num else vid) + "." + ext


def episode_sort(item):
    vid, e = item
    return (e.get("number") is None, e.get("number") or 0, int(vid))


def find_existing(s, data, vid):
    """A file for this episode anywhere it could be: the series folder, the
    unknown-creator folder, or the old <root>/<series id>/ layout."""
    sid = data["series"]["drama_id"]
    root = dramas_root(s)
    for folder in (series_folder(s, data), os.path.join(root, UNKNOWN_CREATOR, sid),
                   os.path.join(root, sid)):
        for pattern in (f"{vid}.*", f"E*-{vid}.*"):
            hits = [p for p in glob.glob(os.path.join(glob.escape(folder), pattern))
                    if os.path.isfile(p) and not p.endswith((".part", ".ytdl", ".tmp"))]
            if hits:
                return max(hits, key=os.path.getsize)
    return None


def place(s, data, vid, path, when):
    """Move/rename an episode file to its proper name and record it."""
    e = data["episodes"][vid]
    folder = series_folder(s, data)
    os.makedirs(folder, exist_ok=True)
    ext = os.path.splitext(path)[1].lstrip(".").lower() or "mp4"
    final = os.path.join(folder, episode_name(vid, e, ext))
    if os.path.abspath(path) != os.path.abspath(final):
        if os.path.exists(final):
            os.remove(path)  # the proper one is already there
        else:
            os.replace(path, final)
        old_dir = os.path.dirname(path)
        if os.path.isdir(old_dir) and not os.listdir(old_dir):
            os.rmdir(old_dir)
    try:
        info = describe(final, s.hashes)
    except ProbeError as err:
        st = os.stat(final)
        info = {"filename": os.path.basename(final), "size": st.st_size,
                "mtime": store.utc_from_timestamp(st.st_mtime), "problem": str(err)}
    info["added"] = when
    e["file"] = info
    e.pop("failed", None)
    e.pop("old_file", None)
    return info


def rename_numbered(s, data):
    """Files saved before their episode number was known get E###- names."""
    for vid, e in data["episodes"].items():
        f = e.get("file")
        if f and e.get("number") and not f["filename"].startswith("E"):
            path = os.path.join(series_folder(s, data), f["filename"])
            if os.path.isfile(path):
                place(s, data, vid, path, f.get("added") or store.now())


# ─── creators ───────────────────────────────────────────────────────────

def resolve_creator(s, dcat, who, yt, timeout, api=None):
    """(uid or None, sec_uid) for @handle / numeric ID / MS4w... secUid."""
    who = who.strip()
    if who.startswith("MS4w"):
        uid, c = dcat.find_creator(who)
        return uid, who
    uid, c = dcat.find_creator(who)
    if c and c.get("sec_uid"):
        return uid, c["sec_uid"]
    print(f"Looking up {who} ...")
    # Their profile page carries the secUid, even with no normal videos.
    # tiktok.com/@<numeric ID> works too.
    if api is not None:
        try:
            info = api.profile(who)
            dcat.note_creator(info)
            dcat.save_creators()
            return info["uid"] or None, info["sec_uid"]
        except RateLimited:
            raise
        except ApiError as e:
            print(f"  profile page didn't help ({e}); trying a video instead")
    # Else ask yt-dlp: the newest video of the account carries the secUid.
    res = yt.listing(tiktok_url(who), timeout, count=1)
    entries = (res.get("dump") or {}).get("entries") or []
    if not entries:
        sys.exit(f"Couldn't look up {who}: {res.get('error') or 'no videos to read it from'}. "
                 + ("Try their @handle. " if who.isdigit() else "")
                 + "You can also pass the secUid (MS4w...); it's in the creator's drama_list "
                 "request in your browser.")
    info, reason, _ = yt.video_info(video_url(entries[0]["id"], who.lstrip("@")), timeout)
    sec = (info or {}).get("channel_id")
    if not sec:
        sys.exit(f"Couldn't read {who}'s secUid ({reason or 'not in the video details'}). "
                 "Pass it instead (MS4w...).")
    c = dcat.note_creator({"uid": info.get("uploader_id") or info.get("channel_id"),
                           "handle": info.get("uploader"), "sec_uid": sec,
                           "nickname": info.get("channel")})
    dcat.save_creators()
    return str(info.get("uploader_id") or ""), sec


def fresh(iso_text, hours):
    """Was this fetched less than `hours` ago? (0 = never count as fresh)"""
    age = days_ago(iso_text)
    return bool(hours) and age is not None and age * 24 < hours


def list_creator(s, dcat, api, who, yt, timeout, refresh=False, label=None):
    """A creator's series, from the catalog if listed within
    drama_list_max_age hours, else fetched from TikTok. Returns [series id]."""
    uid, sec = resolve_creator(s, dcat, who, yt, timeout, api)
    c = dcat.creators().get(uid) if uid else None
    who = label or who
    if not refresh and c and c.get("series") and fresh(c.get("listed"), s.drama_list_max_age):
        print(f"Series list for {who}: {len(c['series'])} saved "
              f"{c['listed'][:16].replace('T', ' ')} (--refresh to fetch again)")
        return list(c["series"])
    print(f"Fetching the series list for {who} ...")
    try:
        rows = api.creator_series(sec, pause=lambda: pause(s.drama_page_delay_min,
                                                           s.drama_page_delay_max))
    except ApiError as e:
        if api.stop_on_limit and isinstance(e, RateLimited):
            raise
        c = dcat.creators().get(uid) if uid else None
        if c and c.get("series"):
            print(f"TikTok didn't give the series list ({e}); using the "
                  f"{len(c['series'])} from {c.get('listed', '')[:10]}")
            return list(c["series"])
        sys.exit(f"TikTok didn't give the series list: {e}")
    sids = []
    for d in rows:
        sid = str(d.get("dramaID") or "")
        if not sid:
            continue
        data = dcat.get(sid)
        data["series"].update(series_fields(d))
        if uid:
            data["series"]["creator_uid"] = uid
        c = dcat.creators().get(uid) if uid else None
        if c and c.get("handle"):
            data["series"]["creator_handle"] = c["handle"]
        data["series"]["listed"] = store.now()
        dcat.save(data)
        sids.append(sid)
    if uid:
        c = dcat.creators().setdefault(uid, {"sec_uid": sec})
        c["series"] = sids
        c["listed"] = store.now()
        dcat.save_creators()
    return sids


def refresh_episodes(s, dcat, api, data):
    """Fetch a series' full episode list. Returns (new count, error or None)."""
    try:
        items = api.episodes(data["series"]["drama_id"],
                             pause=lambda: pause(s.drama_page_delay_min, s.drama_page_delay_max))
    except ApiError as e:
        if api.stop_on_limit and isinstance(e, RateLimited):
            raise
        return 0, str(e)
    new = merge_episodes(dcat, data, items)
    rename_numbered(s, data)
    dcat.save(data)
    dcat.save_creators()
    return new, None


# ─── the action ─────────────────────────────────────────────────────────

def run(args, config):
    try:
        return run_action(args, config)
    except RateLimited as e:
        sys.exit(f"\nStopped: TikTok is still refusing ({e}). Everything so far is saved. "
                 "Give it a few hours, then run the same command again.")


def run_action(args, config):
    s, _ = setup(config)
    dcat = DramaCatalog(s)
    if args.list:
        return list_channels(dcat)
    merge_history(s, dcat)
    api = None

    def get_api():
        nonlocal api
        if api is None:
            try:
                api = DramaApi(s, use_cookies=not args.no_cookies, timeout=args.timeout,
                               waits=s.drama_wait_minutes if args.get is not None else (),
                               stop_on_limit=args.get is not None or args.update)
            except ApiError as e:
                sys.exit(str(e))
            if not api.logged_in:
                print("NOTE: no TikTok login in cookies.txt; the drama lists may come back empty.")
        return api

    yt = Ytdlp(s, use_cookies=not args.no_cookies)
    timeout = args.timeout or s.timeout

    if args.update:
        return update_creators(s, dcat, get_api, yt, timeout, args)

    if args.creator and args.creator.lower() == "all":
        # Every saved creator (creators.json), each from its saved list if recent.
        sids = []
        for uid, c in dict(dcat.creators()).items():
            if not c.get("sec_uid"):
                continue
            label = "@" + c["handle"] if c.get("handle") else uid
            sids += [x for x in list_creator(s, dcat, get_api(), c["sec_uid"], yt, timeout,
                                             refresh=args.refresh, label=label) if x not in sids]
        if not sids:
            sys.exit("No creators saved yet. Add one with: dramas --creator @handle")
    elif args.creator:
        sids = list_creator(s, dcat, get_api(), args.creator, yt, timeout, refresh=args.refresh)
    if args.creator:
        if args.get is not None:
            if args.get:
                text = args.get.lower()
                sids = [x for x in sids if text in (dcat.get(x)["series"].get("title") or "").lower()]
            return get(s, dcat, get_api(), yt, sids, args)
        print_list(s, dcat, sids, f"{args.creator}: {len(sids)} series")
        return

    if args.get is not None:
        if not args.get:
            sys.exit("--get needs a series (ID or part of the title), or use --creator.")
        hits = dcat.find(args.get)
        if not hits:
            sys.exit(f"No series matching '{args.get}'.")
        if len(hits) > 1 and not args.all_matches:
            print(f"'{args.get}' matches {len(hits)} series:")
            for sid in hits:
                print(f"  {sid}  {ltr(one_line(dcat.get(sid)['series'].get('title')))}")
            sys.exit("Use the series ID, or --all-matches to get all of them.")
        return get(s, dcat, get_api(), yt, hits, args)

    if args.name:
        hits = dcat.find(args.name)
        if not hits:
            sys.exit(f"No series matching '{args.name}'.")
        for sid in hits:
            data = dcat.get(sid)
            if args.refresh:
                new, err = refresh_episodes(s, dcat, get_api(), data)
                print(f"(episode list: {'FAILED: ' + err if err else f'{new} new'})")
            show_series(s, data)
        return

    sids = list(dcat.all())
    if not sids:
        print(f"No mini dramas yet: none in your exports ({s.exports_dir}).\n"
              "Fetch a creator's series with: dramas --creator @handle")
        return
    print_list(s, dcat, sids, f"{len(sids)} series")


def one_line(text):
    """Titles can hold line breaks ("Weak Mom: Her Mafia\nSeed"): print on one line."""
    return " ".join(str(text or "").split())


def update_creators(s, dcat, get_api, yt, timeout, args):
    """Check every saved creator for series that weren't there last time.
    With --get, download just the new ones."""
    creators = dict(dcat.creators())
    if not creators:
        sys.exit("No creators saved yet. Add one with: dramas --creator @handle")
    new_all = []
    for n, (uid, c) in enumerate(creators.items(), 1):
        who = "@" + c["handle"] if c.get("handle") else uid
        before = set(c.get("series") or [])
        print(f"\n[{n}/{len(creators)}] {who}")
        if not c.get("sec_uid"):
            print("  no secUid saved; run dramas --creator once for this one")
            continue
        try:
            sids = list_creator(s, dcat, get_api(), c["sec_uid"], yt, timeout, refresh=True, label=who)
        except RateLimited as e:
            print(f"\nStopped: TikTok is still refusing ({e}). "
                  f"Not checked: {len(creators) - n + 1} of {len(creators)} channel(s).")
            if new_all:
                # They're in the saved list now, so --update won't call them new again.
                print("The new series above are saved. Download them later with: dramas --get <series id>")
            return
        new = [x for x in sids if x not in before]
        new_all += new
        if new:
            print(f"  {len(new)} NEW series:")
            for sid in new:
                d = dcat.get(sid)["series"]
                print(f"    {sid}  {d.get('episode_count') or '?':>3} eps  {ltr(one_line(d.get('title')))}")
        else:
            print(f"  nothing new ({len(sids)} series)")
        if n < len(creators):
            pause(s.drama_page_delay_min * 3, s.drama_page_delay_max * 3)
    print(f"\n{len(new_all)} new series across {len(creators)} creator(s).")
    if new_all and args.get is not None:
        return get(s, dcat, get_api(), yt, new_all, args)
    if new_all:
        print("Download them with: dramas --update --get")


def list_channels(dcat):
    """The saved drama channels and how much of each is here. Reads only
    the saved files, never asks TikTok."""
    creators = dcat.creators()
    if not creators:
        print(f"No drama channels saved in {dcat.creators_path}.\n"
              "Add one with: dramas --creator @handle")
        return
    counts = {}
    for sid, d in dcat.all().items():
        uid = str(d["series"].get("creator_uid") or "")
        c = counts.setdefault(uid, {"series": set(), "eps": 0, "have": 0, "failed": 0})
        c["series"].add(sid)
        c["eps"] += max(d["series"].get("episode_count") or 0, len(d["episodes"]))
        c["have"] += sum(1 for e in d["episodes"].values() if e.get("file"))
        c["failed"] += sum(1 for e in d["episodes"].values()
                           if e.get("failed") and not e.get("file"))
    print(f"{'channel':<26} {'id':<20} {'series':>6} {'episodes':>8} {'have':>7} "
          f"{'failed':>7}  last checked")
    rows = sorted(creators.items(), key=lambda x: (x[1].get("handle") or "").lower())
    for uid, c in rows:
        n = counts.get(uid, {"series": set(), "eps": 0, "have": 0, "failed": 0})
        who = "@" + c["handle"] if c.get("handle") else "(no handle)"
        series = len(n["series"] | set(c.get("series") or []))
        print(f"{who:<26} {uid:<20} {series:>6} {n['eps']:>8} {n['have']:>7} "
              f"{n['failed']:>7}  {(c.get('listed') or 'never')[:10]}")
    print(f"\n{len(rows)} channel(s). Download one: dramas --creator <channel or id> --get")


def print_list(s, dcat, sids, footer):
    rows = [dcat.get(x) for x in sids]
    rows.sort(key=lambda d: (d["series"].get("last_watched") or "",
                             d["series"].get("listed") or ""), reverse=True)
    print(f"{'series id':<20} {'eps':>4} {'have':>4}  {'watched':<10}  {'creator':<20} title")
    for d in rows:
        ser, eps = d["series"], d["episodes"]
        have = sum(1 for e in eps.values() if e.get("file"))
        total = ser.get("episode_count") or len(eps)
        creator = "@" + ser["creator_handle"] if ser.get("creator_handle") else ""
        print(f"{ser['drama_id']:<20} {total:>4} {have:>4}  {(ser.get('last_watched') or '')[:10]:<10}  "
              f"{creator[:20]:<20} {ltr(one_line(ser.get('title'))[:60])}")
    print(f"\n{footer}. Details: dramas --name <id or title> [--refresh]   "
          "Download: dramas --get <id or title>")


def show_series(s, data):
    ser = data["series"]
    print(f"\n{ltr(one_line(ser.get('title')))}  (series {ser['drama_id']})")
    if ser.get("creator_handle"):
        print(f"  by @{ser['creator_handle']} ({ser.get('creator_uid')})")
    if ser.get("episode_count"):
        print(f"  {ser['episode_count']} episodes, {len(data['episodes'])} known")
    print(f"  {series_folder(s, data)}")
    for vid, e in sorted(data["episodes"].items(), key=episode_sort):
        num = f"E{e['number']:03d}" if e.get("number") else "E???"
        state = ("have: " + e["file"]["filename"]) if e.get("file") else \
                ("failed: " + e["failed"]["reason"]) if e.get("failed") else "not tried"
        seen = f"  watched {e['watched'][-1][:10]}" if e.get("watched") else ""
        print(f"  {num}  {vid}{seen}  {state}")


def limited_before(e):
    """Marked failed by an older version only because of a 429: try again."""
    reason = ((e.get("failed") or {}).get("reason") or "").lower()
    return "error 429" in reason or "too many requests" in reason


def get(s, dcat, api, yt, sids, args):
    """Download the series, waiting whenever TikTok says slow down. Still
    refused after the last wait: write the report and stop."""
    report = {"downloaded": [], "failed": [], "list_errors": []}
    at = [0]
    try:
        get_series(s, dcat, api, yt, sids, args, report, at)
    except RateLimited as e:
        report["stopped"] = str(e)
        left = sids[max(at[0] - 1, 0):]
        print(f"\nStopped: TikTok is still refusing ({e}). Nothing was marked failed for it.")
        print(f"{len(left)} series left. Give it a few hours, then:")
        if args.update:
            # --update only counts them as new once, so name them.
            for sid in left:
                print(f"  dramas --get {sid}")
        else:
            print("  run the same command again; it picks up where it stopped")
    print(f"\nGot {len(report['downloaded'])}, failed {len(report['failed'])} "
          "(not playable or not reachable; --retry tries them again)")
    if report["list_errors"]:
        print(f"Episode lists that failed: {len(report['list_errors'])} (see the report)")
    write_report(s, "dramas", report)


def get_series(s, dcat, api, yt, sids, args, report, at):
    """The download loop. at[0] = number of the series it's on."""
    timeout = args.timeout or s.timeout
    dl_timeout = args.timeout or s.download_timeout or timeout

    def limited(call):
        """call() -> (result, reason); waits and repeats while it's a 429."""
        def once():
            result, reason = call()
            if reason == RATE_LIMITED:
                raise RateLimited("HTTP 429")
            return result, reason
        return with_waits(once, api.waits)

    start = time.monotonic()
    for si, sid in enumerate(sids, 1):
        at[0] = si
        data = dcat.get(sid)
        ser = data["series"]
        head = f"[series {si}/{len(sids)}] " if len(sids) > 1 else ""
        print(f"\n{head}{ltr(one_line(ser.get('title')))}  (series {sid})")
        eps = data["episodes"]
        if ser.get("episode_count") == 0 and not eps and not args.refresh:
            print("  empty series (0 episodes on TikTok), skipped")
            continue
        complete = (ser.get("episode_count") and len(eps) >= ser["episode_count"]
                    and all(e.get("file") for e in eps.values()))
        skip_list = args.no_list or (not args.refresh and (
            complete or fresh(ser.get("episodes_listed"), s.drama_list_max_age)))
        if complete and not args.refresh and not args.retry:
            print(f"  all {len(eps)} episodes already here")
            continue
        if skip_list and not args.no_list:
            print(f"  episode list: {len(eps)} saved "
                  f"{(ser.get('episodes_listed') or '')[:16].replace('T', ' ')}")
        if not skip_list:
            new, err = refresh_episodes(s, dcat, api, data)
            if err:
                print(f"  episode list: FAILED ({err}); using the {len(data['episodes'])} known")
                report["list_errors"].append({"series": sid, "reason": err})
            else:
                print(f"  episode list: {len(data['episodes'])} episodes ({new} new)")
        todo = [(vid, e) for vid, e in sorted(data["episodes"].items(), key=episode_sort)
                if not e.get("file") and (args.retry or not e.get("failed") or limited_before(e))]
        if not todo and not skip_list and si < len(sids):
            # Nothing to download = no pause below, so don't rush the next list.
            pause(s.drama_page_delay_min, s.drama_page_delay_max)
        print(f"  {len(todo)} to try → {series_folder(s, data)}")
        for n, (vid, e) in enumerate(todo, 1):
            when = store.now()
            num = f"E{e['number']:03d}" if e.get("number") else vid
            print(f"{elapsed(start)} [{n}/{len(todo)}] {num}", end="", flush=True)
            existing = find_existing(s, data, vid)
            if existing:
                info = place(s, data, vid, existing, when)
                print(f" — ALREADY HERE ({info['filename']})")
                dcat.save(data)
                continue
            url = video_url(vid, ser.get("creator_handle") or "x")
            if not e.get("listed") or not ser.get("creator_uid"):
                # Not from the drama list: one lookup for details and the creator.
                info, reason = limited(lambda: yt.video_info(url, timeout)[:2])
                if info is None:
                    fail(data, vid, reason, when, report)
                    dcat.save(data)
                    continue
                e["listing"] = metadata(info)
                if info.get("uploader_id") and not ser.get("creator_uid"):
                    ser["creator_uid"] = str(info["uploader_id"])
                    if info.get("uploader"):
                        ser["creator_handle"] = info["uploader"]
                    dcat.note_creator({"uid": ser["creator_uid"], "handle": info.get("uploader"),
                                       "sec_uid": info.get("channel_id"),
                                       "nickname": info.get("channel")})
                    dcat.save_creators()
            folder = series_folder(s, data)
            os.makedirs(folder, exist_ok=True)
            out = os.path.join(ytdlp_escape(folder), f"{vid}.%(ext)s")
            ok, reason = limited(lambda: yt.download(url, out, dl_timeout)[:2])
            path = find_downloaded(folder, vid) if ok else None
            if path:
                info = place(s, data, vid, path, when)
                print(f" — OK ({info['size'] / 1048576:.1f} MB)")
                report["downloaded"].append({"series": sid, "episode": vid,
                                             "number": e.get("number"), "file": info["filename"]})
            else:
                fail(data, vid, reason or "yt-dlp finished but no file appeared", when, report)
            dcat.save(data)
            if n < len(todo):
                pause(s.likes_delay_min, s.likes_delay_max)
        folder = series_folder(s, data)
        if os.path.isdir(folder) and not os.listdir(folder):
            os.rmdir(folder)


def fail(data, vid, reason, when, report):
    data["episodes"][vid]["failed"] = {"reason": reason, "date": when}
    print(f" — FAILED: {reason}")
    report["failed"].append({"series": data["series"]["drama_id"], "episode": vid,
                             "reason": reason})


def add_arguments(p):
    p.add_argument("--list", action="store_true",
                   help="your saved drama channels, with series and episode counts (offline)")
    p.add_argument("--name", help="show one series (series ID or part of the title)")
    p.add_argument("--refresh", action="store_true",
                   help="fetch lists from TikTok even if saved ones are recent "
                        "(drama_list_max_age); with --name: fetch its episode list")
    p.add_argument("--update", action="store_true",
                   help="check every saved creator for new series (with --get: download them)")
    p.add_argument("--creator", metavar="WHO",
                   help="a creator's series: @handle, numeric ID, secUid (MS4w...), or all = every saved creator")
    p.add_argument("--get", metavar="SERIES", nargs="?", const="",
                   help="download a series' episodes (with --creator: all of that "
                        "creator's series, or only titles matching SERIES)")
    p.add_argument("--all-matches", action="store_true",
                   help="with --get: every series whose title matches")
    p.add_argument("--retry", action="store_true", help="with --get: try failed episodes again")
    p.add_argument("--no-list", action="store_true",
                   help="with --get: don't fetch episode lists, use only what's known")
    p.add_argument("--timeout", type=int, help="seconds per request")
    p.add_argument("--no-cookies", action="store_true", help="don't use cookies.txt")
