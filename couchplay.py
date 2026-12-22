#!/usr/bin/env python3
"""
couchplay - browse a video folder from your phone and play files on a DLNA TV (e.g. LG webOS).

Usage:
    python3 couchplay.py /path/to/videos [--port 8800] [--tv 192.168.1.50] [--allow-sleep] [--debug]

Then open http://<this-computer's-ip>:8800 on your phone (Share > Add to Home Screen).
Needs only Python 3.8+. No packages to install.

How it works:
  * Finds TVs via SSDP (UPnP discovery). Pick one in the page if there are several.
  * Serves your video files over HTTP (with Range support, so seeking works).
  * Tells the TV "play this URL" via DLNA AVTransport; the TV decodes the file itself.
  * Play / pause / seek / stop via AVTransport, volume via RenderingControl.
  * Wakes a sleeping TV with Wake-on-LAN (TV setting "Turn on via Wi-Fi" must be on).
  * Keeps this computer from sleeping while it runs (the screen can still turn off / lock).
  * Settings (TVs, per-folder options) in ~/.config/couchplay/settings.json; play history
    per media folder in ~/.config/couchplay/cache/.
"""
import argparse
import hashlib
import http.client
import json
import mimetypes
import os
import platform
import re
import select
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

VIDEO_EXT = {".mp4", ".m4v", ".mkv", ".avi", ".mov", ".ts", ".m2ts", ".mts", ".webm",
             ".wmv", ".mpg", ".mpeg", ".flv", ".3gp", ".vob"}
MIME = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mkv": "video/x-matroska",
        ".avi": "video/x-msvideo", ".mov": "video/quicktime", ".ts": "video/mp2t",
        ".m2ts": "video/mp2t", ".mts": "video/mp2t", ".webm": "video/webm",
        ".wmv": "video/x-ms-wmv", ".mpg": "video/mpeg", ".mpeg": "video/mpeg",
        ".flv": "video/x-flv", ".3gp": "video/3gpp", ".vob": "video/mpeg"}
DLNA_FEATURES = "DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
MEDIA_RENDERER = "urn:schemas-upnp-org:device:MediaRenderer:1"
SKIP_NAMES = {"#recycle", "$RECYCLE.BIN", "System Volume Information", "lost+found"}

ROOT = ""
ARGS = None
NOW = {}  # what we last sent to the TV


# ---------------------------------------------------------------- files

def skip(name):
    return name.startswith(".") or name.startswith("@") or name in SKIP_NAMES


def is_video(name):
    return os.path.splitext(name)[1].lower() in VIDEO_EXT


def mime_for(path):
    ext = os.path.splitext(path)[1].lower()
    return MIME.get(ext) or mimetypes.guess_type(path)[0] or "video/mp4"


def norm(s):
    # NFKC: unify Mac (NFD) and Windows (NFC) file names, full-width -> half-width
    return unicodedata.normalize("NFKC", s).lower()


def natural_key(s):
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", norm(s))]


def safe_path(rel):
    parts = [p for p in (rel or "").split("/") if p]
    full = os.path.realpath(os.path.join(ROOT, *parts))
    if full != ROOT and not full.startswith(ROOT.rstrip(os.sep) + os.sep):
        raise PermissionError("outside media folder")
    return full


def list_dir(rel, sort=None):
    full = safe_path(rel)
    dirs, files = [], []
    with os.scandir(full) as it:
        for e in it:
            if skip(e.name):
                continue
            try:
                if e.is_dir():
                    dirs.append(e.name)
                elif is_video(e.name):
                    files.append((e.name, e.stat().st_size))
            except OSError:
                continue
    base = "/".join(p for p in (rel or "").split("/") if p)
    j = (lambda n: f"{base}/{n}") if base else (lambda n: n)
    hist = played_files()
    mode = get_sort(sort)
    fails = failed_files()
    items = ([{"name": d, "path": j(d), "dir": True, "played": played_dir(j(d), hist)} for d in dirs]
             + [{"name": f, "path": j(f), "dir": False, "size": s, "played": hist.get(j(f), 0),
                 "failed": fails.get(j(f))} for f, s in files])
    return {"path": base, "sort": mode, "items": sort_items(items, mode)}


INDEX = []
INDEX_LOCK = threading.Lock()


def build_index():
    items = []
    for dp, dns, fns in os.walk(ROOT):
        dns[:] = [d for d in dns if not skip(d)]
        rb = os.path.relpath(dp, ROOT)
        rb = "" if rb == "." else rb.replace(os.sep, "/")
        for d in dns:
            items.append((norm(d), f"{rb}/{d}" if rb else d, d, True, 0))
        for f in fns:
            if not skip(f) and is_video(f):
                try:
                    size = os.path.getsize(os.path.join(dp, f))
                except OSError:
                    size = 0
                items.append((norm(f), f"{rb}/{f}" if rb else f, f, False, size))
    with INDEX_LOCK:
        INDEX[:] = items
    print(f"Indexed {len(items)} folders/videos")


def index_loop():
    while True:
        try:
            build_index()
        except Exception as e:
            print("Index error:", e)
        time.sleep(600)  # re-index every 10 minutes


def search(q, sort=None, limit=300):
    terms = norm(q).split()
    if not terms:
        return []
    hist, fails = played_files(), failed_files()
    res = []
    with INDEX_LOCK:
        for low, rel, name, isdir, size in INDEX:
            if all(t in low for t in terms):
                res.append({"name": name, "path": rel, "dir": isdir, "size": size,
                            "played": played_dir(rel, hist) if isdir else hist.get(rel, 0),
                            "failed": None if isdir else fails.get(rel)})
                if len(res) >= limit:
                    break
    return sort_items(res, get_sort(sort))


# ---------------------------------------------------------------- logging / settings

def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def debug(*a):
    if ARGS and ARGS.debug:
        log(*a)


CONF_DIR = os.path.join(os.path.expanduser("~"), ".config", "couchplay")
CFG_PATH = os.path.join(CONF_DIR, "settings.json")
# tvs: udn -> {name, host, mac, used}: the last MAX_TVS used; selected: the TV in use; locations: media folder -> its own settings ({sort, end});
# jumps: [short, long] seconds of the page's skip buttons
CFG = {"tvs": {}, "selected": None, "locations": {}, "jumps": None}
CFG_LOCK = threading.Lock()
# per media folder, in CONF_DIR/cache/: history: rel path -> {"t": last played (epoch s)}
# searches: last 5 used, newest first; now: {path, title, pos} of the current video, for resume
CACHE = {"root": "", "history": {}, "searches": [], "now": None}
CACHE_LOCK = threading.Lock()
SORTS = ("name", "recent")


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path, obj, lock):
    with lock:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except OSError as e:
            log(f"Can't save {path}:", e)


def load_cfg():
    data = read_json(CFG_PATH)
    CFG["tvs"] = dict(data.get("tvs") or {})
    CFG["selected"] = data.get("selected")
    for u, t in CFG["tvs"].items():  # settings from before the history: the selection is newest
        t.setdefault("used", 2 if u == CFG["selected"] else 1)
        t.pop("seen", None)
    CFG["locations"] = dict(data.get("locations") or {})
    CFG["jumps"] = data.get("jumps")


def save_cfg():
    write_json(CFG_PATH, CFG, CFG_LOCK)


def loc_settings():
    return CFG["locations"].setdefault(ROOT, {})


def get_sort(requested=None):
    if requested in SORTS:
        return requested
    s = loc_settings().get("sort")
    return s if s in SORTS else "name"


END_MODES = ("stop", "pause", "loop")  # what happens when a video reaches its end


def get_end():
    ls = loc_settings()
    m = ls.get("end")
    if m not in END_MODES:
        m = "loop" if ls.get("loop") else "stop"  # older setting: loop on/off
    return m


def set_end(mode):
    if mode not in END_MODES:
        raise ValueError(f"unknown end mode {mode}")
    ls = loc_settings()
    ls["end"] = mode
    ls.pop("loop", None)
    save_cfg()


DEFAULT_JUMPS = [10, 60]


def get_jumps():
    j = CFG.get("jumps")
    ok = isinstance(j, list) and len(j) == 2 and all(isinstance(x, int) and MIN_JUMP <= x <= 3600 for x in j)
    return j if ok else list(DEFAULT_JUMPS)


def set_jumps(j):
    try:
        j = [int(x) for x in j]
    except (TypeError, ValueError):
        raise ValueError("jump lengths must be whole seconds")
    if len(j) != 2 or not all(MIN_JUMP <= x <= 3600 for x in j):
        raise ValueError(f"jump lengths must be between {MIN_JUMP} s and 1 h")
    CFG["jumps"] = j
    save_cfg()


def set_sort(mode):
    if mode not in SORTS:
        raise ValueError(f"unknown sort {mode}")
    loc_settings()["sort"] = mode
    save_cfg()


def cache_path():
    name = re.sub(r"[^\w.-]+", "_", os.path.basename(ROOT.rstrip(os.sep)) or "root")[:40]
    h = hashlib.sha1(ROOT.encode("utf-8")).hexdigest()[:8]
    return os.path.join(CONF_DIR, "cache", f"{name}-{h}.json")


def load_cache():
    data = read_json(cache_path())
    CACHE["root"] = ROOT
    CACHE["history"] = dict(data.get("history") or {})
    CACHE["searches"] = [q for q in (data.get("searches") or []) if isinstance(q, str)][:5]
    now = data.get("now")
    if isinstance(now, dict) and now.get("path"):
        CACHE["now"] = now
        NOW.update(path=now["path"], title=now.get("title"), pos=now.get("pos") or 0, dur=0)


def save_cache():
    write_json(cache_path(), CACHE, CACHE_LOCK)


_now_saved = [0.0]


def save_now(force=False):
    """Persist what's playing and where, so ▶️ can resume after a restart."""
    now = ({"path": NOW["path"], "title": NOW.get("title"), "pos": int(NOW.get("pos") or 0)}
           if NOW.get("path") else None)
    if now == CACHE.get("now"):
        return
    CACHE["now"] = now
    if force or time.time() - _now_saved[0] > 15:  # position changes every poll: throttle
        _now_saved[0] = time.time()
        save_cache()


def add_history(rel, failed=None):
    """Record a play; failed = why the TV couldn't play it (cleared by the next good play)."""
    CACHE["history"][rel] = {"t": int(time.time()), **({"failed": failed} if failed else {})}
    save_cache()


def add_search(q):
    q = " ".join((q or "").split())
    if q:
        key = norm(q)
        CACHE["searches"] = [q] + [x for x in CACHE["searches"] if norm(x) != key][:4]
        save_cache()
    return list(CACHE["searches"])


def forget(rel):
    if CACHE["history"].pop(rel, None) is not None:
        save_cache()
        log(f"Removed from history (file is gone): {rel}")


def played_files():
    return {k: v.get("t", 0) for k, v in list(CACHE["history"].items())}


def failed_files():
    return {k: v["failed"] for k, v in list(CACHE["history"].items()) if v.get("failed")}


