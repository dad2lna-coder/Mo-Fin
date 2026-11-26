#!/usr/bin/env python3
"""Offline tests for the picker's language filter/override and Auto-group (no internet, no Plex).
Run: python3 test_langgroup.py   (next to freetv.py and pick.html)"""
import json, os, sys, tempfile, threading, time, urllib.request, urllib.error
tmp = tempfile.mkdtemp()
os.environ.update(DATA_DIR=tmp, PICK_NETS="192.168.1.0/24", TRUSTED_PEERS="127.0.0.1/32",
                  DIRECT_PEERS="", ENABLE_PLEX="1")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import freetv as F

F.public_target = lambda url: "x"
F.host_matches = lambda h, s: True
F.KEY = b"x" * 32
now = time.time()
for p in F.PROVIDERS:
    p.template = "http://127.0.0.1:9/" + p.prefix + "-{id}"
    p.fresh_at = p.tried_at = p.loaded_at = now
    p.channels = {}
    p.progs = {}
    p.version = getattr(p, "version", 0) + 1


def ch(prefix, cid, name, cat="", chno="", **kw):
    d = {"name": name, "logo": "", "cat": cat, "chno": chno, "drm": False}
    d.update(kw)
    F.BY_PREFIX[prefix].channels[cid] = d


ch("plu", "cnn", "CNN Headlines", "News + Opinion", "10",
   desc="The top stories of the day with the latest news from around the world and what it means for you.")
ch("plu", "fut", "Fútbol Latino", "En Español", "11")
ch("plu", "mv", "Action Movies", "Movies", "12")
ch("plu", "mv2", "Movie Classics", "Movies", "13")
ch("plu", "cops", "Cops", "Crime", "14")
ch("plu", "kor", "KBS World", "", "15", tlang="ko")
ch("plu", "zz", "Qwxz", "", "16")
ch("stvp", "nat", "Wild Nature", "Nature", "20")
ch("stvp", "esn", "Noticias Ahora", "", "21",
   desc="Las noticias más importantes del día con los mejores reporteros de la región para toda la familia y los niños.")
sel = {"plu-cnn": {"on": True}, "plu-fut": {"on": True, "group": "Sports"}, "plu-mv": {"on": True, "group": "Movie"},
       "plu-mv2": {"on": True, "group": "Movies"}, "plu-cops": {"on": True, "group": "My Faves"},
       "plu-kor": {"on": True}, "plu-zz": {"on": True, "group": "Other"}, "stvp-esn": {"on": True, "chno": "77"}}
stack = {"name": "Nature", "members": ["stvp-nat"], "primary": "stvp-nat", "record": "stvp-nat", "on": True}
F.save_selection(sel, [stack])
srv = F.Server(("127.0.0.1", 0), F.Handler); threading.Thread(target=srv.serve_forever, daemon=True).start()
B = "http://127.0.0.1:%d/mofin/free" % srv.server_port
ok = True


def check(c, msg):
    global ok; ok &= bool(c); print(("PASS " if c else "FAIL ") + msg)


def req(path, method="GET", body=None, hdr=None):
    h = {"Content-Type": "application/json", "X-Real-IP": "192.168.1.50"}
    h.update(hdr or {})
    r = urllib.request.Request(B + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=30) as resp: return resp.status, resp.read()
    except urllib.error.HTTPError as e: return e.code, e.read()


def edit(body):
    s, b = req("/pick/api/edit", "POST", body, {"X-Mofin-Pick": "1"})
    return s, json.loads(b)


def state():
    return json.loads(req("/pick/api/state")[1])


def disk():
    return json.load(open(os.path.join(tmp, "selection.json")))


def onchno(d):
    return {k: (v.get("on"), v.get("chno")) for k, v in d["channels"].items()}, \
           [(s.get("id"), s.get("on"), s.get("chno")) for s in d["stacks"]]


# --- detection ---
m = F.provider_meta(F.BY_PREFIX["plu"])
check(m["fut"][0] == "es", "Spanish from name/category (Fútbol Latino)")
check(m["kor"][:2] == ("ko", "tag"), "tvg-language tag wins (KBS -> ko)")
check(m["cnn"][0] == "en", "English channel detected")
check(m["zz"][0] == "", "no evidence -> Unknown")
check(F.provider_meta(F.BY_PREFIX["stvp"])["esn"][0] == "es", "Spanish from description text")
check(m["cnn"][2] == "News" and m["mv"][2] == "Movies", "genres from source category")
check(F.detect_genre({"name": "Classic Westerns", "cat": ""}, [], [])[0] == "Westerns", "genre from name keyword")
check(F.text_lang("the and of this with for news") in ("en", ""), "text_lang tolerant")

# --- state ---
S = state()
byid = {c["id"]: c for c in S["channels"]}
check(byid["plu-fut"].get("la") == "es", "state carries la")
check(["es", "Spanish"] in S["langs"] or any(x[0] == "es" for x in S["langs"]), "state carries langs list")
check(S.get("gundo") is None, "no auto-group undo yet")

# --- lang op ---
s, j = edit({"op": "lang", "ids": ["plu-zz", "plu-cnn"], "lang": "fr"})
check(s == 200 and j["changed"] == 2, "lang op sets 2")
check(disk()["channels"]["plu-zz"].get("lang") == "fr", "lang persisted in selection.json")
check(disk()["channels"]["plu-zz"].get("on") is True and disk()["channels"]["plu-zz"].get("group") == "Other",
      "lang op keeps on/group")
