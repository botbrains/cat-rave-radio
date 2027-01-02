#!/usr/bin/env python3
"""
Cat Rave Radio for Sonos.

A private, home-network-only 24/7 live radio station built from a
The Cat Rave "Selector" filter URL, plus a Sonos Music API (SMAPI)
service so the station shows up as a service provider in the Sonos app.

Design notes
------------
* One shared "live" encoder: everybody who tunes in hears the same set
  at (roughly) the same point, like a real radio station. Sets play
  back-to-back in a weighted shuffle of the filtered catalogue and the
  whole pool repeats forever.
* Stdlib only. External tools: yt-dlp (resolve/play the YouTube audio)
  and ffmpeg (transcode to a Sonos-friendly MP3 stream).
* LAN-only by default: non-private client IPs are refused unless you
  explicitly turn that off in config.json. This is a personal station,
  not a public rebroadcast.
"""

from __future__ import annotations

import argparse
import collections
import gzip
import hashlib
import html
import io
import ipaddress
import json
import math
import os
import queue
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

APP_NAME = "Cat Rave Radio"
VERSION = "1.2.5"
STATION_ID = "catrave-live"
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_ID_IN_URL_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?[^#]*v=|embed/|shorts/|live/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)

DEFAULT_CONFIG = {
    "service_name": "Cat Rave Radio",
    "selector_url": "",
    "start_video_id": "",
    "host": "0.0.0.0",
    "port": 8765,
    "bitrate_kbps": 192,
    # "always" = the station clock runs 24/7 even with no listeners.
    # "on_demand" = only play while a Sonos (or other client) is tuned in.
    "idle_mode": "always",
    "idle_grace_seconds": 180,
    "catalogue_url": "https://thecatrave.com/selector-data.min.json",  # full catalogue (verified 2026-12-20)
    "catalogue_file": "",         # optional: local JSON catalogue (offline/testing)
    "catalogue_refresh_hours": 24,
    "data_dir": "data",
    "source_mode": "youtube",     # "youtube" or "tone" (local test tone, no network)
    "tone_seconds": 20,
    "yt_dlp_path": "yt-dlp",
    "ffmpeg_path": "ffmpeg",
    "youtube_cookies_file": "",   # optional, only if YouTube bot-checks your IP
    "lan_only": True,
    "stream_token": "",           # optional shared secret appended to the stream URL
    "public_base_url": "",        # optional override, e.g. http://192.168.1.50:8765
    "lan_base_url": "",           # LAN address speakers use for the stream,
                                  # e.g. http://192.168.1.50:8765 (needed when
                                  # SMAPI is exposed via a public tunnel)
    "smapi_token": "",            # secret path segment for a public SMAPI
                                  # endpoint: https://host/smapi/<token>
    "sonos_speakers": [],         # optional speaker IPs for direct play,
                                  # e.g. ["192.168.1.60"] (discovery also runs)
    "avoid_recent": 100,
}


# --------------------------------------------------------------------------
# Config + Selector filter parsing
# --------------------------------------------------------------------------

def load_config(path: str | None) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            user_cfg = json.load(fh)
        if not isinstance(user_cfg, dict):
            raise ValueError("config.json must contain a JSON object")
        cfg.update(user_cfg)
    return cfg


def parse_selector_url(url: str) -> dict:
    """Turn a Selector URL into a filter dict.

    Repeated parameters (genre=, skipChannel=, channel=) are preserved.
    The fragment (#PX96FoT8yW4) is the set that was playing when the
    link was copied; we use it as the opening set.
    """
    parsed = urllib.parse.urlparse(url or "")
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

    def first(name, default=""):
        vals = qs.get(name) or []
        return vals[0] if vals else default

    fragment = (parsed.fragment or "").strip()
    start = fragment if VIDEO_ID_RE.match(fragment) else ""
    return {
        "mode": (first("mode", "all") or "all").lower(),
        "genres": [g.strip().lower() for g in qs.get("genre", []) if g.strip()],
        "skip_channels": [c.strip() for c in qs.get("skipChannel", []) if c.strip()],
        "include_channels": [c.strip() for c in
                             (qs.get("channel", []) + qs.get("includeChannel", [])) if c.strip()],
        "year": first("year"),
        "min_year": first("minYear") or first("yearFrom"),
        "max_year": first("maxYear") or first("yearTo"),
        "length": first("length"),
        "start_video_id": start,
        "raw_params": {k: v for k, v in qs.items()},
    }


# --------------------------------------------------------------------------
# Catalogue record normalisation
# --------------------------------------------------------------------------

def _first(d: dict, names, default=None):
    for name in names:
        if name in d and d[name] not in (None, "", [], {}):
            return d[name]
    # case-insensitive fallback
    lowered = {str(k).lower(): v for k, v in d.items()}
    for name in names:
        v = lowered.get(name.lower())
        if v not in (None, "", [], {}):
            return v
    return default


def _parse_count(value) -> int:
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip().replace(",", "").replace(" ", "")
    m = re.match(r"^([\d.]+)\s*([KMB])?$", s, re.IGNORECASE)
    if not m:
        digits = re.sub(r"[^\d]", "", s)
        return int(digits) if digits else 0
    num = float(m.group(1))
    mult = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}.get((m.group(2) or "").upper(), 1)
    return int(num * mult)


def _parse_duration(value) -> int:
    """Seconds from an int, '1:02:03', '62:03' or ISO-8601 'PT1H2M3S'."""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip()
    if s.isdigit():
        return int(s)
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", s, re.IGNORECASE)
    if m:
        h, mi, sec = (int(x or 0) for x in m.groups())
        return h * 3600 + mi * 60 + sec
    m = re.match(r"^(?:(\d+)\s*h)?\s*(?:(\d+)\s*m(?:in)?)?\s*(?:(\d+)\s*s)?$",
                 s, re.IGNORECASE)
    if m and any(m.groups()):
        h, mi, sec = (int(x or 0) for x in m.groups())
        return h * 3600 + mi * 60 + sec
    parts = s.split(":")
    if all(p.isdigit() for p in parts) and 2 <= len(parts) <= 3:
        total = 0
        for p in parts:
            total = total * 60 + int(p)
        return total
    return 0


def _parse_year(value) -> int:
    if value is None:
        return 0
    if isinstance(value, (int, float)) and 1900 < value < 2100:
        return int(value)
    m = re.search(r"(19|20)\d{2}", str(value))
    return int(m.group(0)) if m else 0


def _as_str_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return [p.strip() for p in re.split(r"[,/|;]", value) if p.strip()]
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            if isinstance(item, dict):
                name = _first(item, ["name", "title", "label", "genre", "tag"])
                if name:
                    out.append(str(name).strip())
            elif item not in (None, ""):
                out.append(str(item).strip())
        return [x for x in out if x]
    return [str(value).strip()]


def normalize_record(raw) -> dict | None:
    """Best-effort conversion of one catalogue record to our set shape.

    Returns None when the record has no recognisable YouTube video ID,
    which is also how we tell real set records apart from the rest of
    whatever JSON the catalogue ships in.
    """
    if isinstance(raw, (list, tuple)):
        # Compact tuple rows: [video_id, title, channel, ...]
        if raw and isinstance(raw[0], str) and VIDEO_ID_RE.match(raw[0]):
            raw = {
                "id": raw[0],
                "title": raw[1] if len(raw) > 1 else "",
                "channel": raw[2] if len(raw) > 2 else "",
            }
        else:
            return None
    if not isinstance(raw, dict):
        return None

    video_id = ""
    for candidate in (
        _first(raw, ["videoId", "video_id", "youtubeId", "youtube_id", "ytId", "yt_id",
                     "vid", "v"]),
        _first(raw, ["id", "_id", "key"]),
        _first(raw, ["url", "link", "href", "youtubeUrl", "youtube_url", "watchUrl"]),
    ):
        if not candidate:
            continue
        candidate = str(candidate).strip()
        if VIDEO_ID_RE.match(candidate):
            video_id = candidate
            break
        m = YOUTUBE_ID_IN_URL_RE.search(candidate)
        if m:
            video_id = m.group(1)
            break
    if not video_id:
        return None

    channel = _first(raw, ["channel", "channelName", "channel_name", "author",
                           "uploader", "publisher", "source", "station", "ch", "c"])
    if isinstance(channel, dict):
        channel = _first(channel, ["name", "title", "channelName"])
    genres = _as_str_list(_first(raw, ["genres", "genre", "tags", "tag",
                                       "categories", "category", "styles", "style", "g"]))
    duration = _parse_duration(_first(raw, ["duration", "durationSeconds",
                                            "length", "lengthSeconds", "runtime",
                                            "dur", "d"]))
    if not duration:
        minutes = _first(raw, ["durationMinutes", "minutes", "mins"])
        if minutes:
            duration = _parse_count(minutes) * 60
    return {
        "video_id": video_id,
        # The Selector displays an artist/display name per set, which may
        # be all the catalogue stores (full title lives on YouTube).
        "title": str(_first(raw, ["title", "name", "setTitle", "videoTitle",
                                  "artist", "displayName", "a", "t"], "") or "").strip()
                 or f"DJ set {video_id}",
        "channel": str(channel or "").strip(),
        "genres": [g.lower() for g in genres],
        "views": _parse_count(_first(raw, ["views", "viewCount", "view_count",
                                           "playCount", "plays", "popularity", "vw"])),
        "likes": _parse_count(_first(raw, ["likes", "likeCount", "like_count",
                                           "rating", "l"])),
        "duration": duration,
        "year": _parse_year(_first(raw, ["year", "publishedAt", "published_at",
                                         "uploadDate", "uploadedAt", "date", "y"])),
    }


