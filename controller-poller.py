#!/usr/bin/env python3
"""Reconnect and re-pair knock-off PS4 controllers on the RetroPie Pi.

Runs as one systemd service talking to BlueZ over D-Bus (replaces the old cron + bash version in
legacy/).

  - No controller connected: keep asking each known controller to connect, and watch for
    controllers in pairing mode (hold SHARE + PS until the light flashes fast).
  - One connected: stop polling (polling caused input lag). Click the touchpad on the connected
    pad to look for the others for about 15 seconds.
  - A known controller seen in pairing mode was most likely paired with another device since,
    so the Pi's key is stale: remove it, pair again, trust it and connect. A new PS4-style
    controller in pairing mode is paired the same way and added to the known list.
"""
import json
import os
import queue
import select
import threading
import time

import dbus
import dbus.mainloop.glib
import dbus.service
import evdev
from evdev import ecodes
from gi.repository import GLib

STATE_FILE = "/var/lib/controller-poller/controllers.json"
# Controllers to watch before any have been paired by this script, e.g. ["AA:BB:CC:DD:EE:FF"].
# Optional: a controller put in pairing mode is found and added to STATE_FILE automatically.
SEED_CONTROLLERS = []
GAMEPAD_NAME = "Wireless Controller"
TOUCHPAD_SUFFIX = "Wireless Controller Touchpad"
HOTKEY = ecodes.BTN_LEFT            # 272: touchpad click
POLL_GAP = 5                        # seconds
SCAN_WINDOW = 6                     # seconds of discovery per round
HOTKEY_WINDOW = 15                  # seconds of searching after a touchpad click

BLUEZ = "org.bluez"
ADAPTER_PATH = "/org/bluez/hci0"
AGENT_PATH = "/controller_poller/agent"
DEV_IFACE = "org.bluez.Device1"
PROPS_IFACE = "org.freedesktop.DBus.Properties"


def log(msg):
    print(msg, flush=True)


# ---------- known controllers ----------

def load_known():
    try:
        with open(STATE_FILE) as f:
            return [m.upper() for m in json.load(f)]
    except (FileNotFoundError, ValueError):
        return list(SEED_CONTROLLERS)


def save_known(macs):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(macs, f, indent=1)
    os.replace(tmp, STATE_FILE)


# ---------- BlueZ ----------

dbus.mainloop.glib.threads_init()
dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
bus = dbus.SystemBus()
adapter = dbus.Interface(bus.get_object(BLUEZ, ADAPTER_PATH), "org.bluez.Adapter1")
objmgr = dbus.Interface(bus.get_object(BLUEZ, "/"), "org.freedesktop.DBus.ObjectManager")
seen = queue.Queue()        # addresses reported by discovery while it runs
pairing_target = set()      # addresses we're pairing right now (the agent accepts these)
known = load_known()


def dev_path(mac):
    return f"{ADAPTER_PATH}/dev_{mac.replace(':', '_')}"


def dev_props(mac):
    return objmgr.GetManagedObjects().get(dbus.ObjectPath(dev_path(mac)), {}).get(DEV_IFACE)


def set_trusted(mac):
    dbus.Interface(bus.get_object(BLUEZ, dev_path(mac)), PROPS_IFACE).Set(DEV_IFACE, "Trusted", True)


def addr_of(path):
    return str(path).rsplit("dev_", 1)[-1].replace("_", ":").upper()


class Agent(dbus.service.Object):
    """Accepts 'just works' pairing, but only for known controllers or one being paired."""

    def ok(self, device):
        mac = addr_of(device)
        if mac not in known and mac not in pairing_target:
            log(f"agent: rejected request from {mac}")
            raise dbus.DBusException("org.bluez.Error.Rejected", "not a known controller")

    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Release(self):
        pass

    @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
    def AuthorizeService(self, device, uuid):
        self.ok(device)

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="")
    def RequestAuthorization(self, device):
        self.ok(device)

    @dbus.service.method("org.bluez.Agent1", in_signature="ou", out_signature="")
    def RequestConfirmation(self, device, passkey):
        self.ok(device)

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="s")
    def RequestPinCode(self, device):
        self.ok(device)
        return "0000"

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="u")
    def RequestPasskey(self, device):
        self.ok(device)
        return dbus.UInt32(0)

    @dbus.service.method("org.bluez.Agent1", in_signature="ouq", out_signature="")
    def DisplayPasskey(self, device, passkey, entered):
        pass

    @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
    def DisplayPinCode(self, device, pincode):
        pass

    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Cancel(self):
        pass


def on_props_changed(iface, changed, invalidated, path=None):
    if iface == DEV_IFACE and "RSSI" in changed:
        seen.put(addr_of(path))


def on_iface_added(path, ifaces):
    if DEV_IFACE in ifaces and "RSSI" in ifaces[DEV_IFACE]:
        seen.put(addr_of(path))


def setup_bluez():
    Agent(bus, AGENT_PATH)
    mgr = dbus.Interface(bus.get_object(BLUEZ, "/org/bluez"), "org.bluez.AgentManager1")
    mgr.RegisterAgent(AGENT_PATH, "NoInputNoOutput")
    mgr.RequestDefaultAgent(AGENT_PATH)
    bus.add_signal_receiver(on_props_changed, dbus_interface=PROPS_IFACE,
                            signal_name="PropertiesChanged", path_keyword="path")
    bus.add_signal_receiver(on_iface_added, dbus_interface="org.freedesktop.DBus.ObjectManager",
                            signal_name="InterfacesAdded")
    threading.Thread(target=GLib.MainLoop().run, daemon=True).start()
    try:
        adapter.SetDiscoveryFilter({"Transport": "bredr"})
    except dbus.DBusException:
        pass
    for mac in known:                       # pairing from the RetroPie menu doesn't set Trusted
        p = dev_props(mac)
        if p and p.get("Paired") and not p.get("Trusted"):
            set_trusted(mac)
            log(f"marked {mac} trusted")


