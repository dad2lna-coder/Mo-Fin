import gzip, re, ssl, sys, urllib.request, urllib.error, xml.etree.ElementTree as ET, io, http.client
HOST = __import__("os").environ.get("FREETV_E2E_HOST", "example.com"); IP = __import__("os").environ.get("FREETV_E2E_IP", "127.0.0.1")
ctx = ssl.create_default_context()
class Conn(http.client.HTTPSConnection):
    def connect(self):
        import socket
        self.sock = ctx.wrap_socket(socket.create_connection((IP, 443), 20), server_hostname=HOST)
def get(path, method="GET", headers=None, body=None, limit=None):
    c = Conn(HOST, 443, context=ctx); h = {"Host": HOST, "Origin": "https://" + HOST}; h.update(headers or {})
    c.request(method, path, body=body, headers=h); r = c.getresponse()
    data = r.read(limit) if limit else r.read(); c.close(); return r.status, dict((k.lower(), v) for k, v in r.getheaders()), data
ok = True
def check(cond, msg):
    global ok; ok &= bool(cond); print(("PASS " if cond else "FAIL ") + msg)
st, h, pl = get("/mofin/free/playlist.m3u"); pl = pl.decode()
ids = re.findall(r'tvg-id="([^"]+)"', pl); urls = [l for l in pl.splitlines() if l.startswith("https://")]
check(st == 200 and pl.startswith("#EXTM3U") and len(ids) == len(urls), "playlist.m3u %d channels" % len(ids))
from collections import Counter; print("     per provider:", dict(Counter(i.split("-")[0] for i in ids)))
print("     sample:", pl.splitlines()[1][:160])
for prov in sys.argv[1:]:
    cid = next((i for i in ids if i.startswith(prov + "-")), None)
    if not cid: check(False, prov + " no selected channel"); continue
    st, h, m = get("/mofin/free/s/%s.m3u8" % cid); m = m.decode("utf-8", "replace")
    leaks = [l for l in m.splitlines() if l.strip() and not l.startswith("#") and not l.startswith("/mofin/free/r?")] + \
            [u for u in re.findall(r'URI="([^"]*)"', m) if not u.startswith(("/mofin/free/r?", "data:", "skd:"))]
    check(st == 200 and m.startswith("#EXTM3U") and not leaks and h.get("access-control-allow-origin") == "*" and "no-store" in h.get("cache-control", ""),
          "%s master %s (%d lines, CORS %s, %s)" % (prov, cid, len(m.splitlines()), h.get("access-control-allow-origin"), h.get("cache-control")))
    pl2 = m; depth = 0
    while "#EXT-X-STREAM-INF" in pl2 and depth < 3:
        var = next(l for l, prev in zip(pl2.splitlines()[1:], pl2.splitlines()) if prev.startswith("#EXT-X-STREAM-INF"))
        st, h, pl2 = get(var); pl2 = pl2.decode("utf-8", "replace"); depth += 1
        check(st == 200 and "#EXTINF" in pl2 or "#EXT-X-STREAM-INF" in pl2, "%s variant playlist %d" % (prov, st))
    keys = re.findall(r'#EXT-X-KEY:[^\n]*URI="(/mofin/free/r\?[^"]+)"', pl2)
    if keys:
        st, h, k = get(keys[0]); check(st == 200 and len(k) == 16, "%s AES key via relay %d (%d bytes)" % (prov, st, len(k)))
    seg = next((l for l in pl2.splitlines() if l.startswith("/mofin/free/r?")), None)
    st, h, d = get(seg, limit=188 * 400)
    check(st in (200, 206) and len(d) > 1000 and h.get("access-control-allow-origin") == "*",
          "%s segment %d %s first %d bytes%s" % (prov, st, h.get("content-type"), len(d), " (TS sync ok)" if d[:1] == b"G" else ""))
    subs = re.findall(r'TYPE=SUBTITLES[^\n]*URI="([^"]+)"', m); cc = "CLOSED-CAPTIONS" in m
    print("     captions: %s%s" % ("WebVTT x%d " % len(subs) if subs else "", "CEA-608 declared" if cc else ""))
st, h, g = get("/mofin/free/guide.xml", headers={"Accept-Encoding": "gzip"})
raw = gzip.decompress(g) if h.get("content-encoding") == "gzip" else g
root = ET.fromstring(raw); gch = {c.get("id") for c in root.findall("channel")}; withp = {p.get("channel") for p in root.findall("programme")}
check(st == 200 and h.get("content-encoding") == "gzip", "guide.xml %d gzip %d KB raw %d KB, %d channels %d programmes" % (st, len(g) // 1024, len(raw) // 1024, len(gch), len(root.findall("programme"))))
m1 = sum(1 for i in ids if i in gch); m2 = sum(1 for i in ids if i in withp)
check(m1 == len(ids), "M3U->guide id match %d/%d (%.1f%%); with programmes now..+12h %d/%d (%.1f%%)" % (m1, len(ids), 100.0 * m1 / max(1, len(ids)), m2, len(ids), 100.0 * m2 / max(1, len(ids))))
print("     no programmes:", [i for i in ids if i not in withp][:12])
st, h, _ = get("/mofin/free/guide.xml", headers={"Accept-Encoding": "gzip", "If-None-Match": h.get("etag", "")}); check(st == 304, "guide ETag 304")
for path, meth in (("/mofin/free/pick", "GET"), ("/mofin/free/pick/api/state", "GET"), ("/mofin/free/pick/api/save", "POST")):
    st, _, _ = get(path, meth, {"Content-Type": "application/json", "X-Mofin-Pick": "1", "X-Real-IP": "192.168.1.5", "X-Forwarded-For": "192.168.1.5"}, b'{"channels":{}}' if meth == "POST" else None)
    check(st == 403, "non-LAN %s %s -> %d" % (meth, path, st))
for path, want in (("/mofin/free/r?u=aHR0cDovLzE2OS4yNTQuMTY5LjI1NC8&s=AAAAAAAAAAAAAAAAAAAAAA", 403), ("/mofin/free/s/plu-doesnotexist.m3u8", 404), ("/mofin/free/s/zzz-1.m3u8", 404), ("/mofin/free/nope", 404)):
    st, _, _ = get(path); check(st == want, "%s -> %d" % (path.split("&")[0][:60], st))
print("ALL OK" if ok else "SOME FAILED")
