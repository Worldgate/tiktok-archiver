"""likes, review, keep: your TikTok likes and favorites → a review pile.

The idea (Mavrick's night-scrolling workflow): heart AI videos as
bookmarks, request your TikTok data, then

  likes                     (exports dropped in mogul_userdata/tiktok/exports/,
                            or --file <export>) download every liked/favorited video from an
                            account you DON'T already archive or block,
                            into the review pile:
                              <base>/mogul_review/tiktok/<account id>/
  review                    see what's in the pile
  (watch the videos; delete folders you don't want)
  keep --sorted             or: drag account folders into category
                            folders in the pile (aigen/, horror/...)
                            and keep them all at once
  keep --archived           accounts in the pile you already archive:
                            move their files in; videos already in the
                            library go to that drive's duplicates folder
  keep <id> --category X    add the account, move its review files into
                            the library (right drive for X), keep the
                            "liked on" dates; then update + download for
                            the full scrape

The export doesn't say which account posted a video, only a link with the
video ID, so each video is looked up first; videos from archived or
blocked accounts are never downloaded.

Every video the likes action deals with is written to
mogul_userdata/tiktok/likes-done.jsonl (one line each, appended, so a
crash or power cut loses at most the line being written). The export file
itself is never changed. Next month's export can be run as-is: anything
already handled is skipped, including videos from folders you deleted.

What each account in the pile came with is kept in
mogul_userdata/tiktok/review/<account id>.json (handle, video details,
when you liked/favorited each one, the filename). keep moves that into
the catalog.
"""

import json
import os
import re
import sys
import time
import zipfile
from types import SimpleNamespace

from mogul_core import hashing, store

from . import naming
from .catalog import split_tags
from .common import elapsed, ltr, pause, setup, write_report, ytdlp_escape
from .download import adopt_file, find_downloaded, files_on_disk
from .listing import merge, metadata
from .media import ProbeError, describe
from .move import account_duplicates_folder, move_file, numbered, remove_empty
from .ytdlp import Ytdlp, maybe_fake_404, video_url

REVIEW_SCHEMA = "mogul.tiktok.review"

# Results written to likes-done.jsonl. All of them mean "don't fetch again"
# (dead ones come back with --retry-dead).
DOWNLOADED = "downloaded"      # in the review pile
ARCHIVED = "archived"          # account already in the catalog: update gets it
BLOCKED = "blocked"            # account blocked
DEAD = "dead"                  # deleted, private, photo post, ...
DRAMA = "drama"                # a mini drama episode: see the dramas action

LINK_RE = re.compile(r"/video/(\d{6,20})")


# ─── reading the export ─────────────────────────────────────────────────

def like_date(text):
    """'2026-11-16 16:43:13 UTC' -> '2026-11-16T16:43:13Z' (kept as given
    if it's some other shape)."""
    text = (text or "").strip()
    m = re.fullmatch(r"(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)(?: ?UTC|Z)?", text)
    return f"{m.group(1)}T{m.group(2)}Z" if m else (text or None)


def source_from_name(name):
    """Which list a file is, from its name: 'liked', 'favorited' or None
    (favorite sounds/hashtags/effects aren't videos)."""
    n = name.lower().replace("_", " ")
    if "favorite" in n or "favourite" in n:
        return "favorited" if "video" in n else None
    if "like" in n:
        return "liked"
    return None


def parse_text(text):
    """The TXT export: 'Date: ...' then 'Link: ...' blocks.
    Returns [(video_id, date)] in file order."""
    out = []
    date = None
    for line in text.splitlines():
        line = line.strip()
        if line.lower().startswith("date:"):
            date = like_date(line[5:])
        elif line.lower().startswith("link:"):
            m = LINK_RE.search(line)
            if m:
                out.append((m.group(1), date))
            date = None
    return out


def parse_json(data):
    """The JSON export (one big user_data file, or a piece of it). Looks for
    lists of {Date, Link} under a 'Like List' or 'Favorite Videos' heading.
    Returns {"liked": [...], "favorited": [...]}."""
    found = {"liked": [], "favorited": []}

    def walk(node, source):
        if isinstance(node, dict):
            keys = {k.lower(): k for k in node}
            if "link" in keys and source:
                m = LINK_RE.search(str(node[keys["link"]]))
                if m:
                    date = node.get(keys.get("date", ""), None)
                    found[source].append((m.group(1), like_date(str(date or ""))))
                return
            for k, v in node.items():
                kl = k.lower()
                here = source
                if source is None:
                    if "like list" in kl or kl in ("likelist", "itemfavoritelist"):
                        here = "liked"
                    elif "favorite video" in kl or kl == "favoritevideolist":
                        here = "favorited"
                walk(v, here)
        elif isinstance(node, list):
            for item in node:
                walk(item, source)

    walk(data, None)
    return found


