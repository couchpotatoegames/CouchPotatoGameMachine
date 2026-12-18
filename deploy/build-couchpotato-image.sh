#!/usr/bin/env bash
set -euo pipefail

# Build a finished CouchPotatoGameMachine Raspberry Pi image (Pi Zero W / armhf).
# Linux host required: sudo, losetup, sfdisk, parted, mkfs.vfat, mkfs.ext4, mount, rsync, openssl/python3, xz optional.
#
# Usage:
#   sudo ./deploy/build-couchpotato-image.sh \
#     --base ~/Downloads/raspios-bookworm-armhf-lite.img.xz \
#     --out  ./out/couchpotato-pizero.img \
#     [--platform-src .] [--app-zip /path/to/mightycats-app.zip]

BASE=""
OUT=""
WORK=""
SIZE_GB=6
DATA_MB=512
PLATFORM_SRC=""
APP_ZIP=""
HOSTNAME_NAME="couchpotato"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --base) BASE="$2"; shift 2;;
    --out) OUT="$2"; shift 2;;
    --work) WORK="$2"; shift 2;;
    --platform-src) PLATFORM_SRC="$2"; shift 2;;
    --app-zip) APP_ZIP="$2"; shift 2;;
    --size-gb) SIZE_GB="$2"; shift 2;;
    --data-mb) DATA_MB="$2"; shift 2;;
    -h|--help) sed -n '2,40p' "$0"; exit 0;;
    *) echo "Unknown arg: $1" >&2; exit 2;;
  esac
done

if [[ -z "$BASE" || -z "$OUT" ]]; then
  echo "Usage: sudo $0 --base <raspios-armhf-lite.img[.xz]> --out <couchpotato.img> [--platform-src <repo-dir>] [--app-zip <app.zip>]" >&2
  exit 2
fi
if [[ $EUID -ne 0 ]]; then
  echo "Run as root (sudo)." >&2
  exit 1
fi

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_DIR=$(cd -- "$SCRIPT_DIR/.." && pwd)
PLATFORM_SRC=${PLATFORM_SRC:-$REPO_DIR}
OUT=$(realpath -m "$OUT")
BASE=$(realpath -m "$BASE")
[[ -z "$APP_ZIP" ]] || APP_ZIP=$(realpath -m "$APP_ZIP")
WORK=${WORK:-$(mktemp -d /tmp/couchpotato-build.XXXXXX)}
mkdir -p "$WORK" "$(dirname "$OUT")"

log() { echo "[couchpotato-build] $*"; }
cleanup() {
  set +e
  if mountpoint -q "$WORK/root"; then umount "$WORK/root/boot/firmware" 2>/dev/null || umount "$WORK/root/boot" 2>/dev/null || true; umount "$WORK/root"; fi
  if mountpoint -q "$WORK/boot"; then umount "$WORK/boot"; fi
  if mountpoint -q "$WORK/data"; then umount "$WORK/data"; fi
  if [[ -n "${LOOPDEV:-}" ]]; then losetup -d "$LOOPDEV" 2>/dev/null || true; fi
}
trap cleanup EXIT

IMG="$WORK/base.img"
if [[ "$BASE" == *.xz ]]; then
  log "Decompressing base image..."
  xz -dc "$BASE" > "$IMG"
else
  log "Copying base image..."
  cp "$BASE" "$IMG"
fi

log "Resizing image to ${SIZE_GB}GB..."
truncate -s "${SIZE_GB}G" "$IMG"

