# dccex-udp-mock-server

A mock DCC-EX command station that speaks the DCC-EX native protocol over UDP. Includes an interactive TUI for monitoring traffic, injecting commands, and observing async broadcasts — useful for developing and testing UDP clients without needing real hardware.

## Requirements

[uv](https://docs.astral.sh/uv/) — no other installation needed. Dependencies and Python version are managed via `pyproject.toml`.

## Quick start

```bash
uv sync       # one-time: create .venv and install dependencies
uv run dccex  # start the TUI
```

`uv run dccex` will auto-sync if dependencies are out of date, so the explicit `uv sync` is optional after the first run.

| Key | Action |
|---|---|
| `Ctrl+S` | Start / stop the server |
| `Ctrl+H` | Toggle help panel |
| `Ctrl+Q` | Quit |
| `Up` / `Down` | Walk back / forward through submitted command history |

Type `start` or press `Ctrl+S` to bring the server up. Once running, DCC-EX commands (`<s>`, `<1>`, `<t 3 64 1>`, etc.) can be typed directly into the input field and injected into the server.

## Connection details

| Parameter | Value |
|---|---|
| Transport | UDP |
| Host | `127.0.0.1` |
| Port | `2560` |
| Multicast group | `239.255.255.250` |
| Max command payload | 255 bytes |
| Max response payload | 1472 bytes |
| Encoding | ASCII |

## Protocol

All messages are ASCII strings enclosed in angle brackets: `<OPCODE params...>`

A single UDP payload may contain multiple concatenated responses:

```
<p1 MAIN><jC 9 30 1>
```

Parse by scanning for `<` / `>` pairs rather than assuming one response per packet.

### Discovery (required first step)

Send `<#>` as a unicast UDP packet to `127.0.0.1:2560` from the socket you intend to receive on.

- The server registers your `ip:port` and includes you in all subsequent async broadcasts.
- The server replies with a full status dump (same as `<s>`).

**You must send from the same socket/port you want to receive broadcasts on.**

### Async broadcasts

The server emits status updates to:
- UDP multicast group `239.255.255.250:2560`
- UDP unicast to every client that has sent a `<#>` probe

To receive multicast packets, join the group `239.255.255.250` on your socket before listening on port `2560`.

---

## Command reference

### `<#>` — Discovery probe

**Response:** full status string (same as `<s>`)

---

### `<s>` — Status query

**Response:**
```
<iDCC-EX V-5.7.0-DEMO / MEGA2560 / DEMO><p1 MAIN><p0 PROG><jC 9 30 1>
```

| Token | Meaning |
|---|---|
| `<i...>` | Version / identity string |
| `<p0\|1 MAIN>` | Main track power — `1` on, `0` off |
| `<p0\|1 PROG>` | Programming track power — `1` on, `0` off |
| `<jC H M rate>` | Fast clock — hour, minute, rate multiplier |

---

### `<1 [MAIN|PROG]>` — Power on

| Command | Effect |
|---|---|
| `<1>` | Main track on |
| `<1 MAIN>` | Main track on |
| `<1 PROG>` | Programming track on |

**Response:** `<p1 MAIN>` or `<p1 PROG>`

---

### `<0>` — Power off

Turn off all tracks.

**Response:** `<p0 MAIN><p0 PROG>`

---

### `<t CAB SPEED DIRECTION>` — Throttle

| Param | Type | Range | Notes |
|---|---|---|---|
| `CAB` | int | 1–9999 | DCC loco address |
| `SPEED` | int | -1–126 | 0 = stop, **-1 = emergency stop** |
| `DIRECTION` | int | 0 or 1 | 1 = forward, 0 = reverse |

**Example:** `<t 3 64 1>` — loco 3, half speed, forward  
**Example:** `<t 42 -1 1>` — emergency stop loco 42

The legacy 4-argument form `<t REGISTER CAB SPEED DIRECTION>` is also accepted; the register slot is parsed and discarded.

**Response:** `<T CAB SPEED DIRECTION>`

The async broadcast uses a DCC speed byte: `bit7=direction, bits6-0=speed step` where step 1 = e-stop.

---

### `<F CAB FUNC STATE>` — Set loco function

| Param | Type | Range | Notes |
|---|---|---|---|
| `CAB` | int | 1–9999 | DCC loco address |
| `FUNC` | int | 0–28 | Function number (F0 = headlight) |
| `STATE` | int | 0 or 1 | 1 = on, 0 = off |

**Example:** `<F 3 0 1>` — turn on F0 (headlight) for loco 3
**Example:** `<F 3 0 0>` — turn off F0

**Response:** *(none — silent on unicast, like the real CS)*

**Broadcast:** `<l CAB 0 SPEEDBYTE FUNCTIONS>` — updated function bitmask is broadcast to all clients.

The `FUNCTIONS` token is a 29-bit bitmask: bit `n` = state of `Fn`.

---

### `<f CAB BYTE1 [BYTE2]>` — Set loco function (legacy)

The raw DCC function-group instruction byte form, per NMRA S-9.2.1. Older clients (and JMRI in some configurations) emit this rather than `<F>`. Only the function bits addressed by the byte are rewritten; other functions retain their state.

| `BYTE1` range | Group | Function bits in `BYTE1` |
|---|---|---|
| `0x80`–`0x9F` (128–159) | F0–F4 | bit 4 = F0 (FL), bit 3 = F4, bit 2 = F3, bit 1 = F2, bit 0 = F1 |
| `0xB0`–`0xBF` (176–191) | F5–F8 | bits 0–3 = F5, F6, F7, F8 |
| `0xA0`–`0xAF` (160–175) | F9–F12 | bits 0–3 = F9, F10, F11, F12 |
| `0xDE` (222) + `BYTE2` | F13–F20 | `BYTE2` bits 0–7 = F13–F20 |
| `0xDF` (223) + `BYTE2` | F21–F28 | `BYTE2` bits 0–7 = F21–F28 |

**Example:** `<f 3 130>` — `130 = 0x82`, group 1, F2 on, all others in group 1 off (turns F0/headlight off, F2 on, leaves F5+ alone).

**Response:** *(none)*

**Broadcast:** `<l CAB 0 SPEEDBYTE FUNCTIONS>`

---

### `<- CAB>` — Forget / release loco

Removes the loco from the active roster.

**Response:** `<l CAB 0 1 0><- CAB>` — broadcast to all clients

---

### `<=>` — JOIN prog track to main

Joins the programming track to the main track (both become DCC MAIN).

**Response:** `<p1 JOIN>` — broadcast to all clients

---

### `<c>` — Current draw

Returns instantaneous current on the MAIN track.

**Response:** `<a MAIN mA>` (mock: 450 mA when on, 0 when off)

---

### `<T>` — List all turnouts

**Response:** one `<H id thrown>` token per turnout, concatenated.

```
<H 1 0><H 2 1><H 3 0><H 4 1><H 5 0>
```

`thrown`: `1` = thrown/diverging, `0` = closed/straight.

---

### `<T id>` — Query single turnout

**Response:** `<H id thrown>`

---

### `<T id state>` — Set turnout

| Param | Value |
|---|---|
| `id` | Turnout ID (1–5 in demo) |
| `state` | `1` = throw, `0` = close |

**Response:** `<H id thrown>` — broadcast to all clients

---

### `<J T>` — Turnout roster

Returns all turnouts with human-readable descriptions.

**Response:** one `<jT id thrown "name">` per turnout, terminated by `<jT>`

```
<jT 1 0 "Yard Entry"><jT 2 1 "Main Crossover"><jT 3 0 "Siding A"><jT 4 1 "Siding B"><jT 5 0 "Yard Exit"><jT>
```

---

### `<J G>` — Current gauge

Returns current draw and trip threshold for the MAIN track.

**Response:** `<jG MAIN mA tripThreshold>` (mock: `<jG MAIN 450 3000>`)

---

### `<S>` — Sensor list

**Response:** *(none — demo has no sensors)*

---

### `<Z>` — Output list

**Response:** *(none — demo has no outputs)*

---

### `<D>` — Version / diagnostic info

**Response:** `<iDCC-EX V-5.7.0-DEMO / MEGA2560 / DEMO>`

---

### Unknown commands

**Response:** `<X>`

---

## Async broadcast payload

The clock broadcast fires once per fast-clock minute:

```
<jC 9 31 1>
```

Format: `<jC HOUR MINUTE RATE>` where RATE is the fast-clock multiplier.

On startup the server emits initial power state:

```
<p1 MAIN><p0 PROG>
```

---

## Mock state

The server starts with this state, which is mutated by commands:

| Item | Initial value |
|---|---|
| Main track power | ON |
| Prog track power | OFF |
| Loco 3 | Stopped fwd, F0+F2 on |
| Loco 42 | Stopped fwd, F0 on |
| Loco 1225 | Stopped fwd, F0 on |
| Turnout 1 "Yard Entry" | Closed (0) |
| Turnout 2 "Main Crossover" | Thrown (1) |
| Turnout 3 "Siding A" | Closed (0) |
| Turnout 4 "Siding B" | Thrown (1) |
| Turnout 5 "Yard Exit" | Closed (0) |
| Fast clock | 08:00 rate×1 |
| Mock current (MAIN) | 450 mA |
