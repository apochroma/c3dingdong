"""
Telefon-Anschluss über SIP: meldet sich bei einer Telefonanlage an (z. B. Eventphone), hebt Anrufe
sofort ab, spielt dem Anrufer Töne vor, erkennt Zifferntasten und liefert seine Sprache.
Nur ankommende Anrufe, SIP über UDP, G.711.

SIP und Sprache kommen nur von der Anlage, an die sich der Pi angemeldet hat. Beide Verbindungen
öffnet der Pi von sich aus, in der Firewall braucht es darum keinen offenen Port.
"""
import array
import asyncio
import bisect
import collections
import hashlib
import logging
import math
import operator
import re
import secrets
import socket
import struct
import time

RATE = 8000
EVENTS = 40             # so viele Einträge behält das Protokoll
FRAME = 160             # 20 ms
REGISTER_S = 300        # so lange soll eine Anmeldung gelten
KEEPALIVE_S = 20        # hält den Weg durch die Firewall offen
RETRY_S = 20
RETRY_LOGIN_S = 600     # nach falschem Passwort selten versuchen, sonst sperrt die Anlage den Pi aus
GUIDE_S = 60            # so viel einer Anleitung hört der Anrufer höchstens
SILENCE_S = 15          # kommt so lange keine Sprache an, ist die Verbindung abgerissen
SPEECH_LEVEL = 0.2      # Zielpegel, wie bei den Textansagen
MAX_GAIN = 6            # mehr würde Nebengeräusche und Rückkopplung hochziehen
GATE = 0.004            # darunter ist es Rauschen, die Verstärkung bleibt dann stehen
# Der Hörer hört das Horn mit. Was deutlich leiser ist als die Stimme zuletzt, ist wohl dieses Echo und wird gedämpft.
ECHO = 0.4
ECHO_HOLD = 12          # erst nach 240 ms, damit leise Silben und Wortenden bleiben
SHORT = {"v": "via", "f": "from", "t": "to", "i": "call-id", "m": "contact", "l": "content-length", "c": "content-type"}
REASONS = {100: "Trying", 200: "OK", 405: "Method Not Allowed", 420: "Bad Extension", 481: "Call Does Not Exist",
           486: "Busy Here", 488: "Not Acceptable Here"}
log = logging.getLogger("telefon")


def _alaw(code):
    code ^= 0x55
    exponent, value = code >> 4 & 7, (code & 15) << 4 | 8
    if exponent:
        value = (value | 0x100) << exponent - 1
    return value if code & 0x80 else -value


def _ulaw(code):
    code = ~code & 0xFF
    value = (((code & 15) << 3 | 0x84) << (code >> 4 & 7)) - 0x84
    return -value if code & 0x80 else value


DECODE = {8: [_alaw(c) for c in range(256)], 0: [_ulaw(c) for c in range(256)]}
CODECS = {8: "PCMA", 0: "PCMU"}


def _encoder(payload):
    """Tabelle von (Wert + 32768) >> 3 zum Code mit dem nächsten Wert."""
    table = sorted((value, code) for code, value in enumerate(DECODE[payload]))
    middles = [(a[0] + b[0]) / 2 for a, b in zip(table, table[1:])]
    return bytes(table[bisect.bisect(middles, value)][1] for value in range(-32768, 32768, 8))


ENCODE = {payload: _encoder(payload) for payload in CODECS}
SILENCE = {8: b"\xd5" * FRAME, 0: b"\xff" * FRAME}


def for_caller(samples):
    """Macht aus Werten von -1 bis 1 Pakete für den Anrufer, für jeden Codec: {Codec: [Paket, ...]}."""
    steps = [int(max(-1, min(1, s)) * 32767) + 32768 >> 3 for s in samples]
    steps += [4096] * (-len(steps) % FRAME)
    out = {}
    for payload, table in ENCODE.items():
        data = bytes(map(table.__getitem__, steps))
        out[payload] = [data[i:i + FRAME] for i in range(0, len(data), FRAME)]
    return out


def _tone(hertz, frames=12):
    count = FRAME * frames
    return [0.18 * math.sin(2 * math.pi * hertz * i / RATE) * min(1, i / 80, (count - i) / 80) for i in range(count)]


BEEP = for_caller(_tone(880))      # ab jetzt ist der Anrufer zu hören, oder: Taste angenommen
DENIED = for_caller(_tone(330, 7) + [0.0] * FRAME * 4 + _tone(330, 7))  # diese Taste geht gerade nicht


