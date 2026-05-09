#!/usr/bin/env python3
"""
DCC-EX UDP Demo Server — Interactive TUI

Usage:  uv run dccex
"""

import logging
import os
import socket
import struct
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Header, Footer, Input, Static, RichLog
from textual.containers import Vertical

UDP_PORT     = 2560
MULTICAST_IP = "239.255.255.250"

# ── File logger ───────────────────────────────────────────────────────────────

LOG_PATH = Path(__file__).with_suffix(".log")

_file_logger = logging.getLogger("dccex")
_file_logger.setLevel(logging.DEBUG)
_fh = logging.FileHandler(LOG_PATH, encoding="utf-8")
_fh.setFormatter(logging.Formatter(
    fmt="%(asctime)s.%(msecs)03d  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
))
_file_logger.addHandler(_fh)

# ── State ─────────────────────────────────────────────────────────────────────

class DCCState:
    def __init__(self):
        self.power_main = True
        self.power_prog = False
        # Roster: cab -> {speed 0-126, direction 0|1, functions bitmask}
        self.throttles: dict[int, dict] = {
            3:    {"speed": 0,  "direction": 1, "functions": 0b00000101},  # F0+F2 on
            42:   {"speed": 0,  "direction": 1, "functions": 0b00000001},  # F0 on
            1225: {"speed": 0,  "direction": 1, "functions": 0b00000001},  # F0 on
        }
        # Turnouts: id -> thrown (True=diverging, False=straight)
        self.turnouts: dict[int, bool] = {
            1: False,
            2: True,
            3: False,
            4: True,
            5: False,
        }
        self.clock_time = 8 * 60   # 08:00
        self.clock_rate = 1
        self.joined = False
        self.current_main_ma = 450  # mock idle draw when power is on
        self.turnout_names: dict[int, str] = {
            1: "Yard Entry",
            2: "Main Crossover",
            3: "Siding A",
            4: "Siding B",
            5: "Yard Exit",
        }

state = DCCState()

# ── Command handler ───────────────────────────────────────────────────────────
# Returns (reply, broadcast):
#   reply     — sent unicast back to the requesting client
#   broadcast — multicast to all clients (None if no state change to announce)

Reply = str | None
Bcast = str | None

def _speed_byte(speed: int, direction: int) -> int:
    # DCC-EX <l> speed byte: bit7=direction, bits6-0=speed step (1=e-stop, 0=stop)
    if speed == -1:
        return (direction << 7) | 1   # emergency stop
    return (direction << 7) | speed

