-- Zomboid Quartermaster client: watches the player's own loot panel and reports what the player has looked at.
-- Fair play: only the container SELECTED in a visible, expanded loot panel is read (exactly what the player sees),
-- plus, briefly, containers the player has already seen inside and just closed or moved items in or out of.
-- Single player records a change on the first poll; multiplayer waits until a view has been stable for a few polls,
-- so a container whose items are still arriving from the server is not recorded as empty.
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
C.STABLE_SP = 1              -- single player: contents are local and synchronous, record on the first poll
C.STABLE_MP = 3              -- multiplayer: polls a view must stay identical (items may still be arriving)
C.STABLE_EMPTY_MP = 8        -- multiplayer: an empty container must stay empty this long (polls)
C.LINGER_SP = 2              -- seconds a container stays watched after the player stops looking / moves items
C.LINGER_MP = 8
C.CHUNK = 3000               -- characters per sendClientCommand part
C.state = C.state or {}      -- playerNum -> {sig, count, sent, c, key, position, reopenedBag}
C.watch = C.watch or {}      -- playerNum -> key -> {c, untilT, sig, count, position}
C.sent = C.sent or {}        -- container key -> signature this client last reported
C.vehiclePositions = C.vehiclePositions or {}   -- most recent position across all parts of each vehicle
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

local function stableNeed(view)
    if not isClient() then return C.STABLE_SP end
    return isEmptyView(view) and C.STABLE_EMPTY_MP or C.STABLE_MP
end

local function vehicleMoved(snap, pos)
    local locations = not isClient() and Q.lastVehiclePos or C.vehiclePositions
    return pos and locations[snap.vehicle] ~= pos
end

local function send(player, view)
    for _, s in ipairs(view.selected) do
        C.sent[s.key] = s.sig
        local pos = Q.vehiclePositionKey(s)
        if pos then C.vehiclePositions[s.vehicle] = pos end
    end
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

-- Keep re-reading one container for a short while after the player stopped looking at it or moved items in or out
-- of it, so a quick drop-off followed by Esc / walking away is still recorded. Callers only pass containers the
-- player has already seen inside (fair play): the one selected in the loot panel, or one reported this session.
function C.watchContainer(num, c, key, position)
    local w = C.watch[num]
    if not w then w = {}; C.watch[num] = w end
    local e = w[key]
    if not e or e.c ~= c or e.position ~= position then
        e = { c = c, count = 0, position = position }; w[key] = e
    end
    e.untilT = now() + (isClient() and C.LINGER_MP or C.LINGER_SP)
end

