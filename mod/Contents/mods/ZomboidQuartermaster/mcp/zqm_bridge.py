"""File-protocol client for the Zomboid Quartermaster mod (ZQMBridge.lua). Python 3 stdlib only.

The game and this process talk through files in the game's Lua cache dir (``~/Zomboid/Lua``):
``zqm_req_<n>.json`` (written here), ``zqm_res_<n>.json`` and ``zqm_status.json`` (written by the game).
Same protocol shape as ZomboidMCP's bridge, under its own file names, so both mods can run side by side.
"""
import json
import os
import re
import sys
import tempfile
import threading
import time

STATUS_FILE = "zqm_status.json"
SAVES_FILE = "zqm_saves.json"
REQ_FILE = "zqm_req_{n}.json"
RES_FILE = "zqm_res_{n}.json"
DEFAULT_TIMEOUT_S = 10.0
STALE_AFTER_S = 6.0            # heartbeat older than this: the game is not running (or paused in a menu)
LEFTOVER_MAX_AGE_S = 120.0     # request/response files older than this are removed on resync
MAX_READ = 64 * 1024 * 1024


class GameError(Exception):
    pass


def log(msg):
    sys.stderr.write("[quartermaster] %s\n" % msg)
    sys.stderr.flush()


def default_lua_dir():
    """The game's Lua cache dir: $ZQM_LUA_DIR, $ZOMBOID_LUA_DIR, else ~/Zomboid/Lua."""
    env = os.environ.get("ZQM_LUA_DIR") or os.environ.get("ZOMBOID_LUA_DIR")
    if env:
        return os.path.expanduser(env)
    return os.path.join(os.path.expanduser("~"), "Zomboid", "Lua")


class LocalTransport(object):
    """Reads and writes protocol files in a local directory."""

    kind = "local"

    def __init__(self, lua_dir):
        self.lua_dir = lua_dir

    def describe(self):
        return "local:%s" % self.lua_dir

    def path(self, name):
        return os.path.join(self.lua_dir, name)

    def read(self, name):
        try:
            with open(self.path(name), "rb") as f:
                return f.read(MAX_READ).decode("utf-8", "replace")
        except (IOError, OSError):
            return None

    def write(self, name, text):
        d = self.lua_dir
        if not os.path.isdir(d):
            raise GameError("Lua dir does not exist: %s (has the game been started once with the mod enabled?)" % d)
        fd, tmp = tempfile.mkstemp(prefix=".zqm_", dir=d)
        with os.fdopen(fd, "wb") as f:
            f.write(text.encode("utf-8"))
        os.replace(tmp, self.path(name))

    def remove(self, names):
        for n in names:
            try:
                os.remove(self.path(n))
            except OSError:
                pass

    def read_from(self, name, offset, max_bytes=MAX_READ):
        """Bytes of ``name`` from ``offset``. Returns (data, file_size)."""
        p = self.path(name)
        try:
            size = os.path.getsize(p)
        except OSError:
            return b"", 0
        if offset >= size:
            return b"", size
        with open(p, "rb") as f:
            f.seek(offset)
            return f.read(max_bytes), size

    def roundtrip(self, n, req_text, timeout_s):
        self.write(REQ_FILE.format(n=n), req_text)
        deadline = time.time() + timeout_s
        res = RES_FILE.format(n=n)
        while True:
            text = self.read(res)
            if text and text.endswith("\n"):
                return text, self.read(STATUS_FILE)
            if time.time() >= deadline:
                return None, self.read(STATUS_FILE)
            time.sleep(0.05)

    def list_protocol_files(self):
        out, now = [], time.time()
        try:
            names = os.listdir(self.lua_dir)
        except OSError:
            return out
        for name in names:
            if name.startswith(("zqm_req_", "zqm_res_")) and name.endswith(".json"):
                try:
                    out.append((name, max(0.0, now - os.path.getmtime(self.path(name)))))
                except OSError:
                    pass
        return out


