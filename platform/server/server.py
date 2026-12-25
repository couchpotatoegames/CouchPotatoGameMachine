#!/usr/bin/env python3
import argparse
import hashlib
import ipaddress
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

PORT = int(os.environ.get("COUCHPOTATO_PORT", "8000"))
ADDR = os.environ.get("COUCHPOTATO_ADDR", "::")
TLS_PORT = int(os.environ.get("COUCHPOTATO_TLS_PORT", "8443"))
TLS_CERT = os.environ.get("COUCHPOTATO_TLS_CERT", "")
TLS_KEY = os.environ.get("COUCHPOTATO_TLS_KEY", "")
TLS_AUTO = os.environ.get("COUCHPOTATO_TLS_AUTO", "1").strip().lower() not in {"0", "false", "no", "off"}

APP_DIR = os.path.dirname(os.path.abspath(__file__))
PLATFORM_UI_DIR = os.environ.get("COUCHPOTATO_UI_DIR", os.path.abspath(os.path.join(APP_DIR, "..", "ui")))
DATA_DIR = os.environ.get("COUCHPOTATO_DATA_DIR", "/var/lib/couchpotato")
APPS_DIR = os.path.join(DATA_DIR, "apps")
REGISTRY_PATH = os.path.join(APPS_DIR, "registry.json")
INBOX_DIR = os.path.join(DATA_DIR, "inbox")
WIFI_DIR = os.path.join(DATA_DIR, "wifi")
WIFI_CONFIG = os.path.join(WIFI_DIR, "config.json")
WIFI_STATUS = os.path.join(WIFI_DIR, "status.json")
TLS_DIR = os.path.join(DATA_DIR, "tls")
WIFI_RUNTIME_STATUS = "/run/couchpotato-wifi/status.json"
WIFI_HELPER = "/usr/local/sbin/couchpotato-wifi.sh"
# cpbase-Image-Kompatibilität (anderes Layout)
_CPBASE_WIFI_HELPER = "/usr/local/sbin/cpbase-wifi.sh"
if not os.path.exists(WIFI_HELPER) and os.path.exists(_CPBASE_WIFI_HELPER):
    WIFI_HELPER = _CPBASE_WIFI_HELPER
    WIFI_DIR = "/var/lib/couchpotato-base/wifi"
    WIFI_CONFIG = os.path.join(WIFI_DIR, "config.json")
    WIFI_STATUS = os.path.join(WIFI_DIR, "status.json")
    WIFI_RUNTIME_STATUS = "/run/couchpotato-base/status.json"
SET_TIME_HELPER = "/usr/local/sbin/couchpotato-set-time.sh"
DEFAULT_HOSTNAME = "couchpotato"
MAX_UPLOAD_BYTES = int(os.environ.get("COUCHPOTATO_MAX_UPLOAD_MB", "200")) * 1024 * 1024
INSTALL_LOCK = threading.Lock()

CAPTIVE_PROBE_PATHS = {
    "/generate_204", "/gen_204", "/hotspot-detect.html",
    "/library/test/success.html", "/connecttest.txt", "/redirect",
    "/ncsi.txt", "/success.txt",
}
KNOWN_HOSTS = {
    "localhost", "127.0.0.1", "::1",
    "couchpotato", "couchpotato.local", "couchpotato.home.arpa", "10.10.0.1",
}


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _read_text(path, default=""):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return f.read().strip()
    except Exception:
        return default


def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _fsync_path(path, is_dir=False):
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except Exception:
        pass


