# Schnittstelle: Vermeldungen als Entwürfe in die Gemeinde-App

Stand: 16. November 2026 · Version 1 · Gegenstück in der App:
`Church_Tool/backend/apps/vermeldungen/README.md` (gleicher Vertrag, Sicht des Empfängers).

## Ablauf

1. **Stopp.** `POST /api/sessions/stop` (API) stößt nach den Schnittkanten im Hintergrund
   `vermeldungs_suche.im_hintergrund()` an. Der Stopp wartet nicht darauf.
2. **Wo gesucht wird** (`api/vermeldungs_suche.py`, `bereiche()`):
   - ab dem Ende der **letzten Predigt** minus 30 s bis zum Aufnahmeende (`grund: nachlauf`);
   - ohne Predigt ab dem Ende des letzten Beitrags, der exportiert wird; ohne Marker ab 0;
   - zusätzlich jeder Track *Vermeldungen*, 30 s Polster davor und danach (`grund: marker`).
3. **Suchen** (Audio-Dienst, `POST /api/session/vermeldungen/suchen`,
   `audio_service/vermeldungen.py`, `finde()`):
   - das Live-Transkript des Nachlaufs in Stücken von 60 s; „Amen.“-Rauschen und wiederholte
     Liedzeilen fallen weg;
   - je Stück der kurze Check „ist das eine Vermeldung?“ (Ollama, JSON `{"vermeldung": bool}`);
     Marker-Bereiche ohne Check;
   - die Treffer ±30 s zu Blöcken zusammengelegt und **aus der WAV neu verschriftet**
     (whisper-server, am Stück) — das Live-Transkript zerreißt Sätze an seinen
     10-s-Häppchen; fällt whisper aus, nimmt die Suche das Live-Transkript;
   - `lies()` zieht die Einträge heraus, wie bisher mit **Beleg-Prüfung** (wörtliches Zitat
     muss im Text stehen) und **Datum gegen den Tag des Gottesdienstes**;
   - je Eintrag die Lage des Zitats in der Aufnahme (`beleg_von_s`/`beleg_bis_s`).
   Steht nichts da, ist das Ergebnis leer — zu früh gestoppt ist kein Fehler.
4. **Einreichen** (`einreichen()`): ein Aufruf an die App mit allen Einträgen und je einer
   Hörprobe (MP3 mono 64 kbit/s, ±10 s um das Zitat, höchstens 60 s).
5. **Prüfen** in der App unter *Verwaltung → Vermeldungen* — nur Admins. Übernehmen macht
   daraus einen Kalendertermin bzw. eine Ankündigung; vorher ist nichts öffentlich.
6. **Stand** in Akouo: Tabelle `vermeldung_stand` (keine Migration — die API legt fehlende
   Tabellen selbst an; die Tabelle gibt es seit Oktober). Die Segmentliste zeigt ihn als
   Info: *3 Vermeldungen als Entwurf an die App geschickt · In der App prüfen*.

## Aufruf an die App

Anmeldung wie beim Online-Stellen: `POST {ONLINE_API_URL}/api/auth/login/` mit
`ONLINE_API_EMAIL`/`ONLINE_API_PASSWORT` aus `audio_service/.env`, dann
`Authorization: Bearer <access>`. Das Konto muss ein Admin-Konto sein (ist es schon, der
Archiv-Sammelimport verlangt das ebenso). Den Speicher (`ONLINE_S3_*`) braucht dieser Weg
nicht — die Hörproben gehen über die App.

`POST /api/vermeldungen/einreichen/` — `multipart/form-data`:

- `daten`: JSON, siehe unten
- `audio_<i>`: Hörprobe zu Eintrag `i` (optional, `audio/mpeg`, ≤ 2 MB)

Ohne Hörproben derselbe JSON-Körper als `application/json`.

