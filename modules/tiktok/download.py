"""download: fetch every listed video that doesn't have a file yet.

Run update first so the catalog knows what each account has posted.

Per video:
  OK       downloaded, renamed to filename_template, details + hashes saved
  SKIP     a problem with that one video (deleted, private, photo post...).
           Saved with the reason so it isn't tried again every run.
           See them with: mogul.py tiktok skipped
  ERROR    a problem with the account or connection (rate limit, login
           needed, timeout). Counts toward flagging the account.

Files that come down with no audio are left for validate to repair.
"""

import glob
import os
import time

from mogul_core import store
from mogul_core.progress import fmt_duration

from . import naming
from .common import add_filters, elapsed, pause, setup, write_report, ytdlp_escape
from .media import ProbeError, describe
from .ytdlp import DISCARDED, PERMANENT, Ytdlp, maybe_fake_404, video_url


def pending(acc):
    """Listed videos with no file and not skipped, newest first."""
    out = []
    for vid, v in acc.videos.items():
        if v.get("listing") and not v.get("file") and not (v.get("status") or {}).get("skip"):
            out.append(vid)
    return sorted(out, key=int, reverse=True)


def find_downloaded(folder, vid):
    hits = [p for p in glob.glob(os.path.join(glob.escape(folder), f"{vid}.*"))
            if not p.endswith((".part", ".ytdl", ".tmp")) and os.path.isfile(p)]
    return max(hits, key=os.path.getsize) if hits else None


def files_on_disk(folder, exts):
    """{video_id: path} for media files already in an account folder.
    If a video has several (e.g. leftover "-2" copies), the shortest
    name wins: the plain one."""
    out = {}
    try:
        names = sorted(os.listdir(folder), key=len)
    except OSError:
        return out
    for name in names:
        if name.startswith(".") or os.path.splitext(name)[1].lower() not in exts:
            continue
        vid = naming.video_id_from_name(name)
        if vid and vid not in out:
            out[vid] = os.path.join(folder, name)
    return out


def adopt_file(s, acc, vid, path, when):
    """Catalog a file that's already on disk instead of downloading it."""
    v = acc.video(vid)
    status = v.setdefault("status", {})
    try:
        info = describe(path, s.hashes)
    except ProbeError as e:
        st = os.stat(path)
        info = {"filename": os.path.basename(path), "size": st.st_size,
                "mtime": store.utc_from_timestamp(st.st_mtime)}
        status["check"] = {"result": "unreadable", "date": when, "error": str(e)}
    else:
        if info["kind"] == "audio_only":
            status["check"] = {"result": "audio_only", "date": when}
        elif info["has_audio"]:
            status["check"] = {"result": "ok", "date": when}
    info["location"] = "library"
    info["added"] = when
    v["file"] = info
    status.setdefault("downloaded", info["mtime"])
    status.pop("skip", None)
    return info


def store_file(s, acc, vid, path, when):
    """Rename a freshly downloaded file into place and record it."""
    v = acc.video(vid)
    status = v.setdefault("status", {})
    try:
        details = describe(path, s.hashes)
    except ProbeError as e:
        details = None
        problem = str(e)
    ext = os.path.splitext(path)[1].lstrip(".").lower() or "mp4"
    if details and details["kind"] == "audio_only" and ext == "mp4" and s.rename_audio_only:
        ext = "m4a"
    final = os.path.join(os.path.dirname(path), naming.video_filename(s, vid, v, ext))
    if os.path.exists(final):
        # The video was already there under its proper name: keep that one,
        # drop the copy we just fetched (never leave "-2" duplicates).
        os.remove(path)
        info = adopt_file(s, acc, vid, final, when)
        return info, (status.get("check") or {}).get("result", "needs repair")
    os.replace(path, final)
    if details is None:
        st = os.stat(final)
        v["file"] = {"filename": os.path.basename(final), "size": st.st_size,
                     "mtime": store.utc_from_timestamp(st.st_mtime)}
        status["check"] = {"result": "unreadable", "date": when, "error": problem}
    else:
        details["filename"] = os.path.basename(final)
        v["file"] = details
        if details["kind"] == "audio_only":
            status["check"] = {"result": "audio_only", "date": when}
        elif details["has_audio"]:
            status["check"] = {"result": "ok", "date": when}
        # video with no audio: left unchecked so validate repairs it
    v["file"]["location"] = "library"
    v["file"]["added"] = when
    status["downloaded"] = when
    status.pop("skip", None)
    return v["file"], status.get("check", {}).get("result", "needs repair")


