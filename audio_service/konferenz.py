"""Konferenz: einen fremden Audio-Stream empfangen und auf den eigenen Stream weitergeben.

Wofür: Hält eine andere Gemeinde oder die Vereinigung eine Konferenz, sollen die Hörer
unseres Streams sie hören — ohne dass jemand am Pult sitzt. FFmpeg holt den Stream von
der eingestellten Adresse und sendet ihn neu kodiert an dasselbe Ziel wie der eigene
Stream (STREAM_URL). Der Dante-Eingang ist dabei nicht beteiligt.

Störungen: Reißt der Empfang ab oder kommen 30 s lang keine Daten mehr, wird FFmpeg
beendet und neu gestartet — erst nach 2 s, dann immer länger bis höchstens 30 s. Lief
er eine Minute stabil, beginnt die Wartezeit wieder von vorn.

Der eigene Stream hat Vorrang: Läuft er, startet die Konferenz nicht (beide Quellen auf
demselben Mount lehnt Icecast ohnehin ab). Wann die Weiterleitung laufen soll, entscheidet
die API (Zeitfenster) — hier wird nur ausgeführt.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Callable, Optional

from streamer import _ice_name, public_target

log = logging.getLogger(__name__)

STILLE_S = 30.0               # so lange ohne neue Daten gilt der Empfang als gestört
WARTEN_S = (2, 5, 10, 20, 30)
STABIL_S = 60.0


def befehl(quelle: str, ziel: str) -> list[str]:
    """FFmpeg-Aufruf: Quelle holen (mit eigenen Wiederverbindungen), neu kodieren, senden."""
    eingang = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-progress", "pipe:1",
               "-stats_period", "2"]
    if quelle.startswith(("http://", "https://")):
        eingang += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_on_network_error", "1",
                    "-reconnect_delay_max", "10", "-rw_timeout", "15000000"]
    eingang += ["-i", quelle, "-vn", "-ac", "2"]
    if ziel.startswith("icecast://"):
        return eingang + ["-ar", "44100", "-acodec", "libmp3lame", "-b:a", "128k", "-f", "mp3",
                          "-content_type", "audio/mpeg", "-ice_name", _ice_name(), "-ice_public", "0", ziel]
    return eingang + ["-acodec", "aac", "-b:a", "128k", "-f", "flv", ziel]


class Konferenz:
    def __init__(self, ziel: Callable[[], str], eigener_stream_laeuft: Callable[[], bool]):
        self._ziel = ziel
        self._eigener = eigener_stream_laeuft
        self.soll = False
        self.quelle: Optional[str] = None
        self.seit: Optional[datetime] = None
        self.neustarts = 0
        self.fehler: Optional[str] = None
        self._prozess: Optional[asyncio.subprocess.Process] = None
        self._aufgabe: Optional[asyncio.Task] = None
        self._letzte_daten: Optional[float] = None
        self._gesendet_bytes = 0

    # ── Steuerung ────────────────────────────────────────────────────────────
    async def starten(self, quelle: str) -> dict:
        quelle = (quelle or "").strip()
        if not quelle.startswith(("http://", "https://", "rtmp://", "rtmps://", "rtsp://", "srt://")):
            return {"status": "fehler", "grund": "adresse"}
        if not self._ziel():
            return {"status": "fehler", "grund": "kein_ziel"}
        if self._eigener():
            return {"status": "wartet", "grund": "eigener_stream"}
        if self.soll and self.quelle == quelle and self._aufgabe and not self._aufgabe.done():
            return self.status()
        await self.stoppen()
        self.soll, self.quelle, self.neustarts, self.fehler = True, quelle, 0, None
        self.seit = datetime.now()
        self._aufgabe = asyncio.create_task(self._ueberwachen())
        return self.status()

    async def stoppen(self) -> dict:
        self.soll = False
        if self._aufgabe and not self._aufgabe.done():
            self._aufgabe.cancel()
            try:
                await self._aufgabe
            except asyncio.CancelledError:
                pass
        await self._beenden()
        self._aufgabe = None
        self.seit = None
        return self.status()

    # ── Überwachung ──────────────────────────────────────────────────────────
    async def _ueberwachen(self) -> None:
        versuch = 0
        while self.soll:
            if self._eigener():
                self.fehler = "eigener_stream"
                await asyncio.sleep(5)
                continue
            beginn = time.monotonic()
            grund = await self._einmal()
            if not self.soll:
                break
            self.fehler = grund
            self.neustarts += 1
            if time.monotonic() - beginn >= STABIL_S:
                versuch = 0
            warten = WARTEN_S[min(versuch, len(WARTEN_S) - 1)]
            versuch += 1
            log.info("Konferenz: %s — neuer Versuch in %s s", grund, warten)
            await asyncio.sleep(warten)

    async def _einmal(self) -> str:
        """Ein FFmpeg-Lauf bis zum Ende oder zur Störung. Gibt den Grund zurück."""
        try:
            self._prozess = await asyncio.create_subprocess_exec(
                *befehl(self.quelle or "", self._ziel()), stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except OSError as e:
            return f"start: {type(e).__name__}"
        self._letzte_daten = time.monotonic()
        letzte_meldung: list[str] = []
        fortschritt = asyncio.create_task(self._fortschritt_lesen())
        meldungen = asyncio.create_task(self._meldungen_lesen(letzte_meldung))
        try:
            while self._prozess.returncode is None:
                try:
                    await asyncio.wait_for(self._prozess.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    if time.monotonic() - (self._letzte_daten or 0) > STILLE_S:
                        await self._beenden()
                        return "keine_daten"
            code = self._prozess.returncode
            # Die letzte Meldung erst zu Ende lesen — sonst fehlt der Grund, wenn FFmpeg schnell endet
            await asyncio.wait({meldungen}, timeout=1.0)
            return letzte_meldung[-1][:200] if letzte_meldung else f"beendet ({code})"
        finally:
            fortschritt.cancel()
            meldungen.cancel()
            await self._beenden()

    async def _fortschritt_lesen(self) -> None:
        """FFmpeg meldet alle 2 s, wie viel er geschrieben hat — wächst es, kommen Daten."""
        groesse = -1
        while self._prozess and self._prozess.stdout:
            zeile = await self._prozess.stdout.readline()
            if not zeile:
                return
            schluessel, _, wert = zeile.decode(errors="replace").strip().partition("=")
            if schluessel == "total_size" and wert.isdigit():
                if int(wert) > groesse:
                    groesse = int(wert)
                    self._gesendet_bytes = groesse
                    self._letzte_daten = time.monotonic()

    async def _meldungen_lesen(self, ablage: list[str]) -> None:
        while self._prozess and self._prozess.stderr:
            zeile = await self._prozess.stderr.readline()
            if not zeile:
                return
            text = zeile.decode(errors="replace").strip()
            if text:
                # Die Adresse kann ein Kennwort enthalten — nie ins Protokoll
                for geheim in (self.quelle or "", self._ziel()):
                    if geheim:
                        text = text.replace(geheim, public_target(geheim))
                ablage[:] = (ablage + [text])[-5:]

    async def _beenden(self) -> None:
        p, self._prozess = self._prozess, None
        if p is None or p.returncode is not None:
            return
        p.terminate()
        try:
            await asyncio.wait_for(p.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            p.kill()
            await p.wait()

    def status(self) -> dict:
        laeuft = bool(self._prozess and self._prozess.returncode is None)
        seit_daten = (round(time.monotonic() - self._letzte_daten, 1)
                      if laeuft and self._letzte_daten is not None else None)
        return {
            "soll": self.soll,
            "laeuft": laeuft and seit_daten is not None and seit_daten < 10,
            "verbindet": self.soll and not (laeuft and seit_daten is not None and seit_daten < 10),
            "quelle": public_target(self.quelle or "") if self.quelle else None,
            "seit": self.seit.isoformat(timespec="seconds") if self.seit else None,
            "neustarts": self.neustarts,
            "fehler": self.fehler,
            "gesendet_bytes": self._gesendet_bytes if laeuft else 0,
        }