def played_dir(rel, hist):
    prefix = rel + "/"
    return max((t for k, t in hist.items() if k.startswith(prefix)), default=0)


def sort_items(items, mode):
    if mode == "recent":  # last played first, never-played by name after them
        items.sort(key=lambda i: (not i["dir"], -(i.get("played") or 0), natural_key(i["name"])))
    else:
        items.sort(key=lambda i: (not i["dir"], natural_key(i["name"])))
    return items


# ---------------------------------------------------------------- network helpers

IP_RE = re.compile(r"^\d+\.\d+\.\d+\.\d+$")
MAC_RE = re.compile(r"(?:[0-9a-fA-F]{1,2}[:-]){5}[0-9a-fA-F]{1,2}")


def local_ip(host="8.8.8.8"):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


_ips_cache = [0.0, []]


def local_ips():
    """All IPv4 addresses of this machine (SSDP must go out on every interface:
    Windows often has Hyper-V / VPN adapters that swallow multicast)."""
    if time.time() - _ips_cache[0] < 60:
        return _ips_cache[1]
    ips = {local_ip()}
    try:
        for ai in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(ai[4][0])
    except OSError:
        pass
    res = sorted(ip for ip in ips if not ip.startswith("127.")) or ["0.0.0.0"]
    _ips_cache[:] = [time.time(), res]
    return res


def norm_mac(m):
    parts = [p.zfill(2) for p in re.split(r"[:-]", m.lower())]
    mac = ":".join(parts)
    return None if mac in ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff") else mac


def lookup_mac(ip):
    """MAC of a LAN host, from the ARP cache (filled because we just talked to it)."""
    try:
        if os.path.exists("/proc/net/arp"):
            with open("/proc/net/arp") as f:
                for line in f:
                    p = line.split()
                    if len(p) > 3 and p[0] == ip and MAC_RE.fullmatch(p[3]):
                        return norm_mac(p[3])
        cmd = ["arp", "-a", ip] if os.name == "nt" else ["arp", "-n", ip]
        out = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                             timeout=5).stdout
        pat = re.compile(r"(?<![\d.])" + re.escape(ip) + r"(?![\d])")
        for line in out.splitlines():
            if pat.search(line):
                m = MAC_RE.search(line)
                if m:
                    return norm_mac(m.group(0))
    except Exception as e:
        debug("MAC lookup failed:", e)
    return None


def send_wol(mac, host=None):
    pkt = b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16
    src = local_ip(host) if host else local_ip()
    targets = {"255.255.255.255"}
    if host and IP_RE.match(host):
        targets.add(host)  # works while the PC still has the TV in its ARP cache
        targets.add(host.rsplit(".", 1)[0] + ".255")
    if IP_RE.match(src) and not src.startswith("127."):
        targets.add(src.rsplit(".", 1)[0] + ".255")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            s.bind((src, 0))  # go out on the interface that faces the TV
        except OSError:
            pass
        for _ in range(3):
            for t in targets:
                for port in (9, 7):
                    try:
                        s.sendto(pkt, (t, port))
                    except OSError as e:
                        debug(f"WoL to {t}:{port} failed: {e}")
            time.sleep(0.1)
    finally:
        s.close()


# ---------------------------------------------------------------- TV (DLNA)

class TVError(RuntimeError):
    def __init__(self, msg, code=None):
        super().__init__(msg)
        self.code = code  # set when the TV answered (with an error), None if unreachable


NO_TV = "The TV is off or unreachable (⚙️ to turn it on)"
CHOOSE_TV = "Several TVs are on: choose one in ⚙️"
IDLE = ("", "STOPPED", "NO_MEDIA_PRESENT")


class Renderer:
    def __init__(self, udn, name, host, loc, avt, rc):
        self.udn, self.name, self.host, self.loc, self.avt, self.rc = udn, name, host, loc, avt, rc
        self.missed = 0  # consecutive scans it didn't answer


RENDERERS = {}  # udn -> Renderer seen by SSDP
_renderer = None
_last_scan = 0.0
_rlock = threading.Lock()
_soap_lock = threading.Lock()  # one SOAP request to the TV at a time


def _tag(el):
    return el.tag.rsplit("}", 1)[-1]


def ssdp_locations(timeout=3.0, extra_hosts=()):
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
           'MAN: "ssdp:discover"\r\nMX: 2\r\n'
           f"ST: {MEDIA_RENDERER}\r\n\r\n").encode()
    socks = []
    for ip in local_ips():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            if ip != "0.0.0.0":
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
            s.bind((ip, 0))
            socks.append(s)
        except OSError:
            s.close()
    dests = [("239.255.255.250", 1900)] + [(h, 1900) for h in extra_hosts]
    locs = set()
    try:
        for _ in range(2):
            for s in socks:
                for d in dests:
                    try:
                        s.sendto(msg, d)
                    except OSError:
                        pass
        end = time.time() + timeout
        while socks:
            left = end - time.time()
            if left <= 0:
                break
            ready, _, _ = select.select(socks, [], [], left)
            for s in ready:
                try:
                    data, _ = s.recvfrom(65507)
                except OSError:
                    continue
                m = re.search(rb"(?im)^location:\s*(\S+)", data)
                if m:
                    locs.add(m.group(1).decode(errors="replace"))
    finally:
        for s in socks:
            s.close()
    return locs


def describe(loc):
    with urllib.request.urlopen(loc, timeout=4) as r:
        root = ET.fromstring(r.read())
    base, name, udn, avt, rc = loc, "", "", None, None
    for el in root.iter():
        t = _tag(el)
        if t == "URLBase" and (el.text or "").strip():
            base = el.text.strip()
        elif t == "friendlyName" and not name:
            name = (el.text or "").strip()
        elif t == "UDN" and not udn:
            udn = (el.text or "").strip()
    for el in root.iter():
        if _tag(el) == "service":
            d = {_tag(c): (c.text or "").strip() for c in el}
            st = d.get("serviceType", "")
            url = urllib.parse.urljoin(base, d.get("controlURL", ""))
            if st.startswith("urn:schemas-upnp-org:service:AVTransport:"):
                avt = (st, url)
            elif st.startswith("urn:schemas-upnp-org:service:RenderingControl:"):
                rc = (st, url)
    host = urllib.parse.urlsplit(loc).hostname
    return Renderer(udn or host, name or host, host, loc, avt, rc) if avt else None


MAX_TVS = 5  # TVs kept in the settings: the last ones used


def remember(r):
    """Keep a used TV's address current, and learn its MAC (to wake it) while it is on."""
    t = CFG["tvs"].get(r.udn)
    if t is None:
        return
    changed = t.get("name") != r.name or t.get("host") != r.host
    if t.get("host") != r.host:
        t.pop("mac", None)
    t["name"], t["host"] = r.name, r.host
    if not t.get("mac"):
        mac = lookup_mac(r.host)
        if mac:
            t["mac"] = mac
            changed = True
            log(f"  {r.name}: MAC {mac} (used to wake it up)")
    if changed:
        save_cfg()


def discover():
    """The renderers that answer now (takes ~3 s: call it without holding _rlock)."""
    extra = {t["host"] for t in list(CFG["tvs"].values()) if t.get("host")}
    if ARGS.tv and IP_RE.match(ARGS.tv):
        extra.add(ARGS.tv)
    mine = set(local_ips())
    found = {}
    for loc in ssdp_locations(extra_hosts=extra):
        try:
            r = describe(loc)
        except Exception as e:
            debug(f"Can't read {loc}: {e}")
            continue
        if r and r.udn not in found and r.host not in mine:  # skip this PC's own renderer
            found[r.udn] = r
    return list(found.values())


def scan(found=None):
    """Update RENDERERS from a discover() result (or run one). Call with _rlock held."""
    global _last_scan
    _last_scan = time.time()
    if found is None:
        found = discover()
    seen = set()
    for r in found:
        seen.add(r.udn)
        old = RENDERERS.get(r.udn)
        if not old or old.missed >= 2 or old.loc != r.loc:
            log(f"  found renderer: {r.name} ({r.host})")
        RENDERERS[r.udn] = r
        remember(r)
    for u, r in RENDERERS.items():
        if u not in seen:
            r.missed += 1
            if r.missed == 2:
                log(f"  lost renderer: {r.name} ({r.host})")


def online():
    return {u: r for u, r in list(RENDERERS.items()) if r.missed < 2}


def pick():
    """The selected TV if it is on (None if off: play() wakes it). With no TV selected yet:
    the --tv match or the only TV that is on becomes the selection; with several, the user picks."""
    on = online()
    sel = CFG.get("selected")
    if sel in CFG["tvs"]:
        return on.get(sel)
    cands = list(on.values())
    if ARGS.tv:
        cands = [r for r in cands if r.host == ARGS.tv or ARGS.tv.lower() in r.name.lower()]
    if len(cands) != 1:
        return None
    mark_used(cands[0])
    return cands[0]


def _choose():
    """Set _renderer from pick(). Call with _rlock held."""
    global _renderer
    r = pick()
    if r and (not _renderer or r.udn != _renderer.udn or r.loc != _renderer.loc):
        log(f"Using TV: {r.name} ({r.host})")
    _renderer = r
    return r


def get_renderer(refresh=False, min_gap=10.0):
    with _rlock:
        if _renderer and not refresh:
            return _renderer
        if refresh and time.time() - _last_scan >= min_gap:  # don't rescan constantly
            scan()
        return _choose()


def rescan():
    """Look for TVs (when the page's settings are open). Discovery takes ~3 s and runs
    outside the lock, so TV commands aren't held up by it."""
    found = discover()
    with _rlock:
        scan(found)
        _choose()


def no_tv():
    if CFG.get("selected") in CFG["tvs"]:
        return TVError(NO_TV)
    return TVError(CHOOSE_TV if len(online()) > 1 else "No TV found: turn one on, then ⚙️ ↻")


def mark_used(r):
    """Renderer r becomes the selected TV, first in the history of the last MAX_TVS used."""
    t = CFG["tvs"].setdefault(r.udn, {})
    t["used"] = time.time()
    CFG["selected"] = r.udn
    for u in sorted(CFG["tvs"], key=lambda u: -CFG["tvs"][u].get("used", 0))[MAX_TVS:]:
        log(f"Forgetting {CFG['tvs'][u].get('name') or u} (only the last {MAX_TVS} TVs used are kept)")
        del CFG["tvs"][u]
    save_cfg()
    remember(r)  # name, address and MAC


def select_tv(udn):
    with _rlock:
        r = RENDERERS.get(udn)
        if r:
            mark_used(r)
        elif udn in CFG["tvs"]:  # off: just make it the selection
            CFG["tvs"][udn]["used"] = time.time()
            CFG["selected"] = udn
            save_cfg()
        else:
            raise ValueError("unknown TV")
        changed = udn != (_renderer.udn if _renderer else None)
        _choose()
    if changed:
        NOW.clear()
        save_now(force=True)
    log(f"Selected TV: {CFG['tvs'][udn].get('name')}")


