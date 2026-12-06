-- Zomboid Quartermaster game tools. All read-only, except callouts (client-side visual hints only the player sees).
if isClient() then return end
if not (ZQM and ZQM.bridgeLoaded) then pcall(require, "ZomboidQuartermaster/ZQMBridge") end
if not (ZQM and ZQM.tool) then error("ZomboidQuartermaster/ZQMBridge.lua must be loaded before ZQMTools.lua") end

local Q = ZQM
local J = ZQMJson
local try, each, round = Q.try, Q.each, Q.round

local MOODLES = { "ENDURANCE", "TIRED", "HUNGRY", "PANIC", "SICK", "BORED", "UNHAPPY", "BLEEDING", "WET", "HAS_A_COLD",
    "ANGRY", "STRESS", "THIRST", "INJURED", "PAIN", "HEAVY_LOAD", "DRUNK", "HYPERTHERMIA", "HYPOTHERMIA", "WINDCHILL",
    "CANT_SPRINT", "UNCOMFORTABLE", "NOXIOUS_SMELL", "FOOD_EATEN" }
local STATS = { "HUNGER", "THIRST", "FATIGUE", "ENDURANCE", "PANIC", "STRESS", "BOREDOM", "UNHAPPINESS", "PAIN",
    "SICKNESS", "WETNESS", "TEMPERATURE", "INTOXICATION" }

local function argStr(a, k)
    local v = a[k]
    if v == nil or v == "" then return nil end
    if type(v) ~= "string" then error("args." .. k .. " must be a string") end
    return v
end

local function argNum(a, k, def, lo, hi)
    local v = a[k]
    if v == nil then return def end
    v = tonumber(v)
    if not v then error("args." .. k .. " must be a number") end
    if lo and v < lo then v = lo end
    if hi and v > hi then v = hi end
    return v
end

-- iterate a java Collection (HashSet / keySet) without relying on Lua's `next`
local function eachJava(coll, fn)
    if not coll then return end
    local it = coll:iterator()
    while it:hasNext() do fn(it:next()) end
end

