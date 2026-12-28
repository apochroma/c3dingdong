#!/usr/bin/env python3
"""
Sprachausgabe für den Intercom-Empfänger, läuft in der eigenen Umgebung /opt/intercom/tts/venv.

Wird von intercom.py gestartet und läuft weiter. Pro Zeile kommt auf stdin ein Auftrag
{"parts": [[STIMME, TEXT], ...], "out": ...}, die Antwort ist eine Zeile {"ok": true} auf stdout.
Alles wird auf dem Pi berechnet, der Text geht an keinen Dienst im Internet.
"""
import ctypes
import gc
import json
import os
import sys
import wave
from pathlib import Path

import numpy as np
from piper_tts import PiperVoice

HIGHPASS_HZ = 400  # wie beim Mikrofon: Druckkammern spielen erst ab ca. 500 Hz
SENTENCE_GAP_S = 0.3
TARGET_RMS = 0.28
LIMIT = 0.85


def for_horn(samples, rate):
    """Tiefe Töne entfernen (schont das Horn), danach laut und gleichmässig machen."""
    size = 1 << (len(samples) + rate // 10).bit_length()
    freq = np.fft.rfftfreq(size, 1 / rate)
    ratio = (freq / HIGHPASS_HZ) ** 2
    spectrum = np.fft.rfft(samples, size) * (ratio / np.sqrt(1 + ratio ** 2))
    out = np.fft.irfft(spectrum, size)[:len(samples)]
    return louder(out, rate)


def louder(samples, rate):
    """Sprache auf etwa -13 dB mittleren Pegel bringen und Spitzen sanft abregeln."""
    step = rate // 200  # 5 ms
    padded = np.pad(samples, (0, -len(samples) % step))
    peaks = np.abs(padded.reshape(-1, step)).max(axis=1)
    if peaks.max(initial=0) < 1e-4:
        return samples
    loud = np.repeat(peaks > 0.05 * peaks.max(), step)  # Pausen zählen nicht mit
    padded *= TARGET_RMS / np.sqrt(np.mean(padded[loud] ** 2))
    peaks = np.abs(padded.reshape(-1, step)).max(axis=1)
    around = np.max([np.roll(peaks, i) for i in (-2, -1, 0, 1, 2)], axis=0)
    gain = np.minimum(1, LIMIT / np.maximum(around, 1e-9))
    gain = np.convolve(np.pad(gain, 2, mode="edge"), np.array([1, 2, 3, 2, 1]) / 9, mode="valid")
    centers = (np.arange(len(peaks)) + 0.5) * step
    out = padded * np.interp(np.arange(len(padded)), centers, gain)
    return np.clip(out, -0.98, 0.98)[:len(samples)]


def level(samples, rate):
    """Mittlerer Pegel der Sprache, Pausen zählen nicht mit."""
    step = rate // 50  # 20 ms
    blocks = samples[:len(samples) - len(samples) % step].reshape(-1, step)
    if not len(blocks):
        return 0.0
    power = np.mean(blocks ** 2, axis=1)
    return float(np.sqrt(np.mean(power[power >= 0.01 * power.max()])))


class Voices:
    """Hält immer nur eine Stimme geladen: Jede belegt gut 200 MB, der Pi 3 hat nicht einmal 1 GB."""

    def __init__(self, folder):
        self.paths = {p.stem: p for p in sorted(Path(folder).glob("*.onnx"))}
        self.name = self.voice = None

    def get(self, name):
        if name != self.name:
            path = self.paths[name]
            self.name = self.voice = None  # zuerst freigeben, dann laden
            gc.collect()
            try:
                ctypes.CDLL("libc.so.6").malloc_trim(0)  # freien Speicher wirklich ans System zurückgeben
            except (OSError, AttributeError):
                pass  # kein Linux mit glibc
            self.voice = PiperVoice.load(path)
            self.name = name
        return self.voice


def speak(voice, text):
    """Liefert (Ton, Abtastrate) für einen Text, fertig bearbeitet für das Horn."""
    parts, rate = [], None
    for chunk in voice.synthesize(text):
        if rate is None:
            rate = chunk.sample_rate
        else:
            parts.append(np.zeros(int(rate * SENTENCE_GAP_S), dtype=np.float32))
        parts.append(np.asarray(chunk.audio_float_array).reshape(-1))
    if not parts or not sum(map(len, parts)):
        raise ValueError("Der Text enthält nichts zum Sprechen")
    return for_horn(np.concatenate(parts), rate), rate


def synthesize(voices, parts, out):
    """Spricht [(Stimme, Text), ...] nacheinander in eine Datei. Alle Stimmen werden gleich laut."""
    # Nach Stimme sortiert rechnen, damit jede nur einmal geladen wird. Die erste kommt zuletzt dran
    # und bleibt geladen: Das ist die deutsche, die auch die nächste Textansage braucht.
    order = list(dict.fromkeys(name for name, _ in parts))
    order = order[1:] + order[:1]
    done = {}
    for name in order:
        for i, (wanted, text) in enumerate(parts):
            if wanted == name:
                done[i] = speak(voices.get(name), text)
    rate = done[0][1]
    if any(r != rate for _, r in done.values()):
        raise ValueError("Die Stimmen haben verschiedene Abtastraten")
    if len(order) > 1:
        # Pro Stimme ein Faktor, nicht pro Satz. Nur leiser machen, damit nichts übersteuert.
        levels = {name: level(np.concatenate([done[i][0] for i, p in enumerate(parts) if p[0] == name]), rate)
                  for name in order}
        target = min(levels.values())
        done = {i: (s * (target / max(levels[parts[i][0]], 1e-9)), r) for i, (s, r) in done.items()}
    gap = np.zeros(int(rate * SENTENCE_GAP_S))
    samples = np.concatenate([x for i in range(len(parts)) for x in (gap, done[i][0])][1:])
    with wave.open(out, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes((samples * 32767).astype("<i2").tobytes())


def main():
    # Antworten über eine eigene Kopie von stdout, damit Meldungen von Bibliotheken nicht stören
    replies = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)
    os.nice(5)  # Live-Sprache und Wiedergabe haben Vorrang
    voices = Voices(sys.argv[1])
    if "frau" in voices.paths:
        voices.get("frau")  # vorab laden, damit die erste Ansage nicht wartet
    for line in sys.stdin:
        try:
            job = json.loads(line)
            synthesize(voices, job["parts"], job["out"])
            answer = {"ok": True}
        except Exception as e:  # ein fehlerhafter Text darf den Dienst nicht beenden
            print(f"Sprachausgabe: {e!r}", file=sys.stderr, flush=True)
            answer = {"ok": False, "error": str(e) or type(e).__name__}
        replies.write(json.dumps(answer) + "\n")


if __name__ == "__main__":
    main()
