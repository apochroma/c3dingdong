#!/usr/bin/env python3
"""Trägt den HiFiBerry Amp2/Amp4 in die config.txt des Raspberry Pi ein.

Aufruf: hifiberry_config.py CONFIG_TXT KERNELVERSION
Mehrfach ausführbar. Vor der ersten Änderung wird CONFIG_TXT.vor-intercom angelegt.
"""
import re
import shutil
import sys
from pathlib import Path


def overlay_for(kernel):
    # Laut HiFiBerry heisst der Treiber ab Kernel 6.1.77 "dacplus-std".
    version = tuple(int(n) for n in re.findall(r"\d+", kernel)[:3])
    return "hifiberry-dacplus-std" if version >= (6, 1, 77) else "hifiberry-dacplus"


def convert(text, overlay):
    out = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("dtoverlay=hifiberry-") or s == "# Intercom: HiFiBerry Amp2/Amp4":
            continue
        if s == "dtparam=audio=on":
            line = "#dtparam=audio=on"
        elif re.match(r"dtoverlay=vc4-kms-v3d(,|$)", s) and "noaudio" not in s:
            line = s + ",noaudio"
        elif re.match(r"dtoverlay=vc4-fkms-v3d(,|$)", s) and "audio=off" not in s:
            line = s + ",audio=off"
        out.append(line)
    while out and not out[-1].strip():
        out.pop()
    sections = [l.strip() for l in out if l.strip().startswith("[")]
    if sections[-1:] != ["[all]"]:
        out += ["", "[all]"]
    out += ["# Intercom: HiFiBerry Amp2/Amp4", f"dtoverlay={overlay}"]
    return "\n".join(out) + "\n"


def main():
    path, kernel = Path(sys.argv[1]), sys.argv[2]
    old = path.read_text()
    new = convert(old, overlay_for(kernel))
    if new == old:
        print("   config.txt ist bereits richtig eingestellt.")
        return
    backup = path.with_name(path.name + ".vor-intercom")
    if not backup.exists():
        shutil.copyfile(path, backup)
    path.write_text(new)
    print(f"   {path} angepasst ({overlay_for(kernel)}), Sicherung: {backup}")


if __name__ == "__main__":
    main()
