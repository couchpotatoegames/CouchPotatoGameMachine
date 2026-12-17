# CouchPotatoGameMachine

Virtuelle Konsolen-Plattform für **Raspberry Pi Zero W** (armhf, Pi OS Lite 32-bit).

## Konzept
- **CouchPotatoGameMachine** ist die Plattform (Launcher, Store/Installer, WLAN/Device-Admin).
- **Apps/Spiele** (z. B. MightyCats) sind separate ZIP-Pakete und werden über den Store installiert.
- **Keine Extra-Ports pro App**: alles läuft über denselben Einstieg (http://couchpotato.local/).
- **MVP-App-Typ:** web-static (statische Dateien, im Browser ausgeführt).

## URL-/Pfad-Schema
- `/` – Launcher
- `/admin/` – WLAN/Admin
- `/api/...` – Plattform-API
- `/apps/<app-id>/` – gestartete App

## Standard-IDs (Gerät)
- Hostname: `couchpotato` (`couchpotato.local`)
- WLAN-AP: `CouchPotatoGM` / Passwort `couchcouch`
- AP-IP: `10.10.0.1`
- Datenpfad: `/var/lib/couchpotato`
- Dienste: `couchpotato.service`, `couchpotato-wifi.service`, `couchpotato-net.service`

## Lokal entwickeln (Windows/WSL/Linux)

```bash
python3 platform/server/server.py --dev --port 8000 --data-dir ./data --ui-dir ./platform/ui
# dann http://localhost:8000/
```

## App-Paketformat (ZIP)

Erforderlich:
- `app.json` (Manifest)
- `index.html` (Entry, kann im Manifest abweichen)

Empfohlen:
- `SHA256SUMS`

`app.json`-Beispiel:

```json
{
  "id": "mightycats",
  "name": "MightyCats",
  "version": "0.2.3",
  "type": "web-static",
  "entry": "index.html",
  "description": "Katzen-Generator / Karten-Spiel",
  "update_url": "https://github.com/couchpotatoegames/MightyCats/releases/latest/download/mightycats-app.zip"
}
```

## Pi-Image bauen (Linux-Host)

Siehe `deploy/build-couchpotato-image.sh`.

Das Skript baut ein fertiges Pi-Zero-W-Image (armhf), installiert die Plattform,
konfiguriert AP/WLAN/SSH/Read-only-Root und kann optional ein App-Paket
(z. B. MightyCats) vorinstallieren:

```bash
sudo ./deploy/build-couchpotato-image.sh \
  --base ~/Downloads/raspios-bookworm-armhf-lite.img.xz \
  --out ./out/couchpotato-pizero.img \
  --app-zip ../MightyCats/dist/mightycats-app.zip
```

## Hinweise
- Web-static-Apps laufen im Browser des jeweiligen Geräts. Mehrere Geräte können gleichzeitig
  dieselbe oder verschiedene Apps öffnen; die Plattform nutzt keine Extra-Ports.
- Die Spiel-Logik (z. B. MightyCats Runden/Sätze) bleibt in der App.
- Bestehende MightyCats-Geräte werden bevorzugt mit einem sauberen Plattform-Image neu geflasht.