log "Partitioning (boot + root + ${DATA_MB}MB data)..."
P1_START=$(sfdisk -J "$IMG" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d["partitiontable"]["partitions"][0]["start"])')
P2_START=$(sfdisk -J "$IMG" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d["partitiontable"]["partitions"][1]["start"])')
SECTOR_SIZE=$(sfdisk -J "$IMG" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d["partitiontable"]["sectorsize"])')
TOTAL_SECTORS=$(( SIZE_GB * 1024 * 1024 * 1024 / SECTOR_SIZE ))
DATA_SECTORS=$(( DATA_MB * 1024 * 1024 / SECTOR_SIZE ))
P3_START=$(( TOTAL_SECTORS - DATA_SECTORS - 2048 ))
P3_START=$(( (P3_START / 2048) * 2048 ))
P2_END=$(( P3_START - 1 ))

sfdisk "$IMG" <<EOF
label: dos
unit: sectors

${P1_START},$((P2_START-P1_START)),c,*
${P2_START},$((P2_END-P2_START+1)),83
${P3_START},,83
EOF

LOOPDEV=$(losetup --find --show -P "$IMG")
log "Loop device: $LOOPDEV"
sleep 1
BOOTDEV="${LOOPDEV}p1"
ROOTDEV="${LOOPDEV}p2"
DATADEV="${LOOPDEV}p3"

log "Checking/resizing root filesystem..."
e2fsck -fy "$ROOTDEV" || true
resize2fs "$ROOTDEV"

log "Creating data filesystem (label=CPDATA)..."
mkfs.ext4 -F -L CPDATA "$DATADEV"
mkdir -p "$WORK/data"
mount "$DATADEV" "$WORK/data"
mkdir -p "$WORK/data/apps" "$WORK/data/inbox" "$WORK/data/wifi" "$WORK/data/platform"
chown -R 1000:1000 "$WORK/data" || true
cat > "$WORK/data/README.txt" <<'D'
CouchPotatoGameMachine persistent data partition.
Stored here: installed apps, wifi config, platform state.
D
umount "$WORK/data"

mkdir -p "$WORK/root"
mount "$ROOTDEV" "$WORK/root"
if [[ -d "$WORK/root/boot/firmware" ]]; then
  mount "$BOOTDEV" "$WORK/root/boot/firmware"
else
  mkdir -p "$WORK/root/boot"
  mount "$BOOTDEV" "$WORK/root/boot"
fi

ROOT="$WORK/root"
BOOT="$WORK/root/boot/firmware"
[[ -d "$BOOT" ]] || BOOT="$WORK/root/boot"
install_file() { mkdir -p "$(dirname "$2")"; cp "$1" "$2"; }

log "Configuring hostname/hosts..."
echo "couchpotato" > "$ROOT/etc/hostname"
cat > "$ROOT/etc/hosts" <<EOF
127.0.0.1   localhost
127.0.1.1   couchpotato couchpotato.local

::1         localhost ip6-localhost ip6-loopback
ff02::1     ip6-allnodes
ff02::2     ip6-allrouters
EOF

log "Enabling SSH and setting pi password (raspberry)..."
mkdir -p "$ROOT/etc/systemd/system/multi-user.target.wants"
ln -sf /lib/systemd/system/ssh.service "$ROOT/etc/systemd/system/multi-user.target.wants/ssh.service" 2>/dev/null || \
ln -sf /usr/lib/systemd/system/ssh.service "$ROOT/etc/systemd/system/multi-user.target.wants/ssh.service" 2>/dev/null || true
touch "$BOOT/ssh"
if command -v ssh-keygen >/dev/null 2>&1; then
  mkdir -p "$ROOT/etc/ssh"
  for t in rsa ecdsa ed25519; do
    if [[ ! -f "$ROOT/etc/ssh/ssh_host_${t}_key" ]]; then
      ssh-keygen -q -N "" -t "$t" -f "$ROOT/etc/ssh/ssh_host_${t}_key" || true
    fi
  done
