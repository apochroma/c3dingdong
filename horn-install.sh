#!/usr/bin/env bash
# Horn (Intercom) auf dem Pi installieren.
#   sudo bash ~/horn/horn-install.sh vpn         nur ueber WireGuard: http://10.40.3.1:8080
#   sudo bash ~/horn/horn-install.sh oeffentlich zusaetzlich https://c3dingdong.krokodilbirne.work
set -euo pipefail
HOST=c3dingdong.krokodilbirne.work
M=${1:-}
[ "$(id -u)" = 0 ] || { echo "Bitte mit sudo starten."; exit 1; }
[ "$M" = vpn ] || [ "$M" = oeffentlich ] || { echo "Bitte angeben: vpn oder oeffentlich"; exit 1; }
D=$(cd "$(dirname "$0")" && pwd); LOG=/var/log/horn-install.log
if [ "${2:-}" != lauf ]; then
  : > $LOG; chmod 644 $LOG
  systemd-run --quiet --collect --unit=horn-install \
    --property=StandardOutput=append:$LOG --property=StandardError=append:$LOG \
    bash "$D/horn-install.sh" "$M" lauf
  echo "GESTARTET. Die Installation laeuft jetzt im Hintergrund weiter."
  exit 0
fi
export DEBIAN_FRONTEND=noninteractive
echo "== A Toene, Stimmen und Einstellungen uebernehmen"
id intercom &>/dev/null || useradd --system --no-create-home --groups audio --shell /usr/sbin/nologin intercom
[ -e /etc/default/intercom ] || install -m 640 -o root -g intercom "$D/default-intercom" /etc/default/intercom
install -d -o intercom -g intercom /opt/intercom /opt/intercom/clips
install -d /opt/intercom/tts /opt/intercom/tts/voices
# vorhandene Dateien behalten, Zeitstempel bestimmt die Reihenfolge der Toene
cp -pn "$D"/clips/*.wav /opt/intercom/clips/ || true
chown intercom:intercom /opt/intercom/clips/*.wav
# Stimmen laedt pi/install_tts.sh selbst, mit fester Pruefsumme
[ -e /opt/intercom/volume ] || install -m 644 -o intercom -g intercom "$D/volume" /opt/intercom/volume
echo "== B Programm"
bash "$D/pi/install.sh" 2>&1 | sed -u -E 's/^Token: .*/Token: (siehe \/etc\/default\/intercom)/'
echo "== C Firewall"
F=/etc/nftables.conf; cp -p $F $F.vor-horn
grep -q 'dport 8080' $F || sed -i '/udp dport 51820 accept/a\    iifname "wg0" tcp dport 8080 accept' $F
if [ "$M" = oeffentlich ]; then
  apt-get install -y caddy
  printf '%s {\n\treverse_proxy 127.0.0.1:8080\n}\n' "$HOST" > /etc/caddy/Caddyfile
  bash "$D/pi/button-http.sh" || true
  caddy validate --adapter caddyfile --config /etc/caddy/Caddyfile
  grep -q 'dport { 80, 443 }' $F || sed -i '/udp dport 51820 accept/a\    tcp dport { 80, 443 } accept' $F
fi
nft -c -f $F || { cp -p $F.vor-horn $F; echo "Firewall-Regel fehlerhaft, alte behalten"; exit 1; }
systemctl restart nftables
if [ "$M" = oeffentlich ]; then systemctl enable caddy; systemctl restart caddy; fi
sleep 3; systemctl is-active intercom
echo "=== HORN ERLEDIGT ==="