def read_export(path, source=None):
    """Every (video_id, source, date) in an export: a .txt, a .json, or the
    whole .zip TikTok sends. `source` forces 'liked'/'favorited' for a
    single file whose name doesn't say."""
    path = os.path.expanduser(path)
    if not os.path.isfile(path):
        sys.exit(f"File not found: {path}")
    items = []

    def add_text(name, text, forced):
        src = forced or source_from_name(name) or "liked"
        items.extend((vid, src, date) for vid, date in parse_text(text))

    def add_json(name, text, forced):
        try:
            data = json.loads(text)
        except ValueError:
            print(f"  WARNING: {name} isn't valid JSON, skipped")
            return
        found = parse_json(data)
        if forced:  # a file that's all one list
            found = {forced: found["liked"] + found["favorited"]}
        for src, pairs in found.items():
            items.extend((vid, src, date) for vid, date in pairs)

    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            for name in z.namelist():
                base = os.path.basename(name)
                low = base.lower()
                if low.endswith(".txt"):
                    src = source_from_name(base)
                    if src and (source is None or src == source):
                        print(f"  reading {name}")
                        add_text(base, z.read(name).decode("utf-8", "replace"), src)
                elif low.endswith(".json"):
                    print(f"  reading {name}")
                    add_json(base, z.read(name).decode("utf-8", "replace"), None)
        if source:
            items = [i for i in items if i[1] == source]
    elif path.lower().endswith(".json"):
        with open(path, encoding="utf-8") as f:
            add_json(os.path.basename(path), f.read(), source)
    else:
        with open(path, encoding="utf-8", errors="replace") as f:
            add_text(os.path.basename(path), f.read(), source)
    return items


def export_files(s):
    """Every export in the exports folder (zip, txt, json), oldest first.
    All of them are read each time: you clear your likes between exports,
    so older ones hold videos newer ones don't. The done list skips
    anything already handled, so rereading costs nothing."""
    folder = s.exports_dir
    if not os.path.isdir(folder):
        return []
    out = [os.path.join(folder, n) for n in os.listdir(folder)
           if n.lower().endswith((".zip", ".txt", ".json")) and not n.startswith(".")]
    return sorted(out, key=os.path.getmtime)


# ─── the done list ──────────────────────────────────────────────────────

def load_done(path):
    """{video_id: last entry}. A half-written last line (crash) is ignored."""
    done = {}
    if not os.path.isfile(path):
        return done
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict) and d.get("video_id"):
                done[str(d["video_id"])] = d
    return done


class DoneLog:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.f = open(path, "a", encoding="utf-8")

    def add(self, entry):
        self.f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.f.flush()
        os.fsync(self.f.fileno())

    def close(self):
        self.f.close()


# ─── the review pile ────────────────────────────────────────────────────

def review_folder(s, uid, handle=None):
    """<review folder>/<account id> (folder_template minus any category folder, so move
    and keep find it the same way as any other folder)."""
    stub = SimpleNamespace(uid=str(uid), handle=handle or str(uid),
                           category="unsorted", blocked=False)
    return naming.account_folder(s, stub, base=s.review_dir,
                                 template=naming.flat_template(s))


def category_folders(s):
    """Folders in the pile you made to sort into: any name that isn't an
    account ID (e.g. mogul_review/tiktok/aigen/). {category: path}"""
    out = {}
    try:
        names = os.listdir(s.review_dir)
    except OSError:
        return out
    for name in sorted(names):
        path = os.path.join(s.review_dir, name)
        if os.path.isdir(path) and not name.isdigit() and not name.startswith("."):
            out[name.lower()] = path
    return out


def pile_folder(s, uid, handle=None):
    """(folder, category) for an account in the pile: top level (category
    None) or dragged into a category folder. Not found anywhere = the top
    level one, which is where new downloads go."""
    top = review_folder(s, uid, handle)
    if os.path.isdir(top):
        return top, None
    rel = os.path.relpath(top, s.review_dir)
    for cat, path in category_folders(s).items():
        candidate = os.path.join(path, rel)
        if os.path.isdir(candidate):
            return candidate, cat
        alt = os.path.join(path, str(uid))  # plain ID, if renamed by hand
        if alt != candidate and os.path.isdir(alt):
            return alt, cat
    return top, None


def review_data_path(s, uid):
    return os.path.join(s.review_data_dir, f"{uid}.json")


def load_review(s, uid):
    path = review_data_path(s, uid)
    if os.path.isfile(path):
        return store.load(path)
    return None


def all_reviews(s):
    out = []
    if os.path.isdir(s.review_data_dir):
        for name in sorted(os.listdir(s.review_data_dir)):
            if name.endswith(".json") and name[:-5].isdigit():
                try:
                    out.append(store.load(os.path.join(s.review_data_dir, name)))
                except (OSError, ValueError) as e:
                    print(f"WARNING: can't read {name}: {e}")
    return out


