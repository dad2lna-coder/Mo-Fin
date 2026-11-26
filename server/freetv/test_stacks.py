#!/usr/bin/env python3
"""Offline tests for channel stacks + /remove (no internet, no Plex).
Run: python3 test_stacks.py   (next to freetv.py and pick.html)"""
import http.server, json, os, shutil, sys, tempfile, threading, time, urllib.request, urllib.error
tmp = tempfile.mkdtemp()
os.environ.update(DATA_DIR=tmp, STACK_TIMEOUT="1.5", PICK_NETS="192.168.1.0/24",
                  TRUSTED_PEERS="127.0.0.1/32", DIRECT_PEERS="", ENABLE_PLEX="1")
KEYV = "k" * 40
open(os.path.join(tmp, "rec.key"), "w").write(KEYV + "\n")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import freetv as F

GOOD = ('#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="English",LANGUAGE="en",URI="subs/en.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1280x720,SUBTITLES="s"\nv720.m3u8\n')
HITS = []
class Up(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        HITS.append(self.path)
        if self.path.startswith("/slow"): time.sleep(4)
        if self.path.startswith("/dead"): self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers(); return
        body = b"<html>nope</html>" if self.path.startswith("/bad") else b"#EXTM3U\n" if self.path.startswith("/empty") else GOOD.encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Up); threading.Thread(target=up.serve_forever, daemon=True).start()
UP = "http://127.0.0.1:%d/" % up.server_port
F.public_target = lambda url: "x"
F.host_matches = lambda h, s: True
F.KEY = b"x" * 32
now = time.time()
for p in F.PROVIDERS:
    p.template = UP + p.prefix + "-{id}"
    p.fresh_at = p.tried_at = p.loaded_at = now
    p.channels = {}
def ch(prefix, cid, name, chno=""):
    F.BY_PREFIX[prefix].channels[cid] = {"name": name, "logo": "http://l/%s.png" % cid, "cat": "Crime", "chno": chno, "drm": False}
for pre in ("plu", "stvp", "rok", "tubi", "plex"):
    ch(pre, "good", "Unsolved Mysteries", "10")
ch("plu", "dead", "Dead One"); ch("plu", "slow", "Slow One"); ch("plu", "bad", "Bad One"); ch("plu", "empty", "Empty"); ch("stvp", "solo", "Solo")
F.PROVIDERS[0].template = UP + "{id}"   # pluto ids map straight to /dead, /slow ...
F.RESOLUTION.update({"stvp-good": {"res": "1080p", "h": 1080}, "rok-good": {"res": "480p", "h": 480}, "tubi-good": {"res": "720p", "h": 720}})
F.save_selection({k: {"on": True} for k in ["plu-good", "stvp-good", "rok-good", "tubi-good", "plex-good", "stvp-solo", "plu-dead", "plu-slow", "plu-bad"]}, [])
srv = F.Server(("127.0.0.1", 0), F.Handler); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = "http://127.0.0.1:%d/mofin/free" % srv.server_port
ok = True
def check(c, msg):
    global ok; ok &= bool(c); print(("PASS " if c else "FAIL ") + msg)
def req(path, method="GET", body=None, hdr=None, lan=True):
    h = {"Content-Type": "application/json"}
    if lan: h["X-Real-IP"] = "192.168.1.50"
    else: h["X-Real-IP"] = "8.8.8.8"
    h.update(hdr or {})
    r = urllib.request.Request(B + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=30) as resp: return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e: return e.code, dict(e.headers), e.read()
def m3u():
    s, h, b = req("/playlist.m3u"); return b.decode()

base_n = m3u().count("#EXTINF")
check(base_n == 9, "plain playlist has 9 channels (%d)" % base_n)
stack = {"name": "Unsolved Mysteries", "members": ["plu-dead", "plu-slow", "plu-bad", "plu-good", "stvp-good", "rok-good", "tubi-good"],
         "primary": "stvp-good", "record": "auto-lowest", "on": True}
