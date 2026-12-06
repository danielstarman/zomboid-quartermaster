"""Quartermaster ledger: what the player has seen, per save. Python 3 stdlib only.

Inputs (written by the game mod into the Lua cache dir):
  zqm_saves.json        {active, saves: {saveId: {first, last, world, mode}}}
  zqm_obs_<saveId>.log  one JSON object per line: a snapshot of one container the player looked at
                        {key, kind, ctype, x, y, z, room, building, zone, items: [...], t, wh, user, ...}
Owned by this module (never written by the game):
  zqm_qm_<saveId>.json  {shopping: [...], tags: {...}, forgotten: {key: t}}

The latest snapshot per container key wins. Nothing here can see a container the player has not opened.
"""
import json
import math
import os
import re
import tempfile
import threading
import time

OBS_FILE = "zqm_obs_{save}.log"
STATE_FILE = "zqm_qm_{save}.json"
SAVES_FILE = "zqm_saves.json"
STATUS_FILE = "zqm_status.json"
TAG_KINDS = ("base", "stash", "building", "poi", "area")
STOCK_KINDS = ("base", "stash")           # tags whose containers count as "stock at base"
DEFAULT_RADIUS = 30
COORD_FIELDS = ("x", "y", "z")
LOCATION_FIELDS = ("room", "building", "zone")
VEHICLE_FIELDS = ("vehicle", "part")


class LedgerError(Exception):
    pass


def _read_json(path):
    try:
        with open(path, "rb") as f:
            v = json.loads(f.read().decode("utf-8", "replace") or "null")
        return v
    except (IOError, OSError, ValueError):
        return None


def _write_json(path, obj):
    d = os.path.dirname(path)
    if not os.path.isdir(d):
        raise LedgerError("directory does not exist: %s" % d)
    fd, tmp = tempfile.mkstemp(prefix=".zqm_", dir=d)
    with os.fdopen(fd, "wb") as f:
        f.write((json.dumps(obj, indent=1, sort_keys=True) + "\n").encode("utf-8"))
    os.replace(tmp, path)


_FULL_TYPE = re.compile(r"[A-Za-z][\w-]*\.[\w-]+")
_AMMO_CATEGORIES = {"ammo", "ammunition", "wepammo", "wepammomag"}
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_WORDS = re.compile(r"[^\W\d_]+|\d+")
_VOLUME = re.compile(r"(?:\d+|(?=[ivx])x{0,3}(?:ix|iv|v?i{0,3}))")


def _words(text):
    return _WORDS.findall(_CAMEL_BOUNDARY.sub(" ", text).casefold())


def tokens(query):
    q = str(query or "").strip()
    return [q.casefold()] if _FULL_TYPE.fullmatch(q) else _words(q)


def _plural(word):
    if len(word) < 3 or _VOLUME.fullmatch(word):
        return None
    if word.endswith("y") and word[-2] not in "aeiou":
        return word[:-1] + "ies"
    return word + ("es" if word.endswith(("ch", "sh", "s", "x", "z")) else "s")


def item_matches(item, toks):
    ft = str(item.get("ft") or "")
    if len(toks) == 1 and _FULL_TYPE.fullmatch(toks[0]):
        return ft.casefold() == toks[0]
    cat = str(item.get("cat") or "")
    words = set(_words(" ".join((str(item.get("name") or ""), cat, str(item.get("fluid") or "")))))
    # A broad gun name shouldn't match ammunition solely through its internal ID (e.g. ShotgunShells).
    if len(toks) != 1 or cat.casefold() not in _AMMO_CATEGORIES:
        words.update(_words(ft))
    plurals = {_plural(w) for w in words}
    return all(t in words or t in plurals or _plural(t) in words for t in toks)


def entry_matches(entry, item):
    """Does a shopping list entry match an item group? Exact fullType when the entry looks like one, else words."""
    toks = tokens(entry.get("item"))
    return bool(toks) and item_matches(item, toks)


def item_key(it):
    """Identity of "the same item": fullType plus display name (VHS tapes, CDs and titled books share a fullType)."""
    return (it.get("ft"), it.get("name") or it.get("ft"))


def _bag_parent(rec):
    parent = rec.get("inside")
    if rec.get("kind") == "bag" and isinstance(parent, str) and parent != rec["key"]:
        return parent
    return None


