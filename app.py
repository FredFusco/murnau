#!/usr/bin/env python3
"""Murnau: l'app.

Il server dell'interfaccia, raggiungibile solo da questo computer. Con --servizio parte solo il server:
la finestra, i menu e le finestre di scelta dei file li fa Murnau.app (mac/Murnau.swift). Senza
--servizio apre anche una finestra propria con pywebview, come ripiego e per il Terminale. Fa scegliere
il film e il montaggio, lancia l'analisi (murnau.py), ne mostra l'avanzamento
e permette di rivedere le segnalazioni una per una ed esportare i marker.
Ogni lavoro è una sessione salvata, che si può riaprire in seguito. I file con cui Murnau
lavora stanno in una cartella di lavoro per sessione; nella cartella scelta dall'utente
finisce solo ciò che esporta.

    ~/.venvs/descrittore/bin/python app.py              # con la finestra di pywebview
    ~/.venvs/descrittore/bin/python app.py --servizio   # solo il server, per Murnau.app
"""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import aggiornamenti
import banco
import coordinamento
import esporta
import pulizia
import rilevatori
import sessioni
from archivi import scrivi_json
from lavoro import LAVORO, analizzabile, comando
from sessioni import (DATI, RUOLI, _lavoro, aggiungi_materiali, assegna, carica_progetto, cartella_lavoro,
                      materiali_di, nome_per_file, salva_progetto, togli_materiale)

CARTELLA = Path(__file__).resolve().parent
PORTA = 8766
REGISTRO = DATI / "murnau.log"
FILE_PREFERENZE = DATI / "preferenze.json"
MODELLI = list(rilevatori.MODELLI)
TIPI_IMMAGINE = {".jpg": "image/jpeg", ".png": "image/png"}
CODICE_RIAVVIO = 75  # dopo un aggiornamento: l'app si chiude senza chiedere e si riapre da sola
CODICE_PORTA_OCCUPATA = 3  # un altro Murnau ha già il server aperto
SERVIZIO = False  # True con --servizio: niente finestra di pywebview, la fa Murnau.app


# --------------------------------------------------------------------------
# Controlli che costano (processi in corso, Ollama): l'interfaccia chiede lo stato ogni 1,5 secondi,
# ma basta rifarli ogni pochi secondi.
# --------------------------------------------------------------------------

_RECENTI, _BLOCCO_RECENTI = {}, threading.Lock()


def recente(chiave: str, secondi: float, calcola):
    with _BLOCCO_RECENTI:
        valore, quando = _RECENTI.get(chiave, (None, 0.0))
        if time.monotonic() - quando < secondi:
            return valore
    valore = calcola()
    with _BLOCCO_RECENTI:
        _RECENTI[chiave] = (valore, time.monotonic())
    return valore


def stato_ollama() -> dict:
    installati = rilevatori._modelli_installati()
    mancano = [m for m in MODELLI if not any(nome.startswith(m) for nome in installati or [])]
    return {"ollama": installati is not None, "modello": not mancano, "mancano": mancano}


def a_batteria() -> bool:
    """True se il Mac va a batteria: la GPU rallenta e un'analisi dura circa il doppio."""
    try:
        return "Battery Power" in subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True,
                                                 timeout=3).stdout.splitlines()[0]
    except (OSError, IndexError, subprocess.SubprocessError):
        return False


def versione_segnalazioni(out: Path) -> str:
    """Cambia quando cambiano le segnalazioni o la revisione: l'interfaccia le ricarica solo allora."""
    firma = [str(out)]
    for nome in ("segnalazioni.json", "revisione.json"):
        try:
            firma.append(str((out / nome).stat().st_mtime_ns))
        except OSError:
            firma.append("")
    return "|".join(firma) if firma[1] else ""


# --------------------------------------------------------------------------
# Segnalazioni e revisione
# --------------------------------------------------------------------------

def leggi_segnalazioni(out: Path) -> dict:
    if not (out / "segnalazioni.json").exists():
        return {"segnalazioni": [], "revisione": {}}
    dati, revisione = esporta.leggi(out)
    return {**dati, "revisione": revisione}


# Una revisione alla volta: due clic ravvicinati (o un'esportazione durante un clic) non devono
# leggere lo stesso revisione.json e poi sovrascriversi a vicenda.
BLOCCO_REVISIONE = threading.Lock()


