#!/usr/bin/env python3
"""Zomboid Quartermaster MCP server (stdio, JSON-RPC 2.0). Python 3 stdlib only.

A fair-play loot co-pilot for Project Zomboid (Build 42): it knows what you carry, what you have read and the
containers you have actually opened (per save), keeps a shopping list and base tags, and can show on-screen
callouts. It cannot cheat: every tool is read-only or cosmetic, the tool list is a fixed allowlist, and the game
side of the mod has no way to run code or change the world.

Register it as a local stdio MCP server:  python quartermaster_mcp.py
Self-test:                                python quartermaster_mcp.py --check
"""
import argparse
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from zqm_bridge import GameBridge, GameError, LocalTransport, default_lua_dir, log  # noqa: E402
from zqm_ledger import LedgerError, Quartermaster, TAG_KINDS, tag_contains  # noqa: E402

VERSION = "0.1.0"
SERVER_NAME = "zomboid-quartermaster"
PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603

INSTRUCTIONS = """Zomboid Quartermaster: a fair-play loot co-pilot for Project Zomboid (Build 42).
What it knows: the player's own character (qm_player: location, skills, traits, moodles, carried items including
nested bags, read books and known recipes), the container currently selected in the player's loot panel (qm_loot),
and a per-save ledger of every container the player has opened (qm_find, qm_stock, qm_containers). The ledger is a
memory: counts are as of when the player last looked, and containers never opened are unknown - do not guess
their contents. Base stock = containers inside tags of kind base/stash (qm_tag_set at the player's position).
Use qm_shopping_list / qm_shopping_set for wanted items and qm_callout to point at places on screen.
Typical: "keep or junk?" -> qm_loot (check hints, atBases, carried, wanted); "how many nails at base?" -> qm_stock
{query:"nails"}; "where did I see a welding mask?" -> qm_find {query:"welding mask"}.
Ledger, shopping list and tags work while the game is closed (last active save)."""

_STR = {"type": "string"}
_INT = {"type": "integer"}
_NUM = {"type": "number"}
_BOOL = {"type": "boolean"}
_PLAYER = {"type": "string", "description": "username or character name (default: the local player)"}


def _schema(props=None, required=None):
    s = {"type": "object", "properties": props or {}, "additionalProperties": False}
    if required:
        s["required"] = required
    return s