def decode_compact_catalogue(obj) -> list | None:
    """Decode the Selector's compact catalogue shape, or return None.

    Verified against the live site (2026-12-20): both the page's
    embedded ``sel-first`` preview and the full data file the page
    fetches (``/selector-data.min.json``, ~76,847 sets) use
    ``{"b": [channel, ...], "g": [genre, ...], "s": [row, ...]}``
    where each row is ``[video_id, title, channel_index, year,
    duration_seconds, views, likes, [genre_index, ...]]``. The genre
    list is sometimes omitted (7-element rows) and likes can be -1.
    Channel/genre are indexes into ``b``/``g`` — reading a row as a
    plain tuple turns the channel into "0", "1", ... and matches
    nothing, which is exactly the bug this decoder fixes.
    """
    if not isinstance(obj, dict):
        return None
    brands, genres, rows = obj.get("b"), obj.get("g"), obj.get("s")
    if not (isinstance(brands, list) and isinstance(genres, list)
            and isinstance(rows, list) and rows
            and all(isinstance(x, str) for x in brands)
            and all(isinstance(x, str) for x in genres)):
        return None
    records = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 7:
            continue
        video_id = str(row[0]).strip()
        if not VIDEO_ID_RE.match(video_id):
            continue
        channel_idx = row[2]
        genre_idxs = row[7] if len(row) > 7 and isinstance(row[7], (list, tuple)) else []
        records.append({
            "video_id": video_id,
            "title": str(row[1] or "").strip() or f"DJ set {video_id}",
            "channel": (brands[channel_idx]
                        if isinstance(channel_idx, int)
                        and 0 <= channel_idx < len(brands) else ""),
            "genres": [genres[i].lower() for i in genre_idxs
                       if isinstance(i, int) and 0 <= i < len(genres)],
            "views": _parse_count(row[5]),
            "likes": max(0, _parse_count(row[6])),
            "duration": _parse_duration(row[4]),
            "year": _parse_year(row[3]),
        })
    return records or None


def extract_records(obj, _depth=0) -> list:
    """Recursively pull every recognisable set record out of parsed JSON."""
    compact = decode_compact_catalogue(obj)
    if compact is not None:
        return compact
    found = []
    if _depth > 12:
        return found
    rec = normalize_record(obj)
    if rec:
        found.append(rec)
    if isinstance(obj, dict):
        for value in obj.values():
            if isinstance(value, (dict, list)):
                found.extend(extract_records(value, _depth + 1))
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                found.extend(extract_records(item, _depth + 1))
    return found


def dedupe_records(records) -> list:
    by_id = {}
    for rec in records:
        existing = by_id.get(rec["video_id"])
        if existing is None:
            by_id[rec["video_id"]] = rec
        else:
            # Keep whichever copy knows more (genres/views/channel/...).
            score = lambda r: sum(bool(r[k]) for k in
                                  ("title", "channel", "genres", "views", "duration", "year"))
            if score(rec) > score(existing):
                by_id[rec["video_id"]] = rec
    return list(by_id.values())


# --------------------------------------------------------------------------
# Catalogue fetching / discovery / caching
# --------------------------------------------------------------------------

