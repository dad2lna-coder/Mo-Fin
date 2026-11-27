#!/usr/bin/env python3
"""Plex public API: channel ids, grid XMLTV, token handling, last-good, title tidy.
No internet. Run: python3 test_plex.py"""
import email
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

tmp = tempfile.mkdtemp(prefix="freetv-plex-")
os.environ.update(DATA_DIR=tmp, ENABLE_PLEX="1", PICK_NETS="192.168.1.0/24",
                  TRUSTED_PEERS="127.0.0.1/32", DIRECT_PEERS="", RES_PROBE="0")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import freetv as F

F.PLEX_GRID_GAP = 0
F.KEY = b"k" * 32
SECRET = "unit-test-plex-secret"
ok = True


def check(cond, msg):
    global ok
    ok &= bool(cond)
    safe = msg.replace(SECRET, "<secret>")
    print(("PASS " if cond else "FAIL ") + safe)


def absent(blob, msg):
    if isinstance(blob, bytes):
        blob = blob.decode("utf-8", "replace")
    check(SECRET not in (blob or ""), msg)


CID = "6a1610bebdf296985fd95603-aaaaaaaaaaaaaaaaaaaaaaaa"
CID2 = "6a1610bebdf296985fd95603-bbbbbbbbbbbbbbbbbbbbbbbb"
CID3 = "6a1610bebdf296985fd95603-cccccccccccccccccccccccc"
FULL = "plex-" + CID
FULL2 = "plex-" + CID2
FULL3 = "plex-" + CID3


def ch_doc(cid, grid, title):
    return {"id": cid, "title": title, "thumb": "https://provider-static.plex.tv/%s.png" % grid,
            "gridKey": grid, "vcn": "4", "language": "en", "summary": "About " + title}


CHANNELS = {"MediaContainer": {"size": 3, "Channel": [
    ch_doc(CID, "aaaaaaaaaaaaaaaaaaaaaaaa", "The First 48 by A&E"),
    ch_doc(CID2, "bbbbbbbbbbbbbbbbbbbbbbbb", "Law & Crime"),
    ch_doc(CID3, "cccccccccccccccccccccccc", "Hit Sitcoms"),
]}}

NOW = time.time()
START = int(NOW + 120)
STOP = START + 1800
START2 = STOP + 3600


def grid_doc():
    return {"MediaContainer": {"Metadata": [
        {
            "grandparentTitle": "The First 48",
            "title": "Kiss Of Death",
            "summary": "Detective Johnson investigates a shooting.",
            "thumb": "https://image.tmdb.org/t/p/original/abc.jpg",
            "art": "https://example.com/wide-art.jpg",
            "parentIndex": 18,
            "index": 8,
            "originallyAvailableAt": "2017-01-19T15:07:06Z",
            "Genre": [{"tag": "Crime"}, {"tag": "Drama"}],
            "Media": [
                {"beginsAt": START, "endsAt": STOP},
                {"beginsAt": START2, "endsAt": START2 + 1800},
            ],
        },
        {
            "grandparentTitle": "Old Show",
            "title": "Pilot",
            "summary": "no",
            "thumb": "",
            "art": "",
            "originallyAvailableAt": "1970-01-01T00:00:00Z",
            "Genre": [],
            "Media": [{"beginsAt": START + 10, "endsAt": START + 600}],
        },
    ]}}


# --- channel ids stay in the old shape ---------------------------------------
parsed = F.parse_plex_channels(CHANNELS)
check(list(parsed) == [CID, CID2, CID3], "channel ids unchanged: %s" % list(parsed))
check(parsed[CID]["name"] == "The First 48 by A&E" and parsed[CID]["grid"] == "aaaaaaaaaaaaaaaaaaaaaaaa",
      "title and gridKey mapped")
check(parsed[CID]["logo"].endswith("/aaaaaaaaaaaaaaaaaaaaaaaa.png") and parsed[CID]["tlang"] == "en",
      "logo is thumb, language kept")
