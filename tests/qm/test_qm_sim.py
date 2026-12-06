#!/usr/bin/env python3
"""Offline tests of the Zomboid Quartermaster mod under a standalone Lua 5.1 (pip install lupa) with mocked engine
globals (tests/qm/qm_sim_prelude.lua). Single-player semantics: ZQMShared + ZQMBridge + ZQMTools + ZQMClient share
one Lua state. Covers the request loop, the fair-play surface (no exec tools, unopened containers never read), the
player snapshot with nested bags, loot-panel observation (debounce, container identity, floor, vehicles), the
observation log, callouts - and feeds the log the mod wrote into the Python ledger."""
import json
import os
import sys
import tempfile
import unittest

try:
    from lupa import lua51
except ImportError:  # pragma: no cover
    lua51 = None

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
MOD = os.path.join(ROOT, "mod", "Contents", "mods", "ZomboidQuartermaster")
LUA = os.path.join(MOD, "42", "media", "lua")
sys.path.insert(0, os.path.join(MOD, "mcp"))
FILES = [
    "shared/ZomboidQuartermaster/ZQMJson.lua",
    "shared/ZomboidQuartermaster/ZQMShared.lua",
    "server/ZomboidQuartermaster/ZQMBridge.lua",
    "server/ZomboidQuartermaster/ZQMTools.lua",
    "client/ZomboidQuartermaster/ZQMClient.lua",
]
GAME_TOOLS = ["callout", "clear_callouts", "loot_panel", "ping", "player_snapshot", "status", "tools_list"]


def _py(v):
    """lupa table -> plain Python (dict / list)."""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    try:
        items = list(v.items())
    except AttributeError:
        return v
    keys = [k for k, _ in items]
    if keys and all(isinstance(k, int) for k in keys) and sorted(keys) == list(range(1, len(keys) + 1)):
        return [_py(val) for _, val in sorted(items)]
    return {k: _py(val) for k, val in items}


