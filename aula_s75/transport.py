"""Send protocol steps to the keyboard (macOS, via hidapi) or print them (dry run).

Timing and retry behaviour mirror the Windows driver:
  * 0x44edb0  single feature report: sleep(cmd_delay) -> SetFeature
              -> [ack] sleep(cmd_delay) -> GetFeature, expect status byte == 1
  * 0x44edb0  >64-byte payload: consecutive 64-byte SetFeature, retry each up to 10x
  * 0x44f280  bulk read: SetFeature(header) -> GetFeature ack -> N x GetFeature
  * 0x44f1b0  LCD chunk: 4097-byte output report on the LCD interface, then read ack
"""

from __future__ import annotations

import sys
import time
from typing import List, Optional

from . import protocol as P

VID = 0x0C45
PID_WIRED = 0x800A  # config.xml: mode 0 "USB", hid_interface MI_00
PID_DONGLE = 0xFEFE  # mode 2 "2.4G" (different protocol; not supported here)
CMD_DELAY_MS = 35  # layouts/rgb-keyboard.xml <cmd_delaytime value="35"/>


class AulaError(RuntimeError):
    pass


def _hex(b: bytes) -> str:
    s = b.rstrip(b"\x00")
    shown = s if len(s) else b[:2]
    return " ".join(f"{x:02x}" for x in shown) + (" ..." if len(s) < len(b) else "")


# --------------------------------------------------------------------------
# Dry run
# --------------------------------------------------------------------------


class DryRun:
    """Prints what would be sent. Never opens any device."""

    def __init__(self, out=sys.stdout):
        self.out = out

    def run(self, steps: List[P.Step]) -> List[bytes]:
        reads = []
        total = sum(isinstance(s, P.LcdChunk) for s in steps)
        done = 0
        for s in steps:
            if isinstance(s, P.Feature):
                self.out.write(f"SET_FEATURE{' +ack' if s.ack else '     '}  {_hex(s.data)}\n")
            elif isinstance(s, P.Bulk):
                for i in range(0, len(s.data), 64):
                    self.out.write(f"SET_FEATURE  [bulk {i // 64 + 1}/{len(s.data) // 64}]  {_hex(s.data[i:i+64])}\n")
            elif isinstance(s, P.ReadBulk):
                self.out.write(f"SET_FEATURE +ack  {_hex(s.header)}\n")
                self.out.write(f"GET_FEATURE  x{s.count}  (read-back)\n")
                reads.append(bytes(64 * s.count))
            elif isinstance(s, P.LcdChunk):
                self.out.write(f"LCD_WRITE    4096 bytes  {_hex(s.data[:16])}\n")
            elif isinstance(s, P.Delay):
                self.out.write(f"sleep {s.ms} ms\n")
        return reads


# --------------------------------------------------------------------------
# Real device
# --------------------------------------------------------------------------


def _hid():
    try:
        import hid  # pip install hidapi
    except ImportError as e:
        raise AulaError("Python package 'hidapi' is missing: pip install hidapi") from e
    return hid


