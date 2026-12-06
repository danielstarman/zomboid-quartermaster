-- Mock of the Project Zomboid globals the Zomboid Quartermaster mod touches, for offline tests under a standalone
-- Lua 5.1 (tests/qm/test_qm_sim.py). Single-player semantics: isClient()/isServer() are false and the client and
-- server halves share this Lua state. Every container counts reads of its items (c.reads) so the tests can prove
-- the mod never looks inside containers the player has not opened.
SIM = { fs = {}, out = {}, now = 1000, wh = 100.0, moddata = {}, squares = {}, nextId = 0, halos = {}, markers = {},
        moodles = {}, stats = {}, sent = {} }
local LUA_PREFIX = "/home/sim/Zomboid/Lua/"

function print(...)
    local t = {}
    for i = 1, select("#", ...) do t[#t + 1] = tostring(select(i, ...)) end
    SIM.out[#SIM.out + 1] = table.concat(t, "\t")
end
function require() end
function isClient() return false end
function isServer() return false end
function getTimestampMs() return SIM.now * 1000 end
function getMyDocumentFolder() return "/home/sim/Zomboid" end
function getFileSeparator() return "/" end
local rnd = math.random
function ZombRand(a, b) if b then return math.floor(a + rnd() * (b - a)) end return math.floor(rnd() * a) end
function instanceof(o, cls)
    if type(o) ~= "table" then return false end
    local isa = rawget(o, "__isa")
    return rawget(o, "__class") == cls or (isa ~= nil and isa[cls] == true)
end

-- PZ's Kahlua logs every error raised inside pcall (red error counter + console.txt stack trace), so a caught
-- error is still a visible bug. Count them; the tests assert none happen on normal paths.
SIM.caught = {}
local rawPcall = pcall
function pcall(f, ...)
    local r = { n = 0 }
    local function pack(...) r.n = select("#", ...); for i = 1, r.n do r[i] = select(i, ...) end end
    pack(rawPcall(f, ...))
    if not r[1] then SIM.caught[#SIM.caught + 1] = tostring(r[2]) end
    return unpack(r, 1, r.n)
end

Events = setmetatable({}, { __index = function(t, k)
    local e = { fns = {} }
    e.Add = function(f) e.fns[#e.fns + 1] = f end
    e.Remove = function(f) for i, g in ipairs(e.fns) do if g == f then table.remove(e.fns, i); return end end end
    rawset(t, k, e)
    return e
end })
function SIM.fire(ev, ...) for _, f in ipairs(Events[ev].fns) do f(...) end end
function SIM.tick(n, dt)
    for _ = 1, n or 1 do
        SIM.now = SIM.now + (dt or 0.1)
        SIM.fire("OnTick")
    end
end

-- files in the Lua dir (getFileWriter refuses names that are not .txt/.json/.log, like 42.21)
function getFileWriter(name, create, append)
    if not (name:match("%.txt$") or name:match("%.json$") or name:match("%.log$")) then return nil end
    local w = { buf = {} }
    function w:write(s) self.buf[#self.buf + 1] = s end
    function w:close()
        local s = table.concat(self.buf)
        if append then SIM.fs[name] = (SIM.fs[name] or "") .. s else SIM.fs[name] = s end
    end
    return w
end
function getFileReader(name, create)
    local s = SIM.fs[name]
    if not s then if create then SIM.fs[name] = ""; s = "" else return nil end end
    local lines, i = {}, 0
    for l in (s .. "\n"):gmatch("(.-)\n") do lines[#lines + 1] = l end
    if s:sub(-1) == "\n" then lines[#lines] = nil end
    local r = {}
    function r:readLine() i = i + 1; return lines[i] end
    function r:close() end
    return r
end
function fileExists(path)
    if path:sub(1, #LUA_PREFIX) ~= LUA_PREFIX then error("fileExists needs an absolute Lua-dir path: " .. path) end
    return SIM.fs[path:sub(#LUA_PREFIX + 1)] ~= nil
end

ModData = { getOrCreate = function(k) SIM.moddata[k] = SIM.moddata[k] or {}; return SIM.moddata[k] end }

---------------------------------------------------------------- java-ish collections
-- An object of a class Kahlua does not expose (HashMap$KeySet, HashMap$KeyIterator, ...): any index throws, the
-- same way Kahlua reports "attempted index: iterator of non-table: []".
function SIM.opaque(desc, items)
    local o = { __items = items }
    return setmetatable(o, {
        __index = function(_, k) error("attempted index: " .. tostring(k) .. " of non-table: " .. desc) end,
        __tostring = function() return desc end })
end
local function jdesc(t) return "[" .. table.concat(t, ", ") .. "]" end
-- java.util.ArrayList: size/get/contains (no iterator: the mod must use size/get like vanilla)
function SIM.jlist(t)
    local copy = {}
    for i, v in ipairs(t or {}) do copy[i] = v end
    return { __class = "ArrayList", __items = copy,
             size = function() return #copy end, get = function(_, i) return copy[i + 1] end,
             contains = function(_, v)
                 for _, x in ipairs(copy) do if x == v then return true end end
                 return false
             end }
end
-- java.util.HashSet: exposed, but its iterator class is not
function SIM.jset(t)
    local copy = {}
    for i, v in ipairs(t or {}) do copy[i] = v end
    return { __class = "HashSet", __items = copy, size = function() return #copy end,
             contains = function(_, v)
                 for _, x in ipairs(copy) do if x == v then return true end end
                 return false
             end,
             iterator = function() return SIM.opaque("java.util.HashMap$KeyIterator@1", nil) end }
end
-- java.util.HashMap<String, ?>: keySet() is a HashMap$KeySet, which Kahlua cannot index
function SIM.jmap(keys)
    local copy = {}
    for i, v in ipairs(keys or {}) do copy[i] = v end
    return { __class = "HashMap", size = function() return #copy end,
             keySet = function() return SIM.opaque(jdesc(copy), copy) end }
end
ArrayList = { new = function(coll)
    local src = coll and rawget(coll, "__items")
    if coll ~= nil and src == nil then error("ArrayList.new: not a collection") end
    return SIM.jlist(src or {})
end }

---------------------------------------------------------------- world
function SIM.square(x, y, z, room, building, zone)
    local sq = { __class = "IsoGridSquare" }
    sq.getX = function() return x end
    sq.getY = function() return y end
    sq.getZ = function() return z end
    sq.getRoom = function()
        if room then return { getName = function() return room end, getRoomDef = function() return nil end } end
    end
    sq.getBuilding = function()
        if not building then return nil end
        return { getDef = function()
            return { getIDString = function() return building.id end, getX = function() return building.x end,
                     getY = function() return building.y end, getW = function() return building.w end,
                     getH = function() return building.h end }
        end }
    end
    sq.getZoneType = function() return zone end
    sq.canReachTo = function() return true end
    SIM.squares[x .. "," .. y .. "," .. z] = sq
    return sq
end
function getCell()
    return { getGridSquare = function(_, x, y, z) return SIM.squares[x .. "," .. y .. "," .. z] end }
end

function SIM.container(ctype, items, capacity)
    local c = { __class = "ItemContainer", ctype = ctype, list = {}, reads = 0 }
    c.getType = function() return c.ctype end
    c.getItems = function() c.reads = c.reads + 1; return SIM.jlist(c.list) end
    c.getCharacter = function() return c.character end
    c.getVehiclePart = function() return c.part end
    c.getContainingItem = function() return c.holder end
    c.getParent = function() return c.parent end
    c.getSourceGrid = function() return c.sq end
    c.getCapacity = function() return capacity or 20 end
    c.getMaxWeight = function() return capacity or 20 end
    c.getContentsWeight = function()
        local w = 0
        for _, it in ipairs(c.list) do w = w + it.getActualWeight() end
        return w
    end
    -- what the inventory header shows (worn bags reduce it); tests set c.capacityWeight
    c.getCapacityWeight = function() return c.capacityWeight or c.getContentsWeight() end
    for _, it in ipairs(items or {}) do SIM.put(c, it) end
    return c
end
function SIM.put(c, it) c.list[#c.list + 1] = it; it.container = c; return it end
function SIM.take(c, it)
    for i, v in ipairs(c.list) do if v == it then table.remove(c.list, i); it.container = nil; return it end end
end

-- furniture with a container on a square
function SIM.furniture(sq, ctype, items, sprite, objIdx)
    local c = SIM.container(ctype, items)
    local obj = { __class = "IsoObject" }
    obj.getSquare = function() return sq end
    obj.getObjectIndex = function() return objIdx or 1 end
    obj.getContainerIndex = function() return 0 end
    obj.getSprite = function() return { getName = function() return sprite or "furniture_01_0" end } end
    c.parent = obj
    return c
end

function SIM.vehicle(sq, sqlId, script)
    local veh = { __class = "BaseVehicle" }
    veh.getSqlId = function() return sqlId end
    veh.getScriptName = function() return script end
    veh.getSquare = function() return sq end
    veh.getId = function() return sqlId end
    return veh
end
function SIM.vehiclePart(veh, partId, ctype, items)
    local c = SIM.container(ctype, items)
    c.part = { getVehicle = function() return veh end, getId = function() return partId end }
    c.parent = veh
    return c
end

---------------------------------------------------------------- items
function SIM.item(spec)
    SIM.nextId = SIM.nextId + 1
    local it = { __class = "InventoryItem", id = SIM.nextId, spec = spec }
    if spec.skill ~= nil or spec.recipes ~= nil or spec.lit == true or spec.modData ~= nil then it.__isa = { Literature = true } end
    if spec.weaponParts then
        it.__class = "HandWeapon"
        it.getAllWeaponParts = function()
            local parts = {}
            for i, name in ipairs(spec.weaponParts) do
                parts[i] = { getDisplayName = function() return name end }
            end
            return SIM.jlist(parts)
        end
    end
    it.getID = function() return it.id end
    it.getFullType = function() return spec.ft end
    it.getDisplayName = function() return spec.name or spec.ft end
    it.getDisplayCategory = function() return spec.cat end
    it.getCategory = function() return spec.cat end
    it.getActualWeight = function() return spec.w or 0.1 end
    it.getConditionMax = function() return spec.condMax or 0 end
    it.getCondition = function() return spec.cond or spec.condMax or 0 end
    it.isBroken = function() return spec.broken == true end
    it.IsDrainable = function() return spec.maxUses ~= nil end
    it.getCurrentUses = function() return spec.uses end
    it.getMaxUses = function() return spec.maxUses end
    it.IsFood = function() return spec.food ~= nil end
    it.isRotten = function() return spec.food ~= nil and spec.food.rotten == true end
    it.isFrozen = function() return spec.food ~= nil and spec.food.frozen == true end
    it.isFresh = function() return spec.food ~= nil and (spec.food.age or 0) < (spec.food.off or 1000000000) end
    it.getAge = function() return spec.food and spec.food.age or 0 end
    it.getOffAge = function() return spec.food and spec.food.off or 0 end
    it.getOffAgeMax = function() return spec.food and spec.food.offMax or 0 end
    it.getMaxAmmo = function() return spec.maxAmmo or 0 end
    it.getCurrentAmmoCount = function() return spec.ammo or 0 end
    it.IsLiterature = function() return spec.skill ~= nil or spec.recipes ~= nil or spec.lit == true end
    it.getSkillTrained = function() return spec.skill end
    it.getNumberOfPages = function() return spec.pages or 0 end
    it.getLvlSkillTrained = function() return spec.lvl or 1 end
    it.getMaxLevelTrained = function() return spec.maxLvl or 2 end
    it.getLearnedRecipes = function() if spec.recipes then return SIM.jlist(spec.recipes) end end
    it.isHidden = function() return spec.hidden == true end
    -- B42 FluidContainer component (nil for items without one).
    -- spec.fluid = { amt, cap, fluids = { {name, pct, secret} }, hiddenAmount, tainted, taintKnown }
    it.getFluidContainer = function()
        local s = spec.fluid
        if not s then return nil end
        local fluids = {}
        for i, f in ipairs(s.fluids or {}) do
            fluids[i] = { f = { __class = "Fluid", secret = f.secret, getTranslatedName = function() return f.name end },
                          pct = f.pct or 1 }
        end
        table.sort(fluids, function(a, b) return a.pct > b.pct end)
        local fc = { __class = "FluidContainer" }
        fc.isHiddenAmount = function() return s.hiddenAmount == true end
        fc.getAmount = function() return s.amt or 0 end
        fc.getCapacity = function() return s.cap or 1 end
        fc.isEmpty = function() return #fluids == 0 end
        fc.isMixture = function() return #fluids > 1 end
        fc.getPrimaryFluid = function() return fluids[1] and fluids[1].f end
        fc.isTainted = function() return s.tainted == true end
        fc.isTaintedStatusKnown = function() return s.taintKnown == true end
        fc.isPerceivedFluidToPlayer = function(_, f, p)
            if not p then error("isPerceivedFluidToPlayer needs a character") end
            return not f.secret
        end
        fc.createFluidSample = function()
            SIM.fluidSamples = (SIM.fluidSamples or 0) + 1
            local o = { __class = "FluidSample" }
            o.size = function() return #fluids end
            o.getFluid = function(_, i) return fluids[i + 1].f end
            o.getPercentage = function(_, i) return fluids[i + 1].pct end
            o.release = function() SIM.fluidSamples = SIM.fluidSamples - 1 end
            return o
        end
        return fc
    end
    it.hasModData = function() return spec.modData ~= nil end
    it.getModData = function() spec.modData = spec.modData or {}; return spec.modData end
    it.IsInventoryContainer = function() return it.inv ~= nil end
    it.getInventory = function() return it.inv end
    it.getWorldItem = function() return it.worldItem end
    it.getContainer = function() return it.container end
    it.getAttachedSlot = function() return spec.attachedSlot or -1 end
    if spec.bag then
        it.inv = SIM.container(spec.bag, spec.items, spec.capacity)
        it.inv.holder = it
    end
    return it
end
function SIM.items(n, spec)
    local out = {}
    for i = 1, n do out[i] = SIM.item(spec) end
    return out
end
-- an item lying on a square (part of the loot panel's floor container)
function SIM.dropped(sq, spec)
    local it = SIM.item(spec)
    it.worldItem = { getSquare = function() return sq end }
    return it
end

---------------------------------------------------------------- the player
PerkFactory = { getPerkName = function(perk) return perk.label end }
local function perk(id, label, parent)
    return { id = id, label = label, parent = parent, getId = function() return id end,
             getParent = function(self) return self.parent end }
end
Perks = { None = perk("None", "None", nil), Doctor = perk("Doctor", "First Aid", nil) }
local crafting = perk("Crafting", "Crafting", Perks.None)
local carpentry = perk("Woodwork", "Carpentry", crafting)
local mechanics = perk("Mechanics", "Mechanics", crafting)
PerkFactory.PerkList = SIM.jlist({ Perks.None, crafting, carpentry, mechanics })
MoodleType = setmetatable({}, { __index = function(_, k) return k end })
CharacterStat = setmetatable({}, { __index = function(_, k) return k end })
CharacterTraitDefinition = { getCharacterTraitDefinition = function(t) return { getLabel = function() return t.label end } end }

local function hiddenInfection()
    SIM.hiddenInfectionReads = (SIM.hiddenInfectionReads or 0) + 1
    error("hidden Knox infection was queried")
end

BodyPartType = { ToString = function(part) return part.id end }
function SIM.bodyPart(id, s)
    return {
        getType = function() return { id = id } end,
        HasInjury = function()
            return s.scratched or s.cut or s.bitten or s.deepWounded or s.bleeding or s.fracture
                or s.burn or s.bullet or false
        end,
        bandaged = function() return s.bandageLife ~= nil end,
        getBandageLife = function() return s.bandageLife end,
        stitched = function() return s.stitched == true end,
        getSplintFactor = function() return s.splinted and 1 or 0 end,
        getAdditionalPain = function() return s.pain or 0 end,
        getStiffness = function() return s.stiffness or 0 end,
        scratched = function() return s.scratched == true end,
        isCut = function() return s.cut == true end,
        bitten = function() return s.bitten == true end,
        deepWounded = function() return s.deepWounded == true end,
        bleeding = function() return s.bleeding == true end,
        getFractureTime = function() return s.fracture and 1 or 0 end,
        getBurnTime = function() return s.burn and 1 or 0 end,
        haveGlass = function() return s.glass == true end,
        haveBullet = function() return s.bullet == true end,
        isInfectedWound = function() return s.woundInfection ~= nil end,
        getWoundInfectionLevel = function() return s.woundInfection end,
        IsInfected = hiddenInfection, isInfected = hiddenInfection,
        isFakeInfected = hiddenInfection, getInfectionLevel = hiddenInfection,
    }
end

function SIM.newPlayer(user, x, y, z)
    local p = { __class = "IsoGameCharacter", __isa = { IsoPlayer = true }, user = user, x = x, y = y, z = z,
                levels = { Woodwork = 3, Mechanics = 1 }, xp = { Woodwork = 180.5, Mechanics = 20 },
                boosts = { Woodwork = 2 }, mults = { Mechanics = 1.5 },
                recipes = { "Make Metal Walls", "Basic Mechanics" }, readPages = {}, literature = {},
                books = { "Base.BookCarpentry1" }, media = { "Base.Magazine_Fishing_1" },
                traits = { { name = "Handy", label = "Handy" }, { name = "Organized", label = "Organized" } } }
    local inv = SIM.container("none", {}, 15)
    inv.character = p
    p.inv = inv
    p.getUsername = function() return p.user end
    p.getPlayerNum = function() return 0 end
    p.isLocalPlayer = function() return not p.remote end
    p.getX = function() return p.x end
    p.getY = function() return p.y end
    p.getZ = function() return p.z end
    p.isDead = function() return false end
    p.isAsleep = function() return false end
    p.getCurrentSquare = function() return SIM.squares[p.x .. "," .. p.y .. "," .. p.z] end
    p.getVehicle = function() return p.vehicle end
    p.getDescriptor = function()
        return { getForename = function() return "Kate" end, getSurname = function() return "Bishop" end,
                 getCharacterProfession = function() return "carpenter" end }
    end
    p.getHoursSurvived = function() return 123.45 end
    p.getZombieKills = function() return 42 end
    p.getInventory = function() return p.inv end
    p.getPrimaryHandItem = function() return p.primary end
    p.getSecondaryHandItem = function() return p.secondary end
    p.isEquipped = function(_, item) return item == p.wornBag end
    p.getWornItems = function()
        local list = {}
        if p.wornBag then
            -- ItemBodyLocation: no getId(), tostring gives the id
            list[1] = { getItem = function() return p.wornBag end,
                        getLocation = function() return SIM.opaque("base:back", nil) end }
        end
        for _, w in ipairs(p.worn or {}) do
            list[#list + 1] = { getItem = function() return w.item end,
                                getLocation = function() return SIM.opaque(w.location, nil) end }
        end
        return { getItems = function() return SIM.jlist(list) end }
    end
    p.getAttachedItems = function()
        local list = {}
        for i, a in ipairs(p.attached or {}) do
            list[i] = { getItem = function() return a.item end, getLocation = function() return a.location end }
        end
        return SIM.jlist(list)
    end
    p.getXp = function()
        return { getXP = function(_, pk) return p.xp[pk.id] or 0 end,
                 getPerkBoost = function(_, pk) return p.boosts[pk.id] or 0 end,
                 getMultiplier = function(_, pk) return p.mults[pk.id] or 0 end }
    end
    p.getPerkLevel = function(_, pk) return p.levels[pk.id] or 0 end
    p.getCharacterTraits = function()
        local list = {}
        for i, t in ipairs(p.traits) do list[i] = { getName = function() return t.name end, label = t.label } end
        return { getKnownTraits = function() return SIM.jlist(list) end }
    end
    p.getMoodles = function() return { getMoodleLevel = function(_, mt) return SIM.moodles[mt] or 0 end } end
    p.getStats = function() return { get = function(_, s) return SIM.stats[s] end } end
    p.getBodyDamage = function()
        return { getOverallBodyHealth = function() return 87.25 end,
                 getBodyParts = function() return SIM.jlist(p.bodyParts) end,
                 getNumPartsBleeding = function()
                     local n = 0
                     for _, bp in ipairs(p.bodyParts or {}) do if bp:bleeding() then n = n + 1 end end
                     return n
                 end,
                 IsInfected = hiddenInfection, isInfected = hiddenInfection,
                 isFakeInfected = hiddenInfection, getInfectionLevel = hiddenInfection }
    end
    p.getKnownRecipes = function() return SIM.jlist(p.recipes) end
    -- B42.21: isRecipeKnown(String) is also true for recipes the player has never learned
    p.isRecipeKnown = function() return true end
    p.getAlreadyReadPages = function(_, ft) return p.readPages[ft] or 0 end
    p.isLiteratureRead = function(_, ft) return p.literature[ft] == true end
    p.isPrintMediaRead = function(_, title)
        for _, m in ipairs(p.media) do if m == title then return true end end
        return false
    end
    p.getMaxWeight = function() return p.maxWeight or 12 end
    p.getReadLiterature = function()
        local keys = {}
        for k in pairs(p.literature) do keys[#keys + 1] = k end
        return SIM.jmap(keys)
    end
    p.getAlreadyReadBook = function() return SIM.jlist(p.books) end
    p.getReadPrintMedia = function() return SIM.jset(p.media) end
    p.setHaloNote = function(_, text) p.halo = text end
    return p
end
function getSpecificPlayer(i) if i == 0 then return SIM.player end end
function getPlayer() return SIM.player end
function getNumActivePlayers() return 1 end
function getOnlinePlayers() return nil end
function sendClientCommand(p, module, cmd, args) SIM.sent[#SIM.sent + 1] = { module = module, cmd = cmd, args = args } end
function sendServerCommand() error("sendServerCommand must not be called in single player") end

function getGameTime()
    return { getWorldAgeHours = function() return SIM.wh end, getTimeOfDay = function() return 9.5 end,
             getDay = function() return 8 end, getMonth = function() return 6 end, getYear = function() return 1993 end }
end
function getWorld()
    return { getWorld = function() return "SimWorld" end, getGameMode = function() return "Apocalypse" end }
end

---------------------------------------------------------------- loot panel (ISInventoryPage)
SIM.loot = { isCollapsed = false, visible = true, inventoryPane = { inventory = nil }, backpacks = {}, title = "Loot" }
SIM.loot.getIsVisible = function() return SIM.loot.visible end
function getPlayerLoot(num) if num == 0 then return SIM.loot end end
-- show `containers` as the loot panel's buttons and select the first (or `selected`)
function SIM.show(containers, selected)
    SIM.loot.backpacks = {}
    for i, c in ipairs(containers) do SIM.loot.backpacks[i] = { inventory = c, name = c.ctype } end
    SIM.loot.inventoryPane.inventory = selected or containers[1]
end
function SIM.hide() SIM.loot.inventoryPane.inventory = nil; SIM.loot.backpacks = {} end

---------------------------------------------------------------- vanilla ISInventoryTransferAction (single player)
ISInventoryTransferAction = { performed = 0 }
ISInventoryTransferAction.__index = ISInventoryTransferAction
function ISInventoryTransferAction:new(character, item, src, dest)
    return setmetatable({ character = character, item = item, srcContainer = src, destContainer = dest }, self)
end
function ISInventoryTransferAction:perform()
    ISInventoryTransferAction.performed = ISInventoryTransferAction.performed + 1
    SIM.take(self.srcContainer, self.item)
    SIM.put(self.destContainer, self.item)
    SIM.fire("OnContainerUpdate")
end
-- the player moves `item` from `src` to `dest` (what dragging it in the inventory / loot panel does)
function SIM.transfer(item, src, dest, character)
    return ISInventoryTransferAction:new(character or SIM.player, item, src, dest):perform()
end

---------------------------------------------------------------- callouts
HaloTextHelper = { addText = function(p, text) SIM.halos[#SIM.halos + 1] = text end }
function getWorldMarkers()
    local wm = {}
    wm.addPlayerHomingPoint = function(_, p, x, y)
        local m = { kind = "homing", x = x, y = y }
        SIM.markers[#SIM.markers + 1] = m
        return m
    end
    wm.addGridSquareMarker = function(_, sq, r, g, b, outline, size)
        local m = { kind = "ring", x = sq:getX(), y = sq:getY(), size = size }
        SIM.markers[#SIM.markers + 1] = m
        return m
    end
    local function remove(_, m)
        for i, v in ipairs(SIM.markers) do if v == m then table.remove(SIM.markers, i); return end end
    end
    wm.removeHomingPoint = remove
    wm.removeGridSquareMarker = remove
    return wm
end

---------------------------------------------------------------- a small world for the tests
-- A house with a kitchen counter (crate of nails + book), a bedroom wardrobe never opened (the trap), a truck outside,
-- and the player standing in the kitchen carrying a backpack with a pouch inside.
function SIM.setupWorld()
    local house = { id = "b17", x = 10, y = 20, w = 12, h = 10 }
    SIM.kitchen = SIM.square(12, 22, 0, "kitchen", house, "TownZone")
    SIM.square(13, 22, 0, "kitchen", house, "TownZone")
    SIM.bedroom = SIM.square(18, 25, 0, "bedroom", house, "TownZone")
    SIM.street = SIM.square(30, 22, 0, nil, nil, "TownZone")
    SIM.counter = SIM.furniture(SIM.kitchen, "counter", {}, "fixtures_counters_01_0", 2)
    for _, it in ipairs(SIM.items(12, { ft = "Base.Nails", name = "Nails", cat = "Material", w = 0.01 })) do SIM.put(SIM.counter, it) end
    SIM.put(SIM.counter, SIM.item({ ft = "Base.BookCarpentry2", name = "Carpentry for Intermediates", cat = "SkillBook",
                                    skill = "Carpentry", pages = 260, lvl = 3, maxLvl = 4 }))
    SIM.put(SIM.counter, SIM.item({ ft = "Base.BookCarpentry1", name = "Carpentry for Beginners", cat = "SkillBook",
                                    skill = "Carpentry", pages = 220, lvl = 1, maxLvl = 2 }))
    SIM.put(SIM.counter, SIM.item({ ft = "Base.MagazineWelding1", name = "Welding Magazine", cat = "Literature",
                                    recipes = { "Make Metal Walls", "Make Metal Roof" } }))
    SIM.put(SIM.counter, SIM.item({ ft = "Base.Hammer", name = "Hammer", cat = "Tool", condMax = 10, cond = 2 }))
    SIM.put(SIM.counter, SIM.item({ ft = "Base.Bread", name = "Bread", cat = "Food", food = { rotten = true } }))
    SIM.put(SIM.counter, SIM.item({ ft = "Base.PropaneTank", name = "Propane Tank", cat = "Material", maxUses = 10, uses = 4 }))
    SIM.wardrobe = SIM.furniture(SIM.bedroom, "wardrobe", { SIM.item({ ft = "Base.WeldingMask", name = "Welding Mask" }) })
    SIM.truck = SIM.vehicle(SIM.street, 12, "Base.PickUpTruck")
    SIM.truckBed = SIM.vehiclePart(SIM.truck, "TruckBed", "TruckBed", { SIM.item({ ft = "Base.Sheet", name = "Sheet" }) })

    SIM.player = SIM.newPlayer("survivor", 12, 22, 0)
    SIM.pouch = SIM.item({ ft = "Base.FirstAidKit", name = "First Aid Kit", bag = "FirstAidKit",
                           items = { SIM.item({ ft = "Base.Bandage", name = "Bandage" }), SIM.item({ ft = "Base.Bandage", name = "Bandage" }) } })
    SIM.backpack = SIM.item({ ft = "Base.Bag_Schoolbag", name = "School Bag", bag = "Bag_Schoolbag",
                              items = { SIM.pouch, SIM.item({ ft = "Base.Nails", name = "Nails", w = 0.01 }) } })
    SIM.put(SIM.player.inv, SIM.backpack)
    SIM.player.wornBag = SIM.backpack
    SIM.player.primary = SIM.put(SIM.player.inv, SIM.item({ ft = "Base.Crowbar", name = "Crowbar", condMax = 20, cond = 18 }))
    SIM.put(SIM.player.inv, SIM.item({ ft = "Base.Nails", name = "Nails", w = 0.01 }))
end
