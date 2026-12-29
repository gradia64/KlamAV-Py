"""
Gestione quarantena, separata dalla UI (a differenza di kuarantine.cpp
in klamav 0.22, che mescolava logica di spostamento file, dialog Qt e
lettura/scrittura KConfig nella stessa classe).

I metadata sono in un JSON accanto ai file quarantenati: niente database
esterno da mantenere per un caso d'uso così semplice.

File di servizio nella directory (tutti 0600, directory 0700):
  index.json                  l'indice
  index.json.lock             lock flock, mai troncato né riscritto
  .index.json.<uuid>.tmp      temporaneo della scrittura atomica
  index.json.corrupt-<...>    indice illeggibile messo da parte (mai
                              cancellato: serve a recuperare a mano)
  .<nome>.intent              intento di una quarantena in corso (vedi
                              _write_intent e recover_interrupted)
  .<nome>.intent-pending      intento in preparazione, non ancora
                              pubblicato: il recupero lo ignora (o lo
                              toglie se nessuno ne tiene il lock)
  .<nome>.copy                la stessa quarantena procede per copia
  .<nome>.intent.corrupt-<...> intento non valido messo da parte (mai
                              cancellato, come index.json.corrupt-*)

Fiducia: .intent ha la stessa fiducia di index.json. Si valida con le
stesse regole prima di usarne un campo (_entry_problem), e i percorsi che
il recupero tocca fuori dalla quarantena devono avere la forma che
quarantine_file scrive. Un intento non valido non deve far sollevare il
costruttore: la GUI non si avvierebbe più e la CLI uscirebbe con 1.
"""

from __future__ import annotations

import errno
import fcntl
import json
import math
import os
import re
import stat
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import List, NamedTuple, Optional, Tuple

from .private_files import ensure_private_dir, open_private_fd, write_private_text

# Un indice legittimo occupa qualche centinaio di byte per voce: 16 MiB
# sono decine di migliaia di file in quarantena. Oltre, il file non è un
# indice plausibile e non va caricato in memoria per intero.
MAX_INDEX_BYTES = 16 * 1024 * 1024
COPY_CHUNK = 1024 * 1024
INTENT_SUFFIX = ".intent"
# Nome dell'intento finché non è completo e bloccato: non deve terminare
# con INTENT_SUFFIX, perché il recupero non lo prenda per un intento.
INTENT_PENDING_SUFFIX = ".intent-pending"
# Tentativi di _write_intent quando un recupero concorrente toglie il
# temporaneo prima che il lock sia preso (vedi lì).
_INTENT_ATTEMPTS = 3
# Accanto all'intento, creato prima di iniziare una copia fra filesystem:
# dice al recupero quale delle due strade era stata presa. Il dispositivo
# non basta: un rename fra due mount dello stesso filesystem (bind mount)
# dà EXDEV con lo stesso st_dev.
COPY_MARK_SUFFIX = ".copy"
# Una quarantena per copia (EXDEV) crea la copia 0600 e la porta a 0400
# solo dopo fsync: 0400 è il segno che la copia è completa.
_COMPLETE_COPY_MODE = 0o400


@dataclass
class QuarantineEntry:
    original_path: str
    quarantined_path: str
    signature: Optional[str]
    timestamp: float
    # Permessi POSIX del file al momento della quarantena (es. 0o755),
    # da ripristinare al momento del restore. Optional con default None
    # per compatibilità con index.json scritti da versioni precedenti,
    # che non avevano questo campo.
    original_mode: Optional[int] = None


_ENTRY_FIELDS = {f.name for f in fields(QuarantineEntry)}
_REQUIRED_FIELDS = {"original_path", "quarantined_path", "timestamp"}
# Nome temporaneo dell'originale nella quarantena per copia, come lo
# scrive quarantine_file: l'unico che il recupero può cancellare.
_STAGING_NAME = re.compile(r"\.klamav-quarantena-[0-9a-f]{32}")
INTENT_CORRUPT_INFIX = f"{INTENT_SUFFIX}.corrupt-"


def _is_int(value) -> bool:
    # bool è una sottoclasse di int: True non è un permesso né un inode.
    return isinstance(value, int) and not isinstance(value, bool)


def _entry_problem(item) -> Optional[str]:
    """Motivo per cui un dizionario non è una voce valida (dell'indice o
    di un intento), o None. Regole condivise fra _parse_index e il
    recupero: l'intento ha la stessa fiducia dell'indice."""
    if not isinstance(item, dict) or not _REQUIRED_FIELDS <= item.keys():
        return "voce malformata"
    for key in ("original_path", "quarantined_path"):
        value = item[key]
        if not isinstance(value, str) or not value or "\0" in value:
            return f"{key} non valido"
    timestamp = item["timestamp"]
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) \
            or not math.isfinite(timestamp):
        return "timestamp non valido"
    if not isinstance(item.get("signature"), (str, type(None))):
        return "signature non valida"
    mode = item.get("original_mode")
    if mode is not None and not (_is_int(mode) and 0 <= mode <= 0o7777):
        return "original_mode non valido"
    return None


