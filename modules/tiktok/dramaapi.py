"""TikTok's mini drama lists, straight from the web API.

yt-dlp has no support for mini dramas, but the TikTok website loads them
from two plain JSON lookups (found 2026-12-12 with Chrome's network tab):

  /api/drama/user/drama_list/?secUid=<creator>&count=20&cursor=N
        one creator's series, 20 per page
  /api/drama/episode/item_list/?dramaID=<series>&count=24&cursor=N
        one series' episodes, 24 per page: episode number, the normal
        video ID, duration, the creator

The website signs these (X-Gnarly, X-Dynosaur, msToken), but TikTok answers
without the signatures as long as you're logged in, so this sends your
cookies.txt with the same browser impersonation yt-dlp uses (curl_cffi,
which comes with yt-dlp[curl-cffi]).

These are lists only. Episodes are downloaded by yt-dlp through their
normal video ID, like any public video, so only what plays for you comes
down. The play/download addresses in the replies are never used.
"""

import http.cookiejar
import datetime
import json
import os
import re
import time


class ApiError(Exception):
    pass


class RateLimited(ApiError):
    """TikTok said to slow down (HTTP 429, or one of drama_limit_codes)."""


def with_waits(call, minutes):
    """Run call(). Each time TikTok says slow down, wait the next number of
    minutes and run it again; out of waits = the RateLimited goes through."""
    for m in minutes:
        try:
            return call()
        except RateLimited as e:
            back = datetime.datetime.now() + datetime.timedelta(minutes=m)
            print(f"\n  TikTok said slow down ({e}). Waiting {m:g} min, trying again at "
                  f"{back:%H:%M} (Ctrl+C to stop)", flush=True)
            time.sleep(m * 60)
    return call()


USER_DRAMAS = "https://www.tiktok.com/api/drama/user/drama_list/"
EPISODES = "https://www.tiktok.com/api/drama/episode/item_list/"