def tv_list():
    """For the settings: the TVs used, last used first, then the others that are on.
    on: whether it answered the last scan."""
    def item(u, name):
        r = RENDERERS.get(u)
        return {"id": u, "name": name, "on": bool(r and r.missed == 0),
                "wake": bool(CFG["tvs"].get(u, {}).get("mac"))}
    used = sorted(CFG["tvs"].items(), key=lambda kv: -kv[1].get("used", 0))
    others = sorted((r for u, r in online().items() if u not in CFG["tvs"]), key=lambda r: r.name)
    return {"sel": CFG.get("selected") if CFG.get("selected") in CFG["tvs"] else None,
            "used": [item(u, t.get("name") or t.get("host") or u) for u, t in used],
            "others": [item(r.udn, r.name) for r in others]}


def soap(service, action, args=(), timeout=5):
    st, url = service
    inner = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in args)
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="{st}">{inner}</u:{action}></s:Body></s:Envelope>')
    req = urllib.request.Request(url, data=body.encode("utf-8"), method="POST", headers={
        "Content-Type": 'text/xml; charset="utf-8"', "SOAPAction": f'"{st}#{action}"'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        m = re.search(r"<errorDescription>(.*?)</errorDescription>", detail, re.S)
        c = re.search(r"<errorCode>\s*(\d+)\s*</errorCode>", detail)
        code = int(c.group(1)) if c else e.code
        debug(f"{action} -> error {code} {m.group(1) if m else ''}")
        raise TVError(f"TV refused {action}: {m.group(1) if m else 'error'} ({code})", code)
    out = {}
    for el in ET.fromstring(data).iter():
        if len(el) == 0 and el.text is not None:
            out[_tag(el)] = el.text
    if action not in ("GetTransportInfo", "GetPositionInfo", "GetVolume"):
        debug(f"{action} -> ok")
    return out


def tv(kind, action, args=(), min_gap=2.0, timeout=5, rescan=True):
    """SOAP call to the selected TV. On a network error, rescan (its address may have changed)
    and try once more, unless rescan=False."""
    err = None
    for attempt in ((0, 1) if rescan else (0,)):
        r = get_renderer(refresh=attempt == 1, min_gap=min_gap)
        if not r:
            raise no_tv()
        svc = r.avt if kind == "avt" else r.rc
        if not svc:
            raise TVError(f"TV doesn't support {action}", 0)
        try:
            with _soap_lock:
                return soap(svc, action, args, timeout)
        except TVError:
            raise
        except (OSError, http.client.HTTPException, ET.ParseError) as e:
            err = e
            debug(f"{action}: can't reach TV ({e})")
    raise TVError(f"Can't reach TV: {err}")


def avt(action, *args, **kw):
    """AVTransport call (instance 0)."""
    return tv("avt", action, [("InstanceID", 0), *args], **kw)


def rc(action, *args, **kw):
    """RenderingControl call (master channel)."""
    return tv("rc", action, [("InstanceID", 0), ("Channel", "Master"), *args], **kw)


def position(**kw):
    """(position, duration) in seconds; 0 when the TV doesn't say."""
    pi = avt("GetPositionInfo", **kw)
    return secs(pi.get("RelTime")), secs(pi.get("TrackDuration"))


def stop_quietly():
    try:
        avt("Stop")
    except TVError:
        pass  # normal when nothing is loaded


def tv_state(**kw):
    s = avt("GetTransportInfo", **kw).get("CurrentTransportState", "")
    return "PLAYING" if s == "LG_TRANSITIONING" else s  # LG reports it while playing


def state_or_none():
    try:
        return tv_state(timeout=3)
    except TVError:
        return None


def wait_state(pred, timeout):
    end = time.time() + timeout
    while True:
        s = state_or_none()
        if s is not None and pred(s):
            return True
        if time.time() >= end:
            return False
        time.sleep(0.5)


def retry(fn, what, tries, delay):
    for i in range(tries):
        try:
            return fn()
        except TVError as e:
            if i == tries - 1:
                raise
            debug(f"{what} failed ({e}), retrying")
            time.sleep(delay)


def wake():
    sel = CFG.get("selected")
    t = CFG["tvs"].get(sel) if sel else None
    if not t:
        withmac = [v for v in CFG["tvs"].values() if v.get("mac")]
        t = withmac[0] if len(withmac) == 1 else None
    if not t:
        raise TVError("No TV known yet - turn it on by hand once so the remote can learn it")
    if not t.get("mac"):
        raise TVError(f"Don't know {t.get('name')}'s MAC address, so can't wake it")
    send_wol(t["mac"], t.get("host"))
    log(f"Sent Wake-on-LAN to {t.get('name')} ({t['mac']})")
    return t.get("name") or "TV"


def ensure_tv(wait=45):
    """Return a renderer that answers, waking the TV with Wake-on-LAN if needed."""
    if not get_renderer() and CFG.get("selected") not in CFG["tvs"] and len(online()) > 1:
        raise TVError(CHOOSE_TV)  # nothing selected yet: let the user pick
    try:
        tv_state(timeout=3)
        return get_renderer()
    except TVError as e:
        if e.code is not None:  # it answered, so it's awake
            return get_renderer()
        first = e
    try:
        name = wake()
    except TVError as e:
        raise TVError(f"{first} ({e})")
    log(f"Waiting up to {wait}s for {name} to wake up")
    end, next_wol = time.time() + wait, time.time() + 10
    while time.time() < end:
        time.sleep(2)
        if time.time() >= next_wol:
            next_wol += 10
            try:
                wake()
            except TVError:
                pass
        try:
            get_renderer(refresh=True, min_gap=0)
            tv_state(min_gap=5, timeout=3)
        except TVError as e:
            if e.code is None:
                continue
        log(f"{name} is awake")
        time.sleep(2)  # its media player needs a moment
        return get_renderer()
    raise TVError(f"{name} didn't wake up. On the TV, turn on 'Turn on via Wi-Fi' "
                  "(Settings > General > Devices > External Devices > TV On With Mobile)")


def hms(t):
    t = max(0, int(t))
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


def secs(s):
    m = re.match(r"^(\d+):(\d{1,2}):(\d{1,2})", s or "")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) if m else 0


def seek(t):
    target = hms(t)
    if t != int(t):  # a keyframe time: the LG C1 takes H:MM:SS.mmm
        target += f".{int(round((t - int(t)) * 1000)):03d}"
    avt("Seek", ("Unit", "REL_TIME"), ("Target", target))


def seek_any(t):
    """Seek in any state. LG refuses Seek while paused (501) and silently ignores it while
    still loading, so: wait out loading; if paused, Play -> Seek -> Pause (stays paused)."""
    s = state_or_none()
    if s == "TRANSITIONING" or (s in IDLE and NOW.get("path")):
        wait_state(lambda x: x in ("PLAYING", "PAUSED_PLAYBACK"), 8)
        s = state_or_none()
    if s != "PAUSED_PLAYBACK":
        return seek(t)
    d, p = NOW.get("dur") or 0, NOW.get("pos") or 0
    try:
        p, dur = position(timeout=3)
        d = dur or d
    except TVError:
        pass
    if d and d - p <= 4 and NOW.get("path"):
        # Paused at the very end: after Play the video would end before the Seek lands.
        play(NOW["path"], t, paused=True)
        return
    with _seek_lock:
        avt("Play", ("Speed", "1"), timeout=3)
        end = time.time() + 3
        while state_or_none() != "PLAYING" and time.time() < end:
            time.sleep(0.05)
        try:
            retry(lambda: seek(t), "Seek", tries=3, delay=0.2)
        finally:
            ensure_paused()


_seek_lock = threading.Lock()
_jump_lock = threading.Lock()
_last_seek = {"to": 0.0, "at": 0.0}  # target and time of the last seek or jump


def jump_target(delta):
    """Where a jump of delta seconds lands. Based on the TV's current position, read now (the
    page's is up to a poll old), or on the previous target if that jump may not have landed yet,
    so quick taps add up."""
    with _jump_lock:
        now = time.time()
        s = state_or_none()
        playing = s == "PLAYING"
        if now - _last_seek["at"] < 4:
            base = _last_seek["to"] + (now - _last_seek["at"] if playing else 0)
        elif s in IDLE + (None,):  # dropped: ▶️/seek resumes from the saved position
            base = NOW.get("pos") or 0
        else:
            try:
                base = position(timeout=3)[0] + (0.5 if playing else 0)  # whole seconds: halfway
            except TVError:
                base = NOW.get("pos") or 0
        t = max(0.0, base + delta)
        d = NOW.get("dur") or 0
        if d:
            t = min(t, d - 1)
        kf = keyframes(safe_path(NOW["path"])) if NOW.get("path") else None
        if kf:
            k = snap_jump(kf, base, t, delta > 0)
            t = base if k is None else k + 0.05  # just past it, so the TV doesn't go one back
            if d:
                t = min(t, d - 1)
        else:
            t = round(t)
        _last_seek.update(to=t, at=now)  # a tap right after this one builds on it
        return t


def ensure_paused(tries=4):
    """Pause and check it held: right after a Seek, LG may accept a Pause and keep playing."""
    for _ in range(tries):
        try:
            avt("Pause", timeout=3)
        except TVError as e:
            debug("Pause:", e)
        time.sleep(0.7)
        if state_or_none() == "PAUSED_PLAYBACK":
            return
    raise TVError("TV didn't stay paused")


# ---------------------------------------------------------------- format check
# Whether a file plays is up to the TV: play() sends it and reports when the TV can't play it
# (confirm_started). This only suggests why, from formats known to fail on some TVs (measured
# on an LG C1: 10-bit H.264 and Vorbis audio above 96 kHz). Windows has no ffprobe and the
# script uses the standard library only, so the MP4/MOV and Matroska/WebM headers are read here.

class Unplayable(ValueError):
    pass


MAX_VORBIS_HZ = 96000  # 192 kHz Vorbis fails on the LG C1; FLAC/ALAC at 192 kHz play


def format_hints(full):
    """Likely reasons a TV can't play this file ([] if none found)."""
    ext = os.path.splitext(full)[1].lower()
    tracks = []
    try:
        with open(full, "rb") as f:
            if ext in (".mp4", ".m4v", ".mov"):
                tracks = mp4_tracks(f, os.fstat(f.fileno()).st_size)
            elif ext in (".mkv", ".webm"):
                tracks = mkv_tracks(f)
    except Exception as e:  # unreadable or unusual layout: no hint
        debug(f"Format check skipped for {full}: {e!r}")
    probs = []
    v = next((t for t in tracks if t["kind"] == "video"), None)
    a = next((t for t in tracks if t["kind"] == "audio"), None)  # the TV plays the first one
    if v and v.get("codec") == "h264":
        bits = v.get("bits") or (10 if v.get("profile") == 110 else 8)
        if bits > 8:
            probs.append(f"{bits}-bit H.264 video (many TVs only decode 8-bit H.264: "
                         "re-encode to HEVC or 8-bit H.264)")
    if a and "VORBIS" in (a.get("codec") or "").upper() and (a.get("rate") or 0) > MAX_VORBIS_HZ:
        probs.append(f"Vorbis audio at {a['rate'] / 1000:g} kHz (convert the audio to AAC 48 kHz)")
    return probs


def h264_bits(avcc):
    """Bit depth from an avcC record (MP4 box / Matroska CodecPrivate), via its first SPS."""
    if len(avcc) < 9 or not avcc[5] & 0x1F:
        return None
    n = int.from_bytes(avcc[6:8], "big")
    rbsp = avcc[9:8 + n].replace(b"\x00\x00\x03", b"\x00\x00")  # after the NAL header byte
    profile = rbsp[0]
    if profile not in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
        return 8  # profiles without the bit depth fields are always 8-bit
    bits, pos = "".join(f"{x:08b}" for x in rbsp[3:40]), 0

    def ue():  # Exp-Golomb
        nonlocal pos
        z = 0
        while bits[pos] == "0":
            z += 1
            pos += 1
        v = int(bits[pos:pos + z + 1], 2) - 1
        pos += z + 1
        return v

    ue()  # seq_parameter_set_id
    if ue() == 3:  # chroma_format_idc 4:4:4 has one more flag
        pos += 1
    return ue() + 8  # bit_depth_luma_minus8


def _boxes(b, i, end):
    while i + 8 <= end:
        size, typ, h = int.from_bytes(b[i:i + 4], "big"), b[i + 4:i + 8], 8
        if size == 1:
            size, h = int.from_bytes(b[i + 8:i + 16], "big"), 16
        elif size == 0:
            size = end - i
        if size < h or i + size > end:
            return
        yield typ, i + h, i + size
        i += size


def _box(b, s, e, *path):
    for name in path:
        for typ, cs, ce in _boxes(b, s, e):
            if typ == name:
                s, e = cs, ce
                break
        else:
            return None
    return s, e


def mp4_moov(f, size):
    pos, moov = 0, None
    while pos + 8 <= size:  # top level: find moov (at the start or the end of the file)
        f.seek(pos)
        h = f.read(16)
        n, typ, hl = int.from_bytes(h[:4], "big"), h[4:8], 8
        if n == 1:
            n, hl = int.from_bytes(h[8:16], "big"), 16
        elif n == 0:
            n = size - pos
        if n < hl:
            break
        if typ == b"moov":
            if n <= 64 << 20:
                f.seek(pos)
                moov = f.read(n)
            break
        pos += n
    return moov


def mp4_tracks(f, size):
    moov = mp4_moov(f, size)
    if not moov:
        return []
    tracks = []
    for typ, s, e in _boxes(moov, 8, len(moov)):
        mdia = _box(moov, s, e, b"mdia") if typ == b"trak" else None
        hdlr = mdia and _box(moov, *mdia, b"hdlr")
        mdhd = mdia and _box(moov, *mdia, b"mdhd")
        stsd = mdia and _box(moov, *mdia, b"minf", b"stbl", b"stsd")
        if not (hdlr and mdhd and stsd):
            continue
        handler = moov[hdlr[0] + 8:hdlr[0] + 12]
        es = stsd[0] + 8  # first sample entry
        fourcc, body = moov[es + 4:es + 8], es + 8
        entry_end = min(stsd[1], es + int.from_bytes(moov[es:es + 4], "big"))
        if handler == b"vide":
            t = {"kind": "video", "codec": fourcc.decode("latin-1")}
            if fourcc in (b"avc1", b"avc3"):
                t["codec"] = "h264"
                avcc = _box(moov, body + 78, entry_end, b"avcC")
                if avcc:
                    rec = moov[avcc[0]:avcc[1]]
                    t["profile"], t["bits"] = rec[1], h264_bits(rec)
            tracks.append(t)
        elif handler == b"soun":
            ms = mdhd[0]
            scale = int.from_bytes(moov[ms + (20 if moov[ms] == 1 else 12):][:4], "big")
            if int.from_bytes(moov[body + 8:body + 10], "big") == 2:  # QuickTime v2: float64
                rate = int(struct.unpack(">d", moov[body + 32:body + 40])[0])
            else:  # 16.16 fixed point, 0 when the rate doesn't fit: then the track timescale
                rate = int.from_bytes(moov[body + 24:body + 26], "big") or scale
            tracks.append({"kind": "audio", "rate": rate})
    return tracks


def _vint(b, i, size=True):
    first = b[i]
    n = 1
    while n <= 8 and not first & (0x80 >> (n - 1)):
        n += 1
    if n > 8:
        raise ValueError("bad EBML number")
    v = first & (0xFF >> n) if size else first
    for x in b[i + 1:i + n]:
        v = v << 8 | x
    return v, i + n, size and v == (1 << 7 * n) - 1  # value, next index, unknown size


def _elements(b, i, end):
    while i < end:
        eid, i, _ = _vint(b, i, size=False)
        n, i, _ = _vint(b, i)
        yield eid, i, min(i + n, end)
        i += n


def _mkv_head(f, pos):
    """The element at pos: id, data start, size, size unknown."""
    f.seek(pos)
    h = f.read(16)
    eid, i, _ = _vint(h, 0, size=False)
    n, i, unknown = _vint(h, i)
    return eid, pos + i, n, unknown


def mkv_tracks(f):
    def head(pos):
        return _mkv_head(f, pos)

    eid, pos, n, _ = head(0)
    if eid != 0x1A45DFA3:  # EBML header
        return []
    eid, pos, n, unknown = head(pos + n)
    if eid != 0x18538067:  # Segment
        return []
    end = None if unknown else pos + n
    while end is None or pos < end:  # Tracks come before the clusters in practice
        eid, data, n, unknown = head(pos)
        if eid == 0x1654AE6B:
            f.seek(data)
            tracks_data = f.read(min(n, 16 << 20))
            break
        if eid == 0x1F43B675 or unknown:  # reached a Cluster: give up
            return []
        pos = data + n
    else:
        return []
    out = []
    for eid, s, e in _elements(tracks_data, 0, len(tracks_data)):
        if eid != 0xAE:  # TrackEntry
            continue
        t = {}
        for cid, cs, ce in _elements(tracks_data, s, e):
            val = tracks_data[cs:ce]
            if cid == 0x83:  # TrackType
                t["kind"] = {1: "video", 2: "audio"}.get(int.from_bytes(val, "big"), "other")
            elif cid == 0x86:  # CodecID
                t["codec"] = "h264" if val == b"V_MPEG4/ISO/AVC" else val.decode("latin-1")
            elif cid == 0x63A2:  # CodecPrivate
                t["private"] = val
            elif cid == 0xE1:  # Audio
                for aid, as_, ae in _elements(tracks_data, cs, ce):
                    if aid == 0xB5:  # SamplingFrequency (float)
                        fmt = ">f" if ae - as_ == 4 else ">d"
                        t["rate"] = int(struct.unpack(fmt, tracks_data[as_:ae])[0])
        if t.get("codec") == "h264" and t.get("private"):
            t["profile"], t["bits"] = t["private"][1], h264_bits(t["private"])
        if t.get("kind") == "audio":
            t.setdefault("rate", 8000)  # the Matroska default
        out.append(t)
    return [t for t in out if "kind" in t]


# ---------------------------------------------------------------- keyframes
# A seek lands on a keyframe: measured on an LG C1 with an MKV whose keyframes are 8.34 s apart,
# the TV goes to the last keyframe at or before the target (or the next one if it is less than
# ~0.4 s after). So a jump shorter than the keyframe spacing can land behind where it started.
# Jumps aim at real keyframes instead, read from the file: MKV Cues, MP4 sync samples (stss).

_kf_cache = {}


def keyframes(full):
    """Sorted keyframe times in seconds, or None (unknown, or every frame is one)."""
    try:
        key = (full, os.path.getmtime(full))
    except OSError:
        return None
    if key not in _kf_cache:
        ext = os.path.splitext(full)[1].lower()
        kf = None
        try:
            with open(full, "rb") as f:
                if ext in (".mp4", ".m4v", ".mov"):
                    kf = mp4_keyframes(f, os.fstat(f.fileno()).st_size)
                elif ext in (".mkv", ".webm"):
                    kf = mkv_keyframes(f)
        except Exception as e:
            debug(f"No keyframe list for {full}: {e!r}")
        if len(_kf_cache) > 20:
            _kf_cache.clear()
        _kf_cache[key] = sorted(set(kf)) if kf and len(kf) > 1 else None
        if _kf_cache[key]:
            k = _kf_cache[key]
            debug(f"{len(k)} keyframes, {(k[-1] - k[0]) / (len(k) - 1):.1f} s apart on average")
    return _kf_cache[key]


def mp4_keyframes(f, size):
    moov = mp4_moov(f, size)
    if not moov:
        return None
    for typ, s, e in _boxes(moov, 8, len(moov)):
        mdia = _box(moov, s, e, b"mdia") if typ == b"trak" else None
        hdlr = mdia and _box(moov, *mdia, b"hdlr")
        if not hdlr or moov[hdlr[0] + 8:hdlr[0] + 12] != b"vide":
            continue
        mdhd = _box(moov, *mdia, b"mdhd")
        stts = _box(moov, *mdia, b"minf", b"stbl", b"stts")
        stss = _box(moov, *mdia, b"minf", b"stbl", b"stss")
        if not (mdhd and stts and stss):
            return None  # no stss: every frame is a keyframe
        ms = mdhd[0]
        scale = int.from_bytes(moov[ms + (20 if moov[ms] == 1 else 12):][:4], "big")
        u32 = lambda i: int.from_bytes(moov[i:i + 4], "big")
        sync = [u32(stss[0] + 8 + 4 * i) for i in range(u32(stss[0] + 4))]  # 1-based samples
        runs = [(u32(stts[0] + 8 + 8 * i), u32(stts[0] + 12 + 8 * i)) for i in range(u32(stts[0] + 4))]
        out, n, t, ri = [], 1, 0, 0  # walk the sample durations up to each sync sample
        for want in sync:
            while ri < len(runs) and n + runs[ri][0] <= want:
                n += runs[ri][0]
                t += runs[ri][0] * runs[ri][1]
                ri += 1
            if ri >= len(runs):
                break
            out.append((t + (want - n) * runs[ri][1]) / scale)
        return out
    return None


def mkv_keyframes(f):
    eid, pos, n, _ = _mkv_head(f, 0)
    if eid != 0x1A45DFA3:
        return None
    eid, seg, n, unknown = _mkv_head(f, pos + n)
    if eid != 0x18538067:
        return None
    end = None if unknown else seg + n
    scale, video, cues, pos = 1000000, None, None, seg
    while end is None or pos < end:  # header elements, up to the first Cluster
        eid, data, n, unknown = _mkv_head(f, pos)
        if eid == 0x1F43B675 or unknown:
            break
        if eid in (0x114D9B74, 0x1549A966, 0x1654AE6B, 0x1C53BB6B) and n <= 16 << 20:
            f.seek(data)
            b = f.read(n)
            if eid == 0x114D9B74:  # SeekHead: where the Cues are (often at the end)
                for sid, ss, se in _elements(b, 0, len(b)):
                    entry = {i: b[x:y] for i, x, y in _elements(b, ss, se)} if sid == 0x4DBB else {}
                    if entry.get(0x53AB) == b"\x1c\x53\xbb\x6b" and cues is None:
                        cues = seg + int.from_bytes(entry.get(0x53AC, b""), "big")
            elif eid == 0x1549A966:  # Info: TimestampScale
                for iid, x, y in _elements(b, 0, len(b)):
                    if iid == 0x2AD7B1:
                        scale = int.from_bytes(b[x:y], "big")
            elif eid == 0x1654AE6B:  # Tracks: the video track's number
                for tid, x, y in _elements(b, 0, len(b)):
                    t = {i: b[p:q] for i, p, q in _elements(b, x, y)} if tid == 0xAE else {}
                    if int.from_bytes(t.get(0x83, b""), "big") == 1 and video is None:
                        video = int.from_bytes(t.get(0xD7, b""), "big")
            else:
                cues = pos
        pos = data + n
    if cues is None:
        return None
    eid, data, n, _ = _mkv_head(f, cues)
    if eid != 0x1C53BB6B or n > 64 << 20:
        return None
    f.seek(data)
    b = f.read(n)
    out = []
    for pid, x, y in _elements(b, 0, len(b)):
        if pid != 0xBB:  # CuePoint
            continue
        t, tracks = None, set()
        for cid, p, q in _elements(b, x, y):
            if cid == 0xB3:  # CueTime
                t = int.from_bytes(b[p:q], "big")
            elif cid == 0xB7:  # CueTrackPositions
                tracks |= {int.from_bytes(b[i:j], "big") for k, i, j in _elements(b, p, q) if k == 0xF7}
        if t is not None and (video is None or video in tracks):
            out.append(t * scale / 1e9)
    return out


JUMP_SLACK = 1.5  # a jump may fall this much short of its step, to stay on a nearer keyframe
MIN_JUMP = 5  # seconds: shorter steps are refused, they'd mostly hit the same keyframe


def snap_jump(kf, base, target, forward):
    """The keyframe to aim at for a jump from base to target: the first one at least the step
    minus JUMP_SLACK away. Near the ends of the file, the last one that still moves (None:
    nowhere to go)."""
    if forward:
        past = [k for k in kf if k >= target - JUMP_SLACK]
        rest = [k for k in kf if k > base + 0.5]
        return past[0] if past else (rest[-1] if rest else None)
    before = [k for k in kf if k <= target + JUMP_SLACK]
    rest = [k for k in kf if k < base - 0.5]
    return before[-1] if before else (rest[0] if rest else None)


def snap_seek(kf, t):
    """Where the TV lands for a seek to t: the last keyframe at or before it (see above)."""
    before = [k for k in kf if k <= t + 0.3]
    return before[-1] if before else t


_play_gen = [0]  # bumped by every play(): an older play's check then stands down


def confirm_started(gen, loaded_at, timeout=25, stuck=15):
    """After Play: True once it really plays, False if the TV can't play the file, None if
    unclear or another play started meanwhile. Measured on an LG C1: with a file it can't
    decode, Play hangs and then fails (701), and the TV stays TRANSITIONING without ever
    learning the duration. Other TVs may drop back to STOPPED instead."""
    seen_active = False  # loading or playing seen: from then on, idle means it was dropped
    idle_since = playing_since = None
    while _play_gen[0] == gen and time.time() - loaded_at < timeout:
        s, now = state_or_none(), time.time()
        try:
            p, d = position(timeout=3)
        except TVError:
            p, d = 0, 0
        if s == "PLAYING":
            seen_active, idle_since = True, None
            playing_since = playing_since or now
            if p >= 1 or now - playing_since >= 3:  # some TVs never report a position
                return True
        elif s in IDLE:
            playing_since = None
            if seen_active and d:
                return True  # it played (a very short file can end before the check sees it)
            idle_since = idle_since or now
            if now - idle_since >= (1 if seen_active else 4):  # not a blip between load and play
                return False
        else:
            seen_active, idle_since, playing_since = True, None, None
        if not d and s != "PLAYING" and now - loaded_at >= stuck:
            return False  # still loading and doesn't even know the duration
        time.sleep(0.5)
    return None


def play(rel, start_at=0, paused=False):
    rel = "/".join(p for p in rel.split("/") if p)
    full = safe_path(rel)
    if not os.path.isfile(full):
        forget(rel)
        if NOW.get("path") == rel:
            NOW.clear()
            save_now(force=True)
        raise FileNotFoundError(rel)
    _play_gen[0] += 1  # tells an older play still talking to the TV to give up
    gen = _play_gen[0]
    with _play_lock:  # one play sequence at a time, or their TV commands interleave
        try:
            _play(rel, full, gen, start_at, paused)
        except Superseded:
            debug(f"Gave up on {rel}: another file was picked")


class Superseded(Exception):
    pass


_play_lock = threading.Lock()


def invisible_title(rel):
    """A title the TV's overlay shows as nothing, different for each file.

    The TV resumes a video where the last one with the same title stopped, so one shared title
    made every file resume. This is 32 bits of a hash of the path, written with two invisible
    characters (zero-width space and non-joiner, both blank on the LG overlay). A plain space
    doesn't work: the TV treats it as empty and shows the URL-encoded file name instead."""
    h = int(hashlib.sha1(rel.encode("utf-8")).hexdigest(), 16)
    return "".join("\u200c" if h >> i & 1 else "\u200b" for i in range(32))


def _play(rel, full, gen, start_at, paused):
    def check():
        if _play_gen[0] != gen:
            raise Superseded

    check()
    loaded_at = [0.0]
    r = ensure_tv()
    if not r:
        raise no_tv()
    url = f"http://{local_ip(r.host)}:{ARGS.port}/media/{urllib.parse.quote(rel)}"
    mime = mime_for(full)
    title = os.path.splitext(os.path.basename(full))[0]
    didl = ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            '<item id="1" parentID="0" restricted="1">'
            f'<dc:title>{invisible_title(rel)}</dc:title><upnp:class>object.item.videoItem</upnp:class>'
            f'<res protocolInfo="http-get:*:{mime}:{DLNA_FEATURES}" size="{os.path.getsize(full)}">'
            f'{escape(url)}</res></item></DIDL-Lite>')
    log(f"Play on {r.name}: {rel}" + (f" from {hms(start_at)}" if start_at else ""))

    def do_play():
        check()
        try:
            avt("Play", ("Speed", "1"), rescan=False)  # a timeout here means "busy loading"
        except TVError:
            # LG often refuses Play while it is still loading, then plays anyway
            if state_or_none() not in ("PLAYING", "TRANSITIONING"):
                raise

    def start():
        check()
        NOW.pop("near_end", None)  # the Stop below must not look like the end of a loop
        stop_quietly()  # also ends a load the TV is stuck on (a file it can't play)
        if not wait_state(lambda s: s != "TRANSITIONING", 5):  # let a load/error settle
            stop_quietly()
        time.sleep(0.5)
        check()
        retry(lambda: avt("SetAVTransportURI", ("CurrentURI", url), ("CurrentURIMetaData", didl)),
              "SetAVTransportURI", tries=3, delay=1.5)
        loaded_at[0] = time.time()
        NOW.clear()
        NOW.update(title=title, path=rel, pos=start_at, dur=0)
        save_now(force=True)
        wait_state(lambda s: s != "TRANSITIONING", 5)
        check()
        retry(do_play, "Play", tries=8, delay=1)

    try:
        start()
    except TVError as e:
        if e.code is None:
            raise  # TV unreachable: retrying the sequence won't help
        # The TV was busy (e.g. 701 "Transition not available" after a file it couldn't play).
        # Picking the file again works, so do that: reset and run the whole sequence once more.
        log(f"Starting playback failed ({e}); resetting the TV player and trying again")
        stop_quietly()
        wait_state(lambda s: s in IDLE, 5)
        time.sleep(1.5)
        start()
    started = confirm_started(gen, loaded_at[0])
    check()
    if started is False:
        stop_quietly()  # don't leave the TV stuck loading
        hints = format_hints(full)
        log(f"The TV couldn't play {rel}"
            + (": " + "; ".join(hints) if hints else " (unsupported format?)"))
        NOW.clear()
        save_now(force=True)
        add_history(rel, failed="; ".join(h.split(" (")[0] for h in hints) or "unsupported format")
        raise Unplayable(f"The TV couldn't play this file ({title}). "
                         + ("Possible cause: " + "; ".join(hints) + "." if hints else
                            "Its video or audio format is probably not supported."))
    add_history(rel)
    if start_at >= 5:
        if wait_state(lambda s: s == "PLAYING", 20):
            time.sleep(1.5)
            try:
                retry(lambda: seek(start_at), "Seek", tries=4, delay=1.5)
            except TVError as e:
                log("Couldn't jump to the saved position:", e)
    elif started:
        # The TV may resume where it last stopped a video it takes for this one: start over.
        try:
            p, _ = position(timeout=3)
            if p > start_at + 5:
                log(f"The TV started {rel} at {hms(p)} by itself: going back to {hms(start_at)}")
                retry(lambda: seek(start_at), "Seek", tries=4, delay=1.5)
        except TVError as e:
            log("Couldn't go back to the start:", e)
    if paused:
        wait_state(lambda s: s == "PLAYING", 10)
        ensure_paused()