function C.pollWatch(num, player, t)
    local w = C.watch[num]
    if not w then return 0 end
    local reported, done = 0, {}
    for key, e in pairs(w) do
        local info = Q.containerInfo(e.c)
        -- A linger can finish a transfer, but it must not follow a moved bag or vehicle.
        if not info or info.key ~= key or Q.containerPositionKey(info) ~= e.position then
            done[#done + 1] = key
        else
            local snap = Q.snapshotContainer(e.c, player, info)
            if snap.sig == e.sig then e.count = e.count + 1 else e.sig, e.count = snap.sig, 1 end
            local view = { open = false, flush = true, selected = { snap } }
            view.sig = key .. "#" .. snap.sig
            if e.count >= stableNeed(view) and (C.sent[key] ~= snap.sig or vehicleMoved(snap, Q.vehiclePositionKey(snap))) then
                send(player, view)
                reported = reported + 1
            end
            if t >= e.untilT then done[#done + 1] = key end
        end
    end
    for _, key in ipairs(done) do w[key] = nil end
    return reported
end

-- one poll of one local player's loot panel; returns true when the view was reported
function C.pollPlayer(num, player)
    local view = C.view(num, player)
    local st = C.state[num]
    if not st then st = { count = 0 }; C.state[num] = st end
    local c = view.open and Q.lootContainer(num) or nil
    if c ~= st.c and st.c and st.key then
        local previous = Q.containerInfo(st.c)
        if previous and previous.key == st.key and Q.containerPositionKey(previous) == st.position then
            C.watchContainer(num, st.c, st.key, st.position)   -- switched away or closed: flush any last change
        end
    end
    local snap = view.selected[1]
    local vehiclePos = snap and Q.vehiclePositionKey(snap)
    if c ~= st.c or (snap and snap.kind == "bag" and snap.key ~= st.key) then
        -- Reopening can restore a pruned bag or correct a vehicle position reported by another client.
        st.reopenedBag = snap and snap.kind == "bag"
        if st.reopenedBag or (vehiclePos and isClient()) then st.sent = nil end
    end
    if #view.selected == 1 and snap.kind ~= "floor" then
        st.c, st.key, st.position = c, snap.key, Q.containerPositionKey(snap)
    else
        st.c, st.key, st.position = nil, nil, nil
    end
    if not view.open or #view.selected == 0 then
        st.sig, st.count = nil, 0
        return false
    end
    if view.sig == st.sig then st.count = st.count + 1 else st.sig, st.count = view.sig, 1 end
    if st.count < stableNeed(view) or (st.sent == view.sig and not vehicleMoved(snap, vehiclePos)) then return false end
    st.sent = view.sig
    if st.reopenedBag then
        view.reopenedBag = true
        st.reopenedBag = nil
    end
    send(player, view)
    return true
end

function C.poll()
    local n = getNumActivePlayers and getNumActivePlayers() or 1
    local reported = 0
    local t = now()
    for num = 0, math.max(n, 1) - 1 do
        local p = getSpecificPlayer(num)
        if p and not p:isDead() then
            local ok, res = pcall(C.pollPlayer, num, p)
            if ok and res then reported = reported + 1
            elseif not ok then print("[ZomboidQuartermaster] poll error: " .. tostring(res)) end
            local okW, resW = pcall(C.pollWatch, num, p, t)
            if okW then reported = reported + resW
            else print("[ZomboidQuartermaster] watch error: " .. tostring(resW)) end
        end
    end
    return reported
end

---------------------------------------------------------------- transfers
-- After a local player's ISInventoryTransferAction moves items, re-read the source and destination containers --
-- but only ones the player has already looked inside: selected in the loot panel, or reported this session.
-- Dropping something into a never-opened container (e.g. dragged onto its loot-panel button) reveals nothing.
function C.seenKey(key)
    return C.sent[key] ~= nil or (Q.lastSig ~= nil and Q.lastSig[key] ~= nil)
end

function C.onTransfer(action, src, dst)
    local p = action and action.character
    if not p or not instanceof(p, "IsoPlayer") or not p:isLocalPlayer() then return end
    local num = p:getPlayerNum()
    local selected = Q.lootContainer(num)
    local any = false
    for _, c in ipairs({ src or false, dst or false }) do
        if c then
            local info = Q.containerInfo(c)
            if info and (c == selected or C.seenKey(info.key)) then
                C.watchContainer(num, c, info.key, Q.containerPositionKey(info))
                any = true
            end
        end
    end
    if any then C.dirty = true end
end

C.transferHook = C.transferHook or function(self, ...)
    local src, dst = self.srcContainer, self.destContainer
    local r = { n = 0 }
    local function pack(...) r.n = select("#", ...); for i = 1, r.n do r[i] = select(i, ...) end end
    pack(C.origPerform(self, ...))
    local ok, err = pcall(C.onTransfer, self, src, dst)
    if not ok then print("[ZomboidQuartermaster] transfer hook error: " .. tostring(err)) end
    return unpack(r, 1, r.n)
end

-- wrap once: re-wrapping after another mod wrapped us would make the two wrappers call each other forever
function C.installTransferHook()
    if C.hooked then return true end
    local A = ISInventoryTransferAction
    if type(A) ~= "table" or type(A.perform) ~= "function" then return false end
    C.origPerform = A.perform
    A.perform = C.transferHook
    C.hooked = true
    return true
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

C.handlers.OnGameStart = function() C.installTransferHook() end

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
C.installTransferHook()

return C
