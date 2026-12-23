"""Where each video lives: library (per category, see [tiktok.drives]),
or the blocked folder for blocked accounts, + folder_template +
filename_template."""

import datetime
import os
import re

# TikTok video IDs are 19 digits today; allow a little either way.
VIDEO_ID_RE = re.compile(r"(?<!\d)(\d{15,20})(?!\d)")


def video_id_from_name(filename):
    """'2025.02.03-7467300438342290734.mp4' -> '7467300438342290734'.
    Takes the last long number, so a date in front can't be mistaken for it."""
    found = VIDEO_ID_RE.findall(os.path.splitext(os.path.basename(filename))[0])
    return found[-1] if found else None


def upload_date(listing):
    """(yyyy, mm, dd) strings from a listing, or ('0000', '00', '00')."""
    ts = (listing or {}).get("timestamp")
    if ts:
        d = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
        return f"{d.year:04d}", f"{d.month:02d}", f"{d.day:02d}"
    ud = (listing or {}).get("upload_date")  # "YYYYMMDD" from yt-dlp
    if ud and len(ud) == 8 and ud.isdigit():
        return ud[:4], ud[4:6], ud[6:]
    return "0000", "00", "00"


def account_folder(settings, account, base=None, template=None):
    """Folder for an account inside its library (or `base`, e.g. quarantine).
    `template` overrides folder_template (move uses it to find old layouts)."""
    tokens = {
        "uid": account.uid,
        "uid19": account.uid.zfill(19),
        "handle": safe(account.handle),
        "category": safe(account.category),
    }
    rel = (template or settings.folder_template).format(**tokens)
    if not base:
        base = (settings.blocked_for(account.category) if getattr(account, "blocked", False)
                else settings.library_for(account.category))
    return os.path.join(base, rel)


def flat_template(settings):
    """folder_template without its category folder: "{category}/{uid19}" ->
    "{uid19}". The review pile (no category yet) and quarantine (must stay
    findable when the category changes) use this."""
    parts = [p for p in settings.folder_template.split("/") if "{category}" not in p]
    return "/".join(parts) or "{uid19}"


def quarantine_home(settings, account):
    """Where an account's quarantined files go: never in a category folder."""
    return account_folder(settings, account, settings.quarantine_for(account.category),
                          flat_template(settings))


def id_folders(root):
    """Account folders in `root`: [(ID, path)], directly inside it or one
    folder down (category folders: root/aigen/<id>). Plain or padded IDs."""
    def subfolders(folder):
        try:
            with os.scandir(folder) as it:
                return sorted((e.name, e.path) for e in it
                              if not e.name.startswith(".") and e.is_dir(follow_symlinks=False))
        except OSError:
            return []

    out = []
    for name, path in subfolders(root):
        if is_id_folder(name):
            out.append((folder_id(name), path))
        else:
            out += [(folder_id(n), p) for n, p in subfolders(path) if is_id_folder(n)]
    return out


def is_id_folder(name):
    return name.isascii() and name.split("_", 1)[0].isdigit()  # also "<uid>_<handle>"


def folder_id(name):
    return name.split("_", 1)[0].lstrip("0") or "0"


def video_filename(settings, vid, video, ext):
    yyyy, mm, dd = upload_date(video.get("listing"))
    stem = settings.filename_template.format(yyyy=yyyy, mm=mm, dd=dd, id=vid)
    return f"{stem}.{ext.lstrip('.').lower()}"


def file_path(settings, account, video):
    """Where a recorded file should be right now (library or quarantine)."""
    f = video["file"]
    folder = (quarantine_home(settings, account) if f.get("location") == "quarantine"
              else account_folder(settings, account))
    return os.path.join(folder, f["filename"])


def safe(text):
    """Make text safe as a folder name."""
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(text)).strip(" .")
    return text or "_"
