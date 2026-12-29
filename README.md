# c3dingdong

Durchsagen und Töne über ein Druckkammerhorn an einem Raspberry Pi: gespeicherte Clips abspielen,
Text sprechen lassen, Sprachnachrichten schicken oder live sprechen. Bedient wird alles im Browser.

App: https://c3dingdong.krokodilbirne.work/app/

## Aufbau

| Pfad | Inhalt |
|---|---|
| `pi/intercom.py` | Server (Python, aiohttp) mit HTTP-Schnittstelle und Live-Sprache; Endpunkte stehen oben in der Datei |
| `pi/telefon.py` | Telefon-Anschluss über SIP: nimmt Anrufe an, erkennt Zifferntasten und liefert die Sprache |
| `pi/tts_worker.py` | Sprachausgabe mit Piper, eine Frauen- und eine Männerstimme, dazu Englisch für den Fahrplan |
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

Das Script ersetzt `intercom.py`, `telefon.py`, `tts_worker.py`, `index.html` und `manifest.webmanifest`, lädt fehlende
Stimmen und setzt den Standortnamen
auf «Transalpin».

## Lautstärke

Sprachnachrichten bringt die App nach der Aufnahme auf einen festen Pegel, rund 5 dB über den
Textansagen. Spitzen werden abgeregelt. Live-Sprache und hinzugefügte Audiodateien bleiben unverändert.
Einzelne Töne in der Bibliothek gleicht der Admin über «⋯» mit «Lautstärke angleichen» an. Gespeichert wird
erst nach dem Anhören, das Original wird dabei ersetzt.

## Ansagen vor Vorträgen

Unter «Fahrplan» schaltet der Admin automatische Ansagen ein: 10 Minuten vor jedem Vortrag mit Uhrzeit,
Saal und Titel, auf Englisch mit einer englischen Frauenstimme. Deutsche Titel spricht die
Männerstimme, gemischte Titel werden aufgeteilt. Vorträge mit gleichem Beginn kommen in einer Ansage. Ist das Horn besetzt, wartet die
Ansage bis zu 3 Minuten und fällt sonst aus. Der Fahrplan wird alle 10 Minuten neu geladen, Quelle ist
`FAHRPLAN_URL` in `pi/intercom.py` oder `INTERCOM_FAHRPLAN` in `/etc/default/intercom`.

Die englische Stimme ist [«cori» von Piper](https://huggingface.co/rhasspy/piper-voices/tree/main/en/en_GB/cori/medium)
(CC BY 4.0, gesprochen von Cori Samuel). Es ist immer nur eine Stimme geladen, mehr passen nicht in den
Speicher des Pi 3. Beim Wechsel der Stimme dauert eine Ansage darum ein paar Sekunden länger.

## Telefon

Unter «Telefon» trägt der Admin Nummer und Passwort eines SIP-Anschlusses ein, zum Beispiel von Eventphone.
Wer die Nummer anruft, spricht live über das Horn: Gong, Piepton für den Anrufer, dann Sprache bis zum Auflegen
oder bis die eingestellte Zeit um ist. Spricht schon jemand live, ist besetzt, laufende Töne werden unterbrochen.
Beenden kann der Admin einen Anruf auch mit «Stopp». Eine Kontrolle, wer anruft, gibt es nicht.

Statt gleich live zu sein, kann der Anrufer in ein Menü kommen («Menü mit Zifferntasten»): Im Hörer läuft eine Anleitung, jede
Ziffer spielt den dafür gewählten Ton am Horn. Eine Ziffer kann auch einen zufälligen Ton spielen oder zur
Live-Durchsage führen, `*` und `#` wiederholen die Anleitung. Sie spricht der Pi selbst, passend zu den belegten Ziffern,
oder man wählt einen Ton aus der Bibliothek. Läuft am Horn schon etwas von jemand anderem, hört der Anrufer zwei tiefe Töne.
Ziffern erkennt der Pi als RTP-Ereignis (RFC 4733), als SIP INFO und an den Tönen selbst.

Die App zeigt laufende Anrufe auf der Startseite. Der Regler «Anrufe» darunter wirkt auch mitten im Gespräch, zusätzlich zur
Gesamtlautstärke. Der Hörer hört das Horn mit: Was deutlich leiser ist als die Stimme, dämpft der Pi darum als Echo. Im Menü «Telefon» steht ein Protokoll zur Fehlersuche mit Anmeldung,
Anrufern und Gründen für Ablehnung oder Ende. Es liegt nur im Arbeitsspeicher und ist nach einem Neustart leer.

Die Zugangsdaten liegen in `/opt/intercom/phone.json`, die App zeigt das Passwort nicht mehr an. Der Pi meldet sich
selbst bei der Anlage an (SIP über UDP, G.711), in der Firewall muss kein Port geöffnet werden. SIP und Sprache
sind nicht verschlüsselt. Einen anderen Server als `voip.eventphone.de` stellt man in der Datei mit `"server"` ein.

## Zugang

- **Admin-Token:** `INTERCOM_TOKEN` in `/etc/default/intercom`, darf alles.
- **Gäste-Token:** in `/opt/intercom/guest.json`, darf nur, was im Admin-Bereich freigegeben ist.
  Ein neues Token macht das alte sofort ungültig.
  Mit der Freigabe «Ansagen in Bibliothek speichern» können Gäste Textansagen ablegen: höchstens 20,
  immer mit «Gast» am Anfang. Ersetzen, umbenennen und löschen kann nur der Admin.

- **Pushbutton-Token:** in `/opt/intercom/button.json`, kann nur `/button` aufrufen. Das spielt den Ton,
  den der Admin unter «Pushbutton» gewählt hat, zum Beispiel für einen Taster mit WLAN:
  `curl -X POST -H 'X-Token: <TOKEN>' https://<ADRESSE>/button`. Laufende Töne unterbricht er nicht.
  Für Geräte mit wenig Rechenleistung kann der Admin dort auch unverschlüsselte Aufrufe über `http://` erlauben. Caddy
  reicht so nur `/button` weiter (`pi/button-http.sh`), und nur dieses Token gilt.
  Beschreibung zum Weitergeben: [docs/pushbutton-api.md](docs/pushbutton-api.md).
  Als Überraschung kann nach zufällig 1 bis 10 kurzen Drücken (einstellbar) einmal ein anderer Ton kommen.
  Das Protokoll im Menü zeigt jeden Druck und bei Ablehnung den Grund, zum Beispiel weil noch etwas läuft.
  Statt eines Tons kann er den aktuellen Fahrplan vorlesen: pro Saal den nächsten Vortrag der kommenden 3 Stunden.
  Für langes Drücken (`/button?press=long`) lässt sich ein eigener Ton wählen.
  Die Sprache wird im Voraus berechnet, damit sie beim Drücken sofort kommt.

Hochgeladene Aufnahmen prüft der Server und baut sie neu auf: nur WAV mit 16 Bit, Mono oder Stereo,
8 bis 48 kHz und höchstens 10 Minuten (Gäste 32 Sekunden). Metadaten werden entfernt.

Die Token-Dateien, die WireGuard-Profile und die DNS-Schlüssel gehören nie ins Repo.
