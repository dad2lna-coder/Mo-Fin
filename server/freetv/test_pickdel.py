#!/usr/bin/env python3
"""Offline tests for the picker's permanent delete, groups, auto-number, reorder and undo
(no internet, no Plex). Run: python3 test_pickdel.py   (next to freetv.py and pick.html)"""
import json, os, re, shutil, sys, tempfile, threading, time, urllib.request, urllib.error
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


def ch(prefix, cid, name, chno=""):
    F.BY_PREFIX[prefix].channels[cid] = {"name": name, "logo": "", "cat": "Crime", "chno": chno, "drm": False}


def provider_refresh():
    """Simulates a provider refresh: every upstream channel (deleted ones too) comes back."""
    for p in F.PROVIDERS:
        p.version = getattr(p, "version", 0) + 1
    ch("plu", "a1", "Alpha One", "11"); ch("plu", "junk", "Junk TV", "12")
    ch("stvp", "a2", "Alpha Two", "21"); ch("rok", "a3", "Alpha Three", "31")


provider_refresh()
for i in range(1, 106):   # 105 "news" channels to overflow a block of 100
    ch("tubi", "n%d" % i, "News %03d" % i, str(500 + i))
ch("plu", "m1", "Movie Z", "40"); ch("plu", "m2", "Movie A", "41"); ch("plu", "m3", "Movie M", "42")
ch("plu", "offg", "Off But Grouped", "43")
sel = {"plu-junk": {"on": True}, "plu-a1": {"on": True}, "stvp-a2": {"on": True}, "rok-a3": {"on": True},
       "plu-m1": {"on": True, "group": "Movies"}, "plu-m2": {"on": True, "group": "Movies"},
       "plu-m3": {"on": True, "group": "Movies"}, "plu-offg": {"group": "Movies"}}
sel.update({"tubi-n%d" % i: {"on": True, "group": "News"} for i in range(1, 106)})
stack = {"name": "Alpha", "members": ["plu-a1", "stvp-a2", "rok-a3"], "primary": "plu-a1", "record": "plu-a1",
         "on": True, "group": "Movies"}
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


def edit(body, pick=True):
    s, b = req("/pick/api/edit", "POST", body, {"X-Mofin-Pick": "1"} if pick else {})
    try: return s, json.loads(b)
    except ValueError: return s, {"raw": b.decode()}


def ids():
    return re.findall(r'tvg-id="([^"]*)"', req("/playlist.m3u")[1].decode())


def chnos():
    pl = req("/playlist.m3u")[1].decode()
    return {m.group(1): m.group(2) for m in re.finditer(r'tvg-id="([^"]*)"[^\n]*?tvg-chno="([^"]*)"', pl)}


def state():
    return json.loads(req("/pick/api/state")[1])


SID = F.SELECTION["stacks"][0]["id"]
base = ids()
check(len(base) == 1 + 1 + 3 + 105 and SID in base, "start: junk + stack + 3 movies + 105 news = %d" % len(base))

# --- permanent delete + provider refresh ------------------------------------------------
s, r = edit({"op": "delete", "ids": ["plu-junk"]}, pick=False)
check(s == 400, "edit without X-Mofin-Pick -> 400")
s, b = req("/pick/api/edit", "POST", {"op": "delete", "ids": ["plu-junk"]}, {"X-Mofin-Pick": "1", "X-Real-IP": "8.8.8.8"})
check(s == 403, "edit from outside the LAN -> 403")
s, r = edit({"op": "delete", "ids": ["plu-junk"]})
check(s == 200 and r["deleted"] == ["plu-junk"] and r["on"] == len(base) - 1, "delete junk -> playlist %s" % r.get("on"))
check("plu-junk" not in ids() and b"plu-junk" not in req("/guide.xml")[1], "deleted channel gone from playlist and guide")
blk = F.SELECTION["blocked"]["plu-junk"]
check(blk["src"] == "plu" and blk["name"] == "Junk TV" and blk["prev"] == {"on": True} and blk["at"], "blocklist record %s" % blk)
on_disk = json.load(open(os.path.join(tmp, "selection.json")))
check("plu-junk" in on_disk.get("blocked", {}) and "plu-junk" not in on_disk["channels"], "blocklist stored in selection.json")
provider_refresh()
check("plu-junk" not in ids(), "provider refresh does not bring it back")
# an older page / Dispatcharr hints / Suggest stacks try to re-add it
req("/pick/api/save", "POST", {"channels": dict(F.SELECTION["channels"], **{"plu-junk": {"on": True}}),
                               "stacks": F.SELECTION["stacks"] + [{"name": "Re", "members": ["plu-junk", "plu-m1"], "on": True}]},
    {"X-Mofin-Pick": "1"})
