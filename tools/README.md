# Allied Signal Airbag (1F) Simulator Tools

Offline tooling for testing `iawscan` and other K-line diagnostic clients
without connecting to a vehicle.

## Contents

- `allied1f_emu.py` — Allied Signal Airbag (1F) emulator that replays a JSON
  register dump over a pseudo-terminal or serial port and logs wire traffic.
- `vserial/` — out-of-tree Linux kernel module creating a virtual serial port
  pair (`/dev/ttyVS0` <-> `/dev/ttyVS1`) for clients that reject PTYs.
- `wine_serial_shim.c` — optional `LD_PRELOAD` `ioctl` shim that makes a Linux
  PTY answer standard serial `ioctl` requests under Wine.

## 1. Run the Emulator (`allied1f_emu.py`)

Quick offline self-check (no hardware or root required):

```bash
python3 tools/allied1f_emu.py selftest
```

Built-in pseudo-terminal mode (prints the tester-side `/dev/pts/N` path):

```bash
python3 tools/allied1f_emu.py serve --pty --dump /path/to/dump.json --keyword-interval 1.0
```

Bind to an existing serial/virtual port (for example `/dev/ttyVS1`):

```bash
python3 tools/allied1f_emu.py serve --port /dev/ttyVS1 --dump /path/to/dump.json --keyword-interval 1.0
```

Useful options:

- `--dump PATH` — JSON register dump to serve (default: `sessions/allied1f-dump.json`).
- `--keyword-delay S` — seconds before emitting the first ISO keyword (default: `2.2`).
- `--keyword-interval S` — repeat the ISO keyword while the link is idle (useful when a client cannot send a 5-baud break over a PTY).
- `--lenient-reads` — answer `03 FC <reg> <~reg>` reads even if the address complement byte does not match (recomputes the complement in the reply).
- `--ack-clear` — experimental: echo `04 FB 04 FB` back to observe whether a client sends any follow-up frame.
- `--no-echo` — disable single-wire K-line byte echo.
- `--log DIR` — write `wire.jsonl` under `DIR/emulator-<timestamp>/`.

## 2. Build and Load the Virtual Serial Pair (`vserial/`)

Requires Linux kernel headers matching the running kernel:

```bash
cd tools/vserial
make
sudo insmod vserial.ko
```

This creates `/dev/ttyVS0` <-> `/dev/ttyVS1`. Point the diagnostic client at
`/dev/ttyVS0` and run the emulator on `/dev/ttyVS1`.

To unload and clean build artifacts:

```bash
sudo rmmod vserial
make clean
```

## 3. Build the Wine Serial Shim (`wine_serial_shim.c`)

Compile without libc headers to match the Wine process width:

```bash
# 32-bit
gcc -m32 -shared -fPIC -O2 -nostdlib -o wine_serial_shim32.so tools/wine_serial_shim.c

# 64-bit
gcc -shared -fPIC -O2 -nostdlib -o wine_serial_shim64.so tools/wine_serial_shim.c
```

Run with the Wine COM port symlinked to the tester end of the PTY:

```bash
LD_PRELOAD="$PWD/wine_serial_shim32.so" WINE_SERIAL_SHIM_LOG=1 \
  WINEPREFIX=/path/to/wineprefix wine /path/to/diagnostic_tool.exe
```

Set `WINE_SERIAL_SHIM_LOG=1` only when you want every intercepted `ioctl` logged
to `stderr`.

## 4. Run the Offline Tests

```bash
python3 -m unittest tests/test_allied1f_emu.py -v
```