def _write_json_atomic(path, data, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    _fsync_path(os.path.dirname(path), is_dir=True)


def _ensure_dirs():
    for p in (DATA_DIR, APPS_DIR, INBOX_DIR, WIFI_DIR, TLS_DIR):
        os.makedirs(p, exist_ok=True)
    try:
        os.chmod(WIFI_DIR, 0o700)
    except Exception:
        pass
    try:
        os.chmod(TLS_DIR, 0o700)
    except Exception:
        pass
    if not os.path.exists(REGISTRY_PATH):
        _write_json_atomic(REGISTRY_PATH, {"apps": {}, "updated_at": _now_iso()})


def _safe_name(value):
    value = (value or "").strip().lower()
    allowed = "abcdefghijklmnopqrstuvwxyz0123456789-_."
    if not value or value in {".", ".."}:
        return ""
    if any(c not in allowed for c in value):
        return ""
    if value.startswith("."):
        return ""
    return value


def _is_safe_relpath(name):
    if not name or name.startswith("/"):
        return False
    parts = name.replace("\\", "/").split("/")
    return not any(p in ("", ".", "..") for p in parts)


def _canonical_target(host_header):
    host = (host_header or "").split(":")[0].lower()
    if host in {"10.10.0.1", "couchpotato", "couchpotato.local", "couchpotato.home.arpa", ""}:
        return "http://couchpotato/"
    return "http://%s/" % host


def _load_registry():
    _ensure_dirs()
    reg = _read_json(REGISTRY_PATH, None)
    if not isinstance(reg, dict) or not isinstance(reg.get("apps"), dict):
        reg = {"apps": {}, "updated_at": _now_iso()}
    return reg


def _save_registry(reg):
    reg["updated_at"] = _now_iso()
    _write_json_atomic(REGISTRY_PATH, reg)


def _app_dir(app_id):
    return os.path.join(APPS_DIR, app_id)


def _app_state_dir(app_id):
    return os.path.join(_app_dir(app_id), "state")


def _app_state_path(app_id, key):
    safe_app = _safe_name(app_id)
    safe_key = _safe_name(key)
    if not safe_app or not safe_key:
        return None, None, None
    return safe_app, safe_key, os.path.join(_app_state_dir(safe_app), safe_key + ".json")


def _app_current(app_id):
    return os.path.join(_app_dir(app_id), "current")


def _app_previous(app_id):
    return os.path.join(_app_dir(app_id), "previous")


def _app_releases(app_id):
    return os.path.join(_app_dir(app_id), "releases")


def _link_target(path):
    try:
        if os.path.lexists(path):
            return os.path.realpath(path)
    except Exception:
        pass
    return ""


def _atomic_symlink(target, link_path):
    os.makedirs(os.path.dirname(link_path), exist_ok=True)
    tmp = link_path + ".tmp"
    try:
        if os.path.lexists(tmp):
            os.remove(tmp)
    except Exception:
        pass
    os.symlink(target, tmp)
    os.replace(tmp, link_path)


def _remove_link(path):
    try:
        if os.path.lexists(path):
            os.remove(path)
    except Exception:
        pass


def _read_manifest(app_root):
    manifest = _read_json(os.path.join(app_root, "app.json"), None)
    if isinstance(manifest, dict):
        return manifest
    # fallback for simple packages
    version = _read_text(os.path.join(app_root, "VERSION"), "0.0.0")
    name = os.path.basename(app_root) or "App"
    return {"id": "", "name": name, "version": version, "type": "web-static", "entry": "index.html"}


def _validate_manifest(manifest, fallback_id=None):
    if not isinstance(manifest, dict):
        raise ValueError("app.json fehlt oder ist ungültig")
    app_id = _safe_name(manifest.get("id") or fallback_id or "")
    if not app_id:
        raise ValueError("Manifest braucht eine gültige id (a-z, 0-9, -, _, .)")
    name = str(manifest.get("name") or app_id).strip() or app_id
    version = str(manifest.get("version") or "0.0.0").strip() or "0.0.0"
    app_type = str(manifest.get("type") or "web-static").strip().lower()
    if app_type != "web-static":
        raise ValueError("Nur web-static Apps werden im MVP unterstützt")
    entry = str(manifest.get("entry") or "index.html").strip().replace("\\", "/")
    if not _is_safe_relpath(entry):
        raise ValueError("Ungültiger entry im Manifest")
    desc = str(manifest.get("description") or "").strip()
    update_url = str(manifest.get("update_url") or "").strip()
    icon = str(manifest.get("icon") or "").strip().replace("\\", "/")
    if icon and not _is_safe_relpath(icon):
        raise ValueError("Ungültiger icon-Pfad")
    return {
        "id": app_id,
        "name": name,
        "version": version,
        "type": app_type,
        "entry": entry,
        "description": desc,
        "update_url": update_url,
        "icon": icon,
    }


def _find_package_root(extract_dir):
    entries = [e for e in os.listdir(extract_dir) if not e.startswith("__MACOSX")]
    if not entries:
        return None
    candidates = [extract_dir]
    if len(entries) == 1:
        one = os.path.join(extract_dir, entries[0])
        if os.path.isdir(one):
            candidates.insert(0, one)
    for e in entries:
        p = os.path.join(extract_dir, e)
        if os.path.isdir(p):
            candidates.append(p)
    seen = set()
    for root in candidates:
        rp = os.path.realpath(root)
        if rp in seen:
            continue
        seen.add(rp)
        if os.path.isfile(os.path.join(root, "app.json")) or os.path.isfile(os.path.join(root, "index.html")):
            return root
    return None


def _safe_extract_zip(zip_path, dest_dir):
    with zipfile.ZipFile(zip_path) as z:
        infos = z.infolist()
        total = 0
        for info in infos:
            name = info.filename.replace("\\", "/")
            if not name or name.endswith("/"):
                continue
            if name.startswith("/") or ".." in name.split("/"):
                raise ValueError("Unsicherer Pfad im ZIP: %r" % (info.filename,))
            total += info.file_size
            if total > MAX_UPLOAD_BYTES:
                raise ValueError("ZIP-Inhalt zu groß")
        z.extractall(dest_dir)


def _verify_sha256sums(root):
    sums_path = os.path.join(root, "SHA256SUMS")
    if not os.path.isfile(sums_path):
        return True, "no SHA256SUMS (skipped)"
    with open(sums_path, "r", encoding="utf-8") as f:
        lines = [l.strip() for l in f if l.strip()]
    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            continue
        expected = parts[0].lower()
        name = parts[-1].lstrip("*")
        if not _is_safe_relpath(name):
            return False, "Ungültiger Name in SHA256SUMS: %r" % (name,)
        target = os.path.join(root, name)
        if not os.path.isfile(target):
            return False, "Datei fehlt laut SHA256SUMS: %s" % name
        h = hashlib.sha256()
        with open(target, "rb") as bf:
            for chunk in iter(lambda: bf.read(1024 * 1024), b""):
                h.update(chunk)
        if h.hexdigest().lower() != expected:
            return False, "Checksumme falsch: %s" % name
    return True, "ok"


def _app_status(app_id, reg_entry=None):
    reg = _load_registry()
    entry = reg_entry or reg.get("apps", {}).get(app_id, {})
    cur = _link_target(_app_current(app_id))
    prev = _link_target(_app_previous(app_id))
    manifest = _read_manifest(cur) if cur and os.path.isdir(cur) else {}
    manifest_norm = {}
    try:
        manifest_norm = _validate_manifest(manifest, fallback_id=app_id) if manifest else {}
    except Exception:
        manifest_norm = manifest if isinstance(manifest, dict) else {}
    version = manifest_norm.get("version") or entry.get("version") or _read_text(os.path.join(cur, "VERSION"), "")
    name = manifest_norm.get("name") or entry.get("name") or app_id
    entry_file = manifest_norm.get("entry") or entry.get("entry") or "index.html"
    icon = manifest_norm.get("icon") or entry.get("icon") or ""
    return {
        "id": app_id,
        "name": name,
        "version": version or "unbekannt",
        "type": manifest_norm.get("type") or entry.get("type") or "web-static",
        "entry": entry_file,
        "description": manifest_norm.get("description") or entry.get("description") or "",
        "update_url": manifest_norm.get("update_url") or entry.get("update_url") or "",
        "icon": icon,
        "installed": bool(cur and os.path.isdir(cur)),
        "has_previous": bool(prev and os.path.isdir(prev)),
        "current_release": os.path.basename(cur) if cur else "",
        "previous_release": os.path.basename(prev) if prev else "",
        "url": f"/apps/{app_id}/",
    }


def _list_apps():
    reg = _load_registry()
    apps = []
    ids = set(reg.get("apps", {}).keys())
    try:
        for name in os.listdir(APPS_DIR):
            if os.path.isdir(_app_dir(name)):
                ids.add(name)
    except Exception:
        pass
    for app_id in sorted(ids):
        st = _app_status(app_id, reg.get("apps", {}).get(app_id))
        if st.get("installed") or app_id in reg.get("apps", {}):
            apps.append(st)
    return apps


def _install_zip_file(zip_path, source="upload"):
    with INSTALL_LOCK:
        _ensure_dirs()
        ts = time.strftime("%Y%m%d-%H%M%S")
        work = tempfile.mkdtemp(prefix="extract-", dir=INBOX_DIR)
        try:
            _safe_extract_zip(zip_path, work)
            root = _find_package_root(work)
            if not root:
                raise ValueError("Ungültiges Paket: app.json oder index.html nicht gefunden")
            manifest = _validate_manifest(_read_manifest(root))
            app_id = manifest["id"]
            version = manifest["version"]
            entry = manifest["entry"]
            if not os.path.isfile(os.path.join(root, entry)):
                raise ValueError(f"Entry-Datei fehlt im Paket: {entry}")
            ok, msg = _verify_sha256sums(root)
            if not ok:
                raise ValueError("Paketprüfung fehlgeschlagen: %s" % msg)

            app_dir = _app_dir(app_id)
            releases = _app_releases(app_id)
            os.makedirs(releases, exist_ok=True)
            safe_ver = "".join(c for c in version if c.isalnum() or c in ".-_") or ("v" + ts)
            release_name = f"{safe_ver}-{ts}"
            target = os.path.join(releases, release_name)
            if os.path.exists(target):
                shutil.rmtree(target)
            shutil.copytree(root, target)

            install_meta = {
                "id": app_id,
                "name": manifest["name"],
                "version": version,
                "type": manifest["type"],
                "entry": entry,
                "description": manifest.get("description", ""),
                "update_url": manifest.get("update_url", ""),
                "icon": manifest.get("icon", ""),
                "installed_at": _now_iso(),
                "source": source,
                "sha256sums": msg,
            }
            _write_json_atomic(os.path.join(target, ".install.json"), install_meta)

            cur_link = _app_current(app_id)
            prev_link = _app_previous(app_id)
            prev = _link_target(cur_link)
            if prev and os.path.realpath(prev) != os.path.realpath(target):
                _atomic_symlink(prev, prev_link)
            _atomic_symlink(target, cur_link)

            reg = _load_registry()
            reg.setdefault("apps", {})[app_id] = {
                "id": app_id,
                "name": manifest["name"],
                "version": version,
                "type": manifest["type"],
                "entry": entry,
                "description": manifest.get("description", ""),
                "update_url": manifest.get("update_url", ""),
                "icon": manifest.get("icon", ""),
                "installed_at": install_meta["installed_at"],
                "source": source,
            }
            _save_registry(reg)
            return {"ok": True, "message": f"App installiert: {manifest['name']} {version}", "app": _app_status(app_id)}
        finally:
            shutil.rmtree(work, ignore_errors=True)


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 256), b''):
            h.update(chunk)
    return h.hexdigest()


def _download_to_file(url, dest, timeout=60):
    url = (url or "").strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("Nur http/https URLs sind erlaubt")
    req = Request(url, headers={"User-Agent": "CouchPotatoGameMachine/1.0"})
    total = 0
    with urlopen(req, timeout=timeout) as resp, open(dest, 'wb') as f:
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_UPLOAD_BYTES:
                raise ValueError("Download zu groß")
            f.write(chunk)
    return dest


