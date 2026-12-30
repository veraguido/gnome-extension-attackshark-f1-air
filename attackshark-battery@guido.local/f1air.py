#!/usr/bin/env python3
"""Attack Shark F1 Air (Compx VID 3554) helper: status, settings and live events.

Usage:
  f1air.py status            print the full state as one JSON line
  f1air.py dpi-stage N       switch to DPI stage N (1-based), print the new state
  f1air.py rate HZ           set the polling rate (125..8000), print the new state
  f1air.py watch             long-running: print a JSON state line on start and on
                             every change; accepts commands on stdin, one per line:
                             "dpi-stage N", "rate HZ", "refresh"

Every JSON line is a full state object. In watch mode it may carry an "event"
field naming what triggered it: "dpi", "rate", "battery", "online", "profile",
"command", or "error".

Protocol (taken from the official web driver, controlhub.top/AttackShark):
all traffic is HID report 0x08 on USB interface 1, 16 data bytes:
  [cmd, status, addrHi, addrLo, len, data x10, checksum]
where the checksum makes (0x08 + sum(16 bytes)) & 0xff == 0x55.
  0x01 handshake   -> resp[9] cid, resp[10] mid, resp[11] connection type
  0x03 online      -> resp[5] == 1 when the mouse is connected to the dongle
  0x04 battery     -> resp[5] %, resp[6] charging, resp[7:9] mV (BE);
                      if resp[9] == 1 the level is in resp[10]
  0x07 write flash -> data = [value, 0x55 - value] at addr
  0x08 read flash  -> data at addr, up to 10 bytes per request
  0x0a status      -> sent by the device on its own; resp[5] flags:
                      1 DPI stage, 2 polling rate, 4 profile, 64 battery
  0x12 / 0x1d      -> mouse / dongle firmware version (resp[5].resp[6])
Settings in flash are stored as value bytes followed by 0x55 - value.
"""
import glob
import json
import os
import random
import select
import sys
import time

VENDOR = "00003554"
RID = 0x08

CMD_HANDSHAKE = 0x01
CMD_ONLINE = 0x03
CMD_BATTERY = 0x04
CMD_WRITE = 0x07
CMD_READ = 0x08
CMD_STATUS = 0x0A
CMD_MOUSE_VERSION = 0x12
CMD_DONGLE_VERSION = 0x1D

ADDR_RATE = 0
ADDR_STAGE_COUNT = 2
ADDR_CURRENT_STAGE = 4
ADDR_DPI_3955 = 0x1B00  # 8 stages x 6 bytes (PAW3955 layout)

FLAG_DPI = 0x01
FLAG_RATE = 0x02
FLAG_PROFILE = 0x04
FLAG_BATTERY = 0x40

RATES = [125, 250, 500, 1000, 2000, 4000, 8000]
# Connection type from the handshake -> (wired, max polling rate).
CONNECTION = {
    0: (False, 1000), 1: (False, 4000), 4: (False, 2000), 5: (False, 8000),
    2: (True, 1000), 3: (True, 8000),
}

ONLINE_POLL = 20       # seconds between "is the mouse awake?" checks
BATTERY_POLL = 300     # seconds between battery reads (events cover the rest)
FLOOD_LIMIT = 500      # non-0x08 reports per second before falling back to polling


class DeviceGone(Exception):
    pass


def find_device():
    """Return the hidraw node of the configuration interface, or None."""
    for d in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            with open(d + "/device/uevent") as f:
                if f"HID_ID=0003:{VENDOR}:" not in f.read():
                    continue
            with open(d + "/device/report_descriptor", "rb") as f:
                desc = f.read()
        except OSError:
            continue
        if b"\x85\x08" in desc:  # declares report ID 0x08
            return "/dev/" + os.path.basename(d)
    return None


def rate_from_code(code):
    if not code:
        return None
    return code * 2000 // 16 if code >= 16 else 1000 // code


def code_from_rate(hz):
    return 1000 // hz if hz <= 1000 else hz * 16 // 2000


