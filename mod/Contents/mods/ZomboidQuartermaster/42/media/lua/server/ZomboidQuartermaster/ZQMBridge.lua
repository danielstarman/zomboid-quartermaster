-- Zomboid Quartermaster server bridge: file-based request/response loop between the Quartermaster MCP and the game.
-- Same protocol shape as ZomboidMCP's bridge (docs/PROTOCOL.md) under its own names so both mods can coexist:
--   zqm_req_<n>.json     request  {"n", "t", "tool", "args"}                 written by the MCP
--   zqm_res_<n>.json     response {"n", "ok", "result" | "error"}           written here
--   zqm_status.json      heartbeat (every 2 s and after every request)
--   zqm_saves.json       {active = saveId, saves = {saveId = {first, last, world, mode}}}
--   zqm_obs_<saveId>.log append-only container observations, one JSON object per line (see ZQM.recordView)
--   zqm_events.log       append-only event log
-- All files live in the Lua cache dir (~/Zomboid/Lua/). Requests execute in order (n = nextReq, nextReq + 1 ...)
-- at most once each; nextReq is persisted in ModData "ZomboidQuartermaster" before a request runs.
--
-- Fair play: there is deliberately NO way to run arbitrary Lua, spawn, teleport or change the world from here.
-- Every registered tool is read-only or cosmetic (client-side callouts the player can see).

if isClient() then return end   -- server (dedicated or SP host) only

if not ZQMJson then pcall(require, "ZomboidQuartermaster/ZQMJson") end
if not ZQM or not ZQM.summarizeItems then pcall(require, "ZomboidQuartermaster/ZQMShared") end
if not ZQMJson then error("ZomboidQuartermaster/ZQMJson.lua must be loaded before ZQMBridge.lua") end
if not (ZQM and ZQM.summarizeItems) then error("ZomboidQuartermaster/ZQMShared.lua must be loaded before ZQMBridge.lua") end

local Q = ZQM
local J = ZQMJson
Q.tools = Q.tools or {}
Q.handlers = Q.handlers or {}
Q.views = Q.views or {}            -- user -> latest loot view pushed by that player's client {t, wh, view}
Q.lastSig = Q.lastSig or {}        -- container key -> signature last written to the observation log
Q.lastVehiclePos = Q.lastVehiclePos or {}  -- vehicle id -> last position written for any of its parts
Q.chunks = Q.chunks or {}          -- user -> {id, parts} for multi-part client observations (MP)

for ev, fn in pairs(Q.handlers) do if Events[ev] then Events[ev].Remove(fn) end end
Q.handlers = {}

local STATUS_FILE = "zqm_status.json"
local SAVES_FILE = "zqm_saves.json"
local EVENTS_FILE = "zqm_events.log"
local REQ_PREFIX, RES_PREFIX = "zqm_req_", "zqm_res_"
local MAX_PER_TICK = 20
local PROBE_AHEAD = 10
local PROBE_INTERVAL = 0.25
local STALE_SECONDS = 60
local STATUS_INTERVAL = 2
local PAUSED_POLL = 0.2
local MAX_OBS_TEXT = 400000        -- refuse absurd client payloads (MP)

---------------------------------------------------------------- utilities
function Q.now() return getTimestampMs() / 1000 end
local function randomInt(n) if ZombRand then return ZombRand(n) end return math.floor(getTimestampMs() % n) end
Q.bootId = Q.bootId or string.format("%d-%d", math.floor(Q.now()), randomInt(1000000))
Q.bootAt = Q.bootAt or Q.now()

local function store()
    local ok, s = pcall(ModData.getOrCreate, Q.MOD_DATA)
    if ok and s then return s end
    return nil
end

local SEP = getFileSeparator and getFileSeparator() or "/"
local LUA_DIR = (getMyDocumentFolder and getMyDocumentFolder() or "") .. SEP .. "Lua" .. SEP

local function exists(name)
    if fileExists then
        local ok, v = pcall(fileExists, LUA_DIR .. name)
        if ok then return v == true end
    end
    return nil
end

