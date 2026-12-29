"""
Worker eseguito in un QThread separato: la scansione (specie via
INSTREAM su directory grandi) può durare a lungo e non deve mai girare
nel thread della UI, altrimenti la finestra si blocca.

Comunica con la UI solo tramite segnali Qt, mai chiamando direttamente
widget da un altro thread.
"""

from __future__ import annotations

import itertools
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from PySide6.QtCore import QThread, Signal

from ..acknowledged import AckRegistry, ScanAcknowledgements
from ..clamd_client import (
    ClamdEndpoint,
    ClamdError,
    ClamdUnavailable,
    UnreadableRoot,
    root_problem,
)
from ..quarantine import Quarantine
from ..quarantine_location import root_inside
from ..quarantine_policy import QuarantinePolicy
from ..scan_exclusions import decide as decide_exclusion
from ..scan_totals import ScanTotals

# Intervallo minimo (secondi) tra due aggiornamenti di stato inviati alla
# UI. Su scansioni veloci (centinaia/migliaia di file al secondo) emettere
# un segnale Qt per OGNI file sommerge la coda eventi del thread GUI:
# ogni update di una QLabel il cui testo cambia (percorso file, contatori)
# forza Qt a ricalcolare il layout, e con decine di migliaia di
# ricalcoli al secondo il risultato visibile è uno sfarfallio/
# ridimensionamento continuo della finestra. Il conteggio interno resta
# comunque preciso al 100% indipendentemente dal throttling: cambia solo
# la frequenza con cui viene *mostrato*.
PROGRESS_THROTTLE_SECONDS = 0.15

# Se una pausa dura più di questi secondi, alla ripresa la sessione
# IDSESSION di clamd viene ricreata proattivamente (reset_session in
# clamd_client.py): clamd chiude da solo le sessioni lasciate inattive
# oltre IdleTimeout (default 30s in clamd.conf), quindi il primo file
# scansionato su una sessione chiusa durante una pausa lunga produrrebbe
# un errore finto — recuperato dalla ricostruzione automatica della
# sessione, ma intanto contato come errore e mostrato in lista per
# un file che in realtà sta bene. 25s lascia un margine sotto il
# default di clamd.
CLAMD_IDLE_SAFETY_SECONDS = 25.0


