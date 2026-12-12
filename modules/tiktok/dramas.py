"""dramas: index the mini dramas you've watched, and grab the free episodes.

TikTok's mini dramas aren't normal posts, but your data export lists every
episode you watched (Your Activity/Drama Watch History.txt):

  >>> Watch History for <series title>:
  [2026-11-15 09:46:11 UTC] aweme://paidcontent/innerfeed?...collection_id=<series id>&...&id=<episode video id>...

  dramas                    rebuild the index from every export in
                            mogul_userdata/tiktok/exports/ and list the series
  dramas --name TEXT        one series (series ID or part of the title):
                            its episodes
  dramas --get TEXT         try to download that series' episodes into
                            <base>/mogul_dramas/tiktok/<series id>/

--get only gets what plays for free: yt-dlp fetches an episode the same way
as any public video. Locked (coin) episodes just fail and are marked
"failed" with the reason, and aren't tried again unless --retry.

The index is mogul_userdata/tiktok/dramas.json:
  {series id: {"title", "first_watched", "last_watched",
               "episodes": {video id: {"watched": [...dates],
                                       "file": "...", "failed": {...}}}}}
Merged on every run, so it keeps growing as you drop new exports in.
likes skips drama episodes (result "drama" in likes-done.jsonl), so they
don't land in the review pile mixed in with regular accounts.
"""

import os
import re
import sys
import time
import zipfile

from mogul_core import store

from .common import elapsed, pause, setup, write_report, ytdlp_escape, ltr
from .download import find_downloaded
from .listing import metadata
from .ytdlp import Ytdlp, video_url

HEADER_RE = re.compile(r"^>>>\s*Watch History for (.*?):?\s*$")
LINE_RE = re.compile(r"^\[(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d)(?: UTC)?\]\s*(\S+)")
PARAM_RE = re.compile(r"[?&](collection_id|id)=(\d+)")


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
    """Every episode ID in your exports (likes uses this to set them aside)."""
    from .likes import export_files
    ids = set()
    for path in export_files(s):
        ids.update(ep for _, _, ep, _ in history_from(path))
    return ids


# ─── the index ──────────────────────────────────────────────────────────

def index_path(s):
    return os.path.join(s.userdata_dir, "dramas.json")


def load_index(s):
    path = index_path(s)
    return store.load(path) if os.path.isfile(path) else {}


def rebuild(s):
    """Merge every export's drama history into the index. Returns it."""
    from .likes import export_files
    index = load_index(s)
    for path in export_files(s):
        for sid, title, ep, watched in history_from(path):
            series = index.setdefault(sid, {"title": title, "episodes": {}})
            if title:
                series["title"] = title
            e = series["episodes"].setdefault(ep, {})
            seen = e.setdefault("watched", [])
            if watched not in seen:
                seen.append(watched)
                seen.sort()
            dates = [d for x in series["episodes"].values() for d in x.get("watched", [])]
            series["first_watched"], series["last_watched"] = min(dates), max(dates)
    store.save(index_path(s), index)
    return index


def find_series(index, text):
    text = text.strip().lower()
    if text in index:
        return [text]
    return [sid for sid, d in index.items() if text in (d.get("title") or "").lower()]


def series_folder(s, sid):
    return s._under(None, "dramas_folder") + os.sep + sid


# ─── the action ─────────────────────────────────────────────────────────