def find_review(s, name):
    """A review entry by account ID or handle (current or seen before)."""
    key = name.strip().lstrip("@").lower()
    if key.isdigit():
        data = load_review(s, key.lstrip("0") or "0") or load_review(s, key)
        if data:
            return data
    for data in all_reviews(s):
        a = data["account"]
        if key in {a["uploader_id"], (a.get("handle") or "").lower()} | \
                {h.lower() for h in a.get("handles", [])}:
            return data
    return None


def new_review(info, when):
    uid = str(info.get("uploader_id"))
    handle = info.get("uploader") or uid
    return {
        "header": {"schema": REVIEW_SCHEMA, "schema_version": 1,
                   "media_type": "tiktok", "created": when, "updated": when},
        "account": {"uploader_id": uid, "handle": handle, "handles": [handle],
                    "display_name": info.get("channel") or info.get("uploader"),
                    "channel_url": info.get("channel_url")},
        "videos": {},
    }


def save_review(s, data):
    data["header"]["updated"] = store.now()
    data["videos"] = dict(sorted(data["videos"].items(),
                                 key=lambda kv: int(kv[0]), reverse=True))
    store.save(review_data_path(s, data["account"]["uploader_id"]), data)


# ─── likes ──────────────────────────────────────────────────────────────

def likes(args, config):
    s, cat = setup(config)
    paths = args.file or export_files(s)
    if not paths:
        sys.exit(f"No exports found. Put your TikTok data zip in {s.exports_dir}\n"
                 "(or point at one with --file).")
    print("Reading the export(s)...")
    items = []
    for path in paths:
        if not args.file:
            print(f"  {os.path.basename(path)}")
        items += read_export(path, args.source)
    if not items:
        sys.exit("No liked or favorited videos found in that file. If it's a different "
                 "layout than expected, send it over so the reader can learn it.")

    # One entry per video, with every list it's on and the date for each.
    videos = {}
    for vid, src, date in items:
        v = videos.setdefault(vid, {})
        if src not in v or (date and (not v[src] or date < v[src])):
            v[src] = date
    counts = {src: sum(1 for v in videos.values() if src in v) for src in ("liked", "favorited")}

    done = load_done(s.likes_done_path)
    from .dramas import drama_episode_ids
    drama_ids = drama_episode_ids(s) if not args.file else set()
    todo, already, dramas = [], 0, []
    for vid, lists in videos.items():
        d = done.get(vid)
        if d and not (args.retry_dead is not None and d.get("result") == DEAD
                      and (maybe_fake_404(vid, d.get("reason")) if args.retry_dead == "fake-404"
                           else args.retry_dead.lower() in (d.get("reason") or "").lower())):
            already += 1
            continue
        if vid in drama_ids:
            dramas.append((vid, lists))
            continue
        todo.append((vid, lists))
    if dramas and not args.dry_run:
        log = DoneLog(s.likes_done_path)
        for vid, lists in dramas:
            log.add({"video_id": vid, "result": DRAMA, "date": store.now(), **lists})
        log.close()
    if dramas:
        print(f"Mini drama episodes set aside: {len(dramas):,}  (see: mogul.py tiktok dramas)")
    # Videos the catalog already knows (from an account's listings) need no
    # lookup at all: the account is right there. Handled here, offline, so
    # they don't cost a yt-dlp call and a pause each.
    known = {}
    for acc in cat.all():
        for kv in acc.videos:
            known.setdefault(kv, acc)
    offline = [(vid, lists, known[vid]) for vid, lists in todo if vid in known]
    if offline:
        todo = [(vid, lists) for vid, lists in todo if vid not in known]
    if offline and not args.dry_run:
        log = DoneLog(s.likes_done_path)
        when = store.now()
        for vid, lists, acc in offline:
            result = BLOCKED if (acc.blocked or cat.is_blocked(acc.uid)) else ARCHIVED
            log.add({"video_id": vid, "result": result, "uploader_id": acc.uid,
                     "date": when, "offline": True, **lists})
        log.close()
    if args.oldest:
        # Earliest like/favorite date first (no date = last).
        todo.sort(key=lambda item: min([d for d in item[1].values() if d] or ["9999"]))
    if args.limit:
        todo = todo[:args.limit]
    print(f"Found {len(videos):,} video(s): {counts['liked']:,} liked, "
          f"{counts['favorited']:,} favorited (both counted once)")
    print(f"Already dealt with in an earlier run: {already:,}")
    if offline:
        nb = sum(1 for _, _, a in offline if a.blocked or cat.is_blocked(a.uid))
        print(f"Already in the catalog (no lookup needed): {len(offline):,}"
              + (f"  ({nb:,} from blocked accounts)" if nb else ""))
    print(f"To look up now: {len(todo):,}" + ("  (capped by --limit)" if args.limit else ""))
    print(f"Review pile: {s.review_dir}\n")
    if not todo or args.dry_run:
        if args.dry_run:
            print("DRY RUN — nothing looked up or downloaded")
        return

    yt = Ytdlp(s, use_cookies=not args.no_cookies)
    timeout = args.timeout or s.timeout
    log = DoneLog(s.likes_done_path)
    report = {"downloaded": [], "archived": [], "blocked": [], "dead": [], "errors": []}
    start = time.monotonic()
    errors_in_row = 0
    reviews = {}  # uid -> review data, loaded once per run

    try:
        for n, (vid, lists) in enumerate(todo, 1):
            when = store.now()
            print(f"{elapsed(start)} [{n}/{len(todo)}] {vid}", end="", flush=True)
            url = video_url(vid)
            info, reason, level = yt.video_info(url, timeout)
            if info is None:
                if level == "video":
                    print(f" — DEAD: {reason}")
                    log.add({"video_id": vid, "result": DEAD, "reason": reason,
                             "date": when, **lists})
                    report["dead"].append({"video_id": vid, "reason": reason})
                    errors_in_row = 0
                else:
                    print(f" — ERROR: {reason} (will try again next run)")
                    report["errors"].append({"video_id": vid, "reason": reason})
                    errors_in_row += 1
                    if errors_in_row >= s.error_threshold:
                        print(f"\nStopping: {errors_in_row} errors in a row ({reason}). "
                              "Wait a while and run it again; it picks up where it stopped.")
                        break
                pause(s.likes_delay_min, s.likes_delay_max)
                continue
            errors_in_row = 0
            uid = str(info.get("uploader_id") or "")
            handle = info.get("uploader") or uid
            if not uid:
                print(" — DEAD: TikTok didn't say which account posted it")
                log.add({"video_id": vid, "result": DEAD, "reason": "no account ID",
                         "date": when, **lists})
                report["dead"].append({"video_id": vid, "reason": "no account ID"})
                continue

            acc = cat.by_uid(uid)
            blocked = (acc and acc.blocked) or cat.is_blocked(uid) or cat.is_blocked(handle)
            if blocked:
                print(f" — @{handle}: BLOCKED, skipped")
                log.add({"video_id": vid, "result": BLOCKED, "uploader_id": uid,
                         "date": when, **lists})
                report["blocked"].append({"video_id": vid, "uploader_id": uid, "handle": handle})
                pause(s.likes_delay_min, s.likes_delay_max)
                continue
            if acc:
                print(f" — @{handle}: already archived ({acc.category}), skipped")
                log.add({"video_id": vid, "result": ARCHIVED, "uploader_id": uid,
                         "date": when, **lists})
                report["archived"].append({"video_id": vid, "uploader_id": uid, "handle": handle})
                pause(s.likes_delay_min, s.likes_delay_max)
                continue

            # New account: into the review pile.
            data = reviews.get(uid) or load_review(s, uid) or new_review(info, when)
            reviews[uid] = data
            a = data["account"]
            if handle and handle != a.get("handle"):
                a["handle"] = handle
                if handle not in a.setdefault("handles", []):
                    a["handles"].append(handle)
            folder, _ = pile_folder(s, uid, handle)  # sorted already? add to it there
            os.makedirs(folder, exist_ok=True)
            entry = data["videos"].setdefault(vid, {})
            entry["listing"] = metadata(info)
            entry["fetched"] = when
            likes_rec = entry.setdefault("likes", {})
            likes_rec.update({k: v for k, v in lists.items() if v or k not in likes_rec})

            existing = files_on_disk(folder, s.ext_set).get(vid)
            if existing:
                # Already there (an earlier run, or one cut off before it
                # could rename): give it its proper name and record it.
                entry["file"] = place_file(s, vid, entry, existing)
                print(f" — @{handle}: already in the pile ({entry['file']['filename']})")
            else:
                template = os.path.join(ytdlp_escape(folder), f"{vid}.%(ext)s")
                ok, reason, level, stderr = yt.download(url, template,
                                                        args.timeout or s.download_timeout or timeout)
                path = find_downloaded(folder, vid) if ok else None
                if ok and not path:
                    ok, reason, level = False, "yt-dlp finished but no file appeared", "video"
                if not ok:
                    if not data["videos"] or not files_on_disk(folder, s.ext_set):
                        remove_empty(folder, s.review_dir)
                    if level == "video":
                        print(f" — @{handle}: DEAD: {reason}")
                        data["videos"].pop(vid, None)
                        log.add({"video_id": vid, "result": DEAD, "reason": reason,
                                 "uploader_id": uid, "date": when, **lists})
                        report["dead"].append({"video_id": vid, "reason": reason})
                    else:
                        print(f" — @{handle}: ERROR: {reason} (will try again next run)")
                        data["videos"].pop(vid, None)
                        report["errors"].append({"video_id": vid, "reason": reason})
                        errors_in_row += 1
                    if data["videos"]:
                        save_review(s, data)
                    if errors_in_row >= s.error_threshold:
                        print(f"\nStopping: {errors_in_row} errors in a row. "
                              "Run it again later; it picks up where it stopped.")
                        break
                    pause(s.likes_delay_min, s.likes_delay_max)
                    continue
                entry["file"] = place_file(s, vid, entry, path)
                kind = entry["file"].get("kind")
                print(f" — @{handle}: OK ({entry['file']['size'] / 1048576:.1f} MB"
                      + (", audio only" if kind == "audio_only" else "") + ")")
            save_review(s, data)
            log.add({"video_id": vid, "result": DOWNLOADED, "uploader_id": uid,
                     "date": when, **lists})
            report["downloaded"].append({"video_id": vid, "uploader_id": uid, "handle": handle,
                                         "filename": entry["file"]["filename"]})
            if n < len(todo):
                pause(s.likes_delay_min, s.likes_delay_max)
    finally:
        log.close()

    new_accounts = {d["uploader_id"] for d in report["downloaded"]}
    print(f"\n{'═' * 50}")
    print(f"Time             : {elapsed(start)}")
    print(f"Into review pile : {len(report['downloaded']):,} video(s) from "
          f"{len(new_accounts):,} account(s)")
    print(f"Already archived : {len(report['archived']):,}  (update/download gets those)")
    print(f"Blocked          : {len(report['blocked']):,}")
    print(f"Dead             : {len(report['dead']):,}  (deleted, private, photo...; "
          "--retry-dead tries them again)")
    if report["errors"]:
        print(f"Errors           : {len(report['errors']):,}  (not marked done; run again later)")
    print("\nNext: mogul.py tiktok review")
    write_report(s, "likes", report)