class ScanWorker(QThread):
    result_ready = Signal(object)  # ScanResult, solo per infetti/errori/troppo-grandi
    scanning = Signal(str)  # path del file che si sta iniziando a scansionare (throttled)
    progress = Signal(object)  # ScanTotals, throttled
    recovered = Signal(object, object)  # directory ed esiti del recupero
    quarantined = Signal(str)  # path originale del file appena messo in quarantena
    # Esito della quarantena automatica per ogni infetto, emesso SUBITO
    # DOPO il suo result_ready: (path, esito, dettaglio) con esito
    # "quarantined" (dettaglio = percorso in quarantena), "report_only"
    # (dettaglio = motivo, vedi quarantine_policy) o "failed" (dettaglio =
    # errore). Serve a chi deve dire all'utente cosa è successo DAVVERO al
    # file: prima la notifica del Real-Time diceva "messo in quarantena"
    # anche quando la quarantena era fallita.
    quarantine_outcome = Signal(str, str, str)
    error = Signal(str)
    # Sottocartella non leggibile (percorso, motivo): una per cartella, la
    # più alta, già contata in ScanTotals.unreadable_dirs. Non è un errore
    # di scansione, vedi clamd_client._iter_files.
    unreadable_dir = Signal(str, str)
    # Rilevamento «solo segnalazione» (policy) di cui l'utente ha già preso
    # visione (percorso, firma): non è un infetto, niente result_ready.
    acknowledged = Signal(str, str)
    # Rilevamento «solo segnalazione» nuovo (PendingReport), emesso dopo
    # result_ready e quarantine_outcome: la pagina Segnalazioni Euristiche lo offre per
    # la presa visione o l'eliminazione.
    report_only_found = Signal(object)
    # Scansione non eseguita o interrotta da un errore bloccante (radice
    # dentro un'esclusione, clamd irraggiungibile, errore di protocollo):
    # emesso prima di finished_scan, che arriva comunque, e prima di error
    # con lo stesso testo. Chi lo collega (pagina Scansione, scansione
    # programmata) lo usa per non registrare come "pulita" una scansione
    # che non ha controllato tutto; chi collega anche error riconosce il
    # duplicato perché aborted è già arrivato.
    aborted = Signal(str)
    finished_scan = Signal(object)  # ScanTotals
    # Segnali di pausa: emessi dal worker quando entra/esce EFFETTIVAMENTE
    # dalla pausa. Un pause() richiesto mentre un file grosso è ancora in
    # streaming ha effetto solo al confine tra due file: lo stato "In
    # pausa" nella UI deve seguire questi segnali, non il click sul
    # pulsante (che è una richiesta, non un dato acquisito).
    paused = Signal()
    resumed = Signal()

    def __init__(
        self,
        endpoint: ClamdEndpoint,
        target: "Path | list[Path]",
        quarantine_dir: Optional[Path] = None,
        auto_quarantine: bool = False,
        exclude_dirs: Iterable["str | Path"] = (),
        strict_roots: bool = False,
        client_factory: Optional[Callable[..., Any]] = None,
        policy: Optional[QuarantinePolicy] = None,
        acknowledgements: Optional[AckRegistry] = None,
        parent=None,
        *, realtime: bool = False,
    ) -> None:
        super().__init__(parent)
        self.endpoint = endpoint
        self.realtime = realtime
        # Una o più destinazioni (selezione multipla da Dolphin): una sola
        # scansione, contatori e report unici.
        self.targets = list(target) if isinstance(target, (list, tuple)) else [target]
        self.target = self.targets[0]
        self.quarantine_dir = quarantine_dir
        self.auto_quarantine = auto_quarantine
        # Esclusioni configurate (scan_exclusions), nella forma salvata:
        # expanduser e resolve avvengono in run(), cioè al momento della
        # scansione, come fa la CLI per il timer. Tupla: copia immutabile,
        # niente condivisione con la lista del chiamante fra thread.
        self.exclude_dirs = tuple(exclude_dirs)
        # Scansione programmata: ogni destinazione dev'essere una directory
        # esistente, e si percorre nella forma risolta (come la CLI), perché
        # le esclusioni si confrontano in forma canonica. Il controllo sta
        # qui e non nel chiamante per non fare stat() nel thread della GUI.
        self.strict_roots = strict_roots
        # Factory iniettabile per i test (finto client senza clamd reale):
        # None = produzione, ClamdClient vero. I test della pausa hanno
        # bisogno di un client che produca risultati a ritmo controllato,
        # altrimenti sarebbero dipendenti da un demone esterno.
        self._client_factory = client_factory
        # Regola "solo segnalazione" (firme euristiche, archivi di posta):
        # la stessa della CLI. Iniettabile per i test.
        self.policy = policy if policy is not None else QuarantinePolicy()
        # Registro delle prese visione; None = quello predefinito. Letto
        # solo al primo rilevamento «solo segnalazione».
        self.acknowledgements = acknowledgements
        self._stop_requested = False
        # Stato di pausa. Letti/scritti da thread diversi (UI e worker):
        # l'assegnazione di un bool è atomica sotto GIL e threading.Event
        # è thread-safe, non serve altro.
        self._pause_requested = False
        self._wake = threading.Event()

    def stop(self) -> None:
        self._stop_requested = True
        # Se il worker è fermo in pausa, sveglialo subito: il loop di
        # attesa ricontrolla _stop_requested ed esce senza riprendere.
        self._wake.set()

    def pause(self) -> None:
        """Richiede la pausa. Ha effetto al confine tra due file: il file
        in corso di streaming viene completato, poi il worker si ferma
        (granularità voluta: niente metà-file in stato ambiguo)."""
        self._pause_requested = True

    def resume(self) -> None:
        self._pause_requested = False
        self._wake.set()

    @property
    def is_pause_requested(self) -> bool:
        return self._pause_requested

    def _wait_while_paused(self) -> float:
        """Blocca il worker finché è richiesta la pausa.

        Ritorna la durata della pausa in secondi (0.0 se non era in
        pausa): serve al chiamante per decidere se ricreare la sessione
        clamd alla ripresa (vedi CLAMD_IDLE_SAFETY_SECONDS).
        """
        if not self._pause_requested:
            return 0.0
        started = time.monotonic()
        self.paused.emit()
        while self._pause_requested and not self._stop_requested:
            # Timeout corto: il worker ricontrolla le condizioni ogni
            # mezzo secondo invece di dormire indefinitamente su un
            # Event che nessuno setta (difesa contro ogni futuro bug
            # che "perda" una resume()).
            self._wake.wait(timeout=0.5)
            self._wake.clear()
        duration = time.monotonic() - started
        if not self._stop_requested:
            self.resumed.emit()
        return duration

    def _blocking_problem(self, quarantine_root: Optional[Path]) -> Optional[str]:
        """
        Motivo per non avviare la scansione, o None. Con strict_roots
        verifica anche le destinazioni e le sostituisce con la loro forma
        risolta.

        _iter_files non percorre una radice che sta dentro un'esclusione:
        senza questo controllo la scansione finirebbe con zero file e
        nessun errore, cioè pulita senza aver controllato nulla. La regola
        è quella del salvataggio (scan_exclusions, quarantine_location),
        rivalutata qui perché un symlink può essere stato ripuntato nel
        frattempo, e qui invece che nel chiamante perché resolve() e
        stat() su un mount di rete irraggiungibile bloccherebbero il
        thread della GUI.

        Le esclusioni della traversata valgono solo per le directory.
        La quarantena invece va controllata anche sui file espliciti:
        inside_quarantine ne scarterebbe il risultato.

        Ogni destinazione passa prima da root_problem, con o senza
        strict_roots: inesistente (anche un file del Real-Time sparito fra
        accodamento ed esecuzione), symlink rotto, né directory né file
        regolare, directory illeggibile. os.walk non percorrerebbe una
        radice del genere e la scansione finirebbe pulita a zero file (vedi
        clamd_client.UnreadableRoot). Per la pianificazione il percorso
        assoluto deve ancora identificare una directory a ogni esecuzione.
        """
        chosen = [Path(t).expanduser() for t in self.targets]
        if self.strict_roots:
            for t, path in zip(self.targets, chosen):
                if not path.is_absolute():
                    # Risolto sulla cwd, arbitraria per una GUI lanciata dal
                    # menu: meglio un errore che una cartella a caso.
                    return f"La cartella da scansionare «{t}» non è un percorso assoluto."
        # Regola unica della radice (clamd_client.root_problem), come nella
        # CLI: su ogni destinazione nella forma scelta dall'utente, prima di
        # resolve() (che renderebbe un symlink rotto un percorso inesistente
        # qualunque) e prima di scansionarne una. Una destinazione non
        # valida in una selezione multipla ferma tutta la scansione: niente
        # scansioni parziali presentate come complete.
        for path in chosen:
            problem = root_problem(path)
            if problem:
                return f"Il percorso da scansionare {problem}"
        resolved = [path.resolve() for path in chosen]
        if self.strict_roots:
            for original, path in zip(chosen, resolved):
                if not path.is_dir():
                    return f"La cartella programmata «{original}» non è più una directory."
            # Da qui la traversata usa la forma risolta (effetto voluto).
            self.targets = resolved
            self.target = resolved[0]
        dirs = [p for p in resolved if p.is_dir()]
        if quarantine_root is not None:
            # Un evento del watcher su un file appena isolato resta silenzioso.
            checked = dirs if self.realtime else resolved
            destinations = {f"destinazione n. {i}": p for i, p in enumerate(checked, 1)}
            problem = root_inside(quarantine_root, destinations)
            if problem:
                return f"Cartella di quarantena: {problem}"
        # Etichette per i messaggi: il percorso è già nel testo della regola.
        if len(dirs) == 1:
            roots = {"cartella da scansionare": dirs[0]}
        else:
            roots = {f"cartella da scansionare n. {i}": p for i, p in enumerate(dirs, 1)}
        if not roots:
            return None
        for raw in self.exclude_dirs:
            decision = decide_exclusion(str(raw), roots=roots)
            if not decision.usable:
                return f"Cartella esclusa: {decision.error}"
        return None

    def _not_started(self, reason: str) -> None:
        """Scansione non eseguita: aborted con il motivo, poi
        finished_scan, così le pagine usano il percorso «non completata»
        (stato, referto, Cronologia con il motivo, notifica)."""
        message = f"Scansione non eseguita. {reason}"
        self.aborted.emit(message)
        self.error.emit(message)
        self.progress.emit(ScanTotals())
        self.finished_scan.emit(ScanTotals())

    def run(self) -> None:
        # Ogni eccezione prima della traversata diventa una scansione non
        # eseguita (0.1.17): prima client, Quarantine e resolve() erano
        # fuori da ogni try, e un errore terminava il thread senza aborted
        # né finished_scan, con la pagina «in corso» fino al riavvio.
        #
        # Il client si costruisce solo da ClamdEndpoint.new_client(): socket
        # Unix o TCP, qui non fa differenza.
        factory = self._client_factory or self.endpoint.new_client
        try:
            client = factory()
        except Exception as exc:  # noqa: BLE001 - motivo mostrato all'utente
            self._not_started(f"Client di clamd non utilizzabile ({self.endpoint.describe()}): {exc}")
            return

        # I file dentro la directory di quarantena sono i dati stessi
        # dell'applicazione (infetti già gestiti + index.json): se il
        # percorso scansionato li copre (es. scansione di tutta la home),
        # verrebbero ri-rilevati a ogni esecuzione, gonfiando per sempre
        # infetti/errori con "fantasmi" già gestiti. Questo filtro scarta
        # i risultati provenienti dalla quarantena PRIMA di ogni conteggio;
        # l'esclusione a monte (per non leggerli proprio) appartiene alla
        # traversata in clamd_client.scan_stream.
        try:
            quarantine = Quarantine(self.quarantine_dir) if self.quarantine_dir else None
            if quarantine is not None and quarantine.recovered:
                self.recovered.emit(self.quarantine_dir, list(quarantine.recovered))
            quarantine_root = self.quarantine_dir.resolve() if self.quarantine_dir else None
        except Exception as exc:  # noqa: BLE001 - stesso testo della CLI
            self._not_started(f"Quarantena non utilizzabile: {exc}")
            return

        def inside_quarantine(p: Path) -> bool:
            if quarantine_root is None:
                return False
            try:
                return p.resolve().is_relative_to(quarantine_root)
            except OSError:
                # Es. file sparito nel frattempo: non è un motivo per
                # interrompere la scansione, semplicemente non filtrare.
                return False

        scanned = 0
        infections = 0
        errors = 0
        too_large = 0
        unreadable_dirs = 0
        acknowledged = 0
        io_faults = 0
        acks = ScanAcknowledgements(self.acknowledgements)

        def totals() -> ScanTotals:
            return ScanTotals(
                scanned, infections, errors, too_large, unreadable_dirs, acknowledged, io_faults,
            )

        try:
            blocked = self._blocking_problem(quarantine_root)
        except OSError as exc:
            blocked = f"impossibile verificare le cartelle escluse: {exc}"
        if blocked:
            self._not_started(blocked)
            return

        # Gate temporale condiviso tra l'aggiornamento "sto scansionando
        # X" e l'aggiornamento dei contatori: un'unica cadenza per
        # entrambi, così la UI riceve un "tick" di stato coerente invece
        # di due flussi di segnali indipendenti che si accavallano.
        last_emit = 0.0

        def on_file_start(p: Path) -> None:
            nonlocal last_emit
            if inside_quarantine(p):
                return
            now = time.monotonic()
            if now - last_emit >= PROGRESS_THROTTLE_SECONDS:
                self.scanning.emit(str(p))
                last_emit = now

        def on_unreadable_dir(p: Path, exc: OSError) -> None:
            nonlocal unreadable_dirs
            unreadable_dirs += 1
            self.unreadable_dir.emit(str(p), exc.strerror or str(exc))

        try:
            # Pattern while/next invece del for: la pausa va verificata
            # TRA due next(), cioè PRIMA che il generatore scansioni il
            # file successivo. Con un for il check cadrebbe dopo aver
            # ricevuto il risultato, troppo tardi: il file successivo
            # sarebbe comunque stato scansionato durante la pausa.
            # exclude_dirs: la quarantena va esclusa PRIMA di leggere i
            # file, come già fa la CLI. Il filtro inside_quarantine() qui
            # sotto resta come rete di sicurezza sui risultati, ma da solo
            # significava rileggere e re-inviare a clamd ogni file già
            # quarantenato a ogni scansione che copre la quarantena (es.
            # tutta la home), per poi scartarne il risultato.
            # Le esclusioni configurate si risolvono qui, a ogni scansione:
            # un symlink cambiato dopo il salvataggio segue la destinazione
            # attuale (il matching in _iter_files è letterale).
            exclude_dirs = [Path(e).expanduser().resolve() for e in self.exclude_dirs]
            if quarantine_root:
                exclude_dirs.append(quarantine_root)
            iterator = itertools.chain.from_iterable(
                client.scan_stream(
                    t,
                    on_file_start=on_file_start,
                    exclude_dirs=exclude_dirs,
                    on_unreadable_dir=on_unreadable_dir,
                )
                for t in self.targets
            )
            while True:
                paused_for = self._wait_while_paused()
                if paused_for > CLAMD_IDLE_SAFETY_SECONDS:
                    # Sessione quasi certamente chiusa da clamd durante
                    # la pausa (IdleTimeout): ricreala PRIMA del prossimo
                    # file, così alla ripresa non arriva un errore finto
                    # sul primo file. getattr difensivo: finché
                    # clamd_client non espone reset_session() questo non
                    # fa nulla (la ricostruzione automatica su errore
                    # copre comunque il caso, pagandola in un falso
                    # errore in lista).
                    reset_session = getattr(client, "reset_session", None)
                    if callable(reset_session):
                        reset_session()
                if self._stop_requested:
                    # Conserva i conteggi parziali, ma segnala prima il motivo al referto.
                    self.aborted.emit("Scansione interrotta dall'utente.")
                    break
                try:
                    result = next(iterator)
                except StopIteration:
                    break

                # File dentro la quarantena: scartati prima di ogni
                # conteggio. Non sono dati dell'utente, sono i nostri:
                # non devono comparire né nei risultati né nei totali,
                # e la matematica scanned = clean + infected + errors
                # + too_large resta coerente.
                if inside_quarantine(Path(result.path)):
                    continue

                scanned += 1

                # La policy prima di tutto: decide la quarantena automatica
                # e quali rilevamenti possono avere una presa visione. Il
                # registro si consulta solo dopo il suo «solo segnalazione»,
                # così una presa visione non nasconde mai un rilevamento da
                # quarantena.
                decision = None
                pending = None
                if result.infected:
                    decision = self.policy.decide(Path(result.path), result.signature)
                    if not decision.quarantine:
                        identity = acks.identify(Path(result.path))
                        if acks.already_evaluated(identity, result.signature):
                            acknowledged += 1
                            self.acknowledged.emit(result.path, result.signature or "")
                            continue
                        pending = acks.report_new(
                            Path(result.path), result.signature, decision.reason or "",
                            identity,
                        )

                if result.too_large:
                    # Non è un malfunzionamento: il file supera
                    # StreamMaxLength (clamd.conf) e semplicemente non è
                    # stato verificato — va tenuto distinto dagli errori
                    # veri, altrimenti l'utente pensa che qualcosa si sia
                    # rotto quando in realtà è solo un file grande.
                    too_large += 1
                elif result.status == "ERROR":
                    errors += 1
                    if result.io_fault:
                        io_faults += 1

                outcome = None
                if result.infected and self.auto_quarantine and quarantine is not None:
                    if not decision.quarantine:
                        outcome = ("report_only", decision.reason or "")
                    else:
                        try:
                            entry = quarantine.quarantine_file(Path(result.path), result.signature)
                            # NON sovrascriviamo result.path: l'utente nella GUI
                            # deve vedere dov'era il file originale, non il
                            # percorso nascosto della quarantena.
                            self.quarantined.emit(result.path)
                            outcome = ("quarantined", entry.quarantined_path)
                        except Exception as exc:  # noqa: BLE001
                            self.error.emit(f"Quarantena fallita per {result.path}: {exc}")
                            outcome = ("failed", str(exc))

                if result.infected:
                    infections += 1

                if result.infected or result.status == "ERROR" or result.too_large:
                    # I file "puliti" (la stragrande maggioranza in una
                    # scansione tipica) non producono nessuna riga in
                    # lista: emettere un segnale per ognuno di essi è
                    # overhead puro, oltre che una delle cause dello
                    # sfarfallio della finestra durante scansioni grandi.
                    self.result_ready.emit(result)

                if outcome is not None:
                    # Dopo result_ready: le connessioni queued preservano
                    # l'ordine, quindi la riga "INFETTO" è già in lista
                    # quando arriva l'esito che la completa.
                    self.quarantine_outcome.emit(result.path, *outcome)

                if pending is not None:
                    self.report_only_found.emit(pending)

                now = time.monotonic()
                if now - last_emit >= PROGRESS_THROTTLE_SECONDS:
                    self.progress.emit(totals())
                    last_emit = now

        except UnreadableRoot as exc:
            # La sonda in _blocking_problem era passata (permessi cambiati
            # nel frattempo), oppure la radice non è una directory: un file
            # non si sonda, e un FIFO o un dispositivo arrivano qui. Stessa
            # regola e stesso testo della sonda (clamd_client.root_problem).
            message = f"Scansione non eseguita. Il percorso da scansionare {exc}"
            self.aborted.emit(message)
            self.error.emit(message)
        except ClamdUnavailable as exc:
            # Una sola segnalazione invece di una riga ERROR per file: la
            # scansione è incompleta, non "con errori".
            message = f"clamd non raggiungibile su {exc.where}: {exc}. Scansione incompleta."
            self.aborted.emit(message)
            self.error.emit(message)
        except (ClamdError, OSError) as exc:
            message = f"Errore di comunicazione con clamd ({self.endpoint.describe()}): {exc}"
            self.aborted.emit(message)
            self.error.emit(message)

        acks.finish()
        for problem in acks.problems:
            self.error.emit(f"Prese visione: {problem}")

        # Emissione finale non soggetta a throttling: garantisce che i
        # contatori mostrati combacino sempre col totale reale, anche se
        # l'ultimo tick periodico risale a prima dell'ultimo file scansionato.
        self.progress.emit(totals())
        self.finished_scan.emit(totals())