s, j = edit({"op": "lang", "ids": ["stvp-nat"], "lang": "de"})   # channel not in selection
check(s == 200 and disk()["channels"].get("stvp-nat", {}).get("lang") == "de", "lang on a not-yet-selected channel")
s, j = edit({"op": "lang", "ids": ["stvp-nat"], "lang": ""})
check(s == 200 and "stvp-nat" not in disk()["channels"], "clearing lang drops the empty entry")
s, j = edit({"op": "lang", "ids": ["plu-cnn"], "lang": ""})
check("lang" not in disk()["channels"]["plu-cnn"], "lang cleared back to auto")
s, j = edit({"op": "lang", "ids": ["plu-cnn"], "lang": "xx"})
check(s == 400, "unknown language rejected")
check(F.clean_selection({"plu-a": {"on": True, "lang": "es"}, "plu-b": {"lang": "zz"}}) == {"plu-a": {"on": True, "lang": "es"}},
      "clean_selection keeps valid lang only")
check(F.clean_stacks([{"name": "S", "members": ["plu-a", "plu-b"], "lang": "es"}])[0].get("lang") == "es",
      "clean_stacks keeps lang")
s, b = req("/pick/api/save", "POST", {"channels": {"plu-kor": {"on": True, "lang": "ja"}, **{k: v for k, v in disk()["channels"].items() if k != "plu-kor"}},
                                      "stacks": disk()["stacks"]}, {"X-Mofin-Pick": "1"})
check(s == 200 and disk()["channels"]["plu-kor"].get("lang") == "ja", "Save keeps per-row lang")
edit({"op": "lang", "ids": ["plu-kor"], "lang": ""})

# --- autogroup dry run ---
before = json.dumps(disk(), sort_keys=True)
s, j = edit({"op": "autogroup", "dry": True})
check(s == 200 and json.dumps(disk(), sort_keys=True) == before, "dry run changes nothing")
rows = {r["id"]: r for r in j["rows"]}
check(j["merge"].get("Movie") == "Movies", "Movie -> Movies near-duplicate merge")
check(rows.get("plu-mv", {}).get("sug") == "Movies" and rows["plu-mv"]["checked"], "Movie row ticked to Movies")
check("plu-mv2" not in rows, "already-Movies row not listed")
check(rows.get("plu-cnn", {}).get("sug") == "News" and rows["plu-cnn"]["checked"], "ungrouped CNN -> News, ticked")
check("plu-cops" not in rows, "only_ungrouped skips custom groups")
check("plu-fut" not in rows, "only_ungrouped skips Sports channel")
check(rows.get("plu-zz", {}).get("sug") == "" and not rows["plu-zz"]["checked"], "Other with no idea -> unticked blank")
check(all(r["sug"] != "Spanish" and "Latino" not in r["sug"] for r in j["rows"]), "Spanish is not a group")
check(not any(r["id"] == "stvp-nat" for r in j["rows"]), "stack members are not listed")
check(any(r["id"].startswith("stack-") and r["sug"] == "Nature & History" for r in j["rows"]), "stack gets a suggestion")
s, j2 = edit({"op": "autogroup", "dry": True, "only_ungrouped": False})
r2 = {r["id"]: r for r in j2["rows"]}
check("plu-cops" in r2 and not r2["plu-cops"]["checked"], "all mode lists custom group unticked")
s, j3 = edit({"op": "autogroup", "dry": True, "scope": "ids", "ids": ["plu-cnn"]})
check([r["id"] for r in j3["rows"]] == ["plu-cnn"], "scope ids limits rows")

# --- apply ---
oc = onchno(disk())
assign = {r["id"]: r["sug"] for r in j["rows"] if r["checked"] and r["sug"]}
assign["plu-zz"] = "Comedy"
s, j = edit({"op": "autogroup", "assign": assign})
d = disk()
check(s == 200 and j["moved"] == len(assign), "apply moved %d" % len(assign))
check(d["channels"]["plu-cnn"]["group"] == "News" and d["channels"]["plu-mv"]["group"] == "Movies"
      and d["channels"]["plu-zz"]["group"] == "Comedy", "groups written")
check(onchno(d) == oc, "apply leaves on/off and numbers alone")
check(d["channels"]["plu-cops"]["group"] == "My Faves", "untouched custom group")
st = state()
check(st.get("gundo") and st["gundo"]["n"] == len(assign), "state shows auto-group undo")
s, j = edit({"op": "autogroup", "assign": {}})
check(s == 400, "empty assign rejected")
s, j = edit({"op": "autogroup", "assign": {"stvp-nat": "News"}})
check(s == 409, "stack member can't be grouped directly")

# --- undo ---
s, j = edit({"op": "undo_autogroup"})
d = disk()
check(s == 200 and j["undone"] == len(assign), "undo restored %d" % len(assign))
check("group" not in d["channels"]["plu-cnn"] and d["channels"]["plu-mv"]["group"] == "Movie"
      and d["channels"]["plu-zz"]["group"] == "Other", "old groups back")
check(onchno(d) == oc, "undo leaves on/off and numbers alone")
check(state().get("gundo") is None, "undo cleared")
s, j = edit({"op": "undo_autogroup"})
check(s == 409, "nothing left to undo")

# --- page ---
html = req("/pick")[1].decode()
check('id="lang"' in html and 'id="agb"' in html and 'id="gundob"' in html and 'class="lq"' in html,
      "pick.html has language filter, override and auto-group")
srv.shutdown()
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