def get_volume(**kw):
    try:
        out = rc("GetVolume", **kw)
        v = int(out["CurrentVolume"])
    except (TVError, KeyError, ValueError) as e:
        debug("GetVolume failed:", e)
        return None
    if v != NOW.get("_logged_vol"):
        NOW["_logged_vol"] = v
        log(f"TV reports volume {v}")
    return v


def control(action, value=None):
    if action == "pause":
        avt("Pause")
    elif action == "play":
        s = state_or_none()
        if NOW.get("path") and (s is None or s in IDLE):
            # TV switched away (or slept) and dropped the file: load it again
            play(NOW["path"], NOW.get("pos", 0))
            return {"msg": "Resumed"}
        try:
            avt("Play", ("Speed", "1"))
        except TVError:
            if not NOW.get("path"):
                raise
            play(NOW["path"], NOW.get("pos", 0))
            return {"msg": "Resumed"}
    elif action == "stop":
        try:
            avt("Stop")
        finally:
            NOW.clear()
            save_now(force=True)
    elif action in ("seek", "jump"):
        if action == "jump":
            t = jump_target(float(value))
        else:  # slider: aim at the keyframe the TV will land on, so the bar shows the truth
            t = max(0.0, float(value))
            kf = keyframes(safe_path(NOW["path"])) if NOW.get("path") else None
            if kf:
                t = snap_seek(kf, t) + 0.05
        _last_seek.update(to=t, at=time.time())
        try:
            seek_any(t)
        except TVError:
            if NOW.get("path") and state_or_none() in IDLE + (None,):
                play(NOW["path"], t)
                return {"msg": "Resumed"}
            raise
        NOW["pos"] = t
        if STATUS["data"].get("state"):
            STATUS["data"] = dict(STATUS["data"], pos=int(t))  # don't wait for the next poll
        return {"pos": t}
    elif action == "volume":
        v = max(0, min(100, int(value)))
        rc("SetVolume", ("DesiredVolume", v))
        return {"vol": v}
    elif action == "volstep":
        cur = get_volume()  # read fresh, never trust what the page last saw
        if cur is None:
            raise TVError("TV doesn't report its volume")
        v = max(0, min(100, cur + int(value)))
        rc("SetVolume", ("DesiredVolume", v))
        return {"vol": v}
    elif action == "wake":
        return {"msg": f"Waking {wake()}…"}
    else:
        raise ValueError(f"unknown action {action}")


