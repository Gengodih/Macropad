"""Firmware updates: puts the pad into its built-in flash mode and writes the
firmware with esptool, with progress, time left and a cancel button.

The firmware ships with the app (resources/firmware):
    firmware.json   {"version": "2.0.0", "chip": "esp32s3",
                     "parts": [{"offset": "0x0", "file": "bootloader.bin", "sha256": "..."}, ...]}
Only bootloader, partition table, boot_app0 and the program are written, so
the pad's saved settings (its NVS area) stay as they are.

For developers, flash_new_board() does the very first install on a new
T-Display-S3 (or one with other firmware): optionally erases the whole flash
first, so nothing of the old firmware stays behind.
"""

import contextlib
import io
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from serial.tools import list_ports

from . import paths
from .device import ESPRESSIF_VID, ROM_BOOTLOADER_PID
from .updater import sha256_of

log = logging.getLogger("macropad.flash")

BAUD = 921600
_PERCENT = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
_WRITING = re.compile(r"Writing at 0x([0-9a-fA-F]+)")
# lines esptool prints once it talks to the chip (before that a retry is safe)
_CONNECTED = ("Connected to", "Chip type", "Chip is", "Stub flasher running", "Erasing", "Writing at",
              "Flash will be erased")


class FlashError(Exception):
    def __init__(self, message="", connected=False):
        super().__init__(message)
        self.connected = connected      # esptool reached the chip before it failed


@dataclass
class Bundle:
    version: str
    parts: list          # [(offset int, Path, size)]

    @property
    def total(self):
        return sum(size for _, _, size in self.parts)

    def estimate_seconds(self, erase=False) -> int:
        # restart + about 40 kB/s of compressed writing, plus reconnect;
        # erasing all 16 MB of the T-Display-S3 adds up to about half a minute
        return int(12 + self.total / 60000 + (35 if erase else 0))


def load_bundle(folder: Path | None = None) -> Bundle:
    folder = Path(folder or paths.firmware_dir())
    try:
        meta = json.loads((folder / "firmware.json").read_text("utf-8"))
        parts = []
        for p in meta["parts"]:
            f = folder / p["file"]
            if f.resolve().parent != folder.resolve():
                raise FlashError("firmware.json points outside its folder")
            if sha256_of(f) != str(p["sha256"]).lower():
                raise FlashError(f"{p['file']} is damaged (checksum)")
            parts.append((int(str(p["offset"]), 0), f, f.stat().st_size))
        if not parts:
            raise FlashError("firmware.json lists no files")
        return Bundle(str(meta["version"]), parts)
    except FlashError:
        raise
    except FileNotFoundError as e:
        raise FlashError("no firmware in this app build") from e
    except (OSError, KeyError, ValueError, TypeError) as e:
        raise FlashError(f"firmware files unreadable ({e})") from e


def rom_ports():
    """Espressif serial ports with product id 0x1001 (flash mode - or the pad itself)."""
    try:
        return [p.device for p in list_ports.comports()
                if p.vid == ESPRESSIF_VID and p.pid == ROM_BOOTLOADER_PID]
    except Exception:
        return []


def wait_for_rom_port(timeout=20.0, cancel=None, before=()):
    """After "!BOOT" the pad leaves (its port vanishes) and comes back in flash
    mode as a new COM port. A pad that already hangs in flash mode is found at once."""
    end = time.monotonic() + timeout
    before = list(before)
    if before:
        gone_by = time.monotonic() + 6.0          # first wait until the old port is gone
        while time.monotonic() < gone_by and set(before) & set(rom_ports()):
            if cancel is not None and cancel.is_set():
                return None
            time.sleep(0.2)
    seen_since = {}
    while time.monotonic() < end:
        if cancel is not None and cancel.is_set():
            return None
        now = time.monotonic()
        ports = rom_ports()
        for p in ports:
            seen_since.setdefault(p, now)
        for p in list(seen_since):
            if p not in ports:
                del seen_since[p]
        stable = [p for p, t in seen_since.items() if now - t >= 0.8]   # Windows finished setting it up
        if stable:
            new = [p for p in stable if p not in before]
            return (new or stable)[0]
        time.sleep(0.2)
    return None


def wait_port_free(port, timeout=8.0, cancel=None) -> bool:
    """True once the port can be opened. Right after another program (or the
    app's own link) closed it, Windows may still report it busy for a moment.
    DTR and RTS stay off, so a board in flash mode is not reset by this."""
    import serial
    end = time.monotonic() + timeout
    while True:
        if cancel is not None and cancel.is_set():
            return False
        ser = serial.Serial()
        ser.port = port
        ser.dtr = False
        ser.rts = False
        try:
            ser.open()
            ser.close()
            return True
        except (serial.SerialException, OSError) as e:
            if time.monotonic() >= end:
                log.info("%s stays busy: %s", port, e)
                return False
        time.sleep(0.3)


def port_busy_error(text) -> bool:
    t = str(text).lower()
    return "could not open port" in t or "permissionerror" in t or "zugriff verweigert" in t or "access is denied" in t


