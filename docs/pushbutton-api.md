# Pushbutton-API

Ein Knopfdruck, eine HTTP-Anfrage: Das Horn spielt dann, was im Admin-Bereich für den Button gewählt ist,
zum Beispiel einen Ton oder den vorgelesenen Fahrplan. Der Button selbst muss davon nichts wissen.

## Anfrage

```
POST https://c3dingdong.krokodilbirne.work/button
X-Token: <TOKEN>
```

- **Lang gedrückt:** `POST /button?press=long`. Ohne Angabe oder mit `press=short` gilt der Druck als kurz.
  Ab wann ein Druck lang ist, entscheidet der Button. Empfohlen ist 1 Sekunde.
- Kein Body, keine weiteren Parameter.
- Geräte, die keine Header setzen können, hängen den Token an: `/button?token=<TOKEN>`,
  lang gedrückt `/button?token=<TOKEN>&press=long`. `GET` geht auch.
- Den Token bekommst du separat. Er kann nur diesen Button auslösen. Bitte nicht in öffentlichen Code
  oder in einen Chat stellen.
- HTTPS ist der Normalfall. Ist das für das Gerät zu langsam, geht es auch [ohne Verschlüsselung](#ohne-verschlüsselung-http).

**Achtung:** Jeder gültige Aufruf ist am echten Horn zu hören. Einen Testmodus gibt es nicht.

## Ohne Verschlüsselung (HTTP)

Der Aufbau einer HTTPS-Verbindung kostet auf einem ESP32 bei jedem Druck Zeit und Speicher. Darum gibt es
denselben Aufruf auch ohne:

```
POST http://c3dingdong.krokodilbirne.work/button
X-Token: <TOKEN>
```

Port 80, gleicher Token, gleiche Parameter und Antworten. Der Admin muss es im Menü «Pushbutton» erlauben,
sonst kommt 403.

Der Token ist dabei im Netz mitlesbar. Wer ihn hat, kann den Button auslösen, sonst nichts. Bei Missbrauch
ersetzt der Admin den Token.

## Antwort

Immer JSON. Bei Erfolg kommt die Antwort sofort beim Start, nicht erst am Ende des Tons:

```json
{"ok": true, "playing": "gong"}
```

`playing` ist der Name des Tons, der im Admin-Bereich gewählt ist, oder `@fahrplan`. Bei Fehlern steht in `error` ein Text für Menschen,
er kann sich ändern. Bitte nur den Statuscode auswerten:

```json
{"ok": false, "error": "Es läuft gerade etwas, bitte kurz warten"}
```

| Status | Bedeutung | Was der Button tun soll |
|---|---|---|
| 200 | Wird abgespielt | Bestätigen, z. B. LED grün |
| 400 | `press` ist weder `short`, `long` noch `status` | Fehler im Code beheben |
| 401 | Token falsch oder ersetzt | Neuen Token besorgen |
| 403 | Button im Admin-Bereich ausgeschaltet, oder HTTP nicht erlaubt | Beim Admin melden |
| 404 | Für kurzes oder langes Drücken ist kein Ton gewählt | Beim Admin melden |
| 409 | Am Horn läuft gerade etwas | Später nochmals drücken |
| 429 | Pause nach dem letzten Ton (Standard 5 s) | Später nochmals drücken |
| 503 | Fahrplan wird noch vorbereitet | Nach etwa einer Minute nochmals drücken |

Andere Codes ab 500 (z. B. 502): Der Lautsprecher ist gerade nicht erreichbar.

## Was läuft gerade? (für Animationen)

`press=status` löst nichts aus und sagt, was am Horn zu hören ist:

```
GET /button?press=status
X-Token: <TOKEN>
```

```json
{"ok": true, "playing": "Explosion"}
```

| `playing` | Bedeutung |
|---|---|
| `"Explosion"`, `"gong"`, … | Ton aus der Bibliothek, genau so geschrieben wie dort gespeichert |
| `"@fahrplan"` | Der Fahrplan wird nach einem Druck vorgelesen |
| `"@vortrag"` | Automatische Ansage vor einem Vortrag |
| `"@speech"`, `"@message"` | Textansage, Sprachnachricht |
| `"@live"` | Jemand spricht live, in der App oder am Telefon |
| `null` | Es ist still |

Auch bei gleicher Einstellung kann ein kurzer Druck ab und zu einen anderen Ton spielen (Überraschung). Darum immer
`playing` auswerten und nicht von «kurz» auf einen bestimmten Ton schliessen.

Unbekannte Namen mit `@` bitte wie eine gewöhnliche Ansage behandeln, es können neue dazukommen. Der Admin kann
Töne umbenennen oder andere wählen, die Animation braucht darum immer auch einen Standard.

Wer nur auf den eigenen Druck reagiert, braucht diese Abfrage für den Start nicht: Der Name steht schon in der
Antwort auf den Druck. Um das Ende zu erkennen, einmal pro Sekunde abfragen, bis `playing` sich ändert.

## Regeln für den Button

- **Pro Druck genau eine Anfrage**, kurz oder lang, nie beides. Taster entprellen.
- Kurz beim Loslassen senden, lang sofort nach 1 Sekunde Halten. Beim Loslassen danach nichts mehr senden.
- **Nie automatisch wiederholen**, auch nicht nach einem Timeout: Der Ton kann trotzdem gestartet sein.
- Timeout 10 Sekunden.
- Zum Nachsehen nur `press=status` verwenden, höchstens einmal pro Sekunde. Jeder andere Aufruf löst aus.

## Beispiel: curl

```bash
# kurz
curl -X POST -H "X-Token: <TOKEN>" https://c3dingdong.krokodilbirne.work/button
# lang
curl -X POST -H "X-Token: <TOKEN>" "https://c3dingdong.krokodilbirne.work/button?press=long"
# ohne Verschlüsselung
curl -X POST -H "X-Token: <TOKEN>" http://c3dingdong.krokodilbirne.work/button
```

## Beispiel: ESP32 (Arduino)

Taster zwischen GPIO 4 und GND. WLAN-Name, Passwort und Token eintragen. Das Beispiel nutzt HTTP, darunter steht,
was für HTTPS dazukommt. `WiFi.setSleep(false)` schaltet das Stromsparen des WLANs aus, das Anfragen sonst
zusätzlich verzögert.

```cpp
#include <WiFi.h>
#include <HTTPClient.h>

const char* WLAN_NAME = "...";
const char* WLAN_PASSWORT = "...";
const char* TOKEN = "...";
const char* ADRESSE = "http://c3dingdong.krokodilbirne.work/button";
const int TASTER = 4;
const unsigned long LANG_MS = 1000;  // ab dann gilt der Druck als lang

void ausloesen(bool lang) {
  if (WiFi.status() != WL_CONNECTED) { Serial.println("Kein WLAN"); return; }
  WiFiClient client;
  HTTPClient http;
  http.setConnectTimeout(10000);
  http.setTimeout(10000);
  if (!http.begin(client, String(ADRESSE) + (lang ? "?press=long" : ""))) return;
  http.addHeader("X-Token", TOKEN);
  int status = http.POST("");
  Serial.printf("Status %d\n", status);  // 200 = Ton läuft, negativ = keine Verbindung
  http.end();
}

void setup() {
  Serial.begin(115200);
  pinMode(TASTER, INPUT_PULLUP);
  WiFi.setSleep(false);  // schnellere Antwort, braucht etwas mehr Strom
  WiFi.begin(WLAN_NAME, WLAN_PASSWORT);
}

void loop() {
  static bool gedrueckt = false, gesendet = false;
  static unsigned long seit = 0;
  bool jetzt = digitalRead(TASTER) == LOW;
  if (jetzt != gedrueckt) {
    delay(30);  // entprellen
    if ((digitalRead(TASTER) == LOW) != jetzt) return;
    gedrueckt = jetzt;
    if (gedrueckt) {
      seit = millis();
      gesendet = false;
    } else if (!gesendet) {
      ausloesen(false);  // vor Ablauf losgelassen: kurz
    }
  }
  if (gedrueckt && !gesendet && millis() - seit >= LANG_MS) {
    gesendet = true;
    ausloesen(true);  // noch gehalten: lang
  }
  delay(5);
}
```

### Dasselbe mit HTTPS

`ADRESSE` beginnt dann mit `https://`. Oben dazu:

```cpp
#include <WiFiClientSecure.h>

// ISRG Root X1 (Let's Encrypt): Damit geht der Token nur an den echten Server
const char* ROOT_CA = R"PEM(
-----BEGIN CERTIFICATE-----
MIIFazCCA1OgAwIBAgIRAIIQz7DSQONZRGPgu2OCiwAwDQYJKoZIhvcNAQELBQAw
TzELMAkGA1UEBhMCVVMxKTAnBgNVBAoTIEludGVybmV0IFNlY3VyaXR5IFJlc2Vh
cmNoIEdyb3VwMRUwEwYDVQQDEwxJU1JHIFJvb3QgWDEwHhcNMTUwNjA0MTEwNDM4
WhcNMzUwNjA0MTEwNDM4WjBPMQswCQYDVQQGEwJVUzEpMCcGA1UEChMgSW50ZXJu
ZXQgU2VjdXJpdHkgUmVzZWFyY2ggR3JvdXAxFTATBgNVBAMTDElTUkcgUm9vdCBY
MTCCAiIwDQYJKoZIhvcNAQEBBQADggIPADCCAgoCggIBAK3oJHP0FDfzm54rVygc
h77ct984kIxuPOZXoHj3dcKi/vVqbvYATyjb3miGbESTtrFj/RQSa78f0uoxmyF+
0TM8ukj13Xnfs7j/EvEhmkvBioZxaUpmZmyPfjxwv60pIgbz5MDmgK7iS4+3mX6U
A5/TR5d8mUgjU+g4rk8Kb4Mu0UlXjIB0ttov0DiNewNwIRt18jA8+o+u3dpjq+sW
T8KOEUt+zwvo/7V3LvSye0rgTBIlDHCNAymg4VMk7BPZ7hm/ELNKjD+Jo2FR3qyH
B5T0Y3HsLuJvW5iB4YlcNHlsdu87kGJ55tukmi8mxdAQ4Q7e2RCOFvu396j3x+UC
B5iPNgiV5+I3lg02dZ77DnKxHZu8A/lJBdiB3QW0KtZB6awBdpUKD9jf1b0SHzUv
KBds0pjBqAlkd25HN7rOrFleaJ1/ctaJxQZBKT5ZPt0m9STJEadao0xAH0ahmbWn
OlFuhjuefXKnEgV4We0+UXgVCwOPjdAvBbI+e0ocS3MFEvzG6uBQE3xDk3SzynTn
jh8BCNAw1FtxNrQHusEwMFxIt4I7mKZ9YIqioymCzLq9gwQbooMDQaHWBfEbwrbw
qHyGO0aoSCqI3Haadr8faqU9GY/rOPNk3sgrDQoo//fb4hVC1CLQJ13hef4Y53CI
rU7m2Ys6xt0nUW7/vGT1M0NPAgMBAAGjQjBAMA4GA1UdDwEB/wQEAwIBBjAPBgNV
HRMBAf8EBTADAQH/MB0GA1UdDgQWBBR5tFnme7bl5AFzgAiIyBpY9umbbjANBgkq
hkiG9w0BAQsFAAOCAgEAVR9YqbyyqFDQDLHYGmkgJykIrGF1XIpu+ILlaS/V9lZL
ubhzEFnTIZd+50xx+7LSYK05qAvqFyFWhfFQDlnrzuBZ6brJFe+GnY+EgPbk6ZGQ
3BebYhtF8GaV0nxvwuo77x/Py9auJ/GpsMiu/X1+mvoiBOv/2X/qkSsisRcOj/KK
NFtY2PwByVS5uCbMiogziUwthDyC3+6WVwW6LLv3xLfHTjuCvjHIInNzktHCgKQ5
ORAzI4JMPJ+GslWYHb4phowim57iaztXOoJwTdwJx4nLCgdNbOhdjsnvzqvHu7Ur
TkXWStAmzOVyyghqpZXjFaH3pO3JLF+l+/+sKAIuvtd7u+Nxe5AW0wdeRlN8NwdC
jNPElpzVmbUq4JUagEiuTDkHzsxHpFKVK7q4+63SM1N95R1NbdWhscdCb+ZAJzVc
oyi3B43njTOQ5yOf+1CceWxG1bQVs5ZufpsMljq4Ui0/1lvh+wjChP4kqKOJ2qxq
4RgqsahDYVvTH9w7jXbyLeiNdd8XM2w9U/t7y0Ff/9yi0GE44Za4rF2LN9d11TPA
mRGunUHBcnWEvgJBQl9nJEiU0Zsnvgc/ubhPgXRR4Xq37Z0j4r7g1SgEEzwxA57d
emyPxgcYxn/eR44/KJ4EBs+lVDR3veyJm+kXQ99b21/+jh5Xos1AnX5iItreGCc=
-----END CERTIFICATE-----
)PEM";
```

Und in `ausloesen()` statt `WiFiClient client;`:

```cpp
  WiFiClientSecure client;
  client.setCACert(ROOT_CA);
```
