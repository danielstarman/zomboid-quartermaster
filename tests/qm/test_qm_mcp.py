#!/usr/bin/env python3
"""Offline tests of the Zomboid Quartermaster MCP server (quartermaster_mcp.py), its ledger (zqm_ledger.py) and the
installer. A fake game (FakeZQMGame) answers the zqm_* file protocol the way ZQMBridge.lua does."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
MCP_DIR = os.path.join(ROOT, "mod", "Contents", "mods", "ZomboidQuartermaster", "mcp")
SERVER = os.path.join(MCP_DIR, "quartermaster_mcp.py")
INSTALLER = os.path.join(MCP_DIR, "install.py")
sys.path.insert(0, MCP_DIR)

import quartermaster_mcp as qmm  # noqa: E402
from zqm_bridge import GameBridge, GameError, LocalTransport  # noqa: E402
from zqm_ledger import LedgerError, Quartermaster  # noqa: E402

SAVE = "q1700000000123456"
EXPECTED_TOOLS = {"qm_status", "qm_player", "qm_loot", "qm_find", "qm_stock", "qm_containers", "qm_ledger_summary",
                  "qm_forget", "qm_shopping_list", "qm_shopping_set", "qm_tags", "qm_tag_set", "qm_tag_remove",
                  "qm_callout", "qm_clear_callouts", "qm_saves"}


def write(d, name, obj):
    with open(os.path.join(d, name), "w", encoding="utf-8") as f:
        f.write(obj if isinstance(obj, str) else json.dumps(obj))


def obs_line(key, items, kind="world", x=0, y=0, z=0, t=None, wh=10.0, **extra):
    rec = {"key": key, "kind": kind, "ctype": extra.pop("ctype", "crate"), "x": x, "y": y, "z": z,
           "items": items, "t": t if t is not None else time.time(), "wh": wh, "user": "survivor"}
    rec.update(extra)
    return json.dumps(rec) + "\n"


def append_obs(d, *lines, save=SAVE):
    with open(os.path.join(d, "zqm_obs_%s.log" % save), "a", encoding="utf-8") as f:
        f.write("".join(lines))


def item(ft, name, n, **kw):
    out = {"ft": ft, "name": name, "n": n}
    out.update(kw)
    return out


def status_doc(save=SAVE, x=100, y=100, t=None):
    return {"mod": "ZomboidQuartermaster", "bootId": "boot-1", "t": t if t is not None else time.time(), "nextReq": 1,
            "saveId": save, "worldHours": 12.0,
            "players": [{"user": "survivor", "name": "Kate Bishop", "x": x, "y": y, "z": 0}]}


def seed_world(d, live=True):
    """A base around (100,100) with nails and a propane torch, plus a hardware store far away."""
    write(d, "zqm_saves.json", {"active": SAVE, "saves": {SAVE: {"first": 1, "last": 2, "world": "SimWorld"}}})
    if live:
        write(d, "zqm_status.json", status_doc())
    append_obs(d,
               obs_line("w:101,100,0:crate:1:0", [item("Base.Nails", "Nails", 300, cat="Material"),
                                                  item("Base.Hammer", "Hammer", 1, cat="Tool", cond=80)],
                        x=101, y=100, room="garage"),
               obs_line("w:104,102,0:shelves:1:0", [item("Base.Nails", "Nails", 200, cat="Material"),
                                                    item("Base.BlowTorch", "Propane Torch", 1, uses=3, usesMax=10)],
                        x=104, y=102),
               obs_line("w:400,300,0:shelves:3:0", [item("Base.WeldingMask", "Welding Mask", 1, cat="Clothing"),
                                                    item("Base.Nails", "Nails", 50, cat="Material")],
                        x=400, y=300, room="toolstore", building="b9"),
               obs_line("v:s12:TruckBed", [item("Base.Sheet", "Sheet", 2)], kind="vehicle", x=130, y=100,
                        vehicle="s12", vscript="Base.PickUpTruck", part="TruckBed"),
               obs_line("f:120,100,0", [], kind="floor", x=120, y=100))


class FakeBridge(object):
    """Stands in for GameBridge in unit tests; records every call."""

    def __init__(self, results=None, live=True):
        self.calls = []
        self.results = results or {}
        self.live = live
        self.transport = LocalTransport("fake")

    def is_live(self):
        return self.live

    def status_summary(self):
        return {"bridge": "live" if self.live else "not_running"}

    def call(self, tool, args=None, timeout_s=None):
        self.calls.append((tool, args))
        if not self.live:
            raise GameError("the game is not running")
        r = self.results.get(tool)
        return r(args) if callable(r) else json.loads(json.dumps(r))


class FakeZQMGame(object):
    """Answers zqm_req_<n>.json like ZQMBridge.lua: heartbeat in zqm_status.json, results from a dict."""

    def __init__(self, lua_dir, results):
        self.dir = lua_dir
        self.results = results
        self.next = 1
        self.seen = []
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def status(self):
        st = status_doc()
        st["nextReq"] = self.next
        write(self.dir, "zqm_status.json", st)

    def run(self):
        while not self.stop.is_set():
            self.status()
            path = os.path.join(self.dir, "zqm_req_%d.json" % self.next)
            if os.path.exists(path):
                try:
                    with open(path, encoding="utf-8") as f:
                        req = json.load(f)
                except ValueError:
                    time.sleep(0.01)
                    continue
                self.seen.append(req["tool"])
                if req["tool"] in self.results:
                    res = {"n": self.next, "ok": True, "result": self.results[req["tool"]]}
                else:
                    res = {"n": self.next, "ok": False, "error": "unknown tool '%s'" % req["tool"]}
                n = self.next
                self.next += 1
                self.status()
                write(self.dir, "zqm_res_%d.json" % n, json.dumps(res) + "\n")   # the mod ends every response with \n
            time.sleep(0.02)

    def __enter__(self):
        self.status()
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.stop.set()
        self.thread.join(2)


LOOT = {"open": True, "source": "live", "title": "Loot", "nearby": [{"name": "shelves", "ctype": "shelves"}],
        "saveId": SAVE, "worldHours": 12.0,
        "containers": [{"key": "w:200,200,0:shelves:1:0", "kind": "world", "x": 200, "y": 200, "z": 0,
                        "items": [item("Base.Nails", "Nails", 40, carried=5),
                                  item("Base.BookMechanic1", "Mechanics for Beginners", 1, skill="Mechanics",
                                       pages=220, pagesRead=0, read=False),
                                  item("Base.MagazineWelding1", "Welding Magazine", 1, teaches=2,
                                       unknownRecipes=["Make Metal Roof"], read=False),
                                  item("Base.Spoon", "Spoon", 1, cond=10)]}]}
SNAPSHOT = {"user": "survivor", "name": "Kate Bishop", "location": {"x": 100, "y": 100, "z": 0},
            "inventory": {"items": [item("Base.Nails", "Nails", 5)],
                          "bags": [{"path": "inventory/School Bag", "items": [item("Base.BlowTorch", "Propane Torch", 1)]}]}}


def text_of(result):
    return result["content"][0]["text"]


def payload(result):
    assert not result.get("isError"), text_of(result)
    return json.loads(text_of(result))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def server(self, bridge=None, live=True):
        bridge = bridge or FakeBridge({"loot_panel": LOOT, "player_snapshot": SNAPSHOT,
                                       "callout": {"sent": True}, "clear_callouts": {"sent": True}}, live=live)
        return qmm.QuartermasterMCP(bridge, Quartermaster(self.dir))

    def call(self, srv, name, args=None):
        resp = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args or {}}})
        return resp["result"]


class TestFairPlayGate(Base):
    def test_tool_list_is_the_fixed_allowlist(self):
        srv = self.server()
        listed = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        self.assertEqual({t["name"] for t in listed}, EXPECTED_TOOLS)
        self.assertEqual(qmm.ALLOWED, EXPECTED_TOOLS)
        for t in listed:
            self.assertFalse(t["inputSchema"].get("additionalProperties", True), t["name"])

    def test_upstream_and_unknown_tools_are_rejected_without_reaching_the_game(self):
        srv = self.server()
        for name in ("run_lua_server", "run_lua_client", "script_install", "spawn_item", "god_mode", "exec",
                     "loot_panel", "player_snapshot", "callout", "", None, 5):
            r = self.call(srv, name, {"code": "getPlayer():setGodMod(true)"})
            self.assertTrue(r["isError"], name)
            self.assertIn("not available in Zomboid Quartermaster", text_of(r))
        self.assertEqual(srv.bridge.calls, [])

    def test_unknown_arguments_are_rejected(self):
        srv = self.server()
        r = self.call(srv, "qm_loot", {"player": "survivor", "lua": "return 1"})
        self.assertTrue(r["isError"])
        self.assertIn("unknown argument 'lua'", text_of(r))
        r = self.call(srv, "qm_callout", {"kind": "teleport"})
        self.assertTrue(r["isError"])
        self.assertEqual(srv.bridge.calls, [])

    def test_game_side_calls_are_only_read_only_tools(self):
        seed_world(self.dir)
        srv = self.server()
        for name, args in [("qm_status", {}), ("qm_player", {}), ("qm_loot", {}), ("qm_find", {"query": "nails"}),
                           ("qm_stock", {"tag": "*"}), ("qm_shopping_list", {}), ("qm_callout", {"kind": "halo", "text": "hi"}),
                           ("qm_clear_callouts", {})]:
            self.call(srv, name, args)
        self.assertTrue({c[0] for c in srv.bridge.calls} <= {"player_snapshot", "loot_panel", "callout", "clear_callouts"})

    def test_protocol_basics(self):
        srv = self.server()
        init = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
        self.assertEqual(init["result"]["protocolVersion"], "2024-11-05")
        self.assertIn("fair-play", init["result"]["instructions"])
        self.assertIsNone(srv.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(srv.handle({"jsonrpc": "2.0", "id": 2, "method": "nope"})["error"]["code"], qmm.METHOD_NOT_FOUND)
        self.assertEqual(srv.handle({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})["result"], {"resources": []})


class TestLedger(Base):
    def test_queries_and_offline_restart(self):
        seed_world(self.dir, live=True)
        qm = Quartermaster(self.dir)
        qm.tag_set("Home", kind="base", radius=10)                     # at the player (100,100)
        stock = qm.stock(query="nails")
        self.assertEqual(stock["items"][0]["n"], 500)                  # the store's 50 are not at the base
        self.assertEqual(stock["items"][0]["containers"], 2)
        found = qm.find("welding mask")
        self.assertEqual(found["matches"], 1)
        w = found["results"][0]["where"]
        self.assertEqual((w["room"], w["building"], w["distance"]), ("toolstore", "b9", 361))
        self.assertEqual(w["gameHoursAgo"], 2.0)
        self.assertEqual(qm.find("nails", include_bases=False)["totals"][0]["n"], 50)
        self.assertEqual(qm.find("nails", radius=10)["totals"][0]["n"], 500)
        self.assertEqual(qm.container("v:s12:TruckBed")["items"][0]["name"], "Sheet")
        self.assertNotIn("f:120,100,0", [c["key"] for c in qm.container_list()["containers"]])   # empty floor dropped
        # "restart": the game is closed (no status file) and a new MCP process starts
        os.remove(os.path.join(self.dir, "zqm_status.json"))
        qm2 = Quartermaster(self.dir)
        self.assertEqual(qm2.save_id(), SAVE)
        self.assertEqual(qm2.stock(query="nails")["items"][0]["n"], 500)
        self.assertEqual(qm2.find("welding mask")["matches"], 1)
        self.assertIsNone(qm2.find("welding mask")["origin"])

    def test_latest_observation_wins_and_incremental_fold(self):
        seed_world(self.dir)
        qm = Quartermaster(self.dir)
        qm.tag_set("Home", kind="base", radius=10)
        self.assertEqual(qm.stock(query="nails")["items"][0]["n"], 500)
        append_obs(self.dir, obs_line("w:101,100,0:crate:1:0", [item("Base.Nails", "Nails", 250)], x=101, y=100))
        self.assertEqual(qm.stock(query="nails")["items"][0]["n"], 450)
        # a half-written line is ignored until the game finishes it
        with open(os.path.join(self.dir, "zqm_obs_%s.log" % SAVE), "a", encoding="utf-8") as f:
            f.write('{"key": "w:1,1,0:crate:1:0", "items": [')
        self.assertEqual(qm.summary()["containers"], 4)
        with open(os.path.join(self.dir, "zqm_obs_%s.log" % SAVE), "a", encoding="utf-8") as f:
            f.write('], "x": 1, "y": 1}\n')
        self.assertEqual(qm.summary()["containers"], 5)

    def test_vehicle_observations_relocate_only_known_parts_and_bags(self):
        seed_world(self.dir)
        seat, bag, glove, other = "v:s12:SeatRearLeft", "i:63", "v:s12:GloveBox", "v:s13:TruckBed"
        append_obs(self.dir,
                   obs_line(seat, [item("Base.Bag_DuffelBag", "Duffel Bag", 1)], kind="vehicle", vehicle="s12",
                            part="SeatRearLeft", x=130, y=100, room="garage", building="b1", zone="ParkingStall", t=1),
                   obs_line(bag, [item("Base.Bandage", "Bandage", 3)], kind="bag", vehicle="s12", inside=seat,
                            bag="Base.Bag_DuffelBag", x=130, y=100, room="garage", building="b1", zone="ParkingStall", t=2),
                   obs_line(other, [], kind="vehicle", vehicle="s13", x=130, y=100, zone="ParkingStall"))
        qm = Quartermaster(self.dir)
        led = qm.ledger()
        keys = set(led.containers)
        append_obs(self.dir, obs_line(glove, [], kind="vehicle", vehicle="s12", part="GloveBox",
                                     x=190, y=120, z=1, room="warehouse", building="b2", zone="TownZone"))
        self.assertEqual(led.refresh(), 1)
        self.assertEqual(set(led.containers), keys | {glove})
        for key in (seat, bag, glove, "v:s12:TruckBed"):
            rec = led.containers[key]
            self.assertEqual(tuple(rec[k] for k in ("x", "y", "z", "room", "building", "zone")),
                             (190, 120, 1, "warehouse", "b2", "TownZone"))
        self.assertEqual((led.containers[seat]["t"], led.containers[bag]["t"]), (1, 2))
        self.assertEqual(led.containers[bag]["inside"], seat)
        self.assertEqual(led.containers[bag]["items"][0]["n"], 3)
        self.assertEqual(led.containers[other]["x"], 130)
        self.assertEqual(led.containers["w:101,100,0:crate:1:0"]["x"], 101)

        append_obs(self.dir, obs_line(bag, [], kind="bag", vehicle="s12", inside=seat, bag="Base.Bag_DuffelBag",
                                     x=175, y=0))
        self.assertEqual(led.refresh(), 1)
        for key in (seat, bag, glove, "v:s12:TruckBed"):
            rec = led.containers[key]
            self.assertEqual((rec["x"], rec["y"], rec["z"]), (175, 0, 0))
            self.assertTrue({"room", "building", "zone"}.isdisjoint(rec))
        self.assertEqual(led.containers[other]["zone"], "ParkingStall")
        self.assertEqual(Quartermaster(self.dir).ledger().containers, led.containers)

    def test_vehicle_bag_pickup_prunes_contents_only_when_its_type_is_absent(self):
        seed_world(self.dir)
        bed, duffel, pouch, moved = "v:s12:TruckBed", "i:61", "i:62", "i:63"
        bags = [item("Base.Bag_DuffelBag", "Duffel Bag", 1)]
        append_obs(self.dir,
                   obs_line(duffel, [item("Base.Bag_Pouch", "Pouch", 1)], kind="bag", vehicle="s12",
                            inside=bed, bag="Base.Bag_DuffelBag"),
                   obs_line(pouch, [item("Base.Bandage", "Bandage", 3)], kind="bag", vehicle="s12",
                            inside=duffel, bag="Base.Bag_Pouch"),
                   obs_line(moved, [], kind="bag", vehicle="s12", inside=bed, bag="Base.Bag_DuffelBag"),
                   obs_line(bed, bags, kind="vehicle", vehicle="s12", x=130, y=100))
        qm = Quartermaster(self.dir)
        self.assertTrue({duffel, pouch, moved} <= set(qm.ledger().containers))

        append_obs(self.dir,
                   obs_line(moved, [], kind="bag", bag="Base.Bag_DuffelBag", x=100, y=100),
                   obs_line(bed, [], kind="vehicle", vehicle="s12", x=130, y=100),
                   obs_line("v:s12:GloveBox", [], kind="vehicle", vehicle="s12", x=200, y=200))
        led = qm.ledger()
        self.assertTrue({duffel, pouch}.isdisjoint(led.containers))
        self.assertEqual(led.containers[moved]["x"], 100)
        self.assertEqual(led.containers[bed]["x"], 200)
        self.assertEqual(Quartermaster(self.dir).ledger().containers, led.containers)

    def test_exact_bag_keys_prune_an_observed_bag_even_if_an_identical_bag_remains(self):
        seed_world(self.dir)
        bed, observed, unopened = "v:s12:TruckBed", "i:61", "i:62"
        bags = [item("Base.Bag_DuffelBag", "Duffel Bag", 2)]
        append_obs(self.dir,
                   obs_line(bed, bags, kind="vehicle", vehicle="s12", bagKeys=[observed, unopened]),
                   obs_line(observed, [item("Base.Bandage", "Bandage", 3)], kind="bag", vehicle="s12",
                            inside=bed, bag="Base.Bag_DuffelBag"))
        qm = Quartermaster(self.dir)
        self.assertIn(observed, qm.ledger().containers)
        self.assertNotIn(unopened, qm.ledger().containers)
        append_obs(self.dir,
                   obs_line(bed, [item("Base.Bag_DuffelBag", "Duffel Bag", 1)], kind="vehicle",
                            vehicle="s12", bagKeys=[unopened]),
                   obs_line("v:s12:GloveBox", [], kind="vehicle", vehicle="s12", x=200, y=200, bagKeys=[]))
        led = qm.ledger()
        self.assertTrue({observed, unopened}.isdisjoint(led.containers))
        self.assertEqual(qm.find("bandage")["matches"], 0)

    def test_bag_reparenting_relocates_all_known_descendants(self):
        seed_world(self.dir)
        bed, bag, pouch, nested = "v:s12:TruckBed", "i:61", "i:62", "i:63"
        location = {"x": 130, "y": 100, "z": 1, "vehicle": "s12", "part": "TruckBed",
                    "room": "garage", "building": "b1", "zone": "ParkingStall"}
        append_obs(self.dir,
                   obs_line(bag, [item("Base.Bag_Pouch", "Pouch", 1)], kind="bag", inside=bed,
                            bag="Base.Bag_DuffelBag", bagKeys=[pouch], **location),
                   obs_line(pouch, [item("Base.SmallCase", "Small Case", 1)], kind="bag", inside=bag,
                            bag="Base.Bag_Pouch", bagKeys=[nested], **location),
                   obs_line(nested, [item("Base.Bandage", "Bandage", 3)], kind="bag", inside=pouch,
                            bag="Base.SmallCase", bagKeys=[], t=1, **location))
        qm = Quartermaster(self.dir)
        self.assertEqual(qm.ledger().containers[nested]["part"], "TruckBed")
        append_obs(self.dir,
                   obs_line(bag, [item("Base.Bag_Pouch", "Pouch", 1)], kind="bag", bag="Base.Bag_DuffelBag",
                            x=110, y=105, bagKeys=[pouch]),
                   obs_line(bed, [], kind="vehicle", x=200, y=200, vehicle="s12", bagKeys=[]))
        led = qm.ledger()
        for key in (bag, pouch, nested):
            rec = led.containers[key]
            self.assertEqual((rec["x"], rec["y"], rec["z"]), (110, 105, 0))
            self.assertTrue({"vehicle", "part", "room", "building", "zone"}.isdisjoint(rec))
        self.assertEqual(led.containers[pouch]["inside"], bag)
        self.assertEqual(led.containers[nested]["inside"], pouch)
        self.assertEqual(led.containers[nested]["t"], 1)
        self.assertEqual(qm.find("bandage")["results"][0]["where"]["x"], 110)
        self.assertEqual(Quartermaster(self.dir).ledger().containers, led.containers)

    def test_find_and_stock_count_distinct_containers_per_item(self):
        seed_world(self.dir)
        shotgun = ("Base.Shotgun", "JS-2000 Shotgun")
        cans = [
            item("Base.PetrolCan", "Gas Can", 1, fluid="Water"),
            item("Base.PetrolCan", "Gas Can", 1, fluid="Water", tainted=1),
            item("Base.PetrolCan", "Gas Can", 1, fluid="empty"),
        ]
        append_obs(self.dir, obs_line("w:105,100,0:crate:1:0", [
            item(*shotgun, 1, parts=["Red Dot Sight"]), item(*shotgun, 1, parts=["Fiberglass Stock"]), *cans,
        ], x=105, y=100))
        qm = Quartermaster(self.dir)
        qm.tag_set("Home", kind="base", radius=10)
        found = qm.find("shotgun")
        self.assertEqual(found["totals"], [{"ft": shotgun[0], "name": shotgun[1], "n": 2, "places": 1}])
        self.assertEqual(len(found["results"]), 2)
        stock = qm.stock(query="shotgun")["items"][0]
        self.assertEqual((stock["n"], stock["containers"]), (2, 1))
        found = qm.find("gas can")["totals"][0]
        self.assertEqual((found["n"], found["places"]), (3, 1))
        stock = {r["fluid"]: (r["n"], r["containers"]) for r in qm.stock(query="gas can")["items"]}
        self.assertEqual(stock, {"Water": (2, 1), "empty": (1, 1)})

    def test_forget_until_seen_again(self):
        seed_world(self.dir)
        qm = Quartermaster(self.dir)
        r = qm.forget(key="v:s12:TruckBed")
        self.assertEqual(r["forgotten"], 1)
        self.assertEqual(qm.find("sheet")["matches"], 0)
        self.assertEqual(Quartermaster(self.dir).find("sheet")["matches"], 0)   # persisted
        append_obs(self.dir, obs_line("v:s12:TruckBed", [item("Base.Sheet", "Sheet", 1)], kind="vehicle",
                                      x=130, y=100, t=time.time() + 5))
        self.assertEqual(qm.find("sheet")["matches"], 1)
        with self.assertRaises(LedgerError):
            qm.forget(key="nope")
        self.assertEqual(qm.forget(everything=True)["forgotten"], 4)
        self.assertEqual(qm.summary()["containers"], 0)

    def test_no_save_yet(self):
        qm = Quartermaster(self.dir)
        with self.assertRaises(LedgerError):
            qm.find("nails")
        self.assertEqual(qm.list_saves()["saves"], [])

    def test_bases_scope_needs_a_base_tag(self):
        seed_world(self.dir)
        with self.assertRaises(LedgerError):
            Quartermaster(self.dir).stock()


class TestShoppingAndTags(Base):
    def test_shopping_list_persists_and_counts(self):
        seed_world(self.dir)
        qm = Quartermaster(self.dir)
        qm.tag_set("Home", kind="base", radius=10, note="the garage")
        qm.shopping_set("add", "Base.Nails", want=1000, priority="high")
        qm.shopping_set("add", "welding mask", note="for the generator room")
        qm.shopping_set("add", "propane torch", want=1)
        qm.shopping_set("update", "Base.Nails", want=800)
        qm2 = Quartermaster(self.dir)                                   # a new MCP process
        view = qm2.shopping_view(carried=[item("Base.Nails", "Nails", 5)])
        rows = {e["item"]: e for e in view["entries"]}
        self.assertEqual(rows["Base.Nails"]["want"], 800)
        self.assertEqual(rows["Base.Nails"]["atBases"], 500)
        self.assertEqual(rows["Base.Nails"]["carried"], 5)
        self.assertEqual(rows["Base.Nails"]["missing"], 295)
        self.assertEqual(rows["Base.Nails"]["seenElsewhere"][0]["n"], 50)
        self.assertEqual(rows["welding mask"]["atBases"], 0)
        self.assertEqual(rows["welding mask"]["seenElsewhere"][0]["room"], "toolstore")
        self.assertTrue(rows["propane torch"]["done"])
        self.assertEqual(qm2.shopping_set("remove", "welding mask")["entries"], 2)
        self.assertEqual(qm2.shopping_set("clear")["cleared"], 2)
        with self.assertRaises(LedgerError):
            qm2.shopping_set("remove", "nails")

    def test_volume_words_match_whole_words_only(self):
        from zqm_ledger import entry_matches
        e1 = item("Base.ElectronicsMag4", 'Electrical I: "Kentucky AV Guide \'93"', 1)
        e2 = item("Base.ElectronicsMag5", 'Electrical II: "Kentucky AV Guide \'93"', 1)
        weld10 = item("Base.MagazineWelding10", "Welding Vol. 10", 1)
        weld1 = item("Base.MagazineWelding1", "Welding Vol. 1", 1)
        want = {"item": "electrical i"}
        self.assertTrue(entry_matches(want, e1))
        self.assertFalse(entry_matches(want, e2))
        self.assertTrue(entry_matches({"item": "electrical ii"}, e2))
        self.assertFalse(entry_matches({"item": "elec"}, e2))
        self.assertTrue(entry_matches({"item": "welding 1"}, weld1))
        self.assertFalse(entry_matches({"item": "welding 1"}, weld10))
        self.assertFalse(entry_matches({"item": "electrical iv"}, e2))

    def test_whole_words_plurals_and_exact_types_in_search_and_shopping(self):
        seed_world(self.dir)
        items = [
            item("Base.Jacket_WhiteTINT", "Jacket", 1),
            item("Base.Saucepan", "Saucepan", 1),
            item("Base.Potato", "Potato", 1),
            item("Base.NailsBox", "Box of Nails", 1),
            item("Base.PetrolCan", "Gas Can", 1, fluid="Petrol"),
            item("Base.JerryCan", "Jerrycan of Gas", 1),
            item("Base.ShotgunShells", "12g Round", 6, cat="WepAmmo"),
            item("Example.ShotgunMagazine", "12g Magazine", 1, cat="WepAmmoMag"),
            item("Base.556Bullets", "5.56x45mm Round", 4, cat="Ammo"),
            item("Base.556Box", "Box of Rifle Rounds", 1, cat="Ammo"),
            item("Base.Bullets44", ".44 Magnum Round", 3, cat="Ammunition"),
            item("Base.Shotgun", "JS-2000 Shotgun", 1, cat="Weapon", parts=["Red Dot Sight"]),
        ]
        append_obs(self.dir, obs_line("w:105,100,0:crate:1:0", items, x=105, y=100))
        qm = Quartermaster(self.dir)
        qm.tag_set("Home", kind="base", radius=10)
        expected = {
            "jack": set(), "saw": set(), "pot": set(),
            "white tint": {"Base.Jacket_WhiteTINT"},
            "nails": {"Base.Nails", "Base.NailsBox"},
            "boxes nail": {"Base.NailsBox"},
            "BASE.NAILS": {"Base.Nails"},
            "gas can": {"Base.PetrolCan", "Base.JerryCan"},
            "jerrycan": {"Base.JerryCan"},
            "gas can petrol": {"Base.PetrolCan"},
            "shotgun": {"Base.Shotgun"},
            "shotgun shells": {"Base.ShotgunShells"},
            "Base.ShotgunShells": {"Base.ShotgunShells"},
            "5.56x45mm": {"Base.556Bullets"},
            ".44": {"Base.Bullets44"},
            "Base.556Bullets": {"Base.556Bullets"},
        }
        for q, fts in expected.items():
            with self.subTest(query=q):
                self.assertEqual({r["ft"] for r in qm.find(q)["results"]}, fts)
                qm.shopping_set("add", q)
        rows = {e["item"]: e for e in qm.shopping_view(carried=items)["entries"]}
        for q in ("jack", "saw", "pot"):
            self.assertEqual((rows[q]["atBases"], rows[q]["carried"]), (0, 0))
        for q, counts in {"nails": (501, 1), "boxes nail": (1, 1), "BASE.NAILS": (500, 0), "gas can": (2, 2),
                          "gas can petrol": (1, 1),
                          "shotgun": (1, 1), "Base.ShotgunShells": (6, 6), "5.56x45mm": (4, 4),
                          ".44": (3, 3), "Base.556Bullets": (4, 4)}.items():
            self.assertEqual((rows[q]["atBases"], rows[q]["carried"]), counts)
        self.assertEqual(qm.find("shotgun")["results"][0]["parts"], ["Red Dot Sight"])

    def test_fluid_containers_stock_find_and_hints(self):
        seed_world(self.dir)
        append_obs(self.dir, obs_line("w:102,100,0:counter:1:0", [
            item("Base.PetrolCan", "Gas Can", 2, fluid="Petrol", fluidAmt=14, fluidCap=20),
            item("Base.PetrolCan", "Gas Can", 1, fluid="empty", fluidAmt=0, fluidCap=10),
            item("Base.WaterBottle", "Water Bottle", 1, fluid="Water + Whiskey", fluidAmt=0.6, fluidCap=0.8),
            item("Base.WaterBottle", "Water Bottle", 1, fluid="Water", fluidAmt=0.8, fluidCap=0.8, tainted=1)],
            x=102, y=100))
        qm = Quartermaster(self.dir)
        qm.tag_set("Home", kind="base", radius=10)
        rows = {(r["ft"], r.get("fluid")): r for r in qm.stock(query="gas can")["items"]}
        self.assertEqual((rows[("Base.PetrolCan", "Petrol")]["n"], rows[("Base.PetrolCan", "Petrol")]["fluidAmt"]), (2, 14))
        self.assertEqual(rows[("Base.PetrolCan", "empty")]["fluidCap"], 10)
        hit = qm.find("whiskey")["results"]
        self.assertEqual([(r["ft"], r["fluid"], r["fluidAmt"]) for r in hit], [("Base.WaterBottle", "Water + Whiskey", 0.6)])
        loot = qm.annotate_loot({"containers": [{"items": [
            item("Base.PetrolCan", "Gas Can", 1, fluid="empty", fluidAmt=0, fluidCap=10),
            item("Base.WaterBottle", "Water Bottle", 1, fluid="Water", tainted=1)]}]})
        can, bottle = loot["containers"][0]["items"]
        self.assertIn("empty", can["hints"])
        self.assertIn("tainted: boil before drinking", bottle["hints"])

    def test_named_media_and_stale_food_in_stock_find_and_hints(self):
        seed_world(self.dir)
        append_obs(self.dir, obs_line("w:102,100,0:shelf:1:0", [
            item("Base.VHS_Retail", "VHS: Home Welding Guide", 1),
            item("Base.VHS_Retail", "VHS: Making Sushi at Home", 1),
            item("Base.VHS_Retail", "VHS: Growing Fruit and Veg at Home 2", 1),
            item("Base.BeefPatty", "Beef Patty", 3, cat="Food", stale=2, rotten=1)], x=102, y=100))
        qm = Quartermaster(self.dir)
        qm.tag_set("Home", kind="base", radius=10)
        tapes = sorted(r["name"] for r in qm.stock(query="vhs")["items"])
        self.assertEqual(tapes, ["VHS: Growing Fruit and Veg at Home 2", "VHS: Home Welding Guide",
                                 "VHS: Making Sushi at Home"])
        found = qm.find("sushi")
        self.assertEqual([t["name"] for t in found["totals"]], ["VHS: Making Sushi at Home"])
        patty = qm.stock(query="beef patty")["items"][0]
        self.assertEqual((patty["stale"], patty["rotten"]), (2, 1))
        loot = qm.annotate_loot({"containers": [{"items": [
            item("Base.VHS_Retail", "VHS: Home Welding Guide", 1),
            item("Base.VHS_Retail", "VHS: Woodcraft E2", 1),
            item("Base.BeefPatty", "Beef Patty", 2, stale=2)]}]})
        welding, woodcraft, patty = loot["containers"][0]["items"]
        self.assertEqual((welding["atBases"], woodcraft["atBases"]), (1, 0))   # per title, not per fullType
        self.assertIn("2 stale", patty["hints"])

    def test_tags(self):
        seed_world(self.dir, live=False)
        qm = Quartermaster(self.dir)
        with self.assertRaises(LedgerError):                            # no player position while offline
            qm.tag_set("Home")
        r = qm.tag_set("Store", kind="poi", x=390, y=290, x2=410, y2=310)
        self.assertEqual(r["containersInside"], 1)
        qm.tag_set("Home", kind="base", x=100, y=100, radius=10)
        tags = {t["name"]: t for t in Quartermaster(self.dir).tags_view()["tags"]}
        self.assertEqual((tags["Home"]["containers"], tags["Home"]["items"]), (2, 502))
        self.assertEqual(tags["Store"]["kind"], "poi")
        self.assertEqual(qm.stock(tag="Store")["totalItems"], 51)
        self.assertEqual(qm.summary()["byTag"]["Home"]["containers"], 2)
        with self.assertRaises(LedgerError):
            qm.tag_set("bases", x=1, y=1)
        with self.assertRaises(LedgerError):
            qm.tag_set("Big", x=1, y=1, radius=5000)
        qm.tag_remove("Store")
        with self.assertRaises(LedgerError):
            qm.stock(tag="Store")

    def test_tools_wire_through_the_server(self):
        seed_world(self.dir)
        srv = self.server()
        payload(self.call(srv, "qm_tag_set", {"name": "Home", "kind": "base", "radius": 10}))
        payload(self.call(srv, "qm_shopping_set", {"action": "add", "item": "propane torch", "want": 3}))
        rows = payload(self.call(srv, "qm_shopping_list"))["entries"]
        self.assertEqual((rows[0]["atBases"], rows[0]["carried"], rows[0]["missing"]), (1, 1, 1))  # torch in the bag
        offline = self.server(live=False)
        rows = payload(self.call(offline, "qm_shopping_list"))["entries"]
        self.assertNotIn("carried", rows[0])
        r = self.call(offline, "qm_loot")
        self.assertTrue(r["isError"])
        self.assertIn("not running", text_of(r))
        st = payload(self.call(offline, "qm_status"))
        self.assertEqual(st["ledger"]["containers"], 4)
        c = payload(self.call(srv, "qm_containers", {"key": "v:s12:TruckBed"}))
        self.assertEqual(c["vscript"], "Base.PickUpTruck")
        saves = payload(self.call(srv, "qm_saves"))
        self.assertEqual(saves["saves"][0]["world"], "SimWorld")
        r = self.call(srv, "qm_saves", {"use": "nope"})
        self.assertTrue(r["isError"])

    def test_callout_targets(self):
        seed_world(self.dir)
        srv = self.server()
        payload(self.call(srv, "qm_tag_set", {"name": "Store", "kind": "poi", "x": 390, "y": 290, "x2": 410, "y2": 310}))
        payload(self.call(srv, "qm_callout", {"kind": "marker", "tag": "Store", "color": "red"}))
        payload(self.call(srv, "qm_callout", {"kind": "marker", "key": "v:s12:TruckBed", "seconds": 0}))
        payload(self.call(srv, "qm_callout", {"kind": "halo", "text": "Grab the nails"}))
        (_, a1), (_, a2), (_, a3) = srv.bridge.calls
        self.assertEqual((a1["x"], a1["y"], a1["z"], a1["r"]), (400, 300, 0, 1.0))
        self.assertEqual((a2["x"], a2["y"], a2["seconds"]), (130, 100, 0))
        self.assertEqual((a3["kind"], a3["text"]), ("halo", "Grab the nails"))
        self.assertTrue(self.call(srv, "qm_callout", {"kind": "marker"})["isError"])
        self.assertTrue(self.call(srv, "qm_callout", {"kind": "halo"})["isError"])
        self.assertTrue(self.call(srv, "qm_callout", {"kind": "marker", "tag": "Nowhere"})["isError"])


class TestLootAnnotation(Base):
    def test_keep_or_junk_hints(self):
        seed_world(self.dir)
        srv = self.server()
        payload(self.call(srv, "qm_tag_set", {"name": "Home", "kind": "base", "radius": 10}))
        payload(self.call(srv, "qm_shopping_set", {"action": "add", "item": "Base.Nails", "want": 600}))
        loot = payload(self.call(srv, "qm_loot"))
        items = {i["ft"]: i for i in loot["containers"][0]["items"]}
        nails = items["Base.Nails"]
        self.assertEqual(nails["atBases"], 500)
        self.assertEqual(nails["wanted"][0]["want"], 600)
        self.assertIn("ON SHOPPING LIST", nails["hints"])
        self.assertIn("500 at base", nails["hints"])
        self.assertIn("5 carried", nails["hints"])
        self.assertIn("unread skill book", items["Base.BookMechanic1"]["hints"])
        self.assertIn("teaches 1 recipe(s) you don't know", items["Base.MagazineWelding1"]["hints"])
        self.assertIn("poor condition", items["Base.Spoon"]["hints"])
        self.assertEqual(loot["shoppingEntries"], 1)
        payload(self.call(srv, "qm_shopping_set", {"action": "update", "item": "Base.Nails", "want": 100}))
        nails = {i["ft"]: i for i in payload(self.call(srv, "qm_loot"))["containers"][0]["items"]}["Base.Nails"]
        self.assertIn("on shopping list (target already met)", nails["hints"])

    def test_closed_panel(self):
        seed_world(self.dir)
        srv = self.server(FakeBridge({"loot_panel": {"open": False, "source": "live"}}))
        loot = payload(self.call(srv, "qm_loot"))
        self.assertFalse(loot["open"])
        self.assertIn("loot panel is closed", loot["hint"])


class TestEndToEnd(Base):
    def test_stdio_server_against_fake_game(self):
        seed_world(self.dir, live=False)
        with FakeZQMGame(self.dir, {"loot_panel": LOOT, "player_snapshot": SNAPSHOT}) as game:
            proc = subprocess.Popen([sys.executable, SERVER, "--lua-dir", self.dir, "--timeout", "5"],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                def rpc(id_, method, params=None):
                    msg = {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}
                    proc.stdin.write((json.dumps(msg) + "\n").encode())
                    proc.stdin.flush()
                    return json.loads(proc.stdout.readline())
                self.assertEqual(rpc(1, "initialize")["result"]["serverInfo"]["name"], "zomboid-quartermaster")
                self.assertEqual(len(rpc(2, "tools/list")["result"]["tools"]), len(EXPECTED_TOOLS))
                loot = payload(rpc(3, "tools/call", {"name": "qm_loot", "arguments": {}})["result"])
                self.assertEqual(loot["containers"][0]["items"][0]["ft"], "Base.Nails")
                snap = payload(rpc(4, "tools/call", {"name": "qm_player", "arguments": {}})["result"])
                self.assertEqual(snap["name"], "Kate Bishop")
                r = rpc(5, "tools/call", {"name": "run_lua_server", "arguments": {"code": "return 1"}})["result"]
                self.assertTrue(r["isError"])
                found = payload(rpc(6, "tools/call", {"name": "qm_find", "arguments": {"query": "mask"}})["result"])
                self.assertEqual(found["matches"], 1)
            finally:
                proc.stdin.close()
                proc.wait(10)
                proc.stdout.close()
                proc.stderr.close()
            self.assertEqual(game.seen, ["loot_panel", "player_snapshot"])
        leftovers = [n for n in os.listdir(self.dir) if n.startswith(("zqm_req_", "zqm_res_"))]
        self.assertEqual(leftovers, [])

    def test_piped_calls_are_answered_before_exit(self):
        seed_world(self.dir, live=False)
        lines = [json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                             "params": {"name": "qm_find", "arguments": {"query": "nails"}}}) for i in range(1, 6)]
        r = subprocess.run([sys.executable, SERVER, "--lua-dir", self.dir], input="\n".join(lines) + "\n",
                           capture_output=True, text=True, timeout=60)
        ids = sorted(json.loads(l)["id"] for l in r.stdout.splitlines() if l.strip())
        self.assertEqual(ids, [1, 2, 3, 4, 5])

    def test_bridge_raises_when_game_is_not_running(self):
        b = GameBridge(LocalTransport(self.dir), timeout_s=1)
        with self.assertRaises(GameError):
            b.call("ping")
        write(self.dir, "zqm_status.json", status_doc(t=time.time() - 600))
        self.assertFalse(b.is_live())
        self.assertEqual(b.status_summary()["bridge"], "offline")

    def test_check_and_list_tools(self):
        seed_world(self.dir, live=False)
        r = subprocess.run([sys.executable, SERVER, "--check", "--lua-dir", self.dir], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        report = json.loads(r.stdout)
        self.assertEqual(report["selfTest"], {"initialize": True, "toolsListed": len(EXPECTED_TOOLS), "fairPlayGate": True})
        self.assertEqual(report["ledger"]["containers"], 4)
        r = subprocess.run([sys.executable, SERVER, "--check", "--lua-dir", os.path.join(self.dir, "missing")],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        r = subprocess.run([sys.executable, SERVER, "--list-tools"], capture_output=True, text=True)
        self.assertEqual({l.split()[0] for l in r.stdout.splitlines() if l.strip()}, EXPECTED_TOOLS)

    def test_env_file(self):
        seed_world(self.dir, live=False)
        env_file = os.path.join(self.dir, "local.env")
        write(self.dir, "local.env", "# local settings\nZQM_LUA_DIR=%s\n" % self.dir)
        env = dict(os.environ)
        env.pop("ZQM_LUA_DIR", None)
        env.pop("ZOMBOID_LUA_DIR", None)
        r = subprocess.run([sys.executable, SERVER, "--check", "--env-file", env_file], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.path.realpath(json.loads(r.stdout)["luaDir"]), os.path.realpath(self.dir))


class TestInstaller(Base):
    def run_installer(self, *args):
        return subprocess.run([sys.executable, INSTALLER, "--mods-dir", os.path.join(self.dir, "mods")] + list(args),
                              capture_output=True, text=True)

    def test_dry_run_changes_nothing(self):
        r = self.run_installer("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "mods")))
        self.assertIn("quartermaster_mcp.py", r.stdout)
        self.assertIn("mcpServers", r.stdout)

    def test_copy_uninstall_and_foreign_mod(self):
        dst = os.path.join(self.dir, "mods", "ZomboidQuartermaster")
        self.assertEqual(self.run_installer().returncode, 0)
        self.assertTrue(os.path.isfile(os.path.join(dst, "42", "media", "lua", "server", "ZomboidQuartermaster", "ZQMBridge.lua")))
        self.assertFalse(any("__pycache__" in root for root, _, _ in os.walk(dst)))
        self.assertEqual(self.run_installer().returncode, 0)            # idempotent
        self.assertEqual(self.run_installer("--uninstall").returncode, 0)
        self.assertFalse(os.path.exists(dst))
        os.makedirs(dst)
        write(dst, "mod.info", "name=Other\nid=SomethingElse\n")
        r = self.run_installer()
        self.assertEqual(r.returncode, 1)
        self.assertIn("refusing", r.stderr)
        self.assertTrue(os.path.exists(os.path.join(dst, "mod.info")))


if __name__ == "__main__":
    unittest.main()