def rivedi(out: Path, ident: str, stato: str = None, nota: str = None) -> None:
    with BLOCCO_REVISIONE:
        _rivedi(out, ident, stato, nota)


def _rivedi(out: Path, ident: str, stato: str, nota: str) -> None:
    dati, revisione = esporta.leggi(out)
    if stato is not None:
        if stato:
            revisione[ident] = stato
        else:
            revisione.pop(ident, None)
    if nota is not None:
        if nota.strip():
            revisione["note:" + ident] = nota.strip()
        else:
            revisione.pop("note:" + ident, None)
    s = next((x for x in dati["segnalazioni"] if x["id"] == ident), None)
    if s and (ident in revisione or "note:" + ident in revisione):
        revisione["impronta:" + ident] = esporta.impronta(s)  # il giudizio vale per questa segnalazione
    else:
        revisione.pop("impronta:" + ident, None)
    scrivi_json(out / "revisione.json", revisione)
    esporta.tutto(out)
    try:
        banco.registra(out, ident)  # ogni giudizio diventa (o smette di essere) un caso del banco di prova
    except OSError as e:
        print(f"Banco di prova non aggiornato: {e}")


# Cosa si può esportare: file nella cartella di lavoro e come si chiama, una volta esportato,
# dopo il nome della sessione.
ESPORTAZIONI = {
    "csv": ("segnalazioni.csv", "segnalazioni.csv"),
    "avid": ("marker_avid.txt", "marker Avid.txt"),
    "resolve": ("marker_resolve.edl", "marker Resolve.edl"),
    "report": ("report_murnau.html", "report.html"),
}


def esporta_file(p: dict, formati: list) -> list:
    """Copia nella cartella di destinazione i formati scelti, con il nome della sessione."""
    if not formati:
        raise RuntimeError("Scegli almeno un tipo di file da esportare.")
    if not p.get("out"):
        raise RuntimeError("Scegli prima la cartella in cui esportare.")
    lavoro = _lavoro(p)
    if not (lavoro / "segnalazioni.json").exists():
        raise RuntimeError("Non c'è ancora niente da esportare: prima analizza il film.")
    with BLOCCO_REVISIONE:
        return _esporta_file(p, formati, lavoro)


def _esporta_file(p: dict, formati: list, lavoro: Path) -> list:
    esporta.tutto(lavoro)  # i file della cartella di lavoro, aggiornati con l'ultima revisione
    dest = Path(p["out"])
    dest.mkdir(parents=True, exist_ok=True)
    materiali, creati = materiali_di(p), []
    for f in formati:
        sorgente, suffisso = ESPORTAZIONI[f]
        file = dest / f"{nome_per_file(p.get('nome'))} - {suffisso}"
        if str(file.resolve()) in materiali:  # mai sovrascrivere un materiale
            raise RuntimeError(f"{file.name} è uno dei materiali della sessione: scegli un'altra cartella.")
        if f == "report":
            # Il report esportato porta con sé le immagini: si apre anche lontano dalla cartella di lavoro.
            dati, revisione = esporta.leggi(lavoro)
            esporta.scrivi_report(lavoro, dati, revisione, destinazione=file)
        else:
            shutil.copyfile(lavoro / sorgente, file)
        creati.append(str(file))
    return creati


FINESTRA = None  # la finestra dell'app, per le finestre di scelta dei file


def scegli(tipo: str, multipli: bool = False, dati: dict = None):
    """Finestra di scelta nativa: un percorso, una lista (multipli) o None se annullata. Con Murnau.app la
    finestra la apre l'app, che manda i percorsi scelti nella richiesta («percorsi», vuoto se annullata)."""
    if dati is not None and "percorsi" in dati:
        scelti = [str(x).rstrip("/") for x in dati["percorsi"] if x]
        if not scelti:
            return None
        return scelti if multipli else scelti[0]
    if SERVIZIO:
        raise RuntimeError("La finestra di scelta la apre Murnau.app: aggiorna l'interfaccia e riprova.")
    import webview
    dialogo = getattr(webview, "FileDialog", None)
    if dialogo:
        modo = dialogo.FOLDER if tipo == "cartella" else dialogo.OPEN
    else:
        modo = webview.FOLDER_DIALOG if tipo == "cartella" else webview.OPEN_DIALOG
    scelti = FINESTRA.create_file_dialog(modo, allow_multiple=multipli and tipo != "cartella")
    if not scelti:
        return None
    scelti = [x.rstrip("/") for x in (list(scelti) if isinstance(scelti, (list, tuple)) else [scelti])]
    return scelti if multipli else scelti[0]