def fetch_text(url: str, timeout=30, max_bytes=80_000_000) -> str:
    req = urllib.request.Request(url, headers={
        # Browser-shaped headers: the site sits behind Cloudflare, which
        # 403s some non-browser agents (observed from the NAS 2026-12-20).
        "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                       "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                       "Version/17.4 Safari/605.1.15"),
        "Accept-Encoding": "gzip",
        "Accept": "application/json,text/javascript,text/html,*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://thecatrave.com/selector",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError(f"{url} is larger than {max_bytes} bytes; refusing")
        if resp.headers.get("Content-Encoding") == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
    return raw.decode("utf-8", errors="replace")


def _records_from_text(text: str) -> list:
    """Parse JSON, or JSON embedded in a JS/HTML file, into set records.

    The Selector has no documented API and its catalogue may be embedded
    inline in the page or in a script asset, so this tries, in order:
    whole-file JSON, then every JSON array/object literal that follows
    an assignment/return/fetch-style position (raw_decode stops at the
    end of that one value, ignoring trailing code).
    """
    text = text.strip()
    try:
        return dedupe_records(extract_records(json.loads(text)))
    except Exception:
        pass
    best: list = []
    # Embedded JSON blocks, e.g. the Selector page's sel-first preview:
    # <script type="application/json" id="sel-first">{...}</script>
    for block in re.findall(
            r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>',
            text, re.IGNORECASE | re.DOTALL):
        try:
            records = dedupe_records(extract_records(json.loads(block)))
        except Exception:
            continue
        if len(records) > len(best):
            best = records
    decoder = json.JSONDecoder()
    starts = [m.start(1) for m in
              re.finditer(r"(?:=|:|return|\(|,)\s*(\[|\{)", text)]
    for start in starts[:400]:
        try:
            value, _end = decoder.raw_decode(text, start)
        except Exception:
            continue
        records = dedupe_records(extract_records(value))
        if len(records) > len(best):
            best = records
            if len(best) >= 20000:
                break
    return best


def _candidate_urls(base_url: str, text: str) -> list:
    urls = []
    for m in re.finditer(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", text, re.IGNORECASE):
        urls.append(urllib.parse.urljoin(base_url, m.group(1)))
    for m in re.finditer(
            r"""["'`]([^"'`\s]+\.(?:json|js|ndjson|json\.gz)(?:\?[^"'`]*)?)["'`]""", text):
        urls.append(urllib.parse.urljoin(base_url, m.group(1)))
    # fetch("/some/path") style references, whatever the extension.
    # These are how the page itself loads its data (the Selector runtime
    # fetches /selector-data.min.json), so they always qualify.
    fetch_urls = [urllib.parse.urljoin(base_url, m.group(1))
                  for m in re.finditer(r"""fetch\(\s*["'`]([^"'`]+)["'`]""", text)]
    urls.extend(fetch_urls)
    # Only same-host data/script files, JSON first, catalogue-ish names
    # first. (Matching catalogue-ish *words* in the path used to flood
    # the queue with /selector?genre=... page links; extension or an
    # explicit fetch() reference is the real signal.)
    base_host = urllib.parse.urlparse(base_url).netloc
    seen, out = set(), []
    for u in urls:
        p = urllib.parse.urlparse(u)
        if p.netloc != base_host or u in seen:
            continue
        path_q = p.path + ("?" + p.query if p.query else "")
        if not (re.search(r"\.(json|js|ndjson|json\.gz)(\?|$)", path_q)
                or u in fetch_urls):
            continue
        seen.add(u)
        out.append(u)

    def rank(u):
        low = u.lower()
        score = 0
        if ".json" in low:
            score -= 10
        for word in ("catalog", "sets", "videos", "data", "selector", "library", "index"):
            if word in low:
                score -= 3
        return score

    return sorted(out, key=rank)


def discover_catalogue(selector_url: str, log=print) -> tuple:
    """Find the Selector's catalogue data by following its own page assets.

    The Selector has no documented API; its page loads its catalogue in
    the browser. We read the same public files the page itself reads,
    at most a few times a day, and cache the result. If the site ever
    publishes a real API, set catalogue_url in config.json instead.
    """
    page_url = selector_url.split("#")[0] or "https://thecatrave.com/selector"
    log(f"[catalogue] reading Selector page {page_url}")
    page = fetch_text(page_url)
    direct = _records_from_text(page)
    # The page embeds a few hundred records (704 observed 2026-12-20) but
    # the full catalogue (~76k sets) loads from an asset/API. Never stop
    # at the embedded subset unless it is plausibly the whole catalogue.
    if len(direct) >= 20000:
        return direct, page_url

    queue_urls = _candidate_urls(page_url, page)
    tried = set()
    best, best_url = direct, page_url
    while queue_urls and len(tried) < 30:
        url = queue_urls.pop(0)
        if url in tried:
            continue
        tried.add(url)
        try:
            log(f"[catalogue] trying {url}")
            text = fetch_text(url)
        except Exception as exc:
            log(f"[catalogue]   fetch failed: {exc}")
            continue
        records = _records_from_text(text)
        log(f"[catalogue]   {len(records)} set records")
        if len(records) > len(best):
            best, best_url = records, url
            if len(best) >= 20000:
                break
        # Scripts may point at the real data file; try those next,
        # ahead of whatever else was queued from the page.
        extras = [extra for extra in _candidate_urls(url, text)
                  if extra not in tried and extra not in queue_urls]
        queue_urls = extras + queue_urls
    if not best:
        raise RuntimeError(
            "Could not find set records in the Selector page or its assets. "
            "The site layout may have changed; set catalogue_url or "
            "catalogue_file in config.json.")
    return best, best_url


class Catalogue:
    def __init__(self, cfg: dict, filt: dict, log=print):
        self.cfg = cfg
        self.filt = filt
        self.log = log
        self.lock = threading.Lock()
        self.all_sets: list = []
        self.pool: list = []
        self.source = ""
        self.fetched_at = 0.0
        self.error = ""
        data_dir = Path(cfg.get("data_dir") or "data")
        if not data_dir.is_absolute():
            data_dir = Path(__file__).resolve().parent / data_dir
        data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_path = data_dir / "catalogue-cache.json"

    # -- loading ---------------------------------------------------------
    def _apply(self, records, source, fetched_at):
        pool = filter_sets(records, self.filt)
        with self.lock:
            self.all_sets = records
            self.pool = pool
            self.source = source
            self.fetched_at = fetched_at
            self.error = ""
        self.log(f"[catalogue] {len(records)} sets total, {len(pool)} match your filter "
                 f"(source: {source})")
        return pool

    def load_cache(self) -> bool:
        try:
            with open(self.cache_path, "r", encoding="utf-8") as fh:
                cached = json.load(fh)
            # Cache rows are already in our normalized shape; trust them as-is.
            records = [r for r in cached["sets"] if r.get("video_id")]
            if records:
                self._apply(records, cached.get("source", "cache"),
                            float(cached.get("fetched_at", 0)))
                return True
        except Exception:
            pass
        return False

    def refresh(self, force=False) -> bool:
        refresh_after = float(self.cfg.get("catalogue_refresh_hours", 12)) * 3600
        if not force and self.all_sets and (time.time() - self.fetched_at) < refresh_after:
            return True
        try:
            if self.cfg.get("catalogue_file"):
                path = Path(self.cfg["catalogue_file"])
                if not path.is_absolute():
                    path = Path(__file__).resolve().parent / path
                records = _records_from_text(path.read_text(encoding="utf-8"))
                source = str(path)
            elif self.cfg.get("catalogue_url"):
                records = _records_from_text(fetch_text(self.cfg["catalogue_url"]))
                source = self.cfg["catalogue_url"]
            else:
                records, source = discover_catalogue(self.cfg.get("selector_url", ""), self.log)
            if not records:
                raise RuntimeError("catalogue source returned no set records")
            self._apply(records, source, time.time())
            try:
                tmp = self.cache_path.with_suffix(".tmp")
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump({"source": source, "fetched_at": self.fetched_at,
                               "sets": self.all_sets}, fh)
                tmp.replace(self.cache_path)
            except Exception as exc:
                self.log(f"[catalogue] cache write failed: {exc}")
            return True
        except Exception as exc:
            self.error = str(exc)
            self.log(f"[catalogue] refresh failed: {exc}")
            if not self.all_sets:
                self.load_cache()
            return bool(self.all_sets)

    def pool_snapshot(self) -> list:
        with self.lock:
            return list(self.pool)

    def summary(self) -> dict:
        with self.lock:
            channels = sorted({s["channel"] for s in self.pool if s.get("channel")})
            return {
                "total_sets": len(self.all_sets),
                "matching_sets": len(self.pool),
                "matching_channels": channels,
                "source": self.source,
                "fetched_at": self.fetched_at,
                "error": self.error,
            }


# --------------------------------------------------------------------------
# Filtering + weighted shuffle ("on repeat")
# --------------------------------------------------------------------------

def filter_sets(sets, filt: dict) -> list:
    genres = set(filt.get("genres") or [])
    skip = {c.lower() for c in filt.get("skip_channels") or []}
    include = {c.lower() for c in filt.get("include_channels") or []}

    def year_ok(s):
        year = s.get("year") or 0
        if filt.get("year") and str(year) != str(filt["year"]):
            return False
        if filt.get("min_year") and year and year < int(filt["min_year"]):
            return False
        if filt.get("max_year") and year and year > int(filt["max_year"]):
            return False
        return True

    def length_ok(s):
        length = (filt.get("length") or "").lower()
        dur = s.get("duration") or 0
        if not length or not dur:
            return True
        if length in ("short", "under45", "<45"):
            return dur < 45 * 60
        if length in ("medium", "45-75"):
            return 45 * 60 <= dur <= 75 * 60
        if length in ("long", "over75", ">75"):
            return dur > 75 * 60
        return True

    out = []
    for s in sets:
        channel = (s.get("channel") or "").lower()
        if channel and channel in skip:
            continue
        if include and channel not in include:
            continue
        if genres:
            # Multiple genre tags on the Selector mean "any of these".
            # Untagged sets cannot match a genre filter.
            if not (set(s.get("genres") or []) & genres):
                continue
        if not year_ok(s) or not length_ok(s):
            continue
        out.append(s)

    if (filt.get("mode") or "").lower() == "popular" and out:
        # Verified against the live Selector (2026-12-16): Popular keeps
        # the top ceil(10%) of the genre/channel-filtered pool, then
        # picks from that pool. E.g. this filter: 22,604 -> 2,261.
        # "Most-watched" points to views as the ranking key; likes break
        # ties. (Exact score inside the site is unconfirmed.)
        ranked = sorted(out, key=lambda s: (s.get("views") or 0,
                                            s.get("likes") or 0),
                        reverse=True)
        keep = max(1, math.ceil(len(ranked) / 10))
        out = ranked[:keep]
    return out


def mode_weight(mode: str, s: dict) -> float:
    views = max(0, s.get("views") or 0)
    likes = max(0, s.get("likes") or 0)
    if mode == "popular":
        # The top-decile cut already happened in filter_sets(); picks
        # inside that pool are uniform, matching the Selector's
        # observed behaviour as closely as can be verified.
        return 1.0
    if mode in ("hidden", "hidden-gems", "gems"):
        return (1.0 + likes) / (1.0 + math.log10(views + 100) ** 2)
    if mode == "niche":
        return 1.0 / (1.0 + math.log10(views + 100))
    return 1.0


class Selector:
    """Weighted shuffle of the whole filtered pool, repeating forever."""

    def __init__(self, catalogue: Catalogue, filt: dict, cfg: dict, log=print):
        self.catalogue = catalogue
        self.filt = filt
        self.cfg = cfg
        self.log = log
        self.lock = threading.Lock()
        self.queue: collections.deque = collections.deque()
        self.recent: collections.deque = collections.deque(
            maxlen=max(0, int(cfg.get("avoid_recent", 100))))
        self.failed: set = set()
        self.cycle = 0
        self._started = False

    def _rebuild(self):
        pool = [s for s in self.catalogue.pool_snapshot()
                if s["video_id"] not in self.failed]
        if not pool:
            pool = self.catalogue.pool_snapshot()
            self.failed.clear()
        if not pool:
            start = self.cfg.get("start_video_id") or self.filt.get("start_video_id")
            if start:
                pool = [{"video_id": start, "title": "DJ set (from your link)",
                         "channel": "", "genres": [], "views": 0, "likes": 0,
                         "duration": 0, "year": 0}]
            else:
                return False
        rng = random.Random()
        mode = self.filt.get("mode", "all")
        # Efraimidis-Spirakis weighted shuffle: key = u^(1/weight)
        keyed = []
        recent_ids = set(self.recent)
        for s in pool:
            w = max(1e-9, mode_weight(mode, s))
            if s["video_id"] in recent_ids:
                w *= 0.02  # played recently: possible, but unlikely, next cycle
            keyed.append((rng.random() ** (1.0 / w), s))
        keyed.sort(key=lambda kv: kv[0], reverse=True)
        ordered = [s for _, s in keyed]
        if not self._started:
            start = self.cfg.get("start_video_id") or self.filt.get("start_video_id")
            for i, s in enumerate(ordered):
                if s["video_id"] == start:
                    ordered.insert(0, ordered.pop(i))
                    break
            self._started = True
        elif self.recent and len(ordered) > 1 and ordered[0]["video_id"] == self.recent[-1]:
            ordered[0], ordered[1] = ordered[1], ordered[0]
        self.queue = collections.deque(ordered)
        self.cycle += 1
        self.log(f"[selector] cycle {self.cycle}: {len(ordered)} sets queued "
                 f"(mode={mode})")
        return True

    def next_set(self) -> dict | None:
        with self.lock:
            if not self.queue and not self._rebuild():
                return None
            s = self.queue.popleft()
            self.recent.append(s["video_id"])
            return s

    def peek_next(self) -> dict | None:
        with self.lock:
            return self.queue[0] if self.queue else None

    def mark_failed(self, video_id: str):
        with self.lock:
            self.failed.add(video_id)
            self.queue = collections.deque(
                s for s in self.queue if s["video_id"] != video_id)


# --------------------------------------------------------------------------
# Live broadcaster (one encoder, many listeners)
# --------------------------------------------------------------------------

class Broadcaster:
    def __init__(self, ring_bytes=1_500_000, prebuffer_bytes=131_072):
        self.lock = threading.Lock()
        self.subscribers: dict = {}
        self.ring: collections.deque = collections.deque()
        self.ring_bytes = 0
        self.ring_max = ring_bytes
        self.prebuffer = prebuffer_bytes
        self._next_id = 0
        self.bytes_sent_total = 0

    def subscribe(self):
        q: queue.Queue = queue.Queue(maxsize=600)
        with self.lock:
            self._next_id += 1
            sid = self._next_id
            self.subscribers[sid] = q
            # Instant-on: hand the new listener the last few seconds.
            sent = 0
            for chunk in reversed(self.ring):
                if sent >= self.prebuffer:
                    break
                sent += len(chunk)
            backlog = []
            total = 0
            for chunk in reversed(self.ring):
                backlog.append(chunk)
                total += len(chunk)
                if total >= self.prebuffer:
                    break
            for chunk in reversed(backlog):
                try:
                    q.put_nowait(chunk)
                except queue.Full:
                    break
        return sid, q

    def unsubscribe(self, sid):
        with self.lock:
            self.subscribers.pop(sid, None)

    def listener_count(self) -> int:
        with self.lock:
            return len(self.subscribers)

    def publish(self, chunk: bytes):
        if not chunk:
            return
        with self.lock:
            self.ring.append(chunk)
            self.ring_bytes += len(chunk)
            while self.ring_bytes > self.ring_max and self.ring:
                self.ring_bytes -= len(self.ring.popleft())
            self.bytes_sent_total += len(chunk)
            subs = list(self.subscribers.values())
        for q in subs:
            try:
                q.put_nowait(chunk)
            except queue.Full:
                # Slow listener: drop its oldest audio, keep it live.
                try:
                    q.get_nowait()
                    q.put_nowait(chunk)
                except Exception:
                    pass


class Station:
    """Owns the producer thread: set after set, forever."""

    def __init__(self, cfg: dict, catalogue: Catalogue, selector: Selector, log=print):
        self.cfg = cfg
        self.catalogue = catalogue
        self.selector = selector
        self.log = log
        self.broadcaster = Broadcaster()
        self.lock = threading.Lock()
        self.now: dict | None = None
        self.now_started_at = 0.0
        self.history: collections.deque = collections.deque(maxlen=50)
        self.skip_event = threading.Event()
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self._procs: list = []
        self.last_error = ""

    # -- lifecycle -------------------------------------------------------
    def start(self):
        self.thread = threading.Thread(target=self._run, name="station", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.skip_event.set()
        self._kill_procs()

    def skip(self):
        self.log("[station] skip requested")
        self.skip_event.set()
        self._kill_procs()

    def _kill_procs(self):
        for proc in list(self._procs):
            try:
                if proc.poll() is None:
                    proc.terminate()
            except Exception:
                pass

    # -- status ----------------------------------------------------------
    def status(self) -> dict:
        with self.lock:
            now = dict(self.now) if self.now else None
            started = self.now_started_at
            history = list(self.history)
        nxt = self.selector.peek_next()
        return {
            "service": self.cfg.get("service_name", APP_NAME),
            "now_playing": now,
            "now_started_at": started,
            "now_elapsed_seconds": int(time.time() - started) if started else 0,
            "up_next": nxt,
            "listeners": self.broadcaster.listener_count(),
            "idle_mode": self.cfg.get("idle_mode"),
            "history": history[-10:],
            "last_error": self.last_error,
            "catalogue": self.catalogue.summary(),
        }

    def stream_title(self) -> str:
        with self.lock:
            now = self.now
        if not now:
            return self.cfg.get("service_name", APP_NAME)
        bits = [now.get("title") or "DJ set"]
        if now.get("channel"):
            bits.append(now["channel"])
        return " — ".join(bits)

    # -- producer --------------------------------------------------------
    def _run(self):
        # Load the catalogue first (cache makes restarts instant).
        if not self.catalogue.pool_snapshot():
            self.catalogue.load_cache()
        if not self.catalogue.pool_snapshot():
            self.catalogue.refresh(force=True)
        last_refresh = time.time()
        consecutive_failures = 0

        while not self.stop_event.is_set():
            refresh_after = float(self.cfg.get("catalogue_refresh_hours", 12)) * 3600
            if time.time() - last_refresh > refresh_after:
                last_refresh = time.time()
                threading.Thread(target=self.catalogue.refresh, daemon=True).start()

            if (self.cfg.get("idle_mode") == "on_demand"
                    and self.broadcaster.listener_count() == 0):
                self._set_now(None)
                self.stop_event.wait(2)
                continue

            current = self.selector.next_set()
            if current is None:
                self.last_error = "No sets match the filter yet; retrying catalogue."
                self.log("[station] empty pool; refreshing catalogue and waiting")
                self.catalogue.refresh(force=True)
                # Back off hard: retrying every few seconds can trip the
                # site's rate limiting and turn a blip into a 403 block.
                self._play_silence(120)
                continue

            self.skip_event.clear()
            self._set_now(current)
            self.log(f"[station] ▶ {current.get('title')} "
                     f"[{current.get('channel') or 'unknown channel'}] "
                     f"({current['video_id']})")
            started = time.time()
            ok = self._play_set(current)
            elapsed = time.time() - started
            with self.lock:
                self.history.append({**current, "played_at": started,
                                     "played_seconds": int(elapsed)})
            if self.stop_event.is_set():
                break
            if self.skip_event.is_set():
                consecutive_failures = 0
                continue
            if not ok or elapsed < 20:
                consecutive_failures += 1
                self.selector.mark_failed(current["video_id"])
                self.log(f"[station] set failed/short ({elapsed:.0f}s); "
                         f"failure {consecutive_failures} in a row")
                if consecutive_failures >= 5:
                    self.last_error = ("Several sets failed in a row. Check yt-dlp "
                                       "is installed and up to date (brew upgrade yt-dlp).")
                    self._play_silence(30)
                    consecutive_failures = 0
                else:
                    self._play_silence(2)
            else:
                consecutive_failures = 0
                self.last_error = ""

    def _set_now(self, current):
        with self.lock:
            self.now = current
            self.now_started_at = time.time() if current else 0.0

    def _ffmpeg_out_args(self):
        return ["-vn", "-ac", "2", "-ar", "44100",
                "-codec:a", "libmp3lame",
                "-b:a", f"{int(self.cfg.get('bitrate_kbps', 192))}k",
                "-f", "mp3", "pipe:1"]

    def _pump(self, proc, started) -> bool:
        """Read MP3 from ffmpeg and broadcast it in real time."""
        idle_since = None
        try:
            while not self.stop_event.is_set() and not self.skip_event.is_set():
                chunk = proc.stdout.read(8192)
                if not chunk:
                    break
                self.broadcaster.publish(chunk)
                if self.cfg.get("idle_mode") == "on_demand":
                    if self.broadcaster.listener_count() == 0:
                        idle_since = idle_since or time.time()
                        if time.time() - idle_since > float(
                                self.cfg.get("idle_grace_seconds", 180)):
                            self.log("[station] no listeners; pausing (on_demand)")
                            self._kill_procs()
                            break
                    else:
                        idle_since = None
        except Exception as exc:
            self.log(f"[station] pump error: {exc}")
        finally:
            self._kill_procs()
            for p in self._procs:
                try:
                    p.wait(timeout=5)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
                try:
                    if p.stdout:
                        p.stdout.close()
                except Exception:
                    pass
            self._procs = []
        return (time.time() - started) >= 20

    def _play_set(self, current: dict) -> bool:
        ffmpeg = self.cfg.get("ffmpeg_path", "ffmpeg")
        if self.cfg.get("source_mode") == "tone":
            seconds = float(self.cfg.get("tone_seconds", 20))
            freq = 220 + (abs(hash(current["video_id"])) % 440)
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-re",
                   "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}",
                   "-af", "volume=0.15"] + self._ffmpeg_out_args()
            return self._run_ffmpeg(cmd)

        yt_dlp = self.cfg.get("yt_dlp_path", "yt-dlp")
        url = f"https://www.youtube.com/watch?v={current['video_id']}"
        yt_cmd = [yt_dlp, "--no-playlist", "--quiet", "--no-warnings",
                  "-f", "bestaudio[ext=m4a]/bestaudio/best", "-o", "-", url]
        if self.cfg.get("youtube_cookies_file"):
            yt_cmd[1:1] = ["--cookies", self.cfg["youtube_cookies_file"]]
        ff_cmd = [ffmpeg, "-hide_banner", "-loglevel", "error",
                  "-re", "-i", "pipe:0",
                  "-af", "aresample=44100,dynaudnorm=f=150:g=15,alimiter=limit=0.95",
                  ] + self._ffmpeg_out_args()
        started = time.time()
        try:
            yt = subprocess.Popen(yt_cmd, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL)
            ff = subprocess.Popen(ff_cmd, stdin=yt.stdout,
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL)
            if yt.stdout:
                yt.stdout.close()
        except FileNotFoundError as exc:
            self.last_error = f"Missing tool: {exc.filename}. Install ffmpeg and yt-dlp."
            self.log(f"[station] {self.last_error}")
            return False
        self._procs = [yt, ff]
        return self._pump(ff, started)

    def _run_ffmpeg(self, cmd) -> bool:
        started = time.time()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
        except FileNotFoundError as exc:
            self.last_error = f"Missing tool: {exc.filename}. Install ffmpeg."
            self.log(f"[station] {self.last_error}")
            return False
        self._procs = [proc]
        return self._pump(proc, started)

    def _play_silence(self, seconds: float):
        if self.stop_event.is_set():
            return
        ffmpeg = self.cfg.get("ffmpeg_path", "ffmpeg")
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error",
               "-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate=44100",
               "-t", str(seconds)] + self._ffmpeg_out_args()
        # Silence is not paced by -re on a lavfi source reliably across
        # builds, so pace it ourselves by chunk timing in _pump_silence.
        started = time.time()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            self.stop_event.wait(seconds)
            return
        self._procs = [proc]
        bytes_per_sec = int(self.cfg.get("bitrate_kbps", 192)) * 1000 // 8
        sent = 0
        try:
            while not self.stop_event.is_set():
                chunk = proc.stdout.read(8192)
                if not chunk:
                    break
                self.broadcaster.publish(chunk)
                sent += len(chunk)
                target = started + sent / max(1, bytes_per_sec)
                delay = target - time.time()
                if delay > 0:
                    self.stop_event.wait(min(delay, 0.5))
        finally:
            self._kill_procs()
            self._procs = []


# --------------------------------------------------------------------------
# Sonos Music API (SMAPI) — the "service provider" in the Sonos app
# --------------------------------------------------------------------------

SMAPI_NS = "http://www.sonos.com/Services/1.1"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag.rsplit(":", 1)[-1]


def parse_soap(body: bytes) -> tuple:
    """Return (method, params) from a SOAP request body."""
    root = ET.fromstring(body)
    for elem in root.iter():
        if _local(elem.tag) == "Body":
            for child in elem:
                params = {}
                for sub in child:
                    params[_local(sub.tag)] = (sub.text or "").strip()
                return _local(child.tag), params
    raise ValueError("no SOAP Body found")


def soap_response(method: str, inner_xml: str) -> bytes:
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        f'xmlns:ns="{SMAPI_NS}"><s:Body>'
        f"<ns:{method}Response><ns:{method}Result>{inner_xml}"
        f"</ns:{method}Result></ns:{method}Response>"
        "</s:Body></s:Envelope>"
    )
    return xml.encode("utf-8")