class QuarantineError(RuntimeError):
    pass


class RecoveryOutcome(NamedTuple):
    """Un'operazione ripresa da recover_interrupted()."""

    quarantined: Path  # il file (previsto) nella directory di quarantena
    outcome: str  # «completata», «annullata: …», «non recuperata: …»
    # Percorso originale dall'intento; None se l'intento non era valido.
    original: Optional[str] = None


def describe_recovery(item: RecoveryOutcome) -> str:
    """Testo per l'utente di un esito del recupero: lo stesso nella
    pagina Quarantena, nella notifica della tray e su stderr della CLI."""
    if item.original is not None:
        return f"Quarantena interrotta di {item.original}: {item.outcome}"
    return f"Quarantena interrotta ({item.quarantined}): {item.outcome}"


class _CorruptIndex(Exception):
    pass


class _IndexWriteFailed(Exception):
    """Intento valido da riprovare al prossimo caricamento."""


class _InvalidIntent(Exception):
    pass


def _parse_index_file(index_path: Path) -> List[QuarantineEntry]:
    """Legge e valida un indice. FileNotFoundError se manca,
    _CorruptIndex per qualunque contenuto non plausibile. Nessun lock e
    nessuna scrittura: la scrittura atomica garantisce uno snapshot
    completo."""
    try:
        fd = os.open(index_path,
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise _CorruptIndex(f"indice non apribile: {exc}") from exc
    # Il tipo prima di fdopen(): su una directory fdopen() solleva
    # IsADirectoryError, che non è _CorruptIndex, quindi la messa da parte
    # non scattava, la quarantena restava inservibile e il descrittore
    # restava aperto a ogni tentativo (penetration test della 0.1.19).
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _CorruptIndex("l'indice non è un file regolare")
        if st.st_size > MAX_INDEX_BYTES:
            raise _CorruptIndex(f"indice di dimensione anomala ({st.st_size} byte)")
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(MAX_INDEX_BYTES + 1)
    if len(data) > MAX_INDEX_BYTES:
        raise _CorruptIndex("indice cresciuto durante la lettura")

    try:
        raw = json.loads(data.decode("utf-8"))
    # RecursionError: un documento annidato in profondità, ben sotto
    # MAX_INDEX_BYTES (bastano 64 KiB di «[»), è contenuto non plausibile
    # come un JSON malformato.
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise _CorruptIndex(f"JSON non valido: {exc}") from exc
    if not isinstance(raw, list):
        raise _CorruptIndex("la radice dell'indice non è una lista")

    entries = []
    for n, item in enumerate(raw):
        problem = _entry_problem(item)
        if problem is not None:
            raise _CorruptIndex(f"voce {n}: {problem}")
        # Campi sconosciuti ignorati invece di far fallire tutto: un
        # indice scritto da una versione più recente resta leggibile
        # dopo un downgrade.
        known = {k: v for k, v in item.items() if k in _ENTRY_FIELDS}
        known.setdefault("signature", None)
        entries.append(QuarantineEntry(**known))
    return entries


def peek_entries(quarantine_dir: Path) -> List[QuarantineEntry]:
    """Voci dell'indice di una quarantena esistente, in sola lettura: niente
    creazione della directory, niente lock, niente recupero delle
    operazioni interrotte né messa da parte di un indice corrotto (che
    solleva QuarantineError). Per chi deve solo guardare, per esempio le
    Impostazioni che contano le voci della quarantena che si sta lasciando:
    costruire Quarantine lì completava o annullava operazioni interrotte
    come effetto collaterale, nel thread della GUI."""
    try:
        return _parse_index_file(Path(quarantine_dir) / "index.json")
    except FileNotFoundError:
        return []
    except _CorruptIndex as exc:
        raise QuarantineError(f"indice della quarantena non valido: {exc}") from exc


class Quarantine:
    """
    Directory di quarantena con permessi 0700, un JSON di indice
    (`index.json`) e i file rinominati con un identificatore non
    prevedibile (timestamp + UUID) per evitare sia collisioni tra file
    omonimi provenienti da directory diverse (uno dei problemi elencati
    nel TODO originale di klamav: "allow multiple instances of same
    filename in quarantine"), sia la conservazione su disco del nome
    file originale in chiaro.
    """

    def __init__(self, quarantine_dir: Path):
        self.dir = Path(quarantine_dir)
        # ensure_private_dir invece di mkdir + chmod: la chmod passa da un
        # descrittore aperto con O_NOFOLLOW e verifica il proprietario.
        # Con Path.chmod(), che segue i symlink, una "directory di
        # quarantena" sostituita da un link avrebbe reso 0700 il bersaglio
        # e poi ci avremmo scritto dentro i file infetti.
        ensure_private_dir(self.dir)
        self.index_path = self.dir / "index.json"
        self.lock_path = self.index_path.with_name(self.index_path.name + ".lock")
        # Ultimo recupero da indice corrotto eseguito da QUESTA istanza:
        # (file messo da parte, motivo). La GUI non deve dipendere da
        # questo attributo (il recupero può averlo fatto un'altra istanza,
        # es. il worker Real-Time): usa corrupt_backups().
        self.last_recovery: Optional[Tuple[Path, str]] = None
        # Operazioni riprese da recover_interrupted() in questa istanza,
        # mostrate da CLI e GUI con describe_recovery().
        self.recovered: List[RecoveryOutcome] = []
        with self._index_lock():
            if not self.index_path.exists():
                self._write_index([])
            self._recover_interrupted_locked()

    # -- lock e indice ---------------------------------------------------

    @contextmanager
    def _index_lock(self):
        """Lock esclusivo (fcntl.flock) sulle sequenze read-modify-write
        di index.json.

        GUI, CLI e worker del timer utente systemd possono modificare la
        quarantena contemporaneamente. La scrittura atomica protegge i
        LETTORI, non il read-modify-write: due processi che leggono lo
        stesso indice e riscrivono ognuno con la propria voce perdono
        quella dell'altro. fcntl è POSIX: questo progetto è Linux-only per
        costruzione (clamd, systemd, pkexec).

        Il lock file è creato 0600 senza seguire symlink e senza
        troncamento (open(..., "w") lo troncava a ogni apertura e ne
        lasciava i permessi all'umask: 0664 con l'umask 0002 di Debian).
        """
        fd = open_private_fd(self.lock_path, os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _parse_index(self) -> List[QuarantineEntry]:
        """Legge e valida l'indice. FileNotFoundError se manca,
        _CorruptIndex per qualunque contenuto non plausibile."""
        return _parse_index_file(self.index_path)

    def _load_index(self) -> List[QuarantineEntry]:
        """Indice per un read-modify-write. Da chiamare con il lock tenuto.

        Degradazione controllata invece di un'eccezione che blocca ogni
        operazione: un indice corrotto (disco pieno, crash di una versione
        vecchia senza scrittura atomica) viene RINOMINATO, mai cancellato,
        e si riparte da vuoto. I file in quarantena restano dove sono e
        compaiono in orphans(), recuperabili a mano con l'indice salvato.
        """
        try:
            return self._parse_index()
        except FileNotFoundError:
            self._write_index([])
            return []
        except _CorruptIndex as exc:
            backup = self.dir / (
                f"{self.index_path.name}.corrupt-"
                f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
            )
            os.rename(self.index_path, backup)
            self._write_index([])
            self.last_recovery = (backup, str(exc))
            return []

    def _write_index(self, entries: List[QuarantineEntry]) -> None:
        # Scrittura atomica e privata (temporaneo 0600 con nome univoco,
        # fsync, os.replace): chi legge vede sempre l'indice vecchio o il
        # nuovo per intero. Va chiamata con _index_lock() tenuto:
        # l'atomicità protegge i lettori, non gli scrittori.
        write_private_text(
            self.index_path, json.dumps([asdict(e) for e in entries], indent=2)
        )

    def _require_inside(self, quarantined_path: str) -> Path:
        """Difesa in profondità per delete/restore: il percorso viene
        dall'indice, e un indice manomesso non deve poter far cancellare o
        spostare file fuori dalla quarantena."""
        p = Path(quarantined_path)
        if p.parent.resolve() != self.dir.resolve():
            raise QuarantineError(
                f"{quarantined_path} non è nella directory di quarantena: "
                "voce dell'indice non valida, operazione rifiutata"
            )
        return p

    # -- intento e recupero ----------------------------------------------

    def _intent_path(self, dest: Path) -> Path:
        return self.dir / f".{dest.name}{INTENT_SUFFIX}"

    def _pending_intent_path(self, dest: Path) -> Path:
        return self.dir / f".{dest.name}{INTENT_PENDING_SUFFIX}"

    def _copy_mark_path(self, dest: Path) -> Path:
        return self.dir / f".{dest.name}{COPY_MARK_SUFFIX}"

    def _write_intent(self, dest: Path, record: dict) -> int:
        """
        Registra una quarantena in corso PRIMA di toccare il file, e ritorna
        il descrittore che ne tiene il lock (flock) fino alla fine.

        Senza intento, un crash fra lo spostamento (o la copia) e la
        scrittura dell'indice lasciava il file in quarantena senza voce,
        cioè non ripristinabile dalla UI; con la copia fra filesystem
        poteva restare anche l'originale infetto, sotto un nome nascosto
        nella sua directory. recover_interrupted() completa o annulla
        l'operazione. Il lock distingue un'operazione in corso (in un altro
        processo: GUI, CLI, timer) da una interrotta: il kernel lo rilascia
        alla morte del processo.

        L'intento nasce con un nome che il recupero non considera
        (INTENT_PENDING_SUFFIX) e si pubblica solo con lock, contenuto e
        fsync: creato direttamente col nome definitivo, un recupero
        concorrente poteva aprirlo fra la creazione e il flock, trovarlo
        vuoto, prenderlo per un intento scritto a metà e cancellarlo
        mentre l'operazione proseguiva senza. La pubblicazione è un link():
        non sovrascrive mai un intento esistente, e il lock, preso sul
        descrittore, vale per entrambi i nomi dello stesso inode.
        """
        path = self._intent_path(dest)
        pending = self._pending_intent_path(dest)
        data = json.dumps(record).encode("utf-8")
        for _ in range(_INTENT_ATTEMPTS):
            fd = open_private_fd(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                if os.fstat(fd).st_nlink == 0:
                    # Un recupero ha preso il lock prima di noi e ha tolto
                    # il temporaneo, come un residuo di crash: si riparte
                    # con un temporaneo nuovo. Il file non è stato toccato.
                    os.close(fd)
                    continue
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view):]
                os.fsync(fd)
                os.link(pending, path)
            except BaseException:
                os.close(fd)
                pending.unlink(missing_ok=True)
                raise
            try:
                pending.unlink()
            except OSError:
                pass  # lo toglie il recupero, quando il lock sarà libero
            return fd
        raise QuarantineError(
            f"impossibile registrare l'intento della quarantena in {self.dir}: "
            "temporaneo rimosso da un recupero concorrente a ogni tentativo"
        )

    def _clear_intent(self, dest: Path, fd: int) -> None:
        # Prima l'unlink, poi la chiusura (che rilascia il lock): nessun
        # altro processo vede l'intento senza lock mentre esiste ancora.
        self._copy_mark_path(dest).unlink(missing_ok=True)
        self._intent_path(dest).unlink(missing_ok=True)
        os.close(fd)

    def recover_interrupted(self) -> List[RecoveryOutcome]:
        """Completa o annulla le quarantene interrotte (vedi _write_intent).
        Eseguita anche alla creazione dell'istanza."""
        with self._index_lock():
            return self._recover_interrupted_locked()

    def _recover_interrupted_locked(self) -> List[RecoveryOutcome]:
        done = []
        for intent in sorted(self.dir.glob(f".*{INTENT_SUFFIX}")):
            try:
                fd = os.open(intent, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            except OSError:
                continue
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    continue  # operazione in corso in un altro processo
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    continue
                dest_name = intent.name[1:-len(INTENT_SUFFIX)]
                mark = self.dir / f".{dest_name}{COPY_MARK_SUFFIX}"
                try:
                    outcome = self._recover_one(os.read(fd, 64 * 1024), copying=mark.exists())
                except _IndexWriteFailed as exc:
                    # Conserva anche il segno di copia per il prossimo tentativo.
                    done.append(RecoveryOutcome(
                        self.dir / dest_name, f"recupero rinviato: indice non salvato ({exc})"))
                    continue
                except Exception as exc:  # noqa: BLE001 - mai dal costruttore
                    # Intento non valido o errore imprevisto: l'intento si
                    # mette da parte (mai cancellato) e dest, se c'è, resta
                    # dov'è, visibile in orphans(). Il segno di copia resta
                    # accanto per chi recupera a mano.
                    done.append(self._set_aside_intent(intent, dest_name, exc))
                    continue
                mark.unlink(missing_ok=True)
                intent.unlink(missing_ok=True)
                if outcome is not None:
                    done.append(outcome)
            finally:
                os.close(fd)
        self._remove_stale_pending_intents()
        self.recovered.extend(done)
        return done

    def _remove_stale_pending_intents(self) -> None:
        """Toglie i temporanei d'intento rimasti da un crash. Un intento
        mai pubblicato vuol dire che il file non è stato toccato, quindi
        non c'è niente da recuperare. Solo se il lock è libero: altrimenti
        un'operazione viva lo sta ancora preparando. Un temporaneo vuoto
        con il lock libero può anche essere un'operazione fra la creazione
        e il flock: _write_intent se ne accorge (st_nlink a zero) e
        riparte."""
        for pending in sorted(self.dir.glob(f".*{INTENT_PENDING_SUFFIX}")):
            try:
                fd = os.open(pending, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            except OSError:
                continue
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    continue
                if stat.S_ISREG(os.fstat(fd).st_mode):
                    pending.unlink(missing_ok=True)
            finally:
                os.close(fd)

    def _set_aside_intent(self, intent: Path, dest_name: str, exc: Exception) -> RecoveryOutcome:
        backup = self.dir / (
            f"{intent.name}.corrupt-"
            f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        )
        try:
            os.rename(intent, backup)
            where = f"intento messo da parte in {backup.name}"
        except OSError as rename_exc:
            where = f"intento lasciato al suo posto ({rename_exc})"
        return RecoveryOutcome(self.dir / dest_name, f"non recuperata: {exc}; {where}")

    def _recover_one(self, raw: bytes, copying: bool) -> Optional[RecoveryOutcome]:
        """Esito del recupero di un intento, o None se non c'era niente da
        fare (l'operazione non aveva ancora toccato il file).

        _InvalidIntent per un intento completo ma non valido: lo si mette
        da parte invece di usarne i campi (vedi docstring del modulo)."""
        try:
            record = json.loads(raw.decode("utf-8"))
        except RecursionError as exc:
            # Completo ma non plausibile: va messo da parte, non ignorato.
            raise _InvalidIntent("JSON annidato oltre misura") from exc
        except (UnicodeDecodeError, ValueError):
            # Intento scritto a metà: il crash è avvenuto prima del fsync,
            # quindi prima di toccare il file.
            return None
        problem = _entry_problem(record)
        if problem is not None:
            raise _InvalidIntent(problem)
        original = Path(record["original_path"])
        if not original.is_absolute():
            raise _InvalidIntent("original_path non assoluto")
        staging_raw = record.get("staging")
        if not isinstance(staging_raw, str) or "\0" in staging_raw:
            raise _InvalidIntent("staging non valido")
        staging = Path(staging_raw)
        # staging non è un percorso libero: è l'unico file fuori dalla
        # quarantena che il recupero può cancellare.
        if staging.parent != original.parent or not _STAGING_NAME.fullmatch(staging.name):
            raise _InvalidIntent("staging fuori posto")
        dev, ino = record.get("dev"), record.get("ino")
        if not (_is_int(dev) and _is_int(ino) and dev >= 0 and ino >= 0):
            raise _InvalidIntent("dev/ino non validi")
        identity = (dev, ino)
        dest = self.dir / Path(record["quarantined_path"]).name
        entry = QuarantineEntry(
            original_path=str(original),
            quarantined_path=str(dest),
            signature=record.get("signature"),
            timestamp=float(record["timestamp"]),
            original_mode=record.get("original_mode"),
        )

        try:
            dest_st = os.lstat(dest)
        except FileNotFoundError:
            return None  # interrotta prima dello spostamento o già annullata
        if not stat.S_ISREG(dest_st.st_mode):
            return None

        def same(p: Path) -> bool:
            try:
                st = os.lstat(p)
            except OSError:
                return False
            return (st.st_dev, st.st_ino) == identity

        outcome = "completata"
        if not copying:
            # dest esiste solo se il rename è avvenuto. Un inode diverso è
            # la sostituzione gestita da _handle_substitution, interrotta:
            # nessuna voce, resta visibile in orphans().
            if (dest_st.st_dev, dest_st.st_ino) != identity:
                return RecoveryOutcome(
                    dest, "lasciato per il recupero manuale: non è il file verificato",
                    str(original))
            # Manca al più il passaggio a sola lettura.
            fd = os.open(dest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                os.fchmod(fd, 0o400)
            finally:
                os.close(fd)
        else:
            if stat.S_IMODE(dest_st.st_mode) != _COMPLETE_COPY_MODE or same(original):
                # Copia incompleta, oppure completa ma l'originale non è
                # ancora stato tolto: si annulla e l'originale resta dov'è,
                # come se la quarantena non fosse partita (la prossima
                # scansione lo rileva di nuovo). Rifare qui lo spostamento
                # dell'originale vorrebbe dire ripeterne le verifiche.
                dest.unlink(missing_ok=True)
                return RecoveryOutcome(
                    dest, "annullata: il file originale è rimasto al suo posto", str(original))
            if same(staging):
                # Originale già rinominato col nome temporaneo ma non
                # cancellato: la copia completa è in quarantena.
                staging.unlink()
            elif os.path.lexists(staging):
                # Un'applicazione ha salvato con temporaneo+rename fra la
                # copia e il rename in staging: in staging c'è il file
                # NUOVO dell'utente. La copia infetta è legittima, staging
                # non si tocca.
                outcome = (f"completata; {staging} non è il file verificato, "
                           "lasciato per il recupero manuale")

        entries = self._load_index()
        if not any(e.quarantined_path == str(dest) for e in entries):
            entries.append(entry)
            try:
                self._write_index(entries)
            except OSError as exc:
                raise _IndexWriteFailed(str(exc)) from exc
        return RecoveryOutcome(dest, outcome, str(original))

    # -- quarantena ------------------------------------------------------

    @staticmethod
    def _put_back(moved: Path, original: Path) -> bool:
        """Rimette al suo posto una voce spostata per errore, SENZA
        sovrascrivere: link() fallisce con EEXIST se il nome originale è
        stato nel frattempo rioccupato. follow_symlinks=False: se la voce
        è un symlink si ricrea il link, non un hardlink al suo bersaglio."""
        try:
            os.link(moved, original, follow_symlinks=False)
        except OSError:
            return False
        os.unlink(moved)
        return True

    def _handle_substitution(self, moved: Path, original: Path, moved_st) -> None:
        """L'oggetto spostato non è quello verificato: lo si rimette a posto.

        Prima veniva cancellato. Nello scenario d'attacco (symlink verso un
        hardlink) era innocuo, ma nel caso innocuo lo stesso ramo scatta
        quando un'applicazione salva con "scrivi temporaneo + rinomina"
        mentre il file è in quarantena: la voce spostata è la versione
        APPENA SALVATA dall'utente, e cancellarla era perdita di dati.
        """
        if self._put_back(moved, original):
            detail = "l'elemento spostato è stato rimesso al suo posto"
        elif not stat.S_ISREG(moved_st.st_mode):
            # Symlink o altro oggetto senza contenuto proprio e il nome
            # originale è occupato: rimuoverlo non perde dati.
            try:
                moved.unlink()
            except OSError:
                pass
            detail = "l'elemento spostato non era un file ed è stato rimosso"
        else:
            # File regolare e nome originale occupato: non si cancella
            # niente, resta nella directory di quarantena senza voce
            # nell'indice (visibile in orphans()).
            detail = f"l'elemento spostato è stato lasciato in {moved} per il recupero"
        raise QuarantineError(
            f"{original} è stato sostituito durante la quarantena "
            f"(possibile tentativo di evasione): operazione annullata, {detail}"
        )

    def _copy_across_filesystems(self, src_fd: int, st, path: Path, dest: Path, staging: Path) -> None:
        """Quarantena di un file su un altro filesystem (EXDEV).

        Stesse garanzie del rename:
          - il contenuto si legge dal descrittore già aperto e verificato,
            non dal path;
          - l'originale viene prima rinominato con un nome univoco nella
            SUA directory (stesso filesystem, atomico), poi si confronta
            l'inode con lstat, e solo allora lo si elimina (in
            quarantine_file, dopo il ritorno). Così non si cancella mai per
            percorso un oggetto diverso da quello letto.
        """
        os.close(open_private_fd(self._copy_mark_path(dest), os.O_WRONLY | os.O_CREAT | os.O_EXCL))
        out = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                      0o600)
        try:
            os.set_blocking(src_fd, True)
            os.lseek(src_fd, 0, os.SEEK_SET)
            while chunk := os.read(src_fd, COPY_CHUNK):
                view = memoryview(chunk)
                while view:
                    view = view[os.write(out, view):]
            os.fsync(out)
            # Dopo il fsync: 0400 segna la copia completa per il recupero.
            os.fchmod(out, _COMPLETE_COPY_MODE)
        except BaseException:
            os.close(out)
            dest.unlink(missing_ok=True)
            raise
        os.close(out)

        try:
            os.rename(path, staging)
        except OSError as exc:
            dest.unlink(missing_ok=True)
            raise QuarantineError(
                f"copia in quarantena riuscita ma impossibile rimuovere {path}: {exc}"
            ) from exc

        staged_st = os.lstat(staging)
        if (staged_st.st_dev, staged_st.st_ino) != (st.st_dev, st.st_ino):
            dest.unlink(missing_ok=True)
            self._handle_substitution(staging, path, staged_st)

    def quarantine_file(self, path: Path, signature: Optional[str] = None) -> QuarantineEntry:
        path = Path(path)

        # Un file infetto è, per definizione, un contenuto potenzialmente
        # ostile: il modello di minaccia NON è "un aggressore esterno", ma
        # il file stesso (o un processo che lo controlla) che tenta di
        # evadere sostituendosi con un symlink fra un check e l'operazione
        # successiva (TOCTOU). Si apre subito con O_NOFOLLOW e si tiene il
        # descrittore per tutta l'operazione, per la verifica post-rename.
        # O_NONBLOCK: su una FIFO l'open in lettura non si blocca.
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise QuarantineError(
                    f"{path} è un collegamento simbolico: rifiuto di quarantenarlo"
                ) from exc
            raise QuarantineError(f"impossibile aprire {path}: {exc}") from exc

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise QuarantineError(f"{path} non è un file regolare")

            # Un file con più nomi (hardlink) non si neutralizza spostandone
            # uno: il contenuto resta leggibile da tutti gli altri, e la
            # quarantena direbbe il contrario (penetration test della
            # 0.1.19). Gli altri nomi non si conoscono, solo quanti sono:
            # si rifiuta senza toccare nulla, come per un symlink.
            if st.st_nlink > 1:
                raise QuarantineError(
                    f"{path} ha altri {st.st_nlink - 1} nomi sullo stesso contenuto "
                    "(collegamenti fisici): spostarne uno lo lascerebbe agli altri, "
                    "rifiuto di quarantenarlo"
                )

            # Rifiuto esplicito di ri-quarantenare un file già gestito (una
            # scansione che copre la quarantena lo ri-rileverebbe a ogni
            # ciclo): guard strutturale a prescindere dal chiamante.
            if path.resolve().is_relative_to(self.dir.resolve()):
                raise QuarantineError(
                    f"{path} è già dentro la directory di quarantena: "
                    "rifiuto di ri-quarantenare un file già gestito"
                )

            # Mode originale dal descrittore (non dal path), salvata PRIMA
            # di renderlo 0400, per ripristinarla al restore.
            original_mode = stat.S_IMODE(st.st_mode)

            timestamp = time.time()
            # Nome non prevedibile e senza il nome originale in chiaro.
            dest = self.dir / f"{int(timestamp)}_{uuid.uuid4().hex[:16]}"
            # Nome temporaneo dell'originale nella quarantena per copia:
            # deciso qui perché finisca nell'intento.
            staging = path.with_name(f".klamav-quarantena-{uuid.uuid4().hex}")
            entry = QuarantineEntry(
                original_path=str(path),
                quarantined_path=str(dest),
                signature=signature,
                timestamp=timestamp,
                original_mode=original_mode,
            )
            intent_fd = self._write_intent(dest, {
                **asdict(entry), "staging": str(staging), "dev": st.st_dev, "ino": st.st_ino,
            })
        except BaseException:
            os.close(fd)
            raise

        try:
            copied = self._move_into_quarantine(fd, st, path, dest, staging)
        except BaseException:
            # Il file non è stato toccato (o è stato rimesso a posto, vedi
            # _handle_substitution): l'intento non serve più.
            os.close(fd)
            self._clear_intent(dest, intent_fd)
            raise

        # Da qui il file è in quarantena: l'intento si toglie solo con la
        # voce nell'indice. Prima era nel finally, e un errore nello
        # scrivere l'indice (disco pieno, EIO) lasciava il file senza voce,
        # non ripristinabile dalla GUI: il caso per cui l'intento esiste.
        try:
            if copied:
                os.unlink(staging)
            else:
                # Read-only, dal descrittore: Path.chmod() seguirebbe un
                # eventuale symlink fuori dalla quarantena.
                os.fchmod(fd, 0o400)
            with self._index_lock():
                entries = self._load_index()
                entries.append(entry)
                self._write_index(entries)
        except BaseException as exc:
            # Si rilascia solo il lock: il prossimo recupero completa la
            # voce (vedi _recover_one).
            os.close(fd)
            os.close(intent_fd)
            if isinstance(exc, Exception):
                raise QuarantineError(
                    f"{path} è stato spostato in quarantena, ma l'operazione non si è "
                    f"conclusa ({exc}): la voce verrà completata dal prossimo recupero "
                    "della quarantena"
                ) from exc
            raise
        os.close(fd)
        self._clear_intent(dest, intent_fd)
        return entry

    def _move_into_quarantine(self, fd: int, st, path: Path, dest: Path, staging: Path) -> bool:
        """Spostamento (o copia fra filesystem) con verifica dell'inode.
        Un'eccezione lascia tutto com'era, salvo quanto documentato in
        _handle_substitution. Al ritorno il file verificato è in dest; resta
        da fare, a carico del chiamante, il passaggio a sola lettura (rename)
        o la rimozione dell'originale rinominato in staging (copia, ritorna
        True): passi che il recupero sa completare."""
        try:
            # rename() opera sulla voce di directory: se fra l'open e
            # qui 'path' è stato sostituito, sposta la voce nuova. Da
            # qui la verifica dell'inode subito dopo.
            os.rename(path, dest)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise QuarantineError(
                    f"impossibile spostare {path} in quarantena: {exc}"
                ) from exc
            self._copy_across_filesystems(fd, st, path, dest, staging)
            return True
        # lstat(), NON stat(): stat() segue i symlink e rendeva il
        # controllo aggirabile con un symlink verso un hardlink del
        # file infetto (stesso inode). Vedi
        # tests/test_quarantine_evasion.py.
        moved_st = os.lstat(dest)
        if (moved_st.st_dev, moved_st.st_ino) != (st.st_dev, st.st_ino):
            self._handle_substitution(dest, path, moved_st)
        return False

    def restore(self, quarantined_path: str, destination: Optional[Path] = None) -> Path:
        with self._index_lock():
            entries = self._load_index()
            match = next((e for e in entries if e.quarantined_path == quarantined_path), None)
            if match is None:
                raise QuarantineError(f"{quarantined_path} non è in indice")
            source = self._require_inside(match.quarantined_path)

            # Descrittore sul file in quarantena PRIMA dello spostamento:
            # l'inode resta lo stesso dopo os.replace, quindi i permessi
            # originali si applicano con fchmod senza passare dal path di
            # destinazione (Path.chmod seguirebbe un symlink creato lì nel
            # frattempo).
            try:
                src_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            except OSError as exc:
                raise QuarantineError(
                    f"file in quarantena non disponibile ({source}): {exc}"
                ) from exc

            try:
                target = Path(destination) if destination else Path(match.original_path)
                target.parent.mkdir(parents=True, exist_ok=True)

                # Se il percorso originale è stato rioccupato, NON
                # sovrascrivere: la destinazione si riserva atomicamente con
                # O_CREAT|O_EXCL invece di exists() + move (finestra di gara).
                try:
                    reserve_fd = os.open(
                        target,
                        os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                        0o600,
                    )
                except FileExistsError:
                    raise QuarantineError(
                        f"Impossibile ripristinare: {target} esiste già. "
                        "Sposta o rinomina il file esistente, poi riprova."
                    )

                try:
                    try:
                        # Il nome è già nostro: os.replace sovrascrive il
                        # segnaposto appena creato, non un file di altri.
                        os.replace(source, target)
                        mode_fd = src_fd  # stesso inode, ora in target
                    except OSError as exc:
                        if exc.errno != errno.EXDEV:
                            raise
                        # Il file veniva da un altro filesystem (quarantena
                        # per copia): si ripristina per copia nel segnaposto
                        # già riservato, poi si elimina la copia in quarantena.
                        os.set_blocking(src_fd, True)
                        while chunk := os.read(src_fd, COPY_CHUNK):
                            view = memoryview(chunk)
                            while view:
                                view = view[os.write(reserve_fd, view):]
                        os.fsync(reserve_fd)
                        source.unlink()
                        mode_fd = reserve_fd

                    if match.original_mode is not None:
                        try:
                            os.fchmod(mode_fd, match.original_mode)
                        except OSError:
                            # Il contenuto è recuperato: i permessi sono
                            # secondari.
                            pass
                except BaseException:
                    # Niente segnaposto vuoto al posto dell'originale se il
                    # ripristino non è andato a buon fine.
                    if source.exists():
                        target.unlink(missing_ok=True)
                    raise
                finally:
                    os.close(reserve_fd)
            finally:
                os.close(src_fd)

            remaining = [e for e in entries if e.quarantined_path != quarantined_path]
            self._write_index(remaining)
        return target

    def delete(self, quarantined_path: str) -> None:
        with self._index_lock():
            entries = self._load_index()
            match = next((e for e in entries if e.quarantined_path == quarantined_path), None)
            if match is None:
                raise QuarantineError(f"{quarantined_path} non è in indice")
            self._require_inside(match.quarantined_path).unlink(missing_ok=True)
            remaining = [e for e in entries if e.quarantined_path != quarantined_path]
            self._write_index(remaining)

    def list_entries(self) -> List[QuarantineEntry]:
        # Lettura senza lock nel caso normale: la scrittura atomica
        # garantisce uno snapshot completo. Il lock serve solo se l'indice
        # va recuperato (rinomina + riscrittura).
        try:
            return self._parse_index()
        except (FileNotFoundError, _CorruptIndex):
            with self._index_lock():
                return self._load_index()

    # -- diagnostica per la UI -------------------------------------------

    def corrupt_backups(self) -> List[Path]:
        """Indici corrotti messi da parte (da qualunque istanza)."""
        return sorted(self.dir.glob(f"{self.index_path.name}.corrupt-*"))

    def orphans(self) -> List[Path]:
        """File nella directory di quarantena senza voce nell'indice: dopo
        un recupero da indice corrotto, o un elemento lasciato da
        _handle_substitution. Non vengono mai toccati automaticamente."""
        indexed = {Path(e.quarantined_path).name for e in self.list_entries()}
        service = {self.index_path.name, self.lock_path.name}
        result = []
        for p in sorted(self.dir.iterdir()):
            name = p.name
            if name in service or name in indexed:
                continue
            if name.startswith(f"{self.index_path.name}.corrupt-"):
                continue
            if name.startswith(f".{self.index_path.name}.") and name.endswith(".tmp"):
                continue
            if name.startswith(".") and name.endswith(
                    (INTENT_SUFFIX, INTENT_PENDING_SUFFIX, COPY_MARK_SUFFIX)):
                continue
            if name.startswith(".") and INTENT_CORRUPT_INFIX in name:
                continue
            if p.is_file() and not p.is_symlink():
                result.append(p)
        return result
