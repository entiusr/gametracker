#!/usr/bin/env python3
"""
Game Tracker - one place for your Steam, Epic, Ubisoft and Xbox games across all your devices,
compared against your Steam wishlist. Steam is treated as the primary launcher.

Multi-device via a shared folder (network drive / NAS share):
  Put this file in a shared folder and run it on every device:
      python game_tracker.py              (opens http://127.0.0.1:8765)
  All devices read and write the same game_tracker_data.json and image_cache next to it.
  The data folder can also be changed per device in Settings (e.g. Z:\\GameTracker or \\\\NAS\\games).

  Headless device report (for Task Scheduler / systemd timers):
      python game_tracker.py --report

Standard library only (Python 3.8+). Each device keeps its own name and data-folder choice in
%APPDATA%\\GameTracker\\config.json (Windows) or ~/.config/game-tracker/config.json.
"""
import argparse
import base64
import csv
import hashlib
import io
import json
import os
import platform as _pf
import re
import shutil
import socket
import string
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
DATA_NAME = "game_tracker_data.json"
DATA_FILE = APP_DIR / DATA_NAME
PLATFORMS = ["steam", "epic", "ubisoft", "xbox"]
LOCK = threading.RLock()


class UserError(Exception):
    """An error with a message meant for the user."""


# --------------------------------------------------------------------------- this device's own config

def local_cfg_path():
    base = os.environ.get("APPDATA")
    return (Path(base) / "GameTracker" if base else Path.home() / ".config" / "game-tracker") / "config.json"


def load_local_cfg():
    try:
        return json.loads(local_cfg_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


LOCAL = load_local_cfg()


def save_local_cfg():
    p = local_cfg_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(LOCAL, indent=1), encoding="utf-8")


def device_name():
    return (LOCAL.get("device_name") or socket.gethostname() or "this-device").strip()


# --------------------------------------------------------------------------- shared storage (safe for several devices)

def default_data():
    return {
        "settings": {"steam_api_key": "", "steam_id": "", "openxbl_key": "", "country": "NL", "language": "english"},
        "games": {p: [] for p in PLATFORMS},
        "wishlist": [], "devices": {}, "synced": {}, "art": {}, "art_checked": {}, "epic_catalog": {},
        "achievements": {}, "ach_schema": {},
    }


def parse_data(text):
    saved = json.loads(text)
    data = default_data()
    data["settings"].update({k: v for k, v in saved.get("settings", {}).items() if k in data["settings"]})
    for p in PLATFORMS:
        data["games"][p] = saved.get("games", {}).get(p, [])
    for k in ("wishlist", "devices", "synced", "art", "art_checked", "epic_catalog", "achievements", "ach_schema"):
        data[k] = saved.get(k, data[k])
    return data


DATA = default_data()
_SIG = None          # (mtime, size) of the data file as we last loaded/saved it
_LOCK_DEPTH = 0


def file_sig():
    try:
        st = DATA_FILE.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def data_ok():
    try:
        return DATA_FILE.parent.is_dir()
    except OSError:
        return False


def reload_if_changed():
    """Pick up changes another device wrote to the shared file."""
    global DATA, _SIG
    sig = file_sig()
    if not sig or sig == _SIG:
        return
    for _ in range(10):  # the other device may be mid-write
        try:
            DATA = parse_data(DATA_FILE.read_text(encoding="utf-8"))
            _SIG = sig
            return
        except (OSError, ValueError):
            time.sleep(0.2)
    print(f"Warning: couldn't read {DATA_FILE}, keeping the last good copy in memory.")


def initial_load():
    global DATA, _SIG
    DATA, _SIG = default_data(), None
    if DATA_FILE.exists():
        try:
            DATA = parse_data(DATA_FILE.read_text(encoding="utf-8"))
            _SIG = file_sig()
        except ValueError as e:
            backup = DATA_FILE.with_name(DATA_FILE.stem + ".broken.json")
            shutil.copy(DATA_FILE, backup)
            print(f"Could not read {DATA_FILE.name} ({e}); saved a copy as {backup.name}")
        except OSError as e:
            print(f"Data folder not reachable: {e}")


