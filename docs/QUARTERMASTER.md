# Zomboid Quartermaster

A fair-play co-pilot for Project Zomboid (Build 42.21). The assistant reads what the player can already see and
remembers it, so it can answer things like *"where did I see a welding mask?"*, *"how many nails are at the base?"*,
*"is this book worth keeping?"*, and keep a shopping list for the next supply run.

It is a separate mod (`ZomboidQuartermaster`) and a separate stdio MCP server (`quartermaster_mcp.py`, Python
standard library only). It shares no files, ModData or commands with the upstream `ZomboidMCP` mod, so you can
install both side by side.

## Fair play

- **Memory only.** The mod records a container only when it is the **selected, visible, expanded** container in the
  player's loot panel: furniture, a vehicle part (trunk, glove box, seats), a bag on the floor, or the floor itself.
  Containers you only walk past are never read, even when their chunk is loaded. A container you just closed or moved
  items into is re-read briefly only if you have already seen inside it. The player's own inventory, nested
  bags included, is read on request. Hidden state the game does not show you, such as a Knox infection before
  symptoms, is never reported.
- **No cheats.** The game side has only read-only tools plus on-screen hints: `ping`, `status`, `tools_list`,
  `player_snapshot`, `loot_panel`, `callout` and `clear_callouts`. It has no Lua execution, spawning, teleporting,
  editing or god mode.
- **Fixed allowlist.** The MCP lists exactly the 16 `qm_*` tools below. Any other name, including upstream tool names
  such as `run_lua_server`, is rejected before it reaches the game. Unknown arguments are rejected too.
- **No unsafe mode.** v1 has no opt-in flag for upstream tools. If you want them, run the upstream ZomboidMCP server
  as a separate MCP.

## Tools

| Tool | Needs the game | What it does |
|---|---|---|
| `qm_status` | no | Bridge state, active save, player position and ledger counts. |
| `qm_player` | yes | Location (room, building, zone, base tags), visible body status (no hidden infection), moodles and stats, skills (level, XP, boost, multiplier), traits, and inventory with nested bags plus worn and attached items. `inventory.weight`/`maxWeight` match the inventory header (encumbrance after worn-bag reductions). `full=true` adds known recipes and read books, magazines and media. |
| `qm_loot` | yes | The loot panel's selected container. Each item group is annotated with its carried count, base stock, any shopping-list match, read and recipe status, and hints. Use it for "keep or junk?". |
| `qm_find` | no | Where has the player seen an item? Results are sorted by distance when the game is running. |
| `qm_stock` | no | Item totals in one tag, or in every base and stash tag (`tag="bases"`). |
| `qm_containers` | no | Known containers, filtered by tag, distance or contents. `key=` returns one container in full. |
| `qm_ledger_summary` | no | Containers and items per kind and per tag. |
| `qm_forget` | no | Drop a container (destroyed, or a bag that moved) until it is seen again, or `all=true`. |
| `qm_shopping_list` | no | Wanted items with base stock, carried count (game running), what's missing and where else each was seen. |
| `qm_shopping_set` | no | `add` / `update` / `remove` / `clear`. Items can be a fullType or words, with `want`, `note` and `priority`. |
| `qm_tags` / `qm_tag_set` / `qm_tag_remove` | no* | Tag bases, stashes, buildings, points of interest and areas, as circles or rectangles. `base` and `stash` count as stock. *A tag defaults to the player's position, which needs the game running. |
| `qm_callout` | yes | `halo` shows text over the player's head. `marker` adds a ground ring plus a homing arrow at x,y,z, a tag or a container key. |
| `qm_clear_callouts` | yes | Remove the markers. |
| `qm_saves` | no | Saves the mod has seen. `use=<id>` browses another save offline; `use="auto"` follows the game again. |

Fluid containers (bottles, gas cans, buckets) carry `fluid` (the fluid's name, `"A + B"` for a mixture with the
largest share first, or `"empty"`), `fluidAmt` / `fluidCap` in liters (summed per group, left out when the container
hides its amount) and `tainted` (a count, only once the player knows). Item groups split by fluid, so a full gas can
never merges with an empty one. Fluid names are searchable (`qm_find whiskey`).

