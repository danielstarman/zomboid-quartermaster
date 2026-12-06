#!/usr/bin/env python3
"""Zomboid Quartermaster installer (Windows, macOS, Linux; Python 3 stdlib only).

    python install.py [--mods-dir DIR] [--copy | --link] [--dry-run] [--uninstall]

Installs the ZomboidQuartermaster mod into the game's local mods folder (default: $ZQM_MODS_DIR or ~/Zomboid/mods)
and prints how to register the MCP server with your assistant. It never edits assistant config files.

  --copy       copy the mod (default; re-run after updating the repo)
  --link       symlink the mod folder to this checkout instead (updates follow `git pull`; on Windows needs
               Developer Mode or an elevated shell)
  --dry-run    show what would happen, change nothing
  --uninstall  remove the installed mod folder (only if it is this mod)
"""
import argparse
import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
MOD_SRC = os.path.dirname(HERE)
MOD_ID = "ZomboidQuartermaster"
SERVER = os.path.join(HERE, "quartermaster_mcp.py")
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")


def default_mods_dir():
    return os.path.expanduser(os.environ.get("ZQM_MODS_DIR") or os.path.join("~", "Zomboid", "mods"))


def mod_id_of(folder):
    for rel in ("mod.info", os.path.join("42", "mod.info")):
        try:
            with open(os.path.join(folder, rel), "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.strip().startswith("id="):
                        return line.strip()[3:].strip()
        except OSError:
            continue
    return None


def remove_existing(dst, dry):
    if os.path.islink(dst) or (os.name == "nt" and os.path.isdir(dst) and _is_junction(dst)):
        print("remove link %s" % dst)
        if not dry:
            os.unlink(dst) if os.path.islink(dst) else os.rmdir(dst)
    elif os.path.isdir(dst):
        print("remove old copy %s" % dst)
        if not dry:
            shutil.rmtree(dst)


def _is_junction(path):
    try:
        return bool(os.readlink(path))
    except (OSError, ValueError, AttributeError):
        return False


def config_snippets(python):
    server = SERVER
    copilot = {"mcpServers": {"zomboid-quartermaster": {"type": "local", "command": python, "args": [server],
                                                         "tools": ["*"]}}}
    lines = [
        "",
        "Register the MCP server (stdio) with your assistant:",
        "",
        "  GitHub Copilot CLI: add this entry to the \"mcpServers\" object in ~/.copilot/mcp-config.json",
        "  (or use /mcp add):",
        "",
        "\n".join("    " + l for l in json.dumps(copilot, indent=2).splitlines()),
        "",
        "  Claude Code:",
        "    claude mcp add -s user zomboid-quartermaster -- \"%s\" \"%s\"" % (python, server),
        "",
        "If the game's Lua folder is not ~/Zomboid/Lua, add \"--lua-dir\", \"<path>\" to args (or set ZQM_LUA_DIR).",
        "Check the connection (works with the game closed too):",
        "    \"%s\" \"%s\" --check" % (python, server),
        "",
        "In game: enable 'Zomboid Quartermaster' in the mod list of your save (Mods / Load > More > Mods).",
    ]
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Install the Zomboid Quartermaster mod and show MCP setup.")
    ap.add_argument("--mods-dir", help="the game's local mods folder (default: $ZQM_MODS_DIR or ~/Zomboid/mods)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--copy", action="store_true", help="copy the mod (default)")
    mode.add_argument("--link", action="store_true", help="symlink the mod folder to this checkout")
    ap.add_argument("--dry-run", action="store_true", help="print what would happen, change nothing")
    ap.add_argument("--uninstall", action="store_true", help="remove the installed mod folder")
    args = ap.parse_args(argv)

    if mod_id_of(MOD_SRC) != MOD_ID or not os.path.isfile(SERVER):
        print("mod files missing next to this script (expected %s)" % MOD_SRC, file=sys.stderr)
        return 1
    mods_dir = os.path.abspath(os.path.expanduser(args.mods_dir)) if args.mods_dir else default_mods_dir()
    dst = os.path.join(mods_dir, MOD_ID)
    dry = args.dry_run
    if dry:
        print("(dry run: nothing is changed)")

    if os.path.realpath(dst) == os.path.realpath(MOD_SRC) and not os.path.islink(dst):
        print("the destination is this checkout itself: %s" % dst, file=sys.stderr)
        return 1
    if os.path.lexists(dst):
        existing = mod_id_of(dst)
        foreign = existing != MOD_ID and not (os.path.isdir(dst) and not os.listdir(dst))
        if os.path.islink(dst) and not os.path.exists(dst):
            foreign = False  # dangling link left by an old --link install
        if foreign:
            print("refusing to touch %s: it is not this mod (id=%s)" % (dst, existing), file=sys.stderr)
            return 1

    if args.uninstall:
        if not os.path.lexists(dst):
            print("not installed: %s" % dst)
            return 0
        remove_existing(dst, dry)
        print("uninstalled. Your ledger/shopping list stay in the game's Lua folder (zqm_*.log / zqm_*.json).")
        return 0

    if not os.path.isdir(mods_dir):
        print("create %s" % mods_dir)
        if not dry:
            os.makedirs(mods_dir, exist_ok=True)
    if os.path.lexists(dst):
        remove_existing(dst, dry)
    if args.link:
        print("link %s -> %s" % (dst, MOD_SRC))
        if not dry:
            try:
                os.symlink(MOD_SRC, dst, target_is_directory=True)
            except OSError as e:
                print("could not create a symlink (%s); run again with --copy, or enable Windows Developer Mode"
                      % e, file=sys.stderr)
                return 1
    else:
        print("copy %s -> %s" % (MOD_SRC, dst))
        if not dry:
            shutil.copytree(MOD_SRC, dst, ignore=IGNORE)
            # Build 42 mod folders conventionally have a (possibly empty) common/ next to 42/.
            os.makedirs(os.path.join(dst, "common"), exist_ok=True)
    print("installed mod '%s' at %s" % (MOD_ID, dst))
    print(config_snippets(sys.executable or "python3"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
