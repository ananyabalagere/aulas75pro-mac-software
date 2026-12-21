"""Offline tests: packet layouts vs. the disassembly, plus transport logic on a fake device.

Run:  python3 -m unittest discover -s tests
No keyboard is opened by these tests.
"""

import contextlib
import datetime as dt
import json
import os
import tempfile
import unittest
from unittest import mock

from aula_s75 import cli
from aula_s75 import protocol as P
from aula_s75 import transport as T


def h(s):
    return bytes.fromhex(s.replace(" ", ""))


def padded(prefix, size=64):
    return prefix + bytes(size - len(prefix))


class Framing(unittest.TestCase):
    def test_begin_end_apply(self):
        self.assertEqual(P.BEGIN.data, padded(h("04 18")))
        self.assertTrue(P.BEGIN.ack)
        self.assertEqual(P.END().data, padded(h("04 02")))
        self.assertEqual(P.APPLY(False).data, padded(h("04 f0")))
        self.assertEqual(P.BEGIN_MACRO.data, padded(h("04 19")))


class Lighting(unittest.TestCase):
    def test_light_mode_steps(self):
        s = P.set_light_mode("breath", color="112233", brightness=4, speed=2, direction=1, colorful=True)
        self.assertEqual([type(x) for x in s], [P.Feature] * 5)
        self.assertEqual(s[1].data, padded(h("04 13 00 00 00 00 00 00 01")))
        # 0x42b084: [mode R G B 0 0 0 0 colorful bright speed dir 0 0 AA 55]
        self.assertEqual(s[2].data, padded(h("07 11 22 33 00 00 00 00 01 04 02 01 00 00 aa 55")))
        self.assertFalse(s[2].ack)
        self.assertEqual([x.ack for x in s], [True, True, False, True, False])

    def test_off_only_sets_mode(self):
        pkt = P.light_mode_packet(0, color="ffffff", brightness=5)
        self.assertEqual(pkt, padded(h("00" + "00" * 13 + "aa 55")))

    def test_ranges(self):
        with self.assertRaises(ValueError):
            P.light_mode_packet(1, brightness=6)
        with self.assertRaises(ValueError):
            P.light_mode_packet(1, color="12345")

    def test_mode_table(self):
        self.assertEqual(P.MODE_BY_NAME["static"], 1)
        self.assertEqual(P.MODE_BY_NAME["shuttle"], 0x13)
        self.assertEqual(len(P.LIGHT_MODES), 20)


class PerKey(unittest.TestCase):
    def test_table(self):
        t = P.per_key_table({"esc": "ff0000", "a": (0, 255, 0)})
        self.assertEqual(len(t), 576)
        self.assertEqual(t[4:8], h("01 ff 00 00"))  # Esc key_index 1
        self.assertEqual(t[56 * 4 : 56 * 4 + 4], h("38 00 ff 00"))  # A key_index 56
        self.assertEqual(t[574:], h("aa 55"))

    def test_steps(self):
        s = P.set_per_key_colors({"esc": "0000ff"}, brightness=3)
        self.assertEqual(s[2].data, padded(h("80 00 00 00 00 00 00 00 00 03 00 00 00 00 aa 55")))
        self.assertEqual(s[6].data, padded(h("04 23 00 00 00 00 00 00 09")))
        self.assertIsInstance(s[7], P.Bulk)
        self.assertEqual(len(s[7].data), 576)

    def test_roundtrip(self):
        t = P.per_key_table({"space": "abcdef"})
        self.assertEqual(P.parse_per_key_table(t)["space"], (0xAB, 0xCD, 0xEF))

    def test_merge_changes_only_listed_keys(self):
        current = {"esc": (1, 2, 3), "w": (0, 0xFD, 0), "q": (9, 9, 9)}
        out = P.merge_colors(current, {"w": "ff0000"})
        self.assertEqual(out, {"esc": (1, 2, 3), "w": (255, 0, 0), "q": (9, 9, 9)})

    def test_merge_uses_remembered_to_avoid_drift(self):
        current = {"esc": (0xFD, 0, 0), "q": (0x10, 0x10, 0x10)}
        remembered = {"esc": (0xFF, 0, 0), "q": (0xFF, 0xFF, 0xFF)}
        out = P.merge_colors(current, {}, remembered)
        self.assertEqual(out["esc"], (0xFF, 0, 0))  # read-back within tolerance
        self.assertEqual(out["q"], (0x10, 0x10, 0x10))  # changed elsewhere: keyboard wins

    def test_read_is_read_only(self):
        s = P.read_per_key_colors()
        self.assertEqual(s[0].header, padded(h("04 f5 00 00 00 00 00 00 09")))
        self.assertEqual(s[0].count, 9)


