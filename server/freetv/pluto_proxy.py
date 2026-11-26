#!/usr/bin/env python3
"""Same-origin HLS proxy for Pluto TV channels (Mo-Fin web).

Caddy strips /mofin/pluto before forwarding, so this serves:
  GET /plu-<id>.m3u8   -> https://jmp2.uk/plu-<id>.m3u8 (redirects followed)
  GET /f?u=<url>       -> any playlist, key, segment or subtitle file
  GET /guide.xml       -> trimmed XMLTV guide (see Guide below)
  GET /healthz
Every URI in a playlist is rewritten to PREFIX/f?u=<absolute url>. Only hosts
on the allowlist are fetched (also on every redirect hop); anything else is 403.
"""
import calendar
import gzip
import hashlib
import http.server
import os
import re
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

PREFIX = os.environ.get("PREFIX", "/mofin/pluto").rstrip("/")
ALLOWED = tuple(
    d.strip().lower().lstrip(".")
    for d in os.environ.get("ALLOWED_DOMAINS", "pluto.tv,plutotv.net,jmp2.uk").split(",")
    if d.strip()
)
TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "20"))
MAX_PLAYLIST = 4 * 1024 * 1024
CHUNK = 64 * 1024
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")
ID_RE = re.compile(r"^/plu-([A-Za-z0-9_-]{1,64})\.m3u8$")
URI_ATTR_RE = re.compile(r'URI="([^"]*)"')
PASS_HEADERS = ("Content-Length", "Content-Range", "Accept-Ranges",
                "Last-Modified", "ETag")


def host_allowed(url):
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in ALLOWED)


class Forbidden(Exception):
    pass


class CheckedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        newurl = urllib.parse.urljoin(req.full_url, newurl)
        if not host_allowed(newurl):
            raise Forbidden(urllib.parse.urlsplit(newurl).hostname)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(CheckedRedirect())


def proxify(url):
    return PREFIX + "/f?u=" + urllib.parse.quote(url, safe="")


def rewrite_playlist(text, base):
    def absolute(uri):
        uri = uri.strip()
        if not uri or uri.startswith(("data:", "skd:")):
            return None
        return urllib.parse.urljoin(base, uri)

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


# Pluto's CDN labels segments and WebVTT as application/octet-stream.
EXT_TYPES = {".ts": "video/mp2t", ".vtt": "text/vtt; charset=utf-8", ".webvtt": "text/vtt; charset=utf-8",
             ".aac": "audio/aac", ".m4s": "video/iso.segment", ".mp4": "video/mp4", ".m4a": "audio/mp4"}


def content_type_for(url, upstream):
    ct = (upstream or "").strip()
    if ct and not ct.lower().startswith(("application/octet-stream", "binary/octet-stream")):
        return ct
    path = urllib.parse.urlsplit(url).path.lower()
    for ext, value in EXT_TYPES.items():
        if path.endswith(ext):
            return value
    return ct or "application/octet-stream"


def looks_like_playlist(url, content_type):
    ct = (content_type or "").lower()
    if "mpegurl" in ct:
        return True
    return urllib.parse.urlsplit(url).path.lower().endswith(".m3u8")


# --- Trimmed XMLTV guide -----------------------------------------------------
# The upstream Pluto guide is ~7.5 MB and spans ~26 h. Mo-Fin keeps only
# now-6h..now+12h and reads, per channel, id/display-name/icon and, per
# programme, channel/start/stop/title/sub-title/desc/category. Programme
# icons, Pluto ids, series ids and air-date episode-nums are dropped. All work
# is done on bytes so non-ASCII text never inflates memory.
GUIDE_URL = os.environ.get(
    "GUIDE_URL",
    "https://raw.githubusercontent.com/matthuisman/i.mjh.nz/refs/heads/master/PlutoTV/us.xml")
GUIDE_REFRESH = int(os.environ.get("GUIDE_REFRESH_SECONDS", "1800"))
GUIDE_RETRY = int(os.environ.get("GUIDE_RETRY_SECONDS", "300"))
GUIDE_REBUILD = int(os.environ.get("GUIDE_REBUILD_SECONDS", "300"))
GUIDE_PAST = int(os.environ.get("GUIDE_PAST_HOURS", "6")) * 3600
GUIDE_FUTURE = int(os.environ.get("GUIDE_FUTURE_HOURS", "12")) * 3600
GUIDE_DESC_MAX = int(os.environ.get("GUIDE_DESC_MAX", "300"))
GUIDE_MAX_BYTES = 48 * 1024 * 1024

