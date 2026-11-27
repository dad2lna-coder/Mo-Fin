#!/usr/bin/env python3
"""Free TV channel server for Mo-Fin (evolved from pluto-proxy).

Caddy forwards /mofin/free/* unchanged and /mofin/pluto/* with the prefix
stripped, so this serves two sets of paths:

  /mofin/free/playlist.m3u      combined M3U of the selected channels
  /mofin/free/guide.xml         merged XMLTV, selected channels, now-6h..now+12h
  /mofin/free/s/<p>-<id>.m3u8   stream entry (p = plu, stvp, rok, tubi, plex)
  /mofin/free/r?u=..&s=..       relay for a URL this server signed
  /mofin/free/pick[/api/...]    channel picker (Caddy limits it to LAN/Tailscale)
  /mofin/free/report            POST channel health report (public, rate-limited, CORS)
  /mofin/free/report/list       GET all reports (LAN/Tailscale only)
  /mofin/free/remove            POST {tvg_id,name?}: turn a channel/stack off (LAN/Tailscale or rec key)
  /mofin/free/resolution        POST {tvg_id,res}: resolution seen while playing (public, rate-limited, CORS)
  /mofin/free/pick/api/resolution        same, from the picker's Test player (LAN/Tailscale)
  /mofin/free/pick/api/resolution/check  POST {tvg_ids}: queue for the prober / GET progress
  /mofin/free/pick/api/edit              POST {op,...}: delete/restore/off/group/renumber/reorder/undo
  /mofin/free/s/stack-<slug>.m3u8[?rec=1]  stacked channel: first member that starts
                                (rec=1: recording member first, then the rest in order)

  legacy (Caddy strips /mofin/pluto): /plu-<id>.m3u8, /f?u=, /guide.xml, /healthz

Relay safety for /mofin/free: a stream starts only at a provider's known start
host; redirects and playlist URIs may go to any public host on port 80/443, but
every hop is resolved and refused if it is private, loopback, link-local,
CGNAT or metadata, and a playlist URI is only fetched if this server signed it.
"""
import array
import base64
import calendar
import ctypes
import gc
import gzip
import hashlib
import hmac
import html
import http.server
import ipaddress
import json
import os
import re
import socket
import socketserver
import sys
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from xml.sax.saxutils import escape as xml_escape, quoteattr

FREE = "/mofin/free"
REC_UPSTREAM = os.environ.get("REC_UPSTREAM", "http://mofin-rec:8080").rstrip("/")
REC_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
LEGACY_PREFIX = os.environ.get("PREFIX", "/mofin/pluto").rstrip("/")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
PUBLIC_BASE = os.environ.get("PUBLIC_BASE", "").rstrip("/")
LEGACY_ALLOWED = tuple(
    d.strip().lower().lstrip(".")
    for d in os.environ.get(
        "ALLOWED_DOMAINS",
        "pluto.tv,plutotv.net,jmp2.uk,epg.provider.plex.tv,clients.plex.tv").split(",")
    if d.strip())
ENABLE_PLEX = os.environ.get("ENABLE_PLEX", "0").lower() in ("1", "true", "yes")
TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "20"))
REFRESH = int(os.environ.get("REFRESH_SECONDS", "1800"))
RETRY = int(os.environ.get("RETRY_SECONDS", "300"))
REBUILD = int(os.environ.get("REBUILD_SECONDS", "300"))
PAST = int(os.environ.get("GUIDE_PAST_HOURS", "6")) * 3600
FUTURE = int(os.environ.get("GUIDE_FUTURE_HOURS", "12")) * 3600
DESC_MAX = int(os.environ.get("GUIDE_DESC_MAX", "300"))
PICK_NETS = [ipaddress.ip_network(n) for n in
             os.environ.get("PICK_NETS", "192.168.1.0/24,100.64.0.0/10").split(",") if n.strip()]
TRUSTED_PEERS = [ipaddress.ip_network(n) for n in
                 os.environ.get("TRUSTED_PEERS", "172.18.0.250/32,127.0.0.1/32").split(",") if n.strip()]
# Direct LAN/Tailscale clients on the published LAN port (no Caddy in front): their own
# address is the client IP. Empty by default.
DIRECT_PEERS = [ipaddress.ip_network(n) for n in
                os.environ.get("DIRECT_PEERS", "").split(",") if n.strip()]
MAX_PLAYLIST = 4 * 1024 * 1024
MAX_SOURCE = 64 * 1024 * 1024
MAX_EXPANDED = 256 * 1024 * 1024
CHUNK = 64 * 1024
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")
SRC_UA = "mofin-freetv/1 (guide trim; refresh <= 30 min)"
MJH = "https://raw.githubusercontent.com/matthuisman/i.mjh.nz/refs/heads/master"
ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
URI_ATTR_RE = re.compile(r'URI="([^"]*)"')
PASS_HEADERS = ("Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag")
EXT_TYPES = {".ts": "video/mp2t", ".vtt": "text/vtt; charset=utf-8", ".webvtt": "text/vtt; charset=utf-8",
             ".aac": "audio/aac", ".m4s": "video/iso.segment", ".mp4": "video/mp4", ".m4a": "audio/mp4"}


_PLEX_AUTH = {"token": "", "at": 0.0}  # in-memory only; the persisted copy lives under DATA_DIR


def redact_plex(msg):
    token = _PLEX_AUTH.get("token") or ""
    if len(token) >= 8 and token in msg:
        return msg.replace(token, "[redacted]")
    return msg


def log(msg):
    sys.stderr.write(time.strftime("%H:%M:%S ") + redact_plex(msg) + "\n")


_LIBC = []


def trim_heap():
    """Hands freed heap back to the OS after a big parse (glibc only; no-op on musl)."""
    if not _LIBC:
        try:
            _LIBC.append(ctypes.CDLL("libc.so.6").malloc_trim)
        except (OSError, AttributeError):
            _LIBC.append(None)
    if _LIBC[0]:
        _LIBC[0](0)


# --- Signing -----------------------------------------------------------------
def _load_key():
    path = os.path.join(DATA_DIR, "relay.key")
    try:
        with open(path, "rb") as f:
            key = f.read()
        if len(key) >= 32:
            return key
    except OSError:
        pass
    key = os.urandom(32)
    try:
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
        os.replace(path + ".tmp", path)
    except OSError as e:
        log("relay key not persisted (%s); links reset on restart" % type(e).__name__)
    return key


KEY = None


def b64e(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def b64d(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign(url):
    return b64e(hmac.new(KEY, url.encode(), hashlib.sha256).digest()[:16])


def signed_path(url):
    return "%s/r?u=%s&s=%s" % (FREE, b64e(url.encode()), sign(url))


def verify(u, s):
    try:
        url = b64d(u).decode()
    except Exception:
        return None
    return url if hmac.compare_digest(sign(url), s or "") else None


# --- Host checks ---------------------------------------------------------------
class Forbidden(Exception):
    pass


def legacy_host_allowed(url):
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in LEGACY_ALLOWED)


def public_target(url):
    """Raises Forbidden unless url is http(s) on 80/443 to a public address."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        raise Forbidden("bad url")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise Forbidden("scheme")
    if port not in (None, 80, 443):
        raise Forbidden("port")
    host = parts.hostname.rstrip(".")
    try:
        infos = socket.getaddrinfo(host, port or (443 if parts.scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise Forbidden("dns")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise Forbidden("non-public address")
    return host


class LegacyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        newurl = urllib.parse.urljoin(req.full_url, newurl)
        if not legacy_host_allowed(newurl):
            raise Forbidden(urllib.parse.urlsplit(newurl).hostname)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class PublicRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 8

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        newurl = urllib.parse.urljoin(req.full_url, newurl)
        public_target(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


LEGACY_OPENER = urllib.request.build_opener(LegacyRedirect())
FREE_OPENER = urllib.request.build_opener(PublicRedirect())


def strip_plex_token(url):
    """Drop x-plex-token from a URL before it can be signed or written for a client."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    if "token" not in (parts.query or "").lower():
        return url
    kept = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() != "x-plex-token"]
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path,
                                    urllib.parse.urlencode(kept), parts.fragment))


def rewrite_playlist(text, base, proxify):
    def absolute(uri):
        uri = uri.strip()
        if not uri or uri.startswith(("data:", "skd:")):
            return None
        return strip_plex_token(urllib.parse.urljoin(base, uri))

    def attr(match):
        target = absolute(match.group(1))
        return match.group(0) if target is None else 'URI="%s"' % proxify(target)

    out = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            out.append(line)
        elif stripped.startswith("#"):
            out.append(URI_ATTR_RE.sub(attr, line) if "URI=" in line else line)
        else:
            target = absolute(stripped)
            out.append(line if target is None else proxify(target))
    return "\n".join(out) + "\n"


def legacy_proxify(url):
    return LEGACY_PREFIX + "/f?u=" + urllib.parse.quote(url, safe="")


def content_type_for(url, upstream):
    ct = (upstream or "").strip()
    path = urllib.parse.urlsplit(url).path.lower()
    if ct and not ct.lower().startswith(("application/octet-stream", "binary/octet-stream")) \
            and not ("mpegurl" in ct.lower() and path.endswith(tuple(EXT_TYPES))):
        return ct
    for ext, value in EXT_TYPES.items():
        if path.endswith(ext):
            return value
    return ct or "application/octet-stream"


MEDIA_EXTS = tuple(EXT_TYPES) + (".key", ".jpg", ".png")


def looks_like_playlist(url, content_type):
    # The file extension wins over Content-Type: Pluto's segment CDN (siloh-*.plutotv.net) started
    # labelling .ts segments "application/x-mpegURL" (2026-10-23), which made us reject them as playlists.
    path = urllib.parse.urlsplit(url).path.lower()
    if path.endswith((".m3u8", ".m3u")):
        return True
    if path.endswith(MEDIA_EXTS):
        return False
    return "mpegurl" in (content_type or "").lower()


# --- Source fetching -------------------------------------------------------------
def open_source(url, etag=None):
    headers = {"User-Agent": SRC_UA}
    if not url.endswith(".gz"):
        headers["Accept-Encoding"] = "gzip"
    if etag:
        headers["If-None-Match"] = etag
    try:
        return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60)
    except urllib.error.HTTPError as e:
        e.close()
        if e.code == 304:
            return None
        raise RuntimeError("upstream %d" % e.code)


def iter_source(resp):
    """Yields decompressed chunks (Content-Encoding gzip and/or a .gz body)."""
    layers = []
    if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
        layers.append(zlib.decompressobj(16 + zlib.MAX_WBITS))
    sniffed = False
    raw_total = out_total = 0
    while True:
        chunk = resp.read(CHUNK * 4)
        if not chunk:
            break
        raw_total += len(chunk)
        if raw_total > MAX_SOURCE:
            raise RuntimeError("source too large")
        for d in layers:
            chunk = d.decompress(chunk)
        if not sniffed and chunk:
            sniffed = True
            if chunk[:2] == b"\x1f\x8b":
                inner = zlib.decompressobj(16 + zlib.MAX_WBITS)
                layers.append(inner)
                chunk = inner.decompress(chunk)
        out_total += len(chunk)
        if out_total > MAX_EXPANDED:
            raise RuntimeError("source expands too large")
        if chunk:
            yield chunk


def read_source(resp):
    return b"".join(iter_source(resp))


# --- XMLTV ----------------------------------------------------------------------
ATTR_RE = re.compile(rb'([A-Za-z_:-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
TIME_RE = re.compile(rb"^\s*(\d{14})(?:\s*([+-])(\d{2}):?(\d{2}))?")
CHANNEL_ID_RE = re.compile(rb'<channel\s[^>]*\bid\s*=\s*"([^"]*)"')
CHILD_RE = re.compile(rb"<([a-zA-Z-]+)\b([^>]*?)(/>|>(.*?)</\1\s*>)", re.S)
KEEP_CHILDREN = {b"title", b"sub-title", b"desc", b"category", b"episode-num", b"date",
                 b"icon", b"rating", b"series-id", b"credits", b"star-rating",
                 b"live", b"new", b"premiere", b"previously-shown"}
DROP_EPISODE = re.compile(rb'system\s*=\s*"(?:pluto|original-air-date)"')
GAP_RE = re.compile(rb">\s+<")
# "S1 E17 - ", "S01E17:", "s1 e17 – " at the start of a sub-title, or after
# the show title ("Speed Racer: S1 E17 - The Fire Race").
EP_PREFIX = re.compile(r"(?i)^\s*S\s*(\d+)\s*E\s*(\d+)\s*[-:\u2013\u2014]\s*")
DATE_OK = re.compile(r"^(?:\d{4}|\d{8})$")
JUNK_DATES = {"00010101", "19700101"}
# A refresh this thin, compared with the programmes already in the served
# window, is a broken upstream (Plex US has come back empty and wiped the
# guide). Zero is always too thin when the current copy has anything.
GUIDE_MIN_FRACTION = 0.30


def xmltv_time(raw):
    m = TIME_RE.match(raw or b"")
    if not m:
        return None
    try:
        ts = calendar.timegm(time.strptime(m.group(1).decode(), "%Y%m%d%H%M%S"))
    except ValueError:
        return None
    if m.group(2):
        off = int(m.group(3)) * 3600 + int(m.group(4)) * 60
        ts = ts - off if m.group(2) == b"+" else ts + off
    return ts


def short_desc(body):
    if len(body) <= DESC_MAX:
        return body
    text = body[:DESC_MAX].decode("utf-8", "ignore")
    cut = text.rsplit(" ", 1)[0] if " " in text else text
    cut = re.sub(r"&[^;\s]*$", "", cut).rstrip()
    return cut.encode() + "\u2026".encode()


def xml_text(body):
    if not body:
        return ""
    raw = re.sub(rb"<[^>]+>", b" ", body).decode("utf-8", "replace")
    return re.sub(r"\s+", " ", html.unescape(raw)).strip()


def peel_episode_prefix(text, title):
    """(season, episode, remainder) when a sub-title starts with an episode
    code, including when the show title comes first. None otherwise."""
    pref = EP_PREFIX.match(text)
    if pref:
        return int(pref.group(1)), int(pref.group(2)), text[pref.end():].strip()
    if not title:
        return None
    pref = re.match(
        r"(?i)^" + re.escape(title) + r"\s*[:\-\u2013\u2014]\s*"
        r"S\s*(\d+)\s*E\s*(\d+)\s*[-:\u2013\u2014]\s*(.*)$",
        text.strip(),
    )
    if not pref:
        return None
    return int(pref.group(1)), int(pref.group(2)), pref.group(3).strip()


def slim_inner(inner, channel_name=""):
    matches = list(CHILD_RE.finditer(inner))
    title = ""
    has_episode = False
    for m in matches:
        tag = m.group(1).lower()
        if tag == b"title" and not title:
            title = xml_text(m.group(4))
        elif tag == b"episode-num" and not DROP_EPISODE.search(m.group(2) or b""):
            has_episode = True
    # Pluto/Samsung loops often use the channel name as the programme title and
    # put the real show name in the sub-title. Promote that sub-title once.
    promote_at = None
    promote_text = None
    promote_ep = None
    ch_name = (channel_name or "").strip()
    if ch_name and title and title.casefold() == ch_name.casefold():
        for i, m in enumerate(matches):
            if m.group(1).lower() != b"sub-title":
                continue
            text = xml_text(m.group(4))
            if not text or text.casefold() == title.casefold():
                continue
            peeled = peel_episode_prefix(text, title)
            if peeled:
                season, episode, rest = peeled
                if not rest or rest.casefold() == title.casefold():
                    continue
                promote_at, promote_text, promote_ep = i, rest, (season, episode)
                break
            promote_at, promote_text = i, text
            break
    if promote_text:
        title = promote_text
    out = []
    added_ep = promote_ep if promote_ep and not has_episode else None
    seen_title = False
    for i, m in enumerate(matches):
        tag = m.group(1).lower()
        if tag not in KEEP_CHILDREN:
            continue
        if tag == b"episode-num" and DROP_EPISODE.search(m.group(2) or b""):
            continue
        if tag == b"title" and not seen_title:
            seen_title = True
            if promote_text is not None:
                attrs = m.group(2) or b""
                out.append(b"<title" + attrs + b">" +
                           xml_escape(promote_text).encode("utf-8") + b"</title>")
                continue
        if tag == b"date":
            raw = xml_text(m.group(4))
            if raw in JUNK_DATES or not DATE_OK.fullmatch(raw):
                continue
            out.append(GAP_RE.sub(b"><", m.group(0).strip()))
            continue
        if tag == b"sub-title":
            if i == promote_at:
                continue
            text = xml_text(m.group(4))
            if not text or text.casefold() == title.casefold():
                continue
            peeled = peel_episode_prefix(text, title)
            if peeled:
                season, episode, text = peeled
                if added_ep is None and not has_episode:
                    added_ep = (season, episode)
                if not text or text.casefold() == title.casefold():
                    continue
                attrs = m.group(2) or b""
                out.append(b"<sub-title" + attrs + b">" +
                           xml_escape(text).encode("utf-8") + b"</sub-title>")
                continue
            out.append(GAP_RE.sub(b"><", m.group(0).strip()))
            continue
        if tag == b"desc" and m.group(4) is not None:
            out.append(b"<desc" + m.group(2) + b">" + short_desc(m.group(4).strip()) + b"</desc>")
            continue
        out.append(GAP_RE.sub(b"><", m.group(0).strip()))
    if added_ep is not None and not has_episode:
        out.append(b'<episode-num system="onscreen">S%dE%d</episode-num>' % added_ep)
    return b"".join(out)


def scan_guide(chunks, wanted, keep_after, keep_before, names=None):
    """Streams XMLTV. -> (guide channel ids, {channel: Programmes})."""
    names = names or {}
    ids = set()
    progs = {}
    buf = b""
    for chunk in chunks:
        buf += chunk
        pos = 0
        while True:
            start = buf.find(b"<programme", pos)
            if start < 0:
                for m in CHANNEL_ID_RE.finditer(buf):
                    ids.add(m.group(1).decode("utf-8", "replace"))
                pos = max(pos, len(buf) - 512)
                break
            if pos < start:
                for m in CHANNEL_ID_RE.finditer(buf, pos, start):
                    ids.add(m.group(1).decode("utf-8", "replace"))
            end = buf.find(b"</programme>", start)
            if end < 0:
                pos = start
                break
            gt = buf.find(b">", start)
            attrs = {k.lower(): (a if a else b) for k, a, b in ATTR_RE.findall(buf[start + 10:gt])}
            pos = end + 12
            ch = attrs.get(b"channel", b"").decode("utf-8", "replace")
            if ch not in wanted:
                continue
            s, e = xmltv_time(attrs.get(b"start")), xmltv_time(attrs.get(b"stop"))
            if s is None or e is None or e <= s or e < keep_after or s > keep_before:
                continue
            elem = b' start="%s" stop="%s">%s</programme>' % (
                attrs[b"start"], attrs[b"stop"], slim_inner(buf[gt + 1:end], names.get(ch, "")))
            progs.setdefault(ch, []).append((s, e, elem))
        buf = buf[pos:]
    for m in CHANNEL_ID_RE.finditer(buf):
        ids.add(m.group(1).decode("utf-8", "replace"))
    return ids, {ch: Programmes(items) for ch, items in progs.items()}


class Programmes:
    """One channel's programmes packed into a single blob plus offset arrays."""
    __slots__ = ("starts", "stops", "offs", "blob")

    def __init__(self, items):
        items.sort(key=lambda t: t[0])
        self.starts = array.array("q", (t[0] for t in items))
        self.stops = array.array("q", (t[1] for t in items))
        self.offs = array.array("q", [0])
        parts = []
        for t in items:
            parts.append(t[2])
            self.offs.append(self.offs[-1] + len(t[2]))
        self.blob = b"".join(parts)

    def __len__(self):
        return len(self.starts)

    def pieces(self):
        for i in range(len(self.starts)):
            yield (self.starts[i], self.stops[i], self.blob[self.offs[i]:self.offs[i + 1]])

    def window(self, lo, hi):
        for i in range(len(self.starts)):
            if self.stops[i] > lo and self.starts[i] < hi:
                yield self.blob[self.offs[i]:self.offs[i + 1]]


def programmes_in_window(progs, now=None):
    """How many stored programmes overlap the window /guide.xml actually serves."""
    now = time.time() if now is None else now
    lo, hi = now - PAST, now + FUTURE
    total = 0
    for plist in (progs or {}).values():
        if not plist:
            continue
        total += sum(1 for _ in plist.window(lo, hi))
    return total


def guide_refresh_ok(old_n, new_n):
    """False when a refresh should not replace the current copy."""
    if old_n <= 0:
        return True
    if new_n <= 0:
        return False
    return new_n >= old_n * GUIDE_MIN_FRACTION


def merge_programmes(sources):
    """Programmes in priority order. The first source that has any data is kept
    whole. Each later source adds a programme only where nothing earlier covers
    that time, so a stack is not blank when a backup feed has a guide."""
    chosen = []
    started = False
    for plist in sources:
        if not plist or len(plist) == 0:
            continue
        for s, e, elem in plist.pieces():
            if started and any(e > os_ and s < oe for os_, oe, _ in chosen):
                continue
            chosen.append((s, e, elem))
        started = True
    if not chosen:
        return None
    return Programmes(chosen)


def stack_programmes(st, blocked=None):
    """Primary guide first, then the other members in stack order, filling gaps."""
    blocked = blocked or {}
    order, seen = [], set()
    primary = st.get("primary")
    if isinstance(primary, str) and primary:
        order.append(primary)
        seen.add(primary)
    for member in st.get("members") or []:
        if isinstance(member, str) and member not in seen:
            order.append(member)
            seen.add(member)
    sources = []
    for full in order:
        if full in blocked:
            continue
        got = member_channel(full)
        if not got:
            continue
        provider, cid, _ch = got
        sources.append(provider.progs.get(cid))
    return merge_programmes(sources)


# --- Providers --------------------------------------------------------------------
class Provider:
    def __init__(self, key, prefix, name, list_url, list_kind, guide_url, template=None,
                 start_hosts=("jmp2.uk",), region="us", name_strip=None):
        self.key, self.prefix, self.name = key, prefix, name
        self.name_strip = name_strip  # compiled regexes: brand text removed from upstream names
        self.list_url, self.list_kind, self.guide_url = list_url, list_kind, guide_url
        self.template, self.start_hosts, self.region = template, start_hosts, region
        self.channels = {}        # upstream id -> dict
        self.progs = {}           # upstream id -> Programmes
        self.guide_ids = set()
        self.list_etag = self.guide_etag = None
        self.fresh_at = self.tried_at = 0.0
        self.refreshing = False
        self.error = ""
        self.loaded_at = 0.0
        self.version = 0

    def _list(self):
        resp = open_source(self.list_url, self.list_etag if self.channels else None)
        if resp is None:
            return None
        with resp:
            body = read_source(resp)
            etag = resp.headers.get("ETag")
        if self.list_kind == "m3u":
            chans = parse_m3u_list(body.decode("utf-8", "replace"))
        else:
            chans = parse_mjh_list(json.loads(body), self.list_kind, self.region)
        del body
        if not chans:
            raise RuntimeError("empty channel list")
        if self.name_strip is not None:
            for ch in chans.values():
                ch["name"] = strip_name(ch["name"], self.name_strip)
        return chans, etag

    def _accept_list(self, chans):
        """False keeps the channels already in memory (a thin refresh is a bad copy)."""
        return True

    def _stored_list(self):
        return None

    def _guide(self, wanted):
        resp = open_source(self.guide_url, self.guide_etag if self.progs else None)
        if resp is None:
            return None
        with resp:
            now = time.time()
            names = {cid: (ch.get("name") or "") for cid, ch in self.channels.items()}
            ids, progs = scan_guide(iter_source(resp), wanted, now - PAST - 3600, now + FUTURE + 6 * 3600, names)
            etag = resp.headers.get("ETag")
        if not ids:
            raise RuntimeError("guide has no channels")
        return ids, progs, etag

    def refresh(self):
        with REFRESH_LOCK:  # one provider at a time keeps peak memory low
            self._refresh()
            gc.collect()
            trim_heap()

    def _refresh(self):
        t0 = time.time()
        notes, errors = [], []
        replaced_guide = False
        try:
            got = self._list()
            if got is not None:
                chans, etag = got
                if not self._accept_list(chans):
                    log("WARNING %s list refresh has %d channels, keeping last-known-good (%d)"
                        % (self.key, len(chans), len(self.channels)))
                    notes.append("list kept last-known-good %d (refresh %d)" % (len(self.channels), len(chans)))
                else:
                    self.channels, self.list_etag = chans, etag
                    self.guide_etag = None  # rescan the guide for the new list
                    notes.append("list %d" % len(self.channels))
                    self._stored_list()
            else:
                notes.append("list 304")
        except Exception as e:
            errors.append("list %s: %s" % (type(e).__name__, redact_plex(str(e))))
        if self.channels:
            try:
                got = self._guide(set(self.channels))
                if got is not None:
                    ids, progs, etag = got
                    old_n = programmes_in_window(self.progs)
                    new_n = programmes_in_window(progs)
                    if not guide_refresh_ok(old_n, new_n):
                        # Remember the etag so the same bad file is a 304 next
                        # time, but leave the programmes (and channel ids) in
                        # place. A later file with a new etag is compared again.
                        self.guide_etag = etag
                        log("WARNING %s guide refresh has %d programmes in the served window, "
                            "keeping last-known-good (%d)" % (self.key, new_n, old_n))
                        notes.append("guide kept last-known-good %d (refresh %d)" % (old_n, new_n))
                    else:
                        self.guide_ids, self.progs, self.guide_etag = ids, progs, etag
                        replaced_guide = True
                        notes.append("guide %d ch %d prog" % (len(self.guide_ids),
                                                              sum(len(v) for v in self.progs.values())))
                else:
                    notes.append("guide 304")
            except Exception as e:
                errors.append("guide %s: %s" % (type(e).__name__, redact_plex(str(e))))
        with STATE_LOCK:
            if not errors:
                self.fresh_at = self.loaded_at = time.time()
            self.error = redact_plex("; ".join(errors))
            self.tried_at = time.time()
            self.refreshing = False
            self.version += 1
        log("%s refresh %s%s (%.1fs)" % (self.key, ", ".join(notes),
                                        (" ERR " + self.error) if errors else "", time.time() - t0))
        try:
            provider_meta(self)   # warm language/genre detection so the picker opens fast
        except Exception as e:
            log("%s meta %s: %s" % (self.key, type(e).__name__, e))
        # Guide is already servable. TMDB, if a key is set, fills gaps later.
        if replaced_guide:
            schedule_tmdb_enrich(self)

    def maybe_refresh(self):
        now = time.time()
        with STATE_LOCK:
            due = now - self.fresh_at >= REFRESH and now - self.tried_at >= (RETRY if self.channels else 30)
            if not due or self.refreshing:
                return False
            self.refreshing = True
        threading.Thread(target=self.refresh, daemon=True).start()
        return True

    def start_url(self, upstream_id):
        ch = self.channels.get(upstream_id)
        if ch is None:
            return None
        if self.template:
            return self.template.format(id=upstream_id)
        return ch.get("url")


# Leading provider branding on upstream names: "Pluto TV ", "Pluto ", "Pluto · ", "Pluto: ",
# "Pluto - ", "PlutoTV|" ... (word boundary so e.g. "Plutonium" is untouched).
PLUTO_NAME_PREFIX = re.compile(r"^\s*pluto(?:\s*tv)?\b\s*(?:[:\u00b7|\u2022\-\u2013\u2014]+\s*)?", re.I)
# Trailing branding: " Pluto TV", " PlutoTV", " - Pluto TV", " (Pluto TV)", " [Pluto TV]" ...
PLUTO_NAME_SUFFIX = re.compile(r"\s*(?:[:\u00b7|\u2022\-\u2013\u2014]+\s*)?[(\[]?\s*(?<![A-Za-z0-9])pluto\s*tv\s*[)\]]?\s*$", re.I)
PLUTO_NAME_STRIP = (PLUTO_NAME_PREFIX, PLUTO_NAME_SUFFIX)


def strip_name(name, patterns):
    """Remove brand prefix/suffix patterns; keep the original if nothing would be left."""
    cleaned = name
    for pattern in patterns:
        cleaned = pattern.sub("", cleaned, count=1).strip()
    return cleaned if cleaned else name


def _first_group(value):
    if isinstance(value, list):
        return str(value[0]) if value else ""
    return str(value or "")


def parse_mjh_list(doc, kind, region):
    if kind == "mjh_region":
        raw = doc.get("regions", {}).get(region, {}).get("channels", {})
    else:
        raw = doc.get("channels", {})
        if kind == "mjh_flat_region":
            raw = {k: v for k, v in raw.items() if region in (v.get("regions") or [])}
    out = {}
    for cid, v in raw.items():
        if not ID_RE.match(cid):
            continue
        out[cid] = {
            "name": str(v.get("name") or cid).strip(),
            "logo": str(v.get("logo") or ""),
            "cat": (v.get("group") or _first_group(v.get("groups")) or v.get("genre") or "").strip(),
            "chno": str(v.get("chno") or "").strip(),
            "drm": bool(v.get("license_url")),
        }
        extra_meta(out[cid], v.get("description"), v.get("groups"), v.get("language") or v.get("lang"),
                   v.get("country"))
    return out


def extra_meta(ch, desc=None, groups=None, lang=None, country=None):
    """Small extra fields used only for language/group detection (kept short for memory)."""
    if isinstance(desc, str) and desc.strip():
        ch["desc"] = re.sub(r"\s+", " ", desc).strip()[:300]
    if isinstance(groups, list) and len(groups) > 1:
        ch["cats"] = [str(g).strip()[:40] for g in groups[:6] if str(g).strip()]
    if isinstance(lang, str) and lang.strip():
        ch["tlang"] = lang.strip()[:30]
    if isinstance(country, str) and country.strip():
        ch["tcountry"] = country.strip()[:10]


EXTINF_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)="([^"]*)"')