class GameBridge(object):
    """Client side of ZQMBridge.lua. Thread-safe; calls are serialized."""

    def __init__(self, transport, timeout_s=DEFAULT_TIMEOUT_S):
        self.transport = transport
        self.timeout_s = timeout_s
        self.lock = threading.RLock()
        self.next_id = None
        self.boot_id = None
        self.last_status = None
        self.last_status_age = None

    def _adopt_status(self, text):
        if not text:
            return None
        try:
            st = json.loads(text)
        except ValueError:
            return None
        if not isinstance(st, dict):
            return None
        self.last_status = st
        try:
            self.last_status_age = max(0.0, time.time() - float(st.get("t", 0)))
        except (TypeError, ValueError):
            self.last_status_age = None
        return st

    def read_status(self):
        with self.lock:
            return self._adopt_status(self.transport.read(STATUS_FILE))

    def is_live(self):
        st = self.read_status()
        return st is not None and self.last_status_age is not None and self.last_status_age <= STALE_AFTER_S

    def status_summary(self):
        st = self.read_status()
        out = {"transport": self.transport.describe()}
        if st is None:
            out["bridge"] = "not_running"
            out["hint"] = self.not_running_hint()
            return out
        out["bridge"] = "live" if (self.last_status_age is not None and self.last_status_age <= STALE_AFTER_S) else "offline"
        out["heartbeat_age_s"] = None if self.last_status_age is None else round(self.last_status_age, 1)
        for k in ("version", "saveId", "paused", "server", "players", "time", "worldHours", "nextReq"):
            if k in st:
                out[k] = st[k]
        if out["bridge"] == "offline":
            out["hint"] = ("The game is not running (or is paused/saving). Ledger, shopping list and tags still work "
                           "from the files of the last session.")
        return out

    def not_running_hint(self):
        return ("No %s in %s. Start the game with the ZomboidQuartermaster mod enabled, or point --lua-dir / "
                "ZQM_LUA_DIR at the Zomboid/Lua directory." % (STATUS_FILE, self.transport.describe()))

    def resync(self, st=None):
        if st is None:
            st = self.read_status()
        if st is None:
            raise GameError("Quartermaster bridge is not running. " + self.not_running_hint())
        try:
            n = int(st.get("nextReq") or 1)
        except (TypeError, ValueError):
            n = 1
        stale = []
        for name, age in self.transport.list_protocol_files():
            m = re.match(r"zqm_(req|res)_(\d+)\.json$", name)
            if not m:
                continue
            if age > LEFTOVER_MAX_AGE_S:
                stale.append(name)
            elif m.group(1) == "req":
                n = max(n, int(m.group(2)) + 1)
        if stale:
            self.transport.remove(stale)
        self.next_id = n
        self.boot_id = st.get("bootId")
        return n

    def call(self, tool, args=None, timeout_s=None):
        """Run a game-side tool; returns its result or raises GameError."""
        timeout_s = timeout_s or self.timeout_s
        with self.lock:
            if not self.is_live():
                raise GameError("the game is not running (no fresh %s heartbeat); live tools need the game. %s"
                                % (STATUS_FILE, self.not_running_hint() if self.last_status is None else ""))
            if self.next_id is None or (self.last_status or {}).get("bootId") != self.boot_id:
                self.resync(self.last_status)
            n = self.next_id
            res_text, st_text = self._exchange(n, tool, args or {}, timeout_s)
            st = self._adopt_status(st_text)
            if res_text is None:
                self.transport.remove([REQ_FILE.format(n=n), RES_FILE.format(n=n)])
                fresh = st is not None and self.last_status_age is not None and self.last_status_age <= STALE_AFTER_S
                if fresh and (st.get("bootId") != self.boot_id or int(st.get("nextReq") or 0) != n):
                    self.resync(st)
                    n = self.next_id
                    res_text, st_text = self._exchange(n, tool, args or {}, timeout_s)
                    st = self._adopt_status(st_text)
                if res_text is None:
                    self.transport.remove([REQ_FILE.format(n=n), RES_FILE.format(n=n)])
                    raise GameError("no answer from the game for %s within %.0fs (paused in a menu, saving, or "
                                    "loading?)" % (tool, timeout_s))
            self.transport.remove([REQ_FILE.format(n=n), RES_FILE.format(n=n)])
            try:
                res = json.loads(res_text)
            except ValueError:
                raise GameError("unreadable response from the game: %r" % res_text[:200])
            self.next_id = n + 1
            if st is not None:
                try:
                    self.next_id = max(self.next_id, int(st.get("nextReq") or 0))
                except (TypeError, ValueError):
                    pass
            if not isinstance(res, dict):
                raise GameError("malformed response from the game")
            if res.get("ok"):
                return res.get("result")
            raise GameError(str(res.get("error")))

    def _exchange(self, n, tool, args, timeout_s):
        text = json.dumps({"n": n, "t": round(time.time(), 3), "tool": tool, "args": args}, ensure_ascii=True)
        return self.transport.roundtrip(n, text, timeout_s)
