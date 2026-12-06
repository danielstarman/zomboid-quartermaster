-- Zomboid Quartermaster: shared helpers (client and server).
-- Item summaries, container identity/location and the fair-play loot-panel view.
--
-- Fair play: the only world containers this mod ever reads are
--   * the container currently SELECTED in the player's own loot panel (what the player is looking at), and
--   * the player's own inventory (and the bags inside it) for the player snapshot.
-- Nothing here scans squares, chunks or unopened containers.

ZQM = ZQM or {}
local Q = ZQM
Q.version = "0.1.0"
Q.MODULE = "zqm"            -- client/server command module (ZomboidMCP uses "zmcp")
Q.MOD_DATA = "ZomboidQuartermaster"

---------------------------------------------------------------- small utilities
function Q.try(fn, ...)
    local ok, v = pcall(fn, ...)
    if ok then return v end
    return nil
end
local try = Q.try

function Q.each(list, fn)
    if not list then return end
    local n = list:size()
    for i = 0, n - 1 do fn(list:get(i), i) end
end
local each = Q.each

function Q.round(v, d)
    if type(v) ~= "number" then return v end
    local m = 10 ^ (d or 0)
    return math.floor(v * m + 0.5) / m
end
local round = Q.round

local function str(v)
    if v == nil then return nil end
    return tostring(v)
end

function Q.worldHours()
    return try(function() return getGameTime():getWorldAgeHours() end)
end

---------------------------------------------------------------- locations
local CARRIED_TYPES = { inventorymale = true, inventoryfemale = true }

-- room / building / zone of a square (all optional)
function Q.squareInfo(sq)
    if not sq then return nil end
    local out = { x = sq:getX(), y = sq:getY(), z = sq:getZ() }
    local room = try(function() return sq:getRoom() end)
    if room then
        local def = room:getRoomDef()
        out.room = room:getName() or (def and def:getName()) or nil
    end
    local bld = try(function() return sq:getBuilding() end)
    if bld then
        local def = try(function() return bld:getDef() end)
        if def then
            out.building = try(function() return tostring(def:getIDString()) end) or str(try(function() return def:getID() end))
            out.bbox = { x = try(function() return def:getX() end), y = try(function() return def:getY() end),
                         w = try(function() return def:getW() end), h = try(function() return def:getH() end) }
        end
    end
    out.zone = try(function() return sq:getZoneType() end)
    return out
end

local function copyLoc(dst, loc)
    if not loc then return dst end
    dst.x, dst.y, dst.z = loc.x, loc.y, loc.z
    dst.room, dst.building, dst.zone = loc.room, loc.building, loc.zone
    return dst
end

local function vehicleId(veh)
    local id = try(function() return veh:getSqlId() end)
    if type(id) == "number" and id > 0 then return "s" .. tostring(id) end
    id = try(function() return veh:getKeyId() end)
    if type(id) == "number" and id > 0 then return "k" .. tostring(id) end
    return "i" .. tostring(try(function() return veh:getId() end) or 0)
end
Q.vehicleId = vehicleId

local function bagKey(item)
    local id = item:getID()
    if type(id) == "number" then return "i:" .. tostring(id) end
end