def _report_sizes(desc: bytes) -> dict:
    """Tiny HID report-descriptor walker: total bits per (kind, report_id)."""
    sizes, size, count, rid = {}, 0, 0, 0
    i = 0
    while i < len(desc):
        b = desc[i]
        if b == 0xFE:  # long item
            i += 3 + desc[i + 1]
            continue
        n = (0, 1, 2, 4)[b & 3]
        val = int.from_bytes(desc[i + 1 : i + 1 + n], "little")
        tag = b & 0xFC
        if tag == 0x74:
            size = val
        elif tag == 0x94:
            count = val
        elif tag == 0x84:
            rid = val
        elif tag in (0x80, 0x90, 0xB0):  # Input, Output, Feature
            kind = {0x80: "in", 0x90: "out", 0xB0: "feature"}[tag]
            sizes[(kind, rid)] = sizes.get((kind, rid), 0) + size * count
        i += 1 + n
    return {k: v // 8 for k, v in sizes.items()}


def list_interfaces() -> List[dict]:
    hid = _hid()
    out = []
    for d in hid.enumerate(VID, 0):
        if d["product_id"] not in (PID_WIRED, PID_DONGLE):
            continue
        info = dict(d)
        info["report_sizes"] = None
        try:
            h = hid.device()
            h.open_path(d["path"])
            try:
                if hasattr(h, "get_report_descriptor"):
                    info["report_sizes"] = _report_sizes(bytes(h.get_report_descriptor()))
            finally:
                h.close()
        except Exception as e:  # permission, busy, old hidapi...
            info["open_error"] = str(e)
        out.append(info)
    return out


def _pick(ifaces: List[dict], want) -> Optional[dict]:
    for d in ifaces:
        rs = d.get("report_sizes") or {}
        if want(rs, d):
            return d
    return None


class HidTransport:
    def __init__(self, cmd_delay_ms: int = CMD_DELAY_MS, verbose: bool = False,
                 strict: bool = False):
        self.delay = cmd_delay_ms / 1000
        self.verbose = verbose
        self.strict = strict  # raise on any unacknowledged command (device tests)
        self.cmd = None
        self.lcd = None

    # -- connection ------------------------------------------------------
    def open(self, need_lcd: bool = False, path: Optional[bytes] = None):
        hid = _hid()
        ifaces = list_interfaces()
        wired = [d for d in ifaces if d["product_id"] == PID_WIRED]
        if not wired:
            if any(d["product_id"] == PID_DONGLE for d in ifaces):
                raise AulaError("Only the 2.4 GHz dongle was found. Connect the USB "
                                "cable and switch the keyboard to wired mode.")
            raise AulaError("AULA S75 Pro (0C45:800A) not found. Is it plugged in by USB?")
        if path is None:
            # Windows driver: the command interface is the one whose feature
            # report is 65 bytes (report id 0 + 64). Fall back to interface 0.
            d = (_pick(wired, lambda rs, d: rs.get(("feature", 0)) == 64)
                 or _pick(wired, lambda rs, d: d.get("interface_number") == 0))
            if d is None:
                raise AulaError("Could not identify the command interface; "
                                "run `aula list` and pass --path.")
            path = d["path"]
        self.cmd = hid.device()
        self.cmd.open_path(path)
        if need_lcd:
            d = _pick(wired, lambda rs, d: rs.get(("out", 0)) == 4096)
            if d is None:
                raise AulaError("LCD interface (4096-byte output report) not found.")
            self.lcd = hid.device()
            self.lcd.open_path(d["path"])
        return self

    def close(self):
        for h in (self.cmd, self.lcd):
            if h is not None:
                h.close()
        self.cmd = self.lcd = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    # -- primitives ------------------------------------------------------
    def _set(self, data: bytes) -> int:
        assert len(data) == 64
        if self.verbose:
            print("  >", _hex(data))
        return self.cmd.send_feature_report(b"\x00" + data)

    def _get(self) -> bytes:
        r = bytes(self.cmd.get_feature_report(0, 65))
        payload = r[1:] if len(r) == 65 else r  # hidapi prefixes the report id
        if self.verbose:
            print("  <", _hex(payload))
        return payload

    def _status(self) -> int:
        time.sleep(self.delay)  # 0x44ee6f: Sleep(cmd_delay) then one GetFeature
        p = self._get()
        return p[3] if len(p) > 3 else -1

    def feature(self, data: bytes, ack: bool):
        """0x44edb0. The "ack" is a GetFeature read-back. None of the driver's
        41 call sites look at the result: command packets (04 xx) come back
        with status byte 3 == 01, data packets are simply echoed. We only treat
        a missing ack on the 04 18 / 04 19 begin packet as fatal (keyboard not
        responding) and otherwise carry on like the driver. With strict=True
        every unacknowledged command packet is fatal."""
        time.sleep(self.delay)
        if self._set(data) <= 0:
            raise AulaError(f"SetFeature failed for {_hex(data)}")
        if ack:
            st = self._status()
            if st != 1 and data[0] == 0x04:
                if self.strict or data[1] in (0x18, 0x19):
                    raise AulaError(f"keyboard did not acknowledge {_hex(data[:2])} (status {st:#x})")
                if self.verbose:
                    print(f"  ! status {st:#x} for {_hex(data[:2])} (driver ignores this)")

    def bulk(self, data: bytes):
        time.sleep(self.delay)
        for i in range(0, len(data), 64):
            for _attempt in range(11):
                if self._set(data[i : i + 64]) > 0:
                    break
                time.sleep(self.delay)
            else:
                raise AulaError(f"bulk packet {i // 64} failed")
            time.sleep(self.delay)

    def read_bulk(self, header: bytes, count: int) -> bytes:
        time.sleep(0.003)
        if self._set(header) <= 0:
            raise AulaError("SetFeature failed for read header")
        time.sleep(0.005)
        p = self._get()
        if len(p) < 4 or p[3] != 1:
            raise AulaError(f"read request not acknowledged (reply {_hex(p)})")
        out = bytearray()
        for _ in range(count):
            time.sleep(0.003)
            p = self._get()
            if len(p) != 64:
                raise AulaError("short read")
            out += p
        return bytes(out)

    def lcd_chunk(self, data: bytes):
        if self.lcd is None:
            raise AulaError("LCD interface not open")
        n = self.lcd.write(b"\x00" + data)
        if n <= 0 or (self.strict and n != len(data) + 1):
            raise AulaError(f"LCD write failed ({n} of {len(data) + 1} bytes)")
        self.lcd.read(4097, 300)  # device ack; content unused by the driver

    # -- run a step list ----------------------------------------------------
    def run(self, steps: List[P.Step]) -> List[bytes]:
        reads = []
        total = sum(isinstance(s, P.LcdChunk) for s in steps)
        done = 0
        for s in steps:
            if isinstance(s, P.Feature):
                self.feature(s.data, s.ack)
            elif isinstance(s, P.Bulk):
                self.bulk(s.data)
            elif isinstance(s, P.ReadBulk):
                reads.append(self.read_bulk(s.header, s.count))
            elif isinstance(s, P.LcdChunk):
                self.lcd_chunk(s.data)
                done += 1
                if sys.stderr.isatty():
                    sys.stderr.write(f"\rLoading: {100 * done // total}%")
                    if done == total:
                        sys.stderr.write("\n")
            elif isinstance(s, P.Delay):
                time.sleep(s.ms / 1000)
        return reads