check(F.BY_PREFIX["plex"].template == "https://epg.provider.plex.tv/library/parts/{id}/"
      and F.BY_PREFIX["plex"].start_hosts == ("epg.provider.plex.tv",),
      "stream template is Plex, not jmp2")
check("epg.provider.plex.tv" in F.LEGACY_ALLOWED and "clients.plex.tv" in F.LEGACY_ALLOWED,
      "ALLOWED_DOMAINS includes Plex hosts")
check("jmp2.uk/plex" not in F.BY_PREFIX["plex"].template and "i.mjh.nz" not in F.BY_PREFIX["plex"].list_url,
      "dead i.mjh.nz / jmp2 Plex URLs are gone")

# --- grid -> XMLTV -------------------------------------------------------------
items = F.extract_plex_grid(grid_doc())
progs = F.programmes_from_plex_items(items, "The First 48 by A&E", NOW - 10 ** 5, NOW + 10 ** 5)
blob = progs.blob
check(len(progs) == 3, "each Media airing is a programme (%d)" % len(progs))
check(b"<title>The First 48</title>" in blob and b"<sub-title>Kiss Of Death</sub-title>" in blob,
      "show title and episode name")
check(b"Detective Johnson" in blob, "summary kept")
check(b"https://image.tmdb.org/t/p/w185/abc.jpg" in blob and b"/original/" not in blob
      and b"wide-art.jpg" not in blob, "thumb preferred and shrunk: %s" % blob[blob.find(b"icon"):blob.find(b"icon") + 80])
check(b'xmltv_ns">17.7.' in blob and b'<episode-num system="onscreen">S18E8</episode-num>' in blob,
      "season/episode xmltv_ns and onscreen")
check(b"<date>20170119</date>" in blob and b"19700101" not in blob and b"1970" not in blob,
      "originallyAvailableAt kept, junk date dropped")
check(b"<category>Crime</category>" in blob and b"<category>Drama</category>" in blob, "genres")
check(b'start="%s"' % F.xmltv_stamp(START) in blob and b'start="%s"' % F.xmltv_stamp(START2) in blob,
      "start/stop from each Media beginsAt/endsAt")

# --- channel name used as the programme title --------------------------------
promoted = F.slim_inner(b"<title>FailArmy</title><sub-title>Epic Fails</sub-title><desc>Loop</desc>", "FailArmy")
check(b"<title>Epic Fails</title>" in promoted and b"sub-title" not in promoted and b"<desc>Loop</desc>" in promoted,
      "channel-name title replaced by sub-title: %s" % promoted)
kept = F.slim_inner(b"<title>FailArmy</title><sub-title>Epic Fails</sub-title>", "Other")
check(b"<title>FailArmy</title>" in kept and b"<sub-title>Epic Fails</sub-title>" in kept,
      "different channel name leaves the title")
peeled = F.slim_inner(b"<title>Westerns</title><sub-title>S1 E2 - High Noon</sub-title>", "westerns")
check(b"<title>High Noon</title>" in peeled and b"sub-title" not in peeled
      and b'<episode-num system="onscreen">S1E2</episode-num>' in peeled,
      "promoted sub-title still peels an episode code: %s" % peeled)
same = F.slim_inner(b"<title>FailArmy</title><sub-title>FailArmy</sub-title>", "FailArmy")
check(b"<title>FailArmy</title>" in same and b"sub-title" not in same, "no sub-title to promote")
stamp_s, stamp_e = F.xmltv_stamp(START).decode(), F.xmltv_stamp(STOP).decode()
xml = ('<tv><programme start="%s" stop="%s" channel="abc"><title>FailArmy</title>'
       '<sub-title>Epic Fails</sub-title></programme></tv>' % (stamp_s, stamp_e)).encode()
_ids, scanned = F.scan_guide([xml], {"abc"}, NOW - 10, NOW + 10 ** 5, {"abc": "FailArmy"})
check(b"<title>Epic Fails</title>" in scanned["abc"].blob and b"sub-title" not in scanned["abc"].blob,
      "scan_guide promotes using the channel name")