def parse_m3u_list(text):
    out = {}
    info = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            attrs = dict(EXTINF_ATTR_RE.findall(line))
            name = line.rsplit(",", 1)[-1].strip() if "," in line else ""
            info = (attrs, name)
        elif line and not line.startswith("#") and info:
            attrs, name = info
            info = None
            cid = attrs.get("tvg-id", "").strip()
            if not cid or not ID_RE.match(cid) or cid in out:
                continue
            out[cid] = {"name": name or attrs.get("tvg-name", cid), "logo": attrs.get("tvg-logo", ""),
                        "cat": attrs.get("group-title", "").strip(), "chno": attrs.get("tvg-chno", "").strip(),
                        "drm": False, "url": line}
            extra_meta(out[cid], None, None, attrs.get("tvg-language"), attrs.get("tvg-country"))
    return out


# --- Plex (US) -----------------------------------------------------------------------
# i.mjh.nz's Plex US list/guide is empty and jmp2.uk/plex-{id} 404s. Channels, guide
# and streams come from Plex's public provider API. The anonymous token is cached
# under DATA_DIR and sent only as a server-side X-Plex-Token header.
PLEX_API = "https://epg.provider.plex.tv"
PLEX_ANON = "https://clients.plex.tv/api/v2/users/anonymous"
PLEX_TOKEN_TTL = 8 * 3600
PLEX_GRID_GAP = 0.3
PLEX_GRID_WORKERS = 2
PLEX_TOKEN_HOSTS = ("epg.provider.plex.tv", "clients.plex.tv")
PLEX_HTTP = None  # tests: (method, url, headers, data) -> (status, body bytes)
_PLEX_AUTH_LOCK = threading.Lock()
_PLEX_PACE_LOCK = threading.Lock()
_PLEX_PACE_AT = [0.0]
_PLEX_GRID_SEM = threading.Semaphore(PLEX_GRID_WORKERS)
_TMDB_IMG = re.compile(r"(https://image\.tmdb\.org/t/p/)(?:original|w\d+|h\d+)(/)")


def plex_client_id():
    path = os.path.join(DATA_DIR, "plex-client-id")
    try:
        with open(path, "r", encoding="utf-8") as f:
            cid = f.read().strip()
        if re.fullmatch(r"[A-Za-z0-9-]{8,80}", cid):
            return cid
    except OSError:
        pass
    cid = uuid.uuid4().hex
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(cid)
        os.replace(path + ".tmp", path)
    except OSError as e:
        log("plex client id not persisted (%s)" % type(e).__name__)
    return cid


def plex_client_headers():
    return {
        "Accept": "application/json",
        "User-Agent": UA,
        "X-Plex-Product": "Plex Web",
        "X-Plex-Client-Identifier": plex_client_id(),
        "X-Plex-Version": "4.160.0",
        "X-Plex-Platform": "Chrome",
        "X-Plex-Device": "Windows",
    }


def plex_needs_token(url):
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return any(host == h or host.endswith("." + h) for h in PLEX_TOKEN_HOSTS)


def plex_http(method, url, headers, timeout, data=None):
    if PLEX_HTTP is not None:
        return PLEX_HTTP(method, url, headers, data)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            body = resp.read(MAX_SOURCE + 1)
        if len(body) > MAX_SOURCE:
            raise RuntimeError("source too large")
        return status, body
    except urllib.error.HTTPError as e:
        try:
            e.read(256)
        except Exception:
            pass
        code = e.code
        e.close()
        return code, b""
    except RuntimeError:
        raise
    except Exception:
        raise RuntimeError("upstream")


def _plex_auth_path():
    return os.path.join(DATA_DIR, "plex-auth.json")


def _read_plex_auth():
    try:
        with open(_plex_auth_path(), "r", encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    token, at = doc.get("token"), doc.get("at")
    if not isinstance(token, str) or not (8 <= len(token) <= 512):
        return None
    try:
        at = float(at)
    except (TypeError, ValueError):
        return None
    return {"token": token, "at": at}


def _write_plex_auth(token, at):
    path = _plex_auth_path()
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({"at": at, "token": token}))
        os.replace(path + ".tmp", path)
    except OSError as e:
        log("plex auth not persisted (%s)" % type(e).__name__)


def plex_fetch_token():
    status, body = plex_http("POST", PLEX_ANON, plex_client_headers(), 20, b"")
    if status not in (200, 201):
        raise RuntimeError("upstream %d" % status)
    try:
        doc = json.loads(body)
    except ValueError:
        raise RuntimeError("bad json")
    token = doc.get("authToken") if isinstance(doc, dict) else None
    if not isinstance(token, str) or not (8 <= len(token) <= 512):
        raise RuntimeError("upstream auth")
    return token


def plex_token(force=False):
    now = time.time()
    with _PLEX_AUTH_LOCK:
        if not force and _PLEX_AUTH.get("token") and now - float(_PLEX_AUTH.get("at") or 0) < PLEX_TOKEN_TTL:
            return _PLEX_AUTH["token"]
        if not force:
            loaded = _read_plex_auth()
            if loaded and now - loaded["at"] < PLEX_TOKEN_TTL:
                _PLEX_AUTH.update(loaded)
                return loaded["token"]
        try:
            token = plex_fetch_token()
        except Exception as e:
            log("plex auth %s" % type(e).__name__)
            if _PLEX_AUTH.get("token"):
                return _PLEX_AUTH["token"]
            loaded = _read_plex_auth()
            if loaded:
                _PLEX_AUTH.update(loaded)
                return loaded["token"]
            return ""
        _PLEX_AUTH["token"] = token
        _PLEX_AUTH["at"] = now
        _write_plex_auth(token, now)
        return token


def extra_upstream_headers(url):
    if not plex_needs_token(url):
        return {}
    token = plex_token()
    if not token:
        return {}
    return {"X-Plex-Token": token}


def open_upstream(opener, url, headers, timeout):
    """GET url. Plex hosts get X-Plex-Token here, never in the URL. One retry on 401."""
    headers = dict(headers)
    if plex_needs_token(url):
        headers.update(extra_upstream_headers(url))
    try:
        return opener.open(urllib.request.Request(url, headers=headers), timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code != 401 or not plex_needs_token(url):
            raise
        e.close()
        token = plex_token(force=True)
        if token:
            headers["X-Plex-Token"] = token
        return opener.open(urllib.request.Request(url, headers=headers), timeout=timeout)


def plex_pace():
    with _PLEX_PACE_LOCK:
        wait = _PLEX_PACE_AT[0] - time.time()
        _PLEX_PACE_AT[0] = max(_PLEX_PACE_AT[0], time.time()) + PLEX_GRID_GAP
    if wait > 0:
        time.sleep(wait)


def plex_get(url, timeout=30):
    def once(force):
        headers = plex_client_headers()
        if plex_needs_token(url):
            token = plex_token(force=force)
            if token:
                headers["X-Plex-Token"] = token
        plex_pace()
        with _PLEX_GRID_SEM:
            return plex_http("GET", url, headers, timeout)

    status, body = once(False)
    if status == 401:
        status, body = once(True)
    if status != 200:
        raise RuntimeError("upstream %d" % status)
    return body


def small_icon(url):
    url = strip_plex_token(str(url or "").strip())
    if not url or url.startswith(("data:", "skd:")):
        return ""
    return _TMDB_IMG.sub(r"\1w185\2", url)


def guide_date(raw):
    text = str(raw or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        ymd = m.group(1) + m.group(2) + m.group(3)
    elif re.fullmatch(r"\d{8}", text) or re.fullmatch(r"\d{4}", text):
        ymd = text
    else:
        return ""
    if ymd in JUNK_DATES or not DATE_OK.fullmatch(ymd) or ymd.startswith("0001"):
        return ""
    return ymd


def posint(value):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def xmltv_stamp(ts):
    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(ts)).encode()


def parse_plex_channels(doc):
    mc = doc.get("MediaContainer") if isinstance(doc, dict) else None
    raw = mc.get("Channel") if isinstance(mc, dict) else None
    if not isinstance(raw, list):
        return {}
    out = {}
    for c in raw:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or "")
        if not ID_RE.match(cid):
            continue
        grid = str(c.get("gridKey") or "")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", grid):
            grid = ""
        media = c.get("Media") if isinstance(c.get("Media"), list) else []
        drm = bool(media) and all(isinstance(m, dict) and m.get("drm") for m in media)
        ch = {
            "name": str(c.get("title") or cid).strip() or cid,
            "logo": small_icon(c.get("thumb") or ""),
            "cat": "",
            "chno": str(c.get("vcn") or "").strip(),
            "drm": drm,
            "grid": grid,
        }
        lang = c.get("language") if isinstance(c.get("language"), str) else None
        summary = c.get("summary") if isinstance(c.get("summary"), str) else None
        extra_meta(ch, summary, None, lang, None)
        out[cid] = ch
    return out


def extract_plex_grid(doc):
    mc = doc.get("MediaContainer") if isinstance(doc, dict) else None
    meta = mc.get("Metadata") if isinstance(mc, dict) else None
    if not isinstance(meta, list):
        return []
    out = []
    for item in meta:
        if not isinstance(item, dict):
            continue
        media = []
        for m in item.get("Media") or []:
            if not isinstance(m, dict):
                continue
            start, stop = m.get("beginsAt"), m.get("endsAt")
            if isinstance(start, (int, float)) and isinstance(stop, (int, float)) and stop > start:
                media.append([int(start), int(stop)])
        if not media:
            continue
        genres = []
        for g in item.get("Genre") or []:
            if isinstance(g, dict) and g.get("tag"):
                genres.append(str(g["tag"])[:40])
            if len(genres) >= 6:
                break
        out.append({
            "gp": str(item.get("grandparentTitle") or "")[:200],
            "title": str(item.get("title") or "")[:200],
            "summary": str(item.get("summary") or "")[:DESC_MAX + 80],
            "thumb": str(item.get("thumb") or "")[:500],
            "art": str(item.get("art") or "")[:500],
            "season": posint(item.get("parentIndex")),
            "ep": posint(item.get("index")),
            "date": str(item.get("originallyAvailableAt") or "")[:40],
            "genres": genres,
            "media": media,
        })
    return out


def plex_programme_inner(item, channel_name):
    show = str(item.get("gp") or "").strip()
    ep_name = str(item.get("title") or "").strip()
    title = show or ep_name
    sub = ep_name if show and ep_name and ep_name.casefold() != show.casefold() else ""
    parts = []
    if title:
        parts.append(b"<title>" + xml_escape(title).encode("utf-8") + b"</title>")
    if sub:
        parts.append(b"<sub-title>" + xml_escape(sub).encode("utf-8") + b"</sub-title>")
    summary = str(item.get("summary") or "").strip()
    if summary:
        parts.append(b"<desc>" + xml_escape(summary).encode("utf-8") + b"</desc>")
    icon = small_icon(item.get("thumb") or "") or small_icon(item.get("art") or "")
    if icon:
        parts.append(("<icon src=%s/>" % quoteattr(icon)).encode("utf-8"))
    season, episode = posint(item.get("season")), posint(item.get("ep"))
    if season or episode:
        ns_s = str(season - 1) if season else ""
        ns_e = str(episode - 1) if episode else ""
        if ns_s or ns_e:
            parts.append(b'<episode-num system="xmltv_ns">%s.%s.</episode-num>' % (ns_s.encode(), ns_e.encode()))
        if season and episode:
            parts.append(b'<episode-num system="onscreen">S%dE%d</episode-num>' % (season, episode))
    ymd = guide_date(item.get("date"))
    if ymd:
        parts.append(b"<date>" + ymd.encode("ascii") + b"</date>")
    for cat in item.get("genres") or []:
        cat = str(cat).strip()
        if cat:
            parts.append(b"<category>" + xml_escape(cat).encode("utf-8") + b"</category>")
    return slim_inner(b"".join(parts), channel_name)


def programmes_from_plex_items(items, channel_name, keep_after, keep_before):
    rows = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        inner = None
        for span in item.get("media") or []:
            if not isinstance(span, (list, tuple)) or len(span) < 2:
                continue
            try:
                start, stop = int(span[0]), int(span[1])
            except (TypeError, ValueError):
                continue
            if stop <= start or stop < keep_after or start > keep_before:
                continue
            if inner is None:
                inner = plex_programme_inner(item, channel_name)
            rows.append((start, stop, b' start="%s" stop="%s">%s</programme>' % (
                xmltv_stamp(start), xmltv_stamp(stop), inner)))
    if not rows:
        return None
    return Programmes(rows)


def _grid_path(grid, date):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", str(grid or "")):
        return ""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date or "")):
        return ""
    return os.path.join(DATA_DIR, "plex-grid", grid, date + ".json")


def read_grid_cache(grid, date, max_age=None):
    path = _grid_path(grid, date)
    if not path:
        return None
    try:
        if max_age is not None and time.time() - os.path.getmtime(path) > max_age:
            return None
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, list) else None


def write_grid_cache(grid, date, items):
    path = _grid_path(grid, date)
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        atomic_write_json(path, items)
    except OSError as e:
        log("plex grid cache %s" % type(e).__name__)


def window_dates(lo, hi):
    dates, seen = [], set()
    t = lo
    for _ in range(8):
        d = time.strftime("%Y-%m-%d", time.gmtime(t if t <= hi else hi))
        if d not in seen:
            seen.add(d)
            dates.append(d)
        if t >= hi:
            break
        t += 12 * 3600
    end = time.strftime("%Y-%m-%d", time.gmtime(hi))
    if end not in seen:
        dates.append(end)
    return dates


def load_plex_grid(grid, date):
    cached = read_grid_cache(grid, date, REFRESH)
    if cached is not None:
        return cached
    url = "%s/grid?%s" % (PLEX_API, urllib.parse.urlencode({"channelGridKey": grid, "date": date}))
    try:
        body = plex_get(url, timeout=30)
        try:
            items = extract_plex_grid(json.loads(body))
        except ValueError:
            raise RuntimeError("bad json")
        write_grid_cache(grid, date, items)
        return items
    except Exception:
        stale = read_grid_cache(grid, date, None)
        if stale is not None:
            return stale
        raise


def plex_guide_ids(provider):
    """Upstream ids for selected Plex channels and Plex members of stacks that are on."""
    wanted, seen = [], set()
    blocked = SELECTION.get("blocked") or {}
    sel = SELECTION.get("channels") or {}

    def add(full):
        if not isinstance(full, str) or full in blocked or full in seen:
            return
        p, cid = split_id(full)
        if p is not provider or cid not in provider.channels:
            return
        if not (provider.channels.get(cid) or {}).get("grid"):
            return
        seen.add(full)
        wanted.append(cid)

    for cid in provider.channels:
        if (sel.get("plex-%s" % cid) or {}).get("on"):
            add("plex-%s" % cid)
    for st in SELECTION.get("stacks") or []:
        if not isinstance(st, dict) or not st.get("on"):
            continue
        for full in st.get("members") or []:
            add(full)
    return wanted


def _plex_channels_path():
    return os.path.join(DATA_DIR, "plex-channels.json")


def save_plex_channels(chans):
    slim = {}
    for cid, ch in chans.items():
        if not ID_RE.match(cid) or not isinstance(ch, dict):
            continue
        row = {
            "name": ch.get("name") or cid,
            "logo": ch.get("logo") or "",
            "cat": ch.get("cat") or "",
            "chno": ch.get("chno") or "",
            "drm": bool(ch.get("drm")),
            "grid": ch.get("grid") or "",
        }
        if ch.get("desc"):
            row["desc"] = ch["desc"]
        if ch.get("tlang"):
            row["tlang"] = ch["tlang"]
        slim[cid] = row
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        atomic_write_json(_plex_channels_path(), {"version": 1, "channels": slim})
    except OSError as e:
        log("plex channel cache %s" % type(e).__name__)