fi
if ! grep -q '^pi:' "$ROOT/etc/passwd"; then
  chroot "$ROOT" /usr/sbin/useradd -m -s /bin/bash -G sudo,adm,dialout,cdrom,audio,video,plugdev,games,users,input,netdev,render pi || \
  echo 'pi:x:1000:1000:,,,:/home/pi:/bin/bash' >> "$ROOT/etc/passwd"
  grep -q '^pi:' "$ROOT/etc/group" || echo 'pi:x:1000:' >> "$ROOT/etc/group"
  mkdir -p "$ROOT/home/pi"
  chown 1000:1000 "$ROOT/home/pi"
else
  sed -i 's#^\(pi:[^:]*:[^:]*:[^:]*:[^:]*:[^:]*:\).*#\1/bin/bash#' "$ROOT/etc/passwd" || true
fi
PI_HASH=''
if command -v openssl >/dev/null 2>&1; then
  PI_HASH=$(openssl passwd -6 raspberry)
elif command -v python3 >/dev/null 2>&1; then
  PI_HASH=$(python3 -c 'import crypt; print(crypt.crypt("raspberry", crypt.mksalt(crypt.METHOD_SHA512)))' 2>/dev/null || true)
fi
[[ -n "$PI_HASH" ]] || { echo "Could not generate password hash (need openssl/python3)." >&2; exit 1; }
if grep -q '^pi:' "$ROOT/etc/shadow"; then
  python3 - "$ROOT/etc/shadow" "$PI_HASH" <<'PY'
import sys
path,h=sys.argv[1],sys.argv[2]
lines=open(path).read().splitlines(); out=[]
for l in lines:
    if l.startswith('pi:'):
        p=l.split(':'); p[1]=h; out.append(':'.join(p))
    else: out.append(l)
open(path,'w').write('\n'.join(out)+'\n')
PY
else
  echo "pi:${PI_HASH}:19700:0:99999:7:::" >> "$ROOT/etc/shadow"
fi

log "Installing CouchPotatoGameMachine platform..."
install -d -o 1000 -g 1000 "$ROOT/home/pi/couchpotato"
rsync -a --delete \
  --exclude '.git' --exclude 'out' --exclude 'dist' --exclude '__pycache__' --exclude '.opencode' --exclude 'data' \
  "$PLATFORM_SRC/" "$ROOT/home/pi/couchpotato/"
chown -R 1000:1000 "$ROOT/home/pi/couchpotato"

log "Installing systemd services and helpers..."
install -d "$ROOT/usr/local/sbin" "$ROOT/etc/systemd/system" "$ROOT/etc/sudoers.d"
cp "$PLATFORM_SRC/deploy/etc/systemd/system/"*.service "$ROOT/etc/systemd/system/"
cp "$PLATFORM_SRC/deploy/usr/local/sbin/"* "$ROOT/usr/local/sbin/"
chmod +x "$ROOT/usr/local/sbin/"couchpotato-*.sh
chmod +x "$ROOT/usr/local/sbin/"couchpotato-ble.py 2>/dev/null || true
cp "$PLATFORM_SRC/deploy/etc/sudoers.d/"* "$ROOT/etc/sudoers.d/"
chmod 0440 "$ROOT/etc/sudoers.d/"couchpotato-*

ln -sf /etc/systemd/system/couchpotato.service "$ROOT/etc/systemd/system/multi-user.target.wants/couchpotato.service"
ln -sf /etc/systemd/system/couchpotato-net.service "$ROOT/etc/systemd/system/multi-user.target.wants/couchpotato-net.service"
ln -sf /etc/systemd/system/couchpotato-wifi-unblock.service "$ROOT/etc/systemd/system/multi-user.target.wants/couchpotato-wifi-unblock.service"
ln -sf /etc/systemd/system/couchpotato-wifi.service "$ROOT/etc/systemd/system/multi-user.target.wants/couchpotato-wifi.service"
ln -sf /etc/systemd/system/couchpotato-time-restore.service "$ROOT/etc/systemd/system/multi-user.target.wants/couchpotato-time-restore.service"

