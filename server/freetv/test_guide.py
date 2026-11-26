#!/usr/bin/env python3
"""Guide trim, last-known-good, and stack fallback. No internet.
Run: python3 test_guide.py"""
import io
import sys
import time

sys.path.insert(0, __file__.rsplit("/", 1)[0] if "/" in __file__ else ".")
import freetv as F

ok = True


def check(cond, msg):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + msg)


def ts(t):
    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(t)).encode()


def one(start, stop, title):
    return F.Programmes([(start, stop, b' start="%s" stop="%s"><title>%s</title></programme>'
                          % (ts(start), ts(stop), title.encode()))])


def titles(plist):
    if not plist:
        return []
    return [m.decode() for m in __import__("re").findall(rb"<title>(.*?)</title>", plist.blob)]


# --- slim_inner ---------------------------------------------------------------
inner = (b"<title>Show</title>"
         b"<sub-title>S1 E17 - The One</sub-title>"
         b"<sub-title>Show</sub-title>"
         b"<date>00010101</date><date>19700101</date><date>19951215</date><date>1999</date><date>nope</date>"
         b'<icon src="http://img/a.jpg"/>'
         b'<rating system="US"><value>TV-PG</value></rating>'
         b"<series-id>99</series-id>"
         b'<episode-num system="pluto">x</episode-num>'
         b"<desc>Hello</desc>")
out = F.slim_inner(inner)
check(b"<title>Show</title>" in out, "title kept")
check(b"<sub-title>The One</sub-title>" in out and b"S1 E17" not in out, "S1 E17 prefix stripped: %s" % out)
check(out.count(b"<sub-title") == 1, "sub-title equal to the title dropped")
check(b"00010101" not in out and b"19700101" not in out and b"nope" not in out, "junk dates dropped")
check(b"<date>19951215</date>" in out and b"<date>1999</date>" in out, "real dates kept")
check(b'<icon src="http://img/a.jpg"/>' in out, "icon passed through")
check(b"<rating" in out and b"TV-PG" in out, "rating passed through")
check(b"<series-id>99</series-id>" in out, "series-id passed through")
check(b'system="pluto"' not in out, "pluto episode-num still dropped")
check(b'<episode-num system="onscreen">S1E17</episode-num>' in out, "prefix became episode-num")

kept = F.slim_inner(b'<title>Show</title><sub-title lang="en">S2 E3 - Show</sub-title>'
                    b'<episode-num system="xmltv_ns">1.2.</episode-num>')
check(b"sub-title" not in kept and b'xmltv_ns">1.2.' in kept and b"onscreen" not in kept,
      "existing episode-num is not duplicated, empty remainder dropped: %s" % kept)
plain = F.slim_inner(b"<title>Show</title><sub-title>S1E17 - Pilot</sub-title>")
check(b"<sub-title>Pilot</sub-title>" in plain and b"S1E17</episode-num>" in plain, "S1E17 prefix: %s" % plain)
racer = F.slim_inner(
    b"<title>Speed Racer</title>"
    b"<sub-title>Speed Racer: S1 E17 - The Fire Race</sub-title>")
check(b"<sub-title>The Fire Race</sub-title>" in racer
      and b"S1 E17" not in racer
      and b'<episode-num system="onscreen">S1E17</episode-num>' in racer,
      "episode code after the show title: %s" % racer)

# --- last-known-good ----------------------------------------------------------
check(F.guide_refresh_ok(0, 0) and F.guide_refresh_ok(0, 4), "empty copy accepts a refresh")
check(F.guide_refresh_ok(10, 3) and not F.guide_refresh_ok(10, 2), "under 30% is rejected, 30% is kept")
check(not F.guide_refresh_ok(10, 0), "zero programmes does not replace a live guide")

now = time.time()


class Body:
    def __init__(self, data, headers=None):
        self.data = data
        self.pos = 0
        self.headers = headers or {}

    def read(self, n=-1):
        if n is None or n < 0:
            n = len(self.data) - self.pos
        chunk = self.data[self.pos:self.pos + n]
        self.pos += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def guide_xml(names, shift=0):
    parts = [b'<tv><channel id="abc"><display-name>A</display-name></channel>']
    for i, name in enumerate(names):
        s, e = now + shift + i * 1800, now + shift + (i + 1) * 1800
        parts.append(b'<programme start="%s" stop="%s" channel="abc"><title>%s</title></programme>'
                     % (ts(s), ts(e), name.encode()))
    parts.append(b"</tv>")
    return b"".join(parts)


