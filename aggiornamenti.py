"""Controllo e installazione degli aggiornamenti di Murnau e dei suoi componenti.

Si controllano:
- Murnau stesso: un file di annuncio (JSON) pubblicato online, il cui indirizzo è
  in aggiornamenti.json accanto al programma, dice qual è l'ultima versione e dove
  scaricarla. Il pacchetto è uno zip con dentro Murnau.app completa, verificato con
  SHA-256: la nuova app si prepara accanto a quella installata e le due si scambiano;
  quella di prima si cancella, così è installata sempre una sola versione e lo
  spazio non cresce a ogni aggiornamento. Senza indirizzo questa parte si salta;
- i programmi installati con Homebrew: ffmpeg (fotogrammi) e Ollama (che fa girare
  Qwen3-VL e Gemma 4);
- le librerie Python dell'ambiente (pywebview, OpenCV, PyTorch, Transformers…):
  l'ambiente è condiviso con Vertov, quindi dopo l'aggiornamento si verifica che si
  carichino le librerie di entrambe le app, e se qualcosa non va si torna alle
  versioni di prima;
- i modelli: Qwen3-VL e Gemma 4 (registro di Ollama) e OWLv2 (Hugging Face).

Annuncio (murnau.json):
    {"versione": "1.1.0", "data": "2026-11-20", "novita": ["…", "…"],
     "pacchetto": "murnau-1.1.0.zip", "sha256": "…"}
"pacchetto" può essere un indirizzo completo o relativo all'annuncio.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import urljoin, urlparse

import rilevatori

CARTELLA = Path(__file__).resolve().parent
DATI = Path.home() / "Library" / "Application Support" / "Murnau"
STATO = DATI / "aggiornamenti.json"
# Dove le versioni fino alla 1.1.0 conservavano l'app sostituita: ora si cancella (vedi scambia_app).
PRECEDENTI = DATI / "versioni_precedenti"
OLLAMA = "http://localhost:11434"
REGISTRO = "https://registry.ollama.ai/v2"
HF_CACHE = rilevatori.CACHE_HF
OGNI = 24 * 3600  # controllo automatico al massimo una volta al giorno
# Il programma sta dentro Murnau.app, in Contents/Resources/programma: un aggiornamento sostituisce tutta
# l'app. APP è None quando si usa il codice sorgente (che si aggiorna con git e mac/compila.sh --installa).
PROGRAMMA_NELL_APP = Path("Contents") / "Resources" / "programma"
APP = CARTELLA.parents[2] if CARTELLA.parent.name == "Resources" and CARTELLA.parents[2].suffix == ".app" else None

PROGRAMMI = {"ffmpeg": "estrae i fotogrammi dal film",
             "ollama": "fa girare Qwen3-VL e Gemma 4 sul Mac"}
MODELLI_HF = {rilevatori.MODELLO_OGGETTI: "OWLv2, cerca microfoni, macchine da presa, stativi, prese e cavi"}
# Moduli che devono caricarsi dopo un aggiornamento delle librerie: quelli di Murnau e,
# dato che l'ambiente è lo stesso, anche quelli di Vertov.
MODULI = ["webview", "aaf2", "cv2", "numpy", "PIL", "torch", "torchvision", "transformers", "huggingface_hub",
          "scipy", "pypdf", "mlx_whisper"]
GRUPPI = {"app": "Murnau", "programma": "Programmi", "libreria": "Librerie Python",
          "modello": "Modelli di intelligenza artificiale"}


def versione() -> str:
    try:
        return (CARTELLA / "VERSIONE").read_text().strip()
    except OSError:
        return "0"


def _numeri(v: str) -> tuple:
    return tuple(int(x) if x.isdigit() else 0 for x in v.split("."))


def indirizzo_annuncio() -> str:
    try:
        return json.loads((CARTELLA / "aggiornamenti.json").read_text()).get("indirizzo", "").strip()
    except (OSError, ValueError):
        return ""


def _sicuro(indirizzo: str) -> bool:
    u = urlparse(indirizzo)
    return u.scheme == "https" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost"))


def leggi_stato() -> dict:
    try:
        return {"automatico": True, "saltati": {}, **json.loads(STATO.read_text())}
    except (OSError, ValueError):
        return {"automatico": True, "saltati": {}}


def scrivi_stato(**valori) -> dict:
    stato = {**leggi_stato(), **valori}
    DATI.mkdir(parents=True, exist_ok=True)
    STATO.write_text(json.dumps(stato, ensure_ascii=False, indent=2))
    return stato


def _scarica_json(indirizzo: str, intestazioni: dict = None):
    richiesta = urllib.request.Request(indirizzo, headers={"User-Agent": f"Murnau/{versione()}", **(intestazioni or {})})
    with urllib.request.urlopen(richiesta, timeout=15) as r:
        corpo = r.read()
        return json.loads(corpo), corpo


def brew() -> str:
    return shutil.which("brew") or "/opt/homebrew/bin/brew"


def _messaggio(e: Exception) -> str:
    if isinstance(e, urllib.error.URLError):
        return "non riesco a collegarmi (sei online?)"
    if isinstance(e, subprocess.TimeoutExpired):
        return "non ha risposto in tempo"
    return str(e)


# --------------------------------------------------------------------------
# Controllo: ogni aggiornamento trovato è una "voce"
#   {chiave, gruppo, nome, descrizione, attuale, nuova, impronta, …}
# "impronta" identifica la versione nuova, per poterla saltare.
# --------------------------------------------------------------------------

def controlla_app() -> tuple:
    """(configurato, voce o None)."""
    indirizzo = indirizzo_annuncio()
    if not indirizzo:
        return False, None
    if not _sicuro(indirizzo):
        raise RuntimeError("l'indirizzo degli aggiornamenti deve essere https")
    annuncio, _ = _scarica_json(indirizzo)
    nuova = str(annuncio.get("versione", ""))
    if not nuova or _numeri(nuova) <= _numeri(versione()):
        return True, None
    return True, {"chiave": "app", "gruppo": "app", "nome": "Murnau", "descrizione": "l'app",
                  "attuale": versione(), "nuova": nuova, "impronta": nuova, "data": annuncio.get("data", ""),
                  "novita": annuncio.get("novita") or [],
                  "pacchetto": urljoin(indirizzo, annuncio["pacchetto"]), "sha256": annuncio["sha256"].lower()}


def controlla_programmi() -> list:
    subprocess.run([brew(), "update", "--quiet"], capture_output=True, timeout=180)
    r = subprocess.run([brew(), "outdated", "--json=v2", *PROGRAMMI], capture_output=True, text=True, timeout=60)
    voci = []
    for f in json.loads(r.stdout or "{}").get("formulae", []):
        voci.append({"chiave": "programma:" + f["name"], "gruppo": "programma", "nome": f["name"],
                     "descrizione": PROGRAMMI.get(f["name"], ""), "attuale": f["installed_versions"][-1],
                     "nuova": f["current_version"], "impronta": f["current_version"]})
    return voci


def controlla_librerie() -> list:
    # Solo le librerie installate direttamente (non quelle che si portano dietro): le altre seguono da sé.
    r = subprocess.run([sys.executable, "-m", "pip", "list", "--outdated", "--not-required", "--format=json",
                        "--disable-pip-version-check"], capture_output=True, text=True, timeout=180)
    return [{"chiave": "libreria:" + p["name"], "gruppo": "libreria", "nome": p["name"],
             "descrizione": "condivisa con Vertov", "attuale": p["version"], "nuova": p["latest_version"],
             "impronta": p["latest_version"]}
            for p in json.loads(r.stdout or "[]") if p["name"] != "pip"]


def _impronta_remota(modello: str) -> str:
    nome, _, etichetta = modello.partition(":")
    percorso = nome if "/" in nome else f"library/{nome}"
    _, corpo = _scarica_json(f"{REGISTRO}/{percorso}/manifests/{etichetta or 'latest'}",
                             {"Accept": "application/vnd.docker.distribution.manifest.v2+json"})
    return hashlib.sha256(corpo).hexdigest()


def controlla_modello_visione(modello: str) -> list:
    """C'è una versione nuova del modello nel registro di Ollama?

    Per i modelli che Ollama fa girare così come sono (Qwen3-VL) l'impronta locale coincide con quella
    del registro. Quelli che fa girare con MLX (Gemma 4) li converte dopo il download e l'impronta locale
    non coincide più: per loro si ricorda l'impronta del registro al download (o al primo controllo, se
    il modello c'era già) e si propone l'aggiornamento solo se cambia. Come fa Ozu."""
    with urllib.request.urlopen(f"{OLLAMA}/api/tags", timeout=3) as r:
        locali = {m["name"]: m.get("digest", "") for m in json.load(r).get("models", [])}
    if modello not in locali:
        return []
    remota = _impronta_remota(modello)
    scaricate = leggi_stato().get("modelli_scaricati", {})
    if remota in (locali[modello], scaricate.get(modello)):
        return []
    if modello not in scaricate:
        scrivi_stato(modelli_scaricati={**scaricate, modello: remota})
        return []
    return [{"chiave": "ollama:" + modello, "gruppo": "modello", "nome": modello,
             "descrizione": rilevatori.MODELLI[modello] + " (download di circa 20 GB)",
             "attuale": scaricate[modello][:12], "nuova": remota[:12], "impronta": remota}]


def controlla_modelli_hf() -> list:
    voci = []
    for repo, descrizione in MODELLI_HF.items():
        ref = HF_CACHE / ("models--" + repo.replace("/", "--")) / "refs" / "main"
        if not ref.exists():
            continue  # non ancora scaricato: lo scarica Murnau la prima volta che serve
        locale = ref.read_text().strip()
        remoto, _ = _scarica_json(f"https://huggingface.co/api/models/{repo}")
        if remoto.get("sha") and remoto["sha"] != locale:
            voci.append({"chiave": "hf:" + repo, "gruppo": "modello", "nome": repo.split("/")[-1],
                         "descrizione": descrizione, "attuale": locale[:12], "nuova": remoto["sha"][:12],
                         "impronta": remoto["sha"], "repo": repo})
    return voci


def controlla(manuale: bool = False) -> dict:
    """Cerca aggiornamenti di tutto. Se automatico, non ripropone quelli saltati."""
    stato = leggi_stato()
    esito = {"versione": versione(), "voci": [], "errori": [], "configurato": True,
             "automatico": stato.get("automatico", True)}
    try:
        esito["configurato"], voce = controlla_app()
        esito["voci"] += [voce] if voce else []
    except Exception as e:
        esito["errori"].append(f"Murnau: {_messaggio(e)}")
    for nome, funzione in [("programmi", controlla_programmi), ("librerie", controlla_librerie),
                           *[(m, lambda m=m: controlla_modello_visione(m)) for m in rilevatori.MODELLI],
                           ("OWLv2", controlla_modelli_hf)]:
        try:
            esito["voci"] += funzione()
        except Exception as e:
            esito["errori"].append(f"{nome}: {_messaggio(e)}")
    scrivi_stato(ultimo_controllo=time.time())
    if not manuale:
        saltati = stato.get("saltati", {})
        esito["voci"] = [v for v in esito["voci"] if saltati.get(v["chiave"]) != v["impronta"]]
    return esito


def salta(voci: list) -> None:
    saltati = leggi_stato().get("saltati", {})
    saltati.update({v["chiave"]: v["impronta"] for v in voci})
    scrivi_stato(saltati=saltati)


def da_controllare() -> bool:
    stato = leggi_stato()
    return stato.get("automatico", True) and time.time() - stato.get("ultimo_controllo", 0) > OGNI


# --------------------------------------------------------------------------
# Installazione (in un thread; l'interfaccia legge INSTALLAZIONE)
# --------------------------------------------------------------------------

INSTALLAZIONE = {"attiva": False, "fase": "", "fatti": 0, "totale": 0, "errore": "", "riavvia": False,
                 "fatto": False, "riusciti": [], "falliti": []}


def _fase(fase: str, fatti: int = 0, totale: int = 0) -> None:
    INSTALLAZIONE.update(fase=fase, fatti=fatti, totale=totale)


def _installa_app(voce: dict) -> None:
    if APP is None:
        raise RuntimeError("Questo è il codice sorgente di Murnau, non l'app installata: si aggiorna con git e "
                           "mac/compila.sh --installa.")
    _fase("Scarico Murnau " + voce["nuova"] + " (KB)")
    if not _sicuro(voce["pacchetto"]):
        raise RuntimeError("Il pacchetto deve essere scaricato via https.")
    with tempfile.TemporaryDirectory() as tmp:
        zip_ = Path(tmp) / "murnau.zip"
        impronta = hashlib.sha256()
        richiesta = urllib.request.Request(voce["pacchetto"], headers={"User-Agent": f"Murnau/{versione()}"})
        with urllib.request.urlopen(richiesta, timeout=60) as r, open(zip_, "wb") as f:
            totale = int(r.headers.get("Content-Length") or 0)
            while blocco := r.read(1 << 16):
                f.write(blocco)
                impronta.update(blocco)
                _fase(INSTALLAZIONE["fase"], f.tell() // 1024, totale // 1024)
        if impronta.hexdigest() != voce["sha256"]:
            raise RuntimeError("Il pacchetto scaricato non corrisponde all'impronta annunciata: non lo installo.")
        _fase("Installo Murnau " + voce["nuova"])
        scambia_app(zip_, Path(tmp) / "nuova")
    INSTALLAZIONE["riavvia"] = True


def scambia_app(zip_: Path, estratti: Path) -> None:
    """Estrae Murnau.app dal pacchetto e la scambia con quella installata (APP).

    La nuova si prepara accanto a quella in uso e poi le due si scambiano con os.replace: il Murnau aperto
    continua a girare fino al riavvio. Mai riscrivere i file dell'app in uso: macOS la chiuderebbe di colpo.
    Quella di prima poi si cancella (anche le copie che le versioni precedenti conservavano): è installata
    sempre una sola versione di Murnau. Cancellare i file di un'app aperta non la ferma."""
    with zipfile.ZipFile(zip_) as z:
        for nome in z.namelist():
            destinazione = (estratti / nome).resolve()
            if estratti.resolve() not in destinazione.parents and destinazione != estratti.resolve():
                raise RuntimeError("Il pacchetto contiene percorsi non validi.")
        z.extractall(estratti)
        # extractall non conserva i permessi: senza, l'eseguibile di Murnau.app non sarebbe più eseguibile.
        for info in z.infolist():
            permessi = info.external_attr >> 16 & 0o777
            if permessi and not info.is_dir():
                (estratti / info.filename).chmod(permessi)
    nuova = estratti / "Murnau.app"
    if not (nuova / "Contents" / "MacOS" / "Murnau").exists() or not (nuova / PROGRAMMA_NELL_APP / "app.py").exists():
        raise RuntimeError("Il pacchetto non contiene Murnau.")
    accanto = APP.with_name(".Murnau.app.nuova")
    shutil.rmtree(accanto, ignore_errors=True)
    shutil.copytree(nuova, accanto, symlinks=True)
    vecchia = APP.with_name(".Murnau.app.vecchia")
    shutil.rmtree(vecchia, ignore_errors=True)
    os.replace(APP, vecchia)
    try:
        os.replace(accanto, APP)
    except OSError:
        os.replace(vecchia, APP)  # lo scambio non è riuscito: resta quella di prima, intera
        raise
    dimentica_app(vecchia)
    shutil.rmtree(vecchia, ignore_errors=True)
    togli_versioni_precedenti()


