#!/usr/bin/env python3
"""
Intercom-Empfänger für den Raspberry Pi am Kamerastandort.

Spielt gespeicherte Töne/Ansagen (WAV) ab und gibt Live-Sprache aus der Regie
über den angeschlossenen Lautsprecher aus.

HTTP-Schnittstelle (Token per ?token=... oder Header X-Token):
  GET  /app/                Bedien-App für Handy und Computer (ohne Token abrufbar)
  GET  /                    Status als JSON (Name, Clips, was gerade läuft)
  GET  /clips               Liste der Clips
  GET|POST /play?clip=NAME  Clip abspielen (z. B. für Companion / Stream Deck)
  GET|POST /stop            Wiedergabe stoppen
  POST /message             Sprachnachricht (Body = WAV) einmal abspielen, mit Gong
  GET|POST /speak           Text sprechen: text=..., voice=frau|mann, chime=1|0 (Gong)
  POST /speak/save          Text als Gast-Ansage in der Bibliothek speichern: text=..., voice=..., name=...
  GET|POST /tts             Text als WAV zurückgeben, ohne ihn abzuspielen: text=..., voice=...
  PUT  /clips/NAME          WAV-Datei hochladen (Body = WAV)
  GET  /clips/NAME          WAV-Datei herunterladen
  POST /clips/NAME/rename?to=NEU  Clip umbenennen
  DELETE /clips/NAME        Clip löschen
  GET|POST /volume?level=N  Lautstärke 0-100 (nur wenn --mixer gesetzt ist)
  WS   /talk                Live-Sprache: binäre Frames, PCM 16 bit, 16 kHz, mono
  GET|POST /admin/guest     Gäste-Zugang ansehen / ändern (nur mit dem Admin-Token)
  POST /admin/guest/new     Neues Gäste-Token, das alte gilt sofort nicht mehr
  GET|POST /admin/fahrplan  Automatische Ansagen vor Vorträgen ansehen / ändern
  POST /admin/fahrplan/test Die nächste Vortragsansage jetzt abspielen
  GET|POST /button          Pushbutton: spielt den im Admin-Bereich gewählten Ton oder liest den Fahrplan vor,
                            mit press=long das, was für langes Drücken gewählt ist.
                            press=status löst nichts aus und sagt, was gerade läuft
  GET|POST /admin/button    Pushbutton ansehen / ändern (Ton, Pause, ein/aus)
  POST /admin/button/new    Neues Pushbutton-Token, das alte gilt sofort nicht mehr
  GET|POST /admin/phone     Telefon ansehen / ändern: Wer die Nummer anruft, spricht live über das Horn
                            oder wählt in einem Menü mit Zifferntasten, was am Horn läuft
  POST /admin/phone/hangup  Laufenden Anruf beenden

Der Token aus der Konfiguration ist der Admin-Token und darf alles. Gäste haben einen
eigenen Token und dürfen nur, was im Admin-Bereich freigegeben ist. Der Token des
Pushbuttons gilt nur für /button.

Konfiguration über Argumente oder Umgebungsvariablen (siehe --help),
auf dem Pi normalerweise in /etc/default/intercom.
"""
import argparse
import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import socket
import struct
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType, web

import telefon

RATE = 16000
CLIP_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}\Z")  # \Z statt $: $ liesse einen Zeilenumbruch am Ende zu
MIN_DB = -40  # leiseste Reglerstellung über stumm
MAX_CLIP_BYTES = 20 * 1024 * 1024
MAX_CLIP_S = 600     # längste Aufnahme in Sekunden
MAX_CLIPS = 200
MIN_FREE_BYTES = 500 * 1024 * 1024  # so viel Speicher bleibt auf der SD-Karte immer frei
WAV_RATES = range(8000, 48001)
WAV_PCM_GUID = bytes.fromhex("0100000000001000800000aa00389b71")
MAX_TEXT = 400       # Zeichen pro Textansage
TTS_TIMEOUT = 120    # Sekunden, inklusive Laden der Stimme
# Nur diese Dateien der App werden ausgeliefert. Sie enthalten keine Geheimnisse.
APP_FILES = {
    "index.html": "text/html",
    "config.js": "text/javascript",
    "manifest.webmanifest": "application/manifest+json",
    "icon-180.png": "image/png",
    "icon-192.png": "image/png",
    "icon-512.png": "image/png",
}
# Fremde Seiten dürfen die App nicht einbetten, sonst könnten sie jemanden zu Klicks verleiten.
APP_HEADERS = {
    "Cache-Control": "no-cache",
    "Content-Security-Policy": "frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
    "X-Frame-Options": "DENY",  # für ältere Browser
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
FAHRPLAN_URL = "https://cfp.cccv.de/40c3/schedule/export/schedule.json"
FAHRPLAN_LEAD_MIN = 10     # so viele Minuten vor Beginn kommt die Ansage
FAHRPLAN_LATE_MIN = 3      # ist das Horn besetzt, wird höchstens so lange gewartet, dann fällt sie aus
FAHRPLAN_PREPARE_S = 150   # so früh wird die Sprache berechnet, damit die Ansage pünktlich kommt
ENGLISH_VOICE = "en"       # spricht den Fahrplan, in der App nicht wählbar
GERMAN_VOICE = "mann"      # spricht darin deutsche Titel, gut von der englischen Frauenstimme zu unterscheiden
# Daran erkennt title_parts(), in welcher Sprache ein Stück eines Titels ist
GERMAN_WORDS = frozenset("""aber als am an auf aus bei beim das dein dem den der des die ein eine einen einer eines
    für gegen hat ich im ist kein mit nach oder ohne sich sind tag über um und unser unter vom von vor war warum was wen
    wer wie wir wird wohin zu zum zur zwischen""".split())
ENGLISH_WORDS = frozenset("""and are at by ceremony did do facing for from hacking how is it jeopardy lightning my nightmares not of on
    our responsible security talks the their this to we what when where who why with you your""".split())
FAHRPLAN_FETCH_S = 600     # Fahrplan so oft neu laden, Vorträge werden oft verschoben
FAHRPLAN_RETRY_S = 60
FAHRPLAN_BYTES = 10_000_000
PLAN = "@fahrplan"         # Auswahl beim Pushbutton: Fahrplan vorlesen. Als Name eines Tons nicht möglich
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December")
PLAN_HOURS = 3             # so weit voraus liest der Pushbutton vor
PLAN_LATE_MIN = 5          # so lange nach Beginn wird ein Vortrag noch genannt
SIP_SERVER = "voip.eventphone.de"
LIVE = "@live"             # Auswahl für eine Zifferntaste: live sprechen
RANDOM = "@random"         # ... oder irgendein Ton aus der Bibliothek
MENU_PAUSE_S = 6           # so lange nach der letzten Taste beginnt die Anleitung im Hörer von vorn
PHONE_LIMITS = (30, 60, 120, 300)  # so viele Sekunden kann ein Anruf dauern
GUEST_TALK_S = 20          # so lange darf ein Gast am Stück live sprechen
GUEST_MESSAGE_S = 32       # längste Sprachnachricht eines Gasts, die App nimmt höchstens 30 s auf
GUEST_CLIP_PREFIX = "Gast_"  # daran erkennt man Ansagen, die Gäste gespeichert haben
GUEST_CLIPS = 20           # so viele davon gleichzeitig. Umbenennen durch den Admin macht Platz
GUEST_SAVE_PAUSE_S = 20    # Pause zwischen zwei gespeicherten Ansagen, für alle Gäste zusammen
GUEST_BODY = 1_000_000     # grösste Anfrage eines Gasts, rund 30 s Sprachnachricht
# Was ein Gast aufrufen darf und welche Freigabe es dafür braucht. Alles andere ist gesperrt.
GUEST_PATHS = {"/": None, "/clips": None, "/stop": None,
               "/play": "play", "/speak": "speak", "/speak/save": "save", "/message": "voice", "/talk": "voice"}
log = logging.getLogger("intercom")


class Guest:
    """Gäste-Zugang: Token, Freigaben und Pause, gespeichert als JSON."""

    LABEL = "Gäste-Zugang"
    FLAGS = ("enabled", "play", "speak", "save", "voice")
    # Beim ersten Start gesperrt: Freigeben ist eine bewusste Entscheidung im Admin-Bereich
    DEFAULTS = {"enabled": False, "play": True, "speak": True, "save": False, "voice": False, "cooldown": 10}

    def __init__(self, path):
        self.path = path
        self.uses = 0
        self.data = {"token": secrets.token_urlsafe(12), **self.DEFAULTS}
        try:
            saved = json.loads(path.read_text())
            self.data.update({k: v for k, v in saved.items() if k in self.data})
        except FileNotFoundError:
            self.save()
        except (OSError, ValueError, AttributeError) as e:
            log.warning("%s nicht lesbar, bleibt gesperrt: %s", self.LABEL, e)

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.touch(mode=0o600)
        tmp.write_text(json.dumps(self.data))
        tmp.replace(self.path)

    def change(self, new):
        """Ändert die Einstellungen. Wirft ValueError bei ungültigen Werten."""
        data = dict(self.data)
        for key, value in new.items():
            if key in self.FLAGS and isinstance(value, bool):
                data[key] = value
            elif key == "cooldown" and type(value) is int and 0 <= value <= 3600:
                data[key] = value
            elif key in ("clip", "long", "surprise") and key in data and isinstance(value, str) and (value == PLAN or CLIP_NAME.match(value)):
                data[key] = value
            elif key in ("long", "surprise") and key in data and value is None:  # nichts gewählt
                data[key] = value
            elif key == "rounds" and key in data and type(value) is int and 1 <= value <= 100:
                data[key] = value
            else:
                raise ValueError(f"Ungültige Einstellung: {key}")
        self.data = data
        self.save()

    def renew(self):
        self.data = {**self.data, "token": secrets.token_urlsafe(12)}
        self.uses = 0
        self.save()

    def may(self, flag):
        """Ist das freigegeben? Speichern ist eine Unteroption von Text sprechen."""
        return self.data[flag] and (flag != "save" or self.data["speak"])

    def matches(self, given):
        return hmac.compare_digest(given, self.data["token"].encode())


class Button(Guest):
    """Pushbutton: eigenes Token, das nur den hier gewählten Ton oder den Fahrplan abspielen kann."""

    LABEL = "Pushbutton"
    FLAGS = ("enabled", "http")  # http: auch unverschlüsselte Aufrufe annehmen
    DEFAULTS = {"enabled": False, "http": False, "clip": None, "long": None, "cooldown": 5,  # clip: kurz gedrückt, long: lang
                "surprise": None, "rounds": 10}  # nach 1 bis rounds kurzen Drücken kommt einmal surprise
    SOUNDS = ("clip", "long", "surprise")

    def __init__(self, path):
        super().__init__(path)
        self.shuffle()

    def shuffle(self):
        """Würfelt, wie viele kurze Drücke bis zur Überraschung noch normal klingen."""
        self.left = 1 + secrets.randbelow(self.data["rounds"])

    def change(self, new):
        super().change(new)
        if "surprise" in new or "rounds" in new:
            self.shuffle()

    def replace_clip(self, old, new):
        """Ein Ton heisst jetzt anders (new) oder wurde gelöscht (None)."""
        changed = {key: new for key in self.SOUNDS if self.data[key] == old}
        if changed:
            self.data = {**self.data, **changed}
            self.save()

    def reads_plan(self):
        return PLAN in (self.data[key] for key in self.SOUNDS)


class PhoneSettings:
    """Telefon: Zugangsdaten und Einstellungen, gespeichert als JSON. Das Passwort verlässt den Pi nicht."""

    DEFAULTS = {"enabled": False, "chime": True, "limit": 60, "volume": 70, "server": SIP_SERVER, "user": "", "password": "",
                # menu: Zifferntasten statt gleich live. guide: Ton mit der Anleitung, None = die Stimme spricht sie
                "menu": False, "guide": None, "keys": {"0": "pipi-langstrumpf", "1": "rickroll", "6": RANDOM}}
    save = Guest.save

    def __init__(self, path):
        self.path = path
        self.data = dict(self.DEFAULTS)
        try:
            saved = json.loads(path.read_text())
            self.data.update({k: v for k, v in saved.items() if k in self.data})
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as e:
            log.warning("Telefon nicht lesbar, bleibt aus: %s", e)

    def change(self, new):
        """Ändert die Einstellungen. Wirft ValueError bei ungültigen Werten."""
        data = dict(self.data)
        for key, value in new.items():
            if key in ("enabled", "chime", "menu") and isinstance(value, bool):
                data[key] = value
            elif key == "limit" and type(value) is int and value in PHONE_LIMITS:
                data[key] = value
            elif key == "volume" and type(value) is int and 0 <= value <= 100:
                data[key] = value
            elif key == "guide" and (value is None or isinstance(value, str) and CLIP_NAME.match(value)):
                data[key] = value
            elif key == "keys" and isinstance(value, dict) and all(
                    re.fullmatch("[0-9]", k) and isinstance(v, str) and (v in (LIVE, RANDOM) or CLIP_NAME.match(v))
                    for k, v in value.items()):
                data[key] = dict(sorted(value.items()))
            elif key == "user" and isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._+-]{1,40}", value):
                data[key] = value
            elif key == "password" and isinstance(value, str) and 0 < len(value) <= 100 and value.isprintable():
                data[key] = value
            else:
                raise ValueError({"user": "Die Nummer ist ungültig", "password": "Das Passwort ist ungültig"}
                                 .get(key, f"Ungültige Einstellung: {key}"))
        if data["user"] != self.data["user"] and "password" not in new:
            raise ValueError("Zur neuen Nummer gehört auch ihr Passwort")
        if data["enabled"] and not (data["user"] and data["password"]):
            raise ValueError("Bitte zuerst Nummer und Passwort speichern")
        self.data = data
        self.save()

    def replace_clip(self, old, new):
        """Ein Ton heisst jetzt anders (new) oder wurde gelöscht (None)."""
        d = self.data
        keys = {k: new if v == old else v for k, v in d["keys"].items() if new or v != old}
        guide = new if d["guide"] == old else d["guide"]
        if keys != d["keys"] or guide != d["guide"]:
            self.data = {**d, "keys": keys, "guide": guide}
            self.save()

    def guide_text(self):
        """Die Anleitung für den Anrufer, passend zu den belegten Tasten."""
        names = {LIVE: "to speak live on the horn", RANDOM: "for a random sound"}
        lines = [f"Dial {k} {names.get(v) or 'for ' + re.sub('[-_]+', ' ', v)}." for k, v in self.data["keys"].items()]
        return " ".join(["Welcome.", *lines])

    def gain(self):
        """Reglerstellung als Faktor: 70 ist normal, 100 sind 9 dB mehr, 0 ist stumm."""
        level = self.data["volume"]
        return 10 ** ((level - 70) * 0.3 / 20) if level else 0.0

    def login(self):
        d = self.data
        return (d["server"], d["user"], d["password"]) if d["enabled"] and d["user"] and d["password"] else None