def _copy_fields(dst, src, fields):
    for field in fields:
        if field in src:
            dst[field] = src[field]
        else:
            dst.pop(field, None)


def dist(ax, ay, bx, by):
    try:
        return math.hypot(float(ax) - float(bx), float(ay) - float(by))
    except (TypeError, ValueError):
        return None


def tag_contains(tag, rec):
    x, y = rec.get("x"), rec.get("y")
    if x is None or y is None:
        return False
    if tag.get("x2") is not None and tag.get("y2") is not None:
        x1, x2 = sorted((tag["x"], tag["x2"]))
        y1, y2 = sorted((tag["y"], tag["y2"]))
        return x1 <= x <= x2 and y1 <= y <= y2
    d = dist(x, y, tag.get("x"), tag.get("y"))
    return d is not None and d <= float(tag.get("radius") or DEFAULT_RADIUS)


class Ledger(object):
    """Folded view of one save's observation log (incremental: only new bytes are parsed on refresh)."""

    def __init__(self, lua_dir, save_id):
        self.lua_dir = lua_dir
        self.save_id = save_id
        self.path = os.path.join(lua_dir, OBS_FILE.format(save=save_id))
        self.containers = {}
        self._bags_inside = {}               # parent key -> known direct child bag keys
        self.offset = 0
        self.records = 0
        self.bad_lines = 0
        self.last_t = None
        self.last_wh = None

    def _store_container(self, rec):
        key = rec["key"]
        previous = self.containers.get(key)
        old_parent = _bag_parent(previous) if previous else None
        parent = _bag_parent(rec)
        if old_parent is not None and old_parent != parent:
            siblings = self._bags_inside[old_parent]
            siblings.remove(key)
            if not siblings:
                del self._bags_inside[old_parent]
        if parent is not None:
            self._bags_inside.setdefault(parent, set()).add(key)
        self.containers[key] = rec

    def _prune_missing_bags(self, rec):
        key = rec["key"]
        children = self._bags_inside.get(key)
        if not children:
            return
        if "bagKeys" in rec:
            present = rec["bagKeys"]
            if not isinstance(present, list) or not all(isinstance(bag, str) for bag in present):
                return
            missing = children.difference(present)
        else:
            items = rec["items"]
            present_types = {it["ft"] for it in items if isinstance(it, dict) and isinstance(it.get("ft"), str)}
            missing = {bag for bag in children if isinstance(self.containers[bag].get("bag"), str)
                       and self.containers[bag]["bag"] not in present_types}
        children.difference_update(missing)
        if not children:
            del self._bags_inside[key]
        # A bag no longer in this container takes all its nested bags out of the ledger too.
        while missing:
            bag = missing.pop()
            self.containers.pop(bag, None)
            missing.update(self._bags_inside.pop(bag, ()))

    def _relocate_contents(self, rec):
        coords = COORD_FIELDS if all(rec.get(k) is not None for k in COORD_FIELDS) else ()
        vehicle = rec.get("vehicle")
        if vehicle is not None and coords:
            for other in self.containers.values():
                if other is not rec and other.get("vehicle") == vehicle:
                    _copy_fields(other, rec, coords + LOCATION_FIELDS)

        key = rec["key"]
        pending = list(self._bags_inside.get(key, ()))
        visited = {key}
        while pending:
            child = pending.pop()
            if child in visited:
                continue
            visited.add(child)
            _copy_fields(self.containers[child], rec, coords + LOCATION_FIELDS + VEHICLE_FIELDS)
            pending.extend(self._bags_inside.get(child, ()))

    def refresh(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return 0
        if size < self.offset:                 # truncated / replaced: start over
            self.containers, self.offset, self.records = {}, 0, 0
            self._bags_inside.clear()
        if size == self.offset:
            return 0
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            data = f.read(size - self.offset)
        end = data.rfind(b"\n")
        if end < 0:
            return 0                           # partial line: wait for the game to finish it
        data = data[:end + 1]
        self.offset += len(data)
        n = 0
        for line in data.split(b"\n"):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                self.bad_lines += 1
                continue
            if not isinstance(rec, dict) or not isinstance(rec.get("key"), str):
                self.bad_lines += 1
                continue
            if isinstance(rec.get("items"), list):
                self._prune_missing_bags(rec)
            else:
                rec["items"] = []
            self.records += 1
            n += 1
            self.last_t = rec.get("t", self.last_t)
            self.last_wh = rec.get("wh", self.last_wh)
            if rec.get("kind") == "floor" and not rec["items"]:
                self.containers.pop(rec["key"], None)   # floor squares only matter while something lies there
            else:
                self._store_container(rec)
                self._relocate_contents(rec)
        return n


class QMState(object):
    """Per-save shopping list, tags and forgotten containers (owned by the MCP)."""

    def __init__(self, lua_dir, save_id):
        self.path = os.path.join(lua_dir, STATE_FILE.format(save=save_id))
        doc = _read_json(self.path)
        if not isinstance(doc, dict):
            doc = {}
        self.shopping = doc.get("shopping") if isinstance(doc.get("shopping"), list) else []
        self.tags = doc.get("tags") if isinstance(doc.get("tags"), dict) else {}
        self.forgotten = doc.get("forgotten") if isinstance(doc.get("forgotten"), dict) else {}

    def save(self):
        _write_json(self.path, {"version": 1, "shopping": self.shopping, "tags": self.tags, "forgotten": self.forgotten})


def _num(v, name, required=False, integer=False):
    if v is None or v == "":
        if required:
            raise LedgerError("%s is required" % name)
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise LedgerError("%s must be a number" % name)
    return int(math.floor(f)) if integer else f


class Quartermaster(object):
    """Ledger + state for the active save, plus every query the MCP tools need."""

    def __init__(self, lua_dir, save_override=None):
        self.lua_dir = lua_dir
        self.save_override = save_override
        self.lock = threading.RLock()
        self._ledgers = {}
        self._states = {}

    # --- saves ------------------------------------------------------------------
    def saves_doc(self):
        doc = _read_json(os.path.join(self.lua_dir, SAVES_FILE))
        return doc if isinstance(doc, dict) else {}

    def status_doc(self):
        doc = _read_json(os.path.join(self.lua_dir, STATUS_FILE))
        return doc if isinstance(doc, dict) else {}

    def save_id(self, required=True):
        sid = self.save_override or self.status_doc().get("saveId") or self.saves_doc().get("active")
        if not sid and required:
            raise LedgerError("no Quartermaster save known yet: load a save with the ZomboidQuartermaster mod enabled "
                              "(the mod writes zqm_saves.json into %s)" % self.lua_dir)
        if sid and not all(c.isalnum() or c in "-_" for c in str(sid)):
            raise LedgerError("bad save id %r" % sid)
        return sid

    def use_save(self, sid):
        if sid in (None, "", "auto"):
            self.save_override = None
            return self.save_id(required=False)
        saves = self.saves_doc().get("saves") or {}
        if sid not in saves and not os.path.exists(os.path.join(self.lua_dir, OBS_FILE.format(save=sid))):
            raise LedgerError("unknown save id %r (see qm_saves)" % sid)
        self.save_override = sid
        return sid

    def list_saves(self):
        doc = self.saves_doc()
        active = self.save_id(required=False)
        out = []
        for sid, info in sorted((doc.get("saves") or {}).items(), key=lambda kv: -float((kv[1] or {}).get("last") or 0)):
            info = info if isinstance(info, dict) else {}
            led = self.ledger(sid)
            out.append({"saveId": sid, "active": sid == active, "world": info.get("world"), "mode": info.get("mode"),
                        "firstSeen": _iso(info.get("first")), "lastSeen": _iso(info.get("last")),
                        "containers": len(led.containers)})
        return {"active": active, "override": self.save_override, "saves": out}

    def ledger(self, sid=None):
        with self.lock:
            sid = sid or self.save_id()
            led = self._ledgers.get(sid)
            if led is None:
                led = self._ledgers[sid] = Ledger(self.lua_dir, sid)
            led.refresh()
            return led

    def state(self, sid=None):
        with self.lock:
            sid = sid or self.save_id()
            st = self._states.get(sid)
            if st is None:
                st = self._states[sid] = QMState(self.lua_dir, sid)
            return st

    # --- helpers -----------------------------------------------------------------
    def containers(self):
        led, st = self.ledger(), self.state()
        out = []
        for key, rec in led.containers.items():
            ft = st.forgotten.get(key)
            if ft is not None and float(rec.get("t") or 0) <= float(ft):
                continue
            out.append(rec)
        return out

    def player_pos(self, player=None):
        players = self.status_doc().get("players") or []
        for p in players:
            if not player or str(p.get("user", "")).lower() == str(player).lower() or \
                    str(p.get("name", "")).lower() == str(player).lower():
                return p
        return None

    def now_wh(self):
        st = self.status_doc()
        return st.get("worldHours") if st.get("worldHours") is not None else self.ledger().last_wh

    def tags_for(self, rec, kinds=None):
        out = []
        for name, tag in sorted(self.state().tags.items()):
            if kinds and tag.get("kind") not in kinds:
                continue
            if tag_contains(tag, rec):
                out.append(name)
        return out

    def where(self, rec, origin=None):
        w = {"key": rec.get("key"), "kind": rec.get("kind"), "type": rec.get("ctype"),
             "x": rec.get("x"), "y": rec.get("y"), "z": rec.get("z")}
        for k in ("room", "building", "zone", "vscript", "part", "name", "bag", "inside"):
            if rec.get(k) not in (None, ""):
                w[k] = rec[k]
        tags = self.tags_for(rec)
        if tags:
            w["tags"] = tags
        w["seen"] = _iso(rec.get("t"))
        wh = self.now_wh()
        if wh is not None and rec.get("wh") is not None:
            w["gameHoursAgo"] = round(max(0.0, float(wh) - float(rec["wh"])), 1)
        if origin:
            d = dist(rec.get("x"), rec.get("y"), origin.get("x"), origin.get("y"))
            if d is not None:
                w["distance"] = round(d)
        return w

    def _scope(self, tag=None, near=None, radius=None):
        """Containers filtered by tag name ('bases' = every base/stash tag) and/or distance from a point."""
        recs = self.containers()
        if tag:
            st = self.state()
            if tag in ("bases", "base", "*"):
                if not any(t.get("kind") in STOCK_KINDS for t in st.tags.values()):
                    raise LedgerError("no base/stash tags yet: create one with qm_tag_set")
                recs = [r for r in recs if self.tags_for(r, STOCK_KINDS)]
            else:
                t = st.tags.get(tag)
                if t is None:
                    raise LedgerError("unknown tag %r (known: %s)" % (tag, ", ".join(sorted(st.tags)) or "none"))
                recs = [r for r in recs if tag_contains(t, r)]
        if near and radius:
            recs = [r for r in recs if (dist(r.get("x"), r.get("y"), near.get("x"), near.get("y")) or 0) <= radius]
        return recs

    def base_counts(self):
        """item_key -> count over containers inside base/stash tags."""
        return {k: v["n"] for k, v in self.base_index().items()}

    def base_index(self):
        """item_key -> {ft, name, n} over containers inside base/stash tags."""
        out = {}
        for r in self.containers():
            if not self.tags_for(r, STOCK_KINDS):
                continue
            for it in r.get("items") or []:
                e = out.setdefault(item_key(it), {"ft": it.get("ft"), "name": it.get("name"), "n": 0})
                e["n"] += int(it.get("n") or 0)
        return out

    # --- queries -----------------------------------------------------------------
    def find(self, query, tag=None, near_player=True, player=None, radius=None, limit=25, include_bases=True):
        toks = tokens(query)
        if not toks:
            raise LedgerError("query is required (an exact fullType or whole words)")
        origin = self.player_pos(player) if near_player else None
        hits, totals = [], {}
        for r in self._scope(tag, origin, radius):
            if not include_bases and self.tags_for(r, STOCK_KINDS):
                continue
            seen_here = set()
            for it in r.get("items") or []:
                if item_matches(it, toks):
                    hits.append((r, it))
                    key = item_key(it)
                    t = totals.setdefault(key, {"ft": it.get("ft"), "name": it.get("name"), "n": 0, "places": 0})
                    t["n"] += int(it.get("n") or 0)
                    if key not in seen_here:
                        t["places"] += 1
                        seen_here.add(key)
        rows = []
        for r, it in hits:
            row = _item_out(it)
            row["where"] = self.where(r, origin)
            rows.append(row)

        def sort_key(row):
            d = row["where"].get("distance")
            return (0 if d is not None else 1, d if d is not None else 0, -int(row.get("n") or 0))
        rows.sort(key=sort_key)
        return {"query": query, "saveId": self.save_id(), "origin": _pos(origin),
                "totals": sorted(totals.values(), key=lambda t: -t["n"]), "matches": len(rows),
                "results": rows[:max(1, int(limit or 25))], "truncated": len(rows) > int(limit or 25),
                "note": "Only containers you have opened are known; counts are as of when you last looked."}

    def stock(self, tag="bases", query=None, category=None, limit=200):
        recs = self._scope(tag or "bases")
        toks = tokens(query)
        agg = {}
        for r in recs:
            seen_here = set()
            for it in r.get("items") or []:
                if toks and not item_matches(it, toks):
                    continue
                if category and str(category).lower() not in str(it.get("cat") or "").lower():
                    continue
                key = item_key(it) + (it.get("fluid"),)         # each tape title; full and empty gas cans apart
                a = agg.get(key)
                if a is None:
                    a = agg[key] = {"ft": it.get("ft"), "name": it.get("name"), "cat": it.get("cat"),
                                    "n": 0, "containers": 0}
                    if it.get("fluid"):
                        a["fluid"] = it["fluid"]
                a["n"] += int(it.get("n") or 0)
                if key not in seen_here:
                    a["containers"] += 1
                    seen_here.add(key)
                if it.get("uses") is not None:
                    a["uses"] = a.get("uses", 0) + it["uses"]
                for k in ("fluidAmt", "fluidCap"):
                    if it.get(k) is not None:
                        a[k] = round(a.get(k, 0) + float(it[k]), 2)
                if it.get("tainted"):
                    a["tainted"] = a.get("tainted", 0) + int(it["tainted"])
                for k in ("rotten", "stale", "frozen"):
                    if it.get(k):
                        a[k] = a.get(k, 0) + int(it[k])
        rows = sorted(agg.values(), key=lambda a: (-a["n"], a["ft"] or "", str(a.get("name") or ""),
                                                   a.get("fluid") or ""))
        limit = max(1, int(limit or 200))
        return {"scope": tag or "bases", "saveId": self.save_id(), "containers": len(recs), "distinctItems": len(rows),
                "totalItems": sum(a["n"] for a in rows), "items": rows[:limit], "truncated": len(rows) > limit}

    def container_list(self, tag=None, query=None, near_player=False, player=None, radius=None, limit=50):
        origin = self.player_pos(player) if (near_player or radius) else None
        toks = tokens(query)
        rows = []
        for r in self._scope(tag, origin, radius):
            items = r.get("items") or []
            if toks and not any(item_matches(it, toks) for it in items):
                continue
            w = self.where(r, origin)
            w["items"] = sum(int(it.get("n") or 0) for it in items)
            w["distinct"] = len(items)
            w["top"] = [{"name": it.get("name"), "n": it.get("n")} for it in items[:5]]
            rows.append(w)
        rows.sort(key=lambda w: (w.get("distance") if w.get("distance") is not None else 1e9, -w["items"]))
        limit = max(1, int(limit or 50))
        return {"saveId": self.save_id(), "count": len(rows), "containers": rows[:limit], "truncated": len(rows) > limit}

    def container(self, key):
        led = self.ledger()
        rec = led.containers.get(key)
        if rec is None:
            raise LedgerError("no container %r in the ledger" % key)
        out = self.where(rec, self.player_pos())
        out["items"] = [_item_out(it) for it in rec.get("items") or []]
        return out

    def summary(self):
        led = self.ledger()
        recs = self.containers()
        by_kind, by_tag = {}, {}
        items = 0
        for r in recs:
            by_kind[r.get("kind")] = by_kind.get(r.get("kind"), 0) + 1
            n = sum(int(it.get("n") or 0) for it in r.get("items") or [])
            items += n
            for t in self.tags_for(r):
                e = by_tag.setdefault(t, {"containers": 0, "items": 0})
                e["containers"] += 1
                e["items"] += n
        st = self.state()
        return {"saveId": self.save_id(), "containers": len(recs), "items": items, "byKind": by_kind, "byTag": by_tag,
                "records": led.records, "lastObservation": _iso(led.last_t), "shoppingEntries": len(st.shopping),
                "tags": len(st.tags), "forgotten": len(st.forgotten), "ledgerFile": os.path.basename(led.path)}

    def forget(self, key=None, everything=False):
        with self.lock:
            st, led = self.state(), self.ledger()
            now = time.time()
            if everything:
                keys = list(led.containers)
            elif key:
                if key not in led.containers:
                    raise LedgerError("no container %r in the ledger" % key)
                keys = [key]
            else:
                raise LedgerError("give key (see qm_containers) or all=true")
            for k in keys:
                st.forgotten[k] = max(now, float(led.containers[k].get("t") or 0))
            st.save()
            return {"forgotten": len(keys)}

    # --- shopping list -----------------------------------------------------------
    def shopping_view(self, carried=None):
        st = self.state()
        recs = [(r, bool(self.tags_for(r, STOCK_KINDS))) for r in self.containers()]
        origin = self.player_pos()
        out = []
        for e in st.shopping:
            have_base, have_carried, elsewhere = 0, 0, []
            if carried:
                for g in carried:
                    if entry_matches(e, g):
                        have_carried += int(g.get("n") or 0)
            for r, at_base in recs:
                n = sum(int(it.get("n") or 0) for it in r.get("items") or [] if entry_matches(e, it))
                if at_base:
                    have_base += n
                elif n:
                    w = self.where(r, origin)
                    w["n"] = n
                    elsewhere.append(w)
            elsewhere.sort(key=lambda w: w.get("distance") if w.get("distance") is not None else 1e9)
            row = dict(e)
            row["atBases"] = have_base
            if carried is not None:
                row["carried"] = have_carried
            want = e.get("want")
            if want:
                row["missing"] = max(0, int(want) - have_base - have_carried)
                row["done"] = row["missing"] == 0
            row["seenElsewhere"] = elsewhere[:5]
            out.append(row)
        return {"saveId": self.save_id(), "entries": out, "carriedKnown": carried is not None}

    def shopping_set(self, action, item=None, want=None, note=None, priority=None):
        with self.lock:
            st = self.state()
            action = (action or "add").lower()
            if action == "clear":
                n = len(st.shopping)
                st.shopping = []
                st.save()
                return {"cleared": n}
            item = str(item or "").strip()
            if not item:
                raise LedgerError("item is required (a fullType like Base.Nails or words like 'nails')")
            idx = next((i for i, e in enumerate(st.shopping) if str(e.get("item", "")).lower() == item.lower()), None)
            if action == "remove":
                if idx is None:
                    raise LedgerError("%r is not on the shopping list" % item)
                st.shopping.pop(idx)
                st.save()
                return {"removed": item, "entries": len(st.shopping)}
            if action not in ("add", "update", "set"):
                raise LedgerError("action must be add, update, remove or clear")
            entry = st.shopping[idx] if idx is not None else {"item": item, "added": _iso(time.time())}
            if want is not None:
                w = _num(want, "want", integer=True)
                if w is not None and w <= 0:
                    entry.pop("want", None)
                elif w is not None:
                    entry["want"] = w
            if note is not None:
                if note == "":
                    entry.pop("note", None)
                else:
                    entry["note"] = str(note)[:300]
            if priority is not None:
                if priority not in ("high", "normal", "low"):
                    raise LedgerError("priority must be high, normal or low")
                entry["priority"] = priority
            if idx is None:
                st.shopping.append(entry)
            st.save()
            return {"entry": entry, "entries": len(st.shopping)}

    # --- tags --------------------------------------------------------------------
    def tag_set(self, name, kind="base", x=None, y=None, z=None, radius=None, x2=None, y2=None, note=None, player=None):
        with self.lock:
            name = str(name or "").strip()
            if not name or len(name) > 60:
                raise LedgerError("name is required (max 60 characters)")
            if name in ("bases", "base", "*"):
                raise LedgerError("'%s' is reserved (it means every base/stash tag)" % name)
            kind = kind or "base"
            if kind not in TAG_KINDS:
                raise LedgerError("kind must be one of %s" % ", ".join(TAG_KINDS))
            st = self.state()
            old = st.tags.get(name) or {}
            x, y, z = _num(x, "x", integer=True), _num(y, "y", integer=True), _num(z, "z", integer=True)
            if x is None or y is None:
                if old.get("x") is not None and x is None and y is None:
                    x, y, z = old.get("x"), old.get("y"), old.get("z") if z is None else z
                else:
                    p = self.player_pos(player)
                    if not p:
                        raise LedgerError("x and y are required when the game is not running (default: your position)")
                    x, y = p.get("x"), p.get("y")
                    z = p.get("z") if z is None else z
            tag = {"kind": kind, "x": x, "y": y, "z": z or 0}
            x2, y2 = _num(x2, "x2", integer=True), _num(y2, "y2", integer=True)
            if (x2 is None) != (y2 is None):
                raise LedgerError("give both x2 and y2 for a rectangle")
            if x2 is not None:
                tag["x2"], tag["y2"] = x2, y2
            else:
                r = _num(radius, "radius")
                tag["radius"] = r if r is not None else old.get("radius", DEFAULT_RADIUS)
                if tag["radius"] <= 0 or tag["radius"] > 500:
                    raise LedgerError("radius must be between 0 and 500 tiles")
            n = note if note is not None else old.get("note")
            if n:
                tag["note"] = str(n)[:300]
            tag["updated"] = _iso(time.time())
            st.tags[name] = tag
            st.save()
            inside = [r for r in self.containers() if tag_contains(tag, r)]
            return {"tag": name, "def": tag, "containersInside": len(inside)}

    def tag_remove(self, name):
        with self.lock:
            st = self.state()
            if name not in st.tags:
                raise LedgerError("unknown tag %r" % name)
            del st.tags[name]
            st.save()
            return {"removed": name, "tags": len(st.tags)}

    def tags_view(self):
        st = self.state()
        recs = self.containers()
        origin = self.player_pos()
        out = []
        for name, tag in sorted(st.tags.items()):
            inside = [r for r in recs if tag_contains(tag, r)]
            row = dict(tag)
            row["name"] = name
            row["containers"] = len(inside)
            row["items"] = sum(int(it.get("n") or 0) for r in inside for it in r.get("items") or [])
            if origin:
                d = dist(tag.get("x"), tag.get("y"), origin.get("x"), origin.get("y"))
                if d is not None:
                    row["distance"] = round(d)
            out.append(row)
        return {"saveId": self.save_id(), "tags": out}

    # --- live loot cross-reference -----------------------------------------------
    def annotate_loot(self, loot):
        """Add shopping-list matches, base stock and hints to a loot_panel result (in place) and return it."""
        st = self.state()
        base = self.base_counts()
        for c in loot.get("containers") or []:
            tags = self.tags_for(c)
            if tags:
                c["tags"] = tags
            for it in c.get("items") or []:
                it["atBases"] = base.get(item_key(it), 0)
                wanted = [e for e in st.shopping if entry_matches(e, it)]
                hints = []
                if wanted:
                    it["wanted"] = [{"item": e.get("item"), "want": e.get("want"), "note": e.get("note"),
                                     "priority": e.get("priority")} for e in wanted]
                    short = [e for e in wanted if not e.get("want") or
                             int(e["want"]) > it["atBases"] + int(it.get("carried") or 0)]
                    hints.append("ON SHOPPING LIST" if short else "on shopping list (target already met)")
                if it.get("read") is False and it.get("skill"):
                    hints.append("unread skill book")
                if it.get("unknownRecipes"):
                    hints.append("teaches %d recipe(s) you don't know" % len(it["unknownRecipes"]))
                elif it.get("teaches") and it.get("read") is not False:
                    hints.append("already known")
                if it.get("read") is True and it.get("skill"):
                    hints.append("already read")
                if it.get("broken"):
                    hints.append("%d broken" % it["broken"])
                if it.get("rotten"):
                    hints.append("%d rotten" % it["rotten"])
                if it.get("stale"):
                    hints.append("%d stale" % it["stale"])
                if it.get("fluid") == "empty":
                    hints.append("empty")
                if it.get("tainted"):
                    hints.append("tainted: boil before drinking")
                if it.get("cond") is not None and it["cond"] < 25:
                    hints.append("poor condition")
                if it["atBases"]:
                    hints.append("%d at base" % it["atBases"])
                if it.get("carried"):
                    hints.append("%d carried" % it["carried"])
                if hints:
                    it["hints"] = hints
        loot["shoppingEntries"] = len(st.shopping)
        return loot


def _item_out(it):
    keep = ("ft", "name", "cat", "n", "cond", "broken", "uses", "usesMax", "rotten", "stale", "frozen", "ammo",
            "skill", "levels", "pages", "teaches", "bag", "fluid", "fluidAmt", "fluidCap", "tainted", "parts")
    return {k: it[k] for k in keep if it.get(k) not in (None, "")}


def _pos(p):
    if not p:
        return None
    return {k: p.get(k) for k in ("user", "x", "y", "z", "room", "building") if p.get(k) is not None}


def _iso(t):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(t)))
    except (TypeError, ValueError, OverflowError, OSError):
        return None