def load(p, names):
    ids, progs = F.scan_guide([guide_xml(names)], {"abc"}, now - F.PAST - 3600, now + F.FUTURE + 6 * 3600)
    p.channels = {"abc": {"name": "A", "logo": "", "cat": "", "chno": "", "drm": False}}
    p.guide_ids, p.progs = ids, progs


p = F.Provider("t", "zz", "Test", "http://list.test/a.m3u", "m3u", "http://guide.test/a.xml")
load(p, ["A%d" % i for i in range(10)])
check(F.programmes_in_window(p.progs, now) == 10, "ten programmes in the served window")
old_blob = p.progs["abc"].blob
feeds = {"guide": guide_xml(["Only"])}


def fake_open(url, etag=None):
    if url.startswith("http://list"):
        return Body(b'#EXTM3U\n#EXTINF:-1 tvg-id="abc" tvg-name="A",A\nhttp://x\n')
    return Body(feeds["guide"], {"ETag": '"bad"'})


F.open_source = fake_open
err = io.StringIO()
old_err = sys.stderr
sys.stderr = err
try:
    p._refresh()
finally:
    sys.stderr = old_err
check(p.progs["abc"].blob == old_blob, "thin refresh keeps the old programmes")
check("WARNING" in err.getvalue() and "last-known-good" in err.getvalue(), "thin refresh logs a warning")
check(p.guide_etag == '"bad"', "bad etag is remembered so the same file is not a wipe")

feeds["guide"] = guide_xml(["N%d" % i for i in range(8)])
p.guide_etag = None
p._refresh()
check(titles(p.progs.get("abc"))[:2] == ["N0", "N1"], "a full enough refresh replaces the copy: %s" % titles(p.progs.get("abc"))[:4])

load(p, ["A%d" % i for i in range(10)])
feeds["guide"] = b'<tv><channel id="abc"><display-name>A</display-name></channel></tv>'
p.guide_etag = None
kept_blob = p.progs["abc"].blob
p._refresh()
check(p.progs["abc"].blob == kept_blob, "a guide with no programmes for the window does not wipe")

# --- stack fallback -----------------------------------------------------------
base = int(now)
plu, stvp = F.BY_PREFIX["plu"], F.BY_PREFIX["stvp"]
plu.channels["ga"] = {"name": "P", "logo": "http://l/p", "cat": "", "chno": "", "drm": False}
stvp.channels["gb"] = {"name": "S", "logo": "http://l/s", "cat": "", "chno": "", "drm": False}
plu.progs["ga"] = one(base, base + 3600, "Primary")
stvp.progs["gb"] = F.Programmes([
    (base, base + 1800, one(base, base + 1800, "Overlap").blob),
    (base + 3600, base + 7200, one(base + 3600, base + 7200, "Fill").blob),
])
# one() returns Programmes whose blob is the element. pieces() yields that.
# The second constructor above stuffed a Programmes.blob (which is the element)
# as the element. Good if one().blob is a single element. It is.

merged = F.stack_programmes({"primary": "plu-ga", "members": ["stvp-gb", "plu-ga"]}, {})
check(titles(merged) == ["Primary", "Fill"], "primary kept, overlap dropped, gap filled: %s" % titles(merged))

plu.progs["ga"] = F.Programmes([])
only = F.stack_programmes({"primary": "plu-ga", "members": ["plu-ga", "stvp-gb"]}, {})
check(titles(only) == ["Overlap", "Fill"], "blank primary uses the next member: %s" % titles(only))

body, nch, nprog = F.build_xmltv([
    ("stack-x", {"name": "Stack", "logo": ""},
     F.merge_programmes([merged, one(base + 20 * 3600, base + 21 * 3600, "Far")])),
], base + 10)
check(nprog == 2 and b"Primary" in body and b"Fill" in body and b"Far" not in body,
      "served window keeps the gap fill and drops programmes past it")
body, nch, nprog = F.build_xmltv([("stack-x", {"name": "Stack", "logo": ""}, merged)], base + 7 * 3600)
check(b'channel="stack-x"' in body and b"Fill" in body and b"Primary" not in body,
      "after the primary ends, the backup programme is still on the stack id")

print("ALL OK" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
