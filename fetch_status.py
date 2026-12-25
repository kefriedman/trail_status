#!/usr/bin/env python3
"""Fetch live trail and lift status for Stowe, Mount Snow, Okemo, and Hunter Mountain.

Stdlib-only fetcher powered by the Icecoast API (https://api.icecoast.us/api/v1),
with optional legacy Vail FR.TerrainStatusFeed support (--source vail).
Outputs JSON matching index.html's ./status.json schema.

Usage:
    ICECOAST_API_KEY=icecoast_sk_... python3 fetch_status.py [_site/status.json]

Environment variables:
    ICECOAST_SECRET_KEY  Icecoast secret API key (also accepts ICECOAST_API_KEY
                         or NUXT_PUBLIC_ICECOAST_API_KEY; passed as X-API-Key).
                         Automatically read from a local .env file if present.
    ICECOAST_BASE_URL    Optional override (default: https://api.icecoast.us/api/v1).
    FALLBACK_STATUS_URL  Optional URL of previously published status.json used
                         for per-resort fallback (marked stale: true) on error.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

DEFAULT_ICECOAST_BASE_URL = "https://api.icecoast.us/api/v1"

RESORTS: dict[str, dict[str, Any]] = {
    "stowe": {
        "name": "Stowe",
        "search_query": "Stowe",
        "icecoast_slugs": ("stowe", "stowe-mountain-resort"),
        "url": "https://www.stowe.com/the-mountain/mountain-conditions/terrain-and-lift-status.aspx",
    },
    "mtsnow": {
        "name": "Mount Snow",
        "search_query": "Mount Snow",
        "icecoast_slugs": ("mount-snow", "mt-snow", "mount-snow-resort"),
        "url": "https://www.mountsnow.com/the-mountain/mountain-conditions/lift-and-terrain-status.aspx",
    },
    "okemo": {
        "name": "Okemo",
        "search_query": "Okemo",
        "icecoast_slugs": ("okemo", "okemo-mountain-resort"),
        "url": "https://www.okemo.com/the-mountain/mountain-conditions/lift-and-terrain-status.aspx",
    },
    "hunter": {
        "name": "Hunter Mountain",
        "search_query": "Hunter",
        "icecoast_slugs": ("hunter", "hunter-mountain"),
        "url": "https://www.huntermtn.com/the-mountain/mountain-conditions/lift-and-terrain-status.aspx",
    },
}

# Fallback aliases when loading legacy status.json files
RESORT_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "mtsnow": ("mtsnow", "mountsnow"),
    "stowe": ("stowe",),
    "okemo": ("okemo",),
    "hunter": ("hunter",),
}

SKIP_AREA_KEYWORDS = (
    "summer",
    "nordic",
    "cross country",
    "cross-country",
    "xc ",
    " xc",
    "tubing",
    "tube ",
    "bike",
    "biking",
    "golf",
    "hiking",
    "scenic",
    "snowshoe",
    "zipline",
    "zip ",
    "coaster",
    "adventure",
)

DIFFICULTY_MAP = {
    "1": "Green",
    "green": "Green",
    "green_circle": "Green",
    "easiest": "Green",
    "easier": "Green",
    "beginner": "Green",
    "novice": "Green",
    "2": "Blue",
    "blue": "Blue",
    "blue_square": "Blue",
    "more difficult": "Blue",
    "moredifficult": "Blue",
    "intermediate": "Blue",
    "3": "Black",
    "black": "Black",
    "black_diamond": "Black",
    "most difficult": "Black",
    "mostdifficult": "Black",
    "advanced": "Black",
    "4": "DoubleBlack",
    "doubleblack": "DoubleBlack",
    "double_black": "DoubleBlack",
    "double black": "DoubleBlack",
    "double_black_diamond": "DoubleBlack",
    "2black": "DoubleBlack",
    "expert": "DoubleBlack",
    "extreme": "DoubleBlack",
    "5": "TerrainPark",
    "6": "Blue",
    "terrainpark": "TerrainPark",
    "terrain_park": "TerrainPark",
    "terrain park": "TerrainPark",
    "park": "TerrainPark",
    "freestyle": "TerrainPark",
}

LIFT_TYPE_MAP = {
    "six": "6-Pack",
    "six_pack": "6-Pack",
    "eight": "8-Pack",
    "quad": "Quad",
    "high_speed_quad": "High-Speed Quad",
    "triple": "Triple",
    "double": "Double",
    "chair": "Chairlift",
    "chairlift": "Chairlift",
    "gondola": "Gondola",
    "tram": "Aerial Tram",
    "conveyor": "Surface Carpet",
    "magic_carpet": "Surface Carpet",
    "carpet": "Surface Carpet",
    "surface": "Surface Lift",
    "tbar": "T-Bar",
    "t-bar": "T-Bar",
    "t_bar": "T-Bar",
    "poma": "Surface Lift",
    "platter": "Surface Lift",
    "tow": "Rope Tow",
    "rope_tow": "Rope Tow",
}

DEFAULT_HEADERS = {
    "User-Agent": "trail-status-pages/1.0 (+https://github.com)",
    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
    "Accept-Encoding": "gzip",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_dotenv(path: str = ".env") -> None:
    """Load KEY=VALUE pairs from a local .env file without overriding os.environ."""
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k.startswith("export "):
                    k = k[len("export "):].strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


def http_get(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 25,
    retries: int = 2,
) -> tuple[str, dict[str, str]]:
    req_headers = dict(DEFAULT_HEADERS)
    if headers:
        req_headers.update(headers)

    last_err: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                encoding = (resp.headers.get("Content-Encoding") or "").lower()
                if "gzip" in encoding or raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                charset = resp.headers.get_content_charset() or "utf-8"
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return raw.decode(charset, errors="replace"), resp_headers
        except urllib.error.HTTPError as exc:
            # Don't retry 401/403/404/429
            if exc.code in (400, 401, 403, 404, 429):
                body = ""
                try:
                    raw_err = exc.read()
                    if raw_err[:2] == b"\x1f\x8b":
                        raw_err = gzip.decompress(raw_err)
                    body = raw_err.decode("utf-8", errors="replace")[:300]
                except Exception:
                    pass
                raise RuntimeError(f"HTTP {exc.code} for {url}: {body or exc.reason}") from exc
            last_err = exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc

        if attempt < retries:
            time.sleep(1.5 * (attempt + 1))

    assert last_err is not None
    raise last_err


def http_get_json(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 25,
    retries: int = 2,
) -> tuple[Any, dict[str, str]]:
    text, resp_headers = http_get(url, headers=headers, timeout=timeout, retries=retries)
    return json.loads(text), resp_headers


def should_skip_area(name: str) -> bool:
    low = f" {name.strip().lower()} "
    return any(kw in low for kw in SKIP_AREA_KEYWORDS)


def normalize_difficulty(raw_diff: Any, trail_type: Any = None) -> str:
    tt = str(trail_type or "").strip().lower()
    if "park" in tt or "freestyle" in tt:
        return "TerrainPark"
    if raw_diff is None:
        return "Blue"
    key = str(raw_diff).strip().lower()
    if key in DIFFICULTY_MAP:
        return DIFFICULTY_MAP[key]
    if "double" in key or "expert" in key:
        return "DoubleBlack"
    if "black" in key:
        return "Black"
    if "green" in key or "easiest" in key or "beginner" in key or "novice" in key:
        return "Green"
    if "park" in key or "freestyle" in key:
        return "TerrainPark"
    return "Blue"


def normalize_lift_status(raw_status: Any, open_flag: Any = None) -> str:
    if raw_status is not None:
        if isinstance(raw_status, bool):
            return "Open" if raw_status else "Closed"
        s = str(raw_status).strip()
        low = s.lower()
        if low in ("open", "1", "true", "operating"):
            return "Open"
        if "sched" in low:
            return "Scheduled"
        if "hold" in low or "maint" in low or "wind" in low or "delay" in low:
            return "Hold"
        if low in ("closed", "0", "false", "unknown", ""):
            if open_flag is True:
                return "Open"
            return "Closed"
        return s
    return "Open" if parse_bool(open_flag) else "Closed"


def normalize_lift_type(raw_type: Any) -> str:
    if raw_type is None:
        return "Chairlift"
    s = str(raw_type).strip()
    if not s:
        return "Chairlift"
    return LIFT_TYPE_MAP.get(s.lower(), s)


def parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    return str(val or "").strip().lower() in ("true", "1", "yes", "open")


def parse_wait_minutes(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(val) if val >= 0 else None
    s = str(val).strip()
    if not s:
        return None
    m = re.search(r"\d+", s)
    return int(m.group(0)) if m else None


def format_report_date(raw_date: Any) -> str:
    if not raw_date:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")
    s = str(raw_date).strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    m = re.search(r"/Date\((\d+)", s)
    if m:
        ts_ms = int(m.group(1))
        return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
    return s


def unwrap_envelope(payload: Any) -> Any:
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def extract_list_from_payload(payload: Any, candidate_keys: tuple[str, ...]) -> list[dict[str, Any]]:
    data = unwrap_envelope(payload)
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for k in candidate_keys:
            val = data.get(k)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


# ================= ICECOAST API PROVIDER =================
def fetch_icecoast_mountain(
    base_url: str,
    api_key: str,
    resort_key: str,
    meta: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    headers = {"X-API-Key": api_key, "Accept": "application/json"}
    mountain_obj: dict[str, Any] | None = None
    used_slug: str | None = None
    last_headers: dict[str, str] = {}
    last_err: Exception | None = None

    # 1. Try known slugs with ?include=trails,lifts (1 request per resort)
    for slug in meta["icecoast_slugs"]:
        url = f"{base_url.rstrip('/')}/mountains/{urllib.parse.quote(slug)}?include=trails,lifts"
        try:
            payload, resp_headers = http_get_json(url, headers=headers)
            last_headers = resp_headers
            data = unwrap_envelope(payload)
            if isinstance(data, dict) and (data.get("slug") or data.get("name") or data.get("id")):
                mountain_obj = data
                used_slug = str(data.get("slug") or slug)
                break
        except RuntimeError as exc:
            last_err = exc
            if "HTTP 404" in str(exc):
                continue
            raise

    # 2. If none of the candidate slugs matched, discover via /mountains?q=...
    if mountain_obj is None:
        q = urllib.parse.quote(meta["search_query"])
        search_url = f"{base_url.rstrip('/')}/mountains?q={q}"
        search_payload, resp_headers = http_get_json(search_url, headers=headers)
        last_headers = resp_headers
        candidates = extract_list_from_payload(search_payload, ("mountains", "items", "results"))
        if not candidates:
            raise RuntimeError(
                f"Could not resolve Icecoast slug for {resort_key}"
                + (f" ({last_err})" if last_err else "")
            )
        chosen = candidates[0]
        used_slug = str(chosen.get("slug") or chosen.get("id"))
        detail_url = f"{base_url.rstrip('/')}/mountains/{urllib.parse.quote(used_slug)}?include=trails,lifts"
        detail_payload, resp_headers = http_get_json(detail_url, headers=headers)
        last_headers = resp_headers
        data = unwrap_envelope(detail_payload)
        mountain_obj = data if isinstance(data, dict) else chosen

    assert mountain_obj is not None and used_slug is not None

    raw_trails = mountain_obj.get("trails")
    raw_lifts = mountain_obj.get("lifts")

    # 3. Fallback to dedicated endpoints only if ?include=trails,lifts didn't embed them
    if not isinstance(raw_trails, list):
        trails_url = f"{base_url.rstrip('/')}/trails?mountain={urllib.parse.quote(used_slug)}&limit=500"
        t_payload, resp_headers = http_get_json(trails_url, headers=headers)
        last_headers = resp_headers
        raw_trails = extract_list_from_payload(t_payload, ("trails", "items", "results"))

    if not isinstance(raw_lifts, list):
        lifts_url = f"{base_url.rstrip('/')}/lifts?mountain={urllib.parse.quote(used_slug)}&limit=200"
        l_payload, resp_headers = http_get_json(lifts_url, headers=headers)
        last_headers = resp_headers
        raw_lifts = extract_list_from_payload(l_payload, ("lifts", "items", "results"))

    return mountain_obj, raw_trails, raw_lifts, last_headers


def parse_icecoast_resort(
    resort_key: str,
    meta: dict[str, Any],
    mountain_obj: dict[str, Any],
    raw_trails: list[dict[str, Any]],
    raw_lifts: list[dict[str, Any]],
) -> dict[str, Any]:
    trails: list[dict[str, Any]] = []
    seen_trails: set[tuple[str, str]] = set()

    for t in raw_trails:
        if not isinstance(t, dict):
            continue
        name = str(t.get("name") or "").strip()
        if not name:
            continue
        area_name = str(t.get("zone") or t.get("area") or t.get("sector") or "").strip()
        if (area_name and should_skip_area(area_name)) or should_skip_area(name):
            continue

        raw_type = t.get("trail_type") or t.get("type")
        if raw_type and should_skip_area(str(raw_type)):
            continue
        if t.get("terrain_park") is True or "park" in str(raw_type or "").lower():
            trail_type = "TerrainPark"
        elif t.get("glade") is True:
            trail_type = "Glade"
        else:
            trail_type = str(raw_type or "Skiing").strip()

        dedupe_key = (area_name.lower(), name.lower())
        if dedupe_key in seen_trails:
            continue
        seen_trails.add(dedupe_key)

        if "open" in t and t["open"] is not None:
            is_open = parse_bool(t["open"])
        elif "is_open" in t and t["is_open"] is not None:
            is_open = parse_bool(t["is_open"])
        else:
            st = str(t.get("operating_status") or t.get("status") or "").strip().lower()
            is_open = st == "open"

        is_groomed = parse_bool(t.get("groomed") if "groomed" in t else t.get("is_groomed"))
        raw_diff = t.get("rating") if t.get("rating") is not None else t.get("difficulty")

        trails.append(
            {
                "name": name,
                "area": area_name or meta["name"],
                "difficulty": normalize_difficulty(raw_diff, trail_type),
                "trail_type": trail_type,
                "is_open": is_open,
                "is_groomed": is_groomed,
            }
        )

    lifts: list[dict[str, Any]] = []
    seen_lifts: set[str] = set()

    for lift in raw_lifts:
        if not isinstance(lift, dict):
            continue
        name = str(lift.get("name") or "").strip()
        if not name:
            continue
        area_name = str(lift.get("zone") or lift.get("area") or lift.get("mountain_area") or "").strip()
        if (area_name and should_skip_area(area_name)) or should_skip_area(name):
            continue

        lk = name.lower()
        if lk in seen_lifts:
            continue
        seen_lifts.add(lk)

        raw_status = lift.get("operating_status") if lift.get("operating_status") is not None else lift.get("status")
        status = normalize_lift_status(raw_status, open_flag=lift.get("open"))
        open_time = str(lift.get("open_time") or "").strip() or None
        close_time = str(lift.get("close_time") or "").strip() or None
        wait_raw = (
            lift.get("wait_minutes")
            if "wait_minutes" in lift
            else lift.get("wait_time_minutes")
        )

        lifts.append(
            {
                "name": name,
                "area": area_name or meta["name"],
                "type": normalize_lift_type(lift.get("type") or lift.get("lift_type")),
                "status": status,
                "open_time": open_time,
                "close_time": close_time,
                "wait_minutes": parse_wait_minutes(wait_raw),
            }
        )

    if len(trails) == 0:
        raise ValueError(f"Parsed 0 winter trails for {resort_key}")

    trails_open = sum(1 for t in trails if t["is_open"])
    groomed_open = sum(1 for t in trails if t["is_open"] and t["is_groomed"])
    lifts_open = sum(1 for l in lifts if l["status"].lower() == "open")

    sync_ts = (
        mountain_obj.get("last_successful_sync_at")
        or mountain_obj.get("updated_at")
        or utc_now_iso()
    )

    return {
        "name": meta["name"],
        "source": "Icecoast API",
        "url": str(mountain_obj.get("website") or meta["url"]),
        "fetched_at": str(sync_ts),
        "report_date": format_report_date(sync_ts),
        "stale": False,
        "summary": {
            "trails_open": trails_open,
            "trails_total": len(trails),
            "groomed_open": groomed_open,
            "lifts_open": lifts_open,
            "lifts_total": len(lifts),
        },
        "trails": trails,
        "lifts": lifts,
    }


# ================= LEGACY VAIL FR.TERRAINSTATUSFEED PROVIDER =================
def extract_terrain_status_feed(html: str) -> dict[str, Any]:
    match = re.search(r"FR\.TerrainStatusFeed\s*=\s*", html)
    if not match:
        raise ValueError("FR.TerrainStatusFeed assignment not found in HTML")
    idx = match.end()
    n = len(html)
    while idx < n and html[idx].isspace():
        idx += 1
    if idx >= n or html[idx] != "{":
        raise ValueError("FR.TerrainStatusFeed does not start with a JSON object")
    feed, _ = json.JSONDecoder().raw_decode(html, idx)
    if not isinstance(feed, dict):
        raise ValueError("FR.TerrainStatusFeed did not decode to an object")
    return feed


def parse_vail_feed(resort_key: str, meta: dict[str, Any], feed: dict[str, Any]) -> dict[str, Any]:
    grooming_areas = feed.get("GroomingAreas") or []
    trails: list[dict[str, Any]] = []
    seen_trails: set[tuple[str, str]] = set()

    for area in grooming_areas:
        if not isinstance(area, dict):
            continue
        area_name = str(area.get("Name") or "").strip()
        if area_name and should_skip_area(area_name):
            continue
        for t in area.get("Trails") or []:
            if not isinstance(t, dict):
                continue
            name = str(t.get("Name") or "").strip()
            if not name:
                continue
            trail_type = str(t.get("TrailType") or "Skiing").strip()
            if should_skip_area(trail_type) or should_skip_area(name):
                continue
            dk = (area_name.lower(), name.lower())
            if dk in seen_trails:
                continue
            seen_trails.add(dk)
            is_open = parse_bool(t.get("IsOpen"))
            if "IsOpen" not in t and "Status" in t:
                is_open = str(t.get("Status") or "").strip().lower() == "open"
            trails.append(
                {
                    "name": name,
                    "area": area_name or meta["name"],
                    "difficulty": normalize_difficulty(t.get("Difficulty"), trail_type),
                    "trail_type": trail_type,
                    "is_open": is_open,
                    "is_groomed": parse_bool(t.get("IsGroomed")),
                }
            )

    lifts: list[dict[str, Any]] = []
    seen_lifts: set[str] = set()
    for lift in feed.get("Lifts") or []:
        if not isinstance(lift, dict):
            continue
        name = str(lift.get("Name") or "").strip()
        if not name:
            continue
        area_name = str(lift.get("Mountain") or lift.get("Area") or "").strip()
        if (area_name and should_skip_area(area_name)) or should_skip_area(name):
            continue
        lk = name.lower()
        if lk in seen_lifts:
            continue
        seen_lifts.add(lk)
        lifts.append(
            {
                "name": name,
                "area": area_name or meta["name"],
                "type": normalize_lift_type(lift.get("Type")),
                "status": normalize_lift_status(lift.get("Status")),
                "open_time": str(lift.get("OpenTime") or "").strip() or None,
                "close_time": str(lift.get("CloseTime") or "").strip() or None,
                "wait_minutes": parse_wait_minutes(lift.get("WaitTimeInMinutes")),
            }
        )

    if len(trails) == 0:
        raise ValueError(f"Parsed 0 winter trails for {resort_key}")

    trails_open = sum(1 for t in trails if t["is_open"])
    groomed_open = sum(1 for t in trails if t["is_open"] and t["is_groomed"])
    lifts_open = sum(1 for l in lifts if l["status"].lower() == "open")

    return {
        "name": meta["name"],
        "source": "Vail Resorts Feed",
        "url": meta["url"],
        "fetched_at": utc_now_iso(),
        "report_date": format_report_date(feed.get("Date")),
        "stale": False,
        "summary": {
            "trails_open": trails_open,
            "trails_total": len(trails),
            "groomed_open": groomed_open,
            "lifts_open": lifts_open,
            "lifts_total": len(lifts),
        },
        "trails": trails,
        "lifts": lifts,
    }


# ================= FALLBACK & ATOMIC OUTPUT =================
def load_fallback_data(fallback_url: str | None, output_path: str) -> dict[str, Any]:
    if fallback_url:
        try:
            data, _ = http_get_json(fallback_url, timeout=15, retries=1)
            if isinstance(data, dict) and isinstance(data.get("resorts"), dict):
                return data["resorts"]
        except Exception as exc:
            print(f"[warn] Could not load FALLBACK_STATUS_URL ({fallback_url}): {exc}", file=sys.stderr)

    if os.path.isfile(output_path):
        try:
            with open(output_path, "r", encoding="utf-8") as fh:
                data = json.loads(fh.read())
            if isinstance(data, dict) and isinstance(data.get("resorts"), dict):
                return data["resorts"]
        except Exception as exc:
            print(f"[warn] Could not load local fallback ({output_path}): {exc}", file=sys.stderr)

    return {}


def find_fallback_resort(fallback_resorts: dict[str, Any], resort_key: str) -> dict[str, Any] | None:
    for alias in RESORT_KEY_ALIASES.get(resort_key, (resort_key,)):
        entry = fallback_resorts.get(alias)
        if isinstance(entry, dict) and isinstance(entry.get("trails"), list) and len(entry["trails"]) > 0:
            copied = dict(entry)
            copied["stale"] = True
            return copied
    return None


def atomic_write_json(path: str, payload: dict[str, Any]) -> None:
    out_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".status-", suffix=".json.tmp", dir=out_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def main(argv: list[str]) -> int:
    load_dotenv()

    args = argv[1:]
    source = "icecoast"
    output_path = "_site/status.json"

    i = 0
    while i < len(args):
        if args[i] == "--source" and i + 1 < len(args):
            source = args[i + 1].strip().lower()
            i += 2
        else:
            output_path = args[i]
            i += 1

    api_key = (
        os.environ.get("ICECOAST_SECRET_KEY", "").strip()
        or os.environ.get("ICECOAST_API_KEY", "").strip()
        or os.environ.get("NUXT_PUBLIC_ICECOAST_API_KEY", "").strip()
    )
    base_url = os.environ.get("ICECOAST_BASE_URL", DEFAULT_ICECOAST_BASE_URL).strip()
    fallback_url = os.environ.get("FALLBACK_STATUS_URL", "").strip() or None

    if source == "icecoast" and not api_key:
        print(
            "[error] ICECOAST_SECRET_KEY / ICECOAST_API_KEY is not set. Export it or add it to a local .env file.",
            file=sys.stderr,
        )
        return 1

    fallback_resorts: dict[str, Any] | None = None
    results: dict[str, Any] = {}
    fresh_count = 0
    last_rate_limit: str | None = None

    for key, meta in RESORTS.items():
        try:
            if source == "icecoast":
                m_obj, raw_trails, raw_lifts, resp_headers = fetch_icecoast_mountain(
                    base_url, api_key, key, meta
                )
                rem = resp_headers.get("x-ratelimit-remaining")
                lim = resp_headers.get("x-ratelimit-limit")
                if rem is not None and lim is not None:
                    last_rate_limit = f"{rem}/{lim} remaining"
                resort_data = parse_icecoast_resort(key, meta, m_obj, raw_trails, raw_lifts)
            elif source == "vail":
                html, _ = http_get(meta["url"])
                feed = extract_terrain_status_feed(html)
                resort_data = parse_vail_feed(key, meta, feed)
            else:
                raise ValueError(f"Unsupported --source '{source}' (use 'icecoast' or 'vail')")

            results[key] = resort_data
            fresh_count += 1
            s = resort_data["summary"]
            print(
                f"[ok] {key}: {s['trails_open']}/{s['trails_total']} trails "
                f"({s['groomed_open']} groomed), {s['lifts_open']}/{s['lifts_total']} lifts "
                f"(date={resort_data['report_date']})"
            )
        except Exception as exc:
            print(f"[error] {key}: {exc}", file=sys.stderr)
            if fallback_resorts is None:
                fallback_resorts = load_fallback_data(fallback_url, output_path)
            fb = find_fallback_resort(fallback_resorts, key)
            if fb is not None:
                results[key] = fb
                s = fb.get("summary") or {}
                print(
                    f"[fallback] {key}: using stale cached status "
                    f"({s.get('trails_open', '?')}/{s.get('trails_total', '?')} trails)",
                    file=sys.stderr,
                )

    valid_resorts = {
        k: v
        for k, v in results.items()
        if isinstance(v.get("trails"), list) and len(v["trails"]) > 0
    }
    if not valid_resorts:
        print(
            "[fatal] No resorts returned non-zero trails and no valid fallback available; "
            f"refusing to overwrite {output_path}.",
            file=sys.stderr,
        )
        return 1

    payload = {
        "generated_at": utc_now_iso(),
        "source": "icecoast" if source == "icecoast" else "vail",
        "resorts": valid_resorts,
    }
    atomic_write_json(output_path, payload)
    rl_note = f" | Icecoast rate limit: {last_rate_limit}" if last_rate_limit else ""
    print(
        f"[done] Wrote {output_path} ({fresh_count}/{len(RESORTS)} fresh, "
        f"{len(valid_resorts) - fresh_count} stale fallback){rl_note}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
