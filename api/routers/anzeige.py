"""Chorbildschirm: der Nachbau der Liedanzeige auf dem Mini-Rechner im Chor.

Der Dirigent tippt Liednummern, schaltet mit F-Tasten den Modus und blättert durch sein
Programm. Bedient wird nur mit der Tastatur, angezeigt im Browser im Vollbild — die Seite
selbst hält alles, was auf dem Bildschirm steht. Hierher kommen nur die Dinge, die bleiben
sollen: die Programme, der Verlauf und der Punkt, auf dem der Dirigent steht.

Der Punkt geht weiter an die Automatik. Die Anzeige darf daran aber nie hängen: Ist der
Audio-Dienst nicht erreichbar, blättert der Dirigent trotzdem weiter.

Stehen mehrere Bildschirme da (oder tippt jemand an einem zweiten Rechner), zeigen alle
dasselbe: Jede Seite schickt ihren Stand hierher, Akouo reicht ihn an die anderen weiter.
"""
import asyncio
import hashlib
import json
import logging
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

import anzeige_titel
import app_programm
import chor_programm
import einstellungen
import typen
from database import AsyncSessionLocal, get_db
from models import (AnzeigeProtokoll, AnzeigeVerlauf, AnzeigeZeiger, AppRueckmeldung, ChorProgramm,
                    RecordingSession, SprecherErkennung)
from sprache import uebersetze
from vorlagen import templates

router = APIRouter(tags=["anzeige"])
_log = logging.getLogger(__name__)

AUDIO_SERVICE_URL = os.environ.get("AUDIO_SERVICE_URL", "http://127.0.0.1:8001")
MAX_PDF_BYTES = 10 * 1024 * 1024
# Mehr braucht die Auswahl am Bildschirm nicht; ältere bleiben in der Datenbank.
LISTE_MAX = 30


def _einstellungen_fuer_seite(werte: dict) -> dict:
    """Nur die Werte des Chorbildschirms, ohne Präfix — die Seite sieht nichts anderes."""
    return {k.removeprefix("anzeige_"): v for k, v in werte.items() if k.startswith("anzeige_")}


