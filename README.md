# BluetoothControllers
For knock-off PS4 Bluetooth controllers that won't reconnect to a Raspberry Pi on their own. This is a small service that reconnects them, gives you a hotkey to bring in another controller without input lag, and pairs a controller again automatically when you put it in pairing mode.

# Background
I have knock-off PS4 Bluetooth controllers that pair with my Raspberry Pi the first time, but can't reconnect once they've been turned off. The first version of this project (2021, now in [`legacy/`](legacy/)) was a cron job that kept asking the controllers to connect.

There was one more problem. If a controller is paired with another device in the meantime (a laptop, a phone), the Pi's pairing goes stale. Getting it back meant plugging in a cable, removing the controller in the Pi's Bluetooth menu and pairing it again by hand. This version handles that too: hold **SHARE + PS** until the light flashes fast, and the Pi pairs the controller again by itself in about 10 seconds.

## What it does
- **No controller connected:** it searches for and connects your controllers every few seconds.
- **One controller connected:** it stops searching, because constant polling caused a lot of input lag in 1-player games. Click the **touchpad** on the connected controller to search for the others for about 15 seconds.
- **A controller in pairing mode (SHARE + PS):** if it's one you've used before, the Pi forgets its old pairing, pairs again, trusts it and connects it. A new PS4-style "Wireless Controller" in pairing mode is paired the same way and added to the list of known controllers (`/var/lib/controller-poller/controllers.json`).
- It runs as one systemd service, with no cron jobs. If `bluetoothd` crashes, the service restarts along with it.
- It answers pairing requests itself, only for known controllers or one it's pairing at that moment. Anything else is rejected.

It talks to BlueZ over D-Bus. It was tested on RetroPie 4.8 (Raspbian Buster, BlueZ 5.50, Python 3.7) on a Pi 3 B+.

## Set-Up
1. Install the dependencies:

	```
	sudo apt install python3-evdev python3-dbus python3-gi
	```

2. Copy `controller-poller.py` to `/home/pi/Scripts/` and `controller-poller.service` to `/etc/systemd/system/`. If the script goes somewhere else, change `ExecStart` in the service file.

3. Enable and start it:

	```
	sudo systemctl daemon-reload
	sudo systemctl enable --now controller-poller
	```

4. Hold **SHARE + PS** on each controller until the light flashes fast. The service pairs it and remembers it from then on.

	If your controllers are already paired, you can list them in `SEED_CONTROLLERS` at the top of the script instead. Find their addresses with `bluetoothctl paired-devices`.

## Using it
| Situation | What to do |
|---|---|
| Turn on a controller (nothing else connected) | Press PS. It connects within a few seconds. |
| Turn on a second controller | Press PS on it, then click the touchpad on the one that's already connected. |
| The controller was used with another device | Hold SHARE + PS until it flashes fast. If another controller is connected, click that one's touchpad. |

To see what it's doing:

	sudo journalctl -u controller-poller -f

## Settings
These are at the top of `controller-poller.py`:

| Setting | Default | Meaning |
|---|---|---|
| `SEED_CONTROLLERS` | `[]` | Controllers to watch before any have been paired by the script |
| `HOTKEY` | `BTN_LEFT` (272) | Touchpad click. Use `evtest` to find another button's code. |
| `HOTKEY_WINDOW` | 15 | Seconds to search after the hotkey |
| `SCAN_WINDOW` | 6 | Seconds of discovery per round while no controller is connected |
| `GAMEPAD_NAME` | `Wireless Controller` | Name a new controller must have to be paired automatically |

## Legacy version
The original cron + bash + `hcitool` scripts and their instructions are in [`legacy/`](legacy/).
