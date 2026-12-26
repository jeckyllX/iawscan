# iawscan

> **Disclaimer:** This software is experimental. Do not use it on your vehicle if you do not know what you are doing. Active diagnostic commands (clearing fault codes, actuator tests, adjustments, and raw writes) can energize or modify ECU state; verify preconditions and proceed at your own risk.

Python library and CLI for diagnosing, reading, testing, and resetting pre-EOBD Magneti Marelli and Weber-Marelli IAW ECUs on Linux using a KKL 409.1 USB cable and a Fiat 3-pin adapter.

Protocol timings, ECU definitions, decoding formulas, Active Diagnostic Mode (ADM) sequences, and session recording formats match `IAW Scan 2` (`IES2`) and `IAW Scan 3` (`iaw-scan-3`).

## Supported ECUs

| `--ecu` ID | ECU | Typical Vehicles |
| --- | --- | --- |
| `iaw18fd` (default) | Magneti Marelli IAW-18FD / 1G7 MPI | `176B9.000` (1.2 16V FIRE), `IAW-1G7SD` / `IAW-1G7SP` |
| `iaw18f` | Magneti Marelli IAW-8F / 18F MPI | Punto 75 1.2 8V, Delta/Dedra 1.8, Alfa 145/146 1.3 |
| `iaw16f` | Magneti Marelli IAW-6F / 16F SPI | Lancia Y 1.2 SPI, Cinquecento, Seicento, Punto 55/60, Panda |
| `iaw8f_68` | Magneti Marelli IAW-8F.68 MPI | Alfa 33 1360 MPI |
| `iaw04k` | Weber-Marelli IAW-04K.P8 MPI | Delta/Dedra/Coupe 2.0 8V/16V/Turbo, Alfa 155 Q4 |
| `code` | FIAT CODE Immobiliser | Standalone immobilizer fault and error-counter queries |
| `auto` | Auto-detection | Probes ISO and CODRIC across supported engine ECUs |

Standard ELM327 adapters cannot speak this protocol (1200 baud wake-up followed by 7680 baud passive and active diagnostics). Use a dumb FTDI or CH340 VAG-COM KKL 409.1 cable.

## Linux Setup

1. Grant serial port access to your user and log out and back in:
   ```bash
   sudo usermod -aG dialout "$USER"
   ```
2. Connect the Fiat 3-pin diagnostic plug in the engine bay, then attach the adapter's red and black clips to the 12 V battery (+12 V and ground). The 3-pin plug on 1990s Fiat and Lancia cars does not supply power to the KKL interface.
3. Verify the KKL cable before starting diagnostics:
   ```bash
   python3 -m iawscan ports
   python3 -m iawscan cable-test
   ```
4. Optional for FTDI cables (improves polling speed on Linux by lowering the USB serial latency timer from 16 ms to 1 ms):
   ```bash
   echo 'ACTION=="add", SUBSYSTEM=="usb-serial", DRIVER=="ftdi_sio", ATTR{latency_timer}="1"' | sudo tee /etc/udev/rules.d/60-iaw-kkl.rules
   sudo udevadm control --reload-rules
   ```

## Safe Post-Repair Fault Clearing

Follow this sequence after new parts are fitted so you keep a record of old faults, verify sensor readings, and erase stored errors safely:

1. **Key ON (MAR), engine OFF.** Leave the gearbox in neutral and the parking brake set.
2. **Record the baseline state before clearing anything:**
   ```bash
   python3 -m iawscan diagnose --record ./sessions
   ```
   This saves `session.json` and `events.jsonl` in `./sessions/` so you know which faults were active (`A`), verified (`V`), or only stored (`S`) from before the repair.
3. **Check key-ON, engine-OFF sensor plausibility** in the `diagnose` output:
   - `Battery Voltage`: at least `12.0 V` (if below `11.5 V`, charge the battery first so communication does not drop mid-command).
   - `Water Temperature` and `Air Temperature`: plausible ambient/engine temperature, not stuck at `-40 °C` or maxed out.
   - `Manifold Absolute Pressure`: near atmospheric pressure (~`950–1030 hPa`) with the engine stopped.
   - `Throttle Opening Angle`: smooth increase when pressing the accelerator pedal (`iawscan live --params throttle --count 10`).
   - `Engine Running`: `No`. (`iawscan` refuses `clear`, `test`, and `adjust` if `Engine Running` is `Yes`, unless `--force` is passed.)
4. **Clear stored fault codes and re-read immediately:**
   ```bash
   python3 -m iawscan clear --verify --record ./sessions
   ```
   Type `yes` at the confirmation prompt. Wait for the ECU to return `0xFF` (`Fault codes cleared.`), then confirm the post-clear fault table shows no remaining codes.
