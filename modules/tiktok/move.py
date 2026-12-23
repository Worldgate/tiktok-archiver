"""move: put account folders where the settings say they belong.

Use it after changing [tiktok.drives] (moving categories to another
drive), after changing an account's primary category, or after
changing folder_template (e.g. turning category folders on or off).
Blocked accounts go to the blocked folder.

Also how files get in during migration: drop them in any drive's
mogul_incoming/tiktok/<account id>/ and run move; it checks every drive.

For each account it looks for the account's folder (plain or zero-padded
ID, directly inside or in a category folder) in every drive's library, blocked and incoming folders
(and the likes review pile),
plus any --from folders you give (e.g. a drive you've already taken out
of the settings), and moves the files into the folder the settings point
at now.

  Same drive:  a quick rename.
  Other drive: copy to a .part file, check size + xxh64 match, rename it
               into place, then remove the original.

Nothing is ever overwritten. If the destination already has a file with
that name:
  DUPLICATE (byte-for-byte the same): the original is moved to
             mogul_duplicates/tiktok/ on the drive it came from (setting
             duplicates_folder), same subfolders, so you can check and
             delete them. --keep-duplicates leaves them where they are.
  CONFLICT (different file): both are left alone; check by hand.
Empty folders left behind are removed.

Video names don't change and the catalog stores no paths, so nothing in
the catalog needs updating: afterwards it just finds the files in the
new place.
"""

import os
import shutil

from mogul_core import hashing
from mogul_core.progress import Progress

from . import naming
from .common import add_filters, setup, write_report


def same_device(src, dst_dir):
    probe = dst_dir
    while not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            return False
        probe = parent
    return os.stat(src).st_dev == os.stat(probe).st_dev


def move_file(src, dst):
    """Move one file safely. Returns 'renamed' or 'copied'."""
    dst_dir = os.path.dirname(dst)
    if same_device(src, dst_dir):
        os.makedirs(dst_dir, exist_ok=True)
        os.rename(src, dst)
        return "renamed"
    os.makedirs(dst_dir, exist_ok=True)
    part = dst + ".part"
    shutil.copy2(src, part)
    with open(part, "rb") as f:
        os.fsync(f.fileno())
    if os.path.getsize(part) != os.path.getsize(src) or \
            hashing.whole_file_xxh64(part) != hashing.whole_file_xxh64(src):
        os.remove(part)
        raise OSError("copy didn't match the original (original kept)")
    os.replace(part, dst)
    os.remove(src)
    return "copied"


def numbered(path):
    """path if it's free, else the same name with -2, -3, ... before the
    extension: 2025.02.03-7467300438342290734-2.mp4. (The short number
    can't be mistaken for the video ID.)"""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f"{stem}-{n}{ext}"):
        n += 1
    return f"{stem}-{n}{ext}"


def account_duplicates_folder(s, acc):
    """duplicates_folder on the drive the account is stored on, with the
    account's folder inside: <base>/mogul_duplicates/tiktok/<account id>/."""
    sub = s.data.get("duplicates_folder") or "mogul_duplicates/tiktok"
    if os.path.isabs(os.path.expanduser(sub)):
        root = s.config.resolve(sub)
    else:
        root = os.path.normpath(os.path.join(s.base_for(acc.category), sub))
    rel = os.path.relpath(naming.account_folder(s, acc),
                          s.blocked_for(acc.category) if acc.blocked
                          else s.library_for(acc.category))
    return os.path.join(root, rel)


def files_in(folder):
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    return [os.path.join(folder, n) for n in names
            if not n.startswith(".") and not n.endswith(".part")
            and os.path.isfile(os.path.join(folder, n))]


def remove_empty(folder, stop_at):
    """Remove folder and empty parents, up to (not including) stop_at."""
    folder = os.path.abspath(folder)
    stop_at = os.path.abspath(stop_at)
    while folder.startswith(stop_at + os.sep):
        try:
            os.rmdir(folder)
        except OSError:
            return
        folder = os.path.dirname(folder)


def relocate_folder(src_dir, dst_dir):
    """Move every file from one account folder to another (used by block and
    unblock). Never overwrites. Returns (moved, left) lists of filenames."""
    moved, left = [], []
    for src in files_in(src_dir):
        dst = os.path.join(dst_dir, os.path.basename(src))
        if os.path.exists(dst):
            left.append(os.path.basename(src))
            continue
        try:
            move_file(src, dst)
            moved.append(os.path.basename(src))
        except OSError:
            left.append(os.path.basename(src))
    try:
        os.rmdir(src_dir)  # only if it's empty now
    except OSError:
        pass
    return moved, left


