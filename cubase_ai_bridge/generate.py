"""
Generate the AI Bridge MIDI Remote script for Cubase 14 / 15.

Reads the user's Cubase key-command list (Key Commands.xml, which names every
command Cubase knows), writes the command table used by both sides and renders
cubase_ai_bridge/script_template.js into midi_remote/cubaseaibridge_aibridge.js.

    python -m cubase_ai_bridge.generate                 # regenerate
    python -m cubase_ai_bridge.generate --install       # regenerate + copy into Cubase
    python -m cubase_ai_bridge.generate --key-commands "C:/.../Key Commands.xml"
    python -m cubase_ai_bridge.generate --from-table    # re-render from cubase_commands.json
                                                        # (same command hash, no Key Commands.xml)
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
REPO = PACKAGE.parent
TEMPLATE = PACKAGE / "script_template.js"
COMMANDS_JSON = PACKAGE / "cubase_commands.json"
SCRIPT_OUT = REPO / "midi_remote" / "cubaseaibridge_aibridge.js"

DEFAULT_KEY_COMMANDS = Path(os.environ.get("APPDATA", "")) / "Steinberg" / "Cubase 14_64" / "Key Commands.xml"
# Cubase looks for Local/<vendor>/<model>/<vendor>_<model>.js (vendor 'CubaseAIBridge', model 'AIBridge').
INSTALL_DIR = (
    Path(os.environ.get("USERPROFILE", "")) / "Documents" / "Steinberg" / "Cubase"
    / "MIDI Remote" / "Driver Scripts" / "Local" / "cubaseaibridge" / "aibridge"
)
INSTALL_NAME = "cubaseaibridge_aibridge.js"

# Categories that are not offered as commands: persistent preference toggles,
# offline plug-in processing (opens dialogs, rewrites audio) and remote/VR helpers.
EXCLUDED_CATEGORIES = {
    "Preferences",
    "Process Plug-in",
    "Help",
    "Hub",
    "HeadTracking",
    "VRPlayerRemote",
    "VST Connect SE",
    "Game Audio Connect",
}

_XML_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}


def _read_key_commands(path: Path) -> ET.Element:
    raw = path.read_text(encoding="utf-8")
    # Cubase writes HTML named entities (e.g. &middot;) that plain XML rejects.
    raw = re.sub(
        r"&([a-zA-Z][a-zA-Z0-9]*);",
        lambda m: m.group(0) if m.group(1) in _XML_ENTITIES else html.unescape(m.group(0)),
        raw,
    )
    return ET.fromstring(raw)


def load_commands(path: Path) -> list[list[str]]:
    root = _read_key_commands(path)
    categories = root.find("list[@name='Categories']")
    if categories is None:
        raise ValueError(f"{path}: no <list name='Categories'>")
    commands: list[list[str]] = []
    seen: set[tuple[str, str]] = set()
    for item in categories.findall("item"):
        name_el = item.find("string[@name='Name']")
        if name_el is None:
            continue
        category = name_el.get("value", "")
        if category in EXCLUDED_CATEGORIES:
            continue
        cmd_list = item.find("list[@name='Commands']")
        if cmd_list is None:
            continue
        for cmd in cmd_list.findall("item"):
            cmd_name_el = cmd.find("string[@name='Name']")
            if cmd_name_el is None:
                continue
            command = cmd_name_el.get("value", "")
            # Non-ASCII names here are mojibake of localized preset names; the
            # exact internal spelling is unknown, so they are left out.
            if not command or not command.isascii() or not category.isascii():
                continue
            key = (category, command)
            if key in seen:
                continue
            seen.add(key)
            commands.append([category, command])
    return commands


def command_hash(commands: list[list[str]]) -> str:
    blob = json.dumps(commands, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(blob).hexdigest()[:16]


def render_script(commands: list[list[str]], digest: str, source: str) -> str:
    template = TEMPLATE.read_text(encoding="utf-8")
    table = json.dumps(commands, ensure_ascii=True, separators=(",", ":"))
    # One command per line keeps the generated file diffable.
    table = table.replace("],[", "],\n    [").replace("[[", "[\n    [", 1)
    if table.endswith("]]"):
        table = table[:-1] + "\n]"
    out = template
    for token, value in (
        ("@@COMMANDS@@", table),
        ("@@COMMAND_HASH@@", digest),
        ("@@COMMAND_COUNT@@", str(len(commands))),
        ("@@COMMAND_SOURCE@@", source),
    ):
        if token not in out:
            raise ValueError(f"template token {token} missing")
        out = out.replace(token, value)
    return out


def generate(key_commands: Path) -> dict:
    commands = load_commands(key_commands)
    digest = command_hash(commands)
    source = key_commands.name
    COMMANDS_JSON.write_text(
        json.dumps(
            {"source": source, "hash": digest, "count": len(commands), "commands": commands},
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf-8",
    )
    SCRIPT_OUT.write_text(render_script(commands, digest, source), encoding="utf-8")
    return {"commands": len(commands), "hash": digest, "script": str(SCRIPT_OUT), "table": str(COMMANDS_JSON)}


def render_from_table() -> dict:
    """Re-render the script from the existing command table (keeps its hash)."""
    data = json.loads(COMMANDS_JSON.read_text(encoding="utf-8"))
    commands = data["commands"]
    digest = command_hash(commands)
    if digest != data["hash"]:
        raise ValueError(f"{COMMANDS_JSON.name}: stored hash {data['hash']} does not match its commands ({digest})")
    SCRIPT_OUT.parent.mkdir(parents=True, exist_ok=True)
    SCRIPT_OUT.write_text(render_script(commands, digest, data["source"]), encoding="utf-8")
    return {"commands": len(commands), "hash": digest, "script": str(SCRIPT_OUT), "table": str(COMMANDS_JSON)}


def install() -> Path:
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    target = INSTALL_DIR / INSTALL_NAME
    shutil.copyfile(SCRIPT_OUT, target)
    return target


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--key-commands", type=Path, default=DEFAULT_KEY_COMMANDS)
    ap.add_argument("--install", action="store_true", help="copy the script into Cubase's MIDI Remote Local folder")
    ap.add_argument("--from-table", action="store_true",
                    help="render the script from the existing cubase_commands.json instead of Key Commands.xml")
    args = ap.parse_args(argv)
    if args.from_table:
        info = render_from_table()
    elif not args.key_commands.is_file():
        print(f"Key Commands.xml not found: {args.key_commands}", file=sys.stderr)
        return 1
    else:
        info = generate(args.key_commands)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    if args.install:
        print(f"installed: {install()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
