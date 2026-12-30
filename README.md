# Attack Shark F1 Air on Linux

Tools for using the **Attack Shark F1 Air** mouse on Linux. Attack Shark only
ships a Windows app for it, but everything is still usable:

- **Everyday controls** in the GNOME top panel: battery level, low-battery
  notifications, DPI stage and polling rate switching.
- **All other settings** (button mapping, macros, DPI stage values, debounce,
  lift-off distance, …): the official web driver in Chrome.

Both only need a udev rule.

The mouse uses a Compx controller and appears as `3554:f517 Compx ATTACK SHARK
Mouse` when connected through the 2.4G dongle. Bluetooth mode bypasses the
dongle, so neither the extension nor the web driver can reach the mouse then.

## 1. Permissions (udev rule)

By default only root can access `/dev/hidraw*`. `70-attackshark.rules` gives
the logged-in user access to VID `3554` devices (`TAG+="uaccess"`):

```bash
make udev
```

## 2. GNOME Shell extension

`attackshark-battery@guido.local/` adds a battery icon and percentage to the
top panel. Click it for:

- **Status:** wireless/wired, charging, voltage. When the mouse is asleep the
  panel shows the last known level with a `?`.
- **DPI:** your configured DPI stages; pick one to switch.
- **Polling rate:** 125 to 8000 Hz (limited to what the dongle supports).
  Rates above 1000 Hz drain the battery noticeably faster.
- **Firmware** versions of the mouse and dongle, and **Refresh now**.

It also:

- turns the percentage red at 15% or below (unless charging),
- sends a notification at 15% and 5%, and when charging reaches 100%,
- shows an on-screen popup ("3200 DPI", "1000 Hz") when the DPI or polling
  rate changes, from the menu or from a mouse button mapped to DPI switching,
- hides itself when the dongle isn't plugged in.

Updates are live: the helper keeps the device open and the mouse reports
battery and setting changes on its own. It also checks every 20 seconds
whether the mouse is awake, and re-reads the battery every 5 minutes.

```bash
make install     # symlink into ~/.local/share/gnome-shell/extensions and enable
```

**Wayland:** log out and back in for the shell to pick up the extension (and
after editing `extension.js`). **X11:** Alt+F2 → `r` → Enter.

### From a terminal

The helper works without the extension:

```bash
make status          # full state as JSON
make dpi-stage N=3   # switch to DPI stage 3
make rate HZ=1000    # set the polling rate
make watch           # live JSON stream, as the extension sees it
```

Example `make status` output:

```json
{"found": true, "online": true, "wired": false,
 "rates": [125, 250, 500, 1000, 2000, 4000, 8000],
 "dongle_version": "v5.03", "mouse_version": "v5.23",
 "level": 20, "charging": false, "voltage": 3600,
 "dpi_stages": [1200, 1600, 3200, 5600, 8000, 60000], "dpi_stage": 1,
 "dpi": 1600, "rate": 1000}
```

`dpi_stage` is 0-based in the JSON; the `dpi-stage` command and the menu are
1-based.

## 3. Everything else: official web driver