def soap_fault(message: str) -> bytes:
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
        "<s:Body><s:Fault><faultcode>s:Client</faultcode>"
        f"<faultstring>{xml_escape(message)}</faultstring>"
        "</s:Fault></s:Body></s:Envelope>"
    )
    return xml.encode("utf-8")


class SmapiService:
    def __init__(self, cfg: dict, station: Station):
        self.cfg = cfg
        self.station = station
        # Last SMAPI calls, exposed on /now.json (LAN only) so Sonos
        # browse behaviour can be debugged without container logs.
        self.recent = collections.deque(maxlen=50)

    def stream_url(self, base_url: str) -> str:
        # When SMAPI is reached through a public tunnel (Sonos S2 sandbox),
        # the audio itself should still come straight from the NAS on the
        # LAN: the speaker fetches this URL, not Sonos's cloud.
        base = (self.cfg.get("lan_base_url") or base_url).rstrip("/")
        url = f"{base}/stream.mp3"
        token = self.cfg.get("stream_token") or ""
        if token:
            url += "?token=" + urllib.parse.quote(token)
        return url

    def _art_url(self, base_url: str) -> str:
        now = self.station.status()["now_playing"]
        if now and now.get("video_id"):
            return f"https://i.ytimg.com/vi/{now['video_id']}/hqdefault.jpg"
        return f"{base_url}/logo.png"

    def station_metadata_xml(self, base_url: str) -> str:
        status = self.station.status()
        now = status["now_playing"] or {}
        name = self.cfg.get("service_name", APP_NAME)
        # Sonos caps currentShow/currentHost at string(64); some set
        # titles in the catalogue run longer, so truncate rather than
        # send an out-of-spec value a strict parser could reject.
        current_show = (now.get("title") or
                        "Live DJ sets, back to back")[:64]
        current_host = (now.get("channel") or
                        "The Cat Rave Selector")[:64]
        # Element order follows the SMAPI docs examples exactly
        # (id, itemType, title, mimeType, streamMetadata): Sonos
        # browsed fine with title before itemType, but tapping play
        # only triggered getExtendedMetadata and then "Something
        # went wrong" -- getMediaURI was never requested
        # (observed 2026-12-22). Strict parsers care about order.
        return (
            "<ns:mediaMetadata>"
            f"<ns:id>{STATION_ID}</ns:id>"
            "<ns:itemType>stream</ns:itemType>"
            f"<ns:title>{xml_escape(name)} — Live</ns:title>"
            "<ns:mimeType>audio/mp3</ns:mimeType>"
            "<ns:streamMetadata>"
            f"<ns:currentHost>{xml_escape(str(current_host))}</ns:currentHost>"
            f"<ns:currentShow>{xml_escape(str(current_show))}</ns:currentShow>"
            f"<ns:bitrate>{int(self.cfg.get('bitrate_kbps', 192))}</ns:bitrate>"
            f"<ns:logo>{xml_escape(self._art_url(base_url))}</ns:logo>"
            "<ns:isEphemeral>false</ns:isEphemeral>"
            "</ns:streamMetadata>"
            "</ns:mediaMetadata>"
        )

    def handle(self, method: str, params: dict, base_url: str) -> bytes:
        name = self.cfg.get("service_name", APP_NAME)
        self.recent.append({
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "method": method, "params": dict(params)})
        if method in ("getMetadata", "search"):
            # Single-station service: every browse/search container Sonos
            # asks about (root, the portal search categories such as
            # "stations"/"all", or any other id) contains the one live
            # stream. Returning count=0 for a non-root id made the app
            # show "No content items available" even though the service
            # added successfully (observed 2026-12-21 after the Funnel
            # rename to your-nas; the real cause was stale Funnel
            # config, fixed 2026-12-22 by serve reset + re-applying
            # Funnel under the new name).
            items = self.station_metadata_xml(base_url)
            count = 1
            inner = (f"<ns:index>0</ns:index><ns:count>{count}</ns:count>"
                     f"<ns:total>{count}</ns:total>" + items)
            return soap_response(method, inner)

        if method == "getMediaURI":
            # getMediaURI's result is the URI string itself.
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                f'xmlns:ns="{SMAPI_NS}"><s:Body>'
                "<ns:getMediaURIResponse><ns:getMediaURIResult>"
                f"{xml_escape(self.stream_url(base_url))}"
                "</ns:getMediaURIResult></ns:getMediaURIResponse>"
                "</s:Body></s:Envelope>"
            )
            return xml.encode("utf-8")

        if method == "getMediaMetadata":
            # Sonos expects the mediaMetadata fields directly inside
            # getMediaMetadataResult (docs sample), not nested in a
            # <mediaMetadata> element -- that extra layer made the app
            # reject the service even though every POST returned 200.
            inner = self.station_metadata_xml(base_url)
            inner = inner.removeprefix("<ns:mediaMetadata>").removesuffix(
                "</ns:mediaMetadata>")
            return soap_response(method, inner)

        if method == "getExtendedMetadata":
            return soap_response(method, self.station_metadata_xml(base_url))

        if method == "getExtendedMetadataText":
            status = self.station.status()
            now = status["now_playing"] or {}
            text = (f"{name}: a private 24/7 station playing DJ sets from your "
                    f"The Cat Rave Selector filter, back to back. "
                    f"Now playing: {now.get('title', '—')} "
                    f"({now.get('channel', '—')}). "
                    f"{status['catalogue']['matching_sets']} sets match the filter.")
            return soap_response(method, xml_escape(text))

        if method == "getLastUpdate":
            now = self.station.status()["now_playing"] or {}
            catalog = hashlib.sha1(
                f"{now.get('video_id','')}|{self.station.catalogue.fetched_at}"
                .encode()).hexdigest()[:16]
            inner = (f"<ns:catalog>{catalog}</ns:catalog>"
                     "<ns:favorites>1</ns:favorites>"
                     "<ns:pollInterval>30</ns:pollInterval>")
            return soap_response(method, inner)

        if method == "getSessionId":
            return soap_response(method, "<ns:sessionId>anonymous</ns:sessionId>")

        if method in ("rateItem", "createItem", "deleteItem", "renameItem",
                      "addToContainer", "removeFromContainer", "reorderContainer",
                      "reportPlaySeconds", "reportPlayStatus", "setPlayedSeconds",
                      "getContentKey", "getDeviceLinkCode", "getAppLink",
                      "getUserInfo", "getStreamingMetadata",
                      "reportAccountAction"):
            # Valid-but-unsupported calls get a valid empty success so the
            # Sonos app never errors out on this service.
            return soap_response(method, "")

        return soap_fault(f"Unsupported SMAPI method: {method}")


