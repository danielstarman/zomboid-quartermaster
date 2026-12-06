-- Zomboid Quartermaster client: watches the player's own loot panel and reports what the player has looked at.
-- Fair play: only the container SELECTED in a visible, expanded loot panel is read (exactly what the player sees).
-- A view is reported only after it has been stable for a few polls, so a container whose items are still
-- arriving from the server (multiplayer) is not recorded as empty.
if not ZQMJson then pcall(require, "ZomboidQuartermaster/ZQMJson") end
if not (ZQM and ZQM.lootView) then pcall(require, "ZomboidQuartermaster/ZQMShared") end
if not (ZQM and ZQM.lootView and ZQMJson) then print("[ZomboidQuartermaster] client: shared files missing"); return end
if isServer() then return end

ZQMClient = ZQMClient or {}
local C = ZQMClient
local Q = ZQM
local J = ZQMJson

C.handlers = C.handlers or {}
for ev, fn in pairs(C.handlers) do if Events[ev] then Events[ev].Remove(fn) end end
C.handlers = {}

C.POLL = 0.5                 -- seconds between loot-panel polls
C.STABLE_SP = 2              -- polls a view must stay identical before it is recorded (single player)
C.STABLE_MP = 3              -- multiplayer: items may still be arriving from the server
C.STABLE_EMPTY_MP = 8        -- multiplayer: an empty container must stay empty this long (polls)
C.CHUNK = 3000               -- characters per sendClientCommand part
C.state = C.state or {}      -- playerNum -> {sig, count, sent}
C.markers = C.markers or {}  -- {kind, obj, expires}
C.lastPoll = C.lastPoll or 0
C.dirty = false

local function now() return getTimestampMs() / 1000 end

function C.view(playerNum, player)
    return Q.lootView(playerNum or 0, player)
end

local function isEmptyView(view)
    for _, s in ipairs(view.selected) do
        if s.items and #s.items > 0 then return false end
    end
    return true
end

local function send(player, view)
    if not isClient() then
        -- single player: the server half lives in this Lua state
        if Q.recordView then Q.recordView(player, view) end
        return
    end
    local text = J.encode(view)
    local n = math.max(1, math.ceil(#text / C.CHUNK))
    if n > 200 then return end
    C.seq = (C.seq or 0) + 1
    for i = 1, n do
        sendClientCommand(player, Q.MODULE, "obs", { id = C.seq, i = i, n = n, part = string.sub(text, (i - 1) * C.CHUNK + 1, i * C.CHUNK) })
    end
end

-- one poll of one local player's loot panel; returns true when the view was reported
function C.pollPlayer(num, player)
    local view = C.view(num, player)
    local st = C.state[num]
    if not st then st = { count = 0 }; C.state[num] = st end
    if not view.open or #view.selected == 0 then
        st.sig, st.count = nil, 0
        return false
    end
    if view.sig == st.sig then st.count = st.count + 1 else st.sig, st.count = view.sig, 1 end
    local need = C.STABLE_SP
    if isClient() then need = isEmptyView(view) and C.STABLE_EMPTY_MP or C.STABLE_MP end
    if st.count < need or st.sent == view.sig then return false end
    st.sent = view.sig
    send(player, view)
    return true
end

function C.poll()
    local n = getNumActivePlayers and getNumActivePlayers() or 1
    local reported = 0
    for num = 0, math.max(n, 1) - 1 do
        local p = getSpecificPlayer(num)
        if p and not p:isDead() then
            local ok, res = pcall(C.pollPlayer, num, p)
            if ok and res then reported = reported + 1
            elseif not ok then print("[ZomboidQuartermaster] poll error: " .. tostring(res)) end
        end
    end
    return reported
end

---------------------------------------------------------------- callouts
local function removeMarker(m)
    pcall(function()
        if m.kind == "homing" then getWorldMarkers():removeHomingPoint(m.obj)
        else getWorldMarkers():removeGridSquareMarker(m.obj) end
    end)
end

function C.clear()
    local n = #C.markers
    for _, m in ipairs(C.markers) do removeMarker(m) end
    C.markers = {}
    return { removed = n }
end

local function expireMarkers(t)
    if #C.markers == 0 then return end
    local keep = {}
    for _, m in ipairs(C.markers) do
        if m.expires and t >= m.expires then removeMarker(m) else keep[#keep + 1] = m end
    end
    C.markers = keep
end

function C.callout(a, player)
    player = player or getSpecificPlayer(0)
    if not player then return nil, "no local player" end
    local r, g, b = a.r or 1, a.g or 1, a.b or 1
    if a.kind == "halo" then
        local ok = pcall(HaloTextHelper.addText, player, tostring(a.text), "",
            math.floor(r * 255), math.floor(g * 255), math.floor(b * 255))
        if not ok then player:setHaloNote(tostring(a.text), math.floor(r * 255), math.floor(g * 255), math.floor(b * 255), 300) end
        return { shown = "halo" }
    end
    local expires = (a.seconds and a.seconds > 0) and (now() + a.seconds) or nil
    local wm = getWorldMarkers()
    local out = { homing = false, ring = false }
    local hp = wm:addPlayerHomingPoint(player, a.x, a.y, r, g, b, 1.0)
    if hp then C.markers[#C.markers + 1] = { kind = "homing", obj = hp, expires = expires }; out.homing = true end
    local sq = getCell():getGridSquare(a.x, a.y, a.z or 0)
    if sq then
        local gm = wm:addGridSquareMarker(sq, r, g, b, true, a.size or 1.5)
        if gm then C.markers[#C.markers + 1] = { kind = "ring", obj = gm, expires = expires }; out.ring = true end
    end
    if a.text and a.text ~= "" then pcall(HaloTextHelper.addText, player, tostring(a.text)) end
    return out
end

function C.onCommand(command, args, player)
    if command == "callout" then return C.callout(args, player)
    elseif command == "clear" then return C.clear() end
    return nil
end

---------------------------------------------------------------- events
C.handlers.OnServerCommand = function(module, command, args)
    if module ~= Q.MODULE then return end
    local ok, err = pcall(C.onCommand, command, args or {}, getSpecificPlayer(0))
    if not ok then print("[ZomboidQuartermaster] command error: " .. tostring(err)) end
end

C.handlers.OnContainerUpdate = function() C.dirty = true end

C.handlers.OnTick = function()
    local t = now()
    expireMarkers(t)
    if t - C.lastPoll < C.POLL and not C.dirty then return end
    if t - C.lastPoll < 0.1 then return end
    C.lastPoll = t
    C.dirty = false
    C.poll()
end

for ev, fn in pairs(C.handlers) do
    if Events[ev] then Events[ev].Add(fn) end
end

return C