def handle_command(raw: bytes) -> tuple[Reply, Bcast]:
    text = raw.decode("ascii", errors="replace").strip()
    if not (text.startswith("<") and text.endswith(">")):
        return "<X>", None
    parts = text[1:-1].strip().split()
    if not parts:
        return "<X>", None
    op, params = parts[0], parts[1:]

    # ── Discovery / status ───────────────────────────────────────────────────
    if op == "#":
        return _status_response(), None
    if op == "s":
        return _status_response(), None

    # ── Power ────────────────────────────────────────────────────────────────
    if op == "0":
        state.power_main = False
        state.power_prog = False
        # Real CS broadcasts global <p0> when all tracks are off
        pkt = "<p0 MAIN><p0 PROG><p0>"
        return pkt, pkt

    if op == "1":
        target = params[0].upper() if params else "MAIN"
        if target == "MAIN" or not params:
            state.power_main = True
        elif target == "PROG":
            state.power_prog = True
        else:
            return "<X>", None
        # Build per-track response, add global <p1> if all tracks are now on
        parts_out = []
        if state.power_main:
            parts_out.append("<p1 MAIN>")
        if state.power_prog:
            parts_out.append("<p1 PROG>")
        if state.power_main and state.power_prog:
            parts_out.append("<p1>")
        pkt = "".join(parts_out)
        return pkt, pkt

    # ── Throttle ─────────────────────────────────────────────────────────────
    if op == "t":
        try:
            if len(params) == 4:       # legacy: <t REGISTER CAB SPEED DIR>
                cab, speed, direction = int(params[1]), int(params[2]), int(params[3])
            elif len(params) == 3:     # modern: <t CAB SPEED DIR>
                cab, speed, direction = int(params[0]), int(params[1]), int(params[2])
            else:
                return "<X>", None
            loco = state.throttles.setdefault(cab, {"speed": 0, "direction": 1, "functions": 0})
            loco["speed"]     = -1 if speed == -1 else max(0, min(126, speed))
            loco["direction"] = direction & 1
            sb = _speed_byte(loco["speed"], loco["direction"])
            reply     = f"<T {cab} {loco['speed']} {loco['direction']}>"
            broadcast = f"<l {cab} 0 {sb} {loco['functions']}>"
            return reply, broadcast
        except ValueError:
            return "<X>", None

    # ── Function set (modern: <F CAB FUNC STATE>) ────────────────────────────
    # FUNC 0-28, STATE 0|1. Real CS replies silently and broadcasts the
    # updated <l> token.
    if op == "F":
        try:
            if len(params) != 3:
                return "<X>", None
            cab, func, value = int(params[0]), int(params[1]), int(params[2])
            if not (0 <= func <= 28):
                return "<X>", None
            loco = state.throttles.setdefault(cab, {"speed": 0, "direction": 1, "functions": 0})
            if value:
                loco["functions"] |= (1 << func)
            else:
                loco["functions"] &= ~(1 << func)
            sb = _speed_byte(loco["speed"], loco["direction"])
            return None, f"<l {cab} 0 {sb} {loco['functions']}>"
        except ValueError:
            return "<X>", None

    # ── Function set (legacy: <f CAB BYTE [BYTE2]>) ──────────────────────────
    # Raw DCC function-group instruction byte (NMRA S-9.2.1):
    #   100x xxxx  Group 1  F0(FL)=bit4 F4=bit3 F3=bit2 F2=bit1 F1=bit0
    #   1011 xxxx  Group 2  F5..F8  = bits 0..3
    #   1010 xxxx  Group 3  F9..F12 = bits 0..3
    #   1101 1110 + BYTE2   F13..F20 = byte2 bits 0..7
    #   1101 1111 + BYTE2   F21..F28 = byte2 bits 0..7
    # Only the addressed Fn bits in `functions` are rewritten; others survive.
    if op == "f":
        try:
            if not (2 <= len(params) <= 3):
                return "<X>", None
            cab = int(params[0])
            b1  = int(params[1]) & 0xFF
            b2  = (int(params[2]) & 0xFF) if len(params) == 3 else None

            if 0x80 <= b1 <= 0x9F:                    # Group 1: F0..F4
                mask = 0x1F
                new  =  ((b1 >> 4) & 1) << 0          # F0
                new |=  ((b1 >> 0) & 1) << 1          # F1
                new |=  ((b1 >> 1) & 1) << 2          # F2
                new |=  ((b1 >> 2) & 1) << 3          # F3
                new |=  ((b1 >> 3) & 1) << 4          # F4
            elif 0xB0 <= b1 <= 0xBF:                  # Group 2: F5..F8
                mask = 0xF << 5
                new  = (b1 & 0x0F) << 5
            elif 0xA0 <= b1 <= 0xAF:                  # Group 3: F9..F12
                mask = 0xF << 9
                new  = (b1 & 0x0F) << 9
            elif b1 == 0xDE and b2 is not None:       # F13..F20
                mask = 0xFF << 13
                new  = b2 << 13
            elif b1 == 0xDF and b2 is not None:       # F21..F28
                mask = 0xFF << 21
                new  = b2 << 21
            else:
                return "<X>", None

            loco = state.throttles.setdefault(cab, {"speed": 0, "direction": 1, "functions": 0})
            loco["functions"] = (loco["functions"] & ~mask) | new
            sb = _speed_byte(loco["speed"], loco["direction"])
            return None, f"<l {cab} 0 {sb} {loco['functions']}>"
        except ValueError:
            return "<X>", None

    # ── Turnouts ─────────────────────────────────────────────────────────────
    if op == "T":
        if not params:                 # <T> list all
            pkt = "".join(f"<H {tid} {int(t)}>" for tid, t in state.turnouts.items())
            return pkt or "<X>", None
        try:
            tid = int(params[0])
            if len(params) == 1:       # <T id> query
                thrown = state.turnouts.get(tid, False)
                return f"<H {tid} {int(thrown)}>", None
            state.turnouts[tid] = int(params[1]) != 0
            pkt = f"<H {tid} {int(state.turnouts[tid])}>"
            return pkt, pkt
        except ValueError:
            return "<X>", None

    # ── Diagnostic ───────────────────────────────────────────────────────────
    if op == "D":
        return "<iDCC-EX V-5.7.0-DEMO / MEGA2560 / DEMO>", None

    # ── JOIN prog to main ────────────────────────────────────────────────────
    if op == "=":
        state.joined = True
        state.power_main = True
        pkt = "<p1 JOIN>"
        return pkt, pkt

    # ── Current meter ────────────────────────────────────────────────────────
    if op == "c":
        ma = state.current_main_ma if state.power_main else 0
        return f"<a MAIN {ma}>", None

    # ── Sensor list (empty in demo) ──────────────────────────────────────────
    if op == "S":
        return None, None

    # ── Output list (empty in demo) ──────────────────────────────────────────
    if op == "Z":
        return None, None

    # ── Forget / release loco ────────────────────────────────────────────────
    if op == "-":
        try:
            if not params:
                return "<X>", None
            cab = int(params[0])
            state.throttles.pop(cab, None)
            pkt = f"<l {cab} 0 1 0><- {cab}>"
            return pkt, pkt
        except ValueError:
            return "<X>", None

    # ── J-command family ─────────────────────────────────────────────────────
    if op == "J":
        if not params:
            return "<X>", None
        subcmd = params[0].upper()

        if subcmd == "T":   # Turnout roster with descriptions
            entries = "".join(
                f'<jT {tid} {int(thrown)} "{state.turnout_names.get(tid, f"Turnout {tid}")}">'
                for tid, thrown in state.turnouts.items()
            )
            return entries + "<jT>", None

        if subcmd == "G":   # Current gauge / trip threshold
            ma = state.current_main_ma if state.power_main else 0
            return f"<jG MAIN {ma} 3000>", None

        return "<X>", None

    return "<X>", None