def _install_from_url(url):
    url = (url or "").strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("Nur http/https URLs sind erlaubt")
    _ensure_dirs()
    tmp = tempfile.NamedTemporaryFile(prefix="download-", suffix=".zip", dir=INBOX_DIR, delete=False)
    tmp_path = tmp.name
    try:
        req = Request(url, headers={"User-Agent": "CouchPotatoGameMachine/1.0"})
        with urlopen(req, timeout=60) as resp, tmp:
            total = 0
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise ValueError("Download zu groß")
                tmp.write(chunk)
        return _install_zip_file(tmp_path, source=url)
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass


def _rollback_app(app_id):
    with INSTALL_LOCK:
        app_id = _safe_name(app_id)
        if not app_id:
            raise ValueError("Ungültige App-ID")
        cur = _app_current(app_id)
        prev = _app_previous(app_id)
        prev_t = _link_target(prev)
        if not prev_t or not os.path.isdir(prev_t):
            raise ValueError("Keine vorherige Version vorhanden")
        cur_t = _link_target(cur)
        _atomic_symlink(prev_t, cur)
        if cur_t and os.path.isdir(cur_t):
            _atomic_symlink(cur_t, prev)
        return {"ok": True, "message": "Vorherige Version aktiviert.", "app": _app_status(app_id)}


def _delete_app(app_id, keep_data=False):
    with INSTALL_LOCK:
        app_id = _safe_name(app_id)
        if not app_id:
            raise ValueError("Ungültige App-ID")
        app_dir = _app_dir(app_id)
        reg = _load_registry()
        reg.get("apps", {}).pop(app_id, None)
        _save_registry(reg)
        if not keep_data and os.path.isdir(app_dir):
            shutil.rmtree(app_dir)
        elif keep_data:
            _remove_link(_app_current(app_id))
        return {"ok": True, "message": "App entfernt.", "id": app_id}


def _wifi_read_config():
    data = _read_json(WIFI_CONFIG, {})
    if not isinstance(data, dict):
        return {"ssid": "", "enabled": False, "updated_at": "", "static_ip": ""}
    return {
        "ssid": str(data.get("ssid") or ""),
        "enabled": bool(data.get("enabled")),
        "updated_at": data.get("updated_at") or "",
        "static_ip": str(data.get("static_ip") or ""),
    }


def _wifi_read_status():
    for p in (WIFI_RUNTIME_STATUS, WIFI_STATUS):
        data = _read_json(p, None)
        if isinstance(data, dict):
            return data
    if os.path.exists(WIFI_HELPER):
        try:
            r = subprocess.run(["sudo", "-n", WIFI_HELPER, "status"], capture_output=True, text=True, timeout=10)
            if r.returncode == 0 and r.stdout.strip():
                data = json.loads(r.stdout)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {"mode": "unknown", "state": "unknown", "message": "Kein WLAN-Status verfügbar.", "ssid": "", "ips": {}}


def _wifi_save_config(ssid, psk, enabled=True, static_ip=""):
    _ensure_dirs()
    data = {"ssid": ssid, "psk": psk, "enabled": bool(enabled), "static_ip": static_ip, "updated_at": _now_iso()}
    _write_json_atomic(WIFI_CONFIG, data, mode=0o600)


def _wifi_disable_config():
    cfg = _read_json(WIFI_CONFIG, {})
    if not isinstance(cfg, dict):
        cfg = {}
    cfg["enabled"] = False
    cfg["disabled_at"] = _now_iso()
    _write_json_atomic(WIFI_CONFIG, cfg, mode=0o600)


def _run_helper_bg(helper, args):
    if not os.path.exists(helper):
        raise FileNotFoundError(f"Helfer nicht gefunden: {helper}")
    subprocess.Popen(["sudo", "-n", helper] + list(args), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

def _read_first_text(paths, default=""):
    for p in paths:
        try:
            if p and os.path.isfile(p):
                v = _read_text(p, "").strip()
                if v:
                    return v
        except Exception:
            pass
    return default


def _local_ip_addrs():
    ips = set()
    try:
        for fam, _, _, _, sockaddr in socket.getaddrinfo(socket.gethostname(), None):
            ip = sockaddr[0]
            try:
                ip_obj = ipaddress.ip_address(ip.split('%')[0])
            except Exception:
                continue
            if ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_multicast:
                continue
            ips.add(str(ip_obj))
    except Exception:
        pass
    for ip in ("127.0.0.1", "10.10.0.1"):
        ips.add(ip)
    return sorted(ips)


def _ensure_tls_cert(cert_path, key_path):
    if os.path.isfile(cert_path) and os.path.isfile(key_path):
        return cert_path, key_path
    os.makedirs(os.path.dirname(cert_path), exist_ok=True)
    os.makedirs(os.path.dirname(key_path), exist_ok=True)
    san = ["DNS:couchpotato.local", "DNS:couchpotato", "DNS:localhost", "IP:127.0.0.1", "IP:10.10.0.1"]
    for ip in _local_ip_addrs():
        entry = f"IP:{ip}"
        if entry not in san:
            san.append(entry)
    san_arg = ",".join(san)
    cmd = [
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-sha256", "-nodes",
        "-days", "3650",
        "-subj", "/CN=couchpotato.local",
        "-addext", f"subjectAltName={san_arg}",
        "-keyout", key_path,
        "-out", cert_path,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise RuntimeError("TLS-Zertifikat konnte nicht erzeugt werden: " + ((r.stderr or r.stdout or "").strip()[:400]))
    try:
        os.chmod(key_path, 0o600)
    except Exception:
        pass
    try:
        os.chmod(cert_path, 0o644)
    except Exception:
        pass
    return cert_path, key_path


def _platform_version():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(DATA_DIR, "platform", "current", "VERSION"),
        os.path.join(here, "..", "..", "VERSION"),
        os.path.join(PLATFORM_UI_DIR, "..", "..", "VERSION"),
        os.path.join(os.getcwd(), "VERSION"),
        "/home/pi/couchpotato/VERSION",
    ]
    v = _read_first_text(candidates, "")
    if v:
        return v
    # Fallback: aus installed.json (vom Self-Update geschrieben)
    try:
        data = _read_json(os.path.join(DATA_DIR, "platform", "installed.json"), {})
        if isinstance(data, dict):
            vv = str(data.get("version") or "").strip()
            if vv:
                return vv
    except Exception:
        pass
    return "unknown"


def _platform_update_url():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(DATA_DIR, "platform", "current", "UPDATE_URL.txt"),
        os.path.join(here, "..", "..", "UPDATE_URL.txt"),
        os.path.join(PLATFORM_UI_DIR, "..", "..", "UPDATE_URL.txt"),
        os.path.join(os.getcwd(), "UPDATE_URL.txt"),
        "/home/pi/couchpotato/UPDATE_URL.txt",
    ]
    return _read_first_text(candidates, "")


def _platform_update_info_url():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(DATA_DIR, "platform", "current", "UPDATE_INFO_URL.txt"),
        os.path.join(here, "..", "..", "UPDATE_INFO_URL.txt"),
        os.path.join(PLATFORM_UI_DIR, "..", "..", "UPDATE_INFO_URL.txt"),
        os.path.join(os.getcwd(), "UPDATE_INFO_URL.txt"),
        "/home/pi/couchpotato/UPDATE_INFO_URL.txt",
    ]
    return _read_first_text(candidates, DEFAULT_UPDATE_INFO_URL)


def _platform_installed_info():
    path = os.path.join(DATA_DIR, "platform", "installed.json")
    data = _read_json(path, {})
    if not isinstance(data, dict):
        data = {}
    return {
        "version": str(data.get("version") or _platform_version() or ""),
        "sha256": str(data.get("sha256") or ""),
        "installed_at": str(data.get("installed_at") or ""),
    }


def _write_platform_installed_info(version, sha256):
    path = os.path.join(DATA_DIR, "platform", "installed.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _write_json_atomic(path, {
        "version": version,
        "sha256": sha256,
        "installed_at": _now_iso(),
    })