def status():
    r = _renderer
    sel = r.udn if r else None
    t = CFG["tvs"].get(CFG.get("selected")) or {}
    out = {"title": NOW.get("title"), "sel": sel, "end": get_end(), "tv": r.name if r else t.get("name", "")}
    try:
        st = tv_state(min_gap=10, timeout=3)
        p, d = position(min_gap=10, timeout=3)
    except TVError as e:
        out.update(state="", error=str(e), resume=bool(NOW.get("path")))
        return out
    vol = get_volume(min_gap=10, timeout=3)
    if st in ("PLAYING", "PAUSED_PLAYBACK") and NOW.get("path") and p:
        NOW["pos"] = 0 if d and p >= d - 15 else p  # finished -> resume from the start
        save_now()
        NOW["dur"] = d
        NOW["near_end"] = bool(d) and p >= d - 10
        if d and p < d - 12:
            NOW["end_armed"] = False  # away from the end (jumped back, or replaying): re-arm
        if st == "PLAYING" and d and d - p <= 10 and not NOW.get("end_armed") and get_end() == "pause":
            NOW["end_armed"] = True
            threading.Thread(target=pause_at_end, args=(NOW["path"], d), daemon=True).start()
    elif st in IDLE and NOW.get("near_end") and NOW.get("path") and get_end() == "loop":
        NOW["near_end"] = False  # it reached the end by itself: play it again
        threading.Thread(target=replay, args=(NOW["path"],), daemon=True).start()
    r = _renderer
    out.update(tv=r.name if r else out["tv"], sel=r.udn if r else None, state=st, pos=p, dur=d, vol=vol,
               resume=bool(NOW.get("path")) and st in IDLE)
    return out