def place_file(s, vid, entry, path):
    """Rename a fresh download to filename_template (.m4a for audio-only),
    return its file record. Never leaves a "-2" copy."""
    try:
        details = describe(path, s.hashes)
    except ProbeError as e:
        details = {"error": str(e)}
    ext = os.path.splitext(path)[1].lstrip(".").lower() or "mp4"
    if details.get("kind") == "audio_only" and ext == "mp4" and s.rename_audio_only:
        ext = "m4a"
    final = os.path.join(os.path.dirname(path), naming.video_filename(s, vid, entry, ext))
    if os.path.exists(final) and os.path.abspath(final) != os.path.abspath(path):
        os.remove(path)
    else:
        os.replace(path, final)
    details["filename"] = os.path.basename(final)
    details["size"] = os.path.getsize(final)
    return details


# ─── review ─────────────────────────────────────────────────────────────

def review(args, config):
    s, cat = setup(config)
    data_list = all_reviews(s)
    if args.name:
        data = find_review(s, args.name)
        if not data:
            sys.exit(f"{args.name} isn't in the review pile.")
        data_list = [data]
    if not data_list:
        print(f"The review pile is empty ({s.review_dir}).")
        return

    rows, gone = [], []
    for data in data_list:
        a = data["account"]
        folder, sorted_into = pile_folder(s, a["uploader_id"], a.get("handle"))
        on_disk = files_on_disk(folder, s.ext_set)
        if not on_disk:
            gone.append(data)
            continue
        dates = [d for v in data["videos"].values() for d in (v.get("likes") or {}).values() if d]
        flags = []
        if sorted_into:
            flags.append(f"→ {sorted_into}")
        if cat.by_uid(a["uploader_id"]):
            flags.append("IN CATALOG")
        if cat.is_blocked(a["uploader_id"]) or cat.is_blocked(a.get("handle") or ""):
            flags.append("BLOCKED")
        rows.append((max(dates) if dates else "", a, folder, len(on_disk), flags, data))

    rows.sort(key=lambda r: r[0], reverse=True)  # most recently liked first
    if rows:
        print(f"Review pile: {s.review_dir}\n")
        print(f"  {'account id':<20} {'handle':<28} {'files':>5}  last liked")
        for last, a, folder, nfiles, flags, data in rows:
            print(f"  {a['uploader_id']:<20} @{(a.get('handle') or '')[:27]:<27} {nfiles:>5}  "
                  f"{last[:10]}" + (f"  {' '.join(flags)}" if flags else ""))
            if args.name or args.verbose:
                print(f"      {folder}")
                for vid, v in data["videos"].items():
                    title = ((v.get("listing") or {}).get("title") or "")[:60]
                    lists = ", ".join(sorted(v.get("likes") or {}))
                    print(f"      {vid}  [{lists}]  {title}")
        print(f"\n{len(rows):,} account(s), {sum(r[3] for r in rows):,} video(s) to look at.")
        print("Keep one:  mogul.py tiktok keep <account id> --category <category>")
        print("Keep many: drag account folders into category folders here "
              "(e.g. aigen/), then: mogul.py tiktok keep --sorted")
        print("Don't want it: delete its folder (it won't be downloaded again).")
    if gone:
        print(f"\n{len(gone):,} account(s) with no files left in the pile (you deleted the folder)"
              + (": cleaning up their notes." if args.clean else
                 ". Clear their notes with: review --clean"))
        if args.clean:
            for data in gone:
                os.remove(review_data_path(s, data["account"]["uploader_id"]))
                folder, _ = pile_folder(s, data["account"]["uploader_id"])
                if os.path.isdir(folder):
                    remove_empty(folder, s.review_dir)