def spoken_text(text):
    """Macht aus beliebigem Text eine Zeile zum Vorlesen, mit Satzzeichen am Ende jeder Zeile."""
    # [[ ]] wäre für Piper Lautschrift. Zeilenenden ohne Satzzeichen werden zu einer Pause.
    text = text.replace("[[", " ").replace("]]", " ")
    lines = [" ".join(part.split()) for part in text.splitlines()]
    return " ".join(part if part[-1] in ".!?:;," else part + "." for part in lines if part)


def title_parts(title, language):
    """Teilt einen Titel in [(Sprache, Text), ...].

    Der Fahrplan nennt nur die Sprache des Vortrags. Deutsche Vorträge haben oft englische oder
    gemischte Titel wie «Hack the Flush – warum wir ...». Im Zweifel gilt die Angabe im Fahrplan.
    """
    if language == "en":
        return [("en", title)]
    pieces = [p for p in re.split(r"(?<=[:?!…])\s+|(?<=\.\.\.)\s+|\s+[-–—]\s+", title) if p]
    found = []
    for piece in pieces:
        words = set(re.findall(r"[^\W\d_]+", piece.lower().replace("best of", "")))
        german = words & GERMAN_WORDS or re.search("[äöüß]", piece.lower())
        found.append("de" if german else "en" if words & ENGLISH_WORDS else None)
    if "en" not in found:
        return [("de", title)]
    if "de" not in found and len(pieces) - found.count("en") <= 1:
        return [("en", title)]  # höchstens ein Stück ohne Hinweis, zum Beispiel «40C3:»
    return [(language or "de", piece) for language, piece in zip(found, pieces)]