local function readFile(name)
    if exists(name) == false then return nil end
    local ok, r = pcall(getFileReader, name, false)
    if not ok or not r then return nil end
    local t, l = {}, r:readLine()
    while l do t[#t + 1] = l; l = r:readLine() end
    r:close()
    return table.concat(t, "\n")
end
Q.readFile = readFile

local function writeFile(name, text, append)
    local w = getFileWriter(name, true, append == true)
    if not w then error("cannot open " .. name .. " for writing") end
    w:write(text)
    w:close()
end
Q.writeFile = writeFile

function Q.event(kind, data)
    pcall(writeFile, EVENTS_FILE, J.encode({ t = Q.now(), kind = kind, data = data }) .. "\n", true)
    print("[ZomboidQuartermaster] " .. kind .. " " .. (type(data) == "table" and J.encode(data) or tostring(data)))
end

function Q.players()
    local out = {}
    local list = getOnlinePlayers and getOnlinePlayers()
    if list and list:size() > 0 then
        for i = 0, list:size() - 1 do out[#out + 1] = list:get(i) end
    elseif not isServer() then
        local n = getNumActivePlayers and getNumActivePlayers() or 1
        for i = 0, math.max(n, 1) - 1 do
            local p = getSpecificPlayer(i)
            if p then out[#out + 1] = p end
        end
    end
    return out
end

function Q.charName(p)
    local d = p:getDescriptor()
    return d and ((d:getForename() or "") .. " " .. (d:getSurname() or "")) or ""
end

function Q.userOf(p)
    return Q.try(function() return p:getUsername() end) or ("player" .. tostring(Q.try(function() return p:getPlayerNum() end) or 0))
end

-- Expected failures (bad args, no player) are returned, never raised: PZ counts and prints even
-- pcall-caught errors as red errors. A tool returns Q.reject(msg) to fail a request cleanly.
local REJECT = {}
function Q.reject(msg) return setmetatable({ message = tostring(msg) }, REJECT) end
function Q.isReject(v) return type(v) == "table" and getmetatable(v) == REJECT end

-- -> player | nil, error message
function Q.player(name)
    local list = Q.players()
    if name == nil or name == "" then
        if #list >= 1 then return list[1] end
        return nil, "no player in game"
    end
    name = string.lower(tostring(name))
    for _, p in ipairs(list) do
        if string.lower(Q.userOf(p)) == name or string.lower(Q.charName(p)) == name then return p end
    end
    return nil, "player not in game: " .. tostring(name)
end

-- send a command to the Quartermaster client of one player (or everyone) -> result | nil, error message
function Q.toClients(command, args, player)
    if isServer() then
        if player then sendServerCommand(player, Q.MODULE, command, args or {})
        else sendServerCommand(Q.MODULE, command, args or {}) end
    elseif ZQMClient and ZQMClient.onCommand then
        return ZQMClient.onCommand(command, args or {}, player)      -- single player: same Lua state
    else
        return nil, "Quartermaster client is not loaded"
    end
end

function Q.tool(name, desc, fn)
    if type(fn) ~= "function" then error("ZQM.tool: fn must be a function") end
    Q.tools[name] = { fn = fn, desc = desc or "" }
end

function Q.toolNames()
    local names = {}
    for name in pairs(Q.tools) do names[#names + 1] = name end
    table.sort(names)
    return names
end

---------------------------------------------------------------- save identity
-- A random id stored in the save's ModData: per-save files never contain the save's name.
function Q.saveId()
    if Q._saveId then return Q._saveId end
    local s = store()
    if not s then return nil end
    if type(s.saveId) ~= "string" or s.saveId == "" then
        s.saveId = string.format("q%d%06d", math.floor(Q.now()), randomInt(1000000))
    end
    Q._saveId = s.saveId
    return Q._saveId
end

function Q.obsFile()
    local id = Q.saveId()
    if not id then return nil end
    return "zqm_obs_" .. id .. ".log"
end

-- keep zqm_saves.json current so the MCP can answer offline for the last active save
local savesTouched = 0
local function touchSaves(t)
    local id = Q.saveId()
    if not id then return end
    if Q._savesActive == id and t - savesTouched < 60 then return end
    savesTouched = t
    local text = readFile(SAVES_FILE)
    local doc = (text and text:find("%S")) and J.decode(text) or nil
    if type(doc) ~= "table" then doc = {} end
    if type(doc.saves) ~= "table" then doc.saves = {} end
    local e = doc.saves[id]
    if type(e) ~= "table" then e = { first = t }; doc.saves[id] = e end
    e.last = t
    e.world = Q.try(function() return getWorld():getWorld() end) or e.world
    e.mode = Q.try(function() return getWorld():getGameMode() end) or e.mode
    e.mp = isServer() or nil
    doc.active = id
    doc.t = t
    writeFile(SAVES_FILE, J.encode(doc) .. "\n")
    Q._savesActive = id
end

---------------------------------------------------------------- observations
-- Record what a player's loot panel showed. `view` is ZQM.lootView(...) output (from the client in MP).
-- Append content and location changes, plus reopened bags that may have been pruned by the ledger.
-- A `flush` view (a container the player just stopped looking at, or just moved items in/out of) is logged but
-- does not replace the player's latest loot view.
function Q.recordView(player, view, t)
    if type(view) ~= "table" then return 0 end
    t = t or Q.now()
    local user = player and Q.userOf(player) or "?"
    local wh = Q.worldHours()
    if not view.flush then Q.views[user] = { t = t, wh = wh, view = view } end
    local file = Q.obsFile()
    if not file or type(view.selected) ~= "table" then return 0 end
    local lines = {}
    for _, snap in ipairs(view.selected) do
        if type(snap) == "table" and type(snap.key) == "string" then
            local vehiclePos = Q.vehiclePositionKey(snap)
            local reopenedBag = snap.kind == "bag" and view.reopenedBag == true and not view.flush
            if reopenedBag or Q.lastSig[snap.key] ~= snap.sig
                or (vehiclePos and Q.lastVehiclePos[snap.vehicle] ~= vehiclePos) then
                Q.lastSig[snap.key] = snap.sig
                if vehiclePos then Q.lastVehiclePos[snap.vehicle] = vehiclePos end
                local rec = {}
                for k, v in pairs(snap) do if k ~= "sig" then rec[k] = v end end
                rec.t, rec.wh, rec.user = t, wh, user
                if type(rec.items) ~= "table" or #rec.items == 0 then rec.items = J.array({}) end
                lines[#lines + 1] = J.encode(rec)
            end
        end
    end
    if #lines > 0 then writeFile(file, table.concat(lines, "\n") .. "\n", true) end
    return #lines
end

-- MP: the client sends {id, i, n, part} chunks of one JSON-encoded view
local function onClientCommand(module, command, player, args)
    if module ~= Q.MODULE or type(args) ~= "table" then return end
    if command ~= "obs" then return end
    local user = Q.userOf(player)
    local i, n = tonumber(args.i), tonumber(args.n)
    if not i or not n or n < 1 or n > 200 or type(args.part) ~= "string" then return end
    local c = Q.chunks[user]
    if i == 1 or not c or c.id ~= args.id then c = { id = args.id, parts = {} }; Q.chunks[user] = c end
    c.parts[i] = args.part
    if i < n then return end
    for k = 1, n do if not c.parts[k] then Q.chunks[user] = nil; return end end
    local text = table.concat(c.parts)
    Q.chunks[user] = nil
    if #text > MAX_OBS_TEXT then return end
    local view = J.decode(text)
    if type(view) == "table" then
        local ok, err = pcall(Q.recordView, player, view)
        if not ok then print("[ZomboidQuartermaster] obs error: " .. tostring(err)) end
    end
end
Q.handlers.OnClientCommand = onClientCommand

---------------------------------------------------------------- request loop
Q.nextReq = Q.nextReq or 1
Q.stats = Q.stats or { requests = 0, errors = 0 }
Q.paused = false
local nextReqLoaded = false
local lastProbe, lastStatus = 0, 0

local function loadNextReq()
    if nextReqLoaded then return end
    local s = store()
    if not s then return end
    nextReqLoaded = true
    local v = tonumber(s.nextReq)
    if v and v > Q.nextReq then Q.nextReq = v end
end

-- -> tool, args | nil, error message (validated before any pcall so bad requests log nothing)
local function resolve(req)
    local name = req.tool
    if type(name) ~= "string" then return nil, "request has no 'tool' string" end
    local tool = Q.tools[name]
    if not tool then return nil, "unknown tool '" .. name .. "'" end
    local args = req.args
    if args == nil then args = {} end
    if type(args) ~= "table" then return nil, "'args' must be an object" end
    return tool, args
end

local function respond(n, res)
    res.n = n
    res.t = Q.now()
    local ok, text = pcall(J.encode, res)
    if not ok then text = J.encode({ n = n, ok = false, error = "encode: " .. tostring(text) }) end
    writeFile(RES_PREFIX .. n .. ".json", text .. "\n")
end

local function processOne(n)
    local text = readFile(REQ_PREFIX .. n .. ".json")
    if not text or text == "" then return false end
    Q.nextReq = n + 1
    local s = store()
    if s then s.nextReq = Q.nextReq end
    local started = Q.now()
    local req, err = J.decode(text)
    local res
    if type(req) ~= "table" then
        res = { ok = false, error = "bad request json: " .. tostring(err) }
    elseif type(req.t) == "number" and started - req.t > STALE_SECONDS then
        res = { ok = false, error = string.format("stale request (%.0f s old): not executed", started - req.t) }
    else
        Q.stats.requests = Q.stats.requests + 1
        local tool, args = resolve(req)
        local ok, result
        if tool then ok, result = pcall(tool.fn, args)      -- pcall only guards against real bugs
        else ok, result = false, args end
        if ok and Q.isReject(result) then ok, result = false, result.message end
        if ok then res = { ok = true, result = result }
        else
            Q.stats.errors = Q.stats.errors + 1
            res = { ok = false, error = tostring(result) }
        end
    end
    res.ms = math.floor((Q.now() - started) * 1000 + 0.5)
    respond(n, res)
    Q.lastReq = { n = n, tool = type(req) == "table" and req.tool or nil, ok = res.ok, ms = res.ms, t = Q.now() }
    return true
end

function Q.statusDoc()
    local players = {}
    for _, p in ipairs(Q.players()) do
        local ok, entry = pcall(function()
            local e = { user = Q.userOf(p), name = Q.charName(p),
                        x = math.floor(p:getX()), y = math.floor(p:getY()), z = math.floor(p:getZ()),
                        dead = p:isDead() }
            local loc = Q.squareInfo(p:getCurrentSquare())
            if loc then e.room, e.building = loc.room, loc.building end
            return e
        end)
        if ok then players[#players + 1] = entry end
    end
    local time
    pcall(function()
        local gt = getGameTime()
        time = { hour = Q.round(gt:getTimeOfDay(), 2), day = gt:getDay() + 1, month = gt:getMonth() + 1, year = gt:getYear() }
    end)
    return {
        mod = "ZomboidQuartermaster", version = Q.version, bootId = Q.bootId, t = Q.now(),
        uptime = math.floor(Q.now() - Q.bootAt),
        nextReq = Q.nextReq, lastReq = Q.lastReq, paused = Q.paused, server = isServer(),
        saveId = Q.saveId(), obsFile = Q.obsFile(), worldHours = Q.worldHours(),
        players = J.array(players), time = time, tools = J.array(Q.toolNames()), stats = Q.stats,
    }
end

local function writeStatus()
    writeFile(STATUS_FILE, J.encode(Q.statusDoc()) .. "\n")
end

local function pump(t)
    local done = 0
    while done < MAX_PER_TICK do
        if processOne(Q.nextReq) then
            done = done + 1
        else
            if t - lastProbe < PROBE_INTERVAL then break end
            lastProbe = t
            local jumped = false
            for k = 1, PROBE_AHEAD do
                local text = readFile(REQ_PREFIX .. (Q.nextReq + k) .. ".json")
                if text and text ~= "" then
                    Q.event("gap", { from = Q.nextReq, to = Q.nextReq + k })
                    Q.nextReq = Q.nextReq + k
                    jumped = true
                    break
                end
            end
            if not jumped then break end
        end
    end
    return done
end

function Q.tick()
    local t = Q.now()
    loadNextReq()
    local done = pump(t)
    if done > 0 or t - lastStatus >= STATUS_INTERVAL then
        lastStatus = t
        local ok, err = pcall(writeStatus)
        if not ok then print("[ZomboidQuartermaster] status error: " .. tostring(err)) end
        ok, err = pcall(touchSaves, t)
        if not ok then print("[ZomboidQuartermaster] saves error: " .. tostring(err)) end
    end
    return done
end

local function safeTick()
    local ok, err = pcall(Q.tick)
    if not ok then print("[ZomboidQuartermaster] tick error: " .. tostring(err)) end
end

Q.handlers.OnTick = function()
    Q.lastTick = Q.now()
    Q.paused = false
    safeTick()
end

-- single player pause menu / paused server: keep answering at a lower rate
Q.handlers.OnTickEvenPaused = function()
    local t = Q.now()
    if t - (Q.lastTick or 0) < 1 then return end
    if t - (Q.lastPausedPoll or 0) < PAUSED_POLL then return end
    Q.lastPausedPoll = t
    Q.paused = true
    safeTick()
end

for ev, fn in pairs(Q.handlers) do
    if Events[ev] then Events[ev].Add(fn) else print("[ZomboidQuartermaster] no such event: " .. ev) end
end

Q.bridgeLoaded = true
return Q