PAUSE_LEAD = 1.2  # seconds before the end to pause (the TV closes the player at the end)


def pause_at_end(rel, d):
    """Watch the last seconds closely and pause just before the end. The TV reports whole
    seconds only, so catch the moment its counter ticks: right then, the true position is
    the reported one, and the pause can be timed to ~0.2 s instead of ~1 s."""
    def pos():
        return position(timeout=2)[0]

    try:
        last, last_change, edge = pos(), time.time(), None
        while NOW.get("path") == rel and get_end() == "pause":
            time.sleep(0.2)
            p, now = pos(), time.time()
            if p < last or p < d - 12:  # user jumped back: arm again when the end comes near
                NOW["end_armed"] = False
                return
            if p != last:
                last, last_change = p, now
                if p >= d - 4:
                    edge = (now, p)  # the counter just ticked: true position == p
            elif now - last_change > 2.5:  # not moving: paused by the user, or stopped
                s = tv_state(timeout=2)
                if s in IDLE:
                    log(f"Too late to pause: the TV already stopped (last position {hms(p)} of {hms(d)})")
                    NOW["end_armed"] = False
                    return
                last_change = now
                continue
            if edge or d - p <= PAUSE_LEAD + 1:
                break
        else:
            NOW["end_armed"] = False
            return
        if edge:
            fire = edge[0] + (d - edge[1]) - PAUSE_LEAD
            time.sleep(max(0.0, fire - time.time()))
        if NOW.get("path") != rel or get_end() != "pause":
            NOW["end_armed"] = False
            return
        avt("Pause", timeout=2)
        left = (d - edge[1] - (time.time() - edge[0])) if edge else None
        log(f"Paused at the end of {rel} ({hms(d)}): "
            + (f"~{left:.1f}s before the end" if edge else "without tick timing"))
    except TVError as e:
        NOW["end_armed"] = False
        log("Couldn't pause at the end:", e)


def replay(rel):
    log(f"Loop: playing again {rel}")
    try:
        play(rel)
    except Exception as e:
        log("Loop: couldn't play again:", e)


# The page polls /api/status; a background thread asks the TV (only while someone is
# looking), so polls never pile up behind slow TV requests.
STATUS = {"t": 0.0, "data": {}}
_client_seen = [0.0]


def refresh_status():
    try:
        d = status()
    except Exception as e:
        d = {"state": "", "error": str(e)}
    STATUS["data"], STATUS["t"] = d, time.time()


def get_status():
    _client_seen[0] = time.time()
    if time.time() - STATUS["t"] > 6:
        refresh_status()
    return STATUS["data"]


def monitor():
    while True:
        # keep watching while looping, even with the phone locked
        if time.time() - _client_seen[0] < 30 or (get_end() != "stop" and NOW.get("path")):
            refresh_status()
            time.sleep(1.5)
        else:
            time.sleep(1)


# ---------------------------------------------------------------- keep this PC awake

_keep = []


