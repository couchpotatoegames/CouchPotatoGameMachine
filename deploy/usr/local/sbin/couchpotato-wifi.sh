#!/usr/bin/env bash
set -euo pipefail

DATA_DIR="/var/lib/couchpotato"
WIFI_DIR="$DATA_DIR/wifi"
CONFIG="$WIFI_DIR/config.json"
STATUS="$WIFI_DIR/status.json"
RUNTIME_DIR="/run/couchpotato-wifi"
RUNTIME_STATUS="$RUNTIME_DIR/status.json"
BOOT_FORCE_AP1="/boot/firmware/force-ap"
BOOT_FORCE_AP2="/boot/firmware/force-ap.txt"
NM_CONN_DIR="/etc/NetworkManager/system-connections"
AP_CONN="$NM_CONN_DIR/CouchPotato.nmconnection"
HOME_CONN="$NM_CONN_DIR/couchpotato-Home.nmconnection"
IFACE="wlan0"
CONNECT_TIMEOUT="${COUCHPOTATO_WIFI_TIMEOUT:-90}"
LOG_TAG="couchpotato-wifi"
BOOT_LOG="/boot/firmware/couchpotato-wifi.log"

log() { logger -t "$LOG_TAG" -- "$*" 2>/dev/null || true; echo "[$LOG_TAG] $*"; echo "$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date) [$LOG_TAG] $*" >> "$BOOT_LOG" 2>/dev/null || true; }

mkdir -p "$RUNTIME_DIR" 2>/dev/null || true
mkdir -p "$WIFI_DIR" 2>/dev/null || true
chown 1000:1000 "$WIFI_DIR" 2>/dev/null || true
chmod 700 "$WIFI_DIR" 2>/dev/null || true

json_escape() {
  python3 - "$1" <<'PY'
import json,sys
print(json.dumps(sys.argv[1]))
PY
}

read_config_field() {
  local field="$1"
  python3 - "$CONFIG" "$field" <<'PY'
import json,sys
path,field=sys.argv[1],sys.argv[2]
try:
    d=json.load(open(path))
    v=d.get(field,'')
    if isinstance(v,bool):
        print('true' if v else 'false')
    else:
        print(v if v is not None else '')
except Exception:
    print('')
PY
}

write_status() {
  local mode="$1" state="$2" message="$3" ssid="$4"
  python3 - "$STATUS" "$RUNTIME_STATUS" "$mode" "$state" "$message" "$ssid" <<'PY'
import json,sys,os,time
status_path,runtime_path,mode,state,message,ssid=sys.argv[1:7]
def ips():
    import subprocess
    res={"wlan0":"","eth0":""}
    for dev in ("wlan0","eth0"):
        try:
            r=subprocess.run(["ip","-4","-o","addr","show","dev",dev],capture_output=True,text=True,timeout=3)
            for part in r.stdout.split():
                if "/" in part and part.count(".")==3:
                    res[dev]=part.split("/")[0]
                    break
        except Exception:
            pass
    return res
data={
  "mode":mode,
  "state":state,
  "message":message,
  "ssid":ssid,
  "ips":ips(),
  "updated_at":time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
for p in (runtime_path, status_path):
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p,'w').write(json.dumps(data, ensure_ascii=False, indent=2)+'\n')
        os.chmod(p,0o644)
    except Exception:
        pass
PY
}

has_force_ap() { [[ -f "$BOOT_FORCE_AP1" || -f "$BOOT_FORCE_AP2" ]]; }

clear_force_ap() {
  local f
  for f in "$BOOT_FORCE_AP1" "$BOOT_FORCE_AP2"; do
    if [[ -f "$f" ]]; then
      rm -f "$f" 2>/dev/null || mv "$f" "$f.applied" 2>/dev/null || true
    fi
  done
}

config_enabled() {
  [[ -f "$CONFIG" ]] || return 1
  local enabled ssid
  enabled=$(read_config_field enabled)
  ssid=$(read_config_field ssid)
  [[ "$enabled" == "true" && -n "$ssid" ]]
}

disable_config() {
  python3 - "$CONFIG" <<'PY'
import json,sys,os,time
path=sys.argv[1]
d={}
if os.path.exists(path):
    try: d=json.load(open(path))
    except Exception: d={}
d['enabled']=False
d['disabled_at']=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
os.makedirs(os.path.dirname(path), exist_ok=True)
open(path,'w').write(json.dumps(d, ensure_ascii=False, indent=2)+'\n')
os.chmod(path,0o600)
PY
}

wait_for_iface() {
  local i
  for i in $(seq 1 30); do
    if ip link show "$IFACE" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  return 1
}