Open <https://controlhub.top/AttackShark/> in **Google Chrome** or Chromium,
click connect and pick "ATTACK SHARK Mouse". This is the "Launch Web Driver"
link on the [official download page](https://attackshark.com/pages/driver-download).
It uses WebHID, so Firefox won't work. Settings are stored on the mouse itself.

If the page stays blank after you pick the mouse, the udev rule isn't active.
Check with `ls -l /dev/hidraw*`.

The web driver and the extension can run at the same time. If both send a
command at the same moment, one of them may miss its reply and retry.

## How it works

`f1air.py` talks to the mouse's configuration interface (USB interface 1)
over hidraw. The protocol comes from the official web driver's JavaScript.

All traffic is HID **report `0x08`** with 16 data bytes:
`[cmd, status, addrHi, addrLo, len, data × 10, checksum]`, where the checksum
makes `(0x08 + sum(16 bytes)) & 0xff == 0x55`.

| Cmd    | Name           | Use                                                                 |
| ------ | -------------- | ------------------------------------------------------------------- |
| `0x01` | Handshake      | Model IDs and connection type (`resp[9..11]` = cid, mid, type). Type sets the maximum polling rate. |
| `0x03` | DeviceOnLine   | `resp[5] == 1` when the mouse is connected to the dongle.            |
| `0x04` | BatteryLevel   | `resp[5]` %, `resp[6]` charging, `resp[7..8]` mV (big-endian).       |
| `0x07` | WriteFlashData | Writes `[value, 0x55 - value]` at an address.                        |
| `0x08` | ReadFlashData  | Reads up to 10 bytes from an address.                                |
| `0x0a` | StatusChanged  | Sent by the mouse. `resp[5]` flags: `1` DPI stage, `2` polling rate, `4` profile, `64` battery. |
| `0x12` | ReadVersionID  | Mouse firmware, `v{resp[5]}.{resp[6]:02x}`.                          |
| `0x1d` | GetDongleVersion | Dongle firmware, same format.                                      |

Settings are stored as a value byte followed by `0x55 - value`:

| Address  | Setting            | Encoding                                                     |
| -------- | ------------------ | ------------------------------------------------------------ |
| `0x0000` | Polling rate       | `1000 / Hz` up to 1000 Hz (`8`, `4`, `2`, `1`), `Hz × 16 / 2000` above (`16`, `32`, `64`). |
| `0x0002` | Number of DPI stages | 1–8                                                        |
| `0x0004` | Current DPI stage  | 0-based                                                      |
| `0x1b00` | DPI values (PAW3955) | 6 bytes per stage: `x = b0 + (b1 << 8) + (((b4 >> 2) & 3) << 16)`, DPI = `(x + 1)`, doubled once if `b4 & 1` and again if `b4 & 2`. |

The only settings the extension ever writes are the current DPI stage and the
polling rate, the same writes the web driver makes. Everything else is read-only.

Model details (from the web driver's `cfg.json`): this mouse reports cid
`124`, mid `20`: PAW3955 sensor, up to 60000 DPI, 5 buttons. The DPI decoding
above is specific to the PAW3955. On other Attack Shark/Compx mice the DPI menu
stays hidden, but battery and polling rate should still work.

## Layout

| File                                             | Purpose                                                      |
| ------------------------------------------------ | ------------------------------------------------------------ |
| `70-attackshark.rules`                           | udev rule giving the user access to the mouse's hidraw nodes. |
| `attackshark-battery@guido.local/metadata.json`  | Extension manifest (UUID, name, supported shell versions).   |
| `attackshark-battery@guido.local/extension.js`   | Panel indicator, menus, notifications, on-screen popups; runs the helper. |
| `attackshark-battery@guido.local/f1air.py`       | Helper: protocol, one-shot commands and the `watch` mode the extension uses. |
| `attackshark-battery@guido.local/stylesheet.css` | Styling (low-battery colour, menu title).                    |
| `Makefile`                                       | udev / install / helper / check / pack targets.              |

## Makefile targets

| Target                | What it does                                                |
| --------------------- | ----------------------------------------------------------- |
| `make udev`           | Install the udev rule (asks for sudo).                      |
| `make udev-uninstall` | Remove the udev rule.                                       |
| `make install`        | Symlink the extension and enable it.                        |
| `make uninstall`      | Disable the extension and remove the symlink.               |
| `make enable`         | Enable the extension (before the first login it only marks it as enabled). |
| `make disable`        | Disable the extension.                                      |
| `make status`         | Print the mouse state as JSON (`make battery` is an alias). |
| `make dpi-stage N=…`  | Switch DPI stage (1-based).                                 |
| `make rate HZ=…`      | Set the polling rate.                                       |
| `make watch`          | Run the helper's live JSON stream; Ctrl+C to stop.          |
| `make check`          | Syntax-check `extension.js`, the helper and `metadata.json`. |
| `make pack`           | Build a distributable `.shell-extension.zip`.               |
| `make logs`           | Follow the GNOME Shell journal (handy for debugging).       |

## Debugging

- `make status` shows `"error": "no permission ..."`: the udev rule is
  missing. Run `make udev`.
- `"online": false`: the dongle is plugged in but the mouse is asleep or off.
  Move it; the extension notices within 20 seconds.
- The extension doesn't appear: run `make logs`, then log out and back in.
  Helper errors (Python tracebacks) also end up in that log.
- If 8000 Hz ever floods the configuration interface with reports, the helper
  stops listening for live events and polls instead. Everything keeps
  working, just with up to 20 seconds' delay.