def load_plex_channels():
    try:
        with open(_plex_channels_path(), "r", encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return {}
    raw = doc.get("channels") if isinstance(doc, dict) else None
    if not isinstance(raw, dict):
        return {}
    out = {}
    for cid, ch in raw.items():
        if not ID_RE.match(str(cid)) or not isinstance(ch, dict):
            continue
        row = {
            "name": str(ch.get("name") or cid),
            "logo": str(ch.get("logo") or ""),
            "cat": str(ch.get("cat") or ""),
            "chno": str(ch.get("chno") or ""),
            "drm": bool(ch.get("drm")),
            "grid": str(ch.get("grid") or ""),
        }
        if ch.get("desc"):
            row["desc"] = str(ch["desc"])[:300]
        if ch.get("tlang"):
            row["tlang"] = str(ch["tlang"])[:30]
        out[str(cid)] = row
    return out


class PlexProvider(Provider):
    def __init__(self):
        super().__init__(
            "plex", "plex", "Plex",
            PLEX_API + "/lineups/plex/channels", "plex",
            PLEX_API + "/grid",
            PLEX_API + "/library/parts/{id}/",
            start_hosts=("epg.provider.plex.tv",),
        )

    def _load_snapshot(self):
        if self.channels:
            return
        loaded = load_plex_channels()
        if loaded:
            self.channels = loaded

    def _refresh(self):
        self._load_snapshot()
        super()._refresh()

    def _accept_list(self, chans):
        old, new = len(self.channels), len(chans)
        if old <= 0:
            return new > 0
        if new <= 0:
            return False
        return new >= old * GUIDE_MIN_FRACTION

    def _stored_list(self):
        save_plex_channels(self.channels)

    def _list(self):
        body = plex_get(self.list_url, timeout=60)
        try:
            doc = json.loads(body)
        except ValueError:
            raise RuntimeError("bad json")
        chans = parse_plex_channels(doc)
        del body, doc
        if not chans:
            raise RuntimeError("empty channel list")
        return chans, None

    def _guide(self, wanted):
        ids = plex_guide_ids(self)
        if not ids:
            return None
        now = time.time()
        lo, hi = now - PAST - 3600, now + FUTURE + 6 * 3600
        dates = window_dates(lo, hi)
        jobs = [(cid, self.channels[cid]["grid"], date) for cid in ids for date in dates
                if (self.channels.get(cid) or {}).get("grid")]
        if not jobs:
            return None
        fetched, failed = {}, []

        def one(job):
            cid, grid, date = job
            return cid, load_plex_grid(grid, date)

        workers = 1 if len(jobs) < 2 else PLEX_GRID_WORKERS
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(one, job) for job in jobs]
            for fut in as_completed(futs):
                try:
                    cid, items = fut.result()
                except Exception as e:
                    failed.append(type(e).__name__)
                    continue
                fetched.setdefault(cid, []).extend(items or [])
        if not fetched and failed:
            raise RuntimeError("guide upstream")
        progs = {}
        for cid in ids:
            if cid not in fetched:
                if cid in self.progs:
                    progs[cid] = self.progs[cid]
                continue
            name = (self.channels.get(cid) or {}).get("name") or ""
            built = programmes_from_plex_items(fetched[cid], name, lo, hi)
            if built is not None:
                progs[cid] = built
            elif cid in self.progs:
                progs[cid] = self.progs[cid]
        if not progs and not fetched:
            raise RuntimeError("guide has no channels")
        return (set(progs) or set(fetched)), progs, None


STATE_LOCK = threading.Lock()
REFRESH_LOCK = threading.Lock()
PROVIDERS = [
    Provider("pluto", "plu", "Pluto", "https://i.mjh.nz/PlutoTV/.channels.json", "mjh_region",
             MJH + "/PlutoTV/us.xml.gz", "https://jmp2.uk/plu-{id}.m3u8", name_strip=PLUTO_NAME_STRIP),
    Provider("samsung", "stvp", "Samsung", "https://i.mjh.nz/SamsungTVPlus/.channels.json", "mjh_region",
             MJH + "/SamsungTVPlus/us.xml.gz", "https://jmp2.uk/stvp-{id}"),
    Provider("roku", "rok", "Roku", "https://i.mjh.nz/Roku/.channels.json", "mjh_flat",
             MJH + "/Roku/all.xml.gz", "https://jmp2.uk/rok-{id}.m3u8"),
    Provider("tubi", "tubi", "Tubi",
             "https://raw.githubusercontent.com/BuddyChewChew/tubi-scraper/refs/heads/main/tubi_playlist.m3u", "m3u",
             "https://raw.githubusercontent.com/BuddyChewChew/tubi-scraper/refs/heads/main/tubi_epg.xml",
             None, start_hosts=("tubi.io",)),
]
if ENABLE_PLEX:
    PROVIDERS.append(PlexProvider())
BY_PREFIX = {p.prefix: p for p in PROVIDERS}


def refresh_all():
    for p in PROVIDERS:
        p.maybe_refresh()


def split_id(full):
    prefix, _, rest = full.partition("-")
    p = BY_PREFIX.get(prefix)
    return (p, rest) if p and rest and ID_RE.match(rest) else (None, None)


def host_matches(host, suffixes):
    host = (host or "").lower().rstrip(".")
    return any(host == s or host.endswith("." + s) for s in suffixes)


# --- Language & genre (auto-detected from list metadata and the cached guide only) -----------
# Nothing here opens a stream: it reads names, source categories/descriptions and the trimmed
# guide programmes already in memory.
LANGS = (("en", "English"), ("es", "Spanish"), ("pt", "Portuguese"), ("fr", "French"), ("de", "German"),
         ("it", "Italian"), ("ko", "Korean"), ("ja", "Japanese"), ("zh", "Chinese"), ("hi", "Hindi"),
         ("ar", "Arabic"), ("tl", "Filipino"), ("vi", "Vietnamese"), ("ru", "Russian"))
LANG_NAMES = dict(LANGS)
LANG_ALIASES = {"english": "en", "eng": "en", "spanish": "es", "espanol": "es", "español": "es", "spa": "es",
                "esp": "es", "castellano": "es", "portuguese": "pt", "portugues": "pt", "português": "pt",
                "por": "pt", "french": "fr", "francais": "fr", "français": "fr", "fre": "fr", "fra": "fr",
                "german": "de", "deutsch": "de", "ger": "de", "deu": "de", "italian": "it", "italiano": "it",
                "ita": "it", "korean": "ko", "kor": "ko", "japanese": "ja", "jpn": "ja", "chinese": "zh",
                "mandarin": "zh", "cantonese": "zh", "zho": "zh", "chi": "zh", "hindi": "hi", "hin": "hi",
                "arabic": "ar", "ara": "ar", "filipino": "tl", "tagalog": "tl", "tgl": "tl", "fil": "tl",
                "vietnamese": "vi", "vie": "vi", "russian": "ru", "rus": "ru"}
COUNTRY_LANG = {"us": "en", "gb": "en", "uk": "en", "ca": "en", "au": "en", "nz": "en", "ie": "en",
                "mx": "es", "es": "es", "ar": "es", "co": "es", "cl": "es", "pe": "es", "ve": "es", "ec": "es",
                "gt": "es", "cu": "es", "do": "es", "pr": "es", "uy": "es", "py": "es", "bo": "es", "cr": "es",
                "br": "pt", "pt": "pt", "fr": "fr", "de": "de", "at": "de", "it": "it", "kr": "ko", "jp": "ja",
                "cn": "zh", "tw": "zh", "hk": "zh", "in": "hi", "ph": "tl", "vn": "vi", "ru": "ru"}
LANG_SOURCES = {"tag": "playlist tag", "name": "name", "cat": "source category", "guide": "guide text",
                "country": "playlist country", "manual": "set by you"}


def lang_code(value):
    """'Spanish', 'spa', 'es-MX', 'Español' -> 'es'; unknown -> ''."""
    v = str(value or "").strip().lower()
    if not v:
        return ""
    v = re.split(r"[;,|/]", v)[0].strip()
    if v in LANG_NAMES:
        return v
    if v in LANG_ALIASES:
        return LANG_ALIASES[v]
    head = re.split(r"[-_ ]", v)[0]
    return head if head in LANG_NAMES else LANG_ALIASES.get(head, "")


NAME_LANG_RES = [(code, re.compile(rx, re.I)) for code, rx in (
    ("es", r"espa[ñn]ol|\bfreetv\b|luz (y|&) amor|\bel conflicto\b|\blatin[oa]s?\b|\ben vivo\b|telemundo|univisi[oó]n|unim[aá]s|telenovelas?|\bnovelas?\b|"
           r"\bcine\b|pel[ií]culas|noticias|deportes|\bcomedia\b|cl[aá]sicos|\bvix\b|estrella|azteca|"
           r"\bmisterios?\b|\bcrimen\b|\bcocina\b|infantil|\bni[ñn]os\b|\bm[uú]sica\b|\bf[uú]tbol\b|"
           r"\bseries? (?:de|del)\b|\bteleserie|\bcanal\b"),
    ("pt", r"portugu[eê]s|\bbrasil\b|\bbrazuca\b|\bbrazil(?:ian)?\b"),
    ("fr", r"fran[cç]ais|\bfrench\b|\ben fran[cç]ais\b|\bt[ée]l[ée]\b"),
    ("de", r"\bdeutsch|\bgerman\b"),
    ("it", r"\bitalian[oa]?\b|\bitalia\b"),
    ("ko", r"\bkorean?\b|\bk-?drama|\bk-?pop\b"),
    ("ja", r"\bjapanese\b"),
    ("zh", r"\bchinese\b|\bmandarin\b|\bcantonese\b"),
    ("hi", r"\bhindi\b|\bbollywood\b"),
    ("ar", r"\barabic\b"),
    ("tl", r"\bfilipino\b|\btagalog\b|\bpinoy\b"),
    ("vi", r"\bvietnamese\b"),
    ("ru", r"\brussian\b"))]
CAT_LANG_RE = re.compile(r"espa[ñn]ol|\blatin[oa]\b", re.I)
SCRIPT_RES = (("ko", re.compile("[\uac00-\ud7af]")), ("ja", re.compile("[\u3040-\u30ff]")),
              ("zh", re.compile("[\u4e00-\u9fff]")), ("hi", re.compile("[\u0900-\u097f]")),
              ("ar", re.compile("[\u0600-\u06ff]")), ("ru", re.compile("[\u0400-\u04ff]")))
STOPWORDS = {
    "en": set("the and with his her from is are this that they who when after their into an of to for on at by "
              "be has was it as but not about after must will can while gets".split()),
    "es": set("el los las del una con por para que y su sus es en se al como más mas pero cuando entre sobre "
              "este esta lo le un sin ser hay muy ya también".split()),
    "pt": set("o os da do das dos uma com não nao em para que e seu sua ao mais pelo pela é um sem ser "
              "muito já também".split()),
    "fr": set("le les des du une et est dans pour avec sur qui au aux son ses pas ce cette mais leur "
              "un être très".split()),
    "de": set("der die das und ist mit für von den dem ein eine nicht auf sich zu im sie er des wird "
              "auch aus nach".split()),
    "it": set("il gli della del di che è con per una nel sono alla dei delle lo si un non anche "
              "suo sua come più".split()),
}
WORD_RE = re.compile(r"[^\W\d_]+", re.U)
TAG_TEXT_RE = re.compile(rb"<(title|sub-title|desc)[^>]*>([^<]{1,600})</\1>")
TAG_CAT_RE = re.compile(rb"<category[^>]*>([^<]{1,80})</category>")
TAG_TITLE_RE = re.compile(rb"<title[^>]*>([^<]{1,300})</title>")
GUIDE_SCAN_BYTES = 24000


def text_lang(text):
    """Stopword/script vote over a chunk of text. -> code or ''."""
    if not text:
        return ""
    letters = sum(1 for c in text if c.isalpha()) or 1
    for code, rx in SCRIPT_RES:
        n = len(rx.findall(text))
        if n >= 12 and n * 6 >= letters:
            return code
    score = dict.fromkeys(STOPWORDS, 0)
    for w in WORD_RE.findall(text.lower()):
        for code, words in STOPWORDS.items():
            if w in words:
                score[code] += 1
    ranked = sorted(score.items(), key=lambda kv: -kv[1])
    (best, n1), (_, n2) = ranked[0], ranked[1]
    if (n1 >= 8 and n1 >= 1.6 * n2) or (n1 >= 3 and n1 >= 2.5 * n2):
        return best
    return ""


def guide_bits(progs):
    """-> (text for language voting, [programme categories per programme], [titles])."""
    if not progs:
        return "", [], []
    blob = progs.blob[:GUIDE_SCAN_BYTES]
    seen = {}
    for m in TAG_TEXT_RE.finditer(blob):   # each distinct title/description counts once
        if not m.group(2).startswith(b"Description Unavailable"):
            seen.setdefault(m.group(2), None)
    text = " ".join(html.unescape(t.decode("utf-8", "replace")) for t in seen)
    cats, titles = [], []
    n = min(len(progs), 80)
    for i in range(n):
        if progs.offs[i] >= GUIDE_SCAN_BYTES:
            break
        part = progs.blob[progs.offs[i]:progs.offs[i + 1]]
        cats.append([html.unescape(c.decode("utf-8", "replace")).strip() for c in TAG_CAT_RE.findall(part)])
        t = TAG_TITLE_RE.search(part)
        titles.append(html.unescape(t.group(1).decode("utf-8", "replace")).strip() if t else "")
    return text, cats, titles


def detect_lang(ch, gtext):
    """-> (code or '', source key)."""
    tag = lang_code(ch.get("tlang"))
    if tag:
        return tag, "tag"
    name = ch.get("name", "")
    for code, rx in NAME_LANG_RES:
        if rx.search(name):
            return code, "name"
    for c in [ch.get("cat", "")] + list(ch.get("cats") or []):
        if c and CAT_LANG_RE.search(c):
            return "es", "cat"
    got = text_lang((ch.get("desc") or "") + " " + gtext)
    if got:
        return got, "guide"
    country = COUNTRY_LANG.get(str(ch.get("tcountry") or "").strip().lower()[:2], "")
    if country:
        return country, "country"
    return "", ""


# Suggested groups. Order matters: the first rule that matches wins.
GENRES = ("News", "Sports", "Kids", "Movies", "Comedy", "True Crime", "Reality", "Game Shows", "Music",
          "Drama", "Sci-Fi & Horror", "Westerns", "Classic TV", "Food & Home", "Nature & History", "Anime",
          "Lifestyle", "Faith", "Ambiance", "Entertainment")
WEAK_GENRES = {"Entertainment", "Lifestyle"}
CAT_SKIP_RE = re.compile(r"^(?:en espa[ñn]ol|espa[ñn]ol|latin[oa]|series|special|featured|trending.*|new|"
                         r"popular|top picks?|.*on now)$", re.I)
CAT_GENRE_RES = [(g, re.compile(rx, re.I)) for g, rx in (
    ("News", r"news|weather|opinion|noticias"),
    ("Sports", r"sport|racing|basketball|baseball|football|soccer|hockey|boxing|wrestling|martial arts|olympic|"
               r"golf|tennis|rugby|skate|skiing|snowboard|surfing|swimming|volleyball|bmx|bicycl|biking|"
               r"billiards|bowling|poker|fishing|outdoors|deportes"),
    ("Faith", r"faith|religio|christian|gospel|inspirational"),
    ("Kids", r"kids|children|family|animated|cartoon|infantil"),
    ("Anime", r"anime"),
    ("Movies", r"movie|film|cinema|blockbuster|halloween hits|cine|pel[ií]culas"),
    ("Game Shows", r"game ?shows?|games & competition|card games"),
    ("Reality", r"reality|auction|dating|fails|pranks"),
    ("True Crime", r"crime|mystery|law\b|courtroom|detective|investigat|misterio"),
    ("Comedy", r"comed|sitcom|stand-?up|humor"),
    ("Music", r"music|concert|hip-hop|country|jazz|\brock\b|blues|^pop$|r&b|classical|easy listening|m[uú]sica"),
    ("Sci-Fi & Horror", r"sci-?fi|science fiction|horror|paranormal|supernatural|fantasy|zombie|slasher"),
    ("Westerns", r"western(?! & classic)"),
    ("Classic TV", r"classic"),
    ("Food & Home", r"food|cook|eats|home|house|garden|diy|how-to"),
    ("Nature & History", r"nature|animal|history|science|documentar|docu|educational|environment"),
    ("Lifestyle", r"lifestyle|travel|fashion|health|^auto|shopping|^art"),
    ("Drama", r"drama|soap|romance|telenovela|novela|action|adventure|thriller|suspense|\bwar\b|medical"),
    ("Ambiance", r"ambiance|ambient|relax|scenic"),
    ("Entertainment", r"entertainment|pop culture|talk|variety|gaming|human interest"))]
NAME_GENRE_RES = [(g, re.compile(rx, re.I)) for g, rx in (
    ("News", r"\bnews\b|noticias|\bweather\b|\bclima\b|\btiempo\b|\bcnn\b|newsmax|c-?span|bloomberg|"
             r"cheddar|reuters|\bnewsy\b|livenow|\bnoticiero"),
    ("Sports", r"\bsports?\b|deportes|\bnfl\b|\bnba\b|\bmlb\b|\bnhl\b|\bmls\b|\bufc\b|\bwwe\b|\bpga\b|\bgolf|"
               r"racing|tennis|soccer|f[uú]tbol|boxing|wrestling|\bfight|poker|outdoor|fishing|hunting|"
               r"\bespn|stadium|olympic|motor ?sports?|nascar|monster jam|\bsurf|\bskate|\bbull riding"),
    ("Faith", r"(?<!judge )\bfaith\b|\bchurch\b|christian|gospel|\bbible|catholic|\bjesus\b|daystar|\btbn\b"),
    ("Kids", r"\bkids?\b|junior|toons?\b|cartoon|ni[ñn]os|infantil|\bbaby|nickelodeon|\bnick\b|teletubbies|"
             r"barney|sesame|paw patrol|pbs kids|smurf|pok[eé]mon|power rangers|caillou"),
    ("Anime", r"anime|crunchyroll"),
    ("Game Shows", r"game ?shows?|price is right|family feud|jeopardy|wheel of fortune|deal or no deal|"
                   r"press your luck|match game|\bbuzzr\b|make a deal|\bconcursos?\b"),
    ("True Crime", r"crime|myster(?:y|ies)|unsolved|forensic|\bfbi\b|\bcops\b|detective|murder|investigat|"
                   r"\bcourt\b|\bjudge|justice|law & order|dateline|48 hours|\bcsi\b|criminal|misterio|crimen|"
                   r"cold case|homicide|\bncis\b|robert stack"),
    ("Reality", r"reality|housewives|bachelor|(?<!designated )survivor|big brother|love island|jersey shore|\bpawn|"
                r"storage wars|real world|kardashian|dance moms|bounty hunter|\brealities\b"),
    ("Comedy", r"comed|laugh|funny|\bsnl\b|stand-?up|sitcom|humor|jokes?\b|\bcomedia\b"),
    ("Music", r"music|m[uú]sica|\bmtv\b|vevo|concert|karaoke|\bjazz|\brock\b|\bcountry\b|hip[- ]?hop|"
              r"\brap\b|\bradio\b|stingray|qello|\bxite\b|\bk-?pop\b|\bhits\b|\bdisco\b|\bfm\b"),
    ("Sci-Fi & Horror", r"sci-?fi|horror|paranormal|star trek|twilight zone|supernatural|\bghosts?\b|zombie|"
                        r"\bterror\b|stargate|doctor who|x-files|\bscream|\bfear\b|\bsci fi\b"),
    ("Westerns", r"western|cowboy|gunsmoke|bonanza|wild west|lone ranger|rifleman"),
    ("Movies", r"\bmovies?\b|\bfilms?\b|cinema|\bcine\b|pel[ií]culas|\bflix\b"),
    ("Classic TV", r"classic|\bretro\b|vintage|\bmetv\b|antenna tv|tv land|nostalgia|\bcozi\b|i love lucy|"
                   r"andy griffith|happy days|cheers\b|the 80s|the 90s"),
    ("Food & Home", r"\bfood|\bcook|kitchen|\bchef|recipe|\bbak(?:e|ing)\b|hgtv|\bhome\b|\bhouse\b|garden|"
                    r"bob vila|this old house|\bdesign|\breno(?:vation)?\b|\bdiy\b|tasty|\beats\b|cocina|"
                    r"gourmet|\bbbq\b|\bgrill"),
    ("Nature & History", r"nature|wildlife|wild kingdom|animal|\bpets?\b|history|science|discovery|planet|"
                         r"\bearth\b|\bdocu|\bocean|\bspace\b|nasa|smithsonian|nat ?geo|national geographic|"
                         r"curiosity|universe|naturaleza|historia"),
    ("Lifestyle", r"travel|fashion|health|fitness|yoga|wellness|\bcars?\b|motor ?trend|\bauto\b|garage|"
                  r"shopping|\bqvc\b|\bhsn\b|beauty"),
    ("Drama", r"drama|\bnovelas?\b|telenovela|\bsoaps?\b|romance|love story|thriller|\baction\b"),
    ("Ambiance", r"ambiance|ambient|fireplace|aquarium|relax|scenic|yule log|slow tv|lo-?fi|\bcalm\b|\bsleep"),
    ("Entertainment", r"entertainment|pop culture|\btmz\b|\btalk\b|celebrit|variety|access hollywood|\bet live"))]


def cat_genre(cat):
    """Source/guide category -> canonical group or ''. Spanish/Latino categories are a language."""
    c = str(cat or "").strip()
    if not c or CAT_SKIP_RE.match(c):
        return ""
    for g, rx in CAT_GENRE_RES:
        if rx.search(c):
            return g
    return ""


def name_genre(name):
    for g, rx in NAME_GENRE_RES:
        if rx.search(name or ""):
            return g
    return ""


def detect_genre(ch, gcats, gtitles):
    """-> (group or '', why). Specific source category > name > guide categories > guide titles >
    generic source category (Entertainment/Lifestyle)."""
    weak = None
    for c in [ch.get("cat", "")] + [x for x in (ch.get("cats") or []) if x != ch.get("cat")]:
        g = cat_genre(c)
        if g and g not in WEAK_GENRES:
            if g == "Classic TV" and re.search(r"western", c, re.I) and name_genre(ch.get("name", "")) == "Westerns":
                return "Westerns", "name"
            return g, "category “%s”" % c
        if g and weak is None:
            weak = (g, "category “%s”" % c)
    g = name_genre(ch.get("name", ""))
    if g:
        return g, "name"
    votes, seen = {}, 0
    for cs in gcats:
        if not cs:
            continue
        seen += 1
        low = {c.lower() for c in cs}
        if "movie" in low or "movies" in low:
            got = {"Movies"}
        else:
            got = {cat_genre(c) for c in cs} - {""}
        for x in got:
            votes[x] = votes.get(x, 0) + 1
    if seen >= 3 and votes:
        best = max(votes.items(), key=lambda kv: (kv[1], kv[0] not in WEAK_GENRES))
        if best[1] >= 3 and best[1] * 10 >= seen * 4:
            return best[0], "guide: %d of %d shows" % (best[1], seen)
    votes, seen = {}, len([t for t in gtitles if t])
    for t in gtitles:
        x = name_genre(t)
        if x:
            votes[x] = votes.get(x, 0) + 1
    if seen >= 3 and votes:
        best = max(votes.items(), key=lambda kv: kv[1])
        if best[1] >= 3 and best[1] * 10 >= seen * 4:
            return best[0], "guide titles: %d of %d" % (best[1], seen)
    if weak:
        return weak
    return "", ""


_META = {}
_META_LOCK = threading.Lock()


def provider_meta(p):
    """{upstream id: (lang, lang source, group, why)} for a provider, cached per list/guide load."""
    key = (p.version, id(p.channels), id(p.progs), len(p.channels))
    got = _META.get(p.prefix)
    if got and got[0] == key:
        return got[1]
    out = {}
    for cid, ch in list(p.channels.items()):
        gtext, gcats, gtitles = guide_bits(p.progs.get(cid))
        lang, lsrc = detect_lang(ch, gtext)
        grp, why = detect_genre(ch, gcats, gtitles)
        out[cid] = (lang, lsrc, grp, why)
    with _META_LOCK:
        _META[p.prefix] = (key, out)
    return out


def name_key(name):
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


_GINDEX = [None, {}]


