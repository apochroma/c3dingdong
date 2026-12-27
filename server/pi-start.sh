#!/usr/bin/env bash
# Auf dem Pi:  sudo bash pi-start.sh   (startet pi-setup.sh abbruchsicher im Hintergrund)
set -euo pipefail
[ "$(id -u)" = 0 ] && [ -n "${SUDO_USER:-}" ] || { echo "Bitte mit sudo starten."; exit 1; }
DIR=$(cd "$(dirname "$0")" && pwd); LOG=/var/log/pi-setup.log
if [ "${1:-}" = lauf ]; then
  # eth0 bei fehlendem DHCP nicht mehr abbauen
  nmcli con mod netplan-eth0 ipv4.dhcp-timeout 2147483647 ipv6.ra-timeout 2147483647 ipv4.route-metric 100 ipv6.route-metric 100
  bash "$DIR/pi-setup.sh"
  # nur noch Kabel: verhindert Antworten ueber das gefilterte WLAN
  nmcli con mod congress connection.autoconnect no || true
  nmcli radio wifi off || true
  echo "=== ALLES ERLEDIGT ==="
  exit 0
fi
if [ ! -e /etc/ddns-he.env ]; then
  echo "DDNS-Schluessel von dns.he.net einfuegen (bleibt unsichtbar):"
  read -rsp "  A-Eintrag (IPv4):    " K4; echo
  read -rsp "  AAAA-Eintrag (IPv6): " K6; echo
  (umask 077; { printf 'KEY4=%q\n' "$K4"; printf 'KEY6=%q\n' "$K6"; } > /etc/ddns-he.env)
fi
: > $LOG; chmod 644 $LOG
systemctl reset-failed pi-setup 2>/dev/null || true
systemd-run --quiet --collect --unit=pi-setup --setenv=SUDO_USER="$SUDO_USER" \
  --property=StandardOutput=append:$LOG --property=StandardError=append:$LOG \
  bash "$DIR/pi-start.sh" lauf
echo "GESTARTET. Die Einrichtung laeuft jetzt im Hintergrund weiter."
