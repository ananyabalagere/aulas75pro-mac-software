"""Tests that run on a real AULA S75 Pro connected by USB in wired mode.

They change the keyboard's lighting and screen, so they only run when asked:

    AULA_DEVICE_TESTS=1 .venv/bin/python3 -m unittest -v tests.test_device

Options (environment variables):
    AULA_VISUAL=1                 also ask you to confirm what the keyboard shows
    AULA_RESTORE_GIF=path.gif     upload this to the screen when the tests finish

Each command goes through the real CLI (`aula color`, `aula light`, `aula lcd`)
with strict acknowledgement checks: any command the keyboard doesn't
acknowledge fails the test. Colours are verified by reading them back from the
keyboard. Effects and the screen have no read-back, so beyond the
acknowledgements they can only be checked by eye (AULA_VISUAL=1).

The per-key colours are saved first and written back at the end, which leaves
the keyboard in per-key colour mode at brightness 5. The tests use a temporary
colour-state file, so ~/.config/aula-s75/colors.json is not touched.
"""

import contextlib
import functools
import io
import os
import tempfile
import time
import unittest
from unittest import mock

from aula_s75 import cli
from aula_s75 import protocol as P
from aula_s75 import transport as T
from aula_s75.layout import KEYS

RUN = os.environ.get("AULA_DEVICE_TESTS") == "1"
VISUAL = os.environ.get("AULA_VISUAL") == "1"
RESTORE_GIF = os.environ.get("AULA_RESTORE_GIF")
TOL = P.READBACK_TOLERANCE  # the keyboard reads ff back as fd

_original_colors = None
_tmp = None


def setUpModule():
    global _original_colors, _tmp
    if not RUN:
        raise unittest.SkipTest("device tests change the keyboard; set AULA_DEVICE_TESTS=1 to run them")
    if not any(d["product_id"] == T.PID_WIRED for d in T.list_interfaces()):
        raise RuntimeError("AULA S75 Pro not found: connect it by USB cable in wired mode")
    _tmp = tempfile.TemporaryDirectory()
    _original_colors = read_colors()


def tearDownModule():
    if _original_colors is not None:
        run(P.set_per_key_colors(_original_colors))
    if RESTORE_GIF:
        aula("lcd", RESTORE_GIF)
    if _tmp is not None:
        _tmp.cleanup()


# ---- helpers ---------------------------------------------------------------


def run(steps, lcd=False):
    """Send protocol steps over a fresh strict connection."""
    with T.HidTransport(strict=True) as t:
        t.open(need_lcd=lcd)
        return t.run(steps)


def read_colors():
    return P.parse_per_key_table(run(P.read_per_key_colors())[0])


def aula(*argv):
    """Run the real CLI with strict acks and a temporary colour-state file.
    Raises AssertionError with the CLI's error message if it fails."""
    err = io.StringIO()
    state = os.path.join(_tmp.name, "colors.json")
    with mock.patch.object(cli, "HidTransport", functools.partial(T.HidTransport, strict=True)), \
         mock.patch.object(cli, "COLOR_STATE", state), \
         contextlib.redirect_stderr(err):
        rc = cli.main(list(argv))
    if rc != 0:
        raise AssertionError(f"aula {' '.join(argv)} failed: {err.getvalue().strip()}")


def reset_state():
    with contextlib.suppress(FileNotFoundError):
        os.remove(os.path.join(_tmp.name, "colors.json"))


def confirm(question):
    if VISUAL:
        answer = input(f"\n{question} [y/n] ")
        if not answer.strip().lower().startswith("y"):
            raise AssertionError(f"not confirmed: {question}")


class ColorCase(unittest.TestCase):
    def assertColor(self, colors, key, expected):
        expected = P._rgb(expected)
        actual = colors[key]
        if any(abs(a - e) > TOL for a, e in zip(actual, expected)):
            self.fail(f"{key}: read back #{bytes(actual).hex()}, expected #{bytes(expected).hex()}")


# ---- per-key colours ---------------------------------------------------------