def duplicate_path(s, src, root):
    """Where a DUPLICATE original goes: duplicates_folder on the drive the
    file came from, keeping its folders below the root it was found in."""
    sub = s.data.get("duplicates_folder") or "mogul_duplicates/tiktok"
    rel = os.path.relpath(src, root)
    if os.path.isabs(os.path.expanduser(sub)):
        return os.path.join(s.config.resolve(sub), rel)
    bases = sorted({s.default_base, *s.drives.values()}, key=len, reverse=True)
    for base in bases:
        if os.path.abspath(src).startswith(os.path.abspath(base) + os.sep):
            return os.path.join(base, sub, rel)
    # a --from folder outside every drive base: next to it
    return os.path.join(os.path.dirname(os.path.abspath(root)), "mogul_duplicates", rel)


def unknown_incoming(s, cat):
    """Folders in any drive's incoming folder that no cataloged account owns."""
    known = {a.uid for a in cat.all()}
    out = []
    for root in s.incoming_roots:
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        for name in names:
            path = os.path.join(root, name)
            if not os.path.isdir(path) or name.startswith("."):
                continue
            if not naming.is_id_folder(name):  # a category folder: look inside
                out += [p for uid, p in naming.id_folders(root)
                        if os.path.dirname(p) == path and uid not in known and files_in(p)]
            uid = name.split("_", 1)[0].lstrip("0") or "0"
            if uid.isdigit() and uid in known:
                continue
            if files_in(path):
                out.append(path)
    return out


def show_unknown(paths):
    if not paths:
        return
    print(f"\n{len(paths):,} incoming folder(s) belong to accounts not in the catalog "
          "(left alone):")
    for p in paths[:20]:
        print(f"  {p}")
    if len(paths) > 20:
        print(f"  ... and {len(paths) - 20:,} more (all listed in the report)")
    print("Add those accounts (import-old or add), then run move again.")


