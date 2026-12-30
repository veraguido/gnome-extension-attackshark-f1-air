UUID      := attackshark-battery@guido.local
SRC       := $(CURDIR)/$(UUID)
EXT_DIR   := $(if $(XDG_DATA_HOME),$(XDG_DATA_HOME),$(HOME)/.local/share)/gnome-shell/extensions
DEST      := $(EXT_DIR)/$(UUID)
RULES     := 70-attackshark.rules
RULES_DIR := /etc/udev/rules.d

.PHONY: help install link uninstall enable disable udev udev-uninstall status battery watch dpi-stage rate check pack logs

help:
	@echo "Targets:"
	@echo "  make udev            Install the udev rule (sudo) so the mouse is accessible without root"
	@echo "  make install         Symlink the extension into the extensions dir and enable it (dev)"
	@echo "  make uninstall       Disable the extension and remove the symlink"
	@echo "  make enable          Enable the extension"
	@echo "  make disable         Disable the extension"
	@echo "  make status          Print the mouse state (battery, DPI, polling rate, firmware) as JSON"
	@echo "  make dpi-stage N=2   Switch to DPI stage N (1-based)"
	@echo "  make rate HZ=1000    Set the polling rate (125, 250, 500, 1000, 2000, 4000, 8000)"
	@echo "  make watch           Run the helper in watch mode (what the extension uses); Ctrl+C to stop"
	@echo "  make check           Syntax-check extension.js, the helper and metadata.json"
	@echo "  make pack            Build a distributable zip (gnome-extensions pack)"
	@echo "  make logs            Follow the GNOME Shell journal"
	@echo "  make udev-uninstall  Remove the udev rule (sudo)"
	@echo
	@echo "NOTE: on Wayland, log out and back in for the shell to load the extension."
	@echo "      on X11, restart the shell with Alt+F2 -> r -> Enter."

install: link enable
	@echo
	@echo "Installed. On Wayland: log out/in. On X11: Alt+F2 -> r -> Enter."

link:
	@mkdir -p "$(EXT_DIR)"
	@rm -rf "$(DEST)"
	@ln -s "$(SRC)" "$(DEST)"
	@echo "Linked $(DEST) -> $(SRC)"

uninstall: disable
	@rm -rf "$(DEST)"
	@echo "Removed $(DEST)"

# `gnome-extensions enable` fails until the shell has seen the extension (i.e.
# before the next login on Wayland), so fall back to adding it to the
# enabled-extensions list directly; it will then load at the next login.
enable:
	@gnome-extensions enable "$(UUID)" 2>/dev/null && echo "Enabled $(UUID)" || { \
		cur=$$(gsettings get org.gnome.shell enabled-extensions); \
		case "$$cur" in *"'$(UUID)'"*) ;; \
			"@as []"|"[]") gsettings set org.gnome.shell enabled-extensions "['$(UUID)']" ;; \
			*) gsettings set org.gnome.shell enabled-extensions "$${cur%]}, '$(UUID)']" ;; \
		esac; \
		echo "Marked $(UUID) as enabled (loads at next login)"; }

disable:
	@gnome-extensions disable "$(UUID)" 2>/dev/null || true
	@cur=$$(gsettings get org.gnome.shell enabled-extensions); \
		new=$$(echo "$$cur" | sed -e "s/, '$(UUID)'//; s/'$(UUID)', //; s/'$(UUID)'//"); \
		[ "$$cur" = "$$new" ] || gsettings set org.gnome.shell enabled-extensions "$$new"
	@echo "Disabled $(UUID)"

udev:
	sudo install -m 0644 "$(RULES)" "$(RULES_DIR)/$(RULES)"
	sudo udevadm control --reload
	sudo udevadm trigger --subsystem-match=hidraw
	@echo "udev rule installed. Re-plug the dongle if access still fails."

udev-uninstall:
	sudo rm -f "$(RULES_DIR)/$(RULES)"
	sudo udevadm control --reload

HELPER := python3 -I "$(SRC)/f1air.py"

status:
	@$(HELPER) status

battery: status

watch:
	@$(HELPER) watch

dpi-stage:
	@test -n "$(N)" || { echo "usage: make dpi-stage N=<stage>"; exit 2; }
	@$(HELPER) dpi-stage "$(N)"

rate:
	@test -n "$(HZ)" || { echo "usage: make rate HZ=<125..8000>"; exit 2; }
	@$(HELPER) rate "$(HZ)"

check:
	@gjs -c "let t=new TextDecoder().decode(imports.gi.GLib.file_get_contents('$(SRC)/extension.js')[1]).replace(/^import .*$$/mg,'').replace(/^export default /m,''); try { new Function(t); print('extension.js: syntax OK'); } catch (e) { print('extension.js: ' + e); imports.system.exit(1); }"
	@python3 -I -c "import ast,sys;ast.parse(open(sys.argv[1]).read())" "$(SRC)/f1air.py" && echo "f1air.py: syntax OK"
	@python3 -I -c "import json;json.load(open('$(SRC)/metadata.json'));print('metadata.json: valid')"

pack:
	@gnome-extensions pack --force \
		--extra-source=f1air.py \
		--out-dir="$(CURDIR)" \
		"$(SRC)"
	@echo "Built $(UUID).shell-extension.zip"

logs:
	@journalctl --user -f -o cat /usr/bin/gnome-shell