def decode_dpi_3955(b, flags):
    raw = b[0] | (b[1] << 8) | (((flags >> 2) & 3) << 16)
    dpi = raw + 1
    if flags & 1:
        dpi *= 2
    if flags & 2:
        dpi *= 2
    return dpi


class Mouse:
    def __init__(self, path):
        self.path = path
        try:
            self.fd = os.open(path, os.O_RDWR)
        except PermissionError:
            raise
        except OSError as e:
            raise DeviceGone(str(e))
        self.events = []        # status flags received while waiting for replies
        self.noise = 0          # non-0x08 reports seen in the current second
        self.noise_since = time.monotonic()
        self.flooded = False

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass

    # -- low level -------------------------------------------------------
    def _send(self, payload):
        p = list(payload) + [0] * (15 - len(payload))
        p.append((0x55 - RID - sum(p)) & 0xFF)
        try:
            os.write(self.fd, bytes([RID] + p))
        except OSError as e:
            raise DeviceGone(str(e))

    def _read_report(self):
        try:
            d = os.read(self.fd, 64)
        except OSError as e:
            raise DeviceGone(str(e))
        if len(d) >= 17 and d[0] == RID:
            return d[1:17]
        now = time.monotonic()
        if now - self.noise_since >= 1:
            self.noise, self.noise_since = 0, now
        self.noise += 1
        if self.noise > FLOOD_LIMIT:
            self.flooded = True
        return None

    def pump(self):
        """Read one pending report; queue it if it is a status event."""
        r = self._read_report()
        if r is not None and r[0] == CMD_STATUS:
            self.events.append(r[5])

    def _request(self, payload, match, timeout=0.6, tries=2):
        for _ in range(tries):
            self._send(payload)
            deadline = time.monotonic() + timeout
            while (left := deadline - time.monotonic()) > 0:
                ready, _, _ = select.select([self.fd], [], [], left)
                if not ready:
                    break
                r = self._read_report()
                if r is None:
                    continue
                if r[0] == CMD_STATUS and payload[0] != CMD_STATUS:
                    self.events.append(r[5])
                    continue
                if match(r):
                    return r
        return None

    def command(self, cmd, data=()):
        return self._request([cmd, 0, 0, 0, len(data), *data], lambda r: r[0] == cmd)

    def read(self, addr, n):
        out = bytearray()
        while n > 0:
            k = min(n, 10)
            a = addr + len(out)
            r = self._request(
                [CMD_READ, 0, a >> 8, a & 0xFF, k],
                lambda r, a=a: r[0] == CMD_READ and ((r[2] << 8) | r[3]) == a,
            )
            if r is None:
                return None
            out += r[5:5 + k]
            n -= k
        return bytes(out)

    def read_setting(self, addr):
        b = self.read(addr, 2)
        if b and (b[0] + b[1]) & 0xFF == 0x55:
            return b[0]
        return None

    def write_setting(self, addr, value):
        r = self._request(
            [CMD_WRITE, 0, addr >> 8, addr & 0xFF, 2, value, (0x55 - value) & 0xFF],
            lambda r: r[0] == CMD_WRITE and ((r[2] << 8) | r[3]) == addr,
        )
        return r is not None

    # -- queries ----------------------------------------------------------
    def handshake(self):
        r = self.command(CMD_HANDSHAKE, [random.randrange(256) for _ in range(4)] + [0] * 4)
        if r is None:
            return {}
        return {"cid": r[9], "mid": r[10], "type": r[11]}

    def online(self):
        r = self.command(CMD_ONLINE)
        if r is None:
            raise DeviceGone("no response from dongle")
        return r[5] == 1

    def battery(self):
        r = self.command(CMD_BATTERY)
        if r is None or r[1] != 0:
            return None
        return {
            "level": r[10] if r[9] == 1 else r[5],
            "charging": r[6] == 1,
            "voltage": (r[7] << 8) | r[8],
        }

    def version(self, cmd):
        r = self.command(cmd)
        if r is None or r[1] != 0:
            return None
        return f"v{r[5]}.{r[6]:02x}"

    def dpi(self):
        count = self.read_setting(ADDR_STAGE_COUNT)
        current = self.read_setting(ADDR_CURRENT_STAGE)
        block = self.read(ADDR_DPI_3955, 48)
        if count is None or current is None or block is None:
            return None
        count = max(1, min(count, 8))
        stages = []
        for i in range(count):
            b = block[i * 6:i * 6 + 6]
            if b[:5] == b"\xff" * 5:
                return None  # not the PAW3955 layout
            stages.append(decode_dpi_3955(b, b[4]))
        return {"stages": stages, "current": min(current, count - 1)}

    def rate(self):
        return rate_from_code(self.read_setting(ADDR_RATE))