def genre_index():
    """{normalised channel name: (group, provider prefix)} from channels whose group came from a source
    category, so e.g. a Plex channel (Plex has no categories) can borrow Pluto's/Samsung's genre."""
    key = tuple((p.prefix, p.version, id(p.channels), id(p.progs), len(p.channels)) for p in PROVIDERS)
    if _GINDEX[0] == key:
        return _GINDEX[1]
    idx = {}
    for p in PROVIDERS:
        for cid, m in provider_meta(p).items():
            if m[2] and m[3].startswith("category"):
                ch = p.channels.get(cid)
                if ch:
                    idx.setdefault(name_key(ch.get("name")), (m[2], p.prefix))
    _GINDEX[0], _GINDEX[1] = key, idx
    return idx


def channel_meta(full):
    p, cid = split_id(full)
    if p is None:
        return ("", "", "", "")
    m = provider_meta(p).get(cid) or ("", "", "", "")
    if not m[2] and cid in p.channels:
        hit = genre_index().get(name_key(p.channels[cid].get("name")))
        if hit and hit[1] != p.prefix:
            m = (m[0], m[1], hit[0], "same channel on %s" % BY_PREFIX[hit[1]].name)
    return m


def eff_lang(full, sel=None):
    """Language for one channel: James's override, else auto. -> (code or '', source key)."""
    e = (SELECTION.get("channels", {}) if sel is None else sel).get(full) or {}
    if e.get("lang") in LANG_NAMES:
        return e["lang"], "manual"
    m = channel_meta(full)
    return m[0], m[1]


def stack_lang(st, sel=None):
    if st.get("lang") in LANG_NAMES:
        return st["lang"], "manual"
    order = [st.get("primary")] + [m for m in st.get("members", []) if m != st.get("primary")]
    for m in order:
        if m and member_channel(m):
            code, src = eff_lang(m, sel)
            if code:
                return code, src
    return "", ""


def group_key(g):
    """Near-duplicate key: 'Movie'/'Movies'/'movies ' and 'Home + Food'/'Food & Home' match."""
    words = re.sub(r"[^a-z0-9 ]+", "", re.sub(r"[&+/,]|\band\b", " ", str(g or "").lower()).replace("-", "")).split()
    words = [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words]
    return " ".join(sorted(words))


GENRE_ALIASES = {"True Crime": ("crime", "crime mystery", "mystery"), "Kids": ("kid", "children", "kid family"),
                 "Movies": ("film", "cinema", "movie channel"), "Sci-Fi & Horror": ("scifi", "horror", "science fiction"),
                 "Food & Home": ("food", "cooking", "home"), "Nature & History": ("nature", "history", "documentary"),
                 "Game Shows": ("game", "game show"), "Classic TV": ("classic",), "Westerns": ("western",),
                 "Music": ("music video",), "News": ("new opinion",)}


# --- Selection ----------------------------------------------------------------------
SEL_PATH = os.path.join(DATA_DIR, "selection.json")
HINTS_PATH = os.path.join(DATA_DIR, "dispatcharr_hints.json")
SEL_LOCK = threading.Lock()
SELECTION = {"version": 1, "channels": {}}
SEL_VERSION = [0]


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def load_selection():
    doc = load_json(SEL_PATH, None)
    if isinstance(doc, dict) and isinstance(doc.get("channels"), dict):
        SELECTION.update(doc)
        try:
            SELECTION["stacks"] = clean_stacks(doc.get("stacks") or [])
        except ValueError:
            SELECTION["stacks"] = []
    SEL_VERSION[0] += 1


GROUP_MAX, CHNO_RE = 60, re.compile(r"^\d{1,5}(?:\.\d{1,3})?$")
NAME_MAX = 80


def clean_selection(raw):
    if not isinstance(raw, dict):
        raise ValueError("channels must be an object")
    out = {}
    for cid, v in raw.items():
        if not isinstance(cid, str) or len(cid) > 140 or split_id(cid)[0] is None or not isinstance(v, dict):
            continue
        entry = {}
        if v.get("on") is True:
            entry["on"] = True
        group = v.get("group")
        if isinstance(group, str) and group.strip():
            entry["group"] = re.sub(r"[\x00-\x1f\"]", "", group.strip())[:GROUP_MAX]
        chno = v.get("chno")
        if isinstance(chno, (int, float)):
            chno = str(chno)
        if isinstance(chno, str) and CHNO_RE.match(chno.strip()):
            entry["chno"] = chno.strip()
        if v.get("lang") in LANG_NAMES:
            entry["lang"] = v["lang"]
        name = v.get("name")
        if isinstance(name, str):
            name = re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", name).replace('"', "'")).strip()[:NAME_MAX].strip()
            if name:
                entry["name"] = name
        if entry:
            out[cid] = entry
    return out


STACK_ID_RE = re.compile(r"^stack-[a-z0-9][a-z0-9-]{0,62}$")
STACK_MAX_MEMBERS = 12
STACK_MAX = 300
STACK_TIMEOUT = float(os.environ.get("STACK_TIMEOUT", "8"))
REC_LOWEST = "auto-lowest"


def stack_slug(name):
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40].strip("-")
    return "stack-" + (slug or hashlib.sha1(name.encode()).hexdigest()[:8])


def clean_stacks(raw):
    """Validates the stacks list: [{id, name, members, primary, record, on, group?, chno?}]."""
    if not isinstance(raw, list):
        raise ValueError("stacks must be a list")
    out, used_ids, used_members = [], set(), set()
    for v in raw[:STACK_MAX]:
        if not isinstance(v, dict) or not isinstance(v.get("members"), list):
            continue
        members = []
        for m in v["members"]:
            if (isinstance(m, str) and len(m) <= 140 and split_id(m)[0] is not None
                    and m not in used_members and m not in members):
                members.append(m)
        members = members[:STACK_MAX_MEMBERS]
        if not members:
            continue
        name = v.get("name")
        name = clean_text(name.replace('"', "'"), NAME_MAX) if isinstance(name, str) else ""
        sid = v.get("id")
        if not (isinstance(sid, str) and STACK_ID_RE.match(sid)) or sid in used_ids:
            base = stack_slug(name or members[0])
            sid, n = base, 1
            while sid in used_ids:
                n += 1
                sid = "%s-%d" % (base, n)
        entry = {"id": sid, "name": name, "members": members,
                 "primary": v.get("primary") if v.get("primary") in members else members[0],
                 "record": v.get("record") if v.get("record") in members or v.get("record") == REC_LOWEST
                 else members[0],
                 "on": v.get("on") is not False}
        group = v.get("group")
        if isinstance(group, str) and group.strip():
            entry["group"] = re.sub(r"[\x00-\x1f\"]", "", group.strip())[:GROUP_MAX]
        chno = v.get("chno")
        if isinstance(chno, (int, float)):
            chno = str(chno)
        if isinstance(chno, str) and CHNO_RE.match(chno.strip()):
            entry["chno"] = chno.strip()
        if v.get("lang") in LANG_NAMES:
            entry["lang"] = v["lang"]
        used_ids.add(sid)
        used_members.update(members)
        out.append(entry)
    return out


_STACK_INDEX = {"v": None, "by_id": {}, "by_member": {}}


def stack_index():
    """-> (stack id -> stack, member tvg id -> stack) for the current selection."""
    if _STACK_INDEX["v"] != SEL_VERSION[0]:
        stacks = SELECTION.get("stacks") or []
        _STACK_INDEX.update(v=SEL_VERSION[0], by_id={s["id"]: s for s in stacks},
                            by_member={m: s for s in stacks for m in s["members"]})
    return _STACK_INDEX["by_id"], _STACK_INDEX["by_member"]


def member_channel(full):
    """-> (provider, upstream id, channel dict) or None if the member is gone upstream."""
    p, cid = split_id(full)
    if p is None:
        return None
    ch = p.channels.get(cid)
    return (p, cid, ch) if ch is not None else None


def res_height(full, snap=None):
    e = (snap if snap is not None else RESOLUTION).get(full) or {}
    if not e.get("res"):
        return None
    try:
        return int(e.get("h") or 0) or None
    except (TypeError, ValueError):
        return None


def stack_order(st, rec=False):
    """Members in failover order. Live play starts with primary, then the
    other members in their existing order. rec=True puts the recording
    choice first instead (including auto-lowest)."""
    order = list(st["members"])
    if rec:
        choice = st.get("record")
        if choice == REC_LOWEST:
            with RES_LOCK:
                known = [(res_height(m), i, m) for i, m in enumerate(order) if res_height(m)]
            choice = min(known)[2] if known else None
        if choice in order:
            order.remove(choice)
            order.insert(0, choice)
        return order
    primary = st.get("primary")
    if primary in order:
        order.remove(primary)
        order.insert(0, primary)
    return order


SEL_MUTATE_LOCK = threading.Lock()


def clean_settings(raw):
    raw = raw if isinstance(raw, dict) else {}
    return {"provider_groups": raw.get("provider_groups") is True}


SEL_BAK_RE = re.compile(r"^selection\.json\.bak-(\d{8})-(\d{2})(\d{4})(?:-\d+)?$")
SEL_BAK_KEEP = int(os.environ.get("SEL_BACKUPS_KEEP", "20"))
SEL_BAK_HOURS = int(os.environ.get("SEL_BACKUPS_HOURLY", "168"))


def prune_selection_backups():
    """Keeps the newest SEL_BAK_KEEP automatic backups plus the newest one of each hour for the
    last SEL_BAK_HOURS hours, so bursts of saves (tests, /remove) cannot push out older states.
    Only automatic names (selection.json.bak-YYYYmmdd-HHMMSS[-n]) are ever deleted."""
    baks = sorted((f for f in os.listdir(DATA_DIR) if SEL_BAK_RE.match(f)),
                  key=lambda f: (SEL_BAK_RE.match(f).group(1, 2, 3), f))
    keep = set(baks[-SEL_BAK_KEEP:])
    cutoff = time.strftime("%Y%m%d%H", time.localtime(time.time() - SEL_BAK_HOURS * 3600))
    hours = {}
    for f in baks:
        m = SEL_BAK_RE.match(f)
        hours[m.group(1) + m.group(2)] = f   # sorted, so the last one per hour wins
    keep.update(f for h, f in hours.items() if h >= cutoff)
    for f in baks:
        if f not in keep:
            try:
                os.remove(os.path.join(DATA_DIR, f))
            except OSError:
                pass


_KEEP = object()


def save_selection(channels, stacks=None, settings=None, blocked=None, undo=_KEEP, group_order=None,
                   group_undo=_KEEP):
    """Writes selection.json (after an automatic backup). blocked/undo/group_order default to the
    stored values. Permanently deleted channels (blocked) are always stripped from channels and
    stacks here, so no save path - an older picker page, Dispatcharr hints, Suggest stacks - can
    bring one back."""
    with SEL_LOCK:
        if os.path.exists(SEL_PATH):
            stamp = time.strftime("%Y%m%d-%H%M%S")
            bak = "%s.bak-%s" % (SEL_PATH, stamp)
            n = 1
            while os.path.exists(bak):
                n += 1
                bak = "%s.bak-%s-%d" % (SEL_PATH, stamp, n)
            os.replace(SEL_PATH, bak)
            prune_selection_backups()
        stacks = clean_stacks(SELECTION.get("stacks") or [] if stacks is None else stacks)
        settings = clean_settings(SELECTION.get("settings") if settings is None else settings)
        blocked = clean_blocked(SELECTION.get("blocked") if blocked is None else blocked)
        undo = clean_undo(SELECTION.get("renumber_undo") if undo is _KEEP else undo)
        group_order = clean_group_order(SELECTION.get("group_order") if group_order is None else group_order)
        group_undo = clean_group_undo(SELECTION.get("group_undo") if group_undo is _KEEP else group_undo)
        if blocked:
            channels = dict(channels)
            stacks = clean_stacks(strip_blocked(channels, stacks, set(blocked))[1])
        doc = {"version": 1, "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "channels": channels,
               "settings": settings}
        if stacks:
            doc["stacks"] = stacks
        if blocked:
            doc["blocked"] = blocked
        if undo:
            doc["renumber_undo"] = undo
        if group_order:
            doc["group_order"] = group_order
        if group_undo:
            doc["group_undo"] = group_undo
        tmp = SEL_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, SEL_PATH)
        SELECTION.clear()
        SELECTION.update(doc)
        SELECTION.setdefault("stacks", [])
        SEL_VERSION[0] += 1


# --- Picker edits: permanent delete, groups, auto-number, reorder ----------------------
BLOCKED_MAX = 20000


def clean_blocked(raw):
    """{tvg_id: {src, name, at, prev?, stack?, pos?}} - channels James deleted permanently.
    The tvg id carries the source prefix (plu-, stvp-, ...); src repeats it for clarity."""
    out = {}
    if not isinstance(raw, dict):
        return out
    for full, v in list(raw.items())[:BLOCKED_MAX]:
        if not isinstance(full, str) or len(full) > 140 or split_id(full)[0] is None:
            continue
        v = v if isinstance(v, dict) else {}
        e = {"src": full.split("-", 1)[0],
             "name": clean_text(v["name"], NAME_MAX) if isinstance(v.get("name"), str) else "",
             "at": v["at"] if isinstance(v.get("at"), str) and len(v["at"]) <= 40 else ""}
        prev = clean_selection({full: v.get("prev")}).get(full) if isinstance(v.get("prev"), dict) else None
        if prev:
            e["prev"] = prev
        if isinstance(v.get("stack"), str) and STACK_ID_RE.match(v["stack"]):
            e["stack"] = v["stack"]
            e["pos"] = v["pos"] if isinstance(v.get("pos"), int) and 0 <= v["pos"] < STACK_MAX_MEMBERS else 0
            if v.get("primary") is True:
                e["primary"] = True
        out[full] = e
    return out


def _chno_or_empty(v):
    if isinstance(v, (int, float)):
        v = str(v)
    return v.strip() if isinstance(v, str) and CHNO_RE.match(v.strip()) else ""


def clean_undo(raw):
    """Last auto-number/reorder: {at, label, channels: {id: old chno or ""}, stacks: {sid: ...}}."""
    if not isinstance(raw, dict):
        return None
    ch = {k: _chno_or_empty(v) for k, v in (raw.get("channels") or {}).items()
          if isinstance(k, str) and len(k) <= 140 and split_id(k)[0] is not None} \
        if isinstance(raw.get("channels"), dict) else {}
    st = {k: _chno_or_empty(v) for k, v in (raw.get("stacks") or {}).items()
          if isinstance(k, str) and STACK_ID_RE.match(k)} if isinstance(raw.get("stacks"), dict) else {}
    if not ch and not st:
        return None
    return {"at": raw["at"] if isinstance(raw.get("at"), str) else "",
            "label": clean_text(raw["label"], 80) if isinstance(raw.get("label"), str) else "",
            "channels": ch, "stacks": st}


def clean_group_name(g):
    return re.sub(r"[\x00-\x1f\"]", "", g.strip())[:GROUP_MAX] if isinstance(g, str) else ""


def clean_group_order(raw):
    out = []
    for g in raw if isinstance(raw, list) else []:
        g = clean_group_name(g)
        if g and g not in out:
            out.append(g)
    return out[:300]


def strip_blocked(channels, stacks, ids, now=""):
    """Removes ids from channels (in place) and from stacks. Deleting a stack's primary promotes
    the next member; a stack left with one member becomes that plain channel (keeping the stack's
    on/off, group, number and name). -> ({id: blocked record}, new stacks)."""
    recs = {}
    new_stacks = []
    for st in stacks:
        st = dict(st, members=list(st["members"]))
        for full in [m for m in st["members"] if m in ids]:
            pos = st["members"].index(full)
            st["members"].remove(full)
            recs[full] = {"stack": st["id"], "pos": pos}
            nxt = st["members"][min(pos, len(st["members"]) - 1)] if st["members"] else None
            if st["primary"] == full:
                st["primary"] = nxt
                recs[full]["primary"] = True
            if st["record"] == full:
                st["record"] = nxt
        if len(st["members"]) >= 2:
            new_stacks.append(st)
        elif len(st["members"]) == 1 and recs and any(r.get("stack") == st["id"] for r in recs.values()):
            last = st["members"][0]
            e = dict(channels.get(last) or {})
            if st.get("on"):
                e["on"] = True
            else:
                e.pop("on", None)
            for k in ("group", "chno"):
                if st.get(k):
                    e[k] = st[k]
            got = member_channel(last)
            if st.get("name") and st["name"] != (e.get("name") or (got[2]["name"] if got else "")):
                e["name"] = st["name"]
            channels[last] = e
        elif st["members"]:
            new_stacks.append(st)
    for full in ids:
        prev = channels.pop(full, None)
        r = recs.setdefault(full, {})
        if prev:
            r["prev"] = prev
        if now:
            r["at"] = now
    return recs, new_stacks