def save():
    """Write the data file atomically. Call only inside mutate()."""
    global _SIG
    if not data_ok():
        raise UserError(f"Data folder not reachable: {DATA_FILE.parent}. Is the network drive connected?")
    tmp = DATA_FILE.with_name(f"{DATA_FILE.name}.{socket.gethostname()}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(DATA, indent=1, ensure_ascii=False), encoding="utf-8")
    for _ in range(25):
        try:
            os.replace(tmp, DATA_FILE)
            break
        except PermissionError:  # Windows/SMB: someone is reading it right now
            time.sleep(0.2)
    else:
        raise UserError("Couldn't write the data file - it stays in use by another program.")
    _SIG = file_sig()


@contextmanager
def mutate():
    """Lock the shared file across devices, load the latest version, then let the caller change + save."""
    global _LOCK_DEPTH
    with LOCK:
        lock = DATA_FILE.with_name(DATA_FILE.name + ".lock")
        if _LOCK_DEPTH == 0:
            if not data_ok():
                raise UserError(f"Data folder not reachable: {DATA_FILE.parent}. Is the network drive connected?")
            deadline = time.time() + 30
            while True:
                try:
                    fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    os.write(fd, f"{device_name()} pid {os.getpid()} at {time.ctime()}".encode())
                    os.close(fd)
                    break
                except FileExistsError:
                    try:
                        if time.time() - lock.stat().st_mtime > 120:  # left behind by a crashed device
                            lock.unlink()
                            continue
                    except OSError:
                        pass
                    if time.time() > deadline:
                        raise UserError("Another device is busy updating the shared data. Try again in a moment.")
                    time.sleep(0.2)
            reload_if_changed()
        _LOCK_DEPTH += 1
        try:
            yield
        finally:
            _LOCK_DEPTH -= 1
            if _LOCK_DEPTH == 0:
                try:
                    lock.unlink()
                except OSError:
                    pass


def upsert(platform, records, replace_source=None):
    """Add/update owned games for a platform. Optionally drop old entries from one source first."""
    with mutate():
        cur = DATA["games"][platform]
        if replace_source:
            cur = [g for g in cur if g.get("source") != replace_source]
        idx = {g["id"]: g for g in cur}
        for r in records:
            if r["id"] in idx:
                g = idx[r["id"]]
                for k, v in r.items():
                    if k != "source" and v is not None:
                        g[k] = v
            else:
                idx[r["id"]] = r
                cur.append(r)
        DATA["games"][platform] = cur
        DATA["synced"][platform] = int(time.time())
        save()


def prune_installed_only():
    """Drop games we only knew about because they were installed somewhere, and no longer are."""
    alive = set()
    for dv in DATA["devices"].values():
        for p, ids in dv.get("installed", {}).items():
            alive.update((p, i) for i in ids)
    for p in PLATFORMS:
        DATA["games"][p] = [g for g in DATA["games"][p]
                            if not (g.get("source") == "installed" and (p, g["id"]) not in alive)]


# --------------------------------------------------------------------------- name matching

EDITIONS = (r"(?:game of the year|goty|definitive|deluxe|digital deluxe|super deluxe|complete|ultimate|"
            r"gold|standard|premium|enhanced|anniversary|legendary|special|collector'?s|director'?s|"
            r"royal|launch|digital|deluxe digital|champions|platinum|maximum|remastered)")


def norm(name):
    """Turn a title into a matching key, so 'DOOM Eternal™ Deluxe Edition' == 'DOOM Eternal'."""
    s = re.sub(r"[\u2122\u00ae\u00a9]", "", name or "")
    s = s.replace("\u2019", "'").replace("\u2018", "'")
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    # Drop bracketed extras ("Hades (2018)" -> "hades"), unless that leaves nothing: a title such as
    # "[REDACTED]" is its own name, so then only the brackets themselves are removed.
    return _norm_rest(re.sub(r"\(.*?\)|\[.*?\]", " ", s)) or _norm_rest(s)


def _norm_rest(s):
    s = re.sub(rf"\b{EDITIONS}\s+(?:edition|version|cut|bundle)\b", " ", s)
    s = re.sub(r"\bgame of the year\b|\bgoty\b|\bdirector'?s cut\b", " ", s)
    s = re.sub(r"\b(?:for )?windows(?: 10| 11)?\b|\bpc\b", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


# --------------------------------------------------------------------------- http + images

def http_json(url, headers=None, timeout=30):
    h = {"User-Agent": "GameTracker/3.0", "Accept": "application/json"}
    h.update(headers or {})
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def steam_capsule(appid):
    return f"https://shared.cloudflare.steamstatic.com/store_item_assets/steam/apps/{appid}/capsule_184x69.jpg"


IMG_TTL = 7 * 86400          # cached images and "no artwork found" results are refreshed weekly
IMG_HOSTS = ("steamstatic.com", "steamcdn-a.akamaihd.net", "epicgames.com", "unrealengine.com")
ART_EVENT = threading.Event()


def img_dir():
    d = DATA_FILE.parent / "image_cache"
    d.mkdir(exist_ok=True)
    return d


def _img_type(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def get_image(url):
    """Return (bytes, content type) for an image URL, using the weekly on-disk cache."""
    pu = urllib.parse.urlparse(url or "")
    host = (pu.hostname or "").lower()
    if pu.scheme != "https" or not any(host == h or host.endswith("." + h) for h in IMG_HOSTS):
        return None
    try:
        d = img_dir()
    except OSError:
        d = None
    key = hashlib.sha1(url.encode("utf-8")).hexdigest()
    f = d / (key + ".img") if d else None
    miss = d / (key + ".missing") if d else None
    now = time.time()
    try:
        if f and f.exists() and now - f.stat().st_mtime < IMG_TTL:
            data = f.read_bytes()
            return data, _img_type(data)
        if f and not f.exists() and miss.exists() and now - miss.stat().st_mtime < IMG_TTL:
            return None
    except OSError:
        pass
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "GameTracker/3.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = r.read(5_000_001)
        if not data or len(data) > 5_000_000:
            raise ValueError("bad image size")
        if f:
            try:
                tmp = f.with_name(f"{f.name}.{socket.gethostname()}.{os.getpid()}.tmp")
                tmp.write_bytes(data)
                os.replace(tmp, f)
                if miss.exists():
                    miss.unlink()
            except OSError:
                pass
        return data, _img_type(data)
    except urllib.error.HTTPError as e:
        if e.code == 404 and miss:
            try:
                if f.exists():
                    f.unlink()
                miss.touch()
            except OSError:
                pass
            return None
    except Exception:
        pass
    try:
        if f and f.exists():  # offline: keep using the old copy, retry next time
            data = f.read_bytes()
            return data, _img_type(data)
    except OSError:
        pass
    return None


def cache_stats():
    try:
        files = list(img_dir().glob("*.img"))
        return {"files": len(files), "mb": round(sum(x.stat().st_size for x in files) / 1e6, 1),
                "path": str(img_dir()), "days": IMG_TTL // 86400}
    except OSError:
        return None


def clear_img_cache(_body=None):
    n = 0
    for x in img_dir().iterdir():
        if x.suffix in (".img", ".missing", ".tmp"):
            try:
                x.unlink()
                n += 1
            except OSError:
                pass
    return f"Image cache cleared ({n} files). Images download again as you browse."


def art_missing():
    """Games without artwork (on any launcher) that haven't been looked up recently: {match key: title}."""
    with LOCK:
        has_img = {norm(g["name"]) for p in PLATFORMS for g in DATA["games"][p]
                   if g.get("img") and "steamstatic.com" in g["img"]}
        stale = time.time() - IMG_TTL
        out = {}
        for p in PLATFORMS:
            for g in DATA["games"][p]:
                k = norm(g["name"])
                if k and k not in has_img and (k not in DATA["art"] or (
                        DATA["art"][k] == "" and DATA["art_checked"].get(k, 0) < stale)):
                    out.setdefault(k, g["name"])
        return out


def art_worker():
    """Find a Steam store page with exactly the same title and borrow its capsule image."""
    while True:
        ART_EVENT.wait()
        ART_EVENT.clear()
        cc = (DATA["settings"].get("country") or "NL").upper()
        failures, found = 0, {}

        def flush():
            if found:
                try:
                    with mutate():
                        for k, v in found.items():
                            DATA["art"][k] = v
                            DATA["art_checked"][k] = int(time.time())
                        save()
                    found.clear()
                except UserError as e:
                    print("Artwork not saved:", e)
        for k, name in art_missing().items():
            try:
                r = http_json("https://store.steampowered.com/api/storesearch/?"
                              + urllib.parse.urlencode({"term": name, "cc": cc, "l": "english"}), timeout=15)
            except Exception:
                failures += 1
                if failures >= 5:  # offline or rate limited: try again on the next trigger
                    break
                continue
            hit = next((it for it in r.get("items", []) if norm(it.get("name", "")) == k), None)
            found[k] = steam_capsule(hit["id"]) if hit else ""  # "" = looked up, nothing found
            if len(found) >= 10:
                flush()
            time.sleep(0.3)
        flush()


# --------------------------------------------------------------------------- cloud syncs (Steam / wishlist / Xbox)

def resolve_steam_id():
    s = DATA["settings"]
    raw = (s.get("steam_id") or "").strip().rstrip("/")
    if not raw:
        raise UserError("Add your SteamID or Steam profile URL in Settings first.")
    m = re.search(r"/profiles/(\d{17})", raw)
    if m:
        return m.group(1)
    if re.fullmatch(r"\d{17}", raw):
        return raw
    vanity = raw.split("/id/")[-1].split("/")[0] if "/id/" in raw else raw
    if not s.get("steam_api_key"):
        raise UserError("Add your Steam Web API key to look up a custom profile name.")
    q = urllib.parse.urlencode({"key": s["steam_api_key"], "vanityurl": vanity})
    r = http_json(f"https://api.steampowered.com/ISteamUser/ResolveVanityURL/v1/?{q}")["response"]
    if r.get("success") != 1:
        raise UserError(f"Couldn't find a Steam profile called '{vanity}'.")
    with mutate():
        DATA["settings"]["steam_id"] = r["steamid"]
        save()
    return r["steamid"]


def sync_steam(_body):
    with LOCK:
        reload_if_changed()
    s = DATA["settings"]
    if not s.get("steam_api_key"):
        raise UserError("Add your Steam Web API key in Settings first.")
    sid = resolve_steam_id()
    q = urllib.parse.urlencode({"key": s["steam_api_key"], "steamid": sid, "include_appinfo": 1,
                                "include_played_free_games": 1, "format": "json"})
    resp = http_json(f"https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/?{q}").get("response", {})
    games = resp.get("games", [])
    if not games:
        raise UserError("Steam returned no games. Set 'Game details' to Public in your Steam "
                        "profile privacy settings, then try again.")
    recs = [{"id": str(g["appid"]), "name": g.get("name") or f"App {g['appid']}", "source": "api",
             "playtime_min": g.get("playtime_forever", 0), "last_played": g.get("rtime_last_played") or None,
             "launch": f"steam://rungameid/{g['appid']}", "img": steam_capsule(g["appid"])} for g in games]
    upsert("steam", recs, replace_source="api")
    return f"Steam: {len(recs)} games"


STORE_TYPES = {0: "game", 2: "game", 4: "dlc", 1: "other", 3: "other", 5: "other", 6: "other", 7: "other",
               11: "other", 13: "other"}  # Steam store item types: 0 game, 4 DLC, 11 soundtrack, 6 software ...


def sync_wishlist(_body):
    with LOCK:
        reload_if_changed()
    s = DATA["settings"]
    sid = resolve_steam_id()
    params = {"steamid": sid}
    if s.get("steam_api_key"):
        params["key"] = s["steam_api_key"]
    items = http_json("https://api.steampowered.com/IWishlistService/GetWishlist/v1/?"
                      + urllib.parse.urlencode(params)).get("response", {}).get("items", [])
    details, parents_known = {}, {}
    appids = [it["appid"] for it in items]
    cc, lang = (s.get("country") or "NL").upper(), s.get("language") or "english"
    for i in range(0, len(appids), 50):
        inp = {"ids": [{"appid": a} for a in appids[i:i + 50]],
               "context": {"language": lang, "country_code": cc, "steam_realm": 1},
               "data_request": {"include_release": True, "include_basic_info": True}}
        try:
            r = http_json("https://api.steampowered.com/IStoreBrowseService/GetItems/v1/?"
                          + urllib.parse.urlencode({"input_json": json.dumps(inp)}))
            for si in r.get("response", {}).get("store_items", []):
                details[si.get("appid") or si.get("id")] = si
        except Exception as e:
            print("Store details batch failed:", e)
    out = []
    for it in items:
        a = it["appid"]
        d = details.get(a, {})
        bpo = d.get("best_purchase_option") or {}
        rel = d.get("release") or {}
        name = d.get("name")
        kind = STORE_TYPES.get(d.get("type")) if d.get("type") is not None else None
        parent = (d.get("related_items") or {}).get("parent_appid")
        info = None
        if not name or (kind == "dlc" and not parent):
            try:  # fallback, one request per item: name/price if missing, base game of a DLC
                ad = http_json(f"https://store.steampowered.com/api/appdetails?appids={a}&cc={cc}&l={lang}")
                info = ad.get(str(a), {}).get("data", {}) or {}
            except Exception:
                info = {}
            kind = kind or {"game": "game", "dlc": "dlc"}.get(info.get("type"), "other" if info.get("type") else None)
            full = info.get("fullgame") or {}
            if full.get("appid"):
                parent = parent or int(full["appid"])
                parents_known[int(full["appid"])] = full.get("name")
        if kind is None:
            kind = "dlc" if parent else "game"
        if not name and info:
            try:
                name = info.get("name")
                po = info.get("price_overview") or {}
                bpo = {"formatted_final_price": po.get("final_formatted"),
                       "formatted_original_price": po.get("initial_formatted") if po.get("discount_percent") else None,
                       "discount_pct": po.get("discount_percent"), "final_price_in_cents": po.get("final")}
            except Exception:
                pass
        cents = bpo.get("final_price_in_cents")
        out.append({
            "appid": a, "name": name or f"App {a}", "priority": it.get("priority"),
            "date_added": it.get("date_added"), "img": steam_capsule(a),
            "price": bpo.get("formatted_final_price") or ("Free" if d.get("is_free") else None),
            "original_price": bpo.get("formatted_original_price"),
            "price_cents": int(cents) if cents not in (None, "") else None,
            "discount": bpo.get("discount_pct") or 0, "coming_soon": bool(rel.get("is_coming_soon")),
            "kind": kind, "parent_appid": int(parent) if parent else None,
        })
    # Names of the base games the wishlisted DLC belongs to
    with LOCK:
        names = {int(g["id"]): g["name"] for g in DATA["games"]["steam"] if str(g["id"]).isdigit()}
    names.update({w["appid"]: w["name"] for w in out})
    names.update({k: v for k, v in parents_known.items() if v})
    missing = sorted({w["parent_appid"] for w in out if w["parent_appid"] and w["parent_appid"] not in names})
    for i in range(0, len(missing), 50):
        inp = {"ids": [{"appid": a} for a in missing[i:i + 50]],
               "context": {"language": lang, "country_code": cc, "steam_realm": 1}, "data_request": {}}
        try:
            r = http_json("https://api.steampowered.com/IStoreBrowseService/GetItems/v1/?"
                          + urllib.parse.urlencode({"input_json": json.dumps(inp)}))
            for si in r.get("response", {}).get("store_items", []):
                if si.get("name"):
                    names[si.get("appid") or si.get("id")] = si["name"]
        except Exception as e:
            print("Base game names lookup failed:", e)
    for w in out:
        w["parent_name"] = names.get(w["parent_appid"]) if w["parent_appid"] else None
    with mutate():
        DATA["wishlist"] = out
        DATA["synced"]["wishlist"] = int(time.time())
        save()
    if not out:
        return "Wishlist is empty (or private: set 'Game details' to Public in Steam privacy settings)."
    n = {k: sum(1 for w in out if w["kind"] == k) for k in ("game", "dlc", "other")}
    return f"Wishlist: {n['game']} games, {n['dlc']} DLC" + (f", {n['other']} other" if n["other"] else "")


def sync_xbox(_body):
    with LOCK:
        reload_if_changed()
    key = DATA["settings"].get("openxbl_key")
    if not key:
        raise UserError("Xbox history needs an OpenXBL key (free at xbl.io). Installed Xbox PC games are "
                        "still picked up when you scan a device.")
    r = http_json("https://xbl.io/api/v2/player/titleHistory", headers={"X-Authorization": key})
    titles = r.get("titles") or r.get("content", {}).get("titles") or []
    recs = []
    for t in titles:
        if str(t.get("type", "Game")).lower() != "game":
            continue
        last = (t.get("titleHistory") or {}).get("lastTimePlayed")
        ts = None
        if last:
            try:
                ts = int(time.mktime(time.strptime(last[:19], "%Y-%m-%dT%H:%M:%S")))
            except Exception:
                pass
        recs.append({"id": str(t.get("titleId") or t.get("name")), "name": t.get("name", "?"),
                     "source": "api", "last_played": ts, "devices": t.get("devices") or []})
    upsert("xbox", recs, replace_source="api")
    return f"Xbox: {len(recs)} games from your Xbox history"


# --------------------------------------------------------------------------- Steam achievements
# Progress for owned Steam games, and for games owned elsewhere: how many achievements the Steam version has.
# Runs as a background job (one request per game); later runs only refetch games played since the last check.

ACH_JOB = {"running": False, "done": 0, "total": 0, "msg": "", "started": 0}
ACH_REFRESH = 30 * 86400        # recheck at least monthly (games get new achievements with DLC/updates)
ACH_NONE_REFRESH = 90 * 86400   # games without achievements: recheck every 3 months


def steam_appid_from_art(url):
    m = re.search(r"/apps/(\d+)/", url or "")
    return m.group(1) if m else None


def ach_todo():
    """Which Steam games need their progress (re)loaded, and which Steam versions of non-Steam games need a count."""
    with LOCK:
        reload_if_changed()
        d = json.loads(json.dumps({k: DATA[k] for k in ("games", "art", "achievements", "ach_schema")}))
    now = time.time()
    players = []
    for g in d["games"]["steam"]:
        if g.get("source") != "api":
            continue
        a = d["achievements"].get(g["id"])
        lp = g.get("last_played") or 0
        if (not a or (a.get("total") == 0 and now - a.get("fetched", 0) > ACH_NONE_REFRESH)
                or (a.get("total") and (lp > a.get("lp", 0) or now - a.get("fetched", 0) > ACH_REFRESH))):
            players.append((lp, g["id"]))
    players = [appid for _, appid in sorted(players, reverse=True)]  # most recently played first
    steam_keys = {norm(g["name"]) for g in d["games"]["steam"]}
    other_keys = {norm(g["name"]) for p in PLATFORMS[1:] for g in d["games"][p]}
    schemas = set()
    for k, url in d["art"].items():
        appid = steam_appid_from_art(url)
        if appid and k in other_keys and k not in steam_keys:
            sc = d["ach_schema"].get(appid)
            if not sc or now - sc.get("fetched", 0) > ACH_REFRESH:
                schemas.add(appid)
    return players, sorted(schemas)


class SteamRateLimited(Exception):
    pass


def _steam_get(url):
    try:
        return http_json(url, timeout=20)
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
        except Exception:
            body = {}
        if e.code == 429:
            raise SteamRateLimited()
        return {"_http": e.code, **body}


def fetch_player_achievements(appid, key, sid):
    r = _steam_get("https://api.steampowered.com/ISteamUserStats/GetPlayerAchievements/v1/?"
                   + urllib.parse.urlencode({"appid": appid, "steamid": sid, "key": key}))
    ps = r.get("playerstats") or {}
    err = str(ps.get("error") or "")
    if r.get("_http") == 403 or "not public" in err.lower():
        raise UserError("Steam won't share your achievements: set 'Game details' to Public in your Steam privacy settings.")
    if not ps.get("success", True) or r.get("_http"):
        if "no stats" in err.lower() or r.get("_http") == 400:
            return {"done": 0, "total": 0}
        raise RuntimeError(err or f"HTTP {r.get('_http')}")
    achs = ps.get("achievements") or []
    done = [a for a in achs if a.get("achieved")]
    return {"done": len(done), "total": len(achs),
            "last_unlock": max((a.get("unlocktime") or 0 for a in done), default=0) or None}


def fetch_schema_count(appid, key):
    r = _steam_get("https://api.steampowered.com/ISteamUserStats/GetSchemaForGame/v2/?"
                   + urllib.parse.urlencode({"appid": appid, "key": key}))
    if r.get("_http") and r.get("_http") != 400:
        raise RuntimeError(f"HTTP {r['_http']}")
    achs = ((r.get("game") or {}).get("availableGameStats") or {}).get("achievements") or []
    return {"total": len(achs)}


def ach_worker(players, schemas, key, sid):
    results, schema_results, errors = {}, {}, 0
    lp_of = {g["id"]: g.get("last_played") or 0 for g in DATA["games"]["steam"]}

    def flush():
        if not results and not schema_results:
            return
        with mutate():
            now = int(time.time())
            for appid, r in results.items():
                DATA["achievements"][appid] = dict(r, fetched=now, lp=lp_of.get(appid, 0))
            for appid, r in schema_results.items():
                DATA["ach_schema"][appid] = dict(r, fetched=now)
            DATA["synced"]["achievements"] = now
            save()
        results.clear()
        schema_results.clear()

    jobs = [("p", a) for a in players] + [("s", a) for a in schemas]
    try:
        for kind, appid in jobs:
            for attempt in range(2):
                try:
                    if kind == "p":
                        results[appid] = fetch_player_achievements(appid, key, sid)
                    else:
                        schema_results[appid] = fetch_schema_count(appid, key)
                    errors = 0
                    break
                except SteamRateLimited:
                    if attempt:
                        raise
                    ACH_JOB["msg"] = "Steam asked to slow down, waiting a minute…"
                    time.sleep(60)
                    ACH_JOB["msg"] = ""
                except UserError:
                    raise
                except Exception as e:
                    errors += 1
                    print(f"Achievements for {appid} failed: {e}")
                    if errors >= 8:
                        raise UserError("Too many errors talking to Steam; try again later.")
                    break
            ACH_JOB["done"] += 1
            if len(results) + len(schema_results) >= 20:
                flush()
            time.sleep(0.15)
        flush()
        ACH_JOB["msg"] = f"Achievements updated for {len(jobs)} game{'s' if len(jobs) != 1 else ''}"
    except SteamRateLimited:
        flush()
        ACH_JOB["msg"] = "Steam rate limit reached; the rest is fetched on the next sync."
    except UserError as e:
        flush()
        ACH_JOB["msg"] = str(e)
    except Exception as e:
        ACH_JOB["msg"] = f"Achievement update stopped: {e}"
    finally:
        ACH_JOB["running"] = False


def sync_achievements(_body):
    if ACH_JOB["running"]:
        return f"Achievements are already updating ({ACH_JOB['done']}/{ACH_JOB['total']})."
    with LOCK:
        reload_if_changed()
    s = DATA["settings"]
    if not s.get("steam_api_key"):
        raise UserError("Add your Steam Web API key in Settings first.")
    sid = resolve_steam_id()
    players, schemas = ach_todo()
    if not players and not schemas:
        return "Achievements are up to date."
    ACH_JOB.update(running=True, done=0, total=len(players) + len(schemas), msg="", started=int(time.time()))
    threading.Thread(target=ach_worker, args=(players, schemas, s["steam_api_key"], sid), daemon=True).start()
    parts = []
    if players:
        parts.append(f"{len(players)} Steam game{'s' if len(players) != 1 else ''}")
    if schemas:
        parts.append(f"{len(schemas)} Steam version{'s' if len(schemas) != 1 else ''} of your other games")
    return "Updating achievements for " + " and ".join(parts) + " in the background…"


# --------------------------------------------------------------------------- Epic account (full owned library)
# Same login flow as the open-source launchers Legendary/Heroic: the user signs in on epicgames.com,
# pastes the one-time authorization code here, and we keep a refresh token in THIS device's local config.

EPIC_CLIENT = ("34a02cf8f4414e29b15921876da36f9a", "daafbccc737745039dffe53d94fc76cf")  # Epic launcher's public client
EPIC_UA = "UELauncher/17.0.1-37584233+++Portal+Release-Live Windows/10.0.22621.1.256.64bit"
EPIC_OAUTH = "https://account-public-service-prod03.ol.epicgames.com/account/api/oauth/token"
EPIC_LOGIN_URL = ("https://www.epicgames.com/id/login?redirectUrl=" + urllib.parse.quote(
    f"https://www.epicgames.com/id/api/redirect?clientId={EPIC_CLIENT[0]}&responseType=code", safe=""))


class EpicAuthError(Exception):
    pass


def epic_token(**form):
    data = urllib.parse.urlencode(dict(form, token_type="eg1")).encode()
    auth = base64.b64encode(f"{EPIC_CLIENT[0]}:{EPIC_CLIENT[1]}".encode()).decode()
    req = urllib.request.Request(EPIC_OAUTH, data=data, method="POST", headers={
        "Authorization": "Basic " + auth, "Content-Type": "application/x-www-form-urlencoded", "User-Agent": EPIC_UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode("utf-8"))
            msg = err.get("errorMessage") or err.get("errorCode") or f"HTTP {e.code}"
        except Exception:
            msg = f"HTTP {e.code}"
        raise EpicAuthError(msg)


def epic_save_session(tok):
    LOCAL["epic"] = {"refresh_token": tok["refresh_token"], "account_id": tok.get("account_id"),
                     "display_name": tok.get("displayName") or (LOCAL.get("epic") or {}).get("display_name"),
                     "refresh_expires_at": tok.get("refresh_expires_at")}
    save_local_cfg()


def epic_connect(body):
    raw = str(body.get("code") or "")
    m = (re.search(r'authorizationCode"?\s*[:=]\s*"?([0-9a-fA-F]{32})', raw)
         or re.search(r"[?&]code=([0-9a-fA-F]{32})", raw) or re.fullmatch(r"\s*([0-9a-fA-F]{32})\s*", raw))
    if not m:
        raise UserError("Paste the authorizationCode from the Epic page (32 letters/digits). If it shows "
                        "\"authorizationCode\": null, log in on that page first and reload it.")
    try:
        tok = epic_token(grant_type="authorization_code", code=m.group(1))
    except EpicAuthError as e:
        raise UserError(f"Epic didn't accept that code ({e}). A code works once and expires after a few "
                        f"minutes: open the Epic login page again for a fresh one.")
    epic_save_session(tok)
    return f"Connected Epic account '{tok.get('displayName', '?')}'. " + sync_epic({})


def epic_disconnect(_body):
    LOCAL.pop("epic", None)
    save_local_cfg()
    return "Epic account disconnected on this device (your synced Epic games stay in the library)."


def epic_item_info(it):
    cats = [c.get("path", "") for c in it.get("categories") or []]
    is_game = bool(it.get("title")) and not it.get("mainGameItem") and not any(
        c.startswith("addons") or c == "digitalextras" for c in cats)
    imgs = {k.get("type"): k.get("url") for k in it.get("keyImages") or [] if k.get("url")}
    img = next((imgs[t] for t in ("DieselGameBoxWide", "OfferImageWide", "DieselGameBox", "DieselStoreFrontWide",
                                  "Thumbnail", "DieselGameBoxTall") if imgs.get(t)), None)
    if img and "epicgames.com" in img:  # ask Epic's CDN for a small version
        img += ("&" if "?" in img else "?") + "h=100&w=270&resize=1"
    return {"title": it.get("title"), "game": is_game, "img": img}


def sync_epic(_body):
    sess = LOCAL.get("epic")
    if not sess:
        raise UserError("Connect your Epic account in Settings first (or scan a PC with the Epic launcher).")
    try:
        tok = epic_token(grant_type="refresh_token", refresh_token=sess["refresh_token"])
    except EpicAuthError:
        LOCAL.pop("epic", None)
        save_local_cfg()
        raise UserError("Your Epic login has expired. Connect your Epic account again in Settings.")
    epic_save_session(tok)  # Epic hands out a new refresh token every time
    h = {"Authorization": "bearer " + tok["access_token"], "User-Agent": EPIC_UA}
    records, cursor = [], None
    for _ in range(200):
        q = {"includeMetadata": "true"}
        if cursor:
            q["cursor"] = cursor
        r = http_json("https://library-service.live.use1a.on.epicgames.com/library/api/public/items?"
                      + urllib.parse.urlencode(q), headers=h)
        records += r.get("records") or []
        cursor = (r.get("responseMetadata") or {}).get("nextCursor")
        if not cursor:
            break
    recs = [x for x in records if x.get("namespace") not in (None, "ue") and x.get("appName")
            and x.get("catalogItemId") and x.get("recordType", "APPLICATION") == "APPLICATION"]
    with LOCK:
        reload_if_changed()
        cat = dict(DATA.get("epic_catalog") or {})
    need = {}
    for x in recs:
        if x["catalogItemId"] not in cat:
            need.setdefault(x["namespace"], []).append(x["catalogItemId"])
    cc = (DATA["settings"].get("country") or "NL").upper()

    def fetch(item):
        ns, ids = item
        out = {}
        for i in range(0, len(ids), 50):
            q = [("id", c) for c in ids[i:i + 50]] + [("includeDLCDetails", "true"),
                                                      ("includeMainGameDetails", "true"), ("country", cc), ("locale", "en-US")]
            try:
                r = http_json("https://catalog-public-service-prod06.ol.epicgames.com/catalog/api/shared/namespace/"
                              + urllib.parse.quote(ns, safe="") + "/bulk/items?" + urllib.parse.urlencode(q), headers=h)
            except Exception as e:
                print("Epic catalog lookup failed for", ns, e)
                continue
            for cid, it in (r or {}).items():
                if isinstance(it, dict):
                    out[cid] = epic_item_info(it)
        return out
    with ThreadPoolExecutor(6) as ex:
        for res in ex.map(fetch, need.items()):
            cat.update(res)
    games, seen, unknown = [], set(), 0
    for x in recs:
        info = cat.get(x["catalogItemId"])
        if not info:
            unknown += 1
            continue
        if not info["game"] or x["appName"] in seen:
            continue
        seen.add(x["appName"])
        games.append({"id": x["appName"], "name": info["title"], "source": "account", "img": info.get("img"),
                      "launch": f"com.epicgames.launcher://apps/{x['namespace']}%3A{x['catalogItemId']}%3A"
                                f"{x['appName']}?action=launch&silent=true"})
    if need:
        with mutate():
            DATA["epic_catalog"].update({k: v for k, v in cat.items() if k not in DATA["epic_catalog"]})
            save()
    if not games and recs:
        raise UserError("Epic returned your library, but no game details could be loaded. Try again later.")
    upsert("epic", games, replace_source="account")
    extra = len(recs) - len(games) - unknown
    msg = f"Epic: {len(games)} games from account '{LOCAL['epic'].get('display_name') or '?'}'"
    if extra > 0:
        msg += f" ({extra} DLC/add-ons skipped)"
    if unknown:
        msg += f"; {unknown} items couldn't be looked up, they'll be retried next sync"
    return msg


# --------------------------------------------------------------------------- device scan (this PC / Deck)

def device_os():
    try:
        if "steamos" in Path("/etc/os-release").read_text().lower():
            return "SteamOS"
    except Exception:
        pass
    return f"{_pf.system()} {_pf.release()}".strip()


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return None


def steam_root():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            p = Path(winreg.QueryValueEx(k, "SteamPath")[0])
            if p.exists():
                return p
    except Exception:
        pass
    for p in [Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Steam",
              Path.home() / ".steam" / "steam", Path.home() / ".local" / "share" / "Steam",
              Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / "data" / "Steam",
              Path.home() / "Library" / "Application Support" / "Steam"]:
        if p.exists():
            return p
    return None


def scan_steam():
    root = steam_root()
    if not root:
        return []
    libs = {root.resolve()}
    vdf = root / "steamapps" / "libraryfolders.vdf"
    if vdf.exists():
        for m in re.finditer(r'"path"\s+"([^"]+)"', vdf.read_text(encoding="utf-8", errors="ignore")):
            try:
                libs.add(Path(m.group(1).replace("\\\\", "\\")).resolve())
            except OSError:
                pass
    out, seen = [], set()
    for lib in libs:
        for acf in (lib / "steamapps").glob("appmanifest_*.acf"):
            t = acf.read_text(encoding="utf-8", errors="ignore")
            a = re.search(r'"appid"\s+"(\d+)"', t)
            n = re.search(r'"name"\s+"([^"]+)"', t)
            if not a or not n or a.group(1) in seen or re.search(
                    r"Redistributable|Steam Linux Runtime|^Proton|Steamworks|SteamVR", n.group(1)):
                continue
            seen.add(a.group(1))
            out.append({"id": a.group(1), "name": n.group(1), "launch": f"steam://rungameid/{a.group(1)}",
                        "img": steam_capsule(a.group(1))})
    return out


TITLE_KEYS = ("app_title", "title", "DisplayName", "displayName", "name", "Name", "gameName", "productName")
ID_KEYS = ("app_name", "AppName", "titleId", "productId", "appid", "app_id", "id")


def extract_titles(obj):
    """Pull (id, title) pairs out of most game-library JSON exports."""
    if isinstance(obj, dict):
        for k in ("library", "games", "titles", "items", "data", "products", "result"):
            if isinstance(obj.get(k), list):
                return extract_titles(obj[k])
        obj = [obj]
    out = []
    if isinstance(obj, list):
        for it in obj:
            if isinstance(it, str) and it.strip():
                out.append((None, it.strip()))
            elif isinstance(it, dict):
                inst = it.get("install") if isinstance(it.get("install"), dict) else {}
                if it.get("is_dlc") or inst.get("is_dlc") or str(it.get("type", "")).lower() == "dlc":
                    continue
                t = next((it[k] for k in TITLE_KEYS if isinstance(it.get(k), str) and it[k].strip()), None)
                if t:
                    i = next((str(it[k]) for k in ID_KEYS if it.get(k) not in (None, "")), None)
                    out.append((i, t.strip()))
    return out


def heroic_dirs():
    appdata = os.environ.get("APPDATA")
    dirs = [Path(appdata) / "heroic"] if appdata else []
    dirs += [Path.home() / ".config" / "heroic",
             Path.home() / ".var" / "app" / "com.heroicgameslauncher.hgl" / "config" / "heroic"]
    return [d for d in dirs if d.exists()]


def _first(d, *keys):
    """First non-empty value among several possible field names (case-insensitive)."""
    low = {k.lower(): v for k, v in d.items()} if isinstance(d, dict) else {}
    for k in keys:
        v = low.get(k.lower())
        if v not in (None, "", [], {}):
            return v
    return None


def epic_v2_root():
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "com.epicgames.eglv2"


def scan_epic_v2():
    """New Epic Games Launcher (rewrite from Oct 2026): an append-only log of installations plus a catalog cache.
    Returns (installed records, note) or (None, None) if the new launcher isn't present."""
    root = epic_v2_root()
    log = root / "installations.jsonl"
    if not log.exists():
        return None, None
    latest, ever_complete = {}, set()
    for line in log.read_text(encoding="utf-8", errors="ignore").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        iid = _first(rec, "installationId") if isinstance(rec, dict) else None
        if not iid:
            continue  # header line
        if rec.get("deleted"):
            latest[iid] = {"deleted": True}
            ever_complete.discard(iid)
            continue
        merged = dict(latest.get(iid) or {})
        merged.pop("deleted", None)
        merged.update(rec)  # later lines win
        latest[iid] = merged
        if rec.get("complete") is not False:
            ever_complete.add(iid)
    # Titles + artwork from the launcher's own catalog cache: { items: { itemId: { item: {...} } } }
    by_item, by_app = {}, {}
    cache = read_json(root / "cache" / "prod" / "catalog-cache.json") or {}
    for item_id, wrap in (cache.get("items") or {}).items():
        it = wrap.get("item", wrap) if isinstance(wrap, dict) else {}
        if not isinstance(it, dict) or not it.get("title"):
            continue
        by_item[item_id] = it
        for ri in it.get("releaseInfo") or []:
            if isinstance(ri, dict) and ri.get("appId"):
                by_app[ri["appId"]] = it
    out, dlc, partial = [], 0, 0
    for iid, r in latest.items():
        if r.get("deleted"):
            continue
        if _first(r, "parentInstallationId"):
            dlc += 1
            continue
        if iid not in ever_complete:
            partial += 1
            continue
        app = _first(r, "artifactId", "appName", "app_name", "AppName")
        item_id = _first(r, "catalogItemId", "itemId", "catalog_item_id")
        it = by_item.get(item_id) or by_app.get(app) or {}
        cats = [c.get("path", "") for c in it.get("categories") or [] if isinstance(c, dict)]
        if it.get("mainGameItem") or any(c.startswith("addons") for c in cats):
            dlc += 1
            continue
        path = _first(r, "installLocation", "installPath", "installDir", "path", "location")
        title = it.get("title") or (re.split(r"[\\/]", str(path).rstrip("/\\"))[-1] if path else None) or app or iid
        img = epic_item_info(it)["img"] if it else None
        gid = app or f"eglv2:{iid}"
        out.append({"id": gid, "name": title, "img": img,
                    "launch": f"com.epicgames.launcher://apps/{app}?action=launch&silent=true" if app else None})
    note = f"Epic launcher (new): {len(out)} installed games"
    if dlc:
        note += f", {dlc} DLC skipped"
    if partial:
        note += f", {partial} unfinished downloads skipped"
    return out, note


def scan_epic():
    installed, owned, notes = {}, {}, []
    v2, v2_note = scan_epic_v2()
    if v2 is not None:
        notes.append(v2_note)
        for r in v2:
            installed[r["id"]] = r
    mdir = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests"
    if os.name == "nt" and not mdir.exists() and v2 is None:
        notes.append(f"Epic launcher: no install records found (neither {mdir} nor {epic_v2_root()} exists)")
    if mdir.exists():
        files = list(mdir.glob("*.item"))
        skipped = 0
        for f in files:
            m = read_json(f) or {}
            app, cats = m.get("AppName"), m.get("AppCategories") or []
            if not app or m.get("MainGameAppName") not in (None, "", app) or (cats and "games" not in cats):
                skipped += 1
                continue
            installed[app] = {"id": app, "name": m.get("DisplayName") or app, "launch": (
                f"com.epicgames.launcher://apps/{m.get('CatalogNamespace', '')}%3A"
                f"{m.get('CatalogItemId', '')}%3A{app}?action=launch&silent=true")}
        notes.append(f"Epic launcher (classic): {len(files)} install records, {len(files) - skipped} games"
                     + (f", {skipped} DLC/tools skipped" if skipped else ""))
    inst_files = [Path.home() / ".config" / "legendary" / "installed.json"]
    inst_files += [d / "legendaryConfig" / "legendary" / "installed.json" for d in heroic_dirs()]
    for f in inst_files:
        data = read_json(f) if f.exists() else None
        if isinstance(data, dict):
            for app, v in data.items():
                if isinstance(v, dict) and not v.get("is_dlc"):
                    installed.setdefault(app, {"id": app, "name": v.get("title") or app,
                                               "launch": f"heroic://launch/legendary/{app}"})
    exe = shutil.which("legendary")
    if exe:
        try:
            r = subprocess.run([exe, "list", "--json"], capture_output=True, text=True, timeout=180)
            if r.returncode == 0 and r.stdout.strip():
                for i, t in extract_titles(json.loads(r.stdout)):
                    owned[i or f"imp:{norm(t)}"] = {"id": i or f"imp:{norm(t)}", "name": t, "source": "launcher"}
        except Exception as e:
            notes.append(f"Legendary failed: {e}")
    for d in heroic_dirs():
        data = read_json(d / "store_cache" / "legendary_library.json")
        for i, t in (extract_titles(data) if data else []):
            owned.setdefault(i or f"imp:{norm(t)}", {"id": i or f"imp:{norm(t)}", "name": t, "source": "launcher"})
    return list(installed.values()), list(owned.values()), notes


def scan_ubisoft():
    try:
        import winreg
    except ImportError:
        return []
    out = []
    for path in (r"SOFTWARE\WOW6432Node\Ubisoft\Launcher\Installs", r"SOFTWARE\Ubisoft\Launcher\Installs"):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as root:
                i = 0
                while True:
                    try:
                        gid = winreg.EnumKey(root, i)
                    except OSError:
                        break
                    i += 1
                    try:
                        with winreg.OpenKey(root, gid) as k:
                            d = winreg.QueryValueEx(k, "InstallDir")[0]
                    except OSError:
                        continue
                    name = Path(d.rstrip("/\\")).name
                    if name:
                        out.append({"id": gid, "name": name, "launch": f"uplay://launch/{gid}/0"})
            break
        except OSError:
            continue
    return out


def scan_xbox_local():
    out = []
    if os.name != "nt":
        return out
    for drive in string.ascii_uppercase:
        base = Path(f"{drive}:\\XboxGames")
        try:
            if base.is_dir():
                for d in base.iterdir():
                    if d.is_dir() and d.name.lower() not in ("gamesave", ".gamingroot"):
                        out.append({"id": f"local:{norm(d.name)}", "name": d.name})
        except OSError:
            continue
    return out


def scan_device(_body=None):
    """Scan this device's launchers and store which games are installed here."""
    e_inst, e_owned, notes = scan_epic()
    installed = {"steam": scan_steam(), "epic": e_inst, "ubisoft": scan_ubisoft(), "xbox": scan_xbox_local()}
    name = device_name()
    if e_owned:
        upsert("epic", e_owned)
    with mutate():
        DATA["devices"][name] = {"os": device_os(), "last_seen": int(time.time()),
                                 "installed": {p: [r["id"] for r in installed[p]] for p in PLATFORMS}}
        for p in PLATFORMS:
            idx = {g["id"]: g for g in DATA["games"][p]}
            for r in installed[p]:
                if r["id"] in idx:
                    g = idx[r["id"]]
                    if not g.get("launch") and r.get("launch"):
                        g["launch"] = r["launch"]
                else:
                    g = {k: r.get(k) for k in ("id", "name", "launch", "img")}
                    g["source"] = "installed"
                    DATA["games"][p].append(g)
                    idx[g["id"]] = g
        prune_installed_only()
        DATA["synced"]["device:" + name] = int(time.time())
        save()
    counts = ", ".join(f"{len(installed[p])} {p}" for p in PLATFORMS if installed[p])
    msg = f"{name}: {counts or 'no installed games found'}"
    if e_owned:
        msg += f"; {len(e_owned)} owned Epic games"
    return msg + (" (" + "; ".join(notes) + ")" if notes else "")


def remove_device(body):
    with mutate():
        DATA["devices"].pop(body.get("device"), None)
        DATA["synced"].pop("device:" + str(body.get("device")), None)
        prune_installed_only()
        save()
    return f"Removed device {body.get('device')}"


# --------------------------------------------------------------------------- import / settings / misc

def parse_text(text):
    text = (text or "").strip()
    if not text:
        return []
    if text[0] in "[{":
        try:
            return extract_titles(json.loads(text))
        except json.JSONDecodeError:
            pass
    lines = text.splitlines()
    first = lines[0].lower()
    delim = next((d for d in ("\t", ";", ",") if d in lines[0]), None)
    if delim and any(w in first for w in ("name", "title", "game")):
        rows = list(csv.DictReader(io.StringIO(text), delimiter=delim))
        col = next((c for c in rows[0].keys() if c and c.strip().lower() in
                    ("name", "title", "game", "game name", "game title")), None) if rows else None
        if col:
            return [(None, r[col].strip()) for r in rows if r.get(col) and r[col].strip()]
    out = []
    for ln in lines:
        ln = re.sub(r"^\s*(?:[-*\u2022]|\d+[.)])\s*", "", ln).strip()
        if ln:
            out.append((None, ln))
    return out


def import_games(body):
    platform = body.get("platform")
    if platform not in PLATFORMS:
        raise UserError("Pick a platform to import into.")
    pairs = parse_text(body.get("text", ""))
    if not pairs:
        raise UserError("Didn't find any game titles in that text/file.")
    upsert(platform, [{"id": i or f"imp:{norm(t) or t.lower()}", "name": t, "source": "import"} for i, t in pairs])
    return f"Imported {len(pairs)} games into {platform.title()}"


def remove_game(body):
    p, ids = body.get("platform"), body.get("ids") or [body.get("id")]
    if p not in PLATFORMS:
        raise UserError("Unknown platform")
    with mutate():
        before = len(DATA["games"][p])
        DATA["games"][p] = [g for g in DATA["games"][p] if g["id"] not in ids]
        removed = before - len(DATA["games"][p])
        save()
    if not removed:
        raise UserError("That game was already removed.")
    return f"Removed {body.get('name') or 'game'} from {p.title()}"


def clear_platform(body):
    p = body.get("platform")
    with mutate():
        if p == "wishlist":
            DATA["wishlist"] = []
        elif p in PLATFORMS:
            DATA["games"][p] = []
        else:
            raise UserError("Unknown platform")
        save()
    return f"Cleared {p}"


def mask(v):
    return ("\u2022" * 6 + v[-4:]) if v else ""


def save_settings(body):
    with mutate():
        s = DATA["settings"]
        for k in ("steam_id", "country", "language", "steam_api_key", "openxbl_key"):
            if k not in body or body[k] is None:
                continue
            v = str(body[k]).strip()
            if k in ("steam_api_key", "openxbl_key"):
                if v and not v.startswith("\u2022"):
                    s[k] = v
            else:
                s[k] = v
        save()
    return "Settings saved"


def set_data_file(path):
    global DATA_FILE
    DATA_FILE = path
    initial_load()


def save_device_settings(body):
    """This device only: its name and which (shared) folder holds the data."""
    msgs = []
    name = (body.get("device_name") or "").strip()[:64]
    if name and name != device_name():
        LOCAL["device_name"] = name
        msgs.append(f"This device is now called '{name}' (scan it to report under the new name)")
    if "data_dir" in body:
        raw = (body.get("data_dir") or "").strip().strip('"')
        target = Path(raw).expanduser() if raw else APP_DIR
        new_file = target / DATA_NAME
        if new_file != DATA_FILE:
            if not target.is_dir():
                raise UserError(f"Folder not found or not reachable: {target}")
            try:
                probe = target / f".gt_write_test_{os.getpid()}"
                probe.write_text("ok")
                probe.unlink()
            except OSError:
                raise UserError(f"Can't write to {target}. Check the share permissions.")
            if new_file.exists():
                msgs.append(f"Now using the existing shared data in {target}")
            else:
                with LOCK:
                    snapshot = json.dumps(DATA, indent=1, ensure_ascii=False)
                new_file.write_text(snapshot, encoding="utf-8")
                msgs.append(f"Copied your data to {target}; other devices can point there too")
            set_data_file(new_file)
            if raw:
                LOCAL["data_dir"] = str(target)
            else:
                LOCAL.pop("data_dir", None)
            ART_EVENT.set()
    save_local_cfg()
    return ". ".join(msgs) or "Nothing changed"


# --------------------------------------------------------------------------- state for the UI

def build_state():
    with LOCK:
        reload_if_changed()
        d = json.loads(json.dumps(DATA))
    where = {}  # (platform, id) -> devices it's installed on
    for dn, dv in d["devices"].items():
        for p, ids in dv.get("installed", {}).items():
            for i in ids:
                where.setdefault((p, i), set()).add(dn)
    groups = {}
    for p in PLATFORMS:
        for g in d["games"][p]:
            k = norm(g["name"]) or g["name"].lower()
            grp = groups.setdefault(k, {"key": k, "name": g["name"], "platforms": {}, "playtime_min": 0,
                                        "last_played": 0, "img": None, "steam_appid": None, "installed_on": []})
            on = where.get((p, g["id"]), set())
            e = grp["platforms"].get(p)
            if e:  # same game twice on one platform (e.g. installed + imported): merge
                e["installed_on"] = sorted(set(e["installed_on"]) | on)
                e["launch"] = e["launch"] or g.get("launch")
                if g.get("source") == "import":
                    e["imported_ids"].append(g["id"])
            else:
                grp["platforms"][p] = {"id": g["id"], "launch": g.get("launch"), "source": g.get("source"),
                                       "installed_on": sorted(on), "devices": g.get("devices"),
                                       "imported_ids": [g["id"]] if g.get("source") == "import" else []}
            grp["installed_on"] = sorted(set(grp["installed_on"]) | on)
            if p == "steam" and not grp["steam_appid"]:
                grp["name"], grp["img"], grp["steam_appid"] = g["name"], g.get("img"), g["id"]
            grp["playtime_min"] += g.get("playtime_min") or 0
            grp["last_played"] = max(grp["last_played"], g.get("last_played") or 0)
    imgs = {}
    for p in PLATFORMS:
        for g in d["games"][p]:
            if g.get("img"):
                imgs.setdefault(norm(g["name"]) or g["name"].lower(), g["img"])
    for k, grp in groups.items():
        if not grp["img"]:  # Steam artwork first (same size everywhere), then e.g. Epic's own picture
            grp["img"] = d["art"].get(k) or imgs.get(k) or None
    for k, grp in groups.items():
        if grp["steam_appid"]:
            a = d["achievements"].get(grp["steam_appid"])
            if a:
                t = a.get("total") or 0
                grp["ach"] = {"src": "steam", "done": a.get("done", 0), "total": t,
                              "pct": round(100 * a.get("done", 0) / t) if t else None, "last": a.get("last_unlock")}
        else:
            appid = steam_appid_from_art(d["art"].get(k))
            sc = d["ach_schema"].get(appid) if appid else None
            if sc:
                grp["ach"] = {"src": "steam_version", "total": sc.get("total", 0), "appid": appid}
    steam_ids = {str(g["id"]) for g in d["games"]["steam"]}
    for w in d["wishlist"]:
        grp = groups.get(norm(w["name"]))
        w["owned_on"] = sorted(grp["platforms"].keys(), key=PLATFORMS.index) if grp else []
        w.setdefault("kind", None)
        if w.get("kind") == "dlc":
            base = groups.get(norm(w.get("parent_name") or "")) if w.get("parent_name") else None
            on = set(base["platforms"].keys()) if base else set()
            if w.get("parent_appid") and str(w["parent_appid"]) in steam_ids:
                on.add("steam")
            w["base_on"] = sorted(on, key=PLATFORMS.index)
    s = d["settings"]
    return {
        "settings": {"steam_id": s.get("steam_id", ""), "country": s.get("country", "NL"),
                     "language": s.get("language", "english"), "steam_api_key": mask(s.get("steam_api_key", "")),
                     "openxbl_key": mask(s.get("openxbl_key", ""))},
        "counts": {p: len(d["games"][p]) for p in PLATFORMS},
        "library": sorted(groups.values(), key=lambda g: g["name"].lower()),
        "wishlist": d["wishlist"],
        "devices": [{"name": n, "os": v.get("os", ""), "last_seen": v.get("last_seen"),
                     "counts": {p: len(v.get("installed", {}).get(p, [])) for p in PLATFORMS}}
                    for n, v in sorted(d["devices"].items())],
        "synced": d["synced"],
        "art_pending": len(art_missing()),
        "ach_job": dict(ACH_JOB),
        "img_cache": cache_stats(),
        "local": {"device": device_name(), "data_file": str(DATA_FILE), "data_dir": str(DATA_FILE.parent),
                  "custom_dir": bool(LOCAL.get("data_dir")), "data_ok": data_ok(), "app_dir": str(APP_DIR),
                  "epic": {"connected": bool(LOCAL.get("epic")), "name": (LOCAL.get("epic") or {}).get("display_name")},
                  "epic_login_url": EPIC_LOGIN_URL},
    }


# --------------------------------------------------------------------------- web server (this device only)

ROUTES = {
    "/api/settings": save_settings,
    "/api/device-settings": save_device_settings,
    "/api/sync/steam": sync_steam,
    "/api/sync/wishlist": sync_wishlist,
    "/api/sync/xbox": sync_xbox,
    "/api/sync/epic": sync_epic,
    "/api/sync/achievements": sync_achievements,
    "/api/epic/connect": epic_connect,
    "/api/epic/disconnect": epic_disconnect,
    "/api/scan": scan_device,
    "/api/device/remove": remove_device,
    "/api/import": import_games,
    "/api/clear": clear_platform,
    "/api/remove": remove_game,
    "/api/imgcache/clear": clear_img_cache,
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _local_host(self):
        return (self.headers.get("Host") or "").rsplit(":", 1)[0] in ("127.0.0.1", "localhost", "[::1]")

    def _send(self, code, body, ctype="application/json; charset=utf-8", cache=False):
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=86400" if cache else "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._local_host():
            return self._send(403, {"error": "forbidden"})
        u = urllib.parse.urlparse(self.path)
        if u.path == "/":
            return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        if u.path == "/img":
            res = get_image(urllib.parse.parse_qs(u.query).get("u", [""])[0])
            if not res:
                return self._send(404, b"", "text/plain")
            return self._send(200, res[0], res[1], cache=True)
        if u.path == "/api/state":
            return self._send(200, build_state())
        self._send(404, {"error": "not found"})

    def do_POST(self):
        # Host + custom header checks stop other websites from poking this local server.
        if not self._local_host() or self.headers.get("X-Game-Tracker") != "1":
            return self._send(403, {"error": "forbidden"})
        fn = ROUTES.get(urllib.parse.urlparse(self.path).path)
        if not fn:
            return self._send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            msg = fn(json.loads(self.rfile.read(n) or b"{}"))
            ART_EVENT.set()
            self._send(200, {"ok": True, "message": msg, "state": build_state()})
        except UserError as e:
            self._send(400, {"error": str(e)})
        except urllib.error.HTTPError as e:
            hint = " (check your API key)" if e.code in (401, 403) else ""
            self._send(502, {"error": f"The service answered HTTP {e.code}{hint}."})
        except urllib.error.URLError as e:
            self._send(502, {"error": f"Couldn't reach the service: {e.reason}"})
        except Exception as e:
            self._send(500, {"error": f"{type(e).__name__}: {e}"})


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Game Tracker</title>
<style>
:root{--bg:#0f1720;--panel:#16202d;--panel2:#1d2a3a;--line:#2a3a4f;--text:#dce6f0;--mute:#8a9bb0;
--steam:#66c0f4;--epic:#d4d4d4;--ubisoft:#4f8cff;--xbox:#3fbf3f;--warn:#f0b54a;--sale:#a4d007;--bad:#ff6b6b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 "Segoe UI",system-ui,sans-serif}
a{color:var(--steam);text-decoration:none}a:hover{text-decoration:underline}code{background:var(--panel2);padding:1px 5px;border-radius:3px}
header{display:flex;align-items:center;gap:16px;padding:14px 24px;background:linear-gradient(90deg,#1b2838,#16202d);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5;flex-wrap:wrap}
header h1{font-size:18px;margin:0}header h1 span{color:var(--steam)}
nav{display:flex;gap:4px}nav button{background:none;border:0;color:var(--mute);padding:8px 14px;border-radius:6px;cursor:pointer;font:inherit}
nav button.on{background:var(--panel2);color:var(--text)}nav button:hover{color:var(--text)}
.sp{flex:1}.btn{background:var(--panel2);border:1px solid var(--line);color:var(--text);padding:7px 14px;border-radius:6px;cursor:pointer;font:inherit}
.btn:hover{border-color:var(--steam)}.btn.pri{background:#2a6fa8;border-color:#3b84c2}.btn.pri:hover{background:#3380bf}
.btn.sm{padding:4px 10px;font-size:12px}.btn:disabled{opacity:.5;cursor:wait}.btn.danger:hover{border-color:var(--bad);color:var(--bad)}
.modepill{font-size:12px;padding:3px 10px;border-radius:99px;border:1px solid var(--line);color:var(--mute);max-width:360px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.modepill.bad{color:var(--bad);border-color:#7a3333}
.banner{background:#3a1e1e;border:1px solid #7a3333;color:#ffd0d0;padding:10px 14px;border-radius:8px;margin-bottom:16px}
main{max-width:1240px;margin:0 auto;padding:20px 24px 60px}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:14px}
input[type=text],input[type=password],select,textarea{background:var(--panel);border:1px solid var(--line);color:var(--text);border-radius:6px;padding:7px 10px;font:inherit}
input.search{width:240px}textarea{width:100%;min-height:110px;font-family:Consolas,monospace;font-size:12px}
.chip{border:1px solid var(--line);background:var(--panel);color:var(--mute);border-radius:99px;padding:4px 12px;cursor:pointer;font-size:12.5px}
.chip.on{color:var(--text);border-color:var(--steam);background:#1d3247}
.badge{display:inline-flex;align-items:center;gap:4px;font-size:11px;font-weight:600;padding:2px 8px;border-radius:4px;border:1px solid currentColor;margin-right:4px;white-space:nowrap}
.badge.steam{color:var(--steam)}.badge.epic{color:var(--epic)}.badge.ubisoft{color:var(--ubisoft)}.badge.xbox{color:var(--xbox)}
.badge.inst::after{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}a.badge:hover{text-decoration:none;background:rgba(255,255,255,.06)}
.dev{display:inline-block;font-size:11px;padding:1px 7px;border-radius:3px;background:var(--panel2);color:var(--text);margin:1px 3px 1px 0;white-space:nowrap}
.dev.me{background:#1d3a52;color:var(--steam)}
table{width:100%;border-collapse:collapse}th{text-align:left;color:var(--mute);font-weight:500;font-size:12px;padding:8px;border-bottom:1px solid var(--line);cursor:pointer;user-select:none}
td{padding:6px 8px;border-bottom:1px solid #1c2735;vertical-align:middle}tr:hover td{background:#141f2b}
.cap{width:92px;height:34px;border-radius:3px;object-fit:cover;background:var(--panel2);display:block}
.ph{width:92px;height:34px;border-radius:3px;background:var(--panel2);display:flex;align-items:center;justify-content:center;color:var(--mute);font-weight:700}
.mute{color:var(--mute)}.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:22px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:14px}.card .v{font-size:26px;font-weight:600}.card .l{color:var(--mute);font-size:12px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:16px;margin-bottom:16px}
.panel h3{margin:0 0 4px;font-size:15px}.panel p{margin:4px 0 10px;color:var(--mute)}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:16px}@media(max-width:850px){.grid2{grid-template-columns:1fr}}
label{display:block;font-size:12px;color:var(--mute);margin:8px 0 3px}label input,label select{width:100%;margin-top:3px}
.wl{display:flex;gap:12px;align-items:center;padding:8px;border-bottom:1px solid #1c2735}.wl:hover{background:#141f2b}
.wl .nm{flex:1;min-width:0}.wl .nm b{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.price{text-align:right;min-width:110px}.price s{color:var(--mute);font-size:12px;margin-right:6px}.disc{background:var(--sale);color:#1b2838;font-weight:700;padding:2px 6px;border-radius:3px;font-size:12px;margin-right:6px}
.owned{color:var(--warn);font-size:12px}.toast{position:fixed;bottom:20px;right:20px;background:var(--panel2);border:1px solid var(--line);border-left:4px solid var(--steam);padding:12px 16px;border-radius:6px;max-width:440px;box-shadow:0 8px 30px #0008;display:none;z-index:9;white-space:pre-line}
.toast.err{border-left-color:var(--bad)}.empty{padding:40px;text-align:center;color:var(--mute)}
.list{max-height:360px;overflow:auto;padding-right:6px}.list>div{padding:5px 0;border-bottom:1px solid #1c2735}
.list>div.row{display:flex;align-items:center;gap:10px}.list .nm{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.list .val{flex:none;text-align:right;white-space:nowrap}
.ach{display:flex;align-items:center;gap:6px;justify-content:flex-end;white-space:nowrap;font-variant-numeric:tabular-nums}
.ach .n{display:inline-block;min-width:76px;text-align:right}.ach .bar{flex:none;width:70px;height:6px;border-radius:3px;background:var(--panel2);overflow:hidden}.ach .bar i{display:block;height:100%;background:var(--steam)}
.ach.full .bar i{background:#e8c547}.ach.full{color:#e8c547}
.syncrow{display:flex;align-items:center;gap:10px;padding:8px 0;border-bottom:1px solid #1c2735}.syncrow .n{width:120px;font-weight:600}.syncrow .t{flex:1;color:var(--mute);font-size:12.5px}
</style></head><body>
<header><h1><span>&#9654;</span> Game Tracker</h1>
<nav><button data-tab="library" class="on">Library</button><button data-tab="wishlist">Wishlist</button><button data-tab="insights">Insights</button><button data-tab="settings">Settings &amp; Sync</button></nav>
<div class="sp"></div><span class="modepill" id="mode"></span><span class="mute" id="lastsync"></span><button class="btn pri" id="syncall">Sync all</button></header>
<main><div id="banner"></div><section id="library"></section><section id="wishlist" hidden></section><section id="insights" hidden></section><section id="settings" hidden></section></main>
<div class="toast" id="toast"></div>
<script>
const P=['steam','epic','ubisoft','xbox'],PN={steam:'Steam',epic:'Epic',ubisoft:'Ubisoft',xbox:'Xbox'};
let S=null,lib={q:'',f:'all',dev:'',sort:'name',dir:1},wl={f:'all',sort:'priority'};
const $=s=>document.querySelector(s),esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(path,body){const o=body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json','X-Game-Tracker':'1'},body:JSON.stringify(body)};
 const r=await fetch(path,o);const j=await r.json().catch(()=>({error:'Bad response'}));if(j.state&&j.state.library){S=j.state;render()}if(!r.ok||j.error)throw new Error(j.error||r.statusText);return j}
function toast(m,err){const t=$('#toast');t.textContent=m;t.className='toast'+(err?' err':'');t.style.display='block';clearTimeout(t._h);t._h=setTimeout(()=>t.style.display='none',err?9000:5000)}
const hrs=m=>m?(m<60?m+' min':(m/60).toFixed(m<600?1:0)+' h'):'—';
const ago=t=>{if(!t)return 'never';const d=(Date.now()/1e3-t)/86400;return d<1/24?'just now':d<1?Math.floor(d*24)+' h ago':d<2?'yesterday':d<60?Math.floor(d)+' days ago':new Date(t*1e3).toLocaleDateString()};
const me=()=>S.local&&S.local.device;
const devs=list=>list.map(d=>`<span class="dev${d===me()?' me':''}" title="${d===me()?'This device':''}">${esc(d)}</span>`).join('');
function badge(p,e){const inst=e.installed_on&&e.installed_on.length,cls=`badge ${p}${inst?' inst':''}`;
 const tip=(inst?'Installed on '+e.installed_on.join(', '):'Owned, not installed')+(e.devices&&e.devices.length?' · Xbox: '+e.devices.join(', '):'')+(e.launch?' · click to launch on this device':'');
 return e.launch?`<a class="${cls}" href="${esc(e.launch)}" title="${esc(tip)}">${PN[p]}</a>`:`<span class="${cls}" title="${esc(tip)}">${PN[p]}</span>`}
function img(g){const ch=esc((g.name||'?')[0]);return g.img?`<img class="cap" loading="lazy" src="/img?u=${encodeURIComponent(g.img)}" onerror="this.outerHTML='<div class=ph>${ch}</div>'">`:`<div class="ph">${ch}</div>`}
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>showTab(b.dataset.tab));
function showTab(t){document.querySelectorAll('nav button').forEach(x=>x.classList.toggle('on',x.dataset.tab===t));document.querySelectorAll('main section').forEach(s=>s.hidden=s.id!==t)}
function header(){const L=S.local,m=$('#mode');m.textContent=(L.data_ok?'':'⚠ ')+L.device+' · '+L.data_dir;m.title='Data file: '+L.data_file;m.className='modepill'+(L.data_ok?'':' bad');
 $('#banner').innerHTML=L.data_ok?'':`<div class="banner">⚠ The data folder <b>${esc(L.data_dir)}</b> isn't reachable. Connect the network drive (or pick another folder in Settings &amp; Sync), then reload this page.</div>`;
 const t=Math.max(0,...Object.values(S.synced||{}));$('#lastsync').textContent=(S.ach_job&&S.ach_job.running?`Achievements ${S.ach_job.done}/${S.ach_job.total}${S.ach_job.msg?' ('+S.ach_job.msg+')':''} · `:'')+(S.art_pending?`Fetching artwork… ${S.art_pending} left · `:'')+(t?'Last sync '+ago(t):'')}
function achCell(g){const a=g.ach;if(!a)return '<span class="mute">—</span>';
 if(a.src==='steam_version')return a.total?`<span class="mute" title="You don't own this on Steam; the Steam version has ${a.total} achievements">${a.total} on Steam</span>`:'<span class="mute" title="The Steam version has no achievements">none</span>';
 if(!a.total)return '<span class="mute" title="This game has no Steam achievements">none</span>';
 return `<div class="ach${a.pct===100?' full':''}" title="${a.done} of ${a.total} achievements${a.last?' · last unlocked '+ago(a.last):''}"><div class="bar"><i style="width:${a.pct}%"></i></div><span class="n">${a.pct===100?'🏆 ':''}${a.done}/${a.total}</span></div>`}
function render(){if(!S)return;renderLib();renderWl();renderIns();renderSet();header();checkArt()}
let artPoll=null,artLast=-1,artSame=0;
function checkArt(){clearTimeout(artPoll);const job=S&&S.ach_job&&S.ach_job.running;if(!S||(!S.art_pending&&!job)){if(artLast!==-1&&S&&S.ach_job&&S.ach_job.msg&&artLast!=='done'){artLast='done'}return}
 const sig=S.art_pending+':'+(S.ach_job?S.ach_job.done:0);if(sig===artLast&&!job){if(++artSame>4)return}else{artSame=0;artLast=sig}
 artPoll=setTimeout(async()=>{try{const r=await fetch('/api/state');if(r.ok){S=await r.json();
  const was=job;if(!document.activeElement||document.activeElement.id!=='q')renderLib();renderIns();header();
  if(was&&!S.ach_job.running&&S.ach_job.msg)toast(S.ach_job.msg)}}catch(e){}checkArt()},4000)}
function renderLib(){const el=$('#library');if(!S.library.length){el.innerHTML=`<div class="empty"><h2>No games yet</h2><p>Open <b>Settings &amp; Sync</b>, add your Steam details, then hit <b>Sync all</b>.</p></div>`;return}
 const F={all:g=>1,steam:g=>g.platforms.steam,epic:g=>g.platforms.epic,ubisoft:g=>g.platforms.ubisoft,xbox:g=>g.platforms.xbox,
  nosteam:g=>!g.platforms.steam,multi:g=>Object.keys(g.platforms).length>1,inst:g=>g.installed_on.length,notinst:g=>!g.installed_on.length,unplayed:g=>g.platforms.steam&&!g.playtime_min,imp:g=>P.some(p=>g.platforms[p]&&g.platforms[p].imported_ids.length),
  perfect:g=>g.ach&&g.ach.src==='steam'&&g.ach.pct===100,achprog:g=>g.ach&&g.ach.src==='steam'&&g.ach.done>0&&g.ach.pct<100,
  achnone:g=>g.ach&&g.ach.src==='steam'&&g.ach.total>0&&!g.ach.done,steamach:g=>g.ach&&g.ach.src==='steam_version'&&g.ach.total>0};
 const L={all:'All',steam:'Steam',epic:'Epic',ubisoft:'Ubisoft',xbox:'Xbox',nosteam:'Not on Steam',multi:'On 2+ launchers',inst:'Installed somewhere',notinst:'Not installed',unplayed:'Steam: never played',imp:'Imported',
  perfect:'🏆 100%',achprog:'Achievements in progress',achnone:'Achievements not started',steamach:'Steam version has achievements'};
 const rmBtns=g=>P.filter(p=>g.platforms[p]&&g.platforms[p].imported_ids.length).map(p=>`<button class="btn sm danger" title="Remove the imported ${PN[p]} entry" data-rm="${p}" data-ids="${esc(JSON.stringify(g.platforms[p].imported_ids))}" data-name="${esc(g.name)}">✕ ${PN[p]}</button>`).join(' ');
 const q=lib.q.toLowerCase(),D=g=>!lib.dev||g.installed_on.includes(lib.dev);
 let rows=S.library.filter(g=>F[lib.f](g)&&D(g)&&(!q||g.name.toLowerCase().includes(q)));
 const key={name:g=>g.name.toLowerCase(),playtime:g=>g.playtime_min,last:g=>g.last_played,plat:g=>Object.keys(g.platforms).length,dev:g=>g.installed_on.length,
  ach:g=>!g.ach?-2:g.ach.src==='steam'?(g.ach.total?g.ach.pct:-1):-1.5+(g.ach.total?0.4:0)}[lib.sort];
 rows.sort((a,b)=>{const x=key(a),y=key(b);return (x<y?-1:x>y?1:0)*lib.dir});
 const arrow=k=>lib.sort===k?(lib.dir>0?' ▲':' ▼'):'';
 el.innerHTML=`<div class="bar"><input type="text" class="search" id="q" placeholder="Search ${S.library.length} games…" value="${esc(lib.q)}">
 <select id="devsel"><option value="">Any device</option>${S.devices.map(d=>`<option value="${esc(d.name)}"${lib.dev===d.name?' selected':''}>Installed on ${esc(d.name)}${d.name===me()?' (this device)':''}</option>`).join('')}</select>
 ${Object.keys(F).map(k=>`<button class="chip${lib.f===k?' on':''}" data-f="${k}">${L[k]} <span class="mute">${S.library.filter(g=>F[k](g)&&D(g)).length}</span></button>`).join('')}</div>
 <table><thead><tr><th style="width:100px"></th><th data-s="name">Game${arrow('name')}</th><th data-s="plat">Launchers${arrow('plat')}</th><th data-s="dev">Installed on${arrow('dev')}</th><th data-s="ach" class="num">Achievements${arrow('ach')}</th><th data-s="playtime" class="num">Steam playtime${arrow('playtime')}</th><th data-s="last" class="num">Last played${arrow('last')}</th><th></th></tr></thead>
 <tbody>${rows.slice(0,2000).map(g=>`<tr><td>${img(g)}</td><td>${g.steam_appid?`<a href="https://store.steampowered.com/app/${esc(g.steam_appid)}" target="_blank">${esc(g.name)}</a>`:esc(g.name)}</td>
 <td>${P.filter(p=>g.platforms[p]).map(p=>badge(p,g.platforms[p])).join('')}</td><td>${devs(g.installed_on)||'<span class="mute">—</span>'}</td><td class="num">${achCell(g)}</td><td class="num">${hrs(g.playtime_min)}</td><td class="num mute">${g.last_played?ago(g.last_played):'—'}</td><td class="num">${rmBtns(g)}</td></tr>`).join('')}</tbody></table>
 ${rows.length?'':'<div class="empty">No games match.</div>'}<p class="mute" style="font-size:12px">A dot on a launcher badge means installed on at least one device. Click a badge to launch it on the device you're using.</p>`;
 $('#q').oninput=e=>{lib.q=e.target.value;renderLib();const n=$('#q');n.focus();n.setSelectionRange(n.value.length,n.value.length)};
 $('#devsel').onchange=e=>{lib.dev=e.target.value;renderLib()};
 el.querySelectorAll('[data-rm]').forEach(b=>b.onclick=async()=>{const d=b.dataset;if(!confirm(`Remove imported game "${d.name}" from ${PN[d.rm]}?`))return;
  try{toast((await api('/api/remove',{platform:d.rm,ids:JSON.parse(d.ids),name:d.name})).message)}catch(e){toast(e.message,1)}});
 el.querySelectorAll('[data-f]').forEach(b=>b.onclick=()=>{lib.f=b.dataset.f;renderLib()});
 el.querySelectorAll('[data-s]').forEach(h=>h.onclick=()=>{const s=h.dataset.s;if(lib.sort===s)lib.dir*=-1;else{lib.sort=s;lib.dir=s==='name'?1:-1}renderLib()})}
function renderWl(){const el=$('#wishlist'),W=S.wishlist;if(!W.length){el.innerHTML=`<div class="empty"><h2>Wishlist not loaded</h2><p>Sync your Steam wishlist from <b>Settings &amp; Sync</b>. It must be visible (Steam privacy: Game details = Public).</p></div>`;return}
 const F={all:w=>1,elsewhere:w=>w.owned_on.some(p=>p!=='steam'),steam:w=>w.owned_on.includes('steam'),sale:w=>w.discount>0,notowned:w=>!w.owned_on.length,soon:w=>w.coming_soon};
 const L={all:'All',elsewhere:'Already own elsewhere',steam:'Already on Steam',sale:'On sale',notowned:'Not owned anywhere',soon:'Coming soon'};
 const srt={priority:(a,b)=>(a.priority??1e9)-(b.priority??1e9),discount:(a,b)=>b.discount-a.discount,price:(a,b)=>(a.price_cents??1e12)-(b.price_cents??1e12),name:(a,b)=>a.name.localeCompare(b.name),added:(a,b)=>(b.date_added||0)-(a.date_added||0)};
 const rows=W.filter(F[wl.f]).sort(srt[wl.sort]);
 el.innerHTML=`<div class="bar">${Object.keys(F).map(k=>`<button class="chip${wl.f===k?' on':''}" data-f="${k}">${L[k]} <span class="mute">${W.filter(F[k]).length}</span></button>`).join('')}
 <span class="sp"></span><select id="wsort">${[['priority','Your wishlist order'],['discount','Biggest discount'],['price','Lowest price'],['added','Recently added'],['name','Name']].map(([v,t])=>`<option value="${v}"${wl.sort===v?' selected':''}>${t}</option>`).join('')}</select></div>
 ${wl.f==='sale'?wlSections(rows):`<div class="panel" style="padding:4px 8px">${rows.map(wlRow).join('')||'<div class="empty">Nothing here.</div>'}</div>`}`;
 el.querySelectorAll('[data-f]').forEach(b=>b.onclick=()=>{wl.f=b.dataset.f;renderWl()});$('#wsort').onchange=e=>{wl.sort=e.target.value;renderWl()}}
function dlcLine(w){if(w.kind!=='dlc')return '';const base=w.parent_name?esc(w.parent_name):'its base game',on=w.base_on||[];
 return `<span style="font-size:12px;display:block" class="${on.includes('steam')?'mute':'owned'}">DLC for ${w.parent_appid?`<a href="https://store.steampowered.com/app/${esc(w.parent_appid)}" target="_blank">${base}</a>`:base} · ${on.includes('steam')?'✔ you own the base game on Steam':on.length?`⚠ base game owned on ${on.map(p=>PN[p]).join(' & ')}, not on Steam — this Steam DLC won't work with that copy`:'⚠ you don\'t own the base game'}</span>`}
function wlSections(rows){const kinds=[['game','Games'],['dlc','DLC'],['other','Other (soundtracks, software, demos)']];
 const by=k=>rows.filter(w=>(w.kind||'game')===k);const old=rows.some(w=>!w.kind);
 return (old?'<p class="mute">Sync your wishlist once more to sort DLC from games.</p>':'')+kinds.filter(([k])=>by(k).length||k!=='other').map(([k,t])=>`<h3 style="margin:18px 0 6px">${t} on sale <span class="mute">(${by(k).length})</span></h3>
 <div class="panel" style="padding:4px 8px">${by(k).map(wlRow).join('')||'<div class="empty">Nothing on sale here.</div>'}</div>`).join('')}
function wlRow(w){const other=w.owned_on.filter(p=>p!=='steam');
 return `<div class="wl">${img(w)}<div class="nm"><b><a href="https://store.steampowered.com/app/${esc(w.appid)}" target="_blank">${esc(w.name)}</a>${w.kind==='dlc'?' <span class="badge" style="color:var(--mute)">DLC</span>':''}</b>${dlcLine(w)}
 ${w.owned_on.includes('steam')?`<span class="owned">✔ Already in your Steam library — you can remove it from the wishlist</span>`:other.length?`<span class="owned">⚠ You already own this on ${other.map(p=>PN[p]).join(' & ')} — only buy again if you want it on Steam</span>`:`<span class="mute" style="font-size:12px">${w.coming_soon?'Coming soon · ':''}Added ${ago(w.date_added)}</span>`}</div>
 <div>${w.owned_on.map(p=>`<span class="badge ${p}">${PN[p]}</span>`).join('')}</div>
 <div class="price">${w.discount>0?`<span class="disc">-${w.discount}%</span>`:''}${w.original_price&&w.discount>0?`<s>${esc(w.original_price)}</s>`:''}<b>${esc(w.price||(w.coming_soon?'TBA':'—'))}</b></div></div>`}
function renderIns(){const el=$('#insights'),G=S.library,W=S.wishlist;
 const steamN=G.filter(g=>g.platforms.steam).length,noSteam=G.filter(g=>!g.platforms.steam),multi=G.filter(g=>Object.keys(g.platforms).length>1);
 const unplayed=G.filter(g=>g.platforms.steam&&!g.playtime_min),dupWl=W.filter(w=>w.owned_on.length),sale=W.filter(w=>w.discount>0&&!w.owned_on.length);
 const multiDev=G.filter(g=>g.installed_on.length>1),total=G.reduce((a,g)=>a+g.playtime_min,0),top=[...G].sort((a,b)=>b.playtime_min-a.playtime_min).slice(0,10).filter(g=>g.playtime_min);
 const A=G.filter(g=>g.ach&&g.ach.src==='steam'&&g.ach.total),achDone=A.reduce((a,g)=>a+g.ach.done,0),achTot=A.reduce((a,g)=>a+g.ach.total,0);
 const perfect=A.filter(g=>g.ach.pct===100),started=A.filter(g=>g.ach.done>0),avg=started.length?Math.round(started.reduce((a,g)=>a+g.ach.pct,0)/started.length):0;
 const close=started.filter(g=>g.ach.pct<100).sort((a,b)=>b.ach.pct-a.ach.pct||((a.ach.total-a.ach.done)-(b.ach.total-b.ach.done))).slice(0,15);
 const steamVer=G.filter(g=>g.ach&&g.ach.src==='steam_version'&&g.ach.total).sort((a,b)=>b.ach.total-a.ach.total);
 const share=G.length?Math.round(steamN/G.length*100):0,lst=(arr,f)=>arr.length?`<div class="list">${arr.map(f).join('')}</div>`:'<p>None 🎉</p>';
 el.innerHTML=`<div class="cards"><div class="card"><div class="v">${G.length}</div><div class="l">Unique games across launchers</div></div>
 ${P.map(p=>`<div class="card"><div class="v" style="color:var(--${p})">${S.counts[p]}</div><div class="l">${PN[p]} entries</div></div>`).join('')}
 <div class="card"><div class="v">${share}%</div><div class="l">of your library is on Steam</div></div><div class="card"><div class="v">${S.devices.length}</div><div class="l">Devices tracked</div></div><div class="card"><div class="v">${Math.round(total/60)} h</div><div class="l">Total Steam playtime</div></div>
 <div class="card"><div class="v">${achDone}</div><div class="l">Achievements unlocked${achTot?` of ${achTot} (${Math.round(achDone/achTot*100)}%)`:''}</div></div>
 <div class="card"><div class="v" style="color:#e8c547">${perfect.length}</div><div class="l">Games at 100% 🏆</div></div>
 <div class="card"><div class="v">${avg}%</div><div class="l">Average completion of started games</div></div></div>
 <div class="grid2"><div class="panel"><h3>Wishlist games you already own (${dupWl.length})</h3><p>Avoid double-buying — or decide if Steam is worth it for these.</p>
 ${lst(dupWl,w=>`<div>${esc(w.name)} <span class="mute">— ${w.owned_on.map(p=>PN[p]).join(', ')}</span></div>`)}</div>
 <div class="panel"><h3>On sale, not owned anywhere (${sale.length})</h3><p>Safe wishlist buys right now.</p>
 ${(()=>{const srt=sale.sort((a,b)=>b.discount-a.discount),row=w=>`<div><span class="disc">-${w.discount}%</span>${esc(w.name)} <span class="mute">${esc(w.price||'')}</span>${w.kind==='dlc'&&!(w.base_on||[]).includes('steam')?' <span class="owned" title="You don\'t own the base game on Steam">⚠ base game</span>':''}</div>`;
  const gm=srt.filter(w=>w.kind!=='dlc'&&w.kind!=='other'),dl=srt.filter(w=>w.kind==='dlc'),ot=srt.filter(w=>w.kind==='other');
  return `<h4 style="margin:6px 0 2px">Games (${gm.length})</h4>${lst(gm,row)}<h4 style="margin:12px 0 2px">DLC (${dl.length})</h4>${lst(dl,row)}${ot.length?`<h4 style="margin:12px 0 2px">Other (${ot.length})</h4>${lst(ot,row)}`:''}`})()}</div>
 <div class="panel"><h3>Installed on more than one device (${multiDev.length})</h3><p>Free up space by uninstalling where you don't play it.</p>
 ${lst(multiDev,g=>`<div>${esc(g.name)} ${devs(g.installed_on)}</div>`)}</div>
 <div class="panel"><h3>Not on Steam (${noSteam.length})</h3><p>Owned only on other launchers. Add them to Steam as “non-Steam games” to launch everything from Steam.</p>
 ${lst(noSteam,g=>`<div>${esc(g.name)} ${P.filter(p=>g.platforms[p]).map(p=>badge(p,g.platforms[p])).join('')}</div>`)}</div>
 <div class="panel"><h3>Owned on multiple launchers (${multi.length})</h3><p>Duplicates — you could uninstall the non-Steam copy.</p>
 ${lst(multi,g=>`<div>${esc(g.name)} ${P.filter(p=>g.platforms[p]).map(p=>badge(p,g.platforms[p])).join('')}</div>`)}</div>
 <div class="panel"><h3>Closest to 100% (${close.length})</h3><p>Started games with the fewest achievements left.</p>
 ${lst(close,g=>`<div class="row"><span class="nm" title="${esc(g.name)}">${esc(g.name)}</span><span class="val">${achCell(g)}</span></div>`)}</div>
 <div class="panel"><h3>Not on Steam, but the Steam version has achievements (${steamVer.length})</h3><p>You own these elsewhere; buying them on Steam would add achievements.</p>
 ${lst(steamVer,g=>`<div class="row"><span class="nm" title="${esc(g.name)}">${esc(g.name)}</span><span class="val">${P.filter(p=>g.platforms[p]).map(p=>badge(p,g.platforms[p])).join('')}</span><span class="val mute" style="min-width:110px"><a href="https://store.steampowered.com/app/${esc(g.ach.appid)}" target="_blank">${g.ach.total} achievements</a></span></div>`)}</div>
 <div class="panel"><h3>Most played on Steam</h3>${lst(top,g=>`<div class="row"><span class="nm" title="${esc(g.name)}">${esc(g.name)}</span><span class="val mute">${hrs(g.playtime_min)}</span></div>`)}</div>
 <div class="panel"><h3>Steam backlog — never played (${unplayed.length})</h3>${lst(unplayed,g=>`<div><a href="steam://rungameid/${esc(g.steam_appid)}">${esc(g.name)}</a> ${devs(g.installed_on)}</div>`)}</div></div>`}
function renderSet(){const el=$('#settings'),s=S.settings,L=S.local;
 const sync=[['steam','Steam','Owned games + playtime (Steam Web API)'],['wishlist','Wishlist','Steam wishlist with current prices & discounts'],
 ...(L.epic.connected?[['epic','Epic account','Full Epic library of '+esc(L.epic.name||'your account')+' (connected on this device)']]:[]),
 ['achievements','Achievements','Steam achievement progress, plus achievement counts of the Steam version for games you own elsewhere'+(S.ach_job&&S.ach_job.running?` — updating ${S.ach_job.done}/${S.ach_job.total}`:'')],
 ['xbox','Xbox history','OpenXBL play history (PC + console)'],['scan','This device','Installed Steam, Epic (launcher/Legendary/Heroic), Ubisoft and Xbox games on '+esc(me())]];
 el.innerHTML=`<div class="panel"><h3>This device &amp; shared data</h3><p>Every device that points to the same folder (e.g. a network drive) shares one library. Name each device so you can see where games are installed.</p>
 <div class="grid2"><label>Name for this device<input type="text" id="d_name" value="${esc(L.device)}" placeholder="e.g. Gaming-PC, Laptop, Steam Deck"></label>
 <label>Shared data folder <span class="mute">(empty = the folder game_tracker.py is in)</span><input type="text" id="d_dir" value="${L.custom_dir?esc(L.data_dir):''}" placeholder="${esc(L.app_dir)}   e.g. Z:\\GameTracker or \\\\NAS\\games"></label></div>
 <p style="margin-top:8px">Using <code>${esc(L.data_file)}</code> ${L.data_ok?'✔':'<b style="color:var(--bad)">— not reachable</b>'}</p>
 <button class="btn pri" id="d_save">Save</button></div>
 <div class="panel"><h3>Epic Games account</h3>${L.epic.connected?`<p>Connected as <b>${esc(L.epic.name||'?')}</b> on this device. Syncing loads your full Epic library (games you own, installed or not). The login is stored only on this device, not on the network drive.</p>
 <div class="bar"><button class="btn pri" data-sync="epic">Sync Epic now</button><button class="btn danger" id="ep_disc">Disconnect</button></div>`:
 `<p>Load every game you own on Epic, not just installed ones. Unofficial (same method as Legendary/Heroic); the login stays on this device only.</p>
 <p><b>1.</b> <a href="${esc(L.epic_login_url)}" target="_blank" rel="noopener" class="btn sm">Open Epic login ↗</a> and sign in. You'll end up on a page with some text.<br>
 <b>2.</b> Copy the <code>authorizationCode</code> value from that page (32 letters/digits; copying the whole page also works) and paste it here within a few minutes:</p>
 <div class="bar"><input type="text" id="ep_code" placeholder="authorizationCode" style="flex:1;min-width:260px"><button class="btn pri" id="ep_go">Connect</button></div>`}</div>
 <div class="grid2"><div class="panel"><h3>Steam (primary)</h3><p>Free Web API key: <a href="https://steamcommunity.com/dev/apikey" target="_blank">steamcommunity.com/dev/apikey</a> (domain: anything, e.g. localhost). Set Steam privacy <b>Game details</b> to Public. Shared by all devices.</p>
 <label>Steam Web API key<input type="password" id="k_steam" placeholder="${s.steam_api_key?'Saved '+esc(s.steam_api_key):'Paste key'}"></label>
 <label>SteamID64, profile URL or custom name<input type="text" id="k_sid" value="${esc(s.steam_id)}" placeholder="https://steamcommunity.com/id/yourname"></label>
 <div style="display:flex;gap:8px"><label style="flex:1">Store country<input type="text" id="k_cc" value="${esc(s.country)}" maxlength="2"></label><label style="flex:1">Language<input type="text" id="k_lang" value="${esc(s.language)}"></label></div></div>
 <div class="panel"><h3>Xbox (optional)</h3><p>A free key from <a href="https://xbl.io" target="_blank">OpenXBL (xbl.io)</a> reads your Xbox play history. Installed Xbox PC games are found by scanning each device.</p>
 <label>OpenXBL API key<input type="password" id="k_xbl" placeholder="${s.openxbl_key?'Saved '+esc(s.openxbl_key):'Paste key (optional)'}"></label>
 <p style="margin-top:10px">Keys are stored in the shared data file — keep the share private.</p><button class="btn pri" id="savekeys">Save settings</button></div></div>
 <div class="panel"><h3>Sync</h3>${sync.map(([k,n,t])=>{const ts=k==='scan'?S.synced['device:'+me()]:S.synced[k];const c=k==='wishlist'?S.wishlist.length+' items · ':k==='scan'||k==='achievements'?'':S.counts[k]+' items · ';
 return `<div class="syncrow"><span class="n">${n}</span><span class="t">${t}<br>${c}synced ${ago(ts)}</span><button class="btn sm" data-sync="${k}">${k==='scan'?'Scan':'Sync'}</button></div>`}).join('')}</div>
 <div class="panel"><h3>Devices (${S.devices.length})</h3><p>Each device reports its installed games when you click <b>Scan</b> on it (or run <code>game_tracker.py --report</code> on a schedule).</p>
 ${S.devices.length?`<table><thead><tr><th>Device</th><th>OS</th><th>Last report</th>${P.map(p=>`<th class="num">${PN[p]}</th>`).join('')}<th></th></tr></thead><tbody>${S.devices.map(d=>`<tr><td>${devs([d.name])}</td><td class="mute">${esc(d.os)}</td><td class="mute">${ago(d.last_seen)}</td>${P.map(p=>`<td class="num">${d.counts[p]}</td>`).join('')}<td class="num"><button class="btn sm danger" data-rmdev="${esc(d.name)}">Remove</button></td></tr>`).join('')}</tbody></table>`:'<p>No devices yet — click <b>Scan</b> above.</p>'}</div>
 <div class="panel"><h3>Import a list</h3><p>For games launchers don't expose (e.g. Ubisoft or Epic games you own but haven't installed). One title per line, CSV with a <i>Name/Title</i> column, or JSON (<code>legendary list --json</code>, Playnite exports).</p>
 <div class="bar"><select id="imp_p">${['epic','ubisoft','xbox','steam'].map(p=>`<option value="${p}">${PN[p]}</option>`).join('')}</select><input type="file" id="imp_f" accept=".txt,.csv,.json,.tsv"><span class="sp"></span><button class="btn pri" id="imp_go">Import</button></div>
 <textarea id="imp_t" placeholder="Assassin's Creed Valhalla&#10;Far Cry 6&#10;Rainbow Six Siege"></textarea>
 ${S.img_cache?`<p style="margin-top:12px">Image cache: <b>${S.img_cache.files}</b> images, ${S.img_cache.mb} MB in <code>${esc(S.img_cache.path)}</code> — refreshed every ${S.img_cache.days} days. <button class="btn sm danger" id="imgclr">Clear image cache</button></p>`:''}
 <div class="bar" style="margin-top:10px"><span class="mute" style="font-size:12px">Clear data:</span>${[...P,'wishlist'].map(p=>`<button class="btn sm danger" data-clear="${p}">${PN[p]||'Wishlist'}</button>`).join('')}</div></div>`;
 const on=(id,f)=>{const e=$(id);if(e)e.onclick=f};
 const run=async(p,b)=>{try{toast((await api(p,b)).message)}catch(e){toast(e.message,1)}};
 on('#d_save',()=>run('/api/device-settings',{device_name:$('#d_name').value,data_dir:$('#d_dir').value}));
 on('#ep_go',async()=>{const b=$('#ep_go');b.disabled=true;b.textContent='Connecting… (loading your library)';await run('/api/epic/connect',{code:$('#ep_code').value});const n=$('#ep_go');if(n){n.disabled=false;n.textContent='Connect'}});
 on('#ep_disc',()=>{if(confirm('Disconnect your Epic account on this device? Your Epic games stay in the library.'))run('/api/epic/disconnect',{})});
 on('#savekeys',()=>run('/api/settings',{steam_api_key:$('#k_steam').value,steam_id:$('#k_sid').value,country:$('#k_cc').value,language:$('#k_lang').value,openxbl_key:$('#k_xbl').value}));
 $('#imp_f').onchange=async e=>{const f=e.target.files[0];if(f)$('#imp_t').value=await f.text()};
 on('#imp_go',()=>run('/api/import',{platform:$('#imp_p').value,text:$('#imp_t').value}));
 on('#imgclr',()=>{if(confirm('Delete all cached images? They download again as you browse.'))run('/api/imgcache/clear',{})});
 el.querySelectorAll('[data-sync]').forEach(b=>b.onclick=()=>doSync([b.dataset.sync],b));
 el.querySelectorAll('[data-rmdev]').forEach(b=>b.onclick=()=>{if(confirm('Remove device '+b.dataset.rmdev+'? It comes back if it scans again.'))run('/api/device/remove',{device:b.dataset.rmdev})});
 el.querySelectorAll('[data-clear]').forEach(b=>b.onclick=()=>{if(confirm('Remove all '+b.dataset.clear+' data from the tracker? This affects every device.'))run('/api/clear',{platform:b.dataset.clear})})}
async function doSync(keys,btn){const all=$('#syncall');all.disabled=true;if(btn)btn.disabled=true;const msgs=[];let bad=0;
 for(const k of keys){all.textContent='Syncing '+k+'…';try{msgs.push((await api(k==='scan'?'/api/scan':'/api/sync/'+k,{})).message)}catch(e){bad++;msgs.push(k+': '+e.message)}}
 all.disabled=false;all.textContent='Sync all';if(btn)btn.disabled=false;toast(msgs.join('\n'),bad===keys.length)}
$('#syncall').onclick=()=>{const k=['steam','wishlist'];if(S&&S.local.epic.connected)k.push('epic');k.push('achievements');if(S&&S.settings.openxbl_key)k.push('xbox');k.push('scan');doSync(k)};
// Pick up changes other devices make to the shared data (every 30 s, only while the tab is visible).
setInterval(async()=>{if(document.hidden||!S)return;const a=document.activeElement;if(a&&/INPUT|TEXTAREA|SELECT/.test(a.tagName))return;
 try{const r=await fetch('/api/state');if(r.ok){S=await r.json();render()}}catch(e){}},30000);
fetch('/api/state').then(r=>r.json()).then(j=>{S=j;render();if(!S.library.length&&!S.settings.steam_api_key)showTab('settings')}).catch(e=>toast(e.message,1));
</script></body></html>"""


# --------------------------------------------------------------------------- entry point

def main():
    ap = argparse.ArgumentParser(description="Game Tracker")
    ap.add_argument("--port", type=int, default=int(os.environ.get("GAME_TRACKER_PORT", "8765")))
    ap.add_argument("--data", help="path of the (shared) data file, overrides the per-device setting")
    ap.add_argument("--report", action="store_true", help="scan this device, store the result, then exit")
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()

    global DATA_FILE
    if a.data:
        DATA_FILE = Path(a.data).expanduser()
    elif LOCAL.get("data_dir"):
        DATA_FILE = Path(LOCAL["data_dir"]) / DATA_NAME
    initial_load()

    if a.report:
        try:
            print(scan_device())
        except UserError as e:
            print("Error:", e)
            sys.exit(1)
        return

    try:
        srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    except OSError:
        print(f"Port {a.port} is busy - is Game Tracker already running? Opening it in your browser.")
        webbrowser.open(f"http://127.0.0.1:{a.port}")
        return
    threading.Thread(target=art_worker, daemon=True).start()
    ART_EVENT.set()
    url = f"http://127.0.0.1:{a.port}"
    print(f"Game Tracker at {url}  (device '{device_name()}', data {DATA_FILE})  - Ctrl+C to stop")
    if not data_ok():
        print(f"WARNING: data folder {DATA_FILE.parent} is not reachable - connect the network drive.")
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    sys.stdout.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nBye!")


if __name__ == "__main__":
    main()