class State:
    """Collects everything the extension shows; refreshed piecewise."""

    def __init__(self):
        self.data = {"found": False}

    def emit(self, event=None, **extra):
        out = dict(self.data, **extra)
        if event:
            out["event"] = event
        sys.stdout.write(json.dumps(out) + "\n")
        sys.stdout.flush()

    def reset(self, found):
        self.data = {"found": found}

    def refresh(self, m, info, full=True):
        d = self.data
        d["found"] = True
        d["online"] = m.online()
        wired, max_rate = CONNECTION.get(info.get("type"), (False, 1000))
        d["wired"] = wired
        d["rates"] = [r for r in RATES if r <= max_rate]
        if full or "dongle_version" not in d:
            d["dongle_version"] = m.version(CMD_DONGLE_VERSION)
        if not d["online"]:
            return
        self.refresh_battery(m)
        if full or "mouse_version" not in d or d["mouse_version"] is None:
            d["mouse_version"] = m.version(CMD_MOUSE_VERSION)
        self.refresh_dpi(m)
        self.refresh_rate(m)

    def refresh_battery(self, m):
        b = m.battery()
        if b:
            self.data.update(b)

    def refresh_dpi(self, m):
        dpi = m.dpi()
        if dpi:
            self.data["dpi_stages"] = dpi["stages"]
            self.data["dpi_stage"] = dpi["current"]
            self.data["dpi"] = dpi["stages"][dpi["current"]]

    def refresh_rate(self, m):
        rate = m.rate()
        if rate:
            self.data["rate"] = rate


def open_mouse():
    path = find_device()
    if path is None:
        return None, None
    m = Mouse(path)
    return m, m.handshake()


def apply_command(m, state, words):
    """Run one settings command. Returns an error string or None."""
    if not words:
        return "empty command"
    if not m.online():
        return "mouse is asleep or off"
    if words[0] == "dpi-stage" and len(words) == 2 and words[1].isdigit():
        stages = state.data.get("dpi_stages") or []
        n = int(words[1])
        if not 1 <= n <= max(len(stages), 1):
            return f"stage must be 1..{len(stages)}"
        if not m.write_setting(ADDR_CURRENT_STAGE, n - 1):
            return "write failed"
        state.refresh_dpi(m)
        return None
    if words[0] == "rate" and len(words) == 2 and words[1].isdigit():
        hz = int(words[1])
        if hz not in state.data.get("rates", RATES):
            return f"rate must be one of {state.data.get('rates', RATES)}"
        if not m.write_setting(ADDR_RATE, code_from_rate(hz)):
            return "write failed"
        time.sleep(0.3)  # let the dongle settle on the new rate
        state.refresh_rate(m)
        return None
    if words[0] == "refresh":
        return None
    return f"unknown command: {' '.join(words)}"


def one_shot(argv):
    state = State()
    try:
        m, info = open_mouse()
    except PermissionError as e:
        state.emit(error=f"no permission on {e.filename} (udev rule missing?)", found=True)
        return 1
    if m is None:
        state.emit()
        return 1
    try:
        state.refresh(m, info)
        if argv[1:]:
            err = apply_command(m, state, argv[1:])
            if err:
                state.emit(error=err)
                return 1
        state.emit()
        return 0
    except DeviceGone as e:
        state.reset(False)
        state.emit(error=str(e))
        return 1
    finally:
        m.close()


