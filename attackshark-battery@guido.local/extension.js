import GObject from 'gi://GObject';
import St from 'gi://St';
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

Gio._promisify(Gio.DataInputStream.prototype, 'read_line_async', 'read_line_finish_utf8');

const LOW_LEVEL = 15;                // label turns red at or below this
const NOTIFY_LEVELS = [15, 5];       // low-battery notifications
const NOTIFY_HYSTERESIS = 5;         // re-arm a threshold once the level rises this far above it
const RESTART_SECONDS = 10;          // helper restart delay after it exits
const MOUSE_ICON = 'input-mouse-symbolic';

function setHorizontal(box) {
    try {
        box.layout_manager.orientation = Clutter.Orientation.HORIZONTAL;
    } catch (_e) {
        try {
            box.vertical = false;
        } catch (_e2) {}
    }
}

function batteryIcon(level, charging) {
    const step = Math.max(0, Math.min(100, Math.floor(level / 10) * 10));
    return `battery-level-${step}${charging ? '-charging' : ''}-symbolic`;
}

function formatRate(hz) {
    return `${hz} Hz`;
}

function showOsd(label) {
    const icon = Gio.ThemedIcon.new(MOUSE_ICON);
    const monitor = global.display.get_current_monitor();
    const osd = Main.osdWindowManager;
    if (osd.showOne)
        osd.showOne(monitor, icon, label, null, null);   // GNOME 48+
    else
        osd.show(monitor, icon, label, null, null);       // GNOME 45–47
}

/* Runs `f1air.py watch`, parses its JSON lines and sends commands to it. */
class Helper {
    constructor(path, onState) {
        this._path = path;
        this._onState = onState;
        this._cancellable = new Gio.Cancellable();
        this._proc = null;
        this._stdin = null;
        this._restartId = 0;
        this._stopped = false;
        this._decoder = new TextDecoder();
    }

    start() {
        if (this._stopped)
            return;
        try {
            this._proc = new Gio.Subprocess({
                argv: ['python3', '-I', this._path, 'watch'],
                // stderr is inherited, so helper tracebacks land in the journal.
                flags: Gio.SubprocessFlags.STDIN_PIPE | Gio.SubprocessFlags.STDOUT_PIPE,
            });
            this._proc.init(this._cancellable);
        } catch (e) {
            console.error(`attackshark: cannot start helper: ${e}`);
            this._scheduleRestart();
            return;
        }
        this._stdin = new Gio.DataOutputStream({base_stream: this._proc.get_stdin_pipe()});
        const stdout = new Gio.DataInputStream({base_stream: this._proc.get_stdout_pipe()});
        this._readLoop(stdout).catch(e => {
            if (!e.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                console.error(`attackshark: helper read failed: ${e}`);
        });
    }

    async _readLoop(stdout) {
        for (;;) {
            const [raw] = await stdout.read_line_async(GLib.PRIORITY_DEFAULT, this._cancellable);
            if (raw === null)
                break;  // EOF: helper exited
            // The shell may have promisified read_line_async with the byte-returning
            // finish function first, so accept both strings and Uint8Arrays.
            const line = typeof raw === 'string' ? raw : this._decoder.decode(raw);
            let state;
            try {
                state = JSON.parse(line);
            } catch (_e) {
                console.warn(`attackshark: bad helper output: ${line}`);
                continue;
            }
            this._onState(state);
        }
        this._proc = null;
        this._stdin = null;
        this._onState({found: false, error: 'helper stopped'});
        this._scheduleRestart();
    }

    _scheduleRestart() {
        if (this._stopped || this._restartId)
            return;
        this._restartId = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, RESTART_SECONDS, () => {
            this._restartId = 0;
            this.start();
            return GLib.SOURCE_REMOVE;
        });
    }

    send(command) {
        if (!this._stdin)
            return false;
        try {
            this._stdin.put_string(`${command}\n`, null);
            this._stdin.flush(null);
            return true;
        } catch (e) {
            console.warn(`attackshark: cannot send "${command}": ${e}`);
            return false;
        }
    }