# BLE provisioning (optional, enabled by default)
ln -sf /etc/systemd/system/couchpotato-ble.service "$ROOT/etc/systemd/system/multi-user.target.wants/couchpotato-ble.service" 2>/dev/null || true
ln -sf /lib/systemd/system/bluetooth.service "$ROOT/etc/systemd/system/multi-user.target.wants/bluetooth.service" 2>/dev/null || \
ln -sf /usr/lib/systemd/system/bluetooth.service "$ROOT/etc/systemd/system/multi-user.target.wants/bluetooth.service" 2>/dev/null || true

log "Configuring NetworkManager AP (CouchPotato)..."
mkdir -p "$ROOT/etc/NetworkManager/system-connections" "$ROOT/etc/NetworkManager/dnsmasq-shared.d" "$ROOT/etc/NetworkManager/conf.d"
cat > "$ROOT/etc/NetworkManager/system-connections/CouchPotato.nmconnection" <<'EOF'
[connection]
id=CouchPotatoGM
type=wifi
interface-name=wlan0
autoconnect=true
autoconnect-priority=100

[wifi]
mode=ap
ssid=CouchPotatoGMGM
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
chmod 600 "$ROOT/etc/NetworkManager/system-connections/CouchPotato.nmconnection"

cat > "$ROOT/etc/NetworkManager/system-connections/eth0-dhcp.nmconnection" <<'EOF'
[connection]
id=eth0-dhcp
type=ethernet
interface-name=eth0
autoconnect=true
autoconnect-priority=10

[ethernet]

[ipv4]
method=auto

[ipv6]
method=auto
addr-gen-mode=default
EOF
chmod 600 "$ROOT/etc/NetworkManager/system-connections/eth0-dhcp.nmconnection"

cp "$PLATFORM_SRC/deploy/etc/NetworkManager/dnsmasq-shared.d/couchpotato.conf" "$ROOT/etc/NetworkManager/dnsmasq-shared.d/couchpotato.conf"
cp "$PLATFORM_SRC/deploy/etc/NetworkManager/conf.d/couchpotato.conf" "$ROOT/etc/NetworkManager/conf.d/couchpotato.conf"

mkdir -p "$ROOT/etc/modprobe.d"
cat > "$ROOT/etc/modprobe.d/cfg80211.conf" <<'EOF'
options cfg80211 ieee80211_regdom=DE
EOF

log "Configuring Avahi (couchpotato.local)..."
mkdir -p "$ROOT/etc/avahi/services"
cp "$PLATFORM_SRC/deploy/etc/avahi/services/couchpotato-http.service" "$ROOT/etc/avahi/services/couchpotato-http.service"
if [[ -f "$ROOT/etc/avahi/avahi-daemon.conf" ]]; then
  python3 - "$ROOT/etc/avahi/avahi-daemon.conf" <<'PY'
import re,sys
path=sys.argv[1]
t=open(path).read()
def setv(key,val):
    global t
    if re.search(r'^#?'+re.escape(key)+r'=',t,re.M):
        t=re.sub(r'^#?'+re.escape(key)+r'=.*', key+'='+val, t, flags=re.M)
    else:
        t=t.replace('[server]', '[server]\n'+key+'='+val,1)
setv('host-name','couchpotato')
setv('use-ipv4','yes')
setv('use-ipv6','yes')
open(path,'w').write(t)
PY
fi
ln -sf /lib/systemd/system/avahi-daemon.service "$ROOT/etc/systemd/system/multi-user.target.wants/avahi-daemon.service" 2>/dev/null || \
ln -sf /usr/lib/systemd/system/avahi-daemon.service "$ROOT/etc/systemd/system/multi-user.target.wants/avahi-daemon.service" 2>/dev/null || true

log "Setting up persistent data partition mount..."
mkdir -p "$ROOT/var/lib/couchpotato"
cat >> "$ROOT/etc/fstab" <<'EOF'