check("plu-junk" not in ids() and "plu-junk" not in F.SELECTION["channels"]
      and all("plu-junk" not in st["members"] for st in F.SELECTION["stacks"]), "save that re-adds a deleted channel is stripped")
check(not any(st["name"] == "Re" for st in F.SELECTION["stacks"]) and F.SELECTION["channels"]["plu-m1"].get("on"),
      "the 2-member stack with the deleted channel collapsed into its other channel")
st = state()
check([b["id"] for b in st["blocked"]] == ["plu-junk"] and "plu-junk" not in st["missing"], "picker state lists it under Deleted")
F.load_selection()
check("plu-junk" not in ids(), "still deleted after a restart (reload from disk)")

# --- restore -----------------------------------------------------------------------------
s, r = edit({"op": "restore", "ids": ["plu-junk"]})
check(s == 200 and r["restored"] == ["plu-junk"] and "plu-junk" in ids() and len(ids()) == len(base), "restore -> back, count %d" % len(ids()))
check(F.SELECTION["channels"]["plu-junk"] == {"on": True} and not F.SELECTION.get("blocked"), "restore puts back the old entry")

# --- stack primary deletion -----------------------------------------------------------------
F.save_selection(F.SELECTION["channels"], [st_ for st_ in F.SELECTION["stacks"] if st_["id"] == SID])
s, r = edit({"op": "delete", "ids": ["plu-a1"]})
stk = F.SELECTION["stacks"][0]
check(s == 200 and stk["members"] == ["stvp-a2", "rok-a3"] and stk["primary"] == "stvp-a2" and stk["record"] == "stvp-a2",
      "deleting the primary promotes the next member %s" % stk)
check(SID in ids() and "plu-a1" not in ids(), "stack still on the TV, deleted member not listed")
s, r = edit({"op": "delete", "ids": ["stvp-a2"]})
check(not F.SELECTION["stacks"] and F.SELECTION["channels"]["rok-a3"] == {"on": True, "group": "Movies", "name": "Alpha"}
      and "rok-a3" in ids() and SID not in ids(), "one member left -> plain channel with the stack's group/name %s" % F.SELECTION["channels"].get("rok-a3"))
edit({"op": "restore", "all": True})
check(not F.SELECTION.get("blocked") and not (F.SELECTION["channels"].get("plu-a1") or {}).get("on")
      and "plu-a1" not in ids() and "stvp-a2" not in ids() and "rok-a3" in ids(),
      "restore all: members of a dissolved stack come back turned off")
# restore into a stack that still exists
F.save_selection(F.SELECTION["channels"], [stack])
edit({"op": "delete", "ids": ["plu-a1"]}); edit({"op": "restore", "ids": ["plu-a1"]})
stk = F.SELECTION["stacks"][0]
check(stk["members"] == ["plu-a1", "stvp-a2", "rok-a3"] and stk["primary"] == "plu-a1", "restored member goes back to its place as primary")
check([i for i in ids() if i.startswith("stack-")] == [SID], "stack back on the TV")

# --- group / off ----------------------------------------------------------------------------
s, r = edit({"op": "group", "ids": ["plu-junk", SID], "group": "Fun"})
pl = req("/playlist.m3u")[1].decode()
check(s == 200 and r["moved"] == 2 and 'tvg-id="plu-junk"' in pl and re.search(r'tvg-id="plu-junk"[^\n]*group-title="Fun"', pl)
      and re.search(r'tvg-id="%s"[^\n]*group-title="Fun"' % SID, pl), "move channel + stack to group Fun")
edit({"op": "group", "ids": ["plu-junk", SID], "group": "Movies"})
s, r = edit({"op": "off", "ids": ["plu-junk"]})
check(s == 200 and "plu-junk" not in ids() and F.SELECTION["channels"]["plu-junk"] == {"group": "Movies"}, "turn off keeps the group")
edit({"op": "group", "ids": ["plu-junk"], "group": ""})
check("plu-junk" not in F.SELECTION["channels"], "clearing group of an off channel drops its entry")
before = chnos()

# --- auto-number: blocks of 100 with overflow --------------------------------------------------
plan = {"mode": "blocks", "order": ["Movies", "News"], "sort": "name"}
s, r = edit({"op": "renumber", "plan": plan, "dry": True})
g = {x["name"]: x for x in r["groups"]}
check(s == 200 and g["Movies"]["start"] == 100 and g["Movies"]["last"] == 103 and g["News"]["start"] == 200
      and g["News"]["last"] == 304, "blocks: Movies 100-103, News 200-304 %s" % r["groups"])