def watch():
    state = State()
    stdin_open = True
    while True:
        try:
            m, info = open_mouse()
        except PermissionError as e:
            # Not an "error" event: those are for failed commands and notify the user.
            msg = f"no permission on {e.filename} (udev rule missing?)"
            if state.data.get("error") != msg:
                state.data = {"found": True, "error": msg}
                state.emit()
            if not _sleep_or_stdin(30):
                return
            continue
        if m is None:
            if state.data.get("found") is not False or "error" in state.data:
                state.reset(False)
                state.emit()
            if not _sleep_or_stdin(5):
                return
            continue

        try:
            state.refresh(m, info)
            state.emit("online")
            now = time.monotonic()
            next_online, next_battery = now + ONLINE_POLL, now + BATTERY_POLL
            while True:
                now = time.monotonic()
                timeout = max(0.0, min(next_online, next_battery) - now)
                fds = [] if m.flooded else [m.fd]
                if stdin_open:
                    fds.append(sys.stdin.fileno())
                ready, _, _ = select.select(fds, [], [], timeout)

                if sys.stdin.fileno() in ready:
                    line = sys.stdin.readline()
                    if not line:
                        return  # extension went away
                    err = apply_command(m, state, line.split())
                    if err:
                        state.emit("error", error=err)
                    else:
                        state.emit("command")

                if m.fd in ready:
                    m.pump()  # may set m.flooded; then we stop reading and poll

                while m.events:
                    flags = m.events.pop(0)
                    if not state.data.get("online"):
                        state.refresh(m, info, full=False)
                        state.emit("online")
                        continue
                    if flags & FLAG_PROFILE:
                        state.refresh(m, info, full=False)
                        state.emit("profile")
                        continue
                    if flags & FLAG_DPI:
                        state.refresh_dpi(m)
                        state.emit("dpi")
                    if flags & FLAG_RATE:
                        state.refresh_rate(m)
                        state.emit("rate")
                    if flags & FLAG_BATTERY:
                        state.refresh_battery(m)
                        state.emit("battery")

                now = time.monotonic()
                if now >= next_online:
                    next_online = now + ONLINE_POLL
                    was = state.data.get("online")
                    online = m.online()
                    if online != was:
                        if online:
                            state.refresh(m, info, full=False)
                        else:
                            state.data["online"] = False
                        state.emit("online")
                    elif online and m.flooded:
                        # No live events in this mode: poll what they would report.
                        before = (state.data.get("dpi_stage"), state.data.get("rate"))
                        state.refresh_dpi(m)
                        state.refresh_rate(m)
                        if (state.data.get("dpi_stage"), state.data.get("rate")) != before:
                            state.emit("dpi")
                if now >= next_battery:
                    next_battery = now + BATTERY_POLL
                    if state.data.get("online"):
                        before = (state.data.get("level"), state.data.get("charging"))
                        state.refresh_battery(m)
                        if (state.data.get("level"), state.data.get("charging")) != before:
                            state.emit("battery")
        except DeviceGone:
            m.close()
            state.reset(False)
            state.emit()
            if not _sleep_or_stdin(2):
                return


def _sleep_or_stdin(seconds):
    """Sleep, but return False if stdin closed (the extension exited)."""
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        ready, _, _ = select.select([sys.stdin.fileno()], [], [], left)
        if ready and not sys.stdin.readline():
            return False
    return True


def main(argv):
    if len(argv) >= 2 and argv[1] == "watch":
        try:
            watch()
        except KeyboardInterrupt:
            pass
        return 0
    if len(argv) == 1 or argv[1] == "status":
        return one_shot(argv[:1])
    if argv[1] in ("dpi-stage", "rate") and len(argv) == 3:
        return one_shot(argv)
    sys.stderr.write(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