class Fahrplan:
    """Vorträge aus dem Fahrplan und welche davon angesagt werden. Einstellungen gespeichert als JSON."""

    def __init__(self, path, url):
        self.path = path
        self.url = url
        self.talks = []      # (Beginn, Saal, Titel, Sprache), nach Beginn sortiert
        self.rooms = []      # alle Säle im Fahrplan
        self.loaded = None   # wann zuletzt geladen (time.time)
        self.error = None
        # muted statt einer Liste erlaubter Säle: ein neuer Saal wird so von selbst angesagt
        self.data = {"enabled": False, "muted": []}
        try:
            saved = json.loads(path.read_text())
            self.data = self.checked({k: v for k, v in saved.items() if k in self.data})
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as e:
            log.warning("Fahrplan-Einstellungen nicht lesbar, Ansagen bleiben aus: %s", e)

    def checked(self, new):
        data = dict(self.data)
        for key, value in new.items():
            if (key == "enabled" and isinstance(value, bool)
                    or key == "muted" and isinstance(value, list) and len(value) <= 100
                    and all(isinstance(v, str) and len(v) <= 60 for v in value)):
                data[key] = value
            else:
                raise ValueError(f"Ungültige Einstellung: {key}")
        return data

    def change(self, new):
        data = self.checked(new)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(self.path)
        self.data = data

    @staticmethod
    def parse(raw):
        """Liest das schedule.json von pretalx. Einzelne unbrauchbare Einträge werden übersprungen."""
        talks = set()
        for day in json.loads(raw)["schedule"]["conference"]["days"]:
            for room, events in day["rooms"].items():
                for event in events:
                    try:
                        start = datetime.fromisoformat(event["date"])
                        title = " ".join(event["title"].split())[:200]
                        language = "en" if event.get("language") == "en" else "de"
                    except (KeyError, TypeError, ValueError, AttributeError):
                        continue
                    if start.tzinfo and title:
                        talks.add((start, " ".join(room.split())[:60], title, language))
        if not talks:
            raise ValueError("Der Fahrplan enthält keine Vorträge")
        return sorted(talks)

    async def fetch(self):
        """Lädt den Fahrplan neu. Klappt das nicht, gilt der bisherige weiter."""
        try:
            async with ClientSession(timeout=ClientTimeout(total=30)) as session:
                async with session.get(self.url) as res:
                    if res.status != 200:
                        raise ValueError(f"HTTP {res.status}")
                    raw = bytearray()
                    async for part in res.content.iter_chunked(65536):
                        raw += part
                        if len(raw) > FAHRPLAN_BYTES:
                            raise ValueError("Die Antwort ist zu gross")
            self.talks = self.parse(raw)
        except (ClientError, asyncio.TimeoutError, OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            self.error = str(e) or type(e).__name__
            log.warning("Fahrplan nicht geladen: %s", self.error)
            return False
        self.rooms = sorted({room for _, room, _, _ in self.talks})
        self.loaded, self.error = time.time(), None
        return True

    def slots(self, after):
        """Vorträge ab diesem Zeitpunkt in den gewählten Sälen, zusammengefasst nach Beginn."""
        found = {}
        for start, room, title, language in self.talks:
            if start > after and room not in self.data["muted"]:
                found.setdefault(start, []).append((room, title, language))
        return list(found.items())

    @staticmethod
    def clock(start):
        """Uhrzeit auf Englisch. «14:00» würde die Stimme als «fourteen zero zero» lesen."""
        minute = f":{start.minute:02}" if start.minute else ""
        return f"{start.hour % 12 or 12}{minute} {'AM' if start.hour < 12 else 'PM'}"

    @staticmethod
    def spoken(raw):
        """Macht [(Sprache, Text), ...] sprechbar und fasst Nachbarn in derselben Sprache zusammen."""
        joined = []
        for language, text in raw:
            text = spoken_text(text)
            if joined and joined[-1][0] == language:
                joined[-1] = (language, joined[-1][1] + " " + text)
            elif any(c.isalnum() for c in text):  # Piper kann aus reinen Zeichen nichts machen
                joined.append((language, text))
        return joined

    @staticmethod
    def announcement(start, talks, minutes):
        """Die Ansage vor einem oder mehreren Vorträgen als [(Sprache, Text), ...], auf Englisch bis auf die Titel."""
        when = f"In {minutes} minute{'' if minutes == 1 else 's'}, at {Fahrplan.clock(start)}"
        if len(talks) == 1:
            room, title, language = talks[0]
            return Fahrplan.spoken([("en", f"{when}, in room {room}:"), *title_parts(title, language)])
        raw = [("en", f"{when}, {len(talks)} talks begin")]
        for room, title, language in talks:
            raw += [("en", f"In room {room}:"), *title_parts(title, language)]
        return Fahrplan.spoken(raw)

    def overview(self, now):
        """Was der Pushbutton vorliest, als [(Sprache, Text), ...]: pro Saal der nächste Vortrag.

        Ohne Angaben wie «in 5 minutes», damit die berechnete Sprache länger gültig bleibt.
        """
        slots = self.slots(now - timedelta(minutes=PLAN_LATE_MIN))
        if not slots:
            return [("en", "There are no more talks in the schedule.")]
        # Läuft in den nächsten Stunden nichts, zum Beispiel nachts: der nächste Beginn
        near = [s for s in slots if s[0] <= now + timedelta(hours=PLAN_HOURS)] or slots[:1]
        raw, seen = [("en", "Upcoming talks")], set()
        for start, talks in near:
            when = f"At {self.clock(start)}"
            days = (start.date() - now.astimezone(start.tzinfo).date()).days
            if days:
                when = ("Tomorrow" if days == 1 else f"On {MONTHS[start.month - 1]} {start.day}") + f" at {self.clock(start)}"
            for room, title, language in talks:
                if room not in seen:
                    seen.add(room)
                    raw += [("en", f"{when}, in room {room}:" if when else f"In room {room}:"),
                            *title_parts(title, language)]
                    when = None
        return self.spoken(raw)


class Player:
    """Es läuft immer höchstens ein aplay-Prozess."""

    def __init__(self, device):
        self.device = device
        self.proc = None
        self.kind = None
        self.ended = None   # wann zuletzt etwas zu Ende war (time.monotonic)
        self.watchers = set()

    def watch(self, proc):
        async def wait():
            await proc.wait()
            self.ended = time.monotonic()
        task = asyncio.ensure_future(wait())
        self.watchers.add(task)
        task.add_done_callback(self.watchers.discard)

    @property
    def busy(self):
        return self.proc is not None and self.proc.returncode is None

    async def stop(self):
        proc, self.proc, self.kind = self.proc, None, None
        if proc and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()

    async def play_files(self, paths, kind):
        await self.stop()
        self.proc = await asyncio.create_subprocess_exec(
            "aplay", "-q", "-D", self.device, *map(str, paths),
            stdin=asyncio.subprocess.DEVNULL)
        self.watch(self.proc)
        self.kind = kind
        return self.proc

    async def start_live(self, rate=RATE):
        await self.stop()
        self.proc = await asyncio.create_subprocess_exec(
            "aplay", "-q", "-D", self.device, "-t", "raw", "-f", "S16_LE",
            "-r", str(rate), "-c", "1", "--buffer-time=250000",
            stdin=asyncio.subprocess.PIPE)
        self.watch(self.proc)
        self.kind = "live"
        return self.proc


class Speech:
    """Text zu Sprache. Der Hilfsprozess hält eine Stimme geladen und macht einen Auftrag nach dem anderen."""

    def __init__(self, folder, out):
        self.python = folder / "venv/bin/python"
        self.worker = Path(__file__).resolve().with_name("tts_worker.py")
        self.voice_dir = folder / "voices"
        self.out = out
        self.proc = None
        self.lock = asyncio.Lock()
        self.last = None  # [[Stimme, Text], ...] der Datei in self.out

    def installed(self):
        if not self.python.exists() or not self.worker.is_file():
            return []
        return sorted(p.stem for p in self.voice_dir.glob("*.onnx") if p.with_name(p.name + ".json").is_file())

    def voices(self):
        """Stimmen, die man für Textansagen wählen kann."""
        return [v for v in self.installed() if v != ENGLISH_VOICE]

    async def start(self):
        if self.proc is None or self.proc.returncode is not None:
            self.proc = await asyncio.create_subprocess_exec(
                str(self.python), str(self.worker), str(self.voice_dir),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)

    async def stop(self):
        proc, self.proc = self.proc, None
        if proc and proc.returncode is None:
            proc.kill()
            await proc.wait()

    async def _ask(self, job):
        await self.start()
        self.proc.stdin.write((json.dumps(job) + "\n").encode())
        await self.proc.stdin.drain()
        line = await self.proc.stdout.readline()
        if not line:
            raise RuntimeError("Die Sprachausgabe wurde unerwartet beendet")
        return json.loads(line)

    async def wav(self, voice, text):
        return await self.wav_parts([[voice, text]])

    async def wav_parts(self, parts):
        """Spricht mehrere Teile mit eigener Stimme nacheinander: [[Stimme, Text], ...]."""
        async with self.lock:
            if self.last != parts or not self.out.is_file():
                self.last = None
                try:
                    answer = await asyncio.wait_for(
                        self._ask({"parts": parts, "out": str(self.out)}), TTS_TIMEOUT)
                except asyncio.TimeoutError:
                    await self.stop()
                    raise RuntimeError("Die Sprachausgabe hat zu lange gebraucht") from None
                except BaseException:
                    # Auch bei abgebrochener Anfrage: sonst passt die nächste Antwort nicht zum Auftrag
                    await self.stop()
                    raise
                if not answer["ok"]:
                    raise RuntimeError(answer["error"])
                self.last = parts
            return self.out.read_bytes()


class BadAudio(Exception):
    """Die hochgeladene Datei wird nicht angenommen. Der Text ist die Meldung für den Benutzer."""


def clean_wav(data, max_seconds=MAX_CLIP_S):
    """Prüft eine fremde WAV-Datei und baut sie neu auf. Wirft BadAudio, wenn etwas nicht passt.

    Aus der Datei stammen nur Abtastrate, Kanalzahl und Ton, alles geprüft. Der Kopf wird selbst
    geschrieben, damit aplay nie Bytes aus einem fremden Kopf auswertet. Metadaten fallen weg.
    """
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise BadAudio("Nur WAV-Dateien werden unterstützt")
    view = memoryview(data)
    fmt = None
    pos = 12
    while pos + 8 <= len(data):
        kind, size = struct.unpack_from("<4sI", data, pos)
        # Gestreamte Dateien nennen eine zu grosse Länge: dann zählt, was wirklich da ist
        body = view[pos + 8:pos + 8 + size]
        if kind == b"fmt " and fmt is None:
            fmt = bytes(body[:40])
        elif kind == b"data":
            break
        pos += 8 + size + size % 2
    else:
        raise BadAudio("Die WAV-Datei ist beschädigt")
    if fmt is None or len(fmt) < 16:
        raise BadAudio("Die WAV-Datei ist beschädigt")
    tag, channels, rate, _, _, bits = struct.unpack_from("<HHIIHH", fmt)
    pcm = tag == 1 or (tag == 0xFFFE and fmt[24:40] == WAV_PCM_GUID)
    if not pcm or bits != 16 or channels not in (1, 2) or rate not in WAV_RATES:
        raise BadAudio("Nur WAV mit 16 Bit, Mono oder Stereo und 8 bis 48 kHz wird unterstützt")
    block = channels * 2
    body = body[:len(body) - len(body) % block]
    if not body:
        raise BadAudio("Die WAV-Datei enthält keinen Ton")
    if len(body) > max_seconds * rate * block:
        raise BadAudio(f"Die Aufnahme ist zu lang, höchstens {max_seconds} Sekunden")
    head = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(body), b"WAVE", b"fmt ", 16,
                       1, channels, rate, rate * block, block, 16, b"data", len(body))
    return head + body