def keep_awake():
    if ARGS.allow_sleep:
        return
    try:
        if sys.platform == "win32":
            import ctypes
            # ES_CONTINUOUS | ES_SYSTEM_REQUIRED: no sleep; screen off and lock still allowed
            if not ctypes.windll.kernel32.SetThreadExecutionState(0x80000001):
                raise OSError("SetThreadExecutionState failed")
        elif sys.platform == "darwin":
            _keep.append(subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())]))
        elif "microsoft" in platform.release().lower() and shutil.which("powershell.exe"):
            # WSL: ask Windows. PowerShell exits when our stdin pipe closes (we exit).
            ps = ("$t=Add-Type -MemberDefinition '[DllImport(\"kernel32.dll\")] public static "
                  "extern uint SetThreadExecutionState(uint f);' -Name P -Namespace W -PassThru;"
                  "$null=$t::SetThreadExecutionState([uint32]2147483649);"
                  "$null=[Console]::In.ReadToEnd()")
            _keep.append(subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive",
                                           "-Command", ps], stdin=subprocess.PIPE,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        elif shutil.which("systemd-inhibit"):
            _keep.append(subprocess.Popen(
                ["systemd-inhibit", "--what=sleep:idle", "--who=couchplay",
                 "--why=Serving videos to the TV", "tail", f"--pid={os.getpid()}", "-f",
                 "/dev/null"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        else:
            log("Can't keep this computer awake on this system")
            return
        log("Keeping this computer awake while running (the screen can still turn off or lock)")
    except Exception as e:
        log("Couldn't keep this computer awake:", e)


# ---------------------------------------------------------------- HTTP

# A phone that locks or a TV that powers off just drops its connections: that's normal.
CLIENT_GONE = (ConnectionError, TimeoutError, socket.timeout)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        e = sys.exc_info()[1]
        if isinstance(e, CLIENT_GONE):
            debug(f"{client_address[0]} closed the connection ({type(e).__name__})")
        else:
            log(f"Error while serving {client_address[0]}:")
            super().handle_error(request, client_address)  # real bug: keep the traceback


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        try:
            self._send(code, json.dumps(obj).encode(), "application/json")
        except CLIENT_GONE:
            debug(f"{self.path}: the page left before the reply")

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if u.path == "/":
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            elif u.path.startswith("/media/"):
                self.serve_media(urllib.parse.unquote(u.path[len("/media/"):]), head)
            elif u.path == "/api/list":
                self._json(list_dir(q.get("path", [""])[0], q.get("sort", [None])[0]))
            elif u.path == "/api/searches":
                self._json({"items": list(CACHE["searches"])})
            elif u.path == "/api/search":
                sort = q.get("sort", [None])[0]
                self._json({"sort": get_sort(sort), "items": search(q.get("q", [""])[0], sort)})
            elif u.path == "/api/settings":
                self._json({"jumps": get_jumps()})
            elif u.path == "/api/tvs":
                self._json(tv_list())
            elif u.path == "/api/status":
                self._json(get_status())
            else:
                self._json({"error": "not found"}, 404)
        except (FileNotFoundError, NotADirectoryError):
            self._json({"error": "not found"}, 404)
        except PermissionError as e:
            self._json({"error": str(e)}, 403)
        except Exception as e:
            self._json({"error": str(e)}, 500)

    def do_POST(self):
        body = {}
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            res = None
            if self.path == "/api/play":
                play(body["path"])
                refresh_status()  # so the page's next poll shows the new file
            elif self.path == "/api/control":
                res = control(body["action"], body.get("value"))
            elif self.path == "/api/select-tv":
                select_tv(body["id"])
                res = tv_list()
            elif self.path == "/api/searches":
                res = {"items": add_search(body.get("q"))}
            elif self.path == "/api/settings":
                if "sort" in body:
                    set_sort(body["sort"])
                if "end" in body:
                    set_end(body["end"])
                if "jumps" in body:
                    set_jumps(body["jumps"])
                res = {"jumps": get_jumps()}
            elif self.path == "/api/quit":
                log("Stopping: asked from the page")
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            elif self.path == "/api/reindex":
                threading.Thread(target=build_index, daemon=True).start()
            elif self.path == "/api/rescan-tv":
                rescan()
                res = tv_list()
            else:
                return self._json({"error": "not found"}, 404)
            out = {"ok": True}
            out.update(res or {})
            self._json(out)
        except FileNotFoundError:
            self._json({"error": "That file no longer exists (removed from play history)"}, 404)
        except Unplayable as e:
            refresh_status()
            self._json({"error": str(e)}, 415)
        except PermissionError as e:
            self._json({"error": str(e)}, 403)
        except Exception as e:
            b = body if isinstance(body, dict) else {}
            log(f"{self.path} {b.get('action') or b.get('path') or ''} failed: {e}")
            self._json({"error": str(e)}, 500)

    def serve_media(self, rel, head):
        full = safe_path(rel)
        if not os.path.isfile(full):
            return self._json({"error": "not found"}, 404)
        size = os.path.getsize(full)
        start, end, code = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)", (self.headers.get("Range") or "").strip())
        if m and (m.group(1) or m.group(2)):
            s, e = m.groups()
            if s:
                start = int(s)
                end = min(int(e), size - 1) if e else size - 1
            else:
                start = max(0, size - int(e))
            if start >= size or start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", mime_for(full))
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("transferMode.dlna.org", "Streaming")
        self.send_header("contentFeatures.dlna.org", DLNA_FEATURES)
        self.end_headers()
        if head:
            return
        try:
            with open(full, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except CLIENT_GONE:
            self.close_connection = True  # TV closed the connection (normal when seeking)


# ---------------------------------------------------------------- phone UI

PAGE = r"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Couchplay">
<title>Couchplay</title>
<style>
:root{color-scheme:dark;--bg:#111;--fg:#eee;--mut:#8a8a8e;--acc:#4ea1ff;--card:#1c1c1e;--btn:#3a3a3c;--btnb:#5e5e62;--btna:#6e6e73}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;font:16px -apple-system,system-ui,sans-serif;background:var(--bg);color:var(--fg);padding-bottom:230px}
header{position:sticky;top:0;background:var(--bg);padding:calc(env(safe-area-inset-top) + 10px) 12px 8px;z-index:2;border-bottom:1px solid #222}
#qwrap{position:relative}
#q::-webkit-search-cancel-button{-webkit-appearance:none;appearance:none}
#clr{position:absolute;right:6px;top:50%;transform:translateY(-50%);flex:none;width:30px;height:30px;padding:0;border:0;border-radius:15px;background:#5e5e62;color:#fff;font-size:14px;line-height:30px}
#q{width:100%;padding:10px 42px 10px 12px;border-radius:10px;border:0;background:var(--card);color:var(--fg);font-size:16px}
#bar{display:flex;gap:8px;align-items:center;margin-top:8px}
#crumbs{flex:1;min-width:0;font-size:14px;color:var(--mut);white-space:nowrap;overflow-x:auto}
#sort{flex:0 0 auto;padding:4px 10px;font-size:14px;border-radius:8px}
[hidden]{display:none!important}
#recent{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.chip{padding:6px 12px;border-radius:16px;background:var(--btn);border:1px solid var(--btnb);color:#fff;font-size:14px}
#crumbs a{color:var(--acc);text-decoration:none}
ul{list-style:none;margin:0;padding:0}
li{display:flex;gap:10px;align-items:center;padding:12px 14px;border-bottom:1px solid #1f1f1f}
li:active{background:#222}
.n{flex:1;word-break:break-word}
.s{color:var(--mut);font-size:12px;white-space:nowrap}
.s.bad{color:#ff9f0a}
.p{display:block;color:var(--mut);font-size:12px;margin-top:2px}
.empty{padding:40px;text-align:center;color:var(--mut)}
#player{position:fixed;left:0;right:0;bottom:0;background:#1a1a1a;border-top:1px solid #333;padding:10px 14px calc(env(safe-area-inset-bottom) + 10px)}
#top{display:flex;gap:8px;align-items:center}
#title{flex:1;min-width:0;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
button.sm{flex:0 0 48px}
button.on{background:var(--acc);border-color:var(--acc)}
#sub{font-size:12px;color:var(--mut);margin:2px 0 4px;min-height:15px}
.msg{font-size:12px;color:#ff9f0a;min-height:15px}
input[type=range]{width:100%;margin:6px 0 0;accent-color:var(--acc)}
#seek.pending{accent-color:#ff9f0a}
#times{display:flex;justify-content:space-between;font-size:12px;color:var(--mut)}
.row{display:flex;align-items:center;gap:6px;margin-top:8px}
button{flex:1;padding:12px 0;font-size:18px;border:1px solid var(--btnb);border-radius:10px;background:var(--btn);color:#fff;font-weight:600}
button:active{background:var(--btna)}
#vol{flex:1;text-align:center;color:var(--mut);font-size:14px}
#set{position:fixed;inset:0;z-index:5;background:var(--bg);overflow-y:auto;padding:calc(env(safe-area-inset-top) + 10px) 16px calc(env(safe-area-inset-bottom) + 24px)}
#set .hd{display:flex;align-items:center;justify-content:space-between}
#set .hd b{font-size:22px}
#set .hd button{flex:0 0 auto;padding:8px 16px;font-size:16px}
#set h3{margin:26px 0 8px;font-size:13px;font-weight:600;color:var(--mut);text-transform:uppercase;letter-spacing:.04em}
#set .row{margin-top:0}
#tvsel{flex:1;min-width:0;padding:11px 8px;font-size:16px;border:1px solid var(--btnb);border-radius:10px;background:var(--btn);color:#fff}
.note{font-size:13px;color:var(--mut);margin:8px 2px 0}
.jl{display:flex;align-items:center;gap:10px;margin-bottom:8px;padding:6px 6px 6px 14px;background:var(--card);border-radius:10px}
.jl span{flex:1}
.jl input{width:90px;padding:8px;font-size:16px;text-align:right;border:1px solid var(--btnb);border-radius:8px;background:var(--btn);color:#fff}
button.danger{background:#5c1d1d;border-color:#ff453a;color:#ff6961}
button:disabled{opacity:.45}
</style></head><body>
<header><div id="qwrap"><input id="q" type="search" placeholder="Search by name" autocomplete="off" autocorrect="off" autocapitalize="off" enterkeyhint="search"><button id="clr" hidden aria-label="Clear search">✕</button></div><div id="recent" hidden></div><div id="bar"><div id="crumbs"></div><button id="sort">⇅ Name</button></div></header>
<ul id="list"></ul>
<div id="player">
 <div id="top"><div id="title">Nothing playing</div></div>
 <div id="sub"></div><div id="msg" class="msg"></div>
 <input id="seek" type="range" min="0" max="0" value="0" step="1">
 <div id="times"><span id="pos">0:00</span><span id="dur">0:00</span></div>
 <div class="row"><button data-a="seek" data-j="-1"></button><button data-a="seek" data-j="-0"></button><button id="pp" data-a="toggle">▶️</button><button data-a="seek" data-j="0"></button><button data-a="seek" data-j="1"></button></div>
 <div class="row"><button class="sm" data-a="settings" title="Settings">⚙️</button><button class="sm" data-a="stop">⏹</button><button class="sm" id="end" data-a="end" title="At the end: stop / pause / repeat">🔁</button><button data-a="vdown">🔉</button><span id="vol">vol –</span><button data-a="vup">🔊</button></div>
</div>
<div id="set" hidden>
 <div class="hd"><b>Settings</b><button id="setx">Done</button></div><div class="msg"></div>
 <h3>TV</h3>
 <div class="row"><select id="tvsel"></select><button id="tvscan" class="sm" title="Look for TVs that are on">↻</button></div>
 <div class="row" style="margin-top:8px"><button id="tvon">⏻ Turn on the TV</button></div>
 <p class="note" id="tvnote"></p>
 <h3>Skip buttons</h3>
 <label class="jl"><span>Short jump</span><input id="j0" type="number" inputmode="numeric" min="5" max="3600"> s</label>
 <label class="jl"><span>Long jump</span><input id="j1" type="number" inputmode="numeric" min="5" max="3600"> s</label>
 <h3>Server</h3>
 <div class="row"><button id="quit" class="danger">Stop the server</button></div>
 <p class="note">To start it again, run couchplay on the computer.</p>
</div>
<script>
const $=s=>document.querySelector(s);
let cur="",st={},stAt=0,seeking=false,msgT,pend=null;  // pend: {pos,at} of a seek the TV may not report yet
function curPos(){const run=(p,at)=>p+(st.state=="PLAYING"?(Date.now()-at)/1000:0);return pend?run(pend.pos,pend.at):run(st.pos||0,stAt)}
async function seekTo(t){t=Math.max(0,Math.round(t));if(st.dur)t=Math.min(t,st.dur-1);pend={pos:t,at:Date.now()};showPos(t);await ctl("seek",t)}
function showPos(t){sk.value=t;$("#pos").textContent=fmt(t);sk.classList.toggle("pending",!!pend)}  // orange until the TV confirms
const fmt=t=>{t=Math.max(0,t|0);const h=t/3600|0,m=(t%3600)/60|0,s=t%60;return(h?h+":"+String(m).padStart(2,"0"):m)+":"+String(s).padStart(2,"0")};
const size=b=>b>=1e9?(b/1e9).toFixed(1)+" GB":Math.round(b/1e6)+" MB";
const ago=t=>{const s=Date.now()/1000-t;return s<3600?Math.max(1,s/60|0)+"m ago":s<86400?(s/3600|0)+"h ago":(s/86400|0)+"d ago"};
let sort="";
const sortQ=()=>sort?"&sort="+sort:"";
function setSort(m){sort=m||"name";$("#sort").textContent="⇅ "+(sort=="recent"?"Recent":"Name")}
function msg(t,ms=6000){const set=m=>document.querySelectorAll(".msg").forEach(e=>e.textContent=m);set(t);clearTimeout(msgT);msgT=setTimeout(()=>set(""),ms)}
async function api(url,body){const o=body?{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)}:{};
 const r=await fetch(url,o);const j=await r.json().catch(()=>({}));if(!r.ok)throw new Error(j.error||r.statusText);return j}
function row(it,showPath){
 const li=document.createElement("li"),ic=document.createElement("span"),n=document.createElement("span");
 ic.textContent=it.dir?"📁":"🎬";n.className="n";n.textContent=it.name;
 if(showPath){const p=document.createElement("span"),i=it.path.lastIndexOf("/");p.className="p";p.textContent=i>0?it.path.slice(0,i):"(top level)";n.appendChild(p)}
 li.append(ic,n);
 const info=[];if(it.failed)info.push("⚠ can't play · "+ago(it.played));else if(it.played)info.push("▶ "+ago(it.played));if(!it.dir&&it.size)info.push(size(it.size));
 if(info.length){const s=document.createElement("span");s.className=it.failed?"s bad":"s";if(it.failed)s.title=it.failed;s.textContent=info.join(" · ");li.append(s)}
 li.onclick=()=>{if(showPath)saveSearch();if(it.dir){$("#q").value="";$("#clr").hidden=true;load(it.path)}else playFile(it)};return li}
function render(items,showPath){const ul=$("#list");
 if(!items.length){ul.innerHTML='<div class="empty">Nothing here</div>';return}
 ul.replaceChildren(...items.map(i=>row(i,showPath)))}
function crumbs(path){const c=$("#crumbs");c.replaceChildren();const parts=path?path.split("/"):[];
 const mk=(label,p)=>{const a=document.createElement("a");a.href="#";a.textContent=label;a.onclick=e=>{e.preventDefault();$("#q").value="";$("#clr").hidden=true;load(p)};return a};
 c.append(mk("🏠 Home",""));parts.forEach((x,i)=>c.append(" / ",mk(x,parts.slice(0,i+1).join("/"))));c.scrollLeft=c.scrollWidth}
async function load(path,keep){
 try{const j=await api("/api/list?path="+encodeURIComponent(path)+sortQ());cur=j.path;setSort(j.sort);crumbs(cur);render(j.items,false);if(!keep)window.scrollTo(0,0);
  try{localStorage.setItem("dir",cur)}catch(e){}}
 catch(e){if(path)load("");else msg(e.message)}}
let qT,recents=[];
function showRecent(){const r=$("#recent"),q=$("#q");
 r.hidden=!(document.activeElement===q&&!q.value.trim()&&recents.length);
 r.replaceChildren(...recents.map(t=>{const c=document.createElement("span");c.className="chip";c.textContent="🔍 "+t;
  c.onclick=()=>{q.value=t;q.blur();r.hidden=true;$("#clr").hidden=false;refresh();saveSearch()};return c}))}
async function saveSearch(){const t=$("#q").value.trim();if(!t)return;
 try{recents=(await api("/api/searches",{q:t})).items}catch(e){}}
$("#recent").addEventListener("pointerdown",e=>e.preventDefault());  // keep focus so a tap lands on the chip
$("#q").addEventListener("focus",showRecent);
$("#q").addEventListener("blur",()=>setTimeout(showRecent,0));
$("#q").addEventListener("keydown",e=>{if(e.key=="Enter"){e.target.blur();clearTimeout(qT);refresh();saveSearch()}});
api("/api/searches").then(j=>recents=j.items||[]).catch(()=>{});
function refresh(keep){const q=$("#q").value.trim();return q?find(q,keep):load(cur,keep)}
async function find(q,keep){
 try{const j=await api("/api/search?q="+encodeURIComponent(q)+sortQ());setSort(j.sort);$("#crumbs").textContent=j.items.length+(j.items.length>=300?"+":"")+" results";render(j.items,true);if(!keep)window.scrollTo(0,0)}
 catch(e){msg(e.message)}}
const showClr=()=>$("#clr").hidden=!$("#q").value;
$("#clr").addEventListener("pointerdown",e=>e.preventDefault());  // keep the keyboard open
$("#clr").onclick=()=>{const q=$("#q");q.value="";showClr();clearTimeout(qT);q.focus();showRecent();refresh()};
$("#q").addEventListener("input",()=>{showClr();showRecent();clearTimeout(qT);qT=setTimeout(()=>refresh(),250)});
// keep "▶ played" labels and the Recent order current, without jumping to the top
document.addEventListener("visibilitychange",()=>{if(!document.hidden)refresh(true)});
$("#sort").onclick=async()=>{setSort(sort=="recent"?"name":"recent");
 try{await api("/api/settings",{sort})}catch(e){msg(e.message)}refresh()};
let playSeq=0;
async function playFile(it){const n=++playSeq;$("#title").textContent=it.name;msg("Sending to TV (waking it if needed)…",90000);
 try{await api("/api/play",{path:it.path});if(n==playSeq)msg("")}catch(e){if(n==playSeq)msg(e.message,/play this file/.test(e.message)?20000:6000)}
 if(n==playSeq){refresh(true);poll()}}
const ctl=(action,value)=>api("/api/control",{action,value}).then(j=>{if(j.msg)msg(j.msg);return j}).catch(e=>{msg(e.message);return {}});
document.querySelectorAll("button[data-a]").forEach(b=>b.onclick=async()=>{const a=b.dataset.a;
 if(a=="toggle"){if(st.state!="PLAYING"&&st.resume)msg("Resuming (waking the TV if needed)…",90000);await ctl(st.state=="PLAYING"?"pause":"play")}
 else if(a=="seek"){const j=b.dataset.j,d=(j[0]=="-"?-1:1)*J[+j.slice(-1)];  // the server works out the target from the TV's position
  let t=Math.max(0,curPos()+d);if(st.dur)t=Math.min(t,st.dur-1);pend={pos:t,at:Date.now()};showPos(t);
  const r=await ctl("jump",d);if(r.pos!=null){pend={pos:r.pos,at:Date.now()};showPos(r.pos)}}
 else if(a=="settings"){openSet();return}
 else if(a=="stop")await ctl("stop");
 else if(a=="end"){const v=ENDS[(ENDS.indexOf(st.end||"stop")+1)%3];st.end=v;showEnd();
  try{await api("/api/settings",{end:v});msg(ENDMSG[v])}catch(e){msg(e.message)}}
 else{const j=await ctl("volstep",a=="vup"?2:-2);if(j.vol!=null)$("#vol").textContent="vol "+j.vol}
 poll()});
const ENDS=["stop","pause","loop"],ENDMSG={stop:"At the end: stop",pause:"At the end: pause on the last frame",loop:"At the end: play again (repeat)"};
function showEnd(){const e=$("#end"),m=st.end||"stop";e.textContent=m=="pause"?"⏸":"🔁";e.classList.toggle("on",m!="stop");e.title=ENDMSG[m]}
// settings screen (#settings in the address, so the back gesture closes it)
let J=[10,60];
const lab=t=>t%60?(t>60?(t/60|0)+":"+String(t%60).padStart(2,"0"):t+"s"):t/60+"m";  // 10s, 1m, 1:30
function showJumps(){document.querySelectorAll("button[data-j]").forEach(b=>{const j=b.dataset.j,t=lab(J[+j.slice(-1)]);b.textContent=j[0]=="-"?"⏪"+t:t+"⏩"});
 [0,1].forEach(i=>{const e=$("#j"+i);if(document.activeElement!==e)e.value=J[i]})}
api("/api/settings").then(j=>{J=j.jumps;showJumps()}).catch(()=>showJumps());
showJumps();
let pushed=false;
function openSet(){if(location.hash!="#settings"){pushed=true;location.hash="settings"}else showSet()}
let scanT=null,scanned=false,TV={used:[],others:[],sel:null};
function showSet(){const on=location.hash=="#settings";$("#set").hidden=!on;
 clearInterval(scanT);scanT=null;
 if(!on){pushed=false;return}
 api("/api/settings").then(j=>{J=j.jumps;showJumps()}).catch(()=>{});
 scanned=false;api("/api/tvs").then(tvs).catch(()=>{});
 scanTVs();scanT=setInterval(()=>{if(!document.hidden)scanTVs()},15000)}  // only while the settings are open
window.addEventListener("hashchange",showSet);
$("#setx").onclick=()=>{if(pushed){pushed=false;history.back()}else history.replaceState(null,"",location.pathname),showSet()};
let scanning=false;
async function scanTVs(){if(scanning)return;scanning=true;const b=$("#tvscan");b.disabled=true;b.textContent="…";
 try{const j=await api("/api/rescan-tv",{});scanned=true;tvs(j)}catch(e){msg(e.message)}
 scanning=false;b.disabled=false;b.textContent="↻"}
$("#tvscan").onclick=scanTVs;
function tvs(j){TV=j;const s=$("#tvsel"),mark=t=>scanned?(t.on?"  ● on":"  ○ off"):"";
 const opt=(t)=>{const o=document.createElement("option");o.value=t.id;o.textContent=t.name+mark(t);o.selected=t.id==j.sel;return o};
 const grp=(label,list)=>{const g=document.createElement("optgroup");g.label=label;g.append(...list.map(opt));return g};
 const parts=[];
 if(!j.sel){const o=document.createElement("option");o.textContent=j.used.length+j.others.length?"Choose a TV…":"No TV found yet";o.disabled=o.selected=true;o.value="";parts.push(o)}
 if(j.used.length)parts.push(grp("Last used",j.used));
 if(j.others.length)parts.push(grp("Other TVs that are on",j.others));
 s.replaceChildren(...parts);
 const cur=j.used.find(t=>t.id==j.sel),on=$("#tvon"),note=$("#tvnote");
 on.disabled=!cur||!cur.wake||(scanned&&cur.on);
 on.textContent=cur&&scanned&&cur.on?"✓ "+cur.name+" is on":"⏻ Turn on "+(cur?cur.name:"the TV");
 note.textContent=!j.used.length&&!j.others.length?"Turn a TV on, then tap ↻.":cur&&!cur.wake?"Its network address isn't known yet, so it can't be turned on from here: turn it on with its remote once.":""}
$("#tvsel").onchange=async e=>{try{tvs(await api("/api/select-tv",{id:e.target.value}));msg("Using this TV")}catch(err){msg(err.message)}poll()};
$("#tvon").onclick=async()=>{await ctl("wake");setTimeout(scanTVs,8000)};
[0,1].forEach(i=>$("#j"+i).onchange=async e=>{const v=Math.round(+e.target.value);
 if(!(v>=5&&v<=3600)){msg("Use 5 to 3600 seconds");showJumps();return}
 const n=J.slice();n[i]=v;try{J=(await api("/api/settings",{jumps:n})).jumps;showJumps();msg("Saved")}catch(err){msg(err.message)}});
$("#quit").onclick=async()=>{if(!confirm("Stop the couchplay server? The page stops working until it is started again on the computer."))return;
 try{await api("/api/quit",{});document.body.innerHTML='<div class="empty">Server stopped.<br>Start couchplay on the computer to use this page again.</div>'}
 catch(e){msg(e.message)}};
const sk=$("#seek");
sk.oninput=()=>{seeking=true;$("#pos").textContent=fmt(sk.value)};
sk.onchange=async()=>{seeking=false;await seekTo(+sk.value);poll()};
async function poll(){
 try{st=await api("/api/status");stAt=Date.now();const idle=!st.state||st.state=="STOPPED"||st.state=="NO_MEDIA_PRESENT";
  $("#title").textContent=idle&&!st.resume?"Nothing playing":(st.title||"Playing");
  $("#sub").textContent=(st.tv||"TV")+" · "+(st.error||(st.state||"").toLowerCase().replace(/_/g," "))+(idle&&st.resume?" · ▶️ resumes":"");
  showEnd();
  $("#pp").textContent=st.state=="PLAYING"?"⏸":"▶️";
  if(pend&&(Math.abs((st.pos||0)-curPos())<=3||Date.now()-pend.at>5000))pend=null;  // TV caught up
  sk.max=st.dur||0;if(!seeking)showPos(curPos())
  $("#dur").textContent=fmt(st.dur);$("#vol").textContent="vol "+(st.vol??"–")}
 catch(e){$("#sub").textContent=e.message}}
async function loop(){await poll();setTimeout(loop,document.hidden?10000:2000)}
let start="";try{start=localStorage.getItem("dir")||""}catch(e){}
load(start);loop();showSet();
</script></body></html>"""


def main():
    global ROOT, ARGS
    p = argparse.ArgumentParser(description="Phone remote for playing local videos on a DLNA TV")
    p.add_argument("folder", help="folder with your videos")
    p.add_argument("--port", type=int, default=8800)
    p.add_argument("--tv", help="TV IP address or part of its name (overrides the TV chosen in the page)")
    p.add_argument("--allow-sleep", action="store_true",
                   help="let this computer sleep (by default it is kept awake while running)")
    p.add_argument("--debug", action="store_true", help="log every request to the TV")
    ARGS = p.parse_args()
    ROOT = os.path.realpath(ARGS.folder)
    if not os.path.isdir(ROOT):
        sys.exit(f"Not a folder: {ARGS.folder}")
    load_cfg()
    load_cache()
    if ARGS.tv:
        CFG["selected"] = None  # pick() chooses the --tv match
    keep_awake()
    threading.Thread(target=index_loop, daemon=True).start()
    threading.Thread(target=rescan, daemon=True).start()  # find the selected TV
    threading.Thread(target=monitor, daemon=True).start()
    srv = Server(("0.0.0.0", ARGS.port), Handler)
    print(f"Serving {ROOT}\nOpen http://{local_ip()}:{ARGS.port} on your phone")
    try:
        srv.serve_forever()  # until Ctrl+C or the page's "Stop the server"
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        save_cache()  # the playing position is saved at most every 15 s: write the latest


if __name__ == "__main__":
    main()