# ─── keep ───────────────────────────────────────────────────────────────

def keep(args, config):
    s, cat = setup(config)
    if args.archived:
        return keep_archived(s, cat, args)
    if args.sorted:
        return keep_sorted(s, cat, args)
    if not args.names:
        sys.exit("Give account ID(s) from the review pile, or use --sorted or --archived.")
    tags = split_tags(args.category)
    if not tags:
        sys.exit("--category is required (e.g. --category aigen). "
                 "Extra comma-separated tags are added too.")
    for name in args.names:
        keep_one(s, cat, name, tags, args)


def pile_account_folders(s):
    """Every account folder in the pile: [(uid, folder, category folder or None)].
    Top level and one category folder down."""
    out = []
    roots = [(s.review_dir, None)] + [(p, c) for c, p in category_folders(s).items()]
    for root, category in roots:
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        for name in names:
            path = os.path.join(root, name)
            if name.isdigit() and os.path.isdir(path):
                out.append((name.lstrip("0") or "0", path, category))
    return out


def same_file(a, b):
    return (os.path.getsize(a) == os.path.getsize(b)
            and hashing.whole_file_xxh64(a) == hashing.whole_file_xxh64(b))


def bring_in(s, acc, data, src_folder, when, report=None):
    """Move an account's review files into its home folder (library, or
    blocked folder if blocked; right drive for its category).

    A video that's already there (same video ID, any name) isn't touched in
    the library: the review copy goes to the duplicates folder on the
    account's drive (<base>/mogul_duplicates/tiktok/<account id>/), with
    -2, -3... added if that name's taken, so you can compare by hand.

    The review notes (listing details, liked/favorited dates) go into the
    catalog. Returns (moved, same, different, errors)."""
    target = naming.account_folder(s, acc)
    dup_dir = account_duplicates_folder(s, acc)
    on_disk = files_on_disk(src_folder, s.ext_set)
    in_target = files_on_disk(target, s.ext_set)
    notes = (data or {}).get("videos", {})
    for vid, v in notes.items():
        # What the video looked like when fetched, plus when you liked it.
        entry = dict(v.get("listing") or {}, id=vid)
        merge(acc, [entry], v.get("fetched") or when, complete=False)
        if v.get("likes"):
            acc.video(vid)["likes"] = v["likes"]
    moved = same = different = errors = 0
    for vid, src in on_disk.items():
        name = os.path.basename(src)
        existing = in_target.get(vid)
        if not existing and os.path.exists(os.path.join(target, name)):
            existing = os.path.join(target, name)
        try:
            if existing:
                identical = same_file(src, existing)
                dst = numbered(os.path.join(dup_dir, name))
                os.makedirs(dup_dir, exist_ok=True)
                move_file(src, dst)
                if identical:
                    same += 1
                else:
                    different += 1
                if report is not None:
                    report["duplicates"].append({"account": acc.uid, "video": vid,
                                                 "from": src, "to": dst, "in_library": existing,
                                                 "identical": identical})
                continue
            os.makedirs(target, exist_ok=True)
            dst = os.path.join(target, name)
            move_file(src, dst)
        except OSError as e:
            errors += 1
            print(f"    ERROR {name}: {e}")
            if report is not None:
                report["errors"].append({"account": acc.uid, "from": src, "error": str(e)})
            continue
        moved += 1
        if report is not None:
            report["moved"].append({"account": acc.uid, "video": vid, "from": src, "to": dst})
        f = acc.video(vid).get("file")
        recorded = f and f.get("location") != "quarantine" and \
            os.path.exists(os.path.join(target, f.get("filename", "")))
        if not recorded:
            adopt_file(s, acc, vid, dst, when)
    acc.save()
    remove_empty(src_folder, s.review_dir)
    if not files_on_disk(src_folder, s.ext_set):
        path = review_data_path(s, acc.uid)
        if os.path.isfile(path):
            os.remove(path)
    return moved, same, different, errors