TOOLS = [
    {"name": "qm_status", "title": "Quartermaster status",
     "description": "Is the game running, which save is active, where the player is, and ledger counts.",
     "inputSchema": _schema()},
    {"name": "qm_player", "title": "Player snapshot (live)",
     "description": "The player's character: location (room/building/zone, base tags), body (visible wounds), moodles/stats, skills "
                    "(level, xp, boost, multiplier), traits, inventory with nested bags, equipped/worn/attached items, "
                    "knowledge counts. full=true also lists known recipes and read books/magazines.",
     "inputSchema": _schema({"player": _PLAYER, "full": _BOOL})},
    {"name": "qm_loot", "title": "Loot panel (live)",
     "description": "The container selected in the player's loot panel right now (what the player is looking at), "
                    "each item group annotated with carried count, base stock, shopping-list match, read/recipe "
                    "status and hints. Use it to answer 'keep or junk?'.",
     "inputSchema": _schema({"player": _PLAYER})},
    {"name": "qm_find", "title": "Find in ledger",
     "description": "Where has the player seen an item? Use an exact fullType or whole words from the item name, "
                    "fullType, category or fluid name. "
                    "Results are sorted by distance from the player when the game is running.",
     "inputSchema": _schema({"query": _STR, "tag": dict(_STR, description="limit to a tag name, or 'bases'"),
                             "radius": dict(_NUM, description="only containers within this many tiles of the player"),
                             "include_bases": dict(_BOOL, description="default true"),
                             "limit": _INT, "player": _PLAYER}, ["query"])},
    {"name": "qm_stock", "title": "Stock at base",
     "description": "Item totals inside one tag (or every base/stash tag with tag='bases', the default), optionally "
                    "filtered by words or category.",
     "inputSchema": _schema({"tag": _STR, "query": _STR, "category": _STR, "limit": _INT})},
    {"name": "qm_containers", "title": "Known containers",
     "description": "Containers in the ledger (optionally inside a tag, near the player, or holding matching items), "
                    "with their top items. key=<container key> returns one container in full.",
     "inputSchema": _schema({"key": _STR, "tag": _STR, "query": _STR, "near_player": _BOOL, "radius": _NUM,
                             "limit": _INT, "player": _PLAYER})},
    {"name": "qm_ledger_summary", "title": "Ledger summary",
     "description": "Counts of known containers and items per kind and per tag for the active save.",
     "inputSchema": _schema()},
    {"name": "qm_forget", "title": "Forget containers",
     "description": "Drop a container from the ledger (destroyed, moved bag) until the player looks at it again. "
                    "args {key} or {all: true}.",
     "inputSchema": _schema({"key": _STR, "all": _BOOL})},
    {"name": "qm_shopping_list", "title": "Shopping list",
     "description": "Wanted items with base stock, carried count (when the game is running), what is missing and the "
                    "nearest non-base places they were seen.",
     "inputSchema": _schema({"player": _PLAYER})},
    {"name": "qm_shopping_set", "title": "Edit shopping list",
     "description": "action add|update|remove|clear. item is an exact fullType (Base.Nails) or whole words "
                    "('propane torch'; simple plurals match). "
                    "want = target total (0 clears), note, priority high|normal|low.",
     "inputSchema": _schema({"action": {"type": "string", "enum": ["add", "update", "remove", "clear"]},
                             "item": _STR, "want": _INT, "note": _STR,
                             "priority": {"type": "string", "enum": ["high", "normal", "low"]}}, ["action"])},
    {"name": "qm_tags", "title": "Tags",
     "description": "Base/stash/building/poi/area tags with their container and item counts.",
     "inputSchema": _schema()},
    {"name": "qm_tag_set", "title": "Set tag",
     "description": "Create or update a tag. Position defaults to the player's (game running). A circle (radius, "
                    "default 30 tiles) or a rectangle (x,y to x2,y2). kind base/stash count as stock.",
     "inputSchema": _schema({"name": _STR, "kind": {"type": "string", "enum": list(TAG_KINDS)},
                             "x": _INT, "y": _INT, "z": _INT, "radius": _NUM, "x2": _INT, "y2": _INT,
                             "note": _STR, "player": _PLAYER}, ["name"])},
    {"name": "qm_tag_remove", "title": "Remove tag", "description": "Delete a tag.",
     "inputSchema": _schema({"name": _STR}, ["name"])},
    {"name": "qm_callout", "title": "On-screen callout (live)",
     "description": "Show the player a hint: kind=halo (text above the head) or marker (ground ring + homing arrow). "
                    "Marker target: x,y,z, a tag name, or a ledger container key. seconds = lifetime (0 = until cleared).",
     "inputSchema": _schema({"kind": {"type": "string", "enum": ["halo", "marker"]}, "text": _STR,
                             "x": _INT, "y": _INT, "z": _INT, "tag": _STR, "key": _STR,
                             "color": {"type": "string", "enum": ["green", "yellow", "red", "blue", "white"]},
                             "seconds": _NUM, "player": _PLAYER}, ["kind"])},
    {"name": "qm_clear_callouts", "title": "Clear callouts (live)", "description": "Remove all Quartermaster markers.",
     "inputSchema": _schema({"player": _PLAYER})},
    {"name": "qm_saves", "title": "Saves",
     "description": "Saves the mod has seen (random ids; world name when known). use=<saveId> browses another save's "
                    "ledger offline; use='auto' follows the game again.",
     "inputSchema": _schema({"use": _STR})},
]
BY_NAME = {t["name"]: t for t in TOOLS}
ALLOWED = frozenset(BY_NAME)
COLORS = {"green": (0.4, 1.0, 0.4), "yellow": (1.0, 0.85, 0.1), "red": (1.0, 0.25, 0.2),
          "blue": (0.3, 0.6, 1.0), "white": (1.0, 1.0, 1.0)}


class JsonRpcError(Exception):
    def __init__(self, code, message, data=None):
        Exception.__init__(self, message)
        self.code, self.message, self.data = code, message, data


class ToolError(Exception):
    pass


