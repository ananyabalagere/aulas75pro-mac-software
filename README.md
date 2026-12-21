# aulas75pro-mac-software

A macOS command-line tool for the AULA S75 Pro keyboard. AULA's configuration
app is Windows-only, so this tool sends the same USB commands, recovered by
disassembling the Windows driver.

It covers lighting effects, per-key colours, key remapping, the screen
animation, the screen clock, macros and system settings. Not yet tested on a
keyboard: `settings`, `macros`, and `color` keeping the colours of keys you
don't list.

## Setup

```bash
git clone https://github.com/ananyabalagere/aulas75pro-mac-software.git
cd aulas75pro-mac-software
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

Connect the keyboard by USB cable in wired mode. Bluetooth has no
configuration channel, and the 2.4 GHz dongle uses a protocol this tool
doesn't implement.

## Usage

Run `./aula <command>`. Add `--dry-run` before the command to print the packets
instead of sending them, and `-h` after it for its options.

```bash
./aula keys                                  # key names
./aula modes                                 # lighting effect names

./aula light static --color 00aaff --brightness 4
./aula light breath --colorful --speed 2

./aula color esc=ff0000 w=00ff00             # change these keys, keep the rest
./aula color --all ffffff                    # set every key
./aula read-colors                           # show the stored key colours

./aula remap capslock=key:lctrl f1=media:play
./aula remap --fn-layer q=media:prev

./aula lcd animation.gif --preview check.gif # preview the screen image
./aula lcd animation.gif                     # upload (up to 141 frames)
./aula time-sync                             # set the screen clock
```

`remap` replaces the whole layer: any key you don't list goes back to its
default. `color` always sets the brightness (`--brightness`, default 5).

## Tests

The tests run on the connected keyboard and change its lighting and screen, so
they only run with `AULA_DEVICE_TESTS=1`:

```bash
AULA_DEVICE_TESTS=1 .venv/bin/python3 -m unittest -v tests.test_device
```

They cover per-key colours, lighting effects and the screen. A test fails if
the keyboard doesn't acknowledge a command, and colours are read back and
compared. Effects and the screen can't be read back; add `AULA_VISUAL=1` to
confirm them by eye.

Your key colours are restored afterwards. Add
`AULA_RESTORE_GIF=/path/to/your.gif` to restore your screen animation too.

Protocol details are documented in `aula_s75/protocol.py`.