def _kennung(cfg: dict) -> str:
    """Fingerabdruck der Einstellungen — ändert er sich, lädt jede offene Seite neu."""
    roh = json.dumps(cfg, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(roh.encode()).hexdigest()[:12]


@router.get("/anzeige", response_class=HTMLResponse, include_in_schema=False)
async def anzeige_seite(request: Request, db: AsyncSession = Depends(get_db)):
    cfg = _einstellungen_fuer_seite(await einstellungen.alle_lesen(db))
    return templates.TemplateResponse(
        "anzeige.html", {"request": request, "einstellungen": cfg, "kennung": _kennung(cfg),
                         "spiegel": request.query_params.get("spiegel") == "1"})


@router.get("/tontechnik-liedanzeige", response_class=HTMLResponse, include_in_schema=False)
async def tontechnik_liedanzeige(request: Request):
    """Für den Platz der Tontechnik: der Chorbildschirm als Spiegel, daneben alle Angaben
    zum Programmpunkt, auf dem der Dirigent steht."""
    return templates.TemplateResponse("tontechnik_liedanzeige.html", {"request": request})


# ─── Gemeinsamer Bildschirmstand ─────────────────────────────────────────────

# Ein Stand ist Text, Modus, Ansicht und das offene Programm — ein paar Kilobyte.
STAND_MAX_BYTES = 256 * 1024
# So oft kommt ein Lebenszeichen, auch wenn niemand tippt; dabei wird auch geschaut, ob
# sich die Einstellungen geändert haben.
PULS_S = 15.0


class Bildschirm:
    """Was gerade auf dem Chorbildschirm steht, für alle Seiten zugleich.

    Nur im Speicher: Nach einem Neustart der API schickt die erste Seite, die sich meldet,
    ihren Stand — jede Seite merkt ihn sich ohnehin selbst. Letzter gewinnt; zwei Leute,
    die gleichzeitig tippen, gibt es am Chorbildschirm nicht."""

    def __init__(self) -> None:
        self.stand: Optional[dict] = None
        self.version = 0
        self.quelle: Optional[str] = None
        self.folge = 0
        self._folge: dict[str, int] = {}
        self._abos: set[asyncio.Queue] = set()
        # Text, den die Tontechnik über alles legt („Bitte aufstehen“) — None = nichts.
        self.einblendung: Optional[str] = None

    def einblenden(self, text: Optional[str]) -> None:
        self.einblendung = text or None
        self._verteilen(("einblendung", self.einblendung))

    def setzen(self, stand: dict, quelle: str, folge: int) -> bool:
        # Anfragen einer Seite können sich überholen — eine ältere darf die neuere nicht
        # überschreiben.
        if folge <= self._folge.get(quelle, -1):
            return False
        self._folge[quelle] = folge
        self.stand, self.quelle, self.folge = stand, quelle, folge
        self.version += 1
        self._verteilen(("stand", self.nachricht()))
        return True

    def nachricht(self) -> dict:
        return {"version": self.version, "quelle": self.quelle, "folge": self.folge, "stand": self.stand}

    def abonnieren(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=50)
        self._abos.add(q)
        return q

    def abbestellen(self, q: asyncio.Queue) -> None:
        self._abos.discard(q)

    def _verteilen(self, ereignis: tuple) -> None:
        for q in list(self._abos):
            try:
                q.put_nowait(ereignis)
            except asyncio.QueueFull:
                # Eine Seite, die nicht mehr abholt, ist weg — sie meldet sich neu.
                self._abos.discard(q)


bildschirm = Bildschirm()


class StandMeldung(BaseModel):
    quelle: str
    folge: int
    stand: dict[str, Any]


@router.get("/api/anzeige/stand")
async def stand_lesen() -> dict:
    return bildschirm.nachricht()


class Einblendung(BaseModel):
    text: str = ""


EINBLENDUNG_MAX_ZEICHEN = 500


@router.get("/api/anzeige/einblendung")
async def einblendung_lesen() -> dict:
    return {"text": bildschirm.einblendung}


@router.post("/api/anzeige/einblendung")
async def einblendung_setzen(e: Einblendung) -> dict:
    """Tontechnik legt einen Text über den Chorbildschirm; leerer Text blendet ihn aus."""
    text = e.text.strip()
    if len(text) > EINBLENDUNG_MAX_ZEICHEN:
        raise HTTPException(status_code=413, detail=uebersetze("Der Text ist zu lang"))
    bildschirm.einblenden(text)
    return {"text": bildschirm.einblendung}


@router.post("/api/anzeige/stand")
async def stand_setzen(m: StandMeldung, db: AsyncSession = Depends(get_db)) -> dict:
    if len(json.dumps(m.stand, ensure_ascii=False)) > STAND_MAX_BYTES:
        raise HTTPException(status_code=413, detail=uebersetze("Die Datei ist zu groß"))
    angenommen = bildschirm.setzen(m.stand, m.quelle[:64], m.folge)
    if angenommen:
        await protokollieren(db, m.stand)
    return {"version": bildschirm.version, "angenommen": angenommen}


_zuletzt_protokolliert: Optional[tuple] = None


async def protokollieren(db: AsyncSession, stand: dict) -> None:
    """Hält fest, was jetzt am Chorbildschirm zu sehen ist — nur wenn sich der Inhalt
    ändert (der Dirigent blättert, tippt, schaltet auf die Uhr). Daraus heißen die Tracks;
    scheitert es, zeigt der Bildschirm trotzdem weiter an."""
    global _zuletzt_protokolliert
    i = anzeige_titel.inhalt(stand)
    schluessel = (i["ansicht"] if not i["text"] else "", i["text"], i["programm_id"], i["punkt_index"])
    if schluessel == _zuletzt_protokolliert:
        return
    try:
        db.add(AnzeigeProtokoll(am=datetime.now(), **i))
        await db.commit()
        _zuletzt_protokolliert = schluessel
    except SQLAlchemyError as fehler:
        await db.rollback()
        _log.warning("Anzeige-Protokoll: %s", type(fehler).__name__)


async def _kennung_lesen() -> Optional[str]:
    try:
        async with AsyncSessionLocal() as db:
            return _kennung(_einstellungen_fuer_seite(await einstellungen.alle_lesen(db)))
    except SQLAlchemyError:
        return None


def _sse(art: str, daten: Any) -> str:
    return f"event: {art}\ndata: {json.dumps(daten, ensure_ascii=False)}\n\n"


@router.get("/api/anzeige/ereignisse")
async def ereignisse(request: Request) -> StreamingResponse:
    """Server-Sent Events: jeder neue Stand, dazu alle 15 s der Fingerabdruck der Einstellungen."""
    q = bildschirm.abonnieren()

    async def strom():
        try:
            yield _sse("stand", bildschirm.nachricht())
            yield _sse("einblendung", bildschirm.einblendung)
            kennung = await _kennung_lesen()
            if kennung:
                yield _sse("einstellungen", kennung)
            while not await request.is_disconnected():
                try:
                    art, daten = await asyncio.wait_for(q.get(), timeout=PULS_S)
                    yield _sse(art, daten)
                except asyncio.TimeoutError:
                    kennung = await _kennung_lesen()
                    yield _sse("einstellungen", kennung) if kennung else _sse("puls", True)
        finally:
            bildschirm.abbestellen(q)

    return StreamingResponse(strom(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _kurz(p: ChorProgramm) -> dict:
    return {"id": p.id, "name": p.name, "am": p.am.isoformat() if p.am else None,
            "herkunft": p.herkunft or "pdf", "datum": p.datum.isoformat() if p.datum else None,
            "zeit": p.zeit, "app_id": p.app_id, "geaendert": p.app_geaendert}


def _voll(p: ChorProgramm) -> dict:
    return {**_kurz(p), "punkte": json.loads(p.punkte or "[]")}


@router.get("/api/anzeige/programme")
async def programme(db: AsyncSession = Depends(get_db)) -> list:
    q = await db.execute(select(ChorProgramm).order_by(ChorProgramm.am.desc(), ChorProgramm.id.desc())
                         .limit(LISTE_MAX))
    return [_kurz(p) for p in q.scalars()]


@router.get("/api/anzeige/programme/{programm_id}")
async def programm(programm_id: int, db: AsyncSession = Depends(get_db)) -> dict:
    p = await db.get(ChorProgramm, programm_id)
    if p is None:
        raise HTTPException(status_code=404, detail=uebersetze("Programm nicht gefunden"))
    return _voll(p)


@router.post("/api/anzeige/programme")
async def programm_hochladen(datei: UploadFile = File(...), db: AsyncSession = Depends(get_db)) -> dict:
    """Eine PDF lesen und als Programm speichern — vom Stick am Mini-Rechner."""
    inhalt = await datei.read(MAX_PDF_BYTES + 1)
    if len(inhalt) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail=uebersetze("Die Datei ist zu groß"))
    try:
        roh = chor_programm.zeilen_aus_pdf(inhalt)
    except ValueError:
        raise HTTPException(status_code=422, detail=uebersetze("Die PDF lässt sich nicht lesen"))
    klammern = (await einstellungen.alle_lesen(db))["anzeige_klammern"]
    punkte = chor_programm.programm_lesen(roh, klammern, typen.aktuell.beitragsarten)
    if not punkte:
        # Ein Scan oder eine leere Seite: kein Text, also nichts anzuzeigen
        raise HTTPException(status_code=422, detail=uebersetze("In der PDF steht kein lesbarer Text"))
    name = os.path.splitext(os.path.basename(datei.filename or ""))[0] or uebersetze("Programm")
    p = ChorProgramm(name=name, punkte=json.dumps(punkte, ensure_ascii=False), klammern=klammern)
    db.add(p)
    await db.commit()
    await db.refresh(p)
    return _voll(p)


# Was die Tontechnik-Liedanzeige zu einem Punkt zeigt — in dieser Reihenfolge.
DETAIL_FELDER = (
    ("art", "Art"), ("titel", "Titel"), ("ensemble", "Ensemble"), ("mitwirkende", "Mitwirkende"),
    ("zusatz", "Zusatz auf der Anzeige"), ("liednummer", "Lied"), ("dauer", "Dauer"),
    ("beschreibung", "Beschreibung"), ("notizen", "Notizen"),
)


def _dauer(sekunden) -> str:
    try:
        s = int(sekunden or 0)
    except (TypeError, ValueError):
        return ""
    return f"{s // 60}:{s % 60:02d} min" if s > 0 else ""


def punkt_details(p: ChorProgramm, index: int) -> dict:
    """Alles zu einem Punkt des offenen Programms: was angezeigt wird und — bei einem
    App-Programm — was der Dirigent dazu eingetragen hat."""
    punkte = json.loads(p.punkte or "[]")
    if not 0 <= index < len(punkte):
        raise HTTPException(status_code=404, detail=uebersetze("Programmpunkt nicht gefunden"))
    punkt = punkte[index]
    werte: dict[str, str] = {"art": punkt.get("typ") or "", "titel": punkt.get("titel") or ""}
    if (p.herkunft or "pdf") == "app" and p.roh:
        roh = json.loads(p.roh)
        app_punkt = next((x for x in roh.get("punkte") or []
                          if isinstance(x, dict) and x.get("id") == punkt.get("id")), None)
        if app_punkt:
            stueck = app_punkt.get("stueck") if isinstance(app_punkt.get("stueck"), dict) else {}
            nummer = " ".join(str(v) for v in (app_punkt.get("sammlung") or stueck.get("sammlung"),
                                               app_punkt.get("nummer") or stueck.get("nummer")) if v)
            if stueck.get("titel") and stueck.get("titel") != app_punkt.get("titel"):
                nummer = f"{nummer} – {stueck['titel']}" if nummer else stueck["titel"]
            werte.update({
                "art": app_punkt.get("art") or werte["art"],
                "titel": app_punkt.get("titel") or werte["titel"],
                "ensemble": app_punkt.get("ensemble") or "",
                "mitwirkende": app_punkt.get("mitwirkende") or "",
                "zusatz": app_punkt.get("zusatz") or "",
                "liednummer": nummer,
                "dauer": _dauer(app_punkt.get("dauer_s")),
                "beschreibung": app_punkt.get("beschreibung") or "",
                "notizen": app_punkt.get("notizen") or "",
            })
            for feld in ("hinweis", "besetzung"):
                if stueck.get(feld):
                    werte["liednummer"] = f"{werte['liednummer']} ({stueck[feld]})".strip()
    felder = [{"feld": k, "name": uebersetze(name), "wert": str(werte[k]).strip()}
              for k, name in DETAIL_FELDER if str(werte.get(k) or "").strip()]
    return {
        "programm": {"id": p.id, "name": p.name, "herkunft": p.herkunft or "pdf",
                     "datum": p.datum.isoformat() if p.datum else None, "zeit": p.zeit},
        "index": index, "anzahl": len(punkte),
        "anzeige": punkt.get("voll") or punkt.get("kurz") or "",
        "trackname": anzeige_titel.punkt_titel(punkt),
        "felder": felder,
        "naechster": (punkte[index + 1].get("voll") or punkte[index + 1].get("kurz") or "")
                     if index + 1 < len(punkte) else None,
    }


@router.get("/api/anzeige/programme/{programm_id}/punkte/{index}")
async def punkt(programm_id: int, index: int, db: AsyncSession = Depends(get_db)) -> dict:
    p = await db.get(ChorProgramm, programm_id)
    if p is None:
        raise HTTPException(status_code=404, detail=uebersetze("Programm nicht gefunden"))
    return punkt_details(p, index)


@router.get("/api/anzeige/prediger")
async def prediger(db: AsyncSession = Depends(get_db)) -> dict:
    """Der zuletzt geprüfte Prediger der laufenden Aufnahme (Stimmerkennung) — für die
    Tontechnik-Liedanzeige. Ohne laufende Aufnahme oder ohne Versuch: leer."""
    s = (await db.execute(select(RecordingSession).where(
        RecordingSession.status.in_(["recording", "paused"]))
        .order_by(RecordingSession.started_at.desc()))).scalars().first()
    if s is None:
        return {"erkennung": None}
    e = (await db.execute(select(SprecherErkennung).where(SprecherErkennung.session_id == s.id)
                          .order_by(SprecherErkennung.am.desc(), SprecherErkennung.id.desc()))).scalars().first()
    if e is None:
        return {"erkennung": None}
    return {"erkennung": {"name": e.name, "kandidat": e.kandidat, "aehnlichkeit": e.aehnlichkeit,
                          "versuche": e.versuche, "am": e.am.isoformat(timespec="seconds")}}


class Zeiger(BaseModel):
    programm_id: int
    index: Optional[int] = None


def vorgabe(p: ChorProgramm, index: Optional[int]) -> dict:
    """Was der Audio-Dienst als Programm des Dirigenten bekommt.

    PDF: die angezeigten Punkte, Zeiger = Bildschirm-Index. App: das ganze Programm, Zeiger
    = Stelle im ganzen Programm (siehe api/app_programm.py)."""
    punkte = json.loads(p.punkte or "[]")
    if (p.herkunft or "pdf") == "app":
        return {"kennung": app_programm.kennung(p.app_id, p.app_geaendert),
                "eintraege": json.loads(p.ablauf or "[]"),
                "zeiger": app_programm.zeiger_im_ablauf(punkte, index)}
    return {"kennung": f"chor-{p.id}", "eintraege": chor_programm.erwartungen(punkte), "zeiger": index}


async def vorgabe_senden(p: ChorProgramm, index: Optional[int]) -> bool:
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.post(f"{AUDIO_SERVICE_URL}/api/session/programm-vorgabe",
                                  json=vorgabe(p, index))
        return r.status_code == 200
    except httpx.HTTPError as fehler:
        _log.info("Programm des Dirigenten nicht an den Audio-Dienst: %s", type(fehler).__name__)
        return False


@router.post("/api/anzeige/zeiger")
async def zeiger(z: Zeiger, db: AsyncSession = Depends(get_db)) -> dict:
    """Der Dirigent hat ein Programm geöffnet oder darin geblättert.

    Schickt das ganze Programm jedes Mal mit: Der Audio-Dienst hält es nur im Speicher,
    und nach einem Neustart soll es mit dem nächsten Schritt wieder da sein, ohne dass
    jemand etwas tun muss.

    Jeder Schritt wird außerdem mit Uhrzeit festgehalten — daraus entsteht nach dem
    Gottesdienst die Rückmeldung an die App, was wirklich dran war."""
    p = await db.get(ChorProgramm, z.programm_id)
    if p is None:
        raise HTTPException(status_code=404, detail=uebersetze("Programm nicht gefunden"))
    if z.index is not None:
        aus_app = (p.herkunft or "pdf") == "app"
        db.add(AnzeigeZeiger(
            programm_id=p.id, index=z.index, am=datetime.now(),
            app_programm_id=p.app_id if aus_app else None,
            punkt_id=app_programm.punkt_id(json.loads(p.punkte or "[]"), z.index) if aus_app else None))
        await db.commit()
    werte = await einstellungen.alle_lesen(db)
    if not werte["anzeige_programm_automatik"]:
        return {"automatik": False}
    return {"automatik": await vorgabe_senden(p, z.index)}


# ─── Programme aus der Gemeinde-App ──────────────────────────────────────────
# Abgeholt wird beim Öffnen des Chorbildschirms, alle fünf Minuten danach, beim Start
# einer Aufnahme und auf Wunsch aus der Programmauswahl (F8). Jedes App-Programm liegt als
# eine Zeile in chor_programme — das ist zugleich der Zwischenspeicher ohne Internet.

APP_AUTOMATISCH = os.environ.get("APP_PROGRAMM_AUTO", "1") != "0"
RUECKMELDUNG_MAX_VERSUCHE = 20
_aufgaben: set = set()


async def _app_programme_holen(datum: date) -> Optional[list]:
    """Die veröffentlichten Programme des Tages — oder None ohne App (offline, nicht eingerichtet)."""
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(f"{AUDIO_SERVICE_URL}/api/online/programme",
                                 params={"datum": datum.isoformat()})
        if r.status_code != 200:
            _log.info("Programme aus der App: Audio-Dienst antwortet %s", r.status_code)
            return None
        programme = r.json().get("programme")
        return programme if isinstance(programme, list) else None
    except (httpx.HTTPError, ValueError) as fehler:
        _log.info("Programme aus der App nicht erreichbar: %s", type(fehler).__name__)
        return None


async def _app_speichern(db: AsyncSession, roh: dict) -> tuple[ChorProgramm, bool]:
    """Ein App-Programm übernehmen. Gibt (Zeile, geändert) zurück; unverändert wird nichts geschrieben."""
    app_id = int(roh["id"])
    q = await db.execute(select(ChorProgramm).where(ChorProgramm.herkunft == "app",
                                                    ChorProgramm.app_id == app_id))
    p = q.scalars().first()
    geaendert = str(roh.get("geaendert") or "")
    if p is not None and p.app_geaendert == geaendert and p.roh:
        return p, False
    arten = typen.aktuell.beitragsarten
    try:
        tag = date.fromisoformat(str(roh.get("datum") or ""))
    except ValueError:
        tag = None
    werte = {
        "name": app_programm.name(roh),
        "punkte": json.dumps(app_programm.anzeige_punkte(roh, arten), ensure_ascii=False),
        "ablauf": json.dumps(app_programm.ablauf(roh, arten), ensure_ascii=False),
        "app_geaendert": geaendert, "datum": tag, "zeit": str(roh.get("zeit") or "")[:5] or None,
        "roh": json.dumps(roh, ensure_ascii=False),
    }
    if p is None:
        p = ChorProgramm(herkunft="app", app_id=app_id, **werte)
        db.add(p)
    else:
        for k, v in werte.items():
            setattr(p, k, v)
    await db.commit()
    await db.refresh(p)
    return p, True


def _lokaler_tag(am: Optional[datetime]) -> Optional[date]:
    """`am` steht von SQLite in UTC da (CURRENT_TIMESTAMP)."""
    return am.replace(tzinfo=timezone.utc).astimezone().date() if am else None


async def _pdf_am_tag(db: AsyncSession, tag: date) -> Optional[ChorProgramm]:
    """Eine PDF, die an diesem Tag von Hand geöffnet wurde — sie geht dem App-Programm vor."""
    q = await db.execute(select(ChorProgramm).where(ChorProgramm.herkunft != "app")
                         .order_by(ChorProgramm.am.desc()).limit(LISTE_MAX))
    return next((p for p in q.scalars() if _lokaler_tag(p.am) == tag), None)


async def aus_app_laden(db: AsyncSession, tag: date, jetzt: Optional[datetime] = None) -> dict:
    """Holen, speichern, eins auswählen. Ohne Internet: was vom letzten Mal gespeichert ist."""
    jetzt = jetzt or datetime.now()
    roh = await _app_programme_holen(tag)
    geaendert = False
    if roh is not None:
        for eintrag in roh:
            if isinstance(eintrag, dict) and eintrag.get("id") is not None and eintrag.get("datum") == tag.isoformat():
                _, neu = await _app_speichern(db, eintrag)
                geaendert = geaendert or neu
    q = await db.execute(select(ChorProgramm).where(ChorProgramm.herkunft == "app",
                                                    ChorProgramm.datum == tag))
    am_tag = list(q.scalars())
    if roh is not None:
        # Was die App nicht mehr liefert, ist zurückgezogen — nicht mehr anbieten
        noch_da = {int(e["id"]) for e in roh if isinstance(e, dict) and e.get("id") is not None}
        am_tag = [p for p in am_tag if p.app_id in noch_da]
    gewaehlt_roh = app_programm.waehlen([{"id": p.id, "zeit": p.zeit} for p in am_tag], jetzt)
    gewaehlt = next((p for p in am_tag if gewaehlt_roh and p.id == gewaehlt_roh["id"]), None)
    pdf = await _pdf_am_tag(db, tag)
    return {
        "programm": _voll(gewaehlt) if gewaehlt else None,
        "programme": [_kurz(p) for p in am_tag],
        "offline": roh is None,
        "geaendert": geaendert,
        # Von Hand geöffnete PDF desselben Tages gewinnt: nicht von selbst umschalten
        "oeffnen": gewaehlt is not None and pdf is None,
        "vorrang": "pdf" if pdf is not None else None,
    }


# ─── Auswahl am Chorbildschirm (F8) ─────────────────────────────────────────
# Oben die Programme von heute, darunter die kommenden; alles Vergangene im Archiv.

VORAUS_TAGE = 13            # heute + 13 = 14 Tage, mehr gibt die App auf einmal nicht her
ARCHIV_MAX = 300


async def _app_programme_bereich(von: date, bis: date) -> Optional[list]:
    """Die veröffentlichten Programme von–bis — oder None ohne App (offline, nicht eingerichtet)."""
    return await _app_programme_abfragen({"von": von.isoformat(), "bis": bis.isoformat()})


async def _app_programme_archiv(vor: date) -> Optional[list]:
    """Die letzten veröffentlichten Programme vor einem Tag — oder None ohne App."""
    return await _app_programme_abfragen({"vor": vor.isoformat(), "anzahl": ARCHIV_MAX})


async def _app_programme_abfragen(params: dict) -> Optional[list]:
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(f"{AUDIO_SERVICE_URL}/api/online/programme", params=params)
        if r.status_code != 200:
            _log.info("Programme aus der App: Audio-Dienst antwortet %s", r.status_code)
            return None
        programme = r.json().get("programme")
        return programme if isinstance(programme, list) else None
    except (httpx.HTTPError, ValueError) as fehler:
        _log.info("Programme aus der App nicht erreichbar: %s", type(fehler).__name__)
        return None


def _tag(p: ChorProgramm) -> Optional[date]:
    """Der Tag eines Programms: aus der App das Gottesdienstdatum, sonst der Tag des Öffnens."""
    return p.datum if (p.herkunft or "pdf") == "app" and p.datum else _lokaler_tag(p.am)


@router.get("/api/anzeige/auswahl")
async def auswahl(holen: bool = False, archiv: bool = False,
                  db: AsyncSession = Depends(get_db)) -> dict:
    """Die Liste hinter F8. `holen`: vorher die nächsten zwei Wochen aus der App holen.

    Ohne `archiv`: heute (nach Uhrzeit) und die kommenden Tage, `vorschlag` ist das
    Programm von heute, dessen Beginn am nächsten liegt. Mit `archiv`: alles Vergangene,
    das Neueste zuerst."""
    heute = date.today()
    offline = None
    zurueckgezogen: set[int] = set()
    if holen and archiv:
        roh = await _app_programme_archiv(heute)
        offline = roh is None
        for eintrag in roh or []:
            if isinstance(eintrag, dict) and eintrag.get("id") is not None:
                await _app_speichern(db, eintrag)
    if holen and not archiv:
        bis = heute + timedelta(days=VORAUS_TAGE)
        roh = await _app_programme_bereich(heute, bis)
        offline = roh is None
        if roh is not None:
            gueltig = [e for e in roh if isinstance(e, dict) and e.get("id") is not None]
            for eintrag in gueltig:
                await _app_speichern(db, eintrag)
            noch_da = {int(e["id"]) for e in gueltig}
            q = await db.execute(select(ChorProgramm).where(
                ChorProgramm.herkunft == "app", ChorProgramm.datum >= heute, ChorProgramm.datum <= bis))
            # Was die App nicht mehr liefert, ist zurückgezogen — nicht mehr anbieten
            zurueckgezogen = {p.id for p in q.scalars() if p.app_id not in noch_da}
    q = await db.execute(select(ChorProgramm).order_by(ChorProgramm.am.desc(), ChorProgramm.id.desc()))
    alle = [(p, _tag(p)) for p in q.scalars() if p.id not in zurueckgezogen]
    vergangen = [(p, t) for p, t in alle if t is not None and t < heute]
    if archiv:
        vergangen.sort(key=lambda x: (x[1], x[0].zeit or ""), reverse=True)
        return {"programme": [{**_kurz(p), "tag": t.isoformat()} for p, t in vergangen[:ARCHIV_MAX]],
                "offline": offline}
    kommend = [(p, t or heute) for p, t in alle if t is None or t >= heute]
    kommend.sort(key=lambda x: (x[1], x[0].zeit or "99:99"))
    am_heute = [p for p, t in kommend if t == heute]
    vorschlag = app_programm.waehlen([{"id": p.id, "zeit": p.zeit} for p in am_heute], datetime.now())
    return {
        "programme": [{**_kurz(p), "tag": t.isoformat()} for p, t in kommend],
        "vorschlag": vorschlag["id"] if vorschlag else None,
        "archiv": len(vergangen),
        "offline": offline,
    }


@router.post("/api/anzeige/programme/aus-app")
async def programme_aus_app(datum: Optional[str] = None, auto: bool = False,
                            db: AsyncSession = Depends(get_db)) -> dict:
    """Programm aus der App laden — von Hand aus der Programmauswahl oder von selbst (auto)."""
    try:
        tag = date.fromisoformat(datum) if datum else date.today()
    except ValueError:
        raise HTTPException(status_code=422, detail=uebersetze("Ungültiges Datum"))
    ergebnis = await aus_app_laden(db, tag)
    if auto:
        im_hintergrund(rueckmeldungen_senden_neu())        # Ausgang nachholen
    return ergebnis


def im_hintergrund(koro) -> None:
    if not APP_AUTOMATISCH:
        koro.close()
        return
    aufgabe = asyncio.get_running_loop().create_task(koro)
    _aufgaben.add(aufgabe)          # sonst räumt der Garbage Collector sie ab
    aufgabe.add_done_callback(_aufgaben.discard)


async def bei_aufnahmestart() -> None:
    """Aufnahme gestartet: App-Programm des Tages holen und der Automatik das Programm geben.

    Steht am Chorbildschirm ein Programm offen, bekommt sie genau das (der Audio-Dienst
    kann es seit einem Neustart vergessen haben). Sonst das App-Programm des Tages, ohne
    Zeiger — die Aufnahmen bekommen dann Art und Titel, auch wenn niemand blättert."""
    try:
        async with AsyncSessionLocal() as db:
            ergebnis = await aus_app_laden(db, date.today())
            if not (await einstellungen.alle_lesen(db))["anzeige_programm_automatik"]:
                return
            stand = bildschirm.stand or {}
            offen = stand.get("programm") if isinstance(stand.get("programm"), dict) else None
            if offen and offen.get("id") is not None:
                p = await db.get(ChorProgramm, int(offen["id"]))
                if p is not None:
                    await vorgabe_senden(p, stand.get("index") if isinstance(stand.get("index"), int) else None)
                    return
            if ergebnis["oeffnen"]:
                p = await db.get(ChorProgramm, ergebnis["programm"]["id"])
                if p is not None:
                    await vorgabe_senden(p, None)
    except (SQLAlchemyError, ValueError, TypeError) as fehler:
        _log.warning("Programm aus der App beim Start: %s", type(fehler).__name__)


# ─── Rückmeldung an die App: was war wirklich dran ───────────────────────────

async def rueckmeldung_vorbereiten(db: AsyncSession, session_id: int) -> int:
    """Nach dem Stopp: je App-Programm des Tages die gezeigten Punkte in den Ausgang legen.

    Erneut aufgerufen ersetzt es die Liste (wie die App je `quelle`). Gibt die Zahl der
    Programme zurück, für die es etwas zu melden gibt."""
    s = await db.get(RecordingSession, session_id)
    if s is None or s.started_at is None:
        return 0
    beginn, ende = s.started_at, s.stopped_at or datetime.now()
    q = await db.execute(select(AnzeigeZeiger).where(AnzeigeZeiger.am <= ende)
                         .order_by(AnzeigeZeiger.am, AnzeigeZeiger.id))
    ereignisse = [(z.am, z.app_programm_id, z.punkt_id) for z in q.scalars()]
    gespielt = app_programm.gespielt(ereignisse, beginn, ende)
    if not gespielt:
        return 0
    # Nur Programme dieses Tages — ein vergessenes von letzter Woche bekommt nichts
    q = await db.execute(select(ChorProgramm).where(ChorProgramm.herkunft == "app",
                                                    ChorProgramm.app_id.in_(list(gespielt))))
    vom_tag = {p.app_id for p in q.scalars() if p.datum in (None, beginn.date(), ende.date())}
    quelle = app_programm.quelle(session_id, beginn)
    zahl = 0
    for app_id, punkte in gespielt.items():
        if app_id not in vom_tag:
            continue
        nutzlast = json.dumps({"quelle": quelle, "punkte": punkte}, ensure_ascii=False)
        q = await db.execute(select(AppRueckmeldung).where(AppRueckmeldung.session_id == session_id,
                                                           AppRueckmeldung.app_programm_id == app_id))
        r = q.scalars().first()
        if r is None:
            db.add(AppRueckmeldung(session_id=session_id, app_programm_id=app_id, nutzlast=nutzlast,
                                   status="offen", versuche=0))
        elif r.nutzlast != nutzlast or r.status == "abgelehnt":
            r.nutzlast, r.status, r.versuche, r.fehler = nutzlast, "offen", 0, None
        zahl += 1
    await db.commit()
    return zahl


async def rueckmeldungen_senden(db: AsyncSession) -> int:
    """Den Ausgang abarbeiten. Ein Fehler bleibt im Ausgang stehen, bis der nächste Versuch klappt."""
    q = await db.execute(select(AppRueckmeldung).where(AppRueckmeldung.status == "offen",
                                                       AppRueckmeldung.versuche < RUECKMELDUNG_MAX_VERSUCHE))
    gesendet = 0
    for r in q.scalars().all():
        r.versuche += 1
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                antwort = await client.post(
                    f"{AUDIO_SERVICE_URL}/api/online/programme/{r.app_programm_id}/gespielt",
                    json=json.loads(r.nutzlast))
            if antwort.status_code == 200:
                r.status, r.fehler, r.gesendet_am = "gesendet", None, datetime.now()
                gesendet += 1
            elif antwort.status_code == 422:
                r.status, r.fehler = "abgelehnt", f"HTTP {antwort.status_code}"
            else:
                r.fehler = f"HTTP {antwort.status_code}"
        except httpx.HTTPError as fehler:
            r.fehler = type(fehler).__name__
        await db.commit()
        if r.status != "gesendet":
            _log.info("Rückmeldung an die App (Programm %s): %s", r.app_programm_id, r.fehler)
    return gesendet


async def rueckmeldungen_senden_neu() -> None:
    try:
        async with AsyncSessionLocal() as db:
            await rueckmeldungen_senden(db)
    except SQLAlchemyError as fehler:
        _log.warning("Rückmeldung an die App: %s", type(fehler).__name__)


async def nach_aufnahme(session_id: int) -> None:
    """Hook für den Stopp — darf nie etwas am Stopp scheitern lassen."""
    try:
        async with AsyncSessionLocal() as db:
            if await rueckmeldung_vorbereiten(db, session_id):
                await rueckmeldungen_senden(db)
    except (SQLAlchemyError, ValueError, TypeError) as fehler:
        _log.warning("Rückmeldung an die App nach der Aufnahme: %s", type(fehler).__name__)


class Verlauf(BaseModel):
    modus: str
    text: str


@router.post("/api/anzeige/verlauf")
async def verlauf(v: Verlauf, db: AsyncSession = Depends(get_db)) -> dict:
    text = v.text.strip()
    if text:
        db.add(AnzeigeVerlauf(modus=v.modus.strip()[:60] or "?", text=text[:2000]))
        await db.commit()
    return {"status": "ok"}
