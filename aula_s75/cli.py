"""Command-line interface:  python3 -m aula_s75 <command> ...   (or ./aula)"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys

from . import protocol as P
from .layout import KEYS
from .transport import AulaError, DryRun, HidTransport, list_interfaces


@contextlib.contextmanager
def _device(args, need_lcd=False):
    """DryRun, or an opened HidTransport that stays open for several step lists."""
    if args.dry_run:
        yield DryRun()
        return
    with HidTransport(verbose=args.verbose) as t:
        t.open(need_lcd=need_lcd, path=args.path.encode() if args.path else None)
        yield t


def _run(args, steps, need_lcd=False):
    with _device(args, need_lcd) as dev:
        return dev.run(steps)


# Colours this tool last wrote, so untouched keys keep their exact values
# (see protocol.merge_colors). Only a hint: the keyboard's read-back wins
# when the two disagree.
COLOR_STATE = os.path.expanduser("~/.config/aula-s75/colors.json")


def _load_remembered() -> dict:
    try:
        with open(COLOR_STATE) as f:
            return {k: tuple(v) for k, v in json.load(f).items()}
    except (OSError, ValueError, TypeError):
        return {}


def _save_remembered(colors: dict):
    try:
        os.makedirs(os.path.dirname(COLOR_STATE), exist_ok=True)
        with open(COLOR_STATE, "w") as f:
            json.dump({k: list(v) for k, v in colors.items()}, f, indent=0)
    except OSError as e:
        print(f"warning: could not save {COLOR_STATE}: {e}", file=sys.stderr)


def _color(args) -> int:
    changes = {}
    for a in args.assign:
        k, _, c = a.partition("=")
        P.key_index(k)
        changes[k.lower()] = P._rgb(c)
    if args.all:
        base = {k: P._rgb(args.all) for k in KEYS}  # explicit: every key
    elif args.replace:
        base = {}  # old behaviour: unlisted keys off
    else:
        base = None  # keep the keyboard's current colours
    with _device(args) as dev:
        if base is None:
            if args.dry_run:
                print("# would first read the current colours (cmd 0xF5) and keep "
                      "every key not listed", file=sys.stderr)
                base = _load_remembered()
            else:
                table = dev.run(P.read_per_key_colors())[0]
                base = P.merge_colors(P.parse_per_key_table(table), {}, _load_remembered())
        colors = P.merge_colors(base, changes)
        dev.run(P.set_per_key_colors(colors, brightness=args.brightness))
    if not args.dry_run:
        _save_remembered(colors)
    return 0


def _parse_action(s: str) -> bytes:
    """disable | default | key:<combo> | media:<name> | mouse:<name> | macro:<slot>[:mode[:repeat]]"""
    if s == "disable":
        return P.entry_disable()
    if s == "default":
        return bytes(4)
    kind, _, rest = s.partition(":")
    if kind == "key":
        return P.entry_key(rest)
    if kind == "media":
        return P.entry_media(rest)
    if kind == "mouse":
        return P.entry_mouse(rest)
    if kind == "macro":
        parts = [int(x) for x in rest.split(":")]
        return P.entry_macro(*parts)
    raise ValueError(f"bad action {s!r}")


def _parse_macro(s: str):
    """'down:lctrl:20,down:c:20,up:c:20,up:lctrl:20' -> [(action, target, ms), ...]"""
    if not s:
        return []
    out = []
    for item in s.split(","):
        action, target, ms = item.split(":")
        out.append((action, target, int(ms)))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="aula", description="AULA S75 Pro configurator for macOS (wired USB).")
    ap.add_argument("--dry-run", action="store_true", help="print packets instead of sending them")
    ap.add_argument("-v", "--verbose", action="store_true", help="log every report sent/received")
    ap.add_argument("--path", help="HID path of the command interface (see `aula list`)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("keys", help="list key names")
    sub.add_parser("modes", help="list lighting modes")
    sub.add_parser("list", help="show the keyboard's HID interfaces (sends no commands)")

    p = sub.add_parser("light", help="set a built-in lighting effect")
    p.add_argument("mode", choices=sorted(P.MODE_BY_NAME))
    p.add_argument("--color", default="ff0000", help="RRGGBB")
    p.add_argument("--brightness", type=int, default=5, help="0-5")
    p.add_argument("--speed", type=int, default=3, help="0-5")
    p.add_argument("--direction", type=int, default=0)
    p.add_argument("--colorful", action="store_true", help="rainbow instead of --color")

    p = sub.add_parser("color", help="per-key colours, e.g. esc=ff0000 w=00ff00 "
                       "(other keys keep their current colour)")
    p.add_argument("assign", nargs="*", help="KEY=RRGGBB")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--all", help="colour for every key not otherwise listed")
    g.add_argument("--replace", action="store_true",
                   help="turn off every key not listed instead of keeping its colour")
    p.add_argument("--brightness", type=int, default=5)

    sub.add_parser("read-colors", help="read the stored per-key colours (read-only)")

    p = sub.add_parser("remap", help="remap keys, e.g. capslock=key:lctrl f1=media:play")
    p.add_argument("assign", nargs="+", help="KEY=ACTION (disable|default|key:..|media:..|mouse:..|macro:N)")
    p.add_argument("--fn-layer", action="store_true", help="write the Fn layer instead of the base layer")

    p = sub.add_parser("settings", help="system settings (writes all fields)")
    p.add_argument("--sleep", choices=sorted(P.SLEEP_VALUES), default="never")
    p.add_argument("--response", type=int, default=1, help="key response level 1-5")
    p.add_argument("--fn-switch", type=int, default=0)
    p.add_argument("--disable-gui", action="store_true", help="disable the Win/Cmd key")
    p.add_argument("--disable-alt-f4", action="store_true")
    p.add_argument("--disable-alt-tab", action="store_true")

    p = sub.add_parser("time-sync", help="set the screen clock to this Mac's time")
    p.add_argument("--slot", type=int, default=0)

    p = sub.add_parser("macros", help="upload macros (replaces all macros)")
    p.add_argument("macro", nargs="+", help="one per slot: 'down:a:20,up:a:20' ('' = empty)")

    p = sub.add_parser("lcd", help="upload a GIF/image to the 135x240 screen")
    p.add_argument("image")
    p.add_argument("--slot", type=int, default=0, help="screen slot (the S75 Pro has one: 0)")
    p.add_argument("--fit", choices=["cover", "contain", "stretch"], default="cover",
                   help="cover = fill and crop (default); contain = like the Windows app "
                        "(shrink only, centred on black); stretch = ignore aspect ratio")
    p.add_argument("--rotate", type=int, default=0, choices=[0, 90, 180, 270],
                   help="rotate clockwise first (e.g. 90 for landscape art)")
    p.add_argument("--preview", metavar="OUT", help="write what the screen will show to OUT "
                   "(.png/.gif) and exit without touching the keyboard")
    p.add_argument("--experimental", action="store_true", help=argparse.SUPPRESS)

    args = ap.parse_args(argv)
    try:
        return _dispatch(args)
    except (AulaError, ValueError, KeyError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


def _dispatch(args):
    if args.cmd == "keys":
        for name, (code, idx) in KEYS.items():
            print(f"{name:10s} usage={code:#04x} index={idx}")
        return 0
    if args.cmd == "modes":
        for num, (name, _) in P.LIGHT_MODES.items():
            print(f"{num:#04x}  {name}")
        return 0
    if args.cmd == "list":
        for d in list_interfaces():
            print(f"{d['product_id']:04x} if={d.get('interface_number')} "
                  f"usage={d.get('usage_page', 0):#06x}/{d.get('usage', 0):#04x} "
                  f"reports={d.get('report_sizes')} {d.get('open_error', '')}\n"
                  f"     path={d['path'].decode(errors='replace')}")
        return 0
    if args.cmd == "light":
        _run(args, P.set_light_mode(args.mode, color=args.color, brightness=args.brightness,
                                    speed=args.speed, direction=args.direction,
                                    colorful=args.colorful))
        return 0
    if args.cmd == "color":
        return _color(args)
    if args.cmd == "read-colors":
        reads = _run(args, P.read_per_key_colors())
        for name, (r, g, b) in P.parse_per_key_table(reads[0]).items():
            print(f"{name:10s} #{r:02x}{g:02x}{b:02x}")
        return 0
    if args.cmd == "remap":
        entries = {}
        for a in args.assign:
            k, _, act = a.partition("=")
            entries[k.lower()] = _parse_action(act)
        _run(args, P.set_keymap(entries, fn_layer=args.fn_layer))
        return 0
    if args.cmd == "settings":
        _run(args, P.set_settings(disable_gui=args.disable_gui, disable_alt_f4=args.disable_alt_f4,
                                  disable_alt_tab=args.disable_alt_tab, fn_switch=args.fn_switch,
                                  sleep=args.sleep, response_level=args.response))
        return 0
    if args.cmd == "time-sync":
        _run(args, P.sync_time(screen_slot=args.slot))
        return 0
    if args.cmd == "macros":
        _run(args, P.set_macros([_parse_macro(m) for m in args.macro]))
        return 0
    if args.cmd == "lcd":
        from .lcd import load_frames, preview
        frames, delays = load_frames(args.image, fit=args.fit, rotate=args.rotate)
        steps = P.upload_lcd(frames, delays, slot=args.slot)
        nchunks = sum(isinstance(s, P.LcdChunk) for s in steps)
        print(f"{len(frames)} frame(s), {nchunks} x 4 KB chunks", file=sys.stderr)
        if args.preview:
            preview(frames, args.preview)
            print(f"preview written to {args.preview}", file=sys.stderr)
            return 0
        _run(args, steps, need_lcd=True)
        if not args.dry_run:
            print("screen upload complete", file=sys.stderr)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