# CouchPotatoGameMachine persistent data (RW). System root is overlayed/read-only.
LABEL=CPDATA  /var/lib/couchpotato  ext4  defaults,noatime,nofail,x-systemd.device-timeout=5s  0  2
EOF
mkdir -p "$ROOT/var/lib/couchpotato/apps" "$ROOT/var/lib/couchpotato/wifi" "$ROOT/var/lib/couchpotato/inbox"
chown -R 1000:1000 "$ROOT/var/lib/couchpotato" || true

log "Optimizing boot config for headless kiosk..."
CONFIG_FILE="$BOOT/config.txt"
if [[ -f "$CONFIG_FILE" ]]; then
  python3 - "$CONFIG_FILE" <<'PY'
import sys
p=sys.argv[1]
t=open(p).read()
repls = [
    ('camera_auto_detect=1','camera_auto_detect=0'),
    ('display_auto_detect=1','display_auto_detect=0'),
    ('dtparam=audio=on','dtparam=audio=off'),
]
for a,b in repls:
    t=t.replace(a,b)
if 'dtoverlay=disable-bt' not in t:
    t=t.replace('[all]','dtoverlay=disable-bt\nboot_delay=0\n\n[all]',1)
elif 'boot_delay=0' not in t:
    t=t.replace('[all]','boot_delay=0\n\n[all]',1)
open(p,'w').write(t)
print('config.txt optimized')
PY
fi

log "Enabling read-only root overlay (systemd volatile overlay) + tmpfs logs..."
CMDLINE_FILE="$BOOT/cmdline.txt"
if [[ -f "$CMDLINE_FILE" ]]; then
  BOOT_PARTUUID=$(blkid -s PARTUUID -o value "$BOOTDEV" 2>/dev/null || true)
  ROOT_PARTUUID=$(blkid -s PARTUUID -o value "$ROOTDEV" 2>/dev/null || true)
  python3 - "$CMDLINE_FILE" "$ROOT_PARTUUID" <<'PY'
import sys,re
p=sys.argv[1]
root_partuuid=sys.argv[2] if len(sys.argv)>2 else ''
t=open(p).read().strip()
for bad in [' quiet init=/usr/lib/raspberrypi-sys-mods/firstboot',' init=/usr/lib/raspberrypi-sys-mods/firstboot',' quiet init=/usr/lib/raspi-config/init_resize.sh',' init=/usr/lib/raspi-config/init_resize.sh',' sdhci.debug_quirks2=4']:
    t=t.replace(bad,'')
parts=t.split()
parts=[x for x in parts if x != 'resize']
t=' '.join(parts)
if root_partuuid:
    if re.search(r'root=PARTUUID=\S+', t):
        t=re.sub(r'root=PARTUUID=\S+', 'root=PARTUUID='+root_partuuid, t)
    elif re.search(r'root=\S+', t):
        t=re.sub(r'root=\S+', 'root=PARTUUID='+root_partuuid, t)
    else:
        t = t + ' root=PARTUUID=' + root_partuuid
if 'systemd.volatile=' not in t:
    t += ' systemd.volatile=overlay'
if 'fsck.repair=yes' not in t:
    t += ' fsck.repair=yes'
if 'cfg80211.ieee80211_regdom=' not in t:
    t += ' cfg80211.ieee80211_regdom=DE'
open(p,'w').write(t.strip()+'\n')
print(t.strip())
PY

  BOOT_MNT="/boot/firmware"
  if grep -qE '[[:space:]]/boot[[:space:]]' "$ROOT/etc/fstab" && ! grep -qE '[[:space:]]/boot/firmware[[:space:]]' "$ROOT/etc/fstab"; then
    BOOT_MNT="/boot"
  fi
  python3 - "$ROOT/etc/fstab" "$BOOT_PARTUUID" "$ROOT_PARTUUID" "$BOOT_MNT" <<'PY'