def _read_local_update_info():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(DATA_DIR, "platform", "current", "update.json"),
        os.path.join(here, "..", "..", "update.json"),
        os.path.join(PLATFORM_UI_DIR, "..", "..", "update.json"),
        os.path.join(os.getcwd(), "update.json"),
        "/home/pi/couchpotato/update.json",
    ]
    for p in candidates:
        try:
            if p and os.path.isfile(p):
                data = _read_json(p, None)
                if isinstance(data, dict):
                    return {
                        "version": str(data.get("version") or "").strip(),
                        "sha256": str(data.get("sha256") or "").strip().lower(),
                        "url": str(data.get("url") or "").strip(),
                        "name": str(data.get("name") or "CouchPotatoGameMachine").strip(),
                    }
        except Exception:
            pass
    return None


def _fetch_platform_update_info():
    url = _platform_update_info_url()
    req = Request(url, headers={"User-Agent": "CouchPotatoGameMachine/1.0"})
    with urlopen(req, timeout=12) as resp:
        raw = resp.read(256 * 1024)
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("Ungültiges Update-Format")
    info = {
        "version": str(data.get("version") or "").strip(),
        "sha256": str(data.get("sha256") or "").strip().lower(),
        "url": str(data.get("url") or "").strip(),
        "name": str(data.get("name") or "CouchPotatoGameMachine").strip(),
    }
    if not info["version"] and not info["sha256"]:
        raise ValueError("Update-Info unvollständig")
    return {"ok": True, "info_url": url, "update": info}


def _platform_update_check():
    installed = _platform_installed_info()
    installed["version"] = installed.get("version") or _platform_version()
    result = {
        "ok": True,
        "installed": installed,
        "home_network": _is_home_network(),
    }
    upd = None
    info_url = _platform_update_info_url()
    if _is_home_network():
        try:
            remote = _fetch_platform_update_info()
            upd = remote["update"]
            info_url = remote.get("info_url") or info_url
        except Exception:
            upd = _read_local_update_info()
    else:
        upd = _read_local_update_info()
    if not upd:
        result["update_available"] = False
        result["message"] = "Update-Info nicht erreichbar."
        result["info_url"] = info_url
        return result
    result["update"] = upd
    result["info_url"] = info_url
    remote_ver = upd.get("version") or ""
    remote_sha = (upd.get("sha256") or "").lower()
    local_ver = str(installed.get("version") or "")
    local_sha = str(installed.get("sha256") or "").lower()
    available = False
    if remote_sha and local_sha:
        available = remote_sha != local_sha
    elif remote_ver and local_ver:
        available = remote_ver != local_ver
    else:
        available = bool(remote_ver or remote_sha)
    result["update_available"] = available
    if not _is_home_network() and available:
        result["message"] = "Update verfügbar, aber nur im Heimnetzwerk installierbar."
    else:
        result["message"] = "Update verfügbar." if available else "CouchPotato ist aktuell."
    return result


DEFAULT_CATALOG_URL = "https://raw.githubusercontent.com/couchpotatoegames/CouchPotatoGameMachine/master/catalog.json"
DEFAULT_UPDATE_INFO_URL = "https://raw.githubusercontent.com/couchpotatoegames/CouchPotatoGameMachine/master/update.json"


def _catalog_url():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(DATA_DIR, "platform", "current", "CATALOG_URL.txt"),
        os.path.join(here, "..", "..", "CATALOG_URL.txt"),
        os.path.join(PLATFORM_UI_DIR, "..", "..", "CATALOG_URL.txt"),
        os.path.join(os.getcwd(), "CATALOG_URL.txt"),
        "/home/pi/couchpotato/CATALOG_URL.txt",
    ]
    return _read_first_text(candidates, DEFAULT_CATALOG_URL)


def _local_catalog():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(DATA_DIR, "platform", "current", "catalog.json"),
        os.path.join(here, "..", "..", "catalog.json"),
        os.path.join(PLATFORM_UI_DIR, "..", "..", "catalog.json"),
        os.path.join(os.getcwd(), "catalog.json"),
        "/home/pi/couchpotato/catalog.json",
    ]
    for p in candidates:
        try:
            if p and os.path.isfile(p):
                data = _read_json(p, None)
                if isinstance(data, dict) and isinstance(data.get("apps"), list):
                    data["source"] = "local"
                    return data
        except Exception:
            pass
    return {"apps": [], "source": "none"}


def _fetch_catalog_remote(url):
    req = Request(url, headers={"User-Agent": "CouchPotatoGameMachine/1.0"})
    with urlopen(req, timeout=12) as resp:
        raw = resp.read(512 * 1024)
    data = json.loads(raw.decode("utf-8-sig"))
    if isinstance(data, list):
        data = {"apps": data}
    if not isinstance(data, dict) or not isinstance(data.get("apps"), list):
        raise ValueError("Ungültiges Katalog-Format")
    out = []
    for item in data.get("apps", []):
        if not isinstance(item, dict):
            continue
        app_id = str(item.get("id") or "").strip().lower()
        name = str(item.get("name") or app_id).strip()
        download_url = str(item.get("download_url") or item.get("url") or "").strip()
        if not app_id or not download_url:
            continue
        out.append({
            "id": app_id,
            "name": name,
            "description": str(item.get("description") or "").strip(),
            "version": str(item.get("version") or "").strip(),
            "download_url": download_url,
            "icon": str(item.get("icon") or "").strip(),
        })
    return {"apps": out, "source": "remote", "url": url}


def _local_zip_catalog():
    # Lokale App-ZIPs, die auf dem Host liegen (Inbox/Katalog) als installierbare Einträge.
    # Nur echte Spiele-Apps (mit app.json). Plattform-Updates etc. gehören nicht in den Katalog.
    items = []
    roots = [INBOX_DIR, os.path.join(DATA_DIR, "catalog")]
    for root in roots:
        if not os.path.isdir(root):
            continue
        for name in sorted(os.listdir(root)):
            if not name.lower().endswith(".zip"):
                continue
            if name.lower().startswith("platform-"):
                continue
            full = os.path.join(root, name)
            if not os.path.isfile(full):
                continue
            item = {
                "id": os.path.splitext(name)[0].lower(),
                "name": os.path.splitext(name)[0],
                "description": "Lokales Paket auf dem Gerät",
                "version": "",
                "download_url": "",
                "local_file": name,
                "icon": "📦",
            }
            # Versuche Metadaten aus dem ZIP zu lesen (nur Apps mit app.json aufnehmen)
            manifest = None
            try:
                with zipfile.ZipFile(full, "r") as z:
                    names = z.namelist()
                    manifest_name = None
                    for cand in ("app.json",):
                        if cand in names:
                            manifest_name = cand
                            break
                    if not manifest_name:
                        tops = sorted({n.split("/")[0] for n in names if n and not n.startswith("__MACOSX")})
                        if len(tops) == 1 and (tops[0] + "/app.json") in names:
                            manifest_name = tops[0] + "/app.json"
                    if manifest_name:
                        manifest = json.loads(z.read(manifest_name).decode("utf-8-sig"))
            except Exception:
                manifest = None
            if not manifest:
                continue
            try:
                m = _validate_manifest(manifest, fallback_id=item["id"])
                item["id"] = m["id"]
                item["name"] = m["name"] or item["name"]
                item["description"] = m["description"] or item["description"]
                item["version"] = m["version"] or item["version"]
                item["icon"] = m.get("icon") or item["icon"]
            except Exception:
                continue
            items.append(item)
    # dedupe by id, keep first
    seen = set()
    out = []
    for it in items:
        if it["id"] in seen:
            continue
        seen.add(it["id"])
        out.append(it)
    return out


def _is_home_network():
    # Heimnetz = STA verbunden. Ohne WLAN-Subsystem (Dev/PC) als verbunden behandeln.
    if not os.path.exists(WIFI_HELPER) and not os.path.exists(WIFI_STATUS):
        return True
    st = _wifi_read_status()
    mode = str(st.get("mode") or "").lower()
    state = str(st.get("state") or "").lower()
    return mode == "sta" and state in ("connected", "active", "online")