class Colors(ColorCase):
    def setUp(self):
        reset_state()

    def test_all_keys_one_colour(self):
        aula("color", "--all", "204080")
        colors = read_colors()
        for key in KEYS:
            self.assertColor(colors, key, "204080")
        confirm("Are all keys the same blue?")

    def test_every_key_its_own_colour(self):
        # A distinct colour per key catches keys written to the wrong index.
        pattern = {k: (idx * 2 % 256, 255 - idx, 0x55) for k, (_c, idx) in KEYS.items()}
        run(P.set_per_key_colors(pattern))
        colors = read_colors()
        for key, rgb in pattern.items():
            self.assertColor(colors, key, rgb)

    def test_single_key_keeps_others(self):
        aula("color", "--all", "204080", "w=00ff00")
        aula("color", "esc=ff0000")
        colors = read_colors()
        self.assertColor(colors, "esc", "ff0000")
        self.assertColor(colors, "w", "00ff00")
        for key in KEYS:
            if key not in ("esc", "w"):
                self.assertColor(colors, key, "204080")
        confirm("Is Esc red, W green and every other key blue?")

    def test_repeated_edits_do_not_dim_other_keys(self):
        aula("color", "--all", "ffffff")
        for c in ("ff0000", "00ff00", "0000ff", "ff00ff", "ffff00", "00ffff"):
            aula("color", f"esc={c}")
        colors = read_colors()
        self.assertColor(colors, "esc", "00ffff")
        for key in KEYS:
            if key != "esc":
                self.assertColor(colors, key, "ffffff")

    def test_single_key_after_effect_keeps_others(self):
        # A lighting effect in between must not lose the stored key colours.
        aula("color", "--all", "204080")
        aula("light", "static", "--color", "ff0000")
        aula("color", "esc=00ff00")
        colors = read_colors()
        self.assertColor(colors, "esc", "00ff00")
        for key in KEYS:
            if key != "esc":
                self.assertColor(colors, key, "204080")

    def test_replace_turns_other_keys_off(self):
        aula("color", "--all", "204080")
        aula("color", "--replace", "esc=ff0000")
        colors = read_colors()
        self.assertColor(colors, "esc", "ff0000")
        for key in KEYS:
            if key != "esc":
                self.assertColor(colors, key, "000000")
        confirm("Is only Esc lit (red) and every other key off?")

    def test_brightness_levels(self):
        for level in range(P.BRIGHTNESS_MAX + 1):
            with self.subTest(brightness=level):
                aula("color", "--all", "ffffff", "--brightness", str(level))
                time.sleep(0.5)
        confirm("Did the keys go from off to full brightness in steps?")


# ---- lighting effects ------------------------------------------------------------


class Effects(unittest.TestCase):
    def test_every_effect_acknowledged(self):
        for name in P.MODE_BY_NAME:
            with self.subTest(effect=name):
                aula("light", name, "--color", "00aaff")
                time.sleep(0.3)

    def test_static_colour(self):
        aula("light", "static", "--color", "0000ff")
        confirm("Are all keys solid blue?")

    def test_off(self):
        aula("light", "off")
        confirm("Are all key lights off?")

    def test_colourful_breath(self):
        aula("light", "breath", "--colorful", "--speed", "5")
        confirm("Are the keys breathing in changing rainbow colours?")

    def test_speeds(self):
        for speed in range(P.SPEED_MAX + 1):
            with self.subTest(speed=speed):
                aula("light", "breath", "--color", "ff0000", "--speed", str(speed))
                time.sleep(1.5)
        confirm("Did the red breathing get faster with each step?")


# ---- screen ------------------------------------------------------------------------


def _gif(path, colors, ms):
    from PIL import Image
    frames = [Image.new("RGB", (P.LCD_W, P.LCD_H), c) for c in colors]
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=ms, loop=0)
    return path


class Display(unittest.TestCase):
    def test_animation(self):
        path = _gif(os.path.join(_tmp.name, "rgb.gif"), ["red", "lime", "blue"], 500)
        aula("lcd", path)
        confirm("Is the screen cycling red, green, blue about twice a second?")

    def test_orientation(self):
        from PIL import Image, ImageDraw
        im = Image.new("RGB", (P.LCD_W, P.LCD_H), "black")
        ImageDraw.Draw(im).rectangle([0, 0, P.LCD_W - 1, P.LCD_H // 2 - 1], fill="white")
        ImageDraw.Draw(im).rectangle([0, 0, 20, 20], fill="red")
        path = os.path.join(_tmp.name, "orient.png")
        im.save(path)
        aula("lcd", path)
        confirm("Is the top half white with a red square in the top-left corner, "
                "and the bottom half black?")

    def test_maximum_frames(self):
        n = P.LCD_MAX_FRAMES
        shades = [(255 * i // (n - 1),) * 3 for i in range(n)]
        path = _gif(os.path.join(_tmp.name, "max.gif"), shades, 40)
        aula("lcd", path)
        confirm(f"Does the screen fade from black to white ({n} frames) and repeat?")


if __name__ == "__main__":
    unittest.main()
