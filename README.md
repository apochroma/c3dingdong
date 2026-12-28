# c3dingdong

Durchsagen und Töne über ein Druckkammerhorn an einem Raspberry Pi: gespeicherte Clips abspielen,
Text sprechen lassen, Sprachnachrichten schicken oder live sprechen. Bedient wird alles im Browser.

App: https://c3dingdong.krokodilbirne.work/app/

## Aufbau

| Pfad | Inhalt |
|---|---|
| `pi/intercom.py` | Server (Python, aiohttp) mit HTTP-Schnittstelle und Live-Sprache; Endpunkte stehen oben in der Datei |
| `pi/tts_worker.py` | Sprachausgabe mit Piper, eine Frauen- und eine Männerstimme |
| `pi/app/` | Bedien-App für Handy und Computer |
| `pi/clips/` | Start-Clips für eine neue Installation |
| `pi/install.sh` | Installation nach `/opt/intercom`, mit HiFiBerry Amp: `--hifiberry` |
| `pi/update.sh` | Server und App aktualisieren, bei einem Fehler zurück zur vorherigen Version |
| `pi/admin-token.sh` | Admin-Token erneuern |
| `horn-install.sh` | Umzug einer bestehenden Installation samt Firewall und Caddy (HTTPS) |
| `server/` | Grundeinrichtung des Pi: SSH, Firewall, WireGuard, DNS-Aktualisierung bei he.net |

`horn-install.sh` erwartet neben sich die Dateien der alten Installation: `clips/`, `volume` und
`default-intercom`. Sie sind nicht im Repo.

## Installieren

Auf dem Pi (Raspberry Pi OS, Bookworm oder neuer):

```sh
sudo bash pi/install.sh --hifiberry   # mit HiFiBerry Amp2/Amp4
sudo bash pi/install.sh               # mit USB-Soundkarte
```

## Aktualisieren

`pi/` auf den Pi kopieren und dort starten:

```sh
sudo bash pi/update.sh
```

Das Script ersetzt `intercom.py`, `index.html` und `manifest.webmanifest` und setzt den Standortnamen
auf «Transalpin».

## Zugang

- **Admin-Token:** `INTERCOM_TOKEN` in `/etc/default/intercom`, darf alles.
- **Gäste-Token:** in `/opt/intercom/guest.json`, darf nur, was im Admin-Bereich freigegeben ist.
  Ein neues Token macht das alte sofort ungültig.
  Mit der Freigabe «Ansagen in Bibliothek speichern» können Gäste Textansagen ablegen: höchstens 20,
  immer mit «Gast» am Anfang. Ersetzen, umbenennen und löschen kann nur der Admin.

Hochgeladene Aufnahmen prüft der Server und baut sie neu auf: nur WAV mit 16 Bit, Mono oder Stereo,
8 bis 48 kHz und höchstens 10 Minuten (Gäste 32 Sekunden). Metadaten werden entfernt.

Die Token-Dateien, die WireGuard-Profile und die DNS-Schlüssel gehören nie ins Repo.