class Keymap(unittest.TestCase):
    def test_entries(self):
        self.assertEqual(P.entry_key("a"), h("02 00 04 00"))
        self.assertEqual(P.entry_key("cmd+c"), h("02 08 06 00"))
        self.assertEqual(P.entry_key("ctrl+shift+esc"), h("02 03 29 00"))
        self.assertEqual(P.entry_key("lctrl"), h("02 01 00 00"))  # modifier alone (0x418760)
        self.assertEqual(P.entry_disable(), h("05 03 00 00"))
        self.assertEqual(P.entry_media("play"), h("03 cd 00 00"))
        self.assertEqual(P.entry_media("volup"), h("03 e9 00 00"))
        self.assertEqual(P.entry_mouse("left"), h("01 01 01 00"))
        self.assertEqual(P.entry_mouse("wheeldown"), h("01 03 ff 00"))
        self.assertEqual(P.entry_macro(2, 1, 3), h("06 02 01 03"))

    def test_table_and_steps(self):
        s = P.set_keymap({"capslock": P.entry_key("lctrl")})
        self.assertEqual(s[1].data, padded(h("04 11 00 00 00 00 00 00 09")))
        t = s[2].data
        self.assertEqual(t[55 * 4 : 55 * 4 + 4], h("02 01 00 00"))  # CapsLock index 55
        self.assertEqual(t[574:], h("aa 55"))
        self.assertEqual(P.set_keymap({}, fn_layer=True)[1].data[1], 0x27)
        self.assertEqual([getattr(x, "ack", None) for x in s], [True, True, None, True, True])


class Settings(unittest.TestCase):
    def test_packet(self):
        s = P.set_settings(disable_gui=True, sleep="5m", response_level=3)
        self.assertEqual(s[1].data, padded(h("04 17 01 00 00 00 00 00 01")))
        d = s[2].data
        self.assertEqual(d[:9], h("00 01 01 00 00 00 02 00 03"))
        self.assertEqual(d[62:], h("aa 55"))
        self.assertEqual(len(s), 4)  # no 04 F0 for settings


class TimeSync(unittest.TestCase):
    def test_packet(self):
        s = P.sync_time(dt.datetime(2026, 11, 8, 9, 5, 7))  # a Sunday
        self.assertEqual(s[1].data, padded(h("04 28 00 00 00 00 00 00 01")))
        self.assertEqual(s[2].data[:11], h("00 01 5a 1a 0b 08 09 05 07 00 00"))
        self.assertEqual(s[2].data[62:], h("aa 55"))
        self.assertTrue(s[2].ack)