Search and shopping-list entries match whole words, split at punctuation, underscores, letter/digit and camel-case
boundaries. Simple plurals match in either direction (`nail`/`nails`, `box`/`boxes`), but volume numbers stay exact
(`electrical i` is not `electrical ii`). Use a fullType like `Base.Nails` to match exactly; calibers such as `.44`
and `5.56x45mm` are ordinary queries. A single word like `shotgun` won't match ammo solely because it's in the
ammo's internal name; use its display name (`12g round`) or exact fullType (`Base.ShotgunShells`) instead.

`qm_player.body.wounds` is present only when there are visible wounds or treatments. It lists body parts by `part`
with true-only flags such as `scratched`, `cut` (lacerated), `bleeding`, `fractured`, `bandaged` and `bandageDirty`.
Local `woundInfected` follows the Health panel's bandage and First Aid visibility rules; it is not Knox infection.

## Install

From a checkout of this repository (Python 3.8 or newer, no packages needed):

```sh
# 1. copy the mod into the game's local mods folder (default ~/Zomboid/mods; --dry-run shows what it would do)
python mod/Contents/mods/ZomboidQuartermaster/mcp/install.py
#    options: --mods-dir <dir> (or ZQM_MODS_DIR), --link (symlink instead of copy), --uninstall

# 2. check the MCP server (works with the game closed; exit 0 = ready)
python mod/Contents/mods/ZomboidQuartermaster/mcp/quartermaster_mcp.py --check
```

The installer prints, but never writes, the MCP registration for your machine. For GitHub Copilot CLI, add this
entry to `mcpServers` in `~/.copilot/mcp-config.json`, with absolute paths:

```json
"zomboid-quartermaster": {
  "type": "local",
  "command": "python",
  "args": ["<checkout>/mod/Contents/mods/ZomboidQuartermaster/mcp/quartermaster_mcp.py"],
  "tools": ["*"]
}
```

For Claude Code:
`claude mcp add -s user zomboid-quartermaster -- python <checkout>/mod/Contents/mods/ZomboidQuartermaster/mcp/quartermaster_mcp.py`.

Then enable **Zomboid Quartermaster** in the save's mod list. If your game data isn't in `~/Zomboid`, pass
`--lua-dir <Zomboid/Lua>` or set `ZQM_LUA_DIR`, or keep it in a local `--env-file`. Never commit that file.

## How it works

```mermaid
flowchart LR
  subgraph Game["Project Zomboid (one Lua state in single player)"]
    C[ZQMClient.lua<br>polls the loot panel every 0.5 s<br>draws halos and markers]
    B[ZQMBridge.lua<br>request loop, observation log,<br>status heartbeat]
    T[ZQMTools.lua<br>player_snapshot, loot_panel, callout]
  end
  C -- "selected container view" --> B
  B --> T
  subgraph Lua["~/Zomboid/Lua"]
    O[(zqm_obs_&lt;save&gt;.log)]
    S[zqm_status.json / zqm_saves.json]
    R[zqm_req_n.json / zqm_res_n.json]
    Q[(zqm_qm_&lt;save&gt;.json)]
  end
  B --> O & S
  R <--> B
  M[quartermaster_mcp.py<br>zqm_ledger.py, zqm_bridge.py] --> R
  O & S --> M
  M <--> Q
```

- **Seen-container ledger.** `ZQMClient` checks the loot panel twice a second, and again right after any container
  update. In single player a change to the selected container is recorded on the next check. In multiplayer the
  contents must stay unchanged for three checks (eight for an empty container), so items still arriving from the
  server aren't recorded as missing. Each record is one JSON line appended
  to `zqm_obs_<saveId>.log`. That line holds the key, kind, container type, room, building, x/y/z (or the vehicle id
  and part), the grouped items, the wall time and the world hours. Identical views aren't written again. In the
  ledger the latest line per key wins, and an empty floor square drops out. Interacting with a previously moved
  vehicle updates the location of its already-observed parts and bags, without refreshing their contents or timestamps.
  Reopening a vehicle part in multiplayer resends its view so the server can see moves reported by different clients.
  Reopening a bag records it again even if its contents are unchanged, so a previously removed bag can return.