@unittest.skipIf(lua51 is None, "lupa not installed (pip install lupa)")
class QMSim(unittest.TestCase):
    def setUp(self):
        self.rt = lua51.LuaRuntime(unpack_returned_tuples=True)
        with open(os.path.join(HERE, "qm_sim_prelude.lua"), encoding="utf-8") as f:
            self.rt.execute(f.read())
        # Kahlua does not have these: the mod must not rely on them
        self.rt.execute("next = nil; io = nil; bit = nil; math.random = nil; string.dump = nil; load = nil; "
                        "dofile = nil; loadfile = nil")
        self.rt.execute("SIM.setupWorld()")
        loader = self.rt.eval("function(s, n) local f, e = loadstring(s, n) if not f then error(e) end return f end")
        for rel in FILES:
            with open(os.path.join(LUA, rel), encoding="utf-8") as f:
                loader(f.read(), "=" + rel)()
        self.g = self.rt.globals()

    def tearDown(self):
        out = [self.g.SIM.out[i] for i in range(1, len(self.g.SIM.out) + 1)]
        errors = [l for l in out if "error" in l.lower()]
        self.assertEqual(errors, [], "the mod printed errors (swallowed by pcall)")
    # --- helpers --------------------------------------------------------------
    def lua(self, code):
        return self.rt.execute(code)

    def tool(self, name, args=None):
        fn = self.rt.eval("function(name, args) local t = ZQM.tools[name]; if not t then error('no tool ' .. name) end; "
                          "return ZQMJson.encode(t.fn(args)) end")
        return json.loads(fn(name, self.rt.table_from(args or {}, recursive=True)))

    def fs(self, name):
        return self.g.SIM.fs[name]

    def obs(self):
        sid = self.lua("return ZQM.saveId()")
        text = self.fs("zqm_obs_%s.log" % sid) or ""
        return [json.loads(l) for l in text.splitlines() if l.strip()]

    def request(self, n, tool, args=None, t=None):
        req = {"n": n, "t": t if t is not None else self.g.SIM.now, "tool": tool, "args": args or {}}
        self.g.SIM.fs["zqm_req_%d.json" % n] = json.dumps(req)
        self.lua("SIM.tick(1)")
        res = self.fs("zqm_res_%d.json" % n)
        return json.loads(res) if res else None

    def poll(self, n=1):
        """n client polls (0.5 s each)."""
        self.lua("SIM.tick(%d, 0.5)" % n)

    # --- the bridge and the fair-play surface -----------------------------------
    def test_registered_tools_are_read_only(self):
        names = _py(self.lua("return ZQM.toolNames()"))
        self.assertEqual(names, GAME_TOOLS)
        for bad in ("exec", "run_lua", "run_lua_server", "script_install", "spawn_item", "teleport"):
            self.assertIsNone(self.lua("return ZQM.tools['%s']" % bad))
        self.assertIsNone(self.lua("return ZQM.exec"))

    def test_request_loop_status_and_unknown_tool(self):
        self.lua("SIM.tick(1)")
        status = json.loads(self.fs("zqm_status.json"))
        self.assertEqual(status["mod"], "ZomboidQuartermaster")
        self.assertEqual(status["tools"], GAME_TOOLS)
        self.assertTrue(status["saveId"].startswith("q"))
        self.assertEqual(status["players"][0]["user"], "survivor")
        self.assertEqual(status["players"][0]["room"], "kitchen")
        saves = json.loads(self.fs("zqm_saves.json"))
        self.assertEqual(saves["active"], status["saveId"])
        self.assertEqual(saves["saves"][status["saveId"]]["world"], "SimWorld")
        self.assertEqual(self.g.SIM.moddata["ZomboidQuartermaster"]["saveId"], status["saveId"])

        r = self.request(1, "ping")
        self.assertTrue(r["ok"] and r["result"]["pong"])
        r = self.request(2, "run_lua_server", {"code": "return 1"})
        self.assertFalse(r["ok"])
        self.assertIn("unknown tool", r["error"])
        r = self.request(3, "ping", t=self.g.SIM.now - 600)
        self.assertFalse(r["ok"])
        self.assertIn("stale", r["error"])
        self.assertEqual(self.g.SIM.moddata["ZomboidQuartermaster"]["nextReq"], 4)

    def test_save_id_is_stable_across_reload(self):
        sid = self.lua("return ZQM.saveId()")
        self.lua("ZQM._saveId = nil")
        self.assertEqual(self.lua("return ZQM.saveId()"), sid)

    # --- player snapshot ------------------------------------------------------------
    def test_player_snapshot_nested_bags_skills_knowledge(self):
        self.g.SIM.moodles["HUNGRY"] = 2
        self.g.SIM.stats["HUNGER"] = 0.31234
        snap = self.tool("player_snapshot", {"full": True})
        self.assertEqual(snap["name"], "Kate Bishop")
        self.assertEqual(snap["profession"], "carpenter")
        self.assertEqual(snap["location"]["room"], "kitchen")
        self.assertEqual(snap["location"]["building"], "b17")
        self.assertEqual(snap["moodles"], {"HUNGRY": 2})
        self.assertEqual(snap["stats"]["HUNGER"], 0.312)
        skills = {s["id"]: s for s in snap["skills"]}
        self.assertEqual(skills["Woodwork"]["level"], 3)
        self.assertEqual(skills["Woodwork"]["boost"], 2)
        self.assertEqual(skills["Mechanics"]["mult"], 1.5)
        self.assertNotIn("None", skills)
        self.assertEqual([t["id"] for t in snap["traits"]], ["Handy", "Organized"])

        inv = snap["inventory"]
        top = {g["ft"]: g for g in inv["items"]}
        self.assertEqual(top["Base.Nails"]["n"], 1)
        self.assertTrue(top["Base.Bag_Schoolbag"]["bag"])
        bags = {b["path"]: b for b in inv["bags"]}
        self.assertEqual(set(bags), {"inventory/School Bag", "inventory/School Bag/First Aid Kit"})
        self.assertEqual(bags["inventory/School Bag"]["slot"], "worn")
        self.assertEqual(bags["inventory/School Bag/First Aid Kit"]["slot"], "inside")
        self.assertEqual(bags["inventory/School Bag/First Aid Kit"]["depth"], 2)
        self.assertEqual(bags["inventory/School Bag/First Aid Kit"]["items"][0], {
            "ft": "Base.Bandage", "name": "Bandage", "n": 2, "w": 0.2})
        self.assertEqual(inv["equipped"]["primary"]["cond"], 90)
        self.assertEqual(inv["worn"][0]["location"], "Back")

        k = snap["knowledge"]
        self.assertEqual(k["knownRecipes"], 2)
        self.assertEqual(k["recipes"], ["Basic Mechanics", "Make Metal Walls"])
        self.assertEqual(k["books"], ["Base.BookCarpentry1"])
        self.assertEqual(k["printMedia"], ["Base.Magazine_Fishing_1"])
        lean = self.tool("player_snapshot")
        self.assertNotIn("recipes", lean["knowledge"])

    def test_player_snapshot_does_not_read_world_containers(self):
        self.tool("player_snapshot", {"full": True})
        self.assertEqual(self.lua("return SIM.counter.reads + SIM.wardrobe.reads + SIM.truckBed.reads"), 0)

    # --- loot panel observation -------------------------------------------------------
    def test_loot_panel_recorded_after_debounce_once(self):
        self.lua("SIM.show({SIM.counter, SIM.wardrobe})")
        self.poll(1)
        self.assertEqual(self.obs(), [])          # one identical poll is not enough
        self.poll(1)
        recs = self.obs()
        self.assertEqual(len(recs), 1)
        r = recs[0]
        self.assertEqual(r["kind"], "world")
        self.assertEqual(r["key"], "w:12,22,0:counter:2:0")
        self.assertEqual((r["x"], r["y"], r["z"], r["room"], r["building"]), (12, 22, 0, "kitchen", "b17"))
        self.assertEqual(r["user"], "survivor")
        self.assertEqual(r["wh"], 100.0)
        items = {g["ft"]: g for g in r["items"]}
        self.assertEqual(items["Base.Nails"]["n"], 12)
        self.assertEqual(items["Base.Hammer"]["cond"], 20)
        self.assertEqual(items["Base.Bread"]["rotten"], 1)
        self.assertEqual((items["Base.PropaneTank"]["uses"], items["Base.PropaneTank"]["usesMax"]), (4, 10))
        self.assertEqual(items["Base.BookCarpentry1"]["skill"], "Carpentry")
        self.assertTrue(items["Base.BookCarpentry1"]["read"])        # in getAlreadyReadBook()
        self.assertFalse(items["Base.BookCarpentry2"]["read"])
        self.assertEqual(items["Base.BookCarpentry2"]["levels"], [3, 4])
        self.assertEqual(items["Base.MagazineWelding1"]["unknownRecipes"], ["Make Metal Roof"])
        self.assertFalse(items["Base.MagazineWelding1"]["read"])
        self.assertNotIn("sig", r)
        # same contents: nothing new; changed contents: a new record
        self.poll(6)
        self.assertEqual(len(self.obs()), 1)
        self.lua("SIM.take(SIM.counter, SIM.counter.list[1])")
        self.poll(2)
        recs = self.obs()
        self.assertEqual(len(recs), 2)
        self.assertEqual({g["ft"]: g for g in recs[1]["items"]}["Base.Nails"]["n"], 11)

    def test_only_the_selected_container_is_read(self):
        # the wardrobe is a button in the loot panel but never selected: its contents stay unknown
        self.lua("SIM.show({SIM.counter, SIM.wardrobe, SIM.truckBed})")
        self.poll(10)
        self.tool("loot_panel")
        self.tool("player_snapshot", {"full": True})
        self.lua("SIM.tick(50)")
        self.assertEqual(self.lua("return SIM.wardrobe.reads"), 0)
        self.assertEqual(self.lua("return SIM.truckBed.reads"), 0)
        self.assertGreater(self.lua("return SIM.counter.reads"), 0)
        self.assertNotIn("Base.WeldingMask", json.dumps(self.obs()))
        loot = self.tool("loot_panel")
        self.assertEqual([b["ctype"] for b in loot["nearby"]], ["counter", "wardrobe", "TruckBed"])
        self.assertNotIn("Base.WeldingMask", json.dumps(loot))

    def test_closed_or_collapsed_panel_is_not_read(self):
        self.lua("SIM.show({SIM.counter}); SIM.loot.isCollapsed = true")
        self.poll(5)
        self.lua("SIM.loot.isCollapsed = false; SIM.loot.visible = false")
        self.poll(5)
        self.assertEqual(self.obs(), [])
        self.assertEqual(self.lua("return SIM.counter.reads"), 0)
        self.assertFalse(self.tool("loot_panel")["open"])

    def test_vehicle_bag_and_floor_keys(self):
        self.lua("SIM.show({SIM.truckBed})")
        self.poll(2)
        # a duffel bag lying in the street, with a box inside it
        self.lua("""
            DUFFEL = SIM.dropped(SIM.street, { ft = 'Base.Bag_DuffelBag', name = 'Duffel Bag', bag = 'Bag_DuffelBag',
                items = { SIM.item({ ft = 'Base.ScrewsBox', name = 'Box of Screws' }) } })
            SIM.show({DUFFEL.inv})
        """)
        self.poll(2)
        # the floor: items on two squares around the player
        self.lua("""
            local floor = SIM.container('floor', {
                SIM.dropped(SIM.kitchen, { ft = 'Base.Plank', name = 'Plank' }),
                SIM.dropped(SIM.kitchen, { ft = 'Base.Plank', name = 'Plank' }) })
            SIM.show({floor})
        """)
        self.poll(2)
        recs = {r["key"]: r for r in self.obs()}
        self.assertIn("v:s12:TruckBed", recs)
        v = recs["v:s12:TruckBed"]
        self.assertEqual((v["kind"], v["vscript"], v["x"], v["y"]), ("vehicle", "Base.PickUpTruck", 30, 22))
        bag_key = [k for k in recs if k.startswith("i:")][0]
        self.assertEqual(recs[bag_key]["bag"], "Base.Bag_DuffelBag")
        self.assertEqual((recs[bag_key]["x"], recs[bag_key]["y"]), (30, 22))
        self.assertEqual(recs["f:12,22,0"]["items"][0]["n"], 2)
        # the reachable empty square next to the player is recorded as empty (picked-up floor loot is cleared)
        self.assertEqual(recs["f:13,22,0"]["items"], [])

    def test_carried_bags_are_not_ledger_containers(self):
        self.lua("SIM.show({SIM.backpack.inv})")
        self.poll(4)
        self.lua("SIM.show({SIM.pouch.inv})")
        self.poll(4)
        self.assertEqual(self.obs(), [])

    def test_loot_panel_tool_adds_carried_counts(self):
        self.lua("SIM.show({SIM.counter})")
        loot = self.tool("loot_panel")
        self.assertTrue(loot["open"])
        self.assertEqual(loot["source"], "live")
        items = {g["ft"]: g for g in loot["containers"][0]["items"]}
        self.assertEqual(items["Base.Nails"]["carried"], 2)   # one loose + one in the backpack
        self.assertEqual(items["Base.Hammer"]["carried"], 0)
        self.assertEqual(len(self.obs()), 1)                   # asking also records what is shown

    # --- callouts ---------------------------------------------------------------------
    def test_callouts_marker_halo_clear_and_expiry(self):
        r = self.request(1, "callout", {"kind": "marker", "x": 12, "y": 22, "z": 0, "text": "nails here", "seconds": 5})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["result"]["result"], {"homing": True, "ring": True})
        self.assertEqual(self.lua("return #SIM.markers"), 2)
        self.assertEqual(self.lua("return SIM.halos[1]"), "nails here")
        self.lua("SIM.tick(60)")
        self.assertEqual(self.lua("return #SIM.markers"), 0)
        r = self.request(2, "callout", {"kind": "marker", "x": 99, "y": 99})   # unloaded square: homing arrow only
        self.assertEqual(r["result"]["result"], {"homing": True, "ring": False})
        r = self.request(3, "clear_callouts")
        self.assertEqual(r["result"]["result"]["removed"], 1)
        self.assertEqual(self.lua("return #SIM.markers"), 0)
        r = self.request(4, "callout", {"kind": "halo", "text": "Junk it"})
        self.assertTrue(r["ok"])
        self.assertEqual(self.lua("return SIM.halos[#SIM.halos]"), "Junk it")
        r = self.request(5, "callout", {"kind": "halo"})
        self.assertFalse(r["ok"])

    # --- Lua writes, Python reads ---------------------------------------------------------
    def test_python_ledger_reads_the_log_the_mod_wrote(self):
        from zqm_ledger import Quartermaster
        self.lua("SIM.show({SIM.counter})")
        self.poll(2)
        self.lua("SIM.show({SIM.truckBed})")
        self.poll(2)
        self.lua("SIM.tick(1)")
        with tempfile.TemporaryDirectory() as d:
            for name in ("zqm_status.json", "zqm_saves.json", "zqm_obs_%s.log" % self.lua("return ZQM.saveId()")):
                with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                    f.write(self.fs(name))
            qm = Quartermaster(d)
            qm.tag_set("Home", kind="base", radius=10)          # at the player's position from zqm_status.json
            self.assertEqual(qm.stock(query="nails")["items"][0]["n"], 12)
            found = qm.find("sheet")
            self.assertEqual(found["results"][0]["where"]["key"], "v:s12:TruckBed")
            self.assertEqual(found["results"][0]["where"]["distance"], 18)
            self.assertEqual(qm.find("welding mask")["matches"], 0)


if __name__ == "__main__":
    unittest.main()