sel = F.SELECTION["channels"]
s, _, b = req("/pick/api/save", "POST", {"channels": sel, "stacks": [stack]}, {"X-Mofin-Pick": "1"})
saved = json.loads(b); sid = saved["stacks"][0]["id"]
check(s == 200 and sid == "stack-unsolved-mysteries", "save stack -> %s" % sid)
pl = m3u(); n = pl.count("#EXTINF")
check(n == base_n - 7 + 1, "playlist %d entries (7 members -> 1 stack)" % n)
line = next(l for l in pl.splitlines() if sid in l and l.startswith("#EXTINF"))
check('x-mofin-stack="7"' in line and 'tvg-resolution="1080p"' in line and 'group-title="Other"' in line
      and 'tvg-chno="10"' in line and "x-mofin-rec-url=" in line and line.endswith(",Unsolved Mysteries"), "stack EXTINF attrs: " + line[:400])
check('tvg-id="plu-good"' not in pl and "stvp-solo" in pl, "members hidden, plain channels still listed")
HITS.clear(); t0 = time.time()
s, h, b = req("/s/%s.m3u8" % sid)
check(s == 200 and h.get("X-Mofin-Member") == "plu-good" and b.startswith(b"#EXTM3U"), "failover dead/slow/bad -> plu-good (%s, %.1fs, upstream hits %s)" % (h.get("X-Mofin-Member"), time.time() - t0, HITS))
txt = b.decode(); check("TYPE=SUBTITLES" in txt and 'URI="/mofin/free/r?' in txt, "subtitle rendition passes through, URIs signed")
s, h, b = req("/s/%s.m3u8?rec=1" % sid)
check(s == 200 and h.get("X-Mofin-Member") == "rok-good", "rec=1 auto-lowest -> rok-good (%s)" % h.get("X-Mofin-Member"))
check("plex" not in "".join(HITS), "no Plex upstream request so far")
# guide
s, h, g = req("/guide.xml")
check(('<channel id="%s"><display-name>Unsolved Mysteries' % sid).encode() in g and b'"stvp-good"' not in g, "guide has stack channel, not members")
# reports on a stack id
s, _, _ = req("/report", "POST", {"tvg_id": sid, "working": True}); check(s == 200, "report on stack id ok")
# remove: auth
s, _, b = req("/remove", "POST", {"tvg_id": "stvp-solo"}, lan=False); check(s == 403, "remove from outside without key -> 403")
s, _, b = req("/remove", "POST", {"tvg_id": "stvp-solo"}, {"X-Mofin-Key": "wrong" * 8}, lan=False); check(s == 403, "wrong key -> 403")
s, _, b = req("/remove", "POST", {"tvg_id": "nope-1"}); check(s == 404, "unknown tvg_id -> 404")
s, h, _ = req("/remove", "OPTIONS"); check(s == 204 and "X-Mofin-Key" in h.get("Access-Control-Allow-Headers", ""), "OPTIONS preflight 204")
s, _, b = req("/remove?key=" + KEYV, "POST", {"tvg_id": "stvp-solo", "name": "Solo"}, lan=False)
check(s == 200 and json.loads(b) == {"ok": True, "removed": "stvp-solo"}, "outside with ?key= -> 200 %s" % b)
check("stvp-solo" not in m3u() and not F.SELECTION["channels"].get("stvp-solo"), "stvp-solo off")
rep = F.REPORTS["stvp-solo"]["latest"]; check(rep["working"] is False and rep["note"] == "removed" and rep["removed"] and rep["date"], "removal recorded as report")
s, _, b = req("/remove", "POST", {"tvg_id": "stvp-good"}, {"Authorization": "Bearer " + KEYV}, lan=False)
check(s == 200 and json.loads(b).get("stack") == sid and sid not in m3u(), "removing the stack primary turns the stack off %s" % b)
st = req("/pick/api/state")[2]; st = json.loads(st)
check(st["stack_reps"][sid].get("rm") and st["stacks"][0]["on"] is False, "picker state shows stack removed")
s, _, b = req("/remove", "POST", {"tvg_id": sid}); check(s == 200, "remove by stack id from LAN ok")
s, _, _ = req("/s/stack-nope.m3u8"); check(s == 404, "unknown stack -> 404")
# all members dead
F.save_selection(F.SELECTION["channels"], [{"name": "Dead", "members": ["plu-dead", "plu-bad"], "on": True}])
s, _, _ = req("/s/stack-dead.m3u8"); check(s == 502, "all members failing -> 502")
# stacks survive a save without the stacks key (older page)
req("/pick/api/save", "POST", {"channels": F.SELECTION["channels"]}, {"X-Mofin-Pick": "1"})
check(len(F.SELECTION["stacks"]) == 1, "save without stacks keeps stacks")
# validation: a member can be in one stack only, bad ids dropped
c = F.clean_stacks([{"name": "A", "members": ["plu-good", "zzz-1", "plu-good"]}, {"name": "A", "members": ["plu-good", "rok-good"]}])
check(c[0]["members"] == ["plu-good"] and c[1]["members"] == ["rok-good"] and c[1]["id"] == "stack-a-2", "clean_stacks dedupes %s" % c)
import re as _re
gs = set(_re.findall(r'group-title="([^"]*)"', m3u())); check(gs == {"Other"}, "ungrouped channels -> Other %s" % gs)
req("/pick/api/save", "POST", {"channels": F.SELECTION["channels"], "settings": {"provider_groups": True}}, {"X-Mofin-Pick": "1"})
gs = set(_re.findall(r'group-title="([^"]*)"', m3u())); check("Other" not in gs and F.SELECTION["settings"]["provider_groups"], "provider_groups on -> provider categories %s" % gs)
req("/pick/api/save", "POST", {"channels": dict(F.SELECTION["channels"], **{"plu-good": {"on": True, "group": "Mine"}}), "settings": {"provider_groups": False}}, {"X-Mofin-Pick": "1"})
gs = set(_re.findall(r'group-title="([^"]*)"', m3u())); check(gs == {"Mine", "Other"}, "custom group kept %s" % gs)
# per-member reports on a stack: stored on the member; stack works if any member works
F.REPORTS.clear()
s, _, b = req("/report", "POST", {"tvg_id": "stack-dead", "member": "plu-bad", "working": False, "name": "x"})
check(s == 200 and "plu-bad" in F.REPORTS and "stack-dead" not in F.REPORTS, "stack report with member stored on member %s" % b)
s, _, b = req("/report", "POST", {"tvg_id": "stack-dead", "member": "rok-good", "working": True}); check(s == 400, "member not in stack -> 400")
st = json.loads(req("/pick/api/state")[2]); r = st["stack_reps"].get("stack-dead")
check(r and r["ok"] is False, "one broken member, none working -> stack broken %s" % r)
time.sleep(1.1); F.add_report({"tvg_id": "plu-dead", "working": True})
st = json.loads(req("/pick/api/state")[2]); r = st["stack_reps"]["stack-dead"]
check(r["ok"] is True and "1 of 2" in r["note"], "any member working -> stack working %s" % r)
line = next(l for l in m3u().splitlines() if "stack-dead" in l and l.startswith("#EXTINF"))
check('x-mofin-working="true"' in line, "playlist stack x-mofin-working from members")
reps = {"a": {"working": False, "at": "2026-01-02T00:00:00Z", "date": "2026-01-02"}, "S": {"working": True, "at": "2026-01-01T00:00:00Z", "date": "2026-01-01"}}
check(F.stack_state({"id": "S", "members": ["a", "b"]}, reps)["working"] is False, "older stack-id report loses to newer member reports")
check(F.stack_state({"id": "S", "members": ["b"]}, reps)["working"] is True, "stack-id report used when no member was reported")
check(F.stack_state({"id": "S", "members": ["b"]}, {}) is None, "never reported -> None")
# Pluto CDN labels .ts segments as x-mpegURL: extension must win
check(F.looks_like_playlist("https://siloh-ns1.plutotv.net/c/hls/hls_600-00038.ts", "application/x-mpegURL") is False
      and F.content_type_for("https://siloh-ns1.plutotv.net/c/hls/hls_600-00038.ts", "application/x-mpegURL") == "video/mp2t", ".ts labelled x-mpegURL is a segment")
check(F.looks_like_playlist("https://x/v2/stitch/hls/channel/1/playlist.m3u8", "text/plain") and F.looks_like_playlist("https://x/master", "application/vnd.apple.mpegurl"), "real playlists still detected")
check(not any("plex" in x for x in HITS), "Plex never contacted")
shutil.rmtree(tmp)
print("ALL OK" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)