def validate_args(tool, args):
    schema = tool["inputSchema"]
    props = schema.get("properties", {})
    for k in schema.get("required", []):
        if args.get(k) in (None, ""):
            raise ToolError("missing required argument '%s'" % k)
    for k, v in args.items():
        if k not in props:
            raise ToolError("unknown argument '%s' (allowed: %s)" % (k, ", ".join(sorted(props)) or "none"))
        t = props[k].get("type")
        if v is None:
            continue
        ok = {"string": isinstance(v, str), "boolean": isinstance(v, bool),
              "integer": isinstance(v, int) and not isinstance(v, bool) or (isinstance(v, float) and v.is_integer()),
              "number": isinstance(v, (int, float)) and not isinstance(v, bool)}.get(t, True)
        if not ok:
            raise ToolError("argument '%s' must be a %s" % (k, t))
        if "enum" in props[k] and v not in props[k]["enum"]:
            raise ToolError("argument '%s' must be one of %s" % (k, ", ".join(props[k]["enum"])))


def carried_groups(snapshot):
    inv = (snapshot or {}).get("inventory") or {}
    groups = list(inv.get("items") or [])
    for b in inv.get("bags") or []:
        groups.extend(b.get("items") or [])
    return groups


class QuartermasterMCP(object):
    def __init__(self, bridge, qm, verbose=False):
        self.bridge = bridge
        self.qm = qm
        self.verbose = verbose
        self.protocol_version = PROTOCOL_VERSION

    # --- JSON-RPC ---------------------------------------------------------------
    def handle(self, msg):
        if isinstance(msg, list):
            if not msg:
                return self._error(None, INVALID_REQUEST, "empty batch")
            out = [r for r in (self.handle(m) for m in msg) if r is not None]
            return out or None
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return self._error(msg.get("id") if isinstance(msg, dict) else None, INVALID_REQUEST,
                               "expected a JSON-RPC 2.0 message")
        if "method" not in msg:
            return None
        method = msg["method"]
        params = msg.get("params") or {}
        has_id = "id" in msg and msg["id"] is not None
        try:
            result = self.dispatch(method, params)
        except JsonRpcError as e:
            return self._error(msg.get("id"), e.code, e.message, e.data) if has_id else None
        except Exception as e:  # never let a bug kill the loop
            log("internal error in %s: %r" % (method, e))
            return self._error(msg.get("id"), INTERNAL_ERROR, "internal error: %s" % e) if has_id else None
        if not has_id:
            return None
        return {"jsonrpc": "2.0", "id": msg["id"], "result": result}

    @staticmethod
    def _error(id_, code, message, data=None):
        err = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": id_, "error": err}

    def dispatch(self, method, params):
        if method == "initialize":
            requested = str(params.get("protocolVersion") or "")
            self.protocol_version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
            return {"protocolVersion": self.protocol_version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": VERSION, "title": "Zomboid Quartermaster"},
                    "instructions": INSTRUCTIONS}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [dict(t) for t in TOOLS]}
        if method == "tools/call":
            return self.call_tool(params)
        if method == "resources/list":
            return {"resources": []}
        if method == "resources/templates/list":
            return {"resourceTemplates": []}
        if method == "prompts/list":
            return {"prompts": []}
        if method == "logging/setLevel":
            return {}
        if method.startswith("notifications/"):
            return None
        raise JsonRpcError(METHOD_NOT_FOUND, "method not found: %s" % method)

    # --- tools ------------------------------------------------------------------
    def call_tool(self, params):
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(name, str) or name not in ALLOWED:
            # The fair-play gate: only the fixed Quartermaster tools exist; nothing is passed through to the game.
            return _tool_error("tool %r is not available in Zomboid Quartermaster (fair-play: read-only tools only; "
                               "available: %s)" % (name, ", ".join(sorted(ALLOWED))))
        if not isinstance(args, dict):
            return _tool_error("arguments must be an object")
        try:
            validate_args(BY_NAME[name], args)
            result = getattr(self, "t_" + name)(args)
        except (ToolError, LedgerError, GameError) as e:
            return _tool_error(str(e))
        return {"content": [{"type": "text", "text": json.dumps(result, indent=1, ensure_ascii=False)}],
                "isError": False}

    def _player_tags(self, loc):
        if not loc:
            return []
        try:
            return [n for n, t in sorted(self.qm.state().tags.items()) if tag_contains(t, loc)]
        except LedgerError:
            return []

    def t_qm_status(self, a):
        out = self.bridge.status_summary()
        out["luaDir"] = self.bridge.transport.lua_dir
        try:
            out["ledger"] = self.qm.summary()
        except LedgerError as e:
            out["ledger"] = {"error": str(e)}
        for p in out.get("players") or []:
            tags = self._player_tags(p)
            if tags:
                p["inTags"] = tags
        return out

    def t_qm_player(self, a):
        snap = self.bridge.call("player_snapshot", {"player": a.get("player"), "full": bool(a.get("full"))})
        if isinstance(snap, dict):
            tags = self._player_tags(snap.get("location"))
            if tags:
                snap.setdefault("location", {})["inTags"] = tags
        return snap

    def t_qm_loot(self, a):
        loot = self.bridge.call("loot_panel", {"player": a.get("player")})
        if not isinstance(loot, dict):
            raise ToolError("unexpected loot_panel result")
        if not loot.get("open"):
            loot["hint"] = "The loot panel is closed or collapsed: ask the player to open/select a container."
        try:
            return self.qm.annotate_loot(loot)
        except LedgerError as e:
            loot["ledgerError"] = str(e)
            return loot

    def t_qm_find(self, a):
        inc = a.get("include_bases")
        return self.qm.find(a["query"], tag=a.get("tag"), radius=a.get("radius"), limit=a.get("limit") or 25,
                            player=a.get("player"), include_bases=True if inc is None else inc)

    def t_qm_stock(self, a):
        return self.qm.stock(tag=a.get("tag") or "bases", query=a.get("query"), category=a.get("category"),
                             limit=a.get("limit") or 200)

    def t_qm_containers(self, a):
        if a.get("key"):
            return self.qm.container(a["key"])
        return self.qm.container_list(tag=a.get("tag"), query=a.get("query"), near_player=bool(a.get("near_player")),
                                      player=a.get("player"), radius=a.get("radius"), limit=a.get("limit") or 50)

    def t_qm_ledger_summary(self, a):
        return self.qm.summary()

    def t_qm_forget(self, a):
        return self.qm.forget(key=a.get("key"), everything=bool(a.get("all")))

    def t_qm_shopping_list(self, a):
        carried = None
        if self.bridge.is_live():
            try:
                carried = carried_groups(self.bridge.call("player_snapshot", {"player": a.get("player")}))
            except GameError as e:
                log("shopping list without carried counts: %s" % e)
        return self.qm.shopping_view(carried)

    def t_qm_shopping_set(self, a):
        return self.qm.shopping_set(a.get("action"), a.get("item"), a.get("want"), a.get("note"), a.get("priority"))

    def t_qm_tags(self, a):
        return self.qm.tags_view()

    def t_qm_tag_set(self, a):
        return self.qm.tag_set(a["name"], kind=a.get("kind") or "base", x=a.get("x"), y=a.get("y"), z=a.get("z"),
                               radius=a.get("radius"), x2=a.get("x2"), y2=a.get("y2"), note=a.get("note"),
                               player=a.get("player"))

    def t_qm_tag_remove(self, a):
        return self.qm.tag_remove(a["name"])

    def t_qm_callout(self, a):
        kind = a["kind"]
        r, g, b = COLORS.get(a.get("color") or ("green" if kind == "halo" else "yellow"))
        args = {"kind": kind, "r": r, "g": g, "b": b, "player": a.get("player")}
        if a.get("text"):
            args["text"] = a["text"]
        if a.get("seconds") is not None:
            args["seconds"] = a["seconds"]
        if kind == "marker":
            x, y, z = a.get("x"), a.get("y"), a.get("z")
            if a.get("tag"):
                t = self.qm.state().tags.get(a["tag"])
                if not t:
                    raise ToolError("unknown tag %r" % a["tag"])
                if t.get("x2") is not None:
                    x, y = (t["x"] + t["x2"]) // 2, (t["y"] + t["y2"]) // 2
                else:
                    x, y = t["x"], t["y"]
                z = t.get("z", 0) if z is None else z
            elif a.get("key"):
                c = self.qm.container(a["key"])
                x, y, z = c.get("x"), c.get("y"), c.get("z") if z is None else z
            if x is None or y is None:
                raise ToolError("marker needs x,y, a tag or a container key")
            args.update({"x": int(x), "y": int(y), "z": int(z or 0)})
        elif not a.get("text"):
            raise ToolError("halo needs text")
        return self.bridge.call("callout", {k: v for k, v in args.items() if v is not None})

    def t_qm_clear_callouts(self, a):
        return self.bridge.call("clear_callouts", {"player": a.get("player")} if a.get("player") else {})

    def t_qm_saves(self, a):
        if a.get("use") is not None:
            self.qm.use_save(a["use"])
        return self.qm.list_saves()