def fetch_one(s, yt, acc, vid, folder, on_disk, timeout, report):
    """Download (or adopt) one video. Returns (kind, text):
    kind = ok / had / skip / error / flagged (error that just flagged the
    account); text = what to print after the video's name."""
    v = acc.videos[vid]
    listing = v.get("listing") or {}
    when = store.now()
    if vid in on_disk:
        # Already in the folder (moved in, not scanned yet): catalog it.
        info = adopt_file(s, acc, vid, on_disk[vid], when)
        report.setdefault("already_here", []).append(
            {"uploader_id": acc.uid, "video_id": vid, "filename": info["filename"]})
        acc.save()
        return "had", f" — ALREADY HERE ({info['filename']}), cataloged"
    url = listing.get("url") or video_url(vid, acc.handle)
    template = os.path.join(ytdlp_escape(folder), f"{vid}.%(ext)s")
    success, reason, level, stderr = yt.download(url, template, timeout)
    if success:
        path = find_downloaded(folder, vid)
        if not path:
            success, reason, level = False, "yt-dlp finished but no file appeared", "video"
    if success:
        info, result = store_file(s, acc, vid, path, when)
        report["downloaded"].append({"uploader_id": acc.uid, "video_id": vid,
                                     "filename": info["filename"], "check": result})
        acc.clear_errors()  # "errors in a row": a good download resets the count
        acc.save()
        return "ok", (f" — OK ({info['size'] / 1048576:.1f} MB"
                      + ("" if result == "ok" else f", {result.replace('_', ' ')}") + ")")
    tail = stderr.splitlines()[-3:] if stderr else []
    if level == "video":
        v.setdefault("status", {})["skip"] = {
            "reason": reason, "permanent": reason in PERMANENT, "date": when}
        report["skipped"].append({"uploader_id": acc.uid, "video_id": vid,
                                  "reason": reason, "yt_dlp": tail})
        acc.save()
        return "skip", f" — SKIP: {reason}"
    report["errors"].append({"uploader_id": acc.uid, "video_id": vid,
                             "reason": reason, "yt_dlp": tail})
    flagged = acc.record_error(reason, s.error_threshold, when)
    acc.save()
    return ("flagged" if flagged else "error"), f" — ERROR: {reason}"


def run(args, config):
    s, cat = setup(config)
    accs = cat.select(name=args.name, category=args.category)
    if not accs:
        print("No accounts to download.")
        return
    yt = Ytdlp(s, use_cookies=not args.no_cookies)
    timeout = args.timeout or s.download_timeout or s.timeout
    report = {"downloaded": [], "skipped": [], "errors": [], "accounts_skipped": []}
    if args.flat:
        return run_flat(s, accs, yt, timeout, report, args)
    start = time.monotonic()
    print(f"\nDownloading for {len(accs)} account(s)...\n")

    for i, acc in enumerate(accs, 1):
        print(f"{elapsed(start)} [{i}/{len(accs)}] @{acc.handle} ({acc.category})")
        if acc.flagged and not args.force:
            print("  SKIPPED — flagged (see mogul.py tiktok flagged)")
            report["accounts_skipped"].append({"uploader_id": acc.uid, "why": "flagged"})
            continue
        listed = sum(1 for v in acc.videos.values() if v.get("listing"))
        if not listed:
            print("  SKIPPED — no video list yet (run update first)")
            report["accounts_skipped"].append({"uploader_id": acc.uid, "why": "not updated"})
            continue

        todo = pending(acc)
        have = sum(1 for v in acc.videos.values() if v.get("file"))
        skips = sum(1 for v in acc.videos.values() if (v.get("status") or {}).get("skip"))
        capped = bool(args.limit and len(todo) > args.limit)
        if args.limit:
            todo = todo[:args.limit]
        print(f"  listed {listed:,}   have {have:,}   skipped {skips:,}   "
              f"to download {len(todo):,}" + ("  (capped by --limit)" if capped else ""))
        if not todo:
            continue

        folder = naming.account_folder(s, acc)
        if args.dry_run:
            for vid in todo:
                v = acc.videos[vid]
                title = ((v.get("listing") or {}).get("title") or "")[:60]
                print(f"    would get {naming.video_filename(s, vid, v, 'mp4')}  {title}")
            continue
        os.makedirs(folder, exist_ok=True)
        on_disk = files_on_disk(folder, s.ext_set)

        ok = skipped = errors = had = 0
        for j, vid in enumerate(todo, 1):
            title = ((acc.videos[vid].get("listing") or {}).get("title") or "")[:50]
            print(f"    [{j}/{len(todo)}] {vid}  {title}", end="", flush=True)
            kind, text = fetch_one(s, yt, acc, vid, folder, on_disk, timeout, report)
            print(text)
            if kind == "ok":
                ok += 1
            elif kind == "had":
                had += 1
            elif kind == "skip":
                skipped += 1
            else:
                errors += 1
                if kind == "flagged":
                    print(f"  ⚑ FLAGGED after {s.error_threshold} errors in a row — "
                          "stopping this account")
                    acc.save()
                    break
            acc.save()  # after every video, so Ctrl-C keeps progress
            if j < len(todo):
                pause(s.video_delay_min, s.video_delay_max)

        if ok:
            acc.state["last_downloaded"] = store.now()
            acc.clear_errors()
            acc.save()
        print(f"  done: {ok} downloaded, {had} already here, {skipped} skipped, {errors} errors")
        if i < len(accs):
            pause(s.rate_min, s.rate_max)

    print(f"\n{'═' * 50}")
    print(f"Time        : {elapsed(start)}")
    print(f"Downloaded  : {len(report['downloaded'])}")
    if report.get("already_here"):
        print(f"Already here: {len(report['already_here'])}  (were on disk, now cataloged)")
    print(f"Skipped     : {len(report['skipped'])}  (see mogul.py tiktok skipped)")
    print(f"Errors      : {len(report['errors'])}")
    needs = sum(1 for d in report["downloaded"] if d["check"] == "needs repair")
    if needs:
        print(f"No audio    : {needs}  (run mogul.py tiktok validate to repair)")
    if args.dry_run:
        print("\nDRY RUN — nothing was downloaded")
    else:
        write_report(s, "download", report)