def _get_catalog():
    url = _catalog_url()
    cat = None
    if url:
        try:
            cat = _fetch_catalog_remote(url)
        except Exception:
            cat = None
    if not cat:
        cat = _local_catalog()
    # Lokale ZIPs auf dem Host ergänzen (neu generiert pro Aufruf)
    local_zips = _local_zip_catalog()
    merged = list(cat.get("apps") or [])
    seen = {str(a.get("id") or "").lower() for a in merged}
    for item in local_zips:
        if item["id"] not in seen:
            merged.append(item)
            seen.add(item["id"])
    cat["apps"] = merged
    cat["ok"] = True
    cat["catalog_url"] = url
    cat["source"] = cat.get("source") or "local"
    cat["generated_at"] = _now_iso()
    cat["home_network"] = _is_home_network()
    return cat


def _platform_status():
    return {
        "ok": True,
        "name": "CouchPotatoGameMachine",
        "hostname": socket.gethostname(),
        "port": PORT,
        "version": _platform_version(),
        "update_url": _platform_update_url(),
        "data_dir": DATA_DIR,
        "apps_dir": APPS_DIR,
        "ui_dir": PLATFORM_UI_DIR,
        "app_count": len(_list_apps()),
        "time": _now_iso(),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "CouchPotato/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send_bytes(self, code, body, content_type="application/octet-stream", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(code, body, "application/json; charset=utf-8")

    def _send_text(self, code, text, content_type="text/plain; charset=utf-8"):
        self._send_bytes(code, text.encode("utf-8"), content_type)

    def _redirect(self, target):
        body = b""
        self.send_response(302)
        self.send_header("Location", target)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_body(self, limit=MAX_UPLOAD_BYTES):
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0 or length > limit:
            raise ValueError("Upload zu groß")
        return self.rfile.read(length)

    def _read_json_body(self, limit=1024 * 1024):
        raw = self._read_body(limit=limit)
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception as e:
            raise ValueError("Ungültiges JSON") from e

    def _is_captive_probe(self):
        path = urlsplit(self.path).path
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        if path in CAPTIVE_PROBE_PATHS:
            return True
        if not host or host in KNOWN_HOSTS:
            return False
        try:
            socket.inet_pton(socket.AF_INET, host)
            return False
        except OSError:
            pass
        try:
            socket.inet_pton(socket.AF_INET6, host.strip("[]"))
            return False
        except OSError:
            pass
        if host.endswith(".local") or host.endswith(".fritz.box") or host.endswith(".home.arpa"):
            return False
        return True

    def _serve_file(self, fs_path, download_name=None, inject_html=None):
        if not os.path.isfile(fs_path):
            self._send_text(404, "Not found")
            return
        ctype = "application/octet-stream"
        name = os.path.basename(fs_path).lower()
        if name.endswith(".html"): ctype = "text/html; charset=utf-8"
        elif name.endswith(".css"): ctype = "text/css; charset=utf-8"
        elif name.endswith(".js"): ctype = "application/javascript; charset=utf-8"
        elif name.endswith(".json"): ctype = "application/json; charset=utf-8"
        elif name.endswith(".svg"): ctype = "image/svg+xml"
        elif name.endswith(".png"): ctype = "image/png"
        elif name.endswith(".jpg") or name.endswith(".jpeg"): ctype = "image/jpeg"
        elif name.endswith(".gif"): ctype = "image/gif"
        elif name.endswith(".webp"): ctype = "image/webp"
        elif name.endswith(".wav"): ctype = "audio/wav"
        elif name.endswith(".ogg"): ctype = "audio/ogg"
        elif name.endswith(".mp3"): ctype = "audio/mpeg"
        elif name.endswith(".txt"): ctype = "text/plain; charset=utf-8"
        elif name.endswith(".md"): ctype = "text/markdown; charset=utf-8"
        try:
            with open(fs_path, "rb") as f:
                data = f.read()
        except Exception:
            self._send_text(500, "Fehler beim Lesen")
            return
        if inject_html and ctype.startswith("text/html"):
            try:
                html = data.decode("utf-8", errors="replace")
                marker = inject_html.encode("utf-8")
                if b"cpgm-home-btn" not in data:
                    snippet = inject_html
                    lower = html.lower()
                    idx = lower.rfind("</body>")
                    if idx != -1:
                        html = html[:idx] + snippet + html[idx:]
                    else:
                        html = html + snippet
                    data = html.encode("utf-8")
            except Exception:
                pass
        headers = {}
        if download_name:
            headers["Content-Disposition"] = f'attachment; filename="{download_name}"'
        self._send_bytes(200, data, ctype, headers=headers)

    def _serve_ui(self, rel="index.html"):
        rel = rel.lstrip("/")
        if not rel:
            rel = "index.html"
        path = os.path.realpath(os.path.normpath(os.path.join(PLATFORM_UI_DIR, rel)))
        root = os.path.realpath(PLATFORM_UI_DIR)
        if not (path == root or path.startswith(root + os.sep)):
            self._send_text(403, "Forbidden")
            return
        if os.path.isdir(path):
            path = os.path.join(path, "index.html")
        self._serve_file(path)

    def _serve_app(self, app_id, rest):
        app_id = _safe_name(app_id)
        if not app_id:
            self._send_text(400, "Ungültige App-ID")
            return
        current = _link_target(_app_current(app_id))
        if not current or not os.path.isdir(current):
            self._send_text(404, "App nicht installiert")
            return
        manifest = {}
        try:
            manifest = _validate_manifest(_read_manifest(current), fallback_id=app_id)
        except Exception:
            manifest = {"entry": "index.html"}
        entry = manifest.get("entry") or "index.html"
        rel = rest or ""
        if rel == "" or rel == "/":
            rel = entry
        rel = rel.lstrip("/")
        fs = os.path.realpath(os.path.normpath(os.path.join(current, rel)))
        root = os.path.realpath(current)
        if not (fs == root or fs.startswith(root + os.sep)):
            self._send_text(403, "Forbidden")
            return
        if os.path.isdir(fs):
            fs = os.path.join(fs, "index.html")
        if not os.path.exists(fs):
            # SPA/static fallback? keep simple: only fallback to entry for directory-like requests
            if not rest or rest.endswith("/"):
                fs = os.path.normpath(os.path.join(current, entry))
            if not os.path.exists(fs):
                self._send_text(404, "Not found")
                return
        home_btn = (
            '<a id="cpgm-home-btn" href="/" aria-label="Zurück zur CouchPotatoGameMachine" title="Zurück zur CouchPotatoGameMachine" '
            'style="position:fixed;top:10px;left:10px;z-index:2147483647;width:42px;height:42px;border-radius:12px;'
            'display:flex;align-items:center;justify-content:center;background:rgba(255,247,239,.96);color:#7a4a22;'
            'border:1px solid #ecdccc;box-shadow:0 4px 14px rgba(0,0,0,.18);text-decoration:none;font:700 20px/1 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;'
            '-webkit-tap-highlight-color:transparent;">&#8962;</a>'
        )
        self._serve_file(fs, inject_html=home_btn)

    def _handle_apps_list(self):
        self._send_json(200, {"ok": True, "apps": _list_apps()})

    def _handle_app_status(self, app_id):
        app_id = _safe_name(app_id)
        if not app_id:
            self._send_json(400, {"ok": False, "error": "Ungültige App-ID"})
            return
        st = _app_status(app_id)
        if not st.get("installed") and app_id not in _load_registry().get("apps", {}):
            self._send_json(404, {"ok": False, "error": "App nicht gefunden"})
            return
        self._send_json(200, {"ok": True, "app": st})

    def _handle_get_app_state(self, app_id, key):
        safe_app, safe_key, spath = _app_state_path(app_id, key)
        if not safe_app or not safe_key:
            self._send_json(400, {"ok": False, "error": "Ungültige App-ID oder State-Key"})
            return
        data = _read_json(spath, None)
        self._send_json(200, {"ok": True, "app_id": safe_app, "key": safe_key, "state": data})

    def _handle_post_app_state(self, app_id, key):
        safe_app, safe_key, spath = _app_state_path(app_id, key)
        if not safe_app or not safe_key:
            self._send_json(400, {"ok": False, "error": "Ungültige App-ID oder State-Key"})
            return
        body = self._read_json_body(limit=64 * 1024)
        if isinstance(body, dict) and "state" in body and len(body.keys()) <= 3:
            state = body.get("state")
        else:
            state = body
        if state is None:
            self._send_json(400, {"ok": False, "error": "State fehlt"})
            return
        os.makedirs(os.path.dirname(spath), exist_ok=True)
        _write_json_atomic(spath, state)
        self._send_json(200, {"ok": True, "app_id": safe_app, "key": safe_key, "state": state})

    def _parse_multipart_file(self):
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return None, None
        # Parse boundary
        m = None
        for part in ctype.split(";"):
            part = part.strip()
            if part.lower().startswith("boundary="):
                b = part.split("=", 1)[1].strip()
                if b.startswith('"') and b.endswith('"'):
                    b = b[1:-1]
                m = b
                break
        if not m:
            raise ValueError("Multipart boundary fehlt")
        boundary = ("--" + m).encode("utf-8")
        end_boundary = ("--" + m + "--").encode("utf-8")
        body = self._read_body(limit=MAX_UPLOAD_BYTES + 1024 * 1024)
        # split
        parts = body.split(boundary)
        for raw_part in parts:
            if not raw_part or raw_part in (b"--", b"--\r\n"):
                continue
            raw_part = raw_part.lstrip(b"\r\n")
            if raw_part.startswith(b"--"):
                continue
            header_blob, sep, content = raw_part.partition(b"\r\n\r\n")
            if not sep:
                header_blob, sep, content = raw_part.partition(b"\n\n")
            if not sep:
                continue
            # trim trailing boundary markers/newlines
            if content.endswith(b"\r\n"):
                content = content[:-2]
            elif content.endswith(b"\n"):
                content = content[:-1]
            if content.endswith(b"--"):
                content = content[:-2]
                if content.endswith(b"\r\n"):
                    content = content[:-2]
            headers_text = header_blob.decode("utf-8", errors="ignore")
            disp = ""
            for line in headers_text.splitlines():
                if line.lower().startswith("content-disposition:"):
                    disp = line
                    break
            if 'name="file"' not in disp and "name=file" not in disp:
                continue
            filename = "upload.zip"
            if "filename=" in disp:
                fn = disp.split("filename=", 1)[1].strip().strip('"')
                fn = os.path.basename(fn.replace("\\", "/"))
                if fn:
                    filename = fn
            return filename, content
        return None, None

    def _handle_install_upload(self):
        ctype = self.headers.get("Content-Type", "")
        _ensure_dirs()
        filename = "upload.zip"
        tmp = tempfile.NamedTemporaryFile(prefix="upload-", suffix=".zip", dir=INBOX_DIR, delete=False)
        tmp_path = tmp.name
        try:
            if "multipart/form-data" in ctype:
                filename, content = self._parse_multipart_file()
                if content is None:
                    raise ValueError("Keine ZIP-Datei hochgeladen (Feld 'file')")
                if len(content) > MAX_UPLOAD_BYTES:
                    raise ValueError("Upload zu groß")
                tmp.write(content)
                tmp.close()
            else:
                # raw zip body
                body = self._read_body(limit=MAX_UPLOAD_BYTES)
                if not body:
                    raise ValueError("Leerer Upload")
                tmp.write(body)
                tmp.close()
            result = _install_zip_file(tmp_path, source="upload:%s" % os.path.basename(filename))
            self._send_json(200, result)
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass

    def _handle_install_url(self):
        payload = self._read_json_body(limit=32 * 1024)
        url = str(payload.get("url") or "").strip()
        local_file = str(payload.get("local_file") or "").strip()
        if local_file:
            name = os.path.basename(local_file)
            if name != local_file or not name.lower().endswith(".zip"):
                raise ValueError("Ungültiger lokaler Dateiname")
            candidates = [os.path.join(INBOX_DIR, name), os.path.join(DATA_DIR, "catalog", name)]
            path = next((p for p in candidates if os.path.isfile(p)), "")
            if not path:
                raise ValueError("Lokale ZIP-Datei nicht gefunden")
            result = _install_zip_file(path, source="local:" + name)
            self._send_json(200, result)
            return
        if not url:
            raise ValueError("URL fehlt")
        if not _is_home_network():
            raise ValueError("Updates/Downloads nur im Heimnetzwerk möglich. Bitte zuerst WLAN einrichten.")
        result = _install_from_url(url)
        self._send_json(200, result)

    def _handle_delete_app(self, app_id):
        result = _delete_app(app_id)
        self._send_json(200, result)

    def _handle_rollback(self, app_id):
        result = _rollback_app(app_id)
        self._send_json(200, result)

    def _handle_platform_update_apply(self):
        # Platform self-update: ZIP must contain platform/server/server.py and platform/ui/index.html
        # (Update-Pfad: Datenpartition + laufender Installationspfad)
        try:
            _ensure_dirs()
            ctype = (self.headers.get("Content-Type") or "").lower()
            body = self._read_body(limit=MAX_UPLOAD_BYTES)
            if not body:
                self._send_json(400, {"ok": False, "error": "Leere Anfrage"})
                return
            ts = time.strftime("%Y%m%d-%H%M%S")
            inbox = os.path.join(INBOX_DIR, f"platform-{ts}.zip")
            expected_sha = ""
            source = "upload"
            if "application/json" in ctype:
                try:
                    payload = json.loads(body.decode("utf-8-sig"))
                except Exception:
                    raise ValueError("Ungültiges JSON")
                url = str(payload.get("url") or "").strip()
                expected_sha = str(payload.get("sha256") or "").strip().lower()
                if not url:
                    # Fallback: nutzt konfigurierte Update-Info
                    info = _fetch_platform_update_info()
                    url = info["update"].get("url") or ""
                    expected_sha = expected_sha or (info["update"].get("sha256") or "")
                if not url:
                    raise ValueError("Keine Update-URL konfiguriert")
                if not _is_home_network():
                    raise ValueError("Updates nur im Heimnetzwerk möglich.")
                _download_to_file(url, inbox)
                source = url
            else:
                with open(inbox, "wb") as f:
                    f.write(body)
            actual_sha = _sha256_file(inbox)
            if expected_sha and actual_sha.lower() != expected_sha.lower():
                try:
                    os.remove(inbox)
                except Exception:
                    pass
                raise ValueError("Checksumme stimmt nicht. Update abgebrochen.")
            work = tempfile.mkdtemp(prefix="platform-extract-", dir=INBOX_DIR)
            try:
                _safe_extract_zip(inbox, work)
                root = _find_package_root(work) or work
                # accept either repo-root package or direct platform/ package
                candidates = [root, os.path.join(root, "platform"), os.path.join(root, "CouchPotatoGameMachine")]
                found = None
                for cand in candidates:
                    if os.path.isfile(os.path.join(cand, "platform", "server", "server.py")):
                        found = cand
                        break
                    if os.path.isfile(os.path.join(cand, "server", "server.py")) and os.path.isfile(os.path.join(cand, "ui", "index.html")):
                        # cand is platform/
                        found = os.path.dirname(cand)
                        # normalize by creating expected structure
                        break
                if not found:
                    raise ValueError("Ungültiges Plattform-Paket (platform/server/server.py fehlt)")
                # Determine source dirs
                plat_src = os.path.join(found, "platform") if os.path.isdir(os.path.join(found, "platform")) else found
                if not os.path.isfile(os.path.join(plat_src, "server", "server.py")):
                    raise ValueError("Ungültiges Plattform-Paket")
                new_version = _read_text(os.path.join(found, "VERSION"), "") or _read_text(os.path.join(plat_src, "..", "VERSION"), "") or _platform_version()
                # install to data partition under platform/current
                plat_base = os.path.join(DATA_DIR, "platform")
                releases = os.path.join(plat_base, "releases")
                os.makedirs(releases, exist_ok=True)
                target = os.path.join(releases, ts)
                shutil.copytree(plat_src, target)
                ver_src = os.path.join(found, "VERSION")
                if os.path.isfile(ver_src):
                    try:
                        shutil.copy2(ver_src, os.path.join(target, "VERSION"))
                    except Exception:
                        pass
                cur = os.path.join(plat_base, "current")
                prev = os.path.join(plat_base, "previous")
                cur_t = _link_target(cur)
                if cur_t and os.path.realpath(cur_t) != os.path.realpath(target):
                    _atomic_symlink(cur_t, prev)
                _atomic_symlink(target, cur)
                # Auch laufenden Installationspfad aktualisieren (wichtig bei festem Service-Pfad
                # wie /opt/couchpotato/platform oder /home/pi/couchpotato/platform).
                active_platform_dir = os.path.abspath(os.path.join(APP_DIR, ".."))
                active_install_root = os.path.abspath(os.path.join(APP_DIR, "..", ".."))
                try:
                    if os.path.isdir(active_platform_dir) and os.access(active_platform_dir, os.W_OK):
                        shutil.copytree(plat_src, active_platform_dir, dirs_exist_ok=True)
                except Exception:
                    pass
                for name in ("VERSION", "UPDATE_URL.txt", "UPDATE_INFO_URL.txt", "CATALOG_URL.txt", "update.json", "catalog.json"):
                    try:
                        srcf = os.path.join(found, name)
                        if os.path.isfile(srcf) and os.path.isdir(active_install_root) and os.access(active_install_root, os.W_OK):
                            shutil.copy2(srcf, os.path.join(active_install_root, name))
                    except Exception:
                        pass
                _write_platform_installed_info(new_version, actual_sha.lower())
                self._send_json(200, {"ok": True, "message": f"Plattform-Update installiert ({new_version}). Neustart...", "restart": True, "version": new_version, "sha256": actual_sha})
                threading.Thread(target=lambda: (time.sleep(1.2), os._exit(0)), daemon=True).start()
            finally:
                shutil.rmtree(work, ignore_errors=True)
        except Exception as e:
            self._send_json(400, {"ok": False, "error": str(e)})

    def _handle_wifi_status(self):
        self._send_json(200, {"ok": True, "status": _wifi_read_status(), "config": _wifi_read_config()})

    def _handle_wifi_scan(self):
        if not os.path.exists(WIFI_HELPER):
            self._send_json(200, {"ok": False, "error": f"WLAN-Helfer nicht installiert ({WIFI_HELPER}).", "networks": []})
            return
        try:
            r = subprocess.run(["sudo", "-n", WIFI_HELPER, "scan"], capture_output=True, text=True, timeout=35)
            out = (r.stdout or "").strip()
            if r.returncode != 0 and not out:
                err = (r.stderr or "").strip() or ("exit %d" % r.returncode)
                self._send_json(200, {"ok": False, "error": err, "networks": []})
                return
            try:
                data = json.loads(out) if out else {"ok": False, "error": "Keine Antwort", "networks": []}
            except Exception:
                data = {"ok": False, "error": "Scan-Antwort ungültig", "networks": [], "raw": out[:500]}
            self._send_json(200, data)
        except Exception as e:
            self._send_json(200, {"ok": False, "error": str(e), "networks": []})

    def _handle_wifi_connect(self):
        payload = self._read_json_body(limit=8192)
        ssid = str(payload.get("ssid") or "").strip()
        psk = str(payload.get("psk") or "")
        static_ip = str(payload.get("static_ip") or "").strip()
        if not ssid:
            self._send_json(400, {"ok": False, "error": "SSID fehlt."})
            return
        if len(ssid) > 64:
            self._send_json(400, {"ok": False, "error": "SSID ist zu lang."})
            return
        if psk and (len(psk) < 8 or len(psk) > 63):
            self._send_json(400, {"ok": False, "error": "WLAN-Passwort muss 8-63 Zeichen haben (oder leer)."})
            return
        if static_ip:
            try:
                ip_obj = ipaddress.ip_address(static_ip)
                if ip_obj.version != 4 or ip_obj.is_loopback or ip_obj.is_multicast:
                    raise ValueError()
            except Exception:
                self._send_json(400, {"ok": False, "error": "Feste IP ist ungültig (z. B. 192.168.178.50)."})
                return
        _wifi_save_config(ssid, psk, enabled=True, static_ip=static_ip)
        try:
            _run_helper_bg(WIFI_HELPER, ["apply"])
            ip_msg = f" Feste IP: {static_ip}." if static_ip else ""
            msg = f"WLAN-Konfiguration gespeichert. Der Pi versucht jetzt '{ssid}'.{ip_msg} Das Setup-WLAN kann kurz trennen. Danach im Heim-WLAN: http://couchpotato.local/ öffnen."
            self._send_json(200, {"ok": True, "message": msg, "ssid": ssid, "static_ip": static_ip, "applying": True})
        except FileNotFoundError as e:
            self._send_json(200, {"ok": True, "message": "Konfiguration gespeichert, aber WLAN-Helfer ist auf diesem System nicht installiert (nur Pi-Image).", "ssid": ssid, "static_ip": static_ip, "applying": False, "warning": str(e)})

    def _handle_wifi_reset(self):
        _wifi_disable_config()
        try:
            _run_helper_bg(WIFI_HELPER, ["ap"])
            self._send_json(200, {"ok": True, "message": "Heim-WLAN deaktiviert. CouchPotato-AP wird gestartet.", "applying": True})
        except FileNotFoundError as e:
            self._send_json(200, {"ok": True, "message": "Konfiguration deaktiviert, aber WLAN-Helfer ist nicht installiert.", "applying": False, "warning": str(e)})

    def _handle_time_sync(self):
        payload = self._read_json_body(limit=4096)
        epoch = payload.get("epoch_ms", payload.get("epoch"))
        if epoch is None:
            self._send_json(400, {"ok": False, "error": "epoch_ms fehlt"})
            return
        try:
            epoch = float(epoch)
        except Exception:
            self._send_json(400, {"ok": False, "error": "epoch_ms ungültig"})
            return
        epoch_sec = int(epoch / 1000) if epoch > 100000000000 else int(epoch)
        if epoch_sec < 1704067200 or epoch_sec > 4102444800:
            self._send_json(400, {"ok": False, "error": "Zeitwert außerhalb des gültigen Bereichs"})
            return
        if os.path.exists(SET_TIME_HELPER):
            r = subprocess.run(["sudo", "-n", SET_TIME_HELPER, str(epoch_sec)], capture_output=True, text=True, timeout=10)
            if r.returncode != 0:
                msg = (r.stderr or r.stdout or "").strip() or ("exit %d" % r.returncode)
                self._send_json(500, {"ok": False, "error": "Zeit konnte nicht gesetzt werden: %s" % msg})
                return
        else:
            r = subprocess.run(["date", "-u", "-s", "@%d" % epoch_sec], capture_output=True, text=True, timeout=10)
            try:
                os.makedirs(DATA_DIR, exist_ok=True)
                p = os.path.join(DATA_DIR, "last-time")
                tmp = p + ".tmp"
                with open(tmp, "w") as f:
                    f.write(str(epoch_sec))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, p)
                _fsync_path(DATA_DIR, is_dir=True)
            except Exception:
                pass
            if r.returncode != 0:
                msg = (r.stderr or r.stdout or "").strip() or ("exit %d" % r.returncode)
                self._send_json(500, {"ok": False, "error": "Zeit konnte nicht gesetzt werden: %s" % msg, "saved": True})
                return
        self._send_json(200, {"ok": True, "epoch": epoch_sec})

    def do_HEAD(self):
        # minimal HEAD support
        self.do_GET(head_only=True)

    def do_GET(self, head_only=False):
        parsed = urlsplit(self.path)
        path = parsed.path
        if self._is_captive_probe():
            cfg = _wifi_read_config()
            self._redirect(_canonical_target(self.headers.get("Host")).rstrip("/") + ("/admin/wifi.html" if not cfg.get("enabled") else "/"))
            return

        if path == "/api/status":
            self._send_json(200, _platform_status())
            return
        if path == "/api/catalog":
            self._send_json(200, _get_catalog())
            return
        if path == "/api/platform/update/check":
            self._send_json(200, _platform_update_check())
            return
        if path == "/api/apps":
            self._handle_apps_list()
            return
        if path.startswith("/api/apps/"):
            rest = path[len("/api/apps/"):].strip("/")
            parts = [p for p in rest.split("/") if p]
            # /api/apps/<app_id>/state/<key>
            if len(parts) == 3 and parts[1] == "state":
                self._handle_get_app_state(parts[0], parts[2])
                return
            self._handle_app_status(rest)
            return
        if path == "/api/wifi/status":
            self._handle_wifi_status()
            return
        if path == "/api/wifi/scan":
            self._handle_wifi_scan()
            return
        if path.startswith("/api/"):
            self._send_json(404, {"ok": False, "error": "Not found"})
            return

        # UI routes
        if path == "/" or path == "/index.html":
            self._serve_ui("index.html")
            return
        if path == "/admin" or path == "/admin/":
            self._serve_ui("admin/wifi.html")
            return
        if path.startswith("/admin/"):
            rel = path[len("/admin/"):]
            # allow /admin/wifi.html and other admin assets
            self._serve_ui("admin/" + rel)
            return

        # App routes
        if path == "/apps" or path == "/apps/":
            self._redirect("/")
            return
        if path.startswith("/apps/"):
            rest = path[len("/apps/"):]
            parts = rest.split("/", 1)
            app_id = parts[0]
            sub = "" if len(parts) == 1 else ("/" + parts[1])
            # if exactly /apps/<id> redirect to trailing slash so relative assets work
            if len(parts) == 1 and not path.endswith("/"):
                self._redirect(path + "/")
                return
            self._serve_app(app_id, sub)
            return

        # static platform root files (optional)
        if path.startswith("/ui/"):
            self._serve_ui(path[len("/ui/"):])
            return

        self._send_text(404, "Not found")

    def do_POST(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        try:
            if path == "/api/apps/install":
                # multipart upload OR json {"url":...}
                ctype = self.headers.get("Content-Type", "")
                if "multipart/form-data" in ctype:
                    self._handle_install_upload()
                else:
                    self._handle_install_url()
                return
            if path.startswith("/api/apps/") and path.endswith("/delete"):
                app_id = path[len("/api/apps/"):-len("/delete")].strip("/")
                self._handle_delete_app(app_id)
                return
            if path.startswith("/api/apps/") and path.endswith("/rollback"):
                app_id = path[len("/api/apps/"):-len("/rollback")].strip("/")
                self._handle_rollback(app_id)
                return
            if path.startswith("/api/apps/") and path.endswith("/update"):
                app_id = path[len("/api/apps/"):-len("/update")].strip("/")
                st = _app_status(app_id)
                url = st.get("update_url")
                if not url:
                    self._send_json(400, {"ok": False, "error": "Keine update_url im App-Manifest/Registry"})
                    return
                if not _is_home_network():
                    self._send_json(403, {"ok": False, "error": "Updates nur im Heimnetzwerk möglich. Bitte zuerst WLAN einrichten."})
                    return
                result = _install_from_url(url)
                self._send_json(200, result)
                return
            if path == "/api/platform/update/apply":
                self._handle_platform_update_apply()
                return
            if path == "/api/wifi/connect":
                self._handle_wifi_connect()
                return
            if path == "/api/wifi/reset":
                self._handle_wifi_reset()
                return
            if path == "/api/time":
                self._handle_time_sync()
                return

            if path.startswith("/api/apps/") and "/state/" in path:
                rest = path[len("/api/apps/"):].strip("/")
                parts = [p for p in rest.split("/") if p]
                if len(parts) == 3 and parts[1] == "state":
                    self._handle_post_app_state(parts[0], parts[2])
                    return

            self._send_json(404, {"ok": False, "error": "Not found"})
        except ValueError as e:
            self._send_json(400, {"ok": False, "error": str(e)})
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})


class DualStackServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    daemon_threads = True

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except Exception:
            pass
        super().server_bind()


def main():
    global PORT, DATA_DIR, APPS_DIR, REGISTRY_PATH, INBOX_DIR, WIFI_DIR, WIFI_CONFIG, WIFI_STATUS, PLATFORM_UI_DIR, TLS_DIR, TLS_PORT, TLS_CERT, TLS_KEY
    parser = argparse.ArgumentParser(description="CouchPotatoGameMachine platform server")
    parser.add_argument("--host", default=ADDR)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--data-dir", default=DATA_DIR)
    parser.add_argument("--ui-dir", default=PLATFORM_UI_DIR)
    parser.add_argument("--tls-port", type=int, default=TLS_PORT, help="HTTPS port (0 disables)")
    parser.add_argument("--tls-cert", default=TLS_CERT, help="TLS certificate (PEM)")
    parser.add_argument("--tls-key", default=TLS_KEY, help="TLS private key (PEM)")
    parser.add_argument("--tls-auto", action="store_true", default=TLS_AUTO, help="auto-generate self-signed cert if missing")
    parser.add_argument("--dev", action="store_true", help="dev mode (no sudo helpers expected)")
    args = parser.parse_args()

    PORT = args.port
    DATA_DIR = os.path.abspath(args.data_dir)
    APPS_DIR = os.path.join(DATA_DIR, "apps")
    REGISTRY_PATH = os.path.join(APPS_DIR, "registry.json")
    INBOX_DIR = os.path.join(DATA_DIR, "inbox")
    WIFI_DIR = os.path.join(DATA_DIR, "wifi")
    WIFI_CONFIG = os.path.join(WIFI_DIR, "config.json")
    WIFI_STATUS = os.path.join(WIFI_DIR, "status.json")
    TLS_DIR = os.path.join(DATA_DIR, "tls")
    PLATFORM_UI_DIR = os.path.abspath(args.ui_dir)
    TLS_PORT = args.tls_port
    TLS_CERT = args.tls_cert
    TLS_KEY = args.tls_key

    _ensure_dirs()
    os.chdir(os.path.dirname(PLATFORM_UI_DIR) if os.path.isdir(PLATFORM_UI_DIR) else APP_DIR)
    server_cls = DualStackServer if ":" in args.host else ThreadingHTTPServer
    server = server_cls((args.host, PORT), Handler)
    print(f"CouchPotatoGameMachine serving on [{args.host}]:{PORT}")
    print(f"UI: {PLATFORM_UI_DIR}")
    print(f"Data: {DATA_DIR}")

    tls_server = None
    if TLS_PORT and TLS_PORT > 0:
        cert = TLS_CERT or os.path.join(TLS_DIR, "couchpotato.crt")
        key = TLS_KEY or os.path.join(TLS_DIR, "couchpotato.key")
        if args.tls_auto or (TLS_CERT and TLS_KEY):
            try:
                cert, key = _ensure_tls_cert(cert, key)
            except Exception as e:
                print(f"TLS disabled (cert error): {e}", file=sys.stderr)
                cert, key = "", ""
        if cert and key and os.path.isfile(cert) and os.path.isfile(key):
            try:
                tls_server = server_cls((args.host, TLS_PORT), Handler)
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(certfile=cert, keyfile=key)
                tls_server.socket = ctx.wrap_socket(tls_server.socket, server_side=True)
                print(f"HTTPS serving on [{args.host}]:{TLS_PORT} (cert: {cert})")
            except Exception as e:
                print(f"TLS disabled (bind/ssl error): {e}", file=sys.stderr)
                tls_server = None

    if tls_server:
        threading.Thread(target=tls_server.serve_forever, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()