import sys, re
path, boot_pu, root_pu, boot_mnt = sys.argv[1:5]
lines = open(path).read().splitlines()
out = []
seen_boot = seen_root = False
for line in lines:
    if re.match(r'^\s*#', line) or not line.strip():
        out.append(line); continue
    parts = line.split()
    if len(parts) >= 6:
        mnt = parts[1]
        if mnt == '/' and root_pu:
            parts[0] = 'PARTUUID=' + root_pu
            line = '	'.join(parts); seen_root = True
        elif mnt in ('/boot/firmware', '/boot') and boot_pu:
            parts[0] = 'PARTUUID=' + boot_pu
            parts[1] = boot_mnt
            line = '	'.join(parts); seen_boot = True
        elif mnt == '/var/lib/couchpotato':
            parts[0] = 'LABEL=CPDATA'
            line = '	'.join(parts)
    out.append(line)
if not seen_root and root_pu:
    out.insert(0, 'PARTUUID=' + root_pu + '	/	ext4	defaults,noatime	0	1')
if not seen_boot and boot_pu:
    out.insert(0, 'PARTUUID=' + boot_pu + '	' + boot_mnt + '	vfat	defaults	0	2')
open(path, 'w').write('\n'.join(out) + '\n')
print('fstab fixed')
PY
else
  echo "cmdline.txt not found at $CMDLINE_FILE" >&2
fi

mkdir -p "$ROOT/etc/systemd/journald.conf.d"
cat > "$ROOT/etc/systemd/journald.conf.d/couchpotato.conf" <<'EOF'
[Journal]
Storage=volatile
RuntimeMaxUse=32M
EOF

log "Disabling unnecessary services..."
for svc in \
  userconfig.service \
  rpi-resize.service \
  resize2fs_once.service \
  systemd-growfs-root.service \
  apt-daily.service apt-daily.timer \
  apt-daily-upgrade.service apt-daily-upgrade.timer \
  man-db.timer man-db.service \
  ModemManager.service \
  bluetooth.service hciuart.service \
  triggerhappy.service triggerhappy.socket \
  rpi-eeprom-update.service \
  dphys-swapfile.service \
  keyboard-setup.service \
  console-setup.service \
  regenerate_ssh_host_keys.service \
  sshswitch.service \
  NetworkManager-wait-online.service \
  e2scrub_reap.service \
  e2scrub_all.timer \
  dpkg-db-backup.timer \
  logrotate.timer \
  remote-fs.target \
  systemd-pstore.service \
  cloud-init-local.service cloud-init-main.service cloud-init-network.service \
  cloud-config.service cloud-final.service cloud-init.target \
  udisks2.service \
; do
  rm -f "$ROOT/etc/systemd/system/multi-user.target.wants/$svc" \
        "$ROOT/etc/systemd/system/timers.target.wants/$svc" \
        "$ROOT/etc/systemd/system/sysinit.target.wants/$svc" \
        "$ROOT/etc/systemd/system/cloud-init.target.wants/$svc" \
        "$ROOT/etc/systemd/system/network-online.target.wants/$svc" || true
done

if [[ -f "$ROOT/etc/dphys-swapfile" ]]; then
  sed -i 's/^CONF_SWAPSIZE=.*/CONF_SWAPSIZE=0/' "$ROOT/etc/dphys-swapfile" || true
fi
rm -f "$ROOT/var/swap" || true
mkdir -p "$ROOT/etc/cloud"
touch "$ROOT/etc/cloud/cloud-init.disabled" || true
ln -sfn /lib/systemd/system/multi-user.target "$ROOT/etc/systemd/system/default.target" 2>/dev/null || true
mkdir -p "$ROOT/etc/ssh/sshd_config.d"
cat > "$ROOT/etc/ssh/sshd_config.d/10-couchpotato.conf" <<'EOF'
PasswordAuthentication yes
EOF
ln -sf /dev/null "$ROOT/etc/systemd/system/systemd-remount-fs.service" || true
ln -sf /dev/null "$ROOT/etc/systemd/system/NetworkManager-wait-online.service" || true