def run(args, config):
    s, cat = setup(config)
    accs = cat.select(name=args.name, category=args.category, statuses=None)
    if not accs:
        print("No accounts match.")
        return
    # every drive's library, blocked and incoming folders, the review pile,
    # plus any --from
    roots = []
    for r in s.library_roots + s.blocked_roots + s.incoming_roots + [s.review_dir]:
        if r not in roots:
            roots.append(r)
    for extra in args.source or []:
        extra = os.path.abspath(os.path.expanduser(extra))
        if not os.path.isdir(extra):
            raise SystemExit(f"Folder not found: {extra}")
        if extra not in roots:
            roots.append(extra)
    templates = [s.folder_template] + ([args.old_template] if args.old_template else [])
    # Folders named with the plain ID or the zero-padded one both count
    # (old Musical.ly-era IDs like 29204145 are shorter than 19 digits).
    for tpl in list(templates):
        for a, b in (("{uid19}", "{uid}"), ("{uid}", "{uid19}")):
            alt = tpl.replace(a, b)
            if a in tpl and alt not in templates:
                templates.append(alt)

    # Every ID folder on disk, so one in the wrong category folder (or none)
    # is found too. Not inside the review pile's category folders: those
    # are for "keep".
    on_disk = {}  # uid -> [(folder, root)]
    for root in roots:
        for uid, folder in naming.id_folders(root):
            if "_" in os.path.basename(folder):
                continue
            if root == s.review_dir and os.path.dirname(folder) != root:
                continue
            on_disk.setdefault(uid, []).append((folder, root))

    plan = []  # (account, src, dst, root)
    for acc in accs:
        target = naming.account_folder(s, acc)
        places = [(naming.account_folder(s, acc, base=root, template=tpl), root)
                  for root in roots for tpl in templates
                  if root != s.review_dir or "{category}" not in tpl]
        for folder, root in places + on_disk.get(acc.uid, []):
            if os.path.abspath(folder) == os.path.abspath(target):
                continue
            for src in files_in(folder):
                plan.append((acc, src, os.path.join(target, os.path.basename(src)), root))
    # one file can match more than one way; keep the first
    seen, unique = set(), []
    for item in plan:
        if item[1] not in seen:
            seen.add(item[1])
            unique.append(item)
    plan = unique

    leftovers = unknown_incoming(s, cat)
    if not plan:
        print("Everything is already where the settings say. Nothing to move.\n"
              "If files are on a drive you've taken out of the settings, point at it: "
              "move --from /that/drive/folder")
        show_unknown(leftovers)
        return
    by_acc = {}
    for acc, src, dst, _ in plan:
        by_acc.setdefault(acc.uid, (acc, os.path.dirname(src), os.path.dirname(dst), []))[3].append(src)
    print(f"{len(plan):,} file(s) to move for {len(by_acc)} account(s):\n")
    for acc, src_dir, dst_dir, items in by_acc.values():
        size = sum(os.path.getsize(p) for p in items)
        print(f"  @{acc.handle}: {len(items):,} files, {size / 1073741824:.2f} GB\n"
              f"      from {src_dir}\n      to   {dst_dir}")
    if args.dry_run:
        print("\nDRY RUN — nothing moved")
        return
    print()

    progress = Progress([p[1] for p in plan])
    report = {"moved": [], "duplicate": [], "conflict": [], "errors": []}
    dup_dirs = set()
    for n, (acc, src, dst, root) in enumerate(plan, 1):
        tag = progress.tag(n)
        name = os.path.basename(src)
        if os.path.exists(dst):
            same = (os.path.getsize(dst) == os.path.getsize(src)
                    and hashing.whole_file_xxh64(dst) == hashing.whole_file_xxh64(src))
            if not same:
                print(f"{tag} CONFLICT  {name}  (different file already in the new folder; "
                      "both kept)")
                report["conflict"].append({"from": src, "to": dst})
                continue
            if args.keep_duplicates:
                print(f"{tag} DUPLICATE {name}  (already in the new folder; original left)")
                report["duplicate"].append({"from": src, "to": dst})
                continue
            dup = duplicate_path(s, src, root)
            if os.path.exists(dup):
                print(f"{tag} DUPLICATE {name}  (a copy is already in {os.path.dirname(dup)}; "
                      "original left)")
                report["duplicate"].append({"from": src, "to": dst})
                continue
            try:
                os.makedirs(os.path.dirname(dup), exist_ok=True)
                move_file(src, dup)
            except OSError as e:
                print(f"{tag} ERROR     {name}  (moving duplicate aside: {e})")
                report["errors"].append({"from": src, "to": dup, "error": str(e)})
                continue
            print(f"{tag} DUPLICATE {name}  (same file already there; original set aside)")
            report["duplicate"].append({"from": src, "to": dst, "set_aside": dup})
            dup_dirs.add(os.path.dirname(dup))
            remove_empty(os.path.dirname(src), root)
            continue
        try:
            how = move_file(src, dst)
        except OSError as e:
            print(f"{tag} ERROR     {name}  ({e})")
            report["errors"].append({"from": src, "to": dst, "error": str(e)})
            continue
        print(f"{tag} {how.upper():<9} {name}")
        report["moved"].append({"from": src, "to": dst, "how": how})
        remove_empty(os.path.dirname(src), root)

    print(f"\n{'─' * 50}")
    print(f"Moved      : {len(report['moved']):,}")
    if report["duplicate"]:
        aside = sum(1 for d in report["duplicate"] if d.get("set_aside"))
        print(f"Duplicates : {len(report['duplicate']):,} (same file already in the new folder)")
        if aside:
            roots = sorted({os.path.dirname(d) for d in dup_dirs})
            print(f"             {aside:,} original(s) set aside for you to check and delete:")
            for r in roots:
                print(f"               {r}")
        if aside < len(report["duplicate"]):
            print(f"             {len(report['duplicate']) - aside:,} left where they were")
    if report["conflict"]:
        print(f"Conflicts  : {len(report['conflict']):,} (different file with the same name; "
              "both kept, check by hand)")
    if report["errors"]:
        print(f"Errors     : {len(report['errors']):,}")
    print(f"Time       : {progress.elapsed()}")
    show_unknown(leftovers)
    report["incoming_not_in_catalog"] = leftovers
    write_report(s, "move", report)


def add_arguments(p):
    add_filters(p)
    p.add_argument("--from", dest="source", action="append", metavar="PATH",
                   help="also look in this library folder (e.g. an old drive no longer in "
                        "the settings); can be given more than once")
    p.add_argument("--old-template", metavar="TEMPLATE",
                   help="the folder_template the files are in now, if you changed it "
                        "(e.g. \"{uid19}\")")
    p.add_argument("--keep-duplicates", action="store_true",
                   help="leave DUPLICATE originals where they are instead of moving them to "
                        "mogul_duplicates/tiktok/")
    p.add_argument("--dry-run", action="store_true", help="show what would move")
