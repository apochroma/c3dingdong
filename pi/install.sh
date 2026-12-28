#!/usr/bin/env bash
# Installiert den Intercom-Empfänger auf Raspberry Pi OS (Bookworm oder neuer, auch Lite).
# Mit HiFiBerry Amp2 oder Amp4:   sudo bash install.sh --hifiberry
# Mit USB-Soundkarte:             sudo bash install.sh
set -euo pipefail

if [[ $EUID -ne 0 ]]; then echo "Bitte mit sudo ausführen: sudo ./install.sh"; exit 1; fi
HIFIBERRY=0
case "${1:-}" in
  "") ;;
  --hifiberry) HIFIBERRY=1 ;;
  *) echo "Unbekannte Option: $1 (möglich: --hifiberry)"; exit 1 ;;
esac
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST=/opt/intercom
CONF=/etc/default/intercom

echo "== Pakete installieren"
apt-get update -qq
apt-get install -y -qq python3-aiohttp alsa-utils

echo "== Benutzer und Dateien"
id intercom &>/dev/null || useradd --system --no-create-home --groups audio --shell /usr/sbin/nologin intercom
install -d -o intercom -g intercom "$DEST" "$DEST/clips"
install -d "$DEST/app"
install -m 755 "$SRC/intercom.py" "$DEST/intercom.py"
install -m 644 "$SRC/telefon.py" "$DEST/telefon.py"
install -m 755 "$SRC/tts_worker.py" "$DEST/tts_worker.py"
install -m 644 "$SRC"/app/* "$DEST/app/"
# Start-Clips nur beim ersten Mal, damit gelöschte Ansagen bei Updates nicht zurückkommen
if ! compgen -G "$DEST/clips/*.wav" >/dev/null; then
  for f in "$SRC"/clips/*.wav; do install -o intercom -g intercom -m 644 "$f" "$DEST/clips/"; done
fi

echo "== Sprachausgabe (beim ersten Mal rund 200 MB, dauert einige Minuten)"
# Der Intercom funktioniert auch ohne: Ein Fehler hier bricht die Installation nicht ab.
bash "$SRC/install_tts.sh" "$DEST/tts" || echo "   ACHTUNG: Textansagen fehlen noch (Meldung oben). Alles andere wird normal installiert."

if [[ ! -f $CONF ]]; then
  TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')
  cat > "$CONF" <<EOF
# Konfiguration Intercom-Empfänger. Nach Änderungen: sudo systemctl restart intercom
INTERCOM_NAME="$(hostname)"
INTERCOM_PORT=8080
# ALSA-Ausgabegerät, Liste mit: aplay -L | grep plughw
# USB-Soundkarte meist: plughw:CARD=Device,DEV=0   Klinke am Pi 4: plughw:CARD=Headphones,DEV=0
INTERCOM_DEVICE=default
# Passwort, muss in der Regie (config.js) gleich eingetragen sein
INTERCOM_TOKEN=$TOKEN
# Clip, der vor Live-Sprache abgespielt wird (leer = keiner)
INTERCOM_CHIME=gong
# Optional für /volume: Regler- und Kartenname aus "amixer -c <Karte> scontrols"
INTERCOM_MIXER=
INTERCOM_MIXER_CARD=
# Erste Lautstärke in dB, bis der Regler in der Regie benutzt wird. Braucht INTERCOM_MIXER.
INTERCOM_VOLUME_DB=
# Obergrenze in dB = Regler auf 100 % (0 = volle Leistung des Verstärkers)
INTERCOM_MAX_DB=
INTERCOM_CLIPS=$DEST/clips
EOF
  chmod 640 "$CONF"
  chgrp intercom "$CONF"
  echo "   Neue Konfiguration $CONF angelegt."
fi

install -m 644 "$SRC/intercom.service" /etc/systemd/system/intercom.service
systemctl daemon-reload
systemctl enable intercom

if [[ $HIFIBERRY -eq 1 ]]; then
  echo "== HiFiBerry Amp2/Amp4 einrichten"
  BOOTCFG=/boot/firmware/config.txt
  [[ -f $BOOTCFG ]] || BOOTCFG=/boot/config.txt
  python3 "$SRC/hifiberry_config.py" "$BOOTCFG" "$(uname -r)"
  setconf() {
    if grep -q "^$1=" "$CONF"; then sed -i "s|^$1=.*|$1=$2|" "$CONF"; else echo "$1=$2" >> "$CONF"; fi
  }
  setconf INTERCOM_DEVICE plughw:CARD=sndrpihifiberry,DEV=0
  setconf INTERCOM_MIXER Digital
  setconf INTERCOM_MIXER_CARD sndrpihifiberry
  # Eine bereits eingestellte Lautstärke nicht überschreiben
  grep -q '^INTERCOM_VOLUME_DB=.' "$CONF" || setconf INTERCOM_VOLUME_DB -20
  # Schutz für das 15-W-Horn mit 19-V-Netzteil
  grep -q '^INTERCOM_MAX_DB=.' "$CONF" || setconf INTERCOM_MAX_DB -5
  echo
  echo "Token: $(grep ^INTERCOM_TOKEN= "$CONF" | cut -d= -f2)"
  echo "== Fertig. Jetzt neu starten:  sudo reboot"
  exit 0
fi
systemctl restart intercom

echo
echo "== Fertig. Gefundene Ausgabegeräte:"
aplay -L | grep '^plughw' || true
echo
echo "Token: $(grep ^INTERCOM_TOKEN= $CONF | cut -d= -f2)"
echo "Gerät anpassen:  sudo nano $CONF   danach  sudo systemctl restart intercom"
echo "Test:            curl -X POST 'http://localhost:8080/play?clip=gong&token=<TOKEN>'"
echo "Log:             journalctl -u intercom -f"