log "Optionally preinstall app package..."
# The data partition was unmounted after mkfs; remount it before writing app files.
mount "$DATADEV" "$WORK/data"
if [[ -n "$APP_ZIP" && -f "$APP_ZIP" ]]; then
  log "Preinstalling app ZIP: $APP_ZIP"
  APP_TMP="$WORK/appzip"
  mkdir -p "$APP_TMP"
  unzip -q "$APP_ZIP" -d "$APP_TMP"
  APP_ROOT="$APP_TMP"
  if [[ ! -f "$APP_ROOT/app.json" && ! -f "$APP_ROOT/index.html" ]]; then
    sub=$(find "$APP_TMP" -mindepth 1 -maxdepth 1 -type d | head -n1 || true)
    [[ -n "$sub" ]] && APP_ROOT="$sub"
  fi
  APP_ID=$(python3 - "$APP_ROOT" <<'PY'
import json,sys,os
root=sys.argv[1]
p=os.path.join(root,'app.json')
if os.path.exists(p):
    d=json.load(open(p)); print((d.get('id') or '').strip())
else:
    print('')
PY
)
  APP_NAME=$(python3 - "$APP_ROOT" <<'PY'
import json,sys,os
root=sys.argv[1]
p=os.path.join(root,'app.json')
if os.path.exists(p):
    d=json.load(open(p)); print((d.get('name') or d.get('id') or 'App').strip())
else:
    print('App')
PY
)
  APP_VER=$(python3 - "$APP_ROOT" <<'PY'
import json,sys,os
root=sys.argv[1]
p=os.path.join(root,'app.json')
v=''
if os.path.exists(p):
    d=json.load(open(p)); v=(d.get('version') or '').strip()
if not v:
    vp=os.path.join(root,'VERSION')
    if os.path.exists(vp): v=open(vp).read().strip()
print(v or '0.0.0')
PY
)
  APP_ENTRY=$(python3 - "$APP_ROOT" <<'PY'
import json,sys,os
root=sys.argv[1]
p=os.path.join(root,'app.json')
if os.path.exists(p):
    d=json.load(open(p)); print((d.get('entry') or 'index.html').strip())
else:
    print('index.html')
PY
)
  if [[ -z "$APP_ID" ]]; then
    echo "Preinstall app ZIP missing app.json id" >&2
    exit 1
  fi
  SAFE_VER=$(echo "$APP_VER" | tr -cd 'A-Za-z0-9._-')
  [[ -n "$SAFE_VER" ]] || SAFE_VER="0.0.0"
  TS=$(date +%Y%m%d-%H%M%S)
  REL="$WORK/data/apps/$APP_ID/releases/${SAFE_VER}-${TS}"
  mkdir -p "$REL"
  rsync -a "$APP_ROOT/" "$REL/"
  ln -sfn "$REL" "$WORK/data/apps/$APP_ID/current"
  python3 - "$WORK/data/apps/registry.json" "$APP_ID" "$APP_NAME" "$APP_VER" "$APP_ENTRY" "$APP_ROOT" <<'PY'
import json,sys,os,time
reg_path,app_id,name,ver,entry,root=sys.argv[1:7]
os.makedirs(os.path.dirname(reg_path), exist_ok=True)
reg={"apps":{},"updated_at":time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())}
if os.path.exists(reg_path):
    try:
        reg=json.load(open(reg_path))
    except Exception:
        pass
apps=reg.setdefault('apps',{})
meta={}
mj=os.path.join(root,'app.json')
if os.path.exists(mj):
    try: meta=json.load(open(mj))
    except Exception: meta={}