# --- token never leaves the server -------------------------------------------
plex = F.BY_PREFIX["plex"]
state = {"post": 0, "ch": 0, "grids": [], "header_ok": 0, "header_bad": 0}
err = io.StringIO()


def fake_http(method, url, headers, data):
    if headers.get("X-Plex-Token") == SECRET:
        state["header_ok"] += 1
    elif headers.get("X-Plex-Token"):
        state["header_bad"] += 1
    if method == "POST" and url.startswith(F.PLEX_ANON):
        state["post"] += 1
        return 201, json.dumps({"authToken": SECRET, "anonymous": True}).encode()
    if "/lineups/" in url:
        state["ch"] += 1
        if state["ch"] == 1:
            return 401, b""
        return 200, json.dumps(CHANNELS).encode()
    if "/grid?" in url:
        state["grids"].append(url)
        return 200, json.dumps(grid_doc()).encode()
    return 404, b""


F.PLEX_HTTP = fake_http
F._PLEX_AUTH.update(token="", at=0)
old_err = sys.stderr
sys.stderr = err
try:
    F.save_selection({FULL: {"on": True}, FULL3: {"on": False}},
                     [{"name": "Law", "members": [FULL2, "plu-backup"], "on": True}])
    plex.channels = {}
    plex.progs = {}
    plex._refresh()
finally:
    sys.stderr = old_err
log_text = err.getvalue()
check(state["post"] == 2 and state["ch"] == 2, "401 refreshes the anonymous token (posts %d gets %d)" % (state["post"], state["ch"]))
check(state["header_ok"] >= 1 and state["header_bad"] == 0, "grid/list calls send the token header")
check(CID in plex.channels and CID2 in plex.channels and plex.channels[CID]["grid"] == "aaaaaaaaaaaaaaaaaaaaaaaa",
      "refresh keeps the long channel ids")
asked = " ".join(state["grids"])
check("aaaaaaaaaaaaaaaaaaaaaaaa" in asked and "bbbbbbbbbbbbbbbbbbbbbbbb" in asked
      and "cccccccccccccccccccccccc" not in asked,
      "guide only for selected channels and stack members: %s" % asked)
body, nch, nprog = F.build_xmltv([(FULL, {"name": "The First 48 by A&E", "logo": ""}, plex.progs.get(CID))], NOW)
absent(body, "token not in guide xml")
check(b"Kiss Of Death" in body and b"The First 48" in body, "guide built from the Plex grid")
pl_body, _n = F.build_playlist("https://example.test")
absent(pl_body, "token not in playlist")
check(FULL.encode() in pl_body and b"jmp2.uk" not in pl_body and b"epg.provider.plex.tv/library" not in pl_body,
      "playlist points at our proxy, not the Plex origin")
guide = F.free_guide()
absent(guide["body"], "token not in cached guide")
absent(guide["etag"], "token not in etag")
absent(log_text, "token not in logs")
absent(plex.error, "token not in provider error")
auth_path = os.path.join(tmp, "plex-auth.json")
auth_raw = open(auth_path, encoding="utf-8").read()
check(SECRET in auth_raw, "token cached under DATA_DIR")
for root, _dirs, files in os.walk(tmp):
    for name in files:
        if name == "plex-auth.json":
            continue
        raw = open(os.path.join(root, name), "rb").read()
        absent(raw, "token not in %s" % os.path.relpath(os.path.join(root, name), tmp))
cid_a = F.plex_client_id()
cid_b = F.plex_client_id()
check(cid_a == cid_b and os.path.isfile(os.path.join(tmp, "plex-client-id")), "client id is stable on disk")

# --- last-good channels and guide --------------------------------------------
kept_channels = dict(plex.channels)
kept_blob = plex.progs[CID].blob
shutil.rmtree(os.path.join(tmp, "plex-grid"), ignore_errors=True)
plex.channels = {}
state["mode"] = "down"


def down_http(method, url, headers, data):
    if method == "POST":
        return 201, json.dumps({"authToken": SECRET}).encode()
    return 503, b""


