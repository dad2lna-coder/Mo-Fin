import re, subprocess, sys, urllib.parse as up
base = sys.argv[1]            # e.g. http://127.0.0.1:8080  or  https://example.com:8443
extra = sys.argv[2:]          # extra curl args
strip = base.endswith(":8080")  # direct to container: Caddy prefix not present
def url(path):
    if strip and path.startswith("/mofin/pluto"): path = path[len("/mofin/pluto"):]
    return base + path
def get(path, hdr=None, maxb=None):
    cmd = ["curl", "-s", "-D", "-", "-o", "/tmp/e2e.body", "--max-time", "25"] + extra
    if hdr: cmd += ["-H", hdr]
    if maxb: cmd += ["-r", "0-%d" % (maxb-1)]
    h = subprocess.run(cmd + [url(path)], capture_output=True, text=True).stdout
    body = open("/tmp/e2e.body", "rb").read()
    status = int(h.split()[1]) if h else 0
    heads = {l.split(":",1)[0].lower(): l.split(":",1)[1].strip() for l in h.splitlines()[1:] if ":" in l}
    return status, heads, body
def uris(text):
    out = []
    for l in text.splitlines():
        l = l.strip()
        if not l: continue
        if l.startswith("#"): out += re.findall(r'URI="([^"]*)"', l)
        else: out.append(l)
    return out
def short(u): 
    t = up.parse_qs(up.urlsplit(u).query).get("u", [u])[0]
    s = up.urlsplit(t); return s.hostname + s.path[:70]
ok = True
def check(name, cond, info=""):
    global ok; ok &= bool(cond); print(("PASS " if cond else "FAIL ") + name, info)
s, h, b = get("/mofin/pluto/plu-561d7d484dc7c8770484914a.m3u8")
m = b.decode()
check("master 200", s == 200, "%s ct=%s cc=%s" % (s, h.get("content-type"), h.get("cache-control")))
check("master no-store", h.get("cache-control") == "no-store")
us = uris(m)
check("all %d master URIs under /mofin/pluto/f?u=" % len(us), us and all(u.startswith("/mofin/pluto/f?u=") for u in us))
subs = [re.search(r'URI="([^"]*)"', l).group(1) for l in m.splitlines() if "TYPE=SUBTITLES" in l and 'URI="' in l]
print("  subtitle renditions:", [re.search(r'NAME="([^"]*)"', l).group(1) + "/" + (re.search(r'LANGUAGE="([^"]*)"', l) or [None, "-"])[1] for l in m.splitlines() if "TYPE=SUBTITLES" in l])
var = [u for l, u in zip(m.splitlines(), m.splitlines()[1:]) if l.startswith("#EXT-X-STREAM-INF")][0]
s, h, b = get(var); v = b.decode()
check("media playlist 200", s == 200 and v.startswith("#EXTM3U"), "%s %s" % (s, short(var)))
vu = uris(v)
check("all %d media URIs proxied" % len(vu), vu and all(u.startswith("/mofin/pluto/f?u=") for u in vu))
print("  media hosts:", sorted({up.urlsplit(up.parse_qs(up.urlsplit(u).query)["u"][0]).hostname for u in vu}))
seg = [u for u in vu if ".ts" in u or ".m4s" in u or ".aac" in u or ".mp4" in u][0]
s, h, b = get(seg)
check("segment 200", s == 200 and len(b) > 1000, "%s ct=%s len=%d %s" % (s, h.get("content-type"), len(b), short(seg)))
segbody = b
s, h, b = get(seg, maxb=1000)
check("segment Range -> 206", s == 206 and len(b) == 1000, "%s %s" % (s, h.get("content-range")))
keys = [u for l in v.splitlines() if l.startswith("#EXT-X-KEY") for u in re.findall(r'URI="([^"]*)"', l)]
if keys:
    s, h, b = get(keys[0]); check("AES key 200 (16 bytes)", s == 200 and len(b) == 16, "%s len=%d" % (s, len(b)))
    kl = [l for l in v.splitlines() if l.startswith("#EXT-X-KEY")][0]
    m_iv = re.search(r"IV=0x([0-9A-Fa-f]+)", kl)
    m_seq = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", v)
    # No IV attribute: HLS uses the media sequence number of the first segment.
    iv = m_iv.group(1) if m_iv else "%032x" % int(m_seq.group(1) if m_seq else 0)
    dec = subprocess.run(["openssl", "enc", "-d", "-aes-128-cbc", "-K", b.hex(), "-iv", iv], input=segbody, capture_output=True).stdout
    check("segment decrypts to MPEG-TS (0x47 sync)", dec[:1] == b"\x47" and dec[188:189] == b"\x47", "first byte %r" % dec[:1])
if subs:
    s, h, b = get(subs[0]); t = b.decode("utf-8", "replace")
    check("subtitle playlist 200", s == 200 and t.startswith("#EXTM3U"), "%s %s" % (s, short(subs[0])))
    su = uris(t); check("all %d subtitle URIs proxied" % len(su), su and all(u.startswith("/mofin/pluto/f?u=") for u in su))
    vtt = su[-1]
    s, h, b = get(vtt); check("one WebVTT file", s == 200 and b.lstrip(b"\xef\xbb\xbf").startswith(b"WEBVTT"), "%s ct=%s %s" % (s, h.get("content-type"), short(vtt)))
for bad in ["https://example.com/", "https://pluto.tv.example.com/x", "http://169.254.169.254/", "file:///etc/passwd", "http://dispatcharr:9191/"]:
    s, _, _ = get("/mofin/pluto/f?u=" + up.quote(bad, safe=""))
    check("403 for %s" % bad, s == 403, s)
print("ALL OK" if ok else "SOME FAILED")