def block_channels(channels, stacks, blocked, ids):
    """Permanently deletes ids (tvg ids; a stack id deletes all of its members)."""
    by_id = {s["id"]: s for s in stacks}
    want = []
    for i in ids:
        for full in (by_id[i]["members"] if i in by_id else [i]):
            if isinstance(full, str) and split_id(full)[0] is not None and full not in want:
                want.append(full)
    names = {}
    for full in want:
        got = member_channel(full)
        names[full] = (channels.get(full) or {}).get("name") or (got[2]["name"] if got else full)
    recs, stacks = strip_blocked(channels, stacks, set(want), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    for full in want:
        blocked[full] = dict(recs.get(full, {}), src=full.split("-", 1)[0], name=names[full])
    return stacks, want


def restore_channels(channels, stacks, blocked, ids):
    """Undoes permanent deletes. A former stack member goes back into its stack (at its old place)
    when that stack still exists; otherwise it comes back as a plain channel, turned off."""
    done = []
    by_id = {s["id"]: s for s in stacks}
    in_stack = {m for s in stacks for m in s["members"]}
    for full in ids:
        rec = blocked.pop(full, None)
        if rec is None:
            continue
        prev = dict(rec.get("prev") or {})
        st = by_id.get(rec.get("stack"))
        if st is not None and full not in in_stack and len(st["members"]) < STACK_MAX_MEMBERS:
            st["members"].insert(min(rec.get("pos", 0), len(st["members"])), full)
            in_stack.add(full)
            if rec.get("primary"):
                st["primary"] = full
        elif rec.get("stack"):
            prev.pop("on", None)
        if prev:
            channels[full] = prev
        done.append(full)
    return done


def number_entries(channels, stacks, blocked, include_off=False):
    """What gets a channel number on the TV: one entry per stack, one per plain channel.
    include_off adds turned-off stacks and turned-off channels that have their own group."""
    members = {m for s in stacks for m in s["members"]}
    out = []
    for st in stacks:
        if not st.get("on") and not include_off:
            continue
        avail = [m for m in st["members"] if m not in blocked and member_channel(m)]
        if not avail:
            continue
        prim = st["primary"] if st["primary"] in avail else avail[0]
        p, cid, ch = member_channel(prim)
        ps = channels.get(prim) or {}
        out.append({"id": st["id"], "kind": "stack", "name": st.get("name") or ps.get("name") or ch["name"],
                    "group": st.get("group") or ps.get("group") or fallback_group(p, ch),
                    "chno": st.get("chno") or ps.get("chno") or ch.get("chno") or "", "on": bool(st.get("on")),
                    "members": avail})
    for full, e in channels.items():
        if full in members or full in blocked or not (e.get("on") or (include_off and e.get("group"))):
            continue
        got = member_channel(full)
        if not got:
            continue
        p, cid, ch = got
        out.append({"id": full, "kind": "ch", "name": e.get("name") or ch["name"],
                    "group": e.get("group") or fallback_group(p, ch),
                    "chno": e.get("chno") or ch.get("chno") or "", "on": bool(e.get("on"))})
    return out


def _work_rank(e, reports):
    r = stack_state({"id": e["id"], "members": e["members"]}, reports) if e["kind"] == "stack" else reports.get(e["id"])
    return 1 if not r else (0 if r.get("working") else 2)   # working, not checked, broken


RENUMBER_MODES = ("blocks", "seq", "custom")
RENUMBER_SORTS = ("current", "name", "working")
CHNO_TOP = 99999


def _num_val(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _fmt_no(n):
    return str(int(n)) if float(n).is_integer() else str(n)


def renumber_plan(entries, plan, reports=None):
    """plan: {mode: blocks|seq|custom, order: [group], groups: {group: {start, step}},
    sort: current|name|working, ids?: [only these]}. Stacks count as one channel.
    blocks: each group starts on the next free hundred (a group with more than 100 channels
    runs on into the next hundred, and the next group starts after it). seq: 1..N. custom:
    per-group start (blank = continue after the previous group) and step.
    -> {assign: {id: number}, groups: [...], rows: [...], conflicts: [...]}"""
    mode = plan.get("mode") if plan.get("mode") in RENUMBER_MODES else "blocks"
    sort = plan.get("sort") if plan.get("sort") in RENUMBER_SORTS else "current"
    per = plan.get("groups") if isinstance(plan.get("groups"), dict) else {}
    scope = set(plan["ids"]) if isinstance(plan.get("ids"), list) else None
    reports = reports or {}
    todo = [e for e in entries if scope is None or e["id"] in scope]
    groups = {}
    for e in todo:
        groups.setdefault(e["group"], []).append(e)

    def first_no(g):
        return min((chno_key(e["chno"]) for e in groups[g]), default=(1, 0.0))
    order = [g for g in clean_group_order(plan.get("order")) if g in groups]
    order += sorted((g for g in groups if g not in order), key=lambda g: (first_no(g), g.lower()))
    keys = {"current": lambda e: (chno_key(e["chno"]), e["name"].lower()),
            "name": lambda e: (e["name"].lower(), chno_key(e["chno"])),
            "working": lambda e: (_work_rank(e, reports), chno_key(e["chno"]), e["name"].lower())}
    assign, info = {}, []
    nxt = 100 if mode == "blocks" else 1
    for g in order:
        rows = sorted(groups[g], key=keys[sort])
        cfg = per.get(g) if isinstance(per.get(g), dict) else {}
        try:
            step = max(1, min(1000, int(cfg.get("step") or 1)))
        except (TypeError, ValueError):
            step = 1
        start = nxt
        if mode == "custom" and str(cfg.get("start") or "").strip():
            try:
                start = max(1, int(cfg["start"]))
            except (TypeError, ValueError):
                pass
        n = start
        for e in rows:
            assign[e["id"]] = n
            n += step
        last = start + step * (len(rows) - 1)
        info.append({"name": g, "count": len(rows), "start": start, "step": step, "last": last})
        nxt = (last // 100 + 1) * 100 if mode == "blocks" else last + 1
    return _plan_result(entries, assign, info)


def _plan_result(entries, assign, info):
    """Adds old->new rows and duplicate-number conflicts (counting every channel on the TV)."""
    final = {}
    for e in entries:
        v = assign.get(e["id"])
        if v is None and not e["on"]:
            continue
        v = _num_val(v if v is not None else e["chno"])
        if v is not None:
            final.setdefault(v, []).append(e)
    conflicts = [{"no": _fmt_no(v), "names": [e["name"] for e in es], "ids": [e["id"] for e in es]}
                 for v, es in sorted(final.items()) if len(es) > 1 and any(e["id"] in assign for e in es)]
    big = [e["id"] for e in entries if isinstance(assign.get(e["id"]), (int, float)) and assign[e["id"]] > CHNO_TOP]
    if big:
        conflicts.append({"no": ">%d" % CHNO_TOP, "names": ["numbers above %d" % CHNO_TOP], "ids": big})
    by = {e["id"]: e for e in entries}
    rows = [{"id": i, "name": by[i]["name"], "group": by[i]["group"], "kind": by[i]["kind"], "on": by[i]["on"],
             "old": by[i]["chno"], "new": _fmt_no(n)} for i, n in assign.items()]
    rows.sort(key=lambda r: chno_key(r["new"]))
    return {"assign": {i: _fmt_no(n) for i, n in assign.items()}, "groups": info, "rows": rows,
            "conflicts": conflicts, "changed": sum(1 for r in rows if _num_val(r["old"]) != _num_val(r["new"]))}


def reorder_plan(entries, group, order):
    """New order for some of a group's channels: they swap among their own existing numbers
    (channels without a number get the next free ones after the group's highest)."""
    by = {e["id"]: e for e in entries if e["group"] == group}
    order = [i for i in order if isinstance(i, str)] if isinstance(order, list) else []
    if not order or len(set(order)) != len(order) or any(i not in by for i in order):
        raise ValueError("that list changed - reload the picker")
    nums = sorted((by[i]["chno"] for i in order if _num_val(by[i]["chno"]) is not None), key=chno_key)
    used = {_num_val(e["chno"]) for e in entries if e["on"] and _num_val(e["chno"]) is not None}
    top = int(max([_num_val(e["chno"]) for e in by.values() if _num_val(e["chno"]) is not None] or [0]))
    while len(nums) < len(order):
        top += 1
        if top not in used:
            nums.append(str(top))
    assign = {i: nums[k] for k, i in enumerate(order)}
    return _plan_result(entries, assign, [{"name": group, "count": len(order)}])


def apply_numbers(channels, stacks, assign, label):
    """Sets the numbers, returning the undo record (old values) for 'Undo last renumber'."""
    by_id = {s["id"]: s for s in stacks}
    undo = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "label": label, "channels": {}, "stacks": {}}
    for i, n in assign.items():
        if i in by_id:
            undo["stacks"][i] = by_id[i].get("chno", "")
            by_id[i]["chno"] = str(n)
        else:
            undo["channels"][i] = (channels.get(i) or {}).get("chno", "")
            channels.setdefault(i, {})["chno"] = str(n)
    return undo


def undo_numbers(channels, stacks, undo):
    by_id = {s["id"]: s for s in stacks}
    n = 0
    for sid, old in (undo.get("stacks") or {}).items():
        if sid in by_id:
            if old:
                by_id[sid]["chno"] = old
            else:
                by_id[sid].pop("chno", None)
            n += 1
    for full, old in (undo.get("channels") or {}).items():
        if old:
            channels.setdefault(full, {})["chno"] = old
            n += 1
        elif full in channels:
            channels[full].pop("chno", None)
            if not channels[full]:
                del channels[full]
            n += 1
    return n


# --- Language override + Auto-group (suggest groups, apply on confirm, undo) ------------
AUTOGROUP_MAX = 3000


def clean_group_undo(raw):
    """Last auto-group: {at, label, channels: {id: old group or ""}, stacks: {sid: old group or ""}}."""
    if not isinstance(raw, dict):
        return None
    ch = {k: clean_group_name(v) for k, v in (raw.get("channels") or {}).items()
          if isinstance(k, str) and len(k) <= 140 and split_id(k)[0] is not None and isinstance(v, str)} \
        if isinstance(raw.get("channels"), dict) else {}
    st = {k: clean_group_name(v) for k, v in (raw.get("stacks") or {}).items()
          if isinstance(k, str) and STACK_ID_RE.match(k) and isinstance(v, str)} \
        if isinstance(raw.get("stacks"), dict) else {}
    if not ch and not st:
        return None
    return {"at": raw["at"] if isinstance(raw.get("at"), str) else "",
            "label": clean_text(raw["label"], 80) if isinstance(raw.get("label"), str) else "",
            "channels": ch, "stacks": st}


def _ag_targets(channels, stacks, blocked, ids, scope):
    """[(id, kind, name, own group, meta channel id list)] for the auto-group preview."""
    members = {m for s in stacks for m in s["members"]}
    by_id = {s["id"]: s for s in stacks}
    out = []
    if scope == "ids":
        want = ids
    else:   # the TV lineup: every channel/stack that is on
        want = [e["id"] for e in number_entries(channels, stacks, blocked)]
    seen = set()
    for i in want:
        if i in seen:
            continue
        seen.add(i)
        if i in by_id:
            st = by_id[i]
            avail = [m for m in st["members"] if m not in blocked and member_channel(m)]
            if not avail:
                continue
            prim = st["primary"] if st["primary"] in avail else avail[0]
            ps = channels.get(prim) or {}
            name = st.get("name") or ps.get("name") or member_channel(prim)[2]["name"]
            out.append((i, "stack", name, st.get("group") or ps.get("group") or "",
                        [prim] + [m for m in avail if m != prim], st))
        elif split_id(i)[0] is not None and i not in blocked and i not in members:
            got = member_channel(i)
            if not got:
                continue
            e = channels.get(i) or {}
            out.append((i, "ch", e.get("name") or got[2]["name"], e.get("group") or "", [i], None))
    return out


def _ag_canon(groups):
    """Near-duplicate group names -> {spelling: preferred spelling} (e.g. Movie -> Movies)."""
    by_key = {}
    for g, n in groups.items():
        by_key.setdefault(group_key(g), {})[g] = n
    canon_keys = {group_key(g): g for g in GENRES}
    out = {}
    for k, spell in by_key.items():
        if len(spell) < 2:
            continue
        pref = canon_keys.get(k) if canon_keys.get(k) in spell else None
        if not pref:
            pref = max(spell, key=lambda s: (spell[s], s.endswith("s"), len(s), s))
        for s in spell:
            if s != pref:
                out[s] = pref
    return out


def _ag_spelling(genre, groups):
    """A suggested canonical genre, written the way James already spells it if he has one."""
    keys = {group_key(genre)} | set(GENRE_ALIASES.get(genre, ()))
    best = None
    for g, n in groups.items():
        if group_key(g) in keys and (best is None or n > groups[best] or g == genre):
            best = g
    return best or genre


def autogroup_plan(channels, stacks, blocked, ids, scope, only_ungrouped):
    groups = {}
    for e in channels.values():
        if e.get("group"):
            groups[e["group"]] = groups.get(e["group"], 0) + 1
    for st in stacks:
        if st.get("group"):
            groups[st["group"]] = groups.get(st["group"], 0) + 1
    canon = _ag_canon(groups)
    rows = []
    for i, kind, name, cur, mids, st in _ag_targets(channels, stacks, blocked, ids, scope)[:AUTOGROUP_MAX]:
        grp = why = ""
        for m in mids:
            meta = channel_meta(m)
            if meta[2]:
                grp, why = meta[2], meta[3]
                break
        lang = stack_lang(st, channels)[0] if st else eff_lang(i, channels)[0]
        ungrouped = not cur or cur == OTHER_GROUP
        if cur in canon:                       # near-duplicate: always tidy
            sug, why, checked = canon[cur], "same group as “%s”" % canon[cur], True
        elif grp:
            sug = _ag_spelling(grp, groups)
            sug = canon.get(sug, sug)
            if sug == cur:
                continue
            if not ungrouped and only_ungrouped:
                continue
            checked = ungrouped
        else:
            if ungrouped:
                rows.append({"id": i, "kind": kind, "name": name, "cur": cur, "sug": "", "why": "no idea",
                             "lang": lang, "checked": False})
            continue
        rows.append({"id": i, "kind": kind, "name": name, "cur": cur, "sug": sug, "why": why, "lang": lang,
                     "checked": checked})
    rows.sort(key=lambda r: (not r["sug"], r["sug"].lower(), r["name"].lower()))
    counts = {}
    for r in rows:
        if r["sug"]:
            counts[r["sug"]] = counts.get(r["sug"], 0) + 1
    options = sorted(set(GENRES) | {canon.get(g, g) for g in groups}, key=str.lower)
    return {"rows": rows, "counts": counts, "none": sum(1 for r in rows if not r["sug"]),
            "merge": canon, "options": options}


def apply_groups(channels, stacks, blocked, assign, label):
    """Sets groups only (never on/off or numbers) -> the undo record for 'Undo last auto-group'."""
    by_id = {s["id"]: s for s in stacks}
    members = {m for s in stacks for m in s["members"]}
    undo = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "label": label, "channels": {}, "stacks": {}}
    for i, g in assign.items():
        g = clean_group_name(g)
        if not g or not isinstance(i, str):
            continue
        if i in by_id:
            undo["stacks"][i] = by_id[i].get("group", "")
            by_id[i]["group"] = g
        elif split_id(i)[0] is not None and i not in blocked and i not in members:
            undo["channels"][i] = (channels.get(i) or {}).get("group", "")
            channels.setdefault(i, {})["group"] = g
    undo["label"] = "%s (%d)" % (label, len(undo["channels"]) + len(undo["stacks"]))
    return undo


def undo_groups(channels, stacks, last):
    by_id = {s["id"]: s for s in stacks}
    n = 0
    for sid, old in (last.get("stacks") or {}).items():
        if sid in by_id:
            if old:
                by_id[sid]["group"] = old
            else:
                by_id[sid].pop("group", None)
            n += 1
    for full, old in (last.get("channels") or {}).items():
        if old:
            channels.setdefault(full, {})["group"] = old
            n += 1
        elif full in channels:
            channels[full].pop("group", None)
            if not channels[full]:
                del channels[full]
            n += 1
    return n


def pick_edit(doc):
    """One picker edit, applied to the stored selection and saved in one write.
    -> (status, result dict)."""
    op = doc.get("op")
    ids = [i for i in doc.get("ids") or [] if isinstance(i, str) and len(i) <= 140][:5000] \
        if isinstance(doc.get("ids"), list) else []
    channels = json.loads(json.dumps(SELECTION.get("channels", {})))
    stacks = json.loads(json.dumps(SELECTION.get("stacks") or []))
    blocked = json.loads(json.dumps(SELECTION.get("blocked") or {}))
    undo, group_order, res = _KEEP, None, {"ok": True, "op": op}
    group_undo = _KEEP
    by_id = {s["id"]: s for s in stacks}
    if op == "delete":
        if not ids:
            return 400, {"ok": False, "error": "ids required"}
        stacks, done = block_channels(channels, stacks, blocked, ids)
        res["deleted"] = done
    elif op == "restore":
        want = list(blocked) if doc.get("all") is True else ids
        res["restored"] = restore_channels(channels, stacks, blocked, want)
    elif op == "off":
        n = 0
        for i in ids:
            if i in by_id:
                by_id[i]["on"] = False
                n += 1
            elif i in channels and channels[i].pop("on", None):
                n += 1
        res["off"] = n
    elif op == "group":
        group = clean_group_name(doc.get("group"))
        members = {m for s in stacks for m in s["members"]}
        n = 0
        for i in ids:
            if i in by_id:
                tgt = by_id[i]
            elif split_id(i)[0] is not None and i not in blocked and i not in members:
                tgt = channels.setdefault(i, {})
            else:
                continue
            if group:
                tgt["group"] = group
            else:
                tgt.pop("group", None)
            if not tgt and i in channels:
                del channels[i]
            n += 1
        res["moved"] = n
    elif op in ("renumber", "reorder"):
        plan = doc.get("plan") if isinstance(doc.get("plan"), dict) else {}
        entries = number_entries(channels, stacks, blocked, include_off=op == "reorder" or plan.get("skip_off") is False)
        if op == "renumber":
            with REPORT_LOCK:
                reports = {k: dict(v["latest"]) for k, v in REPORTS.items() if isinstance(v, dict) and v.get("latest")}
            out = renumber_plan(entries, plan, reports)
            label = "Auto-number (%d)" % len(out["assign"])
        else:
            out = reorder_plan(entries, clean_group_name(doc.get("group")), doc.get("order"))
            label = "Reorder %s" % clean_group_name(doc.get("group"))
        res.update({k: out[k] for k in ("groups", "rows", "conflicts", "changed")})
        if doc.get("dry") is True:
            return 200, res
        if out["conflicts"]:
            return 409, dict(res, ok=False, error="duplicate numbers - nothing saved")
        undo = apply_numbers(channels, stacks, out["assign"], label)
        if op == "renumber" and isinstance(plan.get("order"), list):
            group_order = clean_group_order(plan["order"])
    elif op == "lang":
        code = doc.get("lang") if isinstance(doc.get("lang"), str) else None
        if code is None or (code and code not in LANG_NAMES):
            return 400, {"ok": False, "error": "unknown language"}
        members = {m for s in stacks for m in s["members"]}
        n = 0
        for i in ids:
            if i in by_id:
                tgt = by_id[i]
            elif split_id(i)[0] is not None and i not in blocked:
                tgt = channels.setdefault(i, {})
            else:
                continue
            if code:
                tgt["lang"] = code
            else:
                tgt.pop("lang", None)
            if not tgt and i in channels:
                del channels[i]
            n += 1
        res["changed"] = n
    elif op == "autogroup":
        if doc.get("dry") is True:
            scope = "ids" if doc.get("scope") == "ids" else "lineup"
            res.update(autogroup_plan(channels, stacks, blocked, ids, scope, doc.get("only_ungrouped") is not False))
            return 200, res
        assign = doc.get("assign")
        if not isinstance(assign, dict) or not assign or len(assign) > AUTOGROUP_MAX:
            return 400, {"ok": False, "error": "nothing to apply"}
        group_undo = apply_groups(channels, stacks, blocked, assign, "Auto-group")
        res["moved"] = len(group_undo["channels"]) + len(group_undo["stacks"])
        if not res["moved"]:
            return 409, {"ok": False, "error": "that list changed - reload the picker"}
    elif op == "undo_autogroup":
        last = SELECTION.get("group_undo")
        if not last:
            return 409, {"ok": False, "error": "nothing to undo"}
        res["undone"] = undo_groups(channels, stacks, last)
        group_undo = None
    elif op == "undo_renumber":
        last = SELECTION.get("renumber_undo")
        if not last:
            return 409, {"ok": False, "error": "nothing to undo"}
        res["undone"] = undo_numbers(channels, stacks, last)
        undo = None
    else:
        return 400, {"ok": False, "error": "unknown op"}
    save_selection(clean_selection(channels), clean_stacks(stacks), None, clean_blocked(blocked), undo, group_order,
                   group_undo)
    return 200, res


# --- Channel health reports ----------------------------------------------------------
REPORTS_PATH = os.path.join(DATA_DIR, "reports.json")
REPORT_LOCK = threading.Lock()
REPORTS = {}               # tvg_id -> {"latest": {...}, "history": [up to 5, newest first]}
REPORT_MAX_IDS = int(os.environ.get("REPORT_MAX_IDS", "1500"))
REPORT_HISTORY = 5
REPORT_NOTE_MAX = 200
REPORT_RATE = int(os.environ.get("REPORT_RATE_PER_MIN", "30"))
RATE = {}                  # ip -> [window start, count]
RATE_LOCK = threading.Lock()


def atomic_write_json(path, doc):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    os.replace(tmp, path)


def load_reports():
    doc = load_json(REPORTS_PATH, {})
    reps = doc.get("reports") if isinstance(doc, dict) else None
    if isinstance(reps, dict):
        with REPORT_LOCK:
            REPORTS.clear()
            REPORTS.update({k: v for k, v in reps.items() if isinstance(v, dict) and isinstance(v.get("latest"), dict)})


def rate_ok(ip):
    now = time.time()
    with RATE_LOCK:
        if len(RATE) > 5000:
            for k in [k for k, v in RATE.items() if now - v[0] >= 60]:
                del RATE[k]
            if len(RATE) > 5000:
                return False
        slot = RATE.get(ip)
        if slot is None or now - slot[0] >= 60:
            RATE[ip] = [now, 1]
            return True
        slot[1] += 1
        return slot[1] <= REPORT_RATE


def known_channel(full):
    if full.startswith("stack-"):
        return full in stack_index()[0]
    p, cid = split_id(full)
    if p is None:
        return False
    return cid in p.channels or full in SELECTION.get("channels", {})


def clean_text(value, limit):
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", value)).strip()[:limit].strip()


def add_report(doc, removed=False):
    """Validates a report body; returns an error string or None."""
    if not isinstance(doc, dict):
        return "body must be a JSON object"
    full = doc.get("tvg_id")
    if not isinstance(full, str) or len(full) > 140 or not known_channel(full):
        return "unknown tvg_id"
    working = doc.get("working")
    if not isinstance(working, bool):
        return "working must be true or false"
    member = doc.get("member")
    if member is not None:   # report on a stack: stored on the member that actually played
        by_id, _ = stack_index()
        if full not in by_id or not isinstance(member, str) or member not in by_id[full]["members"]:
            return "member must be a member of the stack tvg_id"
        full = member
    note = doc.get("note")
    if note is not None and (not isinstance(note, str) or len(note) > REPORT_NOTE_MAX):
        return "note must be a string of at most %d characters" % REPORT_NOTE_MAX
    now = time.time()
    entry = {"working": working, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
             "date": time.strftime("%Y-%m-%d", time.gmtime(now))}
    name = clean_text(doc.get("name"), 120)
    if name:
        entry["name"] = name
    note = clean_text(note, REPORT_NOTE_MAX)
    if note:
        entry["note"] = note
    if removed:
        entry["removed"] = True
    with REPORT_LOCK:
        cur = REPORTS.get(full) or {}
        hist = [entry] + [h for h in cur.get("history", []) if isinstance(h, dict)]
        REPORTS[full] = {"latest": entry, "history": hist[:REPORT_HISTORY]}
        if len(REPORTS) > REPORT_MAX_IDS:
            for old in sorted(REPORTS, key=lambda k: REPORTS[k]["latest"].get("at", ""))[:len(REPORTS) - REPORT_MAX_IDS]:
                del REPORTS[old]
        atomic_write_json(REPORTS_PATH, {"version": 1, "reports": REPORTS})
    return None


# --- Resolution probe ----------------------------------------------------------------
RES_PATH = os.path.join(DATA_DIR, "resolution.json")
RES_LOCK = threading.Lock()
RESOLUTION = {}            # tvg_id -> {"res": "1080p"|None, "h": int, "at": epoch, "err"?: str}
RES_EVERY = int(os.environ.get("RES_REFRESH_SECONDS", "86400"))
RES_RETRY = int(os.environ.get("RES_RETRY_SECONDS", "21600"))
RES_GAP = float(os.environ.get("RES_GAP_SECONDS", "2"))
RES_SKIP = {"plex"}        # never touch Plex streams (account ban risk)
RES_MAX_BYTES = 512 * 1024
STREAM_INF_RE = re.compile(r"RESOLUTION=(\d{2,5})x(\d{2,5})", re.I)


RES_LABELS = {"2160p": 2160, "1440p": 1440, "1080p": 1080, "720p": 720, "480p": 480, "SD": 360}
RES_MANUAL = ("played", "tested")   # values seen by a real player win over the prober's
RES_LABEL_RE = re.compile(r"/(\d{3,4})p(?:DRM)?(?:[-_]\d+)?/", re.I)   # .../720pDRM/..., .../720p-2400000/...
BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)", re.I)
RES_QUEUE = []                      # [(full id)] queued by the picker's "Check resolution"
RES_PROGRESS = {"total": 0, "done": 0, "filled": 0, "current": None, "results": {}}


def res_label(height):
    if height >= 2000:
        return "2160p"
    if height >= 1400:
        return "1440p"
    if height >= 1000:
        return "1080p"
    if height >= 700:
        return "720p"
    if height >= 470:
        return "480p"
    return "SD"


def probe_resolution(p, cid):
    """Fetches the channel's master playlist the same way /s/<id>.m3u8 does. -> (height, err)."""
    url = p.start_url(cid)
    if not url:
        return None, "no url"
    if not host_matches(urllib.parse.urlsplit(url).hostname, p.start_hosts):
        return None, "start host"
    try:
        public_target(url)
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "identity"})
        with FREE_OPENER.open(req, timeout=TIMEOUT) as resp:
            raw = resp.read(RES_MAX_BYTES)
            base = resp.geturl() or url   # after redirects, like rewrite_playlist uses
    except Forbidden as e:
        return None, "forbidden %s" % e
    except urllib.error.HTTPError as e:
        e.close()
        return None, "upstream %d" % e.code
    except Exception as e:
        return None, type(e).__name__
    text = raw.decode("utf-8", "replace")
    if "#EXTM3U" not in text[:64]:
        return None, "not a playlist"
    best, top = 0, (-1, None)
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF"):
            m = STREAM_INF_RE.search(line)
            if m:
                best = max(best, int(m.group(2)))
            b = BANDWIDTH_RE.search(line)
            uri = next((u.strip() for u in lines[i + 1:i + 3] if u.strip() and not u.startswith("#")), None)
            if b and uri and int(b.group(1)) > top[0]:
                top = (int(b.group(1)), uri)
    if best:
        return best, None
    # No RESOLUTION= (Pluto and the Pluto-run Samsung channels): read the top-bandwidth variant
    # playlist and take the rendition label in its segment paths (".../720pDRM/..."). Only a
    # small text playlist is fetched; no video is downloaded or decoded.
    variant = urllib.parse.urljoin(base, top[1]) if top[1] else (base if "#EXTINF" in text else None)
    if not variant:
        return None, "no resolution"
    try:
        if variant != base:
            if urllib.parse.urlsplit(variant).scheme not in ("http", "https"):
                return None, "no resolution"
            public_target(variant)
            req = urllib.request.Request(variant, headers={"User-Agent": UA, "Accept": "*/*",
                                                           "Accept-Encoding": "identity"})
            with FREE_OPENER.open(req, timeout=TIMEOUT) as resp:
                text = resp.read(RES_MAX_BYTES).decode("utf-8", "replace")
    except Forbidden as e:
        return None, "variant forbidden %s" % e
    except urllib.error.HTTPError as e:
        e.close()
        return None, "variant upstream %d" % e.code
    except Exception as e:
        return None, "variant %s" % type(e).__name__
    counts = {}
    for line in text.splitlines():
        if line and not line.startswith("#"):
            m = RES_LABEL_RE.search(line)
            if m and 200 <= int(m.group(1)) <= 4320:
                counts[int(m.group(1))] = counts.get(int(m.group(1)), 0) + 1
    if counts:
        return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0], None
    return None, "no label in variant"   # e.g. only ad segments right now; retried later


def probe_store(p, cid, full):
    """Probes one channel and stores the result. A value from a real player is never overwritten."""
    with RES_LOCK:
        old = dict(RESOLUTION.get(full) or {})
    if old.get("src") in RES_MANUAL and old.get("res"):
        return old.get("res")
    h, err = probe_resolution(p, cid)
    entry = {"at": int(time.time()), "src": "probe"}
    if h:
        entry.update(res=res_label(h), h=h)
    else:
        if old.get("res"):  # keep last known value through a transient failure
            entry.update(res=old["res"], h=old.get("h"))
        entry["err"] = err
    with RES_LOCK:
        cur = RESOLUTION.get(full) or {}
        if cur.get("src") in RES_MANUAL and cur.get("res"):  # set by a player meanwhile
            return cur["res"]
        RESOLUTION[full] = entry
        atomic_write_json(RES_PATH, {"version": 1, "channels": RESOLUTION})
    return entry.get("res")


def run_res_queue():
    """Probes everything queued by the picker, one at a time, RES_GAP seconds apart."""
    did = False
    while True:
        with RES_LOCK:
            if not RES_QUEUE:
                RES_PROGRESS["current"] = None
                return did
            full = RES_QUEUE.pop(0)
            RES_PROGRESS["current"] = full
        got = member_channel(full)
        res = None
        if got and got[0].key not in RES_SKIP:
            res = probe_store(got[0], got[1], full)
            time.sleep(RES_GAP)
        with RES_LOCK:
            RES_PROGRESS["done"] += 1
            RES_PROGRESS["filled"] += 1 if res else 0
            RES_PROGRESS["results"][full] = res
        did = True


