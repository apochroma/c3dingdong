#!/usr/bin/env bash
# WireGuard-Server auf frischem Raspberry Pi OS Lite einrichten.
# Aufruf auf dem Pi:  sudo bash pi-setup.sh
set -euo pipefail
HOST=c3dingdong.krokodilbirne.work
PORT=51820

[ "$(id -u)" = 0 ] || { echo "Bitte mit sudo starten."; exit 1; }
U=${SUDO_USER:-}
[ -n "$U" ] && [ "$U" != root ] || { echo "Bitte als normaler Benutzer mit sudo starten."; exit 1; }
UH=$(getent passwd "$U" | cut -d: -f6)
# Ohne hinterlegten Schluessel wuerde das Abschalten der Passwoerter aussperren
grep -qE '^(ssh|ecdsa|sk)-' "$UH/.ssh/authorized_keys" 2>/dev/null || {
  echo "Kein SSH-Schluessel fuer $U hinterlegt. Abbruch, nichts geaendert."; exit 1; }

echo "== 1/5 SSH nur mit Schluessel"
cat > /etc/ssh/sshd_config.d/00-nur-schluessel.conf <<'X'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
X
mkdir -p /run/sshd
sshd -t
systemctl reload ssh 2>/dev/null || true

echo "== 2/5 Pakete"
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y nftables

echo "== 3/5 Firewall"
cat > /etc/nftables.conf <<X
#!/usr/sbin/nft -f
flush ruleset
table inet filter {
  chain input {
    type filter hook input priority filter; policy drop;
    ct state established,related accept
    ct state invalid drop
    iif lo accept
    meta l4proto { icmp, ipv6-icmp } accept
    udp dport 546 ip6 saddr fe80::/10 accept
    tcp dport 22 accept
    udp dport $PORT accept
  }
  chain forward {
    type filter hook forward priority filter; policy drop;
    ct state established,related accept
    iifname "wg0" accept
  }
}
table inet nat {
  chain postrouting {
    type nat hook postrouting priority srcnat;
    iifname "wg0" oifname != "wg0" masquerade
  }
}
X
nft -c -f /etc/nftables.conf
systemctl enable nftables
systemctl restart nftables
apt-get full-upgrade -y
apt-get install -y wireguard-tools qrencode curl unattended-upgrades
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'X'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
X

echo "== 4/5 WireGuard"
printf 'net.ipv4.ip_forward=1\nnet.ipv6.conf.all.forwarding=1\n' > /etc/sysctl.d/90-wireguard.conf
sysctl -q -p /etc/sysctl.d/90-wireguard.conf
# Feste statt wechselnder IPv6-Adresse, wichtig fuer den DNS-Eintrag
mkdir -p /etc/NetworkManager/conf.d
printf '[connection]\nipv6.ip6-privacy=0\n' > /etc/NetworkManager/conf.d/90-ipv6.conf
umask 077
mkdir -p /etc/wireguard/clients
if [ ! -e /etc/wireguard/wg0.conf ]; then
  P=$(wg genkey)
  cat > /etc/wireguard/wg0.conf <<X
[Interface]
Address = 10.40.3.1/24, fd40:c3c3:d1d0::1/64
ListenPort = $PORT
PrivateKey = $P
X
fi
systemctl enable wg-quick@wg0
systemctl restart wg-quick@wg0 || echo "WireGuard startet erst nach dem Neustart."

cat > /usr/local/sbin/wg-geraet <<X
#!/usr/bin/env bash
# Neues Geraet anlegen:  sudo wg-geraet handy
set -euo pipefail
umask 077
N=\${1:-}
[[ \$N =~ ^[a-z0-9-]{1,20}\$ ]] || { echo "Name: a-z, 0-9, Bindestrich"; exit 1; }
F=/etc/wireguard/clients/\$N.conf
[ ! -e "\$F" ] || { echo "\$N gibt es schon: \$F"; exit 1; }
C=/etc/wireguard/wg0.conf
I=2; while grep -qF "10.40.3.\$I/32" "\$C"; do I=\$((I+1)); done
[ "\$I" -le 254 ] || { echo "Keine Adresse mehr frei"; exit 1; }
K=\$(wg genkey); PSK=\$(wg genpsk)
S=\$(sed -n 's/^PrivateKey = //p' "\$C" | wg pubkey)
cat > "\$F" <<Y
[Interface]
PrivateKey = \$K
Address = 10.40.3.\$I/32, fd40:c3c3:d1d0::\$I/128
DNS = 9.9.9.9, 2620:fe::fe

