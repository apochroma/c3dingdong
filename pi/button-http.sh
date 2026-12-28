#!/usr/bin/env bash
# Pushbutton auch ohne Verschlüsselung erreichbar machen, für kleine Geräte wie den ESP32.
# Caddy reicht über http:// nur /button weiter, alles andere leitet er wie bisher auf https:// um.
# Ob der Button so auslösen darf, entscheidet der Schalter im Menü «Pushbutton».
# Wird von update.sh gestartet. Bei einem Fehler bleibt die alte Einstellung.
set -euo pipefail
HOST=c3dingdong.krokodilbirne.work
F=${1:-/etc/caddy/Caddyfile}
[ -f "$F" ] || exit 0                          # ohne Caddy (nur VPN) gibt es nichts zu tun
grep -q "^http://$HOST {" "$F" && exit 0       # schon eingerichtet
cp -p "$F" "$F.vor-button"
cat >> "$F" <<X

http://$HOST {
	handle /button {
		reverse_proxy 127.0.0.1:8080
	}
	handle {
		redir https://$HOST{uri} 308
	}
}
X
back() { cp -p "$F.vor-button" "$F"; echo "ACHTUNG: HTTP für den Pushbutton nicht eingerichtet, Caddy bleibt wie vorher."; exit 1; }
caddy validate --adapter caddyfile --config "$F" >/dev/null 2>&1 || back
[ "$F" = /etc/caddy/Caddyfile ] || exit 0
systemctl reload caddy || { cp -p "$F.vor-button" "$F"; systemctl reload caddy || systemctl restart caddy; back; }
echo "   HTTP für den Pushbutton eingerichtet, einschalten im Menü «Pushbutton»"