5. **Run a power-latch cycle and warm-up check:**
   - Turn the ignition key **OFF** and wait 15 seconds so the ECU completes its power-latch save.
   - Start the engine, let it idle to normal operating temperature (~`85–90 °C`), and check for returning faults:
     ```bash
     python3 -m iawscan codes
     ```
   - If an **active (`A`)** fault returns immediately, the underlying sensor, actuator, wiring, or connector fault is still present and clearing alone will not remove it.
6. **Optional adaptation resets (only if needed):**
   - Do **not** run adaptation resets unless idle speed or mixture stays erratic after replacing the idle stepper motor, lambda probe, throttle potentiometer, or injectors.
   - To reset learned idle stepper or fuel trim values (ignition ON, engine OFF):
     ```bash
     python3 -m iawscan adjust step-reset
     python3 -m iawscan adjust trim-reset
     ```
   - After resetting adaptations, turn ignition OFF for 15 seconds, start the engine from cold without touching the accelerator pedal, and let it idle until the cooling fan cycles on so the ECU relearns idle and lambda trims.

## CLI Reference

```bash
# Port and ECU inspection (offline except info/diagnose/codes/live)
python3 -m iawscan ports
python3 -m iawscan ecus
python3 -m iawscan tests
python3 -m iawscan adjusts
python3 -m iawscan live --list-params

# Read and diagnose (default --ecu iaw18fd; use --ecu auto to auto-detect)
python3 -m iawscan info
python3 -m iawscan diagnose
python3 -m iawscan codes [--all] [--watch]
python3 -m iawscan live --params rpm,water_temp,battery --count 5
python3 -m iawscan live --count 0 --record ./sessions

# Active Diagnostic Mode (write operations; engine must be stopped)
python3 -m iawscan clear --verify
python3 -m iawscan test fuel-pump
python3 -m iawscan adjust trim-reset
python3 -m iawscan adjust trim-set --ecu iaw16f --value 128

# Persistent interactive shell
python3 -m iawscan shell --record ./sessions

# Offline simulation mode
python3 -m iawscan --sim diagnose
python3 -m iawscan --sim shell

# Airbag diagnostics (Allied Signal 1F / FIAT-9141 / KWP-71, cabin 3-pin plug)
python3 -m iawscan airbag info --protocol auto --record ./sessions
python3 -m iawscan airbag faults --protocol auto --record ./sessions
python3 -m iawscan airbag faults --protocol allied1f
python3 -m iawscan airbag faults --sim --json

# Clear Allied Signal Airbag (1F) fault memory (write operation; key ON, engine OFF)
python3 -m iawscan airbag clear --protocol allied1f --record ./sessions
python3 -m iawscan airbag clear --protocol allied1f --sim --yes --json
```

Pass `--compat` if a USB-serial adapter drops frames (increases inter-byte polling delay from `4 ms` to `20 ms`). Pass `--json` on supported commands for machine-readable output.

## Airbag Diagnostics (`allied1f`, `FIAT-9141`, `KWP-71`)

`iawscan airbag` supports three legacy K-line protocols over the same KKL USB cable and Fiat 3-pin adapter:

- **`allied1f` (Allied Signal Airbag 1F / TRW2 family, `1200` baud `8N1`):** Uses 5-baud slow init (`0x80` = logical `0x00` with `7O1` odd parity), receives the 6-byte ISO keyword without sending a `~kw[2]` ACK, and frames requests as complemented byte pairs:
  - Identify: `00 FF 0A F5` -> 12-byte BCD date, serial, and Fiat part number.
  - Read byte: `03 FC <reg> <~reg>` -> `<reg> <~reg> <val> <~val>` (`0x01` write protect, `0x02` airbag fault, `0x03` defective index 1, `0x08` key ON since first failure, `0x09` time elapsed 1, `0x0B` pretensioner fault).
  - Clear errors (write operation, `iawscan airbag clear`): sends the single 4-byte frame `04 FB 04 FB`, waits up to `1.5 s` for the `04 FB FF 00` ACK (~`560–610 ms` on `46408349`), pauses `0.4 s`, clears any trailing buffered bytes, and re-reads the fault registers. Skips sending when `0x02` is already `0x00` unless `--force` is passed.
- **`fiat9141` / `kwp71` (read-only):** Block-exchange transport supporting only passive block titles (`0x00 RequestID`, `0x06 Disconnect`, `0x07 ReadTroubleCodes`, `0x09 Empty ACK`). Erase (`0x05`), memory write, and actuator opcodes are rejected by the transport.

Safety and connection notes:

- **Physical connection:** Connect the 3-pin adapter to the dedicated cabin Airbag 3-pin plug (yellow sleeve, 2 wires: White/Red K-line and Black/Violet ground; the 3rd pin is blanked). Supply `+12 V` and ground to the adapter clips and turn ignition to **MAR (ON)** with the engine **OFF**.
- **Write gating:** `CMD_CLEAR_ERRORS` (`0x04`) stays outside `READ_ONLY_CMDS`, so read-only calls (`info`, `faults`) cannot emit it. `airbag clear` requires interactive confirmation (or `--yes`) and refuses non-interactive real-hardware runs without `--yes`.
- **Wire capture:** Pass `--record ./sessions` to save `session.json` and `wire.jsonl` with raw init, keyword, request, and reply bytes.

## Hardware Verification Status

Verified on real hardware using an FTDI FT232R VAG-COM KKL 409.1 USB cable and a Fiat 3-pin adapter with 12 V battery clips:

- **Engine ECU (`IAW-18FD/1G7`):** Verified `cable-test` (`1200` and `7680` baud echo), `diagnose`, `codes`, `clear --verify` (with a 15 s key-OFF power-latch cycle to clear the stored flag), running-engine `live` capture, and session recording (`session.json`, `events.jsonl`, `data.csv`).
- **Airbag ECU (`Allied Signal Airbag (1F)` / `46408349`):** Verified `airbag info`, `airbag faults`, and `airbag clear` at `1200` baud (`5-baud 0x80` -> `55 A7 86 01 15 98`, no `0x79` ACK, `00 FF 0A F5` identify, `03 FC <reg> <~reg>` register reads with TRW2 fault decoding, and `04 FB 04 FB` -> `04 FB FF 00` clear ACK with `0x09` reset to `0x00` and `0x08` tracking key-ON cycles since failure).

## Safety Guardrails & Hazardous Commands

`iawscan` enforces hardware guardrails on active/write commands (`clear`, `test`, `adjust`, `raw`):

- **Engine-stopped check:** `clear`, `adjust`, and engine-off actuator tests block automatically if the ECU reports `Engine Running = Yes` (override only with `--force`).
- **ECU identity & family check:** Write commands refuse to run if the ECU did not identify itself (`ISO`/`CODRIC` missing) or if the detected ISO belongs to an incompatible ECU command family (e.g. `iaw04k` vs `iaw18fd`).
- **Low-voltage protection:** Battery voltage below `11.5 V` prints a warning; below `11.0 V` blocks write/active commands to avoid corrupting EEPROM/session state mid-command.
- **Raw query range lock:** `iawscan raw` only accepts passive bytes (`0x00..0x7F`) by default; bytes `>= 0x80` (which enter Active Diagnostic Mode or trigger actuators) are rejected unless `--unsafe` is passed and confirmed.
- **Hazardous actuators & toggles:**
  - `injectors` / `injector` / `injector1..4`: Pulses injectors with the engine stopped; repeated runs can flood cylinders (hydrolock or catalyst damage).
  - `coil1` / `coil2`: Fires high-voltage ignition sparks; shock and fire hazard if fuel vapors are present.
  - `fuel-pump`: Runs the pump up to 30 s and pressurizes fuel lines; verify no fuel leaks first.
  - `toggle-trim-ac` / `toggle-step-ac`: Toggles autocalibration ON/OFF rather than resetting it; use `trim-reset` or `step-reset` instead unless you intend to disable autocalibration.
  - Interactive CLI runs require typing the exact command key (for example `injectors`) to confirm hazardous commands, and non-interactive runs refuse writes unless `--yes` is passed.

## Python Library Example

```python
from iawscan import connect

with connect(ecu="iaw18fd") as session:
    summary = session.diagnose()
    for note in summary.notes:
        print(note)
    for fault in summary.faults.engine:
        print(fault.name, fault.active, fault.stored, fault.cause)
```

## Offline Tooling & Protocol Notes

- [`docs/allied1f-protocol.md`](docs/allied1f-protocol.md) — Allied Signal Airbag (1F) / `46408349` framing, register map, fault-code table, and emulator observations.
- [`tools/README.md`](tools/README.md) — build and usage instructions for `tools/allied1f_emu.py`, the out-of-tree Linux virtual serial pair driver (`tools/vserial/`), and the optional Wine `ioctl` shim (`tools/wine_serial_shim.c`).

## Project Layout

- `iawscan/` — protocol transports (`protocol.py`, `fiat9141.py`, `allied1f.py`), ECU profiles (`ecus/`), session orchestration (`session.py`, `airbag.py`), recording (`recorder.py`), and CLI (`cli.py`).
- `tests/` — offline unit tests and mock-serial simulations (including `tests/test_allied1f_emu.py` using a synthetic dump).
- `docs/` — protocol documentation.
- `tools/` — offline emulator, virtual serial driver, and PTY `ioctl` shim.

## Tests

```bash
python3 -m unittest discover -s tests -v
python3 -m unittest tests/test_allied1f_emu.py -v
```