wait_for_nm() {
  local i
  for i in $(seq 1 30); do
    if nmcli -t -f RUNNING general status 2>/dev/null | grep -q '^running'; then
      return 0
    fi
    sleep 1
  done
  return 1
}

ensure_ap_connection() {
  if [[ ! -f "$AP_CONN" ]]; then
    log "AP connection missing, creating $AP_CONN"
    cat > "$AP_CONN" <<'EOF'
[connection]
id=CouchPotatoGM
type=wifi
interface-name=wlan0
autoconnect=true
autoconnect-priority=100

[wifi]
mode=ap
ssid=CouchPotatoGM
band=bg
channel=6

[wifi-security]
key-mgmt=wpa-psk
psk=couchcouch

[ipv4]
method=shared
address1=10.10.0.1/24

[ipv6]
method=ignore
EOF
    chmod 600 "$AP_CONN"
  fi
}

nm_reload() { nmcli con reload 2>/dev/null || true; }

bring_up_ap() {
  ensure_ap_connection
  rfkill unblock wifi 2>/dev/null || true
  rfkill unblock all 2>/dev/null || true
  nm_reload
  nmcli radio wifi on 2>/dev/null || true
  nmcli dev set "$IFACE" managed yes 2>/dev/null || true
  nmcli con mod "CouchPotatoGM" connection.autoconnect yes 2>/dev/null || true
  nmcli con mod "couchpotato-Home" connection.autoconnect no 2>/dev/null || true
  nmcli con down "couchpotato-Home" 2>/dev/null || true
  nmcli con down "CouchPotatoGM" 2>/dev/null || true
  sleep 1
  nmcli con up "CouchPotatoGM" ifname "$IFACE" 2>/dev/null || nmcli con up "CouchPotatoGM" 2>/dev/null || true
}

is_ap_active() {
  nmcli -t -f NAME,TYPE,DEVICE con show --active 2>/dev/null | grep -q '^CouchPotatoGM:802-11-wireless:' && return 0
  nmcli -t -f NAME,DEVICE con show --active 2>/dev/null | grep -q '^CouchPotatoGM:' && return 0
  return 1
}

write_home_connection() {
  local ssid="$1" psk="$2" static_ip="${3:-}"
  python3 - "$HOME_CONN" "$ssid" "$psk" "$static_ip" <<'PY'
import sys,os,ipaddress
path,ssid,psk,static_ip=sys.argv[1:5]
def esc(v):
    return v.replace('\\','\\\\').replace('\n','\\n')

ipv4_block = "[ipv4]\nmethod=auto\n"
static_ip = (static_ip or "").strip()
if static_ip:
    try:
        ip = ipaddress.IPv4Address(static_ip)
        parts = str(ip).split('.')
        gateway = '.'.join(parts[:3] + ['1'])
        ipv4_block = "[ipv4]\nmethod=manual\naddress1=%s/24,%s\ndns=%s;1.1.1.1;\n" % (ip, gateway, gateway)
    except Exception:
        pass

content = """[connection]
id=couchpotato-Home
type=wifi
interface-name=wlan0
autoconnect=false
autoconnect-priority=10

[wifi]
mode=infrastructure
ssid=%s

[wifi-security]
key-mgmt=wpa-psk
psk=%s

%s
[ipv6]
method=auto
addr-gen-mode=default
""" % (esc(ssid), esc(psk), ipv4_block)
os.makedirs(os.path.dirname(path), exist_ok=True)
open(path,'w').write(content)
os.chmod(path,0o600)
PY
}

bring_up_sta() {
  local ssid="$1" psk="$2" static_ip="${3:-}"
  write_home_connection "$ssid" "$psk" "$static_ip"
  nm_reload
  nmcli con mod "CouchPotatoGM" connection.autoconnect no 2>/dev/null || true
  nmcli con down "CouchPotatoGM" 2>/dev/null || true
  nmcli con mod "couchpotato-Home" connection.autoconnect no 2>/dev/null || true
  nmcli con up "couchpotato-Home" ifname "$IFACE" 2>/dev/null || nmcli con up "couchpotato-Home" 2>/dev/null || true
}

is_sta_connected() {
  local ssid="$1"
  local active
  active=$(nmcli -t -f NAME,TYPE,DEVICE con show --active 2>/dev/null || true)
  echo "$active" | grep -q '^couchpotato-Home:' || return 1
  ip -4 -o addr show dev "$IFACE" 2>/dev/null | grep -q 'inet ' || return 1
  return 0
}

wait_for_sta() {
  local ssid="$1" timeout="$2" i
  for i in $(seq 1 "$timeout"); do
    if is_sta_connected "$ssid"; then
      return 0
    fi
    sleep 1
  done
  return 1
}