def err(status, message):
    return web.json_response({"ok": False, "error": message}, status=status)


def make_app(cfg):
    player = Player(cfg.device)
    clips = Path(cfg.clips)
    clips.mkdir(parents=True, exist_ok=True)
    state = {"talking": False, "volume": None, "request": 0,
             "by_guest": False,    # was gerade läuft, hat ein Gast gestartet
             "preparing": 0,       # Textansagen, die gerade berechnet werden
             "guest_saving": False, "guest_saved": None,  # speichert gerade / zuletzt (time.monotonic)
             "guest_speak": None,  # Nummer der Gast-Textansage in Berechnung
             "guest_ws": None}     # Live-Verbindung eines Gasts
    state_file = Path(cfg.state)
    guest = Guest(state_file.with_name("guest.json"))
    button = Button(state_file.with_name("button.json"))
    pressed = {"sound": None}  # was der Pushbutton zuletzt gestartet hat
    presses = telefon.Journal()  # jeder Druck auf den Pushbutton, auch abgelehnte
    phone_settings = PhoneSettings(state_file.with_name("phone.json"))
    oncall = {"live": False}  # spricht der Anrufer gerade am Horn, oder ist er im Menü?
    guide = {"key": None, "sound": None}  # die Anleitung fürs Telefon, fertig umgerechnet
    last_call = {}  # wer zuletzt angerufen hat, nur im Speicher
    message_file = state_file.with_name("message.wav")
    speech_file = state_file.with_name("speech.wav")
    fahrplan = Fahrplan(state_file.with_name("fahrplan.json"), cfg.fahrplan)
    fahrplan_file = state_file.with_name("vortrag.wav")
    button_file = state_file.with_name("knopf.wav")
    plan = {"key": None, "wav": None, "until": None}  # vorbereiteter Fahrplan für den Pushbutton
    speech = Speech(Path(cfg.tts), state_file.with_name("tts.wav"))
    token = cfg.token.encode()

    def new_request():
        """Jede neue Bedienung verwirft eine Textansage, die noch berechnet wird."""
        state["request"] += 1
        return state["request"]

    def is_guest(request):
        return request.get("role") == "guest"

    def guest_wait(request):
        """Darf ein Gast jetzt etwas auslösen? Liefert None oder (Status, Meldung)."""
        if not is_guest(request):
            return None
        # Erneut prüfen: die Freigabe kann während des Hochladens entzogen worden sein
        if not guest.data["enabled"] or not guest.may(GUEST_PATHS[request.path]):
            return 403, "Das ist für Gäste gerade nicht freigegeben"
        if state["talking"] or player.busy or state["preparing"]:
            return 409, "Es läuft gerade etwas, bitte kurz warten"
        if player.ended is not None:
            left = guest.data["cooldown"] - (time.monotonic() - player.ended)
            if left > 0:
                return 429, f"Kurze Pause: in {int(left) + 1} Sekunden geht es weiter"
        guest.uses += 1
        return None

    async def guest_off():
        """Bricht ab, was Gäste gerade tun."""
        if state["guest_speak"] is not None and state["guest_speak"] == state["request"]:
            new_request()
        ws = state["guest_ws"]
        if ws is not None:
            await ws.close(code=4403, message="Der Gäste-Zugang wurde geändert".encode())
        if state["by_guest"] and player.busy:
            await player.stop()

    def list_clips():
        # Älteste zuerst: Neues kommt ans Ende, die Zifferntasten in der Regie bleiben gleich.
        found = [p for p in clips.glob("*.wav") if CLIP_NAME.match(p.stem)]
        return [p.stem for p in sorted(found, key=lambda p: (p.stat().st_mtime_ns, p.stem))]

    CORS = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-Token",
        "Access-Control-Allow-Private-Network": "true",
    }

    def note_press(request, status, result):
        """Fürs Protokoll im Menü «Pushbutton»: Was kam an, was wurde daraus?"""
        if request.get("role") == "admin":
            way = "Test in der App"
        else:
            way = request.headers.get("X-Forwarded-Proto", "").lower()
            way = way if way in ("http", "https") else "direkt"
        length = {"short": "Kurz", "long": "Lang"}.get(request.query.get("press", "short"), "Druck")
        text = f"{length} ({way}): " + (result if status == 200 else f"abgelehnt, {status}: {result}")
        presses.note(text, merge=status == 401)  # falsche Token können viele kommen, jeder echte Druck zählt einzeln
        if status not in (200, 401):  # falsche Token nicht, sonst könnten Fremde das Systemprotokoll füllen
            log.info("Pushbutton %s", text)

    async def press_logged(request):
        if request.query.get("press") == "status":  # für Animationen: nur nachsehen, nichts auslösen
            return web.json_response({"ok": True, "playing": now_playing()})
        resp = await press(request)
        answer = json.loads(resp.text)
        started = answer.get("playing")
        note_press(request, resp.status, answer.get("error") or
                   f"spielt {'den Fahrplan' if started == PLAN else started}"
                   + (" (Überraschung)" if request.get("surprised") else ""))
        return resp

    @web.middleware
    async def cors_and_auth(request, handler):
        resp = await checked(request, handler)
        if request.path == "/button" and request.get("denied") and request.query.get("press") != "status":
            note_press(request, resp.status, request["denied"])
        return resp

    async def checked(request, handler):
        if request.method == "OPTIONS":
            return web.Response(headers=CORS)
        if request.path == "/app" or request.path.startswith("/app/"):
            return await handler(request)
        given = (request.query.get("token") or request.headers.get("X-Token", "")).encode()
        # Adresse im Browser eingetippt: zur App. Relativ, damit es auch hinter einem Proxy stimmt.
        if request.path == "/" and not given and "text/html" in request.headers.get("Accept", ""):
            return web.Response(status=302, headers={"Location": "app/"})
        denied = None
        # Caddy meldet, wie die Anfrage ankam. Unverschlüsselt gilt nur das Token des Pushbuttons.
        if request.headers.get("X-Forwarded-Proto", "").lower() == "http":
            if request.path != "/button" or not button.matches(given):
                denied = err(401, "Token falsch oder fehlt")
            elif not button.data["http"]:
                denied = err(403, "Unverschlüsselte Aufrufe sind für den Pushbutton ausgeschaltet")
            if denied is not None:
                request["denied"] = json.loads(denied.text)["error"]
                denied.headers.update(CORS)
                return denied
        if not token or hmac.compare_digest(given, token):
            request["role"] = "admin"
        elif guest.matches(given):
            request["role"] = "guest"
            need = GUEST_PATHS.get(request.path, "")
            if not guest.data["enabled"]:
                denied = err(401, "Der Gäste-Zugang ist gerade gesperrt")
            elif need == "" or (need and not guest.may(need)):
                denied = err(403, "Das ist für Gäste nicht freigegeben")
            elif request.can_read_body and (request.content_length is None or request.content_length > GUEST_BODY):
                denied = err(413, "Das ist für Gäste zu lang")
        elif button.matches(given):
            request["role"] = "button"
            if request.path != "/button":
                denied = err(403, "Dieses Token kann nur den Pushbutton auslösen")
            elif not button.data["enabled"]:
                denied = err(403, "Der Pushbutton ist ausgeschaltet")
        else:
            denied = err(401, "Token falsch oder fehlt")
        if denied is not None:
            request["denied"] = json.loads(denied.text)["error"]
            denied.headers.update(CORS)
            return denied
        resp = await handler(request)
        if not isinstance(resp, web.WebSocketResponse):
            resp.headers.update(CORS)
        return resp

    async def app_redirect(request):
        return web.Response(status=302, headers={"Location": "app/"})

    async def app_file(request):
        name = request.match_info["name"] or "index.html"
        path = Path(cfg.app) / name
        if name not in APP_FILES or not path.is_file():
            return err(404, "Nicht gefunden")
        return web.Response(body=path.read_bytes(), content_type=APP_FILES[name],
                            headers=APP_HEADERS)

    def now_playing():
        """Name des Tons, der gerade läuft, oder None. Was kein Ton der Bibliothek ist, beginnt mit @."""
        if state["talking"]:
            return "@live"
        if not player.busy:
            return None
        if player.kind == "button":
            return pressed["sound"]
        return player.kind[5:] if player.kind.startswith("clip:") else f"@{player.kind}"

    async def status(request):
        visitor = is_guest(request)
        return web.json_response({
            "role": "guest" if visitor else "admin",
            "can": {k: not visitor or guest.may(k) for k in ("play", "speak", "save", "voice")},
            "ok": True,
            "name": cfg.name,
            "talking": state["talking"],
            "playing": player.kind if player.busy else None,
            "sound": now_playing(),
            "phone": None if visitor or not phone_settings.data["enabled"] else {
                "volume": phone_settings.data["volume"], "online": phone.online, "calling": phone.call is not None, "last": last_call or None},
            "clips": list_clips(),
            "chime": cfg.chime or None,
            "library": True,  # Clips abrufen und umbenennen wird unterstützt
            "message": True,  # Sprachnachrichten werden unterstützt
            "tts": speech.voices() if not visitor or guest.data["speak"] else [],  # Stimmen für Textansagen, leer = nicht installiert
            "volume": None if visitor else state["volume"],  # 0-100, None = nicht regelbar
        })

    async def get_clips(request):
        return web.json_response({"ok": True, "clips": list_clips()})

    async def play(request):
        name = request.query.get("clip", "")
        if not CLIP_NAME.match(name):
            return err(400, "Ungültiger Clip-Name")
        path = clips / f"{name}.wav"
        if not path.is_file():
            return err(404, f"Clip '{name}' nicht gefunden")
        if state["talking"]:
            return err(409, "Es wird gerade live gesprochen")
        if wait := guest_wait(request):
            return err(*wait)
        new_request()
        state["by_guest"] = is_guest(request)
        await player.play_files([path], f"clip:{name}")
        log.info("Clip %s%s", name, " (Gast)" if is_guest(request) else "")
        return web.json_response({"ok": True, "playing": name})

    async def press(request):
        """Pushbutton gedrückt. Die Anfrage sagt nur, ob kurz oder lang, die Töne stehen fest."""
        length = request.query.get("press", "short")
        if length not in ("short", "long"):
            return err(400, "press muss short, long oder status sein")
        name = button.data["long" if length == "long" else "clip"]
        surprise = button.data["surprise"] if length == "short" else None
        surprised = bool(surprise) and button.left <= 0 and (clips / f"{surprise}.wav").is_file()
        if surprised:
            name = surprise
        path = clips / f"{name}.wav"
        if name == PLAN:
            if not plan_ready():
                return err(503, "Der Fahrplan wird gerade vorbereitet, bitte kurz warten")
        elif not name or not path.is_file():
            return err(404, f"Für {'langes' if length == 'long' else 'kurzes'} Drücken ist kein Ton gewählt")
        if not horn_free():
            return err(409, "Es läuft gerade etwas, bitte kurz warten")
        if player.kind == "button" and player.ended is not None:  # der letzte Ton kam vom Pushbutton
            left = button.data["cooldown"] - (time.monotonic() - player.ended)
            if left > 0:
                return err(429, f"Kurze Pause: in {int(left) + 1} Sekunden geht es weiter")
        new_request()
        pressed["sound"] = name
        state["by_guest"] = False
        state["preparing"] += 1  # ein prellender Taster darf nicht zweimal auslösen
        try:
            if name == PLAN:
                await play_once(button_file, plan["wav"], "button")
            else:
                await player.play_files([path], "button")
        finally:
            state["preparing"] -= 1
        button.uses += 1
        if surprised:  # erst jetzt: ein abgelehnter Druck soll die Überraschung nicht verbrauchen
            button.shuffle()
        elif surprise:
            button.left -= 1
        request["surprised"] = surprised
        log.info("Pushbutton %s: %s", "lang" if length == "long" else "kurz", name)
        return web.json_response({"ok": True, "playing": name})

    def button_info():
        text = None
        if fahrplan.loaded:
            text = " ".join(t for _, t in fahrplan.overview(datetime.now(timezone.utc)))
        return web.json_response({"ok": True, **button.data, "uses": button.uses, "clips": list_clips(),
                                  "plan": PLAN if speech.voices() else None, "plan_text": text,
                                  "plan_ready": plan_ready(), "plan_error": fahrplan.error,
                                  "events": list(presses)})

    def plan_ready():
        """Liegt ein vorgelesener Fahrplan bereit? Ein etwas älterer gilt, bis der neue berechnet ist."""
        return plan["wav"] is not None and datetime.now(timezone.utc) < plan["until"]

    async def button_loop():
        """Berechnet den Fahrplan für den Pushbutton im Voraus: Auf dem Pi dauert das bis zu einer Minute."""
        while True:
            await asyncio.sleep(1)
            if not button.reads_plan() or not fahrplan.loaded:
                continue
            try:
                now = datetime.now(timezone.utc)
                key = voiced(fahrplan.overview(now))
                if key != plan["key"]:
                    wav = await speech.wav_parts(key)
                    plan.update(key=key, wav=wav)
                plan["until"] = now + timedelta(minutes=5)
            except Exception as e:  # später noch einmal versuchen
                log.warning("Fahrplan für den Pushbutton: %r", e)
                await asyncio.sleep(FAHRPLAN_RETRY_S)

    async def button_get(request):
        return button_info()

    async def button_set(request):
        try:
            new = dict(await request.json())
            clip = new.get("clip", button.data["clip"])
            known = list_clips()
            if new.get("surprise") not in [None, *known]:
                return err(400, "Diesen Ton gibt es in der Bibliothek nicht")
            if PLAN in (clip, new.get("long")):
                if not speech.voices():
                    return err(501, "Die Sprachausgabe ist auf diesem Pi nicht installiert")
                known.append(PLAN)
            if ("clip" in new or new.get("enabled")) and clip not in known or new.get("long") not in [None, *known]:
                return err(400, "Bitte zuerst einen Ton aus der Bibliothek wählen")
            button.change(new)
        except (ValueError, TypeError) as e:
            return err(400, str(e) or "Ungültige Anfrage")
        log.info("Pushbutton: %s", {k: v for k, v in button.data.items() if k != "token"})
        return button_info()

    async def button_new(request):
        button.renew()
        log.info("Pushbutton: neues Token")
        return button_info()

    def phone_live_start():
        """Belegt das Horn für den Anrufer. Wie in der App unterbricht Live-Sprache laufende Töne."""
        if state["talking"]:
            return False
        state["talking"] = oncall["live"] = True
        new_request()
        state["by_guest"] = False
        return True

    def phone_accept(number, name):
        """Hebt nur ab, wenn niemand spricht. Im Menü stört ein Anruf nicht, das Horn bleibt frei."""
        oncall["live"] = False
        return phone_settings.data["menu"] or phone_live_start()

    async def phone_call(call):
        last_call.clear()
        last_call.update(number=call.number, name=call.name, time=time.time(), seconds=None)
        log.info("Anruf von %s", call.number)
        try:
            if oncall["live"] or await phone_menu(call):
                await phone_live(call)
        finally:
            call.finish("beendet")
            if oncall["live"]:
                state["talking"] = oncall["live"] = False
            last_call["seconds"] = round(time.monotonic() - call.started)
            log.info("Anruf von %s beendet: %s", call.number, call.reason)

    async def phone_menu(call):
        """Die Anleitung hört nur der Anrufer, der gewählte Ton läuft am Horn. True: er will live sprechen."""
        timer = asyncio.get_running_loop().call_later(phone_settings.data["limit"], call.finish, "Zeit abgelaufen")
        own = last = None  # der Ton, den dieser Anruf gestartet hat, und der letzte zufällige
        call.open_menu()
        call.play(guide["sound"] or telefon.BEEP)
        call.note("Menü: Der Anrufer hört " + ("die Anleitung" if guide["sound"] else "nur einen Piepton, die Anleitung ist noch nicht bereit"))
        try:
            while True:
                digit = await call.digit(MENU_PAUSE_S)
                if call.over.is_set():
                    return False
                running = own is not None and own.returncode is None
                if digit is None:
                    if guide["sound"] and not call.tones and not running:
                        call.play(guide["sound"])
                    continue
                if digit in "*#":
                    call.play(guide["sound"] or telefon.BEEP)
                    continue
                name = phone_settings.data["keys"].get(digit)
                if name == LIVE:
                    if phone_live_start():
                        call.note(f"Taste {digit}: live sprechen")
                        return True
                    problem = "abgelehnt, es spricht schon jemand"
                else:
                    if name == RANDOM:
                        names = [n for n in list_clips() if n != phone_settings.data["guide"]]
                        name = last = secrets.choice([n for n in names if n != last] or names or [None])
                    path = clips / f"{name}.wav"
                    # Den eigenen Ton darf der Anrufer mit einer neuen Taste ablösen, andere nicht
                    if not name:
                        problem = "nicht belegt"
                    elif not path.is_file():
                        problem = f"Ton {name} fehlt in der Bibliothek"
                    elif not horn_free() and not (running and own is player.proc and not state["preparing"]):
                        problem = "abgelehnt, am Horn läuft gerade etwas"
                    else:
                        problem = None
                if problem:
                    call.play(telefon.DENIED)
                    call.note(f"Taste {digit}: {problem}")
                    continue
                new_request()
                state["by_guest"] = False
                state["preparing"] += 1
                try:
                    own = await player.play_files([path], f"clip:{name}")
                finally:
                    state["preparing"] -= 1
                call.play(telefon.BEEP)
                call.note(f"Taste {digit}: spielt {name}")
                log.info("Telefon Taste %s: %s", digit, name)
        finally:
            timer.cancel()

    async def phone_live(call):
        """Gong, Ton für den Anrufer, dann seine Sprache live über das Horn."""
        limit = phone_settings.data["limit"]
        live, timer = None, None
        call.voice.volume = phone_settings.gain()
        try:
            chime = clips / f"{cfg.chime}.wav" if cfg.chime and phone_settings.data["chime"] else None
            if chime and chime.is_file():
                await (await player.play_files([chime], "chime")).wait()
            else:
                await player.stop()
            if not call.over.is_set():
                timer = asyncio.get_running_loop().call_later(limit, call.finish, "Zeit abgelaufen")
                call.go()
                live = await player.start_live(telefon.RATE)
                async for pcm in call.frames():
                    live.stdin.write(pcm)
                    await live.stdin.drain()
        except (ConnectionResetError, BrokenPipeError) as e:
            log.warning("Wiedergabe abgebrochen: %s", e)
        finally:
            if timer:
                timer.cancel()
            if live and not live.stdin.is_closing():
                live.stdin.close()
                try:
                    await asyncio.wait_for(live.wait(), 5)
                except asyncio.TimeoutError:
                    pass

    async def guide_loop():
        """Hält die Anleitung fürs Telefon bereit: Sprechen und Umrechnen dauern auf dem Pi ein paar Sekunden."""
        while True:
            await asyncio.sleep(1)
            d = phone_settings.data
            if not (d["enabled"] and d["menu"]):
                continue
            try:
                if d["guide"]:
                    path = clips / f"{d['guide']}.wav"
                    key = d["guide"], path.stat().st_mtime_ns
                else:
                    key = voiced([("en", phone_settings.guide_text())])
                if key == guide["key"]:
                    continue
                guide["sound"] = None  # lieber keine Anleitung als eine falsche
                if d["guide"]:
                    wav = path.read_bytes()
                elif speech.installed():
                    wav = await speech.wav_parts(key)
                else:
                    guide["key"] = key
                    continue
                guide["sound"] = await asyncio.to_thread(telefon.guide_audio, clean_wav(wav))
                guide["key"] = key
            except Exception as e:  # später noch einmal versuchen
                guide["key"] = None
                log.warning("Anleitung fürs Telefon: %r", e)
                await asyncio.sleep(10)

    phone = telefon.Phone(phone_settings.login, phone_accept, phone_call)

    def phone_info():
        d = phone_settings.data
        return web.json_response({"ok": True, **{k: v for k, v in d.items() if k != "password"},
                                  "password_set": bool(d["password"]), "online": phone.online, "error": phone.error,
                                  "calling": phone.call is not None, "last": last_call or None,
                                  "clips": list_clips(), "speech": bool(speech.installed()),
                                  "guide_text": phone_settings.guide_text(), "guide_ready": guide["sound"] is not None,
                                  "events": list(phone.events)})

    async def phone_get(request):
        return phone_info()

    async def phone_set(request):
        before = phone_settings.login()
        try:
            new = dict(await request.json())
            old, known = phone_settings.data, [None, LIVE, RANDOM, *list_clips()]
            keys = new["keys"] if isinstance(new.get("keys"), dict) else {}
            if new.get("guide") not in known and new["guide"] != old["guide"] or any(
                    v not in known and v != old["keys"].get(k) for k, v in keys.items()):
                return err(400, "Diesen Ton gibt es in der Bibliothek nicht")
            phone_settings.change(new)
        except (ValueError, TypeError) as e:
            return err(400, str(e) or "Ungültige Anfrage")
        if phone_settings.login() != before or "password" in new:
            phone.reload()
        if phone.call:
            phone.call.voice.volume = phone_settings.gain()  # wirkt sofort, auch mitten im Anruf
        log.info("Telefon: %s", {k: v for k, v in phone_settings.data.items() if k != "password"})
        return phone_info()

    async def phone_hangup(request):
        if phone.call:
            phone.call.hangup()
        return phone_info()

    async def start_phone(app):
        app["phone"] = asyncio.ensure_future(phone.run())
        app["guide"] = asyncio.ensure_future(guide_loop())

    async def stop_phone(app):
        app["phone"].cancel()
        app["guide"].cancel()
        await asyncio.gather(app["phone"], app["guide"], return_exceptions=True)

    async def stop(request):
        if phone.call and not is_guest(request) and (oncall["live"] or not state["talking"]):
            phone.call.hangup()
            if oncall["live"]:
                return web.json_response({"ok": True})
        if state["guest_ws"] is not None and not is_guest(request):
            await guest_off()  # der Admin darf auch einen sprechenden Gast stoppen
            return web.json_response({"ok": True})
        if state["talking"]:
            return err(409, "Es wird gerade live gesprochen")
        if is_guest(request) and not (state["by_guest"] and player.busy):
            return err(403, "Gäste können nur Töne von Gästen stoppen")
        new_request()
        await player.stop()
        return web.json_response({"ok": True})

    async def message(request):
        try:
            data = clean_wav(await request.read(), GUEST_MESSAGE_S if is_guest(request) else MAX_CLIP_S)
        except BadAudio as e:
            return err(415, str(e))
        if state["talking"]:
            return err(409, "Es wird gerade live gesprochen")
        if wait := guest_wait(request):
            return err(*wait)
        new_request()
        state["by_guest"] = is_guest(request)
        await play_once(message_file, data, "message")
        log.info("Sprachnachricht (%d Bytes)", len(data))
        return web.json_response({"ok": True})

    async def play_once(path, data, kind, with_chime=True):
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
        chime = clips / f"{cfg.chime}.wav" if with_chime and cfg.chime else None
        paths = [chime] if chime and chime.is_file() else []
        await player.play_files(paths + [path], kind)

    async def text_to_wav(request):
        """Liefert (Parameter, WAV) oder (None, Fehlerantwort)."""
        args = dict(request.query)
        if request.method == "POST" and await request.read():
            try:
                body = await request.json()
                args.update({k: str(v) for k, v in body.items()})
            except (ValueError, AttributeError):
                return None, err(400, "Ungültige Anfrage, erwartet wird JSON")
        voices = speech.voices()
        if not voices:
            return None, err(501, "Die Sprachausgabe ist auf diesem Pi nicht installiert")
        voice = args.get("voice") or voices[0]
        if voice not in voices:
            return None, err(400, f"Unbekannte Stimme, möglich: {', '.join(voices)}")
        text = spoken_text(args.get("text", ""))
        if not any(c.isalnum() for c in text):
            return None, err(400, "Bitte einen Text eingeben")
        if len(text) > MAX_TEXT + 20:  # Reserve für die ergänzten Punkte
            return None, err(413, f"Der Text ist zu lang (höchstens {MAX_TEXT} Zeichen)")
        try:
            return args, await speech.wav(voice, text)
        except (RuntimeError, OSError, ValueError) as e:
            log.warning("Sprachausgabe: %s", e)
            return None, err(500, f"Sprachausgabe fehlgeschlagen: {e}")

    async def tts(request):
        args, result = await text_to_wav(request)
        if args is None:
            return result
        return web.Response(body=result, content_type="audio/wav", headers={"Cache-Control": "no-store"})

    async def speak(request):
        if state["talking"]:
            return err(409, "Es wird gerade live gesprochen")
        await request.read()  # zuerst ganz empfangen, damit eine langsame Verbindung niemanden blockiert
        if wait := guest_wait(request):
            return err(*wait)
        mine = new_request()
        if is_guest(request):
            state["guest_speak"] = mine
        state["preparing"] += 1
        try:
            args, result = await text_to_wav(request)
        finally:
            state["preparing"] -= 1
        if args is None:
            return result
        # Während der Berechnung kann jemand anders gesprochen, gestoppt oder etwas abgespielt haben
        if state["talking"] or state["request"] != mine:
            return err(409, "Abgebrochen, weil inzwischen etwas anderes gestartet oder gestoppt wurde")
        state["by_guest"] = is_guest(request)
        chime = args.get("chime", "1").lower() not in ("0", "false", "no", "nein", "")
        await play_once(speech_file, result, "speech", chime)
        log.info("Textansage (%d Zeichen, Gong: %s)", len(args["text"]), "ja" if chime else "nein")
        return web.json_response({"ok": True})

    async def speak_save(request):
        """Speichert eine Textansage als neuen Clip. Ersetzt nie etwas, auch nicht für den Admin."""
        await request.read()
        if state["guest_saving"]:
            return err(409, "Es wird gerade eine andere Ansage gespeichert, bitte kurz warten")
        if state["guest_saved"] is not None:
            left = GUEST_SAVE_PAUSE_S - (time.monotonic() - state["guest_saved"])
            if left > 0:
                return err(429, f"Kurze Pause: in {int(left) + 1} Sekunden kann wieder gespeichert werden")
        try:
            name = GUEST_CLIP_PREFIX + str((await request.json())["name"])
        except (ValueError, KeyError, TypeError):
            return err(400, "Ungültige Anfrage, erwartet wird JSON mit text und name")
        if not CLIP_NAME.match(name) or name == GUEST_CLIP_PREFIX:
            return err(400, f"Ungültiger Name: nur A-Z, a-z, 0-9, _ und -, max. {40 - len(GUEST_CLIP_PREFIX)} Zeichen")

        def problem():
            known = list_clips()
            if name in known:
                return err(409, "Diesen Namen gibt es schon, bitte einen anderen wählen")
            if sum(c.startswith(GUEST_CLIP_PREFIX) for c in known) >= GUEST_CLIPS:
                return err(409, f"Es sind schon {GUEST_CLIPS} Gast-Ansagen gespeichert, mehr geht gerade nicht")
            return None

        if denied := problem():
            return denied
        state["guest_saving"] = True
        try:
            args, result = await text_to_wav(request)
        finally:
            state["guest_saving"] = False
        if args is None:
            return result
        # Während der Berechnung kann sich alles geändert haben, auch die Freigabe oder das Token
        if is_guest(request):
            given = (request.query.get("token") or request.headers.get("X-Token", "")).encode()
            if not guest.matches(given) or not guest.data["enabled"] or not guest.may("save"):
                return err(403, "Das ist für Gäste gerade nicht freigegeben")
        if denied := problem() or store_clip(name, result):
            return denied
        state["guest_saved"] = time.monotonic()
        log.info("Textansage gespeichert: %s%s", name, " (Gast)" if is_guest(request) else "")
        return web.json_response({"ok": True, "name": name, "clips": list_clips()})

    def horn_free():
        return not (state["talking"] or player.busy or state["preparing"])

    def voiced(parts):
        """[(Sprache, Text), ...] zu [[Stimme, Text], ...]. Fehlt eine Stimme, spricht die andere alles."""
        german, english = GERMAN_VOICE, ENGLISH_VOICE
        installed = speech.installed()
        if english not in installed:
            english = german
        elif german not in installed:
            german = english
        return [[english if language == "en" else german, text] for language, text in parts]

    async def announce(start, talks, now=None):
        """Sagt Vorträge an, sobald das Horn frei ist. False, wenn es dafür zu spät wurde."""
        async def prepared(minutes):
            return minutes, await speech.wav_parts(voiced(Fahrplan.announcement(start, talks, minutes)))

        due = start - timedelta(minutes=FAHRPLAN_LEAD_MIN)
        latest = due + timedelta(minutes=FAHRPLAN_LATE_MIN)
        ready = None
        while True:
            current = datetime.now(timezone.utc)
            if not now and (current > latest or not fahrplan.data["enabled"]):
                return False
            left = FAHRPLAN_LEAD_MIN if now else max(1, round((start - max(current, due)).total_seconds() / 60))
            if ready is None or ready[0] != left:
                ready = await prepared(left)
                continue  # die Berechnung kann gedauert haben: Uhrzeit und Horn neu prüfen
            if (now or current >= due) and horn_free():
                break
            if now:
                return False
            await asyncio.sleep(0.5)
        new_request()
        state["by_guest"] = False
        await play_once(fahrplan_file, ready[1], "vortrag")
        log.info("Vortragsansage %s, %d Vorträge", start.strftime("%H:%M"), len(talks))
        return True

    async def fahrplan_loop():
        done = set()  # (Beginn, Säle und Titel): ein verschobener Vortrag wird neu angesagt
        next_fetch = 0
        while True:
            await asyncio.sleep(1)
            if not fahrplan.data["enabled"] and not button.reads_plan():
                continue
            try:
                if time.monotonic() >= next_fetch:
                    ok = await fahrplan.fetch()
                    next_fetch = time.monotonic() + (FAHRPLAN_FETCH_S if ok else FAHRPLAN_RETRY_S)
                if not fahrplan.data["enabled"]:
                    continue
                now = datetime.now(timezone.utc)
                lead = timedelta(minutes=FAHRPLAN_LEAD_MIN)
                done = {key for key in done if key[0] > now}
                for start, talks in fahrplan.slots(now + lead - timedelta(minutes=FAHRPLAN_LATE_MIN)):
                    if start - lead - timedelta(seconds=FAHRPLAN_PREPARE_S) > now:
                        break
                    talks = [t for t in talks if (start, t) not in done]
                    if talks:
                        done.update((start, t) for t in talks)
                        if not await announce(start, talks):
                            log.info("Vortragsansage %s ausgelassen", start.strftime("%H:%M"))
                        break
            except Exception as e:  # eine Panne darf die nächsten Ansagen nicht verhindern
                log.warning("Vortragsansage: %r", e)

    def fahrplan_info():
        now = datetime.now(timezone.utc)
        upcoming = fahrplan.slots(now + timedelta(minutes=FAHRPLAN_LEAD_MIN))[:3]
        return web.json_response({
            "ok": True, **fahrplan.data, "rooms": fahrplan.rooms, "error": fahrplan.error,
            "loaded": fahrplan.loaded, "minutes": FAHRPLAN_LEAD_MIN,
            "next": [{"at": (start - timedelta(minutes=FAHRPLAN_LEAD_MIN)).strftime("%H:%M"),
                      "day": (start - timedelta(minutes=FAHRPLAN_LEAD_MIN)).strftime("%d.%m."),
                      "text": " ".join(t for _, t in Fahrplan.announcement(start, talks, FAHRPLAN_LEAD_MIN))} for start, talks in upcoming]})

    async def fahrplan_get(request):
        if fahrplan.loaded is None or time.time() - fahrplan.loaded > FAHRPLAN_FETCH_S:
            await fahrplan.fetch()
        return fahrplan_info()

    async def fahrplan_set(request):
        try:
            new = dict(await request.json())
            if new.get("enabled") and not speech.voices():
                return err(501, "Die Sprachausgabe ist auf diesem Pi nicht installiert")
            fahrplan.change(new)
        except (ValueError, TypeError) as e:
            return err(400, str(e) or "Ungültige Anfrage")
        log.info("Fahrplan: %s", fahrplan.data)
        return fahrplan_info()

    async def fahrplan_test(request):
        upcoming = fahrplan.slots(datetime.now(timezone.utc))
        if not upcoming:
            return err(404, "Im Fahrplan steht kein weiterer Vortrag in den gewählten Sälen")
        if not horn_free():
            return err(409, "Es läuft gerade etwas, bitte kurz warten")
        try:
            if not await announce(*upcoming[0], now=True):
                return err(409, "Es läuft gerade etwas, bitte kurz warten")
        except (RuntimeError, OSError, ValueError) as e:
            return err(500, f"Sprachausgabe fehlgeschlagen: {e}")
        return web.json_response({"ok": True})

    async def start_fahrplan(app):
        app["fahrplan"] = asyncio.gather(fahrplan_loop(), button_loop())

    async def stop_fahrplan(app):
        app["fahrplan"].cancel()
        await asyncio.gather(app["fahrplan"], return_exceptions=True)

    async def start_speech(_app):
        if speech.voices():
            await speech.start()  # Stimmen vorab laden, damit die erste Ansage nicht wartet

    async def stop_speech(_app):
        await speech.stop()

    def store_clip(name, data):
        """Schreibt einen Clip in die Bibliothek. Liefert None oder eine Fehlerantwort."""
        path = clips / f"{name}.wav"
        if not path.is_file() and len(list_clips()) >= MAX_CLIPS:
            return err(409, f"Es sind schon {MAX_CLIPS} Töne gespeichert, bitte zuerst einen löschen")
        if shutil.disk_usage(clips).free < MIN_FREE_BYTES + len(data):
            return err(507, "Auf dem Pi ist zu wenig Speicher frei")
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        if path.is_file():  # Beim Ersetzen den Platz in der Reihenfolge behalten
            old = path.stat()
            os.utime(tmp, ns=(old.st_atime_ns, old.st_mtime_ns))
        tmp.replace(path)
        return None

    async def upload(request):
        name = request.match_info["name"]
        if not CLIP_NAME.match(name):
            return err(400, "Ungültiger Name: nur A-Z, a-z, 0-9, _ und -, max. 40 Zeichen")
        try:
            data = clean_wav(await request.read())
        except BadAudio as e:
            return err(415, str(e))
        if denied := store_clip(name, data):
            return denied
        log.info("Clip %s hochgeladen (%d Bytes)", name, len(data))
        return web.json_response({"ok": True, "clips": list_clips()})

    async def download(request):
        name = request.match_info["name"]
        path = clips / f"{name}.wav"
        if not CLIP_NAME.match(name) or not path.is_file():
            return err(404, "Clip nicht gefunden")
        return web.Response(body=path.read_bytes(), content_type="audio/wav",
                            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    async def rename(request):
        name, to = request.match_info["name"], request.query.get("to", "")
        if not CLIP_NAME.match(name) or not CLIP_NAME.match(to):
            return err(400, "Ungültiger Clip-Name")
        path, target = clips / f"{name}.wav", clips / f"{to}.wav"
        if not path.is_file():
            return err(404, "Clip nicht gefunden")
        if target.exists():
            return err(409, f"Der Name '{to}' ist schon vergeben")
        path.rename(target)
        button.replace_clip(name, to)
        phone_settings.replace_clip(name, to)
        return web.json_response({"ok": True, "clips": list_clips()})

    async def delete(request):
        name = request.match_info["name"]
        path = clips / f"{name}.wav"
        if not CLIP_NAME.match(name) or not path.is_file():
            return err(404, "Clip nicht gefunden")
        path.unlink()
        button.replace_clip(name, None)  # ein neuer Ton mit demselben Namen soll nicht von selbst gelten
        phone_settings.replace_clip(name, None)
        return web.json_response({"ok": True, "clips": list_clips()})

    async def set_mixer(value):
        """Setzt den Regler, gibt im Fehlerfall den Fehlertext zurück."""
        cmd = ["amixer", "-q", "-M"]  # -M: Prozentwerte wie in alsamixer
        if cfg.mixer_card:
            cmd += ["-c", cfg.mixer_card]
        cmd += ["--", "sset", cfg.mixer, value]
        proc = await asyncio.create_subprocess_exec(*cmd, stderr=asyncio.subprocess.PIPE)
        _, stderr = await proc.communicate()
        if proc.returncode:
            return stderr.decode(errors="replace").strip() or "amixer fehlgeschlagen"
        return None

    # Reglerstellung 0-100: 0 = stumm, 1-100 linear in dB von MIN_DB bis cfg.max_db
    def level_to_mixer(level):
        if level <= 0:
            return "0%"
        return f"{round(MIN_DB + (cfg.max_db - MIN_DB) * level / 100)}dB"

    def initial_level():
        try:
            return max(0, min(100, int(state_file.read_text())))
        except (OSError, ValueError):
            db = float(cfg.volume_db or -20)
            return max(1, min(100, round((db - MIN_DB) / (cfg.max_db - MIN_DB) * 100)))

    async def start_volume(_app):
        if not cfg.mixer:
            return
        level = initial_level()
        # Beim Booten ist die Soundkarte evtl. noch nicht bereit. Ohne gesetzte
        # Lautstärke nicht starten: das Horn wäre sonst auf voller Leistung.
        for _ in range(15):
            error = await set_mixer(level_to_mixer(level))
            if error is None:
                state["volume"] = level
                log.info("Startlautstärke %d %% (%s)", level, level_to_mixer(level))
                return
            await asyncio.sleep(1)
        raise RuntimeError(f"Lautstärke nicht setzbar, Soundkarte erkannt? {error}")

    async def volume(request):
        if not cfg.mixer:
            return err(501, "Kein Mixer konfiguriert (INTERCOM_MIXER)")
        try:
            level = int(request.query.get("level", ""))
        except ValueError:
            return err(400, "level muss eine Zahl 0-100 sein")
        level = max(0, min(100, level))
        error = await set_mixer(level_to_mixer(level))
        if error:
            return err(500, error)
        state["volume"] = level
        try:
            state_file.write_text(str(level))
        except OSError as e:
            log.warning("Lautstärke nicht gespeichert: %s", e)
        return web.json_response({"ok": True, "level": level})

    async def talk(request):
        ws = web.WebSocketResponse(heartbeat=10)
        await ws.prepare(request)
        if state["talking"]:
            await ws.close(code=4409, message=b"besetzt")
            return ws
        if wait := guest_wait(request):
            await ws.close(code=4000 + wait[0], message=wait[1].encode())
            return ws
        state["talking"] = True
        new_request()
        state["by_guest"] = is_guest(request)
        limit = None
        if is_guest(request):
            state["guest_ws"] = ws

            async def time_up():
                await asyncio.sleep(GUEST_TALK_S)
                await ws.close(code=4408, message=f"Gäste können {GUEST_TALK_S} Sekunden am Stück sprechen".encode())
            limit = asyncio.ensure_future(time_up())
        peer = request.remote
        log.info("Live-Sprache von %s", peer)
        live = None
        pending = []
        chime_done = None
        try:
            chime = clips / f"{cfg.chime}.wav" if cfg.chime else None
            if chime and chime.is_file():
                proc = await player.play_files([chime], "chime")
                chime_done = asyncio.ensure_future(proc.wait())
            else:
                await player.stop()

            async for msg in ws:
                if msg.type != WSMsgType.BINARY:
                    continue
                if live is None:
                    # Während der Gong läuft, wird die Sprache zwischengespeichert.
                    if chime_done and not chime_done.done():
                        pending.append(msg.data)
                        continue
                    live = await player.start_live()
                    for chunk in pending:
                        live.stdin.write(chunk)
                    pending.clear()
                live.stdin.write(msg.data)
                await live.stdin.drain()

            # Sprechtaste wurde noch während des Gongs losgelassen
            if live is None and pending:
                await chime_done
                live = await player.start_live()
                for chunk in pending:
                    live.stdin.write(chunk)
                await live.stdin.drain()
        except (ConnectionResetError, BrokenPipeError) as e:
            log.warning("Wiedergabe abgebrochen: %s", e)
        finally:
            if limit:
                limit.cancel()
                state["guest_ws"] = None
            if live and live.stdin and not live.stdin.is_closing():
                live.stdin.close()
                try:
                    # Restpuffer noch ausspielen lassen
                    await asyncio.wait_for(live.wait(), 5)
                except asyncio.TimeoutError:
                    pass
            if chime_done and not chime_done.done():
                chime_done.cancel()
            state["talking"] = False
            log.info("Live-Sprache beendet (%s)", peer)
        return ws

    def guest_info():
        return web.json_response({"ok": True, **guest.data, "uses": guest.uses})

    async def guest_get(request):
        return guest_info()

    async def guest_set(request):
        before = guest.data
        try:
            guest.change(dict(await request.json()))
        except (ValueError, TypeError) as e:
            return err(400, str(e) or "Ungültige Anfrage")
        if any(before[k] and not guest.data[k] for k in Guest.FLAGS if k != "save"):  # Speichern macht keinen Ton
            await guest_off()
        log.info("Gäste-Zugang: %s", {k: v for k, v in guest.data.items() if k != "token"})
        return guest_info()

    async def guest_new(request):
        guest.renew()
        await guest_off()
        log.info("Gäste-Zugang: neues Token")
        return guest_info()

    async def preflight(request):
        return web.Response(headers=CORS)

    app = web.Application(client_max_size=MAX_CLIP_BYTES, middlewares=[cors_and_auth])
    app.router.add_get("/", status)
    app.router.add_get("/app", app_redirect)
    app.router.add_get("/app/{name:.*}", app_file)
    app.router.add_get("/clips", get_clips)
    app.router.add_route("GET", "/play", play)
    app.router.add_route("POST", "/play", play)
    app.router.add_route("GET", "/stop", stop)
    app.router.add_route("POST", "/stop", stop)
    app.router.add_post("/message", message)
    app.router.add_route("GET", "/speak", speak)
    app.router.add_route("POST", "/speak", speak)
    app.router.add_post("/speak/save", speak_save)
    app.router.add_route("GET", "/tts", tts)
    app.router.add_route("POST", "/tts", tts)
    app.router.add_put("/clips/{name}", upload)
    app.router.add_post("/clips/{name}", upload)
    app.router.add_get("/clips/{name}", download)
    app.router.add_post("/clips/{name}/rename", rename)
    app.router.add_delete("/clips/{name}", delete)
    app.router.add_route("GET", "/volume", volume)
    app.router.add_route("POST", "/volume", volume)
    app.router.add_get("/talk", talk)
    app.router.add_get("/admin/guest", guest_get)
    app.router.add_post("/admin/guest", guest_set)
    app.router.add_post("/admin/guest/new", guest_new)
    app.router.add_route("GET", "/button", press_logged)
    app.router.add_route("POST", "/button", press_logged)
    app.router.add_get("/admin/button", button_get)
    app.router.add_post("/admin/button", button_set)
    app.router.add_post("/admin/button/new", button_new)
    app.router.add_get("/admin/phone", phone_get)
    app.router.add_post("/admin/phone", phone_set)
    app.router.add_post("/admin/phone/hangup", phone_hangup)
    app.router.add_get("/admin/fahrplan", fahrplan_get)
    app.router.add_post("/admin/fahrplan", fahrplan_set)
    app.router.add_post("/admin/fahrplan/test", fahrplan_test)
    app.router.add_route("OPTIONS", "/{tail:.*}", preflight)
    app.on_startup.append(start_volume)
    app.on_startup.append(start_speech)
    app.on_startup.append(start_fahrplan)
    app.on_startup.append(start_phone)
    app.on_shutdown.append(stop_phone)
    app.on_cleanup.append(stop_fahrplan)
    app.on_cleanup.append(stop_speech)
    app.on_shutdown.append(lambda _: player.stop())
    return app


def main():
    env = os.environ.get
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description="Intercom-Empfänger (Raspberry Pi)")
    ap.add_argument("--name", default=env("INTERCOM_NAME") or socket.gethostname(),
                    help="Anzeigename des Standorts")
    ap.add_argument("--host", default=env("INTERCOM_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(env("INTERCOM_PORT", "8080")))
    ap.add_argument("--device", default=env("INTERCOM_DEVICE", "default"),
                    help="ALSA-Gerät, z. B. plughw:CARD=Device,DEV=0 (siehe aplay -L)")
    ap.add_argument("--token", default=env("INTERCOM_TOKEN", ""),
                    help="Gemeinsames Passwort für alle Anfragen")
    ap.add_argument("--clips", default=env("INTERCOM_CLIPS", str(here / "clips")),
                    help="Ordner mit den WAV-Clips")
    ap.add_argument("--app", default=env("INTERCOM_APP", str(here / "app")),
                    help="Ordner mit der Bedien-App")
    ap.add_argument("--tts", default=env("INTERCOM_TTS", str(here / "tts")),
                    help="Ordner mit der Sprachausgabe (venv/ und voices/), darf fehlen")
    ap.add_argument("--fahrplan", default=env("INTERCOM_FAHRPLAN") or FAHRPLAN_URL,
                    help="Adresse des Fahrplans (schedule.json von pretalx)")
    ap.add_argument("--chime", default=env("INTERCOM_CHIME", "gong"),
                    help="Clip vor Live-Sprache (leer = kein Gong)")
    ap.add_argument("--mixer", default=env("INTERCOM_MIXER", ""),
                    help="ALSA-Mixer-Regler für /volume, z. B. PCM oder Speaker")
    ap.add_argument("--mixer-card", default=env("INTERCOM_MIXER_CARD", ""),
                    help="Soundkarte für den Mixer, z. B. Device oder 1")
    ap.add_argument("--volume-db", default=env("INTERCOM_VOLUME_DB", ""),
                    help="Erste Lautstärke in dB, bis der Regler benutzt wird (Standard -20)")
    ap.add_argument("--max-db", type=float, default=float(env("INTERCOM_MAX_DB") or 0),
                    help="Obergrenze in dB, entspricht Regler 100 %% (0 = volle Leistung)")
    ap.add_argument("--state", default=env("INTERCOM_STATE") or str(here / "volume"),
                    help="Datei, in der die Reglerstellung gespeichert wird")
    cfg = ap.parse_args()
    if not MIN_DB < cfg.max_db <= 0:
        ap.error(f"INTERCOM_MAX_DB muss zwischen {MIN_DB} und 0 liegen")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not cfg.token:
        log.warning("Kein Token gesetzt: jeder im Netz kann Töne abspielen.")
    log.info("Standort '%s' auf Port %d, Gerät %s", cfg.name, cfg.port, cfg.device)
    web.run_app(make_app(cfg), host=cfg.host, port=cfg.port, access_log=None, print=None)


if __name__ == "__main__":
    main()