def run_flat(s, accs, yt, timeout, report, args):
    """download --flat: one queue for every account, one counter for the
    whole run with time left, and a per-account summary at the end."""
    queue, skipped_accs = [], []
    for acc in accs:
        if acc.flagged and not args.force:
            skipped_accs.append((acc, "flagged"))
            continue
        if not any(v.get("listing") for v in acc.videos.values()):
            skipped_accs.append((acc, "not updated"))
            continue
        todo = pending(acc)
        if args.limit:
            todo = todo[:args.limit]
        queue += [(acc, vid) for vid in todo]
    for acc, why in skipped_accs:
        report["accounts_skipped"].append({"uploader_id": acc.uid, "why": why})
    n_accs = len({a.uid for a, _ in queue})
    print(f"\n{len(queue):,} video(s) to download from {n_accs:,} account(s)"
          + (f"  ({len(skipped_accs)} account(s) skipped: flagged or never updated)"
             if skipped_accs else "") + "\n")
    if not queue:
        return
    if args.dry_run:
        for acc, vid in queue:
            v = acc.videos[vid]
            print(f"  @{acc.handle}  {naming.video_filename(s, vid, v, 'mp4')}")
        print("\nDRY RUN — nothing was downloaded")
        return

    total = len(queue)
    width = len(str(total))
    per_acc = {}  # uid -> {"acc", "ok", "had", "skip", "error", "flagged", "left"}
    folders, on_disk_cache = {}, {}
    start = time.monotonic()
    stopped = set()
    last_uid = None
    for n, (acc, vid) in enumerate(queue, 1):
        row = per_acc.setdefault(acc.uid, {"acc": acc, "ok": 0, "had": 0, "skip": 0,
                                           "error": 0, "flagged": False, "left": 0})
        if acc.uid in stopped:
            row["left"] += 1
            continue
        if acc.uid not in folders:
            folders[acc.uid] = naming.account_folder(s, acc)
            os.makedirs(folders[acc.uid], exist_ok=True)
            on_disk_cache[acc.uid] = files_on_disk(folders[acc.uid], s.ext_set)
        if last_uid and acc.uid != last_uid:
            pause(s.rate_min, s.rate_max)
        elif last_uid:
            pause(s.video_delay_min, s.video_delay_max)
        last_uid = acc.uid

        done = n - 1
        spent = time.monotonic() - start
        eta = f"~{fmt_duration(spent / done * (total - done))} left" if done >= 3 else "estimating..."
        title = ((acc.videos[vid].get("listing") or {}).get("title") or "")[:40]
        print(f"[{n:>{width}}/{total} {eta:>14}] @{acc.handle[:20]}  {title}", end="", flush=True)
        kind, text = fetch_one(s, yt, acc, vid, folders[acc.uid], on_disk_cache[acc.uid],
                               timeout, report)
        print(text)
        if kind == "flagged":
            row["error"] += 1
            row["flagged"] = True
            stopped.add(acc.uid)
            print(f"  ⚑ @{acc.handle} FLAGGED after {s.error_threshold} errors in a row — "
                  "skipping the rest of its videos")
        else:
            row[kind] += 1
        if kind == "ok":
            acc.state["last_downloaded"] = store.now()
            acc.save()

    rows = list(per_acc.values())
    clean = [r for r in rows if not r["error"] and not r["flagged"]]
    with_errors = [r for r in rows if r["error"] and not r["flagged"]]
    flagged = [r for r in rows if r["flagged"]]
    print(f"\n{'═' * 50}")
    print(f"Time         : {fmt_duration(time.monotonic() - start)}")
    print(f"Downloaded   : {len(report['downloaded']):,}")
    if report.get("already_here"):
        print(f"Already here : {len(report['already_here']):,}  (were on disk, now cataloged)")
    print(f"Skipped      : {len(report['skipped']):,}  (dead, private, photo posts... "
          "see mogul.py tiktok skipped)")
    print(f"Errors       : {len(report['errors']):,}  (timeouts, rate limits; tried again next run)")
    print(f"\nAccounts     : {len(rows):,} worked on")
    print(f"  no errors  : {len(clean):,}")
    if with_errors:
        print(f"  some errors: {len(with_errors):,}")
        for r in sorted(with_errors, key=lambda r: -r["error"])[:15]:
            print(f"      @{r['acc'].handle}  {r['error']} error(s)")
    if flagged:
        print(f"  flagged    : {len(flagged):,}  (see mogul.py tiktok flagged)")
        for r in flagged[:15]:
            print(f"      @{r['acc'].handle}  {r['left']} video(s) left for later")
    needs = sum(1 for d in report["downloaded"] if d["check"] == "needs repair")
    if needs:
        print(f"\nNo audio     : {needs}  (run mogul.py tiktok validate to repair)")
    report["accounts"] = [{"uploader_id": r["acc"].uid, "handle": r["acc"].handle,
                           "downloaded": r["ok"], "already_here": r["had"],
                           "skipped": r["skip"], "errors": r["error"],
                           "flagged": r["flagged"], "left": r["left"]} for r in rows]
    write_report(s, "download", report)