class _Capture(io.TextIOBase):
    """Collects esptool's output, turns its progress lines into a fraction and
    stops esptool (by raising) when the user cancels."""

    def __init__(self, parts, progress, cancel, stage=None):
        self.parts = sorted(parts, key=lambda x: x[0])
        self.total = max(1, sum(size for _, _, size in self.parts))
        self.progress, self.cancel, self.stage = progress, cancel, stage
        self.connected = False
        self._stage_now = ""
        self._writing = False
        self.tail = []
        self.start = time.monotonic()
        self.part = 0
        self._buf = ""

    def writable(self):
        return True

    def isatty(self):
        return False

    def write(self, text):
        if self.cancel is not None and self.cancel.is_set():
            raise FlashError("cancelled")
        self._buf += text
        while "\n" in self._buf or "\r" in self._buf:
            cut = min(i for i in (self._buf.find("\n"), self._buf.find("\r")) if i >= 0)
            line, self._buf = self._buf[:cut].strip(), self._buf[cut + 1:]
            if line:
                self._line(line)
        if len(self._buf) > 400:
            self._buf = self._buf[-200:]
        return len(text)

    def _line(self, line):
        self.tail = (self.tail + [line])[-15:]
        log.debug("esptool: %s", line)
        if not self.connected and any(k in line for k in _CONNECTED):
            self.connected = True
        if line.startswith("Erasing flash memory"):
            self._set_stage("erase")
        elif line.startswith("Writing at"):
            self._set_stage("write")
            if not self._writing:
                self._writing = True
                self.start = time.monotonic()      # time left counts from the first write, not the erase
        addr = _WRITING.search(line)
        if addr:
            a = int(addr.group(1), 16)
            for i, (offset, _, _) in enumerate(self.parts):
                if a >= offset:
                    self.part = i
        m = _PERCENT.search(line)
        if m and self.progress:
            pct = min(100.0, float(m.group(1)))
            done = sum(size for _, _, size in self.parts[:self.part]) + self.parts[self.part][2] * pct / 100
            frac = min(1.0, done / self.total)
            elapsed = time.monotonic() - self.start
            left = elapsed / frac - elapsed if frac > 0.05 else None
            self.progress(frac, left)

    def _set_stage(self, name):
        if name != self._stage_now:
            self._stage_now = name
            if self.stage:
                self.stage(name)

    def flush(self):
        pass


_esptool_lock = threading.Lock()


def flash(bundle: Bundle, port: str, progress=None, cancel=None, erase_all=False,
          before="no-reset", stage=None) -> None:
    """Writes the bundle with esptool (inside this process, so it works in the
    built app without a console). progress(fraction 0-1, seconds_left or None),
    stage("erase" | "write"). erase_all wipes the whole flash first (settings too)."""
    import esptool
    args = ["--chip", "esp32s3", "--port", port, "--baud", str(BAUD),
            "--before", before, "--after", "hard-reset", "write-flash", "-z"]
    if erase_all:
        args.append("--erase-all")
    for offset, f, _ in bundle.parts:
        args += [hex(offset), str(f)]
    log.info("Flashing on %s: %s", port, " ".join(args))
    cap = _Capture(bundle.parts, progress, cancel, stage)
    with _esptool_lock, contextlib.redirect_stdout(cap), contextlib.redirect_stderr(cap):
        try:
            esptool.main(args)
        except FlashError as e:
            raise FlashError(str(e), cap.connected) from None
        except SystemExit as e:
            if e.code not in (0, None):
                raise FlashError(_hint(cap.tail) or f"esptool stopped (code {e.code})", cap.connected) from None
        except Exception as e:   # esptool's FatalError and serial errors
            raise FlashError(str(e) or _hint(cap.tail) or type(e).__name__, cap.connected) from None
    log.info("esptool finished: %s", " | ".join(cap.tail[-3:]))
    if progress:
        progress(1.0, 0)


def flash_new_board(bundle: Bundle, port: str, progress=None, cancel=None, erase_all=True, stage=None) -> None:
    """Developer tool: first install on a board that does not run the Macro Pad
    firmware yet. A board put into flash mode by hand (BOOT + RST) is written
    straight away. A board that still runs other firmware over the chip's own
    USB port is first restarted into flash mode by esptool (second try)."""
    try:
        flash(bundle, port, progress, cancel, erase_all=erase_all, before="no-reset", stage=stage)
    except FlashError as e:
        if str(e) == "cancelled" or e.connected or (cancel is not None and cancel.is_set()):
            raise
        log.info("No answer in flash mode (%s) - trying again with a reset into flash mode", e)
        time.sleep(0.5)
        flash(bundle, port, progress, cancel, erase_all=erase_all, before="default-reset", stage=stage)


def _hint(tail):
    for t in reversed(tail):
        if "error" in t.lower() or "fail" in t.lower():
            return t
    return tail[-1] if tail else ""


def wait_for_pad(timeout=25.0, cancel=None) -> bool:
    """After flashing the pad restarts as a normal keyboard + serial port."""
    end = time.monotonic() + timeout
    time.sleep(1.5)                                 # the flash-mode port first has to go away
    while time.monotonic() < end:
        if cancel is not None and cancel.is_set():
            return False
        try:
            if any(p.vid == ESPRESSIF_VID for p in list_ports.comports()):
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False
