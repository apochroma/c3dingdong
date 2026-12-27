#!/usr/bin/env bash
# Admin-Token des Horns erneuern:  sudo bash ~/horn-update/admin-token.sh
set -euo pipefail
CONF=${CONF:-/etc/default/intercom}; API=${API:-http://127.0.0.1:8080}
APP=https://c3dingdong.krokodilbirne.work/app/
[ "$(id -u)" = 0 ] || [ -n "${TESTLAUF:-}" ] || { echo "Bitte mit sudo starten."; exit 1; }
[ "$(grep -c '^INTERCOM_TOKEN=' "$CONF")" = 1 ] || { echo "Token-Zeile in $CONF nicht gefunden, nichts geaendert."; exit 1; }
neustart() { ${NEUSTART:-systemctl restart intercom}; }
# Token geht per stdin an curl, nicht in die Prozessliste
code() { printf 'header = "X-Token: %s"\n' "$1" | curl -s -m 5 -o /dev/null -w '%{http_code}' -K - "$API/admin/guest" || true; }
ALT=$(sed -n 's/^INTERCOM_TOKEN=//p' "$CONF")
NEU=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')
setze() { # Datei behaelt Eigentuemer und Rechte
  local inhalt; inhalt=$(T="$1" awk '/^INTERCOM_TOKEN=/{print "INTERCOM_TOKEN=" ENVIRON["T"]; next} {print}' "$CONF")
  printf '%s\n' "$inhalt" > "$CONF"
}
setze "$NEU"; neustart
for _ in $(seq 20); do sleep 1; [ "$(code "$NEU")" = 200 ] && break; done
if [ "$(code "$NEU")" != 200 ] || [ "$(code "$ALT")" != 401 ]; then
  setze "$ALT"; neustart; echo "FEHLER - der alte Token gilt weiter."; exit 1
fi
# alte Kopie aus der Installation entfernen
[ -z "${SUDO_USER:-}" ] || rm -f "$(getent passwd "$SUDO_USER" | cut -d: -f6)/horn/default-intercom"
echo "OK - neuer Admin-Token aktiv, der alte ist ungueltig."
echo; echo "Neuer Admin-Token: $NEU"
echo; echo "Handy: QR-Code scannen, meldet direkt als Admin an (niemandem zeigen):"
if command -v qrencode >/dev/null; then qrencode -t ansiutf8 "$APP#t=$NEU"; fi