-- Identity + location of a container, or nil when it is carried by a character (or unknown).
-- kinds: world (furniture/crate/fridge...), vehicle (trunk/glovebox/seat), bag (a bag/box item that is not carried)
function Q.containerInfo(c, depth)
    if not c then return nil end
    depth = depth or 0
    if depth > 6 then return nil end
    local ctype = try(function() return c:getType() end) or "?"
    if CARRIED_TYPES[ctype] or ctype == "floor" then return nil end
    if try(function() return c:getCharacter() end) then return nil end

    local part = try(function() return c:getVehiclePart() end)
    if part then
        local veh = try(function() return part:getVehicle() end)
        if not veh then return nil end
        local vid = vehicleId(veh)
        local partId = try(function() return part:getId() end) or ctype
        local info = { kind = "vehicle", ctype = ctype, key = "v:" .. vid .. ":" .. partId, part = partId,
                       vehicle = vid, vscript = try(function() return veh:getScriptName() end) }
        return copyLoc(info, Q.squareInfo(try(function() return veh:getSquare() end)))
    end

    local holder = try(function() return c:getContainingItem() end)
    if holder then
        local key = bagKey(holder)
        if not key then return nil end
        local info = { kind = "bag", ctype = ctype, key = key,
                       bag = try(function() return holder:getFullType() end),
                       name = try(function() return holder:getDisplayName() end) }
        local wi = try(function() return holder:getWorldItem() end)
        if wi then
            return copyLoc(info, Q.squareInfo(try(function() return wi:getSquare() end)))
        end
        local outer = try(function() return holder:getContainer() end)
        if not outer then return nil end
        local o = Q.containerInfo(outer, depth + 1)
        if not o then return nil end            -- bag inside a carried container: part of the player snapshot
        info.inside = o.key
        info.x, info.y, info.z, info.room, info.building, info.zone = o.x, o.y, o.z, o.room, o.building, o.zone
        info.vehicle, info.part = o.vehicle, o.part
        return info
    end

    local parent = try(function() return c:getParent() end)
    if parent and instanceof(parent, "IsoGameCharacter") then return nil end
    if parent and instanceof(parent, "BaseVehicle") then return nil end
    local sq = (parent and try(function() return parent:getSquare() end)) or try(function() return c:getSourceGrid() end)
    if not sq then return nil end
    local objIdx = parent and try(function() return parent:getObjectIndex() end) or -1
    local cIdx = parent and try(function() return parent:getContainerIndex(c) end) or 0
    local sprite = parent and parent:getSprite()
    local info = { kind = "world", ctype = ctype,
                   key = string.format("w:%d,%d,%d:%s:%d:%d", sq:getX(), sq:getY(), sq:getZ(), ctype, objIdx or -1, cIdx or 0),
                   sprite = sprite and sprite:getName() or nil }
    return copyLoc(info, Q.squareInfo(sq))
end

---------------------------------------------------------------- items
-- Engine-only items the inventory UI never lists (script `hidden = true`: the visual Bandage_<BodyPart>
-- dummies worn while bandaged, zombie damage models ...). ISInventoryPane skips them the same way.
function Q.isHidden(item)
    return item ~= nil and item:isHidden() == true
end

-- identity of "the same item" for grouping and carried counts: fullType plus display name
function Q.itemKey(ft, name)
    return tostring(ft) .. "|" .. tostring(name or ft)
end

