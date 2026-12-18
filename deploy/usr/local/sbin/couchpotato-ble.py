#!/usr/bin/env python3
import json
import os
import subprocess
import threading
import time

# BLE provisioning for CouchPotatoGameMachine
# Uses bluez_peripheral (pip) + BlueZ D-Bus.
# Provides a simple GATT service to set WiFi credentials and trigger apply.

WIFI_HELPER = "/usr/local/sbin/couchpotato-wifi.sh"
WIFI_CONFIG = "/var/lib/couchpotato/wifi/config.json"
SERVICE_UUID = "7b6f1a20-6c2b-4d8f-9a31-5d8f2c9a1000"
SSID_UUID    = "7b6f1a20-6c2b-4d8f-9a31-5d8f2c9a1001"
PSK_UUID     = "7b6f1a20-6c2b-4d8f-9a31-5d8f2c9a1002"
CMD_UUID     = "7b6f1a20-6c2b-4d8f-9a31-5d8f2c9a1003"
STATUS_UUID  = "7b6f1a20-6c2b-4d8f-9a31-5d8f2c9a1004"
DEVICE_NAME  = os.environ.get("COUCHPOTATO_BLE_NAME", "CouchPotatoGM")

state = {"ssid": "", "psk": "", "last": "ready"}

def _read_status():
    try:
        r = subprocess.run(["sudo", "-n", WIFI_HELPER, "status"], capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    try:
        return json.dumps(json.load(open("/run/couchpotato-wifi/status.json")))
    except Exception:
        return json.dumps({"state":"unknown"})

def _save_and_apply():
    ssid = (state.get("ssid") or "").strip()
    psk = state.get("psk") or ""
    if not ssid:
        state["last"] = "error:no-ssid"
        return
    if psk and (len(psk) < 8 or len(psk) > 63):
        state["last"] = "error:bad-psk"
        return
    os.makedirs(os.path.dirname(WIFI_CONFIG), exist_ok=True)
    cfg = {"ssid": ssid, "psk": psk, "enabled": True, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    tmp = WIFI_CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, WIFI_CONFIG)
    state["last"] = "saved"
    def apply():
        try:
            subprocess.run(["sudo", "-n", WIFI_HELPER, "apply"], timeout=120)
            state["last"] = "applied"
        except Exception as e:
            state["last"] = "error:apply"
    threading.Thread(target=apply, daemon=True).start()

def _reset_ap():
    try:
        if os.path.exists(WIFI_CONFIG):
            cfg = json.load(open(WIFI_CONFIG))
        else:
            cfg = {}
    except Exception:
        cfg = {}
    cfg["enabled"] = False
    cfg["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    os.makedirs(os.path.dirname(WIFI_CONFIG), exist_ok=True)
    tmp = WIFI_CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f: json.dump(cfg, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, WIFI_CONFIG)
    def run():
        try:
            subprocess.run(["sudo", "-n", WIFI_HELPER, "ap"], timeout=120)
            state["last"] = "ap-mode"
        except Exception:
            state["last"] = "error:reset"
    threading.Thread(target=run, daemon=True).start()

def main():
    from bluez_peripheral.gatt.service import Service
    from bluez_peripheral.gatt.characteristic import characteristic, CharacteristicFlags as Flags
    from bluez_peripheral.util import Adapter, get_message_bus
    from bluez_peripheral.advert import Advertisement
    import asyncio

    class WifiService(Service):
        def __init__(self):
            super().__init__(SERVICE_UUID, True)

        @characteristic(SSID_UUID, Flags.READ | Flags.WRITE)
        def ssid(self, options):
            return (state.get("ssid") or "").encode("utf-8")

        @ssid.setter
        def ssid(self, value, options):
            state["ssid"] = bytes(value).decode("utf-8", errors="ignore").strip()
            state["last"] = "ssid-set"

        @characteristic(PSK_UUID, Flags.WRITE)
        def psk(self, options):
            return b""

        @psk.setter
        def psk(self, value, options):
            state["psk"] = bytes(value).decode("utf-8", errors="ignore")
            state["last"] = "psk-set"

        @characteristic(CMD_UUID, Flags.READ | Flags.WRITE)
        def cmd(self, options):
            return (state.get("last") or "").encode("utf-8")

        @cmd.setter
        def cmd(self, value, options):
            cmd = bytes(value).decode("utf-8", errors="ignore").strip().lower()
            if cmd == "apply":
                _save_and_apply()
            elif cmd == "reset":
                _reset_ap()
            elif cmd == "status":
                state["last"] = _read_status()[:180]
            else:
                state["last"] = "error:unknown-cmd"

        @characteristic(STATUS_UUID, Flags.READ)
        def status(self, options):
            return _read_status().encode("utf-8")[:512]

    async def run():
        bus = await get_message_bus()
        service = WifiService()
        await service.register(bus)
        adapter = await Adapter.get_first(bus)
        advert = Advertisement(DEVICE_NAME, [SERVICE_UUID], appearance=0, timeout=0)
        await advert.register(bus, adapter)
        state["last"] = "advertising"
        print("BLE advertising as", DEVICE_NAME)
        while True:
            await asyncio.sleep(3600)

    asyncio.run(run())

if __name__ == "__main__":
    main()