# ---------- state ----------

def input_uniqs():
    """Controller addresses that currently have an input device (Bluetooth or USB)."""
    try:
        with open("/proc/bus/input/devices") as f:
            return {l.split("=", 1)[1].strip().upper() for l in f if l.startswith("U: Uniq=")}
    except OSError:
        return set()


def is_connected(mac):
    return mac in input_uniqs()


def try_connect(mac):
    p = dev_props(mac)
    if not p or not (p.get("Paired") or p.get("Trusted")):   # some clones never store a key
        return False
    try:
        dbus.Interface(bus.get_object(BLUEZ, dev_path(mac)), DEV_IFACE).Connect(timeout=12)
    except dbus.DBusException:
        pass
    for _ in range(6):                      # the input device appears a moment after the link
        if is_connected(mac):
            log(f"connected {mac}")
            return True
        time.sleep(0.5)
    return False


def is_new_gamepad(mac):
    p = dev_props(mac)
    return bool(p) and str(p.get("Name", "")) == GAMEPAD_NAME and str(p.get("Icon", "")) == "input-gaming"


def repair(mac):
    """Forget the Pi's (possibly stale) key, pair again, trust and connect."""
    log(f"{mac} is in pairing mode: re-pairing")
    pairing_target.add(mac)
    try:
        if dev_props(mac):
            adapter.RemoveDevice(dev_path(mac))
            # A running inquiry won't report the same address twice, so start a fresh one
            # or BlueZ never sees the controller again.
            try:
                adapter.StopDiscovery()
            except dbus.DBusException:
                pass
            time.sleep(1)
            try:
                adapter.StartDiscovery()
            except dbus.DBusException:
                pass
        end = time.time() + 20
        while time.time() < end and not dev_props(mac):
            time.sleep(0.5)
        if not dev_props(mac):
            log(f"{mac} left pairing mode before it could be paired")
            return False
        for attempt in (1, 2):
            try:
                dbus.Interface(bus.get_object(BLUEZ, dev_path(mac)), DEV_IFACE).Pair(timeout=30)
                break
            except dbus.DBusException as e:
                if "AlreadyExists" in e.get_dbus_name():
                    break
                log(f"pair {mac} failed ({e.get_dbus_name()}), attempt {attempt}")
                if attempt == 2:
                    return False
                time.sleep(2)
        set_trusted(mac)
        if mac not in known:
            known.append(mac)
            save_known(known)
            log(f"added new controller {mac}")
        ok = try_connect(mac)
        log(f"{mac} paired and trusted" + ("" if ok else ", but not connected yet"))
        return ok
    finally:
        pairing_target.discard(mac)


def scan(seconds):
    """Run discovery; re-pair any known (or new PS4-style) controller found in pairing mode."""
    while not seen.empty():
        seen.get_nowait()
    try:
        adapter.StartDiscovery()
    except dbus.DBusException as e:
        if "InProgress" not in e.get_dbus_name():
            log(f"discovery failed to start: {e.get_dbus_name()}")
            time.sleep(seconds)
            return
    try:
        end = time.time() + seconds
        while time.time() < end:
            try:
                mac = seen.get(timeout=max(0.1, end - time.time()))
            except queue.Empty:
                break
            if is_connected(mac):
                continue
            if mac in known or is_new_gamepad(mac):
                repair(mac)
                return
    finally:
        try:
            adapter.StopDiscovery()
        except dbus.DBusException:
            pass


def touchpads():
    pads = []
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except OSError:
            continue
        if dev.name.endswith(TOUCHPAD_SUFFIX):
            pads.append(dev)
        else:
            dev.close()
    return pads


def wait_for_hotkey(seconds):
    """True if a touchpad was clicked within `seconds`."""
    pads = touchpads()
    if not pads:
        time.sleep(seconds)
        return False
    try:
        end = time.time() + seconds
        while time.time() < end:
            ready, _, _ = select.select(pads, [], [], max(0, end - time.time()))
            for dev in ready:
                try:
                    for ev in dev.read():
                        if ev.type == ecodes.EV_KEY and ev.code == HOTKEY and ev.value == 1:
                            return True
                except OSError:          # controller went away
                    return False
        return False
    finally:
        for dev in pads:
            dev.close()


def main():
    if not os.path.exists(STATE_FILE):
        save_known(known)
    setup_bluez()
    log(f"watching {', '.join(known)}")
    while True:
        missing = [m for m in known if not is_connected(m)]
        if len(missing) == len(known):
            scan(SCAN_WINDOW)
            for mac in missing:
                if try_connect(mac):
                    break
        elif missing:
            if wait_for_hotkey(POLL_GAP):
                log(f"hotkey pressed, looking for {', '.join(missing)}")
                end = time.time() + HOTKEY_WINDOW
                while time.time() < end and any(not is_connected(m) for m in known):
                    scan(5)
                    for mac in [m for m in known if not is_connected(m)]:
                        try_connect(mac)
        else:
            time.sleep(POLL_GAP)


if __name__ == "__main__":
    try:
        main()
    except dbus.DBusException as e:
        log(f"lost BlueZ ({e.get_dbus_name()}); exiting so systemd restarts us")
        raise SystemExit(1)