def guide_audio(wav):
    """Rechnet eine geprüfte WAV-Datei (44 Byte Kopf, 16 bit) in Telefonqualität um. Dauert auf dem Pi Sekunden."""
    channels, rate = struct.unpack_from("<HI", wav, 22)
    data = array.array("h", wav[44:44 + GUIDE_S * rate * channels * 2])
    if channels == 2:
        data = array.array("h", ((a + b) // 2 for a, b in zip(data[::2], data[1::2])))
    # Tiefpass bei 3400 Hz, sonst klingt Sprache nach dem Verkleinern der Abtastrate schrill
    half, cutoff, phases = math.ceil(8 * rate / RATE), 6800 / rate, []
    for phase in range(32):
        row = []
        for k in range(-half, half + 1):
            x = k - phase / 32
            y = math.pi * cutoff * x
            row.append((math.sin(y) / y if y else 1.0) * (0.5 + 0.5 * math.cos(math.pi * x / (half + 1))))
        total = sum(row)
        phases.append([v / total for v in row])
    padded = array.array("h", bytes(2 * half)) + data + array.array("h", bytes(2 * half + 2))
    out = []
    for i in range(len(data) * RATE // rate):
        at, part = divmod(i * rate * 32 // RATE, 32)
        out.append(sum(map(operator.mul, phases[part], padded[at:at + 2 * half + 1])) / 32768)
    loud = math.sqrt(sum(v * v for v in out) / max(1, len(out)))
    gain = min(0.12 / max(loud, 1e-4), 0.9 / max(1e-4, max(map(abs, out), default=0)))
    return for_caller([v * gain for v in out])


class Keys:
    """Erkennt Zifferntasten an ihren zwei Tönen, falls die Anlage sie nicht als eigene Pakete meldet."""

    LOW, HIGH = (697, 770, 852, 941), (1209, 1336, 1477)
    NAMES = ("123", "456", "789", "*0#")

    def __init__(self):
        self.factors = [2 * math.cos(2 * math.pi * f / RATE) for f in self.LOW + self.HIGH]
        self.samples = []
        self.seen, self.count, self.held = None, 0, None

    def find(self, samples):
        energy = sum(x * x for x in samples)
        if energy < len(samples) * 300 ** 2:
            return None
        powers = []
        for factor in self.factors:
            a = b = 0.0
            for x in samples:
                a, b = x + factor * a - b, a
            powers.append(a * a + b * b - factor * a * b)
        low, high = powers[:4], powers[4:]
        l, h = max(low), max(high)
        # Fast alles muss in genau zwei ähnlich lauten Tönen stecken, sonst ist es Sprache oder Musik
        if (2 * (l + h) < 0.5 * len(samples) * energy or not 0.1 < l / h < 10
                or sorted(low)[-2] * 4 > l or sorted(high)[-2] * 4 > h):
            return None
        return self.NAMES[low.index(l)][high.index(h)]

    def feed(self, payload, data):
        """Liefert eine neu gedrückte Taste oder None. Sie zählt nach 40 ms und erst nach dem Loslassen wieder."""
        self.samples += map(DECODE[payload].__getitem__, data)
        pressed = None
        while len(self.samples) >= FRAME:
            key = self.find(self.samples[:FRAME])
            del self.samples[:FRAME]
            self.count = self.count + 1 if key == self.seen else 1
            self.seen = key
            if self.count == 2 and key != self.held:
                self.held = key
                pressed = key or pressed
        return pressed


class Journal(collections.deque):
    """Die letzten Einträge fürs Protokoll in der App, nur im Arbeitsspeicher."""

    def __init__(self):
        super().__init__(maxlen=EVENTS)

    def note(self, text, merge=True):
        """Mit merge werden Wiederholungen gezählt statt neu eingetragen."""
        if merge and self and self[-1]["text"] == text:
            self[-1].update(time=time.time(), count=self[-1]["count"] + 1)
        else:
            self.append({"time": time.time(), "text": text, "count": 1})


class SipError(Exception):
    pass


class LoginError(SipError):
    pass


class Message:
    """Eine SIP-Nachricht. Wirft ValueError, wenn sie nicht lesbar ist."""

    def __init__(self, data):
        head, _, self.body = data.decode("utf-8", "replace").partition("\r\n\r\n")
        lines = re.sub(r"\r\n[ \t]+", " ", head).split("\r\n")
        self.headers = {}
        for line in lines[1:]:
            name, colon, value = line.partition(":")
            if colon:
                name = name.strip().lower()
                self.headers.setdefault(SHORT.get(name, name), []).append(value.strip())
        first = lines[0].split(" ", 2)
        if len(first) < 2 or not all(k in self.headers for k in ("via", "from", "to", "call-id", "cseq")):
            raise ValueError("unvollständig")
        self.status = int(first[1]) if first[0] == "SIP/2.0" else None
        self.method = None if self.status else first[0]
        number, self.cseq_method = self["cseq"].split(None, 1)
        self.cseq = int(number)
        self.branch = self.param("via", "branch")
        self.call_id = self["call-id"]

    def __getitem__(self, name):
        return self.headers.get(name, [""])[0]

    def param(self, name, key):
        found = re.search(rf";\s*{key}\s*=\s*([^;,\s>]+)", self[name].rpartition(">")[2] or self[name])
        return found and found[1]


def caller_of(msg):
    """Nummer und Name des Anrufers, ohne Steuerzeichen."""
    found = re.match(r'\s*(?:"((?:[^"\\]|\\.)*)"|([^<"]*))\s*<?\s*sips?:([^@;>]*)', msg["from"])
    name, plain, number = found.groups() if found else ("", "", "")
    def clean(text):
        return "".join(c for c in text or "" if c.isprintable()).strip()[:40]
    return clean(number) or "unbekannt", clean(name or plain)


def offered(body):
    """Was die Anlage an Sprache anbietet, kurz fürs Protokoll."""
    lines = re.findall(r"(?m)^m=([ -~]{1,60})", body)
    return ", ".join(lines[:3]) or "keine Angabe"


def read_offer(body):
    """Wählt aus dem SDP-Angebot die Sprachverbindung: (Adresse, Port, Codec, Zeilen für die Antwort, Nummer der Tastenpakete)."""
    session, *media = re.split(r"(?m)^(?=m=)", body.replace("\r\n", "\n"))
    address = lambda part: (re.search(r"(?m)^c=IN IP4 (\d+\.\d+\.\d+\.\d+)", part) or [None, None])[1]
    chosen, lines, events = None, [], None
    for part in media:
        kind, port, proto, *formats = part.split("\n", 1)[0][2:].split()
        payload = next((int(f) for f in formats if f in ("8", "0")), None)
        where = address(part) or address(session)
        port = int(port.split("/")[0])
        if chosen or kind != "audio" or proto != "RTP/AVP" or payload is None or not where or not 0 < port < 65536:
            lines.append((f"m={kind} 0 {proto} {' '.join(formats)}", None))
            continue
        chosen = where, port, payload
        way = re.search(r"(?m)^a=(sendonly|recvonly|inactive)\s*$", part) or re.search(
            r"(?m)^a=(sendonly|recvonly|inactive)\s*$", session)
        way = {"sendonly": "recvonly", "recvonly": "sendonly", "inactive": "inactive"}.get(way and way[1], "sendrecv")
        found = re.search(r"(?mi)^a=rtpmap:(\d+) telephone-event/8000\s*$", part)
        keys = ""
        if found and found[1] in formats and 96 <= int(found[1]) < 128:  # Zifferntasten kommen als eigene Pakete
            events = int(found[1])
            keys = f"a=rtpmap:{events} telephone-event/{RATE}\r\na=fmtp:{events} 0-15\r\n"
        lines.append((None, f"RTP/AVP {payload}{f' {events}' if keys else ''}\r\n"
                            f"a=rtpmap:{payload} {CODECS[payload]}/{RATE}\r\n{keys}a=ptime:20\r\na={way}"))
    if not chosen:
        raise ValueError("kein passender Codec")
    return (*chosen, lines, events)


class Voice:
    """Macht Telefonsprache fürs Horn bereit: tiefe Töne weg, Lautstärke ausgleichen, Echo und Spitzen dämpfen."""

    def __init__(self):
        w = 2 * math.pi * 350 / RATE
        alpha = math.sin(w) / math.sqrt(2)
        a0 = 1 + alpha
        self.b0 = (1 + math.cos(w)) / 2 / a0
        self.a1, self.a2 = -2 * math.cos(w) / a0, (1 - alpha) / a0
        self.x1 = self.x2 = self.y1 = self.y2 = 0.0
        self.level, self.gain = SPEECH_LEVEL / 2, 2.0
        self.loudest = 0.0
        self.volume = 1.0   # Regler in der App, darf sich während des Anrufs ändern
        self.hold = 0

    def process(self, payload, data):
        table, out, power = DECODE[payload], [], 0.0
        b0, a1, a2, x1, x2, y1, y2 = self.b0, self.a1, self.a2, self.x1, self.x2, self.y1, self.y2
        for code in data:
            x = table[code] / 32768
            y = b0 * (x - 2 * x1 + x2) - a1 * y1 - a2 * y2
            x2, x1, y2, y1 = x1, x, y1, y
            out.append(y)
            power += y * y
        self.x1, self.x2, self.y1, self.y2 = x1, x2, y1, y2
        level = math.sqrt(power / max(1, len(out)))
        self.loudest = max(self.loudest, level)
        if level > GATE:
            self.level += (level - self.level) * (0.4 if level > self.level else 0.005)
        gain, target = self.gain, min(MAX_GAIN, SPEECH_LEVEL / self.level) * self.volume
        near = level / (ECHO * self.level)
        self.hold = ECHO_HOLD if near >= 1 else self.hold - 1
        if self.hold <= 0:
            target *= max(0.03, near * near)
        step = (target - gain) / max(1, len(out))
        pcm = array.array("h")
        for y in out:
            gain += step
            y *= gain
            if not -0.7 < y < 0.7:
                y = math.copysign(0.7 + 0.25 * math.tanh((abs(y) - 0.7) / 0.25), y)
            pcm.append(int(y * 32767))
        self.gain = target
        return pcm.tobytes()


class Call(asyncio.DatagramProtocol):
    """Ein angenommener Anruf. Liefert über frames() Sprache als PCM 16 bit, 8 kHz, mono."""

    def __init__(self, invite, offer, note):
        self.note = note
        self.packets = 0
        self.invite = invite
        self.number, self.name = caller_of(invite)
        self.tag = secrets.token_hex(6)
        self.address, self.port, self.payload, self.lines, self.events = offer
        self.sdp_id = int(time.time())
        self.sdp_version = 0
        self.started = self.heard = time.monotonic()
        self.over = asyncio.Event()
        self.reason = None
        self.queue = asyncio.Queue()
        self.live = False       # erst dann wird seine Sprache weitergegeben
        self.digits = None      # Warteschlange für Zifferntasten, solange ein Menü läuft
        self.keys = Keys()
        self.key_stamp = None   # Zeitstempel des letzten Tastendrucks als Paket
        self.key_last = None, None, 0.0
        self.voice = Voice()
        self.sequence = None
        self.tones = []
        self.transport = None
        self.tasks = []
        self.acked = asyncio.Event()
        self.cseq = 0

    def connection_made(self, transport):
        self.transport = transport

    def finish(self, reason):
        if self.reason is None:
            self.reason = reason
            self.over.set()
            self.queue.put_nowait(None)
            if self.digits:
                self.digits.put_nowait(None)

    def hangup(self):
        self.finish("aufgelegt vom Pi")

    def datagram_received(self, data, addr):
        if addr[0] != self.address or len(data) < 13 or data[0] >> 6 != 2:
            return
        kind = data[1] & 0x7F
        if kind not in DECODE and kind != self.events:
            return
        start = 12 + 4 * (data[0] & 15)
        if data[0] & 0x10 and len(data) >= start + 4:
            start += 4 + 4 * struct.unpack_from(">H", data, start + 2)[0]
        end = len(data) - (data[-1] if data[0] & 0x20 else 0)
        sequence = struct.unpack_from(">H", data, 2)[0]
        # Verspätetes und Doppeltes weglassen
        if self.sequence is not None and (sequence - self.sequence - 1) & 0xFFFF > 0x7FFF:
            return
        self.sequence = sequence
        self.heard = time.monotonic()
        if kind == self.events:
            stamp = struct.unpack_from(">I", data, 4)[0]
            if end - start >= 4 and data[start] < 12 and stamp != self.key_stamp:  # jeder Druck kommt mehrfach
                self.key_stamp = stamp
                self.pressed("0123456789*#"[data[start]], "Paket")
            return
        self.packets += 1
        if self.packets == 1:
            self.note("Sprache kommt beim Pi an")
        if end > start and self.live and self.queue.qsize() < 25:  # höchstens eine halbe Sekunde Rückstand
            self.queue.put_nowait((kind, data[start:end]))
        if self.digits and self.key_stamp is None and (key := self.keys.feed(kind, data[start:end])):
            self.pressed(key, "Ton")

    def pressed(self, key, way):
        """Eine Zifferntaste. Manche Anlagen melden denselben Druck auf zwei Wegen, dann zählt der erste."""
        last, last_way, when = self.key_last
        now = time.monotonic()
        if key == last and way != last_way and now - when < 1:
            return
        self.key_last = key, way, now
        if self.digits and self.digits.qsize() < 5:
            self.digits.put_nowait(key)

    def info(self, body):
        """Zifferntaste als SIP-Nachricht."""
        found = re.search(r"(?mi)^Signal\s*=\s*([0-9*#])\s*$", body) or re.fullmatch(r"\s*([0-9*#])\s*", body)
        if found:
            self.pressed(found[1], "SIP")

    def open_menu(self):
        self.digits = asyncio.Queue()
        if self.over.is_set():
            self.digits.put_nowait(None)

    async def digit(self, timeout):
        """Die nächste Taste, oder None: in dieser Zeit kam keine, oder der Anruf ist zu Ende."""
        try:
            return await asyncio.wait_for(self.digits.get(), timeout)
        except asyncio.TimeoutError:
            return None

    def play(self, sound):
        """Spielt dem Anrufer etwas vor, statt dem, was er gerade hört."""
        self.tones = list(sound[self.payload])

    def error_received(self, exc):
        pass

    async def send_audio(self):
        """Schickt dem Anrufer Stille und den Beginn-Ton. Das öffnet auch die Firewall für seine Sprache."""
        sequence, stamp, source = secrets.randbits(15), secrets.randbits(31), secrets.randbits(32)
        due = time.monotonic()
        while True:
            payload = self.payload
            frame = self.tones.pop(0) if self.tones else SILENCE[payload]
            self.transport.sendto(struct.pack(">BBHII", 0x80, payload, sequence, stamp, source) + frame,
                                  (self.address, self.port))
            sequence, stamp = (sequence + 1) & 0xFFFF, (stamp + FRAME) & 0xFFFFFFFF
            due = max(due + 0.02, time.monotonic() - 0.1)
            await asyncio.sleep(max(0, due - time.monotonic()))
            if time.monotonic() - self.heard > SILENCE_S:
                self.finish("keine Sprache mehr angekommen")

    def go(self):
        """Ab jetzt zählt, was der Anrufer sagt. Ein Ton zeigt es ihm an."""
        self.digits, self.live = None, True
        self.play(BEEP)
        self.note("Piepton gesendet, der Anrufer ist jetzt live")

    async def frames(self):
        while (item := await self.queue.get()) is not None:
            yield self.voice.process(*item)

    def summary(self):
        text = f"Beendet nach {round(time.monotonic() - self.started)} s: {self.reason}. "
        if not self.packets:
            return text + "Es kam keine Sprache an"
        if not self.live:
            return text + f"{self.packets} Sprachpakete"
        loud = self.voice.loudest
        return text + f"{self.packets} Sprachpakete, " + (
            "aber nur Stille" if loud <= GATE else "Anrufer sehr leise" if loud < SPEECH_LEVEL / MAX_GAIN else "Lautstärke gut")

    def sdp(self, ip):
        port = self.transport.get_extra_info("sockname")[1]
        media = "".join(f"{refused or f'm=audio {port} {accepted}'}\r\n" for refused, accepted in self.lines)
        return (f"v=0\r\no=- {self.sdp_id} {self.sdp_version} IN IP4 {ip}\r\ns=-\r\n"
                f"c=IN IP4 {ip}\r\nt=0 0\r\n{media}")


class Phone(asyncio.DatagramProtocol):
    """SIP-Anmeldung und Annahme von Anrufen.

    login() liefert (Server, Benutzer, Passwort) oder None, wenn das Telefon aus ist.
    accept(number, name) entscheidet, ob abgehoben wird. serve(call) läuft während des Anrufs.
    """

    def __init__(self, login, accept, serve):
        self.login, self.accept, self.serve = login, accept, serve
        self.changed = asyncio.Event()
        self.online = False
        self.error = None
        self.call = None
        self.serving = set()
        self.transport = None
        self.waiting = {}
        self.events = Journal()
        self.note = self.events.note
        self.answers = {}   # Antworten auf Anfragen, falls die Anlage sie wiederholt

    def reload(self):
        """Einstellungen haben sich geändert: neu anmelden oder abmelden."""
        self.changed.set()

    async def run(self):
        while True:
            self.changed.clear()
            login, pause = self.login(), None
            self.error = None
            if login:
                try:
                    await self.session(*login)
                    pause = 0
                except LoginError as e:
                    self.error, pause = str(e), RETRY_LOGIN_S
                except (SipError, OSError) as e:
                    self.error, pause = str(e) or "Die Telefonanlage antwortet nicht", RETRY_S
                if self.error:
                    self.note(f"Nicht angemeldet: {self.error}")
                    log.warning("Telefon nicht angemeldet: %s", self.error)
            if pause != 0:
                try:
                    await asyncio.wait_for(self.changed.wait(), pause)
                except asyncio.TimeoutError:
                    pass

    async def session(self, server, user, password):
        loop = asyncio.get_running_loop()
        host, _, port = server.partition(":")
        try:
            found = await loop.getaddrinfo(host, int(port or 5060), family=socket.AF_INET, type=socket.SOCK_DGRAM)
        except socket.gaierror:
            raise SipError("Die Telefonanlage ist nicht erreichbar") from None
        # Verbundener Socket: Pakete von anderen Adressen kommen gar nicht erst an
        self.transport, _ = await loop.create_datagram_endpoint(lambda: self, remote_addr=found[0][4])
        self.ip, self.port = self.transport.get_extra_info("sockname")[:2]
        self.host, self.user, self.password = host, user, password
        self.contact = f"<sip:{user}@{self.ip}:{self.port}>"
        self.register_id, self.register_tag, self.cseq = secrets.token_hex(12), secrets.token_hex(6), 0
        self.challenge, self.nonce_count = None, 0
        self.waiting.clear()
        self.answers.clear()
        try:
            while not self.changed.is_set():
                valid = await self.register(REGISTER_S)
                if not self.online:
                    self.note(f"Angemeldet als {user} bei {host}")
                    log.info("Telefon angemeldet: %s bei %s", user, host)
                self.online = True
                renew = time.monotonic() + max(20, valid * 0.6)
                while not self.changed.is_set() and time.monotonic() < renew:
                    self.transport.sendto(b"\r\n\r\n")
                    try:
                        await asyncio.wait_for(self.changed.wait(), min(KEEPALIVE_S, max(0.1, renew - time.monotonic())))
                    except asyncio.TimeoutError:
                        pass
        finally:
            was_online, self.online = self.online, False
            try:
                if self.call:
                    self.call.hangup()
                if self.serving:
                    await asyncio.wait(set(self.serving), timeout=3)
                if was_online:
                    await asyncio.wait_for(self.register(0), 2)
                    self.note("Abgemeldet")
                    log.info("Telefon abgemeldet")
            except (SipError, OSError, asyncio.TimeoutError):
                pass
            finally:
                self.transport.close()

    # ---------- Senden ----------
    async def request(self, method, uri, headers, timeout=16):
        """Schickt eine Anfrage, wiederholt sie bei Verlust und liefert die endgültige Antwort."""
        branch = "z9hG4bK" + secrets.token_hex(8)
        future = asyncio.get_running_loop().create_future()
        self.waiting[branch] = future
        data = "\r\n".join([f"{method} {uri} SIP/2.0", f"Via: SIP/2.0/UDP {self.ip}:{self.port};branch={branch};rport",
                            "Max-Forwards: 70", *headers, "User-Agent: Intercom", "Content-Length: 0", "", ""]).encode()
        pause, end = 0.5, time.monotonic() + timeout
        try:
            while (left := end - time.monotonic()) > 0:
                self.transport.sendto(data)
                done, _ = await asyncio.wait([future], timeout=min(pause, left))
                if done:
                    return future.result()
                pause = min(4, pause * 2)
            raise SipError("Die Telefonanlage antwortet nicht")
        finally:
            del self.waiting[branch]

    def authorization(self, method, uri):
        kind, values = self.challenge
        algorithm = values.get("algorithm", "MD5")
        digest = {"MD5": hashlib.md5, "SHA-256": hashlib.sha256}.get(algorithm.upper())
        if not digest:
            raise SipError(f"Unbekannte Anmeldung: {algorithm}")
        make = lambda *parts: digest(":".join(parts).encode()).hexdigest()
        realm, nonce = values.get("realm", ""), values.get("nonce", "")
        secret, asked = make(self.user, realm, self.password), make(method, uri)
        out = f'Digest username="{self.user}", realm="{realm}", nonce="{nonce}", uri="{uri}", algorithm={algorithm}'
        if "auth" in re.split(r"[,\s]+", values.get("qop", "")):
            self.nonce_count += 1
            count, own = f"{self.nonce_count:08x}", secrets.token_hex(8)
            out += f', qop=auth, nc={count}, cnonce="{own}", response="{make(secret, nonce, count, own, "auth", asked)}"'
        else:
            out += f', response="{make(secret, nonce, asked)}"'
        if "opaque" in values:
            out += f', opaque="{values["opaque"]}"'
        return f"{'Proxy-Authorization' if kind == 407 else 'Authorization'}: {out}"

    async def register(self, expires):
        """Meldet an, mit expires=0 ab. Liefert, wie viele Sekunden die Anmeldung gilt."""
        uri, me = f"sip:{self.host}", f"<sip:{self.user}@{self.host}>"
        for attempt in range(4):
            self.cseq += 1
            headers = [f"From: {me};tag={self.register_tag}", f"To: {me}", f"Call-ID: {self.register_id}",
                       f"CSeq: {self.cseq} REGISTER", f"Contact: {self.contact};expires={expires}", f"Expires: {expires}"]
            signed = self.challenge is not None
            if signed:
                headers.append(self.authorization("REGISTER", uri))
            answer = await self.request("REGISTER", uri, headers)
            if answer.status == 200:
                own = next((c for h in answer.headers.get("contact", []) for c in h.split(",")
                            if f"{self.ip}:{self.port}" in c), "")
                given = re.search(r"expires=(\d+)", own) or re.match(r"(\d+)", answer["expires"])
                return int(given[1]) if given else expires
            if answer.status in (401, 407):
                text = answer["www-authenticate" if answer.status == 401 else "proxy-authenticate"]
                values = {k.lower(): a or b for k, a, b in re.findall(r'(\w+)=(?:"([^"]*)"|([^\s,"]+))', text)}
                fresh = self.challenge is None or self.challenge[1].get("nonce") != values.get("nonce")
                # Eine abgelaufene Nonce ist kein falsches Passwort. Erst die zweite Ablehnung zählt.
                if signed and attempt and values.get("stale", "").lower() != "true" or not fresh:
                    raise LoginError("Nummer oder Passwort ist falsch")
                self.challenge, self.nonce_count = (answer.status, values), 0
            elif answer.status == 423 and answer["min-expires"].isdigit():
                expires = min(3600, int(answer["min-expires"]))
            elif answer.status in (403, 404):
                raise LoginError(f"Die Telefonanlage lehnt die Anmeldung ab ({answer.status})")
            else:
                raise SipError(f"Die Telefonanlage meldet Fehler {answer.status}")
        raise LoginError("Die Anmeldung ist fehlgeschlagen")

    def reply(self, msg, status, tag=None, headers=(), body=""):
        via = list(msg.headers["via"])
        peer = self.transport.get_extra_info("peername")
        via[0] = re.sub(r";rport(?=;|,|$)", f";received={peer[0]};rport={peer[1]}", via[0])
        to = msg["to"] if msg.param("to", "tag") or status == 100 else f"{msg['to']};tag={tag or secrets.token_hex(6)}"
        lines = [f"SIP/2.0 {status} {REASONS[status]}", *(f"Via: {v}" for v in via),
                 *(f"Record-Route: {r}" for r in msg.headers.get("record-route", [])),
                 f"From: {msg['from']}", f"To: {to}", f"Call-ID: {msg.call_id}", f"CSeq: {msg['cseq']}",
                 *headers, "Allow: INVITE, ACK, BYE, CANCEL, OPTIONS, INFO"]
        if body:
            lines.append("Content-Type: application/sdp")
        data = "\r\n".join([*lines, f"Content-Length: {len(body.encode())}", "", body]).encode()
        if status >= 200:
            self.answers[msg.branch, msg.method] = data
            while len(self.answers) > 50:
                del self.answers[next(iter(self.answers))]
        self.transport.sendto(data)
        return data

    # ---------- Empfangen ----------
    def error_received(self, exc):
        pass

    def datagram_received(self, data, addr):
        try:
            msg = Message(data)
            self.received(msg)
        except (ValueError, IndexError) as e:
            if data.strip():
                log.warning("Unlesbare SIP-Nachricht: %r", e)

    def received(self, msg):
        if msg.status:
            future = self.waiting.get(msg.branch)
            if future and not future.done() and msg.status >= 200:
                future.set_result(msg)
            return
        call = self.call
        mine = call is not None and msg.call_id == call.invite.call_id
        if msg.method == "ACK":
            if mine:
                call.acked.set()
            return
        if (msg.branch, msg.method) in self.answers:  # Wiederholung, die Antwort ging verloren
            self.transport.sendto(self.answers[msg.branch, msg.method])
        elif msg.method == "INVITE":
            self.invited(msg, call, mine)
        elif msg.method == "BYE":
            self.reply(msg, 200 if mine else 481)
            if mine:
                call.finish("aufgelegt")
        elif msg.method == "CANCEL":  # abgehoben ist immer schon, danach kommt ein BYE
            self.reply(msg, 200 if mine else 481, call.tag if mine else None)
        elif msg.method in ("OPTIONS", "INFO", "NOTIFY"):
            self.reply(msg, 200)
            if mine and msg.method == "INFO":
                call.info(msg.body)
        else:
            self.reply(msg, 405)

    def invited(self, msg, call, mine):
        number, name = caller_of(msg)
        who = f"Anruf von {number}" + (f" ({name})" if name and name != number else "")
        if msg["require"]:
            self.note(f"{who} abgelehnt: Die Anlage verlangt «{msg['require'][:40]}»")
            self.reply(msg, 420, headers=[f"Unsupported: {msg['require']}"])
            return
        try:
            offer = read_offer(msg.body)
        except (ValueError, TypeError):
            self.note(f"{who} abgelehnt: kein passender Codec, angeboten: {offered(msg.body)}")
            self.reply(msg, 488)
            return
        if msg.param("to", "tag"):  # Änderung im laufenden Gespräch, z. B. Halten
            if not mine or call.reason or msg.param("to", "tag") != call.tag or call.transport is None:
                self.reply(msg, 481)
                return
            call.address, call.port, call.payload, call.lines, call.events = offer
            call.sequence = None
            call.tones = []  # könnte im bisherigen Codec sein
            call.sdp_version += 1
            self.reply(msg, 200, headers=[f"Contact: {self.contact}"], body=call.sdp(self.ip))
            return
        if mine:
            return  # Wiederholung, während gerade abgehoben wird
        if call or self.changed.is_set() or not self.online or not self.accept(number, name):
            self.note(f"{who} abgelehnt: besetzt")
            log.info("Anruf von %s: besetzt", number)
            self.reply(msg, 486)
            return
        self.reply(msg, 100)
        self.note(f"{who} angenommen, Codec {CODECS[offer[2]]}")
        self.call = Call(msg, offer, self.note)
        task = asyncio.ensure_future(self.handle(self.call))
        self.serving.add(task)
        task.add_done_callback(self.serving.discard)

    async def handle(self, call):
        loop = asyncio.get_running_loop()
        server = None
        try:
            await loop.create_datagram_endpoint(lambda: call, local_addr=(self.ip, 0))
        except OSError as e:
            log.warning("Anruf nicht möglich: %s", e)
            call.finish("Fehler")
        # serve() läuft immer, denn accept() hat das Horn schon belegt
        try:
            if call.transport:
                call.tasks = [asyncio.ensure_future(call.send_audio()), asyncio.ensure_future(self.confirm(call))]
            server = asyncio.ensure_future(self.serve(call))
            over = asyncio.ensure_future(call.over.wait())
            await asyncio.wait([server, over], return_when=asyncio.FIRST_COMPLETED)
            over.cancel()
            call.finish("beendet")
            for task in call.tasks:
                task.cancel()
            self.note(call.summary())
            if call.reason != "aufgelegt":
                await self.goodbye(call)
        finally:
            for task in call.tasks:
                task.cancel()
            if call.transport:
                call.transport.close()
            self.call = None
            if server:
                await asyncio.gather(server, return_exceptions=True)
                if not server.cancelled() and server.exception():
                    log.warning("Anruf: %r", server.exception())

    async def confirm(self, call):
        """Hebt ab und wiederholt das, bis die Anlage es bestätigt."""
        data = self.reply(call.invite, 200, call.tag, [f"Contact: {self.contact}"], call.sdp(self.ip))
        pause, end = 0.5, time.monotonic() + 32
        while time.monotonic() < end:
            try:
                await asyncio.wait_for(call.acked.wait(), pause)
                return
            except asyncio.TimeoutError:
                self.transport.sendto(data)
                pause = min(4, pause * 2)
        call.finish("nicht bestätigt")

    async def goodbye(self, call):
        invite = call.invite
        found = re.search(r"<([^>]+)>", invite["contact"]) or re.match(r"([^;,\s]+)", invite["contact"])
        if not found:
            return
        call.cseq += 1
        # Record-Route kann mehrere Einträge pro Zeile haben, die Reihenfolge bleibt
        headers = [f"Route: {r}" for r in invite.headers.get("record-route", [])]
        headers += [f"From: {invite['to']};tag={call.tag}", f"To: {invite['from']}",
                    f"Call-ID: {invite.call_id}", f"CSeq: {call.cseq} BYE"]
        try:
            await self.request("BYE", found[1], headers, timeout=4)
        except SipError:
            pass
