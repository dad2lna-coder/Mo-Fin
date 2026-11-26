#!/usr/bin/env python3
"""Offline tests for resolution probing / reporting and selection backup retention (no internet, no Plex).
Run: python3 test_resolution.py   (next to freetv.py)"""
import http.server, json, os, shutil, sys, tempfile, threading, time, urllib.request, urllib.error
tmp = tempfile.mkdtemp()
os.environ.update(DATA_DIR=tmp, PICK_NETS="192.168.1.0/24", TRUSTED_PEERS="127.0.0.1/32", DIRECT_PEERS="",
                  ENABLE_PLEX="1", RES_GAP_SECONDS="0.05")
open(os.path.join(tmp, "rec.key"), "w").write("k" * 40 + "\n")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import freetv as F

MASTER_NORES = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=640930\nlow.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=3321280\nhigh.m3u8\n'
VARIANT = "#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"k\"\n" + "".join(
    "#EXTINF:6,\nhttps://x/clip/a/%s/hls_300-%05d.ts\n" % ("720pDRM" if i != 3 else "480p", i) for i in range(6))
LOWV = "#EXTM3U\n#EXTINF:6,\nhttps://x/clip/a/240p/s.ts\n"
MASTER_RES = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=1920x1080\nv.m3u8\n'
HITS = []
class Up(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        HITS.append(self.path)
        body = {"/norez": MASTER_NORES, "/high.m3u8": VARIANT, "/low.m3u8": LOWV, "/rez": MASTER_RES}.get(self.path, "#EXTM3U\n")
        body = body.encode(); self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Up); threading.Thread(target=up.serve_forever, daemon=True).start()
UP = "http://127.0.0.1:%d/" % up.server_port
F.public_target = lambda url: "x"
F.host_matches = lambda h, s: True
now = time.time()
for p in F.PROVIDERS:
    p.template = UP + "{id}"
    p.fresh_at = p.tried_at = p.loaded_at = now
    p.channels = {}
def ch(prefix, cid, name):
    F.BY_PREFIX[prefix].channels[cid] = {"name": name, "logo": "", "cat": "News", "chno": "", "drm": False}
ch("plu", "norez", "Pluto NoRes"); ch("stvp", "rez", "Samsung Res"); ch("plu", "plain", "Plain"); ch("plex", "norez", "Plex One")
ok = True
def check(c, msg):
    global ok; ok &= bool(c); print(("PASS " if c else "FAIL ") + msg)

# 1) prober: no RESOLUTION -> top-bandwidth variant segment label (majority)
h, err = F.probe_resolution(F.BY_PREFIX["plu"], "norez")
check(h == 720 and err is None and "/high.m3u8" in HITS and "/low.m3u8" not in HITS, "variant label probe -> %s %s %s" % (h, err, HITS))
check(F.probe_resolution(F.BY_PREFIX["stvp"], "rez") == (1080, None), "RESOLUTION= in master still used")
check(F.probe_resolution(F.BY_PREFIX["plu"], "plain") == (None, "no resolution"), "nothing to read -> no resolution")
check(F.RES_LABEL_RE.search("https://x/live/v1/prd/A/ts_aes/2026/video/720p-2400000/s1.ts").group(1) == "720"
      and F.RES_LABEL_RE.search("https://x/clip/a/1080pDRM/b/hls_1.ts").group(1) == "1080"
      and not F.RES_LABEL_RE.search("https://x/a/7200p0/b.ts"), "segment label patterns")

F.save_selection({k: {"on": True} for k in ["plu-norez", "stvp-rez", "plu-plain", "plex-norez"]}, [{"name": "Combo", "members": ["plu-norez", "plex-norez"], "on": True}])
srv = F.Server(("127.0.0.1", 0), F.Handler); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = "http://127.0.0.1:%d/mofin/free" % srv.server_port
def req(path, method="GET", body=None, hdr=None, ip="192.168.1.50"):
    h = {"Content-Type": "application/json", "X-Real-IP": ip}; h.update(hdr or {})
    r = urllib.request.Request(B + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=30) as resp: return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e: return e.code, dict(e.headers), e.read()

