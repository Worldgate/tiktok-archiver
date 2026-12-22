"""sort: move account folders into category folders.

    <base>/mogul_library/tiktok/<account id>/  ->  <somefolder>/<category>/<account id>/

The category is the account's primary one, from the catalog. <somefolder>
is sorted_folder in the settings, or --to. A plain name is next to the
MOGUL folders on the drive the account is on now (an instant rename); an
absolute path can be another drive (copy, verify, then remove the original).

This takes folders OUT of the library: scan lists their videos as MISSING
until they're moved back. To bring some back, point move at the folder:
    mogul.py tiktok move --from <somefolder>/aigen --name ID

Nothing is ever overwritten. If the account already has a folder there,
files are added to it and any with the same name stay where they were.
Folders whose account isn't in the catalog are left alone and listed.
"""

import os

from .catalog import split_tags
from .common import setup, write_report
from .move import files_in, relocate_folder, same_device
from .naming import safe


def folder_uid(name):
    """'0007000...' or '7000..._handle' -> '7000...'; None if not an ID folder."""
    digits = name.split("_", 1)[0]
    return (digits.lstrip("0") or "0") if digits.isdecimal() else None


def run(args, config):
    s, cat = setup(config)
    dest = os.path.expanduser(args.to or s.sorted_folder)
    wanted = split_tags(args.category)
    only = None
    if args.name:
        acc = cat.find(args.name)
        if not acc:
            raise SystemExit(f"Not in the catalog: {args.name}")
        only = acc.uid

    # (folder that holds the ID folders, drive base a plain dest goes in)
    if args.source:
        roots = []
        for p in args.source:
            p = os.path.abspath(os.path.expanduser(p))
            if not os.path.isdir(p):
                raise SystemExit(f"Folder not found: {p}")
            if not os.path.isabs(dest):
                raise SystemExit("With --from, give --to as a full path.")
            roots.append((p, None))
    else:
        bases = [s.default_base] + list(s.drives.values())
        cats = [None] + list(s.drives)
        roots = []
        for c, base in zip(cats, bases):
            root = s.library_for(c)
            if root not in [r for r, _ in roots]:
                roots.append((root, base))

    accounts = {a.uid: a for a in cat.all()}
    plan, unknown = [], []
    for root, base in roots:
        if not os.path.isdir(root):
            print(f"Folder not found (skipped): {root}")
            continue
        for name in sorted(os.listdir(root)):
            src = os.path.join(root, name)
            uid = folder_uid(name)
            if not uid or not os.path.isdir(src) or os.path.islink(src):
                continue
            acc = accounts.get(uid)
            if not acc:
                unknown.append(src)
                continue
            if only and uid != only or wanted and acc.category not in wanted:
                continue
            top = dest if os.path.isabs(dest) else os.path.join(base, dest)
            dst = os.path.join(os.path.normpath(top), safe(acc.category), name)
            if os.path.abspath(dst) != os.path.abspath(src):
                plan.append((acc, src, dst))

    if not plan:
        print("No account folders to sort.")
    totals = {}
    for acc, src, dst in plan:
        key = (acc.category, os.path.dirname(dst))
        n = totals.setdefault(key, [0, 0, 0])
        files = files_in(src)
        n[0] += 1
        n[1] += len(files)
        n[2] += sum(os.path.getsize(f) for f in files)
        if args.dry_run:
            print(f"  @{acc.handle}  {src}\n      -> {dst}")
    if plan:
        print()
    for (category, folder), (accs, files, size) in sorted(totals.items()):
        print(f"{category}: {accs:,} folder(s), {files:,} files, "
              f"{size / 1073741824:.2f} GB -> {folder}")

    report = {"moved": [], "left": [], "errors": [], "not_in_catalog": unknown}
    if plan and not args.dry_run:
        print()
        for n, (acc, src, dst) in enumerate(plan, 1):
            tag = f"[{n}/{len(plan)}]"
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                if not os.path.lexists(dst) and same_device(src, os.path.dirname(dst)):
                    os.rename(src, dst)
                else:
                    relocate_folder(src, dst)
            except OSError as e:
                print(f"{tag} ERROR  @{acc.handle}  {e}")
                report["errors"].append({"from": src, "to": dst, "error": str(e)})
                continue
            if os.path.isdir(src):  # something couldn't move
                print(f"{tag} PARTLY @{acc.handle}  some files stayed in {src}")
                report["left"].append({"from": src, "to": dst, "files": os.listdir(src)})
            else:
                print(f"{tag} MOVED  @{acc.handle} -> {acc.category}/{os.path.basename(dst)}")
                report["moved"].append({"from": src, "to": dst})
        print(f"\nMoved  : {len(report['moved']):,}")
        if report["left"]:
            print(f"Partly : {len(report['left']):,} (same name already there, or a file "
                  "couldn't be moved; nothing overwritten)")
        if report["errors"]:
            print(f"Errors : {len(report['errors']):,}")
    if unknown:
        print(f"\n{len(unknown):,} folder(s) not in the catalog (left alone):")
        for p in unknown[:20]:
            print(f"  {p}")
        if len(unknown) > 20:
            print(f"  ... and {len(unknown) - 20:,} more")
    if args.dry_run:
        print("\nDRY RUN — nothing moved")
    elif plan:
        write_report(s, "sort", report)


def add_arguments(p):
    p.add_argument("--category", help="only accounts with this primary category "
                                      "(comma-separated = any of them)")
    p.add_argument("--name", help="one account, by @handle or numeric ID")
    p.add_argument("--to", metavar="FOLDER",
                   help="where the category folders go (default: sorted_folder in the settings)")
    p.add_argument("--from", dest="source", action="append", metavar="PATH",
                   help="sort the ID folders in here instead of the library")
    p.add_argument("--dry-run", action="store_true", help="show what would move")