def _tool_error(msg):
    return {"content": [{"type": "text", "text": msg}], "isError": True}


def serve_stdio(server):
    out_lock = threading.Lock()
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer

    def send(obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n"
        with out_lock:
            stdout.write(data)
            stdout.flush()

    def work(msg):
        resp = server.handle(msg)
        if resp is not None:
            send(resp)

    log("stdio server ready (%s)" % server.bridge.transport.describe())
    workers = []
    while True:
        line = stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line.decode("utf-8"))
        except ValueError as e:
            send(QuartermasterMCP._error(None, PARSE_ERROR, "parse error: %s" % e))
            continue
        if isinstance(msg, dict) and msg.get("method") == "tools/call":
            t = threading.Thread(target=work, args=(msg,), daemon=True)
            t.start()
            workers = [w for w in workers if w.is_alive()] + [t]
        else:
            work(msg)
    # stdin closed: answer the calls still in flight before exiting
    deadline = time.time() + server.bridge.timeout_s + 5
    for t in workers:
        t.join(max(0.0, deadline - time.time()))


def load_env_file(path):
    """KEY=VALUE lines (comments with #) into os.environ, without overriding variables already set."""
    with open(os.path.expanduser(path), "r") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def build_parser():
    p = argparse.ArgumentParser(description="Zomboid Quartermaster MCP server (stdio).")
    p.add_argument("--lua-dir", help="the game's Zomboid/Lua dir (default: $ZQM_LUA_DIR, $ZOMBOID_LUA_DIR, ~/Zomboid/Lua)")
    p.add_argument("--save", help="pin a save id instead of following the game (also $ZQM_SAVE)")
    p.add_argument("--env-file", help="load KEY=VALUE settings (e.g. ZQM_LUA_DIR) from a local file")
    p.add_argument("--timeout", type=float, default=10.0, help="seconds to wait for the game per request")
    p.add_argument("--check", action="store_true", help="print a self-test report and exit")
    p.add_argument("--list-tools", action="store_true", help="print the tool list and exit")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def make_server(args):
    lua_dir = os.path.expanduser(args.lua_dir) if args.lua_dir else default_lua_dir()
    bridge = GameBridge(LocalTransport(lua_dir), timeout_s=args.timeout)
    qm = Quartermaster(lua_dir, save_override=args.save or os.environ.get("ZQM_SAVE") or None)
    return QuartermasterMCP(bridge, qm, verbose=args.verbose)