```json
{
  "quelle": {"system": "akouo", "session": 37, "datum": "2026-11-08",
             "beginn": "2026-11-08T16:42:23", "gottesdienst": "Sonntagabend",
             "thema": "", "tageszeit": "abends"},
  "eintraege": [
    {"art": "termin", "titel": "Bibelstunde", "text": "…", "wann": "am Dienstag 19 Uhr",
     "datum": "2026-11-10", "uhrzeit": "19:00", "ende": "", "ort": "",
     "tageszeit": "abends", "beleg": "…wörtlich…", "beleg_von_s": 4495.2,
     "beleg_bis_s": 4504.0, "pruefen": false}
  ]
}
```

| Feld | Bedeutung |
|---|---|
| `quelle.session` | Session-ID in Akouo; `system:session` (`akouo:37`) ist der Schlüssel der Quelle in der App |
| `quelle.datum` | Tag des Gottesdienstes |
| `art` | `termin`, `thema` (Thema/Anlass eines kommenden Gottesdienstes), `hinweis`, `gebetsanliegen` |
| `datum`/`uhrzeit`/`ende` | `YYYY-MM-DD` bzw. `HH:MM`, `""` = unbekannt |
| `beleg` | wörtliches Zitat, von Akouo gegen das Transkript geprüft |
| `beleg_von_s`/`beleg_bis_s` | Sekunden ab Aufnahmebeginn, `null` wenn nicht gefunden |
| `pruefen` | Datum/Uhrzeit unsicher |

Antwort `200`: `{"quelle": "akouo:37", "pruefen_pfad": "/verwaltung/vermeldungen",
"eintraege": [{"index": 0, "id": "…", "status": "neu" | "vorhanden" | "erledigt" | "fehler", …}]}`.

- `neu`: als Entwurf angelegt (`audio`: Hörprobe gespeichert ja/nein)
- `vorhanden`: liegt schon als offener Entwurf vor
- `erledigt`: wurde schon übernommen oder verworfen — kommt nicht wieder
- `fehler`: dieser Eintrag ungültig, die übrigen sind angekommen

**Idempotent:** Die App erkennt einen Eintrag an Quelle + Belegzitat (ohne Satzzeichen und
Großschreibung) und an Art + Datum + ähnlichem Titel über Gottesdienste derselben Woche —
letzteres nur mit Datum und nie bei Gebetsanliegen (sonst wären „Gebet für Bruder A“ und
„… Bruder B“ dasselbe).
„Neu suchen“ und ein zweiter Lauf sind also gefahrlos.

## Status in `vermeldung_stand`

| Status | Bedeutung | Karte |
|---|---|---|
| `suche` | läuft (älter als 45 min: gilt als abgebrochen) | *Sucht die Vermeldungen…* |
| `keine` | nichts gefunden | *Keine Vermeldungen gefunden* |
| `gesendet` | eingereicht | *n Vermeldungen als Entwurf an die App geschickt*, Link |
| `nicht_eingerichtet` | gefunden, aber `ONLINE_API_*` fehlt | gelb |
| `fehler` | Sprachmodell/Audio-Dienst/App nicht erreichbar | rot, *Neu suchen* |
| `gelesen`, `hochgeladen`, … | Stände von vor dem 16.11.2026 | *Noch auf dem alten Weg gelesen* |

## Nie als Audio

Vermeldungen gehen in keinen Export: kein NAS, keine Station, keine Aufnahme in der App.
Abgesichert an jeder Stelle — `routers/segments.py` (409, auch einzeln), `routers/export_check.py`
und `_build_segments` (nie `exportieren`, auch wenn die Beitragsart umgestellt wird),
`api/online.py` (`eintrag()` gibt `None`) und im Audio-Dienst `segment-export` (422 bei Typ
oder Dateiname *Vermeldungen*). Die Gesamt-MP3 (`aufnahme.mp3`) enthält sie weiterhin; sie
bleibt im Sessionordner und wird nirgends hochgeladen.
