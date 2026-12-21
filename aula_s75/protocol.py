"""AULA S75 Pro wired (USB) configuration protocol.

Reverse engineered from the official Windows driver (DeviceDriver.exe,
"S75Pro Driver 1.0.0.1"). Function addresses in comments refer to that binary
(image base 0x400000) so every packet can be traced back to its source.

This module is pure: it only builds byte sequences ("steps"). Nothing here
talks to hardware. See transport.py for the code that sends steps.

Transport summary (wired, VID 0x0C45 / PID 0x800A, interface 0):
  * Every command is a 64-byte HID *feature* report with report ID 0.
  * "ack" commands: after SetFeature the host does GetFeature and expects
    byte 3 of the 64-byte reply to be 0x01 (0xFF = busy).
  * Payloads larger than 64 bytes are sent as consecutive 64-byte feature
    reports with no per-chunk ack.
  * Most operations are framed:  04 18 (begin) -> 04 <cmd> header ->
    data -> 04 02 (end) -> sometimes 04 F0 (apply).
  * Data blocks end with the marker AA 55 in their last two bytes.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple, Union

from .layout import KEYS

PACKET = 64
MARKER = b"\xaa\x55"

# --------------------------------------------------------------------------
# Step types
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Feature:
    """One 64-byte feature report. If ack, read back and check status."""

    data: bytes
    ack: bool


@dataclass(frozen=True)
class Bulk:
    """A multi-packet payload sent as consecutive 64-byte feature reports."""

    data: bytes


@dataclass(frozen=True)
class ReadBulk:
    """Send `header`, check ack, then read `count` 64-byte feature reports."""

    header: bytes
    count: int


@dataclass(frozen=True)
class LcdChunk:
    """4096-byte output report on the LCD interface, followed by a read ack."""

    data: bytes


@dataclass(frozen=True)
class Delay:
    ms: int


Step = Union[Feature, Bulk, ReadBulk, LcdChunk, Delay]


def _pkt(*head: int, size: int = PACKET, marker_at: Optional[int] = None) -> bytes:
    b = bytearray(size)
    b[: len(head)] = bytes(head)
    if marker_at is not None:
        b[marker_at : marker_at + 2] = MARKER
    return bytes(b)


def _header(cmd: int, count: int, b2: int = 0) -> bytes:
    """04 <cmd> <b2> 00 00 00 00 00 <count>  (count = data packets that follow)."""
    b = bytearray(PACKET)
    b[0], b[1], b[2], b[8] = 0x04, cmd, b2, count & 0xFF
    return bytes(b)


BEGIN = Feature(_pkt(0x04, 0x18), ack=True)
BEGIN_MACRO = Feature(_pkt(0x04, 0x19), ack=True)


def END(ack: bool = True) -> Feature:
    return Feature(_pkt(0x04, 0x02), ack=ack)


def APPLY(ack: bool) -> Feature:
    return Feature(_pkt(0x04, 0xF0), ack=ack)


# --------------------------------------------------------------------------
# Lighting modes  (0x42afd0 sends; table from 0x42b280)
# --------------------------------------------------------------------------

# mode byte -> (name, which controls the official UI enables)
# config bits: 0x01 brightness, 0x02 speed, 0x04 direction,
#              0x08 extra direction, 0x10 colorful toggle, 0x20 color picker
LIGHT_MODES = {
    0x00: ("off", 0x00),
    0x01: ("static", 0x31),
    0x02: ("single-on", 0x33),
    0x03: ("single-off", 0x33),
    0x04: ("glittering", 0x33),
    0x05: ("fluttering", 0x33),
    0x06: ("colourful", 0x03),
    0x07: ("breath", 0x33),
    0x08: ("spectrum", 0x03),
    0x09: ("outward", 0x33),
    0x0A: ("scrolling", 0x3B),
    0x0B: ("rolling", 0x37),
    0x0C: ("rotating", 0x37),
    0x0D: ("explode", 0x33),
    0x0E: ("launch", 0x33),
    0x0F: ("ripples", 0x33),
    0x10: ("flowing", 0x37),
    0x11: ("pulsating", 0x33),
    0x12: ("tilt", 0x37),
    0x13: ("shuttle", 0x33),
}
MODE_BY_NAME = {name: num for num, (name, _) in LIGHT_MODES.items()}
MODE_CUSTOM = 0x80  # per-key "user lighting" (0x44b7f0)

BRIGHTNESS_MAX = 5  # layouts/rgb-keyboard.xml: brightness_max="5"
SPEED_MAX = 5  # speed_max="5"


def _rgb(color: Union[str, Tuple[int, int, int]]) -> Tuple[int, int, int]:
    if isinstance(color, tuple):
        r, g, b = color
    else:
        s = color.lstrip("#")
        if len(s) != 6:
            raise ValueError(f"color must be RRGGBB, got {color!r}")
        r, g, b = int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    for v in (r, g, b):
        if not 0 <= v <= 255:
            raise ValueError("color components must be 0-255")
    return r, g, b


def _clamp(name: str, v: int, lo: int, hi: int) -> int:
    if not lo <= v <= hi:
        raise ValueError(f"{name} must be {lo}..{hi}, got {v}")
    return v


def light_mode_packet(
    mode: int,
    color=(255, 0, 0),
    brightness: int = 5,
    speed: int = 3,
    direction: int = 0,
    colorful: bool = False,
) -> bytes:
    """Data packet for command 0x13.

    Layout (from 0x42b084..0x42b0ca):
      [0] mode  [1..3] R,G,B  [8] colorful  [9] brightness  [10] speed
      [11] direction  [14..15] AA 55
    For mode 0 (off) the app leaves everything except byte 0 zero.
    """
    b = bytearray(PACKET)
    b[0] = mode
    if mode != 0:
        r, g, bl = _rgb(color)
        b[1], b[2], b[3] = r, g, bl
        b[8] = 1 if colorful else 0
        b[9] = _clamp("brightness", brightness, 0, BRIGHTNESS_MAX)
        b[10] = _clamp("speed", speed, 0, SPEED_MAX)
        b[11] = _clamp("direction", direction, 0, 255)
    b[14:16] = MARKER
    return bytes(b)


def set_light_mode(mode, **kw) -> List[Step]:
    """Steps to set a built-in lighting effect (0x42afd0)."""
    if isinstance(mode, str):
        mode = MODE_BY_NAME[mode]
    if mode not in LIGHT_MODES:
        raise ValueError(f"unknown mode {mode:#x}")
    return [
        BEGIN,
        Feature(_header(0x13, 1), ack=True),
        Feature(light_mode_packet(mode, **kw), ack=False),
        END(ack=True),
        APPLY(ack=False),
    ]


# --------------------------------------------------------------------------
# Side light strip: NOT controllable over USB on this keyboard.
# The app's side-light page (0x433fd0, modes 0x1F-0x28) is hidden for the
# S75 Pro (<menu sidelight="0">). Firmware 1049 maps 0x13 data byte 0x2N to an
# effect selector (0x3f42 -> 0xe1fc), but sending 0x20 and 0x24 on a real
# S75 Pro (2026-11-08) left the rainbow strip unchanged. Note that any 04 13
# header erases the key-lighting flash page, so don't experiment casually.
# Use the keyboard's Fn shortcut for the strip.

# --------------------------------------------------------------------------
# Per-key colours  (0x44b7f0 + 0x44b900, read back with 0x42adb0)
# --------------------------------------------------------------------------

RGB_TABLE_PACKETS = 9  # rgb_keyboard="1" -> 9 packets (576 bytes)
RGB_TABLE_SIZE = RGB_TABLE_PACKETS * PACKET


def key_index(name: str) -> int:
    try:
        return KEYS[name.lower()][1]
    except KeyError:
        raise ValueError(f"unknown key {name!r}; see `aula keys`") from None


def per_key_table(colors: dict) -> bytes:
    """576-byte table: entry at key_index*4 = [key_index, R, G, B]; AA 55 at 574."""
    t = bytearray(RGB_TABLE_SIZE)
    for key, color in colors.items():
        idx = key if isinstance(key, int) else key_index(key)
        r, g, b = _rgb(color)
        o = idx * 4
        t[o : o + 4] = bytes((idx, r, g, b))
    t[RGB_TABLE_SIZE - 2 :] = MARKER
    return bytes(t)


def set_per_key_colors(colors: dict, brightness: int = 5) -> List[Step]:
    """Switch to custom mode (0x80) then upload the per-key table (cmd 0x23)."""
    mode_pkt = bytearray(PACKET)
    mode_pkt[0] = MODE_CUSTOM
    mode_pkt[9] = _clamp("brightness", brightness, 0, BRIGHTNESS_MAX)
    mode_pkt[14:16] = MARKER
    return [
        # 0x44b7f0
        BEGIN,
        Feature(_header(0x13, 1), ack=True),
        Feature(bytes(mode_pkt), ack=False),
        END(ack=True),
        APPLY(ack=False),
        # 0x44b900
        BEGIN,
        Feature(_header(0x23, RGB_TABLE_PACKETS), ack=True),
        Bulk(per_key_table(colors)),
        END(ack=True),
        APPLY(ack=True),
    ]


def read_per_key_colors() -> List[Step]:
    """Read-only: ask the keyboard for its stored per-key table (cmd 0xF5)."""
    return [
        ReadBulk(_header(0xF5, RGB_TABLE_PACKETS), RGB_TABLE_PACKETS),
        END(ack=True),
    ]


def parse_per_key_table(blob: bytes) -> dict:
    """Inverse of per_key_table: {key_name: (r, g, b)} for keys in the layout."""
    out = {}
    for name, (_code, idx) in KEYS.items():
        o = idx * 4
        if o + 4 <= len(blob):
            out[name] = (blob[o + 1], blob[o + 2], blob[o + 3])
    return out


# The keyboard reports colours slightly lower than written (ff0000 reads back
# as fd0000 on a real S75 Pro). Writing read-back values straight back would
# dim untouched keys a little on every edit, so a key whose read-back is this
# close to the colour we last wrote keeps the exact remembered colour.
READBACK_TOLERANCE = 4


def merge_colors(current: dict, changes: dict, remembered: Optional[dict] = None) -> dict:
    """Full {key: (r, g, b)} table: the keyboard's current colours with only
    `changes` replaced.

    current     colours read from the keyboard (parse_per_key_table)
    changes     {key: RRGGBB or (r, g, b)} to set
    remembered  colours this tool last wrote; used instead of the read-back
                value when the two match within READBACK_TOLERANCE, so they
                don't drift. A key changed elsewhere (no match) keeps the
                read-back value.
    """
    remembered = remembered or {}
    out = {}
    for name, rgb in current.items():
        mem = remembered.get(name)
        if mem is not None and all(abs(a - b) <= READBACK_TOLERANCE for a, b in zip(rgb, mem)):
            rgb = tuple(mem)
        out[name] = tuple(rgb)
    for name, color in changes.items():
        out[name] = _rgb(color)
    return out


# --------------------------------------------------------------------------
# Key remapping  (0x418550)
# --------------------------------------------------------------------------

MOD_BITS = {0xE0: 0x01, 0xE1: 0x02, 0xE2: 0x04, 0xE3: 0x08,
            0xE4: 0x10, 0xE5: 0x20, 0xE6: 0x40, 0xE7: 0x80}  # 0x451bb0
MOD_NAMES = {"ctrl": 0x01, "lctrl": 0x01, "shift": 0x02, "lshift": 0x02,
             "alt": 0x04, "lalt": 0x04, "opt": 0x04, "option": 0x04,
             "gui": 0x08, "lgui": 0x08, "cmd": 0x08, "win": 0x08,
             "rctrl": 0x10, "rshift": 0x20, "ralt": 0x40, "rgui": 0x80}

# Multimedia (type 3): low byte of the HID Consumer usage (0x4189a2..)
MEDIA = {"play": 0xCD, "stop": 0xB7, "prev": 0xB6, "next": 0xB5,
         "volup": 0xE9, "voldown": 0xEA, "mute": 0xE2}

# Mouse (type 1): [1] function, [2] value  (0x4188db..)
MOUSE = {"left": (0x01, 0x01), "middle": (0x01, 0x04), "right": (0x01, 0x02),
         "back": (0x01, 0x08), "forward": (0x01, 0x10),
         "wheelup": (0x03, 0x01), "wheeldown": (0x03, 0xFF)}

KEYMAP_PACKETS = 9
KEYMAP_SIZE = KEYMAP_PACKETS * PACKET


def entry_disable() -> bytes:
    return bytes((0x05, 0x03, 0x00, 0x00))


def entry_key(combo: str) -> bytes:
    """'a', 'cmd+c', 'ctrl+shift+esc', 'lshift' -> [02, modifiers, usage, 00]."""
    mods, usage = 0, 0
    for part in combo.lower().split("+"):
        part = part.strip()
        if part in MOD_NAMES and part not in KEYS:
            mods |= MOD_NAMES[part]
            continue
        code = _usage(part)
        if code in MOD_BITS:
            mods |= MOD_BITS[code]
        elif usage:
            raise ValueError(f"only one non-modifier key allowed in {combo!r}")
        else:
            usage = code
    return bytes((0x02, mods, usage, 0x00))


def entry_media(name: str) -> bytes:
    return bytes((0x03, MEDIA[name], 0x00, 0x00))


def entry_mouse(name: str) -> bytes:
    f, v = MOUSE[name]
    return bytes((0x01, f, v, 0x00))


def entry_macro(slot: int, mode: int = 1, repeat: int = 1) -> bytes:
    """[06, macro slot, play mode, repeat count] (0x418863..)."""
    return bytes((0x06, _clamp("macro slot", slot, 0, 99),
                  _clamp("mode", mode, 0, 255), _clamp("repeat", repeat, 0, 255)))


def _usage(name: str) -> int:
    if name in KEYS:
        return KEYS[name][0]
    if name.startswith("0x"):
        return int(name, 16)
    raise ValueError(f"unknown key {name!r}")


def keymap_table(entries: dict) -> bytes:
    """576-byte table: 4-byte action at key_index*4; zeros = default; AA 55 at 574."""
    t = bytearray(KEYMAP_SIZE)
    for key, action in entries.items():
        o = key_index(key) * 4
        if len(action) != 4:
            raise ValueError("each action must be 4 bytes")
        t[o : o + 4] = action
    t[KEYMAP_SIZE - 2 :] = MARKER
    return bytes(t)


def set_keymap(entries: dict, fn_layer: bool = False) -> List[Step]:
    """Upload a full remap table. Keys not listed revert to their defaults."""
    return [
        BEGIN,
        Feature(_header(0x27 if fn_layer else 0x11, KEYMAP_PACKETS), ack=True),
        Bulk(keymap_table(entries)),
        END(ack=True),
        APPLY(ack=True),
    ]


# --------------------------------------------------------------------------
# System settings  (0x4141a0)
# --------------------------------------------------------------------------

SLEEP_VALUES = {"never": 0, "1m": 1, "5m": 2, "30m": 3}


def set_settings(
    disable_gui: bool = False,
    disable_alt_f4: bool = False,
    disable_alt_tab: bool = False,
    fn_switch: int = 0,
    sleep: str = "never",
    response_level: int = 1,
) -> List[Step]:
    """Data: [00 01 gui altf4 alttab fnswitch sleep 00 response ... AA 55@62].

    Note: this writes every field at once, exactly like the official app.
    """
    b = bytearray(PACKET)
    b[0], b[1] = 0x00, 0x01
    b[2] = int(bool(disable_gui))
    b[3] = int(bool(disable_alt_f4))
    b[4] = int(bool(disable_alt_tab))
    b[5] = _clamp("fn_switch", fn_switch, 0, 255)
    b[6] = SLEEP_VALUES[sleep]
    b[8] = _clamp("response_level", response_level, 1, 5)
    b[62:64] = MARKER
    return [
        BEGIN,
        Feature(_header(0x17, 1, b2=0x01), ack=True),
        Feature(bytes(b), ack=False),
        END(ack=True),
    ]


# --------------------------------------------------------------------------
# LCD clock sync  (0x423a80)
# --------------------------------------------------------------------------


def sync_time(now: Optional[_dt.datetime] = None, screen_slot: int = 0) -> List[Step]:
    """Data: [00 slot+1 5A yy mm dd HH MM SS 00 weekday ... AA 55@62]."""
    now = now or _dt.datetime.now()
    b = bytearray(PACKET)
    b[1] = (screen_slot + 1) & 0xFF
    b[2] = 0x5A
    b[3] = now.year % 2000
    b[4], b[5] = now.month, now.day
    b[6], b[7], b[8] = now.hour, now.minute, now.second
    b[10] = (now.weekday() + 1) % 7  # Windows wDayOfWeek: Sunday = 0
    b[62:64] = MARKER
    return [
        BEGIN,
        Feature(_header(0x28, 1), ack=True),
        Feature(bytes(b), ack=True),
        END(ack=True),
    ]


# --------------------------------------------------------------------------
# Macros  (0x42d5d0)
# --------------------------------------------------------------------------

MACRO_SLOTS = 100
MACRO_BUF = 0xE00
EV_KEY_DOWN, EV_KEY_UP = 0xB0, 0x30
EV_MOUSE_DOWN, EV_MOUSE_UP = 0x90, 0x10
EV_DELAY = 0x50
MOUSE_BTN = {"left": 1, "right": 2, "middle": 4}


def macro_blob(macros: Sequence[Optional[Sequence[Tuple[str, str, int]]]]) -> bytes:
    """Build the macro area.

    `macros[i]` is a list of (action, target, delay_ms) where action is
    'down'/'up' (key) or 'mdown'/'mup' (mouse). Every action is followed by a
    delay record, as in the official app (minimum 10 ms).
    """
    buf = bytearray(MACRO_BUF)
    off = MACRO_SLOTS * 4
    if len(macros) > MACRO_SLOTS:
        raise ValueError(f"at most {MACRO_SLOTS} macros")
    for i in range(len(macros)):  # slots past the list stay zero, like the app
        events = macros[i]
        if not events:  # defined but empty -> FF FF FF FF (0x42d9d0)
            buf[i * 4 : i * 4 + 4] = b"\xff\xff\xff\xff"
            continue
        buf[i * 4], buf[i * 4 + 1] = off & 0xFF, off >> 8
        recs = bytearray()
        for action, target, delay in events:
            if action in ("down", "up"):
                code = _usage(target.lower())
                recs += bytes((0, 0, code, EV_KEY_DOWN if action == "down" else EV_KEY_UP))
            elif action in ("mdown", "mup"):
                recs += bytes((0, 0, MOUSE_BTN[target],
                               EV_MOUSE_DOWN if action == "mdown" else EV_MOUSE_UP))
            else:
                raise ValueError(f"bad macro action {action!r}")
            d = max(10, int(delay))
            recs += bytes((d & 0xFF, (d >> 8) & 0xFF, 0, EV_DELAY))
        n = len(recs) // 4
        buf[off], buf[off + 1] = n & 0xFF, n >> 8
        buf[off + 8 : off + 8 + len(recs)] = recs
        off += 8 + len(recs)
        if off > MACRO_BUF - 2:
            raise ValueError("macros exceed keyboard macro memory")
    # packet count exactly as computed at 0x42da83
    count = off // 64 + (1 if off % 64 == 0 else 2)
    size = count * 64
    if size > MACRO_BUF:
        raise ValueError("macros exceed keyboard macro memory")
    out = bytearray(buf[:size])
    out[size - 2 : size] = MARKER
    return bytes(out)


def set_macros(macros) -> List[Step]:
    blob = macro_blob(macros)
    return [
        BEGIN_MACRO,
        Feature(_header(0x15, len(blob) // 64), ack=True),
        Delay(30),
        Bulk(blob),
        Delay(30),
        END(ack=True),
    ]


# --------------------------------------------------------------------------
# LCD animation upload  (0x422ac0)
# --------------------------------------------------------------------------
# Verified against DeviceDriver.exe 0x422ac0 / 0x44f1b0 and mui.dll
# LCDViewList::GetImageRGB565Data (0x1003b9e0):
#   * buffer = malloc(256 + n*W*H*2 + 4096) memset to 0xFF (unused header bytes
#     and the tail of the last chunk stay 0xFF)
#   * header[0] = frame count (<= gif_maxframes), header[1+i] = max(1, delay_ms/2)
#   * pixels: top-down DIB (biHeight = -H), row-major from top-left,
#     RGB565 little-endian, W=135 H=240 (layouts <screen width/height>)
#   * 04 18 (ack) -> 04 72 [2]=slot+1 [8..9]=chunks (ack) -> chunks -> 04 02 (ack)
#   * each chunk: hid_write(00 + 4096 bytes) on the LCD interface, then
#     hid_read(4097, 300 ms) whose content is ignored
# GIF delays come from GDI+ PropertyTagFrameDelay (1/100 s) * 10, 0 -> 10 ms.

LCD_W, LCD_H = 135, 240  # layouts: <screen width="135" height="240">
LCD_HEADER = 256  # gif_headlength
LCD_MAX_FRAMES = 141  # gif_maxframes
LCD_SLOTS = 1  # gif_count
LCD_CHUNK = 4096
LCD_FRAME_BYTES = LCD_W * LCD_H * 2


def rgb565(r: int, g: int, b: int) -> bytes:
    v = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
    return bytes((v & 0xFF, v >> 8))  # little-endian, as in mui.dll


def lcd_delay_byte(delay_ms: int) -> int:
    """0x422e00: v = delay_ms / 2; byte = v if v > 1 else 1 (the app lets
    values >= 512 ms wrap; clamp instead)."""
    return max(1, min(255, int(delay_ms) // 2))


def lcd_blob(frames: Sequence[bytes], delays_ms: Sequence[int]) -> bytes:
    """frames: raw RGB565-LE buffers of LCD_W*LCD_H*2 bytes each."""
    n = min(len(frames), LCD_MAX_FRAMES)
    if n == 0:
        raise ValueError("no frames")
    for f in frames[:n]:
        if len(f) != LCD_FRAME_BYTES:
            raise ValueError("frame has wrong size")
    hdr = bytearray(b"\xff" * LCD_HEADER)
    hdr[0] = n
    for i in range(n):
        hdr[1 + i] = lcd_delay_byte(delays_ms[i])
    blob = bytes(hdr) + b"".join(frames[:n])
    pad = (-len(blob)) % LCD_CHUNK
    return blob + b"\xff" * pad


def upload_lcd(frames, delays_ms, slot: int = 0) -> List[Step]:
    """slot is 0-based like the app's list box; the wire value is slot+1."""
    if not 0 <= slot < LCD_SLOTS:
        raise ValueError(f"screen slot must be 0..{LCD_SLOTS - 1}")
    blob = lcd_blob(frames, delays_ms)
    chunks = len(blob) // LCD_CHUNK
    hdr = bytearray(PACKET)
    hdr[0], hdr[1], hdr[2] = 0x04, 0x72, slot + 1
    hdr[8], hdr[9] = chunks & 0xFF, chunks >> 8
    steps: List[Step] = [BEGIN, Feature(bytes(hdr), ack=True)]
    steps += [LcdChunk(blob[i : i + LCD_CHUNK]) for i in range(0, len(blob), LCD_CHUNK)]
    steps.append(END(ack=True))
    return steps