def run_check(server):
    lua_dir = server.bridge.transport.lua_dir
    report = {"version": VERSION, "python": sys.version.split()[0], "luaDir": lua_dir,
              "luaDirExists": os.path.isdir(lua_dir), "tools": len(TOOLS)}
    report["game"] = server.bridge.status_summary()
    try:
        report["saves"] = server.qm.list_saves()
        report["ledger"] = server.qm.summary()
    except LedgerError as e:
        report["ledger"] = {"error": str(e)}
    # protocol self-test: initialize + tools/list + the fair-play gate
    init = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    listed = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    gate = server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                          "params": {"name": "run_lua_server", "arguments": {"code": "return 1"}}})
    report["selfTest"] = {
        "initialize": bool(init and init.get("result", {}).get("serverInfo")),
        "toolsListed": len(listed["result"]["tools"]) if listed and "result" in listed else 0,
        "fairPlayGate": bool(gate and gate.get("result", {}).get("isError")),
    }
    print(json.dumps(report, indent=1, ensure_ascii=False))
    ok = report["luaDirExists"] and all(report["selfTest"].values())
    if not report["luaDirExists"]:
        print("\nLua dir not found: start Project Zomboid once, or pass --lua-dir / set ZQM_LUA_DIR.", file=sys.stderr)
    return 0 if ok else 1


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.env_file:
        load_env_file(args.env_file)
    server = make_server(args)
    if args.list_tools:
        for t in TOOLS:
            print("%-20s %s" % (t["name"], t["description"]))
        return 0
    if args.check:
        return run_check(server)
    serve_stdio(server)
    return 0


if __name__ == "__main__":
    sys.exit(main())