def _status_response() -> str:
    h, m = divmod(state.clock_time % 1440, 60)
    locos = "".join(
        f"<l {cab} 0 {_speed_byte(t['speed'], t['direction'])} {t['functions']}>"
        for cab, t in state.throttles.items()
    )
    turnouts = "".join(f"<H {tid} {int(thrown)}>" for tid, thrown in state.turnouts.items())
    return (
        f"<iDCC-EX V-5.7.0-DEMO / MEGA2560 / DEMO>"
        f"<p{'1' if state.power_main else '0'} MAIN>"
        f"<p{'1' if state.power_prog else '0'} PROG>"
        f"<jC {h} {m} {state.clock_rate}>"
        f"{locos}"
        f"{turnouts}"
    )

# ── UDP Server ────────────────────────────────────────────────────────────────

class DCCEXUdpServer:
    def __init__(self, port=UDP_PORT, multicast_ip=MULTICAST_IP, on_event=None):
        self.port         = port
        self.multicast_ip = multicast_ip
        self._on_event    = on_event or (lambda *a: None)
        self._sock        = None
        self._mcast_sock  = None
        self._clients: dict[str, tuple[str, int]] = {}
        self._lock        = threading.Lock()
        self._running     = False

    @property
    def is_running(self) -> bool:
        return self._running

    def get_clients(self) -> list[str]:
        with self._lock:
            return list(self._clients.keys())

    def _emit(self, kind: str, detail: str, addr: tuple | None = None):
        self._on_event(kind, detail, addr)

    def _remember_client(self, ip: str, port: int):
        key = f"{ip}:{port}"
        is_new = False
        with self._lock:
            if key not in self._clients:
                self._clients[key] = (ip, port)
                is_new = True
        if is_new:
            self._emit("connect", key)

    def _multicast(self, payload: str):
        if not self._running or self._mcast_sock is None:
            return
        data = payload.encode("ascii")
        try:
            self._mcast_sock.sendto(data, (self.multicast_ip, self.port))
            self._emit("broadcast", payload)
        except (OSError, AttributeError):
            pass
        with self._lock:
            clients = list(self._clients.values())
        for ip, port in clients:
            try:
                self._mcast_sock.sendto(data, (ip, port))
            except OSError:
                pass

    def _recv_loop(self):
        while self._running:
            try:
                data, addr = self._sock.recvfrom(1472)
            except socket.timeout:
                continue
            except OSError:
                break
            ip, port = addr
            if ip == self.multicast_ip or ip == "255.255.255.255":
                continue
            text = data.decode("ascii", errors="replace").strip()
            self._emit("rx", text, addr)
            if text == "<#>":
                self._remember_client(ip, port)
            reply, broadcast = handle_command(data)
            if reply:
                self._sock.sendto(reply.encode("ascii"), addr)
                self._emit("tx", reply, addr)
            if broadcast:
                self._multicast(broadcast)

    def _clock_loop(self):
        # Mirrors broadcastClockTime: advances the fast clock by 1 minute per
        # (60 / rate) real seconds and broadcasts <jC time rate> each tick.
        # Stops when rate is 0 (clock paused). Matches real CS behaviour —
        # the clock only broadcasts when it actually changes.
        while self._running:
            rate = state.clock_rate
            if rate > 0:
                time.sleep(60.0 / rate)
                if not self._running:
                    break
                state.clock_time = (state.clock_time + 1) % 1440
                h, m = divmod(state.clock_time, 60)
                pkt = f"<jC {h} {m} {state.clock_rate}>"
                self._multicast(pkt)
                self._emit("clock", pkt, None)
            else:
                time.sleep(1.0)

    def _broadcast_startup_power(self):
        # Real CS calls broadcastPower() at the end of setup(), which emits
        # per-track power state. We replicate the MAIN/PROG subset.
        payload = (
            f"<p{'1' if state.power_main else '0'} MAIN>"
            f"<p{'1' if state.power_prog else '0'} PROG>"
        )
        self._multicast(payload)

    def execute(self, command: str) -> str | None:
        reply, broadcast = handle_command(command.encode("ascii"))
        self._multicast(broadcast or reply or "")
        return reply

    def start(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except AttributeError:
            pass
        s.bind(("", self.port))
        mreq = struct.pack("4sL", socket.inet_aton(self.multicast_ip), socket.INADDR_ANY)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        s.settimeout(1.0)
        self._sock = s
        ms = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        ms.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        ms.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 0)
        self._mcast_sock = ms
        self._running = True
        threading.Thread(target=self._recv_loop,  daemon=True, name="udp-recv").start()
        threading.Thread(target=self._clock_loop, daemon=True, name="udp-clock").start()
        # Mirrors CommandDistributor::broadcastPower() called at end of setup()
        t = threading.Timer(0.1, self._broadcast_startup_power)
        t.daemon = True
        t.start()

    def stop(self):
        self._running = False
        if self._sock:
            self._sock.close()
            self._sock = None
        if self._mcast_sock:
            self._mcast_sock.close()
            self._mcast_sock = None
        with self._lock:
            self._clients.clear()