-- mode: "map" (keys of a HashMap), "set" (HashSet) or "list" (ArrayList)
local function sortedStrings(coll, mode)
    local out = {}
    if not coll then return out end
    pcall(function()
        if mode == "map" then eachJava(coll:keySet(), function(k) out[#out + 1] = tostring(k) end)
        elseif mode == "set" then eachJava(coll, function(k) out[#out + 1] = tostring(k) end)
        else each(coll, function(k) out[#out + 1] = tostring(k) end) end
    end)
    table.sort(out)
    return out
end

local function itemBrief(item)
    if not item then return nil end
    local out = { ft = try(function() return item:getFullType() end), name = try(function() return item:getDisplayName() end) }
    local cmax = try(function() return item:getConditionMax() end) or 0
    if cmax > 0 then out.cond = round(100 * (try(function() return item:getCondition() end) or 0) / cmax, 0) end
    if try(function() return item:IsDrainable() end) then
        local cur, max = try(function() return item:getCurrentUses() end), try(function() return item:getMaxUses() end)
        if cur and max and max > 0 then out.uses, out.usesMax = cur, max end
    end
    local ammo = try(function() return item:getMaxAmmo() end) or 0
    if ammo > 0 then out.ammo, out.ammoMax = try(function() return item:getCurrentAmmoCount() end), ammo end
    return out
end

---------------------------------------------------------------- player snapshot parts
local function skillsOf(p)
    local out = {}
    local xp = try(function() return p:getXp() end)
    each(PerkFactory.PerkList, function(perk)
        local parent = try(function() return perk:getParent() end)
        if parent and parent ~= Perks.None then
            local e = { id = tostring(try(function() return perk:getId() end) or perk),
                        name = try(function() return PerkFactory.getPerkName(perk) end),
                        level = try(function() return p:getPerkLevel(perk) end) or 0 }
            if xp then
                e.xp = round(try(function() return xp:getXP(perk) end) or 0, 1)
                local boost = try(function() return xp:getPerkBoost(perk) end)
                if boost and boost > 0 then e.boost = boost end
                local mult = try(function() return xp:getMultiplier(perk) end)
                if mult and mult > 0 then e.mult = round(mult, 2) end
            end
            out[#out + 1] = e
        end
    end)
    return out
end

local function traitsOf(p)
    local out = {}
    pcall(function()
        each(p:getCharacterTraits():getKnownTraits(), function(t)
            local label = try(function() return CharacterTraitDefinition.getCharacterTraitDefinition(t):getLabel() end)
            out[#out + 1] = { id = tostring(try(function() return t:getName() end) or t), label = label }
        end)
    end)
    return out
end

local function moodlesOf(p)
    local out = {}
    local m = try(function() return p:getMoodles() end)
    if not m then return out end
    for _, name in ipairs(MOODLES) do
        local mt = try(function() return MoodleType[name] end)
        local lvl = mt and try(function() return m:getMoodleLevel(mt) end)
        if lvl and lvl > 0 then out[name] = lvl end
    end
    return out
end

local function statsOf(p)
    local out = {}
    local s = try(function() return p:getStats() end)
    if not s then return out end
    for _, name in ipairs(STATS) do
        local v = try(function() return s:get(CharacterStat[name]) end)
        if v then out[name] = round(v, 3) end
    end
    return out
end

local function bodyOf(p)
    local bd = try(function() return p:getBodyDamage() end)
    if not bd then return nil end
    return {
        health = round(try(function() return bd:getOverallBodyHealth() end) or 0, 1),
        infected = try(function() return bd:IsInfected() end),
        bleedingParts = try(function() return bd:getNumPartsBleeding() end),
        asleep = try(function() return p:isAsleep() end),
    }
end

-- where a carried bag sits on the character
local function slotOf(p, item)
    if item == try(function() return p:getPrimaryHandItem() end) then return "primary" end
    if item == try(function() return p:getSecondaryHandItem() end) then return "secondary" end
    if try(function() return p:isEquipped(item) end) then return "worn" end
    local slot = try(function() return item:getAttachedSlot() end)
    if slot and slot >= 0 then return "attached" end
    return "carried"
end

-- main inventory + every bag inside it (recursively), flattened with a path
local function inventoryOf(p)
    local inv = p:getInventory()
    local bags = {}
    local function walk(c, path, depth, owner)
        if depth > 5 then return end
        each(c:getItems(), function(item)
            if try(function() return item:IsInventoryContainer() end) then
                local sub = try(function() return item:getInventory() end)
                if sub then
                    local name = try(function() return item:getDisplayName() end) or "bag"
                    local p2 = path .. "/" .. name
                    bags[#bags + 1] = {
                        name = name, ft = try(function() return item:getFullType() end), path = p2, depth = depth + 1,
                        slot = depth == 0 and slotOf(owner, item) or "inside",
                        weight = round(try(function() return sub:getContentsWeight() end) or 0, 2),
                        capacity = try(function() return sub:getCapacity() end),
                        items = Q.summarizeItems(sub:getItems(), owner),
                    }
                    walk(sub, p2, depth + 1, owner)
                end
            end
        end)
    end
    walk(inv, "inventory", 0, p)
    local worn = {}
    pcall(function()
        each(p:getWornItems():getItems(), function(w)
            local item = w:getItem()
            local e = itemBrief(item)
            e.location = tostring(try(function() return w:getLocation():getId() end) or try(function() return w:getLocation() end))
            worn[#worn + 1] = e
        end)
    end)
    local attached = {}
    pcall(function()
        each(p:getAttachedItems(), function(a)
            local e = itemBrief(a:getItem())
            e.location = tostring(try(function() return a:getLocation() end))
            attached[#attached + 1] = e
        end)
    end)
    return {
        weight = round(try(function() return inv:getContentsWeight() end) or 0, 2),
        maxWeight = try(function() return inv:getMaxWeight() end),
        items = Q.summarizeItems(inv:getItems(), p),
        bags = J.array(bags),
        equipped = { primary = itemBrief(try(function() return p:getPrimaryHandItem() end)),
                     secondary = itemBrief(try(function() return p:getSecondaryHandItem() end)) },
        worn = J.array(worn), attached = J.array(attached),
    }
end

local function locationOf(p)
    local loc = Q.squareInfo(try(function() return p:getCurrentSquare() end)) or
        { x = math.floor(p:getX()), y = math.floor(p:getY()), z = math.floor(p:getZ()) }
    local veh = try(function() return p:getVehicle() end)
    if veh then loc.vehicle = { id = Q.vehicleId(veh), script = try(function() return veh:getScriptName() end) } end
    return loc
end

local function knowledgeOf(p, full)
    local recipes = {}
    pcall(function() each(p:getKnownRecipes(), function(r) recipes[#recipes + 1] = tostring(r) end) end)
    table.sort(recipes)
    local lit = sortedStrings(try(function() return p:getReadLiterature() end), "map")
    local books = sortedStrings(try(function() return p:getAlreadyReadBook() end), "list")
    local media = sortedStrings(try(function() return p:getReadPrintMedia() end), "set")
    local out = { knownRecipes = #recipes, readLiterature = #lit, readBooks = #books, readPrintMedia = #media }
    if full then
        out.recipes = J.array(recipes)
        out.literature = J.array(lit)
        out.books = J.array(books)
        out.printMedia = J.array(media)
    end
    return out
end

local function profession(p)
    local d = try(function() return p:getDescriptor() end)
    if not d then return nil end
    local prof = try(function() return d:getCharacterProfession() end) or try(function() return d:getProfession() end)
    return prof and tostring(prof) or nil
end

function Q.playerSnapshot(p, full)
    return {
        user = Q.userOf(p), name = Q.charName(p), profession = profession(p),
        hoursSurvived = round(try(function() return p:getHoursSurvived() end) or 0, 1),
        zombieKills = try(function() return p:getZombieKills() end),
        location = locationOf(p),
        body = bodyOf(p), moodles = moodlesOf(p), stats = statsOf(p),
        traits = J.array(traitsOf(p)), skills = J.array(skillsOf(p)),
        inventory = inventoryOf(p),
        knowledge = knowledgeOf(p, full),
        worldHours = Q.worldHours(), saveId = Q.saveId(),
    }
end

---------------------------------------------------------------- loot panel
-- The loot view with carried counts merged in. SP reads the panel fresh (same Lua state); MP uses the latest
-- view the player's client pushed.
function Q.lootFor(p)
    local user = Q.userOf(p)
    local view, source, age
    if ZQMClient and ZQMClient.view and not isServer() then
        local num = try(function() return p:getPlayerNum() end) or 0
        view = ZQMClient.view(num, p)
        source = "live"
        if view and view.open then pcall(Q.recordView, p, view) end
    end
    if not view then
        local last = Q.views[user]
        if last then view, source, age = last.view, "pushed", round(Q.now() - last.t, 1) end
    end
    if not view then return { open = false, source = "none" } end
    local totals = Q.carriedTotals(p)
    local containers = {}
    for _, snap in ipairs(view.selected or {}) do
        local c = {}
        for k, v in pairs(snap) do if k ~= "sig" then c[k] = v end end
        for _, g in ipairs(c.items or {}) do g.carried = totals[g.ft] or 0 end
        if type(c.items) ~= "table" or #c.items == 0 then c.items = J.array({}) end
        containers[#containers + 1] = c
    end
    return { open = view.open == true, source = source, age = age, title = view.title,
             nearby = J.array(view.nearby or {}), containers = J.array(containers),
             saveId = Q.saveId(), worldHours = Q.worldHours() }
end

---------------------------------------------------------------- tools
Q.tool("ping", "Health check: {pong, version, saveId, players}.", function()
    local names = {}
    for _, p in ipairs(Q.players()) do names[#names + 1] = Q.userOf(p) end
    return { pong = true, mod = "ZomboidQuartermaster", version = Q.version, saveId = Q.saveId(), players = J.array(names) }
end)

Q.tool("status", "The bridge heartbeat document.", function() return Q.statusDoc() end)

Q.tool("tools_list", "Registered game-side tools.", function()
    local out = {}
    for _, name in ipairs(Q.toolNames()) do out[#out + 1] = { name = name, desc = Q.tools[name].desc } end
    return J.array(out)
end)

Q.tool("player_snapshot", "Player: location, body, moodles, skills (level/xp/boost/multiplier), traits, inventory including nested bags, knowledge counts. args {player?, full?} (full lists known recipes and read literature).", function(a)
    local p = Q.player(argStr(a, "player"))
    return Q.playerSnapshot(p, a.full == true)
end)

Q.tool("loot_panel", "Contents of the container selected in the player's loot panel (only what the player is looking at), with carried counts and read/recipe status. args {player?}.", function(a)
    return Q.lootFor(Q.player(argStr(a, "player")))
end)

local KINDS = { halo = true, marker = true }

Q.tool("callout", "Show the player a visual hint: kind=halo (text over the head) or marker (ground ring + homing arrow at x,y,z). args {kind, text?, x?, y?, z?, r?, g?, b?, seconds?, player?}.", function(a)
    local p = Q.player(argStr(a, "player"))
    local kind = argStr(a, "kind") or "halo"
    if not KINDS[kind] then error("kind must be halo or marker") end
    local args = { kind = kind, text = argStr(a, "text"),
                   r = argNum(a, "r", kind == "halo" and 0.4 or 1.0, 0, 1),
                   g = argNum(a, "g", kind == "halo" and 1.0 or 0.8, 0, 1),
                   b = argNum(a, "b", kind == "halo" and 0.4 or 0.0, 0, 1),
                   seconds = argNum(a, "seconds", kind == "halo" and 0 or 300, 0, 86400) }
    if kind == "marker" then
        args.x = argNum(a, "x"); args.y = argNum(a, "y"); args.z = argNum(a, "z", 0)
        if not args.x or not args.y then error("marker needs x and y") end
        args.x, args.y, args.z = math.floor(args.x), math.floor(args.y), math.floor(args.z)
        args.size = argNum(a, "size", 1.5, 0.5, 20)
    elseif not args.text then
        error("halo needs text")
    end
    local res = Q.toClients("callout", args, p)
    return { sent = true, kind = kind, result = res }
end)

Q.tool("clear_callouts", "Remove every Quartermaster marker for the player. args {player?}.", function(a)
    local p = Q.player(argStr(a, "player"))
    local res = Q.toClients("clear", {}, p)
    return { sent = true, result = res }
end)

return Q