# --------------------------------------------------------------------------
# HTTP server: stream, status page, SMAPI endpoint
# --------------------------------------------------------------------------

def lan_ip() -> str:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except Exception:
        return "127.0.0.1"


_LAN_NETWORKS = [ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",      # RFC1918 LAN
    "127.0.0.0/8", "169.254.0.0/16",                      # loopback/link-local
    "100.64.0.0/10",                                      # CGNAT / Tailscale
    "::1/128", "fc00::/7", "fe80::/10",                   # IPv6 equivalents
)]


def is_private_ip(ip_str: str) -> bool:
    # Explicit LAN ranges: ipaddress.is_private also covers documentation
    # ranges (203.0.113.0/24 etc.), which must not count as "on my LAN".
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(ip.version == net.version and ip in net for net in _LAN_NETWORKS)


STRINGS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<StringTable>
  <String id="AppName"><value xml:lang="en-US">Cat Rave Radio</value></String>
</StringTable>
"""

PRESENTATION_MAP_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Presentation>
  <PresentationMap type="DisplayType">
    <DisplayType id="list"><DisplayMode>LIST</DisplayMode></DisplayType>
  </PresentationMap>
</Presentation>
"""


def make_handler(cfg, station: Station, smapi: SmapiService, filt: dict):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"CatRaveSonos/{VERSION}"
        protocol_version = "HTTP/1.1"

        # -- helpers -----------------------------------------------------
        def log_message(self, fmt, *args):
            sys.stderr.write("[http] %s - %s\n" % (self.address_string(), fmt % args))

        def base_url(self):
            if cfg.get("public_base_url"):
                return cfg["public_base_url"].rstrip("/")
            host = self.headers.get("Host") or f"{lan_ip()}:{cfg['port']}"
            return f"http://{host}"

        def forwarded_public(self) -> bool:
            """True when a tunnel/proxy says the real client is off-LAN.

            Sonos S2 sandbox services are called by Sonos's cloud, so the
            SMAPI endpoint may sit behind a public HTTPS tunnel. Everything
            else (status page, stream, skip, speaker control) must stay
            LAN-only even then.
            """
            # Tailscale Funnel marks public traffic explicitly; its
            # X-Forwarded-For may be a tailnet ingress address, which
            # would otherwise look "private" to the check below.
            if self.headers.get("Tailscale-Funnel-Request"):
                return True
            for header in ("CF-Connecting-IP", "X-Forwarded-For"):
                value = self.headers.get(header)
                if value:
                    first = value.split(",")[0].strip()
                    if first and not is_private_ip(first):
                        return True
            return False

        def smapi_token_ok(self, path: str) -> bool:
            token = cfg.get("smapi_token") or ""
            if not token:
                return not self.forwarded_public()
            if path == f"/smapi/{token}":
                return True
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            return (qs.get("key") or [""])[0] == token

        def allowed(self, path: str = "/", method: str = "GET") -> bool:
            if self.forwarded_public():
                # Public tunnel: only the token-guarded SMAPI endpoint
                # and the logo may pass. Audio stays on the LAN.
                if path == "/logo.png" and method in ("GET", "HEAD"):
                    return True
                if (path == "/smapi" or path.startswith("/smapi/")) \
                        and method in ("POST", "GET", "HEAD"):
                    # Sonos probes the endpoint with a GET before/without
                    # SOAP (observed 2026-12-20: GET /smapi/<token> 403
                    # while adding the service). Token still required.
                    return self.smapi_token_ok(path)
                if path in ("/Strings.xml", "/strings.xml",
                            "/PresentationMap.xml", "/presentationMap.xml",
                            "/pmap.xml", "/manifest.json") \
                        and method in ("GET", "HEAD"):
                    return True
                return False
            if not cfg.get("lan_only", True):
                return True
            return is_private_ip(self.client_address[0])

        def send_bytes(self, code, body: bytes, content_type, extra=None):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def send_json(self, code, obj):
            self.send_bytes(code, json.dumps(obj, indent=2).encode(),
                            "application/json")

        # -- routing -----------------------------------------------------
        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if not self.allowed(path, "GET"):
                return self.send_json(403, {"error": "LAN only"})
            if path in ("/", "/index.html"):
                return self.send_bytes(200, self.status_page().encode(),
                                       "text/html; charset=utf-8")
            if path == "/healthz":
                st = station.status()
                return self.send_json(200, {
                    "ok": True, "version": VERSION,
                    "now_playing": (st["now_playing"] or {}).get("title"),
                    "listeners": st["listeners"],
                    "matching_sets": st["catalogue"]["matching_sets"],
                })
            if path == "/now.json":
                status = station.status()
                status["smapi_recent"] = list(smapi.recent)
                return self.send_json(200, status)
            if path == "/sonos/rooms":
                return self.send_json(200, {"rooms": list_sonos_rooms(cfg)})
            if path == "/stream.mp3":
                return self.serve_stream()
            if path in ("/playlist.m3u", "/catrave.m3u"):
                body = (f"#EXTM3U\n#EXTINF:-1,{cfg.get('service_name', APP_NAME)}\n"
                        f"{smapi.stream_url(self.base_url())}\n")
                return self.send_bytes(200, body.encode(), "audio/x-mpegurl")
            if path in ("/Strings.xml", "/strings.xml"):
                return self.send_bytes(200, STRINGS_XML.encode(), "text/xml")
            if path in ("/PresentationMap.xml", "/presentationMap.xml", "/pmap.xml"):
                return self.send_bytes(200, PRESENTATION_MAP_XML.encode(), "text/xml")
            if path == "/manifest.json":
                return self.send_json(200, {
                    "name": cfg.get("service_name", APP_NAME),
                    "version": VERSION,
                    "smapi_endpoint": f"{self.base_url()}/smapi",
                    "stream": smapi.stream_url(self.base_url()),
                })
            if path in ("/logo.png", "/logo.svg"):
                here = Path(__file__).resolve().parent
                logo = here / "logo.png"
                if path == "/logo.png" and logo.exists():
                    return self.send_bytes(200, logo.read_bytes(), "image/png")
                svg = here / "sonos-assets" / "service-logo.svg"
                if svg.exists():
                    return self.send_bytes(200, svg.read_bytes(), "image/svg+xml")
                return self.send_json(404, {"error": "no logo"})
            if path in ("/smapi", "/wsdl") or path.startswith("/smapi/"):
                return self.send_bytes(
                    200, b"Cat Rave Radio SMAPI endpoint. POST SOAP here.",
                    "text/plain")
            return self.send_json(404, {"error": "not found", "path": path})

        def do_HEAD(self):
            self.do_GET()

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            if not self.allowed(path, "POST"):
                return self.send_json(403, {"error": "LAN only"})
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            if path in ("/smapi", "/wsdl", "/soap") or path.startswith("/smapi/"):
                if cfg.get("smapi_token") and not self.smapi_token_ok(path):
                    return self.send_json(403, {"error": "bad SMAPI token"})
                try:
                    method, params = parse_soap(body)
                except Exception as exc:
                    return self.send_bytes(400, soap_fault(str(exc)), "text/xml")
                sys.stderr.write(f"[smapi] {method} {params}\n")
                try:
                    resp = smapi.handle(method, params, self.base_url())
                except Exception as exc:
                    resp = soap_fault(f"internal error: {exc}")
                return self.send_bytes(200, resp, "text/xml; charset=utf-8")
            if path in ("/sonos/play", "/sonos/stop"):
                try:
                    req = json.loads(body or b"{}")
                except Exception:
                    req = {}
                ip = str(req.get("ip") or "").strip()
                if not ip or not is_private_ip(ip):
                    return self.send_json(
                        400, {"error": "give a LAN speaker IP, e.g. 192.168.1.60"})
                try:
                    if path == "/sonos/play":
                        base = (cfg.get("lan_base_url") or self.base_url()).rstrip("/")
                        result = play_on_speaker(
                            ip, smapi.stream_url(base),
                            cfg.get("service_name", APP_NAME),
                            f"{base}/logo.png")
                    else:
                        result = stop_on_speaker(ip)
                except Exception as exc:
                    return self.send_json(502, {"error": f"speaker {ip}: {exc}"})
                return self.send_json(200, {"ok": True, **result})
            if path == "/skip":
                station.skip()
                return self.send_json(200, {"ok": True, "action": "skip"})
            if path == "/refresh":
                threading.Thread(target=station.catalogue.refresh,
                                 kwargs={"force": True}, daemon=True).start()
                return self.send_json(200, {"ok": True, "action": "refresh started"})
            return self.send_json(404, {"error": "not found", "path": path})

        # -- live stream ---------------------------------------------------
        def serve_stream(self):
            token = cfg.get("stream_token") or ""
            if token:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                if (qs.get("token") or [""])[0] != token:
                    return self.send_json(403, {"error": "bad stream token"})
            want_icy = self.headers.get("Icy-MetaData") == "1"
            metaint = 16384
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("Connection", "close")
            self.send_header("icy-name", cfg.get("service_name", APP_NAME))
            self.send_header("icy-genre", "DJ Sets")
            self.send_header("icy-br", str(int(cfg.get("bitrate_kbps", 192))))
            if want_icy:
                self.send_header("icy-metaint", str(metaint))
            self.end_headers()

            sid, q = station.broadcaster.subscribe()
            since_meta = 0
            try:
                while True:
                    try:
                        chunk = q.get(timeout=30)
                    except queue.Empty:
                        # Producer hiccup: keep the socket warm with nothing
                        # rather than dropping the Sonos connection.
                        continue
                    if not want_icy:
                        self.wfile.write(chunk)
                        continue
                    view = memoryview(chunk)
                    while view:
                        room = metaint - since_meta
                        piece = view[:room]
                        self.wfile.write(piece)
                        since_meta += len(piece)
                        view = view[len(piece):]
                        if since_meta >= metaint:
                            title = station.stream_title().replace("'", "")
                            meta = f"StreamTitle='{title}';".encode("utf-8", "replace")
                            blocks = (len(meta) + 15) // 16
                            self.wfile.write(bytes([blocks]))
                            self.wfile.write(meta.ljust(blocks * 16, b"\x00"))
                            since_meta = 0
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                station.broadcaster.unsubscribe(sid)

        # -- status page ---------------------------------------------------
        def status_page(self) -> str:
            st = station.status()
            now = st["now_playing"] or {}
            nxt = st["up_next"] or {}
            cat = st["catalogue"]
            base = self.base_url()
            genres = ", ".join(filt.get("genres") or []) or "any"
            included = filt.get("include_channels") or []
            skipped = len(filt.get("skip_channels") or [])
            channel_note = (
                "channels <b>" + html.escape(", ".join(included)) + "</b>"
                if included else f"{skipped} channels skipped")
            channels = ", ".join(cat["matching_channels"][:20])
            if len(cat["matching_channels"]) > 20:
                channels += f" … (+{len(cat['matching_channels']) - 20} more)"
            err = (f'<p class="err">{html.escape(st["last_error"])}</p>'
                   if st["last_error"] else "")
            return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(cfg.get('service_name', APP_NAME))}</title>