- **Quick drop-offs.** After you close the panel or switch tabs, the container you were looking at stays watched for
  about 2 s (8 s in multiplayer). The same happens after you move items into or out of a container with the vanilla
  transfer action, even by dragging them onto its loot-panel button. A last-second change is still recorded. The
  transfer hook only re-reads containers you have already looked inside: the selected one, or one recorded this
  session. Dropping something into a container you've never opened reveals nothing about what else is in it.
- **Container keys.**
  - `w:x,y,z:ctype:objIdx:cIdx`: furniture.
  - `v:s<sqlId>:<partId>`: a vehicle part.
  - `i:<itemId>`: a bag on the floor or inside another container.
  - `f:x,y,z`: the floor.

  Bags the player carries are part of the inventory, not the ledger. A container observation lists its direct
  `bagKeys` without reading those bags (`[]` when no bags remain, including in multiplayer). When a previously
  observed bag is no longer present, the ledger removes it and any nested bags from the old location. Older logs
  compare bag types when IDs are unavailable. Observing
  a moved bag updates the location of any still-known nested bags without re-reading them.
- **Item groups.** Items are grouped by fullType and display name, as the vanilla inventory list does, so VHS tapes,
  CDs and titled books that share one fullType (`Base.VHS_Retail`) stay apart. Empty inventories and containers
  report `items: []`. Weapons with mounted attachments include a `parts` array of display names in item groups and
  equipment details; different attachment sets stay in separate groups. Stock, base and carried totals still count
  weapons by item type/name. Find and stock container counts count each container once per total, even when it has
  multiple matching groups. Each group carries a count and category, plus condition (minimum, broken count),
  drainable uses, food freshness counts (`rotten`, `stale` as on the food tooltip, `frozen`), ammo, skill-book
  levels and pages, and recipe counts. Recipe magazines and schematics are `read` only when all recipes they teach
  are known, even if another copy of the same fullType was read before.
- **Saves.** On first load the mod gives each save a random id (`q<time><rand>`) and stores it in the save's ModData.
  The world name goes only into the local `zqm_saves.json`. The MCP follows the save that's running, or the last one
  played; `--save` / `ZQM_SAVE` pins one.
- **Requests.** Live tools write `zqm_req_<n>.json`, and the bridge answers with `zqm_res_<n>.json` (always
  newline-terminated). `zqm_status.json` is the heartbeat; the game counts as running while it's under 6 s old.
  The MCP folds the log incrementally, so it reads only new bytes and waits for a partial last line to complete.
- **MCP-owned state.** The shopping list, tags and forgotten keys are in `zqm_qm_<saveId>.json`. The game never
  writes that file.

## Limitations

- Single player is the main target. Multiplayer is best effort: each client pushes its view to the server, and the
  server records it.
- A ledger entry is a snapshot. Moving a bag or driving a car away doesn't move its entry. Look at it again, or use
  `qm_forget`.
- The ledger only knows what the loot panel showed. Items moved by other players, or containers changed while you
  weren't looking, update only when you look again.
- Moodle and stat names come from the B42.21 `MoodleType` / `CharacterStat` enums. Anything the game doesn't expose
  is left out.

## Tests

`make test-qm` runs `tests/qm/`:

- `test_qm_sim.py` runs the five mod files under Lua 5.1 (lupa) in a mock world. That world has a kitchen counter
  with nails, books and tools, a wardrobe that is never opened (the welding-mask trap), a pickup truck bed, and a
  player with nested bags.

  PZ's Kahlua logs an error even when `pcall` catches it: it bumps the red error counter and prints a stack trace
  to `console.txt`. So every sim test fails if anything was caught on its path. The mod follows three rules:
  - Expected failures return a value (`nil, msg` or `ZQM.reject(msg)`) rather than raising.
  - Java collections are read with `size()`/`get()` after `ArrayList.new(coll)`, because Kahlua can't index
    `HashMap$KeySet` or iterator objects.
  - Methods are only called where they exist on B42.21.
  - Recipe status uses `player:getKnownRecipes():contains(r)` as the vanilla inventory pane does, because B42's
    `isRecipeKnown(String)` is true even for recipes the player never learned. Items with script `hidden = true`
    (the visual `Bandage_<BodyPart>` dummies) are skipped like the vanilla pane skips them.
- `test_qm_mcp.py` covers the MCP: the fair-play gate, ledger folding and restarts, forgetting, the shopping list and
  tags, loot hints, a stdio round trip against a fake game, `--check`, and the installer.