apps[app_id]={
  'id':app_id,'name':name,'version':ver,'type':meta.get('type','web-static'),
  'entry':entry,'description':meta.get('description',''),
  'update_url':meta.get('update_url',''),'icon':meta.get('icon',''),
  'installed_at':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),
  'source':'preinstalled'
}
reg['updated_at']=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())
open(reg_path,'w').write(json.dumps(reg,ensure_ascii=False,indent=2)+'\n')
print('registry updated')
PY
  chown -R 1000:1000 "$WORK/data" || true
fi
umount "$WORK/data"

log "Installing BLE provisioning dependency (best effort)..."
# bluez_peripheral is needed by couchpotato-ble.py; install into image if possible.
if command -v chroot >/dev/null 2>&1; then
  cp /etc/resolv.conf "$ROOT/etc/resolv.conf.bak" 2>/dev/null || true
  cp /etc/resolv.conf "$ROOT/etc/resolv.conf" 2>/dev/null || true
  chroot "$ROOT" /bin/bash -lc "apt-get update >/tmp/ble-apt.log 2>&1 && apt-get install -y python3-pip bluez >/tmp/ble-apt2.log 2>&1 && pip3 install --break-system-packages bluez-peripheral >/tmp/ble-pip.log 2>&1" || \
    log "BLE dependency install skipped/failed (install manually on device: pip3 install bluez-peripheral)"
  if [[ -f "$ROOT/etc/resolv.conf.bak" ]]; then mv -f "$ROOT/etc/resolv.conf.bak" "$ROOT/etc/resolv.conf"; else rm -f "$ROOT/etc/resolv.conf"; fi
fi

log "Writing release/start info..."
PLAT_VER=$(cat "$PLATFORM_SRC/VERSION" 2>/dev/null || echo "unknown")
cat > "$ROOT/etc/couchpotato-release" <<EOF
NAME=CouchPotatoGameMachine
PLATFORM_VERSION=$PLAT_VER
IMAGE_BUILD=$(date +%Y-%m-%d)
HOSTNAME=couchpotato
AP_SSID=CouchPotato
AP_IP=10.10.0.1
LAN=dhcp
SSH=pi:raspberry
DATA_PARTITION=LABEL=CPDATA /var/lib/couchpotato
EOF

cat > "$BOOT/START-HIER.txt" <<EOF
CouchPotatoGameMachine - START HIER

CouchPotatoGameMachine ist eine kleine virtuelle Konsole auf diesem Raspberry Pi.
Einfach verbinden und im Browser oeffnen.

VARIANTE A - CouchPotato-WLAN (direkt am Pi, kein Internet noetig):
  1. WLAN verbinden:  Name: CouchPotatoGM    Passwort: couchcouch
  2. Browser oeffnen:  http://couchpotato/
     (oder http://10.10.0.1/)

VARIANTE B - Im Heimnetz (Pi per LAN-Kabel am Router):
  Browser oeffnen:     http://couchpotato.local/

HEIM-WLAN EINRICHTEN (ohne LAN-Kabel):
  1. Mit WLAN "CouchPotatoGM" verbinden.
  2. http://couchpotato/admin/wifi.html oeffnen.
  3. Heim-WLAN auswaehlen/eingeben, Passwort speichern.
  4. Danach ins Heim-WLAN wechseln und http://couchpotato.local/ oeffnen.

WICHTIG:
- Strom einfach abziehen ist ok (System ist abgesichert).
- Apps/Spiele werden im Launcher installiert (ZIP hochladen oder URL).
- Standard-Zugang (SSH, nur lokal): pi / raspberry
- Fallback: Lege auf der Boot-Partition eine leere Datei "force-ap" an und starte neu.
EOF

sync
log "Unmounting..."
umount "$BOOTDEV" || true
umount "$ROOTDEV"
losetup -d "$LOOPDEV"
LOOPDEV=""

mv "$IMG" "$OUT"
log "Done: $OUT"
log "Flash with: sudo dd if='$OUT' of=/dev/sdX bs=4M conv=fsync status=progress"