def togli_versioni_precedenti() -> None:
    """Cancella le copie di Murnau.app che gli aggiornamenti fino alla 1.1.0 conservavano: resta installata
    una sola versione. Si fa dopo ogni aggiornamento e a ogni avvio dell'app installata (un aggiornamento
    fatto da una versione vecchia lascia ancora la sua copia)."""
    if not PRECEDENTI.exists():
        return
    for copia in PRECEDENTI.glob("*/Murnau.app"):
        dimentica_app(copia)
    shutil.rmtree(PRECEDENTI, ignore_errors=True)


LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/"
              "lsregister")


def dimentica_app(app: Path) -> None:
    """Toglie una copia di Murnau.app dall'elenco delle app del Mac (Launchpad, «Apri con»): resta solo
    quella installata."""
    try:
        subprocess.run([LSREGISTER, "-u", str(app)], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def _installa_programmi(nomi: list) -> None:
    _fase("Aggiorno " + ", ".join(nomi) + " con Homebrew")
    r = subprocess.run([brew(), "upgrade", *nomi], capture_output=True, text=True, timeout=3600)
    if r.returncode:
        raise RuntimeError("Homebrew: " + (r.stderr.strip().splitlines() or ["errore"])[-1])
    if "ollama" in nomi:
        # Ollama gira in sottofondo: va riavviato perché usi la versione nuova.
        _fase("Riavvio Ollama")
        servizi = subprocess.run([brew(), "services", "list"], capture_output=True, text=True).stdout
        if any(r.split()[:1] == ["ollama"] for r in servizi.splitlines()):
            subprocess.run([brew(), "services", "restart", "ollama"], capture_output=True)
        for _ in range(30):
            time.sleep(1)
            try:
                urllib.request.urlopen(f"{OLLAMA}/api/version", timeout=2)
                break
            except Exception:
                pass


def _installa_librerie(nomi: list) -> None:
    pip = [sys.executable, "-m", "pip", "--disable-pip-version-check"]
    prima = subprocess.run([*pip, "freeze"], capture_output=True, text=True).stdout
    _fase("Aggiorno le librerie Python")
    r = subprocess.run([*pip, "install", "-q", "-U", *nomi], capture_output=True, text=True, timeout=3600)
    prova = subprocess.run([sys.executable, "-c", "import " + ", ".join(MODULI)], capture_output=True, text=True,
                           timeout=600)
    if r.returncode or prova.returncode:
        _fase("Qualcosa non va: rimetto le librerie di prima")
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write(prima)
        subprocess.run([*pip, "install", "-q", "-r", f.name], capture_output=True, timeout=3600)
        Path(f.name).unlink(missing_ok=True)
        dettaglio = (r.stderr or prova.stderr).strip().splitlines()
        raise RuntimeError("le librerie nuove non funzionano con Murnau o con Vertov, ho rimesso quelle di prima"
                           + (f" ({dettaglio[-1]})" if dettaglio else ""))


def _installa_modello_visione(modello: str) -> None:
    _fase(f"Aggiorno {modello} (MB)")
    corpo = json.dumps({"model": modello, "stream": True}).encode()
    richiesta = urllib.request.Request(f"{OLLAMA}/api/pull", data=corpo, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(richiesta, timeout=None) as r:
        for riga in r:
            stato = json.loads(riga or b"{}")
            if stato.get("error"):
                raise RuntimeError(f"download non riuscito: {stato['error']}")
            if stato.get("total") and stato.get("completed") is not None:
                _fase(INSTALLAZIONE["fase"], stato["completed"] // 2**20, stato["total"] // 2**20)
    scaricate = leggi_stato().get("modelli_scaricati", {})
    scrivi_stato(modelli_scaricati={**scaricate, modello: _impronta_remota(modello)})


def _installa_modello_hf(repo: str) -> None:
    _fase(f"Aggiorno {repo.split('/')[-1]}")
    r = subprocess.run([sys.executable, "-c", "import sys; from huggingface_hub import snapshot_download; "
                        "snapshot_download(sys.argv[1], cache_dir=sys.argv[2])", repo, str(HF_CACHE)],
                       capture_output=True, text=True, timeout=3600)
    if r.returncode:
        raise RuntimeError("download non riuscito: " + (r.stderr.strip().splitlines() or ["errore"])[-1])


def installa(voci: list) -> None:
    if INSTALLAZIONE["attiva"]:
        raise RuntimeError("Un aggiornamento è già in corso.")
    INSTALLAZIONE.update(attiva=True, errore="", riavvia=False, fatto=False, fase="", fatti=0, totale=0,
                         riusciti=[], falliti=[])
    per_gruppo = {g: [v for v in voci if v["gruppo"] == g] for g in GRUPPI}

    # Prima i componenti, per ultima l'app (che chiede di riavviare). Un passo fallito non ferma gli altri.
    passi = []
    if per_gruppo["libreria"]:
        passi.append(("Librerie Python", lambda: _installa_librerie([v["nome"] for v in per_gruppo["libreria"]])))
    if per_gruppo["programma"]:
        passi.append((", ".join(v["nome"] for v in per_gruppo["programma"]),
                      lambda: _installa_programmi([v["nome"] for v in per_gruppo["programma"]])))
    for v in per_gruppo["modello"]:
        if v["chiave"].startswith("ollama:"):
            passi.append((v["nome"], lambda m=v["nome"]: _installa_modello_visione(m)))
        else:
            passi.append((v["nome"], lambda repo=v["repo"]: _installa_modello_hf(repo)))
    for v in per_gruppo["app"]:
        passi.append((f"Murnau {v['nuova']}", lambda v=v: _installa_app(v)))

    def lavoro():
        try:
            for nome, passo in passi:
                try:
                    passo()
                    INSTALLAZIONE["riusciti"].append(nome)
                except Exception as e:
                    INSTALLAZIONE["falliti"].append(f"{nome}: {_messaggio(e)}")
            fatti = {v["chiave"] for v in voci}
            scrivi_stato(saltati={k: i for k, i in leggi_stato().get("saltati", {}).items() if k not in fatti})
            INSTALLAZIONE["errore"] = "; ".join(INSTALLAZIONE["falliti"])
            INSTALLAZIONE["fatto"] = True
        finally:
            INSTALLAZIONE["attiva"] = False

    threading.Thread(target=lavoro, daemon=True).start()


def riavvia(porta: int) -> None:
    """Riapre Murnau appena questa istanza ha liberato la porta del server: la stessa Murnau.app da cui è stato
    aperto (Murnau.app lo dice al server con MURNAU_APP), o il programma dal Terminale."""
    scelta = Path(os.environ.get("MURNAU_APP", ""))
    bundle = scelta if os.environ.get("MURNAU_APP") and scelta.exists() else APP
    apri = ["open", str(bundle)] if bundle and bundle.exists() else [sys.executable, str(CARTELLA / "app.py")]
    script = (f"for i in $(seq 1 60); do nc -z 127.0.0.1 {porta} || break; sleep 0.5; done; "
              + " ".join(f"'{a}'" for a in apri))
    subprocess.Popen(["/bin/sh", "-c", script], start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
