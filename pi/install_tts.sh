#!/usr/bin/env bash
# Installiert die Sprachausgabe Piper mit einer Frauen- und einer Männerstimme,
# dazu eine englische Stimme für englische Vortragstitel.
# Wird von install.sh aufgerufen: bash install_tts.sh /opt/intercom/tts
set -euo pipefail
DIR="$1"
STAMP="piper-tts==1.9.2 onnxruntime==1.32.0"
VOICES=https://huggingface.co/rhasspy/piper-voices/resolve/6992629d6fdfcf57cbf19cae34e747a532a390f6

case "$(uname -m)" in
  aarch64|x86_64) ;;
  *) echo "   Die Sprachausgabe braucht ein 64-Bit-System, gefunden: $(uname -m)"; exit 1 ;;
esac
install -d "$DIR" "$DIR/voices"

if [[ "$(cat "$DIR/venv/version" 2>/dev/null)" != "$STAMP" ]]; then
  apt-get install -y -qq python3-venv
  rm -rf "$DIR/venv"
  python3 -m venv "$DIR/venv"
  # shellcheck disable=SC2086
  "$DIR/venv/bin/pip" install --quiet --disable-pip-version-check --no-cache-dir --only-binary :all: $STAMP
  echo "$STAMP" > "$DIR/venv/version"
fi

stimmt() { [[ -f $1 && "$(sha256sum "$1" | cut -d' ' -f1)" == "$2" ]]; }
# holen ZIEL URL SHA256: nur laden, wenn die Datei fehlt oder nicht stimmt
holen() {
  if stimmt "$1" "$3"; then return; fi
  curl -fsSL --retry 3 --connect-timeout 15 -o "$1.neu" "$2"
  stimmt "$1.neu" "$3" || { rm -f "$1.neu"; echo "   Prüfsumme falsch: $2"; return 1; }
  chmod 644 "$1.neu"
  mv "$1.neu" "$1"
}
stimme() {  # NAME LAND PIPER-STIMME SHA256-MODELL SHA256-JSON
  local url="$VOICES/${2%%_*}/$2/$3/medium/$2-$3-medium.onnx"
  holen "$DIR/voices/$1.onnx.json" "$url.json" "$5" && holen "$DIR/voices/$1.onnx" "$url" "$4"
}
stimme frau de_DE kerstin  c56d70475fb99248a20e60dafbcd107475e60d7e01deec18ba65201d288d015d cf620f4fa16400f7e49d16b08fda3979d50f12d245870c0657e3b2e7ebf05081
stimme mann de_DE thorsten fd270eb3d1ebf91d763f8a0f949b1b1bebdfefaea18c3aaf8577dd34536e064f e5bb7410dcbbcc0be6f4544f6bc66612b315ab5cb3099ec44bb46d860bc7cca9
stimme en en_GB cori 2e0a55e140de672aa19b182602b407607bd2e6c35fc6020c0b1516053c02e995 7204f5ead17759278419129290e51ebb414f09f7ac6cd0e567532592956bbbac
"$DIR/venv/bin/python" -c "import numpy, piper_tts"
echo "   Sprachausgabe bereit: Frauen- und Männerstimme, Englisch für Vortragstitel"
