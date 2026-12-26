# Allied Signal Airbag (1F) Protocol Observations

This note records the protocol structure, hardware identifiers, register layout,
and offline emulator observations for the Allied Signal Airbag (1F) module
(Fiat part number `46408349`). No personal or vehicle-specific serial numbers
are included; examples use synthetic dates and serials.

## Unit Identifiers

| Field | Value |
| --- | --- |
| Family | Allied Signal Airbag (1F), single frontal driver stage |
| Fiat part number | `46408349` |
| Software version | `0.3` |
| Hardware version | `0.2` |
| ISO keyword | `55 A7 86 01 15 98` |
| Serial line | `1200` baud, `8N1` |
| 5-baud init byte | `0x80` (logical `0x00`, `7O1` odd parity) |

## Framing

Requests use complemented byte pairs `[cmd, ~cmd, arg, ~arg]`. No keyword ACK
(`~kw[2]`, `0x79`) is transmitted after the 6-byte ISO keyword.

| Operation | Request | Response |
| --- | --- | --- |
| Identify | `00 FF 0A F5` | 12 bytes (BCD date, 4-byte serial, 5-byte BCD Fiat part number) |
| Read register | `03 FC <reg> <~reg>` | `<reg> <~reg> <val> <~val>` |
| Clear errors | `04 FB 04 FB` | `04 FB FF 00` (~`560–610 ms` after last TX byte) |
| Unsupported / NAK | any unknown frame | `05 FA` |

Synthetic identify reply example (`01/01/1998`, serial `10203040`, P/N `46408349`):

```text
01 01 98 10 20 30 40 00 46 40 83 49
```

## Register Map

| Address | Meaning | Notes |
| --- | --- | --- |
| `0x01` | Write protect | `0x00` observed when unlocked |
| `0x02` | Airbag fault code | See fault table below |
| `0x03` | Defective index 1 | Extended index when `0x02 = 0x01` |
| `0x08` | Key ON since first failure | Increments per ignition-ON cycle while fault persists |
| `0x09` | Time elapsed 1 | Live counter; resets to `0x00` after `04 FB 04 FB` |
| `0x0B` | Pretensioner fault code | `0xFF` on driver-only units without pretensioners |
| `0x10..0x1B` | Primary 12-byte ID block | Date, serial, and Fiat part number |
| `0x20..0x2B` | Mirrored 12-byte ID block | Copy of `0x10..0x1B` |

On `46408349`, addresses `0x13` and `0x19` fall inside the `0x10..0x1B` ID block
and must not be treated as standalone fault or timer registers.

## Fault Codes (TRW2 / Allied 1F Table)

| Code | Meaning |
| --- | --- |
| `0x00` | No error |
| `0x01` | ECU fault |
| `0x02` | Positive signal of ignition circuit (short to battery) |
| `0x03` | Negative signal of ignition circuit (short to ground) |
| `0x04` | Driver side resistance out of tolerance |
| `0x05` | Passenger side resistance out of tolerance |
| `0x06` | Low battery voltage |
| `0x07` | Lamp circuit |
| `0x08` | Crash data present |
| `0x09` | Pretensioner short to battery |
| `0x0A` | Pretensioner short to ground |
| `0x0B` | Pretensioner driver side circuit interrupted |
| `0x0C` | Pretensioner passenger side circuit interrupted |
| `0x0D` | Pretensioner burst |
| `0xFF` | No fault / not fitted (pretensioner register `0x0B`) |

## Emulator Observations

Using `tools/allied1f_emu.py` with a local register dump:

- **Read sweep:** `0x00`, `0x01`, `0x02`, `0x04`, `0x05`, `0x06`, `0x0D`, `0x0E`,
  `0x1D`, `0x1E`, `0x1F`, `0x20`. Register `0x0B` was not included in the sweep.
- **Non-complemented read quirk (`0x1D..0x20`):** The diagnostic client sent
  `03 FC 1D F2`, `03 FC 1E F1`, `03 FC 1F F2`, and `03 FC 20 F1`, pairing
  `1D`/`1F` with `~0x0D` (`F2`) and `1E`/`20` with `~0x0E` (`F1`). The
  emulator's `--lenient-reads` option accepts these and recomputes the address
  complement in the response.
- **Clear frame:** Sending `04 FB 04 FB` is the entire clear request; with
  `--ack-clear` echoing the frame back, no follow-up write or login frame was
  sent and the read sweep resumed after ~`0.4 s`. On a `46408349` unit, the
  actual reply is `04 FB FF 00` (~`560–610 ms` after the final TX byte), and
  `0x09` resets to `0x00`. If the physical fault is still present, `0x02`
  immediately continues to report it.
- **Address complement handling:** On `46408349` units, the ECU accepts
  mismatched address complement bytes on `03 FC` reads (for example
  `03 FC 1C F5`) and replies with the recomputed complement (`1C E3 00 FF`).
- **Argument independence:** Varying register `0x02` across `0x01`, `0x02`,
  `0x04`, `0x05`, `0x06`, and `0x08` produced the same `04 FB 04 FB` frame in
  every case. With `0x02 = 0x00`, no clear frame was emitted.

## Tooling

See [`tools/README.md`](../tools/README.md) for build and usage instructions.

- `tools/allied1f_emu.py` — PTY/serial emulator replaying a local JSON register
  dump.
- `tools/vserial/vserial.c` and `tools/vserial/Makefile` — out-of-tree Linux
  virtual serial port pair driver.
- `tools/wine_serial_shim.c` — optional `LD_PRELOAD` `ioctl` wrapper for
  exposing a PTY as a serial port under Wine.
- `tests/test_allied1f_emu.py` — offline tests using a synthetic in-memory dump.