TV_OPEN_RE = re.compile(rb"<tv\b[^>]*>", re.S)
CHANNEL_RE = re.compile(rb"<channel\b.*?</channel>", re.S | re.I)
PROGRAMME_RE = re.compile(rb"<programme\b([^>]*)>(.*?)</programme>", re.S | re.I)
ATTR_RE = re.compile(rb'([A-Za-z_:-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
TIME_RE = re.compile(rb"^\s*(\d{14})(?:\s*([+-])(\d{2}):?(\d{2}))?")
DROP_RES = (
    re.compile(rb"<icon\b[^>]*/>|<icon\b[^>]*>.*?</icon>", re.S | re.I),
    re.compile(rb"<series-id\b[^>]*>.*?</series-id>", re.S | re.I),
    re.compile(rb'<episode-num\s+system="(?:pluto|original-air-date)"[^>]*>.*?</episode-num>', re.S | re.I),
)
DESC_RE = re.compile(rb"(<desc\b[^>]*>)(.*?)(</desc>)", re.S | re.I)
GAP_RE = re.compile(rb">\s+<")


def xmltv_time(raw):
    m = TIME_RE.match(raw or b"")
    if not m:
        return None
    try:
        ts = calendar.timegm(time.strptime(m.group(1).decode(), "%Y%m%d%H%M%S"))
    except ValueError:
        return None
    if m.group(2):
        offset = int(m.group(3)) * 3600 + int(m.group(4)) * 60
        ts = ts - offset if m.group(2) == b"+" else ts + offset
    return ts


def _short_desc(match):
    body = match.group(2)
    if len(body) <= GUIDE_DESC_MAX:
        return match.group(0)
    text = body[:GUIDE_DESC_MAX].decode("utf-8", "ignore")
    cut = text.rsplit(" ", 1)[0] if " " in text else text
    cut = re.sub(r"&[^;\s]*$", "", cut).rstrip()
    return match.group(1) + cut.encode() + "\u2026".encode() + match.group(3)


def parse_guide(raw):
    """-> (tv_open, [channel bytes], [(start, stop, programme bytes)])."""
    tv = TV_OPEN_RE.search(raw)
    channels = [GAP_RE.sub(b"><", c) for c in CHANNEL_RE.findall(raw)]
    programmes = []
    for m in PROGRAMME_RE.finditer(raw):
        attrs = {k.lower(): (a if a is not None else b) for k, a, b in ATTR_RE.findall(m.group(1))}
        start, stop = xmltv_time(attrs.get(b"start")), xmltv_time(attrs.get(b"stop"))
        if start is None or stop is None or stop <= start:
            continue
        inner = m.group(2)
        for rx in DROP_RES:
            inner = rx.sub(b"", inner)
        inner = DESC_RE.sub(_short_desc, inner)
        inner = GAP_RE.sub(b"><", inner.strip())
        programmes.append((start, stop, b"<programme" + m.group(1) + b">" + inner + b"</programme>"))
    return (tv.group(0) if tv else b"<tv>"), channels, programmes


class Guide:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = None          # (tv_open, channels, programmes)
        self.etag = None          # upstream ETag for conditional refresh
        self.fresh_at = 0.0       # last successful fetch or 304
        self.tried_at = 0.0
        self.refreshing = False
        self.error = ""
        self.built = None         # dict(at, body, gz, etag, channels, programmes)

    def _fetch(self):
        headers = {"User-Agent": "pluto-proxy (Mo-Fin guide trim)", "Accept-Encoding": "gzip"}
        if self.etag and self.data:
            headers["If-None-Match"] = self.etag
        req = urllib.request.Request(GUIDE_URL, headers=headers)
        try:
            resp = urllib.request.urlopen(req, timeout=60)
        except urllib.error.HTTPError as e:
            e.close()
            if e.code == 304:
                return None
            raise RuntimeError("upstream %d" % e.code)
        with resp:
            body = resp.read(GUIDE_MAX_BYTES + 1)
            etag = resp.headers.get("ETag")
            encoding = (resp.headers.get("Content-Encoding") or "").lower()
        if len(body) > GUIDE_MAX_BYTES:
            raise RuntimeError("guide too large")
        if encoding == "gzip":
            body = gzip.decompress(body)
        data = parse_guide(body)
        del body
        if not data[1]:
            raise RuntimeError("no <channel> elements")
        return data, etag

    def refresh(self):
        started = time.time()
        try:
            result = self._fetch()
            with self.lock:
                if result is not None:
                    self.data, self.etag = result
                    self.built = None
                self.fresh_at = time.time()
                self.error = ""
            note = "304 unchanged" if result is None else "%d channels %d programmes" % (
                len(result[0][1]), len(result[0][2]))
            sys.stderr.write("guide refresh ok %s (%.1fs)\n" % (note, time.time() - started))
        except Exception as e:  # keep serving the last good copy
            with self.lock:
                self.error = "%s: %s" % (type(e).__name__, e)
            sys.stderr.write("guide refresh failed %s\n" % self.error)
        finally:
            with self.lock:
                self.tried_at = time.time()
                self.refreshing = False

    def maybe_refresh(self):
        """Starts a background refresh when due. Returns True if started."""
        now = time.time()
        with self.lock:
            due = now - self.fresh_at >= GUIDE_REFRESH and now - self.tried_at >= (
                GUIDE_RETRY if self.data else 30)
            if not due or self.refreshing:
                return False
            self.refreshing = True
        threading.Thread(target=self.refresh, daemon=True).start()
        return True

    def current(self, wait=25.0):
        self.maybe_refresh()
        deadline = time.time() + wait
        while True:
            with self.lock:
                data, refreshing = self.data, self.refreshing
            if data is not None or not refreshing or time.time() > deadline:
                break
            time.sleep(0.2)
        if data is None:
            return None
        now = time.time()
        with self.lock:
            built = self.built
            if built and now - built["at"] < GUIDE_REBUILD:
                return built
        tv_open, channels, programmes = data
        lo, hi = now - GUIDE_PAST, now + GUIDE_FUTURE
        kept = [p for start, stop, p in programmes if stop > lo and start < hi]
        body = b"".join([
            b'<?xml version="1.0" encoding="UTF-8"?>\n', tv_open, b"\n",
            b"\n".join(channels), b"\n",
            b"\n".join(kept), b"\n</tv>\n",
        ])
        built = {
            "at": now, "body": body, "gz": gzip.compress(body, 6),
            "etag": '"%s"' % hashlib.sha1(body).hexdigest()[:20],
            "channels": len(channels), "programmes": len(kept),
        }
        with self.lock:
            self.built = built
        return built


GUIDE = Guide()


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


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "pluto-proxy"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass  # query strings carry Pluto session tokens; log only via _log

    def _log(self, status, note=""):
        path = self.path.split("?", 1)[0]
        sys.stderr.write("%s %s %s %s\n" % (self.command, path, status, note))

    def _plain(self, status, text, extra=None):
        body = (text + "\n").encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self._log(status, text)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        if parts.path == "/healthz":
            return self._plain(200, "ok")
        if parts.path == "/guide.xml":
            return self._guide()
        m = ID_RE.match(parts.path)
        if m:
            return self._proxy("https://jmp2.uk/plu-%s.m3u8" % m.group(1), force_playlist=True)
        if parts.path == "/f":
            target = urllib.parse.parse_qs(parts.query).get("u", [""])[0]
            if not target:
                return self._plain(400, "missing u")
            return self._proxy(target)
        return self._plain(404, "not found")

    def _guide(self):
        built = GUIDE.current()
        cors = {"Access-Control-Allow-Origin": "*"}
        if built is None:
            return self._plain(503, "guide not loaded yet", dict(cors, **{"Retry-After": "30"}))
        common = dict(cors, **{
            "Cache-Control": "public, max-age=300",
            "Vary": "Accept-Encoding",
            "ETag": built["etag"],
            "X-Guide-Channels": str(built["channels"]),
            "X-Guide-Programmes": str(built["programmes"]),
        })
        if self.headers.get("If-None-Match") == built["etag"]:
            self.send_response(304)
            for k, v in common.items():
                self.send_header(k, v)
            self.end_headers()
            return self._log(304, "guide")
        use_gzip = accepts_gzip(self.headers.get("Accept-Encoding"))
        body = built["gz"] if use_gzip else built["body"]
        self.send_response(200)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        for k, v in common.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
        self._log(200, "guide %d bytes%s" % (len(body), " gzip" if use_gzip else ""))

    def _proxy(self, url, force_playlist=False):
        if not host_allowed(url):
            return self._plain(403, "forbidden host %s" % (urllib.parse.urlsplit(url).hostname or "?"))
        headers = {"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "identity"}
        rng = self.headers.get("Range")
        if rng and not force_playlist:
            headers["Range"] = rng
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            resp = OPENER.open(req, timeout=TIMEOUT)
        except Forbidden as e:
            return self._plain(403, "forbidden redirect host %s" % e)
        except urllib.error.HTTPError as e:
            status = e.code
            e.close()
            return self._plain(status if 400 <= status < 600 else 502, "upstream %d" % status)
        except Exception as e:  # timeouts, DNS, TLS
            return self._plain(502, "upstream error %s" % type(e).__name__)
        with resp:
            final = resp.geturl()
            ctype = resp.headers.get("Content-Type", "")
            if force_playlist or looks_like_playlist(final, ctype):
                return self._send_playlist(resp, final)
            return self._stream(resp, final)

    def _send_playlist(self, resp, final):
        raw = resp.read(MAX_PLAYLIST + 1)
        if len(raw) > MAX_PLAYLIST:
            return self._plain(502, "playlist too large")
        text = raw.decode("utf-8", "replace").lstrip("\ufeff")
        if not text.lstrip().startswith("#EXTM3U"):
            return self._plain(502, "upstream did not return a playlist")
        body = rewrite_playlist(text, final).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self._log(200, "playlist %s" % urllib.parse.urlsplit(final).hostname)

    def _stream(self, resp, final):
        self.send_response(resp.status)
        self.send_header("Content-Type", content_type_for(final, resp.headers.get("Content-Type")))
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
                if chunked:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                else:
                    self.wfile.write(chunk)
                sent += len(chunk)
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        self._log(resp.status, "%d bytes" % sent)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    sys.stderr.write("pluto-proxy on :%d prefix=%s allow=%s\n" % (port, PREFIX, ",".join(ALLOWED)))
    GUIDE.maybe_refresh()  # warm the guide in the background
    Server(("0.0.0.0", port), Handler).serve_forever()