# ── Help content ─────────────────────────────────────────────────────────────

HELP_STOPPED = """\
[bold]Server[/bold]
  [cyan]start[/cyan]               Start the UDP server
  [cyan]quit[/cyan]                Exit\
"""

HELP_RUNNING = """\
[bold]Server[/bold]
  [cyan]stop[/cyan]                Stop the server
  [cyan]status[/cyan]              Power state, clock, client list
  [cyan]clients[/cyan]             List discovered clients
  [cyan]quit[/cyan]                Exit

[bold]DCC-EX commands[/bold]  (type directly and press Enter)
  [yellow]<#>[/yellow]                   Discovery probe — register for broadcasts
  [yellow]<s>[/yellow]                   Full status query
  [yellow]<1>[/yellow]  [yellow]<1 MAIN>[/yellow]  [yellow]<1 PROG>[/yellow]   Power on
  [yellow]<0>[/yellow]                   Power off all tracks
  [yellow]<=> [/yellow]                  JOIN prog track to main
  [yellow]<c>[/yellow]                   Current draw (mA) on MAIN
  [yellow]<t CAB SPD DIR>[/yellow]       Throttle  SPD 0-126  -1=e-stop  DIR 1=fwd 0=rev
  [yellow]<F CAB FN STATE>[/yellow]      Set function (modern)  FN 0-28  STATE 1=on 0=off
  [yellow]<f CAB B1 [B2]>[/yellow]       Set function (legacy)  raw DCC instruction byte(s)
  [yellow]<- CAB>[/yellow]               Forget / release loco
  [yellow]<T>[/yellow]                   List all turnouts
  [yellow]<T id>[/yellow]                Query single turnout
  [yellow]<T id s>[/yellow]              Set turnout  s=1 throw  s=0 close
  [yellow]<J T>[/yellow]                 Turnout roster with descriptions
  [yellow]<J G>[/yellow]                 Current gauge readings
  [yellow]<S>[/yellow]                   Sensor list (empty in demo)
  [yellow]<Z>[/yellow]                   Output list (empty in demo)
  [yellow]<D>[/yellow]                   Version / diagnostic info\
"""