def dup_text(same, different, dup_dir):
    if not (same or different):
        return ""
    parts = []
    if same:
        parts.append(f"{same} identical")
    if different:
        parts.append(f"{different} different")
    return f"; {same + different} already in the library → duplicates ({', '.join(parts)})"


def keep_archived(s, cat, args):
    """Every account in the pile that's already in the catalog (archived or
    blocked): move its files in, duplicates to the duplicates folder."""
    folders = pile_account_folders(s)
    if not folders:
        print(f"No account folders in the review pile ({s.review_dir}).")
        return
    todo, unknown, blocked_only = [], 0, 0
    for uid, folder, category in folders:
        acc = cat.by_uid(uid)
        if acc:
            todo.append((acc, folder))
        elif cat.is_blocked(uid):
            blocked_only += 1
        else:
            unknown += 1
    print(f"Review pile: {s.review_dir}")
    print(f"  {len(folders):,} account folder(s): {len(todo):,} already in the catalog, "
          f"{unknown:,} not (left alone)"
          + (f", {blocked_only:,} on the block list but not in the catalog (left alone)"
             if blocked_only else ""))
    if not todo:
        return
    if args.dry_run:
        n_new = n_dup = 0
        for acc, folder in todo:
            on_disk = files_on_disk(folder, s.ext_set)
            in_target = files_on_disk(naming.account_folder(s, acc), s.ext_set)
            dup = sum(1 for v in on_disk if v in in_target)
            n_new += len(on_disk) - dup
            n_dup += dup
            print(f"  @{ltr(acc.handle)} ({acc.uid}, {acc.category}"
                  + (", blocked" if acc.blocked else "")
                  + f"): {len(on_disk) - dup} to move in, {dup} already there → duplicates")
        print(f"\nDRY RUN — nothing moved. Would move {n_new:,} file(s) in "
              f"and {n_dup:,} to duplicates.")
        return

    print()
    when = store.now()
    report = {"moved": [], "duplicates": [], "errors": []}
    total = [0, 0, 0, 0]
    width = len(str(len(todo)))
    for n, (acc, folder) in enumerate(todo, 1):
        data = load_review(s, acc.uid)
        counts = bring_in(s, acc, data, folder, when, report)
        total = [a + b for a, b in zip(total, counts)]
        moved, same, different, errors = counts
        print(f"[{n:>{width}}/{len(todo)}] @{ltr(acc.handle)}: {moved} moved in"
              + dup_text(same, different, None)
              + (f"; {errors} error(s), left in the pile" if errors else ""))
    moved, same, different, errors = total
    print(f"\n{'─' * 50}")
    print(f"Moved in    : {moved:,}")
    print(f"Duplicates  : {same + different:,} ({same:,} identical, {different:,} different)")
    if same + different:
        dirs = sorted({os.path.dirname(os.path.dirname(d["to"])) for d in report["duplicates"]})
        print("              compare and delete by hand in:")
        for d in dirs:
            print(f"                {d}")
    if errors:
        print(f"Errors      : {errors:,} (files left in the pile)")
    print(f"Not in the catalog, left in the pile: {unknown + blocked_only:,} account folder(s)")
    write_report(s, "keep-archived", report)