check(chnos() == before, "preview (dry run) saves nothing")
plan["order"] = ["News", "Movies"]
r = edit({"op": "renumber", "plan": plan, "dry": True})[1]
g = {x["name"]: x for x in r["groups"]}
check(g["News"]["start"] == 100 and g["News"]["last"] == 204 and g["Movies"]["start"] == 300, "overflow: News 100-204 pushes Movies to 300")
s, r = edit({"op": "renumber", "plan": plan})
c = chnos()
check(s == 200 and c["tubi-n1"] == "100" and c["tubi-n105"] == "204" and c[SID] == "300" and c["plu-m2"] == "301"
      and c["plu-m3"] == "302" and c["plu-m1"] == "303", "applied, sorted A-Z, stack counts as one: %s" % {k: c[k] for k in (SID, "plu-m2", "plu-m3", "plu-m1")})
vals = list(c.values()); check(len(vals) == len(set(vals)) == len(ids()), "no duplicate numbers (%d channels)" % len(vals))
check(F.SELECTION["group_order"] == ["News", "Movies"] and state()["undo"]["n"] == len(vals), "group order and undo stored")
check("chno" not in F.SELECTION["channels"].get("plu-offg", {}), "skip turned-off channels (default)")
# sequential
r = edit({"op": "renumber", "plan": {"mode": "seq", "order": ["Movies", "News"], "skip_off": False}, "dry": True})[1]
nn = sorted(int(x["new"]) for x in r["rows"])
check(nn == list(range(1, len(nn) + 1)) and len(nn) == 110 and any(x["id"] == "plu-offg" for x in r["rows"]), "Sequential 1..N incl. off grouped (%d)" % len(nn))
# custom with a clash -> refused
s, r = edit({"op": "renumber", "plan": {"mode": "custom", "order": ["Movies", "News"], "groups": {"Movies": {"start": 1}, "News": {"start": 3}}}})
check(s == 409 and r["conflicts"] and chnos() == c, "overlapping custom starts -> 409, nothing saved")
# only shown ids, clashing with the rest
s, r = edit({"op": "renumber", "plan": {"mode": "custom", "ids": ["plu-m1"], "groups": {"Movies": {"start": 100}}}, "dry": True})
check(r["conflicts"] and r["conflicts"][0]["no"] == "100", "shown-only renumber clashing with News 100 is flagged")
s, r = edit({"op": "renumber", "plan": {"mode": "custom", "ids": ["plu-m1", "plu-m2"], "groups": {"Movies": {"start": 400, "step": 5}}}})
c2 = chnos()
check(s == 200 and c2["plu-m2"] == "400" and c2["plu-m1"] == "405" and c2["plu-m3"] == "302", "custom start/step on shown only")

# --- undo ----------------------------------------------------------------------------------------
s, r = edit({"op": "undo_renumber"})
check(s == 200 and chnos() == c, "undo last renumber restores the previous numbers")
s, r = edit({"op": "undo_renumber"})
check(s == 409, "only one level of undo")

# --- reorder within a group -----------------------------------------------------------------------
order = ["plu-m1", "plu-m3", SID, "plu-m2"]
s, r = edit({"op": "reorder", "group": "Movies", "order": order})
c3 = chnos()
check(s == 200 and [c3[i] for i in order] == ["300", "301", "302", "303"], "reorder reuses the group's numbers %s" % [c3[i] for i in order])
check({k: v for k, v in c3.items() if k not in order} == {k: v for k, v in c.items() if k not in order}, "other groups untouched")
s, r = edit({"op": "reorder", "group": "Movies", "order": ["plu-m1", "tubi-n1"]})
check(s == 400, "reorder with a channel from another group -> 400")
edit({"op": "undo_renumber"})
check(chnos() == c, "undo a reorder")

# --- full revert to the start numbers via undo of a fresh renumber? (lineup check) ------------------
s, r = edit({"op": "delete", "ids": ["nope-1"]})
check(s == 200 and not r["deleted"], "unknown prefix ignored")
s, r = edit({"op": "zap"}); check(s == 400, "unknown op -> 400")
check(F.SEL_BAK_KEEP == 20 and len([f for f in os.listdir(tmp) if F.SEL_BAK_RE.match(f)]) <= 20 + 24 * 7, "auto-backups pruned as before")
check(b"Deleted" in req("/pick")[1] and b"Auto-number" in req("/pick")[1], "picker page has Deleted + Auto-number")
shutil.rmtree(tmp)
print("ALL OK" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)