<style>body{{font-family:-apple-system,system-ui,sans-serif;margin:2rem auto;
max-width:44rem;padding:0 1rem;line-height:1.5;color:#16161a;background:#fafafa}}
.card{{background:#fff;border:1px solid #e3e3e8;border-radius:14px;padding:1.2rem 1.4rem}}
h1{{font-size:1.5rem;margin:.2rem 0}} .muted{{color:#666}} code{{background:#f0f0f3;
padding:.1rem .35rem;border-radius:6px;word-break:break-all}}
button{{font-size:1rem;padding:.55rem 1.1rem;border-radius:10px;border:0;
background:#16161a;color:#fff;cursor:pointer}} .err{{color:#b00020}}</style></head>
<body><div class="card">
<h1>🐈‍⬛ {html.escape(cfg.get('service_name', APP_NAME))}</h1>
<p class="muted">Private 24/7 station from your Cat Rave Selector filter ·
mode <b>{html.escape(filt.get('mode','all'))}</b> · genres <b>{html.escape(genres)}</b> ·
{channel_note} · <b>{cat['matching_sets']}</b> sets in rotation
(of {cat['total_sets']} in the catalogue) · {st['listeners']} listening</p>
{err}
<h2>Now playing</h2>
<p><b>{html.escape(now.get('title') or 'Starting…')}</b><br>
<span class="muted">{html.escape(now.get('channel') or '')}
{f"· <a href='https://www.youtube.com/watch?v={now['video_id']}'>watch on YouTube</a>" if now.get('video_id') else ''}</span></p>
<p class="muted">Up next: {html.escape(nxt.get('title') or '—')}
({html.escape(nxt.get('channel') or '—')})</p>
<p><button onclick="fetch('/skip',{{method:'POST'}}).then(()=>setTimeout(()=>location.reload(),1500))">
Skip to next set ⏭</button></p>
<h2>Play on Sonos</h2>
<div id="rooms"><p class="muted">Looking for speakers…</p></div>
<p><input id="speaker-ip" placeholder="Speaker IP, e.g. 192.168.1.60"
style="font-size:1rem;padding:.5rem;border-radius:10px;border:1px solid #ccc">
<button onclick="sonosPlay(document.getElementById('speaker-ip').value)">▶ Play</button>
<button onclick="sonosStop(document.getElementById('speaker-ip').value)">⏹ Stop</button></p>
<p id="sonos-msg" class="muted"></p>
<h2>Add it in the Sonos app</h2>
<p><b>Quickest (S2): TuneIn custom station.</b> In the TuneIn phone app
(same account as Sonos): Library → Custom URL → enter
<code>{smapi.stream_url(base)}</code>, play it, tap the heart, name it
“{html.escape(cfg.get('service_name', APP_NAME))}”. It then appears in the
Sonos app under TuneIn → Favorites.</p>
<p class="muted">The old <code>customsd.htm</code> custom-service page now
returns 403 on current S2 firmware — Sonos moved custom services to their
developer-portal sandbox with a public HTTPS endpoint. See
<code>SONOS-S2.md</code> in the package for that route (the audio itself
still streams straight from this NAS on your LAN).
SMAPI endpoint: <code>{base}/smapi</code><br>
Channels in rotation: {html.escape(channels or '—')}</p>
</div>
<script>
async function sonosPlay(ip) {{
  const msg = document.getElementById('sonos-msg');
  if (!ip) {{ msg.textContent = 'Enter a speaker IP first.'; return; }}
  msg.textContent = 'Starting on ' + ip + '…';
  const r = await fetch('/sonos/play', {{method:'POST',
    headers:{{'Content-Type':'application/json'}}, body: JSON.stringify({{ip}})}});
  const j = await r.json();
  msg.textContent = j.ok ? ('▶ Playing in ' + (j.room || ip)) : ('Error: ' + j.error);
}}
async function sonosStop(ip) {{
  const msg = document.getElementById('sonos-msg');
  if (!ip) {{ msg.textContent = 'Enter a speaker IP first.'; return; }}
  const r = await fetch('/sonos/stop', {{method:'POST',
    headers:{{'Content-Type':'application/json'}}, body: JSON.stringify({{ip}})}});
  const j = await r.json();
  msg.textContent = j.ok ? ('⏹ Stopped ' + (j.room || ip)) : ('Error: ' + j.error);
}}
fetch('/sonos/rooms').then(r => r.json()).then(j => {{
  const box = document.getElementById('rooms');
  if (!j.rooms.length) {{
    box.innerHTML = '<p class="muted">No speakers auto-discovered (normal ' +
      'inside Docker). Type a speaker IP below — Sonos app → Settings → ' +
      'About My Sonos System — or add IPs to <code>sonos_speakers</code> ' +
      'in config.json so buttons appear here.</p>';
    return;
  }}
  box.innerHTML = j.rooms.map(r =>
    '<p><b>' + r.room + '</b> <span class="muted">' + r.ip + '</span> ' +
    '<button onclick="sonosPlay(\\'' + r.ip + '\\')">▶ Play</button> ' +
    '<button onclick="sonosStop(\\'' + r.ip + '\\')">⏹ Stop</button></p>'
  ).join('');
}}).catch(() => {{}});
</script>
</body></html>"""

    return Handler



# --------------------------------------------------------------------------
# Direct Sonos control (UPnP) — the S2-proof route
#
# Current S2 firmware returns 403 for the old customsd.htm custom-service
# page, and the new app only shows cloud-registered services. But speakers
# still accept local UPnP AVTransport commands, so the NAS can simply tell
# a room "play this radio stream" — no service registration at all.
# --------------------------------------------------------------------------

_sonos_rooms_cache = {"at": 0.0, "rooms": []}


def _speaker_info(ip: str, timeout: float = 4) -> dict:
    """Room/model for one speaker IP, from its device description."""
    info = {"ip": ip, "room": ip, "model": ""}
    try:
        req = urllib.request.Request(
            f"http://{ip}:1400/xml/device_description.xml",
            headers={"User-Agent": f"{APP_NAME}/{VERSION}"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            xml_text = resp.read().decode("utf-8", "replace")
        for tag, key in (("roomName", "room"), ("modelName", "model")):
            m = re.search(rf"<{tag}>(.*?)</{tag}>", xml_text, re.S)
            if m and m.group(1).strip():
                info[key] = html.unescape(m.group(1).strip())
    except Exception:
        pass
    return info


def discover_sonos(timeout: float = 3) -> list:
    """SSDP-discover Sonos players. Often empty inside Docker bridge
    networking (multicast) — configured speaker IPs cover that case."""
    import socket as _socket
    msg = (
        "M-SEARCH * HTTP/1.1\r\n"
        "HOST: 239.255.255.250:1900\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 2\r\n"
        "ST: urn:schemas-upnp-org:device:ZonePlayer:1\r\n\r\n"
    ).encode()
    ips = []
    try:
        sock = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM,
                              _socket.IPPROTO_UDP)
        sock.settimeout(timeout)
        sock.sendto(msg, ("239.255.255.250", 1900))
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                data, addr = sock.recvfrom(8192)
            except _socket.timeout:
                break
            if addr[0] not in ips and b"Sonos" in data:
                ips.append(addr[0])
        sock.close()
    except Exception:
        pass
    return [_speaker_info(ip) for ip in ips]


def list_sonos_rooms(cfg: dict) -> list:
    now = time.time()
    if now - _sonos_rooms_cache["at"] < 60 and _sonos_rooms_cache["rooms"]:
        return _sonos_rooms_cache["rooms"]
    rooms, seen = [], set()
    for ip in cfg.get("sonos_speakers") or []:
        ip = str(ip).strip()
        if ip and ip not in seen:
            seen.add(ip)
            rooms.append(_speaker_info(ip))
    for room in discover_sonos():
        if room["ip"] not in seen:
            seen.add(room["ip"])
            rooms.append(room)
    rooms.sort(key=lambda r: r["room"].lower())
    _sonos_rooms_cache.update(at=now, rooms=rooms)
    return rooms


def _upnp_avtransport(ip: str, action: str, args: dict, timeout: float = 8):
    inner = "".join(f"<{k}>{xml_escape(str(v))}</{k}>" for k, v in args.items())
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f'<s:Body><u:{action} '
        'xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
        f"{inner}</u:{action}></s:Body></s:Envelope>"
    ).encode()
    req = urllib.request.Request(
        f"http://{ip}:1400/MediaRenderer/AVTransport/Control",
        data=body, method="POST",
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": f'"urn:schemas-upnp-org:service:AVTransport:1#{action}"',
            "User-Agent": f"{APP_NAME}/{VERSION}",
        })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", "replace")


def play_on_speaker(ip: str, stream_url: str, title: str, art_url: str = "") -> dict:
    """Tell a room to play the live stream as a radio station."""
    # Sonos wants the x-rincon-mp3radio scheme for MP3 radio streams.
    uri = re.sub(r"^https?://", "x-rincon-mp3radio://", stream_url)
    art = (f'<upnp:albumArtURI>{xml_escape(art_url)}</upnp:albumArtURI>'
           if art_url else "")
    didl = (
        '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
        'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" '
        'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
        '<item id="catrave-live" parentID="-1" restricted="true">'
        f"<dc:title>{xml_escape(title)}</dc:title>"
        "<upnp:class>object.item.audioItem.audioBroadcast</upnp:class>"
        f"{art}"
        f'<res protocolInfo="http-get:*:audio/mpeg:*">{xml_escape(uri)}</res>'
        "</item></DIDL-Lite>"
    )
    _upnp_avtransport(ip, "SetAVTransportURI", {
        "InstanceID": 0, "CurrentURI": uri, "CurrentURIMetaData": didl})
    _upnp_avtransport(ip, "Play", {"InstanceID": 0, "Speed": 1})
    info = _speaker_info(ip)
    return {"action": "play", "ip": ip, "room": info["room"], "uri": uri}


def stop_on_speaker(ip: str) -> dict:
    _upnp_avtransport(ip, "Stop", {"InstanceID": 0})
    info = _speaker_info(ip)
    return {"action": "stop", "ip": ip, "room": info["room"]}


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def print_sonos_values(cfg: dict):
    base = cfg.get("lan_base_url") or cfg.get("public_base_url") or f"http://{lan_ip()}:{cfg['port']}"
    print(f"""
Getting it playing on Sonos (S2)
-------------------------------
Note: the old customsd.htm page returns 403 on current S2 firmware.
Use one of these instead (details in SONOS-S2.md):

1. Quickest — TuneIn custom station (appears in the Sonos app):
   TuneIn phone app -> Library -> Custom URL -> {base}/stream.mp3
   Play it, tap the heart, name it "{cfg.get('service_name', APP_NAME)}".
   Then Sonos app -> TuneIn -> Favorites.

2. Instant — direct play buttons:
   Open {base}/ and press Play for a room (or type a speaker IP).

3. True service provider — Sonos developer-portal sandbox:
   Needs a public HTTPS endpoint (e.g. a Cloudflare Tunnel on your own
   domain) pointing at /smapi/<token>; audio still streams from the LAN.
   See SONOS-S2.md.

Status page:  {base}/
Stream URL:   {base}/stream.mp3
SMAPI:        {base}/smapi
""")

def check_environment(cfg: dict, filt: dict) -> int:
    ok = True
    print(f"{APP_NAME} {VERSION}")
    print(f"  mode={filt['mode']}  genres={filt['genres']}")
    print(f"  skipChannel x{len(filt['skip_channels'])}: "
          + ", ".join(filt["skip_channels"][:8])
          + (" …" if len(filt["skip_channels"]) > 8 else ""))
    print(f"  start set: {filt['start_video_id'] or cfg.get('start_video_id') or '(shuffle)'}")
    print(f"  listen: {cfg['host']}:{cfg['port']}  idle_mode={cfg['idle_mode']}  "
          f"bitrate={cfg['bitrate_kbps']}k  lan_only={cfg['lan_only']}")
    for tool in (cfg.get("ffmpeg_path", "ffmpeg"), cfg.get("yt_dlp_path", "yt-dlp")):
        found = shutil.which(tool)
        print(f"  {tool}: {found or 'NOT FOUND'}")
        if not found and cfg.get("source_mode") != "tone":
            ok = False
    print("  OK" if ok else "  Install missing tools:  brew install ffmpeg yt-dlp")
    return 0 if ok else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--config", default=str(
        Path(__file__).resolve().parent / "config.json"))
    parser.add_argument("--check", action="store_true",
                        help="validate config/tools and exit")
    parser.add_argument("--sonos-values", action="store_true",
                        help="print the Sonos registration values and exit")
    parser.add_argument("--refresh-catalogue", action="store_true",
                        help="fetch the catalogue now, print the match count, exit")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    filt = parse_selector_url(cfg.get("selector_url", ""))
    if cfg.get("start_video_id"):
        filt["start_video_id"] = cfg["start_video_id"]

    if args.check:
        return check_environment(cfg, filt)
    if args.sonos_values:
        print_sonos_values(cfg)
        return 0

    catalogue = Catalogue(cfg, filt)
    if args.refresh_catalogue:
        catalogue.load_cache()
        ok = catalogue.refresh(force=True)
        print(json.dumps(catalogue.summary(), indent=2))
        return 0 if ok and catalogue.pool_snapshot() else 1

    selector = Selector(catalogue, filt, cfg)
    station = Station(cfg, catalogue, selector)
    smapi = SmapiService(cfg, station)
    handler = make_handler(cfg, station, smapi, filt)
    server = ThreadingHTTPServer((cfg["host"], int(cfg["port"])), handler)
    server.daemon_threads = True

    def shutdown(signum, frame):
        print("\n[main] shutting down")
        station.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    station.start()
    print_sonos_values(cfg)
    print(f"[main] {cfg.get('service_name', APP_NAME)} listening on "
          f"{cfg['host']}:{cfg['port']} (LAN IP {lan_ip()})")
    try:
        server.serve_forever()
    finally:
        station.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