function Q.weaponParts(item)
    if not item or not instanceof(item, "HandWeapon") then return nil end
    local out = {}
    each(item:getAllWeaponParts(), function(part)
        if part then out[#out + 1] = part:getDisplayName() end
    end)
    if #out == 0 then return nil end
    table.sort(out)
    return ZQMJson.array(out)
end

-- B42 fluid containers (bottles, gas cans, buckets ...), as the item's fluid panel shows them. nil for other items.
--   label: the fluid's name, "A + B" for a mixture (largest share first, only fluids the player can perceive), or
--          "empty"; amt/cap: liters, nil when the container hides its amount; tainted: only once the player knows.
function Q.fluidInfo(item, player)
    local fc = item:getFluidContainer()
    if not fc then return nil end
    local out = {}
    if not fc:isHiddenAmount() then out.amt, out.cap = fc:getAmount() or 0, fc:getCapacity() or 0 end
    if fc:isEmpty() then
        out.label = "empty"
        return out
    end
    if player and fc:isMixture() then
        local sample = fc:createFluidSample()
        if sample then
            local parts = {}
            for i = 0, sample:size() - 1 do
                local f = sample:getFluid(i)
                if f and fc:isPerceivedFluidToPlayer(f, player) then
                    parts[#parts + 1] = { name = tostring(f:getTranslatedName()), pct = sample:getPercentage(i) or 0 }
                end
            end
            sample:release()
            table.sort(parts, function(a, b)
                if a.pct ~= b.pct then return a.pct > b.pct end
                return a.name < b.name
            end)
            local names = {}
            for i, p in ipairs(parts) do names[i] = p.name end
            if #names > 0 then out.label = table.concat(names, " + ") end
        end
    end
    if not out.label then
        local f = fc:getPrimaryFluid()
        out.label = f and tostring(f:getTranslatedName()) or "?"
    end
    if fc:isTaintedStatusKnown() and fc:isTainted() then out.tainted = true end
    return out
end

-- Literature / recipe status relative to a player (nil fields when not applicable), merged per item: every
-- schematic of one type teaches its own random recipe (modData.learnedRecipe).
-- Known = player:getKnownRecipes():contains(r), as ISInventoryPane:isLiteratureRead does; B42's
-- isRecipeKnown(String) is also true for recipes the player has not learned.
local function literatureInfo(item, player, g)
    if not player then return end
    if not instanceof(item, "Literature") then return end      -- skill/recipe getters live on Literature
    local ft = g.ft
    local itemRead
    local skill = item:getSkillTrained()
    local pages = item:getNumberOfPages() or 0
    local skillBook = skill and skill ~= "" and pages > 0
    if skillBook then
        g.skill = skill
        g.levels = { item:getLvlSkillTrained(), item:getMaxLevelTrained() }
        g.pagesRead, g.pages = player:getAlreadyReadPages(ft) or 0, pages
    end
    local md = item:hasModData() and item:getModData() or nil
    local list = item:getLearnedRecipes()
    local learned = md and md.learnedRecipe
    if (list and list:size() > 0) or learned then
        local known = player:getKnownRecipes()
        g._recipes = g._recipes or {}
        g.unknownRecipes = g.unknownRecipes or {}
        local allKnown = true
        local function add(r)
            r = tostring(r)
            local isKnown = known ~= nil and known:contains(r) == true
            if not isKnown then allKnown = false end
            if g._recipes[r] then return end
            g._recipes[r] = true
            g.teaches = (g.teaches or 0) + 1
            if not isKnown then g.unknownRecipes[#g.unknownRecipes + 1] = r end
        end
        if list then each(list, add) end
        if learned then add(learned) end
        -- Read history is keyed by fullType, which different randomized copies share.
        itemRead = allKnown
    elseif skillBook then
        itemRead = g.pagesRead >= pages or player:getAlreadyReadBook():contains(ft) == true
    elseif md then
        if md.literatureTitle then itemRead = player:isLiteratureRead(tostring(md.literatureTitle)) == true
        elseif type(md.printMedia) == "table" and md.printMedia.title then
            itemRead = player:isPrintMediaRead(tostring(md.printMedia.title)) == true
        end
    end
    if itemRead == nil then itemRead = player:isLiteratureRead(ft) == true end
    if g.read == nil then g.read = itemRead else g.read = g.read and itemRead end
end

local function partsKey(parts)
    return parts and ZQMJson.encode(parts) or ""
end

local function addItem(groups, order, item, player, bagKeys)
    if not item or Q.isHidden(item) then return end
    local ft = try(function() return item:getFullType() end) or "?"
    local name = try(function() return item:getDisplayName() end) or ft
    local fl = Q.fluidInfo(item, player)
    local parts = Q.weaponParts(item)
    -- Group by name like the vanilla inventory pane: recorded media and titled books share one fullType
    -- (Base.VHS_Retail ...). Different fluid contents or weapon attachments also stay apart.
    local key = Q.itemKey(ft, name) .. (fl and ("|" .. fl.label .. (fl.tainted and "|tainted" or "")) or "")
    if parts then key = key .. "|" .. partsKey(parts) end
    local g = groups[key]
    local isBag = (bagKeys or not g) and item:IsInventoryContainer()
    if bagKeys and isBag then bagKeys[#bagKeys + 1] = bagKey(item) end
    if not g then
        g = { ft = ft, name = name,
              cat = try(function() return item:getDisplayCategory() end) or try(function() return item:getCategory() end),
              n = 0, w = 0, parts = parts, bag = isBag and true or nil }
        groups[key] = g
        order[#order + 1] = key
        if fl then
            g.fluid = fl.label
            if fl.tainted then g.tainted = 0 end
        end
    end
    if fl then
        if fl.amt then
            g.fluidAmt = (g.fluidAmt or 0) + fl.amt
            g.fluidCap = (g.fluidCap or 0) + fl.cap
        end
        if fl.tainted then g.tainted = g.tainted + 1 end
    end
    literatureInfo(item, player, g)
    g.n = g.n + 1
    g.w = g.w + (try(function() return item:getActualWeight() end) or 0)
    local cmax = try(function() return item:getConditionMax() end) or 0
    if cmax > 0 then
        local cond = try(function() return item:getCondition() end) or cmax
        g.condSum = (g.condSum or 0) + cond / cmax
        if cond <= 0 or try(function() return item:isBroken() end) then g.broken = (g.broken or 0) + 1 end
    end
    if try(function() return item:IsDrainable() end) then
        local cur = try(function() return item:getCurrentUses() end)
        local max = try(function() return item:getMaxUses() end)
        if cur and max and max > 0 then
            g.uses = (g.uses or 0) + cur
            g.usesMax = (g.usesMax or 0) + max
        end
    end
    if try(function() return item:IsFood() end) then
        -- the food tooltip's Fresh / Stale / Rotten line, shown only for perishables (OffAgeMax < 1e9)
        if try(function() return item:isRotten() end) then
            g.rotten = (g.rotten or 0) + 1
        else
            local offMax = try(function() return item:getOffAgeMax() end) or 0
            if offMax > 0 and offMax < 1000000000 and not try(function() return item:isFresh() end) then
                g.stale = (g.stale or 0) + 1
            end
        end
        if try(function() return item:isFrozen() end) then g.frozen = (g.frozen or 0) + 1 end
    end
    local ammo = try(function() return item:getMaxAmmo() end) or 0
    if ammo > 0 then g.ammo = (g.ammo or 0) + (try(function() return item:getCurrentAmmoCount() end) or 0) end
end

local function finishGroups(groups, order)
    local out = {}
    for _, key in ipairs(order) do
        local g = groups[key]
        g.w = round(g.w, 2)
        if g.fluidAmt then g.fluidAmt, g.fluidCap = round(g.fluidAmt, 2), round(g.fluidCap, 2) end
        g._recipes = nil
        if g.unknownRecipes then g.unknownRecipes = ZQMJson.array(g.unknownRecipes) end
        if g.condSum then
            g.cond = round(100 * g.condSum / g.n, 0)
            g.condSum = nil
        end
        out[#out + 1] = g
    end
    table.sort(out, function(a, b)
        if a.n ~= b.n then return a.n > b.n end
        if a.ft ~= b.ft then return a.ft < b.ft end
        if a.name ~= b.name then return tostring(a.name) < tostring(b.name) end
        if a.fluid ~= b.fluid then return (a.fluid or "") < (b.fluid or "") end
        return partsKey(a.parts) < partsKey(b.parts)
    end)
    return ZQMJson.array(out)
end

-- Summarize a Java list of InventoryItems. `player` (optional) adds read/recipe status.
function Q.summarizeItems(list, player, bagKeys)
    local groups, order = {}, {}
    each(list, function(item) addItem(groups, order, item, player, bagKeys) end)
    return finishGroups(groups, order)
end

function Q.signature(groups)
    local parts = {}
    for _, g in ipairs(groups) do
        parts[#parts + 1] = Q.itemKey(g.ft, g.name) .. "=" .. g.n .. ":" .. tostring(g.cond or "") .. ":" .. tostring(g.uses or "")
            .. ":" .. tostring(g.rotten or "") .. ":" .. tostring(g.stale or "")
            .. ":" .. tostring(g.fluid or "") .. ":" .. tostring(g.fluidAmt or "") .. ":" .. tostring(g.tainted or "")
            .. ":" .. partsKey(g.parts)
    end
    table.sort(parts)
    return table.concat(parts, "|")
end

-- totals by Q.itemKey(fullType, name) over everything the player carries, recursing into bags (depth-limited)
function Q.carriedTotals(player)
    local totals = {}
    local function walk(c, depth)
        if not c or depth > 5 then return end
        each(c:getItems(), function(item)
            if Q.isHidden(item) then return end
            local ft = try(function() return item:getFullType() end) or "?"
            local k = Q.itemKey(ft, try(function() return item:getDisplayName() end) or ft)
            totals[k] = (totals[k] or 0) + 1
            if try(function() return item:IsInventoryContainer() end) then
                walk(try(function() return item:getInventory() end), depth + 1)
            end
        end)
    end
    walk(try(function() return player:getInventory() end), 0)
    return totals
end

---------------------------------------------------------------- container snapshots
function Q.vehiclePositionKey(info)
    if type(info.vehicle) ~= "string" then return nil end
    return ZQMJson.encode({ vehicle = info.vehicle, x = info.x, y = info.y, z = info.z,
        room = info.room, building = info.building, zone = info.zone })
end

function Q.containerPositionKey(info)
    if info.kind ~= "bag" then return Q.vehiclePositionKey(info) end
    return ZQMJson.encode({ inside = info.inside, vehicle = info.vehicle, part = info.part,
        x = info.x, y = info.y, z = info.z, room = info.room, building = info.building, zone = info.zone })
end

-- One snapshot of a (non-floor) container the player is looking at. nil when not recordable.
function Q.snapshotContainer(c, player, info)
    info = info or Q.containerInfo(c)
    if not info then return nil end
    local items = c:getItems()
    local bagKeys = items and ZQMJson.array() or nil
    info.items = Q.summarizeItems(items, player, bagKeys)
    if bagKeys then
        table.sort(bagKeys)
        info.bagKeys = bagKeys
    end
    info.sig = Q.signature(info.items) .. "|" .. (Q.containerPositionKey(info) or "")
        .. "|" .. (bagKeys and table.concat(bagKeys, ",") or "")
    return info
end

-- The loot panel's "floor" pseudo container: one snapshot per square that holds the items, plus an empty
-- snapshot for each reachable square of the 3x3 around the player that has none (so picked-up loot is cleared).
function Q.snapshotFloor(c, player)
    local bySq, order = {}, {}
    each(try(function() return c:getItems() end), function(item)
        local wi = try(function() return item:getWorldItem() end)
        local sq = wi and try(function() return wi:getSquare() end)
        if sq then
            local k = string.format("f:%d,%d,%d", sq:getX(), sq:getY(), sq:getZ())
            local e = bySq[k]
            if not e then
                e = { sq = sq, groups = {}, order = {} }
                bySq[k] = e
                order[#order + 1] = k
            end
            addItem(e.groups, e.order, item, player)
        end
    end)
    local cur = player and try(function() return player:getCurrentSquare() end)
    if cur then
        local cell = getCell()
        for dy = -1, 1 do
            for dx = -1, 1 do
                local sq = cell:getGridSquare(cur:getX() + dx, cur:getY() + dy, cur:getZ())
                if sq and (sq == cur or try(function() return cur:canReachTo(sq) end)) then
                    local k = string.format("f:%d,%d,%d", sq:getX(), sq:getY(), sq:getZ())
                    if not bySq[k] then
                        bySq[k] = { sq = sq, groups = {}, order = {} }
                        order[#order + 1] = k
                    end
                end
            end
        end
    end
    local out = {}
    for _, k in ipairs(order) do
        local e = bySq[k]
        local snap = copyLoc({ kind = "floor", ctype = "floor", key = k }, Q.squareInfo(e.sq))
        snap.items = finishGroups(e.groups, e.order)
        snap.sig = Q.signature(snap.items)
        out[#out + 1] = snap
    end
    return out
end

---------------------------------------------------------------- loot panel (client UI)
local function lootPage(playerNum)
    if not getPlayerLoot then return nil end
    return try(getPlayerLoot, playerNum)
end

local function pageVisible(page)
    if not page then return false end
    if page.isCollapsed then return false end
    local vis = try(function() return page:getIsVisible() end)
    if vis == false then return false end
    return true
end

-- The container selected in the player's visible, expanded loot panel (nil when closed). Floor included.
function Q.lootContainer(playerNum)
    local page = lootPage(playerNum or 0)
    if not page or not pageVisible(page) then return nil, page end
    local pane = page.inventoryPane
    return pane and pane.inventory, page
end

-- What the player's loot panel shows right now. Only the SELECTED container's contents are read.
-- Returns { open = bool, selected = {snapshots...}, nearby = {{name, ctype}...} }.
function Q.lootView(playerNum, player)
    playerNum = playerNum or 0
    player = player or (getSpecificPlayer and getSpecificPlayer(playerNum))
    local view = { open = false, selected = {}, nearby = {} }
    local c, page = Q.lootContainer(playerNum)
    if not c then return view end
    view.open = true
    if type(page.backpacks) == "table" then
        for _, b in ipairs(page.backpacks) do
            if b.inventory then
                view.nearby[#view.nearby + 1] = { name = str(b.name), ctype = try(function() return b.inventory:getType() end),
                                                  selected = b.inventory == c or nil }
            end
        end
    end
    view.title = str(page.title)
    local ctype = try(function() return c:getType() end)
    if ctype == "floor" then
        view.selected = Q.snapshotFloor(c, player)
    else
        local snap = Q.snapshotContainer(c, player)
        if snap then view.selected = { snap } end
    end
    local sigs = {}
    for _, s in ipairs(view.selected) do sigs[#sigs + 1] = s.key .. "#" .. s.sig end
    view.sig = table.concat(sigs, ";")
    return view
end

return Q
