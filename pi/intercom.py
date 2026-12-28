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

Der Token aus der Konfiguration ist der Admin-Token und darf alles. Gäste haben einen
eigenen Token und dürfen nur, was im Admin-Bereich freigegeben ist.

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
from pathlib import Path

from aiohttp import WSMsgType, web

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
TTS_TIMEOUT = 120    # Sekunden, inklusive Laden der Stimmen beim ersten Mal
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

    FLAGS = ("enabled", "play", "speak", "save", "voice")

    def __init__(self, path):
        self.path = path
        self.uses = 0
        # Beim ersten Start gesperrt: Freigeben ist eine bewusste Entscheidung im Admin-Bereich
        self.data = {"token": secrets.token_urlsafe(12), "enabled": False,
                     "play": True, "speak": True, "save": False, "voice": False, "cooldown": 10}
        try:
            saved = json.loads(path.read_text())
            self.data.update({k: v for k, v in saved.items() if k in self.data})
        except FileNotFoundError:
            self.save()
        except (OSError, ValueError, AttributeError) as e:
            log.warning("Gäste-Zugang nicht lesbar, bleibt gesperrt: %s", e)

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

    async def start_live(self):
        await self.stop()
        self.proc = await asyncio.create_subprocess_exec(
            "aplay", "-q", "-D", self.device, "-t", "raw", "-f", "S16_LE",
            "-r", str(RATE), "-c", "1", "--buffer-time=250000",
            stdin=asyncio.subprocess.PIPE)
        self.watch(self.proc)
        self.kind = "live"
        return self.proc


class Speech:
    """Text zu Sprache. Der Hilfsprozess hält die Stimmen geladen und macht einen Auftrag nach dem anderen."""

    def __init__(self, folder, out):
        self.python = folder / "venv/bin/python"
        self.worker = Path(__file__).resolve().with_name("tts_worker.py")
        self.voice_dir = folder / "voices"
        self.out = out
        self.proc = None
        self.lock = asyncio.Lock()
        self.last = None  # (Stimme, Text) der Datei in self.out

    def voices(self):
        if not self.python.exists() or not self.worker.is_file():
            return []
        return sorted(p.stem for p in self.voice_dir.glob("*.onnx") if p.with_name(p.name + ".json").is_file())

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
        async with self.lock:
            if self.last != (voice, text) or not self.out.is_file():
                self.last = None
                try:
                    answer = await asyncio.wait_for(
                        self._ask({"voice": voice, "text": text, "out": str(self.out)}), TTS_TIMEOUT)
                except asyncio.TimeoutError:
                    await self.stop()
                    raise RuntimeError("Die Sprachausgabe hat zu lange gebraucht") from None
                except BaseException:
                    # Auch bei abgebrochener Anfrage: sonst passt die nächste Antwort nicht zum Auftrag
                    await self.stop()
                    raise
                if not answer["ok"]:
                    raise RuntimeError(answer["error"])
                self.last = (voice, text)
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
    message_file = state_file.with_name("message.wav")
    speech_file = state_file.with_name("speech.wav")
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

    @web.middleware
    async def cors_and_auth(request, handler):
        if request.method == "OPTIONS":
            return web.Response(headers=CORS)
        if request.path == "/app" or request.path.startswith("/app/"):
            return await handler(request)
        given = (request.query.get("token") or request.headers.get("X-Token", "")).encode()
        # Adresse im Browser eingetippt: zur App. Relativ, damit es auch hinter einem Proxy stimmt.
        if request.path == "/" and not given and "text/html" in request.headers.get("Accept", ""):
            return web.Response(status=302, headers={"Location": "app/"})
        denied = None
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
        else:
            denied = err(401, "Token falsch oder fehlt")
        if denied is not None:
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

    async def status(request):
        visitor = is_guest(request)
        return web.json_response({
            "role": "guest" if visitor else "admin",
            "can": {k: not visitor or guest.may(k) for k in ("play", "speak", "save", "voice")},
            "ok": True,
            "name": cfg.name,
            "talking": state["talking"],
            "playing": player.kind if player.busy else None,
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

    async def stop(request):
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
        # [[ ]] wäre für Piper Lautschrift. Zeilenenden ohne Satzzeichen werden zu einer Pause.
        text = args.get("text", "").replace("[[", " ").replace("]]", " ")
        lines = [" ".join(part.split()) for part in text.splitlines()]
        text = " ".join(part if part[-1] in ".!?:;," else part + "." for part in lines if part)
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
        return web.json_response({"ok": True, "clips": list_clips()})

    async def delete(request):
        name = request.match_info["name"]
        path = clips / f"{name}.wav"
        if not CLIP_NAME.match(name) or not path.is_file():
            return err(404, "Clip nicht gefunden")
        path.unlink()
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
    app.router.add_route("OPTIONS", "/{tail:.*}", preflight)
    app.on_startup.append(start_volume)
    app.on_startup.append(start_speech)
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