[Peer]
PublicKey = \$S
PresharedKey = \$PSK
Endpoint = $HOST:$PORT
AllowedIPs = 0.0.0.0/0, ::/0
PersistentKeepalive = 25
Y
cat >> "\$C" <<Y

[Peer]
# \$N
PublicKey = \$(wg pubkey <<<"\$K")
PresharedKey = \$PSK
AllowedIPs = 10.40.3.\$I/32, fd40:c3c3:d1d0::\$I/128
Y
systemctl restart wg-quick@wg0
qrencode -t ansiutf8 < "\$F"
echo "Profil: \$F"
X
chmod 755 /usr/local/sbin/wg-geraet

echo "== 5/5 Domain-Aktualisierung (he.net)"
if [ ! -e /etc/ddns-he.env ]; then
  echo "DDNS-Schluessel von dns.he.net eingeben (unsichtbar, leer = auslassen)."
  read -rsp "Schluessel A-Eintrag (IPv4): " K4; echo
  read -rsp "Schluessel AAAA-Eintrag (IPv6): " K6; echo
  { printf 'KEY4=%q\n' "$K4"; printf 'KEY6=%q\n' "$K6"; } > /etc/ddns-he.env
fi
chmod 600 /etc/ddns-he.env
cat > /usr/local/sbin/ddns-he <<X
#!/usr/bin/env bash
set -euo pipefail
. /etc/ddns-he.env
HOST=$HOST
D=\${STATE_DIRECTORY:-/var/lib/ddns-he}; mkdir -p "\$D"
RC=0
melde() { # Version Schluessel Ziel
  local ip alt antwort
  [ -n "\$2" ] || return 0
  ip=\$(ip "-\$1" route get "\$3" 2>/dev/null | sed -n 's/.* src \([^ ]*\).*/\1/p' | head -1)
  [ -n "\$ip" ] || { echo "IPv\$1: keine Verbindung"; return 0; }
  alt=\$(cat "\$D/ip\$1" 2>/dev/null || true)
  # nur bei neuer Adresse oder stuendlich melden
  if [ "\$ip" = "\$alt" ] && [ -n "\$(find "\$D/ip\$1" -mmin -60)" ]; then return 0; fi
  # he.net uebernimmt die Absenderadresse; Schluessel geht per stdin, nicht in die Prozessliste
  antwort=\$(printf 'hostname=%s&password=%s' "\$HOST" "\$2" |
    curl "-\$1" -fsS -m 20 --data @- https://dyn.dns.he.net/nic/update) || { RC=1; return 0; }
  echo "IPv\$1: \$antwort"
  case \$antwort in good*|nochg*) echo "\$ip" > "\$D/ip\$1";; *) RC=1;; esac
}
melde 4 "\$KEY4" 1.1.1.1
melde 6 "\$KEY6" 2606:4700:4700::1111
exit \$RC
X
chmod 755 /usr/local/sbin/ddns-he
cat > /etc/systemd/system/ddns-he.service <<'X'
[Unit]
Description=DNS-Eintrag bei he.net aktualisieren
Wants=network-online.target
After=network-online.target
[Service]
Type=oneshot
StateDirectory=ddns-he
ExecStart=/usr/local/sbin/ddns-he
X
cat > /etc/systemd/system/ddns-he.timer <<'X'
[Unit]
Description=DNS-Eintrag regelmaessig pruefen
[Timer]
OnBootSec=30s
OnUnitActiveSec=2min
[Install]
WantedBy=timers.target
X
chmod 644 /etc/systemd/system/ddns-he.*
systemctl daemon-reload
systemctl enable --now ddns-he.timer
systemctl start ddns-he.service || echo "Domain-Update fehlgeschlagen: journalctl -u ddns-he"
journalctl -u ddns-he -n 5 --no-pager -o cat || true

echo
echo "FERTIG. Jetzt neu starten:  sudo reboot"
echo "Danach Geraet anlegen:      sudo wg-geraet handy"