class Macros(unittest.TestCase):
    def test_blob(self):
        b = P.macro_blob([[("down", "a", 20), ("up", "a", 5)], []])
        self.assertEqual(b[0:4], h("90 01 00 00"))  # offset 400
        self.assertEqual(b[4:8], h("ff ff ff ff"))  # defined-but-empty slot
        self.assertEqual(b[8:12], bytes(4))  # unused slot
        self.assertEqual(b[400:402], h("04 00"))  # 4 records
        self.assertEqual(b[408:424], h("00 00 04 b0 14 00 00 50 00 00 04 30 0a 00 00 50"))
        end = 400 + 8 + 16
        self.assertEqual(len(b), (end // 64 + 2) * 64)
        self.assertEqual(b[-2:], h("aa 55"))

    def test_steps(self):
        s = P.set_macros([[("down", "a", 20)]])
        self.assertEqual(s[0], P.BEGIN_MACRO)
        self.assertEqual(s[1].data[:2], h("04 15"))
        self.assertEqual(s[1].data[8] * 64, len(s[3].data))


class Lcd(unittest.TestCase):
    def test_rgb565(self):
        self.assertEqual(P.rgb565(255, 0, 0), h("00 f8"))
        self.assertEqual(P.rgb565(0, 255, 0), h("e0 07"))
        self.assertEqual(P.rgb565(0, 0, 255), h("1f 00"))

    def test_blob_and_header(self):
        frame = P.rgb565(1, 2, 3) * (P.LCD_W * P.LCD_H)
        steps = P.upload_lcd([frame, frame], [100, 40], slot=0)
        total = 256 + 2 * 135 * 240 * 2
        chunks = -(-total // 4096)
        hdr = steps[1].data
        self.assertEqual(hdr, padded(h("04 72 01 00 00 00 00 00") + bytes([chunks & 0xFF, chunks >> 8])))
        self.assertEqual([s.ack for s in (steps[0], steps[1], steps[-1])], [True, True, True])
        self.assertEqual(steps[-1].data, padded(h("04 02")))
        lcd = [s for s in steps if isinstance(s, P.LcdChunk)]
        self.assertEqual(len(lcd), chunks)
        self.assertTrue(all(len(c.data) == 4096 for c in lcd))
        blob = b"".join(c.data for c in lcd)
        self.assertEqual(blob[:3], h("02 32 14"))  # 2 frames, 100/2, 40/2
        self.assertEqual(blob[3:256], b"\xff" * 253)  # unused header stays 0xFF (memset -1)
        self.assertEqual(blob[256:258], P.rgb565(1, 2, 3))
        self.assertEqual(blob[total:], b"\xff" * (len(blob) - total))  # tail padding 0xFF

    def test_slot_is_one_based_on_wire(self):
        frame = bytes(P.LCD_FRAME_BYTES)
        self.assertEqual(P.upload_lcd([frame], [100])[1].data[2], 1)  # app: GetCurSel()+1
        with self.assertRaises(ValueError):
            P.upload_lcd([frame], [100], slot=1)  # gif_count = 1

    def test_delay_byte(self):
        self.assertEqual(P.lcd_delay_byte(10), 5)
        self.assertEqual(P.lcd_delay_byte(2), 1)
        self.assertEqual(P.lcd_delay_byte(0), 1)
        self.assertEqual(P.lcd_delay_byte(5000), 255)

    def test_max_frames(self):
        frame = bytes(P.LCD_FRAME_BYTES)
        blob = P.lcd_blob([frame] * 150, [100] * 150)
        self.assertEqual(blob[0], 141)


class LcdImage(unittest.TestCase):
    def setUp(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("Pillow not installed")

    def test_pixel_order_top_down_row_major(self):
        from PIL import Image
        from aula_s75 import lcd
        im = Image.new("RGB", (P.LCD_W, P.LCD_H), (0, 0, 0))
        im.putpixel((0, 0), (255, 0, 0))  # top-left
        im.putpixel((1, 0), (0, 255, 0))  # next pixel in the top row
        im.putpixel((0, 1), (0, 0, 255))  # first pixel of the second row
        f = lcd.frame_to_rgb565(im)
        self.assertEqual(f[0:2], h("00 f8"))
        self.assertEqual(f[2:4], h("e0 07"))
        self.assertEqual(f[P.LCD_W * 2 : P.LCD_W * 2 + 2], h("1f 00"))

    def test_gif_roundtrip(self):
        import os
        import tempfile
        from PIL import Image
        from aula_s75 import lcd
        d = tempfile.mkdtemp()
        src = os.path.join(d, "a.gif")
        fr = [Image.new("RGB", (P.LCD_W, P.LCD_H), c) for c in [(255, 0, 0), (0, 0, 255)]]
        fr[0].save(src, save_all=True, append_images=fr[1:], duration=[120, 0], loop=0)
        frames, delays = lcd.load_frames(src, fit="contain")
        self.assertEqual(len(frames), 2)
        self.assertEqual(delays, [120, 10])  # 0 -> 10 ms like the app
        self.assertEqual(frames[0][:2], h("00 f8"))
        self.assertEqual(frames[1][:2], h("1f 00"))
        lcd.preview(frames, os.path.join(d, "p.gif"))

    def test_contain_never_upscales(self):
        from PIL import Image
        from aula_s75 import lcd
        small = Image.new("RGB", (10, 10), (255, 255, 255))
        out = lcd._place(small, "contain")
        self.assertEqual(out.size, (P.LCD_W, P.LCD_H))
        self.assertEqual(out.getpixel((0, 0)), (0, 0, 0))
        self.assertEqual(out.getpixel((P.LCD_W // 2, P.LCD_H // 2)), (255, 255, 255))
        self.assertEqual(out.getpixel((P.LCD_W // 2 - 8, P.LCD_H // 2)), (0, 0, 0))


class FakeHid:
    """Stands in for hid.device(): acknowledges everything, records traffic."""

    def __init__(self, table=None):
        self.sent, self.table, self.reads = [], table or bytes(576), 0
        self.mode = "ack"

    def send_feature_report(self, data):
        self.sent.append(bytes(data))
        if data[1:3] == b"\x04\xf5":
            self.mode = "readback"
            self.reads = -1
        return len(data)

    def get_feature_report(self, rid, n):
        if self.mode == "readback":
            self.reads += 1
            if self.reads == 0:
                return [0, 4, 0xF5, 0, 1] + [0] * 60
            chunk = self.table[(self.reads - 1) * 64 : self.reads * 64]
            if self.reads == 9:
                self.mode = "ack"
            return [0] + list(chunk)
        return [0, 0, 0, 0, 1] + [0] * 60

    def close(self):
        pass


class TransportLogic(unittest.TestCase):
    def make(self, fake):
        t = T.HidTransport(cmd_delay_ms=0)
        t.cmd = fake
        return t

    def test_light_wire_format(self):
        fake = FakeHid()
        self.make(fake).run(P.set_light_mode("static", color="00ff00"))
        self.assertTrue(all(len(x) == 65 and x[0] == 0 for x in fake.sent))
        self.assertEqual(fake.sent[2][1:5], h("01 00 ff 00"))

    def test_bulk_is_split(self):
        fake = FakeHid()
        self.make(fake).run(P.set_keymap({"a": P.entry_key("b")}))
        self.assertEqual(len(fake.sent), 1 + 1 + 9 + 1 + 1)

    def test_nack_raises(self):
        class Nack(FakeHid):
            def get_feature_report(self, rid, n):
                return [0, 0, 0, 0, 0] + [0] * 60
        with self.assertRaises(T.AulaError):
            self.make(Nack()).run([P.BEGIN])

    def test_readback(self):
        table = P.per_key_table({"esc": "123456"})
        fake = FakeHid(table)
        reads = self.make(fake).run(P.read_per_key_colors())
        self.assertEqual(P.parse_per_key_table(reads[0])["esc"], (0x12, 0x34, 0x56))

    def test_lcd_wire_format(self):
        class Lcd:
            def __init__(self):
                self.writes = []

            def write(self, data):
                self.writes.append(bytes(data))
                return len(data)

            def read(self, n, timeout):
                return []

            def close(self):
                pass

        fake, lcd = FakeHid(), Lcd()
        t = self.make(fake)
        t.lcd = lcd
        frame = P.rgb565(255, 0, 0) * (P.LCD_W * P.LCD_H)
        t.run(P.upload_lcd([frame], [100]))
        self.assertTrue(all(len(w) == 4097 and w[0] == 0 for w in lcd.writes))
        self.assertEqual(lcd.writes[0][1:3], h("01 32"))
        self.assertEqual(len(lcd.writes), -(-(256 + P.LCD_FRAME_BYTES) // 4096))
        self.assertEqual([x[1:3] for x in fake.sent], [h("04 18"), h("04 72"), h("04 02")])

    def _color_cli(self, argv, table, state=None):
        """Run `aula color ...` against FakeHid; return (written table, state file)."""
        fake = FakeHid(table)
        t = self.make(fake)

        @contextlib.contextmanager
        def device(args, need_lcd=False):
            yield t

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "colors.json")
            if state is not None:
                with open(path, "w") as f:
                    json.dump(state, f)
            with mock.patch.object(cli, "_device", device), mock.patch.object(cli, "COLOR_STATE", path):
                self.assertEqual(cli.main(["color"] + argv), 0)
            with open(path) as f:
                saved = json.load(f)
        # the 0x23 header is followed by the 9 table packets
        i = next(n for n, x in enumerate(fake.sent) if x[1:3] == h("04 23"))
        written = b"".join(x[1:] for x in fake.sent[i + 1 : i + 10])
        return P.parse_per_key_table(written), saved

    def test_color_keeps_other_keys(self):
        table = P.per_key_table({"esc": "fd0000", "w": "00fd00", "space": "0f0f0f"})
        written, saved = self._color_cli(["w=0000ff"], table,
                                         state={"esc": [255, 0, 0], "w": [0, 255, 0]})
        self.assertEqual(written["esc"], (255, 0, 0))  # remembered exact value
        self.assertEqual(written["space"], (15, 15, 15))  # kept from keyboard
        self.assertEqual(written["w"], (0, 0, 255))  # the one change
        self.assertEqual(saved["w"], [0, 0, 255])

    def test_color_replace_turns_others_off(self):
        table = P.per_key_table({"esc": "fd0000"})
        written, _ = self._color_cli(["--replace", "w=0000ff"], table)
        self.assertEqual(written["esc"], (0, 0, 0))
        self.assertEqual(written["w"], (0, 0, 255))

    def test_descriptor_parser(self):
        # vendor page, 64-byte feature report, 4096-byte output report
        desc = h("06 00 ff 09 01 a1 01 75 08 96 00 10 91 02 95 40 b1 02 c0")
        sizes = T._report_sizes(desc)
        self.assertEqual(sizes[("out", 0)], 4096)
        self.assertEqual(sizes[("feature", 0)], 64)


if __name__ == "__main__":
    unittest.main()
