#!/usr/bin/env python3
"""Guide trim, last-known-good, stack fallback, and TMDB gap fill. No internet.
Run: python3 test_guide.py"""
import hashlib
import io
import os
import sys
import tempfile
import threading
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

# --- tmdb enrichment (no network; TMDB_FETCH is the only client) ---------------
secret = "tmdb-test-key-should-not-leak"
tmp = tempfile.mkdtemp(prefix="freetv-tmdb-")
old_data = os.environ.get("DATA_DIR")
os.environ["DATA_DIR"] = tmp
os.environ.pop("TMDB_API_KEY", None)
F.TMDB_CACHE = None
F.TMDB_FETCH = None
held = []


def q(title, season=None, episode=None, year=None):
    return {"title": title, "search": F.clean_guide_title(title), "season": season,
            "episode": episode, "year": year if year is not None else F.extract_guide_year(title)}


def elem(title, extra=b""):
    return b' start="20261127000000 +0000" stop="20261127003000 +0000"><title>%s</title>%s</programme>' % (
        title.encode(), extra)


try:
    check(F.normalize_guide_title("New: The Office (HD) S6E19") == "the office", "broadcast tags stripped")
    check(F.clean_guide_title("New: The Office (HD) S6E19") == "The Office", "search title keeps case")
    check(F.normalize_guide_title("Live: Cops 6x12 (HDTV)") == "cops", "6x12 and hdtv stripped")
    check(F.normalize_guide_title("Premiere: Grey's Anatomy Season 2 Episode 5") == "greys anatomy",
          "season words and apostrophe stripped")
    check(F.normalize_guide_title("Encore: The Office (1080p)") == "the office", "encore and 1080p stripped")
    check(F.extract_guide_year("The Office (2005)") == 2005, "parenthesised year")
    check(F.extract_guide_year("1917") is None, "a bare year is not a year tag")
    check(F.parse_season_episode("The Office S6E19") == (6, 19), "S6E19")
    check(F.parse_season_episode("Cops 6x12") == (6, 12), "6x12")
    check(F.parse_season_episode("Season 2 Episode 5") == (2, 5), "season words")
    check(F.parse_episode_num("5.18.", "xmltv_ns") == (6, 19), "xmltv_ns is zero-based")
    check(F.parse_episode_num("S06E19", "onscreen") == (6, 19), "onscreen S06E19")
    check(F.guide_cache_key(q("New: The Office (HD)")) == F.guide_cache_key(q("The Office")) == "the office",
          "same cleaned title shares a cache key")
    check(F.guide_cache_key(q("The Office", season=2, episode=5)) == "the office|2|5", "episode cache key")

    check(F.titles_confidently_match("The Office", "The Office"), "exact title")
    check(F.titles_confidently_match("The Office", "Office"), "the-prefix is the same show")
    check(not F.titles_confidently_match("Law & Order", "Law & Order: SVU"), "spin-off is not a match")
    check(not F.titles_confidently_match("Cops", "Cops Reloaded"), "reloaded is not a match")
    check(not F.titles_confidently_match("Star Trek", "Star Wars"), "different shows under the threshold")
    check(not F.titles_confidently_match("The Office", "The Office", 2005, 2013), "year outside plus or minus one")
    check(F.titles_confidently_match("The Office", "The Office", 2005, 2006), "year within plus or minus one")

    office_tv = {"id": 2, "media": "tv", "title": "The Office", "year": 2005}
    office_movie = {"id": 1, "media": "movie", "title": "The Office", "year": 2005}
    check(F.pick_guide_match(q("The Office"), [office_movie, office_tv])["id"] == 2, "TV wins over movie")
    check(F.pick_guide_match(q("The Office", season=2, episode=1), [office_movie]) is None,
          "a known episode never takes a movie")
    check(F.pick_guide_match(q("Dune"), [{"id": 8, "media": "movie", "title": "Dune", "year": 2021}])["media"] == "movie",
          "movie is the fallback")
    check(F.pick_guide_match(q("The Office"), [
        {"id": 3, "media": "tv", "title": "The Office: An American Workplace Extra", "year": None}]) is None,
          "a longer title is not a match")
    check(F.pick_guide_match(q("The Office"), [
        {"id": 10, "media": "tv", "title": "The Office", "year": 2005},
        {"id": 11, "media": "tv", "title": "The Office", "year": 2001}]) is None,
          "two confident shows are a miss")
    check(F.pick_guide_match(q("The Office (2005)"), [
        {"id": 10, "media": "tv", "title": "The Office", "year": 2005},
        {"id": 11, "media": "tv", "title": "The Office", "year": 2001}])["id"] == 10,
          "year tolerance keeps the matching office")

    slimed = F.slim_inner(b"<title>Show</title>"
                          b"<credits><actor>Amy</actor><actor>Jim</actor></credits>"
                          b"<star-rating><value>8.1/10</value></star-rating>"
                          b"<url>http://drop.example/x</url>")
    check(b"<credits><actor>Amy</actor><actor>Jim</actor></credits>" in slimed, "credits survive slim_inner")
    check(b"<star-rating><value>8.1/10</value></star-rating>" in slimed, "star-rating survives slim_inner")
    check(b"<url>" not in slimed, "unknown tags are still dropped")
    check(b"<title>Show</title>" in slimed, "title still kept beside credits")

    calls = []

    def office_fetch(path, query):
        calls.append((path, query.get("query")))
        check("api_key" not in query, "fetch hook does not receive the key")
        check(secret not in repr(query), "key is not in the query")
        if path == "/3/search/multi":
            if query.get("query") == "Cops":
                return {"results": [{"id": 4, "media_type": "tv", "name": "Cops Reloaded"}]}
            return {"results": [
                {"id": 1, "media_type": "movie", "title": "The Office", "release_date": "2005-01-01"},
                {"id": 2, "media_type": "tv", "name": "The Office", "first_air_date": "2005-03-24"},
            ]}
        if "/episode/" in path:
            return {"name": "Stress Relief", "overview": "Dwight starts a fire in the office and everyone leaves.",
                    "still_path": "/still.jpg",
                    "credits": {"cast": [{"name": "Steve Carell", "order": 0},
                                         {"name": "Mindy Kaling", "order": 1}]}}
        return {"name": "The Office", "first_air_date": "2005-03-24",
                "overview": "A mockumentary on a group of typical office workers, where the workday consists of "
                            "ego clashes, inappropriate behavior, and tedium. " * 8,
                "vote_average": 8.6,
                "genres": [{"name": "Comedy"}, {"name": "Drama"}],
                "poster_path": "/poster.jpg",
                "credits": {"cast": [{"name": "Steve Carell", "order": 0},
                                     {"name": "John Krasinski", "order": 1},
                                     {"name": "Jenna Fischer", "order": 2},
                                     {"name": "Rainn Wilson", "order": 3},
                                     {"name": "Extra Person", "order": 4}]}}

    F.TMDB_FETCH = office_fetch
    bare = elem("The Office", b'<episode-num system="onscreen">S5E13</episode-num><live/>')
    other = elem("The Office", b'<episode-num system="onscreen">S5E14</episode-num>')
    cache = F.TmdbCache(None)
    client = F.TmdbClient("", cache)
    check(client.enrich_element(bare) == bare and calls == [], "no key leaves the programme unchanged")

    client = F.TmdbClient(secret, cache)
    plist = F.Programmes([(1, 2, bare), (2, 3, other)])
    enriched = client.enrich_programmes(plist)
    paths = [c[0] for c in calls]
    check(paths.count("/3/search/multi") == 1, "search is deduped by cleaned title: %s" % paths)
    check(paths.count("/3/tv/2") == 1, "show details are fetched once")
    check(sum(1 for pth in paths if "/episode/" in pth) == 2, "each episode is its own lookup")
    check("/3/movie/1" not in paths, "TV wins, so the movie is not fetched")
    blob = enriched.blob
    check(b"<title>The Office</title>" in blob, "title is not overwritten")
    check(b"<live/>" in blob, "live flag is kept")
    check(b"https://image.tmdb.org/t/p/w300/still.jpg" in blob, "episode still is w300")
    check(b"/original/" not in blob and b"/w780" not in blob and b"/w1280" not in blob, "no large image URL")
    check(b"Dwight starts a fire" in blob, "episode overview fills a missing desc")
    check(b"<category>Comedy</category>" in blob and b"<category>Drama</category>" in blob, "categories filled")
    check(b"<date>2005</date>" in blob, "year filled")
    check(b"<sub-title>Stress Relief</sub-title>" in blob, "episode name fills an empty sub-title")
    check(b"<actor>Steve Carell</actor>" in blob and b"<actor>Mindy Kaling</actor>" in blob, "episode cast")
    check(b"Extra Person" not in blob and blob.count(b"<actor>") == 4, "about four actors")
    check(b"<star-rating><value>8.6/10</value></star-rating>" in blob, "star-rating from vote_average")
    check(secret.encode() not in blob, "key not in enriched xml")
    again = len(calls)
    check(client.enrich_element(bare) != bare, "cached hit still fills")
    check(len(calls) == again, "cached hit is not fetched again")

    short = elem("The Office", b"<desc>News</desc><episode-num system=\"onscreen\">S5E13</episode-num>")
    short_out = client.enrich_element(short)
    check(b">News</desc>" not in short_out and b"Dwight starts a fire" in short_out, "a very short desc is replaced")

    long_text = b"A careful synopsis that is already long enough to keep as the guide text."
    full = elem("The Office", b"<sub-title>The Fire</sub-title><desc>" + long_text + b"</desc>"
                b'<icon src="http://img/keep.jpg"/>'
                b"<category>Sitcom</category><date>2005</date>"
                b'<episode-num system="onscreen">S5E13</episode-num><live/>')
    full_out = client.enrich_element(full)
    check(b"<title>The Office</title>" in full_out and long_text in full_out, "a decent desc is kept")
    check(b"http://img/keep.jpg" in full_out and b"image.tmdb.org" not in full_out, "an existing icon is kept")
    check(b"<sub-title>The Fire</sub-title>" in full_out and b"Stress Relief" not in full_out,
          "an existing sub-title is kept")
    check(b"<category>Sitcom</category>" in full_out and b"Comedy" not in full_out, "an existing category is kept")
    check(full_out.count(b"<date>") == 1 and b"<date>2005</date>" in full_out, "an existing date is kept")
    check(b"<live/>" in full_out and b"Steve Carell" in full_out, "credits fill without touching the rest")
    inner = full_out.split(b">", 1)[1].rsplit(b"</programme>", 1)[0]
    roundtrip = F.slim_inner(inner)
    check(b"<credits>" in roundtrip and b"Steve Carell" in roundtrip and b"star-rating" in roundtrip,
          "enriched credits and star-rating survive slim_inner")

    weak_calls = []

    def weak_fetch(path, query):
        weak_calls.append(path)
        return {"results": [{"id": 4, "media_type": "tv", "name": "Cops Reloaded"}]}

    F.TMDB_FETCH = weak_fetch
    cops = elem("Cops")
    weak = F.TmdbClient(secret, F.TmdbCache(None))
    check(weak.enrich_element(cops) == cops, "a weak match does not change the programme")
    check(weak_calls == ["/3/search/multi"], "a weak match does not fetch details")
    check(weak.enrich_element(cops) == cops and weak_calls == ["/3/search/multi"], "a weak miss is cached")

    amb_calls = []

    def amb_fetch(path, query):
        amb_calls.append(path)
        return {"results": [
            {"id": 10, "media_type": "tv", "name": "The Office", "first_air_date": "2005-03-24"},
            {"id": 11, "media_type": "tv", "name": "The Office", "first_air_date": "2001-07-09"},
        ]}

    F.TMDB_FETCH = amb_fetch
    amb = F.TmdbClient(secret, F.TmdbCache(None))
    plain = elem("The Office")
    check(amb.enrich_element(plain) == plain, "an ambiguous title is not enriched")
    check(amb_calls == ["/3/search/multi"], "an ambiguous title does not fetch details")

    leak_calls = []

    def leak_fetch(path, query):
        leak_calls.append(path)
        raise RuntimeError("api_key=%s host=%s" % (secret, path))

    F.TMDB_FETCH = leak_fetch
    leak_cache = F.TmdbCache(os.path.join(tmp, "tmdb-cache.json"))
    err = io.StringIO()
    old_err = sys.stderr
    sys.stderr = err
    try:
        leaked = F.TmdbClient(secret, leak_cache).enrich_element(plain)
    finally:
        sys.stderr = old_err
    check(leaked == plain, "a failed lookup leaves the programme unchanged")
    check(secret not in err.getvalue(), "key not in log")
    leak_cache.save()
    cached_text = open(leak_cache.path, encoding="utf-8").read() if os.path.exists(leak_cache.path) else ""
    check(secret not in cached_text, "key not in the cache file")
    check(not cached_text or "api_key" not in cached_text, "cache does not store a request")

    # A hit whose text contains the key must not be written into the guide or the cache.
    def poison_fetch(path, query):
        if path == "/3/search/multi":
            return {"results": [{"id": 8, "media_type": "movie", "title": "Heat", "release_date": "1995-12-15"}]}
        return {"title": "Heat", "release_date": "1995-12-15", "overview": "hello " + secret + " there",
                "vote_average": 8.2, "genres": [{"name": "Crime"}], "poster_path": "/heat.jpg",
                "credits": {"cast": [{"name": secret, "order": 0}, {"name": "Al Pacino", "order": 1}]}}

    F.TMDB_FETCH = poison_fetch
    poison_cache = F.TmdbCache(os.path.join(tmp, "poison.json"))
    poison = F.TmdbClient(secret, poison_cache).enrich_element(elem("Heat"))
    check(secret.encode() not in poison, "key not copied from a TMDB field into xml")
    check(b"Al Pacino" in poison and b"<date>1995</date>" in poison, "other fields still fill")
    check(b"https://image.tmdb.org/t/p/w342/heat.jpg" in poison, "movie poster is w342")
    poison_cache.save()
    check(secret not in open(poison_cache.path, encoding="utf-8").read(), "key not stored in a hit")
    etag = '"%s"' % hashlib.sha1(poison).hexdigest()[:20]
    check(secret not in etag, "key not in the etag")

    clock = {"t": 1000.0}
    timed = F.TmdbCache(None, now=lambda: clock["t"], ttl=F.TMDB_TTL, max_items=2)
    timed.put("the office", {"title": "The Office", "overview": "x", "year": 2005})
    timed.put("missing", None)
    check(timed.get("the office")["title"] == "The Office", "cache returns a hit")
    check(timed.get("missing") is None, "a confident miss is stored")
    check(timed.get("never") is F._TMDB_MISSING, "an absent key is not a stored miss")
    clock["t"] += F.TMDB_TTL - 60
    check(isinstance(timed.get("the office"), dict), "cache is still inside 24 hours")
    clock["t"] += 120
    check(timed.get("the office") is F._TMDB_MISSING and timed.get("missing") is F._TMDB_MISSING,
          "cache expires at 24 hours")
    bounded = F.TmdbCache(None, now=lambda: clock.__setitem__("t", clock["t"] + 1) or clock["t"], max_items=2)
    bounded.put("a", None)
    bounded.put("b", None)
    bounded.put("c", None)
    check(len(bounded.items) == 2 and "a" not in bounded.items, "cache drops the oldest entry")

    # Last-known-good must not call TMDB, and a cold enrich must not block the refresh.
    os.environ["TMDB_API_KEY"] = secret
    thin_calls = {"n": 0}

    def thin_fetch(path, query):
        thin_calls["n"] += 1
        return {"results": []}

    F.TMDB_FETCH = thin_fetch
    F.TMDB_CACHE = None
    load(p, ["A%d" % i for i in range(10)])
    kept = p.progs["abc"].blob
    feeds["guide"] = guide_xml(["Only"])
    p.guide_etag = None
    p._tmdb_thread = None
    p._refresh()
    if getattr(p, "_tmdb_thread", None):
        held.append(p._tmdb_thread)
        p._tmdb_thread.join(1)
    check(p.progs["abc"].blob == kept, "thin refresh keeps last-known-good when a tmdb key is set")
    check(thin_calls["n"] == 0 and not getattr(p, "_tmdb_thread", None),
          "a rejected refresh does not call tmdb")

    go = threading.Event()
    seen = threading.Event()

    def blocking_fetch(path, query):
        if not seen.is_set():
            seen.set()
            go.wait(5)
        if path == "/3/search/multi":
            return office_fetch(path, query)
        return office_fetch(path, query)

    F.TMDB_FETCH = blocking_fetch
    F.TMDB_CACHE = None
    feeds["guide"] = (b'<tv><channel id="abc"><display-name>A</display-name></channel>'
                      b'<programme start="%s" stop="%s" channel="abc"><title>The Office</title>'
                      b'<episode-num system="onscreen">S5E13</episode-num><live/></programme></tv>'
                      % (ts(now), ts(now + 1800)))
    tp = F.Provider("enrich", "en", "Enrich", "http://list.test/a.m3u", "m3u", "http://guide.test/a.xml")
    t0 = time.time()
    tp._refresh()
    elapsed = time.time() - t0
    held.append(getattr(tp, "_tmdb_thread", None))
    check(elapsed < 1.5, "refresh does not wait for tmdb (%.2fs)" % elapsed)
    check(seen.wait(3), "enrichment started in the background")
    check(b"image.tmdb.org" not in tp.progs["abc"].blob, "the guide is served before tmdb returns")
    go.set()
    tp._tmdb_thread.join(3)
    done = tp.progs["abc"].blob
    check(b"https://image.tmdb.org/t/p/w300/still.jpg" in done, "enriched programmes are swapped in")
    check(b"Stress Relief" in done and b"<live/>" in done, "swap keeps the live flag and adds the episode")
    check(secret.encode() not in done, "key not in the swapped guide")
    body, _nch, nprog = F.build_xmltv([("en-abc", {"name": "A", "logo": ""}, tp.progs["abc"])], now + 10)
    guide_etag = '"%s"' % hashlib.sha1(body).hexdigest()[:20]
    check(nprog == 1 and b"Stress Relief" in body and secret.encode() not in body and secret not in guide_etag,
          "served xml and etag do not contain the key")
    disk = open(os.path.join(tmp, "tmdb-cache.json"), encoding="utf-8").read()
    check(secret not in disk and "api_key" not in disk, "disk cache has no key")
finally:
    go_set = globals().get("go")
    if go_set is not None:
        go_set.set()
    for thread in held:
        if thread is not None:
            thread.join(3)
    os.environ.pop("TMDB_API_KEY", None)
    F.TMDB_FETCH = None
    F.TMDB_CACHE = None
    if old_data is None:
        os.environ.pop("DATA_DIR", None)
    else:
        os.environ["DATA_DIR"] = old_data

print("ALL OK" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