# 2) queue: Plex skipped, stack expands, progress
HITS.clear()
s, _, b = req("/pick/api/resolution/check", "POST", {"tvg_ids": ["plu-norez", "stvp-rez", "plex-norez", "nope-1", "stack-combo"]}, {"X-Mofin-Pick": "1"})
j = json.loads(b); check(s == 200 and j["queued"] == 2 and j["skipped_plex"] == 2 and j["unknown"] == 1, "check queued %s" % j)
s, _, _ = req("/pick/api/resolution/check", "POST", {"tvg_ids": ["plu-norez"]}, {"X-Mofin-Pick": "1"}, ip="8.8.8.8"); check(s == 403, "check from outside -> 403")
s, _, _ = req("/pick/api/resolution/check", "POST", {"tvg_ids": ["plu-norez"]}); check(s == 400, "check without X-Mofin-Pick -> 400")
F.run_res_queue()
j = json.loads(req("/pick/api/resolution/check")[2])
check(j["done"] == 2 and j["filled"] == 2 and j["pending"] == 0 and j["results"] == {"plu-norez": "720p", "stvp-rez": "1080p"}, "progress %s" % j)
check(F.RESOLUTION["plu-norez"]["src"] == "probe" and "plex-norez" not in F.RESOLUTION, "stored as probe, Plex untouched")
check(not any("plex" in x for x in HITS) and HITS.count("/norez") == 1, "no Plex upstream request %s" % HITS)

# 3) public /resolution
s, h, b = req("/resolution", "OPTIONS"); check(s == 204 and "POST" in h.get("Access-Control-Allow-Methods", ""), "OPTIONS 204")
s, h, b = req("/resolution", "POST", {"tvg_id": "plu-norez", "res": "1080p"}, ip="8.8.8.8")
check(s == 200 and json.loads(b) == {"ok": True, "tvg_id": "plu-norez", "res": "1080p"} and h.get("Access-Control-Allow-Origin") == "*", "public POST ok %s" % b)
check(F.RESOLUTION["plu-norez"]["src"] == "played", "src played")
s, _, b = req("/resolution", "POST", {"tvg_id": "plu-norez", "res": "1081p"}, ip="8.8.8.8"); check(s == 400, "bad res -> 400 %s" % b)
s, _, b = req("/resolution", "POST", {"tvg_id": "zzz-1", "res": "720p"}, ip="8.8.8.8"); check(s == 404, "unknown id -> 404")
s, _, _ = req("/resolution"); check(s == 405, "GET -> 405")
F.probe_store(F.BY_PREFIX["plu"], "norez", "plu-norez"); check(F.RESOLUTION["plu-norez"]["res"] == "1080p", "prober does not override a played value")
pl = req("/playlist.m3u")[2].decode()
check('tvg-resolution="1080p"' in pl, "playlist shows the played value")
# 4) picker endpoint LAN-only; stack member
s, _, _ = req("/pick/api/resolution", "POST", {"tvg_id": "stvp-rez", "res": "720p"}, ip="8.8.8.8"); check(s == 403, "picker resolution from outside -> 403")
s, _, _ = req("/pick/api/resolution", "POST", {"tvg_id": "stack-combo", "res": "480p", "member": "plex-norez"})
check(s == 200 and F.RESOLUTION["plex-norez"] == dict(F.RESOLUTION["plex-norez"], res="480p", src="tested"), "stack test stored on member (manual Plex ok)")
st = json.loads(req("/pick/api/state")[2]); c = {x["id"]: x for x in st["channels"]}
check(c["plex-norez"].get("rs") == "tested" and "res_check" in st, "state exposes src")
# 5) rate limit shared with /report
codes = [req("/resolution", "POST", {"tvg_id": "plu-norez", "res": "1080p"}, ip="9.9.9.9")[0] for _ in range(F.REPORT_RATE + 2)]
check(codes.count(429) >= 1, "rate limited (%d x 429)" % codes.count(429))
# 6) backup retention
for f in os.listdir(tmp):
    if f.startswith("selection.json.bak"): os.remove(os.path.join(tmp, f))
for name in ["selection.json.bak-stacks-20261023-084411", "selection.json.bak-test-20261023-150000"]:
    open(os.path.join(tmp, name), "w").write("{}")
t = time.time()
old = [time.strftime("selection.json.bak-%Y%m%d-%H%M%S", time.localtime(t - h * 3600)) for h in (30, 20, 5)]
ancient = time.strftime("selection.json.bak-%Y%m%d-%H%M%S", time.localtime(t - 400 * 3600))
for f in old + [ancient]: open(os.path.join(tmp, f), "w").write("{}")
for i in range(30): F.save_selection(F.SELECTION["channels"])
left = sorted(f for f in os.listdir(tmp) if f.startswith("selection.json.bak"))
check(all(f in left for f in old) and "selection.json.bak-stacks-20261023-084411" in left and "selection.json.bak-test-20261023-150000" in left,
      "30 saves keep the hourly backups and bak-stacks/bak-test (%d files)" % len(left))
check(ancient not in left and len([f for f in left if F.SEL_BAK_RE.match(f)]) <= F.SEL_BAK_KEEP + 4, "old beyond 7 days pruned, newest %d kept" % F.SEL_BAK_KEEP)
shutil.rmtree(tmp)
print("ALL OK" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)
