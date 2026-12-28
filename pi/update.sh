#!/usr/bin/env bash
# Horn aktualisieren (Gaeste-Zugang und Admin-Bereich):  sudo bash ~/horn-update/update.sh
# Bei einem Fehler wird automatisch die vorherige Version wiederhergestellt.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Bitte mit sudo starten."; exit 1; }
D=$(cd "$(dirname "$0")" && pwd); Z=/opt/intercom; B=$Z/vorher
for f in intercom.py telefon.py tts_worker.py; do python3 -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' "$D/$f"; done
# Fehlende Stimmen laden, solange die alte Version noch läuft. Ohne spricht die deutsche Stimme alles.
bash "$D/install_tts.sh" $Z/tts || echo "ACHTUNG: Nicht alle Stimmen geladen (Meldung oben), das Update geht trotzdem weiter."
C=/etc/default/intercom
rm -rf $B; install -d -m 750 $B; cp -p $Z/intercom.py $Z/tts_worker.py $Z/app/index.html $Z/app/manifest.webmanifest $C $B/
[ ! -f $Z/telefon.py ] || cp -p $Z/telefon.py $B/
install -m 644 "$D/telefon.py" $Z/telefon.py
install -m 755 "$D/intercom.py" $Z/intercom.py
install -m 755 "$D/tts_worker.py" $Z/tts_worker.py
install -m 644 "$D/app/index.html" $Z/app/index.html
install -m 644 "$D/app/manifest.webmanifest" $Z/app/manifest.webmanifest
sed -i 's/^INTERCOM_NAME=.*/INTERCOM_NAME="Transalpin"/' $C
chown root:intercom $C; chmod 640 $C
systemctl restart intercom
for _ in $(seq 20); do
  sleep 1
  if [ -f $Z/guest.json ] && curl -fs -o /dev/null http://127.0.0.1:8080/app/; then
    bash "$D/button-http.sh" || true
    echo "OK - Update installiert."; exit 0
  fi
done
[ ! -f $B/telefon.py ] || install -m 644 $B/telefon.py $Z/
install -m 755 $B/intercom.py $B/tts_worker.py $Z/; install -m 644 $B/index.html $B/manifest.webmanifest $Z/app/
cp -p $B/intercom $C
# Die alte Sprachausgabe lädt alle Stimmen auf einmal, drei passen nicht in den Speicher
cmp -s "$D/tts_worker.py" $Z/tts_worker.py || rm -f $Z/tts/voices/en.onnx $Z/tts/voices/en.onnx.json
systemctl restart intercom
echo "FEHLER - vorherige Version wiederhergestellt."; exit 1