F.PLEX_HTTP = down_http
err2 = io.StringIO()
sys.stderr = err2
try:
    plex._refresh()
finally:
    sys.stderr = old_err
check(set(plex.channels) == set(kept_channels), "Plex down keeps the last channel list (%d)" % len(plex.channels))
check(plex.progs[CID].blob == kept_blob, "Plex down keeps the last guide")
absent(err2.getvalue(), "token not in outage logs")
absent(plex.error, "token not in outage error")

plex.channels = dict(kept_channels)
for i in range(10):
    plex.channels["extra%02d" % i] = {"name": "Extra %d" % i, "logo": "", "cat": "", "chno": "", "drm": False, "grid": "e%d" % i}
thin = {"MediaContainer": {"Channel": [ch_doc(CID3, "cccccccccccccccccccccccc", "Only One")]}}


def thin_http(method, url, headers, data):
    if method == "POST":
        return 201, json.dumps({"authToken": SECRET}).encode()
    if "/lineups/" in url:
        return 200, json.dumps(thin).encode()
    return 503, b""


F.PLEX_HTTP = thin_http
err3 = io.StringIO()
sys.stderr = err3
try:
    plex._refresh()
finally:
    sys.stderr = old_err
check(CID in plex.channels and CID2 in plex.channels and len(plex.channels) >= 10,
      "thin channel list keeps the last good list (%d)" % len(plex.channels))
check("last-known-good" in err3.getvalue(), "thin list logs last-known-good")
check(plex.progs[CID].blob == kept_blob, "thin list does not drop the guide")
absent(err3.getvalue(), "token not in thin-list logs")
F.PLEX_HTTP = None

# --- proxy adds X-Plex-Token and strips it from the playlist -----------------
F._PLEX_AUTH.update(token=SECRET, at=time.time())
seen = []


class Opener:
    def __init__(self):
        self.fail = True

    def open(self, req, timeout=None):
        seen.append((req.full_url, req.get_header("X-plex-token")))
        if self.fail:
            self.fail = False
            raise urllib.error.HTTPError(req.full_url, 401, "unauthorized", email.message.Message(), io.BytesIO(b""))
        body = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nhttps://epg.provider.plex.tv/v.m3u8?x-plex-token=%s&x-plex-playback-id=abc\n' % SECRET
        return io.BytesIO(body.encode())  # not a full response; header check is enough


fetches = {"n": 0}


def fetch_token():
    fetches["n"] += 1
    return SECRET


F.plex_fetch_token = fetch_token
op = Opener()
try:
    op.open  # quiet the linter-less file
    resp = F.open_upstream(op, "https://epg.provider.plex.tv/library/parts/%s/" % CID,
                           {"User-Agent": "t"}, 5)
    raw = resp.read()
except Exception as e:
    raw = b""
    check(False, "open_upstream raised %s" % type(e).__name__)
check(fetches["n"] == 1 and len(seen) == 2, "401 refreshes once then retries (%s, %d)" % (fetches["n"], len(seen)))
check(all(h == SECRET for _u, h in seen) and all(SECRET not in u for u, _h in seen),
      "header carries the token, URL does not")
check(b"x-plex-token" not in F.rewrite_playlist(raw.decode(), "https://epg.provider.plex.tv/", F.signed_path).lower().encode()
      if raw else False, "rewritten playlist drops x-plex-token")

import http.server
HITS = []
MASTER = ('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\n'
          'http://127.0.0.1:%s/variant.m3u8?x-plex-token=%s&x-plex-playback-id=abc\n')
GOOD = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720\nv.m3u8\n'