    stop() {
        this._stopped = true;
        if (this._restartId) {
            GLib.source_remove(this._restartId);
            this._restartId = 0;
        }
        this._cancellable.cancel();
        try {
            this._stdin?.close(null);   // the helper exits on stdin EOF
        } catch (_e) {}
        this._proc?.force_exit();
        this._proc = null;
        this._stdin = null;
    }
}

const Indicator = GObject.registerClass(
class Indicator extends PanelMenu.Button {
    _init(helperPath) {
        super._init(0.5, 'Attack Shark F1 Air');
        this._state = {};
        this._lastBattery = null;    // {level, charging, voltage, time}
        this._notified = new Set();  // thresholds already notified this discharge
        this._notifiedFull = false;

        const box = new St.BoxLayout({style_class: 'panel-status-menu-box'});
        setHorizontal(box);
        // [mouse] [small battery][NN%]: sizes and spacing are in stylesheet.css.
        this._mouseIcon = new St.Icon({
            icon_name: MOUSE_ICON,
            style_class: 'attackshark-mouse-icon',
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._icon = new St.Icon({
            style_class: 'attackshark-battery-icon',
            y_align: Clutter.ActorAlign.CENTER,
            visible: false,
        });
        this._label = new St.Label({
            text: '…',
            y_align: Clutter.ActorAlign.CENTER,
            style_class: 'attackshark-battery-label',
        });
        box.add_child(this._mouseIcon);
        box.add_child(this._icon);
        box.add_child(this._label);
        this.add_child(box);
        this.visible = false;

        const info = (text = '') => {
            const item = new PopupMenu.PopupMenuItem(text, {reactive: false});
            this.menu.addMenuItem(item);
            return item;
        };
        this._title = info('Attack Shark F1 Air');
        this._title.label.add_style_class_name('attackshark-title');
        this._status = info();
        this._battery = info();

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._dpiMenu = new PopupMenu.PopupSubMenuMenuItem('DPI');
        this.menu.addMenuItem(this._dpiMenu);
        this._rateMenu = new PopupMenu.PopupSubMenuMenuItem('Polling rate');
        this.menu.addMenuItem(this._rateMenu);
        this._dpiKey = '';
        this._rateKey = '';

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._firmware = info();
        this.menu.addAction('Refresh now', () => this._helper.send('refresh'));

        this._helper = new Helper(helperPath, state => this._update(state));
        this._helper.start();
    }

    _update(s) {
        const prev = this._state;
        this._state = s;

        if (!s.found) {
            this.visible = false;    // dongle unplugged
            return;
        }
        this.visible = true;

        if (s.error && s.event === 'error')
            Main.notify('Attack Shark F1 Air', s.error);

        const online = s.online === true;
        if (online && s.level !== undefined) {
            this._lastBattery = {
                level: s.level, charging: s.charging, voltage: s.voltage,
                time: GLib.DateTime.new_now_local(),
            };
            this._checkNotifications(s);
        }
        this._updatePanel(online);
        this._updateInfo(s, online);
        this._updateDpiMenu(s, online);
        this._updateRateMenu(s, online);

        // On-screen popup when DPI or polling rate changed after startup
        // (DPI button / remapped key on the mouse, or the menu).
        if (prev.found && prev.online && online) {
            if (s.dpi && prev.dpi && s.dpi !== prev.dpi)
                showOsd(`${s.dpi} DPI`);
            else if (s.rate && prev.rate && s.rate !== prev.rate)
                showOsd(formatRate(s.rate));
        }
    }

    _updatePanel(online) {
        const b = this._lastBattery;
        if (!b) {
            this._icon.visible = false;
            this._label.text = online ? '…' : '–';
            this._label.remove_style_class_name('attackshark-battery-low');
            return;
        }
        this._icon.icon_name = batteryIcon(b.level, b.charging);
        this._icon.visible = true;
        this._label.text = online ? `${b.level}%` : `${b.level}%?`;
        if (b.level <= LOW_LEVEL && !b.charging)
            this._label.add_style_class_name('attackshark-battery-low');
        else
            this._label.remove_style_class_name('attackshark-battery-low');
    }

    _updateInfo(s, online) {
        const b = this._lastBattery;
        if (s.error && !online && s.online === undefined)
            this._status.label.text = s.error;
        else if (!online)
            this._status.label.text = 'Asleep or off';
        else
            this._status.label.text = `${s.wired ? 'Wired' : 'Wireless'} · ${s.charging ? 'Charging' : 'On battery'}`;

        if (!b)
            this._battery.label.text = 'Battery: unknown';
        else if (online)
            this._battery.label.text = `Battery: ${b.level}%  ·  ${(b.voltage / 1000).toFixed(2)} V`;
        else
            this._battery.label.text = `Battery: ${b.level}% at ${b.time.format('%H:%M')}`;

        const parts = [];
        if (s.mouse_version)
            parts.push(`mouse ${s.mouse_version}`);
        if (s.dongle_version)
            parts.push(`dongle ${s.dongle_version}`);
        this._firmware.label.text = parts.length ? `Firmware: ${parts.join(' · ')}` : '';
        this._firmware.visible = parts.length > 0;
    }

    _updateDpiMenu(s, online) {
        const stages = s.dpi_stages ?? [];
        this._dpiMenu.label.text = s.dpi ? `DPI: ${s.dpi}` : 'DPI';
        this._dpiMenu.visible = stages.length > 0;
        this._dpiMenu.setSensitive(online);
        const key = JSON.stringify([stages, s.dpi_stage]);
        if (key === this._dpiKey)
            return;
        this._dpiKey = key;
        this._dpiMenu.menu.removeAll();
        stages.forEach((dpi, i) => {
            const item = this._dpiMenu.menu.addAction(`Stage ${i + 1}  ·  ${dpi} DPI`,
                () => this._helper.send(`dpi-stage ${i + 1}`));
            item.setOrnament(i === s.dpi_stage ? PopupMenu.Ornament.CHECK : PopupMenu.Ornament.NONE);
        });
    }

    _updateRateMenu(s, online) {
        const rates = s.rates ?? [];
        this._rateMenu.label.text = s.rate ? `Polling rate: ${formatRate(s.rate)}` : 'Polling rate';
        this._rateMenu.visible = rates.length > 0 && s.rate !== undefined;
        this._rateMenu.setSensitive(online);
        const key = JSON.stringify([rates, s.rate]);
        if (key === this._rateKey)
            return;
        this._rateKey = key;
        this._rateMenu.menu.removeAll();
        for (const hz of rates) {
            const hint = hz > 1000 ? '  (uses more battery)' : '';
            const item = this._rateMenu.menu.addAction(`${formatRate(hz)}${hint}`,
                () => this._helper.send(`rate ${hz}`));
            item.setOrnament(hz === s.rate ? PopupMenu.Ornament.CHECK : PopupMenu.Ornament.NONE);
        }
    }

    _checkNotifications(s) {
        if (s.charging) {
            this._notified.clear();
            if (s.level >= 100 && !this._notifiedFull) {
                this._notifiedFull = true;
                Main.notify('Attack Shark F1 Air is fully charged', 'You can unplug the cable.');
            }
            return;
        }
        this._notifiedFull = false;
        for (const t of NOTIFY_LEVELS) {
            if (s.level > t + NOTIFY_HYSTERESIS)
                this._notified.delete(t);
        }
        // Only the most severe threshold crossed gets a notification.
        const crossed = NOTIFY_LEVELS.filter(t => s.level <= t);
        if (crossed.length === 0)
            return;
        const worst = Math.min(...crossed);
        if (this._notified.has(worst))
            return;
        crossed.forEach(t => this._notified.add(t));
        Main.notify(`Attack Shark F1 Air battery low: ${s.level}%`,
            s.rate > 1000
                ? `Charge the mouse soon. Polling at ${formatRate(s.rate)} drains the battery faster.`
                : 'Charge the mouse soon.');
    }

    destroy() {
        this._helper.stop();
        super.destroy();
    }
});

export default class AttackSharkExtension extends Extension {
    enable() {
        this._indicator = new Indicator(GLib.build_filenamev([this.path, 'f1air.py']));
        Main.panel.addToStatusArea(this.uuid, this._indicator);
    }

    disable() {
        this._indicator?.destroy();
        this._indicator = null;
    }
}