# ── TUI ──────────────────────────────────────────────────────────────────────

LOG_STYLES = {
    "connect":   ("green",   "CONNECT"),
    "rx":        ("cyan",    "RX     "),
    "tx":        ("yellow",  "TX     "),
    "broadcast": ("magenta", "BCAST  "),
    "system":    ("blue",    "SYSTEM "),
}


class DccexApp(App):
    CSS = """
    Screen { layers: base; }

    #log {
        height: 1fr;
        border: solid $panel-lighten-2;
        scrollbar-gutter: stable;
    }

    #help-panel {
        display: none;
        height: auto;
        max-height: 20;
        border: solid $accent;
        background: $surface;
        padding: 1 2;
    }

    #status-bar {
        height: 1;
        background: $panel;
        padding: 0 1;
        color: $text-muted;
    }

    Input {
        height: 3;
    }
    """

    BINDINGS = [
        Binding("ctrl+s", "toggle_server", "Start/Stop"),
        Binding("ctrl+h", "toggle_help",   "Help"),
        Binding("ctrl+q", "quit",          "Quit"),
        Binding("up",     "history_prev",  "History prev", show=False),
        Binding("down",   "history_next",  "History next", show=False),
    ]

    TITLE = "DCC-EX UDP Demo Server"

    def __init__(self):
        super().__init__()
        self.server: DCCEXUdpServer | None = None
        self._ui_thread_id: int | None = None
        # Shell-style command history. _index is the current position when
        # walking back through history; None means "not navigating, the input
        # holds an in-progress draft." _draft preserves whatever the user had
        # typed before pressing Up so it can be restored when they walk past
        # the newest entry.
        self._history: list[str] = []
        self._history_index: int | None = None
        self._history_draft: str = ""

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Vertical():
            yield RichLog(id="log", wrap=True, highlight=False, markup=True)
            yield Static(id="help-panel", markup=True)
            yield Static(id="status-bar", markup=True)
            yield Input(id="cmd", placeholder="command or <DCC-EX>  —  Ctrl+H for help")
        yield Footer()

    def on_mount(self) -> None:
        self._ui_thread_id = threading.get_ident()
        self.query_one("#cmd", Input).focus()
        self._refresh_status()
        _file_logger.info("=== session started (pid %d) ===", os.getpid())
        self.add_log("system", f"Ready. Port {UDP_PORT}  Multicast {MULTICAST_IP}. Log → {LOG_PATH}", None)

    # ── Server lifecycle ──────────────────────────────────────────────────────

    def action_toggle_server(self) -> None:
        if self.server and self.server.is_running:
            self.server.stop()
            self.add_log("system", "Server stopped.", None)
        else:
            self.server = DCCEXUdpServer(on_event=self._on_server_event)
            self.server.start()
            self.add_log("system", f"Server started — port {UDP_PORT}  multicast {MULTICAST_IP}", None)
        self._refresh_status()
        self._refresh_help()

    # ── Help panel ────────────────────────────────────────────────────────────

    def action_toggle_help(self) -> None:
        panel = self.query_one("#help-panel", Static)
        panel.display = not panel.display
        if panel.display:
            self._refresh_help()

    def _refresh_help(self) -> None:
        running = self.server is not None and self.server.is_running
        self.query_one("#help-panel", Static).update(HELP_RUNNING if running else HELP_STOPPED)

    # ── Status bar ────────────────────────────────────────────────────────────

    def _refresh_status(self) -> None:
        bar = self.query_one("#status-bar", Static)
        running = self.server is not None and self.server.is_running
        if running:
            clients = self.server.get_clients()
            main = "ON" if state.power_main else "OFF"
            prog = "ON" if state.power_prog else "OFF"
            h, m = divmod(state.clock_time % 1440, 60)
            clock = f"{h:02d}:{m:02d}" + (f" ×{state.clock_rate}" if state.clock_rate != 1 else "")
            bar.update(
                f"[green]●[/green] Running  │  Clients: {len(clients)}  │  "
                f"Main: {main}  Prog: {prog}  │  "
                f"Clock: {clock}  │  "
                f"Port {UDP_PORT}  ·  {MULTICAST_IP}"
            )
        else:
            bar.update(f"[red]○[/red] Stopped  │  Port {UDP_PORT}  ·  {MULTICAST_IP}")

    # ── Log ───────────────────────────────────────────────────────────────────

    def _on_server_event(self, kind: str, detail: str, addr: tuple | None) -> None:
        # Server callbacks come from two places: background threads
        # (recv_loop, clock_loop) and — when the user injects a command via
        # the input bar — the UI thread itself, through server.execute().
        # call_from_thread raises if invoked from the UI thread, so dispatch
        # directly when we're already on it.
        on_ui = threading.get_ident() == self._ui_thread_id
        dispatch = (lambda fn, *a: fn(*a)) if on_ui else self.call_from_thread
        if kind == "clock":
            dispatch(self._refresh_status)
            return
        dispatch(self.add_log, kind, detail, addr)
        if kind in ("connect", "broadcast"):
            dispatch(self._refresh_status)

    def add_log(self, kind: str, detail: str, addr: tuple | None) -> None:
        log = self.query_one("#log", RichLog)
        ts = datetime.now().strftime("%H:%M:%S")
        color, label = LOG_STYLES.get(kind, ("white", kind.upper().ljust(7)))
        addr_str_plain = f"  {addr[0]}:{addr[1]}" if addr else ""
        addr_str_rich  = f"  [dim]{addr[0]}:{addr[1]}[/dim]" if addr else ""
        log.write(f"[dim]{ts}[/dim]  [{color}]{label}[/{color}]{addr_str_rich}  {detail}")
        _file_logger.info("[%s]%s  %s", label.strip(), addr_str_plain, detail)

    # ── Input ─────────────────────────────────────────────────────────────────

    def on_input_submitted(self, event: Input.Submitted) -> None:
        line = event.value.strip()
        event.input.clear()
        if line:
            # Collapse consecutive duplicates, like bash with HISTCONTROL=ignoredups
            if not self._history or self._history[-1] != line:
                self._history.append(line)
            self._history_index = None
            self._history_draft = ""
            self._handle_command(line)

    # ── Command history (Up/Down) ─────────────────────────────────────────────

    def action_history_prev(self) -> None:
        if not self._history:
            return
        inp = self.query_one("#cmd", Input)
        if self._history_index is None:
            self._history_draft = inp.value
            self._history_index = len(self._history) - 1
        elif self._history_index > 0:
            self._history_index -= 1
        inp.value = self._history[self._history_index]
        inp.cursor_position = len(inp.value)

    def action_history_next(self) -> None:
        if self._history_index is None:
            return
        inp = self.query_one("#cmd", Input)
        if self._history_index < len(self._history) - 1:
            self._history_index += 1
            inp.value = self._history[self._history_index]
        else:
            inp.value = self._history_draft
            self._history_index = None
            self._history_draft = ""
        inp.cursor_position = len(inp.value)

    def _handle_command(self, line: str) -> None:
        running = self.server is not None and self.server.is_running
        cmd = line.lower()

        if cmd in ("quit", "exit", "q"):
            self.exit()
            return

        if cmd == "start":
            if running:
                self.add_log("system", "Server is already running.", None)
            else:
                self.action_toggle_server()
            return

        if cmd == "stop":
            if not running:
                self.add_log("system", "Server is not running.", None)
            else:
                self.action_toggle_server()
            return

        if cmd == "status":
            if not running:
                self.add_log("system", "Server is not running.", None)
            else:
                clients = self.server.get_clients()
                h, m = divmod(state.clock_time % 1440, 60)
                self.add_log("system",
                    f"Main: {'ON' if state.power_main else 'OFF'}  "
                    f"Prog: {'ON' if state.power_prog else 'OFF'}  │  "
                    f"Clock: {h:02d}:{m:02d} rate×{state.clock_rate}  │  "
                    f"Clients: {clients or 'none'}", None)
            return

        if cmd == "clients":
            if not running:
                self.add_log("system", "Server is not running.", None)
            else:
                clients = self.server.get_clients()
                if clients:
                    for c in clients:
                        self.add_log("system", c, None)
                else:
                    self.add_log("system", "No clients discovered yet.", None)
            return

        if line.startswith("<") and line.endswith(">"):
            if not running:
                self.add_log("system", "Server is not running — use 'start' first.", None)
            else:
                response = self.server.execute(line)
                if response:
                    self.add_log("broadcast", response, None)
            return

        self.add_log("system", f"Unknown: {line!r}  —  Ctrl+H for help.", None)

    def on_unmount(self) -> None:
        if self.server and self.server.is_running:
            self.server.stop()
        _file_logger.info("=== session ended ===")


LOCK_FILE = Path(__file__).with_suffix(".lock")

def _acquire_lock() -> bool:
    if LOCK_FILE.exists():
        try:
            pid = int(LOCK_FILE.read_text().strip())
            os.kill(pid, 0)   # signal 0: check existence only, raises if dead
            print(f"dccex_cli is already running (PID {pid}). Exiting.")
            return False
        except (ProcessLookupError, PermissionError):
            pass  # stale lock — process is gone, take it over
    LOCK_FILE.write_text(str(os.getpid()))
    return True

def _release_lock() -> None:
    try:
        LOCK_FILE.unlink()
    except FileNotFoundError:
        pass

def main() -> None:
    if not _acquire_lock():
        sys.exit(1)
    try:
        DccexApp().run()
    finally:
        _release_lock()


if __name__ == "__main__":
    main()