def run(args, config):
    s, cat = setup(config)
    index = rebuild(s)
    if not index:
        print(f"No drama watch history found in the exports in {s.exports_dir}.")
        return
    if args.get:
        return get(s, index, args)
    if args.name:
        hits = find_series(index, args.name)
        if not hits:
            sys.exit(f"No series matching '{args.name}'.")
        for sid in hits:
            d = index[sid]
            print(f"\n{ltr(d.get('title'))}  (series {sid})\n  {series_folder(s, sid)}")
            for ep, e in sorted(d["episodes"].items(), key=lambda kv: int(kv[0])):
                state = ("have: " + e["file"]) if e.get("file") else \
                        ("failed: " + e["failed"]["reason"]) if e.get("failed") else "not tried"
                print(f"  {ep}  watched {e['watched'][-1][:10]}  {state}")
        return

    rows = sorted(index.items(), key=lambda kv: kv[1].get("last_watched", ""), reverse=True)
    print(f"{'series id':<20} {'eps':>4} {'have':>4}  last watched  title")
    for sid, d in rows:
        eps = d["episodes"]
        have = sum(1 for e in eps.values() if e.get("file"))
        print(f"\u200e{sid:<20} {len(eps):>4} {have:>4}  {d.get('last_watched', '')[:10]}    "
              f"{ltr((d.get('title') or '')[:60])}")
    print(f"\n{len(rows)} series. Details: dramas --name <id or title>   "
          "Grab the free episodes: dramas --get <id or title>")


def get(s, index, args):
    hits = find_series(index, args.get)
    if not hits:
        sys.exit(f"No series matching '{args.get}'.")
    if len(hits) > 1 and not args.all_matches:
        print(f"'{args.get}' matches {len(hits)} series:")
        for sid in hits:
            print(f"  {sid}  {ltr(index[sid].get('title'))}")
        sys.exit("Use the series ID, or --all-matches to get all of them.")
    yt = Ytdlp(s, use_cookies=not args.no_cookies)
    timeout = args.timeout or s.timeout
    report = {"downloaded": [], "failed": []}
    start = time.monotonic()
    for sid in hits:
        d = index[sid]
        folder = series_folder(s, sid)
        todo = [ep for ep, e in sorted(d["episodes"].items(), key=lambda kv: int(kv[0]))
                if not e.get("file") and (args.retry or not e.get("failed"))]
        print(f"\n{ltr(d.get('title'))}  (series {sid}): {len(todo)} episode(s) to try\n  → {folder}")
        os.makedirs(folder, exist_ok=True)
        for n, ep in enumerate(todo, 1):
            e = d["episodes"][ep]
            when = store.now()
            print(f"{elapsed(start)} [{n}/{len(todo)}] {ep}", end="", flush=True)
            url = video_url(ep)
            info, reason, _ = yt.video_info(url, timeout)
            ok = False
            if info:
                e["listing"] = metadata(info)
                ok, reason, _, _ = yt.download(url, os.path.join(ytdlp_escape(folder),
                                                                 f"{ep}.%(ext)s"),
                                               args.timeout or s.download_timeout or timeout)
            path = find_downloaded(folder, ep) if ok else None
            if path:
                final = path
                e["file"] = os.path.basename(final)
                e.pop("failed", None)
                print(f" — OK ({os.path.getsize(final) / 1048576:.1f} MB)")
                report["downloaded"].append({"series": sid, "episode": ep})
            else:
                reason = reason or "yt-dlp finished but no file appeared"
                e["failed"] = {"reason": reason, "date": when}
                print(f" — FAILED: {reason}")
                report["failed"].append({"series": sid, "episode": ep, "reason": reason})
            store.save(index_path(s), index)
            if n < len(todo):
                pause(s.likes_delay_min, s.likes_delay_max)
        if not os.listdir(folder):
            os.rmdir(folder)
    print(f"\nGot {len(report['downloaded'])}, failed {len(report['failed'])} "
          "(locked or not reachable; --retry tries them again)")
    write_report(s, "dramas", report)


def add_arguments(p):
    p.add_argument("--name", help="show one series (series ID or part of the title)")
    p.add_argument("--get", metavar="SERIES",
                   help="download the episodes of this series that play for free")
    p.add_argument("--all-matches", action="store_true",
                   help="with --get: every series whose title matches")
    p.add_argument("--retry", action="store_true", help="with --get: try failed episodes again")
    p.add_argument("--timeout", type=int, help="seconds per yt-dlp call")
    p.add_argument("--no-cookies", action="store_true", help="don't use cookies.txt")