def skipped(args, config):
    """List skipped videos by reason, or clear them so download retries."""
    s, cat = setup(config)
    accs = cat.select(name=args.name, category=args.category, statuses=None)
    want = (args.reason or "").lower()
    groups = {}
    for acc in accs:
        for vid, v in acc.videos.items():
            sk = (v.get("status") or {}).get("skip")
            if sk and args.fake_404 and not maybe_fake_404(vid, sk["reason"]):
                continue
            if sk and want in sk["reason"].lower():
                groups.setdefault(sk["reason"], []).append((acc, vid, v))
    if not groups:
        print("No skipped videos" + (f" matching '{args.reason}'" if want else "") + ".")
        return

    if not args.retry:
        for reason, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            perm = " (permanent)" if reason in PERMANENT else ""
            print(f"\n{reason}{perm}: {len(items)}")
            if args.verbose:
                for acc, vid, v in items:
                    print(f"  @{acc.handle}  {video_url(vid, acc.handle)}")
        total = sum(len(i) for i in groups.values())
        print(f"\n{total} skipped. Retry with: skipped --retry [--reason TEXT] [--all-reasons]")
        return

    cleared, kept = 0, 0
    touched = set()
    for reason, items in groups.items():
        if reason == DISCARDED:
            if "discard" not in want:
                kept += len(items)  # your own deletions: only with --reason discarded
                continue
        elif reason in PERMANENT and not args.all_reasons and not args.fake_404:
            kept += len(items)
            continue
        for acc, vid, v in items:
            if not args.dry_run:
                v["status"].pop("skip", None)
                touched.add(acc)
            cleared += 1
    for acc in touched:
        acc.save()
    verb = "Would clear" if args.dry_run else "Cleared"
    print(f"{verb} {cleared} skip(s); download will try them again.")
    if kept:
        print(f"Left {kept} permanent ones alone (deleted, private, photo posts, ones you "
              "discarded). --all-reasons retries the TikTok ones; --reason discarded "
              "brings back your own discards.")


def add_arguments(action, p):
    add_filters(p)
    if action == "download":
        p.add_argument("--limit", type=int, help="at most this many new videos per account")
        p.add_argument("--flat", action="store_true",
                       help="one list for all accounts: a single counter with time left, "
                            "and a per-account summary at the end")
        p.add_argument("--force", action="store_true", help="download for flagged accounts too")
        p.add_argument("--timeout", type=int, help="seconds per video (default from mogul.toml)")
        p.add_argument("--dry-run", action="store_true", help="list what would be downloaded")
        p.add_argument("--no-cookies", action="store_true", help="don't use cookies.txt")
    else:
        p.add_argument("--reason", help="only skips whose reason contains this text")
        p.add_argument("--retry", action="store_true",
                       help="clear the skips so download tries again")
        p.add_argument("--all-reasons", action="store_true",
                       help="with --retry: include permanent ones (deleted, private, photo posts)")
        p.add_argument("--fake-404", action="store_true",
                       help="only videos marked deleted that have 404 in their ID: an old "
                            "bug may have mislabeled them")
        p.add_argument("--verbose", action="store_true", help="list every skipped video's link")
        p.add_argument("--dry-run", action="store_true", help="with --retry: just count")
