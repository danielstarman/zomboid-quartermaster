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
            if rel.endswith("ZQMJson.lua"):
                # ZQMJson's wide-char probe pcall(string.char, 256) only fails on plain Lua (Kahlua strings are
                # UTF-16, so it succeeds in game): not a game-side error
                self.rt.execute("for i = #SIM.caught, 1, -1 do if SIM.caught[i]:find('bad argument #1', 1, true) "
                                "then table.remove(SIM.caught, i) end end")
        self.g = self.rt.globals()

    def tearDown(self):
        out = [self.g.SIM.out[i] for i in range(1, len(self.g.SIM.out) + 1)]
        errors = [l for l in out if "error" in l.lower()]
        self.assertEqual(errors, [], "the mod printed errors (swallowed by pcall)")
        caught = [self.g.SIM.caught[i] for i in range(1, len(self.g.SIM.caught) + 1)]
        self.assertEqual(caught, [], "errors caught by pcall (Kahlua still logs these as red errors)")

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

    # --- no red errors on normal paths (Kahlua logs even pcall-caught errors) --------------
    def test_first_boot_with_missing_or_blank_saves_file(self):
        self.assertIsNone(self.fs("zqm_saves.json"))
        self.lua("SIM.tick(1)")
        sid = self.lua("return ZQM.saveId()")
        self.assertEqual(json.loads(self.fs("zqm_saves.json"))["active"], sid)
        for blank in ("", "  \n"):
            self.g.SIM.fs["zqm_saves.json"] = blank
            self.lua("ZQM._savesActive = nil; SIM.now = SIM.now + 120; SIM.tick(1)")
            self.assertEqual(json.loads(self.fs("zqm_saves.json"))["saves"][sid]["world"], "SimWorld")
        # tearDown: nothing was caught by pcall

    def test_json_decode_blank_input_returns_nil_without_raising(self):
        for blank in ("", "   ", "\n\t"):
            self.assertEqual(self.lua("return ZQMJson.decode(%r)" % blank), (None, "empty input"))
        v, err = self.lua("return ZQMJson.decode('{')")
        self.assertIsNone(v)
        self.assertIsInstance(err, str)
        self.lua("SIM.caught = {}")      # malformed JSON is still reported through the internal pcall

    def test_unexposed_java_collections_are_copied_not_iterated(self):
        # like Kahlua: HashMap$KeySet / iterator objects cannot be indexed, so coll:iterator() would throw
        LuaError = lua51.LuaError
        with self.assertRaises(LuaError):
            self.lua("return SIM.jmap({'a'}).keySet():iterator()")
        with self.assertRaises(LuaError):
            self.lua("return SIM.jset({'a'}):iterator():hasNext()")
        self.lua("SIM.player.literature = { ['Base.Book_Z'] = true, ['Base.Book_A'] = true }")
        lean = self.tool("player_snapshot")["knowledge"]
        self.assertEqual((lean["readLiterature"], lean["readPrintMedia"], lean["readBooks"]), (2, 1, 1))
        full = self.tool("player_snapshot", {"full": True})["knowledge"]
        self.assertEqual(full["literature"], ["Base.Book_A", "Base.Book_Z"])
        self.assertEqual(full["printMedia"], ["Base.Magazine_Fishing_1"])

    def test_rejected_requests_do_not_raise(self):
        r = self.request(1, "player_snapshot", {"player": "nobody"})
        self.assertEqual((r["ok"], r["error"]), (False, "player not in game: nobody"))
        r = self.request(2, "callout", {"kind": "laser"})
        self.assertEqual(r["error"], "kind must be halo or marker")
        r = self.request(3, "callout", {"kind": "marker", "x": "east"})
        self.assertEqual(r["error"], "args.x must be a number; marker needs x and y")
        r = self.request(4, "callout", {"kind": "halo", "text": 5})
        self.assertEqual(r["error"], "args.text must be a string; halo needs text")
        r = self.request(5, "ping", "not an object")
        self.assertEqual(r["error"], "'args' must be an object")
        self.assertEqual(self.lua("return ZQM.stats.errors"), 5)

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
        self.assertEqual(inv["worn"][0]["location"], "base:back")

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

    def test_player_snapshot_hides_infection_and_reports_hud_weight(self):
        self.lua("SIM.player.inv.capacityWeight = 9.876; SIM.player.maxWeight = 12")
        snap = self.tool("player_snapshot")
        self.assertNotIn("infected", snap["body"])       # hidden Knox infection is never exposed
        self.assertNotIn("wounds", snap["body"])
        self.assertIn("health", snap["body"])
        self.assertEqual((snap["inventory"]["weight"], snap["inventory"]["maxWeight"]), (9.88, 12))

    def test_player_wounds_follow_health_panel_visibility(self):
        self.lua("""
            SIM.player.bodyParts = {
                SIM.bodyPart("Hand_L", { scratched = true, cut = true, bleeding = true, glass = true }),
                SIM.bodyPart("ForeArm_R", { bitten = true, deepWounded = true, burn = true, bullet = true }),
                SIM.bodyPart("Head", { stitched = true, woundInfection = 0.3 }),
                SIM.bodyPart("UpperLeg_R", { fracture = true }),
                SIM.bodyPart("LowerLeg_R", { fracture = true, splinted = true }),
                SIM.bodyPart("Torso_Upper", {
                    bandageLife = 0, burn = true, glass = true, bullet = true, woundInfection = 0.9 }),
                SIM.bodyPart("Torso_Lower", { bandageLife = 5 }),
                SIM.bodyPart("Neck", { scratched = true, woundInfection = 0.1 }),
                SIM.bodyPart("Foot_L", { pain = 20 }),
                SIM.bodyPart("Foot_R", {}),
            }
        """)
        body = self.tool("player_snapshot")["body"]
        self.assertEqual(body["bleedingParts"], 1)
        self.assertEqual(body["wounds"], [
            {"part": "Hand_L", "scratched": True, "cut": True, "bleeding": True, "lodgedGlass": True},
            {"part": "ForeArm_R", "bitten": True, "deepWounded": True, "burned": True, "lodgedBullet": True},
            {"part": "Head", "stitched": True, "woundInfected": True},
            {"part": "UpperLeg_R", "fractured": True},
            {"part": "LowerLeg_R", "splinted": True},
            {"part": "Torso_Upper", "bandaged": True, "bandageDirty": True},
            {"part": "Torso_Lower", "bandaged": True},
            {"part": "Neck", "scratched": True},
        ])
        self.lua("SIM.player.levels.Doctor = 2")
        body = self.tool("player_snapshot")["body"]
        self.assertEqual(body["wounds"][-1], {"part": "Neck", "scratched": True, "woundInfected": True})
        self.assertEqual(self.lua("return SIM.hiddenInfectionReads or 0"), 0)

    def test_hidden_bandage_dummies_are_not_items(self):
        self.lua("""
            local dummy = SIM.item{ ft = "Base.Bandage_RightUpperLeg", cat = "TEST", w = 0, hidden = true }
            SIM.put(SIM.player.inv, dummy)
            SIM.put(SIM.player.inv, SIM.item{ ft = "Base.Bandage", name = "Bandage", w = 0.1 })
            SIM.player.worn = { { item = dummy, location = "base:bandage" } }
        """)
        inv = self.tool("player_snapshot")["inventory"]
        fts = {g["ft"] for g in inv["items"]}
        self.assertIn("Base.Bandage", fts)
        self.assertNotIn("Base.Bandage_RightUpperLeg", fts)
        self.assertEqual([w["location"] for w in inv["worn"]], ["base:back"])

    def test_recipe_magazines_and_schematics_use_known_recipes(self):
        # isRecipeKnown(String) is always true in the sim (as in B42.21): read status must not rely on it
        self.lua("""
            local inv = SIM.player.inv
            SIM.put(inv, SIM.item{ ft = "Base.BookCarpentry1", skill = "Woodwork", pages = 220 })
            SIM.put(inv, SIM.item{ ft = "Base.SmithingMag2", recipes = { "Make Nails", "Basic Mechanics" } })
            SIM.put(inv, SIM.item{ ft = "Base.MeleeWeaponSchematic", modData = { learnedRecipe = "Make Spear" } })
            SIM.put(inv, SIM.item{ ft = "Base.MeleeWeaponSchematic", modData = { learnedRecipe = "Make Metal Walls" } })
            SIM.put(inv, SIM.item{ ft = "Base.HuntingMag3", recipes = { "Make Snare" } })
            SIM.player.books = { "Base.BookCarpentry1", "Base.HuntingMag3", "Base.MeleeWeaponSchematic" }
            for _, ft in ipairs({ "Base.ArmorSchematic", "Base.SurvivalSchematic" }) do
                SIM.put(inv, SIM.item{ ft = ft, modData = { learnedRecipe = "Make Spear" } })
                SIM.player.books[#SIM.player.books + 1] = ft
            end
            SIM.put(inv, SIM.item{ ft = "Base.Magazine_Popular", modData = { printMedia = { title = "Base.Magazine_Fishing_1" } } })
        """)
        items = {g["ft"]: g for g in self.tool("player_snapshot")["inventory"]["items"]}
        mag = items["Base.SmithingMag2"]
        self.assertEqual((mag["read"], mag["teaches"], mag["unknownRecipes"]), (False, 2, ["Make Nails"]))
        sch = items["Base.MeleeWeaponSchematic"]
        self.assertEqual((sch["read"], sch["teaches"], sch["unknownRecipes"]), (False, 2, ["Make Spear"]))
        self.assertEqual((items["Base.HuntingMag3"]["read"], items["Base.HuntingMag3"]["unknownRecipes"]),
                         (False, ["Make Snare"]))
        for ft in ("Base.ArmorSchematic", "Base.SurvivalSchematic"):
            self.assertEqual((items[ft]["read"], items[ft]["unknownRecipes"]), (False, ["Make Spear"]))
        self.assertTrue(items["Base.Magazine_Popular"]["read"])          # print media read by title
        self.assertTrue(items["Base.BookCarpentry1"]["read"])             # skill books still honor fullType history
        self.lua("SIM.player.recipes = { 'Make Nails', 'Basic Mechanics', 'Make Spear', 'Make Metal Walls' }")
        items = {g["ft"]: g for g in self.tool("player_snapshot")["inventory"]["items"]}
        self.assertTrue(items["Base.SmithingMag2"]["read"])
        self.assertEqual(items["Base.SmithingMag2"]["unknownRecipes"], [])
        self.assertTrue(items["Base.MeleeWeaponSchematic"]["read"])

    def test_empty_bags_and_containers_encode_item_arrays(self):
        self.lua("""
            local empty = SIM.item{ ft = "Base.Bag_DuffelBag", bag = "Bag_DuffelBag" }
            SIM.put(SIM.player.inv, empty)
            local crate = SIM.furniture(SIM.kitchen, "crate", {})
            SIM.show({crate})
        """)
        inv = self.tool("player_snapshot")["inventory"]
        bag = next(b for b in inv["bags"] if b["ft"] == "Base.Bag_DuffelBag")
        self.assertEqual(bag["items"], [])
        self.assertEqual(self.tool("loot_panel")["containers"][0]["items"], [])
        self.assertEqual(self.obs()[0]["items"], [])

    def test_firearm_parts_in_equipped_attached_and_observed_items(self):
        self.lua("""
            local equipped = SIM.item{ ft = "Base.Pistol", weaponParts = { "Tritium Pistol Sights", "Red Dot Sight" } }
            local attached = SIM.item{ ft = "Base.Pistol", weaponParts = {} }
            local inv = SIM.player.inv
            SIM.put(inv, equipped)
            SIM.put(inv, attached)
            SIM.player.primary = equipped
            SIM.player.attached = { { item = attached, location = "Holster Right" } }
        """)
        inv = self.tool("player_snapshot")["inventory"]
        parts = ["Red Dot Sight", "Tritium Pistol Sights"]
        self.assertEqual(inv["equipped"]["primary"]["parts"], parts)
        self.assertNotIn("parts", inv["attached"][0])
        pistols = [g for g in inv["items"] if g["ft"] == "Base.Pistol"]
        self.assertEqual([(g["n"], g.get("parts")) for g in pistols], [(1, None), (1, parts)])
        self.lua("""
            local gun = SIM.item{ ft = "Base.Pistol", weaponParts = { "Tritium Pistol Sights" } }
            SWAPPED = gun.spec
            SIM.put(SIM.counter, gun)
            SIM.show({SIM.counter})
        """)
        self.poll()
        self.lua("SWAPPED.weaponParts[1] = 'Red Dot Sight'")
        self.poll()
        pistols = [it for rec in self.obs() for it in rec["items"] if it["ft"] == "Base.Pistol"]
        self.assertEqual([g["parts"] for g in pistols], [["Tritium Pistol Sights"], ["Red Dot Sight"]])
        self.lua("SIM.player.attached[1].item.spec.weaponParts = { 'Red Dot Sight' }")
        self.assertEqual(self.tool("player_snapshot")["inventory"]["attached"][0]["parts"], ["Red Dot Sight"])

    def test_fluid_contents_fill_and_known_taint(self):
        self.lua("""
            local inv = SIM.player.inv
            local function gas(amt) return SIM.item{ ft = "Base.PetrolCan", name = "Gas Can",
                fluid = amt and { amt = amt, cap = 10, fluids = { { name = "Petrol" } } } or { amt = 0, cap = 10 } } end
            SIM.put(inv, gas(10)); SIM.put(inv, gas(4)); SIM.put(inv, gas(nil))
            SIM.put(inv, SIM.item{ ft = "Base.WaterBottle", name = "Water Bottle", fluid = { amt = 0.6, cap = 0.8,
                fluids = { { name = "Whiskey", pct = 0.4 }, { name = "Water", pct = 0.58 }, { name = "Poison", pct = 0.02, secret = true } } } })
            SIM.put(inv, SIM.item{ ft = "Base.WaterBottle", name = "Water Bottle", fluid = { amt = 0.8, cap = 0.8,
                fluids = { { name = "Water" } }, tainted = true, taintKnown = true } })
            SIM.put(inv, SIM.item{ ft = "Base.WaterBottle", name = "Water Bottle", fluid = { amt = 0.5, cap = 0.8,
                fluids = { { name = "Water" } }, tainted = true } })
            SIM.player.primary = SIM.item{ ft = "Base.Disinfectant", name = "Bottle", fluid = { cap = 0.3,
                hiddenAmount = true, fluids = { { name = "Disinfectant" } } } }
        """)
        inv = self.tool("player_snapshot")["inventory"]
        rows = {(g["ft"], g.get("fluid"), g.get("tainted")): g for g in inv["items"]}
        petrol = rows[("Base.PetrolCan", "Petrol", None)]
        self.assertEqual((petrol["n"], petrol["fluidAmt"], petrol["fluidCap"]), (2, 14, 20))
        self.assertEqual(rows[("Base.PetrolCan", "empty", None)]["fluidAmt"], 0)
        mix = rows[("Base.WaterBottle", "Water + Whiskey", None)]    # largest share first; the secret fluid is hidden
        self.assertEqual((mix["fluidAmt"], mix["fluidCap"]), (0.6, 0.8))
        self.assertEqual(rows[("Base.WaterBottle", "Water", 1)]["fluidAmt"], 0.8)        # taint known
        self.assertEqual(rows[("Base.WaterBottle", "Water", None)]["fluidAmt"], 0.5)     # taint not known yet
        primary = inv["equipped"]["primary"]
        self.assertEqual(primary["fluid"], "Disinfectant")
        self.assertNotIn("fluidAmt", primary)                                           # container hides it
        self.assertEqual(self.lua("return SIM.fluidSamples"), 0)                        # samples released

    def test_loot_record_changes_when_fluid_level_changes(self):
        self.lua("""
            SIM.can = { amt = 10, cap = 10, fluids = { { name = "Petrol" } } }
            SIM.put(SIM.counter, SIM.item{ ft = "Base.PetrolCan", name = "Gas Can", fluid = SIM.can })
            SIM.show({SIM.counter})
        """)
        self.poll(2)
        self.assertEqual(len(self.obs()), 1)
        self.lua("SIM.can.amt = 3")
        self.poll(2)
        recs = self.obs()
        self.assertEqual(len(recs), 2)
        can = [g for g in recs[1]["items"] if g["ft"] == "Base.PetrolCan"][0]
        self.assertEqual((can["fluid"], can["fluidAmt"]), ("Petrol", 3))

    def test_food_freshness_counts_stale_apart_from_rotten(self):
        self.lua("""
            local inv = SIM.player.inv
            local function patty(age) return SIM.item{ ft = "Base.BeefPatty", name = "Beef Patty", cat = "Food",
                food = { age = age, off = 2, offMax = 4, rotten = age >= 4 } } end
            SIM.put(inv, patty(1)); SIM.put(inv, patty(3)); SIM.put(inv, patty(3)); SIM.put(inv, patty(5))
            SIM.put(inv, SIM.item{ ft = "Base.TinnedBeans", name = "Beans", cat = "Food",
                food = { age = 50, off = 1000000000, offMax = 1000000000 } })
        """)
        items = {g["ft"]: g for g in self.tool("player_snapshot")["inventory"]["items"]}
        patty = items["Base.BeefPatty"]
        self.assertEqual((patty["n"], patty.get("stale"), patty.get("rotten")), (4, 2, 1))
        self.assertNotIn("stale", items["Base.TinnedBeans"])        # non-perishable: never stale

    def test_named_media_sharing_a_fulltype_stay_apart(self):
        self.lua("""
            for _, t in ipairs({ "Home Welding Guide", "Making Sushi at Home", "Woodcraft E2", "Home Welding Guide" }) do
                SIM.put(SIM.counter, SIM.item{ ft = "Base.VHS_Retail", name = "VHS: " .. t, cat = "Entertainment" })
            end
            SIM.put(SIM.player.inv, SIM.item{ ft = "Base.VHS_Retail", name = "VHS: Woodcraft E2" })
            SIM.show({SIM.counter})
        """)
        loot = self.tool("loot_panel")
        tapes = {g["name"]: g for g in loot["containers"][0]["items"] if g["ft"] == "Base.VHS_Retail"}
        self.assertEqual({k: v["n"] for k, v in tapes.items()},
                         {"VHS: Home Welding Guide": 2, "VHS: Making Sushi at Home": 1, "VHS: Woodcraft E2": 1})
        self.assertEqual(tapes["VHS: Woodcraft E2"]["carried"], 1)       # carried count is per title
        self.assertEqual(tapes["VHS: Making Sushi at Home"]["carried"], 0)

    # --- loot panel observation -------------------------------------------------------
    def test_loot_panel_recorded_on_first_poll_in_single_player(self):
        self.lua("SIM.show({SIM.counter, SIM.wardrobe})")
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

    def _counter_nails(self, rec):
        return {g["ft"]: g for g in rec["items"]}.get("Base.Nails", {}).get("n", 0)

    def test_quick_drop_off_then_close_is_still_recorded(self):
        self.lua("SIM.show({SIM.counter})")
        self.poll(1)
        self.assertEqual(len(self.obs()), 1)
        # drop three rags in and hit Esc before the next poll
        self.lua("""
            for _, it in ipairs(SIM.items(3, { ft = 'Base.RippedSheets', name = 'Ripped Sheets' })) do SIM.put(SIM.counter, it) end
            SIM.fire('OnContainerUpdate')
            SIM.hide()
        """)
        self.lua("SIM.tick(1, 0.05)")       # under the 0.1 s floor: no poll yet
        self.lua("SIM.tick(30, 0.1)")
        recs = self.obs()
        self.assertEqual(len(recs), 2)
        self.assertEqual({g["ft"]: g for g in recs[1]["items"]}["Base.RippedSheets"]["n"], 3)
        self.assertEqual(recs[1]["key"], "w:12,22,0:counter:2:0")
        # the flush does not pretend the panel is still open
        self.assertFalse(self.tool("loot_panel")["open"])
        # the watch lapses: later changes to a closed container are not read
        reads = self.lua("return SIM.counter.reads")
        self.lua("SIM.take(SIM.counter, SIM.counter.list[1])")
        self.poll(10)
        self.assertEqual(len(self.obs()), 2)
        self.assertEqual(self.lua("return SIM.counter.reads"), reads)

    def test_switching_tabs_right_after_a_drop_off_records_it(self):
        self.lua("SIM.show({SIM.counter, SIM.truckBed})")
        self.poll(1)
        self.lua("SIM.take(SIM.counter, SIM.counter.list[1]); SIM.show({SIM.counter, SIM.truckBed}, SIM.truckBed)")
        self.poll(1)
        by_key = {}
        for r in self.obs():
            by_key.setdefault(r["key"], []).append(r)
        self.assertEqual(self._counter_nails(by_key["w:12,22,0:counter:2:0"][-1]), 11)
        self.assertIn("v:s12:TruckBed", by_key)

    def test_transfer_into_a_seen_container_updates_the_ledger(self):
        self.lua("SIM.show({SIM.counter})")
        self.poll(1)
        self.lua("SIM.hide()")
        self.poll(10)                         # well past the linger
        self.assertEqual(len(self.obs()), 1)
        # panel shows the truck; the player drags nails from his pocket onto the counter's button
        self.lua("""
            SIM.show({SIM.counter, SIM.truckBed}, SIM.truckBed)
            local nails
            for _, it in ipairs(SIM.player.inv.list) do if it.spec.ft == 'Base.Nails' then nails = it end end
            SIM.transfer(nails, SIM.player.inv, SIM.counter)
        """)
        self.lua("SIM.tick(5, 0.1)")
        counter = [r for r in self.obs() if r["key"] == "w:12,22,0:counter:2:0"]
        self.assertEqual(len(counter), 2)
        self.assertEqual(self._counter_nails(counter[-1]), 13)
        self.assertEqual(self.lua("return ISInventoryTransferAction.performed"), 1)

    def test_transfer_into_an_unseen_container_reveals_nothing(self):
        self.lua("""
            SIM.show({SIM.counter, SIM.wardrobe})
            local nails
            for _, it in ipairs(SIM.player.inv.list) do if it.spec.ft == 'Base.Nails' then nails = it end end
            SIM.transfer(nails, SIM.player.inv, SIM.wardrobe)
        """)
        self.poll(10)
        self.lua("SIM.hide()")
        self.poll(10)
        self.assertEqual(self.lua("return SIM.wardrobe.reads"), 0)
        self.assertNotIn("Base.WeldingMask", json.dumps(self.obs()))
        self.assertEqual({r["key"] for r in self.obs()}, {"w:12,22,0:counter:2:0"})
        self.assertEqual(self.lua("return ISInventoryTransferAction.performed"), 1)

    def test_transfer_by_a_remote_player_is_ignored(self):
        self.lua("SIM.show({SIM.counter})")
        self.poll(1)
        self.lua("SIM.hide()")
        self.poll(10)
        self.lua("""
            local other = SIM.newPlayer('stranger', 12, 22, 0)
            other.remote = true
            local it = SIM.put(other.inv, SIM.item({ ft = 'Base.Nails', name = 'Nails', w = 0.01 }))
            SIM.transfer(it, other.inv, SIM.counter, other)
        """)
        self.poll(10)
        self.assertEqual(len(self.obs()), 1)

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

    def test_vehicle_movement_requires_a_fresh_interaction_even_on_return(self):
        self.lua("""
            ORIGINAL = SIM.truck:getSquare()
            MOVED = SIM.square(100, 150, 1, nil, nil, "TownZone")
            GLOVE = SIM.vehiclePart(SIM.truck, "GloveBox", "GloveBox", {})
            UNOPENED = SIM.vehiclePart(SIM.truck, "SeatRearLeft", "SeatRearLeft", {})
            SIM.show({SIM.truckBed, GLOVE, UNOPENED}, SIM.truckBed)
        """)
        self.poll()
        self.lua("SIM.hide(); SIM.truck.getSquare = function() return MOVED end")
        self.poll()
        self.assertEqual([(r["part"], r["x"]) for r in self.obs()], [("TruckBed", 30)])
        self.lua("SIM.show({SIM.truckBed, GLOVE, UNOPENED}, GLOVE)")
        self.poll()
        self.lua("SIM.hide(); SIM.truck.getSquare = function() return ORIGINAL end")
        self.poll()
        self.lua("SIM.show({SIM.truckBed, GLOVE, UNOPENED}, SIM.truckBed)")
        self.poll()
        self.lua("""
            SIM.hide()
            SIM.truck.getSquare = function() return MOVED end
            SIM.show({SIM.truckBed, GLOVE, UNOPENED}, SIM.truckBed)
        """)
        self.poll()
        self.assertEqual([(r["part"], r["x"], r["y"], r["z"]) for r in self.obs()],
                         [("TruckBed", 30, 22, 0), ("GloveBox", 100, 150, 1), ("TruckBed", 30, 22, 0),
                          ("TruckBed", 100, 150, 1)])
        self.assertEqual(self.lua("return UNOPENED.reads"), 0)

    def test_mp_vehicle_reopen_resends_after_another_client_reports_movement(self):
        self.lua("""
            isClient = function() return true end
            local player, client = SIM.player, ZQMClient
            local original = SIM.truck:getSquare()
            local moved = SIM.square(100, 150, 0, nil, nil, "TownZone")
            local glove = SIM.vehiclePart(SIM.truck, "GloveBox", "GloveBox", {})
            local function poll(container)
                SIM.show({container})
                for _ = 1, client.STABLE_MP + 1 do client.pollPlayer(0, player) end
            end
            local function deliver()
                for _, command in ipairs(SIM.sent) do
                    SIM.fire("OnClientCommand", command.module, command.cmd, player, command.args)
                end
                SIM.sent = {}
            end
            poll(SIM.truckBed)
            assert(#SIM.sent == 1)
            deliver()
            SIM.hide()
            client.pollPlayer(0, player)

            SIM.truck.getSquare = function() return moved end
            local otherView = { open = true, selected = { ZQM.snapshotContainer(glove, player) } }
            local otherPlayer = SIM.newPlayer("other-survivor", 100, 150, 0)
            SIM.fire("OnClientCommand", "zqm", "obs", otherPlayer,
                { id = 1, i = 1, n = 1, part = ZQMJson.encode(otherView) })

            SIM.truck.getSquare = function() return original end
            poll(SIM.truckBed)
            assert(#SIM.sent == 1)
            deliver()
            SIM.hide()
            client.pollPlayer(0, player)
            poll(SIM.truckBed)
            assert(#SIM.sent == 1)
            deliver()
        """)
        self.assertEqual([(r["part"], r["x"]) for r in self.obs()],
                         [("TruckBed", 30), ("GloveBox", 100), ("TruckBed", 30)])

    def test_mp_picking_up_last_vehicle_bag_prunes_it_from_the_ledger(self):
        from zqm_ledger import Ledger
        bag_key, bed_key = self.lua("""
            isClient = function() return true end
            local bed = SIM.truckBed
            local bag = SIM.item{ ft = "Base.Bag_DuffelBag", bag = "Bag_DuffelBag",
                items = { SIM.item{ ft = "Base.Bandage", name = "Bandage" } } }
            SIM.put(bed, bag)
            function MP_OBSERVE(container)
                SIM.show({container})
                for _ = 1, ZQMClient.STABLE_EMPTY_MP do ZQMClient.pollPlayer(0, SIM.player) end
                assert(#SIM.sent > 0)
                for _, command in ipairs(SIM.sent) do
                    SIM.fire("OnClientCommand", command.module, command.cmd, SIM.player, command.args)
                end
                SIM.sent = {}
            end
            function MP_PICKUP_LAST_BAG()
                SIM.put(SIM.player.inv, SIM.take(bed, bag))
                MP_OBSERVE(bed)
            end
            MP_OBSERVE(bed)
            MP_OBSERVE(bag.inv)
            return "i:" .. tostring(bag:getID()), "v:s12:TruckBed"
        """)
        sid = self.lua("return ZQM.saveId()")
        log_name = "zqm_obs_%s.log" % sid
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d, sid)
            before = self.fs(log_name)
            with open(ledger.path, "w", encoding="utf-8") as f:
                f.write(before)
            ledger.refresh()
            self.assertEqual(ledger.containers[bag_key]["inside"], bed_key)
            self.assertEqual(ledger.containers[bed_key]["bagKeys"], [bag_key])

            self.lua("MP_PICKUP_LAST_BAG()")
            with open(ledger.path, "a", encoding="utf-8") as f:
                f.write(self.fs(log_name)[len(before):])
            self.assertEqual(ledger.refresh(), 1)
            self.assertEqual(ledger.containers[bed_key]["bagKeys"], [])
            self.assertNotIn(bag_key, ledger.containers)

    def test_identical_bag_swap_and_unchanged_bag_reopen_are_observed(self):
        from zqm_ledger import Ledger
        self.lua("""
            local function duffel()
                return SIM.item{ ft = "Base.Bag_DuffelBag", name = "Duffel Bag", bag = "Bag_DuffelBag",
                    items = { SIM.item{ ft = "Base.Bandage", name = "Bandage" } } }
            end
            PICKED = SIM.put(SIM.truckBed, duffel())
            SPARE = duffel()
            SIM.show({SIM.truckBed})
        """)
        self.poll()
        self.lua("SIM.show({PICKED.inv})")
        self.poll()
        original = self.obs()[-1]
        bag_key = original["key"]
        self.assertEqual(self.obs()[0]["bagKeys"], [bag_key])
        self.assertEqual(original["bagKeys"], [])
        self.lua("""
            SIM.show({SIM.truckBed})
            SIM.put(SIM.player.inv, SIM.take(SIM.truckBed, PICKED))
            SIM.put(SIM.truckBed, SPARE)
        """)
        self.poll()
        replacement = self.obs()[-1]
        self.assertEqual(replacement["key"], "v:s12:TruckBed")
        self.assertEqual(replacement["items"], self.obs()[0]["items"])
        self.assertEqual(replacement["bagKeys"], [self.lua("return 'i:' .. tostring(SPARE:getID())")])
        self.assertEqual(self.lua("return SPARE.inv.reads"), 0)

        sid = self.lua("return ZQM.saveId()")
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d, sid)

            def refresh():
                with open(ledger.path, "w", encoding="utf-8") as f:
                    f.write(self.fs("zqm_obs_%s.log" % sid))
                ledger.refresh()

            refresh()
            self.assertNotIn(bag_key, ledger.containers)
            self.lua("""
                SIM.take(SIM.truckBed, SPARE)
                SIM.put(SIM.truckBed, SIM.take(SIM.player.inv, PICKED))
                SIM.show({PICKED.inv})
            """)
            self.poll(2)
            refresh()
            same_bag = [r for r in self.obs() if r["key"] == bag_key]
            self.assertEqual(len(same_bag), 2)
            self.assertEqual(same_bag[-1]["items"], original["items"])
            self.assertEqual(ledger.containers[bag_key]["inside"], "v:s12:TruckBed")
            self.assertGreater(ledger.containers[bag_key]["t"], original["t"])

            # Unchanged contents must also be recorded when the open bag's placement changes.
            self.lua("""
                SIM.take(SIM.truckBed, PICKED)
                PICKED.worldItem = { getSquare = function() return SIM.kitchen end }
            """)
            self.poll()
            refresh()
            self.assertEqual(ledger.containers[bag_key]["x"], 12)
            self.assertNotIn("inside", ledger.containers[bag_key])
            self.assertNotIn("vehicle", ledger.containers[bag_key])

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