class DramaApi:
    def __init__(self, settings, use_cookies=True, timeout=None, waits=(), stop_on_limit=False):
        """waits = minutes to wait after each refusal (none = give up at once).
        stop_on_limit = a refusal should end the run (see dramas.py), instead
        of carrying on with saved lists."""
        try:
            from curl_cffi import requests
        except ImportError:
            raise ApiError("curl_cffi isn't installed. It comes with "
                           'pip install "yt-dlp[default,curl-cffi]" (is your venv active?)')
        self.s = settings
        self.waits = list(waits)
        self.stop_on_limit = stop_on_limit
        self.timeout = timeout or settings.timeout
        self.session = requests.Session(impersonate=settings.drama_impersonate or "chrome")
        self.logged_in = False
        path = settings.cookies_path
        if use_cookies and os.path.isfile(path):
            jar = http.cookiejar.MozillaCookieJar(path)
            try:
                jar.load(ignore_discard=True, ignore_expires=True)
            except (OSError, http.cookiejar.LoadError) as e:
                raise ApiError(f"can't read {path}: {e}")
            for c in jar:
                if "tiktok.com" in c.domain:
                    self.session.cookies.set(c.name, c.value, domain=c.domain, path=c.path)
                    if c.name in ("sessionid", "sessionid_ss", "sid_tt"):
                        self.logged_in = True

    def _get(self, url, params):
        # Waiting happens per page, so pages already fetched aren't lost.
        return with_waits(lambda: self._get_once(url, params), self.waits)

    def _get_once(self, url, params):
        base = {"aid": "1988", "app_name": "tiktok_web", "device_platform": "web_pc",
                "region": "US", "language": "en"}
        base.update(params)
        try:
            r = self.session.get(url, params=base, timeout=self.timeout,
                                 headers={"Referer": "https://www.tiktok.com/"})
        except Exception as e:  # curl_cffi raises its own error types
            raise ApiError(f"connection failed: {e}")
        if r.status_code == 429:
            raise RateLimited("HTTP 429")
        if r.status_code != 200:
            raise ApiError(f"HTTP {r.status_code}")
        if not (r.text or "").strip():
            raise ApiError("empty reply (not logged in? check cookies.txt)")
        try:
            data = r.json()
        except ValueError:
            raise ApiError("reply wasn't JSON (TikTok may want the signed request after all)")
        code = data.get("statusCode", data.get("status_code", 0))
        if code:
            limited = str(code) in [str(c) for c in self.s.drama_limit_codes]
            raise (RateLimited if limited else ApiError)(
                f"TikTok status {code}: {data.get('status_msg') or data.get('statusMsg') or ''}".strip(": "))
        return data

    def _pages(self, url, params, key, count, pause=None):
        """Every entry under `key`, following the cursor until hasMore is false."""
        out, cursor, seen = [], "0", set()
        while True:
            data = self._get(url, dict(params, count=str(count), cursor=cursor))
            items = data.get(key) or []
            out += items
            nxt = str(data.get("cursor") or "")
            if not data.get("hasMore") or not items or not nxt or nxt in seen:
                return out
            seen.add(nxt)
            cursor = nxt
            if pause:
                pause()

    def profile(self, handle):
        return with_waits(lambda: self._profile_once(handle), self.waits)

    def _profile_once(self, handle):
        """{uid, handle, sec_uid, nickname} from a creator's profile page,
        which carries the secUid even when the account has no normal videos.
        Raises ApiError if the page doesn't have it."""
        handle = handle.strip().lstrip("@")
        try:
            r = self.session.get(f"https://www.tiktok.com/@{handle}", timeout=self.timeout,
                                 headers={"Referer": "https://www.tiktok.com/"})
        except Exception as e:
            raise ApiError(f"connection failed: {e}")
        if r.status_code == 429:
            raise RateLimited("profile page: HTTP 429")
        if r.status_code != 200:
            raise ApiError(f"profile page: HTTP {r.status_code}")
        page = r.text or ""
        user = None
        m = re.search(r'<script[^>]*id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
                      page, re.S)
        if m:
            try:
                data = json.loads(m.group(1))
                user = (data.get("__DEFAULT_SCOPE__", {}).get("webapp.user-detail", {})
                        .get("userInfo", {}).get("user"))
            except ValueError:
                user = None
        if user and user.get("secUid"):
            return {"uid": str(user.get("id") or ""), "handle": user.get("uniqueId") or handle,
                    "sec_uid": user["secUid"], "nickname": user.get("nickname")}
        # Page layout changed? Grab the first secUid that sits near this handle.
        for m in re.finditer(r'"secUid":"(MS4w[^"]+)"', page):
            near = page[max(0, m.start() - 600):m.end() + 600]
            if f'"uniqueId":"{handle}"'.lower() in near.lower():
                uid = re.search(r'"id":"(\d{5,20})"', near)
                return {"uid": uid.group(1) if uid else "", "handle": handle,
                        "sec_uid": m.group(1), "nickname": None}
        raise ApiError("profile page had no secUid (not logged in, or the account doesn't exist?)")

    def creator_series(self, sec_uid, pause=None):
        """[series dict] for one creator, as TikTok sends them."""
        return self._pages(USER_DRAMAS, {"aid": "1233", "secUid": sec_uid},
                           "dramaList", 20, pause)

    def episodes(self, drama_id, pause=None):
        """[episode item] for one series, as TikTok sends them."""
        return self._pages(EPISODES, {"dramaID": drama_id}, "itemList", 24, pause)


# ─── turning replies into catalog fields ───────────────────────────────

def series_fields(d):
    """What we keep about a series from a drama_list entry (no cover links:
    they expire)."""
    out = {
        "title": d.get("dramaName") or d.get("description"),
        "description": d.get("description") if d.get("description") != d.get("dramaName") else None,
        "episode_count": _int(d.get("numVideos")),
        "total_seconds": _int(d.get("totalDuration")),
        "views": _int(d.get("numWatched")),
        "limited_free": d.get("isLimitedFree"),
        "language": d.get("metadataLanguageCode"),
        "themes": [t.get("tagVal") for t in d.get("themes") or [] if t.get("tagVal")],
    }
    return {k: v for k, v in out.items() if v not in (None, "", [])}


def episode_fields(item):
    """(video id, number, fields, creator) from an item_list entry."""
    info = item.get("dramaInfo") or {}
    dv = info.get("DramaVideoData") or {}
    video = item.get("video") or {}
    author = item.get("author") or {}
    fields = {
        "number": _int(dv.get("EpisodeNumber")),
        "duration": _int(video.get("duration")),
        "title": item.get("desc"),
        "timestamp": _int(item.get("createTime")),
        "width": _int(video.get("width")),
        "height": _int(video.get("height")),
        "language": dv.get("LanguageCode"),
        "preview_type": dv.get("PreviewType"),  # meaning unclear; kept for later
    }
    creator = {"uid": author.get("id") or info.get("authorUID"),
               "handle": author.get("uniqueId"), "sec_uid": author.get("secUid"),
               "nickname": author.get("nickname")}
    series = series_fields(info)
    return (str(item.get("id") or video.get("id") or ""),
            {k: v for k, v in fields.items() if v not in (None, "")},
            {k: v for k, v in creator.items() if v}, series)


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None