class Up(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        HITS.append((self.path.split("?", 1)[0], self.headers.get("X-Plex-Token")))
        path = self.path.split("?", 1)[0]
        if path.startswith("/library/parts/dead"):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path.startswith("/library/parts/"):
            body = (MASTER % (up.server_port, SECRET)).encode()
        elif path.startswith("/variant"):
            body = b"#EXTM3U\n#EXTINF:6,\nhttp://cdn.example/seg.ts\n"
        elif path.startswith("/plu-"):
            body = GOOD.encode()
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Up)
threading.Thread(target=up.serve_forever, daemon=True).start()
F.PLEX_TOKEN_HOSTS = F.PLEX_TOKEN_HOSTS + ("127.0.0.1",)
F.public_target = lambda url: "x"
now = time.time()
for p in F.PROVIDERS:
    p.fresh_at = p.tried_at = p.loaded_at = now
plex.template = "http://127.0.0.1:%d/library/parts/{id}/" % up.server_port
plex.start_hosts = ("127.0.0.1",)
plex.channels = {"good": {"name": "Plex Good", "logo": "", "cat": "", "chno": "", "drm": False, "grid": "g"},
                 "dead": {"name": "Plex Dead", "logo": "", "cat": "", "chno": "", "drm": False, "grid": "d"}}
F.BY_PREFIX["plu"].channels["backup"] = {"name": "Pluto Backup", "logo": "", "cat": "", "chno": "", "drm": False}
F.BY_PREFIX["plu"].template = "http://127.0.0.1:%d/plu-{id}" % up.server_port
F.BY_PREFIX["plu"].start_hosts = ("127.0.0.1",)
F.save_selection({"plex-good": {"on": True}, "plu-backup": {"on": True}},
                 [{"name": "First 48", "members": ["plex-dead", "plu-backup"], "on": True}])
srv = F.Server(("127.0.0.1", 0), F.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d/mofin/free" % srv.server_port


def req(path):
    r = urllib.request.Request(base + path, headers={"X-Real-IP": "192.168.1.50"})
    with urllib.request.urlopen(r, timeout=10) as resp:
        return resp.status, dict(resp.headers), resp.read()


log_buf = io.StringIO()
sys.stderr = log_buf
try:
    status, _hdrs, body = req("/s/plex-good.m3u8")
finally:
    sys.stderr = old_err
absent(body, "proxied playlist has no token")
absent(log_buf.getvalue(), "proxy log has no token")
check(status == 200 and body.startswith(b"#EXTM3U") and b"x-plex-token" not in body.lower(),
      "master playlist rewritten without the token query")
check(any(path.startswith("/library/parts/good") and tok == SECRET for path, tok in HITS),
      "proxy sends X-Plex-Token on the Plex master")
line = next(l for l in body.decode().splitlines() if "/r?" in l)
q = urllib.parse.parse_qs(urllib.parse.urlsplit(line).query)
upstream = F.b64d(q["u"][0]).decode()
check(SECRET not in upstream and "x-plex-token" not in upstream.lower() and "variant.m3u8" in upstream,
      "signed variant URL has no token")
HITS.clear()
status, _h, vbody = req("/r?" + urllib.parse.urlsplit(line).query)
check(status == 200 and any(path.startswith("/variant") and tok == SECRET for path, tok in HITS),
      "variant request also gets the header")
absent(vbody, "variant response has no token")

HITS.clear()
t0 = time.time()
log_buf = io.StringIO()
sys.stderr = log_buf
try:
    r = urllib.request.Request(base + "/s/stack-first-48.m3u8", headers={"X-Real-IP": "192.168.1.50"})
    with urllib.request.urlopen(r, timeout=10) as resp:
        st_status, member, st_body = resp.status, resp.headers.get("X-Mofin-Member"), resp.read()
finally:
    sys.stderr = old_err
check(st_status == 200 and member == "plu-backup" and time.time() - t0 < 3,
      "Plex-first stack fails over quickly (%s, %.2fs)" % (member, time.time() - t0))
check(any(path.startswith("/library/parts/dead") and tok == SECRET for path, tok in HITS),
      "failed Plex member was tried with the token header")
absent(st_body, "stack playlist has no token")
absent(log_buf.getvalue(), "stack log has no token")
check(b"jmp2" not in st_body, "stack does not use jmp2")

shutil.rmtree(tmp, ignore_errors=True)
print("ALL OK" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