class Gestore(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _invia(self, corpo: bytes, tipo: str, codice: int = 200):
        self.send_response(codice)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(corpo)

    def _json(self, dati, codice=200):
        self._invia(json.dumps(dati, ensure_ascii=False).encode(), "application/json; charset=utf-8", codice)

    def _corpo(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        url = urlparse(self.path)
        p = carica_progetto()
        out = _lavoro(p)
        if url.path == "/":
            self._invia((CARTELLA / "interfaccia.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/aiuto":
            self._invia((CARTELLA / "aiuto.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/icona.png":
            self._invia((CARTELLA / "icona_murnau.png").read_bytes(), "image/png")
        elif url.path == "/api/stato":
            mancanti = [p[r] for r in RUOLI if p.get(r) and not Path(p[r]).exists()]
            nostra = LAVORO.processo.pid if LAVORO.attivo() else None
            esterne = []
            for a in recente("analisi", 5, coordinamento.analisi_in_corso):
                if a["pid"] == nostra:
                    continue
                esterne.append({"pid": a["pid"], "film": Path(a["video"]).name if a.get("video") else "",
                                "origine": a.get("origine", "sconosciuta"),
                                "da": time.time() - a["avviata"] if a.get("avviata") else None,
                                "fase": a.get("fase", ""), "fatti": a.get("fatti", 0), "totale": a.get("totale", 0),
                                "attesa": a.get("attesa", ""), "out": a.get("out", "")})
            versione = versione_segnalazioni(out)
            self._json({"progetto": p, "lavoro": LAVORO.stato(), "mancanti": mancanti, "esterne": esterne,
                        **recente("ollama", 10, stato_ollama), "batteria": recente("batteria", 10, a_batteria),
                        "risultati": bool(versione), "esportabili": bool(versione), "versione": versione,
                        "categorie": rilevatori.CATEGORIE})
        elif url.path == "/api/sessioni":
            self._json({"corrente": p["id"], "sessioni": sessioni.elenco_sessioni()})
        elif url.path == "/api/segnalazioni":
            self._json(leggi_segnalazioni(out))
        elif url.path == "/api/aggiornamenti":
            self._json({"installazione": aggiornamenti.INSTALLAZIONE, "versione": aggiornamenti.versione(),
                        "automatico": aggiornamenti.leggi_stato().get("automatico", True)})
        elif url.path == "/api/pulizia":
            self._json({"voci": pulizia.voci()})
        elif url.path == "/api/banco":
            self._json(banco.statistiche())
        elif url.path == "/api/preferenze":
            self._json({"chiudi_senza_chiedere": bool(leggi_preferenze().get("chiudi_senza_chiedere")),
                        "automatico": aggiornamenti.leggi_stato().get("automatico", True)})
        elif url.path == "/file":
            # Solo le immagini dentro la cartella di lavoro.
            relativo = parse_qs(url.query).get("p", [""])[0]
            percorso = (out / relativo).resolve()
            if out.resolve() in percorso.parents and percorso.suffix.lower() in TIPI_IMMAGINE and percorso.exists():
                self._invia(percorso.read_bytes(), TIPI_IMMAGINE[percorso.suffix.lower()])
            else:
                self.send_error(404)
        else:
            self.send_error(404)

    def do_POST(self):
        url = urlparse(self.path)
        try:
            corpo = self._corpo()
            p = carica_progetto()
            if url.path == "/api/progetto":
                for chiave in ("categorie", "accurato", "tc_inizio", "nome"):
                    if chiave in corpo:
                        p[chiave] = corpo[chiave]
                salva_progetto(p)
                self._json({"progetto": p})
            elif url.path == "/api/sessione":
                azione = corpo.get("azione")
                if azione in ("nuova", "apri") and LAVORO.attivo():
                    raise RuntimeError("C'è un'analisi in corso: fermala prima di cambiare sessione.")
                if azione == "nuova":
                    p = sessioni.nuova_sessione(corpo.get("nome", ""))
                elif azione == "apri":
                    p = sessioni.leggi_sessione(corpo["id"])
                    salva_progetto(p)
                elif azione == "elimina":
                    if LAVORO.occupa(corpo["id"]):
                        raise RuntimeError("Questa sessione ha un'analisi in corso: fermala prima di eliminarla.")
                    esito = sessioni.elimina_sessione(corpo["id"], bool(corpo.get("risultati")))
                    LAVORO.togli_dalla_coda(corpo["id"])
                    self._json({"ok": True, "progetto": carica_progetto(), **esito})
                    return
                elif azione == "salva":
                    if corpo.get("nome", "").strip():
                        p["nome"] = corpo["nome"].strip()
                        sessioni.rinomina_cartella_lavoro(p, in_uso=LAVORO.occupa(p["id"]))
                    salva_progetto(p)
                self._json({"ok": True, "progetto": p})
            elif url.path == "/api/sfoglia":
                # Finestra di scelta: i file scelti vengono riconosciuti come quelli trascinati.
                scelti = scegli(corpo.get("tipo", "file"), multipli=True, dati=corpo)
                if not scelti:
                    self._json({"esiti": [], "progetto": p})
                    return
                self._json({"esiti": aggiungi_materiali(p, scelti), "progetto": p})
            elif url.path == "/api/aggiungi":
                self._json({"esiti": aggiungi_materiali(p, corpo.get("percorsi", [])), "progetto": p})
            elif url.path == "/api/ruolo":
                if corpo.get("ruolo"):
                    assegna(p, corpo["percorso"], corpo["ruolo"])
                else:
                    togli_materiale(p, corpo["percorso"])
                    p.get("info", {}).pop(corpo["percorso"], None)
                salva_progetto(p)
                self._json({"ok": True, "progetto": p})
            elif url.path == "/api/cartella-esporta":
                scelto = scegli("cartella", dati=corpo)
                if scelto:
                    p["out"] = scelto
                    salva_progetto(p)
                self._json({"progetto": p})
            elif url.path == "/api/avvia":
                analizzabile(p)
                LAVORO.avvia(comando(p), p["id"], p.get("nome", ""))
                self._json({"ok": True})
            elif url.path == "/api/coda":
                azione = corpo.get("azione")
                if azione == "aggiungi":
                    LAVORO.metti_in_coda(p)
                elif azione == "togli":
                    LAVORO.togli_dalla_coda(corpo["id"])
                elif azione == "avvia":
                    LAVORO.avvia_coda()
                else:
                    self.send_error(404)
                    return
                self._json({"ok": True, "coda": LAVORO.elenco_coda()})
            elif url.path == "/api/ferma":
                LAVORO.ferma()
                self._json({"ok": True})
            elif url.path == "/api/ferma-esterna":
                pid = int(corpo["pid"])
                if not coordinamento.e_murnau(pid):  # mai fermare un processo che non sia un'analisi di Murnau
                    raise RuntimeError("Quell'analisi non è più in corso.")
                os.kill(pid, signal.SIGTERM)
                _RECENTI.pop("analisi", None)
                self._json({"ok": True})
            elif url.path == "/api/rivedi":
                rivedi(_lavoro(p), corpo["id"], corpo.get("stato"), corpo.get("nota"))
                self._json({"ok": True})
            elif url.path == "/api/aggiornamenti":
                azione = corpo.get("azione")
                if azione == "controlla":
                    manuale = bool(corpo.get("manuale"))
                    if not manuale and not aggiornamenti.da_controllare():
                        self._json({"da_fare": False})
                    else:
                        self._json(aggiornamenti.controlla(manuale))
                elif azione == "installa":
                    if LAVORO.attivo():
                        raise RuntimeError("Aspetta che finisca l'analisi in corso, o fermala, prima di aggiornare.")
                    aggiornamenti.installa(corpo.get("voci") or [])
                    self._json({"ok": True})
                elif azione == "salta":
                    aggiornamenti.salta(corpo.get("voci") or [])
                    self._json({"ok": True})
                elif azione == "automatico":
                    aggiornamenti.scrivi_stato(automatico=bool(corpo.get("valore")))
                    self._json({"ok": True})
                elif azione == "riavvia":
                    self._json({"ok": True})
                    aggiornamenti.riavvia(PORTA)
                    if SERVIZIO:
                        # Murnau.app vede il codice 75 e si chiude senza chiedere; riavvia() la riapre.
                        threading.Timer(0.3, lambda: (LAVORO.ferma(), os._exit(CODICE_RIAVVIO))).start()
                    else:
                        threading.Timer(0.3, FINESTRA.destroy).start()
                else:
                    self.send_error(404)
            elif url.path == "/api/pulizia":
                if LAVORO.attivo() or aggiornamenti.INSTALLAZIONE["attiva"]:
                    raise RuntimeError("Aspetta che finisca il lavoro in corso prima di liberare spazio.")
                self._json({"liberati": pulizia.cancella(corpo.get("chiavi") or [])})
            elif url.path == "/api/apri":
                cosa = corpo.get("cosa")
                if cosa == "registro":
                    subprocess.run(["open", "-a", "Console", str(REGISTRO)])
                    self._json({"ok": True})
                    return
                # La cartella di lavoro, il report (quello della cartella di lavoro, con le immagini
                # accanto) o la cartella di destinazione con selezionati i file appena esportati.
                creati = [x for x in corpo.get("file", []) if x in p.get("esportati", []) and Path(x).exists()]
                if cosa == "lavoro":
                    subprocess.run(["open", str(cartella_lavoro(p))])
                elif cosa == "report":
                    if not (_lavoro(p) / "report_murnau.html").exists():
                        raise RuntimeError("Il report non c'è ancora: viene creato alla fine dell'analisi.")
                    subprocess.run(["open", str(_lavoro(p) / "report_murnau.html")])
                elif creati:
                    subprocess.run(["open", "-R", *creati])
                elif p.get("out") and Path(p["out"]).is_dir():
                    subprocess.run(["open", p["out"]])
                else:
                    raise RuntimeError("La cartella di destinazione non esiste.")
                self._json({"ok": True})
            elif url.path == "/api/esporta":
                if corpo.get("cartella"):
                    p["out"] = corpo["cartella"]
                p["formati"] = [f for f in corpo.get("formati", []) if f in ESPORTAZIONI]
                creati = esporta_file(p, p["formati"])
                p["esportati"] = sorted(set(p.get("esportati", [])) | set(creati))
                salva_progetto(p)
                self._json({"ok": True, "creati": creati, "cartella": p["out"]})
            elif url.path == "/api/preferenze":
                # Le stesse preferenze che legge Murnau.app (la conferma alla chiusura è sua).
                if "chiudi_senza_chiedere" in corpo:
                    scrivi_preferenza("chiudi_senza_chiedere", bool(corpo["chiudi_senza_chiedere"]))
                self._json({"ok": True})
            elif url.path == "/api/esito-visto":
                LAVORO.esito = None
                self._json({"ok": True})
            else:
                self.send_error(404)
        except Exception as e:
            self._json({"errore": str(e)}, 400)


# --------------------------------------------------------------------------
# Finestra
# --------------------------------------------------------------------------

def identita_mac() -> None:
    """Nome e icona di Murnau nel Dock e nella barra dei menu (invece di "Python")."""
    try:
        from AppKit import NSApplication, NSImage
        from Foundation import NSBundle
        info = NSBundle.mainBundle().localizedInfoDictionary() or NSBundle.mainBundle().infoDictionary()
        info["CFBundleName"] = "Murnau"
        icona = NSImage.alloc().initWithContentsOfFile_(str(CARTELLA / "icona_murnau.png"))
        if icona:
            NSApplication.sharedApplication().setApplicationIconImage_(icona)
    except Exception:
        pass


def segui_nel_dock() -> None:
    """Durante un'analisi, la percentuale compare sull'icona di Murnau nel Dock."""
    from AppKit import NSApplication
    from PyObjCTools import AppHelper

    def metti(testo):
        NSApplication.sharedApplication().dockTile().setBadgeLabel_(testo)

    ultimo = None
    while True:
        testo = f"{LAVORO.complessivo()['percentuale']}%" if LAVORO.attivo() else ""
        if testo != ultimo:
            AppHelper.callAfter(metti, testo)
            ultimo = testo
        time.sleep(3)


def collega_trascinamento(finestra) -> None:
    """File e cartelle lasciati sulla finestra: i percorsi completi arrivano dal lato nativo."""
    from webview.dom import DOMEventHandler

    def lasciati(evento):
        percorsi = [f.get("pywebviewFullPath") for f in evento.get("dataTransfer", {}).get("files", [])]
        percorsi = [x for x in percorsi if x]
        if not percorsi:
            return
        finestra.evaluate_js(f"materialiInArrivo({len(percorsi)})")
        try:
            esiti = aggiungi_materiali(carica_progetto(), percorsi)
        except Exception as e:
            esiti = [{"nome": "", "ruolo": None, "problema": str(e)}]
        finestra.evaluate_js(f"materialiAggiunti({json.dumps(esiti, ensure_ascii=False)})")

    finestra.dom.document.events.dragover += DOMEventHandler(lambda e: None, True, True, debounce=500)
    finestra.dom.document.events.drop += DOMEventHandler(lasciati, True, True)


# --------------------------------------------------------------------------
# Menu della barra di macOS
# --------------------------------------------------------------------------

def _js(comando: str):
    """Azione di menu che esegue un comando dell'interfaccia (murnauComando in interfaccia.html)."""
    def azione():
        if FINESTRA:
            FINESTRA.evaluate_js(f"murnauComando({json.dumps(comando)})")
    azione.__name__ = "menu_" + re.sub(r"\W", "_", comando)
    return azione


def apri_aiuto():
    import webview
    webview.create_window("Guida di Murnau", f"http://127.0.0.1:{PORTA}/aiuto", width=820, height=820,
                          background_color="#16161a", text_select=True)


# --------------------------------------------------------------------------
# Chiusura
# --------------------------------------------------------------------------

def leggi_preferenze() -> dict:
    try:
        return json.loads(FILE_PREFERENZE.read_text())
    except (OSError, ValueError):
        return {}


def scrivi_preferenza(chiave: str, valore) -> None:
    DATI.mkdir(parents=True, exist_ok=True)
    scrivi_json(FILE_PREFERENZE, {**leggi_preferenze(), chiave: valore})


def conferma_chiusura() -> bool:
    """Il riquadro di chiusura, con il logo di Murnau (quello di pywebview mostrava l'icona di Python).

    Con «Non mostrare più» Murnau poi si chiude subito. Se un'analisi è in corso chiede sempre: chiudere
    la fermerebbe, e una coda lanciata per la notte non deve interrompersi per un clic distratto."""
    in_corso = LAVORO.attivo()
    if not in_corso and leggi_preferenze().get("chiudi_senza_chiedere"):
        return True
    import AppKit
    AppKit.NSRunningApplication.currentApplication().activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
    avviso = AppKit.NSAlert.alloc().init()
    icona = AppKit.NSImage.alloc().initWithContentsOfFile_(str(CARTELLA / "icona_murnau.png"))
    if icona:
        avviso.setIcon_(icona)
    if in_corso:
        avviso.setMessageText_("Chiudere Murnau e fermare l'analisi?")
        avviso.setInformativeText_("L'analisi in corso" + (" e la coda" if LAVORO.in_coda else "") +
                                   " verranno fermate. Rilanciandola, l'analisi riprende dal punto in cui si è "
                                   "interrotta.")
    else:
        avviso.setMessageText_("Chiudere Murnau?")
        avviso.setInformativeText_("Le sessioni sono già salvate.")
        avviso.setShowsSuppressionButton_(True)
        avviso.suppressionButton().setTitle_("Non mostrare più")
    avviso.addButtonWithTitle_("Chiudi")
    avviso.addButtonWithTitle_("Annulla")
    chiudi = avviso.runModal() == AppKit.NSAlertFirstButtonReturn
    if chiudi and not in_corso and avviso.suppressionButton().state() == AppKit.NSControlStateValueOn:
        scrivi_preferenza("chiudi_senza_chiedere", True)
    return chiudi


def apri_registro():
    subprocess.run(["open", "-a", "Console", str(REGISTRO)] if REGISTRO.exists() else ["open", str(DATI)])


def crea_menu() -> list:
    from webview.menu import Menu, MenuAction, MenuSeparator
    return [
        Menu("File", [
            MenuAction("Nuova sessione", _js("nuova")),
            MenuAction("Apri sessione…", _js("apri")),
            MenuAction("Salva sessione", _js("salva")),
            MenuAction("Elimina sessione…", _js("elimina")),
            MenuSeparator(),
            MenuAction("Aggiungi materiali…", _js("aggiungi-file")),
            MenuAction("Aggiungi una cartella…", _js("aggiungi-cartella")),
            MenuSeparator(),
            MenuAction("Apri il report", _js("report")),
            MenuAction("Esporta…", _js("esporta")),
            MenuAction("Mostra i file di lavoro", _js("lavoro")),
            MenuSeparator(),
            MenuAction("Impostazioni…", _js("impostazioni")),
        ]),
        Menu("Vista", [
            MenuAction("Analisi", _js("vista-analisi")),
            MenuAction("Segnalazioni", _js("vista-segnalazioni")),
            MenuAction("Esporta", _js("vista-esporta")),
            MenuSeparator(),
            MenuAction("Dettagli dell'elaborazione", _js("dettagli")),
        ]),
        Menu("Analisi", [
            MenuAction("Analizza il film", _js("analizza")),
            MenuAction("Ferma", _js("ferma")),
            MenuSeparator(),
            MenuAction("Metti in coda", _js("metti-in-coda")),
            MenuAction("Avvia la coda", _js("avvia-coda")),
        ]),
        Menu("Aiuto", [
            MenuAction("Guida di Murnau", apri_aiuto),
            MenuSeparator(),
            MenuAction("Cerca aggiornamenti…", _js("aggiornamenti")),
            MenuAction("Libera spazio…", _js("pulizia")),
            MenuAction("Banco di prova…", _js("banco")),
            MenuSeparator(),
            MenuAction("Apri il registro di Murnau", apri_registro),
        ]),
    ]


# Scorciatoie da tastiera dei menu: titolo -> (tasto, maiuscole)
SCORCIATOIE = {
    "Nuova sessione": ("n", False), "Apri sessione…": ("o", False), "Salva sessione": ("s", False),
    "Aggiungi materiali…": ("o", True), "Impostazioni…": (",", False), "Esporta…": ("e", False), "Analisi": ("1", False), "Segnalazioni": ("2", False), "Esporta": ("3", False),
    "Analizza il film": ("r", False), "Ferma": (".", False), "Guida di Murnau": ("?", False),
}


def sistema_menu() -> None:
    """Completa la barra dei menu con le parti native: Modifica, Finestra, scorciatoie."""
    import AppKit
    app = AppKit.NSApplication.sharedApplication()
    barra = app.mainMenu()
    if barra is None:
        return

    def menu_nativo(titolo, voci):
        menu = AppKit.NSMenu.alloc().initWithTitle_(titolo)
        for voce in voci:
            if voce is None:
                menu.addItem_(AppKit.NSMenuItem.separatorItem())
                continue
            nome, azione, tasto, *mod = voce
            item = menu.addItemWithTitle_action_keyEquivalent_(nome, azione, tasto)
            if mod:
                item.setKeyEquivalentModifierMask_(mod[0])
        contenitore = AppKit.NSMenuItem.alloc().init()
        contenitore.setTitle_(titolo)
        contenitore.setSubmenu_(menu)
        return contenitore, menu

    cmd, maiusc, ctrl = AppKit.NSCommandKeyMask, AppKit.NSShiftKeyMask, AppKit.NSControlKeyMask
    titoli = [barra.itemAtIndex_(i).title() for i in range(barra.numberOfItems())]
    if "Modifica" not in titoli:
        voce, _ = menu_nativo("Modifica", [
            ("Annulla", "undo:", "z"), ("Ripeti", "redo:", "z", cmd | maiusc), None,
            ("Taglia", "cut:", "x"), ("Copia", "copy:", "c"), ("Incolla", "paste:", "v"),
            ("Seleziona tutto", "selectAll:", "a")])
        barra.insertItem_atIndex_(voce, min(2, barra.numberOfItems()))
    if "Finestra" not in titoli:
        voce, menu = menu_nativo("Finestra", [
            ("Contrai", "performMiniaturize:", "m"), ("Ridimensiona", "performZoom:", ""), None,
            ("Attiva modalità a tutto schermo", "toggleFullScreen:", "f", cmd | ctrl), None,
            ("Porta tutto in primo piano", "arrangeInFront:", "")])
        indice_aiuto = next((i for i in range(barra.numberOfItems()) if barra.itemAtIndex_(i).title() == "Aiuto"),
                            barra.numberOfItems())
        barra.insertItem_atIndex_(voce, indice_aiuto)
        app.setWindowsMenu_(menu)
    for i in range(barra.numberOfItems()):
        sotto = barra.itemAtIndex_(i).submenu()
        if sotto is None:
            continue
        if barra.itemAtIndex_(i).title() == "Aiuto":
            app.setHelpMenu_(sotto)
        visti = set()
        for j in range(sotto.numberOfItems()):
            item = sotto.itemAtIndex_(j)
            titolo = item.title()
            # "Analisi" è sia un menu sia una voce di Vista: la scorciatoia va solo alla voce.
            if titolo in SCORCIATOIE and titolo not in visti and barra.itemAtIndex_(i).title() != titolo:
                tasto, con_maiusc = SCORCIATOIE[titolo]
                item.setKeyEquivalent_(tasto)
                item.setKeyEquivalentModifierMask_(cmd | (maiusc if con_maiusc else 0))
                visti.add(titolo)


def avvio_comune() -> None:
    """Prima che qualcosa possa scrivere: le cartelle di lavoro vanno nella cartella dei file di lavoro, e
    i file lasciati dalle versioni precedenti nelle cartelle dei risultati vanno nelle cartelle di lavoro."""
    sessioni.trasloca_tutte()
    threading.Thread(target=banco.aggiorna_tutto, daemon=True).start()  # le revisioni già fatte
    if aggiornamenti.APP is not None:  # dall'app installata, non dal codice sorgente
        aggiornamenti.togli_versioni_precedenti()


def servizio() -> None:
    """Solo il server dell'interfaccia, per Murnau.app: niente pywebview. Si ferma quando Murnau.app lo chiude
    (SIGTERM), fermando prima un'eventuale analisi (si potrà riprendere)."""
    global SERVIZIO
    SERVIZIO = True
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORTA), Gestore)
    except OSError:
        print("La porta di Murnau è già occupata: c'è un altro Murnau aperto.", flush=True)
        sys.exit(CODICE_PORTA_OCCUPATA)

    def fine(*_):
        LAVORO.ferma()
        os._exit(0)

    signal.signal(signal.SIGTERM, fine)
    signal.signal(signal.SIGINT, fine)
    avvio_comune()
    print(f"Server di Murnau pronto su 127.0.0.1:{PORTA} (versione {aggiornamenti.versione()})", flush=True)
    server.serve_forever()


def main():
    global FINESTRA
    if "--servizio" in sys.argv[1:]:
        return servizio()
    import webview
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORTA), Gestore)
    except OSError:
        # Murnau è già aperto: si porta in primo piano la sua finestra.
        subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of '
                        '(first process whose name is "Murnau") to true'], capture_output=True)
        return
    avvio_comune()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    identita_mac()
    FINESTRA = webview.create_window(
        "Murnau", f"http://127.0.0.1:{PORTA}", width=1240, height=900, min_size=(760, 560),
        background_color="#16161a", text_select=True)
    # Il riquadro di chiusura è di Murnau (conferma_chiusura); restituire False annulla la chiusura.
    FINESTRA.events.closing += lambda: None if conferma_chiusura() else False
    # Chiudendo la finestra si ferma un'eventuale analisi: si potrà riprendere.
    FINESTRA.events.closed += LAVORO.ferma

    def all_avvio():
        identita_mac()
        collega_trascinamento(FINESTRA)
        threading.Thread(target=segui_nel_dock, daemon=True).start()
        from PyObjCTools import AppHelper
        AppHelper.callAfter(sistema_menu)

    webview.settings["SHOW_DEFAULT_MENUS"] = False
    webview.start(all_avvio, menu=crea_menu(), localization={
        "cocoa.menu.about": "Informazioni su", "cocoa.menu.services": "Servizi", "cocoa.menu.hide": "Nascondi",
        "cocoa.menu.hideOthers": "Nascondi altre", "cocoa.menu.showAll": "Mostra tutte", "cocoa.menu.quit": "Esci da",
        "global.ok": "Chiudi", "global.cancel": "Annulla", "global.quit": "Esci da Murnau",
    })
    LAVORO.ferma()
    server.shutdown()


if __name__ == "__main__":
    main()