def queue_resolution(ids):
    """-> (queued, skipped_plex, unknown). Stack ids expand to their non-Plex members."""
    by_id, _ = stack_index()
    flat = []
    for full in ids:
        if isinstance(full, str) and full in by_id:
            flat.extend(by_id[full]["members"])
        else:
            flat.append(full)
    queued = plex = unknown = 0
    with RES_LOCK:
        if not RES_QUEUE and RES_PROGRESS["current"] is None:
            RES_PROGRESS.update(total=0, done=0, filled=0, results={})
        for full in flat[:2000]:
            got = member_channel(full) if isinstance(full, str) else None
            if not got:
                unknown += 1
            elif got[0].key in RES_SKIP:
                plex += 1
            elif full not in RES_QUEUE and full != RES_PROGRESS["current"]:
                RES_QUEUE.append(full)
                RES_PROGRESS["total"] += 1
                queued += 1
    RES_WAKE.set()
    return queued, plex, unknown


RES_WAKE = threading.Event()


def resolution_loop():
    RES_WAKE.wait(45)  # let the channel lists load first (a queued check starts sooner)
    while True:
        try:
            wait_loaded(PROVIDERS)
            if run_res_queue():
                continue
            now = time.time()
            with RES_LOCK:
                snap = dict(RESOLUTION)
            due = []
            for p, cid, full, _, _, _ in selected_rows() + stack_member_rows():
                if p.key in RES_SKIP:
                    continue
                e = snap.get(full)
                if e and e.get("src") in RES_MANUAL and e.get("res"):
                    continue
                age = now - e.get("at", 0) if e else None
                transient = e is not None and not e.get("res") and e.get("err") not in ("no resolution", "not a playlist")
                if e is None or age >= (RES_RETRY if transient else RES_EVERY):
                    due.append((age is not None, e.get("at", 0) if e else 0, p, cid, full))
            due.sort(key=lambda t: (t[0], t[1]))
            for _, _, p, cid, full in due[:50]:
                if RES_QUEUE:
                    break
                probe_store(p, cid, full)
                time.sleep(RES_GAP)
            if not due:
                RES_WAKE.wait(60)
                RES_WAKE.clear()
        except Exception as e:
            log("resolution loop %s: %s" % (type(e).__name__, e))
            time.sleep(60)


def res_progress():
    with RES_LOCK:
        return {"total": RES_PROGRESS["total"], "done": RES_PROGRESS["done"], "filled": RES_PROGRESS["filled"],
                "pending": len(RES_QUEUE), "current": RES_PROGRESS["current"],
                "results": dict(RES_PROGRESS["results"])}


def set_resolution(full, res, src, member=None):
    """Stores a resolution seen by a player. -> error string or None."""
    if res not in RES_LABELS:
        return "res must be one of " + "/".join(RES_LABELS)
    if not isinstance(full, str) or not known_channel(full):
        return "unknown tvg_id"
    by_id, _ = stack_index()
    if full in by_id and isinstance(member, str) and member in by_id[full]["members"]:
        full = member   # the stack member that actually played
    with RES_LOCK:
        RESOLUTION[full] = {"res": res, "h": RES_LABELS[res], "at": int(time.time()), "src": src}
        atomic_write_json(RES_PATH, {"version": 1, "channels": RESOLUTION})
    return None


def load_resolution():
    doc = load_json(RES_PATH, {})
    chans = doc.get("channels") if isinstance(doc, dict) else None
    if isinstance(chans, dict):
        with RES_LOCK:
            RESOLUTION.update({k: v for k, v in chans.items() if isinstance(v, dict)})


# --- Building outputs ------------------------------------------------------------------
def chno_key(value):
    try:
        return (0, float(value))
    except (TypeError, ValueError):
        return (1, 0.0)


def selected_rows():
    """[(provider, upstream id, full id, channel dict, group, chno)] in playlist order.
    Channels that are members of a stack are left out (the stack stands in for them)."""
    sel = SELECTION.get("channels", {})
    members = stack_index()[1]
    blocked = SELECTION.get("blocked") or {}
    rows = []
    for p in PROVIDERS:
        for cid, ch in p.channels.items():
            full = "%s-%s" % (p.prefix, cid)
            s = sel.get(full)
            if not s or not s.get("on") or full in members or full in blocked:
                continue
            group = s.get("group") or fallback_group(p, ch)
            rows.append((p, cid, full, ch, group, s.get("chno") or ch.get("chno") or ""))
    rows.sort(key=lambda r: (PROVIDERS.index(r[0]), chno_key(r[5]), r[3]["name"].lower()))
    return rows


def stack_member_rows():
    """Rows for members of stacks that are on (so the resolution prober covers them)."""
    rows = []
    blocked = SELECTION.get("blocked") or {}
    for st in SELECTION.get("stacks") or []:
        if not st.get("on"):
            continue
        for full in st["members"]:
            got = member_channel(full) if full not in blocked else None
            if got:
                rows.append((got[0], got[1], full, got[2], "", ""))
    return rows


def playlist_entries():
    """Playlist/guide entries: plain selected channels plus one entry per stack that is on.
    -> [dict(id, name, logo, group, chno, progs, res, sort, stack?)]"""
    sel = SELECTION.get("channels", {})
    with RES_LOCK:
        snap = {k: dict(v) for k, v in RESOLUTION.items()}
    out = []
    blocked = SELECTION.get("blocked") or {}
    for p, cid, full, ch, group, chno in selected_rows():
        out.append({"id": full, "name": display_name(full, ch), "logo": ch.get("logo", ""), "group": group,
                    "chno": chno, "progs": p.progs.get(cid), "res": (snap.get(full) or {}).get("res"),
                    "sort": (PROVIDERS.index(p), chno_key(chno), ch["name"].lower())})
    for st in SELECTION.get("stacks") or []:
        if not st.get("on"):
            continue
        avail = [m for m in st["members"] if m not in blocked and member_channel(m)]
        if not avail:
            continue
        prim = st["primary"] if st["primary"] in avail else avail[0]
        p, cid, ch = member_channel(prim)
        ps = sel.get(prim) or {}
        chno = st.get("chno") or ps.get("chno") or ch.get("chno") or ""
        best = max(((res_height(m, snap), m) for m in st["members"] if res_height(m, snap)), default=None)
        name = st.get("name") or display_name(prim, ch)
        out.append({"id": st["id"], "name": name, "logo": ch.get("logo", ""),
                    "group": st.get("group") or ps.get("group") or fallback_group(p, ch), "chno": chno,
                    "progs": stack_programmes(st, blocked),
                    "res": (snap.get(st["id"]) or {}).get("res") or (snap[best[1]]["res"] if best else None),
                    "sort": (PROVIDERS.index(p), chno_key(chno), name.lower()), "stack": st})
    out.sort(key=lambda e: e["sort"])
    return out


OTHER_GROUP = "Other"


def fallback_group(p, ch):
    """Playlist group for a channel without James's own group: "Other", or the provider
    category when settings.provider_groups is on."""
    if (SELECTION.get("settings") or {}).get("provider_groups"):
        return default_group(p, ch)
    return OTHER_GROUP


def default_group(p, ch):
    return "%s \u00b7 %s" % (p.name, ch["cat"]) if ch.get("cat") else p.name


def m3u_attr(value):
    return re.sub(r'[\r\n"]', " ", str(value))


def display_name(full, ch):
    s = SELECTION.get("channels", {}).get(full) or {}
    return s.get("name") or ch["name"]


def stack_state(st, reports):
    """Overall report state of a stack from its members' own reports: working if any member works,
    broken if every reported member is broken. A report made on the stack id itself (older app/picker,
    or /remove) is used when it is newer than all member reports, or when no member was reported.
    -> latest-style dict or None."""
    mem = [reports[m] for m in st.get("members", []) if reports.get(m)]
    own = reports.get(st.get("id"))
    newest = max((r.get("at", "") for r in mem), default="")
    if own and (not mem or own.get("at", "") > newest):
        return own
    if not mem:
        return None
    good = [r for r in mem if r.get("working")]
    pick = max(good or mem, key=lambda r: r.get("at", ""))
    return {"working": bool(good), "date": pick.get("date", ""), "at": pick.get("at", ""),
            "note": "%d of %d members working" % (len(good), len(st.get("members", [])))}


def build_playlist(base):
    entries = playlist_entries()
    with REPORT_LOCK:
        reports = {k: dict(v["latest"]) for k, v in REPORTS.items() if isinstance(v, dict) and v.get("latest")}
    out = ['#EXTM3U x-tvg-url="%s%s/guide.xml" url-tvg="%s%s/guide.xml"' % (base, FREE, base, FREE)]
    for e in entries:
        full, shown = e["id"], e["name"]
        name = re.sub(r" {2,}", " ", m3u_attr(shown).replace(",", " ")).strip()
        attrs = 'tvg-id="%s" tvg-name="%s" tvg-logo="%s"' % (full, m3u_attr(shown), m3u_attr(e["logo"]))
        if e["chno"]:
            attrs += ' tvg-chno="%s"' % m3u_attr(e["chno"])
        attrs += ' group-title="%s"' % m3u_attr(e["group"])
        if e["res"]:
            attrs += ' tvg-resolution="%s"' % m3u_attr(e["res"])
        rep_ = stack_state(e["stack"], reports) if e.get("stack") else reports.get(full)
        if rep_:
            attrs += ' x-mofin-working="%s" x-mofin-checked="%s"' % (
                "true" if rep_.get("working") else "false", m3u_attr(rep_.get("date", "")))
        stream = "%s%s/s/%s.m3u8" % (base, FREE, urllib.parse.quote(full, safe="-_."))
        st = e.get("stack")
        if st:
            attrs += ' x-mofin-stack="%d" x-mofin-members="%s" x-mofin-rec-url="%s?rec=1"' % (
                len(st["members"]), m3u_attr(",".join(st["members"])), stream)
        out.append("#EXTINF:-1 %s,%s" % (attrs, name))
        out.append(stream)
    return redact_plex("\n".join(out) + "\n").encode("utf-8"), len(entries)


def build_xmltv(entries, now):
    """entries: [(xml id, channel dict, programme list)] -> (body, channels, programmes)."""
    lo, hi = now - PAST, now + FUTURE
    chans, progs = [], []
    for xid, ch, plist in entries:
        a = quoteattr(xid)
        icon = '<icon src=%s/>' % quoteattr(ch["logo"]) if ch.get("logo") else ""
        chans.append(('<channel id=%s><display-name>%s</display-name>%s</channel>'
                      % (a, xml_escape(ch["name"]), icon)).encode("utf-8"))
        ab = a.encode("utf-8")
        if plist:
            for elem in plist.window(lo, hi):
                progs.append(b"<programme channel=" + ab + elem)
    body = b"".join([b'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="mofin-freetv">\n',
                     b"\n".join(chans), b"\n", b"\n".join(progs), b"\n</tv>\n"])
    body = redact_plex(body.decode("utf-8", "replace")).encode("utf-8")
    return body, len(chans), len(progs)


CACHE = {}
CACHE_LOCK = threading.Lock()


def cached(name, version, builder):
    now = time.time()
    with CACHE_LOCK:
        hit = CACHE.get(name)
        if hit and hit["version"] == version and now - hit["at"] < REBUILD:
            return hit
    body, channels, programmes = builder(now)
    built = {"at": now, "version": version, "body": body, "gz": gzip.compress(body, 6),
             "etag": '"%s"' % hashlib.sha1(body).hexdigest()[:20], "channels": channels, "programmes": programmes}
    with CACHE_LOCK:
        CACHE[name] = built
    return built


def data_version():
    return (SEL_VERSION[0],) + tuple(p.version for p in PROVIDERS)


def free_guide():
    def build(now):
        return build_xmltv([(e["id"], {"name": e["name"], "logo": e["logo"]}, e["progs"])
                            for e in playlist_entries()], now)
    return cached("free_guide", data_version(), build)


def legacy_guide():
    p = BY_PREFIX["plu"]

    def build(now):
        return build_xmltv([(cid, ch, p.progs.get(cid)) for cid, ch in p.channels.items()], now)
    return cached("legacy_guide", (p.version,), build)


def wait_loaded(providers, wait=25.0):
    deadline = time.time() + wait
    while time.time() < deadline:
        with STATE_LOCK:
            pending = [p for p in providers if not p.channels and (p.refreshing or not p.tried_at)]
        if not pending:
            return
        time.sleep(0.2)


def accepts_gzip(header):
    for part in (header or "").lower().split(","):
        bits = [b.strip() for b in part.split(";")]
        if bits[0] in ("gzip", "*"):
            q = next((b[2:] for b in bits[1:] if b.startswith("q=")), "1")
            try:
                return float(q) > 0
            except ValueError:
                return True
    return False


def pick_state():
    sel = SELECTION.get("channels", {})
    hints = load_json(HINTS_PATH, {})
    with REPORT_LOCK:
        reports = {k: v["latest"] for k, v in REPORTS.items()}
    with RES_LOCK:
        res = {k: v["res"] for k, v in RESOLUTION.items() if v.get("res")}
        rsrc = {k: v.get("src") for k, v in RESOLUTION.items() if v.get("res")}
    provs, chans = [], []
    for p in PROVIDERS:
        provs.append({"key": p.key, "prefix": p.prefix, "name": p.name, "count": len(p.channels),
                      "error": p.error, "loaded_at": p.loaded_at})
        meta = provider_meta(p)
        for cid, ch in p.channels.items():
            full = "%s-%s" % (p.prefix, cid)
            chans.append({"id": full, "p": p.prefix, "n": ch["name"], "c": ch.get("cat", ""),
                          "l": ch.get("logo", ""), "no": ch.get("chno", ""), "drm": ch.get("drm", False),
                          "g": bool(p.progs.get(cid)), "dg": default_group(p, ch)})
            m = meta.get(cid)
            if m and m[0]:
                chans[-1]["la"], chans[-1]["ls"] = m[0], m[1]
            if full in res:
                chans[-1]["res"] = res[full]
                if rsrc.get(full) in RES_MANUAL:
                    chans[-1]["rs"] = rsrc[full]
            r = reports.get(full)
            if r:
                chans[-1]["rep"] = {"ok": bool(r.get("working")), "d": r.get("date", ""), "note": r.get("note", "")}
                if r.get("removed"):
                    chans[-1]["rep"]["rm"] = True
    known = {c["id"] for c in chans}
    stacks = SELECTION.get("stacks") or []
    srep = {}
    for st in stacks:
        r = stack_state(st, reports)
        if r:
            srep[st["id"]] = {"ok": bool(r.get("working")), "d": r.get("date", ""), "note": r.get("note", "")}
            if r.get("removed"):
                srep[st["id"]]["rm"] = True
    blocked = SELECTION.get("blocked") or {}
    missing = sorted(k for k, v in sel.items() if v.get("on") and k not in known and k not in blocked)
    return dict({"providers": provs, "channels": chans, "selection": sel, "missing": missing,
            "stacks": stacks, "stack_reps": srep, "settings": clean_settings(SELECTION.get("settings")),
            "stack_res": {st["id"]: res[st["id"]] for st in stacks if st.get("id") in res},
            "res_check": res_progress(),
            "hints": {k: v for k, v in hints.items() if k in known} if isinstance(hints, dict) else {},
            "langs": [list(x) for x in LANGS],
            "saved_at": SELECTION.get("saved_at", "")}, **pick_sel_state())


def pick_sel_state():
    """The saved-selection part of the picker state (also returned after each /pick/api/edit)."""
    blocked = SELECTION.get("blocked") or {}
    undo = SELECTION.get("renumber_undo")
    gundo = SELECTION.get("group_undo")
    out = []
    for k, v in sorted(blocked.items(), key=lambda kv: kv[1].get("at", ""), reverse=True):
        got = member_channel(k)
        out.append({"id": k, "src": v.get("src", ""), "name": v.get("name") or k, "at": v.get("at", ""),
                    "l": got[2].get("logo", "") if got else "", "stack": v.get("stack", ""), "gone": not got})
    return {"selection": SELECTION.get("channels", {}), "stacks": SELECTION.get("stacks") or [],
            "settings": clean_settings(SELECTION.get("settings")), "saved_at": SELECTION.get("saved_at", ""),
            "blocked": out, "group_order": SELECTION.get("group_order") or [],
            "undo": {"at": undo.get("at", ""), "label": undo.get("label", ""),
                     "n": len(undo.get("channels", {})) + len(undo.get("stacks", {}))} if undo else None,
            "gundo": {"at": gundo.get("at", ""), "label": gundo.get("label", ""),
                      "n": len(gundo.get("channels", {})) + len(gundo.get("stacks", {}))} if gundo else None}


with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "pick.html"), "rb") as _f:
    PICK_HTML = _f.read()