def keep_sorted(s, cat, args):
    """Every account folder you dragged into a category folder in the pile
    gets kept with that category (folder name = category). With --category,
    only that one category folder."""
    folders = category_folders(s)
    want = split_tags(args.category)
    if want:
        folders = {c: p for c, p in folders.items() if c in want}
    if not folders:
        print(f"No category folders in {s.review_dir}.\n"
              "Make one named after the category (e.g. aigen), drag account folders "
              "into it, then run this again.")
        return
    total = 0
    for category, path in folders.items():
        ids = sorted(n for n in os.listdir(path)
                     if n.isdigit() and os.path.isdir(os.path.join(path, n)))
        if not ids:
            continue
        print(f"\n── {category}: {len(ids)} account(s) ──")
        for folder_name in ids:
            uid = folder_name.lstrip("0") or "0"
            if not load_review(s, uid) and not cat.by_uid(uid):
                print(f"{folder_name}: no notes for it in the pile (not from likes?), "
                      "left alone. Add it with add + move instead.")
                continue
            keep_one(s, cat, uid, [category], args)
            total += 1
        if not args.dry_run:
            try:
                if not os.listdir(path):
                    os.rmdir(path)  # emptied category folder
            except OSError:
                pass
    print(f"\nKept {total} account(s)." if not args.dry_run else "\nDRY RUN — nothing changed")