mode_ap() {
  local reason="${1:-manual}" i
  log "Switching to AP mode ($reason)"
  write_status "ap" "starting" "CouchPotatoGM AP wird gestartet ($reason)" ""

  if ! wait_for_nm; then
    log "NetworkManager not ready"
    write_status "ap" "error" "NetworkManager nicht bereit." ""
  fi
  if ! wait_for_iface; then
    log "Interface $IFACE not found"
  fi

  for i in $(seq 1 5); do
    bring_up_ap
    sleep 3
    if is_ap_active; then
      write_status "ap" "active" "CouchPotatoGM AP aktiv. Setup ueber WLAN 'CouchPotatoGM' (Passwort: couchcouch), dann http://10.10.0.1/" ""
      log "AP mode active (attempt $i)"
      return 0
    fi
    log "AP not active yet (attempt $i), retrying..."
    nmcli con reload 2>/dev/null || true
    sleep 2
  done

  write_status "ap" "starting" "AP-Start versucht, aber noch nicht bestaetigt aktiv. SSID: CouchPotatoGM" ""
  log "AP bring-up finished without confirmed active state"
  return 0
}

mode_sta() {
  local ssid psk static_ip
  ssid=$(read_config_field ssid)
  psk=$(read_config_field psk)
  static_ip=$(read_config_field static_ip)
  log "Trying STA mode for SSID '$ssid'"
  write_status "sta" "connecting" "Verbinde mit Heim-WLAN '$ssid'..." "$ssid"
  bring_up_sta "$ssid" "$psk" "$static_ip"
  if wait_for_sta "$ssid" "$CONNECT_TIMEOUT"; then
    write_status "sta" "connected" "Verbunden mit Heim-WLAN '$ssid'." "$ssid"
    log "STA connected to '$ssid'"
    return 0
  else
    log "STA connection to '$ssid' failed/timed out; falling back to AP"
    write_status "sta" "failed" "Verbindung mit '$ssid' fehlgeschlagen. Fallback auf CouchPotatoGM-AP." "$ssid"
    mode_ap "fallback-nach-fehlversuch"
    return 1
  fi
}

cmd_auto() {
  sleep 2
  if has_force_ap; then
    log "force-ap marker found on boot partition"
    clear_force_ap
    disable_config || true
    mode_ap "force-ap"
    return 0
  fi
  if config_enabled; then
    mode_sta || true
  else
    mode_ap "keine-konfiguration"
  fi
}

cmd_apply() {
  sleep 1
  if config_enabled; then
    mode_sta || true
  else
    mode_ap "konfiguration-deaktiviert"
  fi
}

cmd_status() {
  if [[ -f "$RUNTIME_STATUS" ]]; then cat "$RUNTIME_STATUS";
  elif [[ -f "$STATUS" ]]; then cat "$STATUS";
  else echo '{"mode":"unknown","state":"unknown","message":"kein Status"}'; fi
}

cmd_scan() {
  python3 - <<'PY'
import subprocess, json
try:
    subprocess.run(["nmcli","dev","wifi","rescan"],capture_output=True,text=True,timeout=15)
except Exception:
    pass
try:
    r=subprocess.run(["nmcli","-t","-f","SSID,SIGNAL,SECURITY,IN-USE","dev","wifi","list"],capture_output=True,text=True,timeout=20)
    nets=[]; seen=set()
    for line in r.stdout.splitlines():
        parts=[]; cur=''; esc=False
        for ch in line:
            if esc: cur+=ch; esc=False
            elif ch=='\\': esc=True
            elif ch==':': parts.append(cur); cur=''
            else: cur+=ch
        parts.append(cur)
        if len(parts) < 4: continue
        ssid, signal, sec, inuse = parts[0], parts[1], parts[2], parts[3]
        if not ssid or ssid in seen: continue
        seen.add(ssid)
        try: signal_i=int(signal)
        except Exception: signal_i=0
        nets.append({"ssid":ssid,"signal":signal_i,"security":sec or "","in_use":inuse=='*'})
    nets.sort(key=lambda x:(-x['signal'], x['ssid'].lower()))
    print(json.dumps({"ok":True,"networks":nets}, ensure_ascii=False))
except Exception as e:
    print(json.dumps({"ok":False,"error":str(e),"networks":[]}, ensure_ascii=False))
PY
}

case "${1:-auto}" in
  auto) cmd_auto ;;
  apply) cmd_apply ;;
  ap) mode_ap "manual" ;;
  status) cmd_status ;;
  scan) cmd_scan ;;
  *) echo "Usage: $0 {auto|apply|ap|status|scan}" >&2; exit 2 ;;
esac