# --- HTTP ------------------------------------------------------------------------------
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "mofin-freetv"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass  # query strings carry provider tokens; only paths are logged

    def _log(self, status, note=""):
        line = "%s %s %s %s\n" % (self.command, self.path.split("?", 1)[0], status, note)
        sys.stderr.write(redact_plex(line))

    def _send(self, status, body, ctype, extra=None, note=""):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
        self._log(status, note)

    def _plain(self, status, text, extra=None):
        hdrs = {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"}
        hdrs.update(extra or {})
        self._send(status, (text + "\n").encode(), "text/plain; charset=utf-8", hdrs, text)

    def _client_ip(self):
        try:
            peer = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return None
        if any(peer in n for n in DIRECT_PEERS):
            return peer
        if not any(peer in n for n in TRUSTED_PEERS):
            return None
        try:
            return ipaddress.ip_address((self.headers.get("X-Real-IP") or "").strip())
        except ValueError:
            return None

    def _pick_allowed(self):
        ip = self._client_ip()
        return ip is not None and any(ip in n for n in PICK_NETS)

    def _base(self):
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or ""
        if re.match(r"^[A-Za-z0-9.-]+(:\d{1,5})?$", host):
            proto = self.headers.get("X-Forwarded-Proto")
            if not proto:  # direct LAN hit on :3004 (no Caddy) is plain HTTP
                peer = self.client_address[0]
                proto = "https" if any(ipaddress.ip_address(peer) in n for n in TRUSTED_PEERS) else "http"
            return "%s://%s" % ("http" if proto == "http" else "https", host)
        return PUBLIC_BASE

    def do_HEAD(self):
        self.do_GET()

    def _rec_pass(self):
        """/mofin/free/rec/* on the LAN port (Caddy routes it to mofin-rec itself): relay as-is."""
        try:
            n = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            n = -1
        if n < 0 or n > 65536:
            return self._plain(413, "too large")
        data = self.rfile.read(n) if n else None
        hdrs = {k: self.headers[k] for k in ("Content-Type", "Authorization", "X-Mofin-Key") if self.headers.get(k)}
        req = urllib.request.Request(REC_UPSTREAM + self.path, data=data, headers=hdrs, method=self.command)
        try:
            resp = REC_OPENER.open(req, timeout=15)
        except urllib.error.HTTPError as e:
            resp = e
        except (OSError, ValueError):
            return self._plain(502, "recorder unreachable")
        with resp:
            body = resp.read(1024 * 1024)
            ctype = resp.headers.get("Content-Type") or "application/json"
        self._send(resp.status if hasattr(resp, "status") else resp.code, body, ctype,
                   {"Cache-Control": "no-store"}, "rec relay")

    def do_DELETE(self):
        if urllib.parse.urlsplit(self.path).path.startswith(FREE + "/rec/"):
            return self._rec_pass()
        return self._plain(404, "not found")

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        if path.startswith(FREE + "/rec/"):
            return self._rec_pass()
        if path.startswith(FREE + "/"):
            return self._free(path[len(FREE):], parts.query)
        refresh_all()
        if path == "/healthz":
            return self._plain(200, "ok")
        if path == "/guide.xml":
            wait_loaded([BY_PREFIX["plu"]])
            if not BY_PREFIX["plu"].channels:
                return self._plain(503, "guide not loaded yet", {"Retry-After": "30"})
            return self._xml(legacy_guide(), "legacy guide")
        m = re.match(r"^/plu-([A-Za-z0-9_-]{1,64})\.m3u8$", path)
        if m:
            return self._proxy("https://jmp2.uk/plu-%s.m3u8" % m.group(1), True, legacy=True)
        if path == "/f":
            target = urllib.parse.parse_qs(parts.query).get("u", [""])[0]
            if not target:
                return self._plain(400, "missing u")
            return self._proxy(target, False, legacy=True)
        return self._plain(404, "not found")

    CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Mofin-Key",
            "Access-Control-Max-Age": "86400"}

    def do_OPTIONS(self):
        path = urllib.parse.urlsplit(self.path).path
        if path in (FREE + "/report", FREE + "/remove", FREE + "/resolution"):
            self.send_response(204)
            for k, v in self.CORS.items():
                self.send_header(k, v)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return self._log(204, "preflight")
        return self._plain(404, "not found")

    def _report(self):
        cors = dict(self.CORS, **{"Cache-Control": "no-store"})

        def reply(status, doc):
            self._send(status, json.dumps(doc).encode(), "application/json", cors,
                       "report %s" % ("ok" if status == 200 else doc.get("error", "")))
        ip = self._client_ip() or self.client_address[0]
        if not rate_ok(str(ip)):
            return reply(429, {"ok": False, "error": "rate limited"})
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length <= 0 or length > 4096:
            return reply(413 if length > 4096 else 400, {"ok": False, "error": "bad length"})
        try:
            doc = json.loads(self.rfile.read(length))
        except ValueError:
            return reply(400, {"ok": False, "error": "invalid JSON"})
        try:
            err = add_report(doc)
        except OSError as e:
            return reply(500, {"ok": False, "error": "store failed (%s)" % type(e).__name__})
        if err:
            return reply(400, {"ok": False, "error": err})
        return reply(200, {"ok": True})

    def _json_body(self, limit=4096):
        """-> (doc, None) or (None, (status, error))."""
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length <= 0 or length > limit:
            return None, (413 if length > limit else 400, "bad length")
        try:
            doc = json.loads(self.rfile.read(length))
        except ValueError:
            return None, (400, "invalid JSON")
        if not isinstance(doc, dict):
            return None, (400, "expected an object")
        return doc, None

    def _resolution(self, picker):
        """POST {tvg_id, res, member?}: resolution seen while playing. Public (rate-limited, CORS)
        at /resolution; LAN/Tailscale-only at /pick/api/resolution (the picker's Test player)."""
        cors = dict(self.CORS, **{"Cache-Control": "no-store"}) if not picker else {"Cache-Control": "no-store"}

        def reply(status, doc):
            self._send(status, json.dumps(doc).encode(), "application/json", cors,
                       "resolution %s" % ("%s %s" % (doc.get("tvg_id"), doc.get("res")) if status == 200
                                          else doc.get("error", "")))
        ip = self._client_ip() or self.client_address[0]
        if picker and not self._pick_allowed():
            return reply(403, {"ok": False, "error": "forbidden"})
        if not rate_ok(str(ip)):
            return reply(429, {"ok": False, "error": "rate limited"})
        doc, err = self._json_body()
        if err:
            return reply(err[0], {"ok": False, "error": err[1]})
        wait_loaded(PROVIDERS)
        full, res = doc.get("tvg_id"), doc.get("res")
        try:
            e = set_resolution(full, res, "tested" if picker else "played", doc.get("member"))
        except OSError as ex:
            return reply(500, {"ok": False, "error": "store failed (%s)" % type(ex).__name__})
        if e:
            return reply(404 if e == "unknown tvg_id" else 400, {"ok": False, "error": e})
        return reply(200, {"ok": True, "tvg_id": full, "res": res})

    def _res_check(self):
        if not self._pick_allowed():
            return self._plain(403, "forbidden")
        if self.headers.get("X-Mofin-Pick") != "1":
            return self._plain(400, "bad request")
        doc, err = self._json_body(256 * 1024)
        if err or not isinstance(doc.get("tvg_ids"), list):
            return self._plain(400, "tvg_ids required")
        wait_loaded(PROVIDERS)
        q, plex, unknown = queue_resolution(doc["tvg_ids"])
        body = json.dumps(dict(res_progress(), queued=q, skipped_plex=plex, unknown=unknown)).encode()
        self._send(200, body, "application/json", {"Cache-Control": "no-store"}, "res check +%d" % q)

    def _key_ok(self, query):
        """Recorder key as X-Mofin-Key, ?key=, or Authorization Bearer/Basic (like mofin-rec)."""
        given = (self.headers.get("X-Mofin-Key") or "").strip()
        if not given:
            given = urllib.parse.parse_qs(query).get("key", [""])[0].strip()
        auth = (self.headers.get("Authorization") or "").strip()
        if not given and auth[:7].lower() == "bearer ":
            given = auth[7:].strip()
        elif not given and auth[:6].lower() == "basic ":
            try:
                given = base64.b64decode(auth[6:].strip()).decode().split(":", 1)[1]
            except Exception:
                given = ""
        if not given:
            return False
        try:
            with open(os.path.join(DATA_DIR, "rec.key"), "rb") as f:
                key = f.read().strip()
        except OSError:
            return False
        return len(key) >= 32 and hmac.compare_digest(given.encode(), key)

    def _remove(self, query):
        cors = dict(self.CORS, **{"Cache-Control": "no-store"})

        def reply(status, doc):
            self._send(status, json.dumps(doc).encode(), "application/json", cors,
                       "remove %s" % (doc.get("removed") if status == 200 else doc.get("error", "")))
        ip = self._client_ip() or self.client_address[0]
        if not rate_ok(str(ip)):
            return reply(429, {"ok": False, "error": "rate limited"})
        if not (self._pick_allowed() or self._key_ok(query)):
            return reply(403, {"ok": False, "error": "forbidden"})
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length <= 0 or length > 4096:
            return reply(413 if length > 4096 else 400, {"ok": False, "error": "bad length"})
        try:
            doc = json.loads(self.rfile.read(length))
        except ValueError:
            return reply(400, {"ok": False, "error": "invalid JSON"})
        full = doc.get("tvg_id") if isinstance(doc, dict) else None
        if not isinstance(full, str) or len(full) > 140:
            return reply(400, {"ok": False, "error": "tvg_id required"})
        wait_loaded(PROVIDERS)
        with SEL_MUTATE_LOCK:
            by_id, by_member = stack_index()
            stacks = json.loads(json.dumps(SELECTION.get("stacks") or []))
            channels = json.loads(json.dumps(SELECTION.get("channels", {})))
            st = by_id.get(full) or by_member.get(full)
            if st is not None and (full == st["id"] or full == st["primary"]):
                target = st["id"]
                for s in stacks:
                    if s["id"] == target:
                        s["on"] = False
            elif known_channel(full):
                target = full
                if full in channels:
                    channels[full].pop("on", None)
            else:
                return reply(404, {"ok": False, "error": "unknown tvg_id"})
            try:
                save_selection(clean_selection(channels), clean_stacks(stacks))
                err = add_report({"tvg_id": target, "working": False, "note": "removed",
                                  "name": doc.get("name")}, removed=True)
            except OSError as e:
                return reply(500, {"ok": False, "error": "store failed (%s)" % type(e).__name__})
        if err:
            return reply(400, {"ok": False, "error": err})
        out = {"ok": True, "removed": full}
        if target != full or target.startswith("stack-"):
            out["stack"] = target
        return reply(200, out)

    def _pick_edit(self):
        """POST {op: delete|restore|off|group|renumber|reorder|undo_renumber, ...}: one picker edit,
        saved at once (LAN/Tailscale only, like /pick/api/save)."""
        if not self._pick_allowed():
            return self._plain(403, "forbidden")
        if (self.headers.get("X-Mofin-Pick") != "1"
                or not (self.headers.get("Content-Type") or "").startswith("application/json")):
            return self._plain(400, "bad request")
        doc, err = self._json_body(1024 * 1024)
        if err:
            return self._plain(err[0], err[1])
        wait_loaded(PROVIDERS)
        try:
            with SEL_MUTATE_LOCK:
                status, out = pick_edit(doc)
        except ValueError as e:
            status, out = 400, {"ok": False, "error": str(e)}
        except OSError as e:
            status, out = 500, {"ok": False, "error": "store failed (%s)" % type(e).__name__}
        if status == 200 and not doc.get("dry"):
            out["on"] = len(playlist_entries())
            out["state"] = pick_sel_state()
        self._send(status, json.dumps(out).encode(), "application/json", {"Cache-Control": "no-store"},
                   "pick edit %s %s" % (doc.get("op"), "ok" if status == 200 else out.get("error", "")))

    def do_POST(self):
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        if path.startswith(FREE + "/rec/"):
            return self._rec_pass()
        if path == FREE + "/report":
            return self._report()
        if path == FREE + "/remove":
            return self._remove(parts.query)
        if path == FREE + "/resolution":
            return self._resolution(False)
        if path == FREE + "/pick/api/resolution":
            return self._resolution(True)
        if path == FREE + "/pick/api/resolution/check":
            return self._res_check()
        if path == FREE + "/pick/api/edit":
            return self._pick_edit()
        if path != FREE + "/pick/api/save":
            return self._plain(404, "not found")
        if not self._pick_allowed():
            return self._plain(403, "forbidden")
        if (self.headers.get("X-Mofin-Pick") != "1"
                or not (self.headers.get("Content-Type") or "").startswith("application/json")):
            return self._plain(400, "bad request")
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length <= 0 or length > 4 * 1024 * 1024:
            return self._plain(413, "too large")
        try:
            doc = json.loads(self.rfile.read(length))
            channels = clean_selection(doc.get("channels"))
            stacks = clean_stacks(doc["stacks"]) if "stacks" in doc else None
            settings = clean_settings(doc["settings"]) if "settings" in doc else None
            with SEL_MUTATE_LOCK:
                save_selection(channels, stacks, settings)
        except (ValueError, AttributeError) as e:
            return self._plain(400, "invalid: %s" % e)
        on = len(playlist_entries())  # playlist entries: plain channels + stacks
        body = json.dumps({"ok": True, "on": on, "saved_at": SELECTION.get("saved_at"),
                           "stacks": SELECTION.get("stacks") or [],
                           "settings": SELECTION.get("settings")}).encode()
        self._send(200, body, "application/json", {"Cache-Control": "no-store"}, "saved %d on" % on)

    def _free(self, sub, query):
        refresh_all()
        if sub == "/healthz":
            return self._plain(200, "ok")
        if sub == "/pick/":
            self.send_response(308)
            self.send_header("Location", FREE + "/pick")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return self._log(308)
        if sub == "/pick" or sub.startswith("/pick/"):
            if not self._pick_allowed():
                return self._plain(403, "forbidden")
            if sub == "/pick/api/state":
                wait_loaded(PROVIDERS)
                body = json.dumps(pick_state(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                return self._send(200, body, "application/json; charset=utf-8", {"Cache-Control": "no-store"},
                                  "state")
            if sub == "/pick/api/resolution/check":
                body = json.dumps(res_progress()).encode()
                return self._send(200, body, "application/json", {"Cache-Control": "no-store"}, "res progress")
            if sub == "/pick/api/reckey":
                if self.headers.get("X-Mofin-Pick") != "1":
                    return self._plain(400, "bad request")
                try:
                    with open(os.path.join(DATA_DIR, "rec.key"), "rb") as f:
                        key = f.read().strip()
                except OSError:
                    return self._plain(404, "no key")
                return self._send(200, key, "text/plain; charset=utf-8",
                                  {"Cache-Control": "no-store"}, "reckey")
            if sub == "/pick":
                return self._send(200, PICK_HTML, "text/html; charset=utf-8",
                                  {"Cache-Control": "no-store", "X-Frame-Options": "DENY"}, "pick")
            return self._plain(404, "not found")
        if sub == "/report/list":
            if not self._pick_allowed():
                return self._plain(403, "forbidden")
            with REPORT_LOCK:
                body = json.dumps({"reports": REPORTS}, ensure_ascii=False, sort_keys=True).encode("utf-8")
            return self._send(200, body, "application/json; charset=utf-8",
                              {"Cache-Control": "no-store"}, "report list")
        if sub in ("/report", "/remove", "/resolution"):
            return self._plain(405, "use POST", {"Allow": "POST, OPTIONS"})
        if sub == "/playlist.m3u":
            wait_loaded(PROVIDERS)
            body, n = build_playlist(self._base())
            return self._send(200, body, "audio/x-mpegurl; charset=utf-8",
                              {"Cache-Control": "public, max-age=300", "Access-Control-Allow-Origin": "*",
                               "X-Channels": str(n)}, "playlist %d" % n)
        if sub == "/guide.xml":
            wait_loaded(PROVIDERS)
            if not any(p.channels for p in PROVIDERS):
                return self._plain(503, "guide not loaded yet", {"Retry-After": "30"})
            return self._xml(free_guide(), "guide")
        if sub == "/status.json":
            with STATE_LOCK:
                doc = {p.key: {"channels": len(p.channels), "guide_channels": len(p.guide_ids),
                               "programmes": sum(len(v) for v in p.progs.values()),
                               "matched": len(set(p.channels) & p.guide_ids), "error": p.error,
                               "fresh_age_s": int(time.time() - p.fresh_at) if p.fresh_at else None}
                       for p in PROVIDERS}
            doc["selected"] = sum(1 for v in SELECTION.get("channels", {}).values() if v.get("on"))
            doc["stacks"] = len(SELECTION.get("stacks") or [])
            return self._send(200, json.dumps(doc, indent=1).encode(), "application/json",
                              {"Cache-Control": "no-store"}, "status")
        m = re.match(r"^/s/([A-Za-z0-9_.%-]{3,160})\.m3u8$", sub)
        if m and urllib.parse.unquote(m.group(1)).startswith("stack-"):
            st = stack_index()[0].get(urllib.parse.unquote(m.group(1)))
            if st is None:
                return self._plain(404, "unknown channel")
            wait_loaded(PROVIDERS)
            rec = urllib.parse.parse_qs(query).get("rec", [""])[0] in ("1", "true")
            return self._stack(st, rec)
        if m:
            p, cid = split_id(urllib.parse.unquote(m.group(1)))
            if p is None:
                return self._plain(404, "unknown channel")
            wait_loaded([p])
            url = p.start_url(cid)
            if not url:
                return self._plain(404, "unknown channel")
            if not host_matches(urllib.parse.urlsplit(url).hostname, p.start_hosts):
                return self._plain(403, "forbidden start host")
            return self._proxy(url, True)
        if sub == "/r":
            q = urllib.parse.parse_qs(query)
            url = verify(q.get("u", [""])[0], q.get("s", [""])[0])
            if url is None:
                return self._plain(403, "bad signature")
            return self._proxy(url, False)
        return self._plain(404, "not found")

    def _stack(self, st, rec):
        """Plays the first member whose start playlist loads; captions etc. pass through untouched."""
        tried = []
        headers = {"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "identity"}
        for full in stack_order(st, rec):
            got = member_channel(full)
            if got is None:
                tried.append("%s gone" % full)
                continue
            p, cid, _ = got
            url = p.start_url(cid)
            if not url or not host_matches(urllib.parse.urlsplit(url).hostname, p.start_hosts):
                tried.append("%s no url" % full)
                continue
            try:
                public_target(url)
                with open_upstream(FREE_OPENER, url, headers, STACK_TIMEOUT) as resp:
                    final = strip_plex_token(resp.geturl())
                    raw = resp.read(MAX_PLAYLIST + 1)
            except urllib.error.HTTPError as e:
                e.close()
                tried.append("%s upstream %d" % (full, e.code))
                continue
            except Exception as e:
                tried.append("%s %s" % (full, type(e).__name__))
                continue
            text = raw.decode("utf-8", "replace").lstrip("\ufeff")
            if (len(raw) > MAX_PLAYLIST or not text.lstrip().startswith("#EXTM3U")
                    or not ("#EXTINF" in text or "#EXT-X-STREAM-INF" in text)):
                tried.append("%s bad playlist" % full)
                continue
            body = redact_plex(rewrite_playlist(text, final, signed_path)).encode("utf-8")
            return self._send(200, body, "application/vnd.apple.mpegurl",
                              {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*",
                               "X-Mofin-Member": full},
                              "stack %s%s -> %s%s" % (st["id"], " rec" if rec else "", full,
                                                     (" after " + "; ".join(tried)) if tried else ""))
        self._send(502, b"no stack member is playing\n", "text/plain; charset=utf-8",
                   {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"},
                   "stack %s failed: %s" % (st["id"], "; ".join(tried)))

    def _xml(self, built, note):
        common = {"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=300",
                  "Vary": "Accept-Encoding", "ETag": built["etag"],
                  "X-Guide-Channels": str(built["channels"]), "X-Guide-Programmes": str(built["programmes"])}
        if self.headers.get("If-None-Match") == built["etag"]:
            self.send_response(304)
            for k, v in common.items():
                self.send_header(k, v)
            self.end_headers()
            return self._log(304, note)
        gz = accepts_gzip(self.headers.get("Accept-Encoding"))
        if gz:
            common["Content-Encoding"] = "gzip"
        body = built["gz"] if gz else built["body"]
        self._send(200, body, "application/xml; charset=utf-8", common,
                   "%s %d bytes%s" % (note, len(body), " gzip" if gz else ""))

    def _proxy(self, url, force_playlist, legacy=False):
        if legacy:
            if not legacy_host_allowed(url):
                return self._plain(403, "forbidden host %s" % (urllib.parse.urlsplit(url).hostname or "?"))
            opener, proxify = LEGACY_OPENER, legacy_proxify
        else:
            try:
                public_target(url)
            except Forbidden as e:
                return self._plain(403, "forbidden target (%s)" % e)
            opener, proxify = FREE_OPENER, signed_path
        headers = {"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "identity"}
        rng = self.headers.get("Range")
        if rng and not force_playlist:
            headers["Range"] = rng
        try:
            resp = open_upstream(opener, url, headers, TIMEOUT)
        except Forbidden as e:
            return self._plain(403, "forbidden redirect (%s)" % e)
        except urllib.error.HTTPError as e:
            status = e.code
            e.close()
            return self._plain(status if 400 <= status < 600 else 502, "upstream %d" % status)
        except Exception as e:
            return self._plain(502, "upstream error %s" % type(e).__name__)
        with resp:
            final = strip_plex_token(resp.geturl())
            ctype = resp.headers.get("Content-Type", "")
            if force_playlist or looks_like_playlist(final, ctype):
                return self._send_playlist(resp, final, proxify)
            return self._stream(resp, final)

    def _send_playlist(self, resp, final, proxify):
        raw = resp.read(MAX_PLAYLIST + 1)
        if len(raw) > MAX_PLAYLIST:
            return self._plain(502, "playlist too large")
        text = raw.decode("utf-8", "replace").lstrip("\ufeff")
        if not text.lstrip().startswith("#EXTM3U"):
            return self._plain(502, "upstream did not return a playlist")
        body = redact_plex(rewrite_playlist(text, final, proxify)).encode("utf-8")
        self._send(200, body, "application/vnd.apple.mpegurl",
                   {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"},
                   "playlist %s" % urllib.parse.urlsplit(final).hostname)

    def _stream(self, resp, final):
        self.send_response(resp.status)
        self.send_header("Content-Type", content_type_for(final, resp.headers.get("Content-Type")))
        self.send_header("Access-Control-Allow-Origin", "*")
        for name in PASS_HEADERS:
            value = resp.headers.get(name)
            if value:
                self.send_header(name, value)
        if not resp.headers.get("Accept-Ranges"):
            self.send_header("Accept-Ranges", "bytes")
        cache = resp.headers.get("Cache-Control")
        if cache:
            self.send_header("Cache-Control", cache)
        chunked = resp.headers.get("Content-Length") is None
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        if self.command == "HEAD":
            return self._log(resp.status, "head")
        sent = 0
        try:
            while True:
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk) if chunked else chunk)
                sent += len(chunk)
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        self._log(resp.status, "%d bytes %s" % (sent, urllib.parse.urlsplit(final).hostname))


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# --- TMDB guide enrichment -------------------------------------------------------
# Optional. TMDB_API_KEY comes only from the environment. Empty means the guide
# is served exactly as slimmed. A confident title match fills gaps; it never
# replaces a good title, description, or icon. Lookups run after the guide is
# already stored, then the programme map is swapped. The key is never logged,
# never written into the guide, and never stored in the cache.
TMDB_TTL = 24 * 3600
TMDB_CACHE_MAX = 2000
TMDB_CACHE_BYTES = 2 * 1024 * 1024
TMDB_MAX_INFLIGHT = 2
TMDB_MIN_INTERVAL = 0.25
TMDB_FAIL_TTL = 900
DESC_FILL_BELOW = 40
TMDB_CAST_MAX = 4
GUIDE_TITLE_CONFIDENT = 0.88
_TMDB_MISSING = object()
_TMDB_LOGGED = set()
TMDB_FETCH = None  # tests: (path, query_without_key) -> dict | None
TMDB_CACHE = None
TMDB_CACHE_LOCK = threading.Lock()

_BROADCAST_PREFIX = re.compile(r"^(?:new|live|repeat|premiere|encore)\s*:\s*", re.I)
_QUALITY_PAREN = re.compile(r"\((?:hd|sd|uhd|hdr|4k|2160p|1080p|720p|480p|hdtv)\)", re.I)
_QUALITY_WORD = re.compile(r"\b(?:hd|sd|uhd|hdr|hdtv)\b", re.I)
_SE_COMPACT = re.compile(r"\bS\d{1,2}\s*[:x.]?\s*E\d{1,3}\b", re.I)
_SE_CROSS = re.compile(r"\b\d{1,2}\s*x\s*\d{1,3}\b")
_SE_WORDS = re.compile(r"\bseason\s+\d{1,2}\s+episode\s+\d{1,3}\b", re.I)
_YEAR_PAREN = re.compile(r"\((?:19|20)\d{2}\)")
_APOSTROPHE = re.compile(r"['\u2019]")
_NON_ALNUM = re.compile(r"[^A-Za-z0-9]+")
_WS = re.compile(r"\s+")
_YEAR_EXTRACT = re.compile(r"\(((?:19|20)\d{2})\)")
_SE_PARSE = re.compile(r"\bS(\d{1,2})\s*[:x.]?\s*E(\d{1,3})\b", re.I)
_CROSS_PARSE = re.compile(r"\b(\d{1,2})\s*x\s*(\d{1,3})\b")
_WORDS_PARSE = re.compile(r"\bseason\s+(\d{1,2})\s+episode\s+(\d{1,3})\b", re.I)
_OK_IMAGE = re.compile(r"^https://image\.tmdb\.org/t/p/(?:w185|w300|w342)/[A-Za-z0-9_./-]+$")
_DROP_TOKENS = {"the", "a", "an"}
_DESC_PLACEHOLDERS = {
    "description unavailable", "no description", "no description available",
    "no information", "no information available", "not available", "n/a", "na",
    "none", "tbd", "tba", "unavailable", "unknown",
}


def tmdb_key():
    """The TMDB v3 key, or "" when enrichment must stay off. Never log this."""
    return (os.environ.get("TMDB_API_KEY") or "").strip()


def _tmdb_log_once(kind):
    if kind in _TMDB_LOGGED:
        return
    _TMDB_LOGGED.add(kind)
    log("tmdb " + kind)


class _TmdbNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _TmdbGate:
    """At most two TMDB calls at once, and no more than one start per 0.25s."""

    def __init__(self):
        self.sem = threading.BoundedSemaphore(TMDB_MAX_INFLIGHT)
        self.lock = threading.Lock()
        self.next_at = 0.0

    def acquire(self):
        self.sem.acquire()
        with self.lock:
            wait = self.next_at - time.time()
            self.next_at = max(time.time(), self.next_at) + TMDB_MIN_INTERVAL
        if wait > 0:
            time.sleep(wait)

    def release(self):
        self.sem.release()


TMDB_GATE = _TmdbGate()
TMDB_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _TmdbNoRedirect())


def clean_guide_title(raw):
    """Broadcast tags and episode suffixes off. The show's case stays."""
    text = (raw or "").strip()
    if not text:
        return ""
    text = _BROADCAST_PREFIX.sub("", text, count=1)
    text = _QUALITY_PAREN.sub(" ", text)
    text = _QUALITY_WORD.sub(" ", text)
    text = _SE_COMPACT.sub(" ", text)
    text = _SE_CROSS.sub(" ", text)
    text = _SE_WORDS.sub(" ", text)
    text = _YEAR_PAREN.sub(" ", text)
    text = _APOSTROPHE.sub("", text)
    text = _NON_ALNUM.sub(" ", text)
    return _WS.sub(" ", text).strip()


def normalize_guide_title(raw):
    return clean_guide_title(raw).lower()


def extract_guide_year(raw):
    """`(1999)` only. A bare year can be the title itself."""
    match = _YEAR_EXTRACT.search(raw or "")
    if not match:
        return None
    return int(match.group(1))


def parse_season_episode(raw):
    """`S6E19`, `S06 E19`, `6x19`, `Season 6 Episode 19` -> (season, episode)."""
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    match = _SE_PARSE.search(text)
    if match:
        return int(match.group(1)), int(match.group(2))
    match = _CROSS_PARSE.search(text)
    if match:
        return int(match.group(1)), int(match.group(2))
    match = _WORDS_PARSE.search(text)
    if match:
        return int(match.group(1)), int(match.group(2))
    return None


def parse_episode_num(raw, system=""):
    """XMLTV episode-num. xmltv_ns is zero-based (`5.18.` is season 6 episode 19)."""
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    kind = (system or "").lower()
    if kind == "xmltv_ns" or (not kind and "." in text):
        parts = text.split(".")

        def one_based(part):
            part = part.strip()
            if not part:
                return None
            try:
                value = int(part)
            except ValueError:
                return None
            if value < 0:
                return None
            return value + 1

        season = one_based(parts[0]) if parts else None
        episode = one_based(parts[1]) if len(parts) > 1 else None
        if season is None and episode is None:
            return None
        return season, episode
    return parse_season_episode(text)


def _significant(normalized):
    tokens = [tok for tok in normalized.split(" ") if tok and tok not in _DROP_TOKENS]
    if tokens:
        return tokens
    return [tok for tok in normalized.split(" ") if tok]


def _same_tokens(left, right):
    return _significant(left) == _significant(right) and bool(_significant(left))


def _dice(left, right):
    if len(left) < 2 or len(right) < 2:
        return 0.0
    counts = {}
    for i in range(len(left) - 1):
        pair = left[i:i + 2]
        counts[pair] = counts.get(pair, 0) + 1
    overlap = 0
    for i in range(len(right) - 1):
        pair = right[i:i + 2]
        have = counts.get(pair, 0)
        if have:
            counts[pair] = have - 1
            overlap += 1
    return (2.0 * overlap) / ((len(left) - 1) + (len(right) - 1))


def title_match_score(query, candidate):
    left = normalize_guide_title(query)
    right = normalize_guide_title(candidate)
    if not left or not right:
        return 0.0
    if left == right or _same_tokens(left, right):
        return 1.0
    return _dice(left, right)


def _year_ok(query_year, candidate_year):
    if query_year is None or candidate_year is None:
        return True
    return abs(query_year - candidate_year) <= 1


def titles_confidently_match(query, candidate, query_year=None, candidate_year=None):
    """True only when both names are the same show. A spin-off or the wrong year is not."""
    left = normalize_guide_title(query)
    right = normalize_guide_title(candidate)
    if not left or not right:
        return False
    if not _year_ok(query_year, candidate_year):
        return False
    if left == right or _same_tokens(left, right):
        return True
    left_tokens = _significant(left)
    right_tokens = _significant(right)
    if not left_tokens or not right_tokens:
        return False
    if left_tokens[0] != right_tokens[0]:
        return False
    if len(right_tokens) > len(left_tokens):
        return False
    return title_match_score(query, candidate) >= GUIDE_TITLE_CONFIDENT


def pick_guide_match(query, candidates):
    """TV wins. A known season and episode never accepts a movie.
    Two different shows at the same score is a miss, so the wrong poster is not used."""
    needle = query.get("search") or ""
    if not needle:
        return None
    has_episode = query.get("season") is not None and query.get("episode") is not None
    groups = {"tv": [], "movie": []}
    best = {"tv": -1.0, "movie": -1.0}
    for cand in candidates or []:
        kind = cand.get("media")
        if kind not in ("tv", "movie"):
            continue
        if has_episode and kind != "tv":
            continue
        if not titles_confidently_match(needle, cand.get("title") or "",
                                        query.get("year"), cand.get("year")):
            continue
        score = title_match_score(needle, cand.get("title") or "")
        if score > best[kind]:
            best[kind] = score
            groups[kind] = [cand]
        elif score == best[kind]:
            groups[kind].append(cand)
    for kind in ("tv", "movie"):
        group = groups[kind]
        if not group:
            continue
        if len({c.get("id") for c in group}) == 1:
            return group[0]
        return None
    return None


def guide_cache_key(query):
    """Cleaned title, plus season and episode when either is known."""
    title = normalize_guide_title(query.get("title") or "")
    if not title:
        return ""
    season, episode = query.get("season"), query.get("episode")
    if season is None and episode is None:
        key = title
    else:
        key = "%s|%s|%s" % (title, "" if season is None else int(season),
                            "" if episode is None else int(episode))
    return "" if len(key) > 300 else key


def _attrs(raw):
    return {k.lower(): (a if a else b) for k, a, b in ATTR_RE.findall(raw or b"")}


def _year_from_xml_date(raw):
    if not raw or raw in JUNK_DATES or not DATE_OK.fullmatch(raw):
        return None
    try:
        year = int(raw[:4])
    except ValueError:
        return None
    if year < 1880 or year > 2100:
        return None
    return year


def programme_query(inner):
    """Fields the matcher and the gap filler both need. Title text is kept as-is."""
    title = subtitle = desc = date = ""
    categories = []
    icon = credits = star = False
    ep_ns = ep_other = None
    for match in CHILD_RE.finditer(inner or b""):
        tag = match.group(1).lower()
        if tag == b"title" and not title:
            title = xml_text(match.group(4))
        elif tag == b"sub-title" and not subtitle:
            subtitle = xml_text(match.group(4))
        elif tag == b"desc" and not desc:
            desc = xml_text(match.group(4))
        elif tag == b"category":
            text = xml_text(match.group(4))
            if text:
                categories.append(text)
        elif tag == b"date" and not date:
            raw = xml_text(match.group(4))
            if raw not in JUNK_DATES and DATE_OK.fullmatch(raw):
                date = raw
        elif tag == b"icon" and not icon:
            src = _attrs(match.group(2)).get(b"src", b"").strip()
            if src:
                icon = True
        elif tag == b"credits":
            if xml_text(match.group(4)):
                credits = True
        elif tag == b"star-rating":
            star = True
        elif tag == b"episode-num" and not DROP_EPISODE.search(match.group(2) or b""):
            system = _attrs(match.group(2)).get(b"system", b"").decode("utf-8", "replace")
            parsed = parse_episode_num(xml_text(match.group(4)), system)
            if not parsed:
                continue
            if system.lower() == "xmltv_ns":
                ep_ns = parsed
            elif ep_other is None:
                ep_other = parsed
    chosen = ep_ns or ep_other
    season = chosen[0] if chosen else None
    episode = chosen[1] if chosen else None
    from_title = parse_season_episode(title)
    if from_title:
        if season is None:
            season = from_title[0]
        if episode is None:
            episode = from_title[1]
    year = _year_from_xml_date(date) if date else None
    if year is None:
        year = extract_guide_year(title)
    return {"title": title, "search": clean_guide_title(title), "subtitle": subtitle,
            "desc": desc, "categories": categories, "date": date, "year": year, "icon": icon,
            "credits": credits, "star": star, "season": season, "episode": episode}


def _desc_is_thin(text):
    raw = _WS.sub(" ", text or "").strip()
    if not raw or raw.casefold() in _DESC_PLACEHOLDERS:
        return True
    return len(raw) < DESC_FILL_BELOW


def programme_gaps(info):
    gaps = []
    if not info["icon"]:
        gaps.append("icon")
    if _desc_is_thin(info["desc"]):
        gaps.append("desc")
    if not info["categories"]:
        gaps.append("category")
    if not info["date"]:
        gaps.append("date")
    has_episode = info["season"] is not None and info["episode"] is not None
    if has_episode and not info["subtitle"]:
        gaps.append("subtitle")
    if not info["credits"]:
        gaps.append("credits")
    if not info["star"]:
        gaps.append("star")
    return gaps


def _scrub_text(text, key):
    if not isinstance(text, str):
        return ""
    if key and len(key) >= 16 and key in text:
        return ""
    return text.strip()


def _scrub_hit(hit, key):
    if not isinstance(hit, dict):
        return None

    def scrub(value, limit):
        return _scrub_text(value if isinstance(value, str) else "", key)[:limit]

    genres, cast = [], []
    for name in hit.get("genres") or []:
        name = scrub(name, 40)
        if name:
            genres.append(name)
        if len(genres) == 3:
            break
    for name in hit.get("cast") or []:
        name = scrub(name, 80)
        if name and name not in cast:
            cast.append(name)
        if len(cast) == TMDB_CAST_MAX:
            break
    poster, still = scrub(hit.get("poster") or "", 200), scrub(hit.get("still") or "", 200)
    if not _OK_IMAGE.match(poster):
        poster = ""
    if not _OK_IMAGE.match(still):
        still = ""
    year = hit.get("year")
    if isinstance(year, bool) or not isinstance(year, int) or not 1880 <= year <= 2100:
        year = None
    rating = hit.get("rating")
    if isinstance(rating, bool) or not isinstance(rating, (int, float)) or rating <= 0:
        rating = None
    else:
        rating = float(rating)
    return {"title": scrub(hit.get("title") or "", 200), "year": year, "rating": rating,
            "genres": genres, "overview": scrub(hit.get("overview") or "", DESC_MAX + 8),
            "cast": cast, "poster": poster, "still": still,
            "episode": scrub(hit.get("episode") or "", 200)}


def _desc_worth_replacing(existing, new):
    new_raw = _WS.sub(" ", new or "").strip()
    if not new_raw:
        return False
    old = _WS.sub(" ", existing or "").strip()
    if not old or old.casefold() in _DESC_PLACEHOLDERS:
        return True
    return len(old) < DESC_FILL_BELOW and len(new_raw) > len(old)


def _fit_desc(text):
    raw = _WS.sub(" ", text or "").strip()
    if not raw:
        return b""
    return short_desc(xml_escape(raw).encode("utf-8"))


def _without_tag(inner, drop):
    return b"".join(match.group(0).strip() for match in CHILD_RE.finditer(inner)
                    if match.group(1).lower() != drop)


def apply_guide_hit(inner, hit, key=""):
    """Fill gaps only. A good title, description, or icon is left alone."""
    info = programme_query(inner)
    gaps = programme_gaps(info)
    if not gaps or not hit:
        return inner
    hit = _scrub_hit(hit, key)
    if not hit:
        return inner
    extra = []
    body = inner
    if "icon" in gaps:
        image = hit["still"] or hit["poster"]
        if image:
            extra.append(b"<icon src=%s/>" % quoteattr(image).encode("utf-8"))
    if "desc" in gaps and _desc_worth_replacing(info["desc"], hit["overview"]):
        fitted = _fit_desc(hit["overview"])
        if fitted:
            body = _without_tag(body, b"desc")
            extra.append(b"<desc>" + fitted + b"</desc>")
    if "category" in gaps:
        for name in hit["genres"]:
            extra.append(b"<category>" + xml_escape(name).encode("utf-8") + b"</category>")
    if "date" in gaps and isinstance(hit["year"], int):
        raw = "%04d" % hit["year"]
        if raw not in JUNK_DATES and DATE_OK.fullmatch(raw):
            extra.append(b"<date>%s</date>" % raw.encode("ascii"))
    if "subtitle" in gaps:
        name = hit["episode"]
        if name and name.casefold() != (info["title"] or "").casefold():
            extra.append(b"<sub-title>" + xml_escape(name).encode("utf-8") + b"</sub-title>")
    if "credits" in gaps and hit["cast"]:
        actors = b"".join(b"<actor>" + xml_escape(name).encode("utf-8") + b"</actor>"
                          for name in hit["cast"])
        extra.append(b"<credits>" + actors + b"</credits>")
    if "star" in gaps and hit["rating"]:
        extra.append(b"<star-rating><value>%.1f/10</value></star-rating>" % hit["rating"])
    if not extra:
        return inner
    return body + b"".join(extra)


def _as_int(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _year_from_api(raw):
    text = str(raw or "")
    if len(text) < 4:
        return None
    try:
        year = int(text[:4])
    except ValueError:
        return None
    if year < 1880 or year > 2100:
        return None
    return year


def _plain_overview(raw):
    text = _WS.sub(" ", str(raw or "")).strip()
    if len(text) <= DESC_MAX:
        return text
    cut = text.rfind(" ", 0, DESC_MAX)
    end = DESC_MAX if cut < 40 else cut
    return text[:end].rstrip() + "\u2026"


def _api_cast(credits):
    if not isinstance(credits, dict):
        return []
    people = credits.get("cast")
    if not isinstance(people, list):
        return []
    rows = []
    for entry in people:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        order = _as_int(entry.get("order"))
        rows.append((999 if order is None else order, name))
    rows.sort(key=lambda row: row[0])
    out = []
    for _order, name in rows:
        if name not in out:
            out.append(name)
        if len(out) == TMDB_CAST_MAX:
            break
    return out


def _api_genres(raw):
    if not isinstance(raw, list):
        return []
    names = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        names.append(name)
        if len(names) == 3:
            break
    return names


def _api_rating(raw):
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
    else:
        try:
            value = float(str(raw))
        except ValueError:
            return None
    if value <= 0:
        return None
    return value


def _tmdb_image(path, width):
    """Small TMDB image URL only. Episode stills are w300; posters are w342
    (w185 is the other small poster size). Never original, w780, or w1280."""
    if width not in ("w185", "w300", "w342"):
        return ""
    text = str(path or "").strip()
    if not text or text == "null" or ".." in text or "://" in text:
        return ""
    if not text.startswith("/"):
        text = "/" + text
    url = "https://image.tmdb.org/t/p/%s%s" % (width, text)
    return url if _OK_IMAGE.match(url) else ""


def tmdb_call(path, query, key):
    fetch = TMDB_FETCH
    if fetch is not None:
        data = fetch(path, dict(query))
        return data if isinstance(data, dict) else None
    return tmdb_http(path, query, key)


def tmdb_http(path, query, key):
    """GET api.themoviedb.org. The key is a query param and is never logged."""
    if not isinstance(path, str) or not path.startswith("/3/") or ".." in path or not key:
        return None
    safe = []
    for name, value in query.items():
        if name == "api_key" or not isinstance(name, str):
            continue
        safe.append((name, "" if value is None else str(value)))
    safe.append(("api_key", key))
    url = "https://api.themoviedb.org" + path + "?" + urllib.parse.urlencode(safe)
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": SRC_UA})
    TMDB_GATE.acquire()
    try:
        try:
            resp = TMDB_OPENER.open(req, timeout=8)
        except urllib.error.HTTPError as err:
            code = getattr(err, "code", "?")
            try:
                err.close()
            except Exception:
                pass
            _tmdb_log_once("%s HTTP %s" % (path, code))
            return None
        except Exception as err:
            _tmdb_log_once("%s %s" % (path, type(err).__name__))
            return None
        try:
            status = resp.getcode()
            raw = resp.read(262144)
        finally:
            resp.close()
        if status != 200 or not raw:
            _tmdb_log_once("%s HTTP %s" % (path, status))
            return None
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            _tmdb_log_once("%s bad json" % path)
            return None
        return data if isinstance(data, dict) else None
    finally:
        TMDB_GATE.release()


def tmdb_search(query, key):
    data = tmdb_call("/3/search/multi", {
        "query": (query.get("search") or "")[:100],
        "include_adult": "false",
        "language": "en-US",
    }, key)
    if data is None:
        return None
    results = data.get("results")
    if not isinstance(results, list):
        return []
    found = []
    for raw in results:
        if not isinstance(raw, dict):
            continue
        kind = raw.get("media_type")
        if kind not in ("tv", "movie"):
            continue
        cid = _as_int(raw.get("id"))
        if cid is None:
            continue
        if kind == "tv":
            title = raw.get("name") or raw.get("original_name") or ""
        else:
            title = raw.get("title") or raw.get("original_title") or ""
        title = str(title).strip()
        if not title:
            continue
        found.append({"id": cid, "media": kind, "title": title,
                      "year": _year_from_api(raw.get("first_air_date") or raw.get("release_date"))})
    return found


def tmdb_details(picked, key):
    path = "/3/%s/%d" % ("tv" if picked["media"] == "tv" else "movie", picked["id"])
    return tmdb_call(path, {"append_to_response": "credits", "language": "en-US"}, key)


def tmdb_episode(picked, season, episode, key):
    path = "/3/tv/%d/season/%d/episode/%d" % (picked["id"], season, episode)
    return tmdb_call(path, {"append_to_response": "credits", "language": "en-US"}, key)


class TmdbCache:
    """24-hour disk cache of hits and confident misses. Bounded. URLs only."""

    def __init__(self, path, now=None, ttl=TMDB_TTL, max_items=TMDB_CACHE_MAX):
        self.path = path
        self.now = now or time.time
        self.ttl = ttl
        self.max_items = max_items
        self.items = {}
        self.lock = threading.Lock()
        self.dirty = 0
        self.flight = {}
        self.flight_lock = threading.Lock()
        if path:
            self.load()

    def load(self):
        try:
            if os.path.getsize(self.path) > TMDB_CACHE_BYTES:
                _tmdb_log_once("cache too large, ignoring")
                return
        except OSError:
            return
        doc = load_json(self.path, None)
        if not isinstance(doc, dict) or doc.get("v") != 1 or not isinstance(doc.get("items"), dict):
            return
        now = self.now()
        kept = {}
        for key, slot in doc["items"].items():
            if not isinstance(key, str) or len(key) > 300 or not isinstance(slot, dict):
                continue
            at = slot.get("at")
            if not isinstance(at, (int, float)) or now - float(at) >= self.ttl:
                continue
            hit = slot.get("hit")
            if hit is not None and not isinstance(hit, dict):
                continue
            kept[key] = {"at": float(at), "hit": None if hit is None else _scrub_hit(hit, "")}
        self.items = kept
        self._bound_locked()

    def get(self, key):
        with self.lock:
            slot = self.items.get(key)
            if slot is None:
                return _TMDB_MISSING
            if self.now() - slot["at"] >= self.ttl:
                self.items.pop(key, None)
                self.dirty += 1
                return _TMDB_MISSING
            return slot["hit"]

    def put(self, key, hit):
        if not key:
            return
        with self.lock:
            cleaned = None if hit is None else _scrub_hit(hit, "")
            self.items[key] = {"at": self.now(), "hit": cleaned}
            self._bound_locked()
            self.dirty += 1
            if self.dirty >= 25:
                self._save_locked()

    def save(self):
        with self.lock:
            if self.dirty:
                self._save_locked()

    def _bound_locked(self):
        extra = len(self.items) - self.max_items
        if extra <= 0:
            return
        oldest = sorted(self.items.items(), key=lambda kv: kv[1].get("at", 0))[:extra]
        for key, _slot in oldest:
            self.items.pop(key, None)

    def _save_locked(self):
        if not self.path:
            self.dirty = 0
            return
        try:
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            atomic_write_json(self.path, {"v": 1, "items": self.items})
            self.dirty = 0
        except OSError:
            pass


def tmdb_cache():
    global TMDB_CACHE
    path = os.path.join(os.environ.get("DATA_DIR") or DATA_DIR, "tmdb-cache.json")
    with TMDB_CACHE_LOCK:
        if TMDB_CACHE is None or TMDB_CACHE.path != path:
            TMDB_CACHE = TmdbCache(path)
        return TMDB_CACHE


class TmdbClient:
    def __init__(self, key, cache=None):
        self.key = (key or "").strip()
        self.cache = cache if cache is not None else tmdb_cache()
        self.filled = 0
        self._fail = {}
        self._search_mem = {}
        self._detail_mem = {}

    def enrich_programmes(self, plist):
        if not plist or len(plist) == 0 or not self.key:
            return plist
        items = []
        changed = False
        for start, stop, elem in plist.pieces():
            new_elem = self.enrich_element(elem)
            if new_elem != elem:
                changed = True
                self.filled += 1
            items.append((start, stop, new_elem))
        if not changed:
            return plist
        return Programmes(items)

    def enrich_element(self, elem):
        if not self.key:
            return elem
        gt = elem.find(b">")
        end = elem.rfind(b"</programme>")
        if gt < 0 or end < gt:
            return elem
        inner = elem[gt + 1:end]
        info = programme_query(inner)
        if not info["search"] or not programme_gaps(info):
            return elem
        hit = self.lookup(info)
        if not hit:
            return elem
        new_inner = apply_guide_hit(inner, hit, self.key)
        if new_inner == inner:
            return elem
        return elem[:gt + 1] + new_inner + elem[end:]

    def lookup(self, query):
        ckey = guide_cache_key(query)
        if not ckey or not self.key:
            return None
        cached = self.cache.get(ckey)
        if cached is not _TMDB_MISSING:
            return cached
        if time.time() - self._fail.get(ckey, 0) < TMDB_FAIL_TTL:
            return None
        with self.cache.flight_lock:
            event = self.cache.flight.get(ckey)
            if event is None:
                event = threading.Event()
                self.cache.flight[ckey] = event
                owner = True
            else:
                owner = False
        if not owner:
            event.wait(60)
            cached = self.cache.get(ckey)
            return None if cached is _TMDB_MISSING else cached
        try:
            status, hit = self._resolve(query)
            if status == "hit" and hit:
                self.cache.put(ckey, _scrub_hit(hit, self.key))
                stored = self.cache.get(ckey)
                return None if stored is _TMDB_MISSING else stored
            if status == "miss":
                self.cache.put(ckey, None)
                return None
            self._fail[ckey] = time.time()
            return None
        except Exception:
            # The message can contain the request URL. Log only the type, elsewhere.
            self._fail[ckey] = time.time()
            return None
        finally:
            with self.cache.flight_lock:
                self.cache.flight.pop(ckey, None)
            event.set()

    def _resolve(self, query):
        title_key = normalize_guide_title(query.get("title") or "")
        if title_key in self._search_mem:
            found = self._search_mem[title_key]
        else:
            found = tmdb_search(query, self.key)
            self._search_mem[title_key] = found
        if found is None:
            return "fail", None
        picked = pick_guide_match(query, found)
        if picked is None:
            return "miss", None
        dkey = (picked["media"], picked["id"])
        if dkey in self._detail_mem:
            details = self._detail_mem[dkey]
        else:
            details = tmdb_details(picked, self.key)
            self._detail_mem[dkey] = details if isinstance(details, dict) else None
            details = self._detail_mem[dkey]
        if not isinstance(details, dict):
            return "fail", None
        if picked["media"] == "tv":
            title = str(details.get("name") or picked["title"])
        else:
            title = str(details.get("title") or picked["title"])
        year = _year_from_api(details.get("first_air_date") or details.get("release_date")) or picked.get("year")
        if not titles_confidently_match(query.get("search") or "", title, query.get("year"), year):
            return "fail", None
        overview = _plain_overview(details.get("overview"))
        cast = _api_cast(details.get("credits"))
        poster = _tmdb_image(details.get("poster_path"), "w342")
        episode_name = ""
        still = ""
        has_episode = query.get("season") is not None and query.get("episode") is not None
        if picked["media"] == "tv" and has_episode:
            episode = None
            try:
                episode = tmdb_episode(picked, query["season"], query["episode"], self.key)
            except Exception:
                episode = None
            if isinstance(episode, dict):
                episode_name = str(episode.get("name") or "").strip()
                episode_overview = _plain_overview(episode.get("overview"))
                if episode_overview:
                    overview = episode_overview
                still = _tmdb_image(episode.get("still_path"), "w300")
                episode_cast = _api_cast(episode.get("credits"))
                if episode_cast:
                    cast = episode_cast
        return "hit", {"title": title, "year": year, "rating": _api_rating(details.get("vote_average")),
                       "genres": _api_genres(details.get("genres")), "overview": overview, "cast": cast,
                       "poster": poster, "still": still, "episode": episode_name}


def tmdb_enrich_provider(provider):
    """Fill the stored programmes, then swap the map. Safe to run off the request path."""
    key = tmdb_key()
    if not key:
        return
    try:
        with STATE_LOCK:
            snapshot = provider.progs
        if not snapshot:
            return
        client = TmdbClient(key)
        new_map = {}
        changed = False
        for ch, plist in list(snapshot.items()):
            with STATE_LOCK:
                if provider.progs is not snapshot:
                    client.cache.save()
                    return
            updated = client.enrich_programmes(plist)
            if updated is not plist:
                changed = True
            new_map[ch] = updated
        client.cache.save()
        if not changed:
            return
        with STATE_LOCK:
            if provider.progs is not snapshot:
                return
            provider.progs = new_map
            provider.version += 1
        log("%s tmdb guide enriched %d programmes" % (provider.key, client.filled))
    except Exception as err:
        log("tmdb enrich %s failed: %s" % (provider.key, type(err).__name__))


def schedule_tmdb_enrich(provider):
    """Background enrich. /guide.xml does not wait. None when no key is set."""
    if not tmdb_key():
        return None
    thread = threading.Thread(target=tmdb_enrich_provider, args=(provider,), daemon=True,
                              name="tmdb-%s" % provider.key)
    thread.start()
    provider._tmdb_thread = thread
    return thread


def main():
    global KEY
    KEY = _load_key()
    load_selection()
    load_reports()
    load_resolution()
    port = int(os.environ.get("PORT", "8080"))
    log("mofin-freetv on :%d providers=%s legacy=%s tmdb=%s" % (
        port, ",".join(p.key for p in PROVIDERS), LEGACY_PREFIX, "on" if tmdb_key() else "off"))
    refresh_all()
    if os.environ.get("RES_PROBE", "1") != "0":   # RES_PROBE=0: no background probing (test copies)
        threading.Thread(target=resolution_loop, daemon=True, name="resolution").start()
    Server(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