def keep_one(s, cat, name, tags, args):
    data = find_review(s, name)
    acc = None
    if not data:
        key = name.strip().lstrip("@")
        acc = cat.find(key) if not key.isdigit() else cat.by_uid(key.lstrip("0") or "0")
        if not acc or not files_on_disk(pile_folder(s, acc.uid, acc.handle)[0], s.ext_set):
            print(f"{name}: not in the review pile (see mogul.py tiktok review)")
            return
        a = {"uploader_id": acc.uid, "handle": acc.handle}
    else:
        a = data["account"]
    uid = a["uploader_id"]
    when = store.now()
    acc = acc or cat.by_uid(uid)
    if not acc and (cat.is_blocked(uid) or cat.is_blocked(a.get("handle") or "")) \
            and not args.force:
        print(f"@{a.get('handle')} ({uid}) is on the block list. Unblock it first, "
              "or use --force.")
        return
    if acc:
        print(f"@{acc.handle} ({uid}) is already in the catalog ({acc.category}"
              + (", blocked" if acc.blocked else "") + "); moving its review files in.")
    else:
        if args.dry_run:
            print(f"Would add @{a.get('handle')} ({uid}) as {tags[0]}")
        else:
            acc = cat.create(uid, a.get("handle") or uid, when,
                             display_name=a.get("display_name"),
                             channel_url=a.get("channel_url"),
                             category=tags[0], tags=tags, notes=args.notes)
            for h in a.get("handles", []):
                acc.set_handle(h, when)
            acc.set_handle(a.get("handle"), when)
            acc.info["source"] = "likes review"
            print(f"ADDED: {acc.label()}  category: {tags[0]}"
                  + (f"  tags: {', '.join(tags)}" if len(tags) > 1 else ""))

    src_folder, _ = pile_folder(s, uid, a.get("handle"))
    if args.dry_run:
        on_disk = files_on_disk(src_folder, s.ext_set)
        target = naming.account_folder(s, acc) if acc else s.library_for(tags[0])
        print(f"  would move {len(on_disk)} file(s)\n    from {src_folder}\n    to   {target}")
        return

    target = naming.account_folder(s, acc)
    moved, same, different, errors = bring_in(s, acc, data, src_folder, when)
    print(f"  moved {moved} file(s) to {target}" + dup_text(same, different, None)
          + (f"; {errors} error(s), left in the pile" if errors else ""))
    if same or different:
        print(f"  duplicates: {account_duplicates_folder(s, acc)}")
    print(f"  Full scrape: mogul.py tiktok update --name {uid} && "
          f"mogul.py tiktok download --name {uid}")


# ─── CLI ────────────────────────────────────────────────────────────────

def add_arguments(action, p):
    if action == "likes":
        p.add_argument("--file", action="append", metavar="PATH",
                       help="your TikTok export: the .zip, 'Like List.txt', "
                            "'Favorite Videos.txt', or the .json (can be given more than once). "
                            "Left out: every export in mogul_userdata/tiktok/exports/")
        p.add_argument("--source", choices=("liked", "favorited"),
                       help="only this list (or: what a file with an unclear name is)")
        p.add_argument("--limit", type=int, help="look up at most this many videos this run")
        p.add_argument("--oldest", action="store_true",
                       help="start with the videos you liked longest ago (default: newest first)")
        p.add_argument("--retry-dead", nargs="?", const="", metavar="TEXT",
                       help="try dead videos again; with TEXT only those whose reason "
                            "contains it (e.g. --retry-dead unknown); fake-404 = marked deleted "
                            "but with 404 in the ID (an old bug)")
        p.add_argument("--timeout", type=int, help="seconds per yt-dlp call")
        p.add_argument("--dry-run", action="store_true", help="just count")
        p.add_argument("--no-cookies", action="store_true", help="don't use cookies.txt")
    elif action == "review":
        p.add_argument("--name", help="one account (ID or @handle): list its videos")
        p.add_argument("--verbose", action="store_true", help="list every account's videos")
        p.add_argument("--clean", action="store_true",
                       help="forget accounts whose folder you deleted")
    elif action == "keep":
        p.add_argument("names", nargs="*", help="account ID(s) or @handle(s) from the review pile")
        p.add_argument("--category", help="primary category; extra comma-separated tags "
                                          "are added too (e.g. aigen,yeti). With --sorted: "
                                          "only that category folder")
        p.add_argument("--sorted", action="store_true",
                       help="keep every account you dragged into a category folder "
                            "in the pile (folder name = category)")
        p.add_argument("--archived", action="store_true",
                       help="every account in the pile that's already in the catalog: "
                            "move its files to where they go; videos already there go to "
                            "the duplicates folder on that drive (-2, -3... if taken)")
        p.add_argument("--notes", help="a note to keep with the account")
        p.add_argument("--force", action="store_true", help="keep even if it's blocked")
        p.add_argument("--dry-run", action="store_true", help="show what would happen")


def run(action, args, config):
    if action == "likes":
        return likes(args, config)
    if action == "review":
        return review(args, config)
    if action == "keep":
        return keep(args, config)
